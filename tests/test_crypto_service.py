"""
Unit tests for services/crypto_service.py
Tests crypto data fetching service structure and utility functions.
"""
import sys
import os
import time
import logging
from unittest.mock import patch, MagicMock

import pytest

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestCryptoServiceInit:
    """Tests for CryptoService initialization."""

    def test_init_creates_instance(self):
        """Should create instance without errors."""
        from services.crypto_service import CryptoService
        service = CryptoService()
        assert service is not None

    def test_init_has_cache(self):
        """Instance should have cache references."""
        from services.crypto_service import CryptoService
        service = CryptoService()
        assert service.cache is not None
        assert service.usd_cache is not None

    def test_init_empty_pairs(self):
        """Instance should start with empty crypto_pairs."""
        from services.crypto_service import CryptoService
        service = CryptoService()
        assert isinstance(service.crypto_pairs, dict)
        assert len(service.crypto_pairs) == 0

    def test_init_empty_coingecko_ids(self):
        """Instance should start with empty coingecko_ids."""
        from services.crypto_service import CryptoService
        service = CryptoService()
        assert isinstance(service.coingecko_ids, dict)
        assert len(service.coingecko_ids) == 0

    def test_init_empty_major_crypto(self):
        """Instance should start with empty major_crypto set."""
        from services.crypto_service import CryptoService
        service = CryptoService()
        assert isinstance(service.major_crypto, set)
        assert len(service.major_crypto) == 0

    def test_init_not_loaded(self):
        """Service should not be loaded initially."""
        from services.crypto_service import CryptoService
        service = CryptoService()
        assert service._crypto_loaded is False

    def test_singleton_exists(self):
        """Singleton instance should exist."""
        from services.crypto_service import crypto_service
        assert crypto_service is not None


class TestFallbackCryptoPairs:
    """Tests for _FALLBACK_CRYPTO_PAIRS constant."""

    def test_fallback_pairs_is_dict(self):
        """Fallback pairs should be a dict."""
        from services.crypto_service import _FALLBACK_CRYPTO_PAIRS
        assert isinstance(_FALLBACK_CRYPTO_PAIRS, dict)

    def test_fallback_contains_bitcoin(self):
        """Should contain BTC-USD."""
        from services.crypto_service import _FALLBACK_CRYPTO_PAIRS
        assert 'BTC-USD' in _FALLBACK_CRYPTO_PAIRS

    def test_fallback_contains_ethereum(self):
        """Should contain ETH-USD."""
        from services.crypto_service import _FALLBACK_CRYPTO_PAIRS
        assert 'ETH-USD' in _FALLBACK_CRYPTO_PAIRS

    def test_fallback_values_are_tuples(self):
        """Values should be (name, coingecko_id) tuples."""
        from services.crypto_service import _FALLBACK_CRYPTO_PAIRS
        for key, value in _FALLBACK_CRYPTO_PAIRS.items():
            assert isinstance(value, tuple)
            assert len(value) == 2
            name, cg_id = value
            assert isinstance(name, str)
            assert isinstance(cg_id, str)

    def test_fallback_pair_format(self):
        """Keys should be in XXX-USD format."""
        from services.crypto_service import _FALLBACK_CRYPTO_PAIRS
        for key in _FALLBACK_CRYPTO_PAIRS.keys():
            assert '-USD' in key


class TestCryptoServiceMethods:
    """Tests for CryptoService methods existence."""

    def test_has_get_crypto_data(self):
        """Should have get_crypto_data method."""
        from services.crypto_service import CryptoService
        assert hasattr(CryptoService, 'get_crypto_data')

    def test_has_get_crypto_data_combined(self):
        """Should have get_crypto_data_combined method."""
        from services.crypto_service import CryptoService
        assert hasattr(CryptoService, 'get_crypto_data_combined')

    def test_has_load_crypto_pairs(self):
        """Should have load_crypto_pairs method."""
        from services.crypto_service import CryptoService
        assert hasattr(CryptoService, 'load_crypto_pairs')

    def test_has_get_usd_idr_rate(self):
        """Should have get_usd_idr_rate method."""
        from services.crypto_service import CryptoService
        assert hasattr(CryptoService, 'get_usd_idr_rate')

    def test_all_methods_callable(self):
        """All public methods should be callable."""
        from services.crypto_service import CryptoService
        service = CryptoService()
        for method_name in ['get_crypto_data', 'get_crypto_data_combined',
                            'load_crypto_pairs', 'get_usd_idr_rate']:
            method = getattr(service, method_name)
            assert callable(method)


