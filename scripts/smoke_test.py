#!/usr/bin/env python3
"""Smoke test: pipeline bot di environment bersih, dengan data live.

Unit test menjawab "apakah kode ini salah untuk data yang sudah
dipotong". Smoke test menjawab pertanyaan yang lain: "apakah pipeline-nya
benar-benar jalan di environment baru, dengan data dari provider
sungguhan".

Yang diperiksa:

1. TLS ke api.telegram.org - CA bundle runner harus valid. Kalau tidak,
   bot di server bisa gagal diam-diam (URL health check memuat token).
2. Token bot (kalau ada di environment) bentuknya benar + bot-nya
   menjawab getMe.
3. Data live dari Yahoo Finance.
4. Data live dari CoinGecko.
5. Mesin sinyal menghasilkan sinyal dari data live itu (tidak crash).
6. TP/SL hasil hitung masuk akal (TP berurutan, SL di sisi yang benar).
7. Aturan keluar bergerak: SL naik ke entry setelah TP1 kena.
8. Notifikasi bisa dirender dari data live (formatter vs data nyata).
9. Chart bisa dirender - matplotlib gampang patah di environment baru.
10. Toggle "Alert Favorit" dihormati di jalur produksi (tidak memanggil
    provider kalau user mematikan toggle-nya).

Exit codes:
  0 = tidak ada kegagalan (cek yang butuh token bisa di-skip)
  1 = ada yang gagal

Kalau provider sendiri sedang bermasalah (tidak ada data, rate limit),
itu dilaporkan sebagai SKIP dengan alasannya - bukan FAIL. Yang FAIL
adalah kode kita yang tidak bisa jalan: exception tak terduga, level yang
tidak masuk akal, atau toggle yang tidak dihormati.
"""
import argparse
import io
import json
import os
import subprocess
import sys
import traceback

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BOT_DIR = os.path.dirname(SCRIPT_DIR)
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding='utf-8', errors='replace')  # type: ignore[union-attr]
    except (AttributeError, ValueError, TypeError):
        pass

PASS = 'PASS'
SKIP = 'SKIP'
FAIL = 'FAIL'

# Provider yang sedang bermasalah -> SKIP, bukan FAIL.
class ProviderUnavailable(Exception):
    """Provider tidak mengembalikan data (rate limit, ticker hilang, dsb)."""


RESULTS: list[dict[str, str]] = []


def catat(status: str, nama: str, detail: str = '') -> None:
    RESULTS.append({'status': status, 'nama': nama, 'detail': detail})
    ikon = {PASS: 'OK  ', SKIP: 'SKIP', FAIL: 'GAGAL'}[status]
    print(f"[{ikon}] {nama}" + (f" - {detail}" if detail else ''), flush=True)


