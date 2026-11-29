"""
Chart generation service - TradingView-style advanced chart.

Tata letak meniru TradingView "advanced chart":
  - header: simbol, exchange, timeframe, lalu baris nilai indikator
  - panel harga: candlestick + Bollinger Band + MA + garis POC
  - volume profile di sisi kanan (histogram volume per level harga)
  - panel RSI (14) dengan band 30-70
  - panel MACD (12, 26, 9)

Indikator dihitung dengan fungsi yang SAMA dengan yang dipakai mesin sinyal
(`utils/indicators.py`), jadi angka yang tampil di chart sama dengan yang
dipakai bot untuk menghitung TP/SL - bukan versi lain dari rumus yang sama.

Volume profile dihitung dari bar yang tersedia: harga dipecah ke beberapa
level, volume tiap bar dikumpulkan ke levelnya, lalu level dengan volume
terbesar jadi POC (Point of Control).
"""
import io
import logging
import warnings

import yfinance as yf
import pandas as pd
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np

from utils.indicators import (calculate_rsi, calculate_macd,
                              calculate_bollinger_bands)

logger = logging.getLogger(__name__)


# Palet tema terang (TradingView "Light"). diubah di sini kalau mau tema
# gelap - semua warna chart diambil dari dict ini.
THEME = {
    'bg': '#FFFFFF',
    'panel': '#FFFFFF',
    'grid': '#EEF1F6',
    'text': '#131722',
    'muted': '#787B86',
    'border': '#D9DEE7',
    'up': '#26A69A',
    'down': '#EF5350',
    'bb': '#2962FF',
    'bb_fill': '#2962FF',
    'ma': '#FF9800',
    'rsi': '#7C4DFF',
    'macd': '#2962FF',
    'macd_signal': '#FF9800',
    'vp_up': '#9EC5FE',
    'vp_down': '#F0D48C',
    'vp_poc': '#2962FF',
}

# Jumlah level harga untuk volume profile, dan berapa persen volume yang
# dianggap "value area" (area di sekitar POC tempat harga dwells).
VP_BINS = 40
VP_VALUE_AREA = 0.70

# Lebar kolom untuk gambar (px). Telegram compressing foto, jadi jangan
# terlalu kecil - teks header jadi tidak terbaca.
DEFAULT_WIDTH = 1000
DEFAULT_HEIGHT = 760


def _is_crypto(ticker: str) -> bool:
    """Ticker crypto (Yahoo: SYM-USD / SYM-USDT)."""
    t = str(ticker or '').upper()
    return t.endswith('-USD') or t.endswith('-USDT') or t.endswith('-IDR')


def _exchange_label(ticker: str) -> str:
    """Nama bursa/pasar untuk header."""
    t = str(ticker or '').upper()
    if t.endswith('.JK'):
        return 'IDX'
    if t.endswith('-USD') or t.endswith('-USDT'):
        return 'Crypto'
    return 'Yahoo Finance'


def _fmt_price(value, crypto: bool, decimals: int | None = None) -> str:
    """Harga dengan desimal menyesuaikan besarnya angka.

    Coin subunit ($0,1557) dibulatkan dua desimal jadi "$0,16" - level
    entry/TP/SL jadi tidak bisa dibedakan. Jadi desimalnya ikut menyesuaikan.
    """
    if value is None:
        return '-'
    try:
        v = float(value)
    except (TypeError, ValueError):
        return '-'
    if decimals is not None:
        return f"{v:,.{decimals}f}"
    if not crypto:
        return f"{v:,.0f}"
    av = abs(v)
    if av >= 1000:
        return f"{v:,.2f}"
    if av >= 10:
        return f"{v:,.3f}"
    if av >= 1:
        return f"{v:,.4f}"
    if av >= 0.01:
        return f"{v:,.5f}"
    return f"{v:,.8f}"


