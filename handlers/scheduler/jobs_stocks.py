"""Stock-family background jobs.

Owns:
- ``reset_stock_circuit_breaker`` — daily reset at market open
- ``check_stock_signals``       — per-TF BUY signal generation and notification
- ``check_stock_tp_sl``        — TP/SL hit tracking and notifications
- ``check_favorit_alerts``     — favorite-stock target-price alerts
- ``check_alerts``             — generic price alerts (user-defined BUY/SELL targets)
- ``prefetch_stock_cache``     — cache warming for top stocks

Local module state:
- ``_yahoo_stock_cooldown``    — number of scan cycles to skip after a timeout storm
- ``_stock_timeout_count``     — per-scan timeout counter (list for closure mutability)
"""
import asyncio
import logging
import time

from services.stock_service import stock_service
from services.signal_service import calc_tPSL, safe_num, FEATURES
from services import exit_manager
from services.crypto_service import crypto_service
from services import ticker_health
from utils.formatters import format_unified_stock_notification, escape_md
from db import db

from handlers.scheduler._common import (
    kirim_notif_dengan_chart,
    chart_interval_untuk_tf,
    now_wib,
    TF_TO_INTERVAL,
    SEND_DELAY_SECONDS,
    SCAN_INTERVAL_BY_TF,
    tf_scan_due,
    _unwrap_stock_result,
    get_stock_data_with_fallback,
    _get_user_db,
    _get_last_buy_signals,
    _remove_signal,
    find_active_position,
    make_signal_key,
    _schedule_followup_scan,
    compute_reliability,
    compute_trend,
    entry_price_is_trustworthy,
    find_user_signal,
    signal_in_cooldown,
)
from handlers.scheduler._state import ALL_STOCKS
from utils.cache import _price_cache
from utils.rate_limiter import _circuit_breakers, APIState

logger = logging.getLogger(__name__)

# Yahoo rate-limit cooldown - skip stock scans when Yahoo is overloaded
# This prevents wasting time on scans that will just timeout
_yahoo_stock_cooldown = 0  # Number of scan cycles to skip
_stock_timeout_count = [0]  # Timeout counter for this scan (list for mutability)

# Waktu scan terakhir per timeframe (monotonic) - timeframe harian tidak
# perlu discan tiap 15 menit, candle '1d' tidak berubah dalam 15 menit.
_last_scan_by_tf: dict[str, float] = {}

# Scan paksa (follow-up setelah posisi tutup di TP3).
_force_next_scan = False


async def reset_stock_circuit_breaker(app):
    """Reset Yahoo stock circuit breaker at market open (09:00 WIB).

    Clears any stale OPEN state from the previous trading day so stock
    fetching starts fresh. Also clears the shared Yahoo breaker to avoid
    crypto scanner interference.
    """
    try:
        now = now_wib()
        if now.weekday() >= 5:
            return  # Skip weekends

        # Only act around 09:00 WIB (02:00 UTC)
        if now.hour != 9 or now.minute > 5:
            return

        breaker = _circuit_breakers.get('yahoo_stock')
        if breaker:
            breaker.state = APIState.CLOSED
            breaker.failure_count = 0
            breaker.half_open_calls = 0
            logger.info("[MARKET OPEN] Yahoo stock circuit breaker RESET")

        # Also reset shared Yahoo breaker to avoid crypto→stock interference
        yahoo_breaker = _circuit_breakers.get('yahoo')
        if yahoo_breaker:
            yahoo_breaker.state = APIState.CLOSED
            yahoo_breaker.failure_count = 0
            yahoo_breaker.half_open_calls = 0
            logger.info("[MARKET OPEN] Shared Yahoo circuit breaker RESET")

    except Exception as e:
        logger.error(f"[MARKET OPEN] Circuit breaker reset failed: {e}", exc_info=True)


async def check_favorit_alerts(app):
    """Check favorit stocks and send alerts when target price is reached."""
    try:
        now = now_wib()
        is_weekend = now.weekday() >= 5
        is_market_hours = 8 <= now.hour < 16

        if is_weekend or not is_market_hours:
            return

        for uid, u in _get_user_db().items():
            # Toggle "Alert Favorit" di menu /notifikasi. Dulu tidak pernah
            # dicek di sini, jadi user yang mematikan toggle-nya tetap
            # dikirimi alert.
            if not u.get('notif_alert_favorit', False):
                continue
            favorit = u.get('favorit', {})
            if not favorit:
                continue

            for ticker, target_price in list(favorit.items()):
                if target_price is None:
                    continue

                try:
                    # Fetch di thread - get_stock_data_combined() blocking
                    # (request Yahoo + limiter). Loop ini jalan per user per
                    # favorit, jadi kalau dibiarkan blocking, event loop
                    # bot tertahan selama seluruh durasi job.
                    result = await asyncio.to_thread(
                        stock_service.get_stock_data_combined,
                        ticker + ".JK", '5m', '5d')
                    d = _unwrap_stock_result(result)
                    if not d:
                        continue

                    current_price = d['price']

                    # Check if price reached target
                    if current_price >= target_price:
                        name = ALL_STOCKS.get(ticker, ticker)
                        emoji = "🎯"

                        msg = f"{emoji} *TARGET TERCAPAI: {escape_md(name)} ({escape_md(ticker)})*\n\n"
                        msg += f"💰 Target: Rp {target_price:,.0f}\n"
                        msg += f"📈 Current: Rp {current_price:,.0f}\n"
                        msg += f"📊 Profit: {((current_price - target_price) / target_price * 100):+.2f}%\n\n"
                        msg += "🎉 Harga sudah menyentuh target!\n"
                        msg += "Saatnya take profit atau hold?"

                        # Chart ikut: pesannya "take profit atau hold?" -
                        # itu pertanyaan yang dijawab grafik (tren masih
                        # naik atau sudah balik). Volume-nya rendah: per
                        # target yang tercapai, bukan per scan.
                        interval, period = chart_interval_untuk_tf('60')
                        await kirim_notif_dengan_chart(
                            app, int(uid), msg, f"{ticker}.JK",
                            interval=interval, period=period)
                        logger.info(f"Favorit alert: {ticker} reached target {target_price}")

                        # Remove from favorit after alert
                        del favorit[ticker]
                        logger.info(f"Removed {ticker} from favorit after target reached")

                except Exception as e:
                    logger.error(f"Error checking favorit {ticker}: {e}", exc_info=True)
                    continue

    except Exception as e:
        logger.error(f"Error in check_favorit_alerts: {e}", exc_info=True)


