"""Trade classification, activity summaries and historical P&L splits."""

import re
import statistics as st
import time
from collections import Counter, defaultdict


def fkey(r):
    return (
        (r.get("proxy_wallet") or "").lower(),
        r.get("transaction_hash"),
        r.get("token_id"),
        r.get("side"),
        round(float(r.get("size") or 0), 4),
        r.get("price"),
    )


def split_maker(all_rows, taker_rows):
    tk = Counter(fkey(r) for r in taker_rows)
    maker, taker = [], []
    for r in all_rows:
        k = fkey(r)
        if tk[k] > 0:
            tk[k] -= 1
            taker.append(r)
        else:
            maker.append(r)
    return maker, taker


CRYPTO = re.compile(
    r"\b(bitcoin|btc|ethereum|eth|solana|sol|xrp|ripple|doge|dogecoin|bnb|hype|crypto)\b", re.I
)
LEAGUES = set(
    "nba nfl nhl mlb cbb cfb wnba ncaab ncaaf epl lal sea ser bun fl1 ucl uel uecl mls atp wta ufc mma box f1 "
    "cs2 csgo lol dota dota2 val valorant ipl cri cricket bra arg mex ere por tur sco aus jpn kor chn rus "
    "nrl afl euroleague kbo npb liga ligue golf pga tennis efl fac cdr itc dfb sud lib".split()
)


def category(r):
    slug = (r.get("event_slug") or r.get("slug") or "").lower()
    title = r.get("title") or ""
    pre = slug.split("-")[0]
    if "temperature-in-" in slug or re.search(
        r"\b(hurricane|rainfall|snowfall|temperature)\b", title, re.I
    ):
        return "weather"
    if pre in {"cs2", "csgo", "lol", "dota", "dota2", "val", "valorant"}:
        return "esports"
    if CRYPTO.search(title) or CRYPTO.search(slug.replace("-", " ")):
        if "up-or-down" in slug or "updown" in slug or "Up or Down" in title:
            m = re.search(r"(\d+)(m|h)\b", slug)
            return "crypto_updown" + (f"_{m.group(0)}" if m else "")
        return "crypto_price"
    if (
        pre in LEAGUES
        or " vs. " in title
        or " vs " in title
        or "O/U" in title
        or "Spread:" in title
        or re.search(r"win on 20\d\d", title)
    ):
        return "sports"
    if re.search(
        r"elect|president|senate|governor|prime minister|parliament|trump|nominee|party|vote|minister",
        title,
        re.I,
    ):
        return "politics"
    for category_name, pattern in [
        ("economics", r"\b(gdp|cpi|inflation|unemployment|interest rates?|fed rates?|fomc|repo rate)\b"),
        ("finance", r"\b(stock|earnings|ipo|market cap|nasdaq|s&p|valuation|eps)\b"),
        ("tech", r"\b(openai|anthropic|ai model|gpu|nvidia|gpt|gemini|quantum)\b"),
        ("mentions", r"\b(mention|say|mentions|tweets|posts)\b"),
        ("culture", r"\b(spotify|billboard|oscar|grammy|box office|netflix)\b"),
        ("geopolitics", r"\b(ceasefire|invasion|prisoner exchange|peace deal|airspace|ukraine)\b"),
    ]:
        if re.search(pattern, title, re.I):
            return category_name
    return "other"


def yes_equiv(r):
    """(+1 long YES / -1 short YES, YES-price) treating outcome_index 0 as YES."""
    p, side, oi = float(r["price"]), r.get("side"), r.get("outcome_index")
    if oi == 1:
        return (-1, 1 - p) if side == "BUY" else (1, 1 - p)
    return (1, p) if side == "BUY" else (-1, p)


