"""Shared utilities used by multiple job families in the scheduler package.

Includes:
- timezone helpers (WIB, now_wib)
- timeframe maps (TF_TO_INTERVAL, CRYPTO_TF_TO_INTERVAL)
- result / cache helpers (_unwrap_stock_result, get_*_data_with_fallback)
- per-signal user-data accessors (_get_user_db, _get_last_buy_signals, _remove_signal)
- anti-duplicate signal helpers (find_user_signal, signal_in_cooldown)
- signal retention (cleanup_old_signals, SIGNAL_MAX_*)
- cross-job scheduling (_schedule_followup_scan) — uses lazy imports to avoid cycles.
- bot send-with-retry helper (_send_bot_with_retry)
- signal metadata helpers (compute_trend, compute_reliability)
"""
import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, cast

from services.stock_service import stock_service, StockDataResult
from services.crypto_service import crypto_service
from services.signal_service import calc_tPSL, safe_num
from utils.cache import _price_cache
from utils.time_utils import WIB, now_wib as _now_wib
from db import normalize_signal_direction

logger = logging.getLogger(__name__)

# WIB timezone (UTC+7) — re-exported from utils.time_utils so every part of
# the bot converts from UTC explicitly instead of trusting the container clock.

# Timeframe key -> (interval, period) mapping for stock data fetch.
# IDX only trades ~7h/day, so an intraday interval needs a multi-day period to
# clear the 30-candle minimum in stock_service. Crypto is exempt (24/7).
TF_TO_INTERVAL = {
    '1': ('1m', '5d'),
    '5': ('5m', '5d'),
    '15': ('15m', '5d'),
    '30': ('30m', '5d'),
    '60': ('1h', '1mo'),
    '240': ('4h', '1mo'),
    '1440': ('1d', '3mo'),
}

# Crypto timeframe key -> (interval, period) mapping
CRYPTO_TF_TO_INTERVAL = {
    '1': ('1m', '1d'),
    '5': ('5m', '5d'),
    '15': ('15m', '5d'),
    '30': ('30m', '5d'),
    '60': ('1h', '1mo'),
    '240': ('4h', '1mo'),
    # TF harian ambil 1 tahun, bukan 3 bulan. Gerbang tren (utils/strategy)
    # memakai MA50 vs MA100 dari bar harian, jadi butuh lebih dari 100 bar
    # - 3 bulan cuma ~90 bar dan hasilnya selalu 'flat' (= tidak diketahui).
    '1440': ('1d', '1y'),
}

# Signal retention settings
SIGNAL_MAX_AGE_DAYS = 7
# Posisi yang masih dipantau (TP belum kena) tidak boleh dibuang cuma
# karena umurnya lewat SIGNAL_MAX_AGE_DAYS - kalau dibuang, user berhenti
# dapat notifikasi TP/SL-nya padahal posisinya masih hidup. Posisi yang
# sudah tamat tetap dibuang setelah 7 hari. Batas 45 hari ini supaya
# posisi harian yang TP3-nya jauh (7x ATR) masih sempat kena.
SIGNAL_MAX_OPEN_AGE_DAYS = 45
SIGNAL_MAX_PER_TYPE = 50  # Max signals per type (stock/crypto)

# Jarak minimum antar scan untuk tiap timeframe (detik).
#
# Job scan dipanggil tiap 15 menit, tapi timeframe harian (1440) tidak
# perlu discan sesering itu: candle '1d' tidak berubah dalam 15 menit,
# jadi yang berubah cuma noise skor di ambang batas - dan noise itu yang
# bikin arah sinyal flip BUY/SELL. Volume notifikasi juga turun
# proporsional: TF harian dari 96 scan/hari jadi 6.
#
# TF pendek (1/5/15/30) tetap 15 menit karena candle-nya memang
# berubah cepat dan di situedu orang cari entry.
SCAN_INTERVAL_BY_TF = {
    '1': 900,
    '5': 900,
    '15': 900,
    '30': 900,
    '60': 1800,
    '240': 3600,
    '1440': 14400,
}


