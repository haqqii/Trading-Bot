"""Walk-forward backtest untuk mesin sinyal.

Menjalankan mesin sinyal yang sama dengan yang dipakai bot di atas data
historis (bar demi bar, tanpa melihat masa depan), lalu mensimulasikan
ke depan: apakah TP1 tersentuh sebelum SL dalam horizon N bar.

Hasil per kualitas sinyal (WEAK/MODERATE/STRONG) menjadi ukuran objektif
untuk klaim "akurat" - dan mode A/B (fitur mesin v2 on/off) mengukur
dampak tiap fitur terhadap win rate. Lihat scripts/backtest.py untuk CLI.

Batasan yang jujur:
- Outcome TP1-vs-SL memakai asumsi pesimis: di bar yang sama, SL dicek
  lebih dulu (kalau High menyentuh TP dan Low menyentuh SL di bar yang
  sama, dihitung SL).
- Tidak memodelkan slippage, gapping antar bar di luar High/Low, atau
  likuiditas. Fee dimodelkan sebagai persentase flat per putaran.
- Sinyal dalam jendela cooldown yang sama dihitung sekali, meniru
  anti-duplikat bot.
"""
from __future__ import annotations

import logging
from typing import Dict, Any, List, Optional

import pandas as pd

from services.signal_service import (
    SignalService,
    set_features,
    get_tPSL_multipliers,
    FEATURES,
)
from services.exit_manager import update_sl
from utils.strategy import passes_trend_gate

logger = logging.getLogger(__name__)

# Bar minimal sebelum sinyal pertama dinilai (MA lambat HTF = 100 + buffer)
WARMUP_BARS = 110

# Urutan kualitas untuk gerbang --min-quality (sama dengan signal_service)
QUALITY_RANK = {'WEAK': 0, 'MODERATE': 1, 'STRONG': 2}

# Batas gerak harga per bar yang masih mungkin terjadi (persen). Crypto
# kecil bisa bergerak 3x dalam sehari, tapi lonjakan lebih besar hampir
# selalu berarti data rusak: beberapa token punya seri Yahoo dengan
# SKALA harga yang berubah (migrasi/redenominasi token), sehingga close
# melonjak 100x. Satu bar seperti itu menghasilkan "loss" -44.000% dan
# satu ticker bisa menghapus seluruh rata-rata ekspektansi.
IMPLAUSIBLE_MOVE_PCT = 300.0


def find_data_problems(df: pd.DataFrame) -> List[str]:
    """Cek kualitas seri OHLCV; list kosong = aman dipakai.

    Yang dicek:
    - bar yang bergerak lebih dari IMPLAUSIBLE_MOVE_PCT persen (skala
      harga berubah / data rusak);
    - seri beku: harga_close tidak bergerak sama sekali dari awal sampai
      akhir (ticker yang di-delist lalu datanya dibekukan).
    """
    problems: List[str] = []
    if df is None or len(df) < 2:
        return problems
    try:
        close = df['Close'].astype(float)
    except (KeyError, TypeError, ValueError):
        return ['kolom Close tidak bisa dibaca']
    ret = close.pct_change() * 100
    n_bad = int((ret.abs() > IMPLAUSIBLE_MOVE_PCT).sum())
    if n_bad:
        problems.append(
            f'{n_bad} bar bergerak > {IMPLAUSIBLE_MOVE_PCT:.0f}% '
            '(skala harga berubah)')
    try:
        if float(close.std()) == 0:
            problems.append('harga tidak bergerak sama sekali (seri beku)')
    except (TypeError, ValueError):
        pass
    return problems


def _momentum_at(df: pd.DataFrame, i: int, bars: int) -> Optional[float]:
    """Perubahan harga (%) dalam `bars` bar terakhir, tanpa bar berikutnya."""
    if i < bars:
        return None
    close = df['Close'].astype(float)
    try:
        now = float(close.iloc[i])
        prev = float(close.iloc[i - bars])
    except (TypeError, ValueError, IndexError):
        return None
    if not prev:
        return None
    return (now - prev) / prev * 100


def _rsi_at(df: pd.DataFrame, i: int) -> Optional[float]:
    """RSI 14 di bar i (data sampai bar i saja)."""
    window = df['Close'].iloc[:i + 1]
    if len(window) < 15:
        return None
    from utils.indicators import calculate_rsi
    try:
        val = float(calculate_rsi(window, 14).iloc[-1])
    except (TypeError, ValueError, IndexError):
        return None
    return None if val != val else val


def _adx_at(df: pd.DataFrame, i: int) -> Optional[float]:
    """ADX di bar i (data sampai bar i saja)."""
    window = df.iloc[:i + 1]
    if len(window) < 15:
        return None
    from utils.indicators import calculate_adx
    try:
        val = float(calculate_adx(window['High'], window['Low'],
                                  window['Close'])['adx_current'])
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    return None if val != val else val


