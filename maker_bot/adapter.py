"""The execution boundary shared by simulation and live trading.

Everything above this line is the same code in both modes: the strategy
(`strategy.py`), pricing (`execution.py`), the risk gate (`risk.py`), the
per-market state machine and order lifecycle (`portfolio.py`), and the loop
that drives them (`loop.py`). Everything below it is one of two adapters:

    SimulatedExecutionAdapter (simadapter.py)   real market data, paper venue
    LiveExecutionAdapter      (liveadapter.py)  the Polymarket CLOB and relayer

The loop hands an adapter the payloads the risk gate accepted (PLACE, CANCEL,
SPLIT, MERGE, REDEEM) and asks it for the book, the oracle, and fills. An
adapter never decides anything about the strategy.

Separation is enforced, not assumed:

* an adapter declares `simulated` True or False and its `mode`;
* `assert_adapter_allowed` refuses to run a loop whose adapter does not match
  `TRADING_MODE`, so a simulated run cannot be handed a signing adapter and a
  live run cannot be handed a paper one;
* the live adapter cannot be constructed without the three live gates, and
  the simulated adapter cannot be constructed while `TRADING_MODE=LIVE`;
* the simulated adapter has no signing client and imports none.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Protocol, runtime_checkable

from maker_bot.config import AppConfig, TradingMode
from maker_bot.models import BookTop, OrderStatus

KINDS = frozenset({"PLACE", "CANCEL", "SPLIT", "MERGE", "REDEEM"})
CHAIN_KINDS = frozenset({"SPLIT", "MERGE", "REDEEM"})
ZERO = Decimal("0")


class AdapterMismatch(RuntimeError):
    """The adapter does not belong to the configured trading mode."""


class OrderRejected(RuntimeError):
    """The venue (real or simulated) would not accept this payload.

    The loop treats it like any failed send: the local order is dropped, or
    the mint / merge / redeem is rolled back. `reason` is a short code."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


class RateLimited(OrderRejected):
    """Held back locally to stay inside the venue's rate limit."""

    def __init__(self, detail: str = "") -> None:
        super().__init__("RATE_LIMITED", detail)


@runtime_checkable
class ExecutionAdapter(Protocol):
    """What the loop needs from a venue. `gateway.PolymarketVenue` predates
    this protocol and already has the same shape; the two adapters add the
    mode flags and the account reads."""

    simulated: bool
    mode: TradingMode

    def __call__(self, payload: dict) -> str:
        """Send one accepted payload. Returns the venue's id for it (an order
        id, or a ticket for a chain transaction). Raises on rejection."""

    def book(self, now: int) -> BookTop | None:
        """Top of the Up book for the window containing `now`, or None when
        no fresh book is known."""

    def resolution(self, now: int) -> tuple[bool, str | None]:
        """(resolved, winner) for the window before the one containing `now`."""

    def sync_fills(self, engine: Any, now: int) -> None:
        """Apply fills and terminal order states the venue has reported."""

    def close(self) -> None: ...


def assert_adapter_allowed(config: AppConfig, adapter: object) -> None:
    """Refuse a loop whose adapter and trading mode disagree.

    LIVE keeps every existing gate (`live.assert_live_allowed`) and also
    refuses an adapter that says it is simulated. SIMULATION requires an
    adapter that says, explicitly, that it is simulated: anything else might
    sign, and is refused without being called.
    """
    from maker_bot.live import LiveTradingDisabled, assert_live_allowed

    simulated = getattr(adapter, "simulated", None)
    if config.live_enabled:
        assert_live_allowed(config)
        if simulated is True:
            raise AdapterMismatch("TRADING_MODE=LIVE was given a simulated adapter; refusing to run")
        return
    if simulated is not True:
        raise LiveTradingDisabled(
            "TRADING_MODE is not LIVE: only an adapter that declares simulated=True may run in SIMULATION"
        )
    if getattr(adapter, "mode", TradingMode.SIMULATION) is not TradingMode.SIMULATION:
        raise AdapterMismatch("the adapter declares simulated=True but a non-simulation mode")


