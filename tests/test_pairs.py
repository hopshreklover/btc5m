"""Nested-market pair strategy: pure logic, no network."""

import pytest

from btc5m.pairs import PairPaper, TickBuffer, choose_pair, fee, pair_quote, twap


def asks(u5=None, d5=None, u15=None, d15=None, size=100.0):
    def lv(p):
        return (p, size) if p is not None else (None, 0.0)
    return {("5m", "up"): lv(u5), ("5m", "down"): lv(d5),
            ("15m", "up"): lv(u15), ("15m", "down"): lv(d15)}


def test_twap_needs_coverage_and_averages_the_last_minute():
    ticks = [(t, 100.0 + t) for t in range(0, 121)]
    assert twap(ticks, 120) == pytest.approx(100.0 + sum(range(61, 121)) / 60)
    assert twap([(t, 1.0) for t in range(100, 121)], 120) is None      # only 20 s seen
    buf = TickBuffer(keep_s=200)
    for t in range(0, 500):
        buf.add(t, 5.0)
    assert buf.ticks[0][0] >= 299 and buf.twap(400) == 5.0
    assert buf.twap(600) is None                                       # not reached yet


def test_choose_pair_is_the_one_that_cannot_pay_zero():
    assert choose_pair(64000.0, 64010.0, 3.0) == "a"      # 5m strike below: 5m Up + 15m Down
    assert choose_pair(64010.0, 64000.0, 3.0) == "b"
    assert choose_pair(64000.0, 64001.0, 3.0) is None     # too close to call
    assert choose_pair(None, 64000.0, 3.0) is None


def test_pair_quote_adds_both_fees():
    cost, size, p5, p15 = pair_quote(asks(u5=0.40, d15=0.55, size=30.0), "a")
    assert cost == pytest.approx(0.95 + fee(0.40) + fee(0.55))
    assert (size, p5, p15) == (30.0, 0.40, 0.55)
    assert pair_quote(asks(u5=0.40), "a")[0] == 9.0                     # one leg missing


def test_paper_buy_needs_two_cheap_snapshots_and_pays_by_official_winners():
    pp = PairPaper(max_cost=0.99, usd=20.0, max_trades=1)
    cheap = asks(u5=0.40, d15=0.50, d5=0.62, u15=0.52)
    assert pp.on_snapshot(1.0, 900, cheap, 64000.0, 64010.0) is None    # first sighting
    t = pp.on_snapshot(2.0, 900, cheap, 64000.0, 64010.0)
    assert t is not None and t.pair == "a" and t.cost < 0.99
    assert t.shares == pytest.approx(20.0 / t.cost, abs=0.011)
    assert pp.on_snapshot(3.0, 900, cheap, 64000.0, 64010.0) is None    # one trade per market
    # final between the strikes: both legs pay
    (s,) = pp.settle(900, "UP", "DOWN")
    assert s.payoff == 2.0 and s.pnl == pytest.approx(s.shares * (2.0 - s.cost))
    pp2 = PairPaper()
    pp2.on_snapshot(1.0, 1800, cheap, 64000.0, 64010.0)
    t2 = pp2.on_snapshot(2.0, 1800, cheap, 64000.0, 64010.0)
    (s2,) = pp2.settle(1800, "DOWN", "DOWN")                            # only the 15m leg
    assert s2.payoff == 1.0 and t2.pnl > 0


def test_vanishing_or_expensive_quotes_are_not_bought():
    pp = PairPaper(max_cost=0.99)
    cheap = asks(u5=0.40, d15=0.50)
    dear = asks(u5=0.48, d15=0.55)
    pp.on_snapshot(1.0, 900, cheap, 64000.0, 64010.0)
    assert pp.on_snapshot(2.0, 900, dear, 64000.0, 64010.0) is None     # gone on the next look
    assert pp.on_snapshot(3.0, 900, cheap, 64000.0, 64010.0) is None    # starts over
    thin = asks(u5=0.40, d15=0.50, size=2.0)
    pp3 = PairPaper()
    pp3.on_snapshot(1.0, 900, thin, 64000.0, 64010.0)
    assert pp3.on_snapshot(2.0, 900, thin, 64000.0, 64010.0) is None    # under 5 shares
    pp4 = PairPaper()
    pp4.on_snapshot(1.0, 900, cheap, 64000.0, 64001.0)
    assert pp4.on_snapshot(2.0, 900, cheap, 64000.0, 64001.0) is None   # strikes too close


