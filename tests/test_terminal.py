"""The terminal's state reducer and its HTTP server."""

import json
import threading
import urllib.error
import urllib.request
from decimal import Decimal

import pytest

from maker_bot.bot import Bot, ConfigRejected
from maker_bot.config import TradingMode
from maker_bot.terminal.server import TerminalServer
from maker_bot.terminal.state import Journal, TerminalState

from conftest import make_config

SLUG = "btc-updown-5m-1790144100"


def _ticket(status, filled="0", **extra):
    return {"event": "order_update", "ts": 10.0, "client_id": "o1", "exchange_id": "sim-1", "slug": SLUG, "outcome": "Up",
            "side": "SELL", "price": "0.52", "size": "10", "status": status, "filled": filled, "sent_at": 10.0, **extra}


def _state(**kwargs):
    t = {"now": 1790144130.0}
    state = TerminalState(clock=lambda: t["now"], **kwargs)
    return state, t


CYCLE = [
    {"event": "split", "slug": SLUG, "ts": 1790143807, "size": "750", "up": "750", "down": "750"},
    {"event": "place", "slug": SLUG, "ts": 1790144101, "order_id": "o1", "outcome": "Up", "side": "SELL", "price": "0.52",
     "size": "10", "rule": "fair"},
    {"event": "send", "slug": SLUG, "kind": "PLACE", "order_id": "o1", "external_id": "ex-1"},
    {"event": "fill", "slug": SLUG, "ts": 1790144110, "order_id": "o1", "outcome": "Up", "price": "0.52", "size": "4",
     "remaining_order": "6", "inventory": "746"},
]


def test_journal_returns_only_what_is_new_and_survives_overflow():
    journal = Journal(3)
    for i in range(5):
        journal.add(i)
    assert journal.since(0) == [2, 3, 4] and journal.since(4) == [4] and journal.since(5) == [] and journal.last == 5


def test_orders_positions_and_pnl_from_engine_records():
    state, t = _state()
    for record in CYCLE:
        state.apply(record)
    frame, cursors = state.frame()
    order = frame["open_orders"][0]
    assert (order["status"], order["filled"], order["exchange_id"]) == ("PARTIALLY_FILLED", "4", "ex-1")
    position = frame["positions"][0]
    assert (position["up"], position["down"], position["sold_up"], position["vwap_up"]) == ("746", "750", "4", 0.52)
    # Cash -750 + 2.08, 746 pairs at 1; the 4 unpaired Down are not marked without a book.
    assert frame["pnl"]["unrealized"] == pytest.approx(-1.92) and frame["exposure"] == "750"
    state.apply({"event": "market", "ts": t["now"], "slug": SLUG, "window_start": 1790144100,
                 "depth": {"Up": {"best_bid": "0.51", "best_ask": "0.52"}, "Down": {"best_bid": "0.47", "best_ask": "0.49"}}})
    frame, cursors = state.frame(cursors)
    assert frame["pnl"]["unrealized"] == pytest.approx(-1.92 + 4 * 0.47)
    assert len(frame["marks"]) == 1 and frame["marks"][0][9] == 0.52  # our Up ask is on the chart
    assert frame["fills"] == [] and frame["logs"] == []  # nothing new since the last cursor

    state.apply({"event": "cancel", "slug": SLUG, "order_id": "o1", "reason": "replace"})
    state.apply({"event": "merge", "slug": SLUG, "size": "746", "up": "0", "down": "4"})
    state.apply({"event": "redeem", "slug": SLUG, "winner": "Down", "size": "4", "cash": "2.08"})
    state.apply({"event": "cycle_closed", "slug": SLUG, "cash": "2.08", "sold_up": "4", "sold_down": "0", "winner": "Down"})
    frame, _ = state.frame(cursors)
    assert frame["open_orders"] == [] and frame["positions"] == []
    assert [(o["status"], o["reason"]) for o in frame["closed_orders"]] == [("CANCELLED", "replace")]
    assert frame["pnl"]["realized"] == pytest.approx(2.08) and frame["pnl"]["mismatches"] == 0
    assert frame["cycles"][0]["pnl"] == 2.08 and frame["cycles"][0]["cum"] == 2.08