def build_data_at(df: pd.DataFrame, i: int, market: str = 'stock',
                  timeframe: str = '60') -> Optional[Dict[str, Any]]:
    """Bangun payload data pada bar ke-i memakai hanya df[:i+1].

    Meniru bentuk payload yang dibangun stock_service/crypto_service,
    jadi mesin sinyal menilai data yang sama persis dengan yang diterimanya
    saat live.
    """
    window = df.iloc[:i + 1]
    if len(window) < WARMUP_BARS:
        return None

    close = window['Close']
    high = window['High']
    low = window['Low']
    volume = window['Volume']
    price = float(close.iloc[-1])
    if not price or price <= 0:
        return None

    from utils.indicators import (
        calculate_rsi, calculate_macd, calculate_bollinger_bands,
        calculate_atr, calculate_vwap, calculate_htf_trend,
        calculate_volume_metrics, calculate_sr_levels, calculate_adx,
    )

    rsi = calculate_rsi(close).iloc[-1]
    macd_data = calculate_macd(close)
    bb_data = calculate_bollinger_bands(close)
    atr = calculate_atr(high, low, close, 14).iloc[-1]
    vwap_data = calculate_vwap(high, low, close, volume)
    volume_ratio = calculate_volume_metrics(volume)['ratio']
    htf_trend = calculate_htf_trend(close)
    adx_data = calculate_adx(high, low, close)

    try:
        sr_data = calculate_sr_levels(high, low, close, volume)
        support = (sr_data.get('nearest_support') or {}).get('level')
        resistance = (sr_data.get('nearest_resistance') or {}).get('level')
    except Exception:
        support = resistance = None

    prev_close = float(close.iloc[-2])
    change = (price - prev_close) / prev_close * 100 if prev_close else 0.0

    data: Dict[str, Any] = {
        'price': price,
        'change': change,
        'ma_fast': close.rolling(8).mean().iloc[-1],
        'ma_slow': close.rolling(21).mean().iloc[-1],
        'rsi': rsi,
        'volume': float(volume.iloc[-1]),
        'atr': atr,
        'candles': len(window),
        'macd': macd_data['macd'].iloc[-1],
        'macd_signal': macd_data['signal'].iloc[-1],
        'macd_hist': macd_data['histogram'].iloc[-1],
        'bb_upper': bb_data['upper'].iloc[-1],
        'bb_middle': bb_data['middle'].iloc[-1],
        'bb_lower': bb_data['lower'].iloc[-1],
        'volume_ma': volume.rolling(20).mean().iloc[-1],
        'volume_ratio': volume_ratio,
        'vwap': vwap_data['current'],
        'htf_trend': htf_trend,
        'adx': adx_data['adx_current'],
        'plus_di': adx_data['plus_di_current'],
        'minus_di': adx_data['minus_di_current'],
        'adx_strong': adx_data['strong_trend'],
        'support': support,
        'resistance': resistance,
        'timeframe': timeframe,
    }
    if market == 'crypto':
        data['source'] = 'backtest'
    return data


def simulate_outcome(df: pd.DataFrame, i: int, direction: str,
                     tp1: float, sl: float, horizon: int) -> tuple[str, int]:
    """Simulasi maju: TP1 dulu atau SL dulu dalam `horizon` bar.

    Bar yang menyentuh dua-duanya dihitung SL (asumsi pesimis).
    Returns (outcome, bars_taken); outcome = 'tp1' | 'sl' | 'timeout'.
    """
    end = min(i + 1 + horizon, len(df))
    for j in range(i + 1, end):
        bar = df.iloc[j]
        if direction == 'BUY':
            if bar['Low'] <= sl:
                return 'sl', j - i
            if bar['High'] >= tp1:
                return 'tp1', j - i
        else:  # SELL
            if bar['High'] >= sl:
                return 'sl', j - i
            if bar['Low'] <= tp1:
                return 'tp1', j - i
    return 'timeout', end - (i + 1)


def _exit_fill_price(stop_level: float, close: float, is_short: bool) -> float:
    """Harga isi exit SL - realistic, sama seperti bot live.

    Bot live menutup posisi di harga yang terlihat saat polling, bukan
    di level SL. Kalau bar ditutup di sisi yang lebih buruk dari stop,
    harga itu yang dilihat bot - jadi exit dicatat di harga close
    (lebih buruk dari stop). Kalau bar ditutup di sisi yang lebih baik,
    asumsikan exit terjadi tepat di level stop (konservatif).

    Tanpa ini, backtest selalu mencatat breakeven sebagai 0,00%
    padahal bot live jarang sekali menutup persis di harga entry.
    """
    if is_short:
        return close if close > stop_level else stop_level
    return close if close < stop_level else stop_level


def simulate_exit(df: pd.DataFrame, i: int, direction: str,
                  entry: float, tp1: float, tp2: float, tp3: float,
                  sl: float, atr: float, horizon: int,
                  manage_exit: bool,
                  trailing: bool = True) -> tuple[str, float, int]:
    """Simulasi keluar seperti bot live: posisi ditahan sampai TP3/SL/timeout.

    Bot tidak menutup posisi di TP1 - dia cuma memberi tahu, lalu SL
    digeser ke breakeven. Jadi model 'tp1' (keluar di TP1) tidak
    menggambarkan produksi. Model ini yang dipakai untuk mengukur dampak
    aturan keluar.

    `manage_exit` menyalakan aturan SL bergerak:
    - TP1 kena -> SL ke harga entry (breakeven)
    - TP2 kena -> SL trailing (minimal di level TP1)

    Bar yang menyentuh SL dan TP sekaligus dihitung SL dulu (pesimis).
    SL trailing yang baru dibuat di bar yang sama tidak dievaluasi di bar
    itu juga (SL hanya diperiksa sebelum TP pada bar tersebut).

    Returns (exit_reason, exit_price, bars_held); exit_reason =
    'tp3' | 'sl' | 'beakeven' | 'trailing' | 'timeout'.
    """
    end = min(i + 1 + horizon, len(df))
    is_short = direction == 'SELL'
    sl_level = float(sl)
    tp1_hit = False
    tp2_hit = False

    for j in range(i + 1, end):
        bar = df.iloc[j]
        high = float(bar['High'])
        low = float(bar['Low'])
        close = float(bar['Close'])

        # SL dicek lebih dulu (asumsi pesimis, sama seperti bot live).
        if sl_level:
            hit_sl = high >= sl_level if is_short else low <= sl_level
            if hit_sl:
                # 'beakeven'/'trailing' cuma berlaku kalau SL benar-benar
                # digeser. Tanpa aturan keluar, SL tetap di level awal -
                # exit-nya 'sl' walau harga sempat kena TP1. Label yang
                # salah bikin lengan A/B ini sulit dibandingkan.
                if manage_exit and tp2_hit and trailing:
                    reason = 'trailing'
                elif manage_exit and tp1_hit:
                    reason = 'beakeven'
                else:
                    reason = 'sl'
                return reason, _exit_fill_price(sl_level, close, is_short), j - i

        if not tp1_hit:
            hit = low <= tp1 if is_short else high >= tp1
            if hit:
                tp1_hit = True
                if manage_exit:
                    sl_level = update_sl(sl_level, entry, direction,
                                         {'tp1': True, 'tp2': False},
                                         close, atr, tp1=tp1,
                                         trailing=trailing)

        if not tp2_hit:
            hit = low <= tp2 if is_short else high >= tp2
            if hit:
                tp2_hit = True
                if manage_exit:
                    # Jangkar trailing pakai ekstrem bar (high untuk BUY),
                    # supaya SL mengikuti harga tertinggi yang sudah tercapai.
                    anchor = low if is_short else high
                    sl_level = update_sl(sl_level, entry, direction,
                                         {'tp1': True, 'tp2': True},
                                         anchor, atr, tp1=tp1,
                                         trailing=trailing)

        hit3 = low <= tp3 if is_short else high >= tp3
        if hit3:
            return 'tp3', float(tp3), j - i

    last_close = float(df.iloc[end - 1]['Close'])
    return 'timeout', last_close, end - (i + 1)


