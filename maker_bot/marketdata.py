"""Real-time Polymarket market data for both execution modes.

One `MarketFeed` follows the live 5-minute window and the one after it:

* the CLOB market websocket (through the SDK's `MarketSpec` stream) for full
  depth, top of book, tick size and every trade, stamped in milliseconds;
* a REST order-book poll that takes over within a second whenever the socket
  goes quiet or drops, so a disconnect degrades the book instead of losing it;
* a trade backfill from the public Data API for exactly the seconds the
  socket was down, so a fill that happened during a disconnect is not missed.

The next window is subscribed before it opens. At the boundary the book the
engine needs is already live; there is no reconnect gap on the first seconds
of a window, which is when the queue forms.

Nothing here trades, signs or authenticates. Every endpoint is public.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable

from maker_bot.fillmodel import Print
from maker_bot.models import BookTop

# The window's book changes hundreds of times a second. Three seconds of
# silence on the socket means it is dead, whatever its state says.
WS_STALE_SECONDS = 3.0
# A REST snapshot older than this is not a touch either.
REST_MAX_AGE_SECONDS = 3.0
REST_POLL_SECONDS = 1.0
RECONNECT_BASE_SECONDS = 0.5
RECONNECT_CAP_SECONDS = 10.0
# A socket that has been silent this long is torn down and reopened.
FORCE_RECONNECT_SECONDS = 10.0
# Trades missed during a disconnect are looked for on the Data API for this
# long after the socket is back (the public tape is indexed 15 s to minutes late).
BACKFILL_HORIZON_SECONDS = 240.0
BACKFILL_POLL_SECONDS = 2.0
TRADES_KEEP = 400
WINDOW = 300
ONE = Decimal("1")
ZERO = Decimal("0")


class TokenBook:
    """Full depth for one outcome token."""

    __slots__ = ("bids", "asks", "best_bid", "best_ask")

    def __init__(self) -> None:
        self.bids: dict[Decimal, Decimal] = {}
        self.asks: dict[Decimal, Decimal] = {}
        self.best_bid: Decimal | None = None
        self.best_ask: Decimal | None = None

    def snapshot(self, bids, asks) -> None:
        self.bids = {Decimal(str(price)): Decimal(str(size)) for price, size in bids if Decimal(str(size)) > 0}
        self.asks = {Decimal(str(price)): Decimal(str(size)) for price, size in asks if Decimal(str(size)) > 0}
        self.best_bid = max(self.bids) if self.bids else None
        self.best_ask = min(self.asks) if self.asks else None

    def change(self, side: str, price: Decimal, size: Decimal,
               best_bid: Decimal | None = None, best_ask: Decimal | None = None) -> None:
        """One level update. `side` BUY is the bid side. A size of 0 removes
        the level. The venue's own best bid / ask ride along on most updates
        and are taken as given; otherwise the touched side is recomputed."""
        levels = self.bids if side == "BUY" else self.asks
        if size > 0:
            levels[price] = size
        else:
            levels.pop(price, None)
        if best_bid is not None and best_ask is not None:
            best_bid, best_ask = Decimal(str(best_bid)), Decimal(str(best_ask))
            self.best_bid = best_bid if best_bid > 0 else None
            self.best_ask = best_ask if best_ask > 0 else None
        elif side == "BUY":
            self.best_bid = max(self.bids) if self.bids else None
        else:
            self.best_ask = min(self.asks) if self.asks else None

    def levels(self, side: str, depth: int) -> list[tuple[Decimal, Decimal]]:
        """Best `depth` levels: bids high to low, asks low to high."""
        if side == "BUY":
            return sorted(self.bids.items(), key=lambda kv: kv[0], reverse=True)[:depth]
        return sorted(self.asks.items(), key=lambda kv: kv[0])[:depth]

    def size_at(self, side: str, price: Decimal) -> Decimal:
        return (self.bids if side == "BUY" else self.asks).get(price, ZERO)


@dataclass
class MarketBook:
    """Everything known about one window's market."""

    slug: str
    start: int
    condition: str = ""
    tokens: dict[str, str] = field(default_factory=dict)  # token id -> "Up" | "Down"
    up: TokenBook = field(default_factory=TokenBook)
    down: TokenBook = field(default_factory=TokenBook)
    tick: Decimal | None = None
    min_order_size: Decimal | None = None
    ws_connected: bool = False
    ws_event_at: float = 0.0
    rest_at: float = 0.0
    events: int = 0
    reconnects: int = 0
    dropped: int = 0
    error: str | None = None
    prints: deque = field(default_factory=deque)
    trades: deque = field(default_factory=lambda: deque(maxlen=TRADES_KEEP))
    trade_count: int = 0
    # Taker shares and USDC for the whole window, by outcome and taker side.
    # `trades` keeps only the last TRADES_KEEP prints; a busy window has more.
    flow_totals: dict = field(default_factory=lambda: {
        unit: {"Up": {"BUY": 0.0, "SELL": 0.0}, "Down": {"BUY": 0.0, "SELL": 0.0}} for unit in ("shares", "usd")})
    # Wall-clock intervals with no socket: [down_at, up_at or None while down].
    gaps: list[list[float | None]] = field(default_factory=list)
    backfilled: int = 0
    resolved_winner: str | None = None
    _seen: OrderedDict = field(default_factory=OrderedDict)

    def book(self, outcome: str) -> TokenBook:
        return self.up if outcome == "Up" else self.down

    def token(self, outcome: str) -> str | None:
        for token, label in self.tokens.items():
            if label == outcome:
                return token
        return None

    def ws_fresh(self, wall: float) -> bool:
        return self.ws_connected and wall - self.ws_event_at <= WS_STALE_SECONDS

    def source(self, wall: float) -> str:
        if self.ws_fresh(wall):
            return "ws"
        if self.rest_at and wall - self.rest_at <= REST_MAX_AGE_SECONDS:
            return "rest"
        return "none"

    def in_gap(self, ts: float, margin: float = 1.0) -> bool:
        for down_at, up_at in self.gaps:
            if down_at is not None and ts >= down_at - margin and (up_at is None or ts <= up_at + margin):
                return True
        return False

    def remember(self, key: tuple) -> bool:
        """True the first time `key` is seen."""
        if key in self._seen:
            return False
        self._seen[key] = None
        while len(self._seen) > 20_000:
            self._seen.popitem(last=False)
        return True


