"""
Command handlers for Telegram bot.
"""
import asyncio
import time
import json
import os
import logging
import concurrent.futures
from typing import Any
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram.ext import ContextTypes

from services.stock_service import stock_service
from services.crypto_service import crypto_service
from services.signal_service import signal_service
from services.chart_service import chart_service
from services.news_service import news_service
from utils.formatters import TIMEFRAMES, format_signal_msg, format_crypto_msg, format_bsjp_msg, format_morning_msg, format_analisa_simple, format_analisa_pemula
from config.settings import INTERVAL_TO_KEY, VALID_INTERVALS
from utils.rate_limiter import get_all_api_stats
from utils.cache import _price_cache, _signal_cache
from data.idx_stocks import ALL_IDX_STOCKS
from db import db

logger = logging.getLogger(__name__)


def _strip_markdown_chars(text: str) -> str:
    """Remove Telegram Markdown formatting chars for clean plain text fallback.

    Used when parse_mode='Markdown' fails — keeps the text readable instead of
    showing literal *...* / _..._ / `...` / [...] in the chat.
    """
    if not text:
        return text
    # Unescape first (so \* -> *), then strip the formatting markers
    out = text.replace('\\*', '*').replace('\\_', '_').replace('\\`', '`').replace('\\[', '[')
    for ch in ('*', '_', '`', '['):
        out = out.replace(ch, '')
    return out


async def _send_with_retry(message, text, retries=3, delay=2, **kwargs):
    """Send message with retry on timeout. Returns True if successful."""
    from telegram.error import TimedOut
    for attempt in range(retries):
        try:
            await asyncio.wait_for(
                message.reply_text(text, **kwargs),
                timeout=30
            )
            return True
        except (TimedOut, asyncio.TimeoutError):
            # asyncio.wait_for melempar asyncio.TimeoutError kalau batas
            # waktunya habis - itu bukan telegram.error.TimedOut, jadi
            # kalau hanya menangkap TimedOut, retry-nya tidak pernah
            # jalan dan pesannya hilang tanpa terkirim.
            if attempt < retries - 1:
                logger.warning(f"Send timeout, retrying in {delay}s ({attempt+1}/{retries})")
                await asyncio.sleep(delay)
                delay *= 2  # Exponential backoff
            else:
                logger.error(f"Send failed after {retries} attempts")
                return False
        except Exception as e:
            logger.error(f"Send failed: {type(e).__name__}: {e}")
            return False
    return False


async def _safe_query_answer(query, retries=2, delay=0.5):
    """Acknowledge callback query with soft timeout handling.

    query.answer() tells Telegram to remove the loading spinner. If the
    request to Telegram times out, we don't want to crash the whole
    handler — the user just sees the spinner a bit longer. Log and move on.
    """
    from telegram.error import TimedOut
    for attempt in range(retries):
        try:
            await asyncio.wait_for(query.answer(), timeout=5)
            return True
        except (TimedOut, asyncio.TimeoutError):
            if attempt < retries - 1:
                await asyncio.sleep(delay)
            else:
                logger.warning(f"query.answer() timed out after {retries} attempts")
        except Exception as e:
            logger.warning(f"query.answer() failed: {e}")
            return False
    return False


def _schedule_answer(query):
    """Fire-and-forget query.answer() — non-blocking ack.

    Schedules query.answer() as an asyncio task so the handler can move on
    immediately and respond with edit_message_text/send_message. Telegram
    dismisses the button spinner as soon as either answer() OR any message
    edit happens, so the user sees a snappy response even if Telegram's
    answer endpoint is slow.

    Safe to call from any callback handler — failures are logged but never
    raised into the handler.
    """
    from telegram.error import TelegramError
    async def _ack():
        try:
            await asyncio.wait_for(query.answer(), timeout=5)
        except (asyncio.TimeoutError, TelegramError) as e:
            logger.debug(f"fire-and-forget query.answer() skipped: {e}")
    asyncio.create_task(_ack())


