from maker_bot.direction import assess, pressure


def _t(ts, outcome, side, price, size):
    return {"ts": ts, "outcome": outcome, "side": side, "price": str(price), "size": str(size)}


def _book(up_bid, down_bid):
    return {"Up": {"bids": [[str(up_bid), "100"]]}, "Down": {"bids": [[str(down_bid), "100"]]}}


def test_selling_down_counts_as_up_pressure():
    assert pressure(10, 1, 2, 5) == (15, 3)


def test_heavy_up_buying_calls_up():
    trades = [_t(995, "Up", "BUY", 0.55, 200), _t(990, "Down", "BUY", 0.45, 20)]
    out = assess(now=1000, trades=trades, window_flow=None, depth=_book(0.55, 0.40), fair_up=0.6)
    assert out["call"] == "UP" and out["score"] > 0.2
    flow = next(s for s in out["signals"] if s["key"] == "flow_15s")
    assert flow["up_shares"] == 200 and flow["down_shares"] == 20
    assert flow["up_usd"] == 110.0 and flow["down_usd"] == 9.0


def test_heavy_down_buying_calls_down():
    trades = [_t(995, "Down", "BUY", 0.6, 300), _t(996, "Up", "SELL", 0.4, 100)]
    out = assess(now=1000, trades=trades, window_flow=None, depth=_book(0.35, 0.60), fair_up=0.4)
    assert out["call"] == "DOWN" and out["score"] < -0.2


def test_thin_flow_is_ignored_and_no_data_is_neutral():
    out = assess(now=1000, trades=[_t(999, "Up", "BUY", 0.5, 40)], window_flow=None, depth=None, fair_up=None)
    assert out["call"] == "NEUTRAL" and out["score"] == 0
    assert all(s["value"] is None for s in out["signals"] if s["key"] != "book")


def test_old_trades_fall_out_of_the_short_window():
    out = assess(now=1000, trades=[_t(950, "Up", "BUY", 0.5, 200)], window_flow=None, depth=None, fair_up=None)
    values = {s["key"]: s["value"] for s in out["signals"]}
    assert values["flow_15s"] is None and values["flow_60s"] == 1.0


def test_price_does_not_tilt_the_book():
    # the same shares bid on both sides is balanced, though Up's cost twice as much
    out = assess(now=1000, trades=[], window_flow=None, depth=_book(0.66, 0.33), fair_up=None)
    assert next(s for s in out["signals"] if s["key"] == "book")["value"] == 0


def test_whole_window_flow_is_scored():
    shares = {"Up": {"BUY": 300.0, "SELL": 0.0}, "Down": {"BUY": 100.0, "SELL": 0.0}}
    usd = {"Up": {"BUY": 180.0, "SELL": 0.0}, "Down": {"BUY": 40.0, "SELL": 0.0}}
    out = assess(now=1000, trades=[], window_flow={"shares": shares, "usd": usd}, depth=None, fair_up=None)
    flow = next(s for s in out["signals"] if s["key"] == "flow_window")
    assert flow["value"] == 0.5 and flow["up_usd"] == 180.0
