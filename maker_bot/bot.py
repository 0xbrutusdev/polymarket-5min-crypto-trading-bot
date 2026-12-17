"""One bot, two execution modes.

    python -m maker_bot.bot                 # simulation: real market data, paper venue
    python -m maker_bot.bot --hours 24      # stop after a day
    python -m maker_bot.bot --arm-live      # LIVE, only with every gate below

`Bot` wires the shared pieces (strategy, risk gate, engine, loop) to the
execution adapter for the configured mode and to an event bus the trading
terminal subscribes to. It is the only place that decides which adapter is
built, and it decides from `TRADING_MODE` alone:

    SIMULATION  ->  SimulatedExecutionAdapter   (default; cannot sign)
    LIVE        ->  LiveExecutionAdapter        (only when armed, see below)

Live trading takes four separate, explicit steps. Three are the existing
environment gates (`TRADING_MODE=LIVE`, `LIVE_TRADING_CONFIRM=YES`,
`POLYMARKET_PRIVATE_KEY`). The fourth is arming: `--arm-live` on the command
line, or typing the arming phrase in the terminal. A bot started in LIVE mode
without it stays DISARMED: it shows market data and the account check and
sends nothing.

Operator actions (pause, cancel all, emergency stop, a config change) are
queued to the loop thread; nothing outside that thread touches the engine.
"""

from __future__ import annotations

import dataclasses
import os
import queue
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

from maker_bot.config import AppConfig, RiskConfig, SimulationConfig, StrategyConfig, TradingMode, load_config, reset_runtime
from maker_bot.direction import assess
from maker_bot.events import EventBus
from maker_bot.execution import ClipSchedule
from maker_bot.live import LiveTradingDisabled, _redact, assert_live_allowed, live_preflight
from maker_bot.portfolio import Engine

ARM_PHRASE = "ARM LIVE"
PULSE_SECONDS = 0.5

# What an operator may change while the bot runs, and the range each value
# must stay inside. Anything not listed needs a restart. The trading mode,
# keys and paths are never changeable at runtime.
EDITABLE: dict[str, dict[str, tuple]] = {
    "strategy": {
        "split_size": (Decimal("5"), Decimal("100000")),
        "fair_edge": (Decimal("0"), Decimal("0.25")),
        "max_lean_shares": (Decimal("0"), Decimal("1000")),
        "quote_mode": ("fair", "touch"),
        "fair_gap_withhold_ticks": (0, 50),
        "quote_pause_final_seconds": (0, 240),
        "fill_cooldown_seconds": (0, 120),
        "requote_threshold_ticks": (0, 20),
        "requote_min_seconds": (0, 120),
        "underdog_min_price": (Decimal("0"), Decimal("0.5")),
        "rebalance_at_touch": (False, True),
        "lean_size_clamp": (False, True),
        "sticky_clip": (False, True),
    },
    "risk": {
        "max_position_per_outcome": (Decimal("5"), Decimal("1000000")),
        "max_order_size": (Decimal("5"), Decimal("100000")),
        "max_daily_loss": (Decimal("1"), Decimal("10000000")),
        "max_drawdown": (Decimal("1"), Decimal("10000000")),
        "max_total_exposure": (Decimal("5"), Decimal("10000000")),
        "max_open_markets": (1, 100),
        "max_orders_per_10s": (1, 1000),
        "stale_data_timeout_seconds": (1, 60),
        "jump_pause_seconds": (0, 300),
    },
    "simulation": {
        "queue_ahead": (Decimal("0"), Decimal("100000")),
        "queue_mode": ("fixed", "book"),
        "place_latency_ms": (0, 10000),
        "cancel_latency_ms": (0, 10000),
        "maker_fee_bps": (Decimal("0"), Decimal("1000")),
        "taker_fee_bps": (Decimal("0"), Decimal("1000")),
    },
}
# In LIVE a running bot may only be made safer: these risk limits can be
# lowered from the terminal, never raised, and nothing else can change.
LIVE_TIGHTEN_ONLY = frozenset({"max_position_per_outcome", "max_order_size", "max_daily_loss", "max_drawdown", "max_total_exposure",
                               "max_open_markets", "max_orders_per_10s"})


