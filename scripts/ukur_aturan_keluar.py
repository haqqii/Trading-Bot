#!/usr/bin/env python3
"""Ukur aturan keluar (SL diam vs SL bergerak) di beberapa jendela waktu.

Kenapa butuh lebih dari satu jendela: hasil ukur di satu periode bisa
kebetulan - pasar sedang tren atau sedang sideways. Kalau kesimpulan tidak
berlaku di periode lain, fitur itu belum layak jadi default.

Skrip ini mengukur tiap jendela terpisah (ticker yang sama, periode
berbeda) lalu menggabungkan semuanya, sehingga kelihatan:
- apakah arah kesimpulan sama di tiap jendela
- berapa hasil kumulatifnya kalau bot dijalankan sepanjang periode itu

Curva ekuitas digabung dengan mengalikan faktor tiap jendela (k-window),
jadi sama dengan bot yang jalan terus tanpa jeda.

Usage:
    python scripts/ukur_aturan_keluar.py --market crypto \
        --tickers BTC-USD,ETH-USD,SOL-USD,ADA-USD,DOGE-USD \
        --windows "2026-03-03:2026-05-31,2026-06-01:2026-08-31,2026-09-01:2026-11-28"

    python scripts/ukur_aturan_keluar.py --market stock \
        --tickers BBCA.JK,BBRI.JK,TLKM.JK \
        --windows "2025-06-01:2025-11-30,2025-12-01:2026-05-31,2026-06-01:2026-11-28"

Tiga lengan (tambah breakeven-saja: SL terkunci di entry setelah TP1 tapi
tidak pernah trailing):

    python scripts/ukur_aturan_keluar.py --market crypto --varian tiga \
        --tickers BTC-USD,ETH-USD,SOL-USD,ADA-USD,DOGE-USD \
        --windows "2026-03-03:2026-06-01,2026-06-01:2026-09-01,2026-09-01:2026-11-30"
"""
import argparse
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DEFAULT_CRYPTO = 'BTC-USD,ETH-USD,SOL-USD,ADA-USD,DOGE-USD'
DEFAULT_STOCK = 'BBCA.JK,BBRI.JK,TLKM.JK'


def _fmt(v, dec=2):
    return f"{v:.{dec}f}".replace('.', ',')


def _metrics(trades, fee_pct):
    """Metrik yang sama dengan tabel SPEC: n, win rate, timeout, expectancy,
    total PnL, kurva ekuitas."""
    if not trades:
        return None
    pnls = [t.get('exit_ret_pct', 0.0) - fee_pct for t in trades]
    n = len(pnls)
    timeout = sum(1 for t in trades if t['outcome'] == 'timeout')
    decided = [p for p, t in zip(pnls, trades) if t['outcome'] != 'timeout']
    wins = sum(1 for p in decided if p > 0)
    equity = 1.0
    for p in pnls:
        equity *= (1 + p / 100.0)
    return dict(
        n=n,
        win_rate=(wins / len(decided) * 100) if decided else 0.0,
        timeout_pct=(timeout / n * 100),
        expectancy=(sum(pnls) / n),
        total=sum(pnls),
        equity=(equity - 1) * 100.0,
    )


