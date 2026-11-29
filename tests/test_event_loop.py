"""Event loop bot tidak boleh beku selama job yang pakai data blocking.

Provider data (Yahoo/CoinGecko) dipanggil sinkron: request HTTP + nunggu
slot limiter. Kalau dipanggil langsung di dalam fungsi async, event loop
tetap tertahan selama fetch - bot tidak bisa balas command Telegram, dan
notifikasi TP/SL (termasuk yang crypto) ikut terlambat.

Jalur crypto sudah pakai asyncio.to_thread sejak dulu; jalur saham tidak.
"""
import ast
import asyncio
import contextlib
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


async def _ticks_while(coro):
    """Jalankan coro sambil menghitung berapa kali loop bisa jalan.

    Kalau event loop beku, angka ini hampir nol selama coro jalan.
    """
    ticks = 0

    async def heartbeat():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    hb = asyncio.create_task(heartbeat())
    before = 0
    try:
        await coro
        before = ticks
    finally:
        hb.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await hb
    return ticks


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))


class FakeApp:
    def __init__(self):
        self.bot = FakeBot()


def _slow_fetch(delay=0.3):
    """Fetch yang blocking (meniru yfinance + limiter)."""
    def fetch(*args, **kwargs):
        time.sleep(delay)
        return None, False
    return fetch


class TestStockScanDoesNotBlock:
    """Scan saham: fetch datanya harus di thread."""

    @pytest.fixture
    def stock_env(self, monkeypatch):
        from handlers.scheduler import jobs_stocks
        from services import signal_service as signal_module

        class FakeSignalService:
            def generate_stock_signal(self, d):
                return {'signal': 'BUY', 'entry': 100.0, 'tp1': 101.0,
                        'tp2': 102.0, 'tp3': 103.0, 'sl': 97.0,
                        'buy_score': 60, 'quality': 'MODERATE'}

        monkeypatch.setattr(jobs_stocks, 'ALL_STOCKS', {'AAA': 'Aaa'})
        monkeypatch.setattr(jobs_stocks, 'now_wib',
                            lambda: _now_stock())
        monkeypatch.setattr(jobs_stocks, '_get_user_db',
                            lambda: {'1': {'notif_saham': True,
                                            'timeframe': '240',
                                            # toggle alert favorit harus
                                            # hidup, kalau tidak job-nya
                                            # keluar sebelum ada fetch
                                            'notif_alert_favorit': True,
                                            'favorit': {'AAA': 50.0}}})
        monkeypatch.setattr(jobs_stocks, '_get_last_buy_signals', lambda: {})
        monkeypatch.setattr(jobs_stocks, 'db', _FakeDB())
        # scan_ticker meng-import signal_service secara lokal, jadi
        # yang dipatch adalah atribut modulnya.
        monkeypatch.setattr(signal_module, 'signal_service', FakeSignalService())
        monkeypatch.setattr(jobs_stocks, '_schedule_followup_scan',
                            lambda *a, **k: None)
        # Scan dicatat per timeframe - kalau test lain baru saja scan,
        # scan berikutnya dianggap "belum waktunya" dan langsung dilewati,
        # jadi tidak ada fetch yang bisa diblokir.
        jobs_stocks._last_scan_by_tf.clear()
        return jobs_stocks

    def test_scan_tidak_membekukan_event_loop(self, stock_env, monkeypatch):
        """Heartbeat harus tetap jalan selama scan."""
        jobs_stocks = stock_env
        monkeypatch.setattr(jobs_stocks, 'get_stock_data_with_fallback',
                            _slow_fetch(0.3))

        app = FakeApp()
        ticks = asyncio.run(_ticks_while(
            jobs_stocks.check_stock_signals(app)))

        assert ticks > 5, (
            f"event loop beku - heartbeat cuma jalan {ticks} kali selama "
            "scan. Fetch-nya harus jalan di thread (asyncio.to_thread).")


class TestStockJobsDoNotBlock:
    """Job saham lain yang fetch harga: TP/SL, alert harga, alert favorit."""

    @pytest.fixture
    def stock_env(self, monkeypatch):
        from handlers.scheduler import jobs_stocks

        monkeypatch.setattr(jobs_stocks, 'now_wib', lambda: _now_stock())
        monkeypatch.setattr(jobs_stocks, 'ALL_STOCKS', {'AAA': 'Aaa'})
        monkeypatch.setattr(jobs_stocks, '_get_user_db', lambda: {
            '1': {'notif_saham': True, 'timeframe': '240',
                  'alerts': {'AAA': {'price': 50.0, 'type': 'BUY'}},
                  'favorit': {'AAA': 50.0},
                  # toggle alert favorit harus hidup, kalau tidak job-nya
                  # keluar sebelum ada fetch yang bisa diblokir
                  'notif_alert_favorit': True},
        })
        monkeypatch.setattr(jobs_stocks, '_get_last_buy_signals', lambda: {})
        monkeypatch.setattr(jobs_stocks, 'db', _FakeDB())
        return jobs_stocks

    def test_check_alerts_tidak_membekukan_event_loop(self, stock_env,
                                                      monkeypatch):
        """Job ini jalan TIAP MENIT - memblokir loop tiap menit berbahaya."""
        jobs_stocks = stock_env

        def slow_combined(*args, **kwargs):
            time.sleep(0.3)
            return None

        monkeypatch.setattr(jobs_stocks.stock_service, 'get_stock_data_combined',
                            slow_combined)

        app = FakeApp()
        ticks = asyncio.run(_ticks_while(jobs_stocks.check_alerts(app)))
        assert ticks > 5, (
            f"check_alerts membekukan event loop ({ticks} tick selama job)")

    def test_check_favorit_alerts_tidak_membekukan_event_loop(self, stock_env,
                                                              monkeypatch):
        jobs_stocks = stock_env

        def slow_combined(*args, **kwargs):
            time.sleep(0.3)
            return None

        monkeypatch.setattr(jobs_stocks.stock_service, 'get_stock_data_combined',
                            slow_combined)

        app = FakeApp()
        ticks = asyncio.run(_ticks_while(
            jobs_stocks.check_favorit_alerts(app)))
        assert ticks > 5, (
            f"check_favorit_alerts membekukan event loop ({ticks} tick)")