def simulate_ladder(df: pd.DataFrame, i: int, direction: str,
                    entry: float, tp1: float, tp2: float, tp3: float,
                    sl: float, atr: float, horizon: int,
                    manage_exit: bool,
                    trailing: bool = True) -> tuple[str, float, float, int]:
    """Simulasi ladder: jual 1/3 di TP1, 1/3 di TP2, sisanya di TP3/SL.

    Bot live TIDAK pernah menyuruh partial close - dia hanya memberi tahu
    TP1/TP2 lalu menahan posisi sampai TP3/SL. Jadi model ini bukan
    gambaran bot; model 'signal' (tahan 100% sampai TP3/SL) yang paling
    sesuai. Ladder dipakai sebagai perbandingan A/B.

    `manage_exit` menyalakan SL bergerak (breakeven setelah TP1, trailing
    setelah TP2) - bedanya dengan model tanpa aturan keluar inilah yang
    diukur.

    Returns (exit_reason, realized_return, r_multiple, bars_held);
    realized_return dalam satuan harga (bukan persen).
    """
    end = min(i + 1 + horizon, len(df))
    is_short = direction == 'SELL'
    sl_level = float(sl)
    risk = abs(entry - float(sl))
    tp1_hit = False
    tp2_hit = False
    remaining = 1.0
    realized = 0.0

    def ret(price: float) -> float:
        return (price - entry) if not is_short else (entry - price)

    def r_mult(value: float) -> float:
        return value / risk if risk else 0.0

    for j in range(i + 1, end):
        bar = df.iloc[j]
        high = float(bar['High'])
        low = float(bar['Low'])
        close = float(bar['Close'])

        if remaining > 0 and sl_level:
            hit_sl = high >= sl_level if is_short else low <= sl_level
            if hit_sl:
                realized += remaining * ret(_exit_fill_price(sl_level, close, is_short))
                # Lihat catatan di simulate_exit: 'beakeven'/'trailing' cuma
                # berlaku kalau SL benar-benar digeser (manage_exit=True).
                if manage_exit and tp2_hit and trailing:
                    reason = 'trailing'
                elif manage_exit and tp1_hit:
                    reason = 'beakeven'
                else:
                    reason = 'sl'
                return reason, realized, r_mult(realized), j - i

        if not tp1_hit and (low <= tp1 if is_short else high >= tp1):
            tp1_hit = True
            realized += (1 / 3) * ret(tp1)
            remaining -= (1 / 3)
            if manage_exit:
                sl_level = update_sl(sl_level, entry, direction,
                                     {'tp1': True, 'tp2': False},
                                     close, atr, tp1=tp1,
                                     trailing=trailing)

        if not tp2_hit and (low <= tp2 if is_short else high >= tp2):
            tp2_hit = True
            realized += (1 / 3) * ret(tp2)
            remaining -= (1 / 3)
            if manage_exit:
                anchor = low if is_short else high
                sl_level = update_sl(sl_level, entry, direction,
                                     {'tp1': True, 'tp2': True},
                                     anchor, atr, tp1=tp1,
                                     trailing=trailing)

        if (low <= tp3) if is_short else (high >= tp3):
            realized += remaining * ret(tp3)
            remaining = 0.0
            return 'tp3', realized, r_mult(realized), j - i

    realized += remaining * ret(float(df.iloc[end - 1]['Close']))
    return 'timeout', realized, r_mult(realized), end - (i + 1)


def simulate_chandelier(df: pd.DataFrame, i: int, direction: str,
                        entry: float, atr: float, stop_atr: float,
                        trail_atr: float, horizon: int) -> tuple[float, int, str]:
    """Exit trailing chandelier: stop mengikuti ekstrem sejak entry.

    Stop = (ekstrem sejak entry) -/+ trail_atr x ATR, tapi tidak boleh lebih
    longgar dari stop awal (entry -/+ stop_atr x ATR). Bar yang menyentuh stop
    diisi di harga close kalau lebih buruk dari level stop (konservatif,
    sama seperti _exit_fill_price).

    Returns (exit_price, bars_held, exit_reason).
    """
    end = min(i + 1 + horizon, len(df))
    is_short = direction == 'SELL'
    best = entry
    sl_level = entry - stop_atr * atr if not is_short else entry + stop_atr * atr

    for j in range(i + 1, end):
        bar = df.iloc[j]
        high = float(bar['High'])
        low = float(bar['Low'])
        close = float(bar['Close'])

        if is_short:
            best = min(best, low)
            trail = best + trail_atr * atr
            sl_level = min(sl_level, trail)   # stop short turun (lebih ketat)
            if high >= sl_level:
                return _exit_fill_price(sl_level, close, is_short), j - i, 'trail'
        else:
            best = max(best, high)
            trail = best - trail_atr * atr
            sl_level = max(sl_level, trail)   # stop long naik (lebih ketat)
            if low <= sl_level:
                return _exit_fill_price(sl_level, close, is_short), j - i, 'trail'

    return float(df.iloc[end - 1]['Close']), end - (i + 1), 'timeout'


