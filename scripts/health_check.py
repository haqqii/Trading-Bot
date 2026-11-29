#!/usr/bin/env python3
"""
Health check script for ochobot.

Usage:
    python health_check.py               # Human-readable, alerts on failure
    python health_check.py --json       # Machine-readable JSON output
    python health_check.py --json --quiet  # JSON only, no logging
    python health_check.py --skip-market-check  # Tahan alert di luar jam bursa

Exit codes:
    0 = all healthy
    1 = degraded (some checks failed but bot is alive)
    2 = down (bot not responding)
"""
import os
import sys
import json
import time
import logging
import argparse
import sqlite3
from datetime import datetime, timezone, timedelta

WIB = timezone(timedelta(hours=7))

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BOT_DIR = os.path.dirname(SCRIPT_DIR)
STATE_FILE = os.path.join(BOT_DIR, 'data', 'health_state.json')
BOT_LOCK = os.path.join(BOT_DIR, 'data', 'bot.lock')
DB_FILE = os.path.join(BOT_DIR, 'data', 'ochobot.db')
LOG_FILE = os.path.join(BOT_DIR, 'logs', 'health.log')

# Modul utils (heartbeat) ada di root repo.
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

# Emoji di output (🏥, ⚠️, 🔴) tidak bisa dicetak oleh console Windows
# (cp1252). Kalau tidak, script ini crash dengan UnicodeEncodeError
# tepat saat mau menampilkan statusnya.
for _stream in (sys.stdout, sys.stderr):
    try:
        # reconfigure hanya ada di TextIO (Python 3.7+); kalau tidak, pakai
        # cara lama: bungkus stream-nya.
        _stream.reconfigure(encoding='utf-8', errors='replace')  # type: ignore[union-attr]
    except (AttributeError, ValueError, TypeError):
        pass

os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(LOG_FILE),
        logging.StreamHandler(sys.stdout),
    ]
)
log = logging.getLogger('health_check')


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_state(state):
    with open(STATE_FILE, 'w') as f:
        json.dump(state, f)


def check_bot_alive(bot_token: str) -> dict:
    """Check if bot responds to getMe API."""
    import ssl
    import urllib.request
    import urllib.error

    url = f"https://api.telegram.org/bot{bot_token}/getMe"
    result: dict = {'ok': False, 'error': None, 'response_time_ms': 0}
    start = time.time()
    try:
        # Verifikasi sertifikat WAJIB hidup. URL-nya memuat token bot,
        # jadi kalau sertifikatnya tidak dicek, siapa pun di antara bot dan
        # api.telegram.org bisa membaca token itu dan mengirim pesan
        # seolah-olah dia bot.
        #
        # Dulu di sini check_hostname=False + CERT_NONE - cara "perbaiki"
        # yang salah kalau sertifikatnya bermasalah. Kalau habis ini gagal
        # dengan error sertifikat, itu berarti CA bundle di server yang
        # usang - perbaikannya update CA bundle, bukan mematikan ceknya.
        ctx = ssl.create_default_context()

        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
            data = json.loads(resp.read())
            result['response_time_ms'] = int((time.time() - start) * 1000)
            if data.get('ok'):
                result['ok'] = True
                result['bot_username'] = data.get('result', {}).get('username')
            else:
                result['error'] = f"API returned ok=false"
                log.error(f"getMe returned not-ok: {data}")
    except ssl.SSLCertVerificationError as e:
        result['error'] = (
            f"verifikasi sertifikat TLS gagal: {e}. CA bundle server mungkin "
            "usang - update dengan: sudo apt-get install --reinstall "
            "ca-certificates")
        log.error(result['error'])
    except Exception as e:
        result['error'] = str(e)
        log.error(f"getMe failed: {e}")
    return result