def _price_decimals(value, crypto: bool) -> int:
    """Desimal untuk label harga - ikut besarnya harga.

    Coin subunit ($0,1557) jadi "$0,16" kalau dua desimal - level entry,
    TP, dan SL jadi tidak bisa dibedakan. Jadi desimalnya menyesuaikan
    besarnya angka, sama seperti format harga di pesan notifikasi.
    """
    if not crypto:
        return 0
    try:
        av = abs(float(value))
    except (TypeError, ValueError):
        return 2
    # Aturannya sama dengan format harga di pesan notifikasi
    # (utils/formatters.py::_fmt_price_usd) - jadi level yang sama tampil
    # sama di chart dan di pesan.
    if av >= 1:
        return 2
    if av >= 0.1:
        return 4
    if av >= 0.01:
        return 5
    if av >= 0.001:
        return 6
    return 8


def _axis_decimals(lo: float, hi: float, crypto: bool) -> int:
    """Desimal untuk label sumbu harga.

    Bedanya dengan `_price_decimals`: yang di sini ikut memperhitungkan
    rentang, jadi tick-nya tidak berdesimal berlebihan (BTC di 59.000 dengan
    rentang 6.000 -> tick "57.000", bukan "57.000,00").
    """
    if not crypto:
        return 0
    mag = max(abs(lo), abs(hi))
    span = abs(hi - lo)
    if mag >= 1000 and span >= mag * 0.02:
        return 0
    if mag >= 100:
        return 2
    if mag >= 1:
        return 3
    if mag >= 0.1:
        return 4
    if mag >= 0.01:
        return 5
    return 8


def _trim_zeros(text: str) -> str:
    """Buang nol di belakang desimal: "0.00000500" -> "0.000005".

    Sumbu harga untuk coin subunit butuh desimal banyak, dan angka
    panjang bikin label menabrak volume profile di sebelahnya.
    """
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return text or '0'


def _volume_profile(df: pd.DataFrame, bins: int = VP_BINS):
    """Volume profile: volume per level harga.

    Mengembalikan dict dengan:
      - centers: harga tiap level
      - vol: volume tiap level
      - poc: harga dengan volume terbesar
      - va_low / va_high: batas value area (70% volume di sekitar POC)
      - up_vol / down_vol: volume di atas / di bawah harga terakhir
    """
    try:
        high = df['High'].to_numpy(dtype=float)
        low = df['Low'].to_numpy(dtype=float)
        close = df['Close'].to_numpy(dtype=float)
        volume = df['Volume'].fillna(0).to_numpy(dtype=float)
    except (KeyError, TypeError, ValueError):
        return None
    if len(close) == 0 or volume.sum() <= 0:
        return None

    lo = float(low.min())
    hi = float(high.max())
    if not (hi > lo):
        return None

    edges = np.linspace(lo, hi, bins + 1)
    centers = (edges[:-1] + edges[1:]) / 2.0
    # Bar ditempatkan di level harga "tipikal"-nya (H+L+C)/3, bukan close.
    typical = (high + low + close) / 3.0
    idx = np.clip(np.digitize(typical, edges) - 1, 0, bins - 1)
    vol = np.zeros(bins)
    np.add.at(vol, idx, volume)

    total = float(vol.sum())
    if total <= 0:
        return None

    poc_i = int(np.argmax(vol))

    # Value area: perluas dari POC ke atas/bawah sampai 70% volume terkumpul.
    lo_i = hi_i = poc_i
    acc = float(vol[poc_i])
    target = total * VP_VALUE_AREA
    while acc < target and (lo_i > 0 or hi_i < bins - 1):
        down = vol[lo_i - 1] if lo_i > 0 else -1.0
        up = vol[hi_i + 1] if hi_i < bins - 1 else -1.0
        if up >= down:
            hi_i += 1
            acc += float(vol[hi_i])
        else:
            lo_i -= 1
            acc += float(vol[lo_i])

    last = float(close[-1])
    up_vol = float(vol[centers >= last].sum())
    down_vol = float(vol[centers < last].sum())

    return {
        'centers': centers,
        'vol': vol,
        'poc': float(centers[poc_i]),
        'poc_i': poc_i,
        'va_low': float(centers[lo_i]),
        'va_high': float(centers[hi_i]),
        'total': total,
        'up_vol': up_vol,
        'down_vol': down_vol,
        'rows': bins,
    }


