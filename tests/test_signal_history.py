"""Riwayat sinyal harus tersimpan - regression test untuk INSERT OR REPLACE.

Dulu key sinyal cuma prefix+ticker+user dan ditulis dengan
INSERT OR REPLACE - sinyal berikutnya untuk aset yang sama MENGHAPUS baris
lama (bersama outcome, jam TP/SL, dan harga exitnya). Di DB produksi 83%
baris history hilang karena itu (sqlite_sequence=2564 vs 441 baris).
"""
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture
def temp_db():
    """Database sementara - jangan sentuh DB bot yang sedang jalan."""
    with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as f:
        db_path = f.name
    from db import Database
    db = Database(db_path)
    db.initialize()
    yield db, db_path
    db.close()
    try:
        os.unlink(db_path)
    except OSError:
        pass


def _save(db, key, price=100.0, tf='240'):
    """Simpan satu sinyal aktif."""
    return db.save_active_signal(
        key=key, ticker='BTC-USD', asset_type='crypto',
        signal_type='BUY', price=price, tp1=price * 1.01,
        tp2=price * 1.02, tp3=price * 1.03, sl=price * 0.97,
        score=55, quality='MODERATE', reason='test',
        extra_data={'user_id': '1', 'timeframe': tf, 'direction': 'LONG'},
        name='Bitcoin')


class TestSignalHistory:
    """Riwayat sinyal harus tersimpan."""

    def test_two_signals_same_ticker_keep_both_rows(self, temp_db):
        db, _ = temp_db
        _save(db, 'CRYPTO_BTC-USD_1_240_1')
        _save(db, 'CRYPTO_BTC-USD_1_240_2')
        rows = db.get_all_signals()
        assert len(rows) == 2, "sinyal kedua harus baris baru, bukan replace"

    def test_closed_signal_survives_new_signal(self, temp_db):
        """Yang penting: sinyal yang sudah tutup tidak hilang."""
        db, _ = temp_db
        _save(db, 'CRYPTO_BTC-USD_1_240_1')
        db.save_signal_outcome('CRYPTO_BTC-USD_1_240_1', 'tp3',
                               closed_price=103.0)

        # Sinyal berikutnya untuk aset yang sama
        _save(db, 'CRYPTO_BTC-USD_1_240_2')

        rows = db.get_all_signals()
        assert len(rows) == 2
        lama = rows['CRYPTO_BTC-USD_1_240_1']
        assert lama['outcome'] == 'tp3'
        assert lama['closed_price'] == pytest.approx(103.0)
        assert lama['tp3_hit_at'] is not None
        baru = rows['CRYPTO_BTC-USD_1_240_2']
        assert baru['outcome'] == 'open'
        assert baru['closed_price'] is None

    def test_upsert_same_key_keeps_outcome(self, temp_db):
        """Sinyal yang sama disimpan ulang: outcome & jam TP tidak hilang."""
        db, _ = temp_db
        _save(db, 'CRYPTO_BTC-USD_1_240_1')
        db.save_signal_outcome('CRYPTO_BTC-USD_1_240_1', 'tp1')

        _save(db, 'CRYPTO_BTC-USD_1_240_1', price=101.0)

        row = db.get_all_signals()['CRYPTO_BTC-USD_1_240_1']
        assert row['outcome'] == 'tp1', "outcome tidak boleh direset"
        assert row['tp1_hit_at'] is not None, "jam TP tidak boleh hilang"
        assert row['price'] == pytest.approx(101.0), "data sinyal diperbarui"

    def test_stats_melihat_riwayat_lama(self, temp_db):
        db, _ = temp_db
        _save(db, 'CRYPTO_BTC-USD_1_240_1')
        db.save_signal_outcome('CRYPTO_BTC-USD_1_240_1', 'tp3',
                               closed_price=103.0)
        _save(db, 'CRYPTO_BTC-USD_1_240_2')

        stats = db.get_signal_stats('crypto')
        assert stats['total'] == 2
        assert stats['tp3_count'] == 1
        assert stats['open'] == 1
        assert stats['closed'] == 1

    def test_superseded_terhitung_tanpa_masuk_win_rate(self, temp_db):
        db, _ = temp_db
        _save(db, 'CRYPTO_BTC-USD_1_240_1')
        db.save_signal_outcome('CRYPTO_BTC-USD_1_240_1', 'superseded',
                               closed_price=100.0)
        stats = db.get_signal_stats('crypto')
        assert stats['superseded_count'] == 1
        assert stats['closed'] == 0, \
            "posisi yang digantikan bukan win/loss market"

    def test_active_signals_dimuat_setelah_restart(self, temp_db):
        """Sinyal yang masih hidup harus bisa dipulihkan setelah restart."""
        db, _ = temp_db
        _save(db, 'CRYPTO_BTC-USD_1_240_1')
        _save(db, 'CRYPTO_BTC-USD_1_60_2', tf='60')
        aktif = db.load_active_signals()
        assert len(aktif) == 2
        assert 'CRYPTO_BTC-USD_1_240_1' in aktif
        assert 'CRYPTO_BTC-USD_1_60_2' in aktif

    def test_prune_menyisakan_yang_sudah_tutup(self, temp_db):
        db, _ = temp_db
        _save(db, 'CRYPTO_BTC-USD_1_240_1')
        db.save_signal_outcome('CRYPTO_BTC-USD_1_240_1', 'tp3',
                               closed_price=103.0)
        with db._get_conn() as conn:
            conn.execute(
                "UPDATE signals SET created_at = '2000-01-01 00:00:00' "
                "WHERE key = 'CRYPTO_BTC-USD_1_240_1'")

        pruned = db.prune_signal_history(keep_days=90)
        assert pruned == 1
        assert len(db.get_all_signals()) == 0

    def test_prune_tidak_menyentuh_posisi_hidup(self, temp_db):
        db, _ = temp_db
        _save(db, 'CRYPTO_BTC-USD_1_240_1')
        with db._get_conn() as conn:
            conn.execute(
                "UPDATE signals SET created_at = '2000-01-01 00:00:00' "
                "WHERE key = 'CRYPTO_BTC-USD_1_240_1'")

        assert db.prune_signal_history(keep_days=90) == 0
        assert len(db.get_all_signals()) == 1, \
            "posisi yang masih dipantau tidak boleh dihapus"


