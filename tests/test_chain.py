import io
import json
import urllib.error

import pytest

from maker_bot import chain


def test_rpc_urls_join_polygon_rpc_and_alchemy_keys():
    urls = chain.rpc_urls_from_env({"POLYGON_RPC": "https://a, https://b", "ALCHEMY_KEYS": "k1, ,k2"})
    assert urls == [
        "https://a",
        "https://b",
        "https://polygon-mainnet.g.alchemy.com/v2/k1",
        "https://polygon-mainnet.g.alchemy.com/v2/k2",
    ]
    assert chain.rpc_urls_from_env({}) == []


def test_redact_hides_alchemy_key():
    assert chain.redact_url("https://polygon-mainnet.g.alchemy.com/v2/secret") == "https://polygon-mainnet.g.alchemy.com/v2/***"


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake(monkeypatch, behaviour):
    seen = []

    def urlopen(request, timeout=0):
        seen.append(request.full_url)
        outcome = behaviour[request.full_url]
        if isinstance(outcome, Exception):
            raise outcome
        return _Response(json.dumps(outcome).encode())

    monkeypatch.setattr(chain.urllib.request, "urlopen", urlopen)
    chain._preferred.clear()
    return seen


def test_rpc_call_fails_over_on_rate_limit_and_remembers_the_good_endpoint(monkeypatch):
    seen = _fake(monkeypatch, {
        "https://a": urllib.error.HTTPError("https://a", 429, "busy", {}, io.BytesIO()),
        "https://b": {"jsonrpc": "2.0", "id": 1, "error": {"code": -32005, "message": "rate limited"}},
        "https://c": {"jsonrpc": "2.0", "id": 1, "result": "0x10"},
    })
    assert chain.rpc_call("https://a,https://b,https://c", "eth_blockNumber", []) == "0x10"
    assert seen == ["https://a", "https://b", "https://c"]
    seen.clear()
    chain.rpc_call("https://a,https://b,https://c", "eth_blockNumber", [])
    assert seen == ["https://c"]


def test_rpc_call_raises_a_revert_without_trying_other_endpoints(monkeypatch):
    seen = _fake(monkeypatch, {
        "https://a": {"jsonrpc": "2.0", "id": 1, "error": {"code": 3, "message": "execution reverted"}},
        "https://b": {"jsonrpc": "2.0", "id": 1, "result": "0x1"},
    })
    with pytest.raises(chain.RpcError, match="reverted"):
        chain.rpc_call("https://a,https://b", "eth_call", [])
    assert seen == ["https://a"]


def test_rpc_call_reports_every_failure_without_keys(monkeypatch):
    _fake(monkeypatch, {
        "https://polygon-mainnet.g.alchemy.com/v2/k1": urllib.error.URLError("down"),
    })
    with pytest.raises(chain.RpcError) as info:
        chain.rpc_call("https://polygon-mainnet.g.alchemy.com/v2/k1", "eth_blockNumber", [])
    assert "k1" not in str(info.value)
    with pytest.raises(chain.RpcError, match="no Polygon RPC"):
        chain.rpc_call("", "eth_blockNumber", [])


KEY = "0x" + "11" * 32


def test_derive_funder_prefers_a_deployed_legacy_wallet(monkeypatch):
    eoa, legacy, current = chain.deposit_wallet_candidates(KEY)
    assert len({eoa.lower(), legacy.lower(), current.lower()}) == 3
    assert chain.derive_funder(KEY) == current  # no RPC: the current wallet
    monkeypatch.setattr(chain, "is_deployed", lambda rpc, address: address == legacy)
    assert chain.derive_funder(KEY, "https://a") == legacy
    monkeypatch.setattr(chain, "is_deployed", lambda rpc, address: False)
    assert chain.derive_funder(KEY, "https://a") == current


def test_config_derives_funder_from_the_key(sim_env, monkeypatch):
    from maker_bot.config import load_config

    monkeypatch.delenv("POLYMARKET_FUNDER", raising=False)
    monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", KEY)
    monkeypatch.setenv("ALCHEMY_KEYS", "k1,k2")
    monkeypatch.setattr(chain, "is_deployed", lambda rpc, address: False)
    config = load_config()
    assert config.funder == chain.deposit_wallet_candidates(KEY)[2]
    assert chain.split_urls(config.polygon_rpc) == [
        "https://polygon-mainnet.g.alchemy.com/v2/k1",
        "https://polygon-mainnet.g.alchemy.com/v2/k2",
    ]
    monkeypatch.setenv("POLYMARKET_FUNDER", "0xabc")
    assert load_config().funder == "0xabc"


def test_live_start_grants_missing_approvals_and_fails_closed():
    from maker_bot.gateway import GaslessNotConfigured, ensure_trading_approvals

    class Client:
        calls = 0

        def setup_trading_approvals(self):
            Client.calls += 1

    ensure_trading_approvals(Client())
    assert Client.calls == 1

    class Broken:
        def setup_trading_approvals(self):
            raise RuntimeError("relayer down")

    with pytest.raises(GaslessNotConfigured, match="approvals"):
        ensure_trading_approvals(Broken())