def check_database() -> dict:
    """Check SQLite database connectivity and basic health."""
    result: dict = {'ok': False, 'error': None, 'size_mb': 0,
              'wal_size_mb': 0, 'tables': {}}
    try:
        size_mb = os.path.getsize(DB_FILE) / (1024 * 1024)
        result['size_mb'] = round(size_mb, 2)

        wal_file = DB_FILE + '-wal'
        if os.path.exists(wal_file):
            result['wal_size_mb'] = round(os.path.getsize(wal_file) / (1024 * 1024), 2)

        conn = sqlite3.connect(DB_FILE, timeout=5.0)
        cursor = conn.cursor()

        # Count rows in main tables
        for table in ['users', 'signals', 'price_alerts', 'portfolio']:
            try:
                cursor.execute(f"SELECT COUNT(*) FROM {table}")
                result['tables'][table] = cursor.fetchone()[0]
            except sqlite3.OperationalError:
                result['tables'][table] = -1  # table doesn't exist

        # WAL size warning
        if result['wal_size_mb'] > 5:
            result['warning'] = f"WAL file is {result['wal_size_mb']} MB — consider checkpoint"

        conn.close()
        result['ok'] = True
    except Exception as e:
        result['error'] = str(e)
        log.error(f"DB check failed: {e}")
    return result


def check_bot_lock() -> dict:
    """Check if bot lock file exists and process is alive."""
    result: dict = {'ok': False, 'pid': None, 'alive': False, 'error': None}
    try:
        if os.path.exists(BOT_LOCK):
            with open(BOT_LOCK) as f:
                pid = int(f.read().strip())
            result['pid'] = pid
            try:
                import psutil
                result['alive'] = psutil.pid_exists(pid)
                result['ok'] = result['alive']
            except ImportError:
                # psutil not available — can't verify process, but lock exists
                result['ok'] = True
                result['alive'] = None
        else:
            result['error'] = "lock file not found"
    except Exception as e:
        result['error'] = str(e)
    return result


def check_heartbeat() -> dict:
    """Cek tanda kehidupan: apakah bot masih menulis heartbeat.

    Ini yang membedakan "bot hidup" dari "bot diam". `getMe` ke Telegram
    tetap sukses walau bot-nya sedang berebut getUpdates dengan instance
    lain, jadi check berbasis API saja tidak cukup.

    - Heartbeat belum ada  -> 'degraded' (bot mungkin baru start)
    - Heartbeat basi (>5 menit) -> 'down' (event loop macet / proses mati)
    - Heartbeat segar      -> 'healthy'
    """
    result: dict = {'ok': False, 'age_seconds': None, 'last_beat': None,
              'error': None}
    try:
        from utils.heartbeat import (heartbeat_age, read_heartbeat,
                                     HEARTBEAT_MAX_AGE_SECONDS)
    except Exception as e:
        result['error'] = f"modul heartbeat tidak bisa diimpor: {e}"
        return result

    data = read_heartbeat(BOT_DIR)
    if not data:
        result['error'] = "belum ada heartbeat (bot mungkin baru start)"
        return result

    result['last_beat'] = data.get('last_beat')
    result['pid'] = data.get('pid')
    age = heartbeat_age(BOT_DIR)
    result['age_seconds'] = round(age, 1) if age is not None else None
    if age is None:
        result['error'] = "heartbeat tidak bisa dibaca"
    elif age > HEARTBEAT_MAX_AGE_SECONDS:
        result['error'] = (f"heartbeat basi {age/60:.1f} menit "
                           f"(batas {HEARTBEAT_MAX_AGE_SECONDS/60:.0f} menit)")
    else:
        result['ok'] = True
    return result


def check_telegram_conflict() -> dict:
    """Cek ada tidaknya error Conflict Telegram (dua instance, satu token).

    Gejalanya: satu instance terus-menerus diberi error Conflict dan
    diam total - user tidak dapat jawaban sama sekali. Dulu ini cuma
    nongok di error.log.
    """
    result: dict = {'ok': True, 'conflicts': 0, 'new_conflicts': 0, 'error': None}
    try:
        from utils.heartbeat import read_heartbeat
        data = read_heartbeat(BOT_DIR) or {}
        count = int(data.get('conflicts') or 0)
        result['conflicts'] = count

        state = load_state()
        previous = state.get('conflict_count')
        if previous is not None and count > int(previous):
            result['new_conflicts'] = count - int(previous)
            result['ok'] = False
            result['error'] = (f"{result['new_conflicts']} error Conflict "
                               "Telegram baru - ada instance bot lain yang "
                               "pakai token sama")
        state['conflict_count'] = count
        save_state(state)
    except Exception as e:
        result['error'] = str(e)
    return result


