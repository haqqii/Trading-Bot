"""Bot yang mati harus kelihatan - dan harus dinyalakan ulang.

Dua hal yang dulu tidak ada:

1. `main()` menangkap exception apa pun tapi berakhir dengan exit code 0,
   jadi
   systemd (`Restart=on-failure`) menganggapnya "berhenti normal" dan TIDAK
   pernah menyalakan ulang bot yang sudah mati.

2. Health check cuma cek `getMe` ke Telegram. Itu tetap berhasil walau
   bot-nya macet atau sedang berebut getUpdates dengan instance lain -
   jadi bot yang diam dilaporkan "sehat".
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestMainExitCode:
    """main() harus mengembalikan kode exit non-zero kalau gagal start."""

    @pytest.fixture(autouse=True)
    def restore_log_factory(self):
        """main() memasang log record factory global - pulihkan setelah test.

        Kalau tidak, test log_tag yang jalan sesudahnya ikut kena prefix
        dan gagal.
        """
        import logging
        previous = logging.getLogRecordFactory()
        yield
        logging.setLogRecordFactory(previous)

    def test_token_hilang_keluar_dengan_kode_1(self, monkeypatch):
        import main as bot_main
        monkeypatch.setattr(bot_main, 'BOT_TOKEN', 'YOUR_BOT_TOKEN_HERE')
        assert bot_main.main() == 1, (
            "token hilang harus keluar dengan kode 1, bukan 0 - kalau 0, "
            "systemd tidak akan pernah menyalakan ulang bot")

    def test_exception_saat_start_keluar_dengan_kode_1(self, monkeypatch):
        import main as bot_main

        monkeypatch.setattr(bot_main, 'BOT_TOKEN', '123456:FAKE-TOKEN')
        # Paksa gagal saat memuat daftar saham - sebelum ada request
        # jaringan ke Telegram.
        class Boom:
            def load_stocks(self):
                raise RuntimeError("data saham rusak")
        monkeypatch.setattr(bot_main, 'stock_service', Boom())
        monkeypatch.setattr(bot_main, 'acquire_lock', lambda: True)

        assert bot_main.main() == 1, (
            "exception saat start harus keluar dengan kode 1, bukan 0")

    def test_lock_ditolak_keluar_dengan_kode_1(self, monkeypatch):
        import main as bot_main

        monkeypatch.setattr(bot_main, 'BOT_TOKEN', '123456:FAKE-TOKEN')
        monkeypatch.setattr(bot_main, 'acquire_lock', lambda: False)
        assert bot_main.main() == 1

    def test_main_tidak_mengunci_saat_di_import(self):
        """Import main.py tidak boleh menulis lock file.

        Dulu lock diambil waktu modul di-import, jadi import saja sudah
        mengubah state bot - dan membikin test ikut mengunci bot yang
        sedang jalan.
        """
        src = open(os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            'main.py'), encoding='utf-8').read()
        # Penulisan lock harus di dalam fungsi, bukan di level modul.
        module_level = []
        tree = __import__('ast').parse(src)
        for node in tree.body:
            if isinstance(node, __import__('ast').With):
                module_level.append(node.lineno)
        assert not module_level, (
            f"main.py menulis lock file di level modul (baris {module_level}) "
            "- harusnya di dalam main()")


class TestHeartbeat:
    """Heartbeat - tanda event loop bot masih hidup."""

    def test_tulis_baca_dan_umur(self, tmp_path):
        from utils.heartbeat import (write_heartbeat, read_heartbeat,
                                     heartbeat_age)
        assert write_heartbeat(str(tmp_path))
        data = read_heartbeat(str(tmp_path))
        assert data is not None
        assert data['pid'] == os.getpid()
        age = heartbeat_age(str(tmp_path))
        assert age is not None and 0 <= age < 5

    def test_umur_naik_kapan_heartbeat_basi(self, tmp_path):
        from utils.heartbeat import (write_heartbeat, heartbeat_age,
                                     heartbeat_path)
        write_heartbeat(str(tmp_path))
        path = heartbeat_path(str(tmp_path))
        data = json.load(open(path, encoding='utf-8'))
        data['last_beat'] = (datetime.now(timezone.utc)
                             - timedelta(minutes=30)).isoformat()
        json.dump(data, open(path, 'w', encoding='utf-8'))
        age = heartbeat_age(str(tmp_path))
        assert age is not None and age > 1700

    def test_tidak_ada_file_umur_none(self, tmp_path):
        from utils.heartbeat import heartbeat_age
        assert heartbeat_age(str(tmp_path)) is None

    def test_file_rusak_umur_none(self, tmp_path):
        from utils.heartbeat import heartbeat_age, heartbeat_path
        path = heartbeat_path(str(tmp_path))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            f.write('{bukan json')
        assert heartbeat_age(str(tmp_path)) is None

    def test_penghitung_conflict(self):
        from utils.heartbeat import record_conflict, conflict_count
        sebelum = conflict_count()
        record_conflict()
        assert conflict_count() == sebelum + 1


class TestHealthCheckDetectsDeadBot:
    """Health check harus bisa bedakan 'bot hidup' dari 'bot diam'."""

    @pytest.fixture
    def hc(self, tmp_path, monkeypatch):
        import scripts.health_check as health
        monkeypatch.setattr(health, 'BOT_DIR', str(tmp_path))
        monkeypatch.setattr(health, 'STATE_FILE',
                            str(tmp_path / 'health_state.json'))
        monkeypatch.setattr(health, 'BOT_LOCK', str(tmp_path / 'bot.lock'))
        monkeypatch.setattr(health, 'DB_FILE', str(tmp_path / 'ochobot.db'))
        return health

    def test_heartbeat_basi_berarti_bot_mati(self, hc, tmp_path):
        """Bot yang event loop-nya macet harus terdeteksi.

        getMe ke Telegram tetap SUKSES dalam kasus ini - makanya
        heartbeat yang jadi penentu.
        """
        from utils.heartbeat import write_heartbeat, heartbeat_path
        write_heartbeat(str(tmp_path))
        path = heartbeat_path(str(tmp_path))
        data = json.load(open(path, encoding='utf-8'))
        data['last_beat'] = (datetime.now(timezone.utc)
                             - timedelta(minutes=20)).isoformat()
        json.dump(data, open(path, 'w', encoding='utf-8'))

        hasil = hc.check_heartbeat()
        assert not hasil['ok']
        assert 'basi' in (hasil['error'] or '')

    def test_heartbeat_segar_berarti_bot_hidup(self, hc, tmp_path):
        from utils.heartbeat import write_heartbeat
        write_heartbeat(str(tmp_path))
        hasil = hc.check_heartbeat()
        assert hasil['ok'], hasil['error']

    def test_heartbeat_belum_ada_berarti_bukan_mati(self, hc):
        """Bot yang baru start belum punya heartbeat - jangan dianggap mati."""
        hasil = hc.check_heartbeat()
        assert not hasil['ok']
        assert hasil['age_seconds'] is None, (
            "heartbeat yang belum ada = bot mungkin baru start, bukan mati")

    def test_conflict_baru_terdeteksi(self, hc, tmp_path):
        """Dua instance berebut token harus terdeteksi."""
        from utils.heartbeat import write_heartbeat
        write_heartbeat(str(tmp_path), conflicts=5)
        # Baseline: 3 conflict sudah pernah tercatat
        os.makedirs(os.path.dirname(hc.STATE_FILE), exist_ok=True)
        with open(hc.STATE_FILE, 'w', encoding='utf-8') as f:
            json.dump({'conflict_count': 3}, f)

        hasil = hc.check_telegram_conflict()
        assert not hasil['ok']
        assert hasil['new_conflicts'] == 2

    def test_conflict_yang_sudah_tercatat_tidak_ulang(self, hc, tmp_path):
        from utils.heartbeat import write_heartbeat
        write_heartbeat(str(tmp_path), conflicts=5)
        with open(hc.STATE_FILE, 'w', encoding='utf-8') as f:
            json.dump({'conflict_count': 5}, f)
        hasil = hc.check_telegram_conflict()
        assert hasil['ok'], "conflict lama tidak boleh dihitung lagi"

    def test_status_bersih_pakai_semua_check(self, hc, tmp_path):
        """Status akhir harus considers heartbeat + conflict, bukan cuma getMe."""
        import inspect
        src = inspect.getsource(hc.main)
        assert "'heartbeat'" in src and "'telegram_conflict'" in src