def tf_scan_due(tf_key: str, last_scans: dict[str, float],
                now_ts: float) -> bool:
    """True kalau timeframe ini boleh discan lagi.

    `last_scans` = pemetaan tf_key -> waktu scan terakhir (monotonic).
    TF yang belum pernah discan selalu boleh.

    CATATAN: `now_ts` dan isi `last_scans` harus dari clock yang sama
    (time.monotonic). Nilai 0.0 bukan "zaman dulu" - time.monotonic()
    relatif terhadap WAKTU BOOT, jadi di mesin yang baru menyala
    nilainya masih kecil. Kalau 0.0 dipakai sebagai "paksa scan",
    hasilnya (now - 0.0) = uptime mesin, dan di mesin yang baru
    menyala scan bisa saja dianggap belum waktunya. Untuk memaksa scan,
    pakai nilai monotonic yang sudah tua (mis. now - 7200), bukan 0.0.
    """
    last = last_scans.get(str(tf_key))
    if last is None:
        return True
    interval = SCAN_INTERVAL_BY_TF.get(str(tf_key), 900)
    return (now_ts - last) >= interval

# Berapa kali harga sekarang boleh berbeda dari harga entry sinyal sebelum
# entry dianggap tidak bisa dipercaya. Kalau jauh berbeda, biasanya entry
# dihitung dari data provider lain (Yahoo) sementara harga sekarang dari
# CoinGecko, dan ticker-nya sebenarnya aset yang berbeda - tanpa guard ini
# sinyal langsung kena TP dengan profit fantastis. Token asli jarang
# bergerak 10x dalam beberapa menit, jadi batasnya longgar.
MAX_ENTRY_PRICE_DEVIATION = 10.0


def entry_price_is_trustworthy(entry: float, current_price: float) -> bool:
    """True kalau harga entry sinyal masih bisa dipakai.

    Kalau harga sekarang jauh dari harga entry, entry-nya tidak bisa
    dipercaya - biasanya karena entry dihitung dari data provider lain
    (Yahoo) sementara harga sekarang dari CoinGecko, dan ticker-nya
    sebenarnya aset yang berbeda. Tanpa guard ini, sinyal langsung kena TP
    dengan profit fantastis.
    """
    if entry <= 0 or current_price <= 0:
        return True
    deviation = current_price / entry
    return (1 / MAX_ENTRY_PRICE_DEVIATION) <= deviation <= MAX_ENTRY_PRICE_DEVIATION


def now_wib():
    """Get current time in WIB timezone (UTC+7).

    Always converts from UTC to ensure correct WIB time regardless of
    system timezone setting (the container usually runs on UTC).
    """
    return _now_wib()


def _safe_time_diff(t1, t2):
    """Compute (t1 - t2) in seconds, handling naive/aware mismatch.

    If one is naive, treat it as UTC (since SQLite CURRENT_TIMESTAMP
    returns naive UTC). Returns total seconds as float.
    """
    from datetime import timezone as _tz
    if t1.tzinfo is None and t2.tzinfo is not None:
        t1 = t1.replace(tzinfo=_tz.utc)
    elif t2.tzinfo is None and t1.tzinfo is not None:
        t2 = t2.replace(tzinfo=_tz.utc)
    return (t1 - t2).total_seconds()


def _unwrap_stock_result(result) -> dict | None:
    """Unwrap StockDataResult or dict to get the actual data dict.

    Handles both new StockDataResult return type and old dict return type
    for backward compatibility during migration.
    """
    if result is None:
        return None
    if isinstance(result, StockDataResult):
        return result.data if result.success else None
    # Legacy: return dict as-is
    return cast(dict[Any, Any], result)


async def _send_bot_with_retry(bot, chat_id: int, text: str, retries: int = 5, delay: int = 3, **kwargs):
    """Send message via bot with retry on timeout. Returns True if successful."""
    from telegram.error import TimedOut
    for attempt in range(retries):
        try:
            await asyncio.wait_for(
                bot.send_message(chat_id=chat_id, text=text, **kwargs),
                timeout=180
            )
            return True
        except (TimedOut, asyncio.TimeoutError):
            # asyncio.wait_for melempar asyncio.TimeoutError kalau batas
            # waktunya habis - itu bukan telegram.error.TimedOut, jadi
            # kalau hanya menangkap TimedOut, retry-nya tidak pernah jalan.
            if attempt < retries - 1:
                logger.warning(f"Send timeout (attempt {attempt+1}/{retries}), retrying in {delay}s")
                await asyncio.sleep(delay)
                delay *= 2
            else:
                logger.error(f"Send failed after {retries} attempts")
                return False
        except Exception as e:
            logger.error(f"Send error: {e}", exc_info=True)
            return False
    return False