class TestSignalKey:
    """Key sinyal unik per instances sinyal."""

    def test_key_unik(self):
        from handlers.scheduler._common import make_signal_key
        a = make_signal_key('CRYPTO', 'BTC-USD', '1', '240')
        b = make_signal_key('CRYPTO', 'BTC-USD', '1', '240')
        assert a != b

    def test_key_memuat_timeframe(self):
        from handlers.scheduler._common import make_signal_key
        key = make_signal_key('CRYPTO', 'BTC-USD', '1', '240')
        assert key.startswith('CRYPTO_BTC-USD_1_240')

    def test_key_unik_antar_timeframe(self):
        from handlers.scheduler._common import make_signal_key
        a = make_signal_key('CRYPTO', 'BTC-USD', '1', '240')
        b = make_signal_key('CRYPTO', 'BTC-USD', '1', '60')
        assert a != b, "ganti timeframe tidak boleh menimpa key yang lama"

    def test_prefix_asset_type_tetap_terbaca(self):
        """Prefix CRYPTO_/STOCK_ dipakai db.py & command_handlers.py."""
        from handlers.scheduler._common import make_signal_key
        assert make_signal_key('CRYPTO', 'BTC-USD', '1',
                               '240').startswith('CRYPTO_')
        assert make_signal_key('STOCK', 'BBCA.JK', '1',
                               '240').startswith('STOCK_')

    def test_find_active_position_dua_timeframe(self):
        """Posisi aktif dicari timeframe apa pun - satu aset satu posisi."""
        from handlers.scheduler._common import find_active_position
        signals = {
            'CRYPTO_BTC-USD_1_240_1': {
                'ticker_raw': 'BTC-USD', 'user_id': '1', 'timeframe': '240'},
        }
        found = find_active_position(signals, '1', 'BTC-USD')
        assert found is not None
        assert found[0] == 'CRYPTO_BTC-USD_1_240_1'

        # User lain bukan posisi yang sama
        assert find_active_position(signals, '2', 'BTC-USD') is None
        # Ticker lain juga bukan
        assert find_active_position(signals, '1', 'ETH-USD') is None


