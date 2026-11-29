#!/usr/bin/env python3
"""Ukur ulang aturan gerbang tren harian (lihat docs/SPEC.md 3.1.2).

Kenapa skrip ini ada: angka di SPEC 3.1.2 (expectancy +4,291 %/trade,
t=+2,97, 13 dari 17 ticker positif) sebelumnya dihitung dengan harness
yang TIDAK ada di repo - jadi tidak bisa direproduksi maupun dicek ulang.
Skrip ini memakai harness yang sama dengan bot (utils/backtest.py) dan
menghitung statistiknya sendiri, sehingga angkanya bisa diulang.

Statistik yang dihitung:

- exp_pooled  : rata-rata P/L per trade dari SEMUA trade (ticker yang
                lebih ramai trade jadi lebih berat - ini yang dilaporkan
                sebagai angka utama).
- exp_ticker  : rata-rata dari expectancy per ticker (setiap ticker
                sama berat).
- t_stat      : uji antar-ticker. Tiap ticker diperlakukan sebagai satu
                klaster, jadi ticker yang lebih ramai trade tidak
                menumbangkan hasil.
- ticker_positif: berapa ticker yang expectancy-nya positif.

Usage:
    python scripts/ukur_gerbang_tren.py
    python scripts/ukur_gerbang_tren.py --period 2y --split-bar 475
"""
import argparse
import os
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Aturan yang dibandingkan di SPEC 3.1.2. Tiap lengan memakai mesin
# sinyal yang sama, yang dibedakan hanya gerbang entry-nya.
ARMS: dict[str, dict[str, Any]] = {
    # Gerbang utama: SELL hanya saat tren harian naik.
    'gate': dict(trend_gate=True),
    # Semua sinyal, tanpa gerbang arah.
    'all': dict(trend_gate=False),
    # BUY saja, tanpa gerbang arah.
    'buy_only': dict(trend_gate=False, long_only=True),
    # SELL saja, tanpa gerbang arah.
    'sell_only': dict(trend_gate=False, signal_types=['SELL']),
    # Hanya sinyal yang searah tren besar (HTF).
    'with_trend': dict(trend_gate=False, htf_align='with'),
    # BUY saat tren turun (beli dip).
    'buy_dip': dict(trend_gate=False, htf_align='counter', long_only=True),
}


DEFAULT_TICKERS = (
    'BTC-USD,ETH-USD,SOL-USD,ADA-USD,DOGE-USD,XRP-USD,BNB-USD,AVAX-USD,'
    'LINK-USD,DOT-USD,LTC-USD,ATOM-USD,NEAR-USD,ARB-USD,OP-USD,FIL-USD,'
    'INJ-USD'
)


def _stats_from_pnls(pnls_by_ticker):
    """ expectancy + uji antar-ticker dari daftar P/L per ticker."""
    import statistics

    per_ticker = {t: list(v) for t, v in pnls_by_ticker.items() if v}
    semua = [x for v in per_ticker.values() for x in v]

    if not semua:
        return None

    exp_pooled = sum(semua) / len(semua)
    exp_ticker = sum(sum(v) / len(v) for v in per_ticker.values()) / len(per_ticker)

    # t-stat antar ticker: tiap ticker = satu klaster
    means = [sum(v) / len(v) for v in per_ticker.values()]
    t_stat = None
    if len(means) > 1:
        try:
            se = statistics.stdev(means) / (len(means) ** 0.5)
            t_stat = (exp_ticker / se) if se else None
        except statistics.StatisticsError:
            t_stat = None

    positives = sum(1 for m in means if m > 0)

    hasil = {
        'n': len(semua),
        'n_ticker': len(per_ticker),
        'exp_pooled': exp_pooled,
        'exp_ticker': exp_ticker,
        't_stat': t_stat,
        'ticker_positif': positives,
        'per_ticker': {t: sum(v) / len(v) for t, v in per_ticker.items()},
    }

    return hasil


def _stats(trades_by_ticker, fee_pct, split_bar=None):
    """Expectancy + uji antar-ticker dari daftar trade per ticker."""
    pnls_by_ticker = {}
    for ticker, trades in trades_by_ticker.items():
        pnls_by_ticker[ticker] = [
            t.get('exit_ret_pct', 0.0) - fee_pct for t in trades]

    hasil = _stats_from_pnls(pnls_by_ticker)
    if hasil is None:
        return None

    if split_bar is not None:
        # Pisahkan trade berdasarkan bar-nya (bar relatif per ticker).
        awal = {}
        akhir = {}
        for ticker, trades in trades_by_ticker.items():
            for t in trades:
                target = awal if t['bar'] < split_bar else akhir
                target.setdefault(ticker, []).append(
                    t.get('exit_ret_pct', 0.0) - fee_pct)
        hasil['awal'] = _stats_from_pnls(awal)
        hasil['akhir'] = _stats_from_pnls(akhir)
    return hasil


