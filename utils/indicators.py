"""
Technical indicators calculation module.
"""
import logging
import pandas as pd
import numpy as np

logger = logging.getLogger(__name__)


def calculate_rsi(prices, period=14):
    """Calculate RSI (Relative Strength Index) using Wilder's smoothing.

    Wilder's exponential smoothing (alpha = 1/period) adalah standar industri;
    simple rolling mean (Cutler's RSI) yang lama lebih bergolak karena satu
    candle besar masuk/keluar window langsung menggeser nilainya.
    """
    delta = prices.diff()
    gain = delta.where(delta > 0, 0.0).ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    loss = (-delta.where(delta < 0, 0.0)).ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = gain / loss
    return 100 - (100 / (1 + rs))


def calculate_htf_trend(close, fast=50, slow=100, deadband_pct=0.15):
    """Arah trend besar dari satu seri harga (proxy multi-timeframe).

    Membandingkan MA cepat vs MA lambat pada data yang sudah ada - tanpa
    request tambahan. 'flat' dipakai kalau datanya belum cukup atau selisihnya
    masuk deadband, supaya sinyal tidak dibolak-balikkan oleh perbedaan MA
    yang tipis.
    """
    try:
        if len(close) < slow:
            return 'flat'
        ma_fast = close.rolling(fast).mean().iloc[-1]
        ma_slow = close.rolling(slow).mean().iloc[-1]
        if pd.isna(ma_fast) or pd.isna(ma_slow):
            return 'flat'
        diff_pct = (ma_fast - ma_slow) / float(close.iloc[-1]) * 100
        if diff_pct > deadband_pct:
            return 'up'
        if diff_pct < -deadband_pct:
            return 'down'
        return 'flat'
    except Exception:
        return 'flat'


def calculate_macd(prices, fast=12, slow=26, signal=9):
    """Calculate MACD indicator"""
    ema_fast = prices.ewm(span=fast, adjust=False).mean()
    ema_slow = prices.ewm(span=slow, adjust=False).mean()
    macd_line = ema_fast - ema_slow
    signal_line = macd_line.ewm(span=signal, adjust=False).mean()
    histogram = macd_line - signal_line
    return {
        'macd': macd_line,
        'signal': signal_line,
        'histogram': histogram
    }


def calculate_bollinger_bands(prices, period=20, std_dev=2):
    """Calculate Bollinger Bands"""
    middle = prices.rolling(period).mean()
    std = prices.rolling(period).std()
    upper = middle + (std * std_dev)
    lower = middle - (std * std_dev)
    return {
        'upper': upper,
        'middle': middle,
        'lower': lower
    }


def calculate_volume_metrics(volume, period=20):
    """Calculate volume metrics - volume ratio vs average"""
    volume_ma = volume.rolling(period).mean()
    current_volume = volume.iloc[-1]
    avg_volume = volume_ma.iloc[-1] if not volume_ma.empty else 1
    ratio = current_volume / avg_volume if avg_volume > 0 else 1
    return {
        'ma': volume_ma,
        'ratio': ratio,
        'is_spike': ratio > 1.5
    }


def calculate_vwap(high, low, close, volume, period=14):
    """Calculate VWAP (Volume Weighted Average Price)"""
    typical_price = (high + low + close) / 3
    cumulative_tp_vol = (typical_price * volume).rolling(period).sum()
    cumulative_vol = volume.rolling(period).sum()
    vwap = cumulative_tp_vol / cumulative_vol
    current_vwap = vwap.iloc[-1] if not vwap.empty else close.iloc[-1]
    return {
        'vwap': vwap,
        'current': current_vwap,
        'above': close.iloc[-1] > current_vwap if not close.empty else True
    }


def calculate_stochastic(high, low, close, k_period=14, d_period=3):
    """Calculate Stochastic Oscillator (%K and %D)"""
    lowest_low = low.rolling(k_period).min()
    highest_high = high.rolling(k_period).max()
    # Avoid divide-by-zero when high == low (all prices equal in window)
    range_hl = (highest_high - lowest_low).replace(0, 1)
    k = 100 * ((close - lowest_low) / range_hl)
    d = k.rolling(d_period).mean()
    current_k = k.iloc[-1] if not k.empty else 50
    current_d = d.iloc[-1] if not d.empty else 50
    return {
        'k': k,
        'd': d,
        'k_current': current_k,
        'd_current': current_d,
        'oversold': current_k < 20,
        'overbought': current_k > 80,
        'bullish_cross': (k.iloc[-2] < d.iloc[-2]) and (k.iloc[-1] > d.iloc[-1]),
        'bearish_cross': (k.iloc[-2] > d.iloc[-2]) and (k.iloc[-1] < d.iloc[-1])
    }


