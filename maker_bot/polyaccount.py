"""The Polymarket account as polymarket.com shows it: portfolio, cash, P/L.

Read-only, public, no key needed:

    cash        pUSD the deposit wallet holds (on-chain balanceOf, via our RPC)
    positions   GET data-api.polymarket.com/v2/value?user=<wallet>
    P/L series  GET data-api.polymarket.com/v2/user-pnl?user=<wallet>&interval=<1d|1w|1m|all>&fidelity=1h

`user-pnl` points are cumulative account totals at each timestamp, so the P/L
of a range is its last point less its first. A background thread refreshes
the figures; `snapshot()` only returns the last good copy, so the terminal's
twice-a-second frame never waits on the network.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Callable

DATA_API = "https://data-api.polymarket.com/v2"
PUSD = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
INTERVALS = ("1d", "1w", "1m", "all")
VALUE_EVERY = 15.0   # cash and positions value
PNL_EVERY = 60.0     # the P/L series move slower and cost four requests
# Fields kept per point: enough for the chart and the breakdown under it.
_POINT_FIELDS = ("economic_pnl", "realized_pnl", "unrealized_pnl", "trade_pnl", "fees", "maker_rebate",
                 "taker_rebate", "reward_income", "volume", "trade_count")


def _get_json(url: str, timeout: float = 15) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": "maker-bot", "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _num(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def summarize(points: list[dict], *, all_time: bool = False) -> dict:
    """A range from cumulative points: chart series plus the change over it.

    `pnl` is trading P/L before fees (`trade_pnl`), the figure polymarket.com
    shows as Profit/Loss; `net` is after fees and rebates (`economic_pnl`).
    For the all-time range the totals themselves are the answer, not the
    change since the first point.
    """
    if not points:
        return {"series": [], "pnl": None, "net": None}
    first, last = points[0], points[-1]

    def delta(field: str) -> float | None:
        a, b = _num(first.get(field)), _num(last.get(field))
        if b is None:
            return None
        if all_time:
            return b
        return None if a is None else b - a

    base = 0.0 if all_time else (_num(first.get("trade_pnl")) or 0.0)
    return {
        "series": [[int(p["timestamp"]), (_num(p.get("trade_pnl")) or 0.0) - base] for p in points if "timestamp" in p],
        "pnl": delta("trade_pnl"),
        "net": delta("economic_pnl"),
        "realized": delta("realized_pnl"),
        "unrealized": _num(last.get("unrealized_pnl")),
        "trade_pnl": delta("trade_pnl"),
        "fees": delta("fees"),
        "rebates": sum(d for d in (delta("maker_rebate"), delta("taker_rebate"), delta("reward_income")) if d),
        "volume": delta("volume"),
        "trades": delta("trade_count"),
    }


class PolymarketAccount:
    """Polls the wallet's public figures in a daemon thread."""

    def __init__(self, wallet: str, rpc: str = "", *, fetch: Callable[[str], Any] = _get_json,
                 cash_reader: Callable[[], float | None] | None = None, clock: Callable[[], float] = time.time) -> None:
        self.wallet = wallet
        self.rpc = rpc
        self._fetch = fetch
        self._cash_reader = cash_reader or self._read_cash
        self._clock = clock
        self._lock = threading.Lock()
        self._state: dict = {"wallet": wallet, "cash": None, "positions": None, "ranges": {}, "updated": None,
                             "error": None}
        self._last_value = 0.0
        self._last_pnl = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # --- reads ---------------------------------------------------------------------

    def _read_cash(self) -> float | None:
        if not self.rpc:
            return None
        from maker_bot.chain import eth_call

        data = "0x70a08231" + self.wallet[2:].lower().rjust(64, "0")
        result = eth_call(self.rpc, PUSD, data) or "0x0"
        return int(result, 16) / 1e6 if result not in ("0x", "") else 0.0

    def _url(self, path: str, **params: str) -> str:
        return f"{DATA_API}/{path}?" + urllib.parse.urlencode({"user": self.wallet, **params})

    def refresh(self, *, force: bool = False) -> None:
        now = self._clock()
        errors: list[str] = []
        update: dict = {}
        if force or now - self._last_value >= VALUE_EVERY:
            self._last_value = now
            try:
                update["cash"] = self._cash_reader()
            except Exception as exc:
                errors.append(f"cash: {type(exc).__name__}")
            try:
                payload = self._fetch(self._url("value"))
                update["positions"] = _num((payload.get("data") or {}).get("value"))
            except Exception as exc:
                errors.append(f"positions: {type(exc).__name__}")
        if force or now - self._last_pnl >= PNL_EVERY:
            self._last_pnl = now
            ranges: dict = {}
            for interval in INTERVALS:
                try:
                    payload = self._fetch(self._url("user-pnl", interval=interval, fidelity="1h"))
                    points = [{k: p.get(k) for k in ("timestamp", *_POINT_FIELDS)}
                              for p in (payload.get("data") or {}).get("points") or []]
                    ranges[interval] = summarize(points, all_time=interval == "all")
                except Exception as exc:
                    errors.append(f"P/L {interval}: {type(exc).__name__}")
            if ranges:
                update["ranges"] = ranges
        with self._lock:
            if "ranges" in update:
                update["ranges"] = {**self._state["ranges"], **update["ranges"]}
            self._state.update(update)
            if update:
                self._state["updated"] = now
            self._state["error"] = "; ".join(errors) or None

    def snapshot(self) -> dict:
        with self._lock:
            state = dict(self._state)
        cash, positions = state.get("cash"), state.get("positions")
        state["portfolio"] = None if cash is None and positions is None else (cash or 0.0) + (positions or 0.0)
        return state

    # --- thread --------------------------------------------------------------------

    def start(self) -> "PolymarketAccount":
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="polymarket-account", daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        self.refresh(force=True)
        while not self._stop.wait(5.0):
            self.refresh()