class TestGetCryptoDataCombined:
    """Tests for get_crypto_data_combined routing logic."""

    def test_yahoo_data_returns_first(self):
        """If Yahoo returns valid data, should return Yahoo result."""
        from services.crypto_service import CryptoService
        service = CryptoService()

        yahoo_data = {
            'price': 50000,
            'rsi': 55,
            'name': 'Bitcoin'
        }
        cg_called = []

        def mock_yahoo(ticker, *args, **kwargs):
            return yahoo_data

        def mock_cg(ticker, priority=False):
            cg_called.append(ticker)
            return None

        service.get_crypto_data = mock_yahoo
        service.get_crypto_data_coingecko = mock_cg

        result = service.get_crypto_data_combined('BTC-USD', '1h', '1d')

        # Should use Yahoo data
        assert result is not None
        assert result['source'] == 'yahoo'
        assert result['price'] == 50000
        # Should NOT call CoinGecko
        assert len(cg_called) == 0

    def test_falls_back_to_coingecko(self):
        """Should fall back to CoinGecko if Yahoo fails."""
        from services.crypto_service import CryptoService
        service = CryptoService()

        cg_data = {
            'price': 49000,
            'rsi': 60,
            'name': 'Bitcoin'
        }

        def mock_yahoo(ticker, *args, **kwargs):
            return None

        def mock_cg(ticker, priority=False):
            return cg_data

        service.get_crypto_data = mock_yahoo
        service.get_crypto_data_coingecko = mock_cg

        result = service.get_crypto_data_combined('BTC-USD', '1h', '1d')

        assert result is not None
        assert result['price'] == 49000

    def test_returns_none_when_all_fail(self):
        """Should return None when both fail."""
        from services.crypto_service import CryptoService
        service = CryptoService()

        service.get_crypto_data = lambda *args, **kwargs: None
        service.get_crypto_data_coingecko = lambda x, priority=False: None

        result = service.get_crypto_data_combined('BTC-USD', '1h', '1d')
        assert result is None

    def test_rejects_yahoo_with_invalid_rsi(self):
        """Yahoo data with NaN RSI should fall back to CoinGecko."""
        import math
        from services.crypto_service import CryptoService
        service = CryptoService()

        # Yahoo returns data but RSI is NaN
        yahoo_data = {'price': 50000, 'rsi': float('nan'), 'name': 'Bitcoin'}

        cg_called = []
        cg_data = {'price': 49000, 'rsi': 55, 'name': 'Bitcoin'}

        service.get_crypto_data = lambda *args, **kwargs: yahoo_data
        service.get_crypto_data_coingecko = lambda x, priority=False: (cg_called.append(x) or cg_data)

        result = service.get_crypto_data_combined('BTC-USD', '1h', '1d')

        # Should fall back to CoinGecko because Yahoo RSI is invalid
        assert len(cg_called) == 1

    def test_rejects_yahoo_with_zero_rsi(self):
        """Yahoo data with RSI=0 should fall back to CoinGecko."""
        from services.crypto_service import CryptoService
        service = CryptoService()

        # Yahoo returns data but RSI is 0
        yahoo_data = {'price': 50000, 'rsi': 0, 'name': 'Bitcoin'}

        cg_called = []

        service.get_crypto_data = lambda *args, **kwargs: yahoo_data
        service.get_crypto_data_coingecko = lambda x, priority=False: (cg_called.append(x) or {'price': 49000, 'rsi': 55})

        service.get_crypto_data_combined('BTC-USD', '1h', '1d')

        # Should fall back because RSI is 0
        assert len(cg_called) == 1


class TestGetUsdIdrRate:
    """Tests for USD/IDR rate fetching."""

    def test_returns_number(self):
        """Should return a numeric rate."""
        from services.crypto_service import CryptoService
        service = CryptoService()

        # Mock to return a fixed rate
        service.usd_cache.set = MagicMock()

        with patch('requests.get') as mock_get:
            mock_response = MagicMock()
            mock_response.json.return_value = {
                'rates': {'IDR': 15500}
            }
            mock_response.status_code = 200
            mock_get.return_value = mock_response

            rate = service.get_usd_idr_rate()
            assert isinstance(rate, (int, float))
            assert rate > 0

    def test_returns_default_on_error(self):
        """Should return default rate on error."""
        from services.crypto_service import CryptoService
        service = CryptoService()

        with patch('requests.get') as mock_get:
            mock_get.side_effect = Exception("Network error")
            rate = service.get_usd_idr_rate()
            # Should not crash, returns some default
            assert isinstance(rate, (int, float))
            assert rate > 0


class TestCryptoDataStructure:
    """Tests for expected crypto data structure."""

    def test_yahoo_crypto_structure(self):
        """Yahoo crypto data should have expected fields."""
        mock_data = {
            'name': 'Bitcoin',
            'price': 50000,
            'change': 2.5,
            'rsi': 55,
            'macd': 100,
            'volume': 1000000,
            'candles': 50,
            'source': 'yahoo',
            'ma_fast': 49500,
            'ma_slow': 49000,
            'atr': 200,
        }
        for field in ['name', 'price', 'rsi', 'candles', 'source']:
            assert field in mock_data

    def test_coingecko_structure(self):
        """CoinGecko data should have expected fields."""
        mock_data = {
            'name': 'Bitcoin',
            'price': 50000,
            'change_24h': 2.5,
            'rsi': 55,
            'candles': 50,
            'source': 'coingecko',
            'volume_24h': 1000000,
        }
        for field in ['name', 'price', 'candles', 'source']:
            assert field in mock_data


class TestCryptoPairLoading:
    """Tests for crypto pair loading logic."""

    def test_load_crypto_pairs_method_exists(self):
        """load_crypto_pairs method should exist."""
        from services.crypto_service import CryptoService
        service = CryptoService()
        assert hasattr(service, 'load_crypto_pairs')
        assert callable(service.load_crypto_pairs)

    def test_load_sets_loaded_flag(self):
        """After load, _crypto_loaded should be True."""
        from services.crypto_service import CryptoService
        service = CryptoService()

        # Mock the actual network call
        service._crypto_loaded = False

        with patch.object(service, 'load_crypto_pairs') as mock_load:
            mock_load.side_effect = lambda: setattr(service, '_crypto_loaded', True)
            service.load_crypto_pairs()
            # Verify flag is set (we mocked it)
            assert service._crypto_loaded is True


