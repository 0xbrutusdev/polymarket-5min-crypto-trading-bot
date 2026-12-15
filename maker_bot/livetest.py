"""One-dollar live check of every venue path the bot uses.

    python -m maker_bot.live              # read-only account check first
    python -m maker_bot.livetest --yes    # then this

Needs the same gates as live trading (TRADING_MODE=LIVE, LIVE_TRADING_CONFIRM=YES,
POLYMARKET_PRIVATE_KEY). Steps, each printed as it finishes:

1. Build the client the way the bot does: derive the CLOB key, create and save
   the builder key on first use, confirm the deposit wallet is deployed.
2. Trading approvals: read them, and grant any that are missing (gasless).
3. SPLIT 1 pUSD into 1 Up + 1 Down on the next window, through the relayer.
4. Post one post-only order that cannot fill at today's prices (SELL 1 Up at
   0.99, or BUY 5 Up at 0.01 if the venue refuses a 1-share order), find it
   in the open orders, cancel it, and confirm it is gone.
5. MERGE the pair back into 1 pUSD.

Money at risk: the 1 pUSD while it is split (it comes back on merge), plus at
most 0.05 if the BUY fallback were filled at 0.01. Relayer transactions are
gasless. On any failure the script still cancels its order and tries to merge.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from decimal import Decimal

from maker_bot.config import TradingMode, load_config
from maker_bot.live import _redact, assert_live_allowed, read_collateral
from maker_bot.models import window_start_for

TEST_AMOUNT = Decimal("1")


def _step(name: str, detail: str = "") -> None:
    print(f"[ok] {name}{'  ' + detail if detail else ''}", flush=True)


def _wait_gone(client, order_id: str, timeout: float = 20) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            remote = client.get_order(order_id=order_id)
            status = str(getattr(remote, "status", "") or "").lower()
            if status in {"canceled", "cancelled", "matched"}:
                return True
        except Exception:
            return True
        time.sleep(1)
    return False


def run() -> int:
    config = load_config()
    if config.trading_mode is not TradingMode.LIVE:
        print("TRADING_MODE must be LIVE for the live test", file=sys.stderr)
        return 2
    assert_live_allowed(config)
    os.environ["USER_FEED"] = "0"  # REST is enough here; no websocket thread

    from maker_bot.gateway import PolymarketVenue, _base_units

    print(f"funder {config.funder}")
    before = read_collateral(config)
    print(f"collateral before {before.quantize(Decimal('0.01'))} pUSD")
    if before < TEST_AMOUNT + Decimal("0.10"):
        print("not enough collateral for a 1 pUSD test", file=sys.stderr)
        return 2

    venue = PolymarketVenue.from_env(config)
    client = venue.client
    _step("client ready", f"wallet {client.wallet} type {client.wallet_type}")

    approvals = client.get_trading_approvals_state()
    if approvals.is_fully_approved:
        _step("trading approvals", "already granted")
    else:
        print("granting missing trading approvals (gasless) ...", flush=True)
        client.setup_trading_approvals()
        _step("trading approvals", "granted")

    start = window_start_for(int(time.time())) + 300
    slug = f"btc-updown-5m-{start}"
    legs = venue._legs(slug)
    _step("market", f"{slug} condition {legs.condition[:12]}...")

    amount = _base_units(str(TEST_AMOUNT))
    split_done = False
    order_id = ""
    failed = False
    try:
        print("SPLIT 1 pUSD ...", flush=True)
        tx = client.split_position(condition_id=legs.condition, amount=amount).wait()
        split_done = True
        _step("split", f"tx {tx.transaction_hash}")

        try:
            response = client.place_limit_order(token_id=legs.up, side="SELL", price="0.99", size="1", post_only=True)
            label = "SELL 1 Up @ 0.99"
        except Exception as exc:
            print(f"1-share order refused ({_redact(str(exc))[:120]}); trying BUY 5 Up @ 0.01", flush=True)
            response = client.place_limit_order(token_id=legs.up, side="BUY", price="0.01", size="5", post_only=True)
            label = "BUY 5 Up @ 0.01"
        if not getattr(response, "ok", False):
            raise RuntimeError(f"order rejected: {getattr(response, 'message', response)}")
        order_id = str(response.order_id)
        _step("post-only order placed", f"{label} id {order_id[:14]}...")

        remote = client.get_order(order_id=order_id)
        _step("order resting", f"status {getattr(remote, 'status', '?')} matched {getattr(remote, 'size_matched', '?')}")

        client.cancel_order(order_id=order_id)
        if not _wait_gone(client, order_id):
            raise RuntimeError("order still open 20 s after cancel")
        order_id = ""
        _step("order cancelled")
    except Exception as exc:
        failed = True
        print(f"[FAIL] {_redact(str(exc))}", file=sys.stderr, flush=True)
    finally:
        if order_id:
            try:
                client.cancel_order(order_id=order_id)
                print("cleanup: order cancelled", flush=True)
            except Exception as exc:
                print(f"cleanup: cancel failed, cancel it on polymarket.com: {_redact(str(exc))}", file=sys.stderr)
        if split_done:
            try:
                print("MERGE 1 pair ...", flush=True)
                tx = client.merge_positions(condition_id=legs.condition, amount=amount).wait()
                _step("merge", f"tx {tx.transaction_hash}")
            except Exception as exc:
                failed = True
                print(f"[FAIL] merge: {_redact(str(exc))}. 1 Up + 1 Down are left in the wallet "
                      f"for {slug}; they redeem for 1 pUSD after the window.", file=sys.stderr)
        venue.close()

    time.sleep(3)
    after = read_collateral(config)
    print(f"collateral after {after.quantize(Decimal('0.01'))} pUSD (change {(after - before).quantize(Decimal('0.01'))})")
    print("LIVE TEST FAILED" if failed else "LIVE TEST PASSED: the bot can trade with this account")
    return 1 if failed else 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--yes", action="store_true", help="really send the 1 pUSD test transactions")
    args = parser.parse_args()
    if not args.yes:
        print("dry: nothing sent. Run with --yes to send the 1 pUSD test.")
        return
    raise SystemExit(run())


if __name__ == "__main__":
    main()