def test_adapter_tickets_are_authoritative_for_status():
    state, _ = _state()
    state.apply(CYCLE[1])
    state.apply(_ticket("PENDING_NEW"))
    state.apply(_ticket("OPEN", open_at=10.25, queue_ahead="200"))
    state.apply({"event": "cancel", "slug": SLUG, "order_id": "o1", "reason": "replace"})
    frame, cursors = state.frame()
    assert frame["open_orders"][0]["status"] == "CANCEL_PENDING" and frame["open_orders"][0]["rule"] == "fair"
    state.apply(_ticket("CANCELLED", filled="3", closed_at=11.0))  # a late fill arrived before the cancel landed
    frame, _ = state.frame(cursors)
    assert frame["open_orders"] == []
    assert [(o["status"], o["filled"], o["queue_ahead"]) for o in frame["closed_orders"]] == [("CANCELLED", "3", "200")]


def test_errors_are_counted_and_surface_and_stale_orders_are_swept():
    state, t = _state()
    state.apply(CYCLE[1])
    state.apply({"event": "send_fail", "slug": SLUG, "kind": "SPLIT", "error": "relayer down"})
    state.apply({"event": "adapter_error", "ts": t["now"], "slug": "", "error": "feed: timeout"})
    state.apply({"event": "risk_refuse", "slug": SLUG, "outcome": "Up", "reason": "MAX_POSITION", "price": "0.5", "size": "9"})
    state.apply({"event": "health", "slug": "", "ts": 1, "tick_ms": 3})
    frame, _ = state.frame()
    assert frame["counts"] == {"error": 2, "warn": 1} and frame["last_error"]["text"] == "feed: timeout"
    assert [line["level"] for line in frame["logs"]] == ["debug", "error", "error", "warn"]  # health is not a log line
    assert frame["health"]["tick_ms"] == 3
    t["now"] += 900  # the window is long over and no terminal update ever came
    frame, _ = state.frame()
    assert frame["open_orders"] == []


def test_live_view_ignores_intents_the_exchange_never_acknowledged():
    state, _ = _state(live=True)
    state.apply(CYCLE[0])
    assert state.frame()[0]["positions"] == []  # a mint is not inventory until it is sent
    state.apply({"event": "send", "slug": SLUG, "kind": "SPLIT", "external_id": "0xabc"})
    assert state.frame()[0]["positions"][0]["up"] == "750"


def test_replay_rebuilds_history_from_the_log(tmp_path):
    log = tmp_path / "decisions.jsonl"
    lines = CYCLE + [{"event": "health", "slug": ""}, {"event": "cycle_closed", "slug": SLUG, "cash": "1", "winner": "Up"}]
    log.write_text("".join(json.dumps(r) + "\n" for r in lines) + '{"event": "fill", "slug"')  # last line half-written
    state, _ = _state()
    offset = state.replay(log)
    assert offset == len(log.read_bytes()) - len('{"event": "fill", "slug"')
    frame, _ = state.frame()
    assert len(frame["fills"]) == 1 and len(frame["cycles"]) == 1 and frame["counts"] == {"error": 0, "warn": 0}
    assert state.replay(tmp_path / "missing.jsonl") == 0


# --- HTTP ------------------------------------------------------------------------------


@pytest.fixture
def served(tmp_path, sim_env):
    bot = Bot(make_config(tmp_path), lock=False)
    state = TerminalState(clock=lambda: 1790144130.0)
    for record in CYCLE:
        state.apply(record)
    server = TerminalServer(bot, state, port=0, token="secret-token")
    server.start()
    yield server, bot
    server.stop()


