"""One-second live loop. The venue signs. This module does not.

Simulation builds the same actions and stops before submit. A live run
passes a venue that talks to Polymarket. Tests pass a fake venue.
"""

from __future__ import annotations

import queue
import threading
import time
from decimal import Decimal
from typing import Callable, Protocol

from maker_bot.adapter import assert_adapter_allowed, reconcile_positions, send
from maker_bot.config import AppConfig, load_config
from maker_bot.execution import ClipSchedule
from maker_bot.live import LiveTradingDisabled, _redact, assert_live_allowed, live_preflight, read_collateral
from maker_bot.models import BookTop, Phase
from maker_bot.portfolio import Engine
from maker_bot.spotfeed import SpotFeed


class Venue(Protocol):
    def __call__(self, payload: dict) -> str: ...

    def book(self, now: int) -> BookTop | None: ...

    def resolution(self, now: int) -> tuple[bool, str | None]: ...

    def sync_fills(self, engine: Engine, now: int) -> None: ...


# How many consecutive failed ticks before the loop stops trying and pulls
# its orders. One failure is a transient; a run of them is an outage.
MAX_CONSECUTIVE_TICK_ERRORS = 30
# Spacing of the observational `health` record (feed state, pending chain
# transactions, tick duration) the dashboard reads.
HEALTH_EVERY_SECONDS = 5
# How often the engine's inventory is checked against what the venue holds
# for the account (the simulated ledger, or the on-chain balances in live).
RECONCILE_EVERY_SECONDS = 30
# A disagreement has to be read this many times in a row before the market is
# halted. One read can catch a fill between match and settlement.
MISMATCH_STRIKES = 2
# In live trading a matched fill leaves the wallet a few seconds later. A
# market that filled this recently is not compared.
SETTLE_GRACE_SECONDS = 60

Command = Callable[[Engine, object], None]