class TestCryptoPairLoadingPriority:
    """Pemuat daftar pair adalah fondasi bot - harus pakai kuota prioritas."""

    def test_load_crypto_pairs_uses_priority_quota(self, monkeypatch):
        """Request CoinGecko saat load memakai slot prioritas."""
        from services import crypto_service as cs
        from services.crypto_service import CryptoService

        service = CryptoService()
        recorded = []

        def fake_wait(priority=False):
            recorded.append(priority)

        class _Resp:
            status_code = 200

            def json(self):
                return [
                    {'symbol': 'aaa', 'id': 'aaa', 'name': 'AAA',
                     'market_cap_rank': 1},
                    {'symbol': 'bbb', 'id': 'bbb', 'name': 'BBB',
                     'market_cap_rank': 2},
                ]

        monkeypatch.setattr(cs._coingecko_limiter, 'wait_if_needed',
                            fake_wait)
        monkeypatch.setattr(cs._cg_session, 'get',
                            lambda *a, **k: _Resp())

        service.load_crypto_pairs(force=True)

        assert recorded, "limiter tidak dipanggil saat load pair"
        assert all(recorded), (
            "load_crypto_pairs harus pakai kuota prioritas - kalau tidak, "
            "start container tertahan antre di belakang scan")


class TestYahooNoDataIsNotRetried:
    """Yahoo yang bilang ticker tidak ada tidak boleh di-retry.

    Retry tidak akan mengubah jawaban Yahoo, tapi tiap percobaan memakan
    satu slot limiter Yahoo. Pada 26 Okt 2026 sekitar 11 ticker seperti
    ini membuat scan crypto makan 17 menit - lewat interval 15 menit, jadi
    tiap scan berikutnya kena skip.
    """

    @staticmethod
    def _fake_yahoo(monkeypatch, cs, calls):
        import pandas as pd

        class FakeTicker:
            def __init__(self, ticker):
                self.ticker = ticker

            def history(self, interval=None, period=None, timeout=None):
                calls.append(self.ticker)
                return pd.DataFrame()

        monkeypatch.setattr(cs.yf, 'Ticker', FakeTicker)
        monkeypatch.setattr(cs.crypto_yahoo_missing, 'is_missing',
                            lambda *a, **k: False)
        monkeypatch.setattr(cs._yahoo_limiter, 'wait_if_needed',
                            lambda *a, **k: None)

    def test_ticker_yang_tidak_ada_tidak_di_retry(self, monkeypatch):
        from services import crypto_service as cs

        service = cs.CryptoService()
        calls = []
        self._fake_yahoo(monkeypatch, cs, calls)
        monkeypatch.setattr(cs, 'no_data_reported', lambda t, since: True)
        monkeypatch.setattr(cs.crypto_yahoo_missing, 'mark_missing',
                            lambda *a, **k: True)

        result = service.get_crypto_data('TIDAK-ADA-USD', '4h', '1mo')

        assert result is None
        assert len(calls) == 1, \
            "ticker yang memang tidak ada di Yahoo tidak perlu di-retry"

    def test_request_yang_gagal_tetap_di_retry(self, monkeypatch):
        """Request yang gagal (bukan ticker yang hilang) tetap di-retry."""
        from services import crypto_service as cs

        service = cs.CryptoService()
        calls = []
        self._fake_yahoo(monkeypatch, cs, calls)
        monkeypatch.setattr(cs, 'no_data_reported', lambda t, since: False)
        monkeypatch.setattr(cs.time, 'sleep', lambda s: None)

        result = service.get_crypto_data('GAGAL-USD', '4h', '1mo')

        assert result is None
        assert len(calls) == 3, "request yang gagal harus dicoba lagi"


class TestEdgeCases:
    """Edge case tests for crypto service."""

    def test_empty_ticker_string(self):
        """Empty ticker should not crash."""
        from services.crypto_service import CryptoService
        service = CryptoService()

        try:
            result = service.get_crypto_data('', '1h', '1d')
            assert result is None or isinstance(result, dict)
        except Exception:
            pytest.fail("Should not raise exception for empty ticker")

    def test_invalid_ticker_format(self):
        """Invalid ticker format should not crash."""
        from services.crypto_service import CryptoService
        service = CryptoService()

        try:
            result = service.get_crypto_data('XXX-INVALID', '1h', '1d')
            assert result is None or isinstance(result, dict)
        except Exception:
            pytest.fail("Should not raise exception for invalid ticker")


class TestCombined:
    """Combined tests for crypto service."""

    def test_known_crypto_in_fallback(self):
        """Popular cryptos should be in fallback pairs."""
        from services.crypto_service import _FALLBACK_CRYPTO_PAIRS
        popular = ['BTC-USD', 'ETH-USD', 'BNB-USD', 'SOL-USD', 'XRP-USD']
        for crypto in popular:
            assert crypto in _FALLBACK_CRYPTO_PAIRS

    def test_all_fallback_have_coingecko_id(self):
        """All fallback entries should have valid CoinGecko IDs."""
        from services.crypto_service import _FALLBACK_CRYPTO_PAIRS
        for key, (name, cg_id) in _FALLBACK_CRYPTO_PAIRS.items():
            # CoinGecko IDs are lowercase with hyphens
            assert cg_id == cg_id.lower()
            assert ' ' not in cg_id

    def test_methods_have_docstrings(self):
        """Public methods should have docstrings."""
        from services.crypto_service import CryptoService
        service = CryptoService()
        for method_name in ['get_crypto_data', 'get_crypto_data_combined',
                            'load_crypto_pairs', 'get_usd_idr_rate']:
            method = getattr(service, method_name)
            assert method.__doc__ is not None


