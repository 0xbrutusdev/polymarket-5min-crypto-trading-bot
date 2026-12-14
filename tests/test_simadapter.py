"""The paper venue, run through the same loop the live bot uses.

Each test drives whole seconds of a window: a real `MarketFeed` is fed books
and trades by hand, `run_loop` steps the engine, and the simulated adapter
decides what the exchange would have done.
"""

import dataclasses
from decimal import Decimal

import pytest

from maker_bot.adapter import AdapterMismatch, OrderRejected
from maker_bot.config import TradingMode
from maker_bot.events import EventBus
from maker_bot.execution import ClipSchedule
from maker_bot.fillmodel import Print
from maker_bot.loop import run_loop
from maker_bot.marketdata import MarketFeed
from maker_bot.models import OrderStatus, Phase
from maker_bot.portfolio import Engine
from maker_bot.simadapter import SimulatedExecutionAdapter

from conftest import BASE, WINDOW, events, make_config

D = Decimal
START = BASE + WINDOW
SLUG = f"btc-updown-5m-{START}"
FIRST = START - 293


class Sim:
    def __init__(self, tmp_path, winner="Up", **sim):
        config = make_config(tmp_path)
        self.config = dataclasses.replace(config, simulation=dataclasses.replace(config.simulation, **sim))
        self.t = 0.0
        self.winner = winner
        self.feed = MarketFeed(start=False, clock=lambda: self.t)
        self.bus = EventBus(capacity=100_000)
        self.updates = self.bus.subscribe(maxsize=100_000)
        self.build()

    def build(self):
        """A fresh engine and adapter over the same files, as after a restart."""
        self.engine = Engine(config=self.config, clips=ClipSchedule(self.config.strategy, seed=1))
        self.engine.sink = self.bus.publish
        self.engine.load()
        self.adapter = SimulatedExecutionAdapter(
            self.config, market=self.feed, bus=self.bus, clock=lambda: self.t,
            resolver=lambda s: (True, self.winner) if self.t >= s + WINDOW + 65 else (False, None))
        return self.adapter.recover(self.engine)

    def feed_tick(self, now, prints=(), up=("0.51", "0.52"), down=("0.48", "0.49")):
        self.t = float(now)
        current = now - now % WINDOW
        slug = f"btc-updown-5m-{current}"
        self.feed.follow(slug, current)
        self.feed.set_connected(slug, True)
        self.feed.ingest_book(slug, "Up", [(up[0], "300")], [(up[1], "150")], tick=D("0.01"))
        self.feed.ingest_book(slug, "Down", [(down[0], "150")], [(down[1], "300")])
        for outcome, price, size in prints:
            self.feed.ingest_trade(slug, Print(now - 1, outcome, "BUY", D(price), D(size), ts_exact=now - 0.4, tx=f"0x{now}{outcome}"))

    def run(self, first, last, prints=None, feed=True, **book):
        """Seconds [first, last) in one uninterrupted loop, as the bot runs.
        (Leaving the loop drains the chain, as a shutdown does.)"""
        seconds = iter(range(first, last))

        def clock():
            now = next(seconds)
            if feed:
                self.feed_tick(now, (prints or {}).get(now - START, ()), **book)
            else:
                self.t = float(now)
            return now

        run_loop(self.config, self.engine, self.adapter, now_fn=clock, sleep=lambda s: None, cycles=last - first,
                 quiet=True, cancel_on_exit=False)

    @property
    def market(self):
        return self.engine.markets[SLUG]

    def tickets(self):
        return [r for _, r in self.updates.drain() if r.get("event") == "order_update"]


BUYS = {30: [("Down", "0.49", "260")], 40: [("Up", "0.52", "203")]}


def test_a_full_window_settles_and_the_ledger_agrees_with_the_engine(tmp_path, sim_env):
    sim = Sim(tmp_path)
    sim.run(FIRST, START + 380, BUYS)
    m = sim.market
    assert m.phase is Phase.CLOSED and m.winner == "Up"
    assert m.sold_up > 0 and m.sold_down > 0
    assert m.merged + m.redeemed + (m.sold_up if m.winner == "Up" else m.sold_down) == D("750")
    ledger = sim.adapter.ledger
    # Every dollar is accounted for: the balance moved by exactly this
    # window's PnL, apart from collateral inside windows minted since.
    assert ledger.usdc + ledger.locked() == ledger.starting_balance + m.cash
    assert ledger.positions().get(SLUG) is None
    assert not events(sim.engine, "reconcile_mismatch") and not events(sim.engine, "send_fail")
    assert not events(sim.engine, "halt") and not events(sim.engine, "loop_error")
    assert sim.adapter.fills == len(events(sim.engine, "fill")) == ledger.fills