def run_loop(
    config: AppConfig,
    engine: Engine,
    venue: Venue,
    *,
    now_fn: Callable[[], int] | None = None,
    sleep: Callable[[float], None] | None = None,
    cycles: int | None = None,
    stop: threading.Event | None = None,
    quiet: bool = False,
    cancel_on_exit: bool = True,
    spot_feed: SpotFeed | None = None,
    commands: "queue.Queue[Command] | None" = None,
    on_tick: Callable[[int, int], None] | None = None,
) -> None:
    """Step the strategy and submit every split, quote, cancel, merge, and redeem.

    The same loop runs both modes. `venue` is the execution adapter: the
    simulated one in SIMULATION, the Polymarket one in LIVE. The loop refuses
    to start if the adapter does not belong to `TRADING_MODE`, and every send
    goes through `adapter.send`, which checks again.

    `commands` carries operator actions (pause, cancel all, a config change)
    from another thread; each is run on this thread at the top of a tick, so
    nothing else ever touches the engine while it is stepping. `on_tick` is
    called with (now, tick milliseconds) after each completed tick.

    A tick that raises is logged as `loop_error` and the loop continues; the
    previous version let any exception out of `engine.step` or `sync_fills`
    kill the process with asks still resting on the exchange. On any exit
    (stop event, Ctrl+C, too many consecutive errors) the loop cancels every
    order it believes is live, so nothing keeps filling unattended.

    `spot_feed` supplies the spot-referenced fair value (U6): the fresh spot,
    the feed's own TWAP-60 price to beat for the live window, and realised
    vol. Without it (or with a stale feed) the engine pulls its quotes while
    `fair_edge` > 0 rather than quote blind off the touch.
    """
    assert_adapter_allowed(config, venue)
    clock = now_fn or (lambda: int(time.time()))
    pause = sleep or time.sleep
    # A venue may know how to resolve an arbitrary window; older venues only
    # answer for the previous one.
    resolve = getattr(venue, "resolution_for", None)
    health = getattr(venue, "health", None)
    persist = getattr(venue, "save", None)
    window_seconds = config.strategy.window_seconds
    completed = 0
    errors = 0
    last_health = None
    last_reconcile = None
    strikes: dict[tuple[str, str], int] = {}
    mismatches = 0
    fast_ticks = 0
    try:
        while cycles is None or completed < cycles:
            if stop is not None and stop.is_set():
                return
            now = clock()
            began = time.monotonic()
            # A runtime config change replaces engine.config between ticks.
            # The trading mode is not among the things that can change.
            config = engine.config
            try:
                _run_commands(engine, venue, commands, quiet=quiet)
                _reconcile_chain(engine, venue, quiet=quiet)
                venue.sync_fills(engine, now)
                resolved, winner = venue.resolution(now)
                spot = beat = sigma = None
                if spot_feed is not None:
                    # Spot age is measured against the wall clock: the
                    # whole-second tick can be up to a second behind it.
                    spot = spot_feed.fresh_price(now=time.time() if now_fn is None else now)
                    beat = spot_feed.beat_for(now - (now % window_seconds))
                    sigma = spot_feed.sigma()
                actions = engine.step(
                    now=now,
                    book=venue.book(now),
                    last_up_trade=None,
                    resolved=resolved,
                    winner=winner,
                    emergency_stop=False,
                    resolve=resolve,
                    spot=spot,
                    beat=beat,
                    sigma=sigma,
                )
                _dispatch(config, engine, venue, actions, quiet=quiet)
                if last_reconcile is None or now - last_reconcile >= RECONCILE_EVERY_SECONDS:
                    last_reconcile = now
                    mismatches = _reconcile_positions(engine, venue, now, strikes)
                _dispatch_resting_cancels(config, engine, venue, quiet=quiet)
                errors = 0
                tick_ms = int((time.monotonic() - began) * 1000)
                fast_ticks = _slow_loop_guard(engine, now, tick_ms, fast_ticks)
                if health is not None and (last_health is None or now - last_health >= HEALTH_EVERY_SECONDS):
                    last_health = now
                    extra = spot_feed.health() if spot_feed is not None else {}
                    engine._log({"event": "health", "slug": "", "ts": now,
                                 "tick_ms": tick_ms,
                                 "live_orders": len(engine.live_orders()),
                                 "mode": config.trading_mode.value, "paused": engine.paused,
                                 "position_mismatches": mismatches, **health(), **extra})
                if on_tick is not None:
                    on_tick(now, tick_ms)
            except KeyboardInterrupt:
                return
            except Exception as exc:
                errors += 1
                message = _redact(f"{type(exc).__name__}: {exc}")
                engine._log({"event": "loop_error", "slug": "", "ts": now, "error": message, "consecutive": errors})
                if not quiet:
                    print(f"tick failed ({errors}): {message}", flush=True)
                if errors >= MAX_CONSECUTIVE_TICK_ERRORS:
                    engine._log({"event": "loop_abort", "slug": "", "ts": now, "reason": "consecutive_errors"})
                    return
            finally:
                engine.save()
                if persist is not None:
                    try:
                        persist()
                    except Exception as exc:
                        engine._log({"event": "loop_error", "slug": "", "ts": now,
                                     "error": _redact(f"adapter save: {type(exc).__name__}: {exc}"), "consecutive": errors})
            completed += 1
            if cycles is None:
                # Tick just after each second boundary. Sleeping a flat second
                # after the work let the loop drift and step the same second's
                # data late; over a day it also skipped about one tick in twenty.
                delay = 1.0 if now_fn is not None else max(0.05, 1.02 - (time.time() % 1.0))
                if stop is not None:
                    if stop.wait(delay):
                        return
                else:
                    pause(delay)
    finally:
        if cancel_on_exit:
            cancel_all_live(config, engine, venue, quiet=quiet)
        # Relayer transactions submitted on the last ticks may still be in
        # flight. Wait for them (bounded) so a failure is rolled back into the
        # saved state instead of being lost with the process.
        drain = getattr(venue, "wait_for_chain", None)
        if drain is not None:
            try:
                drain()
            except Exception:
                pass
        _reconcile_chain(engine, venue, quiet=quiet)
        engine.save()
        if persist is not None:
            try:
                persist()
            except Exception:
                pass


