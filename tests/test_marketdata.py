"""The real-time market feed, driven without a socket."""

from decimal import Decimal
from types import SimpleNamespace as NS

from maker_bot.fillmodel import Print
from maker_bot.marketdata import MarketFeed

D = Decimal
SLUG = "btc-updown-5m-1790144100"
START = 1790144100


def _feed():
    t = {"now": 1000.0}
    feed = MarketFeed(start=False, clock=lambda: t["now"])
    feed.follow(SLUG, START)
    return feed, t


def test_book_snapshot_and_incremental_changes():
    feed, t = _feed()
    assert feed.top(START) is None  # nothing known: nothing to quote from
    feed.set_connected(SLUG, True)
    feed.ingest_book(SLUG, "Up", [("0.50", "100"), ("0.51", "40")], [("0.53", "70"), ("0.52", "30")], tick=D("0.01"))
    top = feed.top(START)
    assert (top.bid, top.ask, top.tick) == (D("0.51"), D("0.52"), D("0.01"))
    feed.ingest_change(SLUG, "Up", "SELL", D("0.52"), D("0"))  # level removed
    assert feed.top(START).ask == D("0.53")
    feed.ingest_change(SLUG, "Up", "BUY", D("0.52"), D("25"))
    assert feed.top(START).bid == D("0.52")
    assert feed.size_at("Up", "BUY", D("0.52")) == D("25")
    assert feed.bids("Up")[0] == (D("0.52"), D("25"))
    depth = feed.depth(5)
    assert depth["Up"]["best_bid"] == "0.52" and depth["tick"] == "0.01"


def test_down_bid_falls_back_to_the_mirror_of_the_up_ask():
    feed, t = _feed()
    feed.set_connected(SLUG, True)
    feed.ingest_book(SLUG, "Up", [("0.51", "40")], [("0.52", "30")])
    assert feed.bid("Down") == D("0.48")
    feed.ingest_book(SLUG, "Down", [("0.47", "9")], [("0.49", "9")])
    assert feed.bid("Down") == D("0.47")


def test_a_silent_socket_is_stale_and_rest_takes_over():
    feed, t = _feed()
    feed.set_connected(SLUG, True)
    feed.ingest_book(SLUG, "Up", [("0.51", "40")], [("0.52", "30")])
    assert feed.health()["book_source"] == "clob"
    t["now"] += 3.5  # connected, but nothing has arrived
    assert feed.top(START) is None and feed.bid("Up") is None
    assert feed.health()["book_source"] == "none" and feed.health()["md_fresh"] is False
    feed.ingest_book(SLUG, "Up", [("0.50", "40")], [("0.53", "30")], source="rest")
    assert feed.top(START).ask == D("0.53") and feed.health()["book_source"] == "clob-rest"
    t["now"] += 3.5
    assert feed.top(START) is None  # an old REST snapshot is not a touch either


def test_disconnect_opens_a_gap_and_backfill_fills_only_what_was_missed():
    feed, t = _feed()
    feed.set_connected(SLUG, True)
    seen = Print(999, "Up", "BUY", D("0.52"), D("10"), ts_exact=999.5, tx="0xa")
    assert feed.ingest_trade(SLUG, seen)
    assert feed.ingest_trade(SLUG, seen)  # two identical legs from the socket both count
    feed.set_connected(SLUG, False, error="boom")
    t["now"] += 5
    feed.set_connected(SLUG, True)
    market = feed.market()
    assert market.reconnects == 1 and market.in_gap(1002.0) and not market.in_gap(990.0)
    assert not feed.ingest_trade(SLUG, seen, source="backfill")  # the socket delivered it
    missed = Print(1002, "Up", "BUY", D("0.53"), D("7"), ts_exact=1002.0, tx="0xb")
    assert feed.ingest_trade(SLUG, missed, source="backfill")
    assert not feed.ingest_trade(SLUG, missed, source="backfill")
    prints = feed.drain_prints()
    assert [p.tx for p in prints] == ["0xa", "0xa", "0xb"] and feed.drain_prints() == []
    health = feed.health()
    assert health["md_reconnects"] == 1 and health["md_gaps"] == 1 and health["md_backfilled"] == 1