class TestCoinGeckoNullFields:
    """Regression tests for CoinGecko returning null on some fields.

    Real case: FIGR_HELOC (Figure Heloc, CoinGecko id ``figure-heloc``) returns
    ``price_change_percentage_24h: null``.  Stored as-is it reached
    ``generate_crypto_signal()`` and blew up on ``if change >= 3:`` with
    ``TypeError: '>=' not supported between instances of 'NoneType' and 'int'``.
    """

    @staticmethod
    def _payload(change_24h=None, total_volume=142865686.0):
        return {
            'name': 'Null Change Token',
            'symbol': 'nullchg',
            'market_data': {
                'current_price': {'usd': 1.0084},
                'total_volume': {'usd': total_volume} if total_volume is not None else None,
                'price_change_percentage_24h': change_24h,
                'sparkline_7d': {'price': [1.0 + i * 0.001 for i in range(60)]},
            },
        }

    @staticmethod
    def _fetch(payload, ticker='NULLCHG-USD'):
        from services import crypto_service as cs_mod
        from services.crypto_service import CryptoService
        service = CryptoService()
        service.coingecko_ids = {ticker: 'null-change-token'}

        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = payload

        with patch.object(cs_mod, '_cg_session') as mock_session:
            mock_session.get.return_value = fake_resp
            return service.get_crypto_data_coingecko(ticker)

    def test_null_24h_change_becomes_zero(self):
        """Null price_change_percentage_24h should be normalized to 0.0."""
        result = self._fetch(self._payload(), ticker='NULLCHG-A-USD')
        assert result is not None
        assert result['change'] == 0.0
        assert isinstance(result['change'], float)

    def test_null_total_volume_becomes_zero(self):
        """Null total_volume should be normalized to 0.0."""
        result = self._fetch(self._payload(total_volume=None), ticker='NULLCHG-B-USD')
        assert result is not None
        assert result['volume'] == 0.0

    def test_valid_24h_change_is_preserved(self):
        """A real 24h change value should pass through untouched."""
        result = self._fetch(self._payload(change_24h=-3.25), ticker='NULLCHG-C-USD')
        assert result is not None
        assert result['change'] == pytest.approx(-3.25)

    def test_null_change_does_not_break_signal_generation(self):
        """generate_crypto_signal must not raise on a null change value."""
        from services.signal_service import SignalService
        result = self._fetch(self._payload(), ticker='NULLCHG-D-USD')
        signal = SignalService.generate_crypto_signal(result)
        assert signal['signal'] in ('BUY', 'SELL', 'REVERSAL', 'HOLD')
        assert signal['entry'] == pytest.approx(1.0084)


class TestZeroVolumeRejection:
    """Regression: Yahoo {SYM}-USD can belong to a different asset entirely.

    Real case: AERO-USD on Yahoo is "Aerovek Aviation" (dead token, price
    ~$0.000025, zero volume) while CoinGecko's AERO is Aerodrome Finance
    (~$0.78).  The bot lists pairs from CoinGecko but fetches data from
    Yahoo first — so a signal was generated with entry $0.0000253 and the
    notification rendered every price as "$0.00 | Rp 0".  Numbers like this
    pass the price/RSI validation; zero volume is the only tell.
    """

    @staticmethod
    def _hist_df(volumes):
        """Build a synthetic OHLCV frame like yfinance returns."""
        import numpy as np
        import pandas as pd
        n = 80
        idx = pd.date_range('2026-01-01', periods=n, freq='1h')
        rng = np.random.default_rng(42)
        close = pd.Series(100 + np.cumsum(rng.normal(0, 0.5, n)), index=idx)
        return pd.DataFrame({
            'Open': close,
            'High': close * 1.01,
            'Low': close * 0.99,
            'Close': close,
            'Volume': volumes,
        })

    @staticmethod
    def _fetch_with_hist(hist):
        from services import crypto_service as cs_mod
        from services.crypto_service import CryptoService
        service = CryptoService()

        mock_yf = MagicMock()
        mock_yf.Ticker.return_value.history.return_value = hist

        with patch.object(cs_mod, 'yf', mock_yf):
            return service.get_crypto_data('AERO-USD', '4h', '1mo', use_cache=False)

    def test_zero_volume_data_is_rejected(self):
        """All-zero volume (dead/mismatched asset) must yield None."""
        import numpy as np
        hist = self._hist_df(np.zeros(80))
        assert self._fetch_with_hist(hist) is None

    def test_nonzero_volume_data_is_accepted(self):
        """Live data with real volume must still be used."""
        import numpy as np
        rng = np.random.default_rng(7)
        hist = self._hist_df(rng.uniform(1_000, 50_000, 80))
        result = self._fetch_with_hist(hist)
        assert result is not None
        assert result['price'] > 0
        assert result['candles'] == 80

    def test_recent_volume_zero_only_rejects_when_all_zero(self):
        """One quiet candle among active ones must not trigger rejection."""
        import numpy as np
        volumes = np.full(80, 10_000.0)
        volumes[-1] = 0  # candle terakhir kosong, sisanya aktif
        hist = self._hist_df(volumes)
        assert self._fetch_with_hist(hist) is not None


