"""Smoke test (scripts/smoke_test.py) harus tetap bisa dijalankan.

Smoke test dipakai CI sebagai gerbang sebelum deploy. Kalau script-nya
sendiri rusak (import gagal, cek yang throws), CI akan merah karena
alasan yang salah - dan orang lalu mematikan CI-nya. Jadi di sini
dipastikan script-nya jalan danChecks yang paling penting benar-benar
ada.
"""
import os
import subprocess
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO_ROOT, 'scripts', 'smoke_test.py')

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _run(*args):
    env = os.environ.copy()
    env['PYTHONIOENCODING'] = 'utf-8'
    return subprocess.run(
        [sys.executable, SCRIPT, *args],
        capture_output=True, text=True, timeout=300, cwd=REPO_ROOT, env=env)


class TestSmokeScriptJalan:
    def test_ada_dan_bisa_dijalankan(self):
        assert os.path.exists(SCRIPT), "scripts/smoke_test.py tidak ada"
        proses = _run('--offline')
        assert proses.returncode == 0, (
            "smoke test offline harus lolos:\n" + proses.stdout + proses.stderr)
        assert 'SMOKE TEST' in proses.stdout
        assert 'gagal 0' in proses.stdout, proses.stdout

    def test_output_json_valid(self):
        proses = _run('--offline', '--json')
        assert proses.returncode == 0, proses.stdout + proses.stderr
        awal = proses.stdout.index('{')
        import json
        data = json.loads(proses.stdout[awal:])
        assert data['failed'] == 0, data
        assert len(data['results']) >= 3

    def test_cek_yang_penting_ada(self):
        """Cek yang menutupi risiko nyata harus ada, bukan dihapus diam-diam."""
        with open(SCRIPT, encoding='utf-8') as f:
            isi = f.read()
        for nama in ('cek_tls', 'cek_token_format', 'cek_data_yahoo',
                     'cek_data_coingecko', 'cek_mesin_sinyal', 'cek_tpsl',
                     'cek_aturan_keluar', 'cek_notifikasi', 'cek_chart',
                     'cek_toggle_alert', 'cek_health_check'):
            assert f'def {nama}(' in isi, f"cek {nama} hilang dari smoke test"

    def test_tidak_mengirim_pesan_telegram_sungguhan(self):
        """Smoke test tidak boleh mengirim pesan ke user sungguhan."""
        with open(SCRIPT, encoding='utf-8') as f:
            isi = f.read()
        # Semua pengiriman harus lewat bot palsu (FakeBot).
        assert 'send_message' in isi, "kalau ada pengiriman, harus lewat FakeBot"
        assert 'FakeBot' in isi
        assert 'ApplicationBuilder' not in isi, (
            "smoke test tidak boleh membangun bot Telegram sungguhan")
        assert 'run_polling' not in isi


class TestSmokeCekIndividual:
    """Cek yang tidak butuh jaringan harus bisa dipanggil langsung."""

    def test_toggle_dihormati(self):
        sys.path.insert(0, os.path.join(REPO_ROOT, 'scripts'))
        import smoke_test
        status, detail = smoke_test.cek_toggle_alert()
        assert status == smoke_test.PASS, detail

    def test_aturan_keluar(self):
        sys.path.insert(0, os.path.join(REPO_ROOT, 'scripts'))
        import smoke_test
        status, detail = smoke_test.cek_aturan_keluar()
        assert status == smoke_test.PASS, detail

    def test_token_tanpa_env_dilewati(self):
        sys.path.insert(0, os.path.join(REPO_ROOT, 'scripts'))
        import smoke_test
        lama = os.environ.pop('TELEGRAM_BOT_TOKEN', None)
        try:
            status, detail = smoke_test.cek_token_format()
            assert status == smoke_test.SKIP, detail
        finally:
            if lama is not None:
                os.environ['TELEGRAM_BOT_TOKEN'] = lama

    def test_token_bentuk_salah_ditolak(self):
        sys.path.insert(0, os.path.join(REPO_ROOT, 'scripts'))
        import smoke_test
        lama = os.environ.get('TELEGRAM_BOT_TOKEN')
        os.environ['TELEGRAM_BOT_TOKEN'] = 'bukan-token'
        try:
            status, detail = smoke_test.cek_token_format()
            assert status == smoke_test.FAIL, detail
        finally:
            if lama is None:
                os.environ.pop('TELEGRAM_BOT_TOKEN', None)
            else:
                os.environ['TELEGRAM_BOT_TOKEN'] = lama
