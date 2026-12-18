"""Everything the trading terminal shows, reduced from the bot's event stream.

One `TerminalState` consumes the same records the engine writes to its
decision log (plus the adapter's order updates and the bot's market pulse)
and keeps the views a browser needs: order lifecycle, fills, positions, PnL,
logs, health and the chart series.

Positions and cash come from `activity.Book`, the reducer the existing
screen already uses, so the terminal and `python -m maker_bot.screen` cannot
disagree about inventory or PnL. This module adds the views that reducer does
not keep.

Append-only views are `Journal`s: a browser sends the last id it has and gets
only what is newer, so a frame stays small however long the session runs.
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from decimal import Decimal
from pathlib import Path
from typing import Any

from maker_bot.activity import Book, MarketView, short_slug
from maker_bot.history import Cycle, cycle_from_record

TERMINAL = {"FILLED", "CANCELLED", "REJECTED"}
LEVELS = {
    "loop_error": "error", "loop_abort": "error", "send_fail": "error", "adapter_error": "error",
    "halt": "error", "reconcile_mismatch": "error", "pnl_mismatch": "error", "command_error": "error",
    "bot_error": "error", "live_arm_refused": "error",
    "risk_refuse": "warn", "jump_pause": "warn", "unwind": "warn", "live_disarmed": "warn",
    "ledger_adjust": "warn", "recover_cancel": "warn", "emergency_stop": "warn",
    "place": "debug", "cancel": "debug", "send": "debug", "transition": "debug",
}
SILENT = {"health", "market", "order_update"}
MARK_EVERY = 1.0
EQUITY_EVERY = 5.0


class Journal:
    """A bounded append-only list whose items carry increasing ids."""

    def __init__(self, maxlen: int) -> None:
        self.items: deque[tuple[int, Any]] = deque(maxlen=maxlen)
        self.last = 0

    def add(self, item: Any) -> int:
        self.last += 1
        self.items.append((self.last, item))
        return self.last

    def since(self, cursor: int) -> list:
        if cursor >= self.last:
            return []
        if not self.items or cursor < self.items[0][0]:
            return [item for _, item in self.items]
        out = []
        for ident, item in reversed(self.items):
            if ident <= cursor:
                break
            out.append(item)
        out.reverse()
        return out

    def __len__(self) -> int:
        return len(self.items)


def _f(value: object) -> float | None:
    try:
        return None if value is None or value == "" else float(value)
    except (TypeError, ValueError):
        return None


def describe(record: dict) -> str:
    """One readable line for the log pane."""
    event = str(record.get("event") or "")
    get = record.get
    if event == "split":
        return f"minted {get('size')} Up + {get('size')} Down"
    if event == "place":
        return f"place {get('side')} {get('size')} {get('outcome')} @ {get('price')}  [{get('rule') or ''}]"
    if event == "fill":
        late = " (late, after cancel was sent)" if get("late") else ""
        return f"filled {get('size')} {get('outcome')} @ {get('price')}, {get('inventory')} left{late}"
    if event == "cancel":
        return f"cancel {get('order_id')}: {get('reason')}"
    if event == "send":
        return f"sent {get('kind')} -> {get('external_id')}"
    if event == "send_fail":
        return f"{get('kind')} failed: {get('error')}"
    if event == "quote_crossed":
        return f"{get('outcome')} ask @ {get('price')} not placed: the bid reached it first; re-quoted next tick"
    if event == "merge":
        return f"merged {get('size')} pairs back to USDC"
    if event == "redeem":
        return f"{get('winner')} won; redeemed {get('size')}; cycle PnL {get('cash')}"
    if event == "cycle_closed":
        return f"cycle closed: PnL {get('cash')}, sold {get('sold_up')} Up / {get('sold_down')} Down, winner {get('winner') or '-'}"
    if event == "halt":
        return f"HALT: {get('reason')}"
    if event == "risk_refuse":
        return f"risk gate refused {get('outcome')} {get('size')} @ {get('price')}: {get('reason')}"
    if event == "capital_follows_wallet":
        return f"wallet holds {get('wallet')} USDC, books expected {get('planned')}; sizing from the lower of the two"
    if event == "transition":
        return str(get("note") or "")
    if event == "tx_confirmed":
        return f"{str(get('kind') or '').lower()} confirmed {get('hash') or ''}"
    if event == "reconcile_mismatch":
        return f"position mismatch {get('outcome')}: engine {get('local')} vs venue {get('venue')}"
    if event == "operator":
        extra = {k: v for k, v in record.items() if k not in {"event", "slug", "ts", "action"}}
        return f"{get('action')}" + (f" {json.dumps(extra, default=str)}" if extra else "")
    if event in {"loop_error", "adapter_error", "command_error", "bot_error"}:
        return str(get("error") or event)
    extra = {k: v for k, v in record.items() if k not in {"event", "slug", "ts"}}
    return json.dumps(extra, default=str)[:300] if extra else event


class TerminalState:
    """Thread-safe. `apply` is called by one consumer thread; `frame` by HTTP threads."""

    def __init__(self, *, live: bool = False, clock=time.time) -> None:
        self._lock = threading.RLock()
        self._clock = clock
        self.book = Book(require_ack=live)
        self.live = live
        self.open_orders: dict[str, dict] = {}
        self.closed_orders = Journal(600)
        self.fills = Journal(1500)
        self.logs = Journal(3000)
        self.cycles = Journal(5000)
        self.marks = Journal(900)
        self.equity = Journal(6000)
        self.market: dict = {}
        self.health: dict = {}
        self.health_at = 0.0
        self.counts = {"error": 0, "warn": 0}
        self.last_error: dict | None = None
        self.events = 0
        self.replaying = False
        self._last_mark = 0.0
        self._last_equity = 0.0
        self._has_ticket: set[str] = set()
        self._realized = 0.0
        self._bids: dict[str, dict[str, float]] = {}  # last best bids seen per market

    # --- input ------------------------------------------------------------------

    def replay(self, path: str | Path) -> int:
        """Rebuild from a decision log on disk. Returns the byte offset read
        to, so a tail can continue from there."""
        file = Path(path)
        if not file.exists():
            return 0
        offset = 0
        self.replaying = True
        try:
            with file.open("rb") as handle:
                for raw in handle:
                    if not raw.endswith(b"\n"):
                        break
                    offset += len(raw)
                    if b'"event": "health"' in raw:
                        continue
                    try:
                        record = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(record, dict):
                        self.apply(record)
        finally:
            self.replaying = False
        return offset

    def reset(self) -> None:
        """Forget every order, fill, window and PnL point. The live market
        view and connection health are kept: they are not history."""
        with self._lock:
            self.book = Book(require_ack=self.live)
            self.open_orders = {}
            # Ids keep counting, so a page that is still open does not skip
            # the rows that come after the clear.
            for name in ("closed_orders", "fills", "logs", "cycles", "marks", "equity"):
                getattr(self, name).items.clear()
            self.counts = {"error": 0, "warn": 0}
            self.last_error = None
            self._last_mark = 0.0
            self._last_equity = 0.0
            self._has_ticket = set()
            self._realized = 0.0

    def apply(self, record: dict) -> None:
        event = str(record.get("event") or "")
        if event == "operator" and record.get("action") == "history_cleared" and not self.replaying:
            self.reset()
        with self._lock:
            self.events += 1
            if event == "market":
                self._on_market(record)
                return
            if event == "order_update":
                self._on_ticket(record)
                return
            at = self._stamp(record)
            if event == "health":
                self.health = record
                self.health_at = self._clock()
            if event not in {"adapter_error", "operator", "bot_error"}:
                self.book.apply(record)
                self._lifecycle(event, record, at)
            if event == "fill":
                self.fills.add({"ts": at, "slug": record.get("slug"), "win": short_slug(str(record.get("slug") or "")),
                                "outcome": record.get("outcome"), "price": record.get("price"),
                                "size": record.get("size"), "order_id": record.get("order_id"),
                                "late": bool(record.get("late")), "inventory": record.get("inventory")})
            elif event == "cycle_closed":
                cycle = cycle_from_record(record)
                if cycle is not None:
                    self._realized += cycle.pnl
                    self.cycles.add({**cycle.to_json(), "cum": round(self._realized, 4)})
            if event not in SILENT:
                level = LEVELS.get(event, "info")
                line = {"ts": at, "level": level, "event": event, "win": short_slug(str(record.get("slug") or "")) if record.get("slug") else "",
                        "text": describe(record)}
                self.logs.add(line)
                if level in self.counts and not self.replaying:
                    self.counts[level] += 1
                if level == "error":
                    self.last_error = line

    def _stamp(self, record: dict) -> float:
        ts = _f(record.get("ts"))
        if ts:
            return ts
        return float(self.book.last_ts) if self.replaying and self.book.last_ts else self._clock()

    def _on_market(self, record: dict) -> None:
        self.market = record
        wall = _f(record.get("ts")) or self._clock()
        slug, depth = str(record.get("slug") or ""), record.get("depth") or {}
        if slug and depth.get("Up") is not None:
            # Kept after the window ends, so tokens waiting on the oracle stay
            # marked at their last bid instead of dropping to zero at the roll.
            self._bids[slug] = {o: _f((depth.get(o) or {}).get("best_bid")) or 0.0 for o in ("Up", "Down")}
            while len(self._bids) > 30:
                self._bids.pop(next(iter(self._bids)))
        if wall - self._last_mark >= MARK_EVERY:
            self._last_mark = wall
            depth = record.get("depth") or {}
            up, down = depth.get("Up") or {}, depth.get("Down") or {}
            mine = {"Up": None, "Down": None}
            view = self.book.markets.get(str(record.get("slug") or ""))
            if view is not None:
                for order in view.orders.values():
                    mine[order.outcome] = _f(order.price)
            self.marks.add([round(wall, 1), record.get("window_start"), _f(up.get("best_bid")), _f(up.get("best_ask")),
                            _f(down.get("best_bid")), _f(down.get("best_ask")), _f(record.get("fair_up")),
                            _f(record.get("btc")), _f(record.get("beat")), mine["Up"], mine["Down"]])
        if wall - self._last_equity >= EQUITY_EVERY and slug in self._bids:
            self._last_equity = wall
            pnl = self._pnl()
            self.equity.add([round(wall), pnl["total"], pnl["realized"]])

    # --- order lifecycle ----------------------------------------------------------

    def _lifecycle(self, event: str, record: dict, at: float) -> None:
        order_id = str(record.get("order_id") or "")
        if event == "place" and order_id:
            self.open_orders[order_id] = {
                "client_id": order_id, "exchange_id": "", "slug": record.get("slug"), "outcome": record.get("outcome"),
                "side": record.get("side") or "SELL", "price": record.get("price"), "size": record.get("size"),
                "status": "PENDING_NEW", "filled": "0", "avg_price": None, "fees": "0", "sent_at": at,
                "open_at": None, "closed_at": None, "reject_reason": None, "queue_ahead": None,
                "rule": record.get("rule"), "post_only": True, "slippage": None, "reason": None,
            }
            return
        row = self.open_orders.get(order_id) if order_id else None
        if event == "send" and record.get("kind") == "PLACE" and row is not None:
            row["exchange_id"] = record.get("external_id") or row["exchange_id"]
            if row["status"] == "PENDING_NEW" and order_id not in self._has_ticket:
                row["status"], row["open_at"] = "OPEN", at
        elif event == "send_fail" and record.get("kind") == "PLACE" and row is not None:
            row["reject_reason"] = record.get("error")
            self._close(order_id, "REJECTED", at)
        elif event == "quote_crossed" and row is not None:
            row["reject_reason"] = "bid reached the ask first"
            self._close(order_id, "NOT_PLACED", at)
        elif event == "fill" and row is not None and order_id not in self._has_ticket:
            filled = Decimal(str(row["filled"])) + Decimal(str(record.get("size") or 0))
            row["filled"] = str(filled)
            row["avg_price"] = record.get("price")
            if Decimal(str(record.get("remaining_order") or 0)) <= 0:
                self._close(order_id, "FILLED", at)
            else:
                row["status"] = "PARTIALLY_FILLED"
        elif event == "cancel" and row is not None:
            row["reason"] = record.get("reason")
            if order_id in self._has_ticket and not self.replaying:
                row["status"] = "CANCEL_PENDING"
            else:
                self._close(order_id, "CANCELLED", at)
        elif event in {"merge", "redeem", "halt"} or (event == "transition" and "CLOSED" in str(record.get("note"))):
            slug = record.get("slug")
            for ident in [i for i, r in self.open_orders.items() if r.get("slug") == slug]:
                self.open_orders[ident]["reason"] = self.open_orders[ident].get("reason") or event
                self._close(ident, "CANCELLED", at)

    def _on_ticket(self, record: dict) -> None:
        """The adapter's own view of one order: authoritative for its status."""
        ident = str(record.get("client_id") or "")
        if not ident:
            return
        self._has_ticket.add(ident)
        if len(self._has_ticket) > 20_000:
            self._has_ticket = set(self.open_orders)
        base = self.open_orders.get(ident, {"rule": None, "reason": None})
        row = {**base, **{k: v for k, v in record.items() if k not in {"event", "ts", "fills"}}}
        if str(row.get("status")) in TERMINAL:
            self.open_orders.pop(ident, None)
            self.closed_orders.add(row)
        else:
            self.open_orders[ident] = row

    def _close(self, ident: str, status: str, at: float) -> None:
        row = self.open_orders.pop(ident, None)
        if row is None:
            return
        row["status"] = status
        row["closed_at"] = at
        self.closed_orders.add(row)

    # --- views ----------------------------------------------------------------------

    def _marked(self, view: MarketView) -> float:
        """Cash, plus pairs at their merge value of 1, plus the unpaired side
        at the last best bid seen for that market."""
        if view.phase == "CLOSED":
            return float(view.cash)
        pairs = min(view.up, view.down)
        value = float(view.cash + pairs)
        bids = self._bids.get(view.slug)
        if bids is not None:
            value += float(view.up - pairs) * bids["Up"] + float(view.down - pairs) * bids["Down"]
        return value

    def _pnl(self) -> dict:
        realized = open_marked = 0.0
        for view in self.book.markets.values():
            if view.phase == "CLOSED":
                realized += float(view.cash)
            elif view.split_size > 0 or view.cash:
                open_marked += self._marked(view)
        # What the daily loss limit is measured against: the engine's own
        # realized total for the current UTC day.
        from datetime import datetime, timezone

        day = datetime.fromtimestamp(self._clock(), tz=timezone.utc).strftime("%Y-%m-%d")
        today = self.book.realized_today if self.book.realized_today is not None else 0
        won, sold = self.book.sold_winner()
        return {"realized": round(realized, 4), "unrealized": round(open_marked, 4),
                "total": round(realized + open_marked, 4), "today": round(float(today), 4), "day": day,
                "since_reset": round(float(self.book.realized_total or 0), 4),
                "closed": self.book.closed_count(), "volume": round(float(self.book.sold_notional()), 2),
                "sold_winner_pct": round(float(won / sold), 4) if sold > 0 else None,
                "mismatches": len(self.book.mismatches())}

    def _positions(self) -> list[dict]:
        now = self._clock()
        rows = []
        for view in self.book.traded():
            if view.phase == "CLOSED":
                continue
            if not (view.up or view.down or view.orders) and (view.start or 0) < now - 900:
                continue
            up_vwap, down_vwap = view.vwap("Up"), view.vwap("Down")
            rows.append({"slug": view.slug, "win": short_slug(view.slug), "start": view.start, "phase": view.phase,
                         "up": str(view.up), "down": str(view.down), "cash": str(view.cash),
                         "sold_up": str(view.sold_up), "sold_down": str(view.sold_down),
                         "vwap_up": None if up_vwap is None else round(float(up_vwap), 4),
                         "vwap_down": None if down_vwap is None else round(float(down_vwap), 4),
                         "split": str(view.split_size), "marked": round(self._marked(view), 4),
                         "halt": view.halt_reason, "orders": len(view.orders)})
        return rows[-12:]

    def _sweep(self) -> None:
        """Drop order rows whose window ended minutes ago: nothing can be
        resting there, whatever update was missed."""
        cutoff = self._clock() - 420
        for ident, row in list(self.open_orders.items()):
            tail = str(row.get("slug") or "").rsplit("-", 1)[-1]
            if tail.isdigit() and int(tail) + 300 < cutoff:
                row["reason"] = row.get("reason") or "window ended"
                self._close(ident, "CANCELLED", self._clock())

    def frame(self, cursors: dict | None = None) -> tuple[dict, dict]:
        """What changed since `cursors`, plus the small always-current views.
        Returns (frame, new cursors)."""
        cursors = cursors or {}
        with self._lock:
            journals = {"closed_orders": self.closed_orders, "fills": self.fills, "logs": self.logs,
                        "cycles": self.cycles, "marks": self.marks, "equity": self.equity}
            out: dict = {name: journal.since(int(cursors.get(name, 0))) for name, journal in journals.items()}
            new = {name: journal.last for name, journal in journals.items()}
            self._sweep()
            out["open_orders"] = sorted(self.open_orders.values(), key=lambda r: r.get("sent_at") or 0)
            out["positions"] = self._positions()
            out["pnl"] = self._pnl()
            out["exposure"] = str(self.book.exposure())
            out["market"] = self.market
            out["health"] = self.health
            out["health_age_s"] = round(self._clock() - self.health_at, 1) if self.health_at else None
            out["counts"] = dict(self.counts)
            out["last_error"] = self.last_error
            out["server_time"] = self._clock()
        return out, new
