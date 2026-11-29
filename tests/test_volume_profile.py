"""Volume profile - regression test untuk bug indeks bin negatif.

Rentang harga diambil dari N bar TERAKHIR, tapi volume dijumlahkan dari N
bar TERLAMA. Untuk aset yang trennya naik, indeks binnya negatif besar ->
IndexError -> calculate_volume_profile balik {'error': ...} ->
calculate_sr_levels diam-diam membuang SEMUA zona volume profile (jadi
fitur TP/SL aware-S/R praktis mati untuk aset yang sedang tren).

Untuk indeks negatif kecil, numpy membungkusnya diam-diam -> volume masuk
ke bin yang salah -> support/resistance palsu.
"""
import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def make(prices, spread=0.6, volumes=None):
    """Buat OHLCV dari deret harga."""
    close = pd.Series(prices, dtype=float)
    n = len(close)
    if volumes is None:
        volumes = [1000.0] * n
    return (close + spread, close - spread, close,
            pd.Series(volumes, dtype=float))


class TestVolumeProfileNoCrash:
    def test_tren_naik_tidak_error(self):
        """Kasus yang dulu crash: indeks bin negatif besar."""
        from utils.indicators import calculate_volume_profile
        h, l, c, v = make([100 + i * 0.5 for i in range(120)])
        vp = calculate_volume_profile(h, l, c, v)
        assert 'error' not in vp, f"volume profile error: {vp.get('error')}"
        assert vp['high_volume_nodes'], "HVN harus ditemukan"

    def test_tren_turun_tidak_error(self):
        from utils.indicators import calculate_volume_profile
        h, l, c, v = make([160 - i * 0.5 for i in range(120)])
        vp = calculate_volume_profile(h, l, c, v)
        assert 'error' not in vp, f"volume profile error: {vp.get('error')}"

    def test_harga_datar_tidak_merusak(self):
        """High = Low = Close (rentang harga nol) -> dilaporkan, bukan dipaksa."""
        from utils.indicators import calculate_volume_profile
        n = 120
        flat = pd.Series([100.0] * n)
        vp = calculate_volume_profile(flat, flat, flat,
                                     pd.Series([1000.0] * n))
        assert 'error' in vp, \
            "rentang harga nol harus dilaporkan, bukan dipaksa jadi profil"

    def test_data_kurang_tidak_merusak(self):
        from utils.indicators import calculate_volume_profile
        h, l, c, v = make([100.0, 101.0, 102.0])
        vp = calculate_volume_profile(h, l, c, v)
        assert 'error' in vp