def test_resume_restores_open_trades_and_unsettled_markets(tmp_path):
    from btc5m.pairs_live import resume

    (tmp_path / "trades.csv").write_text(
        "ts,start15,pair,shares,p5,p15,cost,k5_est,k15_est\n"
        "1000.0,900,a,20.0,0.4,0.5,0.9325,100.0,101.0\n"
        "2000.0,1800,b,10.0,0.45,0.5,0.9849,101.0,100.0\n", encoding="utf-8")
    (tmp_path / "results.csv").write_text(
        "start15,pair,official_pair,shares,cost,payoff,pnl\n900,a,a,20.0,0.9325,1.0,1.35\n",
        encoding="utf-8")
    (tmp_path / "settled.csv").write_text(
        "start15,strike5,strike15,winner5,winner15,final5,final15,k5_est,k15_est\n"
        "900,100,101,UP,UP,1,1,100,101\n", encoding="utf-8")
    (tmp_path / "books-20270101.csv").write_text(
        "ts,start15,sec5,cost_a,size_a,cost_b,size_b,k5_est,k15_est\n"
        "2700.5,2700,10,0.98,9,1.3,9,99.0,98.0\n"
        "9999.0,9900,10,0.98,9,1.3,9,99.0,98.0\n", encoding="utf-8")
    pp = PairPaper(max_trades=1)
    todo = resume(tmp_path, pp, now=4000.0)
    assert sorted(todo) == [1800, 2700]              # 900 settled; 9900 not finished yet
    assert [t.start15 for t in pp.trades] == [1800] and todo[2700] == {"k5": 99.0, "k15": 98.0}
    assert pp.on_snapshot(1.0, 1800, asks(u5=0.4, d15=0.5), 64000.0, 64010.0) is None  # already traded
    (s,) = pp.settle(1800, "DOWN", "UP")
    assert s.payoff == 2.0


def test_default_cap_is_one_dollar_and_waiting_flags_a_first_sighting():
    pp = PairPaper()
    at_one = asks(u5=0.48, d15=0.48)                  # 0.96 + fees ~= 0.9988
    assert pair_quote(at_one, "a")[0] <= 1.00
    assert pp.on_snapshot(1.0, 900, at_one, 64000.0, 64010.0) is None
    assert pp.waiting(900)
    t = pp.on_snapshot(1.25, 900, at_one, 64000.0, 64010.0)
    assert t is not None and not pp.waiting(900)
    (s,) = pp.settle(900, "DOWN", "DOWN")             # worst case: only $1 back
    assert s.pnl >= 0


def test_depth_walks_both_books_while_each_pair_still_costs_at_most_a_dollar():
    from btc5m.pairs import pair_depth

    books = {("5m", "up"): [(0.40, 10.0), (0.45, 10.0), (0.60, 50.0)],
             ("15m", "down"): [(0.50, 15.0), (0.52, 30.0)]}
    shares, total, p5, p15 = pair_depth(books, "a", 1.00, 1000.0)
    # 10 at .40+.50 (0.934 with fees), 5 at .45+.50 (0.985); .45+.52 is 1.005: stop
    assert shares == pytest.approx(15.0)
    assert total / shares <= 1.00 and 0.40 < p5 < 0.45 and p15 == pytest.approx(0.50)
    capped, total2, _, _ = pair_depth(books, "a", 1.00, 5.0)          # budget-limited
    assert total2 <= 5.0 + 1e-9
    assert capped == pytest.approx(int(5.0 / (0.9 + fee(0.4) + fee(0.5)) * 100) / 100)


def test_repeat_buys_do_not_take_the_same_quotes_twice_and_respect_the_budget():
    pp = PairPaper(usd=50.0, market_usd=60.0, max_trades=3)
    deep = {("5m", "up"): [(0.40, 80.0)], ("5m", "down"): [(0.62, 80.0)],
            ("15m", "up"): [(0.52, 80.0)], ("15m", "down"): [(0.50, 80.0)]}
    pp.on_snapshot(1.0, 900, deep, 64000.0, 64010.0)
    t1 = pp.on_snapshot(1.25, 900, deep, 64000.0, 64010.0)
    assert t1 is not None and t1.shares * t1.cost == pytest.approx(50.0, abs=0.01)
    pp.on_snapshot(2.0, 900, deep, 64000.0, 64010.0)
    t2 = pp.on_snapshot(2.25, 900, deep, 64000.0, 64010.0)          # same quotes still shown
    assert t2 is not None
    assert t1.shares + t2.shares <= 80.0 + 1e-9                     # only 80 were ever offered
    assert sum(x.shares * x.cost for x in pp.trades) <= 60.0 + 0.01
    pp.on_snapshot(3.0, 900, deep, 64000.0, 64010.0)
    assert pp.on_snapshot(3.25, 900, deep, 64000.0, 64010.0) is None  # market budget used up
    thin = PairPaper(usd=50.0, market_usd=100.0)
    few = {k: [(v[0][0], 10.0)] for k, v in deep.items()}
    thin.on_snapshot(1.0, 900, few, 64000.0, 64010.0)
    assert thin.on_snapshot(1.25, 900, few, 64000.0, 64010.0).shares == pytest.approx(10.0)
    thin.on_snapshot(2.0, 900, few, 64000.0, 64010.0)
    assert thin.on_snapshot(2.25, 900, few, 64000.0, 64010.0) is None  # those 10 already taken