def _call(server, path, *, method="GET", body=None, headers=None):
    request = urllib.request.Request(f"http://127.0.0.1:{server.port}{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers)


def test_page_state_and_static_files(served):
    server, bot = served
    status, page, headers = _call(server, "/")
    assert status == 200 and b"secret-token" in page and b"__TOKEN__" not in page
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    status, body, _ = _call(server, "/api/state")
    state = json.loads(body)
    assert status == 200 and state["status"]["mode"] == "SIMULATION" and state["open_orders"][0]["client_id"] == "o1"
    assert state["config"]["strategy"]["split_size"] == "750" and state["controls"] is True
    assert _call(server, "/static/app.js")[0] == 200 and _call(server, "/static/app.css")[0] == 200
    for path in ("/static/../server.py", "/static/..%2Fserver.py", "/static/state.py", "/nope"):
        assert _call(server, path)[0] == 404
    assert json.loads(_call(server, "/api/history?hours=1")[1])["summary"]["cycles"] == 0


def test_stream_sends_a_backlog_then_only_changes(served):
    server, bot = served
    response = urllib.request.urlopen(f"http://127.0.0.1:{server.port}/api/stream", timeout=5)
    first = json.loads(response.readline().decode()[len("data: "):])
    response.readline()
    second = json.loads(response.readline().decode()[len("data: "):])
    response.close()
    assert len(first["fills"]) == 1 and "config" in first
    assert second["fills"] == [] and "config" not in second and second["open_orders"]


def test_controls_need_the_token_and_the_right_origin(served):
    server, bot = served
    token = {"X-Terminal-Token": "secret-token", "Content-Type": "application/json"}
    assert _call(server, "/api/control", method="POST", body={"action": "pause"})[0] == 401
    assert _call(server, "/api/control", method="POST", body={"action": "pause"}, headers={"X-Terminal-Token": "guess"})[0] == 401
    assert not bot.engine.paused
    assert _call(server, "/api/control", method="POST", body={"action": "pause"},
                 headers={**token, "Origin": "https://evil.example"})[0] == 403
    assert _call(server, "/api/state", headers={"Host": "evil.example"})[0] == 403  # DNS rebinding
    assert _call(server, "/api/control", method="POST", body={"action": "pause"}, headers={**token, "Host": "evil.example"})[0] == 403
    assert not bot.engine.paused
    assert _call(server, "/api/control", method="POST", body={"action": "pause"}, headers=token)[0] == 200
    assert bot.engine.paused
    assert _call(server, "/api/control", method="POST", body={"action": "resume"},
                 headers={**token, "Origin": f"http://127.0.0.1:{server.port}"})[0] == 200
    assert not bot.engine.paused


def test_control_actions_and_refusals(served):
    server, bot = served
    token = {"X-Terminal-Token": "secret-token"}
    post = lambda body: _call(server, "/api/control", method="POST", body=body, headers=token)
    status, body, _ = post({"action": "config", "changes": {"risk": {"max_open_markets": 2}}})
    assert status == 200 and json.loads(body)["applied"][0]["to"] == "2" and bot.engine.config.risk.max_open_markets == 2
    status, body, _ = post({"action": "config", "changes": {"strategy": {"window_seconds": 1}}})
    assert status == 422 and "cannot be changed" in json.loads(body)["error"]
    assert post({"action": "config", "changes": "all of them"})[0] == 400
    assert post({"action": "sell_everything"})[0] == 400
    status, body, _ = post({"action": "arm_live", "phrase": "ARM LIVE"})
    assert status == 409 and "SIMULATION" in json.loads(body)["error"]  # no path from the simulation to live
    assert post({"action": "emergency_stop"})[0] == 200 and bot.status_snapshot()["emergency"]
    assert post({"action": "emergency_clear"})[0] == 200 and not bot.status_snapshot()["emergency"]
    raw = urllib.request.Request(f"http://127.0.0.1:{server.port}/api/control", method="POST", data=b"{not json", headers=token)
    with pytest.raises(urllib.error.HTTPError) as caught:
        urllib.request.urlopen(raw, timeout=5)
    assert caught.value.code == 400


def test_a_following_terminal_is_read_only_except_the_emergency_stop(tmp_path, sim_env):
    from maker_bot.events import EventBus
    from maker_bot.terminal.__main__ import Follower

    follower = Follower(make_config(tmp_path), EventBus())
    server = TerminalServer(follower, TerminalState(), port=0, token="t")
    assert server.control({"action": "emergency_stop"}) == {"ok": True}
    assert follower.status_snapshot()["emergency"]
    server.control({"action": "emergency_clear"})
    with pytest.raises(Exception, match="read-only"):
        server.control({"action": "pause"})
    assert server.meta()["controls"] is False and follower.account_snapshot() == {"kind": "none"}
    server.httpd.server_close()


def test_clear_history_needs_the_typed_word_and_empties_the_terminal(served):
    server, bot = served
    headers = {"Content-Type": "application/json", "X-Terminal-Token": "secret-token"}
    status, body, _ = _call(server, "/api/control", method="POST", body={"action": "clear_history", "phrase": "yes"}, headers=headers)
    assert status == 422 and b"CLEAR" in body
    state = json.loads(_call(server, "/api/state")[1])
    assert state["open_orders"]  # untouched
    old_engine = bot.engine
    status, body, _ = _call(server, "/api/control", method="POST", body={"action": "clear_history", "phrase": "CLEAR"}, headers=headers)
    assert status == 200 and bot.engine is not old_engine
    assert b"Clear history" in _call(server, "/")[1]
