"""Simulated execution adapter: real market data in, nothing out.

The loop sends this adapter exactly the payloads it would send Polymarket.
The adapter plays the venue and the chain:

* **Placement latency.** An order rests `place_latency_ms` after it is sent.
  A trade stamped before that cannot have met it.
* **Post-only.** A sell at or under the real bid is rejected, as the CLOB
  rejects it.
* **Balance check.** A sell larger than the tokens the simulated account
  holds, net of its other open sells, is rejected.
* **Queue and fills.** A resting ask fills only when a real taker trade on
  that outcome prints at or through its price, after the shares ahead of it
  at that level have traded. A trade smaller than the order leaves a partial
  fill and the order keeps its place. (`fillmodel.FillModel`, shared with the
  replay.)
* **Cancel latency.** A cancel lands `cancel_latency_ms` after it is sent; a
  trade stamped before that still fills the order, and the engine books it
  as a late fill exactly as it would in live trading.
* **Fees.** Maker and taker fees in bps of notional, charged to the ledger.
* **Slippage.** A resting maker order fills at its limit, so it has none. A
  marketable sell (which the strategy never sends, but the adapter accepts
  with `post_only: False`) walks the real bid ladder level by level and
  records the shortfall against the best bid.
* **Chain.** Split, merge and redeem confirm `chain_latency_seconds` later
  through the same `finished_transactions` path the live relayer uses, so a
  failed transaction rolls the engine back the same way.

Every movement settles in a `Ledger` that is separate from the engine's own
books, and the loop reconciles the two.

There is no signing client in this module and it imports none. It cannot be
constructed while `TRADING_MODE=LIVE`.
"""

from __future__ import annotations

import json
import queue
import random
import threading
import time
from collections import deque
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from maker_bot.adapter import (
    CHAIN_KINDS,
    AdapterMismatch,
    DuplicateGuard,
    OrderRejected,
    OrderTicket,
    validate_payload,
)
from maker_bot.config import AppConfig, TradingMode, replace_file
from maker_bot.fillmodel import FillModel, FillRecord
from maker_bot.ledger import Ledger, LedgerError
from maker_bot.models import BookTop, OrderStatus

ZERO = Decimal("0")
BPS = Decimal("10000")
# The oracle reports about this long after a window closes (measured on the
# CTF contract); the simulated resolution is not offered before then.
ORACLE_LAG_SECONDS = 65
# Fill models are kept this many windows so a trade indexed late can still
# meet the ask that was resting when it happened.
KEEP_MODEL_WINDOWS = 3
TICKET_HISTORY = 400
RESOLVE_RETRY_SECONDS = 10.0

Resolver = Callable[[int], tuple[bool, str | None]]


