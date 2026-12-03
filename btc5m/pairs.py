"""Nested-market pair strategy (paper only).

Each 15-minute Bitcoin market ends at the same moment as the last 5-minute market
inside it, and both settle on the same final price (checked on 2,678 pairs). With
k5 / k15 their starting prices:

  k5 <= k15:  A = 5m Up + 15m Down  pays $1, or $2 if k5 <= final < k15
  k5 >  k15:  B = 5m Down + 15m Up  pays $1, or $2 if k15 <= final < k5

so the right pair can never pay $0. Buying it for less than $1 after taker fees
is a locked-in profit, provided both legs are actually bought.

Starting prices are not published during the market, so they are computed here
from the oracle ticks the same way the market does (a 60-second average); pairs
whose starting prices are too close to call are skipped. A paper buy needs the
pair to be cheap on two consecutive order-book snapshots, at sizes and prices
still available on the second one, so quotes that vanish are not counted.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

FEE_RATE = 0.07


def fee(p: float, rate: float = FEE_RATE) -> float:
    return rate * p * (1.0 - p)


def twap(ticks, boundary: float, span: float = 60.0) -> float | None:
    """Average oracle price over the `span` seconds up to `boundary`, or None if
    too little of that stretch was seen. `ticks` holds (oracle time, price)."""
    vals = [p for t, p in ticks if boundary - span < t <= boundary]
    if len(vals) < span / 4:
        return None
    first = min(t for t, _ in ticks if boundary - span < t <= boundary)
    if first > boundary - span + 5.0:
        return None
    return sum(vals) / len(vals)


def choose_pair(k5: float | None, k15: float | None, margin: float) -> str | None:
    """'a', 'b', or None when either strike is unknown or they are within `margin`
    of each other (the computed strike can differ from the official one by ~$1-2)."""
    if k5 is None or k15 is None or abs(k5 - k15) < margin:
        return None
    return "a" if k5 < k15 else "b"


def legs(pair: str) -> tuple[str, str]:
    """(5m token side, 15m token side) for a pairing."""
    return ("up", "down") if pair == "a" else ("down", "up")


def pair_quote(asks: dict, pair: str, rate: float = FEE_RATE) -> tuple[float, float, float, float]:
    """(cost per pair incl. fees, shares available, price 5m leg, price 15m leg).
    `asks` maps ("5m"|"15m", "up"|"down") -> (best ask, size) or (None, 0)."""
    s5, s15 = legs(pair)
    (p5, z5), (p15, z15) = asks[("5m", s5)], asks[("15m", s15)]
    if p5 is None or p15 is None:
        return 9.0, 0.0, 0.0, 0.0
    return p5 + p15 + fee(p5, rate) + fee(p15, rate), min(z5, z15), p5, p15


@dataclass
class PairTrade:
    start15: int
    pair: str
    shares: float
    p5: float
    p15: float
    cost: float          # per pair, fees included
    ts: float
    payoff: float | None = None

    @property
    def pnl(self) -> float | None:
        return None if self.payoff is None else self.shares * (self.payoff - self.cost)


def ladder(levels) -> list[tuple[float, float]]:
    """Ask levels as an ascending [(price, size)] list. Accepts a ladder or a single
    (price, size) best level, where price None means no asks."""
    if isinstance(levels, tuple):
        return [] if levels[0] is None else [(float(levels[0]), float(levels[1]))]
    return sorted((float(p), float(z)) for p, z in levels if z > 0)


def pair_depth(asks: dict, pair: str, max_cost: float, budget: float,
               rate: float = FEE_RATE) -> tuple[float, float, float, float]:
    """Walk both legs' asks together, buying pairs while each additional pair costs
    <= max_cost with fees and the money spent stays within `budget`.
    Returns (pairs bought, total cost, average 5m price, average 15m price)."""
    s5, s15 = legs(pair)
    l5, l15 = ladder(asks[("5m", s5)]), ladder(asks[("15m", s15)])
    i = j = 0
    r5 = l5[0][1] if l5 else 0.0
    r15 = l15[0][1] if l15 else 0.0
    shares = total = sum5 = sum15 = 0.0
    while i < len(l5) and j < len(l15):
        p5, p15 = l5[i][0], l15[j][0]
        unit = p5 + p15 + fee(p5, rate) + fee(p15, rate)
        if unit > max_cost + 1e-12:
            break
        q = min(r5, r15, (budget - total) / unit)
        q = int(q * 100) / 100.0                     # whole cents of a share
        if q <= 0:
            break
        shares += q
        total += q * unit
        sum5 += q * p5
        sum15 += q * p15
        r5 -= q
        r15 -= q
        if r5 <= 1e-9:
            i += 1
            r5 = l5[i][1] if i < len(l5) else 0.0
        if r15 <= 1e-9:
            j += 1
            r15 = l15[j][1] if j < len(l15) else 0.0
        if budget - total < 0.01:
            break
    if shares <= 0:
        return 0.0, 0.0, 0.0, 0.0
    return round(shares, 2), total, sum5 / shares, sum15 / shares


@dataclass
class PairPaper:
    """Decides paper buys from successive order-book snapshots of one nested pair.

    A pair is a short market and a longer one that end at the same moment (5m in
    15m, 15m in 1h, 5m in 1h); in the code and files the short leg is called "5m"
    and the long one "15m" whatever their lengths, and markets are named by the
    long market's start (`start15`)."""
    max_cost: float = 1.00       # buy at or below this per pair, fees included; the safe
                                 # pair always pays >= $1, so up to $1.00 it cannot lose
    min_shares: float = 5.0
    usd: float = 50.0            # most spent on one buy
    market_usd: float = 100.0    # most spent on one 15-minute market
    max_trades: int = 3          # buys per 15-minute market
    strike_margin_bp: float = 0.5   # skip when the starting prices are closer than this many
                                    # basis points of the price (0.5 bp ~ $3 on Bitcoin)
    short_s: int = 300
    long_s: int = 900
    # Shares our own paper buys took, {(market length, market start, side, price): shares}.
    # Pairs that share a market (at the top of the hour the last 15m market is in two
    # pairs) are given the same dict, so the same quotes are never bought twice.
    used: dict = field(default_factory=dict)
    trades: list[PairTrade] = field(default_factory=list)
    _pending: dict = field(default_factory=dict)   # start15 -> pair seen cheap last time
    _count: dict = field(default_factory=dict)
    _spent: dict = field(default_factory=dict)

    def clone(self, short_s: int, long_s: int, used: dict | None = None) -> "PairPaper":
        """Same limits for another pair of market lengths, with no trades."""
        return PairPaper(max_cost=self.max_cost, min_shares=self.min_shares, usd=self.usd,
                         market_usd=self.market_usd, max_trades=self.max_trades,
                         strike_margin_bp=self.strike_margin_bp, short_s=short_s,
                         long_s=long_s, used=self.used if used is None else used)

    def _market(self, start15: int, role: str, side: str, price: float) -> tuple:
        if role == "5m":
            return (self.short_s, start15 + self.long_s - self.short_s, side, round(price, 4))
        return (self.long_s, start15, side, round(price, 4))

    def _remaining(self, start15: int, asks: dict) -> dict:
        """The books minus what our own earlier paper buys took."""
        out = {}
        for key, levels in asks.items():
            lv = []
            for price, size in ladder(levels):
                size -= self.used.get(self._market(start15, key[0], key[1], price), 0.0)
                if size > 1e-9:
                    lv.append((price, size))
            out[key] = lv
        return out

    def on_snapshot(self, ts: float, start15: int, asks: dict, k5: float | None,
                    k15: float | None, margin_bp: float | None = None) -> PairTrade | None:
        """`margin_bp` overrides strike_margin_bp, e.g. when the starting prices come
        from a less exact source than the oracle."""
        bp = self.strike_margin_bp if margin_bp is None else margin_bp
        margin = (k15 or 0.0) * bp / 1e4
        pair = choose_pair(k5, k15, margin)
        left = min(self.usd, self.market_usd - self._spent.get(start15, 0.0))
        if pair is None or self._count.get(start15, 0) >= self.max_trades or left < 1.0:
            self._pending.pop(start15, None)
            return None
        books = self._remaining(start15, asks)
        best = {k: (v[0] if v else (None, 0.0)) for k, v in books.items()}
        cost = pair_quote(best, pair)[0]
        if cost > self.max_cost:
            self._pending.pop(start15, None)
            return None
        if self._pending.get(start15) != pair:
            self._pending[start15] = pair
            return None                      # look again: the quotes must still be there
        shares, total, p5, p15 = pair_depth(books, pair, self.max_cost, left)
        self._pending.pop(start15, None)
        if shares < self.min_shares:
            return None
        s5, s15 = legs(pair)
        for tf, side in (("5m", s5), ("15m", s15)):    # mark the levels we took
            need = shares
            for price, size in books[(tf, side)]:
                if need <= 1e-9:
                    break
                take = min(size, need)
                key = self._market(start15, tf, side, price)
                self.used[key] = self.used.get(key, 0.0) + take
                need -= take
        self._count[start15] = self._count.get(start15, 0) + 1
        self._spent[start15] = self._spent.get(start15, 0.0) + total
        trade = PairTrade(start15, pair, shares, p5, p15, total / shares, ts)
        self.trades.append(trade)
        return trade

    def waiting(self, start15: int) -> bool:
        """True after a first cheap snapshot: look again quickly to confirm it."""
        return start15 in self._pending

    def restore(self, trade: PairTrade) -> None:
        """Put back a paper buy from a previous run that has not been settled yet."""
        self.trades.append(trade)
        self._count[trade.start15] = self._count.get(trade.start15, 0) + 1
        self._spent[trade.start15] = self._spent.get(trade.start15, 0.0) + trade.shares * trade.cost

    def settle(self, start15: int, winner5: str, winner15: str) -> list[PairTrade]:
        """Official winners ('UP'/'DOWN') for both markets; returns the settled trades."""
        out = []
        for t in self.trades:
            if t.start15 != start15 or t.payoff is not None:
                continue
            s5, s15 = legs(t.pair)
            t.payoff = float((winner5 == s5.upper()) + (winner15 == s15.upper()))
            out.append(t)
        end = start15 + self.long_s                       # every market ending now is over
        for key in [k for k in self.used if k[0] + k[1] <= end]:
            del self.used[key]
        return out


class TickBuffer:
    """Recent oracle ticks, enough for the starting prices of the current pair."""

    def __init__(self, keep_s: float = 1500.0) -> None:
        self.keep = keep_s
        self.ticks: deque[tuple[float, float]] = deque()

    def add(self, pts: float, price: float) -> None:
        self.ticks.append((pts, price))
        while self.ticks and self.ticks[0][0] < pts - self.keep:
            self.ticks.popleft()

    def twap(self, boundary: float, span: float = 60.0) -> float | None:
        if not self.ticks or self.ticks[-1][0] < boundary:
            return None
        return twap(self.ticks, boundary, span)