def calculate_adx(high, low, close, period=14):
    """Calculate ADX (Average Directional Index)"""
    plus_dm = high.diff()
    minus_dm = -low.diff()
    plus_dm[plus_dm < 0] = 0
    minus_dm[minus_dm < 0] = 0

    tr = np.maximum(high - low, np.maximum(abs(high - close.shift(1)), abs(low - close.shift(1))))
    atr = tr.rolling(period).mean()

    plus_di = 100 * (plus_dm.rolling(period).mean() / atr)
    minus_di = 100 * (minus_dm.rolling(period).mean() / atr)

    # Avoid divide-by-zero when both +DI and -DI are 0 (no directional movement)
    di_sum = (plus_di + minus_di).replace(0, 1)
    dx = 100 * abs(plus_di - minus_di) / di_sum
    adx = dx.rolling(period).mean()

    current_adx = adx.iloc[-1] if not adx.empty else 25
    current_plus_di = plus_di.iloc[-1] if not plus_di.empty else 25
    current_minus_di = minus_di.iloc[-1] if not minus_di.empty else 25

    return {
        'adx': adx,
        'plus_di': plus_di,
        'minus_di': minus_di,
        'adx_current': current_adx,
        'plus_di_current': current_plus_di,
        'minus_di_current': current_minus_di,
        'strong_trend': current_adx > 25,
        'bullish': current_plus_di > current_minus_di,
        'bearish': current_minus_di > current_plus_di
    }


def calculate_ichimoku(high, low, close, period=9, period2=26, period3=52):
    """Calculate Ichimoku Cloud components"""
    tenkan = (high.rolling(period).max() + low.rolling(period).min()) / 2
    kijun = (high.rolling(period2).max() + low.rolling(period2).min()) / 2
    senkou_a = ((tenkan + kijun) / 2).shift(period2)
    senkou_b = ((high.rolling(period3).max() + low.rolling(period3).min()) / 2).shift(period2)
    chikou = close.shift(-period2)

    current_tenkan = tenkan.iloc[-1] if not tenkan.empty else close.iloc[-1]
    current_kijun = kijun.iloc[-1] if not kijun.empty else close.iloc[-1]
    current_senkou_a = senkou_a.iloc[-1] if not senkou_a.empty else close.iloc[-1]
    current_senkou_b = senkou_b.iloc[-1] if not senkou_b.empty else close.iloc[-1]

    price = close.iloc[-1]
    cloud_above = price > max(current_senkou_a, current_senkou_b)
    cloud_below = price < min(current_senkou_a, current_senkou_b)

    return {
        'tenkan': tenkan,
        'kijun': kijun,
        'senkou_a': senkou_a,
        'senkou_b': senkou_b,
        'chikou': chikou,
        'tenkan_current': current_tenkan,
        'kijun_current': current_kijun,
        'senkou_a_current': current_senkou_a,
        'senkou_b_current': current_senkou_b,
        'tenkan_above_kijun': current_tenkan > current_kijun,
        'tenkan_below_kijun': current_tenkan < current_kijun,
        'cloud_above': cloud_above,
        'cloud_below': cloud_below,
        'bullish_cloud': cloud_above and current_tenkan > current_kijun,
        'bearish_cloud': cloud_below and current_tenkan < current_kijun
    }


def calculate_fibonacci_retracement(high, low, period=50):
    """Calculate Fibonacci retracement levels with S/R zones"""
    highest = high.rolling(period).max().iloc[-1]
    lowest = low.rolling(period).min().iloc[-1]
    diff = highest - lowest

    levels = {
        '0.0': lowest,
        '23.6': lowest + (diff * 0.236),
        '38.2': lowest + (diff * 0.382),
        '50.0': lowest + (diff * 0.500),
        '61.8': lowest + (diff * 0.618),
        '78.6': lowest + (diff * 0.786),
        '100.0': highest
    }

    # Determine key S/R levels
    # Titik acuan = tengah rentang bar terakhir. Versi lama menjumlahkan
    # `low` dua kali ((H+L+L)/3) sehingga bias ke bawah dan S/R bisa salah
    # urutan terhadap harga sekarang. Fungsi ini tidak menerima Close,
    # jadi midpoint High/Low adalah aproksimasi yang benar.
    current_price = (high.iloc[-1] + low.iloc[-1]) / 2
    support = None
    resistance = None

    for level_name in ['23.6', '38.2', '50.0', '61.8', '78.6']:
        level_price = levels[level_name]
        if level_price < current_price:
            support = level_price
        elif level_price > current_price and resistance is None:
            resistance = level_price

    return {
        'high': highest,
        'low': lowest,
        'levels': levels,
        'key_support': support,
        'key_resistance': resistance,
        'support_zone': (lowest, lowest + diff * 0.236),
        'resistance_zone': (highest - diff * 0.236, highest)
    }


