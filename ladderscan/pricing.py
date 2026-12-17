from dataclasses import dataclass

INF = float("inf")


@dataclass
class BookView:
    """Sorted snapshot for pricing."""

    asks: list[tuple[float, float]]  # (price, size) best (lowest) first
    bids: list[tuple[float, float]]  # best (highest) first
    updated: float = 0.0  # epoch seconds of the last change / snapshot


def fee_per_share(p: float, rate: float, exponent: float = 1.0) -> float:
    return rate * (p * (1.0 - p)) ** exponent


def net_factor(p: float, rate: float, exponent: float = 1.0) -> float:
    """Net shares received per share bought at price p (fee taken in shares)."""
    return 1.0 - fee_per_share(p, rate, exponent) / p


def cost_curve(
    asks: list[tuple[float, float]], rate: float, exponent: float
) -> list[tuple[float, float]]:
    """Cumulative (net shares, USDC) breakpoints walking the asks."""
    q = c = 0.0
    out = [(0.0, 0.0)]
    for p, s in asks:
        if s <= 0 or not 0 < p < 1:
            continue
        q += s * net_factor(p, rate, exponent)
        c += s * p
        out.append((q, c))
    return out


def cost_at(curve: list[tuple[float, float]], q: float) -> float:
    if q <= 0:
        return 0.0
    for (q0, c0), (q1, c1) in zip(curve, curve[1:]):
        if q <= q1 + 1e-12:
            return c0 + (c1 - c0) * (q - q0) / (q1 - q0)
    return INF