async def check_stock_signals(app):
    """Check stock signals per user TF and send BUY notifications with per-TF TP/SL.

    Optimized flow:
    1. Scan each ticker once per UNIQUE interval (deduplicated across TF groups)
    2. Reuse cached scan data when sending notifications (no re-fetch)
    """
    global _yahoo_stock_cooldown

    try:
        global _force_next_scan
        force = _force_next_scan
        _force_next_scan = False
        now = now_wib()

        # Check market hours
        is_weekend = now.weekday() >= 5
        is_market_hours = 8 <= now.hour < 16

        if is_weekend:
            logger.info("Weekend - skipping stock signals")
            return

        if not is_market_hours:
            logger.info(f"Outside market hours ({now.hour}:00 WIB) - skipping stock signals")
            return

        # Skip if Yahoo is in cooldown (rate-limited)
        if _yahoo_stock_cooldown > 0:
            _yahoo_stock_cooldown -= 1
            logger.info(f"[STOCK] Yahoo cooldown active ({_yahoo_stock_cooldown} scans remaining) - skipping")
            return

        # Get fresh user data
        user_db = _get_user_db()

        # Group users by their selected timeframe
        tf_groups = {}  # tf_key -> [(uid, user_data), ...]
        for uid, u in user_db.items():
            if u.get('notif_saham', False):
                tf = u.get('timeframe', '5')
                tf_groups.setdefault(tf, []).append((uid, u))

        # Timeframe yang belum Due dilewati (lihat SCAN_INTERVAL_BY_TF).
        # Untuk TF harian: bukan 32 scan sehari jam pasar, tapi 2.
        now_ts = time.monotonic()
        due_groups = {}
        for tf_key, group_users in tf_groups.items():
            if not force and not tf_scan_due(tf_key, _last_scan_by_tf, now_ts):
                logger.info(f"[STOCK] TF={tf_key}: scan dilewati (jarak scan "
                            f"terakhir < {SCAN_INTERVAL_BY_TF.get(str(tf_key), 900)} detik)")
                continue
            _last_scan_by_tf[str(tf_key)] = now_ts
            due_groups[tf_key] = group_users
        tf_groups = due_groups

        if not tf_groups:
            logger.info("[STOCK] Tidak ada timeframe yang Due discan")
            return

        total_users = sum(len(v) for v in tf_groups.values())
        logger.info(f"[STOCK SIGNALS] {total_users} users in {len(tf_groups)} TF groups")

        # Limit scan to top 30 most liquid stocks - reduced for rate limit
        # Ticker yang tidak punya data harga dilewati: request-nya sia-sia
        # dan yfinance menulis error "no price data found" yang naik jadi
        # alert. Kalau ada yang dilewati, ticker pengganti diambil supaya
        # jumlah pindai tetap 30.
        top_30 = list(ALL_STOCKS.keys())[:30]
        skipped = [t for t in top_30 if ticker_health.is_unavailable(t)]
        all_tickers = [t for t in ALL_STOCKS.keys()
                       if not ticker_health.is_unavailable(t)][:30]
        if skipped:
            logger.info(f"[STOCK] Melewati {len(skipped)} ticker tanpa data harga: "
                        f"{', '.join(skipped[:5])}")
        _stock_timeout_count[0] = 0

        # === PHASE 1: Dedup scan per UNIQUE (interval, period) ===
        # Collect unique intervals needed across all TF groups
        needed_intervals = {}  # (interval, period) -> [tf_keys]
        for tf_key in tf_groups:
            interval, period = TF_TO_INTERVAL.get(tf_key, ('5m', '5d'))
            needed_intervals.setdefault((interval, period), []).append(tf_key)

        # Scan cache: (ticker, interval, period) -> (data_dict, signal_dict)
        scan_cache = {}  # (ticker, interval, period) -> [(tf_key, signal, d)]
        semaphore = asyncio.Semaphore(25)

        async def scan_ticker(ticker, interval, period, tf_keys):
            """Fetch data once and generate signals for all TF keys needing this interval."""
            try:
                # Fetch di thread: get_stock_data_with_fallback() blocking
                # (request Yahoo + nunggu slot limiter). Kalau dipanggil
                # langsung di sini, event loop bot tertahan selama fetch -
                # command Telegram dan notifikasi TP/SL crypto ikut
                # terlambat. Jalur crypto sudah begini sejak dulu.
                d, _ = await asyncio.to_thread(
                    get_stock_data_with_fallback, ticker + ".JK", interval, period)
                if not d or d.get('candles', 0) < 5:
                    return

                results = []
                for tf_key in tf_keys:
                    try:
                        # Pass TF for timeframe-aware signal generation
                        d_with_tf = dict(d)
                        d_with_tf['timeframe'] = tf_key
                        from services.signal_service import signal_service
                        s = signal_service.generate_stock_signal(d_with_tf)
                        if not s.get('entry') or s.get('entry', 0) <= 0:
                            continue

                        # Saham long-only: hanya BUY/REVERSAL yang jadi
                        # notifikasi. Sinyal JUAL (rekomendasi jual) tidak
                        # dikirim - short selling di BEI terbatas (butuh
                        # akun margin), jadi tidak ada posisi yang bisa
                        # dibuat dari sinyal itu, dan notifikasi jual cuma
                        # menambah kebisingan.
                        if s['signal'] not in ('BUY', 'REVERSAL'):
                            continue
                        # Score threshold uses the matching direction
                        score = s.get('buy_score', 0)
                        if score >= 25:
                            results.append((tf_key, ticker, ALL_STOCKS.get(ticker, ticker), d, s))
                    except Exception as e:
                        logger.error(f"[STOCK_SIGNAL] signal gen failure for {ticker}/{tf_key}: {e}", exc_info=True)

                if results:
                    scan_cache[(ticker, interval, period)] = results
            except Exception as e:
                logger.error(f"[STOCK_SIGNAL] analyze failure for {ticker}: {e}", exc_info=True)

        async def scan_with_semaphore(ticker, interval, period, tf_keys):
            try:
                async with semaphore:
                    # Timeout ini baru benar-benar berlaku sekarang:
                    # sebelumnya scan_ticker() tidak punya satu pun await,
                    # jadi wait_for() tidak pernah bisa memutus
                    # timeout-nya dan fetch yang macet memblokir scan
                    # selamanya. Sekarang fetch-nya di thread, jadi ada
                    # titik await yang bisa dipotong timeout.
                    #
                    # Catatan: kalau timeout, thread-nya tetap jalan di
                    # belakang sampai request selesai (thread tidak bisa
                    # dibunuh). Hasilnya dibuang, tapi data-nya tetap
                    # masuk cache stock_service untuk scan berikutnya.
                    await asyncio.wait_for(
                        scan_ticker(ticker, interval, period, tf_keys),
                        timeout=30.0
                    )
            except asyncio.TimeoutError:
                _stock_timeout_count[0] += 1
                logger.warning(f"[STOCK] Timeout for {ticker}")
            except Exception as e:
                _stock_timeout_count[0] += 1
                logger.error(f"[STOCK] Error fetching {ticker}: {e}", exc_info=True)

        # Schedule scan tasks: one per (ticker, interval, period)
        scan_tasks = []
        for (interval, period), tf_keys in needed_intervals.items():
            for ticker in all_tickers:
                if ticker in crypto_service.crypto_pairs:
                    continue
                scan_tasks.append(scan_with_semaphore(ticker, interval, period, tf_keys))

        logger.info(f"[STOCK] Scheduling {len(scan_tasks)} scan tasks ({len(needed_intervals)} intervals × {len(all_tickers)} tickers)")
        await asyncio.gather(*scan_tasks, return_exceptions=True)

        # === PHASE 2: Build per-TF top signals from cache ===
        # scan_cache[(ticker, interval, period)] = [(tf_key, ticker, name, d, s), ...]
        # Group results by tf_key
        tf_signals = {}  # tf_key -> [(ticker, name, d, s)]
        for results in scan_cache.values():
            for tf_key, ticker, name, d, s in results:
                tf_signals.setdefault(tf_key, []).append((ticker, name, d, s))

        # === PHASE 3: Send notifications per TF group ===
        signals = _get_last_buy_signals()

        for tf_key, group_users in tf_groups.items():
            group_buy_signals = tf_signals.get(tf_key, [])
            if not group_buy_signals:
                logger.info(f"[STOCK] TF={tf_key}: No actionable signals found")
                continue

            # Dedup by ticker (might have multiple signals from different intervals)
            seen = set()
            unique_signals = []
            for sig in group_buy_signals:
                if sig[0] not in seen:
                    seen.add(sig[0])
                    unique_signals.append(sig)
            group_buy_signals = unique_signals

            # Filter out signals already sent (within 24h window).
            # Pengecekan duplikat dilakukan per-user di bawah, jadi di sini
            # cukup kumpulkan kandidat saja.
            fresh_signals = list(group_buy_signals)

            # Sort by score and take top 3 — pick the matching score by direction
            def _signal_score_key(sig_tuple):
                sig = sig_tuple[3]
                return sig.get('sell_score' if sig.get('signal') == 'SELL' else 'buy_score', 0)
            fresh_signals.sort(key=_signal_score_key, reverse=True)

            logger.info(f"[STOCK] TF={tf_key}: Found {len(fresh_signals)} fresh signals, sending TOP 3 to {len(group_users)} users")

            # Baris sinyal dari DB dipakai untuk cooldown: baris itu tetap ada
            # setelah sinyal ditutup (SL/TP3) dan setelah bot restart. Kalau
            # DB-nya bermasalah, scan tetap jalan - filter sinyal aktif
            # in-memory masih melindungi user dari notifikasi dobel.
            try:
                # Baca tabel di thread: SELECT * dari tabel `signals`
                # makin besar (tiap sinyal punya barisnya sendiri), dan
                # event parsing extra_data-nya ikut lama. Query-nya
                # diblokir event loop kalau dijalankan langsung.
                db_rows = await asyncio.to_thread(db.get_all_signals)
            except Exception as e:
                logger.warning(f"[STOCK] Gagal ambil baris sinyal dari DB: {e}")
                db_rows = {}

            # Send signals to users in this TF group
            for uid, u in group_users:
                try:
                    # Satu ticker tidak boleh dikirim dua kali ke user yang
                    # sama. Posisi yang masih terbuka di-block, ticker yang
                    # baru saja dikirim menunggu cooldown.
                    top_signals = []
                    for candidate in fresh_signals:
                        if len(top_signals) >= 3:
                            break
                        ticker, name, d, s = candidate
                        # Saham long-only - arahnya selalu LONG.
                        sig_direction = 'LONG'
                        if find_user_signal(signals, uid, ticker, tf_key,
                                            sig_direction, any_direction=True):
                            continue
                        if signal_in_cooldown(now, db_rows, ticker, uid,
                                              tf_key, sig_direction, d['price'],
                                              any_direction=True):
                            continue
                        top_signals.append(candidate)

                    if not top_signals:
                        logger.info(f"[STOCK] TF={tf_key}: No new signals for user {uid}")
                        continue

                    for i, (ticker, name, d, s) in enumerate(top_signals):
                        if i > 0:
                            await asyncio.sleep(SEND_DELAY_SECONDS)

                        # Use cached scan data (no re-fetch)
                        d = d  # Use data from scan cache
                        entry_price = d['price']
                        atr = safe_num(d.get('atr'), entry_price * 0.015)
                        entry_low = entry_price * 0.995
                        entry_high = entry_price * 1.005
                        s['entry'] = entry_price
                        s['entry_low'] = entry_low
                        s['entry_high'] = entry_high
                        s['atr'] = atr
                        s['rsi'] = safe_num(d.get('rsi'), 50)
                        # Calculate TP/SL using user's TF. Saham long-only,
                        # jadi arahnya selalu BUY.
                        direction = 'BUY'
                        tpsl = calc_tPSL(direction, entry_price, atr, tf_key,
                                         support=d.get('support'),
                                         resistance=d.get('resistance'))
                        s['tp1'] = tpsl['tp1']
                        s['tp2'] = tpsl['tp2']
                        s['tp3'] = tpsl['tp3']
                        s['sl'] = tpsl['sl']
                        logger.info(f"[STOCK] Using cached data for {ticker}: {entry_price:,.0f} ({direction})")

                        quality = s.get('quality', 'WEAK')

                        # Build reasons
                        # Angka dari provider boleh None (jalur fallback
                        # sengaja tidak mengarang indikator) - dibaca lewat
                        # safe_num supaya perbandingannya tidak meledak.
                        reasons = []
                        rsi_val = safe_num(d.get('rsi'), 50)
                        if rsi_val < 40:
                            reasons.append(f"RSI Oversold ({rsi_val:.0f})")
                        if safe_num(d.get('ma_fast'), 0) > safe_num(d.get('ma_slow'), 0):
                            reasons.append("MA Golden Cross")
                        if safe_num(s.get('macd_hist'), 0) > 0:
                            reasons.append("MACD Bullish")
                        volume_ratio_val = safe_num(d.get('volume_ratio'), 1)
                        if volume_ratio_val > 1.5:
                            reasons.append(f"Volume Spike ({volume_ratio_val:.1f}x)")
                        change_val = safe_num(d.get('change'), 0)
                        if change_val > 0:
                            reasons.append(f"Price +{change_val:.1f}%")
                        if d.get('bb_position', 0.5) < 0.3:
                            reasons.append("Near Bollinger Lower")

                        # Detect patterns
                        patterns_detected = []
                        try:
                            from utils.patterns import detect_all_patterns
                            if d.get('candles', 0) >= 20 and 'raw_df' in d:
                                patterns = detect_all_patterns(d['raw_df'])
                                if patterns.get('patterns_found', 0) > 0:
                                    strongest = patterns.get('strongest_pattern')
                                    if strongest:
                                        patterns_detected.append({
                                            'name': strongest.get('name', ''),
                                            'strength': strongest.get('strength', 0),
                                            'description': strongest.get('description', '')
                                        })
                        except Exception as e:
                            logger.debug(f"Pattern detection failed: {e}")

                        # Dynamic reliability and trend (uses reasons + patterns)
                        quality_reliability = compute_reliability(
                            quality=quality,
                            reasons=reasons,
                            patterns=patterns_detected,
                            volume_ratio=safe_num(d.get('volume_ratio'), 1),
                        )
                        trend = compute_trend(d, s)

                        analysis_data = {
                            'pattern': {'type': trend, 'reliability': quality_reliability},
                            'patterns': patterns_detected,
                            'indicators': {
                                'rsi': safe_num(d.get('rsi'), 0),
                                'macd': safe_num(s.get('macd_hist'), 0),
                                'atr': safe_num(s.get('atr'), 0),
                            },
                            'reasons': reasons,
                            'score': s.get('buy_score', 0),
                            'quality': quality,
                            'rsi': safe_num(d.get('rsi'), 0),
                            'volume_ratio': safe_num(d.get('volume_ratio'), 1),
                            'change': safe_num(d.get('change'), 0),
                            'ma_fast': safe_num(d.get('ma_fast'), 0),
                            'ma_slow': safe_num(d.get('ma_slow'), 0),
                            'sr': d.get('sr', {}),
                            'support': d.get('support'),
                            'resistance': d.get('resistance'),
                        }

                        try:
                            msg = format_unified_stock_notification(
                                notif_type=direction,
                                ticker=ticker,
                                name=name,
                                entry=s['entry'],
                                current_price=d['price'],
                                tp1=s['tp1'],
                                tp2=s['tp2'],
                                tp3=s['tp3'],
                                sl=s['sl'],
                                analysis_data=analysis_data,
                                change_pct=safe_num(d.get('change'), 0),
                                profit_loss=1.0,
                                entry_low=s.get('entry_low', 0),
                                entry_high=s.get('entry_high', 0),
                                direction='SHORT' if direction == 'SELL' else 'LONG'
                            )
                            if quality == 'STRONG':
                                # Sinyal kualitas STRONG dikasih chart:
                                # di sinilah user butuh lihat struktur
                                # tren & level S/R sebelum masuk. Sinyal
                                # kualitas lain tetap teks saja - volume
                                # sinyal bisa 40/hari, jadi chart di
                                # semuanya jadi spam.
                                interval, period = chart_interval_untuk_tf(tf_key)
                                await kirim_notif_dengan_chart(
                                    app, int(uid), msg,
                                    f"{ticker}.JK",
                                    interval=interval, period=period)
                            else:
                                await app.bot.send_message(
                                    chat_id=int(uid), text=msg,
                                    parse_mode='Markdown',
                                    read_timeout=10, connect_timeout=10
                                )
                            logger.info(f"[STOCK] Sent {direction} [{tf_key}] for {ticker} to user {uid}")

                            # Posisi lama untuk saham yang sama (mis. user
                            # ganti timeframe) ditutup lebih dulu: dicatat
                            # di riwayat, tidak dipantau lagi.
                            old = find_active_position(signals, uid, ticker)
                            if old is not None:
                                old_key, old_sig = old
                                db.save_signal_outcome(
                                    old_key, 'superseded',
                                    closed_price=d['price'])
                                _remove_signal(old_key)
                                logger.info(
                                    f"[STOCK] Posisi lama {ticker} "
                                    f"(tf={old_sig.get('timeframe')}) "
                                    f"digantikan oleh sinyal tf={tf_key}")

                            # Store signal for TP/SL tracking
                            key = make_signal_key('STOCK', ticker, uid, tf_key)
                            signal_type = s['signal']

                            # Saham long-only: yang disimpan selalu posisi
                            # LONG (beli). Sinyal JUAL tidak pernah sampai
                            # sini - short selling BEI terbatas, jadi tidak
                            # ada posisi short yang bisa dibuat & dipantau.
                            signals[key] = {
                                'name': name,
                                'entry': s['entry'],
                                'tp1': s['tp1'], 'tp2': s['tp2'], 'tp3': s['tp3'],
                                'sl': s['sl'], 'time': now_wib(),
                                'tp_hit': {'tp1': False, 'tp2': False, 'tp3': False},
                                'type': 'stock',
                                'direction': 'LONG',
                                'ticker_raw': ticker,
                                'buy_score': s.get('buy_score', 0),
                                'sell_score': s.get('sell_score', 0),
                                'quality': s.get('quality', 'WEAK'),
                                'signal_type': signal_type,
                                # Alasan disimpan di state in-memory juga:
                                # auto-save menulisi ulang baris yang sama
                                # tiap 5 menit, jadi alasan yang tidak
                                # ikut disimpan akan hilang.
                                'reason': s.get('reason', ''),
                                'is_reversal': s.get('is_reversal', False),
                                'atr': s.get('atr', 0),
                                'user_id': uid,
                                'timeframe': tf_key,
                            }
                            # Persist to DB for recovery after restart
                            db.save_active_signal(
                                key=key,
                                ticker=ticker,
                                name=name,
                                asset_type='stock',
                                signal_type=signal_type,
                                price=s['entry'],
                                tp1=s['tp1'], tp2=s['tp2'], tp3=s['tp3'],
                                sl=s['sl'],
                                score=s.get('buy_score', 0),
                                quality=s.get('quality', 'WEAK'),
                                reason=s.get('reason', ''),
                                extra_data={
                                    'name': name,
                                    'is_reversal': s.get('is_reversal', False),
                                    'direction': 'LONG',
                                    'atr': s.get('atr', 0),
                                    'user_id': uid,
                                    'timeframe': tf_key,
                                },
                            )
                        except Exception as e:
                            logger.error(f"[STOCK] Failed to send message for {ticker}: {e}", exc_info=True)

                    logger.info(f"[STOCK] Sent TOP 3 [{tf_key}] signals to user {uid}")

                except Exception as e:
                    logger.error(f"Failed to send signals to user {uid}: {e}", exc_info=True)

        # Cooldown check
        timeout_pct = _stock_timeout_count[0] / len(all_tickers) * 100 if all_tickers else 0
        if all_tickers and _stock_timeout_count[0] >= len(all_tickers) // 2:
            _yahoo_stock_cooldown = 3
            logger.warning(f"[STOCK] High timeout rate ({_stock_timeout_count[0]}/{len(all_tickers)} = {timeout_pct:.0f}%) - enabling cooldown")

    except Exception as e:
        logger.error(f"Error in check_stock_signals: {e}", exc_info=True)