def collect_signals(df: pd.DataFrame, market: str = 'stock',
                    timeframe: str = '60',
                    features: Optional[Dict[str, bool]] = None
                    ) -> List[Dict[str, Any]]:
    """Jalankan mesin sinyal bar demi bar; kumpulkan kandidat mentah.

    Dipisah dari simulasi exit supaya matriks eksperimen (filter berbeda,
    model exit berbeda) tidak perlu menjalankan ulang mesin sinyal - itu
    bagian paling mahal. Cooldown, gerbang, dan simulasi exit diterapkan
    di run_backtest.

    features: flag mesin yang di-set selama backtest lalu dikembalikan ke
    semula (untuk A/B - lihat set_features di signal_service).
    """
    if market == 'crypto':
        engine = SignalService.generate_crypto_signal
    else:
        engine = SignalService.generate_stock_signal

    saved = None
    if features:
        saved = set_features(**features)

    signals: List[Dict[str, Any]] = []
    try:
        for i in range(WARMUP_BARS, len(df) - 1):
            data = build_data_at(df, i, market, timeframe)
            if data is None:
                continue
            s = engine(data)
            signal = s.get('signal')
            if signal not in ('BUY', 'SELL', 'REVERSAL'):
                continue
            if not s.get('tp1') or not s.get('sl'):
                continue
            # REVERSAL = setup rebound (long). Arah trade-nya BUY, tapi
            # jenis sinyalnya tetap disimpan supaya bisa diukur terpisah.
            direction = 'SELL' if signal == 'SELL' else 'BUY'
            signals.append({
                'bar': i,
                'signal': direction,
                'signal_type': signal,
                'quality': s.get('quality', 'WEAK'),
                'buy_score': s.get('buy_score', 0),
                'sell_score': s.get('sell_score', 0),
                'htf_trend': data.get('htf_trend'),
                'regime': s.get('regime', 'none'),
                'price': float(data['price']),
                'atr': float(data.get('atr') or 0),
                'tp1': float(s['tp1']),
                'tp2': float(s['tp2']),
                'tp3': float(s['tp3']),
                'sl': float(s['sl']),
                # Momentum 10 bar (persen) - untuk mengukur "menangkap
                # pisau jatuh": sinyal BUY saat harga sedang turun hard.
                'mom_10': _momentum_at(df, i, 10),
                'rsi': _rsi_at(df, i),
                'adx': _adx_at(df, i),
            })
    finally:
        if saved:
            set_features(**saved)
    return signals