class TestPriceReferenceCrossCheck:
    """Yahoo {SYM}-USD belum tentu aset yang sama dengan CoinGecko.

    Kasus nyata: JUP-USD di Yahoo = aset lain ($0.00026) sementara JUP di
    CoinGecko = Jupiter ($0.30). Rasio 1158x itu lolos semua validasi
    harga/RSI, jadi sinyal dibangun di atas aset yang salah. Volume bukan
    penanda yang andal - candle terakhir bisa nol sementara 19 candle
    sebelumnya normal. Jadi harga acuan CoinGecko yang dipakai sebagai
    pembanding.
    """

    @staticmethod
    def _hist_df(close_price, n=80):
        """Build an OHLCV frame trading around ``close_price``."""
        import numpy as np
        import pandas as pd
        idx = pd.date_range('2026-01-01', periods=n, freq='1h')
        rng = np.random.default_rng(11)
        close = pd.Series(close_price + np.cumsum(rng.normal(0, 0.01, n)), index=idx)
        return pd.DataFrame({
            'Open': close,
            'High': close * 1.01,
            'Low': close * 0.99,
            'Close': close,
            'Volume': np.full(n, 100_000.0),
        })

    @staticmethod
    def _fetch(hist, ticker='REF-USD', ref=None):
        from services import crypto_service as cs_mod
        from services.crypto_service import CryptoService
        service = CryptoService()
        if ref is not None:
            service.cg_price_ref = dict(ref)
            # Tandai acuan baru saja diambil, supaya tidak ada request HTTP.
            service._price_ref_time = time.time()
        mock_yf = MagicMock()
        mock_yf.Ticker.return_value.history.return_value = hist
        with patch.object(cs_mod, 'yf', mock_yf):
            return service.get_crypto_data(ticker, '4h', '1mo', use_cache=False)

    def test_price_far_from_reference_is_rejected(self):
        """Harga Yahoo yang beda jauh dari CoinGecko harus ditolak."""
        hist = self._hist_df(0.00026)
        result = self._fetch(hist, 'JUP-USD', ref={'JUP-USD': 0.30})
        assert result is None

    def test_price_matching_reference_is_accepted(self):
        """Harga yang wajar terhadap acuan tetap dipakai."""
        hist = self._hist_df(2.489)
        result = self._fetch(hist, 'CVX-USD', ref={'CVX-USD': 2.40})
        assert result is not None
        assert result['price'] > 0

    def test_missing_reference_does_not_reject_data(self):
        """Tanpa acuan (CoinGecko rate limit) data Yahoo tetap dipakai."""
        hist = self._hist_df(2.489)
        result = self._fetch(hist, 'CVX-USD', ref={})
        assert result is not None

    def test_reference_above_price_by_far_is_rejected(self):
        """Acuan jauh di atas harga Yahoo juga ditolak (aset lain)."""
        hist = self._hist_df(0.00028092)
        result = self._fetch(hist, 'M-USD', ref={'M-USD': 0.933799})
        assert result is None

    def test_batch_price_reference_is_parsed(self):
        """Harga acuan diambil per ticker dari satu request batch."""
        from services import crypto_service as cs_mod
        from services.crypto_service import CryptoService
        service = CryptoService()
        service.coingecko_ids = {'AAA-USD': 'coin-a', 'BBB-USD': 'coin-b'}

        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {'coin-a': {'usd': 2.5}, 'coin-b': {'usd': 0.5}}

        with patch.object(cs_mod, '_cg_session') as mock_session:
            mock_session.get.return_value = resp
            ref = service.load_price_reference()

        assert ref == {'AAA-USD': 2.5, 'BBB-USD': 0.5}

    def test_price_reference_is_not_refetched_within_ttl(self):
        """Acuan tidak di-refresh tiap ticker."""
        from services.crypto_service import CryptoService
        service = CryptoService()
        service.coingecko_ids = {'AAA-USD': 'coin-a'}
        service.cg_price_ref = {'AAA-USD': 1.0}
        service._price_ref_time = time.time()

        with patch.object(CryptoService, 'load_price_reference') as mock_load:
            service._ensure_price_reference()
            assert mock_load.call_count == 0



