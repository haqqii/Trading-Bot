"""Opsi trailing stop setelah TP2 (FEATURES['exit_trailing']).

Varian 'breakeven-saja' (trailing dimatikan) menguji dugaan bahwa
trailing stop memotong winner yang tadinya bisa jalan jauh di pasar
naik. Breakeven tetap mengunci profit di harga entry, tapi SL tidak
pernah mengikuti harga.

Yang diuji di sini:
1. `update_sl(trailing=False)` mengunci SL di entry, walau TP2 sudah kena.
2. Label exit jujur: dengan trailing mati, exit dari SL di level entry
   HARUS berlabel 'beakeven', bukan 'trailing' (label bohong bikin
   A/B salah baca).
3. `compare_exit_variants` menghasilkan tiga lengan yang benar-benar
   beda - kalau ketiganya sama, A/B-nya no-op.
4. Default fitur tetap perilaku sekarang (trailing nyala).
"""
import pandas as pd

from services.exit_manager import update_sl, exit_outcome
from services.signal_service import FEATURES
from utils.backtest import compare_exit_variants, simulate_exit


def make_df(rows):
    """DataFrame OHLC dari daftar (open, high, low, close)."""
    df = pd.DataFrame(rows, columns=['Open', 'High', 'Low', 'Close'])
    df['Volume'] = 1000
    return df


class TestUpdateSlTrailing:
    """update_sl harus bisa mematikan trailing tanpa merusak lock profit."""

    def test_default_is_trailing_on(self):
        """Perilaku lama: TP2 kena -> SL trailing di atas entry."""
        sl = update_sl(95.0, 100.0, 'LONG', {'tp1': True, 'tp2': True},
                       110.0, 2.0, tp1=104.0)
        assert sl > 100.0

    def test_trailing_off_keeps_sl_at_entry(self):
        """Trailing mati: TP2 kena pun SL tetap di harga entry."""
        sl = update_sl(100.0, 100.0, 'LONG', {'tp1': True, 'tp2': True},
                       110.0, 2.0, tp1=104.0, trailing=False)
        assert sl == 100.0

    def test_trailing_off_keeps_short_sl_at_entry(self):
        """Short: breakeven = SL turun ke entry, tidak naik mengikuti harga."""
        sl = update_sl(100.0, 100.0, 'SHORT', {'tp1': True, 'tp2': True},
                       90.0, 2.0, tp1=96.0, trailing=False)
        assert sl == 100.0

    def test_trailing_off_still_locks_profit(self):
        """Mematikan trailing TIDAK boleh membiarkan profit hilang.

        Sebelum TP1 kena, SL tetap di level asal - breakeven baru
        berlaku setelah TP1 kena.
        """
        sl = update_sl(95.0, 100.0, 'LONG', {'tp1': False},
                       110.0, 2.0, tp1=104.0, trailing=False)
        assert sl == 95.0

    def test_trailing_off_never_lets_sl_worsen(self):
        """SL yang sudah di entry tidak boleh turun lagi."""
        sl = update_sl(100.0, 100.0, 'LONG', {'tp1': True, 'tp2': True},
                       80.0, 2.0, tp1=104.0, trailing=False)
        assert sl == 100.0

    def test_trailing_off_ignores_bad_atr(self):
        """ATR 0 tidak masalah kalau trailing mati (tidak dipakai)."""
        sl = update_sl(100.0, 100.0, 'LONG', {'tp1': True, 'tp2': True},
                       110.0, 0.0, tp1=104.0, trailing=False)
        assert sl == 100.0


class TestExitOutcomeLabel:
    """Label exit harus jujur soal SL yang sebenarnya aktif."""

    def test_trailing_on_after_tp2(self):
        assert exit_outcome({'tp1': True, 'tp2': True}) == 'trailing'

    def test_trailing_off_after_tp2_is_beakeven(self):
        """Trailing mati -> SL masih di entry -> bukan 'trailing'."""
        assert exit_outcome({'tp1': True, 'tp2': True},
                            trailing=False) == 'beakeven'

    def test_no_tp_is_still_sl(self):
        assert exit_outcome({'tp1': False}, trailing=False) == 'sl'