def send(config: AppConfig, payload: dict, adapter: Callable[[dict], str]) -> str:
    """The one place a payload crosses into an adapter.

    LIVE goes through `live.submit`, which re-checks the three live gates on
    every send. SIMULATION calls the adapter only if it declares itself
    simulated."""
    from maker_bot.live import LiveTradingDisabled, submit

    if config.live_enabled:
        if getattr(adapter, "simulated", None) is True:
            raise AdapterMismatch("refusing to route a live payload to a simulated adapter")
        return submit(config, payload, adapter)
    if getattr(adapter, "simulated", None) is not True:
        raise LiveTradingDisabled("TRADING_MODE is not LIVE; refusing to send through a non-simulated adapter")
    if "slug" not in payload or "kind" not in payload:
        raise OrderRejected("INCOMPLETE_PAYLOAD")
    return adapter(payload)


# --- validation ---------------------------------------------------------------


def validate_payload(
    payload: dict,
    *,
    tick: Decimal | None = None,
    min_size: Decimal = Decimal("5"),
    max_size: Decimal | None = None,
    bid: Decimal | None = None,
    allow_taker: bool = False,
) -> None:
    """Checks a venue applies before it accepts anything. Raises OrderRejected.

    These are not risk limits (the risk gate has already run). They are the
    shape rules a malformed payload would be bounced for: a known kind, a
    slug, a positive size, a price on the tick grid inside (0, 1), a size at
    or above the venue minimum, and for a post-only sell a price above the
    bid. Both adapters call this, so an order the paper venue accepts is one
    the live venue would not reject for its shape.
    """
    kind = payload.get("kind")
    if kind not in KINDS:
        raise OrderRejected("UNKNOWN_KIND", str(kind))
    if not payload.get("slug"):
        raise OrderRejected("NO_MARKET")
    if kind == "CANCEL":
        if not payload.get("exchange_id"):
            raise OrderRejected("NO_ORDER_ID")
        return
    if kind == "REDEEM":
        return
    try:
        size = Decimal(str(payload.get("size")))
    except ArithmeticError:
        raise OrderRejected("BAD_SIZE", str(payload.get("size"))) from None
    if not size.is_finite() or size <= 0:
        raise OrderRejected("BAD_SIZE", str(size))
    if kind in {"SPLIT", "MERGE"}:
        if size * Decimal("1000000") != (size * Decimal("1000000")).to_integral_value():
            raise OrderRejected("BAD_SIZE", f"{size} is not a whole number of base units")
        return
    # PLACE
    if payload.get("outcome") not in {"Up", "Down"}:
        raise OrderRejected("BAD_OUTCOME", str(payload.get("outcome")))
    if payload.get("side") != "SELL":
        # The strategy mints and sells. A BUY reaching an adapter is a bug.
        raise OrderRejected("BAD_SIDE", str(payload.get("side")))
    if not payload.get("order_id"):
        raise OrderRejected("NO_CLIENT_ID")
    try:
        price = Decimal(str(payload.get("price")))
    except ArithmeticError:
        raise OrderRejected("BAD_PRICE", str(payload.get("price"))) from None
    if not price.is_finite() or price <= 0 or price >= 1:
        raise OrderRejected("BAD_PRICE", str(price))
    if tick is not None and tick > 0 and price % tick != 0:
        raise OrderRejected("OFF_TICK", f"{price} on tick {tick}")
    if size < min_size:
        raise OrderRejected("BELOW_MIN_SIZE", f"{size} < {min_size}")
    if max_size is not None and size > max_size:
        raise OrderRejected("ABOVE_MAX_SIZE", f"{size} > {max_size}")
    post_only = payload.get("post_only", True)
    if not post_only and not allow_taker:
        raise OrderRejected("TAKER_NOT_ALLOWED")
    if post_only and bid is not None and price <= bid:
        raise OrderRejected("POST_ONLY_WOULD_CROSS", f"{price} <= bid {bid}")