class TestNoBlockingCallInAsync:
    """Penjaga: tidak ada panggilan provider blocking langsung di async.

    Scan repo sendiri dan memastikan pemanggilan data provider (Yahoo /
    CoinGecko / chart) di dalam fungsi async selalu dibungkus
    asyncio.to_thread.
    """

    BLOCKING = {
        'get_stock_data_combined', 'get_stock_data', 'get_crypto_data',
        'get_crypto_data_combined', 'get_crypto_data_coingecko',
        'get_crypto_data_coingecko_bulk', 'get_stock_data_with_fallback',
        'get_crypto_data_with_fallback', 'generate_price_chart',
        'generate_crypto_chart', 'get_usd_idr_rate',
    }
    THREAD = ('to_thread', 'run_in_executor')

    def test_semua_panggilan_blocking_di_async_pakai_thread(self):
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        masalah = []
        for root, dirs, files in os.walk(repo):
            dirs[:] = [d for d in dirs if d not in
                       ('.git', '__pycache__', 'tests', 'snapshots', 'logs',
                        '.pytest_cache', 'node_modules')]
            for f in files:
                if not f.endswith('.py'):
                    continue
                path = os.path.join(root, f)
                try:
                    tree = ast.parse(open(path, encoding='utf-8').read())
                except Exception:
                    continue
                for node in ast.walk(tree):
                    if not isinstance(node, ast.AsyncFunctionDef):
                        continue
                    for sub in ast.walk(node):
                        if not isinstance(sub, ast.Call):
                            continue
                        fname = getattr(sub.func, 'attr',
                                       getattr(sub.func, 'id', ''))
                        if fname not in self.BLOCKING:
                            continue
                        if self._in_thread(sub):
                            continue
                        # panggilan di dalam helper sync yang nanti
                        # dijalankan di thread -> bukan masalah
                        if self._dalam_helper_yang_di_thread(node, sub):
                            continue
                        masalah.append(
                            f"{os.path.relpath(path, repo)}:{sub.lineno} "
                            f"{fname}() di {node.name}()")

        assert not masalah, (
            "Pemanggilan blocking di dalam async tanpa to_thread:\n  "
            + "\n  ".join(masalah))

    @staticmethod
    def _in_thread(call):
        for parent in ast.walk(call):
            if isinstance(parent, ast.Call):
                fname = getattr(parent.func, 'attr',
                               getattr(parent.func, 'id', ''))
                if fname in ('to_thread', 'run_in_executor'):
                    for a in list(parent.args) + [k.value
                                                 for k in parent.keywords]:
                        if a is call:
                            return True
        return False

    @classmethod
    def _dalam_helper_yang_di_thread(cls, async_fn, call):
        """True kalau panggilan ada di helper sync yang dikirim ke thread."""
        # Kumpulkan helper sync yang didefinisikan di dalam async_fn
        helpers = set()
        for node in ast.walk(async_fn):
            if isinstance(node, ast.FunctionDef):
                helpers.add(node)
        if not helpers:
            return False
        # Cek apakah helper itu dikirim ke to_thread
        for helper in helpers:
            for parent in ast.walk(async_fn):
                if not isinstance(parent, ast.Call):
                    continue
                fname = getattr(parent.func, 'attr',
                               getattr(parent.func, 'id', ''))
                if fname not in ('to_thread', 'run_in_executor'):
                    continue
                for a in list(parent.args) + [k.value
                                             for k in parent.keywords]:
                    # Yang dikirim ke thread biasanya berupa Name, bukan
                    # objek FunctionDef langsung.
                    match = (a is helper) or (
                        isinstance(a, ast.Name) and a.id == helper.name)
                    if match:
                        # panggilan di dalam helper ini aman
                        for sub in ast.walk(helper):
                            if sub is call:
                                return True
        return False


class _FakeDB:
    """DB palsu - cukup untuk job yang butuh baca/tulis sinyal."""

    def get_all_signals(self):
        return {}

    def save_active_signal(self, **kwargs):
        return True

    def save_signal_outcome(self, *args, **kwargs):
        return True

    def update_signal_extra(self, *args, **kwargs):
        return True

    def checkpoint(self):
        pass

    def prune_signal_history(self, keep_days=90):
        return 0


def _now_stock():
    from datetime import datetime, timezone, timedelta
    wib = timezone(timedelta(hours=7))
    # 10:00 WIB, hari kerja
    return datetime(2026, 10, 21, 10, 0, tzinfo=wib)
