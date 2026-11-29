# -*- coding: utf-8 -*-
"""
Ochobot - Indonesian Stocks & Crypto Signal Bot
Entry point for the Telegram bot.

Modular structure:
- config/     - Configuration settings
- utils/      - Cache, rate limiter, formatters, indicators
- services/   - Stock, crypto, signal, chart services
- handlers/   - Command handlers and schedulers
"""

import os
import io
import sys
import logging
import logging.handlers
import threading

# Fix UTF-8 output for Windows.
#
# HANYA saat bot dijalankan langsung. Kalau modul ini di-import (mis. di
# test), sys.stdout/sys.stderr tidak boleh diganti - pytest memakai stdout
# untuk menangkap output, dan begitu stream aslinya ditutup, seluruh
# sesi test jadi error "I/O operation on closed file".
if __name__ == '__main__':
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8',
                                  errors='replace')
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8',
                                  errors='replace')

# Create logs directory if not exists (needed for logging setup below)
logs_dir = os.path.join(os.path.dirname(__file__), 'logs')
os.makedirs(logs_dir, exist_ok=True)

# Custom handler to handle Windows file locking
class SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    def emit(self, record):
        try:
            super().emit(record)
        except PermissionError:
            try:
                self.stream.close()
                self.stream = self._open()
                super().emit(record)
            except Exception as e:
                print(f"[log handler] reopen failed: {e}", file=sys.stderr)

# Configure logging with safe file rotation
file_handler = SafeRotatingFileHandler(
    os.path.join(logs_dir, 'bot.log'),
    maxBytes=5 * 1024 * 1024,  # 5MB
    backupCount=5,
    encoding='utf-8',
    delay=True
)
file_handler.setLevel(logging.INFO)

error_handler = SafeRotatingFileHandler(
    os.path.join(logs_dir, 'error.log'),
    maxBytes=5 * 1024 * 1024,  # 5MB
    backupCount=5,
    encoding='utf-8',
    delay=True
)
error_handler.setLevel(logging.ERROR)
error_handler.setFormatter(logging.Formatter(
    '%(asctime)s - %(name)s - %(levelname)s - %(message)s\n'
    '  File: %(filename)s:%(lineno)d\n'
    '  Function: %(funcName)s'
))

console_handler = logging.StreamHandler()
console_handler.setLevel(logging.INFO)

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO,
    handlers=[file_handler, error_handler, console_handler]
)

# Dua bot jalan di container yang sama dan lognya bercampur di stdout.
# Prefix di depan nama logger (field "Object") supaya jelas baris itu
# ditulis bot mana: "trading.<logger>" vs "aimapps.<logger>".
#
# Tag-nya bisa diganti lewat env LOG_TAG, jadi nama di log tidak harus
# menyebut fungsi botnya. Defaultnya tetap "trading" supaya jalan tanpa
# konfigurasi apa pun.
#
# Dipasang di main(), bukan waktu modul di-import: install() mengubah
# log record factory GLOBAL, jadi meng-import main.py saja sudah
# mengubah nama logger di seluruh proses (dan merusak test lain).
from utils.log_tag import install as install_log_tag
from utils.log_tag import tag_dari_env

# yfinance menulis "ticker ini tidak punya datanya" sebagai ERROR. Itu bukan
# bug bot, jadi harusnya tidak naik jadi alert ke admin - dan filter-nya
# dipasang sekali di sini supaya tidak hilang-lahang di antara thread.
from utils.log_filters import install_provider_filters
install_provider_filters()

logger = logging.getLogger(__name__)

# Single instance lock - prevent multiple bot instances
#
# Lock-nya diambil di main(), bukan waktu modul di-import. Dulu file
# lock ditulis begitu modul di-import, jadi meng-import main.py saja
# sudah mengubah state bot (dan bisa membuat bot yang sedang jalan
# terlihat "sudah jalan"). Lock di dalam main() juga lebih benar:
# proses yang di-import (mis. di test) tidak ikut mengunci bot.
DATA_DIR = os.path.join(os.path.dirname(__file__), 'data')
os.makedirs(DATA_DIR, exist_ok=True)
LOCK_FILE = os.path.join(DATA_DIR, 'bot.lock')


