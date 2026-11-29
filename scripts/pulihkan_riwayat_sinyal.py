#!/usr/bin/env python3
"""Pulihkan riwayat sinyal yang hilang dari snapshot harian.

Kenapa perlu: sebelum 28 November 2026, key sinyal cuma
`{PREFIX}_{ticker}_{user}` dan ditulis dengan `INSERT OR REPLACE`. Jadi
sinyal berikutnya untuk aset yang sama MENGHAPUS baris lama - lengkap
dengan outcome, jam TP/SL, dan harga exitnya. Di DB produksi 28 November
2026: `sqlite_sequence` 2564 vs 441 baris, jadi 2123 baris (83%) riwayat
hilang.

Yang tersisa: snapshot harian (folder `snapshots/`, satu file per hari).
Tiap snapshot menyimpan state sinyal per hari, jadi versi sinyal yang
sudah tertimpa masih ada di snapshot lama.

Skrip ini menyatukan semua versi dari seluruh snapshot, lalu memasukkan
versi yang tidak ada di DB sekarang sebagai baris baru dengan key unik
per instances sinyal (format yang dipakai bot sekarang).

CATATAN PENTING: outcome sinyal yang dipulihkan TIDAK diketahui - saat
snapshot itu diambil, sinyalnya masih dipantau ('open'), dan hasil exitnya
entah sudah terjadi atau belum. Jadi baris hasil pemulihan diberi outcome
'recovered': dihitung di statistik, tapi tidak masuk win/loss dan tidak
dimuat sebagai posisi aktif.

Usage (di dalam container, folder repo bot):
    # lihat dulu apa yang akan dipulihkan (tidak menulis apa pun)
    python scripts/pulihkan_riwayat_sinyal.py --db data/ochobot.db

    # benar-benar menulis
    python scripts/pulihkan_riwayat_sinyal.py --db data/ochobot.db --jalankan
"""
import argparse
import glob
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SNAPSHOT_DIR = 'snapshots'


def _row_version(row):
    """Versi sinyal: dua baris dengan key sama dianggap versi berbeda
    kalau waktu pembuatannya berbeda."""
    return row['created_at']


def collect_versions(snapshot_dir):
    """Kumpulkan semua versi sinyal dari seluruh snapshot.

    Returns: dict key -> list of row dict (versi paling lama dulu).
    """
    versions: dict[str, list[dict]] = {}
    files = sorted(glob.glob(os.path.join(snapshot_dir, 'bot_*.db')))
    if not files:
        return versions, []

    for path in files:
        try:
            con = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
            con.row_factory = sqlite3.Row
            rows = con.execute("SELECT * FROM signals").fetchall()
            con.close()
        except Exception as exc:
            print(f"  ! snapshot {os.path.basename(path)} gagal dibaca: {exc}")
            continue

        for row in rows:
            data = dict(row)
            key = data.get('key')
            if not key:
                continue
            bucket = versions.setdefault(key, [])
            if not any(_row_version(b) == _row_version(data) for b in bucket):
                bucket.append(data)
        print(f"  - {os.path.basename(path)}: {len(rows)} baris")
    return versions, files


def already_present(live_rows: dict[str, dict], snapshot_row: dict) -> bool:
    """True kalau versi ini sudah ada di DB sekarang."""
    live = live_rows.get(snapshot_row['key'])
    if not live:
        return False
    return bool(_row_version(live) == _row_version(snapshot_row))


def build_key(prefix: str, ticker: str, user_id: str, timeframe: str,
              created_at: str, taken: set) -> str:
    """Key unik per instances sinyal, sama formatnya dengan bot."""
    stamp = str(created_at or '').replace('-', '').replace(':', '').replace(
        ' ', '_')
    base = f"{prefix.rstrip('_')}_{ticker}_{user_id}_{timeframe}_{stamp}"
    key = base
    n = 1
    while key in taken:
        n += 1
        key = f"{base}_{n}"
    taken.add(key)
    return key


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default='data/ochobot.db',
                        help='path database bot yang mau dipulihkan')
    parser.add_argument('--snapshot-dir', default=SNAPSHOT_DIR,
                        help='folder snapshot harian')
    parser.add_argument('--jalankan', action='store_true',
                        help='tulis ke DB (tanpa flag ini hanya laporan)')
    args = parser.parse_args()

    if not os.path.exists(args.db):
        print(f"Database tidak ditemukan: {args.db}")
        return 1

    print('Membaca snapshot harian...')
    versions, files = collect_versions(args.snapshot_dir)
    if not files:
        print(f"Tidak ada snapshot di {args.snapshot_dir}")
        return 1

    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row
    live_rows = {r['key']: dict(r) for r in
                 con.execute("SELECT * FROM signals").fetchall()}
    taken = set(live_rows.keys())

    total_versi = sum(len(v) for v in versions.values())
    print(f"\nDB sekarang     : {len(live_rows)} baris")
    print(f"Versi di snapshot: {total_versi} ( unik per key: {len(versions)})")

    pulihkan = []
    for key, bucket in versions.items():
        # Versi paling baru di DB sekarang = yang sedang berjalan.
        # Sisanya (versi lama) = sinyal yang tertimpa -> dipulihkan.
        for row in sorted(bucket, key=lambda r: str(r.get('created_at') or '')):
            if already_present(live_rows, row):
                continue
            pulihkan.append(row)

    print(f"\nAkan dipulihkan: {len(pulihkan)} sinyal")

    if not args.jalankan:
        print("Mode laporan - tidak ada yang ditulis. "
              "Tambahkan --jalankan untuk menulis.")
        for row in pulihkan[:10]:
            print(f"  {row.get('key')}: {row.get('ticker')} "
                  f"harga {row.get('price')} @ {row.get('created_at')}")
        if len(pulihkan) > 10:
            print(f"  ... dan {len(pulihkan) - 10} lainnya")
        con.close()
        return 0

    tersisip = 0
    for row in pulihkan:
        prefix = 'CRYPTO_' if row.get('asset_type') == 'crypto' else 'STOCK_'
        extra = {}
        try:
            extra = json.loads(row.get('extra_data') or '{}')
        except Exception:
            pass
        user_id = extra.get('user_id') or '0'
        timeframe = extra.get('timeframe') or ''
        key = build_key(prefix, row.get('ticker') or 'UNKNOWN', user_id,
                        timeframe, row.get('created_at'), taken)
        con.execute("""
            INSERT INTO signals
            (key, ticker, name, asset_type, signal_type, price,
             target_price, tp1, tp2, tp3, stop_loss, score, quality,
             reason, extra_data, outcome)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'recovered')
        """, (key, row.get('ticker'), row.get('name'), row.get('asset_type'),
              row.get('signal_type'), row.get('price'), row.get('target_price'),
              row.get('tp1'), row.get('tp2'), row.get('tp3'),
              row.get('stop_loss'), row.get('score'), row.get('quality'),
              row.get('reason'), row.get('extra_data')))
        tersisip += 1

    con.commit()
    total = con.execute("SELECT COUNT(*) FROM signals").fetchone()[0]
    con.close()
    print(f"\n{tersisip} baris dipulihkan. Total sinyal sekarang: {total}")
    print("Catatan: outcome baris hasil pemulihan = 'recovered' (hasil exit "
          "tidak diketahui), jadi tidak masuk hitungan win/loss dan tidak "
          "dipantau sebagai posisi aktif.")
    return 0


if __name__ == '__main__':
    sys.exit(main())