class TestAutoSaveKeepsHistory:
    """Auto-save (tiap 5 menit) tidak boleh mengosongkan kolom sinyal.

    Auto-save menulis ulang baris yang sama dengan dict sinyal in-memory.
    Dict itu tidak punya key 'score' - skornya ada di 'buy_score'/
    'sell_score'. Kalau diteruskan apa adanya, kolom 'score' jadi NULL dan
    riwayat sinyal yang disimpan tidak berguna.
    """

    def test_score_dari_buy_score_longan(self):
        from handlers.command_handlers import _signal_score
        sig = {'buy_score': 72, 'sell_score': 10, 'direction': 'LONG'}
        assert _signal_score(sig) == 72

    def test_score_dari_sell_score_untuk_short(self):
        from handlers.command_handlers import _signal_score
        sig = {'buy_score': 72, 'sell_score': 10, 'direction': 'SHORT'}
        assert _signal_score(sig) == 10

    def test_score_langsung_dipakai_kalau_ada(self):
        from handlers.command_handlers import _signal_score
        assert _signal_score({'score': 55, 'buy_score': 72}) == 55

    def test_auto_save_tidak_mengosongkan_score(self, temp_db, monkeypatch):
        """Auto-save untuk sinyal yang sama tidak boleh null-kan score."""
        import handlers.command_handlers as ch

        db, _ = temp_db
        monkeypatch.setattr(ch, 'db', db)
        monkeypatch.setattr(ch, 'user_data_db', {})

        key = 'CRYPTO_BTC-USD_1_240_1'
        _save(db, key)
        baris = db.get_all_signals()[key]
        assert baris['score'] == pytest.approx(55)

        # Auto-save menulisi ulang baris yang sama
        monkeypatch.setattr(ch, 'last_buy_signals', {
            key: {
                'ticker_raw': 'BTC-USD', 'type': 'crypto',
                'signal_type': 'BUY', 'entry': 100.0,
                'tp1': 101.0, 'tp2': 102.0, 'tp3': 103.0, 'sl': 97.0,
                'name': 'Bitcoin', 'quality': 'MODERATE',
                'buy_score': 72, 'sell_score': 10, 'direction': 'LONG',
                'timeframe': '240', 'user_id': '1', 'reason': 'alasan uji',
                'atr': 2.5, 'is_reversal': False,
            },
        })
        ch.save_user_data()

        baris = db.get_all_signals()[key]
        assert baris['score'] == pytest.approx(72), \
            "auto-save tidak boleh mengosongkan kolom score"
        assert baris['reason'] == 'alasan uji', \
            "auto-save tidak boleh mengosongkan kolom reason"
        assert baris['outcome'] == 'open', \
            "auto-save tidak boleh mereset outcome"