# Batas caption foto Telegram. Caption yang lebih panjang dari ini
# ditolak Telegram - jadi teksnya dikirim terpisah dari fotonya.
TELEGRAM_CAPTION_LIMIT = 1024


def chart_interval_untuk_tf(tf_key: str, crypto: bool = False):
    """(interval, period) untuk chart yang ikut di notifikasi.

    Intervalnya sama dengan timeframe sinyalnya, tapi period dibatasi
    supaya jumlah bar-nya masuk akal: chart 5 menit sebulan = 8640 bar,
    dan di gambar 900px bar itu cuma jadi gumpalan. TF 4 jam ke atas
    pakai period panjang karena bar-nya sudah jarang.
    """
    if tf_key == '1440':
        return ('1d', '3mo')
    if tf_key == '240':
        return ('4h', '1mo')
    return ('1h', '5d')


def _chart_ticker(ticker: str) -> str:
    """Normalisasi ticker supaya bisa dipakai Yahoo.

    Crypto di botstored sebagai 'BTC-USD', tapi ticker dari watchlist
    user bisa datang tanpa suffix - dan Yahoo cuma kenal yang bersuffix.
    Saham dibiarkan (formatnya 'BBCA.JK').
    """
    t = str(ticker or '').strip().upper()
    if not t or t.endswith('.JK'):
        return t
    if not (t.endswith('-USD') or t.endswith('-USDT') or t.endswith('-IDR')):
        t = f'{t}-USD'
    return t


async def kirim_notif_dengan_chart(app, chat_id: int, msg: str,
                                   ticker: str, interval: str,
                                   period: str,
                                   parse_mode: str = 'Markdown') -> bool:
    """Kirim notifikasi; kalau chart-nya ada, jadi foto dengan msg sebagai caption.

    Chart gagal (data tidak ada, matplotlib error, Telegram menolak) TIDAK
    boleh membuat notifikasi hilang - kalau begini, pesan teksnya tetap
    dikirim. Sinyal yang hilang jauh lebih buruk daripada chart yang
    hilang.
    """
    from services.chart_service import chart_service

    ticker = _chart_ticker(ticker)
    buf = None
    try:
        buf = await asyncio.to_thread(
            chart_service.generate_price_chart, ticker,
            interval=interval, period=period)
    except Exception as e:
        logger.warning(f"Chart {ticker} gagal dibuat: "
                       f"{type(e).__name__}: {e}")

    if buf is None:
        return bool(await _send_bot_with_retry(app.bot, chat_id, msg,
                                               parse_mode=parse_mode,
                                               read_timeout=30,
                                               connect_timeout=30))

    try:
        if len(msg) <= TELEGRAM_CAPTION_LIMIT:
            await asyncio.wait_for(
                app.bot.send_photo(chat_id=chat_id, photo=buf, caption=msg,
                                   parse_mode=parse_mode),
                timeout=180)
        else:
            # Caption terlalu panjang - foto tanpa caption, teks terpisah.
            await asyncio.wait_for(
                app.bot.send_photo(chat_id=chat_id, photo=buf),
                timeout=180)
            await _send_bot_with_retry(app.bot, chat_id, msg,
                                       parse_mode=parse_mode,
                                       read_timeout=30, connect_timeout=30)
        return True
    except Exception as e:
        logger.warning(f"Gagal kirim chart {ticker}, kirim teks saja: "
                       f"{type(e).__name__}: {e}")
        return bool(await _send_bot_with_retry(app.bot, chat_id, msg,
                                               parse_mode=parse_mode,
                                               read_timeout=30,
                                               connect_timeout=30))


