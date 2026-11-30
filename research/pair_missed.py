"""Why did the pair strategy skip cheap moments? Counts, per coin, the 15-minute
markets where the safe pairing (by the official strikes) was logged at or under
a cost, and which rule would have stopped a buy.

  python research/pair_missed.py [DIR]      (default data/pairs)
"""
import csv
import sys
from pathlib import Path


def rows(path):
    try:
        with path.open(encoding="utf-8", newline="") as fh:
            return list(csv.DictReader(fh))
    except OSError:
        return []


def main(root):
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        settled = {int(r["start15"]): r for r in rows(d / "settled.csv")}
        traded = {int(r["start15"]) for r in rows(d / "trades.csv")}
        by = {}
        for p in sorted(d.glob("books-*.csv")):
            for r in rows(p):
                by.setdefault(int(r["start15"]), []).append(r)
        stats = {"<=1.00": 0, "<=0.99": 0, "0.99-1.00 only": 0, "one snapshot only": 0,
                 "2+ in a row": 0, "under 5 shares": 0, "traded": 0, "pay": [], "secs": []}
        for s, st in settled.items():
            leg = "a" if float(st["strike5"]) <= float(st["strike15"]) else "b"
            snaps = sorted(by.get(s, []), key=lambda r: float(r["ts"]))
            pts = [(float(r["ts"]), float(r[f"cost_{leg}"]), float(r[f"size_{leg}"])) for r in snaps]
            le100 = [p for p in pts if p[1] <= 1.00]
            if not le100:
                continue
            stats["<=1.00"] += 1
            stats["traded"] += s in traded
            pay = ((st["winner5"] == "UP") + (st["winner15"] == "DOWN") if leg == "a"
                   else (st["winner5"] == "DOWN") + (st["winner15"] == "UP"))
            stats["pay"].append((pay - le100[0][1]) / le100[0][1])
            le099 = [p for p in pts if p[1] <= 0.99]
            if not le099:
                stats["0.99-1.00 only"] += 1
                continue
            stats["<=0.99"] += 1
            if all(p[2] < 5 for p in le099):
                stats["under 5 shares"] += 1
            run = best = 1
            for a, b in zip(le099, le099[1:]):
                run = run + 1 if b[0] - a[0] <= 1.6 else 1
                best = max(best, run)
            stats["2+ in a row" if best >= 2 else "one snapshot only"] += 1
            # how long the cheapest stretch lasted, in seconds
            stats["secs"].append(le099[-1][0] - le099[0][0])
        pays = stats.pop("pay")
        secs = sorted(stats.pop("secs"))
        avg = sum(pays) / len(pays) * 100 if pays else 0.0
        print(f"== {d.name}: {len(settled)} markets settled")
        print("   " + ", ".join(f"{k}: {v}" for k, v in stats.items()))
        print(f"   first cheap snapshot (<= 1.00) would have returned {avg:+.1f}% on average; "
              f"cheap stretch length (s): median {secs[len(secs) // 2] if secs else 0:.0f}")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "data/pairs"))
