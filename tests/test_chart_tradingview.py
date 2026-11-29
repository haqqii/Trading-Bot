"""Chart harus mengikuti tampilan "Advanced Chart" TradingView.

Referensi visual: widget advanced chart TradingView - header 4 baris
(OHLC / Bollinger Band / VPVR), volume profile sebagai overlay di kanan
panel harga, badge berwarna di sumbu harga, panel RSI dan MACD dengan
badge nilai di kanan.

Yang dikunci di sini supaya refunding tidak diam-diam mengubahnya lagi:
- format header persis TradingView
- volume profile punya pemisahan volume naik / turun
- badge yang tumpang tindih disorhkan (supaya close terakhir dan close
  sebelumnya tetap terbaca dua-duanya)
- sumbu waktu pakai jam bulat, nomor hari saat tanggalnya berganti
"""
import os
import sys
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.chart_service import (ChartService, THEME, _volume_profile,
                                    _fmt_volume, _fmt_signed)


def _frame(n=120, seed=5):
    """Frame OHLC dengan bar naik DAN turun (dibutuhkan untuk split
    volume profile up/down)."""
    rng = np.random.default_rng(seed)
    close = 100 + np.cumsum(rng.normal(0, 0.4, n))
    # Open di atas atau di bawah close secara acak, jadi ada bar naik
    # dan bar turun.
    arah = rng.choice([-1.0, 1.0], size=n)
    open_ = close - arah * 0.1
    return pd.DataFrame({
        'Open': open_,
        'High': np.maximum(open_, close) + 0.5,
        'Low': np.minimum(open_, close) - 0.5,
        'Close': close,
        'Volume': rng.integers(1000, 9000, n).astype(float),
    }, index=pd.date_range('2025-01-01', periods=n, freq='1h'))


class TestVolumeProfileUpDown:
    """Volume profile harus memisahkan bar naik dan bar turun."""

    def test_punya_volume_naik_dan_turun(self):
        vp = _volume_profile(_frame())
        assert vp is not None
        assert 'vol_up' in vp and 'vol_down' in vp
        assert len(vp['vol_up']) == len(vp['centers'])

    def test_naik_plus_turun_sama_dengan_total(self):
        vp = _volume_profile(_frame())
        assert vp is not None
        total_naik_turun = float(vp['vol_up'].sum() + vp['vol_down'].sum())
        assert abs(total_naik_turun - vp['total']) < 1e-6

    def test_bar_naik_dan_turun_tidak_kosong(self):
        """Data harus punya bar naik DAN bar turun - kalau tidak, split
        up/down di chart jadi tidak ada gunanya."""
        vp = _volume_profile(_frame())
        assert vp is not None
        assert vp['vol_up'].sum() > 0
        assert vp['vol_down'].sum() > 0


class TestBadgeSpread:
    """Badge yang tumpang tindih harus disorhkan."""

    def test_badge_berdekatan_dipisah(self):
        items = [(10.0, 'merah'), (10.01, 'abu'), (50.0, 'biru')]
        hasil = ChartService._spread(items, 0.0, 100.0)
        posisi = [h[2] for h in hasil]
        assert len(posisi) == len(set(posisi)), "badge harus di posisi berbeda"
        # Jarak minimal antar badge = min_gap (0,05 dari rentang 0-100).
        urut = sorted(posisi)
        for a, b in zip(urut, urut[1:]):
            assert b - a >= 5.0 - 1e-9

    def test_badge_jauh_tidak_bergeser(self):
        """Badge yang tidak bertabrakan tetap di harga aslinya."""
        items = [(10.0, 'merah'), (90.0, 'biru')]
        hasil = ChartService._spread(items, 0.0, 100.0)
        for nilai, _warna, posisi in hasil:
            assert abs(posisi - nilai) < 1e-6


