from ladderscan.book import BookStore

A, B, OTHER = "111", "222", "999"


def book_msg(asset, bids, asks, ts):
    return {
        "event_type": "book",
        "market": "0xm",
        "asset_id": asset,
        "hash": "h",
        "timestamp": str(ts),
        # real snapshots list levels worst-first: bids ascending, asks descending
        "bids": [{"price": p, "size": s} for p, s in sorted(bids)],
        "asks": [{"price": p, "size": s} for p, s in sorted(asks, reverse=True)],
    }


def change(asset, price, size, side, ts, best_bid=None, best_ask=None):
    pc = {"asset_id": asset, "price": price, "size": size, "side": side, "hash": "x"}
    if best_bid is not None:
        pc["best_bid"], pc["best_ask"] = best_bid, best_ask
    return {"event_type": "price_change", "market": "0xm", "price_changes": [pc], "timestamp": str(ts)}


def store():
    s = BookStore()
    s.track([A, B])
    return s


def test_snapshot_builds_sorted_l2():
    s = store()
    changed = s.handle(
        book_msg(A, [("0.40", "10"), ("0.45", "5")], [("0.55", "7"), ("0.50", "3")], 1000), now=1.0
    )
    assert changed == {A}
    v = s.books[A].view()
    assert v.bids == [(0.45, 5.0), (0.40, 10.0)]
    assert v.asks == [(0.50, 3.0), (0.55, 7.0)]
    assert v.updated == 1.0 and s.books[A].synced


def test_price_change_sets_absolute_size_and_zero_removes():
    s = store()
    s.handle(book_msg(A, [("0.40", "10")], [("0.50", "3"), ("0.55", "7")], 1000), 1.0)
    s.handle(change(A, "0.50", "8", "SELL", 1001, "0.40", "0.5"), 2.0)  # absolute, not +8
    s.handle(change(A, "0.42", "4", "BUY", 1002, "0.42", "0.5"), 3.0)  # new bid level
    s.handle(change(A, "0.55", "0", "SELL", 1003, "0.42", "0.5"), 4.0)  # removed
    v = s.books[A].view()
    assert v.asks == [(0.50, 8.0)]
    assert v.bids == [(0.42, 4.0), (0.40, 10.0)]
    assert v.updated == 4.0 and s.gaps == 0


def test_updates_for_untracked_assets_are_ignored():
    # the server also sends price_change for the other outcome of the market
    s = store()
    assert s.handle(change(OTHER, "0.5", "1", "BUY", 1), 1.0) == set()
    assert OTHER not in s.books


def test_change_before_snapshot_is_not_applied():
    s = store()
    assert s.handle(change(A, "0.5", "1", "BUY", 1), 1.0) == set()
    assert not s.books[A].synced


def test_mismatch_makes_book_suspect_then_gap_if_it_persists():
    s = store()
    s.handle(book_msg(A, [("0.40", "10")], [("0.50", "3")], 1000), 1.0)
    # server says best ask is 0.48 but our book has nothing there
    s.handle(change(A, "0.40", "9", "BUY", 1001, "0.40", "0.48"), 2.0)
    assert not s.books[A].priceable and s.gaps == 0  # excluded from pricing at once
    s.promote_suspects(2.2, 0.3)
    assert s.gaps == 0  # still inside the grace window
    s.promote_suspects(2.31, 0.3)
    assert s.gaps == 1 and not s.books[A].synced and A in s.need_resync


def test_mismatch_fixed_by_next_message_is_transient():
    s = store()
    s.handle(book_msg(A, [("0.40", "10")], [("0.50", "3")], 1000), 1.0)
    s.handle(
        change(A, "0.40", "9", "BUY", 1001, "0.40", "0.48"), 2.0
    )  # best already includes the next change
    s.handle(change(A, "0.48", "5", "SELL", 1002, "0.40", "0.48"), 2.05)  # ...which arrives now
    s.promote_suspects(3.0, 0.3)
    assert s.books[A].priceable and s.gaps == 0 and s.transient == 1


def test_empty_side_matches_server_sentinels():
    s = store()
    s.handle(book_msg(A, [], [("0.50", "3")], 1000), 1.0)
    s.handle(change(A, "0.50", "0", "SELL", 1001, "0", "1"), 2.0)  # both sides empty now
    assert s.gaps == 0 and s.books[A].view().asks == []