def calculate_pivot_points(high, low, close, period='daily'):
    """
    Calculate Pivot Points with Support and Resistance levels.
    Methods: Standard, Fibonacci, Woodie
    """
    # Get last values if input is Series
    h = high.iloc[-1] if hasattr(high, 'iloc') else high
    l = low.iloc[-1] if hasattr(low, 'iloc') else low
    c = close.iloc[-1] if hasattr(close, 'iloc') else close

    # Standard Pivot Point
    pp = (h + l + c) / 3

    # Support levels
    s1 = (2 * pp) - h
    s2 = pp - (h - l)
    s3 = l - 2 * (h - pp)

    # Resistance levels
    r1 = (2 * pp) - l
    r2 = pp + (h - l)
    r3 = h + 2 * (pp - l)

    # Fibonacci levels
    fib_r1 = pp + (h - l) * 0.382
    fib_r2 = pp + (h - l) * 0.618
    fib_s1 = pp - (h - l) * 0.382
    fib_s2 = pp - (h - l) * 0.618

    # Woodie Pivot
    woodie_pp = (h + l + 2 * c) / 4
    woodie_r1 = 2 * woodie_pp - l
    woodie_r2 = woodie_pp + (h - l)
    woodie_s1 = 2 * woodie_pp - h
    woodie_s2 = woodie_pp - (h - l)

    return {
        'pp': pp,
        's1': s1, 's2': s2, 's3': s3,
        'r1': r1, 'r2': r2, 'r3': r3,
        'fib_s1': fib_s1, 'fib_s2': fib_s2,
        'fib_r1': fib_r1, 'fib_r2': fib_r2,
        'woodie_pp': woodie_pp,
        'woodie_r1': woodie_r1, 'woodie_r2': woodie_r2,
        'woodie_s1': woodie_s1, 'woodie_s2': woodie_s2,
    }