class TestYahooMissingFilter:
    """Ticker crypto yang tidak ada di Yahoo tidak perlu di-request ulang.

    Contoh nyata: UNI-USD, MATIC-USD, HYPE-USD tidak ada di Yahoo (404).
    Tanpa registry, tiap ticker dicoba 3x per scan (scan tiap 15 menit) -
    request sia-sia, boros rate limit, dan menghasilkan log ERROR yfinance
    yang naik jadi alert ke admin.
    """

    @pytest.fixture
    def registry(self, tmp_path, monkeypatch):
        from services import crypto_yahoo_missing as reg
        monkeypatch.setattr(reg, 'DATA_DIR', str(tmp_path))
        monkeypatch.setattr(reg, 'STATE_FILE', str(tmp_path / 'crypto_yahoo_missing.json'))
        monkeypatch.setattr(reg, '_entries', {})
        monkeypatch.setattr(reg, '_loaded', False)
        monkeypatch.setattr(reg, '_warned_bulk_at', 0.0)
        return reg

    def test_empty_history_marks_ticker_missing(self, registry):
        """Yahoo bilang ticker ini tidak ada -> dicatat sebagai hilang.

        yfinance menulis ERROR "$UNI-USD: No data found, symbol may be
        delisted" waktu Yahoo membalas 404. Itu bukti ticker memang tidak
        ada di Yahoo, jadi boleh dicatat dan dilewati di scan berikutnya.
        """
        import pandas as pd
        from services import crypto_service as cs_mod
        from services.crypto_service import CryptoService
        service = CryptoService()
        mock_yf = MagicMock()

        def fake_history(*args, **kwargs):
            logging.getLogger('yfinance').error(
                '$UNI-USD: No data found, symbol may be delisted')
            return pd.DataFrame()

        mock_yf.Ticker.return_value.history.side_effect = fake_history

        with patch.object(cs_mod, 'yf', mock_yf):
            result = service.get_crypto_data('UNI-USD', '15m', '3d',
                                             retry=1, use_cache=False)

        assert result is None
        assert registry.is_missing('UNI-USD', '15m') is True

    def test_failed_request_does_not_mark_ticker(self, registry):
        """Request yang gagal (timeout, rate limit) bukan ticker hilang.

        Frame kosong tanpa pesan "symbol may be delisted" berarti request-nya
        yang bermasalah. Ticker ini masih sah, jadi tidak boleh dicatat -
        kalau dicatat, bot tidak akan coba Yahoo lagi selama 6 jam.
        """
        import pandas as pd
        from services import crypto_service as cs_mod
        from services.crypto_service import CryptoService
        service = CryptoService()
        mock_yf = MagicMock()
        mock_yf.Ticker.return_value.history.return_value = pd.DataFrame()

        with patch.object(cs_mod, 'yf', mock_yf):
            result = service.get_crypto_data('UNI-USD', '15m', '3d',
                                             retry=1, use_cache=False)

        assert result is None
        assert registry.is_missing('UNI-USD', '15m') is False

    def test_marked_ticker_is_skipped_without_request(self, registry):
        """Ticker yang ditandai: tidak ada request ke Yahoo sama sekali."""
        from services import crypto_service as cs_mod
        from services.crypto_service import CryptoService
        registry.mark_missing('UNI-USD', '15m')
        service = CryptoService()
        mock_yf = MagicMock()

        with patch.object(cs_mod, 'yf', mock_yf):
            result = service.get_crypto_data('UNI-USD', '15m', '3d', retry=1,
                                             use_cache=False, skip_if_missing=True)

        assert result is None
        assert mock_yf.Ticker.call_count == 0

    def test_skip_is_logged_at_info(self, registry, caplog):
        """Lewat-nya jalur Yahoo harus kelihatan di bot.log.

        Kalau cuma debug, tidak ada jejak di log produksi - orang tidak
        bisa cek sendiri apakah filter ini jalan.
        """
        import logging
        from services import crypto_service as cs_mod
        from services.crypto_service import CryptoService
        registry.mark_missing('UNI-USD', '15m')
        service = CryptoService()
        mock_yf = MagicMock()

        with caplog.at_level(logging.INFO, logger='services.crypto_service'):
            with patch.object(cs_mod, 'yf', mock_yf):
                service.get_crypto_data('UNI-USD', '15m', '3d', retry=1,
                                        use_cache=False, skip_if_missing=True)

        pesan = [r.getMessage() for r in caplog.records
                 if r.levelno == logging.INFO and 'Yahoo dilewati' in r.getMessage()]
        assert pesan, 'tidak ada log INFO untuk ticker yang dilewati'
        assert 'UNI-USD' in pesan[0]

    def test_user_path_still_tries_yahoo(self, registry):
        """Jalur yang dipicu user tetap mencoba Yahoo.

        Ticker bisa saja muncul lagi di Yahoo; jalur user tidak boleh
        bergantung pada TTL registry.
        """
        import pandas as pd
        from services import crypto_service as cs_mod
        from services.crypto_service import CryptoService
        registry.mark_missing('UNI-USD', '15m')
        service = CryptoService()
        mock_yf = MagicMock()
        mock_yf.Ticker.return_value.history.return_value = pd.DataFrame()

        with patch.object(cs_mod, 'yf', mock_yf):
            service.get_crypto_data('UNI-USD', '15m', '3d', retry=1, use_cache=False)

        assert mock_yf.Ticker.call_count == 1

    def test_short_history_is_not_marked(self, registry):
        """Ticker baru listing (candle kurang) bukan ticker yang hilang."""
        import numpy as np
        import pandas as pd
        from services import crypto_service as cs_mod
        from services.crypto_service import CryptoService
        service = CryptoService()
        idx = pd.date_range('2026-01-01', periods=20, freq='1h')
        close = pd.Series(np.linspace(100, 101, 20), index=idx)
        hist = pd.DataFrame({
            'Open': close, 'High': close * 1.01, 'Low': close * 0.99,
            'Close': close, 'Volume': np.full(20, 1000.0),
        })
        mock_yf = MagicMock()
        mock_yf.Ticker.return_value.history.return_value = hist

        with patch.object(cs_mod, 'yf', mock_yf):
            result = service.get_crypto_data('BARU-USD', '15m', '3d',
                                             retry=1, use_cache=False)

        assert result is None  # candle kurang dari 50 -> dipakai fallback
        assert registry.is_missing('BARU-USD', '15m') is False