def test_rest_resync_replaces_state_but_never_goes_back_in_time():
    s = store()
    s.handle(book_msg(A, [("0.40", "10")], [("0.50", "3")], 1000), 1.0)
    s.handle(change(A, "0.40", "9", "BUY", 1001, "0.40", "0.48"), 2.0)
    s.promote_suspects(2.5, 0.3)  # gap
    rest = {
        "asset_id": A,
        "timestamp": "1005",
        "bids": [{"price": "0.41", "size": "2"}],
        "asks": [{"price": "0.49", "size": "1"}, {"price": "0.48", "size": "6"}],
    }
    assert s.apply_rest(rest, now=3.0)
    v = s.books[A].view()
    assert v.bids == [(0.41, 2.0)] and v.asks == [(0.48, 6.0), (0.49, 1.0)]
    assert s.books[A].synced and A not in s.need_resync and s.resyncs == 1
    # an older REST snapshot (taken before our latest WS message) must not overwrite newer state
    s.handle(change(A, "0.41", "5", "BUY", 1010, "0.41", "0.48"), 4.0)
    old = {"asset_id": A, "timestamp": "1007", "bids": [], "asks": []}
    assert not s.apply_rest(old, now=5.0)
    assert s.books[A].view().bids == [(0.41, 5.0)]


def test_disconnect_marks_books_unsynced():
    s = store()
    s.handle(book_msg(A, [("0.40", "10")], [("0.50", "3")], 1000), 1.0)
    s.mark_unsynced([A, B])
    assert not s.books[A].synced and {A, B} <= s.need_resync


def test_view_is_cached_until_the_book_changes():
    s = store()
    s.handle(book_msg(A, [("0.40", "10")], [("0.50", "3")], 1000), 1.0)
    v1 = s.books[A].view()
    assert s.books[A].view() is v1
    s.handle(change(A, "0.50", "4", "SELL", 1001, "0.40", "0.5"), 2.0)
    assert s.books[A].view() is not v1


def test_trade_schedules_verification_of_asset_and_twin():
    s = store()
    s.twin = {A: B, B: A}
    s.handle(
        {
            "event_type": "last_trade_price",
            "asset_id": A,
            "price": "0.5",
            "size": "3",
            "side": "BUY",
            "timestamp": "5",
        },
        1.0,
    )
    assert s.need_verify == {A, B} and not s.need_resync


def test_verify_counts_a_wrong_top_of_book():
    s = store()
    s.handle(book_msg(A, [("0.40", "10")], [("0.50", "30")], 1000), 1.0)
    s.need_verify.add(A)
    # a trade ate 20 of the 30 at 0.50 and no price_change told us
    assert s.apply_rest(
        {
            "asset_id": A,
            "timestamp": "1002",
            "bids": [{"price": "0.40", "size": "10"}],
            "asks": [{"price": "0.50", "size": "10"}],
        },
        2.0,
    )
    assert s.verify_diffs == 1 and s.books[A].view().asks == [(0.5, 10.0)] and not s.need_verify


def test_deep_bid_change_is_not_reported_as_relevant():
    s = store()
    s.handle(book_msg(A, [("0.40", "10")], [("0.50", "3")], 1000), 1.0)
    assert s.handle(change(A, "0.30", "5", "BUY", 1001, "0.40", "0.5"), 2.0) == set()
    assert s.handle(change(A, "0.45", "5", "BUY", 1002, "0.45", "0.5"), 3.0) == {A}
    assert s.handle(change(A, "0.60", "5", "SELL", 1003, "0.45", "0.5"), 4.0) == {A}


def test_cached_best_prices_match_a_full_rescan_under_random_updates():
    import random

    rnd = random.Random(3)
    s = store()
    s.handle(book_msg(A, [("0.40", "10")], [("0.60", "5")], 1), 1.0)
    b = s.books[A]
    for i in range(3000):
        side = rnd.choice(["BUY", "SELL"])
        price = round(rnd.uniform(0.01, 0.99), 2)
        size = rnd.choice([0, 0, rnd.uniform(1, 50)])
        b.set_level(side, price, size, i, 2.0)
        assert b.best_bid() == (max(b.bids) if b.bids else 0.0)
        assert b.best_ask() == (min(b.asks) if b.asks else 1.0)
