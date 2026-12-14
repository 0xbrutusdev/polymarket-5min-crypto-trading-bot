from decimal import Decimal

import pytest

from maker_bot.events import EventBus
from maker_bot.history import Cycle, buckets, cycle_from_record, drawdown, equity_curve, performance, read_cycles, report
from maker_bot.ledger import Ledger, LedgerError

D = Decimal


def test_ledger_cycle_conserves_money():
    ledger = Ledger(D("1000"))
    ledger.split("m", D("750"))
    assert (ledger.usdc, ledger.locked(), ledger.equity()) == (D("250"), D("750"), D("1000"))
    ledger.sell("m", "Up", D("10"), D("0.52"), fee=D("0.01"))
    assert ledger.usdc == D("250") + D("5.2") - D("0.01")
    assert ledger.balance("m", "Up") == D("740") and ledger.fees_paid == D("0.01") and ledger.fills == 1
    ledger.merge("m", D("740"))
    assert ledger.balance("m", "Down") == D("10")
    assert ledger.redeem("m", "Down") == D("10")
    assert ledger.usdc == D("1000") + D("5.2") - D("0.01")
    assert ledger.positions() == {}


def test_ledger_refuses_what_a_chain_would_revert():
    ledger = Ledger(D("100"))
    with pytest.raises(LedgerError):
        ledger.split("m", D("101"))
    ledger.split("m", D("100"))
    with pytest.raises(LedgerError):
        ledger.sell("m", "Up", D("101"), D("0.5"))
    with pytest.raises(LedgerError):
        ledger.merge("m", D("101"))
    assert ledger.usdc == 0 and ledger.balance("m", "Up") == D("100")


def test_ledger_survives_a_restart(tmp_path):
    path = tmp_path / "account.json"
    ledger = Ledger(D("5000"))
    ledger.split("m", D("750"))
    ledger.sell("m", "Down", D("15"), D("0.49"))
    ledger.save(path)
    again = Ledger.load(path, D("9999"))
    assert again.snapshot() == ledger.snapshot()
    assert again.starting_balance == D("5000")  # the saved account wins over a changed setting
    assert not list(tmp_path.glob("*.tmp"))


def test_event_bus_fans_out_replays_and_drops_oldest():
    bus = EventBus(capacity=5)
    early = bus.subscribe()
    for i in range(3):
        bus.publish({"event": "x", "i": i})
    assert [r["i"] for _, r in early.drain()] == [0, 1, 2]
    late = bus.subscribe(replay_from=1)
    assert [r["i"] for _, r in late.drain()] == [1, 2]
    slow = bus.subscribe(maxsize=2)
    for i in range(3, 7):
        bus.publish({"event": "x", "i": i})
    assert [r["i"] for _, r in slow.drain()] == [5, 6] and slow.dropped == 2
    assert bus.sequence == 7 and len(bus.history()) == 5
    slow.close()
    assert bus.subscribers() == 2


def _cycle(start, pnl, up=10, down=10, winner="Up"):
    return Cycle(start=start, slug=f"btc-updown-5m-{start}", pnl=pnl, proceeds=(up + down) * 0.5, sold_up=up,
                 sold_down=down, merged=740, redeemed=0, split_size=750, winner=winner)


def test_performance_summary():
    cycles = [_cycle(300 * i, pnl) for i, pnl in enumerate([1.0, -3.0, 2.0, 0.5])]
    s = performance(cycles, rebate_bps=20)
    assert s["cycles"] == 4 and s["total"] == 0.5 and s["win_rate"] == 0.75
    assert s["best"] == 2.0 and s["worst"] == -3.0 and s["max_drawdown"] == -3.0
    assert s["sold_winner_pct"] == 0.5 and s["volume"] == 40.0 and s["rebate_est"] == 0.08
    assert drawdown([1, 1, -5, 2, -1]) == -5
    assert equity_curve(cycles)[-1] == [1200, 0.5]
    assert performance([])["cycles"] == 0 and report([])["equity"] == []
    assert [b["cycles"] for b in buckets(cycles, "hour")] == [4]


def test_read_cycles_spans_rotated_logs_and_counts_fills(tmp_path):
    import json

    def line(**record):
        return json.dumps(record) + "\n"

    old = tmp_path / "decisions-20260101.jsonl"
    new = tmp_path / "decisions.jsonl"
    old.write_text(line(event="fill", slug="btc-updown-5m-300", size="5") + line(event="health", slug="")
                   + line(event="cycle_closed", slug="btc-updown-5m-300", cash="1.5", sold_up="5", winner="Down"))
    new.write_text(line(event="cycle_closed", slug="btc-updown-5m-600", cash="-0.5", winner="Up") + "{broken\n")
    cycles = read_cycles(new)
    assert [(c.start, c.pnl, c.fills) for c in cycles] == [(300, 1.5, 1), (600, -0.5, 0)]
    assert [c.start for c in read_cycles(new, since=600)] == [600]
    assert cycle_from_record({"event": "fill", "slug": "btc-updown-5m-300"}) is None
