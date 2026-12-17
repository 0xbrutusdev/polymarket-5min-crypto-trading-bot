"""The live adapter against a fake venue. Nothing here reaches Polymarket."""

from decimal import Decimal
from types import SimpleNamespace as NS

import pytest

from maker_bot.adapter import AdapterMismatch, OrderRejected, RateLimited
from maker_bot.config import TradingMode
from maker_bot.live import LiveTradingDisabled
from maker_bot.liveadapter import LiveExecutionAdapter
from maker_bot.loop import run_loop
from maker_bot.models import Phase, Side, WorkingOrder

from conftest import BASE, FakeVenue, events, make_config, make_engine

D = Decimal
SLUG = f"btc-updown-5m-{BASE}"


class Client:
    def __init__(self):
        self.resting = []
        self.cancelled = []
        self.balance = 2_000_000_000  # base units: 2000 USDC

    def list_open_orders(self):
        return [NS(items=list(self.resting))]

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)

    def get_balance_allowance(self, asset_type):
        assert asset_type == "COLLATERAL"
        return NS(balance=self.balance)


class Venue(FakeVenue):
    def __init__(self):
        super().__init__()
        self.client = Client()
        self.raise_next: Exception | None = None

    def __call__(self, payload):
        if self.raise_next is not None:
            exc, self.raise_next = self.raise_next, None
            raise exc
        return super().__call__(payload)

    def _legs(self, slug):
        return NS(up=f"{slug}-up", down=f"{slug}-down")


def _adapter(tmp_path, **kwargs):
    config = make_config(tmp_path, TradingMode.LIVE)
    t = {"now": 0.0}
    venue = Venue()
    adapter = LiveExecutionAdapter(config, venue, clock=lambda: t["now"], monitor=False, **kwargs)
    adapter.book(BASE + 5)  # bid 0.51 / ask 0.52
    return adapter, venue, t


def _place(order_id="o1", outcome="Up", price="0.52", size="10", slug=SLUG):
    return {"kind": "PLACE", "slug": slug, "order_id": order_id, "outcome": outcome, "side": "SELL", "price": price, "size": size}


def test_live_adapter_needs_every_gate(tmp_path, sim_env, monkeypatch):
    with pytest.raises(AdapterMismatch):
        LiveExecutionAdapter(make_config(tmp_path), Venue(), monitor=False)
    monkeypatch.setenv("TRADING_MODE", "LIVE")
    with pytest.raises(LiveTradingDisabled):  # LIVE without the confirm and the key
        LiveExecutionAdapter(make_config(tmp_path, TradingMode.LIVE), Venue(), monitor=False)


def test_gates_are_rechecked_on_every_send(tmp_path, live_env, monkeypatch):
    adapter, venue, _ = _adapter(tmp_path)
    assert adapter(_place()) == "ext-1"
    monkeypatch.setenv("LIVE_TRADING_CONFIRM", "NO")
    with pytest.raises(LiveTradingDisabled):
        adapter(_place("o2", "Down", "0.49"))
    assert len(venue.sent) == 1


def test_malformed_and_duplicate_orders_never_reach_the_venue(tmp_path, live_env):
    adapter, venue, _ = _adapter(tmp_path)
    for bad, reason in [(_place(price="0.51"), "POST_ONLY_WOULD_CROSS"), (_place(price="0.525"), "OFF_TICK"),
                        (_place(size="2"), "BELOW_MIN_SIZE"), (_place(size="100000"), "ABOVE_MAX_SIZE"),
                        ({**_place(), "side": "BUY"}, "BAD_SIDE")]:
        with pytest.raises(OrderRejected) as caught:
            adapter(bad)
        assert caught.value.reason == reason
    assert venue.sent == []
    adapter(_place())
    with pytest.raises(OrderRejected) as replay:
        adapter(_place())
    with pytest.raises(OrderRejected) as second:
        adapter(_place("o2"))
    assert (replay.value.reason, second.value.reason) == ("DUPLICATE_CLIENT_ID", "DUPLICATE_WORKING_ORDER")
    assert len(venue.sent) == 1 and adapter.health()["live_duplicates_refused"] == 2
    # A replace is cancel then place: the cancel frees the side.
    adapter({"kind": "CANCEL", "slug": SLUG, "order_id": "o1", "exchange_id": "ext-1"})
    assert adapter(_place("o2")) == "ext-3"