def calculate_volume_profile(high, low, close, volume, lookback=50):
    """
    Calculate Volume Profile to identify Support and Resistance zones.
    Returns High Volume Nodes (HVN) and Low Volume Nodes (LVN).

    Volume profile adalah cara cari level harga tempat banyak transaksi
    terjadi (HVN = support/resistance kuat) dan level yang jarang dilewati
    (LVN).

    PENTING: rentang harga dan volume harus diambil dari bar yang SAMA.
    Dulu rentang harga diambil dari 50 bar TERAKHIR, tapi volume
    dijumlahkan dari 50 bar TERLAMA - jadi indeks binnya bisa negatif.
    Untuk aset yang trennya naik, indeksnya negatif besar ->
    IndexError -> fungsi ini balik {'error': ...} dan calculate_sr_levels
    diam-diam membuang SEMUA zona volume profile (jadi fitur TP/SL
    aware-S/R praktis tidak berfungsi untuk aset yang sedang tren).
    Untuk indeks negatif kecil, numpy justru membungkusnya diam-diam ->
    volume masuk ke bin yang salah -> support/resistance palsu.
    """
    try:
        import numpy as np

        n = min(lookback, len(close))
        if n < 10:
            return {'error': 'Not enough data'}

        # Semua dari bar yang sama: N bar TERAKHIR.
        lows = low.tail(n)
        highs = high.tail(n)
        closes = close.tail(n)
        volumes = volume.tail(n)

        price_min = float(lows.min())
        price_max = float(highs.max())
        price_range = price_max - price_min

        # Create price bins (divide into 20 zones)
        num_bins = 20
        if price_range <= 0:
            # Semua harga sama - tidak ada profil yang bisa dibaca.
            return {'error': 'Price range is zero'}

        bin_size = price_range / num_bins

        # Calculate volume at each price level
        bins = np.linspace(price_min, price_max, num_bins + 1)
        volume_profile = np.zeros(num_bins)

        # Tiap bar dikelompokkan ke level harga "tipikal"-nya (H+L+C)/3 -
        # volume sebenarnya terjadi di harga itu, bukan cuma di close.
        # H/L/C diambil dari bar yang sama (N bar terakhir) supaya
        # rentang harga dan volumenya konsisten.
        typical = ((highs.to_numpy(dtype=float) +
                    lows.to_numpy(dtype=float) +
                    closes.to_numpy(dtype=float)) / 3.0)
        vols = volumes.fillna(0).to_numpy(dtype=float)

        # digitize + clip: indeksnya selalu sah, tidak pernah negatif.
        idx = np.clip(np.digitize(typical, bins) - 1, 0, num_bins - 1)
        np.add.at(volume_profile, idx, vols)

        # Find High Volume Nodes (HVN) - strong support/resistance
        avg_volume = np.mean(volume_profile)
        threshold = avg_volume * 1.2  # 20% above average

        hvn_levels = []
        lvn_levels = []

        for i, vol in enumerate(volume_profile):
            price_level = bins[i] + bin_size / 2
            if vol >= threshold:
                hvn_levels.append({'price': price_level, 'volume': vol})
            elif vol < avg_volume * 0.5:
                lvn_levels.append({'price': price_level, 'volume': vol})

        # Sort HVN by volume
        hvn_levels.sort(key=lambda x: x['volume'], reverse=True)
        lvn_levels.sort(key=lambda x: x['volume'])

        # Current price area
        current_price = close.iloc[-1]

        # Identify key S/R from HVN
        support_levels = []
        resistance_levels = []

        for hvn in hvn_levels[:5]:  # Top 5 HVN
            if hvn['price'] < current_price:
                support_levels.append(hvn['price'])
            else:
                resistance_levels.append(hvn['price'])

        return {
            'high_volume_nodes': hvn_levels[:5],
            'low_volume_nodes': lvn_levels[:5],
            'key_support': support_levels[0] if support_levels else price_min,
            'key_resistance': resistance_levels[0] if resistance_levels else price_max,
            'support_zones': support_levels,
            'resistance_zones': resistance_levels,
            'avg_price': (price_min + price_max) / 2,
            'price_range': (price_min, price_max)
        }
    except Exception as e:
        # Jangan diam-diam: calculate_sr_levels membaca 'error' dan
        # membuang semua zona volume profile kalau ada, jadi kegagalan di
        # sini berarti fitur TP/SL aware-S/R quietly jadi tidak berfungsi.
        logger.warning("calculate_volume_profile gagal: %s: %s",
                       type(e).__name__, e)
        return {'error': str(e)}


def calculate_sr_levels(high, low, close, volume):
    """
    Combine all Support & Resistance methods into one comprehensive output.
    """
    # Get all S/R data
    fib_data = calculate_fibonacci_retracement(high, low, period=50)
    pivot_data = calculate_pivot_points(high, low, close)
    volume_profile = calculate_volume_profile(high, low, close, volume, lookback=50)

    # Combine all support levels
    all_supports = []

    if pivot_data.get('s1'):
        all_supports.append({'level': pivot_data['s1'], 'type': 'pivot_s1', 'priority': 1})
    if pivot_data.get('s2'):
        all_supports.append({'level': pivot_data['s2'], 'type': 'pivot_s2', 'priority': 2})
    if pivot_data.get('s3'):
        all_supports.append({'level': pivot_data['s3'], 'type': 'pivot_s3', 'priority': 3})
    if pivot_data.get('fib_s1'):
        all_supports.append({'level': pivot_data['fib_s1'], 'type': 'fib_s1', 'priority': 1})
    if pivot_data.get('fib_s2'):
        all_supports.append({'level': pivot_data['fib_s2'], 'type': 'fib_s2', 'priority': 2})

    if not volume_profile.get('error'):
        for s in volume_profile.get('support_zones', [])[:3]:
            all_supports.append({'level': s, 'type': 'volume_profile', 'priority': 1})

    # Combine all resistance levels
    all_resistances = []

    if pivot_data.get('r1'):
        all_resistances.append({'level': pivot_data['r1'], 'type': 'pivot_r1', 'priority': 1})
    if pivot_data.get('r2'):
        all_resistances.append({'level': pivot_data['r2'], 'type': 'pivot_r2', 'priority': 2})
    if pivot_data.get('r3'):
        all_resistances.append({'level': pivot_data['r3'], 'type': 'pivot_r3', 'priority': 3})
    if pivot_data.get('fib_r1'):
        all_resistances.append({'level': pivot_data['fib_r1'], 'type': 'fib_r1', 'priority': 1})
    if pivot_data.get('fib_r2'):
        all_resistances.append({'level': pivot_data['fib_r2'], 'type': 'fib_r2', 'priority': 2})

    if not volume_profile.get('error'):
        for r in volume_profile.get('resistance_zones', [])[:3]:
            all_resistances.append({'level': r, 'type': 'volume_profile', 'priority': 1})

    # Sort by priority (lower = higher priority)
    all_supports.sort(key=lambda x: x['priority'])
    all_resistances.sort(key=lambda x: x['priority'])

    current_price = close.iloc[-1]

    # Find nearest support and resistance
    nearest_support = None
    nearest_resistance = None

    for s in all_supports:
        if s['level'] < current_price:
            nearest_support = s
            break

    for r in all_resistances:
        if r['level'] > current_price:
            nearest_resistance = r
            break

    return {
        'fibonacci': fib_data,
        'pivot': pivot_data,
        'volume_profile': volume_profile,
        'all_supports': all_supports[:5],
        'all_resistances': all_resistances[:5],
        'nearest_support': nearest_support,
        'nearest_resistance': nearest_resistance,
        'current_price': current_price,
        'sr_distance': {
            'support_pct': ((current_price - nearest_support['level']) / current_price * 100) if nearest_support else 0,
            'resistance_pct': ((nearest_resistance['level'] - current_price) / current_price * 100) if nearest_resistance else 0
        }
    }


