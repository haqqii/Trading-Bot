"""Lock file dependency harus benar-benar mengikat CI ke env produksi.

Image bot dibangun untuk bot lain lalu dipakai ulang, jadi dependency
bot bukan hasil `pip install -r requirements.txt`. Kalau CI tetap
install dari requirements.txt, CI bisa menguji versi berbeda dari yang
bot pakai - kelas bug yang lolos CI lalu rusak di produksi.
"""
import os
import re
import subprocess
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCK = os.path.join(REPO_ROOT, 'requirements-lock.txt')
REQ = os.path.join(REPO_ROOT, 'requirements.txt')
sys.path.insert(0, os.path.join(REPO_ROOT, 'scripts'))

import cek_env  # noqa: E402


class TestLockFile:
    def test_ada_dan_tidak_kosong(self):
        assert os.path.exists(LOCK), "requirements-lock.txt tidak ada"
        isi = open(LOCK, encoding='utf-8').read()
        assert isi.strip(), "requirements-lock.txt kosong"

    def test_semua_paket_terpakai_bot_ada_di_lock(self):
        """Semua dependency runtime yang bot pakai harus ada di lock."""
        lock = cek_env.baca_lock(LOCK)
        for paket in cek_env.PAKET:
            assert paket.lower() in lock, \
                f"{paket} tidak ada di lock file"

    def test_versinya_pin_eksak(self):
        """Harus '==', bukan range - range bisaGeser sendiri."""
        isi = open(LOCK, encoding='utf-8').read()
        baris_pin = [b for b in isi.splitlines()
                     if b.strip() and not b.strip().startswith('#')]
        assert baris_pin, "lock file tidak punya isi"
        for baris in baris_pin:
            assert '==' in baris, \
                f"lock file harus pakai '==': {baris}"
            assert not re.search(r'[<>=!~]', baris.split('==')[1]), \
                f"versi di lock file harus eksak: {baris}"

    def test_paket_sama_dengan_requirements(self):
        """Paket di lock file harus sama dengan yang ada di requirements.txt.

        Kalau requirements.txt nambah paket baru dan lock file lupa,
        CI akan install env yang tidak sama dengan produksi.
        """
        isi = open(REQ, encoding='utf-8').read()
        dari_req = set()
        for m in re.finditer(r'^([A-Za-z0-9_.\-]+)', isi, re.M):
            nama = m.group(1).lower()
            if nama in ('#', ''):
                continue
            dari_req.add(nama)
        # Buang yang cuma komentar.
        dari_req = {n for n in dari_req if n not in ('python-telegram-bot[job-queue]',)}
        lock = set(cek_env.baca_lock(LOCK))
        kurang = dari_req - lock - {'python-telegram-bot'}
        assert not kurang, \
            f"paket ini ada di requirements.txt tapi tidak di lock file: {kurang}"


class TestBandingkan:
    def test_versi_cocok_tidak_diberi_tandai(self):
        lock = {'pandas': '2.3.3'}
        assert cek_env.bandingkan(lock, {'pandas': '2.3.3'}) == []

    def test_versi_beda_diberi_tandai(self):
        lock = {'pandas': '2.3.3'}
        beda = cek_env.bandingkan(lock, {'pandas': '3.0.3'})
        assert beda == [('pandas', '2.3.3', '3.0.3')]

    def test_paket_hilang_ikut_diberi_tandai(self):
        lock = {'pandas': '2.3.3'}
        beda = cek_env.bandingkan(lock, {'pandas': None})
        assert beda == [('pandas', '2.3.3', None)]


class TestCli:
    def _jalan(self, *args):
        return subprocess.run(
            [sys.executable, os.path.join(REPO_ROOT, 'scripts', 'cek_env.py'),
             '--paksa', *args],
            capture_output=True, text=True, timeout=120, cwd=REPO_ROOT)

    def test_lock_yang_cocok_keluar_0(self, tmp_path):
        lock = tmp_path / "lock.txt"
        lock.write_text("pandas==%s\n" % cek_env.versi_terpasang()['pandas'])
        hasil = self._jalan('--lock', str(lock))
        assert hasil.returncode == 0, hasil.stdout + hasil.stderr

    def test_lock_yang_beda_keluar_1_dengan_pesan_jelas(self, tmp_path):
        lock = tmp_path / "lock.txt"
        lock.write_text("pandas==0.0.1\n")
        hasil = self._jalan('--lock', str(lock))
        assert hasil.returncode == 1, hasil.stdout + hasil.stderr
        assert 'TIDAK COCOK' in hasil.stdout, hasil.stdout
        assert 'pandas' in hasil.stdout, hasil.stdout

    def test_lock_hilang_keluar_1(self, tmp_path):
        hasil = self._jalan('--lock', str(tmp_path / "tidak-ada.txt"))
        assert hasil.returncode == 1, hasil.stdout + hasil.stderr
        gabung = (hasil.stdout + hasil.stderr).lower()
        assert 'tidak ada' in gabung, gabung

    def test_output_json_valid(self, tmp_path):
        lock = tmp_path / "lock.txt"
        lock.write_text("pandas==0.0.1\n")
        hasil = self._jalan('--lock', str(lock), '--json')
        assert hasil.returncode == 1
        import json
        data = json.loads(hasil.stdout)
        assert data['ok'] is False
        assert data['beda'][0]['paket'] == 'pandas'


class TestSmokeTestPakaiLock:
    def test_smoke_test_mengecek_lock_file(self):
        """Smoke test harus memanggil cek_env - kalau tidak, penyimpangan
        versi di produksi tidak ketahuan."""
        isi = open(os.path.join(REPO_ROOT, 'scripts', 'smoke_test.py'),
                   encoding='utf-8').read()
        assert 'cek_env' in isi, "smoke test tidak memanggil cek_env"
        assert 'requirements-lock.txt' in isi or 'baca_lock' in isi