class SimulatedExecutionAdapter:
    """The paper venue. See the module docstring for what it models."""

    simulated = True
    mode = TradingMode.SIMULATION

    def __init__(
        self,
        config: AppConfig,
        *,
        market: Any,
        ledger: Ledger | None = None,
        chainlink: Any = None,
        resolver: Resolver | None = None,
        bus: Any = None,
        clock: Callable[[], float] = time.time,
        own_market: bool = False,
    ) -> None:
        if config.live_enabled:
            raise AdapterMismatch("the simulated adapter refuses to start while TRADING_MODE=LIVE")
        self.config = config
        self.sim = config.simulation
        self.market = market
        self.chainlink = chainlink
        self.bus = bus
        self._clock = clock
        self._own_market = own_market
        self._resolver = resolver
        self._lock = threading.RLock()
        self._rng = random.Random(self.sim.seed)
        self._engine: Any = None
        self._seq = 0
        self._models: dict[str, FillModel] = {}
        self._tickets: dict[str, OrderTicket] = {}  # open, by exchange id
        self._by_client: dict[str, OrderTicket] = {}  # every ticket still remembered
        self._cancel_at: dict[str, float] = {}  # exchange id -> when its cancel lands
        self._takers: list[tuple[float, OrderTicket]] = []
        self.history: deque[OrderTicket] = deque(maxlen=TICKET_HISTORY)
        self._guard = DuplicateGuard()
        self._chain: list[dict] = []  # submitted, not yet confirmed
        self._finished: list[dict] = []
        self._chain_failed: set[str] = set()
        self._resolved: dict[int, tuple[bool, str | None]] = {}
        self._resolve_asked: dict[int, float] = {}
        self._resolve_jobs: "queue.Queue[int]" = queue.Queue()
        self._resolve_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.rejects = 0
        self.placed = 0
        self.cancelled = 0
        self.fills = 0
        self.late_fills = 0
        self.errors: deque[str] = deque(maxlen=50)
        self._latency_ms: deque[float] = deque(maxlen=200)
        self._quoted_window = 0
        self._quoted_seconds = 0
        self._open_seconds = 0
        self._pending_loaded: list[dict] = []
        self.ledger = ledger if ledger is not None else self._load_ledger()

    # --- wiring ------------------------------------------------------------

    def attach(self, engine: Any) -> None:
        """Bind the engine whose orders this venue fills."""
        self._engine = engine

    def _load_ledger(self) -> Ledger:
        ledger = Ledger.load(self.config.account_path, self.sim.starting_balance)
        path = Path(self.config.account_path)
        if path.exists():
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                saved = {}
            self._pending_loaded = list(saved.get("pending_chain") or [])
        wanted = self.sim.starting_balance
        if ledger.starting_balance != wanted:
            # The configured balance (TRADING_CAPITAL / SIM_STARTING_BALANCE)
            # changed since this account was saved. A flat account restarts
            # at the new figure; one still holding tokens is left alone, and
            # says so, because its balance cannot be restated mid-window.
            if not ledger.positions() and not self._pending_loaded:
                ledger._note(self._clock(), "REBASE", "", wanted - ledger.usdc,
                             f"starting balance {ledger.starting_balance} -> {wanted}")
                ledger.starting_balance = wanted
                ledger.usdc = wanted
            else:
                self.errors.append(f"simulated account was started with {ledger.starting_balance} USDC, the config now "
                                   f"says {wanted}; it holds open positions, so the old balance is kept. Restart once "
                                   "they have closed, or start with --init")
        return ledger

    def recover(self, engine: Any) -> dict:
        """Bring a restarted simulation back to a consistent state.

        The paper venue's order book lives in memory, so nothing survives a
        restart on it: every order the saved engine state still believes is
        working is closed without a fill (the conservative reading of the
        time the process was down). Chain transactions that were in flight
        are re-queued. The ledger is then checked against the engine and, if
        the last tick's writes were cut off between the two files, brought in
        line with it, with an ADJUST journal line for each change.
        """
        self.attach(engine)
        closed = 0
        for market in engine.markets.values():
            for order in market.orders.values():
                if order.live or (order.exchange_id and not order.reconciled):
                    order.live = False
                    order.cancel_sent = True
                    order.reconciled = True
                    closed += 1
                    engine._log({"event": "cancel", "slug": market.slug, "order_id": order.order_id, "reason": "restart"})
        now = self._clock()
        requeued = 0
        with self._lock:
            for row in self._pending_loaded:
                payload = dict(row.get("payload") or {})
                if payload.get("kind") in CHAIN_KINDS and payload.get("slug"):
                    self._seq += 1
                    self._chain.append({"ticket": str(row.get("ticket") or f"sim-tx-{self._seq}"),
                                        "payload": payload, "ready_at": now, "fail": False})
                    requeued += 1
            self._pending_loaded = []
            self._advance(now, fast_forward=True)
            # Outcomes of the re-queued transactions belong to the last run;
            # the engine state on disk already reflects them.
            self._finished = [r for r in self._finished if not r.get("ok")]
        adjusted = 0
        from maker_bot.adapter import reconcile_positions

        corrected: set[str] = set()
        for gap in reconcile_positions(engine, self.ledger.positions()):
            market = engine.markets[gap.slug]
            if gap.slug not in corrected:
                corrected.add(gap.slug)
                self.ledger.set_position(gap.slug, market.up, market.down, ts=now, cash=market.cash,
                                         reason=f"restart: ledger {gap.outcome} {gap.venue} -> engine {gap.local}")
            engine._log({"event": "ledger_adjust", "slug": gap.slug, "outcome": gap.outcome,
                         "ledger": str(gap.venue), "engine": str(gap.local), "ts": int(now)})
            adjusted += 1
        self.save()
        return {"orders_closed": closed, "chain_requeued": requeued, "ledger_adjusted": adjusted}

    # --- the venue interface -------------------------------------------------

    def __call__(self, payload: dict) -> str:
        if self.config.live_enabled:  # belt and braces: the config is frozen
            raise AdapterMismatch("simulated adapter called in LIVE mode")
        kind = payload.get("kind")
        now = self._clock()
        with self._lock:
            if kind == "PLACE":
                return self._place(payload, now)
            if kind == "CANCEL":
                return self._cancel(payload, now)
            if kind in CHAIN_KINDS:
                return self._chain_submit(payload, now)
        raise OrderRejected("UNKNOWN_KIND", str(kind))

    def book(self, now: int) -> BookTop | None:
        self._follow(now)
        return self.market.top(now, wall=self._clock())

    def resolution(self, now: int) -> tuple[bool, str | None]:
        window = self.config.strategy.window_seconds
        return self.resolution_for(now - (now % window) - window)

    def resolution_for(self, start: int) -> tuple[bool, str | None]:
        """Who won one window. From `resolver` when given (tests); otherwise
        the Chainlink TWAP the market settles on: Up when the next window's
        open is at or above this window's open."""
        if start <= 0:
            return False, None
        known = self._resolved.get(start)
        if known is not None:
            return known
        result = self._resolver(start) if self._resolver is not None else self._chainlink_resolution(start)
        if result[0]:
            self._resolved[start] = result
            for old in [s for s in self._resolved if s < start - 200 * 300]:
                del self._resolved[old]
        return result

    def sync_fills(self, engine: Any, now: int) -> None:
        """Match the trades since the last tick against the resting asks, land
        due cancels and chain transactions, and settle the ledger."""
        self._engine = engine
        self._follow(now)
        wall = self._clock()
        window = self.config.strategy.window_seconds
        current = now - (now % window)
        with self._lock:
            # Trades first, cancels after: a print stamped before a cancel
            # lands must reach the order while it is still open.
            for slug in list(self._models):
                model = self._models[slug]
                model.sweep(wall)
                for p in self.market.drain_prints(slug):
                    model.on_print(p, quoting=model.window_start <= p.ts < model.window_start + window)
            self._advance(wall)
            self._land_cancels(wall)
            live_slug = f"{self.config.strategy.slug_prefix}-{current}"
            if live_slug not in self._models:
                self.market.drain_prints(live_slug)  # nothing rests there; keep the queue empty
            for slug in [s for s, m in self._models.items() if m.window_start < current - KEEP_MODEL_WINDOWS * window]:
                del self._models[slug]
            self._settle_resolved(engine, wall)
            self._count_uptime(engine, now, current, live_slug)

    def finished_transactions(self) -> list[dict]:
        with self._lock:
            self._advance(self._clock())
            out, self._finished = self._finished, []
            return out

    def wait_for_chain(self, timeout: float = 0.0) -> bool:
        """On shutdown the simulated chain confirms everything at once."""
        with self._lock:
            self._advance(self._clock(), fast_forward=True)
        return True

    def pending_chain_slugs(self) -> frozenset[str]:
        with self._lock:
            return frozenset(str(job["payload"].get("slug")) for job in self._chain)

    def collateral(self) -> Decimal:
        return self.ledger.usdc

    def positions(self) -> dict[str, dict[str, Decimal]]:
        with self._lock:
            return self.ledger.positions()

    def save(self) -> None:
        with self._lock:
            payload = self.ledger.to_json()
            payload["pending_chain"] = [{"ticket": job["ticket"], "payload": job["payload"]} for job in self._chain]
            text = json.dumps(payload, indent=2)
        path = Path(self.config.account_path)
        if text == getattr(self, "_saved_text", "") and path.exists():
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        scratch = path.with_name(path.name + ".tmp")
        scratch.write_text(text, encoding="utf-8")
        replace_file(scratch, path)
        self._saved_text = text

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            self._advance(self._clock(), fast_forward=True)
        self.save()
        if self._own_market:
            self.market.close()

    def health(self) -> dict:
        with self._lock:
            model = self._models.get(self._live_slug or "")
            latency = sum(self._latency_ms) / len(self._latency_ms) if self._latency_ms else None
            out = {
                "sim": True,
                "fill_model": "prints",
                "queue_ahead": str(self.sim.queue_ahead),
                "queue_mode": self.sim.queue_mode,
                "feed": None,
                "feed_events": 0,
                "chain_pending": len(self._chain),
                "rpc": False,
                "quoted_seconds": self._quoted_seconds,
                "open_seconds": self._open_seconds,
                "places": model.places if model is not None else 0,
                "window_fills": model.fills if model is not None else 0,
                "late_fills": model.late_fills if model is not None else 0,
                "sim_open_orders": len(self._tickets),
                "sim_rejects": self.rejects,
                "sim_fills": self.fills,
                "sim_late_fills": self.late_fills,
                "sim_latency_ms": round(latency, 1) if latency is not None else None,
                "sim_balance": str(self.ledger.usdc),
                "sim_duplicates_refused": self._guard.refused,
                "sim_error": self.errors[-1] if self.errors else None,
            }
        out.update(self.market.health())
        return out

    # --- terminal views ----------------------------------------------------------

    def open_orders(self) -> list[dict]:
        with self._lock:
            return [ticket.to_json() for ticket in self._tickets.values()]

    def order_history(self, count: int = 100) -> list[dict]:
        with self._lock:
            return [ticket.to_json() for ticket in list(self.history)[-count:]]

    def account(self) -> dict:
        with self._lock:
            return self.ledger.snapshot()

    # --- orders --------------------------------------------------------------------

    _live_slug: str | None = None

    def _follow(self, now: int) -> None:
        window = self.config.strategy.window_seconds
        current = now - (now % window)
        slug = f"{self.config.strategy.slug_prefix}-{current}"
        self._live_slug = slug
        self.market.follow(slug, current)
        if self.chainlink is not None:
            self.chainlink.follow(current)

    def _latency(self, base_ms: int) -> float:
        """Seconds of latency for one request: base * [1 - jitter, 1 + jitter]."""
        jitter = float(self.sim.latency_jitter)
        factor = 1.0 + (self._rng.random() * 2.0 - 1.0) * jitter if jitter > 0 else 1.0
        return max(0.0, base_ms * factor / 1000.0)

    def _model(self, slug: str) -> FillModel:
        model = self._models.get(slug)
        if model is None:
            if self._engine is None:
                raise OrderRejected("NOT_ATTACHED", "the simulated venue has no engine to fill")
            start = int(slug.rsplit("-", 1)[-1])
            model = FillModel(self._engine, slug, queue=self.sim.queue_ahead, window_start=start)
            model.on_fill = lambda record, late, _slug=slug: self._on_fill(_slug, record, late)
            self._models[slug] = model
        return model

    def _place(self, payload: dict, now: float) -> str:
        strategy = self.config.strategy
        slug = str(payload.get("slug") or "")
        outcome = str(payload.get("outcome") or "")
        client_id = str(payload.get("order_id") or "")
        post_only = bool(payload.get("post_only", True))
        book = self.market.market(slug)
        tick = (book.tick if book is not None and book.tick else None) or strategy.price_tick
        bid = self.market.bid(outcome, slug=slug, wall=now) if outcome in {"Up", "Down"} else None
        try:
            validate_payload(payload, tick=tick, min_size=strategy.min_order_size, bid=bid, allow_taker=True)
            self._guard.check(client_id, slug, outcome)
            price = Decimal(str(payload["price"]))
            size = Decimal(str(payload["size"]))
            held = self.ledger.balance(slug, outcome)
            committed = sum(
                (t.remaining for t in self._tickets.values()
                 if t.slug == slug and t.outcome == outcome and t.cancel_requested_at is None),
                ZERO,
            )
            if size > held - committed:
                raise OrderRejected("NOT_ENOUGH_BALANCE", f"{outcome} held {held}, in open sells {committed}, order {size}")
            if self.sim.reject_rate > 0 and self._rng.random() < float(self.sim.reject_rate):
                raise OrderRejected("SIMULATED_REJECT", "random venue rejection (SIM_REJECT_RATE)")
            marketable = (not post_only) and bid is not None and price <= bid
            if not marketable:
                model = self._model(slug)
        except OrderRejected as exc:
            self.rejects += 1
            self._seq += 1
            rejected = OrderTicket(client_id, f"sim-rej-{self._seq}", slug, outcome, str(payload.get("side") or ""),
                                   _dec(payload.get("price")), _dec(payload.get("size")),
                                   status=OrderStatus.REJECTED, sent_at=now, closed_at=now, reject_reason=str(exc),
                                   post_only=post_only)
            self._retire_ticket(rejected)
            raise
        self._seq += 1
        latency = self._latency(self.sim.place_latency_ms)
        self._latency_ms.append(latency * 1000.0)
        ticket = OrderTicket(client_id, f"sim-{self._seq}", slug, outcome, "SELL", price, size, sent_at=now,
                             post_only=post_only)
        if marketable:
            ticket.reference_price = bid
            self._takers.append((now + latency, ticket))
        else:
            ahead = None
            if self.sim.queue_mode == "book":
                displayed = self.market.size_at(outcome, "SELL", price, slug=slug)
                ahead = displayed if displayed is not None else self.sim.queue_ahead
            touch = book.book(outcome).best_ask if book is not None else None
            resting = model.register(client_id, outcome, price, now + latency, touch=touch, ahead=ahead)
            ticket.queue_ahead = resting.queue_ahead
            ticket.open_at = now + latency
        self._tickets[ticket.exchange_id] = ticket
        self._by_client[client_id] = ticket
        self._guard.opened(client_id, slug, outcome)
        self.placed += 1
        self._publish(ticket)
        return ticket.exchange_id

    def _cancel(self, payload: dict, now: float) -> str:
        validate_payload(payload)
        exchange_id = str(payload["exchange_id"])
        ticket = self._tickets.get(exchange_id)
        if ticket is None or ticket.cancel_requested_at is not None:
            # Already filled, already cancelled, or a cancel is on its way:
            # the venue has nothing more to do, and says so without an error.
            return exchange_id
        latency = self._latency(self.sim.cancel_latency_ms)
        ticket.cancel_requested_at = now
        ticket.status = OrderStatus.CANCEL_PENDING
        self._cancel_at[exchange_id] = now + latency
        model = self._models.get(ticket.slug)
        if model is not None:
            model.retire(ticket.client_id, now + latency)
        self._takers = [(at, t) for at, t in self._takers if t is not ticket]
        self._guard.cancelling(ticket.client_id)
        self._publish(ticket)
        return exchange_id

    def _on_fill(self, slug: str, record: FillRecord, late: bool) -> None:
        """A maker fill the fill model has just applied to the engine."""
        fee = record.size * record.price * self.sim.maker_fee_bps / BPS
        self._settle_fill(slug, record.order_id, record.outcome, record.size, record.price, fee, float(record.ts), late)

    def _settle_fill(self, slug: str, client_id: str, outcome: str, size: Decimal, price: Decimal, fee: Decimal,
                     ts: float, late: bool) -> None:
        self.fills += 1
        if late:
            self.late_fills += 1
        try:
            self.ledger.sell(slug, outcome, size, price, fee, ts)
        except LedgerError as exc:
            # The engine has booked a sale the ledger cannot settle. That is a
            # drift between the two books; reconciliation will halt on it.
            self._error(f"ledger refused a fill on {slug} {outcome}: {exc}")
        ticket = self._by_client.get(client_id)
        if ticket is None:
            return
        if ticket.terminal:
            # A trade that reached us after the order was already closed (a
            # backfilled print). Money is booked above; correct the record.
            ticket.add_fill(size, price, fee, ts)
            self._log_ticket(ticket)
            self._publish(ticket)
            return
        ticket.add_fill(size, price, fee, ts)
        if ticket.remaining <= Decimal("0.000001"):
            ticket.status = OrderStatus.FILLED
            ticket.closed_at = ts
            self._tickets.pop(ticket.exchange_id, None)
            self._cancel_at.pop(ticket.exchange_id, None)
            self._guard.closed(client_id)
            self._retire_ticket(ticket)
        else:
            if ticket.status in {OrderStatus.PENDING_NEW, OrderStatus.OPEN}:
                ticket.status = OrderStatus.PARTIALLY_FILLED
            self._publish(ticket)

    def _run_taker(self, ticket: OrderTicket, wall: float) -> None:
        """A marketable sell arrives: walk the real bids down to its limit."""
        engine = self._engine
        if engine is None:
            return
        remaining = ticket.size
        for bid_price, bid_size in self.market.bids(ticket.outcome, slug=ticket.slug):
            if remaining <= 0 or bid_price < ticket.price:
                break
            take = min(remaining, bid_size)
            if take <= 0:
                continue
            fee = take * bid_price * self.sim.taker_fee_bps / BPS
            engine.apply_fill(ticket.client_id, take, bid_price, ts=int(wall))
            self._settle_fill(ticket.slug, ticket.client_id, ticket.outcome, take, bid_price, fee, wall, False)
            remaining -= take
        if remaining > 0 and ticket.exchange_id in self._tickets:
            # What the book could not take rests at the limit, first in line
            # at a level it has just created.
            model = self._model(ticket.slug)
            model.register(ticket.client_id, ticket.outcome, ticket.price, wall, ahead=ZERO)
            ticket.open_at = wall
            ticket.queue_ahead = ZERO
            if ticket.status is OrderStatus.PENDING_NEW:
                ticket.status = OrderStatus.OPEN
            self._publish(ticket)

    def _advance(self, wall: float, *, fast_forward: bool = False) -> None:
        """Everything that happens on the venue with the passing of time."""
        # Marketable orders that have arrived.
        due = [(at, t) for at, t in self._takers if fast_forward or at <= wall]
        if due:
            self._takers = [(at, t) for at, t in self._takers if not (fast_forward or at <= wall)]
            for _at, ticket in due:
                try:
                    self._run_taker(ticket, wall)
                except Exception as exc:
                    self._error(f"taker order {ticket.client_id}: {type(exc).__name__}: {exc}")
                    if self._tickets.pop(ticket.exchange_id, None) is not None:
                        ticket.status = OrderStatus.REJECTED if ticket.filled == 0 else OrderStatus.CANCELLED
                        ticket.reject_reason = f"{type(exc).__name__}: {exc}"[:160]
                        ticket.closed_at = wall
                        self._guard.closed(ticket.client_id)
                        self._retire_ticket(ticket)
        # Orders that have started resting.
        for ticket in self._tickets.values():
            if ticket.status is OrderStatus.PENDING_NEW and ticket.open_at is not None and (fast_forward or ticket.open_at <= wall):
                ticket.status = OrderStatus.OPEN
                self._publish(ticket)
        if fast_forward:
            self._land_cancels(wall, fast_forward=True)
        # Chain transactions, strictly in the order they were sent.
        while self._chain and (fast_forward or self._chain[0]["ready_at"] <= wall):
            self._finished.append(self._confirm(self._chain.pop(0), wall))

    def _land_cancels(self, wall: float, *, fast_forward: bool = False) -> None:
        """Cancels that have landed. The engine is told the venue confirmed
        it, which releases the inventory the order was holding."""
        for exchange_id, lands_at in list(self._cancel_at.items()):
            if not fast_forward and lands_at > wall:
                continue
            del self._cancel_at[exchange_id]
            ticket = self._tickets.pop(exchange_id, None)
            if ticket is None:
                continue
            ticket.status = OrderStatus.CANCELLED
            ticket.closed_at = max(lands_at, ticket.cancel_requested_at or lands_at)
            self.cancelled += 1
            self._guard.closed(ticket.client_id)
            order = self._engine_order(ticket)
            if order is not None:
                order.live = False
                order.cancel_sent = True
                order.reconciled = True
            self._retire_ticket(ticket)

    def _engine_order(self, ticket: OrderTicket):
        if self._engine is None:
            return None
        market = self._engine.markets.get(ticket.slug)
        return market.orders.get(ticket.client_id) if market is not None else None

    def _retire_ticket(self, ticket: OrderTicket) -> None:
        """Move a ticket to history, publish its last state, and log it."""
        self.history.append(ticket)
        self._publish(ticket)
        if len(self._by_client) > 6000:
            # Tickets are kept by client id so a late print can still be
            # settled against a cancelled order; the oldest finished ones go.
            for old in list(self._by_client)[:2000]:
                if self._by_client[old].terminal:
                    del self._by_client[old]
        self._log_ticket(ticket)

    def _log_ticket(self, ticket: OrderTicket) -> None:
        try:
            path = Path(self.config.orders_log_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(ticket.to_json()) + "\n")
        except OSError as exc:
            self._error(f"orders log: {exc}")

    def _publish(self, ticket: OrderTicket) -> None:
        if self.bus is not None:
            self.bus.publish({"event": "order_update", "ts": self._clock(), "slug": ticket.slug, **ticket.to_json()})

    def _error(self, message: str) -> None:
        self.errors.append(message[:240])
        if self.bus is not None:
            self.bus.publish({"event": "adapter_error", "ts": self._clock(), "slug": "", "error": message[:240]})

    # --- chain ---------------------------------------------------------------------

    def _chain_submit(self, payload: dict, now: float) -> str:
        validate_payload(payload)
        kind = payload["kind"]
        slug = str(payload["slug"])
        size = _dec(payload.get("size"))
        # What the relayer would refuse at once is refused at once.
        if kind == "SPLIT":
            queued = sum((_dec(job["payload"].get("size")) for job in self._chain if job["payload"]["kind"] == "SPLIT"), ZERO)
            if self.ledger.usdc - queued < size:
                raise OrderRejected("NOT_ENOUGH_COLLATERAL", f"balance {self.ledger.usdc - queued}, split {size}")
        self._seq += 1
        ticket = f"sim-tx-{self._seq}"
        fail = self.sim.chain_fail_rate > 0 and self._rng.random() < float(self.sim.chain_fail_rate)
        self._chain.append({"ticket": ticket, "payload": dict(payload),
                            "ready_at": now + float(self.sim.chain_latency_seconds), "fail": fail})
        return ticket

    def _confirm(self, job: dict, wall: float) -> dict:
        payload = job["payload"]
        kind, slug = payload["kind"], str(payload["slug"])
        result = {"ticket": job["ticket"], "payload": payload}
        if slug in self._chain_failed:
            return {**result, "ok": False, "error": "skipped: an earlier transaction on this market failed"}
        if job.get("fail"):
            self._chain_failed.add(slug)
            return {**result, "ok": False, "error": "simulated relayer failure (SIM_CHAIN_FAIL_RATE)"}
        try:
            if kind == "SPLIT":
                self.ledger.split(slug, _dec(payload.get("size")), wall)
            elif kind == "MERGE":
                self.ledger.merge(slug, _dec(payload.get("size")), wall)
            elif kind == "REDEEM":
                winner = str(payload.get("winner") or "")
                if winner in {"Up", "Down"}:
                    self.ledger.redeem(slug, winner, wall)
        except LedgerError as exc:
            self._chain_failed.add(slug)
            return {**result, "ok": False, "error": f"reverted: {exc}"}
        return {**result, "ok": True, "hash": f"0xsim{job['ticket'].rsplit('-', 1)[-1].rjust(8, '0')}"}

    def _settle_resolved(self, engine: Any, wall: float) -> None:
        """A closed window's leftover tokens are worth nothing once it has
        resolved (the winner was redeemed, or merged flat). Burn them so the
        account does not carry dead positions forever."""
        from maker_bot.models import Phase

        pending = {str(job["payload"].get("slug")) for job in self._chain}
        for slug in list(self.ledger.tokens):
            market = engine.markets.get(slug)
            if slug in pending:
                continue
            if market is None or market.phase is Phase.CLOSED:
                winner = market.winner if market is not None else None
                if winner in {"Up", "Down"} and self.ledger.balance(slug, winner) > 0:
                    # Dust under the engine's redeem threshold: the chain
                    # would still pay it.
                    self.ledger.redeem(slug, winner, wall)
                else:
                    reason = ("resolved: leftover tokens are worthless" if market is not None
                              else "no engine market holds these tokens: dropped")
                    self.ledger.set_position(slug, ZERO, ZERO, ts=wall, reason=reason)

    def _count_uptime(self, engine: Any, now: int, current: int, live_slug: str) -> None:
        if self._quoted_window != current:
            self._quoted_window = current
            self._quoted_seconds = self._open_seconds = 0
        self._open_seconds += 1
        market = engine.markets.get(live_slug)
        if market is not None and any(o.live for o in market.orders.values()):
            self._quoted_seconds += 1

    # --- resolution ------------------------------------------------------------------

    def _chainlink_resolution(self, start: int) -> tuple[bool, str | None]:
        window = self.config.strategy.window_seconds
        wall = self._clock()
        if self.chainlink is None or wall < start + window + ORACLE_LAG_SECONDS:
            return False, None
        beat = self.chainlink.price_for(start)
        end = self.chainlink.price_for(start + window)
        if beat is None or end is None:
            # A window from before this process started: ask for its open and
            # the next one's in the background; the loop never waits on HTTP.
            asked = self._resolve_asked.get(start, 0.0)
            if wall - asked >= RESOLVE_RETRY_SECONDS:
                self._resolve_asked[start] = wall
                self._resolve_jobs.put(start)
                if self._resolve_thread is None:
                    self._resolve_thread = threading.Thread(target=self._resolve_worker, name="sim-resolution",
                                                            daemon=True)
                    self._resolve_thread.start()
            return False, None
        return True, "Up" if end >= beat else "Down"

    def _resolve_worker(self) -> None:
        from maker_bot.spot import fetch_open

        window = self.config.strategy.window_seconds
        while not self._stop.is_set():
            try:
                start = self._resolve_jobs.get(timeout=1.0)
            except queue.Empty:
                continue
            for w in (start, start + window):
                if self.chainlink.price_for(w) is None:
                    price, final = fetch_open(w)
                    self.chainlink.remember(w, price, final=final)


def _dec(value: object) -> Decimal:
    try:
        return Decimal(str(value)) if value not in (None, "") else ZERO
    except ArithmeticError:
        return ZERO
