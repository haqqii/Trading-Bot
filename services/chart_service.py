"""Chart generation service - TradingView-style advanced chart.

Tata letak meniru widget "Advanced Chart" TradingView:

  - header 4 baris di atas: simbol + timeframe + bursa, lalu OHLC, lalu
    nilai Bollinger Band, lalu ringkasan volume profile
  - panel harga: candlestick + Bollinger Band + MA, dengan volume profile
    (VPVR) digambar INSIDE panel harga dari tepi kanan ke kiri
  - skala harga di kanan, dengan badge berwarna untuk level indikator
    (biru = BB, oranye = basis, merah = harga terakhir, abu = close
    sebelumnya)
  - panel RSI (14) dengan fill lavender dan badge nilai di kanan
  - panel MACD (12, 26, 9) dengan badge nilai di kanan

Indikator dihitung dengan fungsi yang SAMA dengan yang dipakai mesin sinyal
(`utils/indicators.py`), jadi angka yang tampil di chart sama dengan yang
dipakai bot untuk menghitung TP/SL - bukan versi lain dari rumus yang sama.

Volume profile dihitung dari bar yang tersedia: harga dipecah ke beberapa
level, volume tiap bar dikumpulkan ke levelnya, lalu level dengan volume
terbesar jadi POC (Point of Control). Tiap level dipisah jadi volume bar
naik dan volume bar turun, supaya histogrammya bisa dibedakan seperti di
TradingView.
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


# Palet tema terang (TradingView "Light"). Semua warna chart diambil dari
# dict ini - tema gelap tinggal ganti isi dictnya.
THEME = {
    'bg': '#FFFFFF',
    'panel': '#FFFFFF',
    'grid': '#E7EAF0',
    'grid_soft': '#F1F3F8',
    'text': '#131722',
    'muted': '#787B86',
    'border': '#D9DEE7',
    'up': '#26A69A',
    'down': '#EF5350',
    'bb': '#2962FF',
    'bb_fill': '#2962FF',
    'ma': '#FF9800',
    'ma_long': '#EF5350',
    'rsi': '#7C4DFF',
    'rsi_fill': '#E4DAFF',
    'macd': '#2962FF',
    'macd_signal': '#FF9800',
    # Volume profile: kuning = volume bar naik, biru muda = bar turun.
    'vp_up': '#F0C808',
    'vp_down': '#A9D8F5',
    'vp_poc': '#2962FF',
    'badge_last': '#EF5350',
    'badge_prev': '#787B86',
    'watermark': '#9DB4D4',
    # Badge "Indicative data" - data kita dari Yahoo (closing/tertunda),
    # jadi bukan real-time TradingView. Badge ini jujur soal itu.
    'indicative_bg': '#FDE7E9',
    'indicative_fg': '#C23645',
}

# Jumlah level harga untuk volume profile, dan berapa persen volume yang
# dianggap "value area" (area di sekitar POC tempat harga dwells).
#
# Level-nya dibikin lebih banyak dari 24 (jumlah bar di TradingView) supaya
# volumenya menyebar ke lebih banyak level harga - kalau level terlalu
# kasar, banyak level kosong dan profilnya terlihat bolong.
VP_BINS = 48
VP_VALUE_AREA = 0.70

# Period MA panjang (merah). MA20 (oranye) buat tren jangka pendek,
# MA50 (merah) buat tren jangka panjang.
MA_LONG_PERIOD = 50

# Riwayat ekstra yang dimuat di belakang rentang yang ditampilkan.
#
# RSI(14), MACD(26+9), BB(20) dan MA50 butuh bar-bar sebelumnya -
# kalau tidak, garisnya mulai dari tengah chart, bukan dari tepi kiri.
# TradingView melakukan hal yang sama: memuat history tambahan lalu
# memotongnya.
#
# Nilainya per interval: cukup untuk ~60 bar (MA50 + garis signal MACD).
_HISTORI_EKTRA_HARI = {
    '1m': 2,
    '5m': 2,
    '15m': 2,
    '30m': 3,
    '1h': 5,
    '4h': 13,
    '1d': 70,
}

# Period (jumlah hari) yang dipetakan ke string period yfinance.
_PERIOD_HARI = {
    '1d': 1, '2d': 2, '3d': 3, '5d': 5, '7d': 7,
    '14d': 14, '30d': 30, '60d': 60, '90d': 90,
}


def _fetch_with_history(stock, interval: str, period: str):
    """Ambil data dengan history ekstra di belakang rentang yang diminta.

    Returns (histori_penuh, batas_potong).

    Indikator (RSI, MACD, Bollinger, MA) dihitung dari histori penuh,
    lalu histori ekstra dipotong. Hasilnya: garis indikator sudah punya
    nilai dari bar PERTAMA yang ditampilkan - sama seperti di TradingView,
    yang memuat history tambahan lalu memotongnya.
    """
    import datetime as dt

    hari = _PERIOD_HARI.get(period)
    ekstra = _HISTORI_EKTRA_HARI.get(interval)
    if not hari or ekstra is None:
        # Periode/interval tidak dikenal -> pakai cara biasa.
        return stock.history(interval=interval, period=period, timeout=15), None

    sekarang = dt.datetime.now(dt.timezone.utc)
    mulai = sekarang - dt.timedelta(days=hari + ekstra)
    hist = stock.history(interval=interval, start=mulai, end=sekarang,
                         timeout=15)
    if hist is None or hist.empty:
        return hist, None

    return hist, sekarang - dt.timedelta(days=hari)


def _potong_sebuah(series, batas):
    """Potong Series/array-of-Series ke waktu >= batas."""
    if batas is None:
        return series
    try:
        return series[series.index >= batas]
    except (AttributeError, TypeError):
        return series

# Lebar kolom untuk gambar (px). Telegram compressing foto dan zooming di
# layar HP, jadi gambar harus besar dan teksnya besar - chart 800px
# terlalu kecil dibaca di HP.
DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 900

# Area gambar. Kolom kanan dikasih ruang khusus untuk skala harga +
# badge - di TradingView label harga ada di luar area plot.
FIG_LEFT = 0.010
FIG_RIGHT = 0.925
# Tepi kanan strip skala harga (dalam koordinat figure).
FIG_SCALE_RIGHT = 0.990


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


def _num(value, default: float = 0.0) -> float:
    """Angka finite atau default."""
    if value is None:
        return default
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v != v or v in (float('inf'), float('-inf')):
        return default
    return v


def _fmt_price(value, crypto: bool, decimals: int | None = None) -> str:
    """Harga dengan desimal menyesuaikan besarnya angka.

    Coin subunit ($0,1557) dibulatkan dua desimal jadi "$0.16" - level
    entry/TP/SL jadi tidak bisa dibedakan. Jadi desimalnya ikut menyesuaikan.

    Pemisah desimal pakai titik (gaya TradingView), bukan koma.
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