def calculate_atr(high, low, close, period=14):
    """Calculate Average True Range"""
    tr1 = high - low
    tr2 = abs(high - close.shift(1))
    tr3 = abs(low - close.shift(1))
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    return tr.rolling(period).mean()


def calculate_indicators(df):
    """Calculate all advanced indicators for a DataFrame"""
    close = df['Close']
    high = df['High']
    low = df['Low']
    volume = df['Volume']

    indicators = {}

    # MACD
    macd_data = calculate_macd(close)
    indicators['macd'] = {'value': macd_data['macd'].iloc[-1],
                          'signal': macd_data['signal'].iloc[-1],
                          'hist': macd_data['histogram'].iloc[-1]}
    indicators['macd_histogram'] = 'POSITIVE' if macd_data['histogram'].iloc[-1] > 0 else 'NEGATIVE'

    # Bollinger Bands
    bb_data = calculate_bollinger_bands(close)
    indicators['bb'] = {'upper': bb_data['upper'].iloc[-1],
                         'middle': bb_data['middle'].iloc[-1],
                         'lower': bb_data['lower'].iloc[-1]}
    current_price = close.iloc[-1]
    if current_price > bb_data['upper'].iloc[-1]:
        indicators['bb_position'] = 'ABOVE'
    elif current_price < bb_data['lower'].iloc[-1]:
        indicators['bb_position'] = 'BELOW'
    elif current_price > bb_data['middle'].iloc[-1]:
        indicators['bb_position'] = 'UPPER_HALF'
    else:
        indicators['bb_position'] = 'LOWER_HALF'

    # ATR
    atr_data = calculate_atr(high, low, close)
    indicators['atr'] = atr_data.iloc[-1]
    indicators['atr_pct'] = (indicators['atr'] / current_price) * 100

    # VWAP
    vwap_data = calculate_vwap(high, low, close, volume)
    indicators['vwap'] = vwap_data['current']
    indicators['vwap_vs_price'] = 'ABOVE' if current_price > vwap_data['current'] else 'BELOW'

    # Stochastic
    stoch_data = calculate_stochastic(high, low, close)
    indicators['stoch_k'] = stoch_data['k_current']
    indicators['stoch_d'] = stoch_data['d_current']
    if stoch_data['k_current'] > 80:
        indicators['stoch_signal'] = 'OVERBOUGHT'
    elif stoch_data['k_current'] < 20:
        indicators['stoch_signal'] = 'OVERSOLD'
    else:
        indicators['stoch_signal'] = 'NEUTRAL'

    # RSI
    rsi_data = calculate_rsi(close)
    indicators['rsi'] = rsi_data.iloc[-1] if not rsi_data.empty else 50

    # ADX
    adx_data = calculate_adx(high, low, close)
    indicators['adx'] = adx_data['adx_current']
    indicators['adx_signal'] = 'STRONG_TREND' if adx_data['adx_current'] > 25 else 'WEAK_TREND'

    # Volume
    vol_avg = volume.rolling(20).mean().iloc[-1]
    indicators['volume_now'] = volume.iloc[-1]
    indicators['volume_avg'] = vol_avg
    indicators['volume_ratio'] = volume.iloc[-1] / vol_avg if vol_avg > 0 else 1

    return indicators