def acquire_lock() -> bool:
    """Ambil lock instance tunggal. False kalau instance lain sudah jalan.

    Pengecekan PID memakai psutil. Catatan: PID tidak berarti lintas
    container - dua container bisa sama-sama punya PID yang sama tapi
    namespace-nya berbeda, jadi lock file tidak bisa mencegah dua
    container berebut token yang sama (gejalanya: error Telegram
    "Conflict" - yang sekarang dideteksi health check).
    """
    if os.path.exists(LOCK_FILE):
        try:
            with open(LOCK_FILE, 'r') as f:
                pid = int(f.read().strip())
            import psutil
            if psutil.pid_exists(pid):
                logger.critical(f"Bot sudah jalan (PID: {pid})")
                logger.critical("Stop instance lama dulu atau kill proses python.")
                return False
            else:
                logger.warning(f"Stale lock file found (PID {pid}), removing...")
                os.remove(LOCK_FILE)
        except Exception as e:
            logger.warning(f"Stale lock probe failed: {e}")

    try:
        with open(LOCK_FILE, 'w') as f:
            f.write(str(os.getpid()))
    except Exception as e:
        logger.warning(f"Gagal menulis lock file: {e}")
    return True


from telegram.ext import Application

# Import config
from config.settings import BOT_TOKEN, load_token

# Import services (this also initializes global cache instances)
from services.stock_service import stock_service
from services.crypto_service import crypto_service

# Import handlers
from handlers.command_handlers import register_handlers, ALL_STOCKS
from handlers.scheduler import register_jobs, set_user_db, set_all_stocks

# Suppress noisy loggers
logging.getLogger('urllib3').setLevel(logging.WARNING)
logging.getLogger('yfinance').setLevel(logging.WARNING)
logging.getLogger('pandas').setLevel(logging.WARNING)
# httpx menulis URL lengkap ke log, dan URL Telegram memuat token bot.
logging.getLogger('httpx').setLevel(logging.WARNING)