def test_order_lifecycle_is_published_with_latency_and_partial_fills(tmp_path, sim_env):
    sim = Sim(tmp_path)
    sim.run(FIRST, START + 50, BUYS)
    sim.run(START + 50, START + 60, up=("0.56", "0.57"), down=("0.43", "0.44"))  # the market moves: quotes are replaced
    by_order: dict[str, list[dict]] = {}
    for update in sim.tickets():
        by_order.setdefault(update["client_id"], []).append(update)
    first = next(iter(by_order.values()))
    assert first[0]["status"] == "PENDING_NEW" and first[1]["status"] == "OPEN"
    assert 0.1 <= first[1]["open_at"] - first[1]["sent_at"] <= 0.4  # 250 ms, jittered by half
    statuses = {u["status"] for updates in by_order.values() for u in updates}
    assert {"PENDING_NEW", "OPEN", "CANCEL_PENDING", "CANCELLED"} <= statuses
    partial = [u for updates in by_order.values() for u in updates if D("0") < D(u["filled"]) < D(u["size"])]
    assert partial, "the print was smaller than queue + order, so some order filled in part"
    for updates in by_order.values():  # nothing moves after a terminal state
        terminal = [i for i, u in enumerate(updates) if u["status"] in {"FILLED", "CANCELLED", "REJECTED"}]
        assert not terminal or terminal[0] == len(updates) - 1
    assert sim.adapter.health()["sim_latency_ms"] is not None


def test_a_print_before_the_order_is_resting_does_not_fill_it(tmp_path, sim_env):
    sim = Sim(tmp_path, place_latency_ms=8000, latency_jitter=D("0"), queue_ahead=D("0"))
    sim.run(FIRST, START + 6, {3: [("Up", "0.52", "500"), ("Down", "0.49", "500")]})
    assert not events(sim.engine, "fill")  # still on its way to the venue
    sim.run(START + 6, START + 20, {15: [("Up", "0.52", "500")]})
    assert events(sim.engine, "fill")


def test_queue_ahead_must_trade_before_we_do(tmp_path, sim_env):
    sim = Sim(tmp_path, queue_ahead=D("200"))
    sim.run(FIRST, START + 20, {10: [("Up", "0.52", "150")]})
    assert not events(sim.engine, "fill")
    deep = Sim(tmp_path / "b", queue_ahead=D("0"))
    deep.run(FIRST, START + 20, {10: [("Up", "0.52", "150")]})
    assert events(deep.engine, "fill")


def test_fees_are_charged_to_the_account(tmp_path, sim_env):
    sim = Sim(tmp_path, maker_fee_bps=D("100"), queue_ahead=D("0"))
    sim.run(FIRST, START + 60, BUYS)
    fills = events(sim.engine, "fill")
    notional = sum(D(f["size"]) * D(f["price"]) for f in fills)
    ledger = sim.adapter.ledger
    assert fills and ledger.fees_paid == notional / 100 and ledger.volume == notional


def test_venue_rejections_leave_no_order_and_no_position_change(tmp_path, sim_env):
    sim = Sim(tmp_path, reject_rate=D("1"))
    sim.run(FIRST, START + 380, BUYS)
    assert sim.adapter.rejects > 0 and sim.adapter.fills == 0
    assert all("SIMULATED_REJECT" in f["error"] for f in events(sim.engine, "send_fail"))
    assert all(u["status"] == "REJECTED" for u in sim.tickets())
    m = sim.market
    assert m.phase is Phase.CLOSED and m.cash == 0 and m.merged == D("750")
    assert sim.adapter.ledger.usdc + sim.adapter.ledger.locked() == D("5000")


def test_a_failed_mint_costs_nothing_and_halts_that_market(tmp_path, sim_env):
    sim = Sim(tmp_path, chain_fail_rate=D("1"))
    sim.run(FIRST, START + 30)
    assert sim.adapter.ledger.usdc == D("5000") and sim.adapter.ledger.positions() == {}
    m = sim.market
    assert m.phase is Phase.HALTED and (m.up, m.down, m.cash) == (0, 0, 0)
    assert not [p for p in events(sim.engine, "place") if p["slug"] == SLUG]


def test_a_mint_the_balance_cannot_pay_for_is_refused(tmp_path, sim_env):
    sim = Sim(tmp_path, starting_balance=D("1000"))
    sim.run(FIRST, START + 30)
    fails = [f for f in events(sim.engine, "send_fail") if f["kind"] == "SPLIT"]
    assert fails and "NOT_ENOUGH_COLLATERAL" in fails[0]["error"]
    assert sim.adapter.ledger.usdc == D("250")  # one window minted, never negative


