"""Live execution adapter: the Polymarket venue, behind the checks a real
account needs.

`gateway.PolymarketVenue` already signs orders, runs relayer transactions and
syncs fills. This adapter wraps it and adds what the paper venue gives the
simulation for free, so the two modes fail the same way:

* **Explicit activation.** It cannot be constructed unless all three live
  gates are set (`TRADING_MODE=LIVE`, `LIVE_TRADING_CONFIRM=YES`,
  `POLYMARKET_PRIVATE_KEY`), and every send re-checks them.
* **Order validation.** The same `validate_payload` the simulated venue runs:
  kind, market, tick, size bounds, sell-only, post-only against the last bid.
* **Duplicate protection.** One send per client order id and one working ask
  per market side (`DuplicateGuard`).
* **Rate limits.** A local token bucket keeps order placement under the
  venue's limit, and a 429 opens a back-off window during which nothing new
  is placed. Cancels are never held back.
* **Balance checks.** A split larger than the collateral last read is refused
  locally instead of being sent to revert.
* **Position reconciliation.** On-chain token balances (ERC-1155 `balanceOf`
  on the CTF contract) are read in the background and compared with the
  engine by the loop.
* **Restart recovery.** `recover` cancels every order still resting on this
  bot's markets from a previous process, known or orphaned, before the loop
  places anything.

Nothing in this file has sent a real order. It is exercised against fake
clients in the tests and against the real account only when an operator arms
live mode.
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from decimal import Decimal
from typing import Any, Callable

from maker_bot.adapter import (
    CHAIN_KINDS,
    AdapterMismatch,
    Backoff,
    DuplicateGuard,
    OrderRejected,
    RateLimited,
    TokenBucket,
    is_rate_limit_error,
    validate_payload,
)
from maker_bot.config import AppConfig, TradingMode
from maker_bot.live import _redact, assert_live_allowed
from maker_bot.models import BookTop, Phase

ZERO = Decimal("0")
ONE = Decimal("1")
# Polymarket's CLOB allows far more than this; the strategy needs about two
# orders a second. The bucket exists so a bug cannot hammer the venue.
ORDER_RATE_PER_SECOND = 8.0
ORDER_BURST = 16.0
# Collateral older than this is not trusted for the local split check.
COLLATERAL_MAX_AGE_SECONDS = 90.0
ACCOUNT_REFRESH_SECONDS = 20.0
# An order whose send failed may still have reached the exchange. The open
# orders are listed this long after such a failure, and on this cadence anyway.
ORPHAN_SWEEP_DELAY_SECONDS = 2.0
ORPHAN_SWEEP_EVERY_SECONDS = 120.0
ORPHAN_SWEEP_RETRY_SECONDS = 5.0
# The exchange cancels every open order of the key ten seconds after the last heartbeat.
HEARTBEAT_SECONDS = 4.0
CTF_ADDRESS = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
# Polymarket V2 position manager. btc-updown-5m markets are "v2": a split
# mints the outcome shares here (ERC-1155, same balanceOf), and the legacy CTF
# contract above never holds them.
POSITION_MANAGER = "0x006F54F7f9A22e0000CC2AB60031000000ae9fEF"
_SEL_BALANCE_OF = "00fdd58e"  # balanceOf(address,uint256)
BASE_UNITS = Decimal("1000000")


class LiveExecutionAdapter:
    """`PolymarketVenue` plus validation, limits, account reads and recovery."""

    simulated = False
    mode = TradingMode.LIVE

    def __init__(
        self,
        config: AppConfig,
        venue: Any,
        *,
        bus: Any = None,
        clock: Callable[[], float] = time.monotonic,
        collateral_reader: Callable[[], Decimal] | None = None,
        balance_reader: Callable[[str], Decimal] | None = None,
        monitor: bool = True,
        market: Any = None,
        heartbeat: bool | None = None,
    ) -> None:
        if not config.live_enabled:
            raise AdapterMismatch("the live adapter refuses to start while TRADING_MODE is not LIVE")
        assert_live_allowed(config)
        self.config = config
        self.venue = venue
        self.bus = bus
        # The same real-time market feed the simulation quotes from. When it
        # is fresh the book comes from it; otherwise from the venue's REST read.
        self.market = market
        self._clock = clock
        self._bucket = TokenBucket(ORDER_RATE_PER_SECOND, ORDER_BURST, clock)
        self._backoff = Backoff(clock=clock)
        self._guard = DuplicateGuard()
        self._lock = threading.RLock()
        self._engine: Any = None
        self._last_top: BookTop | None = None
        self._collateral: tuple[Decimal, float] | None = None
        self._positions: tuple[dict[str, dict[str, Decimal]], float] | None = None
        self._chain_generation = 0
        self._collateral_reader = collateral_reader or self._read_collateral
        self._balance_reader = balance_reader or (self._read_token_balance if config.polygon_rpc and config.funder else None)
        self._stop = threading.Event()
        self._monitor: threading.Thread | None = None
        self.rejects = 0
        self.rate_limited = 0
        self.errors: deque[str] = deque(maxlen=50)
        self.account_error: str | None = None
        self._sweep_due: float | None = clock() + ORPHAN_SWEEP_EVERY_SECONDS
        self.orphans_cancelled = 0
        self.sweep_error: str | None = None
        # Opt-in dead-man switch (ORDER_HEARTBEAT=YES): if this process dies,
        # the exchange cancels the orders it left behind. It covers every open
        # order of the API key, in any process, and cannot be switched off
        # again short of stopping the sends, so it is never on by default.
        if heartbeat is None:
            heartbeat = os.environ.get("ORDER_HEARTBEAT", "").strip().upper() in {"1", "YES", "TRUE", "ON"}
        self.heartbeat = bool(heartbeat)
        self.heartbeat_at: float | None = None
        self.heartbeat_error: str | None = None
        self._heartbeat_thread: threading.Thread | None = None
        if self.heartbeat:
            self._heartbeat_thread = threading.Thread(target=self._heartbeat_loop, name="live-heartbeat", daemon=True)
            self._heartbeat_thread.start()
        if monitor:
            self._monitor = threading.Thread(target=self._monitor_loop, name="live-account", daemon=True)
            self._monitor.start()

    @classmethod
    def from_env(cls, config: AppConfig, *, bus: Any = None, market: Any = None) -> "LiveExecutionAdapter":
        """Build the signing venue from the environment. Refused without the live gates."""
        assert_live_allowed(config)
        from maker_bot.gateway import PolymarketVenue

        return cls(config, PolymarketVenue.from_env(config), bus=bus, market=market)

    def attach(self, engine: Any) -> None:
        self._engine = engine

    # --- the venue interface -------------------------------------------------

    def __call__(self, payload: dict) -> str:
        assert_live_allowed(self.config)
        kind = payload.get("kind")
        if kind == "CANCEL":
            # Never throttled and never blocked by a back-off: pulling an
            # order is the one thing that must always go out.
            validate_payload(payload)
            result = self.venue(payload)
            self._guard.cancelling(str(payload.get("order_id") or ""))
            return result
        if kind == "PLACE":
            return self._place(payload)
        if kind in CHAIN_KINDS:
            return self._chain(payload)
        raise OrderRejected("UNKNOWN_KIND", str(kind))

    def _place(self, payload: dict) -> str:
        strategy = self.config.strategy
        outcome = str(payload.get("outcome") or "")
        client_id = str(payload.get("order_id") or "")
        slug = str(payload.get("slug") or "")
        top = self._last_top
        tick = (top.tick if top is not None and top.tick else None) or strategy.price_tick
        bid = None
        if top is not None:
            bid = top.bid if outcome == "Up" else (ONE - top.ask if top.ask is not None else None)
        if self.market is not None:
            # The tick priced this ask off the book as it was at the start of
            # the tick. Check it against the live websocket bid as it is now,
            # so an ask the market has since reached is not sent only for the
            # venue to refuse it as crossing.
            try:
                fresh = self.market.bid(outcome, slug=slug)
            except Exception:
                fresh = None
            if fresh is not None and (bid is None or fresh > bid):
                bid = fresh
        try:
            validate_payload(payload, tick=tick, min_size=strategy.min_order_size,
                             max_size=self.config.risk.max_order_size, bid=bid)
            self._guard.check(client_id, slug, outcome)
        except OrderRejected:
            self.rejects += 1
            raise
        if self._backoff.blocked():
            self.rate_limited += 1
            raise RateLimited(f"backing off for another {self._backoff.remaining():.1f} s after a venue rate limit")
        if not self._bucket.take():
            self.rate_limited += 1
            raise RateLimited("local order rate limit reached; the next tick re-quotes")
        try:
            exchange_id = self.venue(payload)
        except Exception as exc:
            if is_rate_limit_error(exc):
                hold = self._backoff.failure(getattr(exc, "retry_after", None))
                self._note(f"venue rate limit: holding new orders {hold:.1f} s")
            self.rejects += 1
            # A failed send is not proof the order is absent: a timeout can
            # follow an accepted order. Look for it shortly.
            self._sweep_due = min(self._sweep_due or float("inf"), self._clock() + ORPHAN_SWEEP_DELAY_SECONDS)
            raise
        self._backoff.success()
        self._guard.opened(client_id, slug, outcome)
        return exchange_id

    def _chain(self, payload: dict) -> str:
        validate_payload(payload)
        if payload["kind"] == "SPLIT":
            size = Decimal(str(payload["size"]))
            known = self.collateral(max_age=COLLATERAL_MAX_AGE_SECONDS)
            if known is not None and known < size:
                raise OrderRejected("NOT_ENOUGH_COLLATERAL", f"collateral {known} USDC, split {size}")
            with self._lock:
                if self._collateral is not None:
                    # Count the mint against the cached figure until the next
                    # read, so two mints cannot both pass on one balance.
                    self._collateral = (self._collateral[0] - size, self._collateral[1])
        result = self.venue(payload)
        self._invalidate_positions()
        return result

    def _invalidate_positions(self) -> None:
        """Balances read before a chain transaction say nothing about after it."""
        with self._lock:
            self._positions = None
            self._chain_generation += 1

    def book(self, now: int) -> BookTop | None:
        top = None
        if self.market is not None:
            window = self.config.strategy.window_seconds
            current = now - (now % window)
            self.market.follow(f"{self.config.strategy.slug_prefix}-{current}", current)
            top = self.market.top(now)
        if top is None:
            top = self.venue.book(now)
        self._last_top = top
        return top

    def resolution(self, now: int) -> tuple[bool, str | None]:
        return self.venue.resolution(now)

    def resolution_for(self, start: int) -> tuple[bool, str | None]:
        return self.venue.resolution_for(start)

    def sync_fills(self, engine: Any, now: int) -> None:
        self._engine = engine
        self.venue.sync_fills(engine, now)
        if self._sweep_due is not None and self._clock() >= self._sweep_due:
            self.sweep_orphans(engine)
        # Release a market side once its order is no longer working.
        for (slug, _outcome), client_id in self._guard.working().items():
            market = engine.markets.get(slug)
            order = market.orders.get(client_id) if market is not None else None
            if order is None or not order.live:
                self._guard.closed(client_id)

    def finished_transactions(self) -> list[dict]:
        finished = getattr(self.venue, "finished_transactions", None)
        done = finished() if finished is not None else []
        if done:
            self._invalidate_positions()
        return done

    def wait_for_chain(self, timeout: float = 30.0) -> bool:
        waiter = getattr(self.venue, "wait_for_chain", None)
        return waiter(timeout) if waiter is not None else True

    def pending_chain_slugs(self) -> frozenset[str]:
        chain = getattr(self.venue, "chain", None)
        pending = getattr(chain, "_pending", None)
        if not pending:
            return frozenset()
        lock = getattr(chain, "_lock", None)
        if lock is None:
            return frozenset(str(p.get("slug")) for p in list(pending.values()))
        with lock:
            return frozenset(str(p.get("slug")) for p in pending.values())

    # --- orders this process does not know about ------------------------------

    def _our_tokens(self, engine: Any) -> set[str]:
        tokens: set[str] = set()
        for market in engine.markets.values():
            if not market.split_submitted or market.phase is Phase.CLOSED:
                continue
            try:
                legs = self.venue._legs(market.slug)
                tokens.update({str(legs.up), str(legs.down)})
            except Exception:
                pass
        return tokens

    def sweep_orphans(self, engine: Any) -> int:
        """Cancel every order resting on our markets that the engine has no
        record of. Called on the loop thread, before anything is placed this
        tick, so every acknowledged order already carries its exchange id.

        Such an order exists when a send failed on our side after the
        exchange accepted it. Nothing reprices it and its fills would never
        be booked, so it is removed as soon as it is seen."""
        now = self._clock()
        known = {order.exchange_id for market in engine.markets.values() for order in market.orders.values()
                 if order.exchange_id}
        tokens = self._our_tokens(engine)
        try:
            resting = list(_items(self.venue.client.list_open_orders()))
        except Exception as exc:
            self.sweep_error = _redact(f"list_open_orders: {type(exc).__name__}: {exc}")[:200]
            self._sweep_due = now + ORPHAN_SWEEP_RETRY_SECONDS
            return 0
        self.sweep_error = None
        self._sweep_due = now + ORPHAN_SWEEP_EVERY_SECONDS
        cancelled = 0
        for remote in resting:
            remote_id = str(getattr(remote, "id", "") or "")
            if not remote_id or remote_id in known or str(getattr(remote, "asset_id", "")) not in tokens:
                continue
            try:
                self.venue.client.cancel_order(order_id=remote_id)
                cancelled += 1
                self.orphans_cancelled += 1
                engine._log({"event": "orphan_cancel", "slug": "", "exchange_id": remote_id,
                             "price": str(getattr(remote, "price", "")), "size": str(getattr(remote, "original_size", ""))})
                self._note(f"cancelled an order the engine had no record of: {remote_id}")
            except Exception as exc:
                self.sweep_error = _redact(f"cancel {remote_id}: {type(exc).__name__}: {exc}")[:200]
                self._sweep_due = now + ORPHAN_SWEEP_RETRY_SECONDS
        return cancelled

    def cancel_resting(self) -> int:
        """On the way out: cancel everything still open on our markets, known
        or not, and say so if any of it could not be confirmed."""
        engine = self._engine
        if engine is None:
            return 0
        tokens = self._our_tokens(engine)
        if not tokens:
            return 0
        cancelled = 0
        try:
            for remote in list(_items(self.venue.client.list_open_orders())):
                if str(getattr(remote, "asset_id", "")) in tokens:
                    self.venue.client.cancel_order(order_id=str(getattr(remote, "id", "")))
                    cancelled += 1
        except Exception as exc:
            self._note(f"shutdown: could not confirm every order is cancelled: {_redact(str(exc))}")
        return cancelled

    def _heartbeat_loop(self) -> None:
        heartbeat_id = ""
        while not self._stop.is_set():
            try:
                ack = self.venue.client.send_order_heartbeat(heartbeat_id=heartbeat_id)
                heartbeat_id = str(getattr(ack, "heartbeat_id", "") or "")
                self.heartbeat_at = self._clock()
                self.heartbeat_error = None
            except Exception as exc:
                expected = getattr(exc, "heartbeat_id", None)
                if type(exc).__name__ == "OrderHeartbeatMismatchError" and isinstance(expected, str) and expected != heartbeat_id:
                    heartbeat_id = expected  # the exchange names the id it wants; send again at once
                    if not self._stop.wait(0.2):
                        continue
                message = _redact(f"heartbeat: {type(exc).__name__}: {exc}")[:200]
                if message != self.heartbeat_error:
                    self._note(message + " (the exchange cancels all orders after 10 s without one)")
                self.heartbeat_error = message
            self._stop.wait(HEARTBEAT_SECONDS)

    def close(self) -> None:
        if not self._stop.is_set():
            try:
                self.cancel_resting()
            except Exception:
                pass
        self._stop.set()
        closer = getattr(self.venue, "close", None)
        if closer is not None:
            closer()

    def health(self) -> dict:
        base = self.venue.health() if hasattr(self.venue, "health") else {}
        with self._lock:
            collateral = self._collateral
            positions = self._positions
        now = self._clock()
        return {
            **base,
            "sim": False,
            "live_rejects": self.rejects,
            "live_rate_limited": self.rate_limited,
            "live_backoff_s": round(self._backoff.remaining(), 1),
            "live_duplicates_refused": self._guard.refused,
            "collateral": str(collateral[0]) if collateral is not None else None,
            "collateral_age_s": round(now - collateral[1], 1) if collateral is not None else None,
            "positions_age_s": round(now - positions[1], 1) if positions is not None else None,
            "account_error": self.account_error,
            "orphans_cancelled": self.orphans_cancelled,
            "sweep_error": self.sweep_error,
            "heartbeat": self.heartbeat,
            "heartbeat_age_s": round(now - self.heartbeat_at, 1) if self.heartbeat_at is not None else None,
            "heartbeat_error": self.heartbeat_error,
        }

    # --- account ---------------------------------------------------------------

    def collateral(self, max_age: float | None = None) -> Decimal | None:
        """USDC last read for the funder, or None when it is unknown or older than `max_age`."""
        with self._lock:
            cached = self._collateral
        if cached is None:
            return None
        if max_age is not None and self._clock() - cached[1] > max_age:
            return None
        return cached[0]

    def positions(self) -> dict[str, dict[str, Decimal]] | None:
        """On-chain token balances per market, or None when they cannot be
        read (no RPC) or have not been read since the last chain transaction."""
        with self._lock:
            cached = self._positions
        if cached is None or self._clock() - cached[1] > 3 * ACCOUNT_REFRESH_SECONDS:
            return None
        return cached[0]

    def refresh_account(self) -> None:
        """One read of collateral and of the token balances of every open market."""
        try:
            value = self._collateral_reader()
            with self._lock:
                self._collateral = (Decimal(str(value)), self._clock())
            self.account_error = None
        except Exception as exc:
            self.account_error = _redact(f"collateral: {type(exc).__name__}: {exc}")[:200]
        engine = self._engine
        if engine is None or self._balance_reader is None:
            return
        open_phases = {Phase.QUOTING, Phase.FLATTEN_PENDING, Phase.REDEEM_PENDING}
        held: dict[str, dict[str, Decimal]] = {}
        with self._lock:
            generation = self._chain_generation
        read_at = self._clock()
        try:
            for market in list(engine.markets.values()):
                if not market.split_submitted or (market.phase not in open_phases and not engine.recoverable(market)):
                    continue
                legs = self.venue._legs(market.slug)
                held[market.slug] = {"Up": self._balance_reader(legs.up), "Down": self._balance_reader(legs.down)}
            with self._lock:
                if generation == self._chain_generation:  # no chain transaction moved under the read
                    self._positions = (held, read_at)
        except Exception as exc:
            self.account_error = _redact(f"positions: {type(exc).__name__}: {exc}")[:200]

    def _monitor_loop(self) -> None:
        while not self._stop.is_set():
            self.refresh_account()
            self._stop.wait(ACCOUNT_REFRESH_SECONDS)

    def _read_collateral(self) -> Decimal:
        balance = self.venue.client.get_balance_allowance(asset_type="COLLATERAL")
        raw = getattr(balance, "balance", balance)
        return Decimal(str(raw or "0")) / BASE_UNITS

    def _read_token_balance(self, token_id: str) -> Decimal:
        owner = self.config.funder[2:] if self.config.funder.startswith("0x") else self.config.funder
        data = _SEL_BALANCE_OF + owner.lower().rjust(64, "0") + hex(int(token_id))[2:].rjust(64, "0")
        from maker_bot.chain import RpcError, eth_call

        # A token lives in exactly one of the two contracts, depending on the
        # market's version, so the holding is the sum. The V2 read is the one
        # that matters today; an error there must not be read as "zero".
        result = eth_call(self.config.polygon_rpc, POSITION_MANAGER, data) or "0x0"
        units = int(result, 16) if result not in ("0x", "") else 0
        try:
            legacy = eth_call(self.config.polygon_rpc, CTF_ADDRESS, data) or "0x0"
            units += int(legacy, 16) if legacy not in ("0x", "") else 0
        except RpcError:
            pass
        return Decimal(units) / BASE_UNITS

    # --- recovery ----------------------------------------------------------------

    def recover(self, engine: Any) -> dict:
        """Make a restarted live process safe before its first tick.

        Any order from the previous process may have been resting, unpriced,
        for as long as the process was down. Every open order on a market
        this bot still holds is cancelled: the ones the saved state knows,
        and any orphan that reached the venue without being recorded. Orders
        on other markets are not this bot's and are left alone. Local orders
        are marked dead; `sync_fills` then books whatever filled while the
        process was away, before anything new is quoted.
        """
        self.attach(engine)
        known: dict[str, Any] = {}
        tokens: set[str] = set()
        for market in engine.markets.values():
            if not market.split_submitted or market.phase is Phase.CLOSED:
                continue
            try:
                legs = self.venue._legs(market.slug)
                tokens.update({legs.up, legs.down})
            except Exception as exc:
                self._note(f"recover: no token ids for {market.slug}: {_redact(str(exc))}")
            for order in market.orders.values():
                if order.exchange_id:
                    known[order.exchange_id] = order
        cancelled = orphans = unsent = 0
        failed: list[str] = []
        listed = True
        uncancelled: set[str] = set()
        try:
            resting = list(_items(self.venue.client.list_open_orders()))
        except Exception as exc:
            resting = []
            listed = False
            failed.append(_redact(f"list_open_orders: {type(exc).__name__}: {exc}"))
        for remote in resting:
            remote_id = str(getattr(remote, "id", "") or "")
            mine = remote_id in known
            if not mine and str(getattr(remote, "asset_id", "")) not in tokens:
                continue
            try:
                self.venue.client.cancel_order(order_id=remote_id)
                cancelled += 1
                orphans += 0 if mine else 1
                engine._log({"event": "recover_cancel", "slug": "", "exchange_id": remote_id, "orphan": not mine})
            except Exception as exc:
                uncancelled.add(remote_id)
                failed.append(_redact(f"cancel {remote_id}: {type(exc).__name__}: {exc}"))
        for market in engine.markets.values():
            for order in market.orders.values():
                if not order.live:
                    continue
                if order.exchange_id and (not listed or order.exchange_id in uncancelled):
                    # It may still be resting and its cancel did not go
                    # through. Leave it live: the report carries the error
                    # (arming is refused on it) and the loop's own cancel
                    # path keeps trying.
                    continue
                order.live = False
                if order.exchange_id:
                    # The cancel above (or the venue) has dealt with it;
                    # sync_fills reads its final matched size.
                    order.cancel_sent = True
                else:
                    # Decided but never acknowledged. If it did reach the
                    # venue it was an orphan and has just been cancelled.
                    order.cancel_sent = True
                    order.reconciled = True
                    unsent += 1
                engine._log({"event": "cancel", "slug": market.slug, "order_id": order.order_id, "reason": "restart"})
        self.refresh_account()
        report = {"orders_cancelled": cancelled, "orphans": orphans, "unsent_dropped": unsent, "errors": failed}
        engine._log({"event": "recover", "slug": "", **report})
        return report

    def _note(self, message: str) -> None:
        self.errors.append(message[:240])
        if self.bus is not None:
            self.bus.publish({"event": "adapter_error", "ts": time.time(), "slug": "", "error": message[:240]})


def _items(paginator: Any):
    """Every item of an SDK paginator (pages of `.items`) or of a plain iterable."""
    for page in paginator:
        items = getattr(page, "items", None)
        if items is None:
            yield page
        else:
            yield from items
