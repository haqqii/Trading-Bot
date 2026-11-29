"""
Stock data fetching service using Yahoo Finance, TradingView, and Finnhub.
"""
import os
import time
import logging
import threading
from dataclasses import dataclass, field
from typing import Optional, Dict, Any, List
import requests
import yfinance as yf
import pandas as pd
import warnings
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from utils.cache import _price_cache
from utils.rate_limiter import _yahoo_limiter, _circuit_breakers, exponential_backoff
from utils.indicators import calculate_rsi, calculate_macd, calculate_bollinger_bands, calculate_volume_metrics, calculate_atr, calculate_sr_levels, calculate_vwap, calculate_htf_trend, calculate_adx
from utils.log_filters import install_provider_filters
from services import ticker_health

logger = logging.getLogger(__name__)


# Status fetch terakhir per thread, supaya "Yahoo tidak punya data" bisa
# dibedakan dari "jaringan putus". Kalau jaringan putus, ticker tidak boleh
# ditandai tidak tersedia.
_fetch_state = threading.local()


def _yahoo_had_no_data() -> bool:
    return getattr(_fetch_state, 'yahoo_no_data', False)


@dataclass
class StockDataResult:
    """Structured result for stock data fetching."""
    success: bool = False
    data: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    source: str = "unknown"
    retry_after: int = 0  # seconds to wait before retry

    @property
    def is_rate_limited(self) -> bool:
        return self.retry_after > 0

    @property
    def is_not_found(self) -> bool:
        return bool(self.error and "not found" in self.error.lower())

    @property
    def is_insufficient_data(self) -> bool:
        return bool(self.error and "insufficient" in self.error.lower())

    def unwrap(self) -> Dict[str, Any]:
        """Get data or raise if error."""
        if not self.success or self.data is None:
            raise ValueError(self.error or "No data available")
        return self.data

# HTTP session with connection pooling
_session = requests.Session()
_adapter = HTTPAdapter(
    pool_connections=20,
    pool_maxsize=20,
    max_retries=0,  # We handle retries manually
    pool_block=False
)
_session.mount('http://', _adapter)
_session.mount('https://', _adapter)
_session.headers.update({'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'})

# Finnhub API key from environment
FINNHUB_API_KEY = os.getenv('FINNHUB_API_KEY', '')

# Yahoo Finance blacklist
YAHOO_BLACKLIST = {
    'XBIN', 'BMAS', 'XPIN', 'MPRO', 'XMSK', 'XBSK', 'XRDN',
    'XISI', 'XISB', 'XIIC', 'XIIF', 'XIPI', 'XISR', 'XIML',
    'XJI', 'XIHD', 'XIFE', 'XIPB', 'XPLQ', 'XBLQ', 'XMLF',
    'XBSK', 'XSSI', 'XCEG', 'XPTD', 'XPDV', 'XPFT', 'XPSG',
    'XBIN', 'XKID', 'XKIV', 'XKMS', 'XSSK', 'XSBC', 'XRDN',
    'XCID', 'XCIS', 'XMGB', 'XMIG', 'R-LQ45X', 'SSTM',
}