def _cetak(label, hasil):
    if not hasil:
        print(f"{label}: (tidak ada trade)")
        return
    t = hasil['t_stat']
    print(f"{label}:")
    print(f"   n trade            : {hasil['n']}  (dari {hasil['n_ticker']} ticker)")
    print(f"   expectancy pooled  : {hasil['exp_pooled']:+.3f} %/trade")
    print(f"   expectancy per ticker: {hasil['exp_ticker']:+.3f} %/trade")
    if t is not None:
        print(f"   t-stat (antar ticker): {t:+.2f}")
    print(f"   ticker positif     : {hasil['ticker_positif']}/{hasil['n_ticker']}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tickers', default=DEFAULT_TICKERS)
    parser.add_argument('--interval', default='1d')
    parser.add_argument('--period', default='2y')
    parser.add_argument('--timeframe', default='1440',
                        help='kunci timeframe untuk mesin sinyal (1440 = harian)')
    parser.add_argument('--horizon', type=int, default=40)
    parser.add_argument('--cooldown', type=int, default=12)
    parser.add_argument('--fee', type=float, default=0.16,
                        help='fee per putaran dalam persen')
    parser.add_argument('--exit-model', default='signal',
                        choices=['tp1', 'signal', 'ladder'])
    parser.add_argument('--split-bar', type=int, default=None,
                        help='bar untuk membagi jendela (mis. 475)')
    parser.add_argument('--per-ticker', action='store_true',
                        help='cetak expectancy tiap ticker')
    parser.add_argument('--arm', default='gate', choices=sorted(ARMS),
                        help=("Aturan yang diukur. 'gate' = gerbang tren "
                              "harian (aturan utama SPEC 3.1.2), lengan "
                              "lain untuk perbandingan."))
    args = parser.parse_args()

    from utils.backtest import run_backtest, find_data_problems
    from scripts.backtest import fetch_df

    tickers = [t.strip() for t in args.tickers.split(',') if t.strip()]
    trades_by_ticker = {}
    gagal = []

    for ticker in tickers:
        df = fetch_df(ticker, args.interval, args.period)
        if df is None or len(df) < 150:
            print(f"  ! {ticker}: data kurang, dilewati")
            gagal.append(ticker)
            continue
        # Penjaga kualitas data: seri dengan lonjakan harga > 300% (skala
        # harga berubah) atau seri beku (ticker delist) bikin hasil ukur
        # tidak trustworthy - tickernya dilewati, bukan dihitung diam-diam.
        #
        # Dulu ticker seperti TIA dieksklusikan manual di daftar ticker,
        # jadi kalau serinya rusak lagi tidak ada yang tahu. Sekarang
        # penjaganya otomatis.
        problems = find_data_problems(df)
        if problems:
            print(f"  ! {ticker}: data bermasalah ({'; '.join(problems)}) - dilewati")
            gagal.append(ticker)
            continue
        trades = run_backtest(df, market='crypto', timeframe=args.timeframe,
                              horizon=args.horizon, cooldown_bars=args.cooldown,
                              exit_model=args.exit_model, **ARMS[args.arm])
        trades_by_ticker[ticker] = trades
        print(f"  - {ticker}: {len(df)} bar, {len(trades)} trade")

    print()
    hasil = _stats(trades_by_ticker, args.fee, args.split_bar)
    _cetak(f"LENGAN: {args.arm}", hasil)

    if args.split_bar and hasil and hasil.get('awal'):
        print()
        _cetak(f'JENDELA AWAL (bar < {args.split_bar})', hasil['awal'])
        _cetak(f'JENDELA AKHIR (bar >= {args.split_bar})', hasil['akhir'])

    if args.per_ticker and hasil:
        print()
        print('Expectancy per ticker:')
        for ticker, exp in sorted(hasil['per_ticker'].items(),
                                  key=lambda kv: -kv[1]):
            print(f"   {ticker:14s} {exp:+.3f} %/trade")

    if gagal:
        print(f"\nTicker yang dilewati: {', '.join(gagal)}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
