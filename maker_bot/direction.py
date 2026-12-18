"""Which way the window is leaning, from order flow, the book and spot.

A display aid for the terminal. The bot does not trade on it.

Every signal is a number in [-1, 1]; positive leans Up, negative Down.

    flow 15 s / 60 s / window   taker pressure. Buying Up or selling Down
                                pushes Up; buying Down or selling Up pushes
                                Down. (up - down) / (up + down), in shares.
    book                        resting bid shares, top 5 levels, Up vs Down.

Signals count shares, not dollars: 100 Up bought at 0.70 and 100 Down sold
at 0.30 are the same trade, and a dollar count would lean toward whichever
side is already priced higher. Dollars are reported alongside for display.
    momentum                    the Up price, volume-weighted, over the last
                                15 s against the 45 s before; 0.05 = full scale.
    spot                        BTC against the price to beat, as fair P(Up):
                                (fair - 0.5) * 2.

The verdict is the weighted mean of the signals that have data. It is a
heuristic with no measured edge: read it as a summary of what the panel
shows, not a forecast.
"""
from __future__ import annotations

WEIGHTS = {"flow_15s": 0.25, "flow_60s": 0.20, "flow_window": 0.10, "book": 0.15, "momentum": 0.15, "spot": 0.15}
MIN_FLOW_SHARES = 50.0   # less taker flow than this says nothing
BOOK_LEVELS = 5
MOMENTUM_FULL_SCALE = 0.05
LEAN = 0.20              # |score| at or above this is a call, below is neutral
LABELS = {"flow_15s": "Flow, 15 s", "flow_60s": "Flow, 60 s", "flow_window": "Flow, window",
          "book": "Bid depth", "momentum": "Momentum", "spot": "BTC vs beat"}


def _f(value) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _clip(x: float) -> float:
    return max(-1.0, min(1.0, x))


def pressure(up_buy: float, up_sell: float, down_buy: float, down_sell: float) -> tuple[float, float]:
    """(Up pressure, Down pressure) in USDC."""
    return up_buy + down_sell, down_buy + up_sell


def _imbalance(up: float, down: float, floor: float) -> float | None:
    total = up + down
    return None if total < floor else (up - down) / total


def _sums(trades: list[dict], since: float, until: float | None = None) -> tuple[dict, dict]:
    """(shares, USDC) by outcome and taker side."""
    out = {"Up": {"BUY": 0.0, "SELL": 0.0}, "Down": {"BUY": 0.0, "SELL": 0.0}}
    usd = {"Up": {"BUY": 0.0, "SELL": 0.0}, "Down": {"BUY": 0.0, "SELL": 0.0}}
    for t in trades:
        ts = _f(t.get("ts")) or 0.0
        if ts < since or (until is not None and ts >= until):
            continue
        price, size = _f(t.get("price")), _f(t.get("size"))
        side = out.get(str(t.get("outcome"))) or {}
        if price is None or size is None or str(t.get("side")) not in side:
            continue
        side[str(t.get("side"))] += size
        usd[str(t.get("outcome"))][str(t.get("side"))] += price * size
    return out, usd


def _pressure(sums: dict) -> tuple[float, float]:
    return pressure(sums["Up"]["BUY"], sums["Up"]["SELL"], sums["Down"]["BUY"], sums["Down"]["SELL"])


def _flow_detail(shares: dict, usd: dict) -> tuple[float | None, dict]:
    up, down = _pressure(shares)
    up_usd, down_usd = _pressure(usd)
    return _imbalance(up, down, MIN_FLOW_SHARES), {"up_shares": round(up, 2), "down_shares": round(down, 2),
                                                  "up_usd": round(up_usd, 2), "down_usd": round(down_usd, 2)}


def _up_vwap(trades: list[dict], since: float, until: float) -> float | None:
    num = den = 0.0
    for t in trades:
        ts = _f(t.get("ts")) or 0.0
        price, size = _f(t.get("price")), _f(t.get("size"))
        if ts < since or ts >= until or price is None or size is None:
            continue
        up_price = price if t.get("outcome") == "Up" else 1.0 - price
        num += up_price * size
        den += size
    return num / den if den > 0 else None


def _bid_depth(side: dict | None) -> float:
    """Shares bid on the top BOOK_LEVELS levels."""
    total = 0.0
    for level in (side or {}).get("bids", [])[:BOOK_LEVELS]:
        size = _f(level[1])
        if size is not None:
            total += size
    return total


def assess(*, now: float, trades: list[dict], window_flow: dict | None, depth: dict | None,
           fair_up: float | None) -> dict:
    """`window_flow` is the whole window's taker flow as {"shares": ..., "usd": ...},
    each {outcome: {side: amount}}, as MarketFeed.flow() reports it."""
    signals: dict[str, float | None] = {}
    detail: dict[str, dict] = {}

    for key, seconds in (("flow_15s", 15), ("flow_60s", 60)):
        signals[key], detail[key] = _flow_detail(*_sums(trades, now - seconds))
    if window_flow:
        signals["flow_window"], detail["flow_window"] = _flow_detail(window_flow["shares"], window_flow["usd"])
    else:
        signals["flow_window"] = None

    up_bids, down_bids = _bid_depth((depth or {}).get("Up")), _bid_depth((depth or {}).get("Down"))
    signals["book"] = _imbalance(up_bids, down_bids, 1.0)
    detail["book"] = {"up_shares": round(up_bids, 2), "down_shares": round(down_bids, 2)}

    recent, before = _up_vwap(trades, now - 15, now + 1), _up_vwap(trades, now - 60, now - 15)
    signals["momentum"] = None if recent is None or before is None else _clip((recent - before) / MOMENTUM_FULL_SCALE)
    detail["momentum"] = {"up_now": None if recent is None else round(recent, 4),
                          "up_before": None if before is None else round(before, 4)}

    signals["spot"] = None if fair_up is None else _clip((fair_up - 0.5) * 2)
    detail["spot"] = {"fair_up": None if fair_up is None else round(fair_up, 4)}

    used = {k: v for k, v in signals.items() if v is not None}
    weight = sum(WEIGHTS[k] for k in used)
    score = sum(WEIGHTS[k] * v for k, v in used.items()) / weight if weight else 0.0
    call = "UP" if score >= LEAN else "DOWN" if score <= -LEAN else "NEUTRAL"
    agree = sum(1 for v in used.values() if (v > 0) == (score > 0) and abs(v) > 0.05) if call != "NEUTRAL" else 0
    return {
        "call": call,
        "score": round(score, 4),
        "strength": round(abs(score), 4),
        "agree": agree,
        "signals": [{"key": k, "label": LABELS[k], "value": None if v is None else round(v, 4),
                     "weight": WEIGHTS[k], **detail.get(k, {})} for k, v in signals.items()],
    }