# Global state
ALL_STOCKS = ALL_IDX_STOCKS
user_data_db: dict[str, dict[str, Any]] = {}
last_signal_sent: dict[str, float] = {}
last_prices: dict[str, float] = {}
last_crypto_prices: dict[str, float] = {}
last_buy_signals: dict[str, dict[str, Any]] = {}

# Persistence
USER_DATA_FILE = 'user_data.json'  # Legacy - kept for migration reference
SIGNALS_FILE = 'last_signals.json'  # Legacy - kept for migration reference


def load_user_data():
    """Load user data from SQLite database (with JSON migration fallback)"""
    global user_data_db, last_buy_signals
    import logging
    logger = logging.getLogger(__name__)

    logger.info(f"[LOAD_USER] Starting load_user_data(), current user_data_db has {len(user_data_db)} users")

    # Initialize SQLite database
    db.initialize()
    stats = db.stats()

    # If database is empty but JSON files exist, migrate
    if stats['users'] == 0 and (os.path.exists(USER_DATA_FILE) or os.path.exists(SIGNALS_FILE)):
        logger.info("[LOAD_USER] SQLite empty, attempting JSON migration...")
        from db import migrate_from_json
        migrated = migrate_from_json(USER_DATA_FILE, SIGNALS_FILE)
        if migrated:
            logger.info("[LOAD_USER] Migration complete")
        stats = db.stats()

    # Load all users into global dict (legacy compatibility for scheduler)
    try:
        user_data_db.clear()
        # Query all users from DB and populate user_data_db cache
        import sqlite3
        # Use db.DATA_DIR or fallback to local data/ folder
        db_path = db.db_path if hasattr(db, 'db_path') else 'data/ochobot.db'
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        for row in conn.execute(
            'SELECT user_id, username, first_name, timeframe, '
            'notif_saham, notif_bsjp, notif_morning, '
            'notif_alert_favorit, notif_crypto_long, notif_crypto_short '
            'FROM users'
        ).fetchall():
            user_id_int = row['user_id']
            user_id_str = str(user_id_int)

            # Build favorit/crypto_favorit dicts from the favorites table
            favorit: dict[str, float | None] = {}
            crypto_favorit: dict[str, float | None] = {}
            for fav in db.get_favorites(user_id_int):
                t = fav['ticker']
                tp = fav.get('target_price')
                if fav.get('asset_type') == 'crypto':
                    crypto_favorit[t] = tp
                else:
                    favorit[t] = tp

            user_data_db[user_id_str] = {
                'username': row['username'],
                'first_name': row['first_name'],
                'timeframe': row['timeframe'] or '5',
                'notif_saham': bool(row['notif_saham']),
                'notif_bsjp': bool(row['notif_bsjp']),
                'notif_morning': bool(row['notif_morning']),
                'notif_alert_favorit': bool(row['notif_alert_favorit']),
                'notif_crypto_long': bool(row['notif_crypto_long']),
                'notif_crypto_short': bool(row['notif_crypto_short']),
                'favorit': favorit,
                'crypto_favorit': crypto_favorit,
                'favorites': list(favorit.keys()),
            }
        conn.close()
        logger.info(f"[LOAD_USER] Loaded {len(user_data_db)} users into cache for scheduler")
    except Exception as e:
        logger.error(f"Error loading user data: {e}")

    # Load active (open) signals into global dict for TP/SL tracking
    # This restores signal tracking state after bot restart
    try:
        last_buy_signals.clear()
        active_signals = db.load_active_signals()
        last_buy_signals.update(active_signals)
        logger.info(f"[LOAD_USER] Loaded {len(last_buy_signals)} active signals from DB")
    except Exception as e:
        logger.error(f"Error loading signals: {e}")


