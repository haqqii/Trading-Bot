#!/bin/bash
# Deploy bot ke Oracle VM. Dipakai GitHub Actions (workflow_dispatch) atau manual.
#
#   bash deploy/ci-deploy.sh deploy [sha]   -> install commit, update dependency, restart
#   bash deploy/ci-deploy.sh health          -> tunggu bot sehat, rollback otomatis kalau gagal
#   bash deploy/ci-deploy.sh rollback        -> kembalikan ke commit sebelumnya
set -eu

# Path dan nama service TIDAK seragam antar VM:
#   - deploy.sh (setup manual)  -> /home/ubuntu/Trading-Bot, service 'ochobot'
#   - deploy/bot-saham.service  -> /home/ubuntu/bot-saham, service 'bot-saham'
# Karena script ini dipakai workflow yang tidak boleh menebak, keduanya
# DIDETEKSI dari isi unit systemd. Env BOT_DIR/SERVICE tetap bisa
# dipakai untuk memaksa.
BOT_DIR="${BOT_DIR:-}"
SERVICE="${SERVICE:-}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-150}"
HEALTH_INTERVAL="${HEALTH_INTERVAL:-10}"
MODE="${1:-deploy}"
TARGET_SHA="${2:-}"

log() { printf '[%s] %s\n' "$(date '+%H:%M:%S')" "$*"; }

# Nama kandidat service, urut dari yang paling mungkin.
SERVICE_KANDIDAT="bot-saham ochobot ochobot-trading trading-bot"

# Kandidat lokasi bot.
DIR_KANDIDAT="/home/ubuntu/bot-saham /home/ubuntu/Trading-Bot /home/ubuntu/trading-bot /opt/ochobot"

# Unit systemd untuk sebuah service (kosong kalau tidak ada).
_unit_isi() {
    systemctl cat "$1" 2>/dev/null || true
}

# Path bot dari unit: WorkingDirectory lebih dulu, lalu dirname dari
# ExecStart.
_dir_dari_unit() {
    _unit_isi "$1" \
        | grep -m1 '^WorkingDirectory=' \
        | sed 's|^WorkingDirectory=||' \
        | sed 's|/*$||' \
        | grep -v '^$' || true
}

# Deteksi service: yang pertama unitnya ada.
_deteksi_service() {
    if [ -n "$SERVICE" ]; then
        echo "$SERVICE"
        return 0
    fi
    for nama in $SERVICE_KANDIDAT; do
        if _unit_isi "$nama" | grep -q '^ExecStart='; then
            echo "$nama"
            return 0
        fi
    done
    return 1
}

# Deteksi path bot: dari unit dulu, lalu dari kandidat direktori.
_deteksi_dir() {
    if [ -n "$BOT_DIR" ]; then
        echo "$BOT_DIR"
        return 0
    fi
    dari_unit=$(_dir_dari_unit "$SERVICE")
    if [ -n "$dari_unit" ] && [ -f "$dari_unit/main.py" ]; then
        echo "$dari_unit"
        return 0
    fi
    for d in $DIR_KANDIDAT; do
        if [ -f "$d/main.py" ]; then
            echo "$d"
            return 0
        fi
    done
    return 1
}

if ! SERVICE=$(_deteksi_service); then
    log "ERROR: tidak ada unit systemd bot di server ini."
    log "  Dicoba: $SERVICE_KANDIDAT"
    log "  Kalau nama service-nya lain, jalankan dengan: SERVICE=<nama> bash ci-deploy.sh ..."
    exit 1
fi

if ! BOT_DIR=$(_deteksi_dir); then
    log "ERROR: folder bot tidak ditemukan."
    log "  Dicoba: $DIR_KANDIDAT"
    log "  Kalau posisinya lain, jalankan dengan: BOT_DIR=<path> bash ci-deploy.sh ..."
    exit 1
fi

STATE_FILE="$BOT_DIR/data/.last_deployed_sha"

log "Bot  : $BOT_DIR"
log "Servis: $SERVICE"

cd "$BOT_DIR"
mkdir -p data logs

# Interpreter yang dipakai service (venv atau system python), biar dependency
# diinstall ke tempat yang sama dengan yang dipakai bot saat jalan.
service_python() {
    bin=$(_unit_isi "$SERVICE" \
        | grep -m1 '^ExecStart=' \
        | sed 's/^ExecStart=//' \
        | awk '{print $1}' || true)
    if [ -n "$bin" ] && [ -x "$bin" ]; then
        echo "$bin"
        return 0
    fi
    # Unit-nya tidak menyebut python yang bisa dipakai -> pakai venv
    # di folder bot kalau ada.
    for c in "$BOT_DIR/venv/bin/python" "$BOT_DIR/.venv/bin/python"; do
        if [ -x "$c" ]; then
            echo "$c"
            return 0
        fi
    done
    echo python3
}

install_deps() {
    py=$(service_python)
    log "Install dependency dengan $py"
    "$py" -m pip install --disable-pip-version-check -r requirements.txt \
        || "$py" -m pip install --disable-pip-version-check --break-system-packages -r requirements.txt
    # Catat versi yang benar-benar ter-resolve. requirements.txt memakai
    # rentang (batas atas versi mayor), jadi versi tweaknya bisa berubah
    # tiap deploy - dan perubahan pandas/yfinance bisa mengubah angka
    # sinyal. Log ini bikin perubahannya kelihatan.
    log "Versi dependency terpasang:"
    "$py" -m pip list --format=freeze 2>/dev/null \
        | grep -iE '^(python-telegram-bot|yfinance|pandas|numpy|requests|matplotlib|pillow|psutil)=' \
        | sed 's/^/  /' || true
}

