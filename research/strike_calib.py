"""How well do Binance 1-second prices reproduce the official starting prices of the
nested pairs? The safe pairing only needs the SIGN of (strike5 - strike15) right.

  python research/strike_calib.py COIN [DIR]      (DIR default data/pairs)

Downloads Binance 1s prices for the settled period (resumable) into
DIR/COIN/binance-1s.csv, then, for several time shifts, reports the error of the
estimated (strike5 - strike15) in basis points and, for each skip margin, how
many pairs would be skipped and how many would get the wrong pairing.
"""
import csv
import sys
from pathlib import Path

sys.path.insert(0, ".")
from btc5m.history import Prices, fetch_prices
from btc5m.pairs import twap

SYMBOLS = {"btc": "BTCUSDT", "eth": "ETHUSDT", "sol": "SOLUSDT", "xrp": "XRPUSDT"}


def est(prices, boundary, shift):
    ticks = [(t, prices.at(t + shift)) for t in range(boundary - 59, boundary + 1)]
    ticks = [(t, p) for t, p in ticks if p is not None]
    return twap(ticks, boundary) if ticks else None


def main(coin, root):
    d = root / coin
    with (d / "settled.csv").open(encoding="utf-8", newline="") as fh:
        settled = [r for r in csv.DictReader(fh)]
    starts = sorted(int(r["start15"]) for r in settled)
    path = d / "binance-1s.csv"
    fetch_prices(starts[0] - 180, starts[-1] + 900, path, log=lambda m: None, symbol=SYMBOLS[coin])
    prices = Prices.load(path)
    print(f"== {coin}: {len(settled)} settled pairs, Binance prices {len(prices.values)} s")
    for shift in (-4, -3, -2, -1, 0):
        errs, rows = [], []
        for r in settled:
            s = int(r["start15"])
            k5, k15 = float(r["strike5"]), float(r["strike15"])
            e5, e15 = est(prices, s + 600, shift), est(prices, s, shift)
            if e5 is None or e15 is None:
                continue
            true_bp = (k5 - k15) / k15 * 1e4
            est_bp = (e5 - e15) / e15 * 1e4
            errs.append(abs(est_bp - true_bp))
            rows.append((true_bp, est_bp))
        if not errs:
            continue
        errs.sort()
        n = len(errs)
        line = (f"  shift {shift:+d}s: |error| bp median {errs[n // 2]:.2f}, p99 {errs[int(n * 0.99)]:.2f}, "
                f"max {errs[-1]:.2f} | margin -> skipped, wrong:")
        for m in (0.5, 1, 2, 3, 5):
            skipped = sum(abs(e) < m for _, e in rows)
            wrong = sum(abs(e) >= m and (e > 0) != (t > 0) for t, e in rows)
            line += f"  {m:g}bp {skipped}/{wrong}"
        print(line)


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2] if len(sys.argv) > 2 else "data/pairs"))
