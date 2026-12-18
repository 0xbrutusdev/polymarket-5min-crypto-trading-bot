"""Trading by capital: the mint follows what the account is worth, a total
drawdown stops it, and both modes read the same figures."""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from maker_bot.config import CapitalPlan, RiskConfig, SimulationConfig, StrategyConfig, TradingMode
from maker_bot.execution import ClipSchedule
from maker_bot.ledger import Ledger
from maker_bot.live import live_preflight
from maker_bot.loop import _unbook
from maker_bot.models import Phase
from maker_bot.portfolio import Engine
from maker_bot.simadapter import SimulatedExecutionAdapter

from conftest import BASE, book_at, events, make_config

MINT_AT = BASE - 293


def capital_engine(tmp_path, capital: str = "200", mode: TradingMode = TradingMode.SIMULATION, **risk) -> Engine:
    plan = CapitalPlan.from_capital(Decimal(capital))
    limits = dict(max_position_per_outcome=plan.max_position_per_outcome, max_order_size=plan.max_order_size,
                  max_daily_loss=plan.max_daily_loss, max_drawdown=plan.max_drawdown,
                  max_total_exposure=plan.max_total_exposure, max_open_markets=plan.max_open_markets)
    limits.update(risk)
    strategy = StrategyConfig(fair_edge=Decimal("0"), max_lean_shares=Decimal("0"), split_size=plan.split_size)
    config = replace(make_config(tmp_path, mode, strategy), risk=RiskConfig(**limits), trading_capital=plan.capital,
                     simulation=SimulationConfig(starting_balance=plan.capital))
    return Engine(config=config, clips=ClipSchedule(config.strategy, seed=1))


def step(engine: Engine, now: int, book=None):
    return engine.step(now=now, book=book, last_up_trade=None, resolved=False, winner=None, emergency_stop=False)


def test_the_plan_for_200(tmp_path):
    plan = CapitalPlan.from_capital(Decimal("200"))
    assert (plan.split_size, plan.max_daily_loss, plan.max_drawdown) == (Decimal("60"), Decimal("40.00"), Decimal("50.00"))
    assert CapitalPlan.split_for(Decimal("150")) == Decimal("45")
    assert CapitalPlan.split_for(Decimal("0")) == 0 and CapitalPlan.split_for(Decimal("-5")) == 0


def test_a_fresh_account_mints_the_configured_split(tmp_path):
    engine = capital_engine(tmp_path)
    step(engine, MINT_AT)
    assert events(engine, "split")[0]["size"] == "60"
    assert engine.equity() == Decimal("200") and engine.free_capital() == Decimal("140")


def test_the_mint_shrinks_with_the_account_after_losses(tmp_path):
    engine = capital_engine(tmp_path)
    engine.risk_state.realized_total = Decimal("-30")  # equity 170: a third less the reserve is 51
    step(engine, MINT_AT)
    assert events(engine, "split")[0]["size"] == "50"


def test_profits_do_not_raise_the_mint_above_the_configured_split(tmp_path):
    engine = capital_engine(tmp_path)
    engine.risk_state.realized_total = Decimal("500")
    step(engine, MINT_AT)
    assert events(engine, "split")[0]["size"] == "60"


def test_the_mint_never_exceeds_the_free_usdc(tmp_path):
    engine = capital_engine(tmp_path, max_open_markets=8)
    # Two older windows stranded with their whole split still out.
    for start in (BASE - 900, BASE - 600):
        m = engine.ensure(start)
        m.split_submitted, m.split_size, m.cash, m.phase, m.halt_reason = True, Decimal("60"), Decimal("-60"), Phase.HALTED, "MERGE_FAILED"
    engine.risk_state.realized_total = Decimal("-45")  # equity 155, 120 out: 35 free
    assert engine.free_capital() == Decimal("35")
    step(engine, MINT_AT)
    assert events(engine, "split")[0]["size"] == "35"


def test_no_mint_when_less_than_a_minimum_order_is_free(tmp_path):
    engine = capital_engine(tmp_path, max_drawdown=Decimal("0"), max_daily_loss=Decimal("1000"))
    engine.risk_state.realized_total = Decimal("-190")
    step(engine, MINT_AT)
    assert not events(engine, "split")
    assert events(engine, "halt")[0]["reason"] == "CAPITAL_TOO_LOW"


def test_the_drawdown_stop_blocks_the_mint_and_survives_the_day_roll(tmp_path):
    engine = capital_engine(tmp_path)
    engine.risk_state.realized_total = Decimal("-50")
    engine.pnl_day = "2000-01-01"  # a new day clears the daily figure only
    step(engine, MINT_AT)
    assert not events(engine, "split")
    assert events(engine, "halt")[0]["reason"] == "MAX_DRAWDOWN"
    assert engine.risk_state.realized_total == Decimal("-50") and engine.drawdown_breached()