# --- duplicate protection -------------------------------------------------------


class DuplicateGuard:
    """One send per client order id, and one working ask per market side.

    The engine never means to rest two asks on the same outcome of a market:
    a replace is a CANCEL followed by a PLACE. If a bug, a replayed tick or a
    restart ever produced a second PLACE while the first is still working,
    the venue would happily rest both and the account would be offering twice
    the size the risk gate approved. This refuses the second one.

    `opened` / `closed` are driven by the adapter as orders are accepted and
    as the venue confirms them gone. A cancel request alone frees the side
    (the replace sends its PLACE right behind the CANCEL), so `cancelling`
    is also a release.
    """

    def __init__(self, remember: int = 20_000) -> None:
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._working: dict[tuple[str, str], str] = {}
        self._remember = remember
        self._lock = threading.Lock()
        self.refused = 0

    def check(self, client_id: str, slug: str, outcome: str) -> None:
        with self._lock:
            if client_id in self._seen:
                self.refused += 1
                raise OrderRejected("DUPLICATE_CLIENT_ID", client_id)
            working = self._working.get((slug, outcome))
            if working is not None:
                self.refused += 1
                raise OrderRejected("DUPLICATE_WORKING_ORDER", f"{working} is still working on {outcome}")

    def opened(self, client_id: str, slug: str, outcome: str) -> None:
        with self._lock:
            self._seen[client_id] = None
            while len(self._seen) > self._remember:
                self._seen.popitem(last=False)
            self._working[(slug, outcome)] = client_id

    def closed(self, client_id: str) -> None:
        """The order is gone, or its cancel has been sent."""
        with self._lock:
            for key, value in list(self._working.items()):
                if value == client_id:
                    del self._working[key]

    cancelling = closed

    def working(self) -> dict[tuple[str, str], str]:
        with self._lock:
            return dict(self._working)


# --- rate limiting ----------------------------------------------------------------