def _slow_loop_guard(engine: Engine, now: int, tick_ms: int, fast_ticks: int) -> int:
    """Pull the quotes after a tick that took too long, and let them back
    once the loop has kept up for a few ticks in a row.

    A slow tick (a hung request, a rate-limit wait, a busy machine) means the
    asks on the book were priced off spot that old, and the next ones would
    be too. Returns the new count of consecutive fast ticks.
    """
    risk = engine.config.risk
    if risk.max_tick_ms <= 0:
        if engine.quote_block == "slow_loop":
            engine.quote_block = None
        return 0
    if tick_ms > risk.max_tick_ms:
        if engine.quote_block is None:
            engine.quote_block = "slow_loop"
        engine._log({"event": "slow_loop", "slug": "", "ts": now, "tick_ms": tick_ms, "limit_ms": risk.max_tick_ms})
        return 0
    fast_ticks += 1
    if engine.quote_block == "slow_loop" and fast_ticks >= max(1, risk.slow_tick_recover):
        engine.quote_block = None
        engine._log({"event": "slow_loop_cleared", "slug": "", "ts": now, "tick_ms": tick_ms})
    return fast_ticks


def _run_commands(engine: Engine, venue: Venue, commands: "queue.Queue[Command] | None", quiet: bool = False) -> None:
    """Run operator commands queued from another thread. One that raises is
    logged and dropped; it must not take the tick down with it."""
    if commands is None:
        return
    while True:
        try:
            command = commands.get_nowait()
        except queue.Empty:
            return
        try:
            command(engine, venue)
        except Exception as exc:
            message = _redact(f"{type(exc).__name__}: {exc}")
            engine._log({"event": "command_error", "slug": "", "error": message})
            if not quiet:
                print(f"command failed: {message}", flush=True)


def _reconcile_positions(engine: Engine, venue: Venue, now: int, strikes: dict[tuple[str, str], int]) -> int:
    """Check the engine's inventory against the venue's. Returns how many
    (market, outcome) pairs disagree right now.

    A market that disagrees `MISMATCH_STRIKES` reads in a row is halted with
    POSITION_MISMATCH: its quotes are pulled, because the engine may be
    offering tokens the account does not hold. The merge and the redeem still
    run (a risk halt, not a chain failure), and if the chain disagrees there
    too the transaction reverts and the market stays halted for an operator.
    """
    reader = getattr(venue, "positions", None)
    if reader is None:
        return 0
    held = reader()
    if held is None:
        return 0
    skip = set(getattr(venue, "pending_chain_slugs", lambda: frozenset())())
    if not getattr(venue, "simulated", False):
        window = engine.config.strategy.window_seconds
        for market in engine.markets.values():
            if any(now - ts < SETTLE_GRACE_SECONDS for ts in market.last_fill_ts.values()):
                skip.add(market.slug)
            elif now >= market.start + window:
                # Nothing trades in a closed window, and the venue redeems the
                # winning side by itself there, ahead of our merge and redeem.
                skip.add(market.slug)
    gaps = reconcile_positions(engine, held, skip=frozenset(skip))
    seen: set[tuple[str, str]] = set()
    for gap in gaps:
        key = (gap.slug, gap.outcome)
        seen.add(key)
        strikes[key] = strikes.get(key, 0) + 1
        engine._log({"event": "reconcile_mismatch", "slug": gap.slug, "ts": now, "outcome": gap.outcome,
                     "local": str(gap.local), "venue": str(gap.venue), "strikes": strikes[key]})
        market = engine.markets.get(gap.slug)
        if strikes[key] >= MISMATCH_STRIKES and market is not None and market.phase not in {Phase.HALTED, Phase.CLOSED}:
            engine.halt(market, "POSITION_MISMATCH")
    for key in [k for k in strikes if k not in seen]:
        del strikes[key]
    return len(gaps)


