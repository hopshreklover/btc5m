"""`python -m btc5m pairs`: paper-trade nested market pairs on live data.

Places no orders. A nest is a short market and a longer one ending at the same
moment, which settle on the same final price: 5m in 15m, 15m in 1h, 5m in 1h.
For each coin (default Bitcoin, Ethereum, Solana, XRP) and nest it reads the four
order books once a second while the short market runs, takes the starting prices
from the oracle stream (or Binance when the stream is silent), makes paper buys
with `pairs.PairPaper`, and settles them with the official results.
Files in OUT/<coin>/ for 5m-15m, OUT/<coin>-15m1h/ and OUT/<coin>-5m1h/ for the
hourly nests (default OUT data/pairs); "5m"/"15m" columns mean short/long leg:
  books-YYYYMMDD.csv   snapshots where the safe pairing cost <= 1.01
  trades.csv           paper buys
  settled.csv          official strikes and winners, with the bot's own estimates
  results.csv          settled paper buys
"""

from __future__ import annotations

import asyncio
import csv
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import Config
from .history import GAMMA, KLINES, _get_json, kline_rows, parse_market
from .pairs import PairPaper, PairTrade, TickBuffer, choose_pair, pair_quote, twap

# When the oracle stream is silent, starting prices come from Binance 1-second
# prices instead (research/strike_calib.py measures how far off that can be).
BINANCE = {"btc": "BTCUSDT", "eth": "ETHUSDT", "sol": "SOLUSDT", "xrp": "XRPUSDT"}
# Calibrated on 1,025 settled pairs per coin (Nov 2026): the oracle at t matches
# Binance at t - 2 s (median error 0.3 bp, p99 2.0-2.5 bp); with a 2 or 3 bp margin
# none of the 4,100 pairs got the wrong pairing, 3 bp skips 10-15% of markets.
BINANCE_SHIFT_S = -2         # the oracle at t is Binance at t + shift
BINANCE_MARGIN_BP = 3.0      # skip pairs whose starting prices are closer than this

LABEL = {300: "5m", 900: "15m", 3600: "1h"}
# name -> (short, long) market lengths; the name is the folder suffix ("" keeps the
# original 5m/15m folders as they were)
NESTS = {"5m-15m": (300, 900), "15m-1h": (900, 3600), "5m-1h": (300, 3600)}


def nest_dir(out: Path, coin: str, short_s: int, long_s: int) -> Path:
    if (short_s, long_s) == (300, 900):
        return out / coin
    return out / f"{coin}-{LABEL[short_s]}{LABEL[long_s]}"


async def _binance_twap(symbol: str, boundary: int, shift: int = BINANCE_SHIFT_S) -> float | None:
    """60-second average of Binance 1s prices up to `boundary`, or None."""
    b = boundary + shift
    try:
        raw = await asyncio.to_thread(
            _get_json, KLINES.format(symbol=symbol, limit=62, ms=(b - 61) * 1000), 3)
    except Exception:  # noqa: BLE001 - try again on the next snapshot
        return None
    ticks = [(t - shift, p) for t, p in kline_rows(raw) if b - 60 < t <= b]
    if not ticks or ticks[-1][0] < boundary:      # last second not published yet
        return None
    return twap(ticks, boundary)


async def _strikes(coin: str, s15: int, buf: TickBuffer, cache: dict, oracle_bp: float,
                   short_start: int | None = None) -> tuple[float | None, float | None, float]:
    """(k_short, k_long, margin_bp) for the pair whose long market starts at s15 and
    short one at short_start (default s15 + 600): from the oracle when it has both,
    else from Binance."""
    s5 = s15 + 600 if short_start is None else short_start
    k15, k5 = buf.twap(s15), buf.twap(s5)
    if k15 is not None and k5 is not None:
        return k5, k15, oracle_bp
    sym = BINANCE.get(coin)
    if sym is None:
        return None, None, oracle_bp
    now = time.time()
    if cache.get("k15") is None and now >= s15 + 2:
        cache["k15"] = await _binance_twap(sym, s15)
    if cache.get("k5") is None and now >= s5 + 2:
        cache["k5"] = await _binance_twap(sym, s5)
    return cache.get("k5"), cache.get("k15"), BINANCE_MARGIN_BP