def jalankan(nama: str, fungsi):
    """Jalankan satu cek. Exception tak terduga = FAIL."""
    try:
        status, detail = fungsi()
    except ProviderUnavailable as exc:
        catat(SKIP, nama, str(exc))
        return
    except Exception as exc:
        catat(FAIL, nama, f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
        return
    catat(status, nama, detail)


# ---------------------------------------------------------------- TLS

def cek_tls() -> tuple[str, str]:
    """Verifikasi sertifikat ke api.telegram.org harus berhasil."""
    import ssl
    import urllib.request

    ctx = ssl.create_default_context()
    req = urllib.request.Request("https://api.telegram.org")
    with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
        # Server Telegram membalas 302/404 ke path root - yang penting
        # adalah TLS-nya handshake-nya berhasil.
        return PASS, f"handshake TLS ok (HTTP {resp.status})"


def cek_token_format() -> tuple[str, str]:
    """Token bot harus berbentuk <id>:<rahasia>."""
    token = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
    if not token:
        return SKIP, 'TELEGRAM_BOT_TOKEN tidak ada di environment ini'
    bagian = token.split(':', 1)
    if len(bagian) != 2 or not bagian[0].isdigit() or len(bagian[1]) < 20:
        return FAIL, f'bentuk token tidak sesuai: {token[:6]}...'
    return PASS, f'token id={bagian[0]}'


def cek_token_alive() -> tuple[str, str]:
    """Bot harus menjawab getMe."""
    token = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
    if not token:
        return SKIP, 'tidak ada token di environment ini'
    from scripts.health_check import check_bot_alive
    hasil = check_bot_alive(token)
    if hasil.get('ok'):
        return PASS, f"bot @{hasil.get('bot_username')} merespons"
    return FAIL, str(hasil.get('error'))


# ------------------------------------------------------- data live

def _yahoo(ticker: str, tries: int = 3):
    """Ambil data Yahoo. None/exception provider = ProviderUnavailable."""
    from services.crypto_service import crypto_service
    import time

    for sisa in range(tries):
        try:
            data = crypto_service.get_crypto_data(
                ticker, '1h', '1mo', skip_if_missing=False)
        except Exception as exc:
            if sisa == tries - 1:
                raise ProviderUnavailable(
                    f'Yahoo tidak bisa diambil: {type(exc).__name__}: {exc}')
            time.sleep(2)
            continue
        if data:
            return data
        if sisa == tries - 1:
            raise ProviderUnavailable(f'Yahoo tidak mengembalikan data untuk {ticker}')
        time.sleep(2)
    raise ProviderUnavailable(f'Yahoo tidak mengembalikan data untuk {ticker}')


def cek_data_yahoo() -> tuple[str, str]:
    """Data live dari Yahoo Finance harus lengkap dan masuk akal."""
    data = _yahoo('BTC-USD')
    harga = float(data.get('price') or 0)
    if harga <= 0:
        return FAIL, f'harga tidak valid: {harga}'
    atr = float(data.get('atr') or 0)
    rsi = data.get('rsi')
    bagian = f'harga ${harga:,.2f}'
    if atr > 0:
        bagian += f', ATR ${atr:,.4f} ({atr / harga * 100:.2f}%)'
    if rsi is not None:
        bagian += f', RSI {float(rsi):.1f}'
    if atr <= 0:
        return FAIL, f'ATR kosong - TP/SL tidak bisa dihitung ({bagian})'
    return PASS, bagian


def cek_data_coingecko() -> tuple[str, str]:
    """Data live dari CoinGecko harus bisa diambil."""
    from services.crypto_service import crypto_service

    # Peta ticker -> id CoinGecko harus terisi dulu. Di environment baru
    # cache-nya kosong, jadi panggilan ini sekaligus menguji jalur
    # pemuatan daftar pair (termasuk fallback-nya kalau CoinGecko mati).
    try:
        pairs = crypto_service.load_crypto_pairs()
    except Exception as exc:
        return FAIL, f'load_crypto_pairs melempar: {type(exc).__name__}: {exc}'
    if not pairs or len(pairs) < 10:
        return FAIL, (f'daftar pair hampir kosong '
                      f'({len(pairs) if pairs else 0}) - fallback coin juga '
                      'tidak termuat')
    try:
        data = crypto_service.get_crypto_data_coingecko_bulk(['BTC-USD'])
    except Exception as exc:
        raise ProviderUnavailable(
            f'CoinGecko tidak bisa diambil: {type(exc).__name__}: {exc}')
    if not data:
        raise ProviderUnavailable(
            'CoinGecko tidak mengembalikan data untuk BTC-USD '
            '(kemungkinan kena rate limit 4 request/menit)')
    isi = list(data.values())[0]
    harga = float(isi.get('price') or 0)
    if harga <= 0:
        return FAIL, f'harga CoinGecko tidak valid: {harga}'
    return PASS, f'bitcoin ${harga:,.2f} (daftar {len(pairs)} pair)'


# ------------------------------------------------------- pipeline

def cek_mesin_sinyal() -> tuple[str, str]:
    """Mesin sinyal harus menghasilkan sinyal dari data live."""
    from services.signal_service import signal_service

    data = _yahoo('BTC-USD')
    sinyal = signal_service.generate_crypto_signal(data)
    if not isinstance(sinyal, dict):
        return FAIL, f'sinyal bukan dict: {type(sinyal)}'
    arah = sinyal.get('signal')
    if arah not in ('BUY', 'SELL', 'HOLD', 'REVERSAL'):
        return FAIL, f'arah sinyal tidak dikenal: {arah!r}'
    kualitas = sinyal.get('quality')
    alasan = (sinyal.get('reason') or '')[:60]
    return PASS, f'{arah} (kualitas {kualitas}) - {alasan}'


def cek_tpsl() -> tuple[str, str]:
    """TP/SL dari data live harus masuk akal dan berurutan."""
    from services.signal_service import calc_tPSL

    data = _yahoo('BTC-USD')
    harga = float(data['price'])
    atr = float(data.get('atr') or 0)
    tpsl = calc_tPSL('BUY', harga, atr, timeframe='60')
    tp1 = tpsl.get('tp1')
    tp2 = tpsl.get('tp2')
    tp3 = tpsl.get('tp3')
    sl = tpsl.get('sl')
    if tp1 is None or tp2 is None or tp3 is None or sl is None:
        return FAIL, f'level tidak lengkap: {tpsl}'
    if not (tp1 < tp2 < tp3):
        return FAIL, f'TP tidak berurutan: {tp1} / {tp2} / {tp3}'
    if sl >= harga:
        return FAIL, f'SL_long {sl} bukan di bawah harga {harga}'
    if tp1 <= harga:
        return FAIL, f'TP1 {tp1} bukan di atas harga {harga}'
    return (PASS, f'entry ${harga:,.2f} | TP ${tp1:,.2f}/${tp2:,.2f}/'
                  f'${tp3:,.2f} | SL ${sl:,.2f}')


def cek_aturan_keluar() -> tuple[str, str]:
    """SL harus bergerak ke entry setelah TP1 kena."""
    from services.exit_manager import update_sl

    harga = 100.0
    sl_awal = 96.0
    setelah_tp1 = update_sl(sl_awal, harga, 'LONG',
                            {'tp1': True, 'tp2': False}, 103.0, 2.0, tp1=102.0)
    if abs(setelah_tp1 - harga) > 1e-9:
        return FAIL, f'SL setelah TP1 = {setelah_tp1}, harusnya {harga}'
    setelah_tp2 = update_sl(setelah_tp1, harga, 'LONG',
                            {'tp1': True, 'tp2': True}, 106.0, 2.0, tp1=102.0)
    if setelah_tp2 <= setelah_tp1:
        return FAIL, f'SL trailing tidak naik: {setelah_tp1} -> {setelah_tp2}'
    return PASS, f'SL {sl_awal} -> {setelah_tp1} (BE) -> {setelah_tp2} (trailing)'


def cek_notifikasi() -> tuple[str, str]:
    """Pesan harus bisa dirender dari data live."""
    from utils.formatters import format_unified_crypto_notification
    from services.signal_service import calc_tPSL

    data = _yahoo('BTC-USD')
    harga = float(data['price'])
    atr = float(data.get('atr') or 0)
    tpsl = calc_tPSL('BUY', harga, atr, timeframe='60')
    tp1 = tpsl.get('tp1')
    tp2 = tpsl.get('tp2')
    tp3 = tpsl.get('tp3')
    sl = tpsl.get('sl')
    if tp1 is None or tp2 is None or tp3 is None or sl is None:
        return FAIL, f'level tidak lengkap: {tpsl}'
    pesan = format_unified_crypto_notification(
        notif_type='BUY', ticker='BTC-USD', name='Bitcoin',
        entry=harga, current_price=harga,
        tp1=tp1, tp2=tp2, tp3=tp3, sl=sl,
        analysis_data={'indicators': {'atr': atr}})
    if 'BTC' not in pesan or len(pesan) < 100:
        return FAIL, f'pesan tidak lengkap ({len(pesan)} karakter)'
    return PASS, f'{len(pesan)} karakter, {pesan.count(chr(10))} baris'


def cek_chart() -> tuple[str, str]:
    """Chart harus bisa dirender (matplotlib gampang patah di env baru)."""
    from services.chart_service import chart_service

    try:
        buf = chart_service.generate_crypto_chart('BTC-USD', '1h', '1mo')
    except Exception as exc:
        return FAIL, f'{type(exc).__name__}: {exc}'
    # generate_crypto_chart mengembalikan BytesIO, bukan bytes.
    data = buf.getvalue() if hasattr(buf, 'getvalue') else bytes(buf or b'')
    if not data or len(data) < 5000:
        return FAIL, f'gambar terlalu kecil / kosong: {len(data)} byte'
    return PASS, f'PNG {len(data):,} byte'


# ------------------------------------------------- toggle di produksi

def cek_toggle_alert() -> tuple[str, str]:
    """Toggle 'Alert Favorit' harus dihormati jalur produksi.

    Kalau toggle mati, fungsi tidak boleh sampai memanggil provider -
    itu yang diuji di sini (provider-nya dipantau, bukan diganti).
    """
    import asyncio
    from handlers.scheduler import jobs_crypto

    dipanggil = []

    async def spy(*args, **kwargs):
        dipanggil.append(1)
        return {}

    class FakeBot:
        async def send_message(self, chat_id, text, **kwargs):
            dipanggil.append(1)

    class FakeApp:
        bot = FakeBot()

    asli_get_user = jobs_crypto._get_user_db
    asli_fetch = jobs_crypto.fetch_crypto_prices
    jobs_crypto.fetch_crypto_prices = spy
    try:
        # Toggle MATI -> tidak boleh menyentuh provider sama sekali.
        jobs_crypto._get_user_db = lambda: {
            '1': {'notif_alert_favorit': False,
                  'crypto_favorit': {'BTC-USD': 1.0}},
        }
        asyncio.run(jobs_crypto.check_crypto_favorit_alerts(FakeApp()))
        if dipanggil:
            return FAIL, 'toggle mati tapi provider tetap dipanggil'

        # Toggle HIDUP -> provider boleh dipanggil.
        jobs_crypto._get_user_db = lambda: {
            '1': {'notif_alert_favorit': True,
                  'crypto_favorit': {'BTC-USD': 1.0}},
        }
        asyncio.run(jobs_crypto.check_crypto_favorit_alerts(FakeApp()))
        if not dipanggil:
            return FAIL, 'toggle hidup tapi provider tidak dipanggil'
    finally:
        jobs_crypto._get_user_db = asli_get_user
        jobs_crypto.fetch_crypto_prices = asli_fetch
    return PASS, 'toggle mati = provider tidak dipanggil; toggle hidup = dipanggil'


def cek_env() -> tuple[str, str]:
    """Versi dependency harus cocok dengan requirements-lock.txt.

    Image bot dibangun untuk bot lain lalu dipakai ulang, jadi
    dependency-nya bisa berbeda dari requirements.txt. Kalau berbeda,
    CI menguji env yang bukan env produksi - ada kelas bug yang lolos
    CI tapi rusak di produksi.
    """
    from scripts.cek_env import (baca_lock, bandingkan, lock_berlaku,
                                versi_terpasang)

    if not lock_berlaku():
        return SKIP, ("lock file tidak berlaku untuk interpreter ini "
                      "(Python >= 3.14) - hanya produksi & CI yang "
                      "perlu Dicek")

    lock = baca_lock()
    if not lock:
        return FAIL, ("requirements-lock.txt tidak ada atau kosong - "
                      "CI dan bot jadi tidak terikat ke versi yang sama")
    beda = bandingkan(lock, versi_terpasang())
    if beda:
        detail = ', '.join(f"{paket} {tersedia} (lock {kunci})"
                           for paket, kunci, tersedia in beda)
        return FAIL, f"versi dependency beda dari lock file: {detail}"
    return PASS, f"{len(lock)} paket cocok dengan lock file"


def cek_health_check() -> tuple[str, str]:
    """scripts/health_check.py harus jalan dan keluar dengan kode yang wajar."""
    proses = subprocess.run(
        [sys.executable, os.path.join(SCRIPT_DIR, 'health_check.py'),
         '--json', '--quiet', '--no-alert'],
        capture_output=True, text=True, timeout=120, cwd=BOT_DIR)
    if proses.returncode not in (0, 1, 2):
        return FAIL, (f'kode keluar {proses.returncode}: '
                      f'{(proses.stderr or proses.stdout)[-300:]}')
    try:
        json.loads(proses.stdout)
    except Exception as exc:
        return FAIL, f'output bukan JSON yang valid: {exc}'
    return PASS, f'kode keluar {proses.returncode}, JSON valid'


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--json', action='store_true',
                        help='Output JSON (untuk mesin)')
    parser.add_argument('--offline', action='store_true',
                        help='Lewati cek yang butuh jaringan')
    args = parser.parse_args()

    offline = args.offline
    print('=' * 62)
    print('SMOKE TEST - pipeline bot dengan data live')
    print('=' * 62, flush=True)

    # --- yang tidak butuh jaringan ---
    jalankan('versi dependency cocok dengan lock file', cek_env)
    jalankan('toggle "Alert Favorit" dihormati', cek_toggle_alert)
    jalankan('aturan keluar (breakeven + trailing)', cek_aturan_keluar)
    jalankan('health_check.py jalan', cek_health_check)

    if not offline:
        jalankan('TLS ke api.telegram.org', cek_tls)
        jalankan('format token bot', cek_token_format)
        jalankan('bot menjawab getMe', cek_token_alive)
        jalankan('data live Yahoo Finance', cek_data_yahoo)
        jalankan('data live CoinGecko', cek_data_coingecko)
        jalankan('mesin sinyal dari data live', cek_mesin_sinyal)
        jalankan('TP/SL dari data live', cek_tpsl)
        jalankan('notifikasi dirender dari data live', cek_notifikasi)
        jalankan('chart dirender', cek_chart)
    else:
        print('(--offline: cek jaringan dilewati)', flush=True)

    gagal = [r for r in RESULTS if r['status'] == FAIL]
    dilewati = [r for r in RESULTS if r['status'] == SKIP]

    print('=' * 62, flush=True)
    print(f'lolos {len(RESULTS) - len(gagal) - len(dilewati)} | '
          f'dilewati {len(dilewati)} | gagal {len(gagal)}', flush=True)
    for r in dilewati:
        print(f'  dilewati: {r["nama"]} ({r["detail"]})', flush=True)
    for r in gagal:
        print(f'  GAGAL   : {r["nama"]} ({r["detail"]})', flush=True)

    if args.json:
        print(json.dumps({'results': RESULTS,
                          'failed': len(gagal),
                          'skipped': len(dilewati)}, indent=2))

    return 1 if gagal else 0


if __name__ == '__main__':
    sys.exit(main())