def _reconcile_chain(engine: Engine, venue: Venue, quiet: bool = False) -> None:
    """Apply terminal outcomes of SPLIT / MERGE / REDEEM sent on earlier ticks.

    The engine books a mint, merge, or redeem when it is sent. A relayer
    failure reported later is handled exactly like a synchronous send
    failure: same `send_fail` event, same rollback, same halt.
    """
    finished = getattr(venue, "finished_transactions", None)
    if finished is None:
        return
    for result in finished():
        payload = result.get("payload") or {}
        kind = str(payload.get("kind") or "")
        slug = str(payload.get("slug") or "")
        if result.get("ok"):
            engine._log({"event": "tx_confirmed", "slug": slug, "kind": kind,
                         "ticket": result.get("ticket", ""), "hash": result.get("hash", "")})
            if not quiet:
                print(f"confirmed {kind} {slug} {result.get('hash', '')}", flush=True)
            continue
        message = _redact(str(result.get("error") or "relayer failure"))
        engine._log({"event": "send_fail", "slug": slug, "kind": kind, "order_id": "",
                     "ticket": result.get("ticket", ""), "error": message})
        if not quiet:
            print(f"failed {kind} {slug}: {message}", flush=True)
        if kind == "SPLIT":
            _undo_split(engine, payload)
        elif kind == "MERGE":
            _undo_merge(engine, payload)
        elif kind == "REDEEM":
            _undo_redeem(engine, payload)


def cancel_all_live(config: AppConfig, engine: Engine, venue: Venue, quiet: bool = False) -> int:
    """Best-effort cancel of every order the engine believes is resting."""
    sent = 0
    for market, order in engine.live_orders():
        order.live = False
        engine._log({"event": "cancel", "slug": market.slug, "order_id": order.order_id, "reason": "shutdown"})
        if not order.exchange_id or order.cancel_sent:
            continue
        _send(
            config,
            engine,
            venue,
            {"kind": "CANCEL", "slug": market.slug, "order_id": order.order_id, "exchange_id": order.exchange_id},
            quiet=quiet,
        )
        sent += 1
    return sent


def run_live(stop: threading.Event | None = None, quiet: bool = False) -> None:
    """Open the Polymarket client and run until the process is stopped."""
    from maker_bot.bot import InstanceLock

    config = load_config()
    assert_live_allowed(config)
    # One live process per data directory: two would both quote the same inventory.
    lock = InstanceLock(config.runtime_dir / "bot.lock")
    lock.acquire()
    try:
        _run_live_locked(config, stop, quiet)
    finally:
        lock.release()


def _run_live_locked(config: AppConfig, stop: threading.Event | None, quiet: bool) -> None:
    from maker_bot.gateway import PolymarketVenue

    engine = Engine(config=config, clips=ClipSchedule(config.strategy, seed=30))
    engine.load()
    try:
        collateral = read_collateral(config)
    except Exception as exc:
        collateral = None
        if not quiet:
            print(f"collateral check skipped: {_redact(str(exc))}", flush=True)
    problems = live_preflight(config, collateral=collateral, open_markets=engine.open_count(),
                              expected=engine.free_capital())
    if problems:
        raise LiveTradingDisabled("; ".join(problems))
    from maker_bot.liveadapter import LiveExecutionAdapter

    # The same guarded adapter the terminal's bot uses: order validation, the
    # duplicate guard, rate limits, position reconciliation, orphan sweeps.
    venue = LiveExecutionAdapter(config, PolymarketVenue.from_env(config))
    report = venue.recover(engine)
    if report["errors"]:
        venue.close()
        raise LiveTradingDisabled("restart recovery could not confirm every old order is cancelled: "
                                  + "; ".join(report["errors"]))
    if not quiet and (report["orders_cancelled"] or report["unsent_dropped"]):
        print(f"recovered: cancelled {report['orders_cancelled']} resting order(s) from the last run "
              f"({report['orphans']} unknown to the saved state)", flush=True)
    # The fair value needs ~60 s of spot before a window to measure its beat,
    # so the feed is opened before the loop; the first window after start
    # quotes only once that history exists.
    strategy = config.strategy
    wants_fair = strategy.fair_edge > 0 or (strategy.quote_mode == "touch" and strategy.fair_guard_ticks > 0)
    spot_feed = SpotFeed() if wants_fair else None
    if not quiet:
        print(
            f"live loop split {strategy.split_size} "
            f"lead {strategy.split_lead_seconds}s "
            f"redeem {strategy.redeem_delay_seconds}s "
            f"merge {strategy.flatten_delay_seconds}s "
            f"mode {strategy.quote_mode} fair_edge {strategy.fair_edge} lean_cap {strategy.max_lean_shares}",
            flush=True,
        )
    try:
        run_loop(config, engine, venue, stop=stop, quiet=quiet, spot_feed=spot_feed)
    finally:
        if spot_feed is not None:
            spot_feed.close()
        venue.close()


