"""Historical performance of a simulation or live run, from its decision log.

    python -m maker_bot.history                 # this mode's log
    python -m maker_bot.history --hours 24
    python -m maker_bot.history --log data/backtest/ab-touch/sim/decisions.jsonl --json

Every settled window leaves one `cycle_closed` record with its cash legs.
This module reads those (and counts fills) across the current log and any
rotated ones, and reduces them to the numbers a session is judged by: PnL per
window, hit rate, dispersion, drawdown, how often the bot sold the side that
went on to win, and how the result splits by hour and by day.

It reads files only. The trading terminal uses the same functions for its
performance charts, so the chart and this report cannot disagree.
"""

from __future__ import annotations

import json
import math
import statistics
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

WINDOW = 300
WINDOWS_PER_DAY = 288


@dataclass(frozen=True)
class Cycle:
    """One settled window."""

    start: int
    slug: str
    pnl: float
    proceeds: float
    sold_up: float
    sold_down: float
    merged: float
    redeemed: float
    split_size: float
    winner: str
    fills: int = 0

    @property
    def sold_winner(self) -> float:
        return self.sold_up if self.winner == "Up" else self.sold_down if self.winner == "Down" else 0.0

    @property
    def sold(self) -> float:
        return self.sold_up + self.sold_down

    @property
    def lean(self) -> float:
        return abs(self.sold_up - self.sold_down)

    def to_json(self) -> dict:
        return {**asdict(self), "end": self.start + WINDOW}


def cycle_from_record(record: dict, fills: int = 0) -> Cycle | None:
    """A `cycle_closed` decision record as a Cycle, or None if it is not one."""
    slug = str(record.get("slug") or "")
    tail = slug.rsplit("-", 1)[-1]
    if record.get("event") != "cycle_closed" or not tail.isdigit():
        return None

    def num(key: str) -> float:
        try:
            return float(record.get(key) or 0)
        except (TypeError, ValueError):
            return 0.0

    return Cycle(start=int(tail), slug=slug, pnl=num("cash"), proceeds=num("proceeds"), sold_up=num("sold_up"),
                 sold_down=num("sold_down"), merged=num("merged"), redeemed=num("redeemed"),
                 split_size=num("split_size"), winner=str(record.get("winner") or ""), fills=fills)


def log_files(log_path: str | Path) -> list[Path]:
    """The live log and its rotated predecessors (`decisions-<stamp>.jsonl`), oldest first."""
    path = Path(log_path)
    rotated = sorted(path.parent.glob(f"{path.stem}-*{path.suffix}")) if path.parent.exists() else []
    return [*rotated, *([path] if path.exists() else [])]


def read_cycles(paths: list[Path] | Path | str, *, since: int | None = None) -> list[Cycle]:
    """Every settled window in the given log files, in time order.

    Lines are filtered on raw bytes before any JSON is parsed: a day of
    logging is a few hundred megabytes of quote events and a few hundred
    `cycle_closed` lines.
    """
    if isinstance(paths, (str, Path)):
        paths = log_files(paths)
    fills: dict[str, int] = {}
    closed: dict[str, dict] = {}
    for path in paths:
        try:
            handle = path.open("rb")
        except OSError:
            continue
        with handle:
            for raw in handle:
                is_cycle = b'"cycle_closed"' in raw
                if not is_cycle and b'"event": "fill"' not in raw:
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                slug = str(record.get("slug") or "")
                if is_cycle:
                    closed[slug] = record
                else:
                    fills[slug] = fills.get(slug, 0) + 1
    cycles = [c for c in (cycle_from_record(r, fills.get(slug, 0)) for slug, r in closed.items()) if c is not None]
    cycles.sort(key=lambda c: c.start)
    if since is not None:
        cycles = [c for c in cycles if c.start >= since]
    return cycles


def drawdown(pnls: list[float]) -> float:
    """Largest peak-to-trough fall of the running total. Zero or negative."""
    peak = total = worst = 0.0
    for pnl in pnls:
        total += pnl
        peak = max(peak, total)
        worst = min(worst, total - peak)
    return worst


