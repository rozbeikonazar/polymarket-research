# Polymarket research · Market making and execution

I built a Python simulator to test my own market-making and multi-leg arbitrage strategies on Polymarket. I ran paper quotes against live public order books and backtested a passive grid on historical trades. The two experiments exposed different risks.

## What happened to my quotes?

**Paper market making on live data.** I quoted both YES and NO in simulation. When both bids filled, I could pair equal quantities for a combined payoff of one dollar. The harder question was how to value the shares left over when only one side filled. In an early run, marking that inventory at the best bid more than offset the gains from merged pairs. The bid was a valuation reference. Selling the whole position could have cost more.

**Historical grid backtest.** I tested static bids against public trades from **807 resolved crypto and gold market windows** across 12 groups on 8–15 December 2026. I counted a fill only when a trade passed through the bid and held purchases to resolution. I rejected the grid after it lost money in all 12 groups. The pooled loss was **3.95 cents per share** across 9,714 simulated shares.

The fill rule tends to select bids as prices fall, consistent with adverse selection. The backtest ignored trades exactly at the bid and excluded liquidity rewards. Related markets can resolve together. The paper simulator below models queue position separately.

This release contains the book, pricing and matching components of my private research system. The tests use synthetic events. Historical data and strategy rules remain private, so the complete experiments cannot be rerun from this package.

## Follow a simulated fill

Run [the matching tests](tests/test_matching.py) after [installation](#run-locally).

```sh
python -m pytest -q tests/test_matching.py
```

In the first test, 300 shares are ahead of a YES bid. A trade during posting delay has no effect. The next 290 shares leave 10 ahead. A sale of 15 then fills five shares of the simulated bid. A subsequent trade reaches the complementary NO bid, allowing five pairs to merge and leaving five NO shares exposed. The second test checks which trades can still fill an order while cancellation is in flight.

## Architecture

```mermaid
flowchart TD
    A[Market WebSocket] --> B[Local YES and NO books]
    B --> C[Best price checks]
    C -->|Mismatch| D[REST repair]
    D --> B
    C -->|Trusted| E[Net share cost curve]
    A --> F[Trade prints]
    F --> G[Queue and delay model]
    B --> G
    H[Supplied bids] --> G
    G --> I[Partial fills and paired inventory]
```

### From a feed message to a simulated fill

1. [Feed](ladderscan/feed.py) splits subscriptions across sockets. [BookStore](ladderscan/book.py) sorts snapshots and treats level changes as absolute sizes. A best-price mismatch immediately makes the book ineligible for pricing. Persistent mismatches trigger REST repair. A trade schedules verification of the asset and its registered complement.
2. [Pricing](ladderscan/pricing.py) walks asks and interpolates cumulative USDC against net shares after a caller-supplied fee model. Insufficient depth gives infinite cost. Use positive prices strictly below one and a fee model with positive net shares.
3. [Matcher](ladderscan/matching.py) accepts externally supplied bids. A sale of one outcome and a purchase of its complement at the complementary price can reach the same bid. Prints at the bid consume estimated volume ahead first. A print through the bid fills the remainder. Orders are ineligible during posting delay and remain exposed to prints during cancellation delay.
4. The matcher merges equal YES and NO quantities at a combined payoff of one, allocating costs at average purchase prices. Residual inventory remains open. Merge accounting excludes fees and rebates.

To use the feed, pass a store, a synchronous change callback and a settings object with positive integer `tokens_per_conn` and `sub_batch`, plus `ws_idle_timeout_s`, `suspect_grace_s` and `resync_delay_s` in seconds. Use `set_tokens` and `resync_loop` with a shared asyncio stop event. Register both directions in `store.twin` for paired verification.

For passive replay, use `Matcher.books`, map both token IDs to a market in `by_token`, and supply orders keyed by market and outcome in `orders`. Call `queue_and_cross` with trusted YES and NO books on updates. [The matching tests](tests/test_matching.py) show the order inputs and simulated clock.

## Run locally

Use Python 3.12 or later. No account or network connection is needed to run the installed tests.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install '.[test]'
python -m pytest -q
```

A synthetic snapshot with three shares at the best ask and seven at the next level costs 2.60 USDC for five shares before fees.

```python
from ladderscan.pricing import cost_at, cost_curve

curve = cost_curve([(0.50, 3), (0.55, 7)], rate=0, exponent=1)
assert cost_at(curve, 5) == 2.60
assert cost_at(curve, 11) == float("inf")
```

## Measurement limits

- Public depth cannot identify the order of cancellations. Snapshot changes and trade prints can describe the same event. Simulated queue progress depends on message ordering. The trade-through assumption can overstate fills.
- [Wallet attribution](ladderscan/wallets.py) subtracts taker-only rows from all trades as a multiset. Both extracts need identical coverage. Missing pages or mismatched keys can inflate inferred maker activity. Matched spread omits the value of residual inventory.
- This is an in-memory library. Callers manage data capture and the lifetime of replay state, including expired cancellations. No orders are transmitted.


## Separate study · Historical wallet activity

I also used public fills to compare maker and taker activity and check whether past performance persisted across two consecutive windows. The matching simulator takes orders supplied by the caller and uses no wallet rankings.

The collection covered **4,661 wallets and approximately 766,000 fills**. The performance comparison used a smaller eligible population with cumulative economic P&L histories. It excluded wallets identified through P&L leaderboards. After ranking wallets over 30 days, I measured how many in each top decile had positive P&L over the next 30 days. The share was **78% for risk-adjusted P&L and 56% for total P&L**.

![Next-window positive P&L for 56% of the total P&L decile and 78% of the risk-adjusted P&L decile](figures/persistence.svg)

[walk_forward](ladderscan/wallets.py) uses the last available cumulative value at each boundary. The risk-adjusted P&L score divides the mean of consecutive daily P&L changes by their population standard deviation. It requires at least ten changes and nonzero dispersion. It assumes daily sampling. Because wallet capital is unknown, the score measures variation in dollar P&L and cannot be interpreted as a Sharpe ratio of investment returns. The eligible rankings can overlap and differ in size.

**A higher hit rate can coexist with an aggregate loss.** The total P&L decile had negative aggregate P&L in the second window despite a majority of positive outcomes. The archived summary lacks exact decile counts. One retrospective split, selected wallets and incomplete histories limit inference about persistence.