async def check_stock_tp_sl(app):
    """Check and notify TP/SL hits for tracked stock signals."""
    try:
        now = now_wib()
        is_weekend = now.weekday() >= 5
        is_market_hours = 8 <= now.hour < 16

        # Only run during market hours
        if is_weekend or not is_market_hours:
            logger.debug(f"[STOCK TP/SL] Outside market hours ({now.hour}:{now.minute:02d} WIB) - skipping")
            return

        for uid, u in _get_user_db().items():
            if not u.get('notif_saham', False):
                continue

            signals = _get_last_buy_signals()
            for key, signal_data in list(signals.items()):
                if signal_data.get('type') != 'stock':
                    continue

                # Skip signals not owned by this user (per-user TP/SL tracking)
                if signal_data.get('user_id') != uid:
                    continue

                ticker = signal_data.get('ticker_raw')
                if not ticker:
                    continue

                try:
                    # Get user's TF from their settings for per-user TP/SL calculation
                    user_tf = u.get('timeframe', '5')
                    interval, period = TF_TO_INTERVAL.get(user_tf, ('5m', '5d'))
                    # Fetch di thread (blocking) - jangan dipanggil langsung
                    # di handler async, event loop bot jadi tertahan.
                    result = await asyncio.to_thread(
                        stock_service.get_stock_data_combined,
                        ticker + ".JK", interval, period)
                    d = _unwrap_stock_result(result)
                    if not d:
                        continue

                    current_price = d['price']
                    entry = signal_data.get('entry', 0)
                    atr = safe_num(signal_data.get('atr'), 0)
                    is_short = signal_data.get('direction', 'LONG') == 'SHORT'

                    # Saham long-only: sinyal JUAL itu rekomendasi, bukan
                    # posisi short (short selling BEI terbatas - butuh akun
                    # margin). Posisi short sisa dari versi lama ditutup
                    # diam-diam, tanpa notifikasi: posisinya memang tidak
                    # pernah ada di bursa user, jadi notifikasi exit-nya
                    # hanya membingungkan.
                    if is_short:
                        db.save_signal_outcome(key, 'invalid',
                                               closed_price=current_price)
                        del signals[key]
                        _remove_signal(key)
                        logger.info(
                            f"Stock {ticker}: sinyal JUAL ditutup tanpa "
                            f"notifikasi (saham long-only)")
                        continue

                    # Recalculate TP/SL based on user's TF (per-user TP/SL)
                    if entry > 0 and atr > 0:
                        tpsl = calc_tPSL('SELL' if is_short else 'BUY', entry, atr, user_tf,
                                         support=d.get('support'),
                                         resistance=d.get('resistance'))
                        tp1 = tpsl['tp1']
                        tp2 = tpsl['tp2']
                        tp3 = tpsl['tp3']
                        sl = tpsl['sl']
                    else:
                        # Fallback to stored values if ATR not available
                        tp1 = signal_data.get('tp1', 0)
                        tp2 = signal_data.get('tp2', 0)
                        tp3 = signal_data.get('tp3', 0)
                        sl = signal_data.get('sl', 0)
                    tp_hit = signal_data.get('tp_hit', {'tp1': False, 'tp2': False, 'tp3': False})

                    # SL efektif: setelah TP1 kena SL digeser ke breakeven,
                    # setelah TP2 kena SL trailing (minimal di level TP1).
                    # SL yang sudah digeser tidak boleh turun lagi, jadi
                    # profit yang terkunci tidak hilang saat harga berbalik.
                    sl_effective = sl
                    if FEATURES['exit_mgmt'] and tp_hit.get('tp1'):
                        direction = 'SHORT' if is_short else 'LONG'
                        locked = signal_data.get('sl_lock') or sl
                        sl_effective = exit_manager.update_sl(
                            locked, entry, direction, tp_hit,
                            current_price, atr, tp1=tp1,
                            trailing=FEATURES['exit_trailing'])
                        # SL yang digeser disimpan ke DB saat itu juga.
                        # Kalau hanya di memori, restart sebelum auto-save
                        # (tiap 5 menit) kehilangan lock ini - SL dihitung
                        # ulang dari harga terbaru dan bisa turun lagi,
                        # jadi profit yang sudah terkunci hilang.
                        # Tulis hanya kalau levelnya benar-benar berubah.
                        if signal_data.get('sl_lock') != sl_effective:
                            signals[key]['sl_lock'] = sl_effective
                            db.update_signal_extra(key, {'sl_lock': sl_effective})

                    if entry <= 0:
                        continue

                    # Harga sekarang harusnya dekat dengan harga entry. Kalau
                    # jauh berbeda, entry sinyal ini tidak bisa dipercaya
                    # (mis. aksi korporasi bikin harga melonjak, atau entry
                    # dihitung dari sumber data yang lain). Tanpa guard ini,
                    # sinyal langsung kena TP dengan profit fantastis. Tutup
                    # tanpa notifikasi.
                    if not entry_price_is_trustworthy(entry, current_price):
                        logger.warning(
                            f"Signal {key} for {ticker}: entry {entry:.4f} vs "
                            f"current {current_price:.4f} - entry not trustworthy, "
                            f"closing without notification")
                        db.save_signal_outcome(key, 'invalid',
                                               closed_price=current_price)
                        del signals[key]
                        _remove_signal(key)
                        continue

                    tp_analysis = {
                        'indicators': {
                            'atr': entry * 0.02,
                        }
                    }

                    # Direction-aware comparison functions.
                    # LONG: profit when price rises; SL hit when price drops below sl.
                    # SHORT: profit when price drops; SL hit when price rises above sl.
                    def _is_tp_hit(target):
                        if not target:
                            return False
                        return current_price <= target if is_short else current_price >= target

                    def _profit_pct(price_at):
                        return ((entry - price_at) / entry) * 100 if is_short else ((price_at - entry) / entry) * 100

                    sl_hit = (sl_effective > 0) and (current_price >= sl_effective if is_short else current_price <= sl_effective)

                    # === CHECK SL FIRST ===
                    # If SL hit, send SL notification and delete signal immediately.
                    # Skip TP checks to avoid sending TP after SL.
                    if sl_hit:
                        # Exit kind-nya beda tergantung SL yang sedang aktif:
                        # - TP1 kena, TP2 belum : SL di entry -> break even
                        # - TP2 juga kena          : SL trailing -> exit profit
                        # - belum ada TP kena     : SL asli -> cut loss
                        if FEATURES['exit_mgmt']:
                            exit_kind = exit_manager.exit_outcome(
                                tp_hit, trailing=FEATURES['exit_trailing'])
                        else:
                            exit_kind = 'sl'
                        # Harga exit = harga yang benar-benar terlihat saat
                        # cek, sama seperti TP3 dan SL biasa. Level SL yang
                        # aktif ditampilkan terpisah sebagai info stop.
                        exit_price = current_price
                        profit_pct = _profit_pct(exit_price)

                        notes = {
                            'beakeven': ('SL digeser ke harga entry setelah TP1 '
                                         'kena - modal jadi risiko utama.'),
                            'trailing': ('SL trailing aktif setelah TP2 kena - '
                                         'posisi ditutup di level stop bergerak.'),
                        }
                        notif_types = {'beakeven': 'BE', 'trailing': 'TRAIL'}

                        name = signal_data.get('name', ticker)
                        msg = format_unified_stock_notification(
                            notif_type=notif_types.get(exit_kind, 'SL'),
                            ticker=ticker,
                            name=name,
                            entry=entry,
                            current_price=current_price,
                            tp1=tp1, tp2=tp2, tp3=tp3,
                            sl=sl_effective,
                            analysis_data=tp_analysis,
                            change_pct=profit_pct,
                            profit_loss=profit_pct,
                            exit_note=notes.get(exit_kind, ''),
                            direction='SHORT' if is_short else 'LONG'
                        )
                        await app.bot.send_message(chat_id=int(uid), text=msg, parse_mode='Markdown')
                        logger.info(f"{exit_kind.upper()} hit: {ticker} at {current_price} - Position closed")

                        db.save_signal_outcome(key, exit_kind,
                                               closed_price=exit_price)

                        del signals[key]
                        _remove_signal(key)  # Also remove from persisted storage
                        continue  # Skip TP checks for this signal

                    # === CHECK TP (only if SL not hit) ===
                    # Check TP1 hit
                    #
                    # KIRIM dulu, baru tandai sudah kena. Kalau tandanya
                    # disimpan sebelum pesan dikirim, satu timeout saja
                    # sudah cukup untuk menghilangkan notifikasi: state
                    # bilang "sudah di-notifikasi" padahal user tidak pernah
                    # menerimanya, dan siklus berikutnya tidak mengirim lagi.
                    if not tp_hit.get('tp1') and _is_tp_hit(tp1):
                        profit_pct = _profit_pct(tp1)

                        name = signal_data.get('name', ticker)
                        msg = format_unified_stock_notification(
                            notif_type='TP1',
                            ticker=ticker,
                            name=name,
                            entry=entry,
                            current_price=current_price,
                            tp1=tp1, tp2=tp2, tp3=tp3,
                            sl=sl,
                            analysis_data=tp_analysis,
                            change_pct=profit_pct,
                            profit_loss=profit_pct,
                            exit_note=('SL dipindah ke harga entry (breakeven) - '
                                       'risiko balik ke modal.') if FEATURES['exit_mgmt'] else '',
                            direction='SHORT' if is_short else 'LONG'
                        )
                        await app.bot.send_message(chat_id=int(uid), text=msg, parse_mode='Markdown')
                        tp_hit['tp1'] = True
                        signals[key]['tp_hit'] = tp_hit
                        db.save_signal_outcome(key, 'tp1')
                        logger.info(f"TP1 hit: {ticker} at {current_price}")

                    # Check TP2 hit
                    if not tp_hit.get('tp2') and _is_tp_hit(tp2):
                        profit_pct = _profit_pct(tp2)

                        name = signal_data.get('name', ticker)
                        msg = format_unified_stock_notification(
                            notif_type='TP2',
                            ticker=ticker,
                            name=name,
                            entry=entry,
                            current_price=current_price,
                            tp1=tp1, tp2=tp2, tp3=tp3,
                            sl=sl,
                            analysis_data=tp_analysis,
                            change_pct=profit_pct,
                            profit_loss=profit_pct,
                            exit_note=(
                                ('SL sekarang trailing (minimal di level TP1) - '
                                 'profit TP1 terkunci.')
                                if FEATURES['exit_trailing'] else
                                ('SL tetap di harga entry (profit TP1 terkunci) - '
                                 'trailing stop dimatikan.')
                            ) if FEATURES['exit_mgmt'] else '',
                            trailing=FEATURES['exit_trailing'],
                            direction='SHORT' if is_short else 'LONG'
                        )
                        await app.bot.send_message(chat_id=int(uid), text=msg, parse_mode='Markdown')
                        tp_hit['tp2'] = True
                        signals[key]['tp_hit'] = tp_hit
                        db.save_signal_outcome(key, 'tp2')
                        logger.info(f"TP2 hit: {ticker} at {current_price}")

                    # Check TP3 hit
                    if not tp_hit.get('tp3') and _is_tp_hit(tp3):
                        profit_pct = _profit_pct(tp3)

                        name = signal_data.get('name', ticker)
                        msg = format_unified_stock_notification(
                            notif_type='TP3',
                            ticker=ticker,
                            name=name,
                            entry=entry,
                            current_price=current_price,
                            tp1=tp1, tp2=tp2, tp3=tp3,
                            sl=sl,
                            analysis_data=tp_analysis,
                            change_pct=profit_pct,
                            profit_loss=profit_pct,
                            direction='SHORT' if is_short else 'LONG'
                        )
                        await app.bot.send_message(chat_id=int(uid), text=msg, parse_mode='Markdown')
                        tp_hit['tp3'] = True
                        signals[key]['tp_hit'] = tp_hit
                        db.save_signal_outcome(key, 'tp3', closed_price=current_price)
                        logger.info(f"TP3 hit: {ticker} at {current_price} - Position closed (target achieved)")

                        # Auto-remove from tracking after TP3 (position closed)
                        del signals[key]
                        _remove_signal(key)  # Also remove from persisted storage

                        # Trigger a fresh signal scan within ~60s for fresh entry
                        _schedule_followup_scan(app, 'stock', delay=60)
                        continue  # Skip remaining checks for this signal

                except Exception as e:
                    logger.error(f"TP/SL check error for {key}: {e}", exc_info=True)
                    continue

    except Exception as e:
        logger.error(f"Error in check_stock_tp_sl: {e}", exc_info=True)


