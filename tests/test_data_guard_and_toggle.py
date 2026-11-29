"""Penjaga kualitas data & toggle alert favorit.

Dua hal yang dulu tidak benar:

1. `find_data_problems` ada di utils/backtest.py tapi TIDAK PERNAH dipanggil
   - jadi ticker dengan data rusak (lonjakan harga > 300%, seri beku)
   ikut dihitung dan mengotori hasil ukur. Di SPEC, TIA dikecualikan
   manual "karena serinya rusak" - tidak ada yang menjaganya kalau
   serinya rusak lagi.

2. Toggle "Alert Favorit" di menu /notifikasi tidak pernah dicek di
   scheduler - user yang mematikan toggle-nya tetap dikirimi alert.
"""
import asyncio
import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _frame(closes, volume=None):
    """Frame OHLCV dengan index tanggal.

    Series-nya harus pakai index yang sama dengan DataFrame - kalau tidak,
    pandas me-reindex dan semua nilainya jadi NaN.
    """
    n = len(closes)
    idx = pd.date_range('2025-01-01', periods=n, freq='1D')
    close = pd.Series([float(c) for c in closes], index=idx)
    return pd.DataFrame({
        'Open': close,
        'High': close * 1.01,
        'Low': close * 0.99,
        'Close': close,
        'Volume': volume if volume is not None else [1000.0] * n,
    }, index=idx)


class TestFindDataProblems:
    def test_seri_bersih_aman(self):
        from utils.backtest import find_data_problems
        df = _frame([100 + i * 0.5 for i in range(80)])
        assert find_data_problems(df) == []

    def test_lonjakan_harga_terdeteksi(self):
        """Lonjakan > 300% = skala harga berubah / data rusak."""
        from utils.backtest import find_data_problems
        closes = [100.0] * 40 + [500.0] + [500.0] * 39
        masalah = find_data_problems(_frame(closes))
        assert masalah, "lonjakan harga besar harus terdeteksi"
        assert any('300%' in m for m in masalah)

    def test_seri_beku_terdeteksi(self):
        """Harga yang tidak bergerak sama sekali = ticker delist."""
        from utils.backtest import find_data_problems
        masalah = find_data_problems(_frame([100.0] * 80))
        assert masalah, "seri beku harus terdeteksi"
        assert any('beku' in m for m in masalah)

    def test_data_kosong_aman(self):
        from utils.backtest import find_data_problems
        assert find_data_problems(pd.DataFrame()) == []


class TestMeasurementScriptsUseGuard:
    """Skrip pengukuran harus memakai penjaga kualitas data."""

    @pytest.mark.parametrize("script", [
        os.path.join('scripts', 'backtest.py'),
        os.path.join('scripts', 'ukur_gerbang_tren.py'),
    ])
    def test_skrip_memakai_penjaga(self, script):
        path = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), script)
        src = open(path, encoding='utf-8').read()
        assert 'find_data_problems' in src, (
            f"{script} tidak memakai penjaga kualitas data - ticker dengan "
            "seri rusak akan ikut dihitung diam-diam")

    def test_ticker_rusak_lewat_di_ukur_gerbang(self):
        """Ticker dengan seri rusak harus dilewati, bukan dihitung."""
        from utils.backtest import find_data_problems

        baik = _frame([100 + i * 0.5 for i in range(80)])
        rusak = _frame([100.0] * 40 + [500.0] + [500.0] * 39)

        dilewati = []
        for ticker, df in (('RUSAK-USD', rusak), ('BAIK-USD', baik)):
            if find_data_problems(df):
                dilewati.append(ticker)

        assert 'RUSAK-USD' in dilewati, \
            "ticker dengan seri rusak harus dilewati"
        assert 'BAIK-USD' not in dilewati


class _FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append(text)


class _FakeApp:
    def __init__(self):
        self.bot = _FakeBot()


def _jam_pasar():
    """Waktu jam bursa (10:00 WIB, hari kerja)."""
    from datetime import datetime, timedelta, timezone
    wib = timezone(timedelta(hours=7))
    return datetime(2026, 10, 21, 10, 0, tzinfo=wib)


class TestAlertFavoritToggle:
    """Toggle 'Alert Favorit' harus benar-benar dihormati."""

    def test_saham_toggle_mati_tidak_kirim_alert(self, monkeypatch):
        from handlers.scheduler import jobs_stocks

        monkeypatch.setattr(jobs_stocks, 'now_wib', lambda: _jam_pasar())
        monkeypatch.setattr(jobs_stocks, '_get_user_db', lambda: {
            '1': {'notif_alert_favorit': False,
                  'favorit': {'AAA': 50.0}},
        })
        dipanggil = []
        monkeypatch.setattr(
            jobs_stocks.stock_service, 'get_stock_data_combined',
            lambda *a, **k: dipanggil.append(a) or None)

        asyncio.run(jobs_stocks.check_favorit_alerts(_FakeApp()))
        assert not dipanggil, (
            "toggle 'Alert Favorit' mati harusnya tidak ada harga yang "
            "diambil sama sekali")

    def test_saham_toggle_hidup_memang_mengecek(self, monkeypatch):
        from handlers.scheduler import jobs_stocks

        monkeypatch.setattr(jobs_stocks, 'now_wib', lambda: _jam_pasar())
        monkeypatch.setattr(jobs_stocks, '_get_user_db', lambda: {
            '1': {'notif_alert_favorit': True,
                  'favorit': {'AAA': 50.0}},
        })
        dipanggil = []
        monkeypatch.setattr(
            jobs_stocks.stock_service, 'get_stock_data_combined',
            lambda *a, **k: dipanggil.append(a) or None)

        asyncio.run(jobs_stocks.check_favorit_alerts(_FakeApp()))
        assert dipanggil, "toggle hidup harusnya harga tetap diambil"

    def test_crypto_toggle_mati_tidak_kirim_alert(self, monkeypatch):
        from handlers.scheduler import jobs_crypto

        monkeypatch.setattr(jobs_crypto, '_get_user_db', lambda: {
            '1': {'notif_alert_favorit': False,
                  'crypto_favorit': {'BTC-USD': 50000.0}},
        })
        dipanggil = []
        monkeypatch.setattr(
            jobs_crypto.crypto_service, 'get_crypto_data_combined',
            lambda *a, **k: dipanggil.append(a) or None)

        asyncio.run(jobs_crypto.check_crypto_favorit_alerts(_FakeApp()))
        assert not dipanggil, (
            "toggle 'Alert Favorit' mati harusnya tidak ada harga yang "
            "diambil sama sekali")