check_tls() {
    """Cek apakah interpreter bisa melakukan koneksi TLS terverifikasi.

    Health check ke Telegram memakai URL yang memuat token bot, jadi
    sertifikatnya WAJIB dicek. Kalau CA bundle server usang, koneksinya
    gagal - lebih baik deploy dibatalkan sekarang dengan pesan yang
    jelas daripada bot-nya nanti gagal silence.
    """
    py=$(service_python)
    "$py" - <<'PYEOF'
import ssl
import sys
import urllib.request

try:
    ctx = ssl.create_default_context()
    req = urllib.request.Request("https://api.telegram.org")
    with urllib.request.urlopen(req, timeout=15, context=ctx):
        pass
except Exception as exc:
    print(f"  TLS error: {type(exc).__name__}: {exc}", file=sys.stderr)
    sys.exit(1)
sys.exit(0)
PYEOF
}

do_rollback() {
    if [ ! -s "$STATE_FILE" ]; then
        log "ROLLBACK: commit sebelumnya tidak tercatat, skip"
        return 1
    fi
    prev=$(cat "$STATE_FILE")
    log "ROLLBACK: kembali ke commit $prev"
    git checkout -f master </dev/null
    git reset --hard "$prev" </dev/null
    install_deps || log "ROLLBACK: install dependency gagal, tetap restart"
    sudo -n systemctl restart "$SERVICE"
    log "ROLLBACK selesai, service direstart"
}

wait_healthy() {
    attempts=$(( ${1:-$HEALTH_TIMEOUT} / HEALTH_INTERVAL + 1 ))
    py=$(service_python)
    while [ "$attempts" -gt 0 ]; do
        attempts=$((attempts - 1))
        if systemctl is-active --quiet "$SERVICE"; then
            set -a
            . "$BOT_DIR/.env" 2>/dev/null || true
            set +a
            if "$py" scripts/health_check.py --json --quiet --no-alert; then
                log "Health check: SEHAT"
                return 0
            fi
            log "Health check belum lolos, ulangi $HEALTH_INTERVAL detik lagi"
        else
            log "Service $SERVICE belum active, tunggu $HEALTH_INTERVAL detik"
        fi
        sleep "$HEALTH_INTERVAL"
    done
    log "Health check GAGAL sampai timeout"
    return 1
}

case "$MODE" in
    deploy)
        git rev-parse HEAD > "$STATE_FILE"
        log "Commit sebelumnya: $(cat "$STATE_FILE")"
        target="${TARGET_SHA:-origin/master}"
        log "Deploy $target"
        GIT_TERMINAL_PROMPT=0 git fetch --quiet origin master </dev/null
        git checkout -f master </dev/null
        git reset --hard "$target" </dev/null
        log "Sekarang di commit $(git rev-parse HEAD)"
        if ! install_deps; then
            log "Install dependency gagal, rollback"
            do_rollback || true
            exit 1
        fi
        if ! check_tls; then
            log "Verifikasi TLS ke Telegram gagal - deploy dibatalkan"
            log "  Perbaikannya: sudo apt-get install --reinstall ca-certificates"
            log "  (verifikasi sertifikat TIDAK boleh dimatikan - token bot ada di URL)"
            exit 1
        fi
        sudo -n systemctl restart "$SERVICE"
        log "Service $SERVICE direstart, cek kesehatan di step berikutnya"
        ;;
    health)
        if wait_healthy "$HEALTH_TIMEOUT"; then
            exit 0
        fi
        log "Health check gagal -> rollback otomatis"
        do_rollback || true
        exit 1
        ;;
    rollback)
        do_rollback
        ;;
    preflight)
        # Cek dulu apa yang akan dipakai, sebelum ada yang diubah. Semua
        # masalah konfigurasi muncul di sini, bukan di tengah deploy.
        py=$(service_python)
        log "Bot       : $BOT_DIR"
        log "Servis    : $SERVICE"
        log "Python    : $py"
        log "Commit    : $(git rev-parse --short HEAD 2>/dev/null || echo '?')"
        log "Origin    : $(git remote get-url origin 2>/dev/null || echo 'TIDAK ADA')"
        if sudo -n true 2>/dev/null; then
            log "Sudo      : ok (tanpa password)"
        else
            log "Sudo      : TIDAK bisa tanpa password - restart service akan gagal"
        fi
        if [ -f "$BOT_DIR/main.py" ]; then
            log "main.py   : ada"
        else
            log "ERROR: main.py tidak ada di $BOT_DIR"
            exit 1
        fi
        if [ -f "$BOT_DIR/requirements.txt" ]; then
            log "requirements.txt : ada"
        else
            log "ERROR: requirements.txt tidak ada di $BOT_DIR"
            exit 1
        fi
        if git remote get-url origin >/dev/null 2>&1; then
            log "Remote origin : ada"
        else
            log "ERROR: repo ini tidak punya remote 'origin' - git fetch akan gagal"
            exit 1
        fi
        log "Preflight OK"
        ;;
    *)
        echo "Mode tidak dikenal: $MODE (pilihan: deploy|health|rollback)" >&2
        exit 2
        ;;
esac