class TokenBucket:
    """`rate` sends per second with bursts up to `burst`. Never sleeps: `take`
    answers at once, and the caller skips the send (the next tick re-quotes)."""

    def __init__(self, rate: float, burst: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.rate = float(rate)
        self.burst = float(burst)
        self._tokens = float(burst)
        self._clock = clock
        self._at = clock()
        self._lock = threading.Lock()
        self.denied = 0

    def take(self, cost: float = 1.0) -> bool:
        with self._lock:
            now = self._clock()
            self._tokens = min(self.burst, self._tokens + (now - self._at) * self.rate)
            self._at = now
            if self._tokens >= cost:
                self._tokens -= cost
                return True
            self.denied += 1
            return False


class Backoff:
    """Exponential hold-off after the venue says slow down (HTTP 429) or keeps
    failing. `blocked()` is True until the hold expires; `success()` resets."""

    def __init__(self, base: float = 1.0, cap: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.base = base
        self.cap = cap
        self._clock = clock
        self._until = 0.0
        self.failures = 0
        self.trips = 0

    def failure(self, retry_after: float | None = None) -> float:
        self.failures += 1
        self.trips += 1
        hold = retry_after if retry_after and retry_after > 0 else min(self.cap, self.base * (2 ** (self.failures - 1)))
        self._until = max(self._until, self._clock() + hold)
        return hold

    def success(self) -> None:
        self.failures = 0

    def blocked(self) -> bool:
        return self._clock() < self._until

    def remaining(self) -> float:
        return max(0.0, self._until - self._clock())


def is_rate_limit_error(exc: BaseException) -> bool:
    """True for the SDK's RateLimitError and for anything that reads like a 429."""
    if type(exc).__name__ == "RateLimitError":
        return True
    text = str(exc).lower()
    return "429" in text or "rate limit" in text or "too many requests" in text


# --- order lifecycle record -------------------------------------------------------


@dataclass
class OrderTicket:
    """An adapter's record of one order, from send to terminal state.

    Both adapters keep these so the terminal shows the same lifecycle in
    either mode. Times are wall-clock seconds; None until that step happens.
    """

    client_id: str
    exchange_id: str
    slug: str
    outcome: str
    side: str
    price: Decimal
    size: Decimal
    status: OrderStatus = OrderStatus.PENDING_NEW
    filled: Decimal = ZERO
    avg_price: Decimal | None = None
    fees: Decimal = ZERO
    sent_at: float = 0.0
    open_at: float | None = None
    cancel_requested_at: float | None = None
    closed_at: float | None = None
    reject_reason: str = ""
    queue_ahead: Decimal | None = None
    post_only: bool = True
    # Best price available when a marketable order was sent; the gap to the
    # average fill is its slippage. None for a resting (post-only) order.
    reference_price: Decimal | None = None
    fills: list[dict] = field(default_factory=list)

    @property
    def remaining(self) -> Decimal:
        return self.size - self.filled

    @property
    def terminal(self) -> bool:
        return self.status in {OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED}

    def add_fill(self, size: Decimal, price: Decimal, fee: Decimal, ts: float) -> None:
        notional_before = (self.avg_price or ZERO) * self.filled
        self.filled += size
        self.avg_price = (notional_before + size * price) / self.filled
        self.fees += fee
        self.fills.append({"ts": ts, "size": str(size), "price": str(price), "fee": str(fee)})

    def to_json(self) -> dict:
        return {
            "client_id": self.client_id,
            "exchange_id": self.exchange_id,
            "slug": self.slug,
            "outcome": self.outcome,
            "side": self.side,
            "price": str(self.price),
            "size": str(self.size),
            "status": self.status.value,
            "filled": str(self.filled),
            "avg_price": str(self.avg_price) if self.avg_price is not None else None,
            "fees": str(self.fees),
            "sent_at": self.sent_at,
            "open_at": self.open_at,
            "cancel_requested_at": self.cancel_requested_at,
            "closed_at": self.closed_at,
            "reject_reason": self.reject_reason,
            "queue_ahead": str(self.queue_ahead) if self.queue_ahead is not None else None,
            "post_only": self.post_only,
            "slippage": str(self.slippage) if self.slippage is not None else None,
            "fills": list(self.fills),
        }

    @property
    def slippage(self) -> Decimal | None:
        """Per-share shortfall of a marketable sell against the best bid it
        was sent at. Zero by construction for a resting maker order."""
        if self.post_only:
            return ZERO
        if self.reference_price is None or self.avg_price is None:
            return None
        return self.reference_price - self.avg_price


# --- position reconciliation --------------------------------------------------------


@dataclass(frozen=True)
class Discrepancy:
    slug: str
    outcome: str
    local: Decimal
    venue: Decimal

    @property
    def gap(self) -> Decimal:
        return self.local - self.venue


def reconcile_positions(
    engine: Any,
    venue_positions: dict[str, dict[str, Decimal]],
    *,
    tolerance: Decimal = Decimal("0.000001"),
    skip: frozenset[str] = frozenset(),
) -> list[Discrepancy]:
    """Compare what the engine believes it holds with what the venue reports.

    Only minted markets that still hold tokens or an obligation are checked:
    a closed market's leftover dust and loser tokens are expected to differ.
    `skip` names markets with a chain transaction in flight, whose balances
    are about to change. Returns every (market, outcome) that disagrees.
    """
    from maker_bot.models import Phase

    open_phases = {Phase.QUOTING, Phase.FLATTEN_PENDING, Phase.REDEEM_PENDING}
    out: list[Discrepancy] = []
    for market in engine.markets.values():
        if not market.split_submitted or market.slug in skip:
            continue
        if market.phase not in open_phases and not engine.recoverable(market):
            continue
        held = venue_positions.get(market.slug) or {}
        for outcome in ("Up", "Down"):
            local = market.inventory(outcome)
            venue = Decimal(str(held.get(outcome, ZERO)))
            if abs(local - venue) > tolerance:
                out.append(Discrepancy(market.slug, outcome, local, venue))
    return out