def performance(cycles: list[Cycle], rebate_bps: Decimal | float = 0) -> dict:
    """Summary statistics over settled windows. Everything is per window
    unless it says otherwise; the rebate is an estimate and is reported
    beside the PnL, never inside it."""
    pnls = [c.pnl for c in cycles]
    n = len(pnls)
    if n == 0:
        return {"cycles": 0, "total": 0.0, "mean": 0.0, "median": 0.0, "stdev": 0.0, "win_rate": None,
                "best": None, "worst": None, "max_drawdown": 0.0, "t_stat": None, "sharpe_daily": None,
                "sold_winner_pct": None, "volume": 0.0, "rebate_est": 0.0, "fills": 0, "traded": 0,
                "one_sided": 0, "mean_lean": 0.0, "shares_per_window": 0.0, "first": None, "last": None}
    total = sum(pnls)
    mean = total / n
    stdev = statistics.pstdev(pnls) if n > 1 else 0.0
    traded = [c for c in cycles if c.sold > 0]
    sold = sum(c.sold for c in cycles if c.winner in {"Up", "Down"})
    sold_winner = sum(c.sold_winner for c in cycles)
    volume = sum(c.proceeds for c in cycles)
    return {
        "cycles": n,
        "total": round(total, 4),
        "mean": round(mean, 4),
        "median": round(statistics.median(pnls), 4),
        "stdev": round(stdev, 4),
        "win_rate": round(sum(1 for p in pnls if p > 0) / n, 4),
        "best": round(max(pnls), 4),
        "worst": round(min(pnls), 4),
        "max_drawdown": round(drawdown(pnls), 4),
        # mean / standard error: how many standard errors the mean is from zero.
        "t_stat": round(mean / (stdev / math.sqrt(n)), 2) if stdev > 0 and n > 1 else None,
        # Per-window Sharpe scaled to a day of 288 windows.
        "sharpe_daily": round(mean / stdev * math.sqrt(WINDOWS_PER_DAY), 2) if stdev > 0 else None,
        "sold_winner_pct": round(sold_winner / sold, 4) if sold > 0 else None,
        "volume": round(volume, 2),
        "rebate_est": round(volume * float(rebate_bps) / 10_000, 4),
        "fills": sum(c.fills for c in cycles),
        "traded": len(traded),
        "one_sided": sum(1 for c in traded if c.sold_up == 0 or c.sold_down == 0),
        "mean_lean": round(sum(c.lean for c in traded) / len(traded), 2) if traded else 0.0,
        "shares_per_window": round(sum(c.sold for c in cycles) / n, 2),
        "first": cycles[0].start,
        "last": cycles[-1].start,
    }


def equity_curve(cycles: list[Cycle]) -> list[list[float]]:
    """[window end, cumulative PnL] per settled window."""
    out: list[list[float]] = []
    total = 0.0
    for c in cycles:
        total += c.pnl
        out.append([c.start + WINDOW, round(total, 4)])
    return out


def buckets(cycles: list[Cycle], key: str) -> list[dict]:
    """PnL grouped by UTC `hour` of day or by UTC `day`."""
    groups: dict[str, list[float]] = {}
    for c in cycles:
        stamp = datetime.fromtimestamp(c.start, tz=timezone.utc)
        label = f"{stamp.hour:02d}" if key == "hour" else stamp.strftime("%Y-%m-%d")
        groups.setdefault(label, []).append(c.pnl)
    return [{"label": label, "cycles": len(p), "total": round(sum(p), 4), "mean": round(sum(p) / len(p), 4),
             "win_rate": round(sum(1 for x in p if x > 0) / len(p), 4)} for label, p in sorted(groups.items())]


def report(cycles: list[Cycle], rebate_bps: Decimal | float = 0) -> dict:
    return {"summary": performance(cycles, rebate_bps), "by_day": buckets(cycles, "day"),
            "by_hour": buckets(cycles, "hour"), "equity": equity_curve(cycles)}


def _print(rep: dict, source: str) -> None:
    s = rep["summary"]
    print(f"source     {source}")
    if not s["cycles"]:
        print("no settled windows in this log yet")
        return
    first = datetime.fromtimestamp(s["first"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
    last = datetime.fromtimestamp(s["last"] + WINDOW, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
    print(f"span       {first} to {last} UTC, {s['cycles']} settled windows ({s['traded']} traded)")
    print(f"pnl        total {s['total']:+.2f}   mean {s['mean']:+.3f}   median {s['median']:+.3f}   stdev {s['stdev']:.3f}")
    print(f"           win rate {s['win_rate'] * 100:.0f}%   best {s['best']:+.2f}   worst {s['worst']:+.2f}   "
          f"max drawdown {s['max_drawdown']:.2f}")
    t = "-" if s["t_stat"] is None else f"{s['t_stat']:+.2f}"
    sharpe = "-" if s["sharpe_daily"] is None else f"{s['sharpe_daily']:+.2f}"
    print(f"           t-stat {t}   daily Sharpe {sharpe}")
    adverse = "-" if s["sold_winner_pct"] is None else f"{s['sold_winner_pct'] * 100:.0f}%"
    print(f"flow       {s['fills']} fills, {s['shares_per_window']:.1f} shares per window, sold notional {s['volume']:.2f}")
    print(f"           sold the winner {adverse} (50% is uninformed flow)   one-sided windows {s['one_sided']}   "
          f"mean lean {s['mean_lean']:.1f}")
    print(f"rebate est {s['rebate_est']:+.2f} (not in the PnL above)")
    if len(rep["by_day"]) > 1:
        print("by day")
        for row in rep["by_day"]:
            print(f"  {row['label']}  {row['cycles']:4d} windows  total {row['total']:+9.2f}  mean {row['mean']:+.3f}  "
                  f"win {row['win_rate'] * 100:.0f}%")


def main(argv: list[str] | None = None) -> None:
    import argparse
    import time

    from maker_bot.config import load_config

    parser = argparse.ArgumentParser(description="Performance of a run from its decision log")
    parser.add_argument("--log", default="", help="decision log to read (default: this mode's)")
    parser.add_argument("--hours", type=float, default=0, help="only windows from the last N hours")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    args = parser.parse_args(argv)
    config = load_config()
    source = args.log or config.decision_log_path
    since = int(time.time() - args.hours * 3600) if args.hours > 0 else None
    rep = report(read_cycles(source, since=since), config.strategy.maker_rebate_bps)
    if args.json:
        print(json.dumps(rep))
    else:
        _print(rep, source)


if __name__ == "__main__":
    main()