class TestResolveSymbol:
    """Resolusi simbol crypto di luar daftar pair (250 koin teratas).

    Universe crypto bot cuma 250 koin teratas by market cap. Token yang
    lebih kecil tidak akan pernah masuk daftar itu, jadi tanpa resolusi
    simbol /analisa untuk token seperti itu selalu berakhir dengan pesan
    "saham tidak ditemukan".
    """

    @staticmethod
    def _service(tmp_path, load=False):
        from services.crypto_service import CryptoService
        service = CryptoService()
        # Cache runtime di folder data bisa ikut kebaca di __init__ - test
        # harus mulai dari kondisi kosong supaya tidak bergantung pada
        # file yang sisa dari pemakaian bot.
        service.resolved.clear()
        service._symbol_misses.clear()
        # Jangan tulis file cache ke folder data saat test.
        service.symbol_cache_file = str(tmp_path / 'symbol_cache.json')
        if load:
            # Di produksi cache dimuat di __init__ (path sudah default).
            # Di test path diganti belakangan, jadi dimuat manual.
            service._load_symbol_cache()
        return service

    def test_picks_exact_symbol_with_best_rank(self, tmp_path):
        """Harus pilih koin yang simbolnya PERSIS sama, dan yang market
        cap-nya paling besar di antara yang cocok."""
        service = self._service(tmp_path)
        searched = []

        def fake_search(query):
            searched.append(query)
            return [
                {'id': 'stake-link', 'symbol': 'SDL', 'name': 'stake.link',
                 'market_cap_rank': 1282},
                {'id': 'overtake', 'symbol': 'take', 'name': 'OVERTAKE',
                 'market_cap_rank': 668},
                {'id': 'take-two', 'symbol': 'TTWO', 'name': 'Take-Two',
                 'market_cap_rank': 1524},
            ]

        service._coingecko_search = fake_search
        entry = service.resolve_symbol('TAKE')

        assert entry is not None
        assert entry['id'] == 'overtake'
        assert entry['ticker'] == 'TAKE-USD'
        assert entry['symbol'] == 'TAKE'
        assert searched == ['TAKE']

    def test_idr_suffix_is_stripped(self, tmp_path):
        """TAKEIDR harus dicoba sebagai TAKE.

        User menambahkan IDR karena harga di bot ditampilkan dalam Rupiah,
        padahal pasarnya dalam USD.
        """
        service = self._service(tmp_path)
        searched = []

        def fake_search(query):
            searched.append(query)
            if query == 'TAKE':
                return [{'id': 'overtake', 'symbol': 'take',
                         'name': 'OVERTAKE', 'market_cap_rank': 668}]
            return []

        service._coingecko_search = fake_search
        entry = service.resolve_symbol('TAKEIDR')

        assert entry is not None
        assert entry['id'] == 'overtake'
        assert searched == ['TAKEIDR', 'TAKE']

    def test_dash_suffix_is_stripped(self, tmp_path):
        """TAKE-USD harus dicoba sebagai TAKE."""
        service = self._service(tmp_path)
        searched = []

        def fake_search(query):
            searched.append(query)
            return [{'id': 'overtake', 'symbol': 'take',
                     'name': 'OVERTAKE', 'market_cap_rank': 668}]

        service._coingecko_search = fake_search
        entry = service.resolve_symbol('TAKE-USD')

        assert entry is not None
        assert entry['id'] == 'overtake'
        assert searched == ['TAKE']

    def test_result_is_cached(self, tmp_path):
        """Ticker yang sama tidak boleh memakai request search lagi."""
        service = self._service(tmp_path)
        calls = []

        def fake_search(query):
            calls.append(query)
            return [{'id': 'overtake', 'symbol': 'take',
                     'name': 'OVERTAKE', 'market_cap_rank': 668}]

        service._coingecko_search = fake_search
        first = service.resolve_symbol('TAKE')
        second = service.resolve_symbol('TAKE')

        assert first == second
        assert calls == ['TAKE'], "simbol yang sama dicari dua kali"

    def test_miss_is_cached(self, tmp_path):
        """Simbol yang tidak ada tidak boleh dicari ulang terus-menerus."""
        service = self._service(tmp_path)
        calls = []

        def fake_search(query):
            calls.append(query)
            return []

        service._coingecko_search = fake_search
        assert service.resolve_symbol('ZZZNOTREAL') is None
        assert service.resolve_symbol('ZZZNOTREAL') is None
        assert calls == ['ZZZNOTREAL']

    def test_resolved_ticker_not_added_to_scan_list(self, tmp_path):
        """Koin yang diresolusi tidak boleh masuk daftar pair.

        Daftar pair itu yang discan tiap 15 menit - kalau koin ini masuk,
        bot mulai mengirim sinyal untuk aset yang tidak dipantau resmi.
        """
        service = self._service(tmp_path)

        def fake_search(query):
            return [{'id': 'overtake', 'symbol': 'take',
                     'name': 'OVERTAKE', 'market_cap_rank': 668}]

        service._coingecko_search = fake_search
        service.resolve_symbol('TAKE')

        assert 'TAKE-USD' not in service.crypto_pairs
        assert service.coingecko_ids.get('TAKE-USD') is None
        assert service._cg_id('TAKE-USD') == 'overtake'

    def test_cg_id_prefers_scan_list(self, tmp_path):
        """Ticker yang ada di daftar pair tetap memakai id dari daftar."""
        service = self._service(tmp_path)
        service.coingecko_ids['BTC-USD'] = 'bitcoin'
        service.resolved['BTC-USD'] = {'id': 'lain', 'name': 'X'}
        assert service._cg_id('BTC-USD') == 'bitcoin'

    def test_cache_survives_restart(self, tmp_path):
        """Restart tidak boleh menghapus hasil resolusi yang tersimpan."""
        service = self._service(tmp_path)

        def fake_search(query):
            return [{'id': 'overtake', 'symbol': 'take',
                     'name': 'OVERTAKE', 'market_cap_rank': 668}]

        service._coingecko_search = fake_search
        service.resolve_symbol('TAKE')

        fresh = self._service(tmp_path, load=True)
        assert fresh._cg_id('TAKE-USD') == 'overtake'


