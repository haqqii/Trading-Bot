"""Heartbeat bot - tanda bahwa event loop masih hidup.

Job scheduler menulis file ini tiap menit. Health check membacanya: kalau
filenya basi, berarti event loop bot macet (mis. ada panggilan blocking
di dalam handler) atau prosesnya mati.

Kenapa perlu: `getMe` ke Telegram tetap SUKSES walau bot-nya sedang
berebut `getUpdates` dengan instance lain (error "Conflict"), jadi check
berbasis API tidak bisa membedakan bot yang sehat dari bot yang diam.

File-nya juga menyimpan jumlah error Conflict Telegram - itu gejala dua
instance bot yang pakai token sama, dan salah satunya diam total.
"""
import json
import os
from datetime import datetime, timezone

HEARTBEAT_FILENAME = 'heartbeat.json'

# Heartbeat dianggap basi setelah 5 menit. Job scheduler menulis tiap
# menit, jadi 5 menit memberi toleransi untuk satu-dua job yang lambat
# tanpa menandai bot sebagai mati.
HEARTBEAT_MAX_AGE_SECONDS = 300

# Penghitung error Conflict Telegram (dua instance berebut getUpdates).
_conflicts = {'count': 0}


def heartbeat_path(base_dir: str | None = None) -> str:
    """Lokasi file heartbeat."""
    if base_dir:
        return os.path.join(base_dir, 'data', HEARTBEAT_FILENAME)
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(repo, 'data', HEARTBEAT_FILENAME)


def record_conflict() -> int:
    """Catat satu error Conflict Telegram. Return: totalsofar."""
    _conflicts['count'] += 1
    return _conflicts['count']


def conflict_count() -> int:
    """Jumlah error Conflict Telegram sejak proses start."""
    return _conflicts['count']


def write_heartbeat(base_dir: str | None = None, **extra) -> bool:
    """Tulis heartbeat. Dipanggil job scheduler tiap menit."""
    path = heartbeat_path(base_dir)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = {
            'last_beat': datetime.now(timezone.utc).isoformat(),
            'pid': os.getpid(),
            'conflicts': conflict_count(),
        }
        payload.update(extra)
        # Tulis ke file sementara lalu rename - supaya health check
        # tidak pernah membaca file yang separuh tertulis.
        tmp = f"{path}.tmp"
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(payload, f)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def read_heartbeat(base_dir: str | None = None) -> dict | None:
    """Baca heartbeat. None kalau file tidak ada / rusak."""
    path = heartbeat_path(base_dir)
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def heartbeat_age(base_dir: str | None = None) -> float | None:
    """Umur heartbeat dalam detik.

    None kalau file tidak ada atau tidak bisa dibaca - ini yang membuat
    health check menandai bot sebagai "tidak ada tanda kehidupan".
    """
    data = read_heartbeat(base_dir)
    if not data:
        return None
    raw = data.get('last_beat')
    if not raw:
        return None
    try:
        ts = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - ts).total_seconds()
