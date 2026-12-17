"""The trading terminal.

    python -m maker_bot.terminal                 # run the bot (simulation) and open the terminal
    python -m maker_bot.terminal --follow        # watch a bot running in another process
    python -m maker_bot.terminal --port 8765 --no-browser

It starts the bot in the configured mode and serves the terminal on
127.0.0.1. Simulation is the default and needs nothing else. With
TRADING_MODE=LIVE the bot starts DISARMED: the terminal shows the market and
the account, and nothing is sent until the arming phrase is typed there.
"""

from __future__ import annotations

import argparse
import json
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

from maker_bot.activity import LogTail
from maker_bot.bot import Bot, market_snapshot, seed_spot_history
from maker_bot.config import AppConfig, load_config, archive_runtime, reset_runtime
from maker_bot.events import EventBus
from maker_bot.terminal.server import LOOPBACK, TerminalServer
from maker_bot.terminal.state import TerminalState


class Follower:
    """Stands in for `Bot` when the bot runs in another process.

    It reads that bot's decision log and simulated account from disk and
    keeps its own market data feeds for the charts. It cannot pause or
    reconfigure the other process; the emergency stop is a file, so that one
    control still reaches it.
    """

    controllable = False

    def __init__(self, config: AppConfig, bus: EventBus) -> None:
        self.config = config
        self.bus = bus
        self.stop_event = threading.Event()
        self.status = "FOLLOWING"
        self.error: str | None = None
        self.started_at = time.time()
        self.market: Any = None
        self.spot_feed: Any = None
        self.chainlink: Any = None
        self.offset = 0
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        from maker_bot.marketdata import MarketFeed
        from maker_bot.spot import SpotCache
        from maker_bot.spotfeed import SpotFeed

        self.market = MarketFeed(slug_prefix=self.config.strategy.slug_prefix)
        self.chainlink = SpotCache()
        self.spot_feed = SpotFeed(start=False)
        seed_spot_history(self.spot_feed)
        self.spot_feed.start()
        for target in (self._tail, self._pulse):
            thread = threading.Thread(target=target, daemon=True, name=f"follow-{target.__name__}")
            thread.start()
            self._threads.append(thread)

    def stop(self, timeout: float = 5.0) -> None:
        self.stop_event.set()
        for closer in (self.market, self.spot_feed, self.chainlink):
            try:
                closer.close()
            except Exception:
                pass

    def _tail(self) -> None:
        tail = LogTail(Path(self.config.decision_log_path))
        tail.offset = self.offset
        while not self.stop_event.is_set():
            try:
                for record in tail.read_new():
                    self.bus.publish(record)
            except OSError as exc:
                self.error = f"log: {exc}"[:200]
            self.stop_event.wait(0.5)

    def _pulse(self) -> None:
        window = self.config.strategy.window_seconds
        while not self.stop_event.is_set():
            try:
                now = int(time.time())
                current = now - (now % window)
                self.market.follow(f"{self.config.strategy.slug_prefix}-{current}", current)
                self.chainlink.follow(current)
                self.bus.publish(market_snapshot(self.config, self.market, self.spot_feed, self.chainlink))
            except Exception as exc:
                self.error = f"pulse: {type(exc).__name__}: {exc}"[:200]
            self.stop_event.wait(0.5)

    def emergency_stop(self, on: bool = True) -> None:
        path = Path(self.config.emergency_stop_path)
        if on:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"set from the terminal at {time.strftime('%Y-%m-%d %H:%M:%S')}\n", encoding="utf-8")
        elif path.exists():
            path.unlink()

    def status_snapshot(self) -> dict:
        return {"status": self.status, "mode": self.config.trading_mode.value, "live_armed": False, "paused": False,
                "emergency": Path(self.config.emergency_stop_path).exists(), "error": self.error,
                "started_at": self.started_at, "recovery": {}, "preflight": [], "arm_phrase": None}

    def account_snapshot(self) -> dict:
        if self.config.live_enabled:
            return {"kind": "live", "usdc": None, "funder": self.config.funder}
        try:
            saved = json.loads(Path(self.config.account_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"kind": "none"}
        ledger = saved.get("ledger", saved)
        return {"kind": "simulated", **{k: ledger.get(k) for k in
                                        ("starting_balance", "usdc", "fees_paid", "volume", "fills") if k in ledger}}


def consume(bus: EventBus, state: TerminalState, stop: threading.Event) -> threading.Thread:
    sub = bus.subscribe(maxsize=20_000)

    def run() -> None:
        while not stop.is_set():
            item = sub.get(timeout=0.5)
            if item is not None:
                try:
                    state.apply(item[1])
                except Exception:
                    pass  # one malformed record must not stop the view

    thread = threading.Thread(target=run, name="terminal-state", daemon=True)
    thread.start()
    return thread


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Trading terminal for the bot (simulation by default)")
    parser.add_argument("--host", default="127.0.0.1", help="address to bind (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--follow", action="store_true", help="do not run a bot; watch the one already running")
    parser.add_argument("--init", action="store_true", help="clear this mode's log, state and simulated account first")
    parser.add_argument("--hours", type=float, default=0, help="stop after this long; 0 runs until Ctrl+C")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)
    config = load_config()
    if config.live_enabled and args.host not in LOOPBACK:
        raise SystemExit("LIVE mode: the terminal only binds to 127.0.0.1. Use an SSH tunnel to reach it remotely.")
    if args.init:
        if args.follow:
            raise SystemExit("--init would delete the files of the bot being followed")
        if config.live_enabled:
            # Live history is never deleted: it is moved aside.
            archived = archive_runtime(config)
            print(f"live history archived to {archived}" if archived else "no live history to archive", flush=True)
        else:
            reset_runtime(config)

    bus = EventBus()
    state = TerminalState(live=config.live_enabled)
    # History first, from the log on disk, then live events: the engine has
    # not started yet, so nothing is counted twice.
    offset = state.replay(config.decision_log_path)
    stop = threading.Event()
    consume(bus, state, stop)
    if args.follow:
        bot: Any = Follower(config, bus)
        bot.offset = offset
    else:
        bot = Bot(config, bus=bus)
    polymarket = None
    if config.live_enabled and config.funder:
        from maker_bot.polyaccount import PolymarketAccount

        polymarket = PolymarketAccount(config.funder, config.polygon_rpc).start()
    server = TerminalServer(bot, state, host=args.host, port=args.port, polymarket=polymarket)
    bot.start()
    server.start()
    print(f"{config.trading_mode.value} terminal at {server.url}"
          + ("  (LIVE is DISARMED until you arm it in the terminal)" if config.live_enabled and not args.follow else ""),
          flush=True)
    if args.host not in LOOPBACK:
        print("warning: bound beyond this machine; anyone who can open the page can control the bot", flush=True)
    if not args.no_browser:
        try:
            webbrowser.open(server.url)
        except Exception:
            pass
    deadline = time.time() + args.hours * 3600 if args.hours > 0 else None
    try:
        while deadline is None or time.time() < deadline:
            if not args.follow and bot.status == "ERROR":
                print(f"bot stopped: {bot.error}", flush=True)
                break
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    print("stopping: cancelling resting orders and saving state", flush=True)
    bot.stop()
    stop.set()
    server.stop()


if __name__ == "__main__":
    main()