def run_backtest(df: pd.DataFrame, market: str = 'stock', timeframe: str = '60',
                 horizon: int = 40, cooldown_bars: int = 12,
                 features: Optional[Dict[str, bool]] = None,
                 exit_model: str = 'tp1',
                 min_quality: Optional[str] = None,
                 long_only: bool = False,
                 htf_align: Optional[str] = None,
                 max_sl_pct: Optional[float] = None,
                 momentum_guard: Optional[float] = None,
                 signal_types: Optional[List[str]] = None,
                 trend_gate: bool = False,
                 signals: Optional[List[Dict[str, Any]]] = None,
                 manage_exit: Optional[bool] = None,
                 trailing: bool = True,
                 allow_overlapping: bool = False,
                 fill: str = 'next_open'
                 ) -> List[Dict[str, Any]]:
    """Jalankan mesin sinyal bar demi bar; kembalikan daftar trade.

    features: flag mesin yang di-set selama backtest lalu dikembalikan ke
    semula (untuk A/B - lihat set_features di signal_service).

    manage_exit: hidup/matikan aturan SL bergerak (breakeven setelah TP1,
    trailing setelah TP2). Kalau None, diambil dari `features` kalau ada,
    else dari FEATURES['exit_mgmt'].

    trailing: kalau False, trailing stop setelah TP2 dimatikan - SL tetap
    terkunci di harga entry (profit aman) tapi winner tidak dipotong.
    Berlaku hanya kalau manage_exit aktif.

    PENTING: nilainya harus sudah diketahui SEBELUM collect_signals()
    dipanggil. collect_signals() mengembalikan flag fitur ke nilai semula
    di blok finally-nya, jadi kalau manage_exit dibaca dari FEATURES
    SESUDAH itu, kedua lengan A/B dapat nilai yang sama dan
    perbandingannya jadi no-op (hasil kedua lengan identik).

    min_quality / long_only / htf_align: gerbang sinyal - sinyal yang tidak
    lolos dilewati SEBELUM pembukuan cooldown, meniru bot live yang tidak
    mengirimnya (sinyal tersembunyi tidak boleh menelan slot cooldown
    sinyal yang lolos).

    htf_align: 'with' = hanya boleh BUY kalau tren HTF 'up' dan SELL kalau
    'down'; 'counter' = sebaliknya (BUY saat tren turun = beli dip, SELL
    saat tren naik = jual rally). Filter keras arah trend, bukan sekadar
    bonus skor.

    max_sl_pct: batas jarak SL dari entry (persen). SL yang lebih jauh
    dicapit ke batas ini, jadi risiko per trade ada plafonnya.

    momentum_guard: ambang momentum 10 bar (persen). BUY dilewati kalau
    harga turun lebih dari ambang itu (jangan menangkap pisau jatuh),
    SELL dilewati kalau harga naik lebih dari ambang itu.

    signal_types: jenis sinyal yang boleh dipakai (BUY/SELL/REVERSAL).
    Kalau None, semua jenis dipakai.

    trend_gate: pakai aturan gerbang tren yang sama dengan mesin live
    (utils/strategy.passes_trend_gate), jadi angka di SPEC 3.1.2 bisa
    direproduksi persis. Kalau True, htf_align/signal_types yang lain
    diabaikan - aturan yang diukur tinggal satu.

    signals: kandidat dari collect_signals - kalau sudah dikumpulkan, mesin
    sinyal tidak dijalankan lagi (hemat waktu untuk eksperimen).

    exit_model:
    - 'tp1'    : keluar penuh di TP1 atau SL (model lama, tidak dipakai
                 untuk mengukur aturan keluar).
    - 'signal' : ditahan sampai TP3/SL/timeout, seperti bot live.
    - 'ladder' : jual 1/3 di TP1, 1/3 di TP2, sisanya di TP3/SL. Bot live
                 tidak pernah partial close, jadi model ini perbandingan
                 saja - bukan gambaran bot.
    """
    # manage_exit harus ditangkap di sini, sebelum collect_signals()
    # mengembalikan flag fitur ke nilai semula (lihat docstring).
    if manage_exit is None:
        manage_exit = (features.get('exit_mgmt', FEATURES['exit_mgmt'])
                       if features else FEATURES['exit_mgmt'])

    if signals is None:
        signals = collect_signals(df, market, timeframe, features)

    trades: List[Dict[str, Any]] = []
    last_fire: Dict[str, int] = {}  # direction -> bar index terakhir sinyal
    # Bar terakhir posisi yang masih hidup. Bot live cuma punya satu posisi
    # per aset: sinyal baru untuk aset yang sama akan mengganti posisi
    # lamanya ditutup), bukan ditumpuk. Dulu harness cuma pakai cooldown
    # (12 bar) sementara horizon 40 bar - jadi sampai 4 posisi tumpang
    # tindih untuk satu ticker, semuanya mengikuti harga yang sama.
    # Expectancy per trade jadi overweight (trade-nya saling
    # berkorelasi sempurna) dan total PnL bukan kurva ekuitas.
    position_open_until = -1
    for sig in signals:
        i = sig['bar']
        direction = sig['signal']
        price = sig['price']
        sl = sig['sl']
        if signal_types and sig.get('signal_type', direction) not in signal_types:
            continue
        if long_only and direction != 'BUY':
            continue
        if min_quality and QUALITY_RANK.get(sig['quality'], 0) \
                < QUALITY_RANK[min_quality]:
            continue
        if trend_gate:
            # Aturan yang sama dengan mesin live (utils/strategy). Sumber
            # data 'yahoo' dan jumlah bar = seri yang dipakai di sini,
            # jadi definisi trennya sama dengan yang diukur.
            if not passes_trend_gate(direction, sig.get('htf_trend'), timeframe,
                                     source='yahoo', candles=len(df)):
                continue
        elif htf_align:
            trend = sig.get('htf_trend')
            if htf_align == 'counter':
                # Melawan tren HTF: BUY hanya kalau tren turun (beli dip),
                # SELL hanya kalau tren naik (jual rally).
                if direction == 'BUY' and trend != 'down':
                    continue
                if direction == 'SELL' and trend != 'up':
                    continue
            else:
                if direction == 'BUY' and trend != 'up':
                    continue
                if direction == 'SELL' and trend != 'down':
                    continue
        if max_sl_pct:
            cap = price * (1 - max_sl_pct / 100) if direction == 'BUY' \
                else price * (1 + max_sl_pct / 100)
            sl = max(sl, cap) if direction == 'BUY' else min(sl, cap)
        if momentum_guard:
            # Penjaga momentum: jangan ambil sinyal BUY saat harga
            # sedang turun/lejang (menangkap pisau jatuh), dan jangan
            # SELL saat harga sedang terbang. Momentum = perubahan harga
            # 10 bar terakhir.
            mom = sig.get('mom_10')
            if mom is not None:
                if direction == 'BUY' and mom < -momentum_guard:
                    continue
                if direction == 'SELL' and mom > momentum_guard:
                    continue

        # Posisi sebelumnya masih hidup? Kalau iya, sinyal ini diabaikan -
        # bot live tidak membuka posisi kedua untuk aset yang sama.
        #
        # Dicek SEBELUM cooldown, sama seperti filter yang lain: sinyal yang
        # diabaikan tidak boleh menelan slot cooldown. Kalau tidak, sinyal
        # berikutnya (yang sebenarnya boleh diambil) ikut terblokir cooldown
        # dan jumlah trade-nya jadi terlalu sedikit.
        if not allow_overlapping and i < position_open_until:
            continue

        if i - last_fire.get(direction, -9999) < cooldown_bars:
            continue
        last_fire[direction] = i

        # Harga isi (fill). Sinyal dihitung dari data bar i, jadi close bar i
        # baru diketahui setelah bar itu selesai - user menerima notifikasi
        # setelah itu dan mengisi di bar BERIKUTNYA. Mengisi di close bar i
        # itu asumsi yang tak mungkin terjadi dan terlalu optimistic.
        #
        # Default: isi di OPEN bar i+1. Jarak TP/SL (dihitung dari ATR)
        # tetap sama, cuma dipindah mengikuti harga isi sebenarnya.
        tp1 = sig['tp1']
        tp2 = sig['tp2']
        tp3 = sig['tp3']
        if fill == 'next_open' and i + 1 < len(df):
            fill_price = float(df['Open'].iloc[i + 1])
            shift = fill_price - price
            price = fill_price
            tp1 += shift
            tp2 += shift
            tp3 += shift
            sl += shift

        m = get_tPSL_multipliers(timeframe)
        tp1_ret = (tp1 - price) / price * 100
        if direction == 'SELL':
            tp1_ret = -tp1_ret
        sl_ret = (sl - price) / price * 100
        if direction == 'SELL':
            sl_ret = -sl_ret

        trade: Dict[str, Any] = {
            'bar': i,
            # Harga isi sebenarnya (bukan close bar sinyal),
            # dicatat biar gap-nya kelihatan.
            'entry_price': price,
            'signal': direction,
            'signal_type': sig.get('signal_type', direction),
            'quality': sig['quality'],
            'buy_score': sig['buy_score'],
            'sell_score': sig['sell_score'],
            'htf_trend': sig.get('htf_trend'),
            'regime': sig.get('regime', 'none'),
            'tp1_ret_pct': tp1_ret,
            'sl_ret_pct': sl_ret,
            'risk_reward': abs(tp1_ret / sl_ret) if sl_ret else 0,
            'max_tp_mult': m['tp1'],
        }

        if exit_model == 'trail':
            exit_price, bars, reason = simulate_chandelier(
                df, i, direction, price, sig['atr'],
                float(sig.get('stop_atr', 2.0)), float(sig.get('trail_atr', 3.0)),
                horizon)
            risk = abs(sl - price) or sig['atr']
            if direction == 'SELL':
                r_mult = (price - exit_price) / risk
            else:
                r_mult = (exit_price - price) / risk
            trade.update({
                'outcome': reason,
                'bars': bars,
                'exit_price': exit_price,
                'r_multiple': r_mult,
                'exit_ret_pct': ((exit_price - price) / price * 100
                                 if direction == 'BUY'
                                 else (price - exit_price) / price * 100),
            })
        elif exit_model == 'signal':
            reason, exit_price, bars = simulate_exit(
                df, i, direction, price,
                tp1, tp2, tp3,
                sl, sig['atr'], horizon,
                manage_exit=manage_exit, trailing=trailing)
            risk = abs(sl - price)
            if direction == 'SELL':
                r_mult = (price - exit_price) / risk if risk else 0.0
            else:
                r_mult = (exit_price - price) / risk if risk else 0.0
            trade.update({
                'outcome': reason,
                'bars': bars,
                'exit_price': exit_price,
                'r_multiple': r_mult,
                'exit_ret_pct': ((exit_price - price) / price * 100
                                 if direction == 'BUY'
                                 else (price - exit_price) / price * 100),
            })
        elif exit_model == 'ladder':
            reason, realized, r_mult, bars = simulate_ladder(
                df, i, direction, price,
                tp1, tp2, tp3,
                sl, sig['atr'], horizon,
                manage_exit=manage_exit, trailing=trailing)
            trade.update({
                'outcome': reason,
                'bars': bars,
                'exit_price': price + realized,
                'r_multiple': r_mult,
                'exit_ret_pct': realized / price * 100,
            })
        else:
            outcome, bars = simulate_outcome(df, i, direction,
                                             tp1, sl, horizon)
            trade.update({'outcome': outcome, 'bars': bars})

        # Posisi ini tutup di bar i+bars - sinyal berikutnya baru boleh
        # diambil setelah itu (bot live cuma satu posisi per aset).
        position_open_until = i + bars
        trades.append(trade)
    return trades