def get_stock_data_with_fallback(ticker: str, interval: str = '5m', period: str = '3d'):
    """Get stock data with stale cache fallback.

    Returns (data, is_stale) tuple. Uses same cache key format as
    ``stock_service``: ``{ticker}:{interval}:{period}``.
    """
    # Use same cache key format as stock_service for cache hits
    cache_key = f"{ticker}:{interval}:{period}"

    # Check cache first - use stock_service's cache key format
    # Also handle case where cached value is a StockDataResult (old cached data)
    cached = _price_cache.get(cache_key)
    if cached:
        # Unwrap if cached value is StockDataResult
        if isinstance(cached, StockDataResult):
            cached = cached.data if cached.success else None
        if cached and cached.get('candles', 0) >= 5:
            return cached, False

    # Try fresh data
    result = stock_service.get_stock_data_combined(ticker, interval, period)
    d = _unwrap_stock_result(result)
    if d and d.get('candles', 0) >= 5:
        # Also cache with fallback key format for other callers
        fallback_key = f"stock_{ticker}_{interval}_{period}"
        _price_cache.set(fallback_key, d, ttl=180)  # 3 min cache
        return d, False

    # Try stale cache (check both key formats)
    stale_d = _price_cache.get_stale(cache_key)
    if stale_d:
        if isinstance(stale_d, StockDataResult):
            stale_d = stale_d.data if stale_d.success else None
        if stale_d and stale_d.get('candles', 0) >= 5:
            logger.warning(f"Using stale cache for {ticker} (API may be down)")
            return stale_d, True

    fallback_key = f"stock_{ticker}_{interval}_{period}"
    stale_d = _price_cache.get_stale(fallback_key)
    if stale_d:
        if isinstance(stale_d, StockDataResult):
            stale_d = stale_d.data if stale_d.success else None
        if stale_d and stale_d.get('candles', 0) >= 5:
            logger.warning(f"Using stale cache for {ticker} (API may be down)")
            return stale_d, True

    return None, False


# Jeda antar pesan yang dikirim ke user. Telegram mengizinkan 1 pesan/detik
# per chat, jadi 5 detik cukup jauh aman - dan scan tidak tertahan 2 menit
# hanya untuk mengirim 3 pesan.
SEND_DELAY_SECONDS = 5


def get_crypto_data_with_fallback(ticker: str, interval: str = '1h', period: str = '1d'):
    """Get crypto data with stale cache fallback.

    Returns (data, is_stale) tuple.
    """
    cache_key = crypto_scan_cache_key(ticker, interval, period)

    # Check cache first before API call
    cached = _price_cache.get(cache_key)
    if cached:
        # Handle case where cached value is a StockDataResult (shouldn't happen for crypto, but be safe)
        if isinstance(cached, StockDataResult):
            cached = cached.data if cached.success else None
        if cached and cached.get('candles', 0) >= 5:
            return cached, False

    # Try fresh data
    # Jalur background: kalau ticker ini sudah diketahui tidak ada di Yahoo,
    # lewati saja (tidak ada request sia-sia). Data tetap diambil dari
    # CoinGecko di dalam get_crypto_data_combined().
    d = crypto_service.get_crypto_data_combined(ticker, interval, period,
                                                 skip_if_missing=True)
    if d and d.get('candles', 0) >= 5:
        store_crypto_scan_data(ticker, interval, period, d)
        return d, False

    # Try stale cache
    stale_d = get_stale_crypto_scan_data(ticker, interval, period)
    if stale_d:
        logger.warning(f"Using stale crypto cache for {ticker} (API may be down)")
        return stale_d, True

    return None, False


# Cache layer khusus hasil scan crypto. Dipisah dari cache provider
# (services/crypto_service.py) supaya hasil scan bisa dipakai ulang saat
# mengirim sinyal tanpa perlu request provider lagi.
CRYPTO_SCAN_CACHE_TTL = 300


def crypto_scan_cache_key(ticker: str, interval: str, period: str) -> str:
    return f"crypto_{ticker}_{interval}_{period}"


def store_crypto_scan_data(ticker: str, interval: str, period: str, data,
                           ttl: int = CRYPTO_SCAN_CACHE_TTL):
    """Simpan hasil scan crypto supaya bisa dipakai ulang."""
    _price_cache.set(crypto_scan_cache_key(ticker, interval, period), data, ttl=ttl)


def get_stale_crypto_scan_data(ticker: str, interval: str, period: str):
    """Data scan terakhir yang masih tersimpan, dipakai kalau provider bermasalah."""
    stale = _price_cache.get_stale(crypto_scan_cache_key(ticker, interval, period))
    if stale:
        if isinstance(stale, StockDataResult):
            stale = stale.data if stale.success else None
        if stale and stale.get('candles', 0) >= 5:
            return stale
    return None