def get_user_data(user_id: int) -> dict:
    """Get user data dict for a specific user (loads from SQLite)."""
    user = db.get_user(user_id)
    if not user:
        return {}
    # Convert boolean-like int back to bool for notification keys
    result = dict(user)
    for k in ['notif_saham', 'notif_bsjp', 'notif_morning',
              'notif_alert_favorit',
              'notif_crypto_long', 'notif_crypto_short']:
        if k in result:
            result[k] = bool(result[k])
    # Add favorites list
    result['favorites'] = [f['ticker'] for f in db.get_favorites(user_id)]
    return result


def get_user_data_db() -> dict:
    """Legacy function - returns in-memory user_data_db cache.
    Note: For new code, use get_user_data(user_id) instead."""
    return user_data_db


def _atomic_write(filepath: str, data: dict):
    """
    Atomically write data to file using temp file + rename pattern.
    Also creates a backup before writing.
    """
    import tempfile
    import shutil

    # Create backup of existing file
    if os.path.exists(filepath):
        backup_path = filepath + '.bak'
        try:
            shutil.copy2(filepath, backup_path)
        except Exception as e:
            logger.warning(f"Backup write failed for {filepath}: {e}")

    # Write to temp file
    temp_fd, temp_path = tempfile.mkstemp(suffix='.tmp', dir=os.path.dirname(filepath) or '.')
    try:
        with os.fdopen(temp_fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())  # Ensure data written to disk

        # Rename temp to target (atomic on POSIX, near-atomic on Windows)
        os.replace(temp_path, filepath)
        logger.debug(f"Atomically saved {filepath}")
        return True

    except Exception as e:
        logger.error(f"Error writing {filepath}: {e}")
        # Try to remove temp file
        try:
            os.unlink(temp_path)
        except Exception as cleanup_err:
            logger.warning(f"Failed to remove temp file {temp_path}: {cleanup_err}")
        # Restore from backup
        backup_path = filepath + '.bak'
        if os.path.exists(backup_path):
            try:
                shutil.copy2(backup_path, filepath)
                logger.warning(f"Restored {filepath} from backup")
            except Exception as restore_err:
                logger.error(f"Backup restore also failed for {filepath}: {restore_err}")
        return False


def save_user(uid_str: str) -> bool:
    """Save a single user's data to SQLite.

    Hot-path counterpart to save_user_data() — used by command handlers
    that just toggled one user's setting. Saves only that user instead of
    iterating every user in memory, so the response latency scales with
    O(1) writes regardless of bot size.
    """
    if uid_str not in user_data_db:
        return False
    try:
        user_id = int(uid_str)
    except (ValueError, TypeError):
        return False
    user_info = user_data_db[uid_str]
    db.initialize()
    db.upsert_user(
        user_id=user_id,
        username=user_info.get('username'),
        first_name=user_info.get('first_name'),
        timeframe=user_info.get('timeframe'),
    )
    notif_settings = {
        k: bool(user_info.get(k, False))
        for k in ['notif_saham', 'notif_bsjp', 'notif_morning',
                  'notif_alert_favorit',
                  'notif_crypto_long', 'notif_crypto_short']
    }
    db.update_notifications(user_id, **notif_settings)
    favorit = user_info.get('favorit') or {}
    db.replace_user_favorites(user_id, favorit, asset_type='stock')
    crypto_favorit = user_info.get('crypto_favorit') or {}
    db.replace_user_favorites(user_id, crypto_favorit, asset_type='crypto')
    return True


def _signal_score(signal: dict) -> float | None:
    """Skor sinyal dari dict in-memory.

    Dict sinyal tidak punya key 'score' - skornya ada di 'buy_score'
    (posisi LONG) atau 'sell_score' (posisi SHORT). Kalau auto-save
    meneruskan val.get('score') saja, nilainya None dan kolom 'score'
    dikosongkan tiap 5 menit - riwayat sinyal jadi tidak berguna.
    """
    score = signal.get('score')
    if score is not None:
        return float(score)
    if str(signal.get('direction') or '').upper() == 'SHORT':
        return signal.get('sell_score')
    return signal.get('buy_score')