class ConfigRejected(ValueError):
    pass


class InstanceLock:
    """One bot per data directory.

    Two processes stepping the same state file would each believe they own
    the inventory and both would quote it. The lock is an OS file lock held
    for the life of the process, so a crash releases it and a stale file
    never blocks a restart.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise RuntimeError(
                f"another bot is already running on {self.path.parent} (lock {self.path.name} is held); "
                "stop it first, or give this one its own BOT_DATA_DIR"
            ) from None
        self._handle = handle

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()


def coerce_change(section: str, key: str, value: Any, current: Any) -> Any:
    """Validate one runtime config change and return it in the field's own type."""
    allowed = EDITABLE.get(section, {}).get(key)
    if allowed is None:
        raise ConfigRejected(f"{section}.{key} cannot be changed while the bot is running")
    if isinstance(current, bool):
        if isinstance(value, str):
            value = value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)
    if isinstance(current, str):
        text = str(value).strip().lower()
        if text not in allowed:
            raise ConfigRejected(f"{section}.{key} must be one of {', '.join(allowed)}")
        return text
    try:
        typed = Decimal(str(value)) if isinstance(current, Decimal) else int(str(value))
    except (ArithmeticError, ValueError):
        raise ConfigRejected(f"{section}.{key}: {value!r} is not a number") from None
    if isinstance(typed, Decimal) and not typed.is_finite():
        raise ConfigRejected(f"{section}.{key}: {value!r} is not a number")
    low, high = allowed
    if typed < low or typed > high:
        raise ConfigRejected(f"{section}.{key} must be between {low} and {high}")
    return typed


def apply_changes(config: AppConfig, changes: dict) -> tuple[AppConfig, list[dict]]:
    """A new config with `changes` ({section: {key: value}}) applied, and the
    list of what actually changed. Raises ConfigRejected and changes nothing
    if any value is refused."""
    sections = {"strategy": config.strategy, "risk": config.risk, "simulation": config.simulation}
    updated = dict(sections)
    applied: list[dict] = []
    for section, values in (changes or {}).items():
        if section not in sections or not isinstance(values, dict):
            raise ConfigRejected(f"unknown config section {section!r}")
        if section == "simulation" and config.live_enabled:
            raise ConfigRejected("simulation settings do not apply in LIVE mode")
        target = updated[section]
        for key, raw in values.items():
            if not hasattr(target, key):
                raise ConfigRejected(f"unknown setting {section}.{key}")
            before = getattr(target, key)
            after = coerce_change(section, key, raw, before)
            if after == before:
                continue
            if config.live_enabled:
                if section != "risk" or key not in LIVE_TIGHTEN_ONLY:
                    raise ConfigRejected(f"{section}.{key} cannot be changed while LIVE; restart with the new value")
                if after > before:
                    raise ConfigRejected(f"{section}.{key} can only be lowered while LIVE ({before} -> {after} raises it)")
            target = dataclasses.replace(target, **{key: after})
            applied.append({"section": section, "key": key, "from": str(before), "to": str(after)})
        updated[section] = target
    strategy: StrategyConfig = updated["strategy"]
    risk: RiskConfig = updated["risk"]
    if strategy.lean_size_clamp and 0 < strategy.max_lean_shares < strategy.min_order_size:
        raise ConfigRejected(f"lean_size_clamp needs max_lean_shares >= {strategy.min_order_size}")
    if strategy.split_size > risk.max_position_per_outcome:
        raise ConfigRejected(f"split_size {strategy.split_size} exceeds max_position_per_outcome {risk.max_position_per_outcome}")
    if strategy.split_size > risk.max_total_exposure:
        raise ConfigRejected(f"split_size {strategy.split_size} exceeds max_total_exposure {risk.max_total_exposure}")
    if not config.live_enabled and strategy.split_size * 3 > updated["simulation"].starting_balance:
        # Informational only for a running account; the ledger refuses a split it cannot pay for.
        pass
    return dataclasses.replace(config, strategy=strategy, risk=risk, simulation=updated["simulation"]), applied