def get_crypto_scan_data(ticker: str, interval: str, period: str):
    """Data scan terakhir, baik yang masih segar maupun yang sudah basi.

    Hasil scan disimpan di cache dengan TTL 300 detik, jadi selama scan
    baru selesai datanya masih "segar" - tapi ``get_stale_crypto_scan_data``
    hanya melihat entri yang sudah kedaluwarsa, bukan yang masih segar.
    Pemanggil yang butuh harga referensi terbaru harus pakai fungsi ini:
   ``get()`` dulu (entri yang basi otomatis pindah ke cache stale), lalu
    ``get_stale()`` sebagai jaring pengaman.
    """
    key = crypto_scan_cache_key(ticker, interval, period)
    data = _price_cache.get(key) or _price_cache.get_stale(key)
    if data:
        if isinstance(data, StockDataResult):
            data = data.data if data.success else None
        if data and data.get('candles', 0) >= 5:
            return data
    return None


def _get_user_db():
    """Get user database - reads directly from command_handlers to ensure fresh data."""
    import handlers.command_handlers as ch
    return ch.user_data_db


def _get_last_buy_signals():
    """Get last buy signals - reads directly from command_handlers."""
    import handlers.command_handlers as ch
    return ch.last_buy_signals


def _remove_signal(key: str):
    """Remove signal from persisted storage."""
    import handlers.command_handlers as ch
    if key in ch.last_buy_signals:
        del ch.last_buy_signals[key]
        logger.debug(f"Signal removed from storage: {key}")


# Penomoran untuk key sinyal. Dipakai supaya dua sinyal yang dibuat di
# detik yang sama tetap punya key berbeda.
_signal_seq = 0


def make_signal_key(prefix: str, ticker: str, user_id: str,
                    timeframe: str) -> str:
    """Key sinyal yang unik untuk tiap instances sinyal.

    Format: {prefix}_{ticker}_{user_id}_{timeframe}_{stamp}_{urut}

    Dulu key-nya cuma prefix+ticker+user, jadi satu aset cuma punya satu
    baris di DB. Sinyal berikutnya untuk aset yang sama menimpa baris itu
    (INSERT OR REPLACE) - riwayat TP/SL, harga exit, dan jam TP-nya
    hilang. Di DB produksi 83% baris history hilang karena itu.

    Timeframe ikut masuk key supaya ganti timeframe tidak menimpa sinyal
    yang lama. Urut + timestamp supaya dua sinyal untuk aset dan timeframe
    yang sama tetap terpisah.
    """
    global _signal_seq
    _signal_seq += 1
    stamp = int(time.time() * 1000)
    return f"{prefix}_{ticker}_{user_id}_{timeframe}_{stamp}_{_signal_seq}"


def find_active_position(signals: dict[str, dict[str, Any]],
                         user_id: str, ticker: str) -> tuple[str, dict] | None:
    """Sinyal yang masih dipantau untuk satu ticker + user, timeframe apa pun.

    Dipakai sebelum membuat sinyal baru: kalau masih ada posisi hidup untuk
    aset yang sama, posisi lama ditutup (dicatat, bukan dihapus) supaya
    tracker tetap cuma punya satu posisi per aset - dan riwayat posisi
    lamanya tetap ada.
    """
    for key, sig in signals.items():
        if sig.get('ticker_raw') != ticker:
            continue
        if str(sig.get('user_id')) != str(user_id):
            continue
        return key, sig
    return None


# --- Anti-duplicate sinyal ---------------------------------------------------
# Satu aset yang skornya tinggi akan lolos scan tiap 15 menit. Kalau tidak
# ada filter, user menerima "beli lagi" untuk ticker yang sama berulang-ulang
# (satu aset bisa terkirim 20x dalam sehari).
#
# Aturan: ticker yang sama tidak dikirim lagi ke user yang sama selama
# cooldown, KECUALI kalau cooldown-nya sudah lewat dan harga bergerak lebih
# dari 5% (artinya ada peluang baru, bukan pengulangan).
SIGNAL_COOLDOWN_SECONDS = 86400        # 24 jam
SIGNAL_PRICE_CHANGE_THRESHOLD = 0.05   # 5%