def test_venue_rate_limit_backs_off_new_orders_but_never_cancels(tmp_path, live_env):
    adapter, venue, t = _adapter(tmp_path)
    adapter(_place("a", "Up"))
    limit = RuntimeError("429 Too Many Requests")
    limit.retry_after = 5
    venue.raise_next = limit
    with pytest.raises(RuntimeError):
        adapter(_place("b", "Down", "0.49"))
    sent = len(venue.sent)
    with pytest.raises(RateLimited):
        adapter(_place("c", "Down", "0.49"))
    assert len(venue.sent) == sent  # held locally
    adapter({"kind": "CANCEL", "slug": SLUG, "order_id": "a", "exchange_id": "ext-1"})
    assert venue.sent[-1]["kind"] == "CANCEL"
    t["now"] = 5.1
    assert adapter(_place("c", "Down", "0.49"))
    assert adapter.health()["live_rate_limited"] == 1


def test_local_order_rate_limit(tmp_path, live_env):
    adapter, venue, t = _adapter(tmp_path)
    accepted = refused = 0
    for i in range(60):
        try:
            adapter(_place(f"o{i}", slug=f"btc-updown-5m-{BASE + 300 * i}"))
            accepted += 1
        except RateLimited:
            refused += 1
    assert accepted >= 5 and refused >= 1 and accepted == len(venue.sent)


def test_a_mint_the_wallet_cannot_pay_for_is_refused_before_the_relayer(tmp_path, live_env):
    adapter, venue, _ = _adapter(tmp_path)
    venue.client.balance = 1_000_000_000
    adapter.refresh_account()
    assert adapter.collateral() == D("1000")
    assert adapter({"kind": "SPLIT", "slug": SLUG, "size": "750"})
    with pytest.raises(OrderRejected) as caught:  # 250 left on the cached figure
        adapter({"kind": "SPLIT", "slug": "btc-updown-5m-2", "size": "750"})
    assert caught.value.reason == "NOT_ENOUGH_COLLATERAL"
    assert [p["kind"] for p in venue.sent] == ["SPLIT"]


def test_recover_cancels_known_and_orphan_orders_on_our_markets_only(tmp_path, live_env):
    engine = make_engine(tmp_path, TradingMode.LIVE)
    m = engine.ensure(BASE)
    m.phase = Phase.QUOTING; m.split_submitted = True; m.split_size = D("750"); m.up = m.down = D("750")
    m.orders["known"] = WorkingOrder("known", "Up", Side.SELL, D("0.52"), D("10"), exchange_id="ex-known")
    m.orders["unsent"] = WorkingOrder("unsent", "Down", Side.SELL, D("0.49"), D("10"))
    adapter, venue, _ = _adapter(tmp_path)
    venue.client.resting = [NS(id="ex-known", asset_id=f"{SLUG}-up"), NS(id="ex-orphan", asset_id=f"{SLUG}-down"),
                            NS(id="ex-foreign", asset_id="someone-elses-market")]
    report = adapter.recover(engine)
    assert sorted(venue.client.cancelled) == ["ex-known", "ex-orphan"]
    assert report == {"orders_cancelled": 2, "orphans": 1, "unsent_dropped": 1, "errors": []}
    assert not engine.live_orders()
    assert m.orders["known"].reconciled is False  # its final matched size is still to be read
    assert m.orders["unsent"].reconciled is True
    assert events(engine, "recover")


def test_position_mismatch_halts_the_market_after_two_reads(tmp_path, live_env):
    engine = make_engine(tmp_path, TradingMode.LIVE)
    m = engine.ensure(BASE)
    m.phase = Phase.QUOTING; m.split_submitted = True; m.split_size = D("750"); m.up = m.down = D("750"); m.cash = D("-750")
    balances = {f"{SLUG}-up": D("700"), f"{SLUG}-down": D("750")}  # the chain holds 50 fewer Up than the engine thinks
    adapter, venue, t = _adapter(tmp_path, balance_reader=lambda token: balances.get(token, D("750")))
    adapter.attach(engine)
    adapter.refresh_account()
    clock = iter(range(BASE + 5, BASE + 100))

    def now():
        t["now"] += 1  # keep the cached balances fresh
        adapter.refresh_account()
        return next(clock)

    run_loop(engine.config, engine, adapter, now_fn=now, sleep=lambda s: None, cycles=70, quiet=True, cancel_on_exit=False)
    mismatches = events(engine, "reconcile_mismatch")
    assert len(mismatches) >= 2 and mismatches[0]["outcome"] == "Up" and mismatches[0]["venue"] == "700"
    assert m.phase is Phase.HALTED and m.halt_reason == "POSITION_MISMATCH"
    assert not engine.live_orders()