def summarize(trades: List[Dict[str, Any]], fee_pct: float = 0.0) -> pd.DataFrame:
    """Rekap per sinyal & kualitas: win rate, ekspektansi neto per trade.

    Dua model exit didukung:

    - model lama ('tp1'): keluar penuh di TP1 (profit) atau SL (rugi).
      Timeout = 0.
    - model 'signal': keluar di TP3/SL/timeout seperti bot live. PnL
      diambil dari harga exit, dan expectancy juga dihitung dalam satuan R
      (1R = jarak entry ke SL awal) supaya bisa dibandingkan antar simbol
      yang punya jarak SL berbeda-beda.
    """
    if not trades:
        return pd.DataFrame()

    live_model = 'exit_ret_pct' in trades[0]

    def pnl(t: Dict[str, Any]) -> float:
        if live_model:
            return float(t.get('exit_ret_pct', 0.0)) - fee_pct
        if t['outcome'] == 'tp1':
            return float(t['tp1_ret_pct'] - fee_pct)
        if t['outcome'] == 'sl':
            return float(t['sl_ret_pct'] - fee_pct)
        return 0.0

    def is_win(t: Dict[str, Any]) -> bool:
        if live_model:
            # Trade yang masih hidup (timeout) belum diputuskan - jangan
            # masuk hitungan win/loss.
            if t['outcome'] == 'timeout':
                return False
            # Win/loss ditentukan dari hasil P/L, bukan dari jenis exit.
            # Exit breakeven/trailing bisa menutup di harga yang lebih
            # rendah dari entry (harga meloncat melewati level SL), jadi
            # jenis exit tidak boleh jadi penentu: trade yang sama bisa
            # tercatat 'sl' di satu lengan A/B dan 'beakeven' di lengan
            # lain - win rate-nya jadi tidak bisa dibandingkan.
            return float(t.get('exit_ret_pct', 0.0)) > 0
        return bool(t['outcome'] == 'tp1')

    def is_loss(t: Dict[str, Any]) -> bool:
        if live_model:
            if t['outcome'] == 'timeout':
                return False
            # Semua exit yang sudah menutup posisi masuk hitungan: yang
            # tutup di profit = win, sisanya (rugi atau impas) = loss.
            return float(t.get('exit_ret_pct', 0.0)) <= 0
        return bool(t['outcome'] == 'sl')

    rows = []
    df = pd.DataFrame(trades)
    df['pnl'] = df.apply(pnl, axis=1)
    # Kurva ekuitas majemuk: tiap trade dipakai modal penuh. 'total_pnl_%'
    # di bawah cuma menjumlahkan persen, yang jadi tidak sebanding kalau
    # jumlah tradenya beda - strategi yang lebih sering trade akan terlihat
    # lebih besar cumulasinya although tiap trade-nya lebih kecil.
    equity = 1.0
    for _pnl in df['pnl']:
        equity *= (1 + _pnl / 100.0)
    equity_pct = (equity - 1) * 100.0
    if live_model:
        df['win'] = df.apply(is_win, axis=1)
        df['loss'] = df.apply(is_loss, axis=1)
    else:
        df['win'] = df['outcome'] == 'tp1'
        df['loss'] = df['outcome'] == 'sl'

    # Kolom 'tp1'/'sl' di model lama memang apa adanya; di model live
    # isinya sudah bukan 'kena TP1' dan 'kena SL', tapi win dan loss -
    # judulnya ikut diganti supaya tidak menyesatkan.
    win_col, loss_col = ('win', 'loss') if live_model else ('tp1', 'sl')

    for (signal, quality), g in df.groupby(['signal', 'quality']):
        n = len(g)
        wins = int(g['win'].sum())
        losses = int(g['loss'].sum())
        timeouts = int((g['outcome'] == 'timeout').sum())
        decided = wins + losses
        row = {
            'signal': signal,
            'quality': quality,
            'n': n,
            win_col: f"{wins / n * 100:.0f}%",
            loss_col: f"{losses / n * 100:.0f}%",
            'timeout': f"{timeouts / n * 100:.0f}%",
            'win_rate_decided': f"{wins / decided * 100:.0f}%" if decided else '-',
            'avg_RR': f"{g['risk_reward'].mean():.2f}",
            'exp_net_%': f"{g['pnl'].mean():+.2f}",
            'total_pnl_%': f"{g['pnl'].sum():+.1f}",
            # Kurva ekuitas cuma bermakna untuk keseluruhan urutan trade,
            # bukan per kelompok - jadi di baris kelompok dikosongkan.
            'equity_%': '-',
        }
        if live_model:
            row['exp_R'] = f"{g['r_multiple'].mean():+.2f}"
        rows.append(row)
    out = pd.DataFrame(rows)
    # Total keseluruhan di baris terakhir
    wins = int(df['win'].sum())
    losses = int(df['loss'].sum())
    decided = wins + losses
    total = {
        'signal': 'TOTAL', 'quality': '-', 'n': len(df),
        win_col: f"{wins / len(df) * 100:.0f}%",
        loss_col: f"{losses / len(df) * 100:.0f}%",
        'timeout': f"{int((df['outcome'] == 'timeout').sum()) / len(df) * 100:.0f}%",
        'win_rate_decided': f"{wins / decided * 100:.0f}%" if decided else '-',
        'avg_RR': f"{df['risk_reward'].mean():.2f}",
        'exp_net_%': f"{df['pnl'].mean():+.2f}",
        'total_pnl_%': f"{df['pnl'].sum():+.1f}",
        'equity_%': f"{equity_pct:+.1f}",
    }
    if live_model:
        total['exp_R'] = f"{df['r_multiple'].mean():+.2f}"
    out.loc[len(out)] = total
    return out