def find_user_signal(signals: dict[str, dict[str, Any]],
                     user_id: str, ticker: str,
                     timeframe: str, direction: str,
                     any_direction: bool = False) -> dict[str, Any] | None:
    """Cari sinyal milik user untuk satu ticker + timeframe + arah.

    Pencarian lewat ISI sinyal, bukan kunci dict-nya. Kunci penyimpanan
    pakai format `CRYPTO_{ticker}_{uid}` sementara kunci lookup lama pakai
    `CRYPTO_{ticker}_{tf}_{arah}` - dua format itu beda, jadi kalau lookup
    pakai kunci, sinyal yang sedang aktif tidak pernah ditemukan dan
    notifikasi yang sama terkirim berulang-ulang.

    `any_direction=True` membuat arah diabaikan: dipakai untuk menahan
    rekomendasi berlawanan (SELL untuk koin yang baru direkomendasikan BUY).
    """
    for sig in signals.values():
        if sig.get('ticker_raw') != ticker:
            continue
        if str(sig.get('user_id')) != str(user_id):
            continue
        if str(sig.get('timeframe')) != str(timeframe):
            continue
        if not any_direction and sig.get('direction', 'LONG') != direction:
            continue
        return sig
    return None


def parse_db_timestamp(value: Any) -> datetime | None:
    """Parse timestamp dari SQLite jadi datetime aware (UTC).

    Kolom `created_at` diisi CURRENT_TIMESTAMP, jadi formatnya
    'YYYY-MM-DD HH:MM:SS' dalam UTC. ISO string dengan offset juga
    diterima.
    """
    if not value:
        return None
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(text, '%Y-%m-%d %H:%M:%S')
        except ValueError:
            return None
    if parsed.tzinfo is None:
        # CURRENT_TIMESTAMP selalu UTC
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def signal_in_cooldown(now: datetime, db_rows: dict[str, dict[str, Any]],
                        ticker: str, user_id: str, timeframe: str,
                        direction: str, current_price: float,
                        any_direction: bool = False) -> bool:
    """True kalau sinyal untuk ticker+user ini sudah dikirim dan masih cooldown.

    Sumbernya baris tabel `signals`: baris itu tetap ada setelah sinyal
    ditutup (SL/TP3) dan setelah bot restart, jadi cooldown tidak hilang
    sendiri seperti kalau hanya mengandalkan state in-memory.

    `db_rows` = hasil `db.get_all_signals()` (ambil sekali per scan).

    Baris dicari lewat ISI (ticker + user + timeframe), bukan lewat kunci
    dict-nya: tiap sinyal sekarang punya barisnya sendiri, jadi satu aset
    bisa punya beberapa baris riwayat. Yang dipakai adalah baris TERBARU
    untuk kombinasi itu - sama seperti sebelumnya, saat satu aset cuma
    punya satu baris.

    `any_direction=True` membuat arah diabaikan. Tanpa itu, satu baris DB
    per (ticker, user) yang arahnya berubah menimpa riwayat cooldown arah
    sebelumnya - hasilnya user bisa dapat rekomendasi berlawanan untuk koin
    yang sama (BUY lalu SELL) beberapa menit kemudian.
    """
    row = _latest_db_row(db_rows, ticker, user_id, timeframe)
    if not row:
        return False

    extra = row.get('extra_data') or {}
    row_tf = str(extra.get('timeframe', ''))
    if row_tf and row_tf != str(timeframe):
        return False

    row_dir = normalize_signal_direction(
        extra.get('direction'), row.get('signal_type'))

    if not any_direction and row_dir != direction:
        return False

    sent_at = parse_db_timestamp(row.get('created_at'))
    if sent_at is None:
        return False

    age = (now.astimezone(timezone.utc) - sent_at).total_seconds()
    if age <= SIGNAL_COOLDOWN_SECONDS:
        return True

    # Cooldown sudah lewat - kirim lagi hanya kalau harga benar-benar
    # bergerak, kalau tidak ini cuma pengulangan sinyal yang sama.
    last_entry = row.get('price') or 0
    if last_entry > 0:
        change = abs(current_price - last_entry) / last_entry
        return change <= SIGNAL_PRICE_CHANGE_THRESHOLD
    return False


def _latest_db_row(db_rows: dict[str, dict[str, Any]], ticker: str,
                   user_id: str, timeframe: str) -> dict | None:
    """Baris terbaru untuk (ticker, user, timeframe) dari db.get_all_signals()."""
    best = None
    best_at = None
    for row in db_rows.values():
        if str(row.get('ticker') or '').upper() != str(ticker).upper():
            continue
        extra = row.get('extra_data') or {}
        if str(extra.get('user_id')) != str(user_id):
            continue
        row_tf = str(extra.get('timeframe', ''))
        if row_tf and row_tf != str(timeframe):
            continue
        created = parse_db_timestamp(row.get('created_at'))
        if created is None:
            continue
        if best_at is None or created > best_at:
            best = row
            best_at = created
    return best