def test_recover_leaves_orders_live_when_the_venue_cannot_confirm_the_cancel(tmp_path, live_env):
    engine = make_engine(tmp_path, TradingMode.LIVE)
    m = engine.ensure(BASE)
    m.phase = Phase.QUOTING; m.split_submitted = True; m.split_size = D("750"); m.up = m.down = D("750")
    m.orders["known"] = WorkingOrder("known", "Up", Side.SELL, D("0.52"), D("10"), exchange_id="ex-known")
    adapter, venue, _ = _adapter(tmp_path)
    venue.client.list_open_orders = lambda: (_ for _ in ()).throw(RuntimeError("CLOB 503"))
    report = adapter.recover(engine)
    assert report["errors"] and report["orders_cancelled"] == 0
    order = m.orders["known"]
    assert order.live and not order.cancel_sent  # not written off: it may still be resting


def test_balances_read_before_a_chain_transaction_are_not_compared_after_it(tmp_path, live_env):
    engine = make_engine(tmp_path, TradingMode.LIVE)
    m = engine.ensure(BASE)
    m.phase = Phase.QUOTING; m.split_submitted = True; m.up = m.down = D("750")
    adapter, venue, _ = _adapter(tmp_path, balance_reader=lambda token: D("750"))
    adapter.attach(engine)
    adapter.refresh_account()
    assert adapter.positions() is not None
    adapter({"kind": "MERGE", "slug": SLUG, "size": "700"})
    assert adapter.positions() is None  # stale until read again
    adapter.refresh_account()
    assert adapter.positions() is not None


def _quoting_engine(tmp_path):
    engine = make_engine(tmp_path, TradingMode.LIVE)
    m = engine.ensure(BASE)
    m.phase = Phase.QUOTING; m.split_submitted = True; m.split_size = D("750"); m.up = m.down = D("750"); m.cash = D("-750")
    return engine, m


def test_an_order_that_landed_despite_a_failed_send_is_found_and_cancelled(tmp_path, live_env):
    engine, m = _quoting_engine(tmp_path)
    adapter, venue, t = _adapter(tmp_path)
    adapter.attach(engine)
    m.orders["mine"] = WorkingOrder("mine", "Down", Side.SELL, D("0.49"), D("10"), exchange_id="ex-mine")
    venue.raise_next = TimeoutError("read timed out")  # the exchange accepted it; the reply was lost
    with pytest.raises(TimeoutError):
        adapter(_place("lost"))
    venue.client.resting = [NS(id="ex-mine", asset_id=f"{SLUG}-down"), NS(id="ex-lost", asset_id=f"{SLUG}-up"),
                            NS(id="ex-foreign", asset_id="another-market")]
    adapter.sync_fills(engine, BASE + 6)
    assert venue.client.cancelled == []  # not yet: give the exchange a moment to show it
    t["now"] += 2.5
    adapter.sync_fills(engine, BASE + 8)
    assert venue.client.cancelled == ["ex-lost"]  # ours and other markets' orders are untouched
    assert events(engine, "orphan_cancel") and adapter.health()["orphans_cancelled"] == 1
    venue.client.cancelled.clear()
    adapter.sync_fills(engine, BASE + 9)
    assert venue.client.cancelled == []  # the next routine sweep is two minutes away


def test_orphan_sweep_retries_when_the_listing_fails(tmp_path, live_env):
    engine, m = _quoting_engine(tmp_path)
    adapter, venue, t = _adapter(tmp_path)
    good = venue.client.list_open_orders
    venue.client.list_open_orders = lambda: (_ for _ in ()).throw(RuntimeError("CLOB 502"))
    t["now"] += 130
    adapter.sync_fills(engine, BASE + 6)
    assert adapter.health()["sweep_error"]
    venue.client.list_open_orders = good
    venue.client.resting = [NS(id="ex-lost", asset_id=f"{SLUG}-up")]
    t["now"] += 6
    adapter.sync_fills(engine, BASE + 12)
    assert venue.client.cancelled == ["ex-lost"] and adapter.health()["sweep_error"] is None


def test_closing_the_adapter_cancels_everything_left_on_our_markets(tmp_path, live_env):
    engine, m = _quoting_engine(tmp_path)
    adapter, venue, _ = _adapter(tmp_path)
    adapter.attach(engine)
    venue.client.resting = [NS(id="ex-a", asset_id=f"{SLUG}-up"), NS(id="ex-foreign", asset_id="another-market")]
    adapter.close()
    assert venue.client.cancelled == ["ex-a"]