def _dispatch(config: AppConfig, engine: Engine, venue: Venue, actions: list, quiet: bool = False) -> None:
    for action in actions:
        if action.kind not in {"PLACE", "CANCEL", "SPLIT", "MERGE", "REDEEM"}:
            continue
        payload = _payload(engine, action)
        if payload is None:
            continue
        _send(config, engine, venue, payload, quiet=quiet)


def _dispatch_resting_cancels(config: AppConfig, engine: Engine, venue: Venue, quiet: bool = False) -> None:
    """Flatten and stale-book pulls mark orders dead without a CANCEL action."""
    for market in engine.markets.values():
        for order in market.orders.values():
            if not order.exchange_id or order.live or order.cancel_sent:
                continue
            if order.remaining <= Decimal("0.000001"):
                # Fully filled: nothing rests on the exchange to cancel.
                order.cancel_sent = True
                continue
            _send(
                config,
                engine,
                venue,
                {
                    "kind": "CANCEL",
                    "slug": market.slug,
                    "order_id": order.order_id,
                    "exchange_id": order.exchange_id,
                },
                quiet=quiet,
            )


def crossed_book(exc: BaseException) -> bool:
    """A post-only ask refused because the bid reached it before it landed.

    Not a fault: the market moved between the tick's read and the send.
    Nothing traded, and the next tick quotes again from the new book."""
    if getattr(exc, "reason", "") == "POST_ONLY_WOULD_CROSS":
        return True
    return "crosses book" in str(exc).lower()


def _send(config: AppConfig, engine: Engine, venue: Venue, payload: dict, quiet: bool = False) -> None:
    try:
        external_id = send(config, payload, venue)
    except Exception as exc:
        message = _redact(str(exc))
        if payload["kind"] == "PLACE" and crossed_book(exc):
            engine._log({"event": "quote_crossed", "slug": payload["slug"], "order_id": payload.get("order_id", ""),
                         "outcome": payload.get("outcome"), "price": payload.get("price"), "error": message})
            _drop_local_order(engine, payload.get("order_id", ""))
            return
        engine._log(
            {
                "event": "send_fail",
                "slug": payload["slug"],
                "kind": payload["kind"],
                "order_id": payload.get("order_id", ""),
                "error": message,
            }
        )
        if not quiet:
            print(f"send failed {payload['kind']} {payload['slug']}: {message}", flush=True)
        if payload["kind"] == "PLACE":
            _drop_local_order(engine, payload.get("order_id", ""))
        elif payload["kind"] == "SPLIT":
            _undo_split(engine, payload)
        elif payload["kind"] == "MERGE":
            _undo_merge(engine, payload)
        elif payload["kind"] == "REDEEM":
            _undo_redeem(engine, payload)
        return
    if payload["kind"] == "PLACE":
        order = _find_order(engine, payload["order_id"])
        if order is not None:
            order.exchange_id = external_id
    if payload["kind"] == "CANCEL":
        order = _find_order(engine, payload.get("order_id", ""))
        if order is not None:
            order.cancel_sent = True
    engine._log(
        {
            "event": "send",
            "slug": payload["slug"],
            "kind": payload["kind"],
            "external_id": external_id,
            "order_id": payload.get("order_id", ""),
        }
    )
    if not quiet:
        print(f"sent {payload['kind']} {payload['slug']} {external_id}", flush=True)


