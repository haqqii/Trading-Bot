"""Start command and main menu buttons."""
import logging
from utils.time_utils import wib_strftime
from telegram import Update, ReplyKeyboardMarkup
from telegram.ext import ContextTypes

from utils.formatters import TIMEFRAMES
from ._shared import get_user, ALL_STOCKS, _strip_markdown_chars

logger = logging.getLogger(__name__)


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    assert update.message is not None
    assert update.effective_user is not None
    user = update.effective_user
    uid = str(user.id)
    u = get_user(uid)

    kb = [
        ["📊 Harga", "🎯 Sinyal"],
        ["⭐ Favorit", "🌙 BSJP"],
        ["💼 Portfolio", "🔔 Notifikasi"],
        ["⏱️ Timeframe", "₿ Crypto"]
    ]
    rm = ReplyKeyboardMarkup(kb, resize_keyboard=True, one_time_keyboard=False)

    tf_name = TIMEFRAMES[u.get('timeframe', '5')]['name']

    # Build detailed notification status
    notif_keys = [
        ('notif_saham', '📈 Sinyal Saham'),
        ('notif_crypto_long', '🔺 Rekom Beli Crypto'),
        ('notif_crypto_short', '🔻 Rekom Jual Crypto'),
        ('notif_bsjp', '🌙 BSJP'),
        ('notif_morning', '☀️ Sinyal Pagi'),
        ('notif_alert_favorit', '⭐️ Alert Favorit'),
    ]
    on_count = sum(1 for k, _ in notif_keys if u.get(k, False))
    if on_count == 0:
        notif_status = "🔕 NONAKTIF"
    elif on_count == len(notif_keys):
        notif_status = "✅ Semua AKTIF"
    else:
        notif_status = f"⚠️ Aktif Sebagian ({on_count}/{len(notif_keys)})"

    notif_lines = []
    for key, label in notif_keys:
        is_on = u.get(key, False)
        status = "✅ ON" if is_on else "❌ OFF"
        notif_lines.append(f"{status} {label}")

    msg = f"""🤖 *Ochobot*

📈 *Bot sinyal trading saham IDX & crypto Indonesia*
Menganalisis 683+ saham & 250+ crypto dengan multi-indikator
teknikal (RSI, MACD, Bollinger Bands, MA, VWAP, ADX, Ichimoku).

━━━━━━━━━━━━━━━━━━━━━━━━━━
👋 Halo {user.first_name}!

📊 Saham: *{len(ALL_STOCKS)}*
⏱️ Timeframe: *{tf_name}*

💡 _Timeframe = interval candle yang dianalisis_
• 1m/5m → Scalping (trading cepat, 5-15 menit)
• 15m/1h → Intraday (trading harian)
• Default: 5 Menit (cocok untuk pemula)

🔔 Notifikasi: {notif_status}
{chr(10).join(notif_lines)}

━━━━━━━━━━━━━━━━━━━━━━━━━━
📱 *MENU*

🎯 Sinyal - Sinyal BUY saham
📊 Harga - Daftar harga
⭐ Favorit - Saham favorit + alert
🌙 BSJP - Beli sore jual pagi
💼 Portfolio - Portfolio Anda
🔔 Notifikasi - Setting notifikasi
₿ Crypto - Sinyal crypto
⏱️ Timeframe - Ganti timeframe

━━━━━━━━━━━━━━━━━━━━━━━━━━
💡 */help* untuk daftar command lengkap
⚠️ Trading risiko tanggung sendiri"""

    try:
        await update.message.reply_text(msg, reply_markup=rm, parse_mode='Markdown',
                                         read_timeout=30, write_timeout=30, connect_timeout=30)
    except Exception as start_err:
        logger.warning(f"[START] Markdown reply failed: {start_err}, retrying plain text")
        try:
            await update.message.reply_text(_strip_markdown_chars(msg), reply_markup=rm,
                                             read_timeout=30, write_timeout=30, connect_timeout=30)
        except Exception as plain_err:
            logger.error(f"[START] Plain text reply also failed: {plain_err}")


async def harga(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    assert update.message is not None
    assert update.effective_user is not None
    uid = str(update.effective_user.id)
    u = get_user(uid)
    tf = TIMEFRAMES[u.get('timeframe', '5')]

    await update.message.chat.send_action('typing')
    await update.message.reply_text("⏳ Mengambil data harga...")

    stocks = list(ALL_STOCKS.items())[:30]

    async def fetch_stock(ticker, name):
        # Lewat to_thread: get_stock_data_combined itu blocking (ia antre
        # di limiter Yahoo), kalau dipanggil langsung di sini event loop
        # ikut membeku selama 30 request.
        result = await asyncio.to_thread(
            stock_service.get_stock_data_combined,
            ticker + ".JK", tf['interval'], tf['period'], priority=True)
        d = result.data if result and result.success else None
        if d:
            return (ticker, name, d)
        return None

    tasks = [fetch_stock(t, n) for t, n in stocks]
    fetched = await asyncio.gather(*tasks)
    results = [r for r in fetched if r is not None]

    msg = f"📊 *DAFTAR HARGA SAHAM*\n"
    msg += f"⏱️ Timeframe: {tf['name']}\n"
    msg += "═" * 40 + "\n\n"

    for t, n, d in results:
        emoji = "🟢" if d['change'] >= 0 else "🔴"
        sign = "+" if d['change'] >= 0 else ""
        msg += f"{emoji} *{t}* - {n}\n"
        msg += f"   💵 Rp {d['price']:,.0f}\n"
        msg += f"   📈 {sign}{d['change']:.2f}%\n\n"

    msg += "═" * 40 + "\n"
    msg += f"📅 {wib_strftime('%d %b %Y %H:%M')}"

    await update.message.reply_text(msg, parse_mode='Markdown')


# Import for harga function
import asyncio
from services.stock_service import stock_service


async def buttons(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Route button text to corresponding handler."""
    assert update.message is not None
    from handlers.command_handlers import (
        stats_cmd, morning_watchlist, favorit, tf, bsjp, portfolio, notifikasi, crypto
    )
    handlers = {
        "📊 Harga": harga,
        "📈 Stats": stats_cmd,
        "🎯 Sinyal": morning_watchlist,
        "⭐ Favorit": favorit,
        "⏱️ Timeframe": tf,
        "🌙 BSJP": bsjp,
        "💼 Portfolio": portfolio,
        "🔔 Notifikasi": notifikasi,
        "₿ Crypto": crypto,
    }
    if update.message.text in handlers:
        await handlers[update.message.text](update, ctx)
