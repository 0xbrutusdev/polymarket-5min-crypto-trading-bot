from maker_bot.polyaccount import PolymarketAccount, summarize

W = "0x" + "ab" * 20


def _pt(ts, trade, econ, fees=0.0, vol=0.0, n=0):
    return {"timestamp": ts, "trade_pnl": trade, "economic_pnl": econ, "fees": fees, "volume": vol, "trade_count": n,
            "realized_pnl": econ, "unrealized_pnl": 0.0, "maker_rebate": 0.0, "taker_rebate": 0.0, "reward_income": 0.0}


def test_a_range_is_the_change_over_it_and_all_time_is_the_total():
    pts = [_pt(100, 50.0, 40.0, -10.0, 1000, 5), _pt(200, 80.0, 55.0, -25.0, 3000, 9), _pt(300, 645.29, 380.55, -264.74, 41065, 204)]
    r = summarize(pts)
    assert round(r["pnl"], 2) == 595.29 and round(r["net"], 2) == 340.55  # what polymarket.com shows, and after fees
    assert round(r["fees"], 2) == -254.74 and r["volume"] == 40065 and r["trades"] == 199
    assert r["series"][0] == [100, 0.0] and round(r["series"][-1][1], 2) == 595.29
    a = summarize(pts, all_time=True)
    assert a["pnl"] == 645.29 and a["series"][0] == [100, 50.0]
    assert summarize([]) == {"series": [], "pnl": None, "net": None}


def test_feed_combines_cash_and_positions_and_keeps_last_good_data():
    calls = []
    clock = {"t": 1000.0}

    def fetch(url):
        calls.append(url)
        if "/value?" in url:
            return {"data": {"value": 12.5}}
        if fail["on"]:
            raise TimeoutError()
        return {"data": {"points": [_pt(1, 0.0, 0.0), _pt(2, 3.0, 2.0)]}}

    fail = {"on": False}
    acct = PolymarketAccount(W, fetch=fetch, cash_reader=lambda: 100.0, clock=lambda: clock["t"])
    acct.refresh(force=True)
    s = acct.snapshot()
    assert s["portfolio"] == 112.5 and s["cash"] == 100.0 and set(s["ranges"]) == {"1d", "1w", "1m", "all"}
    assert all(W in u for u in calls) and s["error"] is None
    fail["on"] = True
    clock["t"] += 61
    acct.refresh()
    s = acct.snapshot()
    assert s["ranges"]["1d"]["pnl"] == 3.0  # an outage keeps the last good series
    assert "P/L 1d" in s["error"]
    calls.clear()
    clock["t"] += 1
    acct.refresh()
    assert calls == []  # nothing due yet


def test_terminal_frame_carries_the_polymarket_snapshot(tmp_path, sim_env):
    from maker_bot.bot import Bot
    from maker_bot.terminal.server import TerminalServer
    from maker_bot.terminal.state import TerminalState
    from conftest import make_config

    class Fake:
        def snapshot(self):
            return {"portfolio": 1.0}

    server = TerminalServer(Bot(make_config(tmp_path), lock=False), TerminalState(), port=0, polymarket=Fake())
    try:
        assert server.full()[0]["polymarket"] == {"portfolio": 1.0}
    finally:
        server.httpd.server_close()