def _trade_key(p: Print) -> tuple:
    # The same taker order can print several times in one transaction (one
    # per maker), so the hash alone is not a key.
    # Normalized, so 0.5 from the socket and 0.50 from the Data API are one trade.
    price, size = str(p.price.normalize()), str(p.size.normalize())
    if p.tx:
        return (p.tx.lower(), p.outcome, p.side, price, size)
    return (p.ts, p.outcome, p.side, price, size)


class MarketFeed:
    """Background market data for the live window and the next one.

    Readers (`top`, `depth`, `drain_prints`, `health`) take a short lock and
    never wait on the network. `start=False` builds a feed with no thread,
    which tests and one-shot tools drive through the `ingest_*` methods.
    """

    def __init__(
        self,
        client_factory: Callable[[], Any] | None = None,
        *,
        start: bool = True,
        clock: Callable[[], float] = time.time,
        slug_prefix: str = "btc-updown-5m",
    ) -> None:
        self._factory = client_factory
        self._clock = clock
        self._prefix = slug_prefix
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._markets: dict[str, MarketBook] = {}
        self._current: str | None = None
        self._wanted: tuple[str, ...] = ()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self.started_at = clock()
        if start:
            self.start()

    # --- control -----------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._thread_main, name="poly-market-feed", daemon=True)
        self._thread.start()

    def follow(self, slug: str, start: int) -> None:
        """Make `slug` the live window. The window after it is subscribed too."""
        with self._lock:
            if slug == self._current:
                return
            self._current = slug
            upcoming = f"{self._prefix}-{start + WINDOW}"
            self._wanted = (slug, upcoming)
            for wanted, begins in ((slug, start), (upcoming, start + WINDOW)):
                if wanted not in self._markets:
                    self._markets[wanted] = MarketBook(slug=wanted, start=begins)
            for old in [s for s, m in self._markets.items() if m.start < start - 2 * WINDOW]:
                del self._markets[old]
        self._nudge()

    def close(self) -> None:
        self._stop.set()
        self._nudge()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _nudge(self) -> None:
        loop, wake = self._loop, self._wake
        if loop is not None and wake is not None:
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass

    # --- readers -------------------------------------------------------------

    def market(self, slug: str | None = None) -> MarketBook | None:
        with self._lock:
            return self._markets.get(slug or self._current or "")

    def top(self, now: int, *, wall: float | None = None, slug: str | None = None) -> BookTop | None:
        """Top of the Up book, or None when no source is fresh enough to quote from."""
        wall = self._clock() if wall is None else wall
        with self._lock:
            market = self._markets.get(slug or self._current or "")
            if market is None or market.source(wall) == "none":
                return None
            ask = market.up.best_ask
            bid = market.up.best_bid
            if ask is None:
                return None
            if bid is not None and bid >= ask:
                bid = None
            return BookTop(bid=bid, ask=ask, observed_ts=now, tick=market.tick)

    def bid(self, outcome: str, *, slug: str | None = None, wall: float | None = None) -> Decimal | None:
        """Best bid on one outcome, from its own book (the mirror of the other
        book's ask when its own side is empty)."""
        wall = self._clock() if wall is None else wall
        with self._lock:
            market = self._markets.get(slug or self._current or "")
            if market is None or market.source(wall) == "none":
                return None
            own = market.book(outcome).best_bid
            if own is not None:
                return own
            other = market.book("Down" if outcome == "Up" else "Up").best_ask
            return ONE - other if other is not None else None

    def size_at(self, outcome: str, side: str, price: Decimal, *, slug: str | None = None) -> Decimal | None:
        """Size displayed at one price level, or None when the book is not known."""
        with self._lock:
            market = self._markets.get(slug or self._current or "")
            if market is None or not (market.ws_event_at or market.rest_at):
                return None
            return market.book(outcome).size_at(side, price)

    def bids(self, outcome: str, *, slug: str | None = None) -> list[tuple[Decimal, Decimal]]:
        """Every bid level on one outcome, best first (for walking a marketable sell)."""
        with self._lock:
            market = self._markets.get(slug or self._current or "")
            return market.book(outcome).levels("BUY", 1000) if market is not None else []

    def depth(self, levels: int = 12, *, slug: str | None = None) -> dict:
        """Both ladders for the terminal, as strings."""
        with self._lock:
            market = self._markets.get(slug or self._current or "")
            if market is None:
                return {}
            out: dict = {}
            for outcome in ("Up", "Down"):
                book = market.book(outcome)
                out[outcome] = {
                    "bids": [[str(p), str(s)] for p, s in book.levels("BUY", levels)],
                    "asks": [[str(p), str(s)] for p, s in book.levels("SELL", levels)],
                    "best_bid": str(book.best_bid) if book.best_bid is not None else None,
                    "best_ask": str(book.best_ask) if book.best_ask is not None else None,
                }
            out["tick"] = str(market.tick) if market.tick is not None else None
            out["slug"] = market.slug
            return out

    def drain_prints(self, slug: str | None = None) -> list[Print]:
        """Trades since the last drain, in time order."""
        with self._lock:
            market = self._markets.get(slug or self._current or "")
            if market is None:
                return []
            out = list(market.prints)
            market.prints.clear()
        out.sort(key=lambda p: p.at)
        return out

    def recent_trades(self, count: int = 60, *, slug: str | None = None) -> list[dict]:
        with self._lock:
            market = self._markets.get(slug or self._current or "")
            if market is None:
                return []
            return list(market.trades)[-count:]

    def flow(self, *, slug: str | None = None) -> dict:
        """Whole-window taker shares and USDC by outcome and side, and the recent prints."""
        with self._lock:
            market = self._markets.get(slug or self._current or "")
            if market is None:
                return {"window": None, "trades": []}
            window = {unit: {o: dict(s) for o, s in by.items()} for unit, by in market.flow_totals.items()}
            return {"window": window, "trades": list(market.trades)}

    def health(self) -> dict:
        wall = self._clock()
        with self._lock:
            market = self._markets.get(self._current or "")
            if market is None:
                return {"book_source": "none", "md_connected": False, "md_events": 0}
            source = market.source(wall)
            latest = max(market.ws_event_at, market.rest_at)
            age = wall - latest if latest else None
            return {
                # `clob` is the label the existing health pane already knows.
                "book_source": {"ws": "clob", "rest": "clob-rest", "none": "none"}[source],
                "book_age_s": round(age, 2) if age is not None else None,
                "book_error": market.error,
                "md_connected": market.ws_connected,
                "md_fresh": market.ws_fresh(wall),
                "md_events": market.events,
                "md_reconnects": market.reconnects,
                "md_dropped": market.dropped,
                "md_gaps": len(market.gaps),
                "md_backfilled": market.backfilled,
                "prints": market.trade_count,
                "tape_error": None,
                "tape_age_s": round(wall - market.ws_event_at, 1) if market.ws_event_at else None,
            }

    # --- ingestion (socket thread, tests) --------------------------------------

    def ingest_book(self, slug: str, outcome: str, bids, asks, *, tick: Decimal | None = None,
                    wall: float | None = None, source: str = "ws", min_order_size: Decimal | None = None) -> None:
        wall = self._clock() if wall is None else wall
        with self._lock:
            market = self._markets.get(slug)
            if market is None:
                return
            market.book(outcome).snapshot(bids, asks)
            if tick is not None:
                market.tick = Decimal(str(tick))
            if min_order_size is not None:
                market.min_order_size = Decimal(str(min_order_size))
            self._stamp(market, wall, source)

    def ingest_change(self, slug: str, outcome: str, side: str, price: Decimal, size: Decimal, *,
                      best_bid: Decimal | None = None, best_ask: Decimal | None = None,
                      wall: float | None = None) -> None:
        wall = self._clock() if wall is None else wall
        with self._lock:
            market = self._markets.get(slug)
            if market is None:
                return
            market.book(outcome).change(side, Decimal(str(price)), Decimal(str(size)), best_bid, best_ask)
            self._stamp(market, wall, "ws")

    def ingest_trade(self, slug: str, p: Print, *, wall: float | None = None, source: str = "ws") -> bool:
        """Queue one trade for the fill model. Returns False for a duplicate."""
        wall = self._clock() if wall is None else wall
        with self._lock:
            market = self._markets.get(slug)
            if market is None:
                return False
            # The socket never repeats a trade, and two legs of one taker
            # order can be identical, so socket trades are always taken. A
            # backfilled trade is taken only if the socket did not deliver it.
            first = market.remember(_trade_key(p))
            if source != "ws" and not first:
                return False
            market.prints.append(p)
            market.trade_count += 1
            market.trades.append({"ts": p.at, "outcome": p.outcome, "side": p.side, "price": str(p.price),
                                  "size": str(p.size), "source": source})
            if p.side in market.flow_totals["shares"].get(p.outcome, {}):
                market.flow_totals["shares"][p.outcome][p.side] += float(p.size)
                market.flow_totals["usd"][p.outcome][p.side] += float(p.price * p.size)
            if source == "ws":
                self._stamp(market, wall, "ws")
            else:
                market.backfilled += 1
            return True

    def set_connected(self, slug: str, connected: bool, *, wall: float | None = None, error: str | None = None) -> None:
        """Socket state for one market. Going down opens a gap; coming back closes it."""
        wall = self._clock() if wall is None else wall
        with self._lock:
            market = self._markets.get(slug)
            if market is None:
                return
            if connected and not market.ws_connected:
                market.ws_connected = True
                market.ws_event_at = wall
                market.error = None
                if market.gaps and market.gaps[-1][1] is None:
                    market.gaps[-1][1] = wall
            elif not connected and market.ws_connected:
                market.ws_connected = False
                market.reconnects += 1
                # The gap starts at the last event, not at the moment the
                # failure was noticed: trades after that event were not seen.
                market.gaps.append([market.ws_event_at or wall, None])
                del market.gaps[:-20]
            if error is not None:
                market.error = error[:160]

    def _stamp(self, market: MarketBook, wall: float, source: str) -> None:
        market.events += 1
        if source == "ws":
            market.ws_event_at = wall
        else:
            market.rest_at = wall

    def on_event(self, slug: str, event: Any, *, wall: float | None = None) -> None:
        """Apply one SDK market-stream event. Unknown event types are ignored."""
        kind = getattr(event, "type", "")
        payload = getattr(event, "payload", None)
        if payload is None:
            return
        with self._lock:
            market = self._markets.get(slug)
            if market is None:
                return
            tokens = market.tokens
        if kind == "price_change":
            for change in getattr(payload, "price_changes", None) or ():
                outcome = tokens.get(str(change.asset_id))
                if outcome is not None:
                    self.ingest_change(slug, outcome, str(change.side), change.price, change.size,
                                       best_bid=getattr(change, "best_bid", None),
                                       best_ask=getattr(change, "best_ask", None), wall=wall)
            return
        outcome = tokens.get(str(getattr(payload, "asset_id", "")))
        if kind == "book":
            if outcome is None:
                return
            self.ingest_book(slug, outcome, [(lv.price, lv.size) for lv in payload.bids],
                             [(lv.price, lv.size) for lv in payload.asks],
                             tick=getattr(payload, "tick_size", None), wall=wall,
                             min_order_size=getattr(payload, "min_order_size", None))
        elif kind == "last_trade_price":
            if outcome is None or payload.size is None:
                return
            stamped = getattr(payload, "timestamp", None)
            stamp = stamped.timestamp() if stamped is not None else (self._clock() if wall is None else wall)
            self.ingest_trade(slug, Print(int(stamp), outcome, str(payload.side).upper(), Decimal(str(payload.price)),
                                          Decimal(str(payload.size)), ts_exact=stamp,
                                          tx=str(getattr(payload, "transaction_hash", "") or "")), wall=wall)
        elif kind == "best_bid_ask":
            if outcome is None:
                return
            with self._lock:
                book = market.book(outcome)
                if payload.best_bid is not None:
                    bid = Decimal(str(payload.best_bid))
                    book.best_bid = bid if bid > 0 else None
                if payload.best_ask is not None:
                    ask = Decimal(str(payload.best_ask))
                    book.best_ask = ask if ask > 0 else None
                self._stamp(market, self._clock() if wall is None else wall, "ws")
        elif kind == "tick_size_change":
            with self._lock:
                market.tick = Decimal(str(payload.new_tick_size))
        elif kind == "market_resolved":
            winner = getattr(payload, "winning_outcome", None)
            if winner in {"Up", "Down"}:
                with self._lock:
                    market.resolved_winner = winner

    # --- background ------------------------------------------------------------

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._supervise())
        except Exception as exc:  # pragma: no cover - thread boundary
            with self._lock:
                for market in self._markets.values():
                    market.error = f"feed stopped: {type(exc).__name__}: {exc}"[:160]

    def _client(self) -> Any:
        if self._factory is not None:
            return self._factory()
        from polymarket import AsyncPublicClient

        return AsyncPublicClient()

    async def _supervise(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        tasks: dict[str, asyncio.Task] = {}
        helper = asyncio.create_task(self._rest_and_backfill())
        try:
            while not self._stop.is_set():
                with self._lock:
                    wanted = self._wanted
                for slug in wanted:
                    task = tasks.get(slug)
                    if task is None or task.done():
                        tasks[slug] = asyncio.create_task(self._run_market(slug))
                for slug in [s for s in tasks if s not in wanted]:
                    tasks.pop(slug).cancel()
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass
        finally:
            helper.cancel()
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(helper, *tasks.values(), return_exceptions=True)

    async def _resolve(self, client: Any, slug: str) -> bool:
        """Token ids for one market. Cached on the MarketBook."""
        with self._lock:
            market = self._markets.get(slug)
            if market is None:
                return False
            if market.tokens:
                return True
        found = await client.get_market(slug=slug)
        tokens = {str(found.outcomes.yes.token_id): str(found.outcomes.yes.label),
                  str(found.outcomes.no.token_id): str(found.outcomes.no.label)}
        if set(tokens.values()) != {"Up", "Down"}:
            raise RuntimeError(f"{slug} has no Up and Down tokens")
        with self._lock:
            market = self._markets.get(slug)
            if market is None:
                return False
            market.tokens = tokens
            market.condition = str(found.condition_id)
        return True

    async def _run_market(self, slug: str) -> None:
        """Hold one market's subscription open, reconnecting with backoff."""
        from polymarket.streams import MarketSpec

        delay = RECONNECT_BASE_SECONDS
        while not self._stop.is_set():
            client = None
            handle = None
            try:
                client = self._client()
                if not await self._resolve(client, slug):
                    return
                with self._lock:
                    market = self._markets.get(slug)
                    if market is None:
                        return
                    assets = list(market.tokens)
                handle = await client.subscribe(MarketSpec(asset_ids=assets, custom_feature_enabled=True))
                self.set_connected(slug, True)
                delay = RECONNECT_BASE_SECONDS
                quiet = 0.0
                while not self._stop.is_set():
                    try:
                        event = await asyncio.wait_for(handle.__anext__(), timeout=1.0)
                    except asyncio.TimeoutError:
                        quiet += 1.0
                        if quiet >= FORCE_RECONNECT_SECONDS:
                            raise ConnectionError(f"no market data for {int(quiet)} s") from None
                        continue
                    except StopAsyncIteration:
                        raise ConnectionError("market stream ended") from None
                    quiet = 0.0
                    self.on_event(slug, event)
                    dropped = getattr(handle, "dropped", 0)
                    if dropped:
                        with self._lock:
                            market = self._markets.get(slug)
                            if market is not None:
                                market.dropped = dropped
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.set_connected(slug, False, error=f"{type(exc).__name__}: {exc}")
            finally:
                self.set_connected(slug, False)
                for closer in (handle, client):
                    if closer is not None:
                        try:
                            await closer.close()
                        except Exception:
                            pass
            if self._stop.is_set():
                return
            await asyncio.sleep(delay)
            delay = min(RECONNECT_CAP_SECONDS, delay * 2)

    async def _rest_and_backfill(self) -> None:
        """REST order book while the socket is not fresh, and the Data API for
        trades stamped inside a socket gap."""
        client = None
        last_backfill = 0.0
        while not self._stop.is_set():
            await asyncio.sleep(REST_POLL_SECONDS)
            wall = self._clock()
            with self._lock:
                market = self._markets.get(self._current or "")
                if market is None or not market.tokens:
                    continue
                slug = market.slug
                fresh = market.ws_fresh(wall)
                up_token = market.token("Up")
                condition = market.condition
                labels = dict(market.tokens)
                # Every market with a socket gap young enough for the Data
                # API still to be indexing its trades: the live window, and
                # the one that has just ended.
                backfills = [
                    (m.slug, m.condition, dict(m.tokens), m.start) for m in self._markets.values()
                    if m.condition and m.tokens and wall - (m.start + WINDOW) <= BACKFILL_HORIZON_SECONDS
                    and any(up_at is None or wall - up_at <= BACKFILL_HORIZON_SECONDS for _down, up_at in m.gaps)
                ]
            try:
                if client is None:
                    client = self._client()
                if not fresh and up_token:
                    book = await client.get_order_book(token_id=up_token)
                    bids = [(lv.price, lv.size) for lv in book.bids]
                    asks = [(lv.price, lv.size) for lv in book.asks]
                    self.ingest_book(slug, "Up", bids, asks, tick=getattr(book, "tick_size", None), source="rest")
                    # The Down book is the mirror of the Up book.
                    self.ingest_book(slug, "Down", [(ONE - Decimal(str(p)), s) for p, s in asks],
                                     [(ONE - Decimal(str(p)), s) for p, s in bids], source="rest")
                if backfills and wall - last_backfill >= BACKFILL_POLL_SECONDS:
                    last_backfill = wall
                    for gap_slug, gap_condition, gap_labels, gap_start in backfills:
                        await self._backfill(client, gap_slug, gap_condition, gap_labels, gap_start)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                with self._lock:
                    market = self._markets.get(slug)
                    if market is not None:
                        market.error = f"rest: {type(exc).__name__}: {exc}"[:160]
                try:
                    if client is not None:
                        await client.close()
                except Exception:
                    pass
                client = None

    async def _backfill(self, client: Any, slug: str, condition: str, labels: dict[str, str], window_start: int) -> None:
        from maker_bot.fillmodel import print_from_trade

        with self._lock:
            market = self._markets.get(slug)
            if market is None or not market.gaps:
                return
            since = int(min(down for down, _up in market.gaps if down is not None)) - 5
        since = max(since, window_start - WINDOW)
        pages = client.list_trades(condition_id=condition, taker_only=True, start=since, page_size=500)
        async for page in pages:
            for trade in getattr(page, "items", None) or [page]:
                p = print_from_trade(trade, labels)
                if p is None:
                    continue
                with self._lock:
                    market = self._markets.get(slug)
                    missed = market is not None and market.in_gap(p.ts)
                if missed:
                    tx = str(getattr(trade, "transaction_hash", "") or "")
                    self.ingest_trade(slug, Print(p.ts, p.outcome, p.side, p.price, p.size, tx=tx), source="backfill")
            break  # one newest-first page per poll