def test_margin_override_skips_close_strikes_for_a_rougher_price_source():
    pp = PairPaper()
    cheap = asks(u5=0.40, d15=0.50)
    k5, k15 = 64000.0, 64010.0                               # 1.6 bp apart
    pp.on_snapshot(1.0, 900, cheap, k5, k15, margin_bp=3.0)
    assert pp.on_snapshot(1.25, 900, cheap, k5, k15, margin_bp=3.0) is None
    pp.on_snapshot(2.0, 900, cheap, k5, k15)                 # default 0.5 bp: allowed
    assert pp.on_snapshot(2.25, 900, cheap, k5, k15) is not None


def test_binance_strikes_from_klines(monkeypatch):
    import asyncio

    from btc5m import pairs_live

    def fake_get_json(url, tries=5):
        start_ms = int(url.split("startTime=")[1])
        return [[start_ms + i * 1000, "0", "0", "0", str(100.0 + i), "0"] for i in range(62)]

    monkeypatch.setattr(pairs_live, "_get_json", fake_get_json)
    got = asyncio.run(pairs_live._binance_twap("BTCUSDT", 1_000_000, shift=0))
    # a candle opening at second t is the price known at t + 1, so the 60 s up to b
    # are candles 1 .. 60 (prices 101 .. 160), as in history.kline_rows
    assert got == pytest.approx(sum(100.0 + i for i in range(1, 61)) / 60)

    urls = []
    monkeypatch.setattr(pairs_live, "_get_json", lambda url, tries=5: urls.append(url) or fake_get_json(url))
    shifted = asyncio.run(pairs_live._binance_twap("BTCUSDT", 1_000_000, shift=-2))
    assert "startTime=%d" % ((1_000_000 - 2 - 61) * 1000) in urls[0]   # two seconds earlier
    assert shifted == pytest.approx(got)

    def partial(url, tries=5):                      # the boundary second is missing
        return fake_get_json(url)[:58]

    monkeypatch.setattr(pairs_live, "_get_json", partial)
    assert asyncio.run(pairs_live._binance_twap("BTCUSDT", 1_000_000, shift=0)) is None


def test_hourly_nests_share_the_quotes_of_a_market_they_both_use(tmp_path):
    from btc5m.pairs_live import nest_dir

    h = 3600 * 500
    base = PairPaper(usd=50.0, market_usd=100.0)                 # 5m in 15m
    hour = base.clone(900, 3600)                                 # 15m in 1h, same store
    assert hour.used is base.used and hour.trades == [] and hour.long_s == 3600
    # The last 15m market of the hour (start h+2700) is the long leg of the 5m/15m
    # pair and the short leg of the 15m/1h pair. Both want its Down side.
    only20 = [(0.50, 20.0)]
    b5 = {("5m", "up"): [(0.40, 100.0)], ("5m", "down"): [(0.62, 100.0)],
          ("15m", "up"): [(0.52, 100.0)], ("15m", "down"): only20}
    bh = {("5m", "up"): [(0.52, 100.0)], ("5m", "down"): only20,
          ("15m", "up"): [(0.40, 100.0)], ("15m", "down"): [(0.62, 100.0)]}
    base.on_snapshot(1.0, h + 2700, b5, 100.0, 110.0)
    t = base.on_snapshot(1.25, h + 2700, b5, 100.0, 110.0)
    assert t is not None and t.pair == "a" and t.shares == pytest.approx(20.0)
    hour.on_snapshot(2.0, h, bh, 110.0, 100.0)                   # 15m strike above the 1h one: "b"
    assert hour.on_snapshot(2.25, h, bh, 110.0, 100.0) is None   # those 20 are already ours
    assert any(k[:2] == (900, h + 2700) for k in base.used)
    base.settle(h + 2700, "UP", "DOWN")                          # all three markets end at h+3600
    assert base.used == {}
    assert nest_dir(tmp_path, "btc", 300, 900) == tmp_path / "btc"
    assert nest_dir(tmp_path, "eth", 900, 3600) == tmp_path / "eth-15m1h"
    assert nest_dir(tmp_path, "sol", 300, 3600) == tmp_path / "sol-5m1h"


def test_hourly_strikes_use_the_short_markets_own_start():
    import asyncio

    from btc5m import pairs_live

    buf = TickBuffer(keep_s=3700.0)
    h = 3600 * 500
    for t in range(h - 100, h + 3400):
        buf.add(float(t), 100.0 if t <= h else 120.0)
    k5, k15, bp = asyncio.run(pairs_live._strikes("btc", h, buf, {}, 0.5, short_start=h + 2700))
    assert (k5, k15, bp) == (120.0, 100.0, 0.5)                 # oracle values, oracle margin
