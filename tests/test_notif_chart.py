"""Chart di notifikasi - dan yang paling penting: notifikasi TIDAK boleh
hilang kalau chart gagal.

Sinyal yang hilang jauh lebih buruk daripada chart yang hilang, jadi
setiap jalur chart wajib punya fallback ke pesan teks.
"""
import io
import os
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_ROOT, 'handlers', 'scheduler'))

from handlers.scheduler._common import (  # noqa: E402
    TELEGRAM_CAPTION_LIMIT, chart_interval_untuk_tf, kirim_notif_dengan_chart)


class FakeBot:
    def __init__(self, gagal_foto=False):
        self.pesan = []
        self.foto = []
        self.gagal_foto = gagal_foto

    async def send_message(self, chat_id, text, **kwargs):
        self.pesan.append((chat_id, text))
        return None

    async def send_photo(self, chat_id, photo=None, caption=None, **kwargs):
        if self.gagal_foto:
            raise RuntimeError('Telegram menolak foto')
        self.foto.append((chat_id, photo, caption))
        return None


class FakeApp:
    def __init__(self, gagal_foto=False):
        self.bot = FakeBot(gagal_foto)


class FakeChart:
    """Palsukan chart_service.generate_price_chart."""

    def __init__(self, hasil):
        self.hasil = hasil
        self.panggil = []

    def generate_price_chart(self, ticker, interval=None, period=None, **kw):
        self.panggil.append((ticker, interval, period))
        return self.hasil


@pytest.fixture
def chart_palsu(monkeypatch):
    """Pasang chart_service palsu dan kembalikan objeknya."""
    import services.chart_service as cs

    palsu = FakeChart(io.BytesIO(b'\x89PNG' + b'0' * 200))
    monkeypatch.setattr(cs.chart_service, 'generate_price_chart',
                        palsu.generate_price_chart)
    return palsu


class TestKirimDenganChart:
    @pytest.mark.asyncio
    async def test_kirim_foto_dengan_caption(self, chart_palsu):
        app = FakeApp()
        ok = await kirim_notif_dengan_chart(app, 1, 'pesan sinyal', 'BTC-USD',
                                            interval='1h', period='5d')
        assert ok is True
        assert len(app.bot.foto) == 1, 'chart harus dikirim sebagai foto'
        assert app.bot.foto[0][2] == 'pesan sinyal', 'pesan jadi caption'
        assert not app.bot.pesan, 'tidak perlu kirim teks terpisah'

    @pytest.mark.asyncio
    async def test_chart_gagal_pesan_tetap_dikirim(self, monkeypatch):
        """INI YANG PENTING: chart gagal -> sinyal tetap sampai."""
        import services.chart_service as cs

        monkeypatch.setattr(cs.chart_service, 'generate_price_chart',
                            lambda *a, **k: None)
        app = FakeApp()
        ok = await kirim_notif_dengan_chart(app, 1, 'pesan sinyal', 'BTC-USD',
                                            interval='1h', period='5d')
        assert ok is True
        assert not app.bot.foto
        assert len(app.bot.pesan) == 1, 'pesan teks harus tetap dikirim'
        assert app.bot.pesan[0][1] == 'pesan sinyal'

    @pytest.mark.asyncio
    async def test_chart_melempar_pesan_tetap_dikirim(self, monkeypatch):
        """Exception saat render juga tidak boleh menelan notifikasi."""
        import services.chart_service as cs

        def melempar(*a, **k):
            raise RuntimeError('matplotlib meledak')

        monkeypatch.setattr(cs.chart_service, 'generate_price_chart', melempar)
        app = FakeApp()
        ok = await kirim_notif_dengan_chart(app, 1, 'pesan sinyal', 'BTC-USD',
                                            interval='1h', period='5d')
        assert ok is True
        assert len(app.bot.pesan) == 1, 'pesan teks harus tetap dikirim'
        assert not app.bot.foto

    @pytest.mark.asyncio
    async def test_telegram_menolak_foto_pesan_tetap_dikirim(self, chart_palsu):
        """Kalau Telegram menolak foto, teksnya dikirim sebagai gantinya."""
        app = FakeApp(gagal_foto=True)
        ok = await kirim_notif_dengan_chart(app, 1, 'pesan sinyal', 'BTC-USD',
                                            interval='1h', period='5d')
        assert ok is True
        assert len(app.bot.pesan) == 1, 'pesan teks harus tetap dikirim'

    @pytest.mark.asyncio
    async def test_caption_panjang_foto_dan_teks_terpisah(self, chart_palsu):
        """Caption > 1024 ditolak Telegram -> foto tanpa caption + teks."""
        panjang = 'x' * (TELEGRAM_CAPTION_LIMIT + 50)
        app = FakeApp()
        await kirim_notif_dengan_chart(app, 1, panjang, 'BTC-USD',
                                      interval='1h', period='5d')
        assert len(app.bot.foto) == 1
        assert app.bot.foto[0][2] is None, 'caption harus dikosongkan'
        assert len(app.bot.pesan) == 1, 'teksnya dikirim terpisah'
        assert app.bot.pesan[0][1] == panjang

    @pytest.mark.asyncio
    async def test_interval_dan_period_terkirim(self, chart_palsu):
        app = FakeApp()
        await kirim_notif_dengan_chart(app, 1, 'pesan', 'BTC-USD',
                                      interval='4h', period='1mo')
        assert chart_palsu.panggil == [('BTC-USD', '4h', '1mo')]


class TestNormalisasiTicker:
    """Ticker dari watchlist user bisa datang tanpa suffix."""

    def test_crypto_tanpa_suffix_ditambah(self):
        from handlers.scheduler._common import _chart_ticker
        assert _chart_ticker('btc') == 'BTC-USD'
        assert _chart_ticker('SOL') == 'SOL-USD'

    def test_crypto_lah_sudah_benar_tetap(self):
        from handlers.scheduler._common import _chart_ticker
        assert _chart_ticker('BTC-USD') == 'BTC-USD'
        assert _chart_ticker('ETH-USDT') == 'ETH-USDT'

    def test_saham_tidak_diubah(self):
        from handlers.scheduler._common import _chart_ticker
        assert _chart_ticker('BBCA.JK') == 'BBCA.JK'
        assert _chart_ticker('BBCA') == 'BBCA-USD'


class TestIntervalUntukTf:
    def test_tf_menengah_pakai_1_jam(self):
        assert chart_interval_untuk_tf('60') == ('1h', '5d')
        assert chart_interval_untuk_tf('15') == ('1h', '5d')

    def test_tf_4_jam_pakai_4_jam(self):
        assert chart_interval_untuk_tf('240') == ('4h', '1mo')

    def test_tf_harian_pakai_harian(self):
        assert chart_interval_untuk_tf('1440') == ('1d', '3mo')

    def test_jumlah_bar_wajar(self):
        """Jumlah bar harus masuk akal - 5 menit sebulan = 8640 bar, yang
        di gambar 900px cuma jadi gumpalan."""
        import math
        for tf in ('1', '5', '15', '30', '60', '240', '1440'):
            interval, period = chart_interval_untuk_tf(tf)
            jam_per_bar = {'1m': 1 / 60, '5m': 5 / 60, '15m': 0.25,
                           '30m': 0.5, '1h': 1, '4h': 4, '1d': 24}[interval]
            hari = {'1d': 1, '5d': 5, '1mo': 30, '3mo': 90}[period]
            bar = math.ceil(hari * 24 / jam_per_bar)
            assert bar <= 800, f"TF {tf} -> {bar} bar, terlalu banyak"
