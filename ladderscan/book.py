"""Local level 2 books with best-price consistency checks and REST repair."""

from __future__ import annotations

from dataclasses import dataclass, field

from .pricing import BookView

EMPTY_BID, EMPTY_ASK = 0.0, 1.0  # what the server reports as best price for an empty side


@dataclass
class OrderBook:
    asset_id: str
    bids: dict[float, float] = field(default_factory=dict)
    asks: dict[float, float] = field(default_factory=dict)
    synced: bool = False  # has a trusted snapshot and no detected gap since
    server_ts: int = 0  # ms timestamp of the last message applied
    updated: float = 0.0  # local epoch seconds of the last change
    version: int = 0  # bumps on every change (pricing caches on it)
    suspect_since: float | None = None  # server's best price disagreed with ours; not priced meanwhile
    _bb: float = EMPTY_BID  # cached best bid / ask: rescanning the book on every update cost ~11% CPU
    _ba: float = EMPTY_ASK

    @property
    def priceable(self) -> bool:
        return self.synced and self.suspect_since is None

    _view: BookView | None = None

    def replace(self, bids, asks, server_ts: int, now: float) -> None:
        self.bids = {float(l["price"]): float(l["size"]) for l in bids if float(l["size"]) > 0}
        self.asks = {float(l["price"]): float(l["size"]) for l in asks if float(l["size"]) > 0}
        self._bb = max(self.bids) if self.bids else EMPTY_BID
        self._ba = min(self.asks) if self.asks else EMPTY_ASK
        self.synced, self.server_ts, self.suspect_since = True, server_ts, None
        self._touch(now)

    def set_level(self, side: str, price: float, size: float, server_ts: int, now: float) -> None:
        if side == "BUY":
            if size > 0:
                self.bids[price] = size
                if price > self._bb:  # EMPTY_BID is 0, below any real price
                    self._bb = price
            else:
                self.bids.pop(price, None)
                if price == self._bb:
                    self._bb = max(self.bids) if self.bids else EMPTY_BID
        else:
            if size > 0:
                self.asks[price] = size
                if price < self._ba:
                    self._ba = price
            else:
                self.asks.pop(price, None)
                if price == self._ba:
                    self._ba = min(self.asks) if self.asks else EMPTY_ASK
        self.server_ts = max(self.server_ts, server_ts)
        self._touch(now)

    def best_bid(self) -> float:
        return self._bb

    def best_ask(self) -> float:
        return self._ba

    def view(self) -> BookView:
        if self._view is None:
            self._view = BookView(
                sorted(self.asks.items()), sorted(self.bids.items(), reverse=True), self.updated
            )
        return self._view

    def _touch(self, now: float) -> None:
        self.updated = now
        self.version += 1
        self._view = None