def save_user_data():
    """Save user data and signals to SQLite (atomic, crash-safe).

    Iterates every user; intended for the periodic auto-save job, not
    interactive command handlers (use save_user(uid) for those).
    """
    db.initialize()

    # Save user data (legacy cache → DB)
    for user_id_str in list(user_data_db.keys()):
        save_user(user_id_str)

    # Save signals
    for key, val in last_buy_signals.items():
        # Ticker signal disimpan di 'ticker_raw' (lihat jobs_stocks.py &
        # jobs_crypto.py). Kalau pakai 'ticker', nilainya fallback 'UNKNOWN'
        # dan auto-save menimpa ticker yang benar di database — akibatnya
        # setelah restart, TP/SL tidak pernah bisa dicek karena yang dicari
        # ticker "UNKNOWN".
        ticker = val.get('ticker_raw') or val.get('ticker') or 'UNKNOWN'
        signal_type = val.get('signal_type', val.get('signal', 'BUY'))
        # Bug fix: signal dict uses 'type' not 'asset_type'. Fall back to key prefix.
        asset_type = val.get('asset_type') or val.get('type')
        if not asset_type:
            asset_type = 'crypto' if key.startswith('CRYPTO_') else 'stock'
        db.save_signal(
            key=key,
            ticker=ticker,
            asset_type=asset_type,
            signal_type=signal_type,
            price=val.get('price') or val.get('entry'),
            # target_price = TP3 (target akhir), sama seperti yang ditulis
            # save_active_signal(). Kalau diisi tp1, nilainya jadi tidak
            # konsisten antara baris yang baru dibuat dan baris yang
            # ditulis ulang auto-save. Fallback dipakai kalau TP3 belum
            # ada (sinyal lama).
            target_price=(val.get('tp3') or val.get('tp')
                          or val.get('target_price')
                          or val.get('tp1') or val.get('tp2')),
            stop_loss=val.get('sl') or val.get('stop_loss'),
            score=_signal_score(val),
            quality=val.get('quality'),
            reason=val.get('reason'),
            # Nama aset ikut ditulis: kalau tidak, auto-save (yang berjalan
            # tiap 5 menit) menimpa baris yang sama tanpa nama sehingga kolom
            # 'name' kosong.
            name=val.get('name') or '',
            extra_data={k: v for k, v in val.items()
                        if k not in ['ticker', 'signal_type', 'asset_type',
                                      'price', 'target_price', 'stop_loss',
                                      'score', 'quality', 'reason',
                                      'entry', 'tp', 'tp1', 'tp2', 'tp3',
                                      'sl', 'time']}
        )


def save_signal(key: str, ticker: str, signal_type: str,
                asset_type: str = 'stock', price: float | None = None,
                target_price: float | None = None, stop_loss: float | None = None,
                score: float | None = None, quality: str | None = None,
                reason: str | None = None, extra_data: dict | None = None,
                name: str | None = None):
    """Convenience function to save a single signal."""
    db.initialize()
    db.save_signal(
        key=key,
        ticker=ticker,
        signal_type=signal_type,
        asset_type=asset_type,
        price=price,
        target_price=target_price,
        stop_loss=stop_loss,
        score=score,
        quality=quality,
        reason=reason,
        extra_data=extra_data,
        name=name
    )


def get_user(user_id):
    """Get or create user data"""
    if user_id not in user_data_db:
        user_data_db[user_id] = {
            'portfolio': [],
            'notif_saham': False,
            'notif_bsjp': False,
            'notif_morning': False,
            'notif_alert_favorit': False,
            # Notifikasi crypto per arah (LONG / SHORT). Opt-in dua-duanya:
            # user milih sendiri mau rekomendasi beli, rekomendasi jual,
            # atau keduanya.
            'notif_crypto_long': False,
            'notif_crypto_short': False,
            'favorit': {},
            'crypto_favorit': {},
            'timeframe': '5',
        }
    return user_data_db[user_id]