class ChartService:
    """Service untuk membuat chart candlestick gaya TradingView."""

    @staticmethod
    def get_mpl_config():
        """Configure matplotlib for the light TradingView-like theme"""
        matplotlib.rcParams['font.family'] = 'DejaVu Sans'
        matplotlib.rcParams['font.size'] = 9
        matplotlib.rcParams['figure.facecolor'] = THEME['bg']
        matplotlib.rcParams['axes.facecolor'] = THEME['panel']
        matplotlib.rcParams['axes.edgecolor'] = THEME['border']
        matplotlib.rcParams['axes.labelcolor'] = THEME['muted']
        matplotlib.rcParams['xtick.color'] = THEME['muted']
        matplotlib.rcParams['ytick.color'] = THEME['muted']
        matplotlib.rcParams['text.color'] = THEME['text']
        matplotlib.rcParams['grid.color'] = THEME['grid']
        matplotlib.rcParams['grid.alpha'] = 0.9
        matplotlib.rcParams['axes.spines.top'] = False
        matplotlib.rcParams['axes.spines.right'] = False
        matplotlib.rcParams['axes.spines.left'] = False
        return plt

    # ------------------------------------------------------------------
    # Helper gambar
    # ------------------------------------------------------------------

    @staticmethod
    def _style_axis(ax, show_x: bool = False):
        """Grid tipis, tanpa border atas - gaya TradingView."""
        ax.set_facecolor(THEME['panel'])
        ax.grid(True, color=THEME['grid'], linewidth=0.8, alpha=0.9)
        ax.set_axisbelow(True)
        for side in ('top', 'right', 'left'):
            ax.spines[side].set_visible(False)
        ax.spines['bottom'].set_color(THEME['border'])
        ax.tick_params(colors=THEME['muted'], labelsize=8,
                       labelbottom=show_x, length=0)
        if not show_x:
            ax.tick_params(labelbottom=False)

    @staticmethod
    def _draw_candles(ax, df: pd.DataFrame):
        """Candlestick: wick + body."""
        n = len(df)
        x = np.arange(n)
        opens = df['Open'].to_numpy(dtype=float)
        closes = df['Close'].to_numpy(dtype=float)
        highs = df['High'].to_numpy(dtype=float)
        lows = df['Low'].to_numpy(dtype=float)
        colors = np.where(closes >= opens, THEME['up'], THEME['down'])

        ax.vlines(x, lows, highs, color=colors, linewidth=0.8)
        height = np.abs(closes - opens)
        bottom = np.minimum(opens, closes)
        # Body candle yang tinggi banget (gap kecil) tetap harus kelihatan.
        ax.bar(x, np.maximum(height, 0.0), bottom=bottom, color=colors,
               width=0.62, edgecolor=colors, linewidth=0.4)
        return x

    @classmethod
    def _header_row(cls, ax, items, y, fontsize=9):
        """Susun satu baris header.

        `items` = daftar (label, nilai, warna). Posisi item berikutnya
        dihitung dari panjang teks sebelumnya, bukan dari koordinat tetap -
        jadi angka panjang (coin subunit dengan 8 desimal) tidak
        bertumpuk dengan angka berikutnya.
        """
        # Perkiraan lebar satu karakter DejaVu Sans 9pt, dalam satuan lebar
        # sumbu header. 9pt = 12,5px di dpi 100, lebar karakter ~0,64em ->
        # ~8px; sumbu header ~875px -> 0,009 per karakter.
        char_w = 0.0092
        x = 0.0
        for label, value, color in items:
            if label:
                ax.text(x, y, label, fontsize=fontsize, color=THEME['muted'],
                        va='top', transform=ax.transAxes)
                x += len(label) * char_w
            ax.text(x, y, value, fontsize=fontsize, color=color, va='top',
                    transform=ax.transAxes)
            x += (len(value) + 1.4) * char_w

    @classmethod
    def _draw_header(cls, ax, ticker: str, df: pd.DataFrame, bb, rsi, macd,
                     vp, crypto: bool, interval: str):
        """Header: simbol, exchange, timeframe, dan nilai indikator."""
        ax.axis('off')
        tr = ax.transAxes
        symbol = str(ticker).replace('.JK', '').replace('-USD', '').replace(
            '-USDT', '')
        title = f"{symbol} · {interval} · {_exchange_label(ticker)}"
        ax.text(0.0, 0.92, title, fontsize=11, fontweight='bold',
                color=THEME['text'], va='top', ha='left', transform=tr)
        # Titik hijau penanda koneksi (seperti badge exchange di TV)
        ax.plot([0.995], [0.86], marker='o', markersize=6,
                color=THEME['up'], transform=tr, clip_on=False)

        o = float(df['Open'].iloc[-1])
        h = float(df['High'].iloc[-1])
        l = float(df['Low'].iloc[-1])
        c = float(df['Close'].iloc[-1])
        # Perubahan dihitung terhadap close SEBELUMNYA (bar terakhir),
        # sama seperti TradingView - bukan terhadap open bar terakhir.
        prev_c = float(df['Close'].iloc[-2]) if len(df) > 1 else o
        change = c - prev_c
        pct = (change / prev_c * 100.0) if prev_c else 0.0
        dec = _price_decimals(c, crypto)
        up_color = THEME['up'] if change >= 0 else THEME['down']

        cls._header_row(ax, [
            ('O ', _fmt_price(o, crypto, dec), THEME['down']),
            ('H ', _fmt_price(h, crypto, dec), THEME['up']),
            ('L ', _fmt_price(l, crypto, dec), THEME['down']),
            ('C ', _fmt_price(c, crypto, dec), THEME['bb']),
            ('', f"{change:+,.{dec}f}", up_color),
            ('', f"({pct:+.2f}%)", up_color),
        ], 0.52)

        items = [
            ('BB 20 2 ', _fmt_price(bb['upper'].iloc[-1], crypto, dec),
             THEME['bb']),
            ('', _fmt_price(bb['middle'].iloc[-1], crypto, dec), THEME['bb']),
            ('', _fmt_price(bb['lower'].iloc[-1], crypto, dec), THEME['bb']),
        ]
        if vp:
            items += [
                ('VPVR ', f"Rows {vp['rows']}", THEME['text']),
                ('', 'Value Area 70%', THEME['muted']),
                ('', f"{vp['total'] / 1e6:,.2f}M", THEME['text']),
            ]
        cls._header_row(ax, items, 0.12)

        return {'rsi': rsi, 'macd': macd, 'dec': dec}

    @staticmethod
    def _draw_volume_profile(ax_vp, vp, dec: int, crypto: bool):
        """Volume profile di kanan: histogram per level harga + POC."""
        # Latar transparan: label harga panel harga ada di sebelah kiri
        # kolom ini dan harus tetap terlihat - kalau latarnya opaque,
        # label itu tertimpa.
        ax_vp.set_facecolor('none')
        for side in ('top', 'right', 'bottom', 'left'):
            ax_vp.spines[side].set_visible(False)
        ax_vp.set_xticks([])
        ax_vp.grid(False)
        # Sumbu harga sudah ditampilkan panel harga (kiri dari kolom ini),
        # jadi di sini disembunyikan supaya tidak dobel.
        ax_vp.yaxis.set_visible(False)

        centers = vp['centers']
        vol = vp['vol']
        poc_i = vp['poc_i']
        peak = float(vol.max()) or 1.0
        heights = (centers[1] - centers[0]) * 0.85 if len(centers) > 1 else 1.0

        colors = []
        for i in range(len(centers)):
            if i == poc_i:
                colors.append(THEME['vp_poc'])
            elif i > poc_i:
                colors.append(THEME['vp_up'])
            else:
                colors.append(THEME['vp_down'])

        # Bar mulai setelah area label harga panel harga (kiri kolom ini),
        # jadi angka skala harga tetap terbaca.
        ax_vp.barh(centers, (vol / peak) * 0.55, height=heights, color=colors,
                   left=0.42, linewidth=0)
        ax_vp.set_xlim(0, 1.0)

        return colors

    @staticmethod
    def _draw_price_labels(ax_vp, levels, dec: int, crypto: bool):
        """Kotak harga di kanan (last price, high, low).

        Level dengan harga sama digabung jadi satu kotak - kalau high bar
        terakhir sama dengan close, dua kotak bertumpuk di tempat yang sama.
        """
        merged: dict[float, str] = {}
        for value, color, label in levels:
            if value is None:
                continue
            key = round(float(value), 10)
            # Prioritas: last price > high > low (kotak terakhir menimpa)
            merged[key] = color
        for value, color in merged.items():
            ax_vp.text(1.02, value, f" {_fmt_price(value, crypto, dec)} ",
                       fontsize=8, color='#FFFFFF', va='center', ha='left',
                       transform=ax_vp.get_yaxis_transform(),
                       clip_on=False,
                       bbox=dict(boxstyle='square,pad=0.25', facecolor=color,
                                 edgecolor='none'))

    @classmethod
    def _draw_rsi(cls, ax, rsi_series, df: pd.DataFrame):
        """Panel RSI dengan band 30-70."""
        x = np.arange(len(rsi_series))
        values = rsi_series.to_numpy(dtype=float)

        ax.axhspan(30, 70, color=THEME['up'], alpha=0.06, linewidth=0)
        ax.axhline(70, color=THEME['muted'], linewidth=0.7, linestyle='--',
                   alpha=0.7)
        ax.axhline(30, color=THEME['muted'], linewidth=0.7, linestyle='--',
                   alpha=0.7)
        ax.plot(x, values, color=THEME['rsi'], linewidth=1.0)

        last = values[-1] if len(values) else 50.0
        if last != last:
            last = 50.0
        cls._header_row(ax, [
            ('RSI 14 SMA 14 ', f"{last:.2f}", THEME['rsi']),
        ], 1.08)

        finite = values[~np.isnan(values)]
        if len(finite):
            lo = max(0.0, min(float(finite.min()) - 6, 28))
            hi = min(100.0, max(float(finite.max()) + 6, 72))
            ax.set_ylim(lo, hi)

    @classmethod
    def _draw_macd(cls, ax, macd_data, df: pd.DataFrame):
        """Panel MACD: histogram + garis MACD + garis signal."""
        x = np.arange(len(macd_data['macd']))
        macd_line = macd_data['macd'].to_numpy(dtype=float)
        signal_line = macd_data['signal'].to_numpy(dtype=float)
        hist = macd_data['histogram'].to_numpy(dtype=float)

        colors = np.where(hist >= 0, THEME['up'], THEME['down'])
        ax.bar(x, hist, color=colors, width=0.62, linewidth=0)
        ax.plot(x, macd_line, color=THEME['macd'], linewidth=1.0)
        ax.plot(x, signal_line, color=THEME['macd_signal'], linewidth=1.0)
        ax.axhline(0, color=THEME['muted'], linewidth=0.6, alpha=0.6)

        def _fmt(v):
            if v != v:
                v = 0.0
            av = abs(v)
            if av >= 100:
                return f"{v:+.1f}"
            if av >= 10:
                return f"{v:+.2f}"
            if av >= 1:
                return f"{v:+.3f}"
            if av >= 0.01:
                return f"{v:+.5f}"
            return f"{v:+.7f}"

        cls._header_row(ax, [
            ('MACD 12 26 close 9 ',
             _fmt(macd_line[-1] if len(macd_line) else 0.0), THEME['macd']),
            ('', _fmt(signal_line[-1] if len(signal_line) else 0.0),
             THEME['macd_signal']),
            ('', _fmt(hist[-1] if len(hist) else 0.0),
             THEME['up'] if (len(hist) and hist[-1] >= 0) else THEME['down']),
        ], 1.08)

        finite = hist[~np.isnan(hist)]
        if len(finite):
            span = max(float(np.abs(finite).max()), 1e-9)
            ax.set_ylim(-span * 1.6, span * 1.6)

        # Sumbu MACD: nilai bisa sangat kecil (coin subunit), jadi pakai
        # notasi ringkas "1e-08" daripada angka desimal panjang - dan
        # matikan offset matplotlib yang akan menabrak legend di atas.
        ax.ticklabel_format(axis='y', style='plain', useOffset=False)
        ax.yaxis.set_major_formatter(
            matplotlib.ticker.FuncFormatter(lambda v, _pos: f"{v:.3g}"))

    # ------------------------------------------------------------------
    # API publik
    # ------------------------------------------------------------------

    def generate_price_chart(self, ticker: str, interval: str = '1h',
                            period: str = '5d', indicators=None,
                            width: int = DEFAULT_WIDTH,
                            height: int = DEFAULT_HEIGHT):
        """Generate a TradingView-style advanced chart.

        indicators: subset dari ('bb', 'ma', 'vp', 'rsi', 'macd').
        Default: semuanya.
        """
        try:
            plt = self.get_mpl_config()

            if indicators is None:
                indicators = ['bb', 'ma', 'vp', 'rsi', 'macd']
            indicators = set(indicators)

            crypto = _is_crypto(ticker)

            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                stock = yf.Ticker(ticker)
                hist = stock.history(interval=interval, period=period,
                                    timeout=15)

            if hist is None or hist.empty or len(hist) < 20:
                return None

            df = hist.copy()
            df = df.dropna(subset=['Open', 'High', 'Low', 'Close'])
            if len(df) < 20:
                return None
            if 'Volume' not in df.columns:
                df['Volume'] = 0.0

            close = df['Close']
            bb = calculate_bollinger_bands(close, period=20, std_dev=2)
            rsi = calculate_rsi(close, period=14)
            macd = calculate_macd(close, fast=12, slow=26, signal=9)
            ma = close.rolling(20).mean()
            vp = _volume_profile(df) if 'vp' in indicators else None

            n = len(df)
            x = np.arange(n)

            fig = plt.figure(figsize=(width / 100, height / 100), dpi=100,
                             facecolor=THEME['bg'])
            outer = fig.add_gridspec(
                4, 2,
                height_ratios=[0.62, 4.7, 1.35, 1.55],
                width_ratios=[25, 2.8],
                left=0.030, right=0.905, top=0.985, bottom=0.075,
                hspace=0.16, wspace=0.015)

            ax_head = fig.add_subplot(outer[0, :])
            ax_price = fig.add_subplot(outer[1, 0])
            ax_vp = fig.add_subplot(outer[1, 1], sharey=ax_price)
            ax_rsi = fig.add_subplot(outer[2, 0], sharex=ax_price)
            ax_macd = fig.add_subplot(outer[3, 0], sharex=ax_price)

            self._draw_candles(ax_price, df)

            lo = float(df['Low'].min())
            hi = float(df['High'].max())
            if bb['lower'].notna().any():
                lo = min(lo, float(bb['lower'].min()))
                hi = max(hi, float(bb['upper'].max()))
            span = max(hi - lo, 1e-9)
            pad = span * 0.06
            ax_price.set_ylim(lo - pad, hi + pad)
            ax_price.set_xlim(-0.5, n - 0.5)

            if 'bb' in indicators:
                ax_price.plot(x, bb['upper'], color=THEME['bb'], linewidth=0.9)
                ax_price.plot(x, bb['middle'], color=THEME['bb'],
                              linewidth=0.7, linestyle=':', alpha=0.8)
                ax_price.plot(x, bb['lower'], color=THEME['bb'], linewidth=0.9)
                ax_price.fill_between(x, bb['lower'], bb['upper'],
                                      color=THEME['bb_fill'], alpha=0.07)

            if 'ma' in indicators:
                ax_price.plot(x, ma, color=THEME['ma'], linewidth=1.1)

            dec = _axis_decimals(lo, hi, crypto)

            # Garis POC + area value, digambar di panel harga
            if vp:
                ax_price.axhline(y=vp['poc'], color=THEME['vp_poc'],
                                 linewidth=0.9, linestyle='--', alpha=0.85)
                ax_price.axhspan(vp['va_low'], vp['va_high'],
                                 color=THEME['vp_poc'], alpha=0.05,
                                 linewidth=0)

            self._style_axis(ax_price)
            ax_price.yaxis.tick_right()
            ax_price.yaxis.set_label_position('right')
            ax_price.tick_params(axis='y', colors=THEME['muted'], labelsize=8,
                                 length=0)
            ax_price.yaxis.set_major_formatter(
                matplotlib.ticker.FuncFormatter(
                    lambda v, _pos: _trim_zeros(
                        _fmt_price(v, crypto, dec))))

            # Volume profile + label harga
            if vp:
                self._draw_volume_profile(ax_vp, vp, dec, crypto)
                last = float(df['Close'].iloc[-1])
                levels = [
                    (float(df['High'].iloc[-1]), THEME['down'], 'H'),
                    (last, THEME['bb'], 'LAST'),
                    (float(df['Low'].iloc[-1]), THEME['up'], 'L'),
                ]
                self._draw_price_labels(ax_vp, levels, dec, crypto)
            else:
                ax_vp.set_visible(False)

            if 'rsi' in indicators:
                self._draw_rsi(ax_rsi, rsi, df)
                self._style_axis(ax_rsi)
            else:
                ax_rsi.set_visible(False)

            if 'macd' in indicators:
                self._draw_macd(ax_macd, macd, df)
                self._style_axis(ax_macd, show_x=True)
            else:
                ax_macd.set_visible(False)

            # Sumbu waktu - tanggal kalau rentangnya lebih dari sehari,
            # jam kalau masih dalam satu hari.
            tick_step = max(1, n // 8)
            positions = list(range(0, n, tick_step))
            try:
                span_days = (df.index[-1] - df.index[0]).days
                fmt = '%d %b' if span_days >= 2 else '%H:%M'
                labels = []
                last_label = None
                for i in positions:
                    text = df.index[i].strftime(fmt)
                    # Tanggal yang sama tidak perlu diulang - tick-nya
                    # bisa jatuh di bar yang beda tapi tanggalnya sama.
                    if text == last_label:
                        labels.append('')
                    else:
                        labels.append(text)
                        last_label = text
            except Exception:
                labels = [str(i) for i in positions]
            ax_macd.set_xticks(positions)
            ax_macd.set_xticklabels(labels, fontsize=8, color=THEME['muted'])
            ax_macd.set_xlim(-0.5, n - 0.5)

            self._draw_header(ax_head, ticker, df, bb, rsi, macd, vp,
                              crypto, interval)

            # Sumber data (chart ini bukan dari TradingView)
            fig.text(0.985, 0.008, 'Yahoo Finance', fontsize=7,
                     color=THEME['muted'], ha='right', va='bottom')

            buf = io.BytesIO()
            fig.savefig(buf, format='png', facecolor=THEME['bg'],
                        edgecolor='none', dpi=100)
            buf.seek(0)
            plt.close(fig)

            return buf

        except Exception as e:
            logger.error(f"Chart error for {ticker}: {type(e).__name__}: {e}")
            try:
                plt.close('all')
            except Exception as cleanup_err:
                logger.debug(f"plt.close() failed: {cleanup_err}")
            return None

    def generate_crypto_chart(self, ticker: str, interval: str = '1h',
                              period: str = '3d', indicators=None,
                              width: int = DEFAULT_WIDTH,
                              height: int = DEFAULT_HEIGHT):
        """Generate chart for crypto"""
        if not ticker.endswith('-USD') and not ticker.endswith('-USDT'):
            ticker = f"{ticker}-USD"
        return self.generate_price_chart(ticker, interval, period, indicators,
                                         width=width, height=height)


# Singleton instance
chart_service = ChartService()