class BookStore:
    """All books we care about. Single-threaded: only touched from the asyncio loop."""

    def __init__(self) -> None:
        self.books: dict[str, OrderBook] = {}
        self.twin: dict[str, str] = {}  # YES token <-> NO token of the same market
        self.need_resync: set[str] = set()  # untrusted: excluded from pricing until repaired
        self.need_verify: set[str] = set()  # trusted but worth re-checking (after a trade)
        self.verify_diffs = 0  # verifications that found our top of book wrong
        self.rest_older = (
            0  # REST snapshots older than our last WS message (applied only to broken books)
        )
        self.gap_assets: dict[str, int] = {}
        self.gap_sample: dict[
            str, tuple
        ] = {}  # asset -> (local bid, local ask, reported bid, reported ask, change)
        self.relevant_changes = 0
        self.on_trade = None  # optional callback(asset, price, size, side, now): paper market maker
        self.gaps = 0  # mismatches that persisted past the grace window -> REST resync
        self.transient = 0  # mismatches fixed by the very next messages (publish race)
        self.resyncs = 0  # REST snapshots applied
        self.messages = 0

    def track(self, assets) -> None:
        for a in assets:
            self.books.setdefault(a, OrderBook(a))

    def untrack(self, assets) -> None:
        for a in assets:
            self.books.pop(a, None)
            self.need_resync.discard(a)
            self.need_verify.discard(a)

    def mark_unsynced(self, assets) -> None:
        for a in assets:
            if (b := self.books.get(a)) is not None:
                b.synced = False
                self.need_resync.add(a)

    def handle(self, msg: dict, now: float) -> set[str]:
        """Apply one WS message. Returns the assets whose book changed."""
        self.messages += 1
        et = msg.get("event_type")
        if et == "book":
            b = self.books.get(msg.get("asset_id"))
            if b is None:
                return set()
            b.replace(msg.get("bids", []), msg.get("asks", []), int(msg.get("timestamp") or 0), now)
            self.need_resync.discard(b.asset_id)
            return {b.asset_id}
        if et == "last_trade_price":
            if self.on_trade is not None:
                try:
                    self.on_trade(
                        msg.get("asset_id"),
                        float(msg["price"]),
                        float(msg["size"]),
                        msg.get("side"),
                        now,
                    )
                except (KeyError, ValueError, TypeError):
                    pass
            for a in (msg.get("asset_id"), self.twin.get(msg.get("asset_id"))):
                if a in self.books:
                    self.need_verify.add(a)
            return set()
        if et == "price_change":
            ts = int(msg.get("timestamp") or 0)
            changed = set()
            for pc in msg.get("price_changes", []):
                b = self.books.get(pc.get("asset_id"))
                if b is None or not b.synced:
                    continue  # untracked, or waiting for a snapshot / resync
                price, side = float(pc["price"]), pc["side"]
                old_bid = b.best_bid()
                b.set_level(side, price, float(pc["size"]), ts, now)
                # Notify for ask updates and changes to the best bid.
                if side == "SELL" or b.best_bid() != old_bid:
                    changed.add(b.asset_id)
                    self.relevant_changes += 1
                if "best_bid" in pc and "best_ask" in pc:
                    ok = (
                        abs(b.best_bid() - float(pc["best_bid"])) <= 1e-9
                        and abs(b.best_ask() - float(pc["best_ask"])) <= 1e-9
                    )
                    if ok and b.suspect_since is not None:
                        b.suspect_since = None  # the next message agreed again: publish race
                        self.transient += 1
                        changed.add(b.asset_id)
                    elif not ok:
                        if b.suspect_since is None:
                            b.suspect_since = now
                        self.gap_sample[b.asset_id] = (
                            b.best_bid(),
                            b.best_ask(),
                            pc["best_bid"],
                            pc["best_ask"],
                            f"{side} {pc['price']}x{pc['size']}",
                        )
            return changed
        return set()

    def promote_suspects(self, now: float, grace_s: float) -> None:
        """Mismatches still unexplained after grace_s are real gaps: resync from REST."""
        for b in self.books.values():
            if b.suspect_since is not None and b.synced and now - b.suspect_since >= grace_s:
                b.synced = False
                self.gaps += 1
                self.gap_assets[b.asset_id] = self.gap_assets.get(b.asset_id, 0) + 1
                self.need_resync.add(b.asset_id)

    def apply_rest(self, rb: dict, now: float) -> bool:
        """Apply a REST /book(s) snapshot unless our state is already newer."""
        b = self.books.get(rb.get("asset_id"))
        if b is None:
            return False
        ts = int(rb.get("timestamp") or 0)
        self.need_verify.discard(b.asset_id)
        if ts < b.server_ts:
            self.rest_older += 1
        if b.synced and ts < b.server_ts:
            return False
        if b.synced:
            old_top = (b.best_bid(), b.best_ask(), b.asks.get(b.best_ask()))
            new_asks = {
                float(l["price"]): float(l["size"]) for l in rb.get("asks", []) if float(l["size"]) > 0
            }
            new_bids = [float(l["price"]) for l in rb.get("bids", []) if float(l["size"]) > 0]
            na = min(new_asks) if new_asks else 1.0
            if old_top != (max(new_bids) if new_bids else 0.0, na, new_asks.get(na)):
                self.verify_diffs += 1
        if not b.synced and ts < b.server_ts:
            # older than what we have, but our state is broken anyway: take it, the next WS
            # message's best-price check will catch any remaining difference
            pass
        b.replace(rb.get("bids", []), rb.get("asks", []), max(ts, b.server_ts), now)
        self.need_resync.discard(b.asset_id)
        self.resyncs += 1
        return True