def compare_features(df: pd.DataFrame, market: str = 'stock',
                     timeframe: str = '60', horizon: int = 40,
                     cooldown_bars: int = 12,
                     fee_pct: float = 0.0,
                     allow_overlapping: bool = False,
                     fill: str = 'next_open') -> Dict[str, Any]:
    """A/B: jalankan mesin klasik (semua fitur v2 mati) vs mesin v2.

    Returns dict: rekap ter-whittle {'classic', 'v2'} dan trade mentah
    {'classic_trades', 'v2_trades'}.
    """
    classic_flags = {k: False for k in (
        'htf_trend', 'sr_tpsl', 'vol_gate', 'degraded_cap', 'vwap_crypto',
        'regime_gate', 'exit_mgmt')}
    classic_trades = run_backtest(df, market, timeframe, horizon, cooldown_bars,
                                  features=classic_flags,
                                  allow_overlapping=allow_overlapping,
                                  fill=fill)
    v2_trades = run_backtest(df, market, timeframe, horizon, cooldown_bars,
                             features=None,
                             allow_overlapping=allow_overlapping, fill=fill)
    return {
        'classic': summarize(classic_trades, fee_pct),
        'v2': summarize(v2_trades, fee_pct),
        'classic_trades': classic_trades,
        'v2_trades': v2_trades,
    }


def compare_regime_gate(df: pd.DataFrame, market: str = 'stock',
                         timeframe: str = '60', horizon: int = 40,
                         cooldown_bars: int = 12,
                         fee_pct: float = 0.0,
                         allow_overlapping: bool = False,
                         fill: str = 'next_open') -> Dict[str, Any]:
    """A/B regime gate (ADX): aturan trend/range aktif vs tidak.

    Pakai model exit 'tp1' supaya win rate-nya bisa dibandingkan langsung
    dengan angka yang sudah pernah dilaporkan (klasik vs v2).
    """
    off = run_backtest(df, market, timeframe, horizon, cooldown_bars,
                       features={'regime_gate': False},
                       allow_overlapping=allow_overlapping, fill=fill)
    on = run_backtest(df, market, timeframe, horizon, cooldown_bars,
                      features={'regime_gate': True},
                      allow_overlapping=allow_overlapping, fill=fill)
    return {
        'tanpa_regime': summarize(off, fee_pct),
        'dengan_regime': summarize(on, fee_pct),
        'trades_off': off,
        'trades_on': on,
    }