def config_view(config: AppConfig) -> dict:
    """The running configuration as plain values, with what is editable."""

    def section(obj: Any) -> dict:
        out = {}
        for f in dataclasses.fields(obj):
            value = getattr(obj, f.name)
            out[f.name] = list(value) if isinstance(value, tuple) else (value if isinstance(value, (bool, int)) else str(value))
        return out

    editable = {name: sorted(keys) for name, keys in EDITABLE.items()}
    if config.live_enabled:
        editable = {"risk": sorted(LIVE_TIGHTEN_ONLY)}
    view = {"strategy": section(config.strategy), "risk": section(config.risk), "editable": editable,
            "tighten_only": config.live_enabled}
    if not config.live_enabled:
        view["simulation"] = section(config.simulation)
    return view


class Bot:
    """The running system: feeds, engine, adapter, loop, and operator controls."""

    def __init__(
        self,
        config: AppConfig | None = None,
        *,
        bus: EventBus | None = None,
        adapter: Any = None,
        market: Any = None,
        spot_feed: Any = None,
        chainlink: Any = None,
        arm_live: bool = False,
        lock: bool = True,
    ) -> None:
        self.config = config or load_config()
        self.bus = bus or EventBus()
        self.engine = self._new_engine()
        self.adapter = adapter
        self._clear_requested = threading.Event()
        self.market = market
        self.spot_feed = spot_feed
        self.chainlink = chainlink
        self.commands: "queue.Queue" = queue.Queue()
        self.stop_event = threading.Event()
        self._loop_stop = threading.Event()
        self._arm = threading.Event()
        if arm_live:
            self._arm.set()
        self._thread: threading.Thread | None = None
        self._pulse: threading.Thread | None = None
        self._lock = InstanceLock(self.config.runtime_dir / "bot.lock") if lock else None
        self._owns: list[Any] = []
        self.status = "STOPPED"
        self.error: str | None = None
        self.started_at = 0.0
        self.last_tick: tuple[int, int] | None = None
        self.recovery: dict = {}
        self.preflight: list[str] = []

    # --- lifecycle -----------------------------------------------------------

    @property
    def mode(self) -> TradingMode:
        return self.config.trading_mode

    @property
    def live_armed(self) -> bool:
        return self.config.live_enabled and self._arm.is_set()

    def _new_engine(self) -> Engine:
        engine = Engine(config=self.config, clips=ClipSchedule(self.config.strategy, seed=30))
        engine.sink = self.bus.publish
        return engine

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self.stop_event.clear()
        self._thread = threading.Thread(target=self.run, name="bot", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 45.0) -> None:
        self.stop_event.set()
        self._loop_stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def run(self) -> None:
        """Blocking. Returns when stopped or when the loop gives up."""
        self.started_at = time.time()
        self.status = "STARTING"
        self.error = None
        try:
            if self._lock is not None:
                self._lock.acquire()
            self._open_feeds()
            self._pulse = threading.Thread(target=self._pulse_loop, name="bot-pulse", daemon=True)
            self._pulse.start()
            if self.config.live_enabled:
                self._run_live()
            else:
                self._run_simulation()
            if self.status != "ERROR":
                self.status = "STOPPED"
        except Exception as exc:
            self.error = _redact(f"{type(exc).__name__}: {exc}")
            self.status = "ERROR"
            self._operator("bot_error", error=self.error)
        finally:
            self.stop_event.set()
            self._close()

    def _open_feeds(self) -> None:
        from maker_bot.marketdata import MarketFeed
        from maker_bot.spot import SpotCache
        from maker_bot.spotfeed import SpotFeed

        if self.market is None:
            self.market = MarketFeed(slug_prefix=self.config.strategy.slug_prefix)
            self._owns.append(self.market)
        if self.chainlink is None:
            self.chainlink = SpotCache()
            self._owns.append(self.chainlink)
        if self.spot_feed is None:
            self.spot_feed = SpotFeed(start=False)
            self._owns.append(self.spot_feed)
            seed_spot_history(self.spot_feed)
            self.spot_feed.start()
        self._follow(int(time.time()))

    def _follow(self, now: int) -> None:
        window = self.config.strategy.window_seconds
        current = now - (now % window)
        if self.market is not None:
            self.market.follow(f"{self.config.strategy.slug_prefix}-{current}", current)
        if self.chainlink is not None:
            self.chainlink.follow(current)

    def _run_simulation(self) -> None:
        from maker_bot.loop import run_loop
        from maker_bot.simadapter import SimulatedExecutionAdapter

        while not self.stop_event.is_set():
            loop_stop = self._loop_stop = threading.Event()
            created = self.adapter is None
            if created:
                self.adapter = SimulatedExecutionAdapter(self.config, market=self.market, chainlink=self.chainlink,
                                                         bus=self.bus)
            self.engine.load()
            self.recovery = self.adapter.recover(self.engine)
            self._operator("bot_start", mode="SIMULATION", recovery=self.recovery)
            self.status = "RUNNING"
            run_loop(self.config, self.engine, self.adapter, stop=loop_stop, quiet=True,
                     spot_feed=self.spot_feed, commands=self.commands, on_tick=self._on_tick)
            if not self._clear_requested.is_set() or self.stop_event.is_set():
                return
            # "Clear history": the loop has stopped and written its last
            # state. Start again from nothing, with a fresh paper account.
            self.status = "STARTING"
            self._drain_commands()
            if created:
                try:
                    self.adapter.close()
                except Exception:
                    pass
                self.adapter = None
            self._clear_now()

    def _run_live(self) -> None:
        """LIVE: wait, disarmed, until an operator arms; run; disarm on stop."""
        from maker_bot.loop import run_loop

        while not self.stop_event.is_set():
            self.status = "DISARMED"
            if not self._arm.is_set():
                self._operator("live_disarmed", note="LIVE mode is configured but not armed; nothing will be sent")
            while not self._arm.wait(0.5):
                if self.stop_event.is_set():
                    return
            if self.stop_event.is_set():
                return
            # Made before the slow arming steps, so a disarm or a stop that
            # arrives during them stops the loop that would follow.
            loop_stop = self._loop_stop = threading.Event()
            created = self.adapter is None
            adapter = self.adapter
            try:
                assert_live_allowed(self.config)
                if adapter is None:
                    from maker_bot.liveadapter import LiveExecutionAdapter

                    adapter = LiveExecutionAdapter.from_env(self.config, bus=self.bus, market=self.market)
                self.engine.load()
                collateral = None
                try:
                    adapter.refresh_account()
                    collateral = adapter.collateral()
                except Exception:
                    pass
                self.preflight = live_preflight(self.config, collateral=collateral, open_markets=self.engine.open_count(),
                                                expected=self.engine.free_capital())
                if self.preflight:
                    raise LiveTradingDisabled("; ".join(self.preflight))
                self.recovery = adapter.recover(self.engine)
                if self.recovery.get("errors"):
                    # An order from the last run may still be resting unpriced.
                    raise LiveTradingDisabled("restart recovery could not confirm every old order is cancelled: "
                                              + "; ".join(self.recovery["errors"]))
                if self.stop_event.is_set() or loop_stop.is_set() or not self._arm.is_set():
                    raise LiveTradingDisabled("disarmed while arming; nothing was sent")
                self.adapter = adapter
            except Exception as exc:
                self.error = _redact(f"{type(exc).__name__}: {exc}")
                self._operator("live_arm_refused", error=self.error)
                self._arm.clear()
                if created and adapter is not None:
                    try:
                        adapter.close()
                    except Exception:
                        pass
                continue
            self.error = None
            self._drain_commands()  # nothing queued for an earlier loop may run in this one
            self._operator("bot_start", mode="LIVE", recovery=self.recovery)
            self.status = "RUNNING"
            try:
                run_loop(self.config, self.engine, self.adapter, stop=loop_stop, quiet=True,
                         spot_feed=self.spot_feed, commands=self.commands, on_tick=self._on_tick)
            finally:
                self._arm.clear()
                self.status = "DISARMED"
                self._drain_commands()
                try:
                    self.adapter.close()
                except Exception:
                    pass
                self.adapter = None
                self._operator("live_disarmed", note="the live loop stopped; resting orders were cancelled")

    def _drain_commands(self) -> None:
        while True:
            try:
                self.commands.get_nowait()
            except queue.Empty:
                return

    def _close(self) -> None:
        for closer in (self.adapter, *reversed(self._owns)):
            if closer is None:
                continue
            try:
                closer.close()
            except Exception:
                pass
        self._owns.clear()
        if self._lock is not None:
            self._lock.release()

    # --- live arming -------------------------------------------------------------

    def arm_live(self, phrase: str) -> None:
        """The fourth gate. Raises unless LIVE is configured, every
        environment gate is set, and `phrase` is the arming phrase."""
        if not self.config.live_enabled:
            raise LiveTradingDisabled("TRADING_MODE is SIMULATION; live trading cannot be armed from here")
        assert_live_allowed(self.config)
        if phrase.strip() != ARM_PHRASE:
            raise LiveTradingDisabled(f"type {ARM_PHRASE!r} exactly to arm live trading")
        self._arm.set()

    def disarm_live(self) -> None:
        """Stop the live loop. Its exit path cancels every resting order."""
        self._arm.clear()
        self._loop_stop.set()

    # --- operator controls ---------------------------------------------------------

    def clear_history(self) -> None:
        """Archive the trading history and start from a clean slate.

        The decision log, engine state, order history and (in simulation) the
        paper account are moved to `archive/<time>/`; the terminal's tables,
        PnL and the loss counters behind MAX_DAILY_LOSS and MAX_DRAWDOWN start
        again from zero. Nothing on the exchange or in the wallet is touched.

        LIVE: refused while armed, because a running loop holds open
        positions the engine must keep tracking. SIMULATION: the loop is
        stopped, cleared and restarted with the starting balance.
        """
        if self.config.live_enabled:
            if self.status == "RUNNING" or self._arm.is_set():
                raise LiveTradingDisabled("disarm live trading first; history cannot be cleared while the bot is trading")
            self._clear_now()
            return
        if self.status == "RUNNING":
            self._clear_requested.set()
            self._loop_stop.set()
        else:
            self._clear_now()

    def _clear_now(self) -> None:
        from maker_bot.config import archive_runtime

        archived = archive_runtime(self.config)
        self.engine = self._new_engine()
        self.last_tick = None
        self.recovery = {}
        self._clear_requested.clear()
        self._operator("history_cleared", archive=archived or "")

    def pause(self) -> None:
        self._command("pause", lambda engine, venue: setattr(engine, "paused", True))

    def resume(self) -> None:
        self._command("resume", lambda engine, venue: setattr(engine, "paused", False))

    def cancel_all(self) -> None:
        """Pull every resting order now and pause, so they are not re-placed."""

        def run(engine: Engine, venue: Any) -> None:
            engine.paused = True
            for market in engine.markets.values():
                engine._cancel_all(market, "operator")

        self._command("cancel_all", run)

    def emergency_stop(self, on: bool = True) -> None:
        """Create or remove the emergency-stop file. With it present the
        engine halts every open market and places nothing."""
        path = Path(self.config.emergency_stop_path)
        if on:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"set from the terminal at {time.strftime('%Y-%m-%d %H:%M:%S')}\n", encoding="utf-8")
        elif path.exists():
            path.unlink()
        self._operator("emergency_stop" if on else "emergency_stop_cleared")

    def update_config(self, changes: dict) -> list[dict]:
        """Validate `changes` now, apply them on the loop thread before its
        next tick. Returns what will change. Runtime only: a restart reads
        the environment again."""
        _checked, applied = apply_changes(self.engine.config, changes)
        if not applied:
            return []

        def run(engine: Engine, venue: Any) -> None:
            # Applied again here, on the loop thread, to the config as it is
            # now: two changes sent in the same second must both hold.
            config, _ = apply_changes(engine.config, changes)
            engine.config = config
            self.config = config
            if hasattr(venue, "sim"):
                venue.sim = config.simulation
                venue.config = config
            elif hasattr(venue, "config"):
                venue.config = config

        self._command("config_change", run, changes=applied)
        return applied

    def _command(self, action: str, run, **detail) -> None:
        def wrapped(engine: Engine, venue: Any) -> None:
            run(engine, venue)
            engine._log({"event": "operator", "slug": "", "ts": int(time.time()), "action": action, **detail})

        if self.status == "RUNNING":
            self.commands.put(wrapped)
        else:
            # No loop is stepping the engine; apply it here so a pause set
            # before start, or while disarmed, still holds when it runs.
            wrapped(self.engine, self.adapter)

    def _operator(self, action: str, **detail) -> None:
        self.bus.publish({"event": "operator", "slug": "", "ts": int(time.time()), "action": action, **detail})

    # --- snapshots ---------------------------------------------------------------

    def _on_tick(self, now: int, tick_ms: int) -> None:
        self.last_tick = (now, tick_ms)

    def _pulse_loop(self) -> None:
        """Publish the market view twice a second. Reads only; the loop never waits on it."""
        while not self.stop_event.is_set():
            try:
                self._follow(int(time.time()))
                self.bus.publish(self.market_snapshot())
            except Exception as exc:
                self.bus.publish({"event": "adapter_error", "slug": "", "ts": time.time(),
                                  "error": f"pulse: {type(exc).__name__}: {exc}"[:200]})
            self.stop_event.wait(PULSE_SECONDS)

    def market_snapshot(self) -> dict:
        return market_snapshot(self.config, self.market, self.spot_feed, self.chainlink, engine=self.engine,
                               last_tick=self.last_tick)

    def account_snapshot(self) -> dict:
        adapter = self.adapter
        if adapter is None:
            return {"kind": "none"}
        capital = self._capital_view()
        if getattr(adapter, "simulated", False):
            return {"kind": "simulated", **adapter.account(), "capital": capital}
        collateral = adapter.collateral()
        return {"kind": "live", "usdc": str(collateral) if collateral is not None else None,
                "funder": self.config.funder, "capital": capital}

    def _capital_view(self) -> dict | None:
        """What the bot is sized from, when TRADING_CAPITAL is set."""
        engine = self.engine
        equity = engine.equity()
        if equity is None:
            return None
        return {"capital": str(engine.config.trading_capital), "equity": str(equity),
                "realized": str(engine.risk_state.realized_total), "next_split": str(engine.mint_size()),
                "stopped": engine.drawdown_breached()}

    def status_snapshot(self) -> dict:
        return {
            "status": self.status,
            "mode": self.mode.value,
            "live_armed": self.live_armed,
            "paused": self.engine.paused,
            "emergency": Path(self.config.emergency_stop_path).exists(),
            "error": self.error,
            "started_at": self.started_at,
            "recovery": self.recovery,
            "preflight": self.preflight,
            "arm_phrase": ARM_PHRASE if self.config.live_enabled else None,
        }


