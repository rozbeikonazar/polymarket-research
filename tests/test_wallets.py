import pytest
from ladderscan.wallets import walk_forward

NOW = 1_800_000_000.0


def test_walk_forward_needs_full_history_and_splits_periods():
    day = 86400
    ser = {
        "a": [(int(NOW - (60 - i) * day), float(i)) for i in range(61)],  # +1/day for 60 days
        "b": [(int(NOW - (20 - i) * day), float(i)) for i in range(21)],
    }  # too short
    wf = walk_forward(ser, NOW, 30 * day)
    assert set(wf) == {"a"}
    pick, judge, sh = wf["a"]
    assert pick == pytest.approx(30) and judge == pytest.approx(30)
    assert sh is None  # zero variance