async def check_alerts(app):
    """Check price alerts and notify users."""
    try:
        now = now_wib()
        if now.hour < 8 or now.hour > 16:
            return

        for uid, u in _get_user_db().items():
            alerts = u.get('alerts', {})
            if not alerts:
                continue

            tickers_to_remove = []

            for ticker, a in list(alerts.items()):
                try:
                    # Job ini jalan TIAP MENIT - kalau fetch-nya blocking
                    # di event loop, bot mati selama radiasi tiap menit.
                    result = await asyncio.to_thread(
                        stock_service.get_stock_data_combined,
                        ticker + ".JK", '5m', '5d')
                    d = _unwrap_stock_result(result)
                    if not d:
                        continue

                    current = d['price']
                    target = a['price']
                    alert_type = a['type']

                    triggered = False
                    if alert_type == 'BUY' and current <= target:
                        triggered = True
                        msg = f"🟢 *ALERT BUY!*\n\n"
                        msg += f"{escape_md(ticker)} sudah turun ke Rp {current:,.0f}\n"
                        msg += f"Target: Rp {target:,.0f}\n\n"
                        msg += "Saatnya buy!"

                    elif alert_type == 'SELL' and current >= target:
                        triggered = True
                        msg = f"🔴 *ALERT SELL!*\n\n"
                        msg += f"{escape_md(ticker)} sudah naik ke Rp {current:,.0f}\n"
                        msg += f"Target: Rp {target:,.0f}\n\n"
                        msg += "Saatnya sell!"

                    if triggered:
                        await app.bot.send_message(chat_id=int(uid), text=msg, parse_mode='Markdown')
                        tickers_to_remove.append(ticker)
                        logger.info(f"Alert triggered: {ticker} at {current}")

                except Exception as e:
                    logger.error(f"Alert error for {ticker}: {e}", exc_info=True)

            for t in tickers_to_remove:
                if t in alerts:
                    del alerts[t]

    except Exception as e:
        logger.error(f"Check alerts error: {e}", exc_info=True)


