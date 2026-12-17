import pytest
from ladderscan.matching import Matcher, Order

Y, N = "yes-tok", "no-tok"
NOW = 1_800_000_000.0


def test_two_sided_queue_fills_then_merges():
    mm = Matcher(post_delay=0.5, cancel_delay=0.5)
    mm.by_token = {Y: "m1", N: "m1"}
    p = 0.5
    yb = mm.orders["m1", "YES"] = Order("a", "m1", "YES", Y, N, p - 0.01, 10, 300, NOW)
    nb = mm.orders["m1", "NO"] = Order("b", "m1", "NO", N, Y, 1 - (p + 0.01), 10, 200, NOW)
    mm.on_trade(
        Y, p - 0.01, 500, "SELL", NOW + mm.post_delay / 2
    )  # before our order reached the book: ignored
    assert yb.filled == 0
    mm.on_trade(Y, p - 0.01, 290, "SELL", NOW + 1)  # eats the queue ahead
    assert yb.filled == 0 and yb.ahead == pytest.approx(10)
    mm.on_trade(Y, p - 0.01, 15, "SELL", NOW + 2)  # 10 ahead, 5 to us
    assert yb.filled == pytest.approx(5)
    mm.on_trade(Y, p + 0.05, 1000, "BUY", NOW + 3)  # YES buy at p+0.05 = NO sale below our NO bid
    pos = mm.pos["m1"]
    assert pos.no_sh == pytest.approx(nb.size - 5) and pos.yes_sh == pytest.approx(0)
    assert pos.realized == pytest.approx(5 * (1 - yb.price - nb.price), abs=1e-6)  # 5 pairs merged


def test_in_flight_fill():
    mm = Matcher(post_delay=0.5, cancel_delay=0.5)
    mm.by_token = {Y: "m1", N: "m1"}
    mm.orders["m1", "YES"] = Order("a", "m1", "YES", Y, N, 0.49, 10, 0, NOW)
    mm.cancel(("m1", "YES"), NOW + 1)
    assert ("m1", "YES") not in mm.orders
    mm.on_trade(Y, 0.49, 3, "SELL", NOW + 1 + mm.cancel_delay / 2)
    assert mm.pos["m1"].yes_sh == 3
    mm.on_trade(Y, 0.49, 3, "SELL", NOW + 1 + mm.cancel_delay + 0.01)
    assert mm.pos["m1"].yes_sh == 3