class TestVolumeProfileCorrect:
    def test_volume_terkumpul_di_harga_yang_benar(self):
        """HVN harus di level harga tempat volumenya benar-benar besar.

        Dulu (bug indeks negatif kecil) semua volume lama dibungkus numpy
        ke bin paling atas, jadi HVN muncul di harga tertinggi - padahal
        tradingnya ramai di harga rendah.
        """
        from utils.indicators import calculate_volume_profile
        # Tren turun: volume besar di 50 bar TERAKHIR (harga rendah)
        prices = [160 - i * 0.5 for i in range(120)]
        volumes = [100.0] * 70 + [10000.0] * 50
        h, l, c, v = make(prices, volumes=volumes)
        vp = calculate_volume_profile(h, l, c, v)
        assert 'error' not in vp

        harga_skarang = c.iloc[-1]
        # HVN teratas harus dekat harga sekarang (tempat volumenya),
        # bukan di puncak rentang harga.
        hvn_teratas = vp['high_volume_nodes'][0]['price']
        assert hvn_teratas < harga_skarang * 1.10, \
            (f"HVN di {hvn_teratas:.2f} padahal harga sekarang "
             f"{harga_skarang:.2f} - volume masuk ke bin yang salah")

    def test_total_volume_konservasi(self):
        """Volume di semua bin harus sama dengan total volume."""
        from utils.indicators import calculate_volume_profile
        rng = np.random.default_rng(3)
        prices = list(100 + rng.normal(0, 2, 120))
        volumes = list(rng.integers(100, 5000, 120).astype(float))
        h, l, c, v = make(prices, volumes=volumes)
        vp = calculate_volume_profile(h, l, c, v)
        assert 'error' not in vp
        total_bin = sum(n['volume'] for n in vp['high_volume_nodes'])
        total_bin += sum(n['volume'] for n in vp['low_volume_nodes'])
        # HVN + LVN tidak mencakup semua bin, jadi hanya cek <= total
        assert total_bin <= v.sum() + 1e-6

    def test_rentang_harga_mencakup_bar_terakhir(self):
        """Rentang harga harus dari N bar terakhir, bukan dari semua bar.

        Kalau rentangnya ikut bar paling lama, level S/R jadi terlalu jauh
        dari harga sekarang - dan HVN-nya bukan tempat harga benar-benar
        dwells.
        """
        from utils.indicators import calculate_volume_profile
        h, l, c, v = make([100 + i * 0.5 for i in range(120)])
        vp = calculate_volume_profile(h, l, c, v)
        assert 'error' not in vp
        lo, hi = vp['price_range']
        assert hi >= c.iloc[-1] - 1, "atasnya harus mencakup harga terakhir"
        # Bar ke-70 (50 bar terakhir mulai di index 70) closure-nya ~135
        assert lo > c.iloc[0] + 20, \
            "rentang harga ikut ke bar paling lama - harusnya cuma 50 bar"

    def test_semua_node_di_dalam_rentang_harga(self):
        """Tidak ada level S/R di luar rentang harga yang dihitung."""
        from utils.indicators import calculate_volume_profile
        h, l, c, v = make([100 + i * 0.3 for i in range(120)])
        vp = calculate_volume_profile(h, l, c, v)
        lo, hi = vp['price_range']
        for node in vp['high_volume_nodes'] + vp['low_volume_nodes']:
            assert lo - 1e-6 <= node['price'] <= hi + 1e-6


class TestSrLevelsUseVolumeProfile:
    def test_sr_levels_menyertakan_zona_volume_profile(self):
        """Zona volume profile harus ikut masuk daftar support/resistance."""
        from utils.indicators import calculate_sr_levels
        h, l, c, v = make([100 + i * 0.5 for i in range(120)])
        sr = calculate_sr_levels(h, l, c, v)
        assert 'error' not in sr['volume_profile'], \
            f"volume profile error: {sr['volume_profile'].get('error')}"
        types = [s['type'] for s in sr['all_supports']]
        assert 'volume_profile' in types, \
            "zona volume profile harus masuk daftar support"

    def test_sr_levels_tidak_hilang_di_aset_tren_naik(self):
        """Regression: dulu zona VP hilang total untuk aset tren naik."""
        from utils.indicators import calculate_sr_levels
        h, l, c, v = make([100 + i * 0.5 for i in range(120)])
        sr = calculate_sr_levels(h, l, c, v)
        assert len(sr['volume_profile'].get('support_zones', [])) > 0, \
            "zona support dari volume profile kosong untuk aset tren naik"


class TestVolumeProfileLogsError:
    def test_kegagalan_tercatat_di_log(self, caplog, monkeypatch):
        """Kegagalan volume profile harus kelihatan di log.

        calculate_sr_levels membaca key 'error' dan membuang semua zona
        volume profile kalau ada - jadi kegagalan yang diam-diam berarti
        fitur TP/SL aware-S/R quietly mati.
        """
        import logging
        import utils.indicators as ind

        class Boom(pd.Series):
            def tail(self, *a, **k):
                raise ValueError("ledakan")

        with caplog.at_level(logging.WARNING, logger='utils.indicators'):
            vp = ind.calculate_volume_profile(
                Boom([100.0] * 120), Boom([99.0] * 120), Boom([100.0] * 120),
                pd.Series([1000.0] * 120))

        assert 'error' in vp
        assert any('calculate_volume_profile gagal' in r.message
                   for r in caplog.records), \
            "kegagalan harus dicatat, bukan swallowed diam-diam"