def test_restart_mid_window_recovers_orders_account_and_finishes_the_cycle(tmp_path, sim_env):
    sim = Sim(tmp_path)
    sim.run(FIRST, START + 45, BUYS)
    assert sim.engine.live_orders()
    before = (sim.market.up, sim.market.down, sim.market.cash, sim.adapter.ledger.usdc)
    # The process dies here. State and account are whatever the last tick saved.
    report = sim.build()
    assert report["orders_closed"] >= 1 and report["ledger_adjusted"] == 0
    assert not sim.engine.live_orders() and sim.adapter.open_orders() == []
    assert (sim.market.up, sim.market.down, sim.market.cash, sim.adapter.ledger.usdc) == before
    sim.run(START + 46, START + 380)
    m = sim.market
    assert m.phase is Phase.CLOSED
    assert sim.adapter.ledger.usdc + sim.adapter.ledger.locked() == D("5000") + m.cash
    assert not events(sim.engine, "reconcile_mismatch")


def test_restart_with_a_mint_in_flight_requeues_it(tmp_path, sim_env):
    sim = Sim(tmp_path, chain_latency_seconds=30)
    sim.adapter.wait_for_chain = lambda *a, **k: True  # a crash does not wait for the chain
    sim.run(FIRST, FIRST + 3)
    assert sim.adapter.pending_chain_slugs() and sim.adapter.ledger.usdc == D("5000")
    report = sim.build()
    assert report["chain_requeued"] >= 1
    assert sim.adapter.ledger.balance(SLUG, "Up") == D("750") or sim.adapter.ledger.usdc < D("5000")
    sim.run(FIRST + 3, START + 380)
    assert sim.market.phase is Phase.CLOSED and not events(sim.engine, "reconcile_mismatch")


def test_a_ledger_that_fell_behind_the_engine_is_corrected_on_restart(tmp_path, sim_env):
    sim = Sim(tmp_path)
    sim.run(FIRST, START + 45, BUYS)
    sim.adapter.ledger.set_position(SLUG, D("750"), D("750"))  # as if the last fills never reached the file
    sim.adapter.ledger._saved_text = ""
    sim.adapter.save()
    report = sim.build()
    assert report["ledger_adjusted"] >= 1
    assert sim.adapter.ledger.balance(SLUG, "Up") == sim.market.up
    assert sim.adapter.ledger.balance(SLUG, "Down") == sim.market.down


def test_duplicate_and_oversized_orders_are_refused(tmp_path, sim_env):
    sim = Sim(tmp_path)
    sim.run(FIRST, START + 5)
    live = sim.engine.live_orders()
    assert live
    order = live[0][1]
    payload = {"kind": "PLACE", "slug": SLUG, "order_id": order.order_id, "outcome": order.outcome, "side": "SELL",
               "price": str(order.price), "size": str(order.size)}
    with pytest.raises(OrderRejected) as replay:
        sim.adapter(payload)
    assert replay.value.reason == "DUPLICATE_CLIENT_ID"
    with pytest.raises(OrderRejected) as second:
        sim.adapter({**payload, "order_id": "another"})
    assert second.value.reason == "DUPLICATE_WORKING_ORDER"
    with pytest.raises(OrderRejected) as short:
        sim.adapter({**payload, "order_id": "big", "slug": f"btc-updown-5m-{START + WINDOW}", "size": "9999"})
    assert short.value.reason == "NOT_ENOUGH_BALANCE"
    with pytest.raises(OrderRejected) as crossing:
        sim.adapter({**payload, "order_id": "x", "slug": f"btc-updown-5m-{START + WINDOW}", "price": "0.01"})
    assert crossing.value.reason in {"POST_ONLY_WOULD_CROSS", "NOT_ENOUGH_BALANCE"}