def seed_spot_history(feed: Any, now: int | None = None, window_seconds: int = 300) -> bool:
    """Load the last few minutes of Binance 1-second closes into a spot feed,
    so the window in progress has a price to beat and a realised volatility
    from the first tick instead of after the next boundary."""
    from maker_bot.backtest import fetch_spot

    now = int(time.time()) if now is None else now
    try:
        for ts, price in fetch_spot(now - (now % window_seconds), window_seconds):
            feed.record(price, ts + 0.999)
        if feed.source == "none":
            feed.source = "binance-1s-klines"
        return True
    except Exception as exc:  # network: the feed fills in as it runs
        feed.error = f"{type(exc).__name__}: {exc}"[:120]
        return False


def market_snapshot(config: AppConfig, market: Any, spot_feed: Any, chainlink: Any, *, engine: Engine | None = None,
                    last_tick: tuple[int, int] | None = None) -> dict:
    """The market as the terminal draws it: clock, spot, fair value, both
    ladders and the recent trades. Pure reads."""
    wall = time.time()
    now = int(wall)
    window = config.strategy.window_seconds
    current = now - (now % window)
    slug = f"{config.strategy.slug_prefix}-{current}"
    out: dict = {"event": "market", "ts": wall, "slug": slug, "window_start": current,
                 "seconds_left": current + window - now, "window_seconds": window}
    if spot_feed is not None:
        price, age = spot_feed.price(wall)
        beat = spot_feed.beat_for(current)
        sigma = spot_feed.sigma()
        out.update({"btc": str(price) if price is not None else None,
                    "btc_age_s": None if price is None else round(age, 2),
                    "beat": str(beat) if beat is not None else None,
                    "sigma": sigma, "spot_source": spot_feed.source, "spot_error": spot_feed.error})
        if price is not None and beat is not None:
            from maker_bot.strategy import fair_up, sigma_per_second

            fair = fair_up(price, beat, current + window - now,
                           sigma if sigma is not None else sigma_per_second(config.strategy.fair_vol_annual))
            out["fair_up"] = str(fair)
    if chainlink is not None:
        twap, cl_beat, beat_window, error = chainlink.snapshot()
        if beat_window != current:
            cl_beat = chainlink.price_for(current)
        out.update({"chainlink": str(twap) if twap is not None else None,
                    "chainlink_beat": str(cl_beat) if cl_beat is not None else None,
                    "chainlink_error": error,
                    "chainlink_age_s": round(wall - chainlink.asof, 1) if getattr(chainlink, "asof", 0) else None})
    if market is not None:
        out["depth"] = market.depth(12, slug=slug)
        out["trades"] = market.recent_trades(50, slug=slug)
        out["md"] = market.health()
        flow = getattr(market, "flow", None)
        if flow is not None:
            try:
                seen = flow(slug=slug)
                fair = out.get("fair_up")
                out["direction"] = assess(now=wall, trades=seen["trades"], window_flow=seen["window"],
                                          depth=out["depth"], fair_up=float(fair) if fair is not None else None)
            except Exception:
                out["direction"] = None
    if engine is not None:
        position = engine.markets.get(slug)
        if position is not None and position.last_fair is not None:
            out["engine_fair_up"] = str(position.last_fair)
    if last_tick is not None:
        out["tick_at"], out["tick_ms"] = last_tick
    return out


