#!/usr/bin/env python3
"""Cek versi dependency yang terpasang vs requirements-lock.txt.

Bot jalan di container dengan image yang dibangun untuk bot lain (Zulip),
jadi dependency-nya bukan hasil `pip install -r requirements.txt`. Kalau CI
menguji versi berbeda dari yang bot pakai, ada kelas bug yang lolos CI tapi
rusak di produksi - persis yang pernah terjadi dengan pandas (2.3.3 di bot,
3.0.3 di CI).

Exit codes:
  0 = semua versi cocok (atau --tulis)
  1 = ada versi yang berbeda
"""
import argparse
import io
import json
import os
import re
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BOT_DIR = os.path.dirname(SCRIPT_DIR)
LOCK_FILE = os.path.join(BOT_DIR, 'requirements-lock.txt')

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding='utf-8', errors='replace')  # type: ignore[union-attr]
    except (AttributeError, ValueError, TypeError):
        pass

# Nama paket yang dicek, sesuai urutan di lock file.
PAKET = ('python-telegram-bot', 'yfinance', 'pandas', 'numpy', 'requests',
         'matplotlib', 'Pillow', 'psutil')

# Lock file hanya berlaku untuk Python di bawah versi ini.
#
# Versi yang dikunci tidak punya wheel untuk Python 3.14, jadi laptop dev
# yang pakai 3.14 tidak bisa memakainya - dan tidak seharusnya diperiksa
# (memeriksanya cuma menghasilkan pesan yang membingungkan).
LOCK_MAX_PYTHON = (3, 14)

_BARIS_PIN = re.compile(r'^\s*([A-Za-z0-9_.\-]+)(?:\[[^\]]+\])?==([^\s;]+)')


def baca_lock(path: str = LOCK_FILE) -> dict:
    """Baca requirements-lock.txt -> {nama_paket: versi}."""
    hasil: dict = {}
    if not os.path.exists(path):
        return hasil
    with open(path, encoding='utf-8') as f:
        for baris in f:
            # Komentar dan baris kosong dilewati.
            m = _BARIS_PIN.match(baris)
            if m:
                hasil[m.group(1).lower()] = m.group(2)
    return hasil


def lock_berlaku() -> bool:
    """Apakah lock file ini berlaku untuk interpreter yang sedang jalan?

    Tidak berlaku untuk Python >= 3.14: versi yang dikunci tidak punya
    wheel untuk interpreter itu, jadi laptop dev tidak bisa memakainya
    dan tidak seharusnya diperiksa.
    """
    return sys.version_info < LOCK_MAX_PYTHON


def versi_terpasang() -> dict:
    """Versi paket yang benar-benar terpasang di environment ini."""
    import importlib.metadata as md

    hasil: dict = {}
    for paket in PAKET:
        try:
            hasil[paket.lower()] = md.version(paket)
        except md.PackageNotFoundError:
            hasil[paket.lower()] = None
    return hasil


def bandingkan(lock: dict, terpasang: dict) -> list:
    """-> [(paket, versi_lock, versi_terpasang)] untuk yang beda."""
    beda = []
    for paket, versi_lock in sorted(lock.items()):
        versi = terpasang.get(paket)
        if versi != versi_lock:
            beda.append((paket, versi_lock, versi))
    return beda


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--json', action='store_true',
                        help='Output JSON')
    parser.add_argument('--tulis', action='store_true',
                        help='Tulis ulang lock file dari versi terpasang')
    parser.add_argument('--lock', default=LOCK_FILE,
                        help='Path lock file (default requirements-lock.txt)')
    parser.add_argument('--paksa', action='store_true',
                        help='Periksa juga di Python yang tidak berlaku '
                             'untuk lock file (untuk testing)')
    args = parser.parse_args()

    terpasang = versi_terpasang()

    if not args.paksa and not lock_berlaku():
        versi_py = '.'.join(str(x) for x in sys.version_info[:3])
        print(f'Lock file tidak berlaku untuk Python {versi_py} '
              f'(hanya < {LOCK_MAX_PYTHON[0]}.{LOCK_MAX_PYTHON[1]}). '
              'Versi di lock file tidak punya wheel untuk interpreter ini, '
              'jadi tidak diperiksa.')
        return 0

    if args.tulis:
        baris = [
            '# Versi PERSIS yang dipakai bot di container produksi.',
            '#',
            '# DIBUAT OTOMATIS oleh scripts/cek_env.py --tulis - jangan diedit',
            '# manual. Jalankan perintah itu DI DALAM container bot, lalu',
            '# commit hasilnya.',
            '',
        ]
        for paket in PAKET:
            versi = terpasang.get(paket.lower())
            if not versi:
                print(f'ERROR: {paket} tidak terpasang', file=sys.stderr)
                return 1
            nama = paket if paket != 'python-telegram-bot' \
                else 'python-telegram-bot[job-queue]'
            baris.append(f'{nama}=={versi}')
        with open(args.lock, 'w', encoding='utf-8') as f:
            f.write('\n'.join(baris) + '\n')
        print(f'Lock file ditulis: {args.lock}')
        return 0

    lock = baca_lock(args.lock)
    if not lock:
        print(f'ERROR: lock file tidak ada atau kosong: {args.lock}',
              file=sys.stderr)
        return 1

    beda = bandingkan(lock, terpasang)
    if args.json:
        print(json.dumps({
            'lock': lock,
            'terpasang': terpasang,
            'beda': [{'paket': p, 'lock': l, 'terpasang': t}
                     for p, l, t in beda],
            'ok': not beda,
        }, indent=2))
        return 1 if beda else 0

    if beda:
        print('Versi dependency TIDAK COCOK dengan lock file:')
        for paket, versi_lock, versi in beda:
            print(f'  {paket}: lock={versi_lock} terpasang={versi}')
        print(f'\nLock file : {args.lock}')
        print('Kalau ini env produksi, jalankan: pip install -r '
              'requirements-lock.txt')
        print('Kalau ini env lain, lock file-nya perlu diperbarui: '
              'python scripts/cek_env.py --tulis')
        return 1

    print('Semua versi dependency cocok dengan lock file.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
