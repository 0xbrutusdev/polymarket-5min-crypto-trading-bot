"""The bot orchestrator: modes, arming, operator controls, restart safety."""

import dataclasses
import queue
import time
from decimal import Decimal
from pathlib import Path

import pytest

from maker_bot.bot import (ARM_PHRASE, Bot, ConfigRejected, InstanceLock, apply_changes, config_view, main)
from maker_bot.config import TradingMode
from maker_bot.events import EventBus
from maker_bot.live import LiveTradingDisabled
from maker_bot.liveadapter import LiveExecutionAdapter
from maker_bot.loop import run_loop
from maker_bot.marketdata import MarketFeed
from maker_bot.models import Phase
from maker_bot.simadapter import SimulatedExecutionAdapter
from maker_bot.spotfeed import SpotFeed

from conftest import BASE, WINDOW, FakeVenue, book_at, events, make_config, make_engine
from test_liveadapter import Venue

D = Decimal


class NoChainlink:
    asof = 0

    def follow(self, start): pass
    def snapshot(self): return None, None, None, None
    def price_for(self, start): return None
    def remember(self, *args, **kwargs): pass
    def close(self): pass


def _wait(predicate, seconds=8.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _sim_bot(tmp_path, **kwargs):
    config = make_config(tmp_path)
    bus = EventBus()
    feed = MarketFeed(start=False)
    adapter = SimulatedExecutionAdapter(config, market=feed, bus=bus, resolver=lambda start: (False, None))
    return Bot(config, bus=bus, adapter=adapter, market=feed, spot_feed=SpotFeed(start=False), chainlink=NoChainlink(), **kwargs)


# --- runtime configuration ------------------------------------------------------


def test_config_changes_are_validated_as_a_whole(tmp_path):
    config = make_config(tmp_path)
    updated, applied = apply_changes(config, {"strategy": {"split_size": "500", "quote_mode": "TOUCH"},
                                              "risk": {"max_open_markets": 2}, "simulation": {"queue_ahead": "50"}})
    assert updated.strategy.split_size == D("500") and updated.risk.max_open_markets == 2
    assert updated.simulation.queue_ahead == D("50")
    assert {"section": "strategy", "key": "split_size", "from": "750", "to": "500"} in applied
    assert config.strategy.split_size == D("750")  # the original is untouched
    assert apply_changes(config, {"strategy": {"split_size": "750"}})[1] == []
    for bad in ({"strategy": {"split_size": "-1"}}, {"strategy": {"split_size": "abc"}},
                {"strategy": {"window_seconds": 60}}, {"strategy": {"nope": 1}}, {"wallet": {"key": "x"}},
                {"strategy": {"quote_mode": "yolo"}}, {"risk": {"max_position_per_outcome": "100"}},
                {"strategy": {"split_size": "NaN"}}, {"risk": {"max_open_markets": "1.5"}}):
        with pytest.raises(ConfigRejected):
            apply_changes(config, bad)


def test_live_config_can_only_be_tightened(tmp_path):
    config = make_config(tmp_path, TradingMode.LIVE)
    updated, applied = apply_changes(config, {"risk": {"max_daily_loss": "10"}})
    assert updated.risk.max_daily_loss == D("10") and len(applied) == 1
    for bad in ({"risk": {"max_daily_loss": "100000"}}, {"strategy": {"fair_edge": "0.01"}},
                {"risk": {"stale_data_timeout_seconds": 30}}, {"simulation": {"queue_ahead": "1"}}):
        with pytest.raises(ConfigRejected):
            apply_changes(config, bad)
    view = config_view(config)
    assert view["tighten_only"] and "simulation" not in view and list(view["editable"]) == ["risk"]
    assert "simulation" in config_view(make_config(tmp_path))


# --- one bot per data directory ---------------------------------------------------


def test_instance_lock_is_exclusive_and_released(tmp_path):
    first, second = InstanceLock(tmp_path / "bot.lock"), InstanceLock(tmp_path / "bot.lock")
    first.acquire()
    with pytest.raises(RuntimeError, match="already running"):
        second.acquire()
    first.release()
    second.acquire()
    second.release()


# --- simulation --------------------------------------------------------------------


def test_simulated_bot_runs_takes_commands_and_stops_cleanly(tmp_path, sim_env):
    bot = _sim_bot(tmp_path)
    events_seen = bot.bus.subscribe(maxsize=10_000)
    bot.start()
    try:
        assert _wait(lambda: bot.status == "RUNNING" and bot.last_tick is not None)
        assert bot.mode is TradingMode.SIMULATION and not bot.live_armed
        assert bot.status_snapshot()["arm_phrase"] is None
        assert bot.account_snapshot()["kind"] == "simulated"

        other = _sim_bot(tmp_path)  # a second bot on the same files
        other.run()
        assert other.status == "ERROR" and "already running" in other.error

        bot.pause()
        assert _wait(lambda: bot.engine.paused)
        applied = bot.update_config({"strategy": {"split_size": "500"}, "simulation": {"queue_ahead": "10"}})
        assert len(applied) == 2
        assert _wait(lambda: bot.engine.config.strategy.split_size == D("500") and bot.adapter.sim.queue_ahead == D("10"))
        with pytest.raises(ConfigRejected):
            bot.update_config({"strategy": {"split_size": "99999999"}})
        bot.resume()
        assert _wait(lambda: not bot.engine.paused)
        bot.emergency_stop(True)
        assert bot.status_snapshot()["emergency"]
        bot.emergency_stop(False)
        assert not bot.status_snapshot()["emergency"]
        with pytest.raises(LiveTradingDisabled):
            bot.arm_live(ARM_PHRASE)  # there is no way from a simulation to live
    finally:
        bot.stop()
    assert bot.status == "STOPPED" and bot.error is None
    seen = [r for _, r in events_seen.drain()]
    assert any(r["event"] == "market" for r in seen)
    actions = [r["action"] for r in seen if r["event"] == "operator"]
    assert {"bot_start", "pause", "config_change", "resume", "emergency_stop"} <= set(actions)
    InstanceLock(Path(bot.config.runtime_dir) / "bot.lock").acquire()  # released on stop


def test_cancel_all_pulls_quotes_and_pauses(tmp_path, sim_env):
    engine = make_engine(tmp_path)
    m = engine.ensure(BASE)
    m.phase = Phase.QUOTING; m.split_submitted = True; m.split_size = D("750"); m.up = m.down = D("750"); m.cash = D("-750")
    venue = FakeVenue(); venue.simulated = True
    clock = iter(range(BASE + 5, BASE + 50))
    run_loop(engine.config, engine, venue, now_fn=lambda: next(clock), sleep=lambda s: None, cycles=2, quiet=True, cancel_on_exit=False)
    assert engine.live_orders()
    bot = Bot(engine.config, lock=False)
    bot.engine = engine
    bot.status = "RUNNING"
    bot.cancel_all()
    boom = lambda engine, venue: (_ for _ in ()).throw(RuntimeError("bad command"))
    bot.commands.put(boom)
    run_loop(engine.config, engine, venue, now_fn=lambda: next(clock), sleep=lambda s: None, cycles=3, quiet=True,
             cancel_on_exit=False, commands=bot.commands)
    assert engine.paused and not engine.live_orders()
    assert [p["kind"] for p in venue.sent].count("CANCEL") == 2
    assert events(engine, "command_error") and not events(engine, "loop_error")  # a bad command does not stop the tick
    places = len(events(engine, "place"))
    run_loop(engine.config, engine, venue, now_fn=lambda: next(clock), sleep=lambda s: None, cycles=5, quiet=True, cancel_on_exit=False)
    assert len(events(engine, "place")) == places  # paused: nothing is re-placed
    engine.paused = False
    run_loop(engine.config, engine, venue, now_fn=lambda: next(clock), sleep=lambda s: None, cycles=2, quiet=True, cancel_on_exit=False)
    assert engine.live_orders()


# --- live arming ---------------------------------------------------------------------


def test_live_bot_stays_disarmed_until_the_phrase_and_preflight_pass(tmp_path, live_env, monkeypatch):
    config = make_config(tmp_path, TradingMode.LIVE)
    venue = Venue()
    adapter = LiveExecutionAdapter(config, venue, monitor=False)
    bot = Bot(config, adapter=adapter, market=MarketFeed(start=False), spot_feed=SpotFeed(start=False), chainlink=NoChainlink())
    bot.start()
    try:
        assert _wait(lambda: bot.status == "DISARMED")
        time.sleep(1.2)
        assert venue.sent == [] and venue.client.cancelled == []  # configured for live, armed for nothing
        assert bot.status_snapshot()["arm_phrase"] == ARM_PHRASE
        with pytest.raises(LiveTradingDisabled):
            bot.arm_live("arm live please")
        assert not bot.live_armed

        # Right phrase, but the preflight refuses (unvalidated touch quoting): still nothing sent.
        bot.arm_live(ARM_PHRASE)
        assert _wait(lambda: bot.error is not None and not bot.live_armed)
        assert "touch quoting" in bot.error and bot.status == "DISARMED" and venue.sent == []

        monkeypatch.setenv("ALLOW_TOUCH_QUOTING", "YES")
        bot.arm_live(ARM_PHRASE)
        assert _wait(lambda: bot.status == "RUNNING" and bot.last_tick is not None)
        assert bot.live_armed and bot.account_snapshot()["kind"] == "live"
        with pytest.raises(ConfigRejected):
            bot.update_config({"risk": {"max_daily_loss": "999999"}})

        bot.disarm_live()
        assert _wait(lambda: bot.status == "DISARMED" and not bot.live_armed)
    finally:
        bot.stop()
    assert not bot.live_armed  # stopping never leaves the gate open for a later start


def test_arming_needs_the_environment_gates_too(tmp_path, live_env, monkeypatch):
    bot = Bot(make_config(tmp_path, TradingMode.LIVE), lock=False)
    monkeypatch.delenv("LIVE_TRADING_CONFIRM")
    with pytest.raises(LiveTradingDisabled):
        bot.arm_live(ARM_PHRASE)
    assert not bot.live_armed


def test_command_line_never_starts_live_by_accident(sim_env, monkeypatch):
    with pytest.raises(SystemExit, match="needs TRADING_MODE=LIVE"):
        main(["--arm-live"])
    monkeypatch.setenv("TRADING_MODE", "LIVE")
    with pytest.raises(SystemExit, match="Nothing was sent"):
        main([])


# --- engine additions ------------------------------------------------------------------


def test_engine_pause_blocks_new_mints(tmp_path):
    engine = make_engine(tmp_path)
    engine.paused = True
    now = BASE + 10  # inside the mint lead of the next window
    actions = engine.step(now=now, book=book_at(now), last_up_trade=None, resolved=False, winner=None, emergency_stop=False)
    assert not [a for a in actions if a.kind == "SPLIT"]
    engine.paused = False
    actions = engine.step(now=now + 1, book=book_at(now + 1), last_up_trade=None, resolved=False, winner=None, emergency_stop=False)
    assert [a for a in actions if a.kind == "SPLIT"]


def test_engine_state_is_written_atomically_and_a_corrupt_file_refuses_to_start(tmp_path):
    engine = make_engine(tmp_path)
    m = engine.ensure(BASE)
    m.phase = Phase.QUOTING; m.split_submitted = True; m.split_size = D("750"); m.up = m.down = D("750")
    engine.save()
    path = Path(engine.config.state_path)
    stamp = path.stat().st_mtime_ns
    engine.save()  # nothing changed: nothing rewritten
    assert path.stat().st_mtime_ns == stamp and not list(path.parent.glob("*.tmp"))
    again = make_engine(tmp_path)
    again.load()
    assert again.markets[m.slug].up == D("750")
    path.write_text(path.read_text()[:40])  # a write cut off mid-file
    with pytest.raises(RuntimeError, match="not valid JSON"):
        make_engine(tmp_path).load()


def test_engine_forgets_old_settled_windows_but_never_ones_holding_tokens(tmp_path):
    engine = make_engine(tmp_path)
    old_closed = engine.ensure(BASE - 40 * WINDOW)
    old_closed.phase = Phase.CLOSED; old_closed.pnl_booked = True; old_closed.split_submitted = True
    old_held = engine.ensure(BASE - 41 * WINDOW)
    old_held.phase = Phase.REDEEM_PENDING; old_held.split_submitted = True; old_held.up = D("5")
    recent = engine.ensure(BASE - 2 * WINDOW)
    recent.phase = Phase.CLOSED; recent.pnl_booked = True; recent.split_submitted = True
    assert engine.prune(BASE) == 1
    assert old_closed.slug not in engine.markets and old_held.slug in engine.markets and recent.slug in engine.markets


def test_two_config_changes_in_one_tick_both_hold(tmp_path, sim_env):
    engine = make_engine(tmp_path)
    venue = FakeVenue(); venue.simulated = True
    bot = Bot(engine.config, lock=False)
    bot.engine = engine
    bot.status = "RUNNING"
    bot.update_config({"risk": {"max_order_size": "10"}})
    bot.update_config({"risk": {"max_daily_loss": "50"}})  # built before the first one was applied
    clock = iter(range(BASE + 5, BASE + 10))
    run_loop(engine.config, engine, venue, now_fn=lambda: next(clock), sleep=lambda s: None, cycles=1, quiet=True,
             cancel_on_exit=False, commands=bot.commands)
    assert (engine.config.risk.max_order_size, engine.config.risk.max_daily_loss) == (D("10"), D("50"))


def test_a_disarm_during_arming_stops_the_loop_before_it_sends(tmp_path, live_env, monkeypatch):
    monkeypatch.setenv("ALLOW_TOUCH_QUOTING", "YES")
    config = make_config(tmp_path, TradingMode.LIVE)
    venue = Venue()
    adapter = LiveExecutionAdapter(config, venue, monitor=False)
    bot = Bot(config, adapter=adapter, market=MarketFeed(start=False), spot_feed=SpotFeed(start=False), chainlink=NoChainlink())
    slow = adapter.recover

    def recover(engine):
        bot.disarm_live()  # the operator changes their mind while recovery is still running
        return slow(engine)

    adapter.recover = recover
    bot.start()
    try:
        assert _wait(lambda: bot.status == "DISARMED")
        bot.arm_live(ARM_PHRASE)
        assert _wait(lambda: bot.error is not None)
        time.sleep(1.5)
        assert "disarmed while arming" in bot.error and bot.status == "DISARMED" and not bot.live_armed
        assert venue.sent == []
    finally:
        bot.stop()


# --- clear history ----------------------------------------------------------------


def _seed_history(config):
    Path(config.runtime_dir).mkdir(parents=True, exist_ok=True)
    Path(config.decision_log_path).write_text('{"event":"cycle_closed","slug":"x","ts":1}\n', encoding="utf-8")
    Path(config.orders_log_path).write_text("{}\n", encoding="utf-8")


def test_clear_history_restarts_a_running_simulation_from_nothing(tmp_path, sim_env):
    config = make_config(tmp_path)
    bot = Bot(config, market=MarketFeed(start=False), spot_feed=SpotFeed(start=False), chainlink=NoChainlink())
    seen = bot.bus.subscribe(maxsize=10_000)
    bot.start()
    try:
        assert _wait(lambda: bot.status == "RUNNING" and bot.last_tick is not None)
        assert _wait(lambda: Path(config.state_path).exists())
        old_engine = bot.engine
        old_engine.risk_state.realized_total = D("-12")
        bot.clear_history()
        assert _wait(lambda: bot.engine is not old_engine and bot.status == "RUNNING" and bot.last_tick is not None)
        assert bot.engine.risk_state.realized_total == 0 and not bot.engine.paused
    finally:
        bot.stop()
    actions = [r["action"] for _, r in seen.drain() if r["event"] == "operator"]
    assert actions.count("bot_start") == 2 and "history_cleared" in actions
    archives = list((Path(config.runtime_dir) / "archive").iterdir())
    assert len(archives) == 1 and (archives[0] / "state.json").exists()  # moved aside, not deleted


def test_clear_history_in_live_is_refused_while_armed_and_archives_when_disarmed(tmp_path, live_env):
    config = make_config(tmp_path, TradingMode.LIVE)
    _seed_history(config)
    bot = Bot(config, lock=False)
    bot._arm.set()
    with pytest.raises(LiveTradingDisabled, match="disarm"):
        bot.clear_history()
    assert Path(config.decision_log_path).exists()
    bot._arm.clear()
    old_engine = bot.engine
    bot.clear_history()
    assert bot.engine is not old_engine
    assert not Path(config.decision_log_path).exists() and not Path(config.orders_log_path).exists()
    archive = next((Path(config.runtime_dir) / "archive").iterdir())
    assert (archive / "decisions.jsonl").read_text(encoding="utf-8").startswith('{"event":"cycle_closed"')
    bot.clear_history()  # nothing left: still fine


def test_terminal_state_forgets_history_but_keeps_the_market(tmp_path):
    from maker_bot.terminal.state import TerminalState

    state = TerminalState()
    state.market = {"slug": "m"}
    state.apply({"event": "fill", "slug": "btc-updown-5m-300", "ts": 1, "outcome": "Up", "price": "0.5", "size": "5", "order_id": "o"})
    state.apply({"event": "operator", "slug": "", "ts": 2, "action": "pause"})
    assert state.fills.items and state.logs.items
    last = state.fills.last
    state.apply({"event": "operator", "slug": "", "ts": 3, "action": "history_cleared"})
    assert not state.fills.items and state.fills.last == last
    assert state.market == {"slug": "m"} and state._realized == 0.0
    assert [item["event"] for _, item in state.logs.items] == ["history_cleared"] or len(state.logs.items) <= 1