def main() -> int:
    """Main entry point for the bot.

    Return: kode exit (0 = normal, 1 = gagal start).

    Penting: kode exit harus TIDAK 0 kalau bot gagal start. systemd-nya
    pakai `Restart=on-failure`, jadi exit 0 artinya "berjalan normal" dan
    bot yang sudah mati tidak akan pernah dinyalakan ulang.
    """
    import sys

    try:
        sys.stdout.write("BOT_STARTING\n")
        sys.stdout.flush()

        sys.stdout.write("KILL_SKIP\n")
        sys.stdout.flush()

        # Prefix nama logger (pembeda bot trading vs bot Zulip di log
        # container yang sama). Dipasang di sini, bukan waktu import.
        install_log_tag(tag_dari_env())

        if BOT_TOKEN == 'YOUR_BOT_TOKEN_HERE':
            sys.stdout.write("NO_TOKEN\n")
            sys.stdout.flush()
            logger.critical("Telegram bot token not found!")
            logger.critical("Please set TELEGRAM_BOT_TOKEN in .env file or environment variable.")
            # Exit non-zero: ini kesalahan konfigurasi, bukan berhenti
            # normal. systemd akan coba restart (dibatasi StartLimit di
            # unit file) dan health check akan menandai bot sebagai mati.
            return 1

        # Lock instance tunggal. Kalau instance lain sudah jalan, jangan
        # start - dua instance yang berebut getUpdates itu yang membuat
        # satu instance diam total.
        if not acquire_lock():
            return 1

        # Load stocks
        sys.stdout.write("LOADING_STOCKS\n")
        sys.stdout.flush()
        global ALL_STOCKS
        ALL_STOCKS = stock_service.load_stocks()
        sys.stdout.write(f"STOCKS_LOADED:{len(ALL_STOCKS)}\n")
        sys.stdout.flush()

        # Load crypto pairs
        sys.stdout.write("LOADING_CRYPTO\n")
        sys.stdout.flush()
        crypto_service.load_crypto_pairs()
        sys.stdout.write(f"CRYPTO_LOADED:{len(crypto_service.crypto_pairs)}\n")
        sys.stdout.flush()

        # Acuan harga CoinGecko sudah ikut terisi dari respons daftar pair
        # di atas (harga USD ada di respons yang sama), jadi tanpa request
        # tambahan. Thread di bawah cuma jaring pengaman kalau responsnya
        # ternyata tidak membawa harga.
        #
        # Di thread terpisah: pemuatan acuan butuh 1-3 request CoinGecko dan
        # bisa menunggu slot limiter, sementara bot harus bisa melayani
        # command user sedekat mungkin setelah start.
        def _load_price_reference():
            try:
                crypto_service.refresh_price_reference()
            except Exception as ref_err:
                logger.warning(
                    f"[MAIN] Gagal muat acuan harga CoinGecko: {ref_err}")

        threading.Thread(target=_load_price_reference,
                         name='price-ref-loader', daemon=True).start()

        # Load persisted user data - import and call directly from command_handlers module
        sys.stdout.write("LOADING_USER_DATA\n")
        sys.stdout.flush()
        import handlers.command_handlers as ch
        ch.load_user_data()
        sys.stdout.write(f"USER_DATA_LOADED:{len(ch.user_data_db)}\n")
        sys.stdout.flush()

        # Debug: Check user_data_db before set
        logger.info(f"[MAIN] ch.user_data_db has {len(ch.user_data_db)} users BEFORE set_user_db")

        # Set global references for scheduler
        set_all_stocks(ALL_STOCKS)
        set_user_db(ch.user_data_db)

        # Debug: Log user data status AFTER set
        logger.info(f"[MAIN] Users after set_user_db: {len(ch.user_data_db)}")

        # Create application with custom timeouts
        sys.stdout.write("CREATING_APP\n")
        sys.stdout.flush()
        app = (
            Application.builder()
            .token(BOT_TOKEN)
            .read_timeout(120)
            .write_timeout(120)
            .connect_timeout(60)
            .build()
        )

        # Register handlers and jobs
        sys.stdout.write("REGISTERING_HANDLERS\n")
        sys.stdout.flush()
        register_handlers(app)
        register_jobs(app)

        # Global error handler: swallow benign "Message is not modified" from
        # no-op edits (e.g. user clicks the already-selected timeframe button).
        from telegram.error import BadRequest
        async def _on_error(update, context):
            err = context.error
            if isinstance(err, BadRequest) and "Message is not modified" in str(err):
                logger.debug(f"Suppressed no-op edit: {err}")
                return
            # Conflict = dua instance bot berebut getUpdates dengan token
            # yang sama. Salah satunya jadi diam total - user tidak dapat
            # jawaban. Dicatat supaya health check bisa mendeteksinya.
            if type(err).__name__ == 'Conflict':
                from utils.heartbeat import record_conflict
                count = record_conflict()
                logger.error(
                    f"Telegram Conflict #{count} - ada instance bot lain "
                    "yang pakai token sama. Instance ini bisa diam total.")
            logger.exception("Unhandled exception in handler:", exc_info=err)
        app.add_error_handler(_on_error)

        # Setup Telegram admin alert handler
        admin_chat_id = os.getenv('ADMIN_CHAT_ID')
        if admin_chat_id:
            try:
                from utils.telegram_alert import TelegramLogHandler
                alert_handler = TelegramLogHandler(app, int(admin_chat_id))
                logging.getLogger().addHandler(alert_handler)
                logger.info(f"Admin alerts enabled for chat_id={admin_chat_id}")
            except Exception:
                logger.warning("Failed to setup admin alert handler", exc_info=True)

        sys.stdout.write("STARTING_BOT\n")
        sys.stdout.flush()

        sys.stdout.write("BOT_RUNNING\n")
        sys.stdout.flush()

        # Check if webhook URL is set for webhook mode
        webhook_url = os.getenv('WEBHOOK_URL')
        webhook_path = os.getenv('WEBHOOK_PATH', '/webhook')
        webhook_port = int(os.getenv('WEBHOOK_PORT', '8443'))

        if webhook_url:
            # Webhook mode (Telegram pushes updates to bot)
            # URL should be like https://domain.com/bot/TOKEN
            webhook_full_url = f"{webhook_url}{webhook_path}/{BOT_TOKEN}"
            sys.stdout.write(f"WEBHOOK_URL:{webhook_url}\n")
            sys.stdout.flush()
            logger.info(f"Starting webhook mode...")
            logger.info(f"Webhook URL: {webhook_url}")
            logger.info(f"Webhook path: {webhook_path}")
            app.run_webhook(
                listen="0.0.0.0",
                port=webhook_port,
                url_path=f"{webhook_path}/{BOT_TOKEN}",
                webhook_url=webhook_url,
                drop_pending_updates=True,
            )
        else:
            # Polling mode (bot pulls Telegram for updates)
            sys.stdout.write("MODE:POLLING\n")
            sys.stdout.flush()
            logger.info("Starting polling mode...")
            logger.info("TIP: Set WEBHOOK_URL to enable webhook mode for faster responses")
            app.run_polling(
                allowed_updates=Update.ALL_TYPES if 'Update' in dir() else None,
                drop_pending_updates=False,
                poll_interval=0.3,
            )

    except Exception as e:
        import traceback
        sys.stdout.write(f"ERROR:{str(e)}\n")
        traceback.print_exc()
        # Exit non-zero. Dulu exception apa pun berakhir dengan exit 0,
        # jadi systemd (Restart=on-failure) menganggapnya "berhenti
        # normal" dan TIDAK pernah menyalakan ulang bot yang sudah mati.
        logger.critical("Bot gagal jalan: %s: %s", type(e).__name__, e)
        return 1

    return 0