class TestTimeTicks:
    """Sumbu waktu: langkah bulat sesuai rentang, TradingView-style."""

    def test_langkah_bulat_dan_cukup_banyak(self):
        frame = _frame(120)
        posisi, langkah = ChartService._time_ticks(frame)
        assert posisi
        assert langkah in ChartService._LANGKAH_JAM, \
            f"langkah {langkah} bukan interval bulat"
        assert 2 <= len(posisi) <= 12, f"tick terlalu banyak/sedikit: {len(posisi)}"

    def test_chart_harian_labelnya_nomor_hari(self):
        """Chart 1 jam 5 hari -> tick per hari, labelnya nomor hari."""
        frame = _frame(120)
        posisi, langkah = ChartService._time_ticks(frame)
        assert langkah >= 24, f"langkah {langkah} jam, harusnya harian"
        labels = ChartService._time_labels(frame, posisi, langkah)
        assert all(lbl.isdigit() for lbl in labels), labels

    def test_chart_jam_labelnya_jam(self):
        """Chart 15 menit 2 hari -> tick per jam, labelnya jam + nomor hari."""
        import pandas as pd
        n = 2 * 24 * 4
        idx = pd.date_range('2025-01-01', periods=n, freq='15min')
        frame = pd.DataFrame({'Close': list(range(n))}, index=idx)
        posisi, langkah = ChartService._time_ticks(frame)
        assert langkah < 24, f"langkah {langkah} jam, harusnya di bawah harian"
        labels = ChartService._time_labels(frame, posisi, langkah)
        assert any(':' in lbl for lbl in labels), labels
        assert any(lbl.isdigit() for lbl in labels), \
            'nomor hari harus muncul saat tanggalnya berganti'

    def test_data_kosong_tidak_makes_crash(self):
        frame = _frame(120)
        posisi, _ = ChartService._time_ticks(frame.iloc[0:0])
        assert isinstance(posisi, list)


class TestFormatHelper:
    def test_volume_ringkas(self):
        assert _fmt_volume(12252) == '12.252K'
        assert _fmt_volume(25014) == '25.014K'
        assert _fmt_volume(1_500_000) == '1.500M'

    def test_tanda_minus_tradingview(self):
        """TradingView pakai minus U+2212, bukan '-'."""
        assert _fmt_signed(-0.44, 2) == '−0.44'
        assert _fmt_signed(0.44, 2) == '0.44'


class TestHistoryExtra:
    """Indikator harus penuh dari bar pertama yang ditampilkan.

    RSI(14)/MACD(26+9)/BB(20)/MA50 butuh bar sebelumnya. Kalau indikator
    dihitung dari data yang sudah dipotong, garisnya mulai dari tengah
    chart - dan di HP itu kelihatan seperti bolong di tepi kiri.

    TradingView menyelesaikan dengan memuat history tambahan lalu
    memotongnya; sama yang dilakukan di sini.
    """

    def test_ambil_history_lebih_lebar_dari_periode(self):
        import datetime as dt

        from services import chart_service as cs

        class FakeStock:
            def __init__(self):
                self.panggil = {}

            def history(self, interval=None, period=None, timeout=None,
                        start=None, end=None):
                self.panggil = dict(start=start, end=end)
                return pd.DataFrame({'Close': [1.0]},
                                    index=[pd.Timestamp('2025-01-01')])

        fake = FakeStock()
        _hist, batas = cs._fetch_with_history(fake, '1h', '5d')
        assert fake.panggil['start'] is not None, \
            "harus pakai start/end, bukan period"
        span = (fake.panggil['end'] - fake.panggil['start']).days
        assert span > 5, f"riwayat cuma {span} hari, harusnya > 5 (5 + ekstra)"
        assert (fake.panggil['end'] - batas).days == 5, \
            "batas potong harus 5 hari sebelum sekarang"

    def test_indikator_dihitung_dari_histori_penuh(self):
        """Indikator harus dapat lebih banyak bar daripada yang
        ditampilkan."""
        from unittest.mock import patch

        import services.chart_service as cs

        frame = _frame(300)
        n_dilihat = {}

        class FakeTicker:
            def __init__(self, ticker):
                pass

            def history(self, interval=None, period=None, timeout=None,
                        start=None, end=None):
                return frame.copy()

        asli = cs.calculate_rsi
        ith = {}

        def pembungkus(prices, *a, **k):
            ith['jumlah_bar'] = len(prices)
            return asli(prices, *a, **k)

        with patch.object(cs, 'calculate_rsi', pembungkus), \
                patch('yfinance.Ticker', FakeTicker):
            buf = cs.ChartService().generate_price_chart('BTC-USD', '1h', '5d')

        assert buf is not None, "chart gagal dirender"
        # Bar yang tampil = yang timestamp-nya >= batas (5 hari terakhir).
        batas = frame.index[-1] - pd.Timedelta(days=5)
        n_tampil = int((frame.index >= batas).sum())
        assert ith.get('jumlah_bar', 0) > n_tampil, (
            f"indikator cuma dapat {ith.get('jumlah_bar')} bar, "
            f"yang tampil {n_tampil} - history ekstra tidak dipakai")