async def prefetch_stock_cache(app):
    """Prefetch top stocks to warm cache.

    Runs every 2 minutes during market hours to ensure fast response.
    Cache key format: ``{ticker}:{interval}:{period}`` (matches ``stock_service.py``).
    """
    try:
        now = now_wib()
        is_weekend = now.weekday() >= 5

        # Only prefetch during weekdays
        if is_weekend:
            return

        # Get top 30 most traded stocks for faster user response
        # Ticker tanpa data harga dilewati, dan digantikan ticker berikutnya
        # supaya cache tetap terpanas 30 saham.
        top_stocks = [t for t in ALL_STOCKS.keys()
                      if not ticker_health.is_unavailable(t)][:30]

        def prefetch_ticker(ticker):
            """Prefetch single ticker data."""
            try:
                # Use same cache key format as stock_service.py: {ticker}:{interval}:{period}
                cache_key = f"{ticker}.JK:5m:3d"
                # Check if already cached (stock_service handles this, but double-check)
                if _price_cache.get(cache_key):
                    return None

                # Fetch fresh data - this will auto-cache via stock_service
                result = stock_service.get_stock_data_combined(ticker + ".JK", '5m', '3d')
                d = _unwrap_stock_result(result)
                if d and d.get('candles', 0) >= 5:
                    return ticker
            except Exception as e:
                logger.debug(f"favorit stock probe failed for {ticker}: {e}")
            return None

        semaphore = asyncio.Semaphore(15)
        async def prefetch_with_limit(ticker):
            async with semaphore:
                return await asyncio.to_thread(prefetch_ticker, ticker)

        tasks = [prefetch_with_limit(t) for t in top_stocks]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        cached_count = sum(1 for r in results if r is not None and not isinstance(r, Exception))
        if cached_count > 0:
            logger.info(f"[PREFETCH] Stock cache warmed: {cached_count}/{len(top_stocks)} stocks")

    except Exception as e:
        logger.error(f"Prefetch stock cache error: {e}", exc_info=True)
