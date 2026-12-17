"""Passive bids on complementary outcome tokens."""

from dataclasses import dataclass

from .book import BookStore

EPS = 1e-9


@dataclass
class Order:
    id: str
    mkt: str
    side: str  # "YES" = bid on YES, "NO" = bid on NO
    token: str
    twin: str
    price: float  # in the order's own token
    size: float
    ahead: float
    posted: float
    filled: float = 0.0
    crossed: float = 0.0
    dead: float | None = None  # cancel time: still fillable during cancellation delay

    @property
    def left(self) -> float:
        return self.size - self.filled


@dataclass
class Pos:
    yes_sh: float = 0.0
    yes_cost: float = 0.0
    no_sh: float = 0.0
    no_cost: float = 0.0
    realized: float = 0.0


class Matcher:
    def __init__(self, post_delay: float, cancel_delay: float) -> None:
        self.post_delay = post_delay
        self.cancel_delay = cancel_delay
        self.books = BookStore()
        self.books.on_trade = self.on_trade
        self.by_token: dict[str, str] = {}
        self.orders: dict[tuple[str, str], Order] = {}
        self.zombies: list[Order] = []
        self.pos: dict[str, Pos] = {}

    def cancel(self, key, now: float) -> None:
        o = self.orders.pop(key, None)
        if o is None:
            return
        o.dead = now
        self.zombies.append(o)

    def queue_and_cross(self, market: str, yb, nb, now: float) -> None:
        for side, book in (("YES", yb), ("NO", nb)):
            o = self.orders.get((market, side))
            if o is None:
                continue
            o.ahead = min(o.ahead, book.bids.get(o.price, 0.0))
            crossed = sum(s for px, s in book.asks.items() if px <= o.price + EPS)
            if crossed > o.crossed + EPS and now - o.posted >= self.post_delay:
                qty = min(crossed - o.crossed, o.left)
                o.crossed = crossed
                self._fill(o, qty, now, "crossed")
            else:
                o.crossed = min(o.crossed, crossed)

    def on_trade(self, asset: str, price: float, size: float, side: str, now: float) -> None:
        mid_ = self.by_token.get(asset)
        if mid_ is None:
            return
        cands = [o for o in self.orders.values() if o.mkt == mid_]
        cands += [o for o in self.zombies if o.mkt == mid_ and now - o.dead <= self.cancel_delay]
        rem = {}
        for o in sorted(cands, key=lambda o: -o.price):
            if now - o.posted < self.post_delay or o.left <= EPS:
                continue
            if asset == o.token and side == "SELL":
                p = price
            elif asset == o.twin and side == "BUY":
                p = 1 - price
            else:
                continue
            if p < o.price - EPS:
                self._fill(o, o.left, now, "traded through")
            elif abs(p - o.price) < EPS:
                r = rem.get(o.side, size)
                take = min(r, o.ahead)
                o.ahead -= take
                got = min(r - take, o.left)
                rem[o.side] = r - take - max(got, 0.0)
                if got > EPS:
                    self._fill(o, got, now, "queue reached")

    def _fill(self, o: Order, qty: float, now: float, cause: str) -> None:
        if qty <= EPS:
            return
        o.filled += qty
        p = self.pos.get(o.mkt)
        if p is None:
            p = self.pos[o.mkt] = Pos()
        if o.side == "YES":
            p.yes_sh += qty
            p.yes_cost += qty * o.price
        else:
            p.no_sh += qty
            p.no_cost += qty * o.price
        k = min(p.yes_sh, p.no_sh)
        if k > EPS:
            cy, cn = p.yes_cost / p.yes_sh * k, p.no_cost / p.no_sh * k
            gain = k - cy - cn
            p.yes_sh -= k
            p.no_sh -= k
            p.yes_cost -= cy
            p.no_cost -= cn
            p.realized += gain
        if o.left <= EPS and o.dead is None:
            self.orders.pop((o.mkt, o.side), None)