class TestRecoveryScript:
    """Skrip pemulihan riwayat dari snapshot harian."""

    @staticmethod
    def _make_snapshot(path, rows):
        import sqlite3
        con = sqlite3.connect(path)
        con.execute("""
            CREATE TABLE signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT UNIQUE NOT NULL,
                ticker TEXT, name TEXT, asset_type TEXT, signal_type TEXT,
                price REAL, target_price REAL, tp1 REAL, tp2 REAL, tp3 REAL,
                stop_loss REAL, score REAL, quality TEXT, reason TEXT,
                extra_data TEXT, outcome TEXT,
                tp1_hit_at TEXT, tp2_hit_at TEXT, tp3_hit_at TEXT,
                sl_hit_at TEXT, closed_at TEXT, closed_price REAL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)
        """)
        con.executemany(
            "INSERT INTO signals (key, ticker, asset_type, signal_type, price,"
            " tp1, tp2, tp3, stop_loss, score, quality, reason, extra_data,"
            " outcome, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows)
        con.commit()
        con.close()

    def test_pulihkan_menambah_baris_yang_hilang(self, tmp_path):
        import sqlite3
        import subprocess
        import sys as _sys
        import os as _os

        repo = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
        snap_dir = tmp_path / 'snapshots'
        snap_dir.mkdir()
        extra = ('{"user_id": "1", "timeframe": "240", '
                 '"direction": "LONG"}')

        # Snapshot 1: versi lama sinyal BTC (masih 'open')
        self._make_snapshot(str(snap_dir / 'bot_2026-01-01.db'), [
            ('CRYPTO_BTC-USD_1', 'BTC-USD', 'crypto', 'BUY', 100.0,
             101.0, 102.0, 103.0, 97.0, 55, 'MODERATE', 'alasan', extra,
             'open', '2026-01-01 10:00:00'),
        ])
        # Snapshot 2: versi baru (sinyal sama, Created_at berbeda)
        self._make_snapshot(str(snap_dir / 'bot_2026-01-02.db'), [
            ('CRYPTO_BTC-USD_1', 'BTC-USD', 'crypto', 'BUY', 110.0,
             111.0, 112.0, 113.0, 107.0, 60, 'STRONG', 'alasan2', extra,
             'tp3', '2026-01-02 10:00:00'),
        ])

        # DB "produksi": hanya versi baru yang tersisa
        live = tmp_path / 'live.db'
        con = sqlite3.connect(str(live))
        con.execute("""
            CREATE TABLE signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT UNIQUE NOT NULL,
                ticker TEXT, name TEXT, asset_type TEXT, signal_type TEXT,
                price REAL, target_price REAL, tp1 REAL, tp2 REAL, tp3 REAL,
                stop_loss REAL, score REAL, quality TEXT, reason TEXT,
                extra_data TEXT, outcome TEXT,
                tp1_hit_at TEXT, tp2_hit_at TEXT, tp3_hit_at TEXT,
                sl_hit_at TEXT, closed_at TEXT, closed_price REAL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)
        """)
        con.execute(
            "INSERT INTO signals (key, ticker, asset_type, signal_type, price,"
            " tp1, tp2, tp3, stop_loss, score, quality, reason, extra_data,"
            " outcome, created_at)"
            " VALUES ('CRYPTO_BTC-USD_1','BTC-USD','crypto','BUY',110.0,"
            " 111.0,112.0,113.0,107.0,60,'STRONG','alasan2',?,'tp3',"
            " '2026-01-02 10:00:00')", (extra,))
        con.commit()
        con.close()

        result = subprocess.run(
            [_sys.executable, _os.path.join(repo, 'scripts',
                                            'pulihkan_riwayat_sinyal.py'),
             '--db', str(live), '--snapshot-dir', str(snap_dir), '--jalankan'],
            capture_output=True, text=True, cwd=repo, timeout=120)
        assert result.returncode == 0, result.stdout + result.stderr

        con = sqlite3.connect(str(live))
        rows = con.execute("SELECT key, price, outcome FROM signals").fetchall()
        con.close()
        assert len(rows) == 2, "versi lama harus dipulihkan"
        recovered = [r for r in rows if r[2] == 'recovered']
        assert len(recovered) == 1
        assert recovered[0][1] == 100.0
        assert recovered[0][0].startswith('CRYPTO_BTC-USD_1_240_')