def test_without_capital_the_split_is_fixed_and_the_drawdown_stop_is_off(tmp_path):
    engine = Engine(config=make_config(tmp_path), clips=ClipSchedule(StrategyConfig(), seed=1))
    engine.risk_state.realized_total = Decimal("-900")
    assert engine.equity() is None and engine.free_capital() is None and not engine.drawdown_breached()
    step(engine, MINT_AT)
    assert events(engine, "split")[0]["size"] == "750"


def test_a_loss_limit_pulls_the_asks_already_resting(tmp_path):
    engine = capital_engine(tmp_path)
    step(engine, MINT_AT)
    step(engine, BASE + 5, book_at(BASE + 5))
    assert len(engine.live_orders()) == 2
    engine.risk_state.realized_total = Decimal("-50")  # the previous window closed at a loss
    actions = step(engine, BASE + 6, book_at(BASE + 6, "0.55"))
    assert engine.live_orders() == []
    assert {a.kind for a in actions} >= {"RISK_REFUSE", "CANCEL"}
    assert {r["reason"] for r in events(engine, "risk_refuse")} == {"MAX_DRAWDOWN"}


def test_closed_cycles_add_to_the_total_and_a_rollback_takes_them_out(tmp_path):
    engine = capital_engine(tmp_path)
    market = engine.ensure(BASE)
    market.split_submitted, market.split_size, market.cash = True, Decimal("60"), Decimal("-4")
    engine._book_cycle(market)
    assert engine.risk_state.realized_total == Decimal("-4") and engine.equity() == Decimal("196")
    assert events(engine, "cycle_closed")[0]["realized_total"] == "-4"
    _unbook(engine, market)
    assert engine.risk_state.realized_total == 0 and engine.risk_state.realized_pnl_today == 0


def test_the_total_is_saved_and_cleared_when_the_capital_changes(tmp_path):
    engine = capital_engine(tmp_path)
    engine.risk_state.realized_total = Decimal("-12.5")
    engine.save()
    again = capital_engine(tmp_path)
    again.load()
    assert again.risk_state.realized_total == Decimal("-12.5")
    topped_up = capital_engine(tmp_path, "300")
    topped_up.load()
    assert topped_up.risk_state.realized_total == 0 and topped_up.equity() == Decimal("300")
    assert events(topped_up, "capital_changed")[0]["from"] == "200"