class TestCryptoAtrMatchesHarness:
    """ATR live crypto harus sama dengan ATR yang dipakai harness backtest.

    Regression: jalur Yahoo pakai rata-rata perubahan absolut High, bukan
    true range. Hasilnya ATR live ~2x lebih kecil dari yang diukur
    backtest (BTC: 0,44x, ETH: 0,48x, SOL: 0,56x), jadi level TP/SL bot
    live lebih rapat dari strategi yang sebenarnya diuji - artinya angka
    expectancy di SPEC tidak menggambarkan bot yang jalan.
    """

    @staticmethod
    def _ohlc(n=200, start=100.0):
        import numpy as np
        import pandas as pd
        rng = np.random.default_rng(42)
        close = start + np.cumsum(rng.normal(0, 1.5, n))
        return pd.DataFrame({
            'Open': close - 0.2,
            'High': close + 1.2,
            'Low': close - 1.2,
            'Close': close,
            'Volume': rng.integers(1000, 9000, n).astype(float),
        }, index=pd.date_range('2025-01-01', periods=n, freq='1D'))

    def test_yahoo_atr_is_true_range(self, monkeypatch):
        from services import crypto_service as cs
        from utils.indicators import calculate_atr

        frame = self._ohlc()

        class FakeTicker:
            def __init__(self, ticker):
                pass

            def history(self, interval=None, period=None, timeout=None):
                return frame.copy()

        monkeypatch.setattr(cs.yf, 'Ticker', FakeTicker)
        monkeypatch.setattr(cs.crypto_yahoo_missing, 'is_missing',
                            lambda *a, **k: False)
        monkeypatch.setattr(cs._yahoo_limiter, 'wait_if_needed',
                            lambda *a, **k: None)

        service = cs.CryptoService()
        result = service.get_crypto_data('BTC-USD', '1d', '1y',
                                          retry=1, use_cache=False)
        assert result is not None, "fixture harus menghasilkan data"

        expected = calculate_atr(frame['High'], frame['Low'],
                                 frame['Close'], 14).iloc[-1]
        assert result['atr'] == pytest.approx(expected, rel=1e-9), (
            "ATR live harus persis sama dengan calculate_atr yang dipakai "
            f"harness (live={result['atr']}, harness={expected})")

    def test_atr_is_not_just_high_diff(self, monkeypatch):
        """Guard: ATR lama (rata-rata perubahan absolut High) harus BEDA."""
        from services import crypto_service as cs

        frame = self._ohlc()

        class FakeTicker:
            def __init__(self, ticker):
                pass

            def history(self, interval=None, period=None, timeout=None):
                return frame.copy()

        monkeypatch.setattr(cs.yf, 'Ticker', FakeTicker)
        monkeypatch.setattr(cs.crypto_yahoo_missing, 'is_missing',
                            lambda *a, **k: False)
        monkeypatch.setattr(cs._yahoo_limiter, 'wait_if_needed',
                            lambda *a, **k: None)

        service = cs.CryptoService()
        result = service.get_crypto_data('BTC-USD', '1d', '1y',
                                          retry=1, use_cache=False)
        lama = frame['High'].diff().abs().rolling(14).mean().iloc[-1]
        assert result['atr'] != pytest.approx(lama, rel=1e-6), \
            "ATR masih memakai rumus lama (rata-rata perubahan absolut High)"


class TestScaleAtrToInterval:
    """ATR payload CoinGecko adalah ATR per jam - harus diskalakan ke
    timeframe yang dipakai, karena volatilitas naik dengan akar waktu."""

    def test_one_hour_unchanged(self):
        from services.crypto_service import scale_atr_to_interval
        payload = {'atr': 10.0, 'price': 100.0}
        out = scale_atr_to_interval(payload, '1h')
        assert out['atr'] == pytest.approx(10.0)

    def test_four_hour_doubles(self):
        from services.crypto_service import scale_atr_to_interval
        out = scale_atr_to_interval({'atr': 10.0}, '4h')
        assert out['atr'] == pytest.approx(20.0)

    def test_daily_scales_by_sqrt_24(self):
        from services.crypto_service import scale_atr_to_interval
        out = scale_atr_to_interval({'atr': 10.0}, '1d')
        assert out['atr'] == pytest.approx(10.0 * (24 ** 0.5))

    def test_sub_hourly_scales_down(self):
        from services.crypto_service import scale_atr_to_interval
        out = scale_atr_to_interval({'atr': 10.0}, '15m')
        assert out['atr'] == pytest.approx(5.0)

    def test_no_interval_leaves_payload_alone(self):
        from services.crypto_service import scale_atr_to_interval
        payload = {'atr': 10.0}
        assert scale_atr_to_interval(payload, None)['atr'] == pytest.approx(10.0)

    def test_broken_atr_leaves_payload_alone(self):
        from services.crypto_service import scale_atr_to_interval
        for bad in (0, None, 'abc', float('nan')):
            out = scale_atr_to_interval({'atr': bad}, '4h')
            assert out['atr'] == bad or (out['atr'] != out['atr']), \
                f"ATR rusak ({bad!r}) tidak boleh diskalakan"

    def test_source_payload_not_mutated(self):
        from services.crypto_service import scale_atr_to_interval
        payload = {'atr': 10.0}
        scale_atr_to_interval(payload, '4h')
        assert payload['atr'] == pytest.approx(10.0), \
            "payload asli (yang di-cache) tidak boleh ikut berubah"


class TestCoinGeckoAtrScaledOnUse:
    """Payload CoinGecko yang dipakai buat hitung TP/SL harus ATR-nya
    sudah_diskalakan ke timeframe yang diminta."""

    def test_combined_scales_coingecko_atr(self):
        from services.crypto_service import CryptoService

        service = CryptoService()
        service.get_crypto_data = lambda *a, **k: None
        service.get_crypto_data_coingecko = lambda *a, **k: {
            'price': 100.0, 'rsi': 55, 'atr': 10.0, 'name': 'X',
        }

        jam = service.get_crypto_data_combined('BTC-USD', '1h', '1mo')
        assert jam['atr'] == pytest.approx(10.0)

        empat_jam = service.get_crypto_data_combined('BTC-USD', '4h', '1mo')
        assert empat_jam['atr'] == pytest.approx(20.0)

    def test_yahoo_atr_is_not_rescaled(self):
        """ATR Yahoo sudah dihitung pada timeframe yang diminta."""
        from services.crypto_service import CryptoService

        service = CryptoService()
        service.get_crypto_data = lambda *a, **k: {
            'price': 100.0, 'rsi': 55, 'atr': 10.0, 'name': 'X',
        }
        service.get_crypto_data_coingecko = lambda *a, **k: {
            'price': 100.0, 'rsi': 55, 'atr': 10.0, 'name': 'X',
        }
        out = service.get_crypto_data_combined('BTC-USD', '4h', '1mo')
        assert out['atr'] == pytest.approx(10.0), \
            "ATR dari Yahoo tidak boleh diskalakan lagi"