def _gabung(liste_metrik):
    """Gabungkan beberapa jendela: expectancy dari semua trade, kurva
    ekuitas dari perkalian faktor tiap jendela."""
    if not liste_metrik:
        return None
    n = sum(m['n'] for m in liste_metrik)
    equity = 1.0
    for m in liste_metrik:
        equity *= (1 + m['equity'] / 100.0)
    return dict(
        n=n,
        win_rate=(sum(m['win_rate'] * m['n'] for m in liste_metrik) / n),
        timeout_pct=(sum(m['timeout_pct'] * m['n'] for m in liste_metrik) / n),
        expectancy=(sum(m['expectancy'] * m['n'] for m in liste_metrik) / n),
        total=sum(m['total'] for m in liste_metrik),
        equity=(equity - 1) * 100.0,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--market', choices=['stock', 'crypto'],
                        default='crypto')
    parser.add_argument('--tickers', default=None)
    parser.add_argument('--interval', default='1h')
    parser.add_argument('--windows', required=True,
                        help='Daftar jendela "awal:akhir" dipisah koma')
    parser.add_argument('--horizon', type=int, default=40)
    parser.add_argument('--cooldown', type=int, default=12)
    parser.add_argument('--fee', type=float, default=None,
                        help='Fee per putaran (persen). Default: 0,16 crypto '
                             'dan 0,30 saham IDX')
    parser.add_argument('--exit-model', default='signal',
                        choices=['tp1', 'signal', 'ladder'])
    parser.add_argument('--varian', default='dua', choices=['dua', 'tiga'],
                        help='"tiga" menambah lengan breakeven-saja: SL '
                             'terkunci di entry setelah TP1 tapi TIDAK pernah '
                             'trailing (winner tidak dipotong).')
    args = parser.parse_args()

    tickers = [t.strip() for t in (args.tickers or (
        DEFAULT_CRYPTO if args.market == 'crypto' else DEFAULT_STOCK)).split(',')
        if t.strip()]
    fee = args.fee if args.fee is not None else (
        0.16 if args.market == 'crypto' else 0.30)

    from utils.backtest import (compare_exit_mgmt, compare_exit_variants,
                                find_data_problems)
    from scripts.backtest import fetch_df

    jendela = []
    for w in args.windows.split(','):
        w = w.strip()
        if not w:
            continue
        awal, _, akhir = w.partition(':')
        jendela.append((awal.strip(), akhir.strip() or None))
    if not jendela:
        print("Format --windows: 'awal:akhir,awal:akhir'", flush=True)
        return 1

    print(f"{args.market.upper()}  interval {args.interval}  fee {fee}%/putaran", flush=True)
    print(f"model exit '{args.exit_model}', horizon {args.horizon}, "
          f"cooldown {args.cooldown}", flush=True)
    print(f"ticker: {', '.join(tickers)}\n", flush=True)

    semua_diam = []
    semua_gerak = []
    semua_breakeven = []
    for awal, akhir in jendela:
        trades_diam = []
        trades_gerak = []
        trades_breakeven = []
        dilewati = []
        for ticker in tickers:
            df = fetch_df(ticker, args.interval, None, start=awal, end=akhir)
            if df is None or len(df) < 150:
                dilewati.append(f"{ticker} (data kurang)")
                continue
            problems = find_data_problems(df)
            if problems:
                dilewati.append(f"{ticker} ({'; '.join(problems)})")
                continue
            if args.varian == 'tiga':
                r = compare_exit_variants(df, market=args.market, timeframe='60',
                                          horizon=args.horizon,
                                          cooldown_bars=args.cooldown,
                                          fee_pct=fee, exit_model=args.exit_model)
                trades_diam.extend(r['trades_diam'])
                trades_gerak.extend(r['trades_bergerak'])
                trades_breakeven.extend(r['trades_breakeven'])
            else:
                r = compare_exit_mgmt(df, market=args.market, timeframe='60',
                                      horizon=args.horizon,
                                      cooldown_bars=args.cooldown,
                                      fee_pct=fee, exit_model=args.exit_model)
                trades_diam.extend(r['trades_off'])
                trades_gerak.extend(r['trades_on'])

        m_diam = _metrics(trades_diam, fee)
        m_gerak = _metrics(trades_gerak, fee)
        m_breakeven = _metrics(trades_breakeven, fee)
        label = f"{awal} s/d {akhir or 'sekarang'}"
        print(f"=== {label} ===", flush=True)
        if not m_diam or not m_gerak:
            print("   (tidak ada trade)\n", flush=True)
            continue
        print(f"   SL diam     : n={m_diam['n']:4d}  exp={_fmt(m_diam['expectancy'], 3)} %/trade"
              f"  win={m_diam['win_rate']:.0f}%  timeout={m_diam['timeout_pct']:.0f}%"
              f"  ekuitas={_fmt(m_diam['equity'], 1)}%", flush=True)
        print(f"   SL bergerak : n={m_gerak['n']:4d}  exp={_fmt(m_gerak['expectancy'], 3)} %/trade"
              f"  win={m_gerak['win_rate']:.0f}%  timeout={m_gerak['timeout_pct']:.0f}%"
              f"  ekuitas={_fmt(m_gerak['equity'], 1)}%", flush=True)
        if args.varian == 'tiga':
            print(f"   Breakeven   : n={m_breakeven['n']:4d}  exp={_fmt(m_breakeven['expectancy'], 3)} %/trade"
                  f"  win={m_breakeven['win_rate']:.0f}%  timeout={m_breakeven['timeout_pct']:.0f}%"
                  f"  ekuitas={_fmt(m_breakeven['equity'], 1)}%", flush=True)
        selisih = m_gerak['equity'] - m_diam['equity']
        arah = "SL BERGERAK lebih baik" if selisih > 0 else "SL DIAM lebih baik"
        print(f"   -> selisih kurva ekuitas: {_fmt(selisih, 1)}% "
              f"({arah})\n", flush=True)
        semua_diam.append(m_diam)
        semua_gerak.append(m_gerak)
        if args.varian == 'tiga' and m_breakeven:
            semua_breakeven.append(m_breakeven)

    gabung_diam = _gabung(semua_diam)
    gabung_gerak = _gabung(semua_gerak)
    if not gabung_diam:
        print("Tidak ada trade sama sekali", flush=True)
        return 1

    print("=== GABUNGAN SEMUA JENDELA ===", flush=True)
    print(f"   SL diam     : n={gabung_diam['n']:4d}  exp={_fmt(gabung_diam['expectancy'], 3)} %/trade"
          f"  win={gabung_diam['win_rate']:.0f}%  timeout={gabung_diam['timeout_pct']:.0f}%"
          f"  ekuitas={_fmt(gabung_diam['equity'], 1)}%", flush=True)
    print(f"   SL bergerak : n={gabung_gerak['n']:4d}  exp={_fmt(gabung_gerak['expectancy'], 3)} %/trade"
          f"  win={gabung_gerak['win_rate']:.0f}%  timeout={gabung_gerak['timeout_pct']:.0f}%"
          f"  ekuitas={_fmt(gabung_gerak['equity'], 1)}%", flush=True)
    selisih = gabung_gerak['equity'] - gabung_diam['equity']
    print(f"   -> selisih: {_fmt(selisih, 1)}% "
          f"({'SL bergerak lebih baik' if selisih > 0 else 'SL diam lebih baik'})", flush=True)
    if args.varian == 'tiga':
        gabung_be = _gabung(semua_breakeven)
        if gabung_be:
            print(f"   Breakeven   : n={gabung_be['n']:4d}  exp={_fmt(gabung_be['expectancy'], 3)} %/trade"
                  f"  win={gabung_be['win_rate']:.0f}%  timeout={gabung_be['timeout_pct']:.0f}%"
                  f"  ekuitas={_fmt(gabung_be['equity'], 1)}%", flush=True)
            sel_be = gabung_be['equity'] - gabung_diam['equity']
            sel_be_g = gabung_be['equity'] - gabung_gerak['equity']
            print(f"   -> breakeven vs SL diam: {_fmt(sel_be, 1)}% "
                  f"({'breakeven lebih baik' if sel_be > 0 else 'SL diam lebih baik'})", flush=True)
            print(f"   -> breakeven vs SL bergerak: {_fmt(sel_be_g, 1)}% "
                  f"({'breakeven lebih baik' if sel_be_g > 0 else 'SL bergerak lebih baik'})", flush=True)
    print(f"\n   jendela: {len(jendela)}", flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