# === START ===
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Start command. See handlers/commands/start.py"""
    from handlers.commands.start import start as _start
    return await _start(update, ctx)


async def harga(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Harga command. See handlers/commands/start.py"""
    from handlers.commands.start import harga as _harga
    return await _harga(update, ctx)


async def buttons(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Route button text. See handlers/commands/start.py"""
    from handlers.commands.start import buttons as _buttons
    return await _buttons(update, ctx)




async def stats_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Show win-rate statistics from tracked signals. See handlers/commands/stats.py"""
    from handlers.commands.stats import stats_cmd as _stats_cmd
    return await _stats_cmd(update, ctx)


# === REGISTER ALL HANDLERS ===
async def tf(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Timeframe menu. See handlers/commands/timeframe.py"""
    from handlers.commands.timeframe import tf as _tf
    return await _tf(update, ctx)


async def tf_cat_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Timeframe category callback. See handlers/commands/timeframe.py"""
    from handlers.commands.timeframe import tf_cat_cb as _tf_cat_cb
    return await _tf_cat_cb(update, ctx)


async def tf_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Timeframe selection callback. See handlers/commands/timeframe.py"""
    from handlers.commands.timeframe import tf_cb as _tf_cb
    return await _tf_cb(update, ctx)


async def favorit(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Show favorites. See handlers/commands/favorites.py"""
    from handlers.commands.favorites import favorit as _favorit
    return await _favorit(update, ctx)


async def add(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Add favorite. See handlers/commands/favorites.py"""
    from handlers.commands.favorites import add as _add
    return await _add(update, ctx)


async def remove(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Remove favorite. See handlers/commands/favorites.py"""
    from handlers.commands.favorites import remove as _remove
    return await _remove(update, ctx)


async def notifikasi(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Notification settings. See handlers/commands/notifications.py"""
    from handlers.commands.notifications import notifikasi as _notifikasi
    return await _notifikasi(update, ctx)


async def notifikasi_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Notification toggle callback. See handlers/commands/notifications.py"""
    from handlers.commands.notifications import notifikasi_cb as _notifikasi_cb
    return await _notifikasi_cb(update, ctx)


async def portfolio(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Show portfolio. See handlers/commands/portfolio.py"""
    from handlers.commands.portfolio import portfolio as _portfolio
    return await _portfolio(update, ctx)


async def buy(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Record buy. See handlers/commands/portfolio.py"""
    from handlers.commands.portfolio import buy as _buy
    return await _buy(update, ctx)


async def sell(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Record sell. See handlers/commands/portfolio.py"""
    from handlers.commands.portfolio import sell as _sell
    return await _sell(update, ctx)


async def crypto(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Crypto signals. See handlers/commands/signals.py"""
    from handlers.commands.signals import crypto as _crypto
    return await _crypto(update, ctx)


async def bsjp(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """BSJP signals. See handlers/commands/signals.py"""
    from handlers.commands.signals import bsjp as _bsjp
    return await _bsjp(update, ctx)


async def morning_watchlist(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Morning watchlist. See handlers/commands/signals.py"""
    from handlers.commands.signals import morning_watchlist as _morning_watchlist
    return await _morning_watchlist(update, ctx)


async def health_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Health status. See handlers/commands/health.py"""
    from handlers.commands.health import health_cmd as _health_cmd
    return await _health_cmd(update, ctx)


async def scan_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Manual scan. See handlers/commands/health.py"""
    from handlers.commands.health import scan_cmd as _scan_cmd
    return await _scan_cmd(update, ctx)


async def reset_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Reset circuit breakers. See handlers/commands/health.py"""
    from handlers.commands.health import reset_cmd as _reset_cmd
    return await _reset_cmd(update, ctx)


async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Help command. See handlers/commands/help.py"""
    from handlers.commands.help import help_cmd as _help_cmd
    return await _help_cmd(update, ctx)


async def chart_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Chart generator. See handlers/commands/chart.py"""
    from handlers.commands.chart import chart_cmd as _chart_cmd
    return await _chart_cmd(update, ctx)


async def analisa_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Detailed analysis. See handlers/commands/analisa.py"""
    from handlers.commands.analisa import analisa_cmd as _analisa_cmd
    return await _analisa_cmd(update, ctx)


async def analisa_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle inline button callbacks from analisa results."""
    query = update.callback_query
    assert query is not None
    _schedule_answer(query)

    data = query.data
    assert data is not None
    if not data:
        return

    # Parse callback data
    if data.startswith("fav_add_"):
        ticker = data[8:]
        from handlers.commands.favorites import add as add_favorit_cmd
        ctx.args = [ticker]
        await add_favorit_cmd(update, ctx)

    elif data.startswith("chart_"):
        ticker = data[6:]
        from handlers.commands.chart import chart_cmd
        ctx.args = [ticker]
        await chart_cmd(update, ctx)

    elif data.startswith("analisa_"):
        ticker = data[8:]
        ctx.args = [ticker]
        from handlers.commands.analisa import analisa_cmd as _analisa_cmd
        await _analisa_cmd(update, ctx)

    elif data.startswith("signal_"):
        ticker = data[8:]
        # Show quick signal summary
        await query.edit_message_text(
            text=f"📈 Sinyal untuk {ticker}\n\n"
                 f"Mengambil data terbaru...\n\n"
                 f"Gunakan `/analisa {ticker}` untuk analisa lengkap"
        )


def register_handlers(app):
    """Register all command handlers to the application"""
    from telegram.ext import CommandHandler, CallbackQueryHandler, MessageHandler, filters

    # Main commands
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler(["harga", "price"], harga))
    app.add_handler(CommandHandler(["tf", "timeframe"], tf))
    app.add_handler(CommandHandler(["favorit", "fav"], favorit))
    app.add_handler(CommandHandler("add", add))
    app.add_handler(CommandHandler("remove", remove))
    app.add_handler(CommandHandler(["portfolio", "pf"], portfolio))
    app.add_handler(CommandHandler("buy", buy))
    app.add_handler(CommandHandler("sell", sell))
    app.add_handler(CommandHandler("crypto", crypto))
    app.add_handler(CommandHandler("bsjp", bsjp))
    app.add_handler(CommandHandler(["morning", "pagi", "sinyal"], morning_watchlist))
    app.add_handler(CommandHandler(["help", "bantuan"], help_cmd))
    app.add_handler(CommandHandler(["notifikasi", "notif"], notifikasi))
    app.add_handler(CommandHandler(["chart", "c"], chart_cmd))
    app.add_handler(CommandHandler(["health", "status"], health_cmd))
    app.add_handler(CommandHandler(["scan", "test"], scan_cmd))
    app.add_handler(CommandHandler(["reset", "rst"], reset_cmd))
    app.add_handler(CommandHandler(["analisa", "analisis", "analysis"], analisa_cmd))
    app.add_handler(CommandHandler(["stats", "stat"], stats_cmd))

    # Callbacks
    app.add_handler(CallbackQueryHandler(tf_cat_cb, pattern=r"tfcat_"))
    app.add_handler(CallbackQueryHandler(tf_cb, pattern=r"tf_"))
    app.add_handler(CallbackQueryHandler(notifikasi_cb, pattern=r"notif_"))
    app.add_handler(CallbackQueryHandler(analisa_cb, pattern=r"^(fav_add_|chart_|analisa_|signal_)"))

    # Message handler for buttons
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, buttons))

    # Error handler
    app.add_handler(CommandHandler("error", lambda u, c: logger.error(f"Error: {c.error}")))
