#!/bin/bash
# Deploy bot ke Oracle VM. Dipakai GitHub Actions (workflow_dispatch) atau manual.
#
#   bash deploy/ci-deploy.sh deploy [sha]   -> install commit, update dependency, restart
#   bash deploy/ci-deploy.sh health          -> tunggu bot sehat, rollback otomatis kalau gagal
#   bash deploy/ci-deploy.sh rollback        -> kembalikan ke commit sebelumnya
set -eu

BOT_DIR="${BOT_DIR:-/home/ubuntu/bot-saham}"
SERVICE="${SERVICE:-bot-saham}"
STATE_FILE="$BOT_DIR/data/.last_deployed_sha"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-150}"
HEALTH_INTERVAL="${HEALTH_INTERVAL:-10}"
MODE="${1:-deploy}"
TARGET_SHA="${2:-}"

cd "$BOT_DIR"
mkdir -p data logs

log() { printf '[%s] %s\n' "$(date '+%H:%M:%S')" "$*"; }

# Interpreter yang dipakai service (venv atau system python), biar dependency
# diinstall ke tempat yang sama dengan yang dipakai bot saat jalan.
service_python() {
    bin=$(systemctl cat "$SERVICE" 2>/dev/null \
        | grep -m1 '^ExecStart=' \
        | sed 's/^ExecStart=//' \
        | awk '{print $1}' || true)
    if [ -n "$bin" ] && [ -x "$bin" ]; then
        echo "$bin"
    else
        echo python3
    fi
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
    *)
        echo "Mode tidak dikenal: $MODE (pilihan: deploy|health|rollback)" >&2
        exit 2
        ;;
esac