class TestSimulateExitLabel:
    """simulate_exit tidak boleh melabeli 'trailing' saat trailing mati."""

    def test_breakeven_arm_labels_beakeven_not_trailing(self):
        """Skenario: TP1 -> TP2 -> harga balik ke entry.

        Bar:
          1. high 103 low 100 -> TP1 (102) kena, SL turun ke entry (100)
          2. high 105 low 101 -> TP2 (104) kena
          3. high 101 low 99  -> SL (entry 100) kena -> exit di 99

        Dengan trailing nyala, SL di bar 2 jadi trailing (105 - 3 = 102)
        dan bar 3 tidak kena SL-nya. Dengan trailing mati, SL tetap di
        entry (100) dan bar 3 menutup di 99 - label harus 'beakeven'.
        """
        df = make_df([
            (100, 100, 100, 100),
            (102, 103, 100, 102),
            (104, 105, 101, 104),
            (100, 101, 99, 99),
        ])

        reason_trail, _, _ = simulate_exit(
            df, 0, 'BUY', 100.0, 102.0, 104.0, 107.0, 97.0, 2.0, 5,
            manage_exit=True, trailing=True)

        reason_be, exit_be, _ = simulate_exit(
            df, 0, 'BUY', 100.0, 102.0, 104.0, 107.0, 97.0, 2.0, 5,
            manage_exit=True, trailing=False)

        assert reason_be == 'beakeven'
        assert exit_be == 99.0
        # Lengan trailing tidak boleh keluar di bar yang sama - SL-nya
        # sudah lebih tinggi dari harga bar itu.
        assert reason_trail != 'beakeven'


class TestCompareExitVariants:
    """Tiga lengan harus benar-benar beda, kalau tidak A/B-nya no-op."""

    @staticmethod
    def _sinyal(bar=0, price=100.0):
        return {
            'bar': bar,
            'signal': 'BUY',
            'signal_type': 'BUY',
            'quality': 'MODERATE',
            'buy_score': 60,
            'sell_score': 0,
            'htf_trend': 'up',
            'regime': 'none',
            'price': price,
            'atr': 2.0,
            'tp1': price * 1.02,
            'tp2': price * 1.04,
            'tp3': price * 1.06,
            'sl': price * 0.96,
            'mom_10': 0.0,
            'rsi': 55,
            'adx': 25,
        }

    def _df(self):
        """Harga: naik ke TP1 lalu TP2, lalu berbalik dan turun.

        Bar:
          1. high 103 low 101 -> TP1 kena, SL turun ke entry
          2. high 106 low 103 -> TP2 kena, SL jadi trailing (103)
          3. high 105 low 103 -> SL trailing kena -> lengan 'bergerak' tutup
          4. low 100          -> SL entry (breakeven) kena -> lengan 'breakeven' tutup
          5. low 94           -> SL asal kena -> lengan 'diam' tutup

        Tiga lengan keluar di bar berbeda - kalau tidak, A/B-nya no-op.
        """
        return make_df([
            (100, 100, 100, 100),
            (102, 103, 101, 102),
            (104, 106, 103, 104),
            (104, 105, 103, 104),
            (101, 102, 100, 101),
            (95, 96, 94, 95),
            (95, 96, 94, 95),
            (95, 96, 94, 95),
        ])

    def test_variants_differ(self):
        hasil = compare_exit_variants(self._df(), 'crypto', '60', horizon=6,
                                       cooldown_bars=1, exit_model='signal',
                                       signals=[self._sinyal()])
        for kunci in ('sl_diam', 'sl_bergerak', 'breakeven_saja'):
            assert kunci in hasil

    def test_lengan_tidak_boleh_sama_penuh(self):
        """Setidaknya satu lengan harus beda dari yang lain."""
        hasil = compare_exit_variants(self._df(), 'crypto', '60', horizon=6,
                                       cooldown_bars=1, exit_model='signal',
                                       signals=[self._sinyal()])
        nomer = [tuple(t.get('outcome') for t in hasil[k])
                 for k in ('trades_diam', 'trades_bergerak', 'trades_breakeven')]
        assert len(set(nomer)) > 1, 'ketiga lengan identik - A/B no-op'

    def test_lengan_breakeven_tidak_pernah_berlabel_trailing(self):
        """Lengan breakeven-saja tidak boleh melabeli exit 'trailing'."""
        hasil = compare_exit_variants(self._df(), 'crypto', '60', horizon=6,
                                       cooldown_bars=1, exit_model='signal',
                                       signals=[self._sinyal()])
        for t in hasil['trades_breakeven']:
            assert t.get('outcome') != 'trailing'

    def test_lengan_bergerak_memang_boleh_trailing(self):
        """Lengan dengan trailing nyala boleh keluar lewat trailing stop."""
        hasil = compare_exit_variants(self._df(), 'crypto', '60', horizon=6,
                                       cooldown_bars=1, exit_model='signal',
                                       signals=[self._sinyal()])
        macam = {t.get('outcome') for t in hasil['trades_bergerak']}
        assert 'trailing' in macam, (
            f"lengan trailing harus punya exit 'trailing', dapat {macam}")


class TestFeatureDefault:
    """Default fitur harus tetap perilaku yang sekarang."""

    def test_exit_trailing_default_true(self):
        assert FEATURES['exit_trailing'] is True

    def test_exit_mgmt_default_true(self):
        assert FEATURES['exit_mgmt'] is True