def test_a_marketable_sell_walks_the_bids_and_reports_slippage(tmp_path, sim_env):
    from maker_bot.models import Side, WorkingOrder

    sim = Sim(tmp_path, taker_fee_bps=D("50"), latency_jitter=D("0"))
    sim.run(FIRST, START + 2)
    sim.run(START + 2, START + 4)
    m = sim.market
    for order in list(m.orders.values()):  # clear the resting quotes out of the way
        if order.live:
            sim.adapter({"kind": "CANCEL", "slug": SLUG, "order_id": order.order_id, "exchange_id": order.exchange_id})
    sim.t += 1
    sim.adapter.sync_fills(sim.engine, int(sim.t))
    sim.feed.ingest_book(SLUG, "Up", [("0.50", "10"), ("0.49", "10"), ("0.45", "100")], [("0.52", "150")])
    m.orders["taker-1"] = WorkingOrder("taker-1", "Up", Side.SELL, D("0.49"), D("30"))
    held, cash = sim.adapter.ledger.balance(SLUG, "Up"), sim.adapter.ledger.usdc
    sim.adapter({"kind": "PLACE", "slug": SLUG, "order_id": "taker-1", "outcome": "Up", "side": "SELL",
                 "price": "0.49", "size": "30", "post_only": False})
    sim.t += 1
    sim.adapter.sync_fills(sim.engine, int(sim.t))
    ticket = sim.adapter.open_orders()[-1]
    # 10 @ 0.50 and 10 @ 0.49 are taken; the last 10 rest at the limit.
    assert D(ticket["filled"]) == D("20") and D(ticket["avg_price"]) == D("0.495")
    assert D(ticket["slippage"]) == D("0.005") and ticket["status"] == "PARTIALLY_FILLED"
    assert sim.adapter.ledger.balance(SLUG, "Up") == held - 20
    assert sim.adapter.ledger.usdc == cash + D("9.9") - D("9.9") * D("0.005")


def test_the_simulated_adapter_cannot_exist_in_live_mode(tmp_path, live_env):
    with pytest.raises(AdapterMismatch):
        SimulatedExecutionAdapter(make_config(tmp_path, TradingMode.LIVE), market=MarketFeed(start=False))


def test_stale_market_data_pulls_quotes(tmp_path, sim_env):
    sim = Sim(tmp_path)
    sim.run(FIRST, START + 10)
    assert sim.engine.live_orders()
    sim.run(START + 10, START + 20, feed=False)  # the feed goes silent; the clock does not
    assert not sim.engine.live_orders()
    assert sim.adapter.open_orders() == []


def test_a_lost_account_file_is_rebuilt_with_the_mint_paid_for(tmp_path, sim_env):
    from pathlib import Path

    sim = Sim(tmp_path)
    sim.run(FIRST, START + 45, BUYS)
    usdc, cash = sim.adapter.ledger.usdc, sim.market.cash
    Path(sim.config.account_path).unlink()
    report = sim.build()
    ledger = sim.adapter.ledger
    assert report["ledger_adjusted"] >= 1
    assert ledger.balance(SLUG, "Up") == sim.market.up and ledger.balance(SLUG, "Down") == sim.market.down
    # Tokens did not appear for free: the balance carries every open market's cash.
    assert ledger.usdc == D("5000") + sum(m.cash for m in sim.engine.markets.values())
    assert ledger.usdc == usdc


def test_a_fill_missing_from_the_account_file_is_credited_on_restart(tmp_path, sim_env):
    sim = Sim(tmp_path)
    sim.run(FIRST, START + 45, BUYS)
    ledger = sim.adapter.ledger
    usdc = ledger.usdc
    sold = sim.market.sold_up
    assert sold > 0
    # Put the account back to before the Up fills, as if the last write was lost.
    proceeds = ledger.cash[SLUG] - (D("-750") + sum(D(f["size"]) * D(f["price"]) for f in events(sim.engine, "fill") if f["outcome"] == "Down"))
    ledger.tokens[SLUG]["Up"] += sold
    ledger.usdc -= proceeds
    ledger.cash[SLUG] -= proceeds
    ledger._saved_text = ""
    sim.adapter.save()
    sim.build()
    assert sim.adapter.ledger.usdc == usdc and sim.adapter.ledger.balance(SLUG, "Up") == sim.market.up


def test_a_fill_racing_a_cancel_is_recorded_on_the_order_before_it_closes(tmp_path, sim_env):
    import json
    from pathlib import Path

    sim = Sim(tmp_path, queue_ahead=D("0"), cancel_latency_ms=900, latency_jitter=D("0"))
    sim.run(FIRST, START + 30)
    # The market moves (our asks are replaced) in the same second a buyer lifts the old ones.
    sim.run(START + 30, START + 31, {30: [("Up", "0.52", "3")]}, up=("0.56", "0.57"), down=("0.43", "0.44"))
    sim.run(START + 31, START + 40, up=("0.56", "0.57"), down=("0.43", "0.44"))
    rows = [json.loads(line) for line in Path(sim.config.orders_log_path).read_text().splitlines()]
    ids = [r["client_id"] for r in rows if r["status"] != "REJECTED"]
    assert len(ids) == len(set(ids))  # one terminal line per order
    filled = sum(D(r["filled"]) for r in rows)
    assert filled == sum(D(f["size"]) for f in events(sim.engine, "fill"))  # the order log and the engine agree
