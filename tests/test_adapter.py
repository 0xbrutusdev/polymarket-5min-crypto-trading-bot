"""The seam between the shared loop and an execution adapter."""

from decimal import Decimal

import pytest

from maker_bot.adapter import (AdapterMismatch, Backoff, DuplicateGuard, OrderRejected, TokenBucket,
                             assert_adapter_allowed, is_rate_limit_error, reconcile_positions, send, validate_payload)
from maker_bot.config import TradingMode
from maker_bot.live import LiveTradingDisabled
from maker_bot.models import Phase

from conftest import BASE, FakeVenue, make_config, make_engine


class PaperVenue(FakeVenue):
    simulated = True
    mode = TradingMode.SIMULATION


PLACE = {"kind": "PLACE", "slug": "btc-updown-5m-1", "order_id": "o1", "outcome": "Up", "side": "SELL",
         "price": "0.52", "size": "10"}


# --- mode separation ---------------------------------------------------------


def test_simulation_refuses_an_adapter_that_does_not_declare_itself_simulated(tmp_path, sim_env):
    config = make_config(tmp_path)
    venue = FakeVenue()  # could be a signing venue for all the loop knows
    with pytest.raises(LiveTradingDisabled):
        assert_adapter_allowed(config, venue)
    with pytest.raises(LiveTradingDisabled):
        send(config, dict(PLACE), venue)
    assert venue.sent == []  # it was never called


def test_simulation_accepts_a_simulated_adapter(tmp_path, sim_env):
    config = make_config(tmp_path)
    venue = PaperVenue()
    assert_adapter_allowed(config, venue)
    assert send(config, dict(PLACE), venue) == "ext-1"


def test_live_refuses_a_simulated_adapter(tmp_path, live_env):
    config = make_config(tmp_path, TradingMode.LIVE)
    venue = PaperVenue()
    with pytest.raises(AdapterMismatch):
        assert_adapter_allowed(config, venue)
    with pytest.raises(AdapterMismatch):
        send(config, dict(PLACE), venue)
    assert venue.sent == []


def test_live_send_needs_every_gate_on_every_call(tmp_path, live_env, monkeypatch):
    config = make_config(tmp_path, TradingMode.LIVE)
    venue = FakeVenue()
    assert send(config, dict(PLACE), venue) == "ext-1"
    monkeypatch.delenv("LIVE_TRADING_CONFIRM")
    with pytest.raises(LiveTradingDisabled):
        send(config, dict(PLACE), venue)
    assert len(venue.sent) == 1


def test_an_adapter_claiming_simulated_but_live_mode_is_refused(tmp_path, sim_env):
    class Confused(PaperVenue):
        mode = TradingMode.LIVE

    with pytest.raises(AdapterMismatch):
        assert_adapter_allowed(make_config(tmp_path), Confused())


# --- payload validation ------------------------------------------------------


@pytest.mark.parametrize("change, reason", [
    ({"kind": "BUYALL"}, "UNKNOWN_KIND"),
    ({"slug": ""}, "NO_MARKET"),
    ({"size": "0"}, "BAD_SIZE"),
    ({"size": "abc"}, "BAD_SIZE"),
    ({"size": "NaN"}, "BAD_SIZE"),
    ({"size": "4"}, "BELOW_MIN_SIZE"),
    ({"size": "5000"}, "ABOVE_MAX_SIZE"),
    ({"price": "0"}, "BAD_PRICE"),
    ({"price": "1"}, "BAD_PRICE"),
    ({"price": "0.525"}, "OFF_TICK"),
    ({"price": "0.51"}, "POST_ONLY_WOULD_CROSS"),
    ({"side": "BUY"}, "BAD_SIDE"),
    ({"outcome": "Sideways"}, "BAD_OUTCOME"),
    ({"order_id": ""}, "NO_CLIENT_ID"),
    ({"post_only": False}, "TAKER_NOT_ALLOWED"),
])
def test_validate_payload_rejects(change, reason):
    with pytest.raises(OrderRejected) as caught:
        validate_payload({**PLACE, **change}, tick=Decimal("0.01"), max_size=Decimal("100"), bid=Decimal("0.51"))
    assert caught.value.reason == reason


def test_validate_payload_accepts_good_orders_and_chain_kinds():
    validate_payload(dict(PLACE), tick=Decimal("0.01"), max_size=Decimal("100"), bid=Decimal("0.51"))
    validate_payload({"kind": "SPLIT", "slug": "s", "size": "750"})
    validate_payload({"kind": "MERGE", "slug": "s", "size": "735.5"})
    validate_payload({"kind": "REDEEM", "slug": "s"})
    validate_payload({"kind": "CANCEL", "slug": "s", "exchange_id": "x"})
    with pytest.raises(OrderRejected):
        validate_payload({"kind": "CANCEL", "slug": "s"})
    with pytest.raises(OrderRejected):
        validate_payload({"kind": "SPLIT", "slug": "s", "size": "0.0000001"})


# --- duplicate guard, rate limits ----------------------------------------------


def test_duplicate_guard_refuses_a_replayed_id_and_a_second_working_order():
    guard = DuplicateGuard()
    guard.check("a", "m", "Up")
    guard.opened("a", "m", "Up")
    with pytest.raises(OrderRejected) as replay:
        guard.check("a", "m", "Up")
    assert replay.value.reason == "DUPLICATE_CLIENT_ID"
    with pytest.raises(OrderRejected) as second:
        guard.check("b", "m", "Up")
    assert second.value.reason == "DUPLICATE_WORKING_ORDER"
    guard.check("b", "m", "Down")  # the other side is free
    guard.cancelling("a")  # a replace: cancel, then place
    guard.check("b", "m", "Up")
    assert guard.refused == 2


def test_token_bucket_and_backoff():
    t = {"now": 0.0}
    bucket = TokenBucket(rate=2, burst=3, clock=lambda: t["now"])
    assert [bucket.take() for _ in range(4)] == [True, True, True, False]
    t["now"] = 1.0
    assert [bucket.take() for _ in range(3)] == [True, True, False]
    backoff = Backoff(base=1, cap=8, clock=lambda: t["now"])
    assert not backoff.blocked()
    assert backoff.failure() == 1 and backoff.blocked()
    assert backoff.failure() == 2
    assert backoff.failure(retry_after=30) == 30
    t["now"] = 30.5
    assert backoff.blocked()
    t["now"] = 32
    assert not backoff.blocked()
    backoff.success()
    assert backoff.failure() == 1
    assert is_rate_limit_error(RuntimeError("HTTP 429 Too Many Requests"))
    assert not is_rate_limit_error(RuntimeError("insufficient balance"))


# --- position reconciliation ----------------------------------------------------


def test_reconcile_positions_reports_only_real_gaps(tmp_path):
    engine = make_engine(tmp_path)
    m = engine.ensure(BASE)
    m.phase = Phase.QUOTING; m.split_submitted = True; m.split_size = Decimal("750")
    m.up, m.down = Decimal("740"), Decimal("750")
    assert reconcile_positions(engine, {m.slug: {"Up": Decimal("740"), "Down": Decimal("750")}}) == []
    gaps = reconcile_positions(engine, {m.slug: {"Up": Decimal("750"), "Down": Decimal("750")}})
    assert [(g.outcome, g.local, g.venue, g.gap) for g in gaps] == [("Up", Decimal("740"), Decimal("750"), Decimal("-10"))]
    assert reconcile_positions(engine, {}, skip=frozenset({m.slug})) == []
    assert len(reconcile_positions(engine, {})) == 2