class TestHeaderFormat:
    """Header harus 4 baris dengan format TradingView."""

    @staticmethod
    def _render():
        frame = _frame()

        class FakeTicker:
            def __init__(self, ticker):
                pass

            def history(self, interval=None, period=None, timeout=None,
                        start=None, end=None):
                return frame.copy()

        with patch('yfinance.Ticker', FakeTicker):
            return ChartService().generate_price_chart('BTC-USD', '1h', '5d')

    def test_gambar_png_valid(self):
        buf = self._render()
        assert buf is not None
        assert buf.getvalue()[:4] == b'\x89PNG'

    def test_ukuran_gambar_cukup_besar(self):
        """Gambar harus besar - di layar HP chart kecil tidak terbaca.

        Chart 800px terlalu kecil dibaca di HP, jadi dibesar ke 1080x900
        dan panel RSI/MACD dikasih ruang lebih.
        """
        from PIL import Image
        buf = self._render()
        im = Image.open(buf)
        assert im.size == (1080, 900), f"ukuran {im.size}, harusnya (1080, 900)"
        assert im.width >= 1000, "gambar harus lebar minimal 1000px"

    def test_warna_badge_terpakai(self):
        """Level indikator pakai warna TradingView: biru = BB, oranye =
        basis/MA, merah = harga terakhir."""
        assert THEME['bb'] == '#2962FF'
        assert THEME['ma'] == '#FF9800'
        assert THEME['badge_last'] == '#EF5350'
        assert THEME['rsi'] == '#7C4DFF'

    def test_volume_profile_ada_di_header(self):
        """Baris VPVR harus ada - ini yang bikin header beda dari chart
        biasa."""
        import services.chart_service as cs
        src = open(cs.__file__, encoding='utf-8').read()
        assert 'VPVR Number Of Rows' in src
        assert 'BB 20 2' in src
        assert 'RSI 14 SMA 14' in src
        assert 'MACD 12 26 close 9' in src

    def test_ma50_merah_ada(self):
        """MA50 merah - pasangan MA20 oranye untuk tren jangka panjang."""
        import services.chart_service as cs
        assert cs.MA_LONG_PERIOD == 50
        assert cs.THEME['ma_long'] == '#EF5350'
        src = open(cs.__file__, encoding='utf-8').read()
        assert 'MA_LONG_PERIOD' in src
        assert "THEME['ma_long']" in src

    def test_watermark_ada(self):
        """Tag bot harus ada, sejajar baris O H L C di ujung kanan header."""
        import services.chart_service as cs
        src = open(cs.__file__, encoding='utf-8').read()
        assert '@SignalOchobot' in src
        # Sejajar baris O H L C: koordinat y yang sama (0.60), kanan, sejajar,
        # dan lebih besar dari teks header (11 -> 15).
        assert '0.60' in src
        assert "ha='right'" in src
        assert 'fontsize=15' in src

    def test_badge_indicative_data_ada(self):
        """Badge 'Indicative data' - data kita bukan real-time, jadi
        honestly orang tahu."""
        import services.chart_service as cs
        src = open(cs.__file__, encoding='utf-8').read()
        assert 'Indicative data' in src
        assert 'indicative_bg' in cs.THEME
        assert 'indicative_fg' in cs.THEME

    def test_garis_indikator_tebal(self):
        """Garis RSI/MACD di panel terpisah harus tebal.

        Panel RSI dan MACD cuma berisi satu garis - kalau tipis, di HP
        tidak kelihatan sama sekali.
        """
        import services.chart_service as cs
        src = open(cs.__file__, encoding='utf-8').read()
        assert "linewidth=1.8" in src, "garis RSI harus tebal"
        assert "linewidth=1.6" in src, "garis MACD harus tebal"

    def test_garis_panel_harga_tipis(self):
        """Garis overlay di panel harga harus TIPIS.

        Panel harga penuh candle - kalau garis BB/MA tebel, garisnya yang
        mendominasi dan candle-nya hilang di baliknya.
        """
        import re

        import services.chart_service as cs
        src = open(cs.__file__, encoding='utf-8').read()
        # Ambil linewidth yang dipakai di panel harga (bb, ma, ma_long,
        # poc, garis harga terakhir).
        for pola in (r"ax_price\.plot\(.*?linewidth=([\d.]+)",
                     r"ax_price\.axhline\(.*?linewidth=([\d.]+)"):
            for nilai in re.findall(pola, src, re.S):
                assert float(nilai) <= 1.15, (
                    f"garis panel harga terlalu tebal: {nilai}")

    def test_vpvr_lebih_banyak_level(self):
        """Volume profile dibikin lebih halus dari 24 level TradingView.

        Kalau levelnya kasar, banyak level kosong dan profilnya terlihat
        bolong.
        """
        from services.chart_service import VP_BINS
        assert VP_BINS >= 32, f"VP_BINS {VP_BINS} terlalu kasar"

    def test_grid_tradingview(self):
        """Garis horizontal tipis, vertikal putus-putus."""
        import services.chart_service as cs
        src = open(cs.__file__, encoding='utf-8').read()
        assert "axis='y'" in src
        assert "axis='x'" in src
        assert '(0, (1, 4))' in src