# Quality base for reliability scoring
_QUALITY_BASE = {
    'STRONG':   50,
    'MODERATE': 35,
    'WEAK':     20,
    'EARLY':    15,  # crypto-only
}


def compute_reliability(
    quality: str,
    reasons: list,
    patterns: list,
    volume_ratio: float,
) -> int:
    """Compute a dynamic reliability score (0-95) for a signal.

    Combines:
    - Base score from signal quality (STRONG/MODERATE/WEAK/EARLY)
    - +5 per indicator confirmation (capped at +30)
    - +15 if a chart pattern was detected
    - +5 if volume confirms the move (ratio > 1.5)

    Result is clamped to [15, 95].
    """
    base = _QUALITY_BASE.get(quality, 20)
    confirmations = min(len(reasons or []) * 5, 30)
    pattern_bonus = 15 if patterns else 0
    volume_bonus = 5 if volume_ratio and volume_ratio > 1.5 else 0
    score = base + confirmations + pattern_bonus + volume_bonus
    return max(15, min(score, 95))


def compute_trend(d: dict, s: dict, change_threshold: float = 1.5) -> str:
    """Classify the current chart trend from signal + market data.

    Priority (most actionable first):
    1. BREAKOUT  — recent change > +change_threshold %
    2. PULLBACK  — recent change < -change_threshold %
    3. UPTREND   — MACD histogram positive AND fast MA above slow MA
    4. DOWNTREND — MACD histogram negative AND fast MA below slow MA
    5. NEUTRAL   — anything else (mixed signals)

    The MA-cross fallback replaces the old "macd_hist > 0 AND rsi < 50"
    rule, which rarely fired because momentum and oversold rarely
    coincide.
    """
    change = safe_num(d.get('change'), 0)
    if change > change_threshold:
        return 'BREAKOUT'
    if change < -change_threshold:
        return 'PULLBACK'

    macd_hist = safe_num(s.get('macd_hist'), 0)
    ma_fast = safe_num(d.get('ma_fast'), 0)
    ma_slow = safe_num(d.get('ma_slow'), 0)

    if macd_hist > 0 and ma_fast > ma_slow:
        return 'UPTREND'
    if macd_hist < 0 and ma_fast < ma_slow:
        return 'DOWNTREND'

    return 'NEUTRAL'


def _schedule_followup_scan(app, kind: str, delay: int = 60):
    """After a TP3 close, fire the matching signal scan once with a short delay
    so the user doesn't wait up to 5 minutes for a fresh BUY.
    """
    target = None
    if kind == 'crypto':
        from handlers.scheduler import jobs_crypto
        # Scan yang sedang jalan sudah mengambil data terbaru, jadi scan
        # tambahan ini cuma menambah beban provider (dua scan bareng
        # memperlambat keduanya, dan bisa membuat scan berikutnya kena
        # skip). Jadi dibatalkan kalau ada scan yang sedang jalan.
        if jobs_crypto.scan_in_progress():
            logger.info("Scan crypto sedang jalan - follow-up scan dibatalkan")
            return
        jobs_crypto._force_next_scan = True
        target = jobs_crypto.check_crypto_signals
    elif kind == 'stock':
        from handlers.scheduler import jobs_stocks
        jobs_stocks._force_next_scan = True
        target = jobs_stocks.check_stock_signals
    if target is None:
        return
    try:
        app.job_queue.run_once(target, when=delay)
        logger.info(f"Follow-up {kind} scan scheduled in {delay}s after TP3")
    except Exception as e:
        logger.error(f"Failed to schedule follow-up {kind} scan: {e}", exc_info=True)
        # Kalau jadwal gagal, jangan biarkan scan paksa menggantung di
        # scan terjadwal berikutnya.
        if kind == 'crypto':
            from handlers.scheduler import jobs_crypto
            jobs_crypto._force_next_scan = False
        else:
            from handlers.scheduler import jobs_stocks
            jobs_stocks._force_next_scan = False