def test_a_state_file_from_before_the_upgrade_loads(tmp_path):
    engine = capital_engine(tmp_path)
    path = Path(engine.config.state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pnl_day": "2026-12-01", "realized_pnl_today": "-3", "markets": []}), encoding="utf-8")
    engine.load()
    assert engine.risk_state.realized_total == 0 and engine.risk_state.realized_pnl_today == Decimal("-3")


def test_live_start_is_refused_only_when_the_wallet_cannot_fund_a_minimum_order(tmp_path, monkeypatch):
    config = capital_engine(tmp_path, mode=TradingMode.LIVE).config
    monkeypatch.setenv("ALLOW_TOUCH_QUOTING", "YES")
    for enough in ("151.36", "50", "17", "350"):
        assert live_preflight(config, collateral=Decimal(enough), open_markets=0) == []
    assert "too small" in live_preflight(config, collateral=Decimal("16"), open_markets=0)[0]
    # Windows still open hold part of the wallet; the check waits for them.
    assert live_preflight(config, collateral=Decimal("5"), open_markets=2) == []


def test_sizes_follow_a_wallet_below_the_capital(tmp_path):
    engine = capital_engine(tmp_path)
    engine.follow_wallet(Decimal("151.36"))
    assert engine.equity() == engine.free_capital() == Decimal("151.36")
    assert events(engine, "capital_follows_wallet")[0]["planned"] == "200"
    assert engine.risk_state.realized_total == 0  # a shortfall is not a loss
    step(engine, MINT_AT)
    assert events(engine, "split")[0]["size"] == "45"
    # With a window open the wallet reads low; the figure must not move.
    engine.follow_wallet(Decimal("106.36"))
    assert engine.equity() == Decimal("151.36")
    engine.save()
    again = capital_engine(tmp_path)
    again.load()
    assert again.equity() == Decimal("151.36")


def test_a_wallet_at_or_above_the_books_restores_the_planned_size(tmp_path):
    engine = capital_engine(tmp_path)
    engine.risk_state.realized_total = Decimal("-10")
    engine.follow_wallet(Decimal("150"))
    assert engine.equity() == Decimal("150")
    engine.follow_wallet(Decimal("150"))  # a second start does not count it twice
    assert engine.equity() == Decimal("150")
    engine.follow_wallet(None)  # unread: keep the last known figure
    assert engine.equity() == Decimal("150")
    engine.follow_wallet(Decimal("500"))
    assert engine.equity() == Decimal("190")


def test_a_changed_capital_drops_the_old_shortfall(tmp_path):
    engine = capital_engine(tmp_path)
    engine.follow_wallet(Decimal("150"))
    engine.save()
    changed = capital_engine(tmp_path, capital="150")
    changed.load()
    assert changed.equity() == Decimal("150")


def test_a_flat_simulated_account_follows_a_changed_capital(tmp_path):
    config = capital_engine(tmp_path).config
    old = Ledger(Decimal("5000"))
    old.save(config.account_path)
    adapter = SimulatedExecutionAdapter(config, market=None)
    assert adapter.ledger.starting_balance == Decimal("200") and adapter.ledger.usdc == Decimal("200")
    assert not adapter.errors


def test_a_simulated_account_holding_tokens_keeps_its_balance_and_says_so(tmp_path):
    config = capital_engine(tmp_path).config
    old = Ledger(Decimal("5000"))
    old.split("btc-updown-5m-1", Decimal("750"))
    old.save(config.account_path)
    adapter = SimulatedExecutionAdapter(config, market=None)
    assert adapter.ledger.starting_balance == Decimal("5000") and adapter.ledger.usdc == Decimal("4250")
    assert "--init" in adapter.errors[-1]


def test_sizes_that_contradict_each_other_are_refused_at_start(monkeypatch, sim_env):
    import pytest

    from maker_bot.config import load_config

    monkeypatch.setenv("TRADING_CAPITAL", "200")
    monkeypatch.setenv("SPLIT_SIZE", "750")
    with pytest.raises(SystemExit, match="can fund"):
        load_config()
    monkeypatch.setenv("SPLIT_SIZE", "40")  # smaller than the capital allows is fine
    assert load_config().strategy.split_size == Decimal("40")
    monkeypatch.delenv("TRADING_CAPITAL")
    monkeypatch.setenv("SPLIT_SIZE", "900")
    with pytest.raises(SystemExit, match="MAX_POSITION"):
        load_config()
    monkeypatch.setenv("SPLIT_SIZE", "750")
    monkeypatch.setenv("MAX_TOTAL_EXPOSURE", "500")
    with pytest.raises(SystemExit, match="MAX_TOTAL_EXPOSURE"):
        load_config()


def guarded_engine(tmp_path) -> Engine:
    """The stock guards (fill cooldown, final pause), quoting off the touch."""
    strategy = StrategyConfig(fair_edge=Decimal("0"), max_lean_shares=Decimal("0"), split_size=Decimal("60"))
    config = replace(make_config(tmp_path, strategy=strategy))
    return Engine(config=config, clips=ClipSchedule(config.strategy, seed=1))


def test_the_stock_guards_are_on():
    defaults = StrategyConfig()
    assert defaults.fill_cooldown_seconds == 10 and defaults.quote_pause_final_seconds == 60


def test_a_filled_side_is_not_requoted_until_the_cooldown_has_passed(tmp_path):
    engine = guarded_engine(tmp_path)
    step(engine, MINT_AT)
    step(engine, BASE + 5, book_at(BASE + 5))
    market = engine.markets[f"btc-updown-5m-{BASE}"]
    up = next(o for o in market.orders.values() if o.live and o.outcome == "Up")
    engine.apply_fill(up.order_id, up.size, up.price, ts=BASE + 6)
    for now in range(BASE + 6, BASE + 16):  # the touch keeps moving; Up stays off the book
        step(engine, now, book_at(now, "0.55" if now % 2 else "0.56"))
        assert not any(o.live and o.outcome == "Up" for o in market.orders.values()), now
        assert any(o.live and o.outcome == "Down" for o in market.orders.values()), now
    step(engine, BASE + 16, book_at(BASE + 16, "0.57"))
    assert any(o.live and o.outcome == "Up" for o in market.orders.values())


def test_both_asks_are_pulled_for_the_final_minute(tmp_path):
    engine = guarded_engine(tmp_path)
    step(engine, MINT_AT)
    step(engine, BASE + 239, book_at(BASE + 239))
    assert len(engine.live_orders()) == 2
    actions = step(engine, BASE + 240, book_at(BASE + 240))
    assert engine.live_orders() == []
    assert any(a.kind == "QUOTES_PULLED" and a.detail["reason"] == "final_pause" for a in actions)
    step(engine, BASE + 280, book_at(BASE + 280))
    assert engine.live_orders() == []