# Import Update at module level
try:
    from telegram import Update
except ImportError:  # pragma: no cover
    Update = None  # type: ignore[assignment, misc]


import signal
import sys

def cleanup():
    """Cleanup on exit"""
    if os.path.exists(LOCK_FILE):
        try:
            os.remove(LOCK_FILE)
            logger.info("Lock file removed")
        except Exception as e:
            logger.warning(f"Failed to remove lock file: {e}")

def signal_handler(sig, frame):
    """Handle shutdown signals gracefully without interrupting ongoing operations."""
    sig_name = 'SIGTERM' if sig == signal.SIGTERM else 'SIGINT'
    logger.info("Bot dihentikan!")
    cleanup()
    # Use os._exit to terminate without raising SystemExit exception
    # which would interrupt time.sleep() in rate limiter
    import os
    os._exit(0)

signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)

if __name__ == "__main__":
    # Kode exit dari main() harus diteruskan. Dulu SystemExit ikut
    # ditangkap di sini lalu dibuang, jadi main() yang mengembalikan 1
    # berakhir jadi exit 0 - persis bug yang bikin systemd tidak pernah
    # menyalakan ulang bot yang mati.
    exit_code = 0
    try:
        exit_code = main() or 0
    except KeyboardInterrupt:
        logger.info("Bot dihentikan via KeyboardInterrupt!")
    except SystemExit as e:
        exit_code = int(e.code or 0)
    finally:
        cleanup()
    if exit_code:
        logger.critical("Bot berhenti dengan kode exit %d", exit_code)
    sys.exit(exit_code)