def check_disk_space() -> dict:
    """Check available disk space."""
    result: dict = {'ok': True, 'free_mb': 0, 'total_mb': 0, 'pct_free': 100}
    try:
        import psutil
        disk = psutil.disk_usage(BOT_DIR)
        result['free_mb'] = round(disk.free / (1024 * 1024), 0)
        result['total_mb'] = round(disk.total / (1024 * 1024), 0)
        result['pct_free'] = round(disk.percent, 1)
        if result['pct_free'] < 10:
            result['ok'] = False
            result['warning'] = f"Disk almost full ({result['pct_free']}% free)"
    except Exception as e:
        log.warning(f"Disk check failed: {e}")
    return result


def is_market_hours() -> bool:
    """Check if it's currently IDX market hours (weekdays 09:00-15:30 WIB)."""
    now_wib = datetime.now(WIB)
    weekday = now_wib.weekday()
    if weekday >= 5:
        return False
    hour, minute = now_wib.hour, now_wib.minute
    market_start = 9 * 60
    market_end = 15 * 60 + 30
    current_minutes = hour * 60 + minute
    return market_start <= current_minutes <= market_end


def should_alert_now(args) -> bool:
    """Apakah alert perlu dikirim sekarang.

    Bot ini jalan 24/7 (crypto), jadi status tetap harus dipantau sepanjang
    waktu. Tapi kalau memang hanya males diganggu di luar jam bursa,
    `--skip-market-check` dipakai: status tetap dihitung dan exit code
    tetap benar (deploy tetap bisa salah), cuma alertnya yang ditahan.
    """
    if not args.skip_market_check:
        return True
    return is_market_hours()


def send_alert(bot_token: str, admin_chat_id: str, message: str):
    """Send alert to admin via Telegram."""
    import ssl
    import urllib.request
    import urllib.parse

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    data = urllib.parse.urlencode({
        'chat_id': admin_chat_id,
        'text': message,
        'parse_mode': 'HTML',
    }).encode()
    try:
        # Verifikasi sertifikat hidup - token bot ada di URL-nya.
        # Lihat catatan di check_bot_alive() kenapa ini tidak boleh dimatikan.
        ctx = ssl.create_default_context()
        req = urllib.request.Request(url, data=data)
        with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
            result = json.loads(resp.read())
            if result.get('ok'):
                log.info(f"Alert sent to {admin_chat_id}")
            else:
                log.error(f"sendMessage failed: {result}")
    except ssl.SSLCertVerificationError as e:
        log.error(
            f"Alert gagal: verifikasi sertifikat TLS gagal: {e}. "
            "CA bundle server mungkin usang.")
    except Exception as e:
        log.error(f"Failed to send alert: {e}")


def get_bot_status_from_systemd() -> bool:
    """Check if bot-saham systemd service is active."""
    import subprocess
    try:
        result = subprocess.run(
            ['systemctl', 'is-active', 'bot-saham'],
            capture_output=True, text=True, timeout=5
        )
        return result.returncode == 0
    except Exception:
        return False