def fill_profile(maker, taker):
    out = {}
    nm, nt = len(maker), len(taker)
    vm = sum(float(r["size"]) * float(r["price"]) for r in maker)
    vt = sum(float(r["size"]) * float(r["price"]) for r in taker)
    out["fills_maker"], out["fills_taker"] = nm, nt
    out["maker_share_fills"] = nm / (nm + nt) if nm + nt else None
    out["maker_share_usd"] = vm / (vm + vt) if vm + vt else None
    ts = [int(r["timestamp"]) for r in maker + taker]
    span = (max(ts) - min(ts)) / 3600 if ts else 0
    out["span_h"] = round(span, 2)
    out["fills_per_h"] = round((nm + nt) / span, 1) if span > 0 else None
    out["usd_per_day_sample"] = round((vm + vt) / span * 24) if span > 0 else None
    cat = defaultdict(float)
    for r in maker:
        cat[category(r)] += float(r["size"]) * float(r["price"])
    out["maker_cat_usd_share"] = (
        {k: round(v / vm, 3) for k, v in sorted(cat.items(), key=lambda kv: -kv[1])} if vm else {}
    )
    tcat = defaultdict(float)
    for r in taker:
        tcat[category(r)] += float(r["size"]) * float(r["price"])
    out["taker_cat_usd_share"] = (
        {k: round(v / vt, 3) for k, v in sorted(tcat.items(), key=lambda kv: -kv[1])} if vt else {}
    )
    if maker:
        sizes = sorted(float(r["size"]) * float(r["price"]) for r in maker)
        out["maker_fill_usd_median"] = round(sizes[len(sizes) // 2], 2)
        out["maker_fill_usd_p90"] = round(sizes[int(len(sizes) * 0.9)], 2)
        px = [float(r["price"]) for r in maker]
        out["maker_px_buckets"] = {
            b: round(sum(lo <= p < hi for p in px) / len(px), 3)
            for b, (lo, hi) in {
                "<5c": (0, 0.05),
                "5-20c": (0.05, 0.2),
                "20-80c": (0.2, 0.8),
                "80-95c": (0.8, 0.95),
                ">95c": (0.95, 1.01),
            }.items()
        }
        out["maker_buy_share"] = round(sum(r["side"] == "BUY" for r in maker) / len(maker), 3)
    # per-market YES-equivalent books over ALL fills
    mk = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])  # long sh, long $, short sh, short $
    for r in maker + taker:
        if r.get("outcome_index") not in (0, 1):
            continue
        sgn, yp = yes_equiv(r)
        s = float(r["size"])
        if sgn > 0:
            mk[r["condition_id"]][0] += s
            mk[r["condition_id"]][1] += s * yp
        else:
            mk[r["condition_id"]][2] += s
            mk[r["condition_id"]][3] += s * yp
    matched = sum(min(v[0], v[2]) for v in mk.values())
    gross = sum(v[0] + v[2] for v in mk.values())
    cap = 0.0
    for v in mk.values():
        if v[0] > 0 and v[2] > 0:
            m = min(v[0], v[2])
            cap += m * (v[3] / v[2] - v[1] / v[0])
    out["markets"] = len(mk)
    out["two_sided_ratio"] = (
        round(2 * matched / gross, 3) if gross else None
    )  # 1 = perfectly balanced round trips
    out["matched_spread_c"] = round(cap / matched * 100, 2) if matched else None
    out["matched_spread_usd_per_day"] = round(cap / span * 24, 2) if span > 0 else None
    hrs = Counter(time.gmtime(t).tm_hour for t in ts)
    out["active_hours_utc"] = sum(1 for h in range(24) if hrs.get(h, 0) > 0)
    return out


def pnl_at(series: list[tuple[int, float]], t: float) -> float | None:
    """Cumulative value at the last point <= t (series sorted by ts)."""
    v = None
    for ts, x in series:
        if ts > t:
            break
        v = x
    return v


def walk_forward(
    series: dict[str, list[tuple[int, float]]], t_end: float, split_s: float
) -> dict[str, tuple[float, float, float | None]]:
    """addr -> (pick-period P&L, judge-period P&L, pick-period daily Sharpe) for wallets with points covering
    [t_end - 2*split, t_end]."""
    out = {}
    t0, t1 = t_end - 2 * split_s, t_end - split_s
    for a, ser in series.items():
        if not ser or ser[0][0] > t0 + 86400 or ser[-1][0] < t_end - 2 * 86400:
            continue
        v0, v1, v2 = pnl_at(ser, t0), pnl_at(ser, t1), pnl_at(ser, t_end)
        if v0 is None or v1 is None or v2 is None:
            continue
        pick = [x for ts, x in ser if t0 <= ts <= t1]
        d = [b - a_ for a_, b in zip(pick, pick[1:])]
        sh = st.mean(d) / st.pstdev(d) if len(d) >= 10 and st.pstdev(d) > 0 else None
        out[a] = (v1 - v0, v2 - v1, sh)
    return out