def compare_exit_mgmt(df: pd.DataFrame, market: str = 'stock',
                      timeframe: str = '60', horizon: int = 40,
                      cooldown_bars: int = 12,
                      fee_pct: float = 0.0,
                      exit_model: str = 'ladder',
                      allow_overlapping: bool = False,
                      fill: str = 'next_open') -> Dict[str, Any]:
    """A/B aturan keluar: SL diam vs SL bergerak (breakeven + trailing).

    Dua lengan memakai model exit yang sama (ladder: partial profit di
    TP1/TP2), jadi bedanya murni dari aturan SL - bukan dari sinyal entry.

    manage_exit diteruskan eksplisit ke run_backtest. Kalau hanya mengandalkan
    features={'exit_mgmt': ...}, nilainya sudah dikembalikan ke semula oleh
    collect_signals() sebelum simulasi exit jalan - jadi kedua lengan dapat
    nilai yang sama dan hasilnya identik (A/B jadi no-op).
    """
    off = run_backtest(df, market, timeframe, horizon, cooldown_bars,
                       features={'exit_mgmt': False}, exit_model=exit_model,
                       manage_exit=False,
                       allow_overlapping=allow_overlapping, fill=fill)
    on = run_backtest(df, market, timeframe, horizon, cooldown_bars,
                      features={'exit_mgmt': True}, exit_model=exit_model,
                      manage_exit=True,
                      allow_overlapping=allow_overlapping, fill=fill)
    return {
        'tanpa_exit_mgmt': summarize(off, fee_pct),
        'dengan_exit_mgmt': summarize(on, fee_pct),
        'trades_off': off,
        'trades_on': on,
    }


def compare_exit_variants(df: pd.DataFrame, market: str = 'stock',
                          timeframe: str = '60', horizon: int = 40,
                          cooldown_bars: int = 12,
                          fee_pct: float = 0.0,
                          exit_model: str = 'signal',
                          allow_overlapping: bool = False,
                          fill: str = 'next_open',
                          signals: Optional[List[Dict[str, Any]]] = None
                          ) -> Dict[str, Any]:
    """A/B/C aturan keluar: SL diam vs SL bergerak vs breakeven-saja.

    - 'diam'      : SL tidak pernah digeser.
    - 'bergerak'  : breakeven setelah TP1 + trailing stop setelah TP2.
    - 'breakeven' : breakeven setelah TP1, tapi TIDAK pernah trailing
                    (profit terkunci, winner tidak dipotong).

    Ketiga lengan memakai model exit, horizon, cooldown dan fee yang sama,
    jadi bedanya murni dari aturan SL. Perbandingan ini yang dipakai untuk
    memutuskan default FEATURES['exit_trailing'] (docs/SPEC.md 3.1.1).
    """
    diam = run_backtest(df, market, timeframe, horizon, cooldown_bars,
                        features={'exit_mgmt': False}, exit_model=exit_model,
                        manage_exit=False, signals=signals,
                        allow_overlapping=allow_overlapping, fill=fill)
    bergerak = run_backtest(df, market, timeframe, horizon, cooldown_bars,
                            features={'exit_mgmt': True}, exit_model=exit_model,
                            manage_exit=True, trailing=True, signals=signals,
                            allow_overlapping=allow_overlapping, fill=fill)
    breakeven = run_backtest(df, market, timeframe, horizon, cooldown_bars,
                             features={'exit_mgmt': True}, exit_model=exit_model,
                             manage_exit=True, trailing=False, signals=signals,
                             allow_overlapping=allow_overlapping, fill=fill)
    return {
        'sl_diam': summarize(diam, fee_pct),
        'sl_bergerak': summarize(bergerak, fee_pct),
        'breakeven_saja': summarize(breakeven, fee_pct),
        'trades_diam': diam,
        'trades_bergerak': bergerak,
        'trades_breakeven': breakeven,
    }


def compare_gate(df: pd.DataFrame, market: str = 'stock',
                 timeframe: str = '60', horizon: int = 40,
                 cooldown_bars: int = 12,
                 fee_pct: float = 0.0,
                 exit_model: str = 'ladder',
                 min_quality: str = 'STRONG',
                 long_only: bool = True,
                 htf_align: Optional[str] = None,
                 max_sl_pct: Optional[float] = None,
                 allow_overlapping: bool = False,
                 fill: str = 'next_open') -> Dict[str, Any]:
    """A/B gerbang sinyal: semua sinyal vs hanya yang lolos gerbang.

    Lengan 'semua' = bot seperti sekarang (kirim semua kandidat).
    Lengan 'gerbang' = hanya sinyal >= min_quality (dan BUY saja kalau
    long_only, dan hanya searah tren HTF kalau htf_align) yang dikirim.
    Model exit sama di dua lengan, jadi bedanya murni dari seleksi entry.

    max_sl_pct ikut diteruskan ke kedua lengan - batas jarak SL harus
    sama supaya yang dibandingkan cuma seleksi entry-nya.
    """
    semua = run_backtest(df, market, timeframe, horizon, cooldown_bars,
                         exit_model=exit_model, max_sl_pct=max_sl_pct,
                         allow_overlapping=allow_overlapping, fill=fill)
    gerbang = run_backtest(df, market, timeframe, horizon, cooldown_bars,
                           exit_model=exit_model,
                           min_quality=min_quality, long_only=long_only,
                           htf_align=htf_align, max_sl_pct=max_sl_pct,
                           allow_overlapping=allow_overlapping, fill=fill)
    return {
        'semua': summarize(semua, fee_pct),
        'gerbang': summarize(gerbang, fee_pct),
        'trades_semua': semua,
        'trades_gerbang': gerbang,
    }