def test_heartbeat_is_off_unless_asked_for_and_follows_the_id_the_exchange_wants(tmp_path, live_env, monkeypatch):
    import time as real_time

    adapter, venue, _ = _adapter(tmp_path)
    assert adapter.heartbeat is False and adapter.health()["heartbeat"] is False

    sent = []

    class Mismatch(Exception):
        heartbeat_id = "hb-server"
    Mismatch.__name__ = "OrderHeartbeatMismatchError"

    def send_order_heartbeat(heartbeat_id=""):
        sent.append(heartbeat_id)
        if len(sent) == 2:
            raise Mismatch("Invalid Heartbeat ID")
        return NS(heartbeat_id=f"hb-{len(sent)}")

    config = make_config(tmp_path, TradingMode.LIVE)
    venue = Venue()
    venue.client.send_order_heartbeat = send_order_heartbeat
    monkeypatch.setattr("maker_bot.liveadapter.HEARTBEAT_SECONDS", 0.05)
    monkeypatch.setenv("ORDER_HEARTBEAT", "YES")
    adapter = LiveExecutionAdapter(config, venue, monitor=False)
    deadline = real_time.time() + 5
    while len(sent) < 4 and real_time.time() < deadline:
        real_time.sleep(0.02)
    adapter.close()
    assert sent[:4] == ["", "hb-1", "hb-server", "hb-3"]
    assert adapter.health()["heartbeat"] is True and adapter.heartbeat_error is None


def test_token_balance_reads_the_v2_position_manager(tmp_path, live_env, monkeypatch):
    """btc-updown-5m shares are held in the V2 position manager, not the CTF."""
    import maker_bot.chain as chain
    import maker_bot.liveadapter as la

    adapter, _venue, _ = _adapter(tmp_path)
    object.__setattr__(adapter.config, "polygon_rpc", "http://rpc.test")
    object.__setattr__(adapter.config, "funder", "0x" + "ab" * 20)
    seen = []

    def eth_call(rpc, to, data, **kw):
        seen.append(to)
        assert data.startswith(la._SEL_BALANCE_OF) and ("ab" * 20) in data
        return hex(60_000_000) if to == la.POSITION_MANAGER else "0x0"

    monkeypatch.setattr(chain, "eth_call", eth_call)
    assert adapter._read_token_balance("123") == D("60")
    assert seen == [la.POSITION_MANAGER, la.CTF_ADDRESS]

    def legacy_down(rpc, to, data, **kw):
        if to == la.CTF_ADDRESS:
            raise chain.RpcError("down")
        return hex(5_000_000)

    monkeypatch.setattr(chain, "eth_call", legacy_down)
    assert adapter._read_token_balance("123") == D("5")

    def v2_down(rpc, to, data, **kw):
        raise chain.RpcError("down")

    monkeypatch.setattr(chain, "eth_call", v2_down)
    import pytest
    with pytest.raises(chain.RpcError):
        adapter._read_token_balance("123")  # an outage is never read as zero


def test_a_closed_window_is_not_reconciled(tmp_path, live_env):
    """After the close the venue redeems the winner by itself; that is not a mismatch."""
    from maker_bot.loop import _reconcile_positions

    engine = make_engine(tmp_path, TradingMode.LIVE)
    m = engine.ensure(BASE)
    m.phase = Phase.QUOTING; m.split_submitted = True; m.split_size = D("60"); m.up = m.down = D("60"); m.cash = D("-60")
    venue = NS(simulated=False, positions=lambda: {SLUG: {"Up": D("60"), "Down": D("0")}})
    strikes: dict = {}
    assert _reconcile_positions(engine, venue, BASE + 200, strikes) == 1  # open window: a real gap
    assert _reconcile_positions(engine, venue, BASE + 330, strikes) == 0  # closed: the auto-redeem
    assert m.phase is Phase.QUOTING and not strikes


def test_an_ask_the_live_bid_has_reached_is_refused_before_it_is_sent(tmp_path, live_env):
    """The tick read bid 0.51; by the send the websocket bid is 0.53."""
    from maker_bot.adapter import OrderRejected

    class Market:
        def bid(self, outcome, *, slug=None, wall=None):
            return D("0.53")

        def follow(self, *a, **k):
            pass

        def top(self, now):
            return None

    adapter, venue, _ = _adapter(tmp_path)
    adapter.market = Market()
    sent_before = len(venue.sent) if hasattr(venue, "sent") else None
    with pytest.raises(OrderRejected, match="POST_ONLY_WOULD_CROSS"):
        adapter(_place(price="0.52"))
    if sent_before is not None:
        assert len(venue.sent) == sent_before
    assert adapter(_place(order_id="o2", price="0.54")) == "ext-1"