# Sinyal punya dua bentuk waktu: yang dibuat di memori memakai now_wib()
# (aware, UTC+7), yang dipulihkan dari DB memakai created_at SQLite
# (string UTC tanpa offset - naive). Keduanya harus dinormalkan ke UTC dulu
# sebelum dibandingkan, kalau tidak Python melempar
# "can't compare offset-naive and offset-aware datetimes".
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _signal_datetime(value: Any, default: datetime) -> datetime:
    """Waktu sinyal sebagai datetime aware (UTC).

    Naive dianggap UTC: created_at SQLite CURRENT_TIMESTAMP = UTC, dan
    container bot berjalan di UTC. Nilai yang tidak bisa dibaca dipakai
    ``default``.
    """
    if value is None:
        return default
    parsed = parse_db_timestamp(value)
    if parsed is None:
        logger.debug(f"Unreadable signal time {value!r}; using default")
        return default
    return parsed


def _signal_finished(signal: dict) -> bool:
    """True kalau posisi sinyal sudah selesai (TP3 sudah kena)."""
    tp_hit = signal.get('tp_hit') or {}
    return bool(tp_hit.get('tp3'))


def cleanup_old_signals():
    """Remove signals older than SIGNAL_MAX_AGE_DAYS to prevent memory leak.

    Sinyal yang posisinya masih dipantau (TP belum kena) tidak boleh
    dibuang hanya karena umurnya lewat SIGNAL_MAX_AGE_DAYS: job TP/SL
    iterate peta yang sama, jadi sinyal yang dibuang diam-diam berhenti
    dipantau dan user tidak lagi dapat notifikasi TP/SL-nya. Sinyal
    seperti itu diberi batas umur yang lebih longgar
    (SIGNAL_MAX_OPEN_AGE_DAYS) supaya posisi harian yang TP3-nya jauh
    masih sempat kena.

    Also enforces max signals per type limit.
    """
    signals = _get_last_buy_signals()

    now = datetime.now(timezone.utc)
    removed_count = 0
    cutoff_time = now.timestamp() - (SIGNAL_MAX_AGE_DAYS * 24 * 3600)
    open_cutoff_time = now.timestamp() - (SIGNAL_MAX_OPEN_AGE_DAYS * 24 * 3600)

    def _too_old(key: str, sig: dict) -> bool:
        """True kalau sinyal boleh dibuang karena umur."""
        signal_time = _signal_datetime(sig.get('time'), now)
        if _signal_finished(sig):
            return bool(signal_time.timestamp() < cutoff_time)
        return bool(signal_time.timestamp() < open_cutoff_time)

    # Separate by type
    stock_signals = {k: v for k, v in signals.items() if v.get('type') == 'stock'}
    crypto_signals = {k: v for k, v in signals.items() if v.get('type') == 'crypto'}

    # Clean stock signals
    for key in list(stock_signals.keys()):
        if _too_old(key, stock_signals[key]):
            del signals[key]
            removed_count += 1
            continue

    # Clean crypto signals
    for key in list(crypto_signals.keys()):
        if _too_old(key, crypto_signals[key]):
            del signals[key]
            removed_count += 1

    # Enforce max limit per type (keep newest).
    # Posisi yang masih dipantau TIDAK boleh dibuang di sini: job TP/SL
    # iterate peta yang sama, jadi sinyal yang dibuang diam-diam berhenti
    # monitored dan user tidak lagi dapat notifikasi TP/SL-nya. Yang boleh
    # dibuang hanya sinyal yang posisinya sudah tamat (TP3 sudah kena).
    for sig_type, sig_dict in [('stock', stock_signals), ('crypto', crypto_signals)]:
        prefix = sig_type.upper()
        finished = [k for k in signals
                    if k.startswith(prefix) and _signal_finished(signals[k])]

        if len(finished) > SIGNAL_MAX_PER_TYPE:
            # Sort by time, keep newest. Waktu dinormalkan ke UTC dulu,
            # kalau tidak sinyal dari DB (naive) dan dari memori (aware)
            # tidak bisa dibandingkan.
            sorted_keys = sorted(
                finished,
                key=lambda k: _signal_datetime(signals[k].get('time'), _EPOCH),
                reverse=True
            )
            # Remove oldest beyond limit
            for key in sorted_keys[SIGNAL_MAX_PER_TYPE:]:
                del signals[key]
                removed_count += 1

    if removed_count > 0:
        logger.info(f"Cleanup: removed {removed_count} old signals, {len(signals)} remaining")

    return removed_count