def _fmt_volume(value) -> str:
    """Volume ringkas gaya TradingView: 12.252K / 25.014M."""
    v = abs(_num(value))
    if v >= 1e9:
        return f"{v / 1e9:,.3f}B"
    if v >= 1e6:
        return f"{v / 1e6:,.3f}M"
    if v >= 1e3:
        return f"{v / 1e3:,.3f}K"
    return f"{v:,.0f}"


def _fmt_signed(value, decimals: int = 2) -> str:
    """Angka bertanda dengan minus '−' (U+2212), gaya TradingView."""
    v = _num(value)
    text = f"{abs(v):,.{decimals}f}"
    return f"−{text}" if v < 0 else text


def _price_decimals(value, crypto: bool) -> int:
    """Desimal untuk label harga - ikut besarnya harga.

    Coin subunit ($0,1557) jadi "$0.16" kalau dua desimal - level entry,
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
      - vol_up / vol_down: volume tiap level dari bar naik / bar turun
      - poc: harga dengan volume terbesar
      - va_low / va_high: batas value area (70% volume di sekitar POC)
      - up_vol / down_vol: volume di atas / di bawah harga terakhir
    """
    try:
        high = df['High'].to_numpy(dtype=float)
        low = df['Low'].to_numpy(dtype=float)
        open_ = df['Open'].to_numpy(dtype=float)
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

    # Volume tiap level dipisah bar naik dan bar turun, supaya histogram
    # bisa dibedakan seperti di TradingView.
    is_up = close >= open_
    vol_up = np.zeros(bins)
    vol_down = np.zeros(bins)
    np.add.at(vol_up, idx[is_up], volume[is_up])
    np.add.at(vol_down, idx[~is_up], volume[~is_up])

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
        'vol_up': vol_up,
        'vol_down': vol_down,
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
        matplotlib.rcParams['font.size'] = 11
        matplotlib.rcParams['figure.facecolor'] = THEME['bg']
        matplotlib.rcParams['axes.facecolor'] = THEME['panel']
        matplotlib.rcParams['axes.edgecolor'] = THEME['border']
        matplotlib.rcParams['axes.labelcolor'] = THEME['muted']
        matplotlib.rcParams['xtick.color'] = THEME['muted']
        matplotlib.rcParams['ytick.color'] = THEME['muted']
        matplotlib.rcParams['text.color'] = THEME['text']
        matplotlib.rcParams['grid.color'] = THEME['grid']
        matplotlib.rcParams['grid.alpha'] = 1.0
        matplotlib.rcParams['axes.spines.top'] = False
        matplotlib.rcParams['axes.spines.right'] = False
        matplotlib.rcParams['axes.spines.left'] = False
        return plt

    # ------------------------------------------------------------------
    # Helper gambar
    # ------------------------------------------------------------------

    @staticmethod
    def _style_axis(ax, show_x: bool = False, right_axis: bool = True):
        """Grid TradingView: garis horizontal tipis, garis vertikal putus-putus."""
        ax.set_facecolor(THEME['panel'])
        ax.grid(True, axis='y', color=THEME['grid'], linewidth=0.9, alpha=1.0)
        ax.grid(True, axis='x', color=THEME['grid_soft'], linewidth=0.9,
               linestyle=(0, (1, 4)), alpha=1.0)
        ax.set_axisbelow(True)
        for side in ('top', 'right', 'left'):
            ax.spines[side].set_visible(False)
        ax.spines['bottom'].set_color(THEME['border'])
        ax.tick_params(colors=THEME['muted'], labelsize=10,
                       labelbottom=show_x, length=0)
        if not show_x:
            ax.tick_params(labelbottom=False)
        if right_axis:
            # TradingView menaruh skala indikator di KANAN.
            ax.yaxis.tick_right()
            ax.yaxis.set_label_position('right')
        else:
            ax.yaxis.tick_left()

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

        ax.vlines(x, lows, highs, color=colors, linewidth=0.9)
        height = np.abs(closes - opens)
        bottom = np.minimum(opens, closes)
        # Body candle yang tinggi banget (gap kecil) tetap harus kelihatan.
        ax.bar(x, np.maximum(height, 0.0), bottom=bottom, color=colors,
               width=0.62, edgecolor=colors, linewidth=0.4)
        return x

    @classmethod
    def _header_row(cls, ax, items, y, fontsize=11):
        """Susun satu baris header.

        `items` = daftar (label, nilai, warna). Posisi item berikutnya
        dihitung dari panjang teks sebelumnya, bukan dari koordinat tetap -
        jadi angka panjang (coin subunit dengan 8 desimal) tidak
        bertumpuk dengan angka berikutnya.
        """
        # Lebar satu karakter dihitung dari ukuran font dan lebar sumbu
        # sungguhan - kalau dikasih angka tetap, header jadi berantakan
        # begitu ukuran gambarnya diubah.
        char_w = cls._char_width(ax, fontsize)
        x = 0.0
        for label, value, color in items:
            if label:
                ax.text(x, y, label, fontsize=fontsize, color=THEME['text'],
                        va='top', transform=ax.transAxes)
                x += len(label) * char_w
            ax.text(x, y, value, fontsize=fontsize, color=color, va='top',
                    transform=ax.transAxes)
            x += (len(value) + 0.9) * char_w

    @classmethod
    def _draw_header(cls, ax, ticker: str, df: pd.DataFrame, bb, rsi, macd,
                     vp, crypto: bool, interval: str, ma_long=None):
        """Header 4 baris: simbol, OHLC, Bollinger Band, volume profile."""
        ax.axis('off')
        tr = ax.transAxes
        symbol = str(ticker).replace('.JK', '').replace('-USD', '').replace(
            '-USDT', '')
        exchange = _exchange_label(ticker)
        title = f"{symbol} · {interval} · {exchange}"
        ax.text(0.0, 0.96, title, fontsize=14, color=THEME['text'],
                va='top', ha='left', transform=tr)

        # Titik hijau penanda koneksi, menempel di kanan judul.
        char_w = cls._char_width(ax, 14)
        dot_x = len(title) * char_w + 0.022
        ax.plot([dot_x], [0.78], marker='o', markersize=15,
                color=THEME['up'], alpha=0.18, transform=tr, clip_on=False)
        ax.plot([dot_x], [0.78], marker='o', markersize=7,
                color=THEME['up'], transform=tr, clip_on=False)

        # Badge "Indicative data" - TradingView menandai datanya yang bukan
        # real-time. Data kita dari Yahoo (closing/tertunda), jadi badge
        # ini jujur soal asal data, bukan hiasan.
        ax.text(dot_x + 0.022, 0.79, ' Indicative data ', fontsize=10,
                color=THEME['indicative_fg'], va='center', ha='left',
                transform=tr, clip_on=False,
                bbox=dict(boxstyle='round,pad=0.32',
                          facecolor=THEME['indicative_bg'],
                          edgecolor='#F3C6CB', linewidth=0.8))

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
        # TradingView mewarnai keempat nilai OHLC dengan warna arah bar
        # terakhir - jadi kalau bar terakhir turun, semuanya merah.
        up_color = THEME['up'] if change >= 0 else THEME['down']

        cls._header_row(ax, [
            ('O', _fmt_price(o, crypto, dec), up_color),
            (' H', _fmt_price(h, crypto, dec), up_color),
            (' L', _fmt_price(l, crypto, dec), up_color),
            (' C', _fmt_price(c, crypto, dec), up_color),
            ('  ', _fmt_signed(change, dec), up_color),
            (f" ({pct:+.2f}%)", '', up_color),
        ], 0.60)

        # Baris Bollinger Band: basis dulu (warna MA), lalu atas dan bawah
        # (warna band) - urutan TradingView.
        cls._header_row(ax, [
            ('BB 20 2 ', _fmt_price(bb['middle'].iloc[-1], crypto, dec),
             THEME['ma']),
            (' ', _fmt_price(bb['upper'].iloc[-1], crypto, dec), THEME['bb']),
            (' ', _fmt_price(bb['lower'].iloc[-1], crypto, dec), THEME['bb']),
        ], 0.38)

        if vp:
            cls._header_row(ax, [
                ('VPVR Number Of Rows ', f"{vp['rows']}", THEME['text']),
                (' Up/Down ', f"{int(VP_VALUE_AREA * 100)}", THEME['text']),
                (' ', _fmt_volume(vp['up_vol']), THEME['bb']),
                (' ', _fmt_volume(vp['down_vol']), THEME['ma']),
                (' ', _fmt_volume(vp['total']), THEME['text']),
            ], 0.16)

        # Baris MA panjang - cuma muncul kalau bar-nya cukup untuk
        # menghitungnya.
        if ma_long is not None and ma_long.notna().any():
            nilai_ma = float(ma_long.iloc[-1])
            cls._header_row(ax, [
                (f'MA {MA_LONG_PERIOD} ', _fmt_price(nilai_ma, crypto,
                                                      _price_decimals(
                                                          nilai_ma, crypto)),
                 THEME['ma_long']),
            ], 0.0)

        return {'rsi': rsi, 'macd': macd, 'dec': dec}

    @staticmethod
    def _draw_volume_profile(ax_price, vp, n_bars: int, frac: float = 0.30):
        """Volume profile INSIDE panel harga, tumbuh dari tepi kanan ke kiri.

        Tiap level harga dapat dua segmen: volume bar naik (kuning) dan
        volume bar turun (biru muda). Panjang bar sebanding volume level
        itu terhadap level tersibuk.

        Bar digambar sebagai OVERLAY di atas candle (TradingView juga
        begini) - bukan kolom terpisah, jadi panel RSI/MACD tetap bisa
        memakai lebar penuh.
        """
        centers = vp['centers']
        vol = vp['vol']
        vol_up = vp['vol_up']
        vol_down = vp['vol_down']
        peak = float(vol.max()) or 1.0
        # Bar dibuat tinggi hampir penuh ruang levelnya supaya profilnya
        # kelihatan padat - kalau ada celah, bentuknya jadi bolong dan
        # tidak mirip TradingView.
        heights = (centers[1] - centers[0]) * 0.95 if len(centers) > 1 else 1.0

        right = n_bars - 0.5
        total_width = n_bars * frac
        up_len = (vol_up / peak) * total_width
        down_len = (vol_down / peak) * total_width

        # Segmen volume naik menempel di tepi kanan, volume turun di
        # sebelahnya (ke kiri).
        ax_price.barh(centers, up_len, height=heights,
                      left=right - up_len, color=THEME['vp_up'],
                      linewidth=0, zorder=1)
        ax_price.barh(centers, down_len, height=heights,
                      left=right - up_len - down_len, color=THEME['vp_down'],
                      linewidth=0, zorder=1)

    @staticmethod
    def _scale_x() -> float:
        """Koordinat sumbu-x untuk tepi kanan strip skala harga."""
        return (FIG_SCALE_RIGHT - FIG_LEFT) / (FIG_RIGHT - FIG_LEFT)

    @staticmethod
    def _char_width(ax, fontsize: float) -> float:
        """Lebar satu karakter dalam satuan lebar sumbu.

        Dihitung dari ukuran font dan lebar sumbu sungguhan, jadi
        header tetap rapi kalau ukuran gambarnya diubah.
        """
        fig = ax.get_figure()
        ax_w_px = fig.get_figwidth() * fig.dpi * ax.get_position().width
        if not ax_w_px:
            return 0.01
        char_px = fontsize * 0.64 * fig.dpi / 72.0
        return float(char_px / ax_w_px)

    # Langkah waktu yang TradingView pakai untuk tick sumbu. Dipilih
    # berdasarkan rentang chart, jadi chart 15 menit 2 hari -> tick per
    # 6 jam, chart 1 jam 5 hari -> tick per hari.
    _LANGKAH_JAM = (0.25, 0.5, 1, 2, 3, 4, 6, 12, 24, 48, 72, 168, 336)

    @classmethod
    def _time_ticks(cls, df: pd.DataFrame, max_ticks: int = 8):
        """Posisi tick waktu di interval 'bulat' (TradingView juga begitu).

        Tick diambil dari bar yang waktunya kelipatan langkah - langkahnya
        dipilih dari rentang chart, jadi:
        - chart 15 menit 2 hari  -> tick per 6 jam (12:00, 18:00, 26, ...)
        - chart 1 jam 5 hari     -> tick per hari (23, 24, 25, ...)
        """
        idx = df.index
        try:
            jam_total = (idx[-1] - idx[0]).total_seconds() / 3600.0
        except Exception:
            jam_total = 24.0

        target = jam_total / max_ticks
        langkah: float = float(cls._LANGKAH_JAM[-1])
        for kandidat in cls._LANGKAH_JAM:
            if kandidat >= target:
                langkah = float(kandidat)
                break

        posisi = []
        for i, stamp in enumerate(idx):
            try:
                jam = stamp.hour + stamp.minute / 60.0
            except Exception:
                continue
            if abs((jam % langkah)) < 1e-9:
                posisi.append(i)
        if not posisi:
            langkah_bar = max(1, len(idx) // max_ticks)
            posisi = list(range(0, len(idx), langkah_bar))
        return posisi, langkah

    @staticmethod
    def _time_labels(df: pd.DataFrame, posisi, langkah_jam: float):
        """Label sumbu waktu.

        Kalau langkahnya harian atau lebih, labelnya nomor hari. Kalau
        jam, labelnya jam - dan nomor hari muncul di tick yang hari
        berubah (TradingView juga begitu).
        """
        labels = []
        last_day = None
        for i in posisi:
            try:
                stamp = df.index[i]
                day = stamp.strftime('%d')
                if langkah_jam >= 24:
                    labels.append(day)
                    last_day = day
                elif last_day is None or day != last_day:
                    labels.append(day)
                    last_day = day
                else:
                    labels.append(stamp.strftime('%H:%M'))
            except Exception:
                labels.append(str(i))
        return labels

    @classmethod
    def _draw_price_scale(cls, ax, lo: float, hi: float, dec: int,
                          crypto: bool, badges):
        """Skala harga di kanan: label biasa + badge berwarna.

        `badges` = daftar (harga, warna, prioritas). Level yang punya
        badge >= 1 tidak digambar ulang sebagai label biasa.
        """
        ax.tick_params(axis='y', labelleft=False, labelright=False)
        scale_x = cls._scale_x()

        # Tick "bulat" seperti TradingView (1 / 2 / 2.5 / 5 x 10^n).
        locator = matplotlib.ticker.MaxNLocator(nbins=8, steps=[1, 2, 2.5, 5, 10])
        ticks = locator.tick_values(lo, hi)

        dipakai: set[float] = set()
        for harga, _warna, _prior in badges:
            dipakai.add(round(float(harga), 8))

        for t in ticks:
            if lo <= t <= hi and round(float(t), 8) not in dipakai:
                ax.text(scale_x, t, _trim_zeros(_fmt_price(t, crypto, dec)),
                        transform=ax.get_yaxis_transform(),
                        fontsize=10, color=THEME['text'],
                        va='center', ha='right', clip_on=False)

        # Badge: kotak warna dengan angka putih di dalamnya.
        #
        # Badge yang tumpang tindih disorhkan ke atas - TradingView juga
        # begitu, jadi close terakhir dan close sebelumnya tetap terbaca
        # dua-duanya kalau harganya berdekatan.
        lo_ax, hi_ax = ax.get_ylim()
        for harga, warna, posisi in cls._spread(
                [(b[0], b[1]) for b in badges], lo_ax, hi_ax):
            ax.text(scale_x, posisi,
                    f" {_trim_zeros(_fmt_price(harga, crypto, dec))} ",
                    transform=ax.get_yaxis_transform(),
                    fontsize=10, color='#FFFFFF', va='center', ha='right',
                    clip_on=False,
                    bbox=dict(boxstyle='square,pad=0.22', facecolor=warna,
                              edgecolor='none'), zorder=5)

    @staticmethod
    def _spread(items, lo: float, hi: float, min_gap: float = 0.050):
        """Pisahkan label yang tumpang tindih.

        `items` = daftar (nilai, warna). Kembalikan daftar
        (nilai_awal, warna, posisi_baru). TradingView juga menyorhkan
        label yang bertabrakan - jadi close terakhir dan close sebelumnya
        tetap terbaca dua-duanya kalau harganya berdekatan.
        """
        if hi <= lo:
            return [(v, w, v) for v, w in items]
        urut = sorted(((_num(v) - lo) / (hi - lo), v, w) for v, w in items)
        out = []
        prev = -1e9
        for frac, v, w in urut:
            frac = max(frac, prev + min_gap)
            out.append((v, w, frac))
            prev = frac
        # Kalau badge terdorong keluar panel (mis. nilai signal di dasar
        # sumbu MACD), geser semuanya supaya tidak ada yang terpotong.
        geser = 0.0
        if out and out[-1][2] > 1.0:
            geser = out[-1][2] - 1.0
        elif out and out[0][2] < 0.0:
            geser = -out[0][2]
        return [(v, w, lo + (frac - geser) * (hi - lo)) for v, w, frac in out]


    @staticmethod
    def _hide_colliding_ticks(ax, values, span_frac: float = 0.09):
        """Hapus tick sumbu yang ketabrakan badge.

        Badge nilai (ungu di RSI, berwarna di MACD) menimpa label scale
        yang berada di posisi sama - hasilnya angka|scale-nya bercampur
        dan tidak terbaca. Tick-nya dihapus supaya bersih; garis grid di
        level itu tertutup badge anyway.
        """
        lo, hi = ax.get_ylim()
        span = (hi - lo) or 1.0
        ticks = list(ax.get_yticks())
        if not ticks:
            return
        keep = [t for t in ticks
                if not any(abs(float(t) - _num(x)) < span * span_frac
                           for x in values)]
        if len(keep) != len(ticks):
            ax.set_yticks(keep)

    @classmethod
    def _draw_rsi(cls, ax, rsi_series, df: pd.DataFrame):
        """Panel RSI: garis ungu, fill lavender di bawahnya, badge nilai."""
        x = np.arange(len(rsi_series))
        values = rsi_series.to_numpy(dtype=float)

        finite = values[~np.isnan(values)]
        if len(finite):
            lo = max(0.0, min(float(finite.min()) - 6, 28))
            hi = min(100.0, max(float(finite.max()) + 6, 72))
        else:
            lo, hi = 0.0, 100.0
        ax.set_ylim(lo, hi)

        # Fill dari garis ke bawah panel (gaya TradingView).
        filled = np.where(np.isnan(values), np.nan, values)
        ax.fill_between(x, filled, lo, color=THEME['rsi_fill'],
                        linewidth=0, zorder=1)
        ax.axhline(70, color=THEME['muted'], linewidth=1.0, linestyle='--',
                   alpha=0.9)
        ax.axhline(30, color=THEME['muted'], linewidth=1.0, linestyle='--',
                   alpha=0.9)
        # Garis RSI harus tebal - di layar HP garis tipis jadi tak
        # kelihatan sama sekali.
        ax.plot(x, values, color=THEME['rsi'], linewidth=1.8, zorder=3)

        last = values[-1] if len(values) else 50.0
        if last != last:
            last = 50.0
        cls._header_row(ax, [
            ('RSI 14 SMA 14 ', f"{last:.2f}", THEME['rsi']),
        ], 0.96, fontsize=12)

        # Badge nilai RSI di kanan, sama seperti TradingView.
        scale_x = cls._scale_x()
        cls._hide_colliding_ticks(ax, [last])
        ax.text(scale_x, last, f" {last:.2f} ",
                transform=ax.get_yaxis_transform(), fontsize=10,
                color='#FFFFFF', va='center', ha='right', clip_on=False,
                bbox=dict(boxstyle='square,pad=0.22', facecolor=THEME['rsi'],
                          edgecolor='none'), zorder=5)

    @classmethod
    def _draw_macd(cls, ax, macd_data, df: pd.DataFrame):
        """Panel MACD: histogram + garis MACD + garis signal + badge."""
        x = np.arange(len(macd_data['macd']))
        macd_line = macd_data['macd'].to_numpy(dtype=float)
        signal_line = macd_data['signal'].to_numpy(dtype=float)
        hist = macd_data['histogram'].to_numpy(dtype=float)

        # Rentang y harus ikut garis MACD dan signal juga - kalau cuma
        # histogram, garisnya bisa keluar panel (dan badge nilainya jadi
        # tidak kelihatan).
        semua = np.concatenate([hist, macd_line, signal_line])
        finite = semua[~np.isnan(semua)]
        peak = max(float(np.abs(finite).max()), 1e-9) if len(finite) else 1.0
        if len(finite):
            ax.set_ylim(-peak * 1.35, peak * 1.35)

        # Histogram: warna merah/ hijau, opacity ikut besarnya bar - bar
        # kecil jadi pucat, seperti di TradingView.
        for i, h in enumerate(hist):
            if h != h:
                continue
            alpha = min(1.0, abs(h) / peak) * 0.85 + 0.15
            color = THEME['up'] if h >= 0 else THEME['down']
            ax.bar(i, h, width=0.7, color=color, alpha=alpha,
                   linewidth=0, zorder=2)

        # Garis MACD + signal harus tebal, sama seperti RSI - kalau tipis
        # di layar HP keduanya jadi tak terbaca.
        ax.plot(x, macd_line, color=THEME['macd'], linewidth=1.6, zorder=3)
        ax.plot(x, signal_line, color=THEME['macd_signal'], linewidth=1.6,
                zorder=3)
        ax.axhline(0, color=THEME['muted'], linewidth=0.9, alpha=0.7)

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

        last_hist = hist[-1] if len(hist) else 0.0
        last_macd = macd_line[-1] if len(macd_line) else 0.0
        last_signal = signal_line[-1] if len(signal_line) else 0.0
        hist_color = THEME['up'] if (len(hist) and last_hist >= 0) else THEME['down']

        # Urutan TradingView: nilai histogram dulu, lalu MACD, lalu signal.
        cls._header_row(ax, [
            ('MACD 12 26 close 9 ', _fmt(last_hist), hist_color),
            (' ', _fmt(last_macd), THEME['macd']),
            (' ', _fmt(last_signal), THEME['macd_signal']),
        ], 0.96, fontsize=12)

        # Badge nilai di kanan, urut dari nilai tertinggi.
        scale_x = cls._scale_x()
        lo_ax, hi_ax = ax.get_ylim()
        badges = [
            (last_signal, THEME['macd_signal']),
            (last_macd, THEME['macd']),
            (last_hist, hist_color),
        ]
        for value, warna, posisi in cls._spread(badges, lo_ax, hi_ax,
                                                min_gap=0.085):
            cls._hide_colliding_ticks(ax, [posisi])
            ax.text(scale_x, posisi, f" {_fmt_abs(value)} ",
                    transform=ax.get_yaxis_transform(), fontsize=10,
                    color='#FFFFFF', va='center', ha='right', clip_on=False,
                    bbox=dict(boxstyle='square,pad=0.22', facecolor=warna,
                              edgecolor='none'), zorder=5)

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
                hist, batas = _fetch_with_history(stock, interval, period)

            if hist is None or hist.empty or len(hist) < 20:
                return None

            df = hist.copy()
            df = df.dropna(subset=['Open', 'High', 'Low', 'Close'])
            if len(df) < 20:
                return None
            if 'Volume' not in df.columns:
                df['Volume'] = 0.0

            # Indikator dihitung dari histori PENUH (termasuk bar ekstra di
            # belakang), lalu dipotong ke rentang yang ditampilkan.
            # Kalau indikatornya dihitung dari data yang sudah dipotong,
            # RSI/MACD/BB baru punya nilai setelah ~14/35 bar - jadi
            # garisnya mulai dari tengah chart, bukan dari tepi kiri.
            close = df['Close']
            bb = calculate_bollinger_bands(close, period=20, std_dev=2)
            rsi = calculate_rsi(close, period=14)
            macd = calculate_macd(close, fast=12, slow=26, signal=9)
            ma = close.rolling(20).mean()
            # MA panjang (50) - pasangan klasik dengan MA20: oranye untuk
            # jangka pendek, merah untuk tren jangka panjang.
            ma_long = close.rolling(MA_LONG_PERIOD).mean()

            # Sekarang potong ke rentang yang diminta. History ekstra
            # sudah dipakai buat menghitung indikator, jadi tidak perlu
            # ditampilkan.
            if batas is not None:
                try:
                    df = df[df.index >= batas]
                    close = close[close.index >= batas]
                    rsi = rsi[rsi.index >= batas]
                    ma = ma[ma.index >= batas]
                    ma_long = ma_long[ma_long.index >= batas]
                    bb = {k: _potong_sebuah(v, batas) for k, v in bb.items()}
                    macd = {k: _potong_sebuah(v, batas)
                            for k, v in macd.items()}
                except (AttributeError, TypeError):
                    # Indexnya tidak tz-aware -> jangan dipotong, lebih
                    # baik tampil terlalu banyak daripada tidak tampil.
                    pass
            if len(df) < 20:
                return None

            # Volume profile dihitung dari rentang yang TAMPIL (VPVR =
            # visible range), bukan dari history ekstra.
            vp = _volume_profile(df) if 'vp' in indicators else None

            n = len(df)
            x = np.arange(n)

            fig = plt.figure(figsize=(width / 100, height / 100), dpi=100,
                             facecolor=THEME['bg'])
            outer = fig.add_gridspec(
                4, 1,
                # Panel RSI dan MACD diberi tinggi lebih besar - di HP
                # panelnya cuma-seller kalau terlalu pipit, jadi garis
                # dan nilainya tidak kebaca.
                height_ratios=[1.60, 3.3, 2.1, 2.3],
                left=FIG_LEFT, right=FIG_RIGHT, top=0.985, bottom=0.065,
                hspace=0.10)

            ax_head = fig.add_subplot(outer[0, 0])
            ax_price = fig.add_subplot(outer[1, 0])
            # RSI/MACD punya sumbu sendiri (bukan sharex) - volume profile
            # digambar sebagai overlay di panel harga, jadi panel bawah
            # tetap bisa memakai lebar penuh.
            ax_rsi = fig.add_subplot(outer[2, 0])
            ax_macd = fig.add_subplot(outer[3, 0])

            self._draw_candles(ax_price, df)

            lo = float(df['Low'].min())
            hi = float(df['High'].max())
            if bb['lower'].notna().any():
                lo = min(lo, float(bb['lower'].min()))
                hi = max(hi, float(bb['upper'].max()))
            span = max(hi - lo, 1e-9)
            pad = span * 0.06
            ax_price.set_ylim(lo - pad, hi + pad)

            if 'bb' in indicators:
                # Garis band tipis + garis tengah putus-putus, seperti
                # TradingView. Dulu tebal (1,3) - di panel harga yang
                # penuh candle, garisnya jadi mendominasi dan candle-nya
                # hilang di baliknya.
                ax_price.plot(x, bb['upper'], color=THEME['bb'], linewidth=0.9)
                ax_price.plot(x, bb['middle'], color=THEME['bb'],
                              linewidth=0.8, linestyle=':', alpha=0.85)
                ax_price.plot(x, bb['lower'], color=THEME['bb'], linewidth=0.9)
                ax_price.fill_between(x, bb['lower'], bb['upper'],
                                      color=THEME['bb_fill'], alpha=0.08)

            if 'ma' in indicators:
                ax_price.plot(x, ma, color=THEME['ma'], linewidth=1.1)
                if ma_long.notna().any():
                    ax_price.plot(x, ma_long, color=THEME['ma_long'],
                                  linewidth=1.0)

            # Garis POC + area value, digambar di panel harga
            if vp:
                ax_price.axhline(y=vp['poc'], color=THEME['vp_poc'],
                                 linewidth=0.9, linestyle='--', alpha=0.9)
                ax_price.axhspan(vp['va_low'], vp['va_high'],
                                 color=THEME['vp_poc'], alpha=0.05,
                                 linewidth=0)

            self._style_axis(ax_price, right_axis=False)

            # Tag bot di pojok kanan atas panel harga. Agak naik dari tepi
            # panel supaya tidak menabrak candle di baris paling atas.
            ax_price.text(0.995, 1.005, '@SignalOchobot',
                          transform=ax_price.transAxes,
                          fontsize=15, color=THEME['watermark'], ha='right',
                          va='top', zorder=1)

            if vp:
                self._draw_volume_profile(ax_price, vp, n)
            ax_price.set_xlim(-0.5, n - 0.5)

            dec = _axis_decimals(lo, hi, crypto)
            last_close = float(df['Close'].iloc[-1])
            prev_close = float(df['Close'].iloc[-2]) if len(df) > 1 else last_close

            # Garis harga terakhir (merah solid) - TradingView selalu
            # menggambar garis ini.
            ax_price.axhline(y=last_close, color=THEME['badge_last'],
                             linewidth=1.0, zorder=4)

            # Badge skala harga: level indikator diberi warna, harga
            # terakhir merah, close sebelumnya abu-abu.
            badges = [
                (last_close, THEME['badge_last'], 3),
                (prev_close, THEME['badge_prev'], 1),
            ]
            if 'bb' in indicators:
                badges.append((float(bb['upper'].iloc[-1]), THEME['bb'], 2))
                badges.append((float(bb['middle'].iloc[-1]), THEME['ma'], 2))
                badges.append((float(bb['lower'].iloc[-1]), THEME['bb'], 2))
            self._draw_price_scale(ax_price, lo, hi, dec, crypto, badges)

            if 'rsi' in indicators:
                self._draw_rsi(ax_rsi, rsi, df)
                self._style_axis(ax_rsi, right_axis=True)
            else:
                ax_rsi.set_visible(False)

            if 'macd' in indicators:
                self._draw_macd(ax_macd, macd, df)
                self._style_axis(ax_macd, show_x=True, right_axis=True)
            else:
                ax_macd.set_visible(False)

            # Sumbu waktu: jam, dan nomor hari kalau tanggalnya berganti -
            # gaya TradingView (12:00, 18:00, 26, 06:00, ...).
            positions, langkah_jam = self._time_ticks(df)
            labels = self._time_labels(df, positions, langkah_jam)
            ax_macd.set_xticks(positions)
            ax_macd.set_xticklabels(labels, fontsize=10, color=THEME['muted'])
            ax_macd.set_xlim(-0.5, n - 0.5)
            ax_rsi.set_xlim(-0.5, n - 0.5)

            self._draw_header(ax_head, ticker, df, bb, rsi, macd, vp,
                              crypto, interval, ma_long=ma_long)

            # Sumber data (chart ini bukan dari TradingView)
            fig.text(0.988, 0.008, 'Yahoo Finance', fontsize=7,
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


def _fmt_abs(value) -> str:
    """Angka tanpa tanda - untuk badge sumbu MACD."""
    v = _num(value)
    av = abs(v)
    if av >= 100:
        return f"{av:,.1f}"
    if av >= 10:
        return f"{av:,.2f}"
    if av >= 1:
        return f"{av:,.3f}"
    if av >= 0.01:
        return f"{av:,.5f}"
    return f"{av:,.7f}"


# Singleton instance
chart_service = ChartService()