def _payload(engine: Engine, action) -> dict | None:
    detail = action.detail
    base = {"kind": action.kind, "slug": action.slug}
    if action.kind == "PLACE":
        return {
            **base,
            "order_id": detail["order_id"],
            "outcome": detail["outcome"],
            "side": detail["side"],
            "price": detail["price"],
            "size": detail["size"],
        }
    if action.kind == "CANCEL":
        order = _find_order(engine, detail.get("order_id", ""))
        if order is None or not order.exchange_id:
            return None
        return {**base, "order_id": order.order_id, "exchange_id": order.exchange_id}
    if action.kind == "SPLIT":
        return {**base, "size": detail["size"]}
    if action.kind == "MERGE":
        if Decimal(detail.get("size") or "0") <= 0:
            return None
        return {**base, "size": detail["size"]}
    if action.kind == "REDEEM":
        # size and winner ride along so a failed send can be rolled back.
        return {**base, "size": detail.get("size", "0"), "winner": detail.get("winner", "")}
    return None


def _undo_split(engine: Engine, payload: dict) -> None:
    """The engine credits a mint before the chain accepts it. A revert undoes that."""
    market = engine.markets.get(payload["slug"])
    if market is None:
        return
    size = Decimal(str(payload.get("size") or "0"))
    if market.up >= size:
        market.up -= size
    if market.down >= size:
        market.down -= size
    market.cash += size
    market.split_size = max(market.split_size - size, Decimal("0"))
    if market.phase not in {Phase.HALTED, Phase.CLOSED}:
        engine.halt(market, "SPLIT_FAILED")


def _undo_merge(engine: Engine, payload: dict) -> None:
    """The engine books a merge before the chain confirms it. Put the pairs back
    and halt the market so the stranded tokens are visible, not reported as cash."""
    market = engine.markets.get(payload["slug"])
    if market is None:
        return
    size = Decimal(str(payload.get("size") or "0"))
    _unbook(engine, market)
    market.up += size
    market.down += size
    market.cash -= size
    market.merged -= size
    market.flatten_done = False
    engine.halt(market, "MERGE_FAILED")


def _undo_redeem(engine: Engine, payload: dict) -> None:
    """Same for a redeem: restore the winner tokens, drop the booked PnL, halt."""
    market = engine.markets.get(payload["slug"])
    if market is None:
        return
    size = Decimal(str(payload.get("size") or "0"))
    winner = str(payload.get("winner") or "")
    _unbook(engine, market)
    if winner in {"Up", "Down"} and size > 0:
        market.add(winner, size)
        market.cash -= size
        market.redeemed -= size
    market.flatten_done = False
    engine.halt(market, "REDEEM_FAILED")


def _unbook(engine: Engine, market) -> None:
    """Take a closed cycle's cash back out of today's realized PnL, once,
    before any rollback changes that cash. When a merge and a redeem both
    fail, the second rollback used to subtract a figure the first had already
    reduced, leaving the day's PnL too high and the daily loss limit late."""
    if market.pnl_booked:
        engine.risk_state.realized_pnl_today -= market.cash
        engine.risk_state.realized_total -= market.cash
        market.pnl_booked = False


def _find_order(engine: Engine, order_id: str):
    if not order_id:
        return None
    for market in engine.markets.values():
        order = market.orders.get(order_id)
        if order is not None:
            return order
    return None


def _drop_local_order(engine: Engine, order_id: str) -> None:
    order = _find_order(engine, order_id)
    if order is not None:
        order.live = False
        order.cancel_sent = True
