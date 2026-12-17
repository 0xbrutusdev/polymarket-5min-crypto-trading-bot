"""Polygon RPC with failover, and the deposit wallet a key owns.

RPC endpoints come from two variables, both optional:

    POLYGON_RPC=https://a,https://b      full URLs, comma separated
    ALCHEMY_KEYS=key1,key2,key3          each becomes an Alchemy Polygon URL

Every caller passes the joined list around as one string (`AppConfig.polygon_rpc`),
so code that only tests it for truth keeps working. `rpc_call` tries the
endpoint that last answered first and moves on when one is rate limited, times
out or fails at the transport. A contract revert is an answer, not an outage,
and is raised at once.

`derive_funder` finds the Polymarket deposit wallet for a private key with the
same rule the client library uses: the legacy (UUPS) wallet when it is deployed,
otherwise the current (beacon) one.
"""
from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from typing import Any

ALCHEMY_POLYGON = "https://polygon-mainnet.g.alchemy.com/v2/{key}"
# JSON-RPC codes that mean "this endpoint is busy or limited", not "your call failed".
_RETRYABLE_CODES = {-32005, -32090, 429}

_lock = threading.Lock()
_preferred: dict[str, int] = {}


class RpcError(RuntimeError):
    """Every endpoint failed, or the node returned an error for the call itself."""


def rpc_urls_from_env(env: dict[str, str] | None = None) -> list[str]:
    env = os.environ if env is None else env
    urls = [u.strip() for u in (env.get("POLYGON_RPC") or "").split(",") if u.strip()]
    for key in (env.get("ALCHEMY_KEYS") or "").split(","):
        key = key.strip()
        if key:
            url = ALCHEMY_POLYGON.format(key=key)
            if url not in urls:
                urls.append(url)
    return urls


def split_urls(rpc: str | list[str] | tuple[str, ...]) -> list[str]:
    if isinstance(rpc, str):
        return [u.strip() for u in rpc.split(",") if u.strip()]
    return [u for u in rpc if u]


def redact_url(url: str) -> str:
    """An Alchemy URL carries its key in the path; never print it."""
    if "/v2/" in url:
        return url.split("/v2/", 1)[0] + "/v2/***"
    return url


def rpc_call(rpc: str | list[str] | tuple[str, ...], method: str, params: list, *, timeout: float = 8) -> Any:
    urls = split_urls(rpc)
    if not urls:
        raise RpcError("no Polygon RPC configured (POLYGON_RPC or ALCHEMY_KEYS)")
    pool = ",".join(urls)
    with _lock:
        start = _preferred.get(pool, 0) % len(urls)
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode("utf-8")
    failures: list[str] = []
    for step in range(len(urls)):
        index = (start + step) % len(urls)
        url = urls[index]
        request = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json", "User-Agent": "maker-bot"}
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            failures.append(f"{redact_url(url)}: {type(exc).__name__}")
            continue
        error = payload.get("error") if isinstance(payload, dict) else None
        if error:
            code = error.get("code") if isinstance(error, dict) else None
            message = str(error.get("message", error)) if isinstance(error, dict) else str(error)
            if code in _RETRYABLE_CODES or "rate" in message.lower() or "capacity" in message.lower():
                failures.append(f"{redact_url(url)}: {message[:80]}")
                continue
            raise RpcError(message)
        with _lock:
            _preferred[pool] = index
        return payload.get("result")
    raise RpcError("every Polygon RPC failed: " + "; ".join(failures))


def eth_call(rpc: str | list[str] | tuple[str, ...], to: str, data: str, *, timeout: float = 8) -> str:
    data = data if data.startswith("0x") else "0x" + data
    return str(rpc_call(rpc, "eth_call", [{"to": to, "data": data}, "latest"], timeout=timeout) or "0x")


def is_deployed(rpc: str | list[str] | tuple[str, ...], address: str) -> bool:
    code = str(rpc_call(rpc, "eth_getCode", [address, "latest"]) or "0x")
    return len(code) > 2


def deposit_wallet_candidates(private_key: str) -> tuple[str, str, str]:
    """(owner EOA, legacy UUPS deposit wallet, current beacon deposit wallet). Offline."""
    from eth_account import Account
    from polymarket._internal.environment import get_environment_config
    from polymarket._internal.wallet import (
        derive_beacon_deposit_wallet_address,
        derive_uups_deposit_wallet_address,
    )
    from polymarket.environments import PRODUCTION

    derivation = get_environment_config(PRODUCTION).wallet_derivation
    eoa = Account.from_key(private_key).address
    return (
        eoa,
        derive_uups_deposit_wallet_address(eoa, derivation),
        derive_beacon_deposit_wallet_address(eoa, derivation),
    )


def derive_funder(private_key: str, rpc: str | list[str] | tuple[str, ...] = "") -> str:
    """The deposit wallet this key owns. Uses the RPC only to pick legacy over current."""
    _, legacy, current = deposit_wallet_candidates(private_key)
    if split_urls(rpc):
        try:
            if is_deployed(rpc, legacy):
                return legacy
        except RpcError:
            pass
    return current


def healthy_url(rpc: str | list[str] | tuple[str, ...]) -> str:
    """The first endpoint that answers eth_blockNumber, or "" when none does."""
    for url in split_urls(rpc):
        try:
            rpc_call(url, "eth_blockNumber", [], timeout=5)
            return url
        except RpcError:
            continue
    return ""


def sdk_environment(rpc: str | list[str] | tuple[str, ...]):
    """The client library's PRODUCTION environment with our RPC in place of its public one.

    The library reads approvals and wallet state through `rpc_url`; its default
    public endpoint is rate limited and sometimes blocked by Cloudflare. It
    takes one URL, so the first healthy endpoint is used.
    """
    import dataclasses

    from polymarket._internal.environment import get_environment_config, with_environment_config
    from polymarket.environments import PRODUCTION

    url = healthy_url(rpc)
    if not url:
        return PRODUCTION
    config = dataclasses.replace(get_environment_config(PRODUCTION), rpc_url=url)
    return with_environment_config(PRODUCTION, config=config)
