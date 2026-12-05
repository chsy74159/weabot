from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from weabot.adapters.polymarket_clob import OrderSigner, PolymarketClobAdapter
from weabot.config import EnvSettings


class _FakeResp:
    def __init__(self, status_code: int, payload: Any):
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        return self._payload


class _FakeClient:
    def __init__(self, post_responses: dict[str, _FakeResp] | None = None, get_response: _FakeResp | None = None):
        self._post_responses = post_responses or {}
        self._get_response = get_response

    async def post(self, url: str, json: Any = None, timeout: float = 6.0) -> _FakeResp:
        return self._post_responses[url]

    async def get(self, url: str, params: dict[str, Any] | None = None, timeout: float = 6.0) -> _FakeResp:
        assert self._get_response is not None
        return self._get_response


class _FakeHttpFactory:
    def __init__(self, client: _FakeClient):
        self._client = client

    def get(self, route: str) -> _FakeClient:
        return self._client


@pytest.mark.asyncio
async def test_onchain_balances_sums_pusd_and_skips_error_rpc() -> None:
    env = EnvSettings(
        _env_file=None,
        POLYGON_RPC_URLS="https://bad-rpc.local,https://err-batch.local,https://good-rpc.local",
        POLYMARKET_FUNDER_ADDRESS="0xD7cB207CAE6C92993C9A5bC1F5c652EAaf9b3DE0",
    )
    signer = OrderSigner(env)

    # 480.871119 pUSD = 480871119 = 0x1ca982cf; 1.5 USDC.e = 1500000 = 0x16e360; 0.5 POL = 5e17
    fake_client = _FakeClient(
        post_responses={
            "https://bad-rpc.local": _FakeResp(
                200,
                {"jsonrpc": "2.0", "error": {"code": -32000, "message": "Unauthorized"}, "id": None},
            ),
            "https://err-batch.local": _FakeResp(
                200,
                [
                    {"jsonrpc": "2.0", "id": 1, "error": {"code": -32005, "message": "limit exceeded"}},
                    {"jsonrpc": "2.0", "id": 2, "result": "0x0"},
                    {"jsonrpc": "2.0", "id": 3, "result": "0x0"},
                    {"jsonrpc": "2.0", "id": 4, "result": "0x0"},
                ],
            ),
            "https://good-rpc.local": _FakeResp(
                200,
                [
                    {"jsonrpc": "2.0", "id": 1, "result": hex(480_871_119)},
                    {"jsonrpc": "2.0", "id": 2, "result": hex(1_500_000)},
                    {"jsonrpc": "2.0", "id": 3, "result": "0x0"},
                    {"jsonrpc": "2.0", "id": 4, "result": hex(500_000_000_000_000_000)},
                ],
            ),
        }
    )
    adapter = PolymarketClobAdapter(_FakeHttpFactory(fake_client), env, signer)  # type: ignore[arg-type]

    bal = await adapter.get_onchain_balances()
    assert bal["query_success"] is True
    assert bal["pusd"] == Decimal("480.871119")
    assert bal["usdc_e"] == Decimal("1.5")
    assert bal["usdc_native"] == Decimal("0")
    assert bal["usdc_total"] == Decimal("482.371119")
    assert bal["pol"] == Decimal("0.5")


@pytest.mark.asyncio
async def test_onchain_balances_fail_closed_on_malformed_rpc() -> None:
    env = EnvSettings(
        _env_file=None,
        POLYGON_RPC_URLS="https://bad-rpc.local",
        POLYMARKET_FUNDER_ADDRESS="0xD7cB207CAE6C92993C9A5bC1F5c652EAaf9b3DE0",
    )
    signer = OrderSigner(env)
    fake_client = _FakeClient(
        post_responses={
            "https://bad-rpc.local": _FakeResp(
                200,
                {"jsonrpc": "2.0", "error": {"code": -32000, "message": "Unauthorized"}, "id": None},
            ),
        }
    )
    adapter = PolymarketClobAdapter(_FakeHttpFactory(fake_client), env, signer)  # type: ignore[arg-type]

    bal = await adapter.get_onchain_balances()
    assert bal["query_success"] is False


@pytest.mark.asyncio
async def test_remote_position_value_parses_data_api_v2() -> None:
    env = EnvSettings(
        _env_file=None,
        POLYMARKET_FUNDER_ADDRESS="0xD7cB207CAE6C92993C9A5bC1F5c652EAaf9b3DE0",
    )
    signer = OrderSigner(env)
    fake_client = _FakeClient(
        get_response=_FakeResp(
            200,
            {"data": {"proxy_wallet": "0xd7cb207cae6c92993c9a5bc1f5c652eaaf9b3de0", "value": 78.32}},
        )
    )
    adapter = PolymarketClobAdapter(_FakeHttpFactory(fake_client), env, signer)  # type: ignore[arg-type]

    res = await adapter.get_remote_position_value()
    assert res["query_success"] is True
    assert res["position_value_usdc"] == Decimal("78.32")