class StockService:
    """Service for fetching stock data"""

    def __init__(self):
        self.cache = _price_cache

    def get_stock_data(self, ticker: str, interval: str = '5m', period: str = '5d', retry: int = 1,
                       priority: bool = False):
        """Get stock data from Yahoo Finance with rate limiting and circuit breaker

        priority=True: jalur yang dipicu user (/analisa). Request-nya boleh
        memakai sisa kuota limiter Yahoo yang dicadangkan untuk user, jadi
        tidak antre di belakang scan crypto yang sedang jalan.
        """
        # Check cache first
        cache_key = f"{ticker}:{interval}:{period}"
        cached = _price_cache.get(cache_key)
        if cached is not None:
            return cached

        breaker = _circuit_breakers.get('yahoo_stock')

        if breaker and not breaker.can_execute():
            logger.warning(f"Yahoo stock circuit breaker OPEN for {ticker}, skipping")
            return None

        for attempt in range(retry):
            try:
                # Status "Yahoo tidak punya data" direset tiap percobaan,
                # supaya tidak bocor ke ticker berikutnya.
                _fetch_state.yahoo_no_data = False
                _yahoo_limiter.wait_if_needed(priority=priority)

                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")

                stock = yf.Ticker(ticker)
                # yfinance menulis "no price data found" sebagai ERROR kalau
                # ticker-nya memang tidak ada datanya. Log itu dibuang oleh
                # filter yang dipasang di startup (utils/log_filters.py);
                # ticker-nya yang ditandai di ticker_health.
                install_provider_filters()
                hist = stock.history(interval=interval, period=period, timeout=8)  # Reduced from 10s

                if hist.empty:
                    # Benar-benar tidak ada baris: ticker tidak punya data.
                    # (len < 30 bukan berarti tidak ada — ticker baru listing
                    #  masih sedikit.)
                    _fetch_state.yahoo_no_data = True
                if hist.empty or len(hist) < 30:
                    if attempt < retry - 1:
                        time.sleep(exponential_backoff(attempt, base_delay=0.5, max_delay=4))
                        continue
                    return None

                df = hist.copy()
                df['MA_FAST'] = df['Close'].rolling(8).mean()
                df['MA_SLOW'] = df['Close'].rolling(21).mean()
                df['RSI'] = calculate_rsi(df['Close'])

                macd_data = calculate_macd(df['Close'])
                df['MACD'] = macd_data['macd']
                df['MACD_SIGNAL'] = macd_data['signal']
                df['MACD_HIST'] = macd_data['histogram']

                bb_data = calculate_bollinger_bands(df['Close'])
                df['BB_UPPER'] = bb_data['upper']
                df['BB_MIDDLE'] = bb_data['middle']
                df['BB_LOWER'] = bb_data['lower']

                volume_data = calculate_volume_metrics(df['Volume'])
                df['VOLUME_MA'] = volume_data['ma']
                df['VOLUME_RATIO'] = volume_data['ratio']

                vwap_data = calculate_vwap(df['High'], df['Low'], df['Close'], df['Volume'])
                htf_trend = calculate_htf_trend(df['Close'])

                latest = df.iloc[-1]
                atr_val = calculate_atr(df['High'], df['Low'], df['Close'], 14).iloc[-1]

                # Calculate Support & Resistance levels
                try:
                    sr_data = calculate_sr_levels(df['High'], df['Low'], df['Close'], df['Volume'])
                except Exception as e:
                    logger.debug(f"S/R calculation failed for {ticker}: {e}")
                    sr_data = {}

                if breaker:
                    breaker.record_success()

                # Safely get stock name
                stock_info = stock.info or {}
                stock_name = stock_info.get('longName') or stock_info.get('shortName') or ticker

                # Use yesterday's close from yfinance for accurate daily change
                prev_close = stock_info.get('regularMarketPreviousClose') or stock_info.get('previousClose') or df.iloc[-2]['Close']
                daily_change_pct = ((latest['Close'] - prev_close) / prev_close) * 100

                result = {
                    'name': stock_name,
                    'price': latest['Close'],
                    'change': daily_change_pct,
                    'ma_fast': latest['MA_FAST'],
                    'ma_slow': latest['MA_SLOW'],
                    'rsi': latest['RSI'],
                    'volume': latest['Volume'],
                    'atr': atr_val,
                    'candles': len(df),
                    'source': 'yahoo',
                    'macd': latest['MACD'],
                    'macd_signal': latest['MACD_SIGNAL'],
                    'macd_hist': latest['MACD_HIST'],
                    'bb_upper': latest['BB_UPPER'],
                    'bb_middle': latest['BB_MIDDLE'],
                    'bb_lower': latest['BB_LOWER'],
                    'volume_ma': latest['VOLUME_MA'],
                    'volume_ratio': latest['VOLUME_RATIO'],
                    'vwap': vwap_data['current'],
                    'htf_trend': htf_trend,
                    'raw_df': df,  # For pattern detection
                    # Support & Resistance
                    'sr': sr_data or {},
                    'support': sr_data.get('nearest_support', {}).get('level') if sr_data and sr_data.get('nearest_support') else None,
                    'resistance': sr_data.get('nearest_resistance', {}).get('level') if sr_data and sr_data.get('nearest_resistance') else None,
                }

                # Cache successful result
                _price_cache.set(cache_key, result)
                return result
            except Exception as e:
                if breaker:
                    breaker.record_failure()
                logger.error(f"Error getting stock data for {ticker}: {type(e).__name__}: {e}")
                if attempt < retry - 1:
                    time.sleep(exponential_backoff(attempt, base_delay=0.5, max_delay=4))
                    continue
                return None

        return None

    def get_stock_data_tradingview(self, ticker: str, retry: int = 1):
        """Get stock data from TradingView API"""
        breaker = _circuit_breakers.get('tradingview')

        if breaker and not breaker.can_execute():
            logger.warning(f"TradingView circuit breaker OPEN for {ticker}, skipping")
            return None

        for attempt in range(retry):
            try:
                time.sleep(0.1)

                symbol = f"IDX:{ticker}"
                url = "https://scanner.tradingview.com/indonesia/scan"

                # Anotasi eksplisit: isinya JSON bersarang (list of dict,
                # list of str, list of int), jadi tanpa ini mypy
                # menyimpulkan dict[str, object] - bukan tipe json= yang
                # diminta stub requests.
                payload: Dict[str, Any] = {
                    'filter': [{'left': 'ticker', 'operation': 'equal', 'right': symbol}],
                    'columns': ['name', 'close', 'change', 'volume', 'RSI', 'SMA20', 'SMA50'],
                    'range': [0, 1]
                }

                resp = _session.post(url, json=payload, timeout=10)

                if resp.status_code != 200:
                    if attempt < retry - 1:
                        time.sleep(exponential_backoff(attempt, base_delay=1.0, max_delay=10))
                        continue
                    return None

                data = resp.json()
                if not data.get('data'):
                    return None

                item = data['data'][0]
                d = item.get('d', [])

                if len(d) < 7:
                    return None

                price = d[1] if d[1] else 0
                change = d[2] if d[2] else 0
                volume = d[3] if d[3] else 0
                rsi = d[4] if d[4] else 50
                sma20 = d[5] if d[5] else price
                sma50 = d[6] if d[6] else price

                if price <= 0:
                    return None

                if breaker:
                    breaker.record_success()

                # Sumber fallback ini hanya menyediakan RSI + SMA. Dulu
                # MACD/BB-nya dikarang dari angka change (macd = change*0.01,
                # BB = harga +-3%) sehingga sinyal dinilai dari data palsu.
                # Sekarang komponen itu dibiarkan kosong + ditandai degraded,
                # dan mesin sinyal membatasi kualitasnya.
                return {
                    'name': ticker,
                    'price': price,
                    'change': change,
                    'ma_fast': sma20,
                    'ma_slow': sma50,
                    'rsi': rsi,
                    'volume': volume,
                    'atr': price * 0.015,
                    'candles': 50,
                    'source': 'tradingview',
                    'macd': None,
                    'macd_signal': None,
                    'macd_hist': None,
                    'bb_upper': None,
                    'bb_middle': None,
                    'bb_lower': None,
                    'volume_ma': volume,
                    'volume_ratio': 1.0,
                    'degraded': True,
                    'indicator_missing': ['macd', 'bb'],
                    'raw_df': None,  # TradingView doesn't provide raw OHLCV
                }
            except Exception as e:
                if breaker:
                    breaker.record_failure()
                logger.error(f"TradingView error for {ticker}: {type(e).__name__}: {e}")
                if attempt < retry - 1:
                    time.sleep(exponential_backoff(attempt, base_delay=1.0, max_delay=10))
                    continue
                return None

        return None

    def get_stock_data_v8(self, ticker: str, interval: str = '5m', period: str = '5d'):
        """
        Get stock data from Yahoo Finance v8 API.
        This uses a different endpoint that may have different rate limits than yfinance library.
        """
        try:
            # Map interval to v8 format
            interval_map = {
                '1m': '1m', '2m': '2m', '5m': '5m',
                '15m': '15m', '30m': '30m', '1h': '1h',
                '90m': '90m', '1d': '1d', '5d': '5d',
                '1wk': '1wk', '1mo': '1mo'
            }
            v8_interval = interval_map.get(interval, '5m')

            # Map period to v8 format
            period_map = {
                '1d': '1d', '5d': '5d', '7d': '7d',
                '60d': '60d', '90d': '90d', '1mo': '1mo',
                '3mo': '3mo', '6mo': '6mo', '1y': '1y',
                '2y': '2y', '5y': '5y', '10y': '10y',
                'ytd': 'ytd', 'max': 'max'
            }
            v8_period = period_map.get(period, '5d')

            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval={v8_interval}&range={v8_period}"

            resp = _session.get(url, timeout=10)

            if resp.status_code != 200:
                logger.warning(f"Yahoo v8 API returned {resp.status_code} for {ticker}")
                return None

            data = resp.json()
            result = data.get('chart', {}).get('result', [])

            if not result:
                return None

            result = result[0]
            timestamps = result.get('timestamp', [])
            quote = result.get('indicators', {}).get('quote', [{}])[0]

            if not timestamps or not quote.get('close'):
                return None

            closes = quote.get('close', [])
            highs = quote.get('high', closes)
            lows = quote.get('low', closes)
            volumes = quote.get('volume', [0] * len(closes))

            # Forward-fill NaN values first (Yahoo may have gaps)
            import pandas as pd
            if any(pd.isna(c) for c in closes):
                closes = pd.Series(closes).ffill().tolist()
                highs = pd.Series(highs).ffill().tolist()
                lows = pd.Series(lows).ffill().tolist()
                volumes = pd.Series(volumes).fillna(0).tolist()

            if len(closes) < 30:
                logger.warning(f"Yahoo v8 returned only {len(closes)} candles for {ticker}, need at least 30")
                return None

            # Build DataFrame for indicator calculations
            import pandas as pd
            df = pd.DataFrame({
                'Close': closes[-500:],  # Limit to last 500 candles
                'High': highs[-500:],
                'Low': lows[-500:],
                'Volume': volumes[-500:]
            }, index=pd.to_datetime(timestamps[-500:], unit='s'))

            df['MA_FAST'] = df['Close'].rolling(8).mean()
            df['MA_SLOW'] = df['Close'].rolling(21).mean()
            df['RSI'] = calculate_rsi(df['Close'])

            macd_data = calculate_macd(df['Close'])
            df['MACD'] = macd_data['macd']
            df['MACD_SIGNAL'] = macd_data['signal']
            df['MACD_HIST'] = macd_data['histogram']

            bb_data = calculate_bollinger_bands(df['Close'])
            df['BB_UPPER'] = bb_data['upper']
            df['BB_MIDDLE'] = bb_data['middle']
            df['BB_LOWER'] = bb_data['lower']

            volume_data = calculate_volume_metrics(df['Volume'])
            df['VOLUME_MA'] = volume_data['ma']
            df['VOLUME_RATIO'] = volume_data['ratio']

            vwap_data = calculate_vwap(df['High'], df['Low'], df['Close'], df['Volume'])
            htf_trend = calculate_htf_trend(df['Close'])
            # ADX untuk regime gate di mesin sinyal (trend vs sideways).
            adx_data = calculate_adx(df['High'], df['Low'], df['Close'])

            latest = df.iloc[-1]
            atr_val = calculate_atr(df['High'], df['Low'], df['Close'], 14).iloc[-1]

            # Calculate Support & Resistance levels
            try:
                sr_data = calculate_sr_levels(df['High'], df['Low'], df['Close'], df['Volume'])
            except Exception as e:
                logger.debug(f"S/R calculation failed for {ticker}: {e}")
                sr_data = {}

            # Get stock name from meta
            meta = result.get('meta', {})
            stock_name = meta.get('symbol', ticker)

            # Use yesterday's close from meta for accurate daily change
            prev_close = meta.get('chartPreviousClose') or meta.get('previousClose') or df.iloc[-2]['Close']
            daily_change_pct = ((latest['Close'] - prev_close) / prev_close) * 100

            return {
                'name': stock_name,
                'price': latest['Close'],
                'change': daily_change_pct,
                'ma_fast': latest['MA_FAST'],
                'ma_slow': latest['MA_SLOW'],
                'rsi': latest['RSI'],
                'volume': latest['Volume'],
                'atr': atr_val,
                'candles': len(df),
                'source': 'yahoo_v8',
                'macd': latest['MACD'],
                'macd_signal': latest['MACD_SIGNAL'],
                'macd_hist': latest['MACD_HIST'],
                'bb_upper': latest['BB_UPPER'],
                'bb_middle': latest['BB_MIDDLE'],
                'bb_lower': latest['BB_LOWER'],
                'volume_ma': latest['VOLUME_MA'],
                'volume_ratio': latest['VOLUME_RATIO'],
                'vwap': vwap_data['current'],
                'htf_trend': htf_trend,
                'adx': adx_data['adx_current'],
                'plus_di': adx_data['plus_di_current'],
                'minus_di': adx_data['minus_di_current'],
                'adx_strong': adx_data['strong_trend'],
                'raw_df': df,  # For pattern detection
                'sr': sr_data or {},
                'support': sr_data.get('nearest_support', {}).get('level') if sr_data and sr_data.get('nearest_support') else None,
                'resistance': sr_data.get('nearest_resistance', {}).get('level') if sr_data and sr_data.get('nearest_resistance') else None,
            }

        except Exception as e:
            logger.error(f"Yahoo v8 error for {ticker}: {type(e).__name__}: {e}")
            return None

    def get_stock_data_combined(self, ticker: str, interval: str = '5m', period: str = '5d',
                                priority: bool = False) -> StockDataResult:
        """Get stock data - try Yahoo Finance first, then v8 API, TradingView, then Finnhub.

        Returns StockDataResult with structured error information for better error handling.

        priority=True: jalur yang dipicu user (/analisa) - request Yahoo boleh
        memakai kuota yang dicadangkan untuk user.
        """
        base_ticker = ticker.replace('.JK', '')

        # Track which sources failed and why
        failures: List[Dict[str, str]] = []

        if base_ticker in YAHOO_BLACKLIST:
            # Try v8 first for blacklisted
            data = self.get_stock_data_v8(ticker, interval, period)
            if data:
                return StockDataResult(success=True, data=data, source='yahoo_v8')

            # Try TradingView
            data = self.get_stock_data_tradingview(base_ticker)
            if data:
                return StockDataResult(success=True, data=data, source='tradingview')

            # Try Finnhub
            if FINNHUB_API_KEY:
                data = self.get_stock_data_finnhub(base_ticker)
                if data:
                    return StockDataResult(success=True, data=data, source='finnhub')

            return StockDataResult(
                success=False,
                error=f"All sources failed for {base_ticker}",
                source='all',
                retry_after=60
            )

        # Try Yahoo Finance first
        data = self.get_stock_data(ticker, interval, period, priority=priority)
        if data:
            return StockDataResult(success=True, data=data, source='yahoo')

        # Try Yahoo Finance v8 API as backup
        data = self.get_stock_data_v8(ticker, interval, period)
        if data:
            return StockDataResult(success=True, data=data, source='yahoo_v8')

        # Try TradingView
        data = self.get_stock_data_tradingview(base_ticker)
        if data:
            return StockDataResult(success=True, data=data, source='tradingview')

        # Try Finnhub as final fallback
        if FINNHUB_API_KEY:
            data = self.get_stock_data_finnhub(base_ticker)
            if data:
                return StockDataResult(success=True, data=data, source='finnhub')

        # All sources failed - check circuit breakers for rate limit info
        yahoo_breaker = _circuit_breakers.get('yahoo')
        tv_breaker = _circuit_breakers.get('tradingview')

        # Kalau bukan karena rate limit, dan Yahoo memang tidak punya data
        # untuk ticker ini, tandai ticker-nya supaya jalur background
        # berhenti mencarinya. Ticker yang ditandai tidak dilatedif user
        # (mis. /analisa), jadi kalau datanya muncul lagi, user tetap bisa
        # memakainya.
        if (_yahoo_had_no_data()
                and not (yahoo_breaker and yahoo_breaker.state.name == 'OPEN')
                and not (tv_breaker and tv_breaker.state.name == 'OPEN')):
            ticker_health.mark_unavailable(
                base_ticker, reason='tidak ada data harga di sumber data manapun')

        retry_after = 30  # Default retry
        if yahoo_breaker and yahoo_breaker.state.name == 'OPEN':
            retry_after = yahoo_breaker.recovery_timeout
            return StockDataResult(
                success=False,
                error="Yahoo Finance rate limited",
                source='yahoo',
                retry_after=retry_after
            )
        if tv_breaker and tv_breaker.state.name == 'OPEN':
            retry_after = tv_breaker.recovery_timeout
            return StockDataResult(
                success=False,
                error="TradingView rate limited",
                source='tradingview',
                retry_after=retry_after
            )

        return StockDataResult(
            success=False,
            error=f"All sources failed for {ticker}. Yahoo & TradingView not responding.",
            source='all',
            retry_after=retry_after
        )

    def get_stock_data_finnhub(self, ticker: str, retry: int = 1):
        """Get stock data from Finnhub API"""
        if not FINNHUB_API_KEY:
            return None

        breaker = _circuit_breakers.get('finnhub')
        if breaker and not breaker.can_execute():
            logger.warning(f"Finnhub circuit breaker OPEN for {ticker}, skipping")
            return None

        for attempt in range(retry):
            try:
                time.sleep(0.1)

                # Finnhub uses Indonesia: prefix for IDX stocks
                symbol = f"IDX:{ticker}"
                url = f"https://finnhub.io/api/v1/scan/technical-indicator?symbol={symbol}&token={FINNHUB_API_KEY}"

                resp = _session.get(url, timeout=10)

                if resp.status_code != 200:
                    if attempt < retry - 1:
                        time.sleep(exponential_backoff(attempt, base_delay=1.0, max_delay=10))
                        continue
                    if breaker:
                        breaker.record_failure()
                    return None

                data = resp.json()
                if not data or data.get('s') != 'no_signals':
                    # Get quote data
                    quote_url = f"https://finnhub.io/api/v1/quote?symbol={symbol}&token={FINNHUB_API_KEY}"
                    quote_resp = _session.get(quote_url, timeout=10)

                    if quote_resp.status_code != 200:
                        if breaker:
                            breaker.record_failure()
                        return None

                    quote = quote_resp.json()
                    if not quote or quote.get('c') == 0:
                        if breaker:
                            breaker.record_failure()
                        return None

                    price = quote.get('c', 0)
                    change = quote.get('dp', 0)

                    if price <= 0:
                        if breaker:
                            breaker.record_failure()
                        return None

                    if breaker:
                        breaker.record_success()

                    return {
                        'price': price,
                        'change': change,
                        # Finnhub hanya memberi harga - semua indikator
                        # teknikal dulu di-hardcode netral. Sekarang dibiarkan
                        # kosong + degraded supaya mesin sinyal tidak
                        # menganggap ini data sungguhan.
                        'rsi': None,
                        'ma_fast': None,
                        'ma_slow': None,
                        'macd': None,
                        'macd_signal': None,
                        'macd_hist': None,
                        'bb_upper': None,
                        'bb_middle': None,
                        'bb_lower': None,
                        'volume_ratio': 1.0,
                        'atr': price * 0.015,
                        'candles': 100,
                        'source': 'finnhub',
                        'degraded': True,
                        'indicator_missing': ['rsi', 'ma', 'macd', 'bb'],
                    }

            except Exception as e:
                logger.error(f"Finnhub error for {ticker}: {type(e).__name__}: {e}")
                if attempt < retry - 1:
                    time.sleep(exponential_backoff(attempt, base_delay=1.0, max_delay=10))
                    continue
                if breaker:
                    breaker.record_failure(str(e))

        return None

    def load_stocks(self):
        """Load IDX stocks with smart cache strategy.

        Strategy:
        1. Any cache exists -> return immediately (fast startup)
        2. In background, check age and refresh if > 24h
        3. No cache + network -> fetch synchronously (one-time blocking)
        4. No cache + no network -> fallback idx_stocks.py
        """
        import json as _json
        import os as _os
        import threading as _threading
        from datetime import datetime, timezone, timedelta

        WIB = timezone(timedelta(hours=7))
        cache_file = _os.path.join(
            _os.path.dirname(_os.path.dirname(__file__)), 'data', 'stocks_cache.json'
        )
        cache_ttl_hours = 24
        url = "https://scanner.tradingview.com/indonesia/scan"

        # Step 1: Return from cache if any exists (fast startup)
        if _os.path.exists(cache_file):
            try:
                with open(cache_file, 'r', encoding='utf-8') as f:
                    cache = _json.load(f)
                stocks = cache.get('stocks', {})
                if stocks:
                    logger.info(f"Loaded {len(stocks)} stocks from cache (instant)")
                    # Background refresh if stale
                    self._maybe_refresh_cache(cache_file, cache_ttl_hours, url, stocks)
                    return stocks
            except Exception:
                pass

        # Step 2: No cache - fetch synchronously (one-time)
        logger.info("No stocks cache, fetching from TradingView...")
        stocks = self._fetch_stocks_from_tradingview(url)
        if stocks:
            self._save_stocks_cache(cache_file, stocks)
            return stocks

        # Step 3: Network failed + no cache -> fallback
        logger.warning("TradingView failed and no cache, falling back to idx_stocks.py")
        try:
            from data.idx_stocks import ALL_IDX_STOCKS
            stocks = dict(ALL_IDX_STOCKS)
            logger.info(f"Loaded {len(stocks)} stocks from idx_stocks.py")
        except ImportError:
            logger.error("Could not import idx_stocks.py fallback")
            stocks = {}
        return stocks

    def _maybe_refresh_cache(self, cache_file, ttl_hours, url, current_stocks):
        """Background refresh if cache is stale (> 24h old)."""
        import json as _json
        from datetime import datetime, timezone, timedelta

        WIB = timezone(timedelta(hours=7))
        try:
            with open(cache_file, 'r', encoding='utf-8') as f:
                cache = _json.load(f)
            cached_at = datetime.fromisoformat(
                cache['cached_at'].replace('Z', '+00:00'))
            age_hours = (datetime.now(WIB) - cached_at.astimezone(WIB)).total_seconds() / 3600

            if age_hours < ttl_hours:
                logger.debug(f"Cache fresh ({age_hours:.1f}h) - no refresh needed")
                return
            logger.info(f"Cache stale ({age_hours:.1f}h) - refreshing in background")
        except Exception:
            return

        def _worker():
            try:
                fresh = self._fetch_stocks_from_tradingview(url)
                if fresh and len(fresh) > 0:
                    self._save_stocks_cache(cache_file, fresh)
                    logger.info(f"Background refresh: {len(fresh)} stocks updated")
            except Exception as e:
                logger.warning(f"Background refresh failed: {e}")

        _threading.Thread(target=_worker, daemon=True, name='StocksCacheRefresh').start()

    def _fetch_stocks_from_tradingview(self, url):
        """Fetch all IDX stocks from TradingView scanner API."""
        stocks = {}
        for page in range(5):
            offset = page * 200
            payload = {
                'filter': [],
                'symbols': {'query': {'tickers': []}},
                'columns': ['name', 'description'],
                'range': [offset, offset + 200]
            }
            try:
                resp = _session.post(url, json=payload, timeout=10)
                data = resp.json()
                items = data.get('data', [])
                if not items:
                    break
                for item in items:
                    symbol = item.get('s', '')
                    if symbol.startswith('IDX:'):
                        ticker = symbol.replace('IDX:', '')
                        d = item.get('d', [])
                        name = d[1] if len(d) > 1 else (d[0] if d else ticker)
                        stocks[ticker] = name
            except Exception as e:
                logger.warning(f"TradingView error (page {page}): {e}")
                break
        return stocks

    def _save_stocks_cache(self, cache_file, stocks):
        """Save stocks to JSON cache file."""
        import json as _json
        import os as _os
        from datetime import datetime, timezone, timedelta

        WIB = timezone(timedelta(hours=7))
        try:
            _os.makedirs(_os.path.dirname(cache_file), exist_ok=True)
            cache_data = {
                'stocks': stocks,
                'cached_at': datetime.now(WIB).isoformat(),
                'count': len(stocks),
            }
            with open(cache_file, 'w', encoding='utf-8') as f:
                _json.dump(cache_data, f, ensure_ascii=False, indent=2)
            logger.info(f"Saved {len(stocks)} stocks to cache")
        except Exception as e:
            logger.warning(f"Failed to save stocks cache: {e}")


stock_service = StockService()
