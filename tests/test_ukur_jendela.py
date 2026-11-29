"""Pengukuran multi-jendela untuk aturan keluar.

Alasannya: hasil ukur di satu periode bisa kebetulan. Kalau kesimpulan
"sldiam vs SL bergerak" tidak berlaku di periode lain, fitur itu belum
layak jadi default.
"""
import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestFetchDateRange:
    """fetch_df harus bisa mengambil rentang tanggal eksplisit.

    `period` selalu memberi periode TERAKHIR (mis. 90d terakhir), jadi
    untuk menguji periode lain perlu rentang tanggal.
    """

    def test_start_end_dipakai_bukan_period(self, monkeypatch):
        import scripts.backtest as bt

        dipanggil = {}

        class FakeTicker:
            def __init__(self, ticker):
                pass

            def history(self, **kwargs):
                dipanggil.update(kwargs)
                n = 60
                idx = pd.date_range('2026-01-01', periods=n, freq='1D')
                close = pd.Series([100.0 + i for i in range(n)], index=idx)
                return pd.DataFrame({
                    'Open': close, 'High': close * 1.01, 'Low': close * 0.99,
                    'Close': close, 'Volume': [1000.0] * n,
                })

        import yfinance as yf
        monkeypatch.setattr(yf, 'Ticker', FakeTicker)

        df = bt.fetch_df('BTC-USD', '1h', '90d',
                         start='2026-01-01', end='2026-03-01')
        assert df is not None and not df.empty
        assert dipanggil.get('start') == '2026-01-01'
        assert dipanggil.get('end') == '2026-03-01'
        assert 'period' not in dipanggil, \
            "kalau start/end diberi, period tidak boleh dipakai"

    def test_period_dipakai_bila_tidak_ada_rentang(self, monkeypatch):
        import scripts.backtest as bt

        dipanggil = {}

        class FakeTicker:
            def __init__(self, ticker):
                pass

            def history(self, **kwargs):
                dipanggil.update(kwargs)
                n = 60
                idx = pd.date_range('2026-01-01', periods=n, freq='1D')
                close = pd.Series([100.0 + i for i in range(n)], index=idx)
                return pd.DataFrame({
                    'Open': close, 'High': close * 1.01, 'Low': close * 0.99,
                    'Close': close, 'Volume': [1000.0] * n,
                })

        import yfinance as yf
        monkeypatch.setattr(yf, 'Ticker', FakeTicker)

        bt.fetch_df('BTC-USD', '1h', '90d')
        assert dipanggil.get('period') == '90d'
        assert 'start' not in dipanggil


class TestWindowMetrics:
    """Perhitungan metrik jendela & penggabungannya."""

    def test_metrik_dasar(self):
        from scripts.ukur_aturan_keluar import _metrics
        trades = [
            {'outcome': 'tp3', 'exit_ret_pct': 5.0},
            {'outcome': 'sl', 'exit_ret_pct': -4.0},
            {'outcome': 'timeout', 'exit_ret_pct': 0.0},
        ]
        m = _metrics(trades, 0.0)
        assert m['n'] == 3
        assert m['timeout_pct'] == pytest.approx(100 / 3)
        # yang diputuskan: 1 win (5 > 0), 1 loss
        assert m['win_rate'] == pytest.approx(50.0)
        assert m['expectancy'] == pytest.approx((5.0 - 4.0 + 0.0) / 3)
        assert m['total'] == pytest.approx(1.0)
        # kurva ekuitas majemuk: 1.05 * 0.96 * 1.0 - 1
        assert m['equity'] == pytest.approx((1.05 * 0.96 - 1) * 100, rel=1e-6)

    def test_fee_dikurangi(self):
        from scripts.ukur_aturan_keluar import _metrics
        trades = [{'outcome': 'tp3', 'exit_ret_pct': 5.0}]
        m = _metrics(trades, 0.16)
        assert m['expectancy'] == pytest.approx(5.0 - 0.16)

    def test_gabung_menjumlahkan_ekuitas_jendela(self):
        """Ekuitas beberapa jendela digabung dengan mengalikan faktornya -
        sama dengan bot yang jalan terus tanpa jeda."""
        from scripts.ukur_aturan_keluar import _gabung
        a = dict(n=10, win_rate=20.0, timeout_pct=30.0, expectancy=-1.0,
                 total=-10.0, equity=-10.0)
        b = dict(n=10, win_rate=40.0, timeout_pct=20.0, expectancy=-2.0,
                 total=-20.0, equity=-20.0)
        g = _gabung([a, b])
        assert g['n'] == 20
        assert g['expectancy'] == pytest.approx(-1.5)
        # (1-0,10) * (1-0,20) - 1
        assert g['equity'] == pytest.approx((0.9 * 0.8 - 1) * 100)
        assert g['total'] == pytest.approx(-30.0)

    def test_gabung_kosong(self):
        from scripts.ukur_aturan_keluar import _gabung
        assert _gabung([]) is None