def test_sdk_events_are_applied_and_unknown_ones_ignored():
    feed, t = _feed()
    feed.market().tokens = {"111": "Up", "222": "Down"}
    feed.set_connected(SLUG, True)
    level = lambda p, s: NS(price=D(p), size=D(s))
    feed.on_event(SLUG, NS(type="book", payload=NS(asset_id="111", bids=[level("0.40", "5")], asks=[level("0.60", "5")],
                                                  tick_size=D("0.01"), min_order_size=D("5"))))
    feed.on_event(SLUG, NS(type="price_change", payload=NS(price_changes=[
        NS(asset_id="111", price=D("0.45"), size=D("12"), side="BUY", best_bid=D("0.45"), best_ask=D("0.60")),
        NS(asset_id="999", price=D("0.99"), size=D("1"), side="BUY"),  # not ours
    ])))
    assert feed.top(START).bid == D("0.45")
    feed.on_event(SLUG, NS(type="last_trade_price", payload=NS(asset_id="222", price=D("0.55"), size=D("3"), side="buy",
                                                             timestamp=None, transaction_hash="0xc")))
    feed.on_event(SLUG, NS(type="best_bid_ask", payload=NS(asset_id="111", best_bid=D("0.46"), best_ask=D("0.59"))))
    feed.on_event(SLUG, NS(type="tick_size_change", payload=NS(asset_id="111", new_tick_size="0.001")))
    feed.on_event(SLUG, NS(type="market_resolved", payload=NS(asset_id="111", winning_outcome="Up")))
    feed.on_event(SLUG, NS(type="something_new", payload=NS(asset_id="111")))
    feed.on_event(SLUG, NS(type="book", payload=None))
    top = feed.top(START)
    assert (top.bid, top.ask, top.tick) == (D("0.46"), D("0.59"), D("0.001"))
    assert [(p.outcome, p.side, p.size) for p in feed.drain_prints()] == [("Down", "BUY", D("3"))]
    assert feed.market().resolved_winner == "Up"
    assert feed.recent_trades(5)[0]["price"] == "0.55"


def test_follow_rolls_windows_and_forgets_old_ones():
    feed, t = _feed()
    for i in range(1, 6):
        feed.follow(f"btc-updown-5m-{START + 300 * i}", START + 300 * i)
    assert feed.market(SLUG) is None
    assert feed.market().slug.endswith(str(START + 1500))
    assert feed.market(f"btc-updown-5m-{START + 1800}") is not None  # the next window is already tracked


def test_backfill_recognises_a_socket_trade_written_differently():
    feed, t = _feed()
    feed.set_connected(SLUG, True)
    assert feed.ingest_trade(SLUG, Print(999, "Up", "BUY", D("0.5"), D("10"), ts_exact=999.5, tx="0xAB"))
    assert not feed.ingest_trade(SLUG, Print(999, "Up", "BUY", D("0.50"), D("10.000000"), tx="0xab"), source="backfill")


def test_flow_totals_the_whole_window_by_outcome_and_side():
    feed, _ = _feed()
    feed.ingest_trade(SLUG, Print(990, "Up", "BUY", D("0.6"), D("10"), tx="0x1"))
    feed.ingest_trade(SLUG, Print(991, "Down", "SELL", D("0.4"), D("5"), tx="0x2"))
    feed.ingest_trade(SLUG, Print(992, "Down", "BUY", D("0.4"), D("2.5"), tx="0x3"))
    flow = feed.flow(slug=SLUG)
    assert flow["window"]["usd"]["Up"]["BUY"] == 6.0
    assert flow["window"]["usd"]["Down"] == {"BUY": 1.0, "SELL": 2.0}
    assert flow["window"]["shares"]["Down"] == {"BUY": 2.5, "SELL": 5.0}
    assert len(flow["trades"]) == 3
    assert feed.flow(slug="btc-updown-5m-0") == {"window": None, "trades": []}