def main():
    parser = argparse.ArgumentParser(description='Ochobot health check')
    parser.add_argument('--json', action='store_true',
                        help='Output machine-readable JSON')
    parser.add_argument('--quiet', action='store_true',
                        help='Suppress stdout when using --json')
    parser.add_argument('--skip-market-check', action='store_true',
                        help='Tahan alert di luar jam bursa (status & '
                             'exit code tetap dihitung)')
    parser.add_argument('--alert-only-down', action='store_true',
                        help='Only alert when bot is completely down, not degraded')
    parser.add_argument('--no-alert', action='store_true',
                        help='Jangan kirim alert ke admin (dipakai health '
                             'check saat deploy - heartbeat bot yang baru '
                             'belum ada, jadi alert-nya jadi palsu)')
    args = parser.parse_args()

    if args.quiet:
        log.setLevel(logging.WARNING)

    bot_token = os.environ.get('TELEGRAM_BOT_TOKEN')
    admin_chat_id = os.environ.get('ADMIN_CHAT_ID')

    if not bot_token:
        if args.json:
            print(json.dumps({'ok': False, 'error': 'TELEGRAM_BOT_TOKEN not set'}))
            sys.exit(2)
        log.error("TELEGRAM_BOT_TOKEN not set")
        sys.exit(2)

    # Collect all health checks
    checks = {
        'bot': check_bot_alive(bot_token),
        'database': check_database(),
        'bot_lock': check_bot_lock(),
        'disk': check_disk_space(),
        'heartbeat': check_heartbeat(),
        'telegram_conflict': check_telegram_conflict(),
    }

    # Determine overall status
    bot_ok = checks['bot']['ok']
    db_ok = checks['database']['ok']
    lock_ok = checks['bot_lock']['ok']
    disk_ok = checks['disk']['ok']
    hb_ok = checks['heartbeat']['ok']
    conflict_ok = checks['telegram_conflict']['ok']

    # Overall: 0=healthy, 1=degraded, 2=down
    #
    # 'down' kalau bot tidak hidup sama sekali: API tidak merespons, atau
    # heartbeat-nya basi (event loop macet / proses mati). Dulu hanya
    # 'getMe gagal' yang dihitung down - jadi bot yang beku tapi API-nya
    # masih bisa dijawab dilaporkan SEHAT.
    if bot_ok and db_ok and lock_ok and disk_ok and hb_ok and conflict_ok:
        overall = 'healthy'
        exit_code = 0
    elif not bot_ok or (not hb_ok and checks['heartbeat'].get('age_seconds')):
        # Heartbeat sudah pernah ada tapi basi -> bot hidup tapi macet.
        overall = 'down'
        exit_code = 2
    else:
        overall = 'degraded'
        exit_code = 1

    now_wib = datetime.now(WIB)
    output = {
        'status': overall,
        'timestamp': now_wib.isoformat(),
        'checks': checks,
    }

    # JSON output mode
    if args.json:
        print(json.dumps(output, indent=2 if not args.quiet else None))
        sys.exit(exit_code)

    # Human-readable output
    print(f"🏥 Ochobot Health: {overall.upper()}")

    if checks['bot']['ok']:
        print(f"   Bot API: OK (@{checks['bot'].get('bot_username', '?')}, "
              f"{checks['bot']['response_time_ms']}ms)")
    else:
        print(f"   Bot API: DOWN — {checks['bot']['error']}")

    print(f"   Database: {'OK' if db_ok else 'FAIL'} "
          f"({checks['database']['size_mb']} MB"
          + (f", WAL {checks['database']['wal_size_mb']} MB)" if checks['database']['wal_size_mb'] > 0 else ")"))
    if checks['database'].get('warning'):
        print(f"   ⚠️  {checks['database']['warning']}")

    lock_info = checks['bot_lock']
    if lock_info['pid']:
        alive_str = 'running' if lock_info['alive'] else 'DEAD PID'
        print(f"   Bot lock: PID {lock_info['pid']} ({alive_str})")
    else:
        print(f"   Bot lock: {lock_info['error'] or 'not found'}")

    hb_info = checks['heartbeat']
    if hb_info['ok']:
        print(f"   Heartbeat: OK (umur {hb_info['age_seconds']:.0f} dtk)")
    else:
        print(f"   Heartbeat: {hb_info['error'] or 'tidak ada'}")

    conflict_info = checks['telegram_conflict']
    if conflict_info['ok']:
        print(f"   Konflik Telegram: 0 baru "
              f"(total {conflict_info['conflicts']})")
    else:
        print(f"   ⚠️  {conflict_info['error']}")

    print(f"   Disk: {checks['disk']['pct_free']}% free "
          f"({checks['disk']['free_mb']:.0f} MB free)")

    state = load_state()
    # --no-alert: health check yang dipakai saat deploy. Heartbeat bot
    # yang baru belum ada saat deploy, jadi statusnya bisa 'down'/'degraded'
    # sementara - dan alert-nya jadi palsu. Penghitung kegagalannya juga
    # tidak boleh disentuh, supaya timer tetap bisa kirim alert.
    if args.no_alert or not should_alert_now(args):
        log.info(f"Health check: {overall} | exit={exit_code} (tanpa alert)")
        sys.exit(exit_code)

    if overall == 'down' and admin_chat_id:
        consecutive_failures = state.get('consecutive_failures', 0) + 1
        state['consecutive_failures'] = consecutive_failures
        state['consecutive_degraded'] = 0
        save_state(state)

        should_alert = consecutive_failures == 1 or consecutive_failures >= 30
        if should_alert:
            svc_ok = get_bot_status_from_systemd()
            svc_status = "RUNNING" if svc_ok else "STOPPED"
            msg = (
                f"🔴 <b>Bot Ochobot DOWN!</b>\n\n"
                f"🕐 {now_wib.strftime('%d/%m %H:%M')} WIB\n"
                f"⏱️ Gagal #{consecutive_failures}x\n"
                f"⚙️ Service: {svc_status}\n\n"
                f"<i>Cek: journalctl -u bot-saham -n 30</i>"
            )
            send_alert(bot_token, admin_chat_id, msg)
            log.info(f"Alert sent for failure #{consecutive_failures}")
    elif overall == 'degraded' and admin_chat_id:
        # Bot hidup tapi ada masalah nyata: event loop macet, lock file
        # mati, atau ada dua instance yang berebut token. Ini bug
        # sungguhan - jadi dikirimi alert, tapi baru setelah 2 siklus
        # berturut-turut supaya tidak berkejut-kejut.
        consecutive_degraded = state.get('consecutive_degraded', 0) + 1
        state['consecutive_degraded'] = consecutive_degraded
        state['consecutive_failures'] = 0
        save_state(state)

        if consecutive_degraded >= 2:
            should_alert = (consecutive_degraded == 2 or
                            consecutive_degraded % 30 == 0)
            if should_alert:
                rincian = []
                if not hb_ok:
                    rincian.append(f"• Heartbeat: {hb_info.get('error')}")
                if not conflict_ok:
                    rincian.append(f"• {conflict_info.get('error')}")
                if not lock_ok:
                    rincian.append(f"• Lock file: {lock_info.get('error')}")
                if not db_ok:
                    rincian.append("• Database tidak bisa dibaca")
                msg = (
                    f"🟡 <b>Bot Ochobot DEGRADED</b>\n\n"
                    f"🕐 {now_wib.strftime('%d/%m %H:%M')} WIB\n"
                    f"⏱️ Degraded #{consecutive_degraded}x\n\n"
                    + "\n".join(rincian) +
                    f"\n\n<i>Cek: journalctl -u bot-saham -n 30</i>"
                )
                send_alert(bot_token, admin_chat_id, msg)
                log.info(f"Degraded alert sent (#{consecutive_degraded})")
    else:
        if state.get('consecutive_failures', 0) > 0:
            log.info(f"Bot recovered after {state['consecutive_failures']} failures")
        if state.get('consecutive_degraded', 0) > 0:
            log.info(f"Bot recovered after {state['consecutive_degraded']} degraded checks")
        state['consecutive_failures'] = 0
        state['consecutive_degraded'] = 0
        save_state(state)

    log.info(f"Health check: {overall} | exit={exit_code}")
    sys.exit(exit_code)


if __name__ == '__main__':
    main()