def main(argv: list[str] | None = None) -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Run the bot headless in the configured mode (default: simulation)")
    parser.add_argument("--hours", type=float, default=0, help="stop after this long; 0 runs until Ctrl+C or the STOP file")
    parser.add_argument("--init", action="store_true", help="clear this mode's log, state and simulated account first")
    parser.add_argument("--arm-live", action="store_true",
                        help="LIVE only: arm real trading at start (needs TRADING_MODE=LIVE, LIVE_TRADING_CONFIRM=YES and the key)")
    args = parser.parse_args(argv)
    config = load_config()
    if args.arm_live and not config.live_enabled:
        raise SystemExit("--arm-live needs TRADING_MODE=LIVE; simulation is the default and needs no flag")
    if config.live_enabled and not args.arm_live:
        raise SystemExit("TRADING_MODE=LIVE: pass --arm-live to send real orders, or use python -m maker_bot.terminal "
                         "to watch disarmed. Nothing was sent.")
    if args.init:
        reset_runtime(config)
    stop_file = config.runtime_dir.parent / "STOP"
    if stop_file.exists():
        stop_file.unlink()
    bot = Bot(config, arm_live=args.arm_live)
    s = config.strategy
    print(f"{config.trading_mode.value} -> {config.decision_log_path}  mode {s.quote_mode} fair_edge {s.fair_edge} "
          f"split {s.split_size} lean {s.max_lean_shares}"
          + ("" if config.live_enabled else f"  balance {config.simulation.starting_balance} queue "
             f"{config.simulation.queue_ahead} ({config.simulation.queue_mode}) latency "
             f"{config.simulation.place_latency_ms}/{config.simulation.cancel_latency_ms} ms"), flush=True)
    deadline = time.time() + args.hours * 3600 if args.hours > 0 else None
    bot.start()
    try:
        while bot._thread is not None and bot._thread.is_alive():
            if stop_file.exists() or (deadline is not None and time.time() >= deadline):
                break
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    bot.stop()
    print(f"stopped: {bot.error}" if bot.error else "done", flush=True)


if __name__ == "__main__":
    main()