CONFIRM_S = 0.25     # second look after a first cheap snapshot
LOG_BELOW = 1.01      # log the safe pairing (by the estimated strikes) when it costs this or less;
                      # the other pairing is always cheap (both together are all four tokens, ~$2)


def _append(path: Path, row: list, header: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(header)
        w.writerow(row)


def _asks(book) -> list[tuple[float, float]]:
    """All ask levels of a book, cheapest first."""
    return sorted((float(l.price), float(l.size)) for l in book.asks if float(l.size) > 0)


def _best_ask(book) -> tuple[float | None, float]:
    if not book.asks:
        return None, 0.0
    lvl = min(book.asks, key=lambda l: float(l.price))
    return float(lvl.price), float(lvl.size)


async def _tokens(slug: str) -> dict | None:
    for _ in range(30):
        try:
            payload = await asyncio.to_thread(_get_json, GAMMA.format(slug=slug), 2)
            ev = payload[0] if isinstance(payload, list) and payload else None
            if ev and ev.get("markets"):
                m = ev["markets"][0]
                names = [str(x).lower() for x in json.loads(m["outcomes"])]
                toks = [str(x) for x in json.loads(m["clobTokenIds"])]
                return {"up": toks[names.index("up")], "down": toks[names.index("down")]}
        except Exception:  # noqa: BLE001 - not listed yet or a network blip
            pass
        await asyncio.sleep(2)
    return None


async def _oracle(pub, bufs: dict, log) -> None:
    """One subscription for every coin's oracle price; ticks go to that coin's buffer."""
    from polymarket.streams import CryptoPricesSpec

    from .polymarket_io import _events, _Retry

    symbols = {f"{c}/usd": c for c in bufs}
    retry = _Retry(log, "pairs oracle stream")
    while True:
        delay = 2.0
        try:
            handle = await pub.subscribe(CryptoPricesSpec(topic="prices.crypto.chainlink",
                                                          symbols=list(symbols)))
            try:
                async for ev in _events(handle, 30.0):
                    p = ev.payload
                    coin = symbols.get(str(p.symbol).lower())
                    if coin:
                        retry.ok()
                        bufs[coin].add(p.timestamp / 1000.0, float(p.value))
            finally:
                await handle.close()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - keep the feed alive
            delay = retry.failed(exc)
        await asyncio.sleep(delay)


def _rows(path: Path) -> list[dict]:
    try:
        with path.open(encoding="utf-8", newline="") as fh:
            return list(csv.DictReader(fh))
    except OSError:
        return []


def _num(x) -> float | None:
    try:
        v = float(x)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def resume(coin_dir: Path, pp: PairPaper, now: float, lookback_s: float = 6 * 3600) -> dict[int, dict]:
    """After a restart: put back paper buys that have no result yet, and return the
    recent markets (start -> estimated strikes) that still need settling."""
    settled = {int(r["start15"]) for r in _rows(coin_dir / "settled.csv")}
    done = {(int(r["start15"]), r["pair"]) for r in _rows(coin_dir / "results.csv")}
    todo: dict[int, dict] = {}
    for r in _rows(coin_dir / "trades.csv"):
        s15 = int(r["start15"])
        if (s15, r["pair"]) in done or s15 in settled:
            continue
        pp.restore(PairTrade(s15, r["pair"], float(r["shares"]), float(r["p5"]), float(r["p15"]),
                             float(r["cost"]), float(r["ts"])))
        todo.setdefault(s15, {"k5": _num(r.get("k5_est")), "k15": _num(r.get("k15_est"))})
    for path in sorted(coin_dir.glob("books-*.csv"))[-2:]:
        for r in _rows(path):
            s15 = int(r["start15"])
            if s15 in settled or now - s15 > lookback_s or s15 + pp.long_s > now:
                continue
            todo[s15] = {"k5": _num(r.get("k5_est")), "k15": _num(r.get("k15_est"))}
    return todo


async def _settle(coin: str, pp: PairPaper, s15: int, est: dict, out: Path, log) -> None:
    lo, hi = pp.short_s, pp.long_s
    s5 = s15 + hi - lo
    await asyncio.sleep(max(0.0, s15 + hi + 150 - time.time()))
    for _ in range(20):
        try:
            p15 = await asyncio.to_thread(_get_json, GAMMA.format(slug=f"{coin}-updown-{LABEL[hi]}-{s15}"), 2)
            p5 = await asyncio.to_thread(_get_json, GAMMA.format(slug=f"{coin}-updown-{LABEL[lo]}-{s5}"), 2)
            w15 = parse_market(p15, s15, Config(), hi)
            w5 = parse_market(p5, s5, Config(), lo)
        except Exception:  # noqa: BLE001
            w15 = w5 = None
        if w15 and w5:
            _append(out / "settled.csv",
                    [s15, w5["strike"], w15["strike"], w5["winner"], w15["winner"],
                     w5["final"], w15["final"], est.get("k5"), est.get("k15")],
                    ["start15", "strike5", "strike15", "winner5", "winner15", "final5", "final15",
                     "k5_est", "k15_est"])
            for t in pp.settle(s15, w5["winner"], w15["winner"]):
                official = choose_pair(float(w5["strike"]), float(w15["strike"]), 0.0)
                _append(out / "results.csv",
                        [s15, t.pair, official, t.shares, round(t.cost, 4), t.payoff, round(t.pnl, 4)],
                        ["start15", "pair", "official_pair", "shares", "cost", "payoff", "pnl"])
                done = [x for x in pp.trades if x.pnl is not None]
                log(f"SETTLE {out.name} {s15}: pair {t.pair} paid {t.payoff:.0f}, pnl {t.pnl:+.2f}; "
                    f"{out.name} total {sum(x.pnl for x in done):+.2f} on {len(done)} trades")
            return
        await asyncio.sleep(30)


async def _coin_loop(pub, coin: str, pp: PairPaper, buf: TickBuffer, out: Path, log) -> None:
    lo, hi = pp.short_s, pp.long_s
    name = out.name
    done: set[int] = set()
    while True:
        now = time.time()
        s15 = int(now // hi * hi)
        s5 = s15 + hi - lo
        if now < s5 or s15 in done:
            await asyncio.sleep(1.0)
            continue
        done.add(s15)
        m5 = await _tokens(f"{coin}-updown-{LABEL[lo]}-{s5}")
        m15 = await _tokens(f"{coin}-updown-{LABEL[hi]}-{s15}")
        if not m5 or not m15:
            log(f"pairs {name} {s15}: markets not found")
            continue
        est: dict = {}
        asyncio.create_task(_settle(coin, pp, s15, est, out, log))
        ids = {m5["up"]: ("5m", "up"), m5["down"]: ("5m", "down"),
               m15["up"]: ("15m", "up"), m15["down"]: ("15m", "down")}
        path = out / f"books-{datetime.fromtimestamp(s15, timezone.utc):%Y%m%d}.csv"
        seen = logged = 0
        k5 = k15 = None
        cache: dict = {}
        margin_bp = pp.strike_margin_bp
        confirm = False
        while time.time() < s15 + hi - 2:
            t = time.time()
            try:
                books = await pub.get_order_books(token_ids=list(ids))
            except Exception as exc:  # noqa: BLE001
                log(f"pairs {name} books: {exc!r}")
                await asyncio.sleep(1.0)
                continue
            ladders = {ids[str(b.asset_id)]: _asks(b) for b in books if str(b.asset_id) in ids}
            asks = {k: (v[0] if v else (None, 0.0)) for k, v in ladders.items()}
            if len(asks) < 4:
                await asyncio.sleep(1.0)
                continue
            k5, k15, margin_bp = await _strikes(coin, s15, buf, cache, pp.strike_margin_bp, s5)
            est.update(k5=k5, k15=k15)
            seen += 1
            ca, sa, _, _ = pair_quote(asks, "a")
            cb, sb, _, _ = pair_quote(asks, "b")
            safe = choose_pair(k5, k15, (k15 or 0.0) * margin_bp / 1e4)
            if safe and (ca if safe == "a" else cb) <= LOG_BELOW:
                logged += 1
                _append(path, [round(t, 2), s15, round(t - s5, 1), round(ca, 4), sa,
                               round(cb, 4), sb, k5, k15],
                        ["ts", "start15", "sec5", "cost_a", "size_a", "cost_b", "size_b",
                         "k5_est", "k15_est"])
            trade = pp.on_snapshot(t, s15, ladders, k5, k15, margin_bp)
            # A first cheap sighting is confirmed on a second look 0.25 s later (about
            # how long a real order takes to reach the exchange), not a full second.
            confirm = trade is None and pp.waiting(s15) and not confirm
            if trade:
                _append(out / "trades.csv",
                        [round(t, 2), s15, trade.pair, trade.shares, trade.p5, trade.p15,
                         round(trade.cost, 4), k5, k15],
                        ["ts", "start15", "pair", "shares", "p5", "p15", "cost", "k5_est", "k15_est"])
                log(f"PAPER BUY {name} {s15}: pair {trade.pair} {trade.shares:.2f} at "
                    f"{trade.p5:.3f} + {trade.p15:.3f} avg (cost {trade.cost:.4f}/pair, "
                    f"${trade.shares * trade.cost:.2f})")
            await asyncio.sleep(CONFIRM_S if confirm else max(0.0, 1.0 - (time.time() - t)))
        log(f"{datetime.fromtimestamp(s15, timezone.utc):%m-%d %H:%M} {name}: {seen} snapshots, "
            f"{logged} <= {LOG_BELOW}; strikes est {LABEL[lo]} {k5} {LABEL[hi]} {k15} "
            f"(margin {margin_bp:g} bp)")


async def run_pairs(out: Path, papers: dict[str, PairPaper], log=print,
                    nests: list[str] | None = None) -> None:
    """`papers` holds one PairPaper per coin with the limits; each nest gets its own
    copy of it, and the nests of one coin share what their paper buys took."""
    from polymarket import AsyncPublicClient

    nests = list(NESTS) if nests is None else nests
    bufs = {c: TickBuffer(keep_s=3700.0) for c in papers}
    runs = []                                   # (coin, paper, folder)
    for c, base in papers.items():
        for n in nests:
            lo, hi = NESTS[n]
            pp = base if (lo, hi) == (base.short_s, base.long_s) else base.clone(lo, hi)
            runs.append((c, pp, nest_dir(out, c, lo, hi)))
    async with AsyncPublicClient() as pub:
        tasks = [asyncio.create_task(_oracle(pub, bufs, log))]
        for c, pp, d in runs:
            todo = resume(d, pp, time.time())
            if todo:
                log(f"pairs {d.name}: resuming {len(todo)} unsettled market(s), "
                    f"{sum(1 for t in pp.trades if t.payoff is None)} open paper trade(s)")
            for s15, est in todo.items():
                tasks.append(asyncio.create_task(_settle(c, pp, s15, est, d, log)))
        tasks += [asyncio.create_task(_coin_loop(pub, c, pp, bufs[c], d, log)) for c, pp, d in runs]
        any_pp = next(iter(papers.values()))
        log(f"pairs: paper only, coins {', '.join(papers)}, nests {', '.join(nests)}; "
            f"buy the book while a pair costs <= "
            f"{any_pp.max_cost} incl. fees, up to ${any_pp.usd:g} a buy, {any_pp.max_trades} buys "
            f"and ${any_pp.market_usd:g} a market; skip strikes within {any_pp.strike_margin_bp:g} bp")
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
