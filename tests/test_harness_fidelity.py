"""Harness harus meniru bot live: satu posisi per aset, isi di harga nyata.

Dua asumsi lama membuat angka backtest lebih bagus dari kenyataan:

1. **Posisi tumpang tindih.** Harness cuma pakai cooldown (12 bar)
   sementara horizon 40 bar, jadi sampai 4 posisi terbuka untuk satu
   ticker - semuanya mengikuti harga yang sama. Bot live cuma punya satu
   posisi per aset. Expectancy per trade jadi overweight (trade-nya
   saling berkorelasi sempurna) dan total PnL bukan kurva ekuitas.

2. **Isi di close bar sinyal.** Sinyal dihitung dari data bar i, jadi
   close bar i baru diketahui setelah bar itu selesai. User menerima
   notifikasi setelah itu dan mengisi di bar BERIKUTNYA. Isi di close
   bar i itu asumsi yang tak mungkin terjadi dan optimistic.

Catatan soal cooldown: cooldown (12 bar) selalu lebih ketat dari
horizon (40 bar) untuk sinyal yang jaraknya < 12 bar. Jadi aturan
"tidak ada posisi tumpang tindih" diuji dengan sinyal yang jaraknya
LEBIH dari cooldown tapi masih di dalam horizon --situ baru aturan
posisi yang menentukan.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.backtest import run_backtest  # noqa: E402


def _frame(closes, opens=None):
    import pandas as pd
    closes = [float(c) for c in closes]
    if opens is None:
        opens = closes
    return pd.DataFrame({
        'Open': opens,
        'High': [c + 0.5 for c in closes],
        'Low': [c - 0.5 for c in closes],
        'Close': closes,
        'Volume': [1000.0] * len(closes),
    })


def _signal(bar, price, tp1=None, tp2=None, tp3=None, sl=None, atr=2.0,
            direction='BUY'):
    return {
        'bar': bar,
        'signal': direction,
        'signal_type': 'BUY' if direction == 'BUY' else 'SELL',
        'quality': 'MODERATE',
        'buy_score': 60,
        'sell_score': 0,
        'htf_trend': 'up',
        'regime': 'none',
        'price': price,
        'atr': atr,
        'tp1': tp1 if tp1 is not None else price * 1.02,
        'tp2': tp2 if tp2 is not None else price * 1.04,
        'tp3': tp3 if tp3 is not None else price * 1.06,
        'sl': sl if sl is not None else price * 0.96,
        'mom_10': 0.0,
        'rsi': 55,
        'adx': 25,
    }


class TestNoOverlappingPositions:
    def test_sinyal_baru_saat_posisi_lama_masih_hidup_diabaikan(self):
        """Sinyal di bar 30 (lewat cooldown) tapi posisi dari bar 0 masih
        hidup (horizon 40) -> harus diabaikan, seperti bot live."""
        df = _frame([100.0] * 80)
        signals = [_signal(0, 100.0), _signal(30, 100.0)]
        trades = run_backtest(df, 'stock', '60', horizon=40, cooldown_bars=12,
                              signals=signals, exit_model='signal')
        assert len(trades) == 1, (
            "harusnya 1 posisi (bot live cuma satu per aset), "
            f"dapat {len(trades)}")
        assert trades[0]['bar'] == 0

    def test_sinyal_setelah_posisi_tutup_diterima(self):
        """Posisi yang sudah tutup melepas tempatnya untuk sinyal baru."""
        # Harga jatuh ke SL di bar 2 -> posisi tutup di bar 2
        closes = [100.0, 100.0, 94.0, 90.0] + [90.0] * 56
        df = _frame(closes)
        signals = [
            _signal(0, 100.0, sl=98.0),
            _signal(20, 90.0),
        ]
        trades = run_backtest(df, 'stock', '60', horizon=40, cooldown_bars=12,
                              signals=signals, exit_model='signal')
        assert len(trades) == 2, "sinyal setelah posisi ditutup harus diambil"
        assert [t['bar'] for t in trades] == [0, 20]

    def test_sinyal_terblokir_tidak_menelan_cooldown(self):
        """Sinyal yang diabaikan aturan posisi tidak boleh menelan slot
        cooldown.

        Kalau iya, sinyal berikutnya (yang sebenarnya boleh diambil) ikut
        terblokir cooldown - dan jumlah trade jadi terlalu sedikit.
        """
        # Posisi dari bar 0 tutup di bar 15 (harga kena TP1).
        # Sinyal di bar 10 diblokir aturan posisi. Sinyal di bar 20 harus
        # BOLEH diambil: cooldown-nya dihitung dari sinyal terakhir yang
        # benar-benar diambil (bar 0), bukan dari sinyal yang diblokir.
        # Harga tembus TP3 (106) di bar 15 -> posisi tutup di sana.
        closes = [100.0] * 15 + [107.0] * 65
        df = _frame(closes)
        signals = [
            _signal(0, 100.0, tp1=102.0, tp2=104.0, tp3=106.0, sl=96.0),
            _signal(10, 100.0),     # diblokir aturan posisi (posisi masih hidup)
            _signal(20, 100.0),     # harus boleh diambil
        ]
        trades = run_backtest(df, 'stock', '60', horizon=40, cooldown_bars=12,
                              signals=signals, exit_model='signal')
        assert [t['bar'] for t in trades] == [0, 20], (
            "sinyal yang diblokir aturan posisi tidak boleh menelan slot "
            f"cooldown - hasil: {[t['bar'] for t in trades]}")

    def test_tumpang_tindih_bisa_dimatikan(self):
        """Perilaku lama harus masih bisa diukur lewat flag."""
        df = _frame([100.0] * 80)
        signals = [_signal(0, 100.0), _signal(30, 100.0)]
        trades = run_backtest(df, 'stock', '60', horizon=40, cooldown_bars=12,
                              signals=signals, exit_model='signal',
                              allow_overlapping=True)
        assert len(trades) == 2, \
            "allow_overlapping=True harus mengembalikan perilaku lama"


class TestFillPrice:
    def test_isi_di_open_bar_berikutnya(self):
        """Entry harus di OPEN bar setelah bar sinyal, bukan close bar sinyal."""
        closes = [100.0] * 30
        opens = [100.0] + [110.0] * 29
        df = _frame(closes, opens)
        signals = [_signal(0, 100.0, tp1=102.0, tp2=104.0, tp3=106.0,
                           sl=96.0)]
        trades = run_backtest(df, 'stock', '60', horizon=40, cooldown_bars=12,
                              signals=signals, exit_model='signal',
                              fill='next_open')
        assert len(trades) == 1
        assert trades[0]['entry_price'] == pytest.approx(110.0), \
            "entry harus di open bar berikutnya (110), bukan close bar sinyal (100)"

    def test_close_fill_masih_bisa_dipakai(self):
        """Perilaku lama harus masih bisa diukur lewat flag."""
        closes = [100.0] * 30
        opens = [100.0] + [110.0] * 29
        df = _frame(closes, opens)
        signals = [_signal(0, 100.0)]
        trades = run_backtest(df, 'stock', '60', horizon=40, cooldown_bars=12,
                              signals=signals, exit_model='signal',
                              fill='close')
        assert trades[0]['entry_price'] == pytest.approx(100.0)

    def test_level_tp_sl_ikut_geser_ke_harga_isi(self):
        """Jarak TP/SL harus tetap sama, cuma dipindah ke harga isi."""
        closes = [100.0] * 30
        opens = [100.0] + [105.0] * 29
        df = _frame(closes, opens)
        # TP1 = 102 (jarak +2 dari 100), SL = 96 (jarak -4 dari 100)
        signals = [_signal(0, 100.0, tp1=102.0, tp2=104.0, tp3=106.0,
                           sl=96.0)]
        trades = run_backtest(df, 'stock', '60', horizon=40, cooldown_bars=12,
                              signals=signals, exit_model='signal',
                              fill='next_open')
        t = trades[0]
        # Harga isi 105 -> TP1 jadi 107, SL jadi 101 (jarak tetap +2 / -4)
        assert t['tp1_ret_pct'] == pytest.approx((107.0 - 105.0) / 105.0 * 100)
        assert t['sl_ret_pct'] == pytest.approx((101.0 - 105.0) / 105.0 * 100)
