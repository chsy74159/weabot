from __future__ import annotations

from decimal import Decimal

from eth_account import Account
from eth_account.messages import encode_typed_data

from weabot.adapters.polymarket_clob import (
    BYTES32_ZERO,
    CHAIN_ID,
    CTF_EXCHANGE_ADDR,
    EXCHANGE_V3_ADDR,
    NEGRISK_CTF_EXCHANGE_ADDR,
    OrderSigner,
)
from weabot.config import EnvSettings
from weabot.domain.orders import OrderIntent

_TEST_PK = "0x" + "11" * 32
_TEST_FUNDER = "0xD7cB207CAE6C92993C9A5bC1F5c652EAaf9b3DE0"
_TEST_TOKEN = "1235539989177877171375029691837502746279400296091837055194153300338375918592"


def _make_intent(*, order_kind: str = "MARKET_IOC", side: str = "BUY", neg_risk: bool = True) -> OrderIntent:
    return OrderIntent(
        idempotency_key="k1",
        strategy_id="strat_1",
        strategy_type="tail_market_taker",
        city="Qingdao",
        station_local_date="2026-12-04",
        event_id="e1",
        condition_id="c1",
        market_id="m1",
        market_question="q",
        bucket_label="13C",
        token_id=_TEST_TOKEN,
        counter_token_id="2",
        outcome="YES",
        side=side,  # type: ignore[arg-type]
        order_kind=order_kind,  # type: ignore[arg-type]
        limit_price=Decimal("0.997"),
        amount_usdc=Decimal("5.00"),
        shares=Decimal("5.01"),
        tick_size=Decimal("0.001"),
        min_order_size=Decimal("5"),
        neg_risk=neg_risk,
        post_only=(order_kind == "LIMIT_GTD"),
        reason="test",
        created_ts=1796372500.0,
    )


def test_clob_v2_market_buy_payload_and_eip712_recovery() -> None:
    env = EnvSettings(
        _env_file=None,
        POLYMARKET_PRIVATE_KEY=_TEST_PK,
        POLYMARKET_FUNDER_ADDRESS=_TEST_FUNDER,
        POLYMARKET_SIGNATURE_TYPE=2,
    )
    signer = OrderSigner(env)
    intent = _make_intent(order_kind="MARKET_IOC", side="BUY", neg_risk=True)

    payload, order_hash = signer.build_and_sign_order(
        intent, chain_expiration_ts=0, salt=123456, timestamp_ms=1796372500000
    )

    assert payload["orderType"] == "FAK"
    assert payload["postOnly"] is False
    assert payload["deferExec"] is False
    o = payload["order"]
    assert o["salt"] == 123456
    assert o["maker"] == _TEST_FUNDER
    assert o["signer"] == signer.signer_address
    assert o["makerAmount"] == "5000000"  # Market BUY: 2-decimal USDC makerAmount
    assert o["takerAmount"] == "5015040"  # 5.00 / 0.997 floored to 5 decimals
    assert o["expiration"] == "0"
    assert o["timestamp"] == "1796372500000"
    assert o["metadata"] == BYTES32_ZERO
    assert o["builder"] == BYTES32_ZERO
    assert "taker" not in o and "nonce" not in o and "feeRateBps" not in o
    assert order_hash.startswith("0x") and len(order_hash) == 66

    # Verify EIP-712 signature recovers the signer address against V2 NegRisk domain
    typed = {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "Order": [
                {"name": "salt", "type": "uint256"},
                {"name": "maker", "type": "address"},
                {"name": "signer", "type": "address"},
                {"name": "tokenId", "type": "uint256"},
                {"name": "makerAmount", "type": "uint256"},
                {"name": "takerAmount", "type": "uint256"},
                {"name": "side", "type": "uint8"},
                {"name": "signatureType", "type": "uint8"},
                {"name": "timestamp", "type": "uint256"},
                {"name": "metadata", "type": "bytes32"},
                {"name": "builder", "type": "bytes32"},
            ],
        },
        "primaryType": "Order",
        "domain": {
            "name": "Polymarket CTF Exchange",
            "version": "2",
            "chainId": CHAIN_ID,
            "verifyingContract": NEGRISK_CTF_EXCHANGE_ADDR,
        },
        "message": {
            "salt": 123456,
            "maker": _TEST_FUNDER,
            "signer": signer.signer_address,
            "tokenId": int(_TEST_TOKEN),
            "makerAmount": 5000000,
            "takerAmount": 5015040,
            "side": 0,
            "signatureType": 2,
            "timestamp": 1796372500000,
            "metadata": b"\x00" * 32,
            "builder": b"\x00" * 32,
        },
    }
    recovered = Account.recover_message(encode_typed_data(full_message=typed), signature=o["signature"])
    assert recovered == signer.signer_address


def test_clob_v2_limit_buy_uses_standard_contract_when_not_negrisk() -> None:
    env = EnvSettings(
        _env_file=None,
        POLYMARKET_PRIVATE_KEY=_TEST_PK,
        POLYMARKET_FUNDER_ADDRESS=_TEST_FUNDER,
        POLYMARKET_SIGNATURE_TYPE=2,
    )
    signer = OrderSigner(env)
    intent = _make_intent(order_kind="LIMIT_GTD", side="BUY", neg_risk=False)

    payload, _ = signer.build_and_sign_order(
        intent, chain_expiration_ts=1796373000, salt=777, timestamp_ms=1796372500000
    )
    o = payload["order"]
    assert payload["orderType"] == "GTD"
    assert payload["postOnly"] is True
    assert o["expiration"] == "1796373000"
    assert o["takerAmount"] == "5010000"  # Limit BUY: 2-decimal shares takerAmount
    assert o["makerAmount"] == "4994970"  # 5.01 * 0.997 = 4.99497

    typed = {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "Order": [
                {"name": "salt", "type": "uint256"},
                {"name": "maker", "type": "address"},
                {"name": "signer", "type": "address"},
                {"name": "tokenId", "type": "uint256"},
                {"name": "makerAmount", "type": "uint256"},
                {"name": "takerAmount", "type": "uint256"},
                {"name": "side", "type": "uint8"},
                {"name": "signatureType", "type": "uint8"},
                {"name": "timestamp", "type": "uint256"},
                {"name": "metadata", "type": "bytes32"},
                {"name": "builder", "type": "bytes32"},
            ],
        },
        "primaryType": "Order",
        "domain": {
            "name": "Polymarket CTF Exchange",
            "version": "2",
            "chainId": CHAIN_ID,
            "verifyingContract": CTF_EXCHANGE_ADDR,
        },
        "message": {
            "salt": 777,
            "maker": _TEST_FUNDER,
            "signer": signer.signer_address,
            "tokenId": int(_TEST_TOKEN),
            "makerAmount": 4994970,
            "takerAmount": 5010000,
            "side": 0,
            "signatureType": 2,
            "timestamp": 1796372500000,
            "metadata": b"\x00" * 32,
            "builder": b"\x00" * 32,
        },
    }
    recovered = Account.recover_message(encode_typed_data(full_message=typed), signature=o["signature"])
    assert recovered == signer.signer_address


def test_clob_v3_protocol_v2_sequential_token_uses_exchange_v3_and_poly_1271() -> None:
    env = EnvSettings(
        _env_file=None,
        POLYMARKET_PRIVATE_KEY=_TEST_PK,
        POLYMARKET_FUNDER_ADDRESS=_TEST_FUNDER,
        POLYMARKET_SIGNATURE_TYPE=3,
    )
    signer = OrderSigner(env)
    # Sequential YES/NO positionIds (diff == 1) automatically select Exchange V3 (domain version "3")
    intent = OrderIntent(
        idempotency_key="k_v3",
        strategy_id="strat_1",
        strategy_type="tail_market_taker",
        city="Qingdao",
        station_local_date="2026-12-04",
        event_id="e1",
        condition_id="0x02bb4a7545d577eeadfa0f5af9b09af939000b00000000000000000000000400",
        market_id="m1",
        market_question="q",
        bucket_label="13C",
        token_id=_TEST_TOKEN,
        counter_token_id=str(int(_TEST_TOKEN) + 1),
        outcome="YES",
        side="BUY",
        order_kind="MARKET_IOC",
        limit_price=Decimal("0.996"),
        amount_usdc=Decimal("5.00"),
        shares=Decimal("5.02"),
        tick_size=Decimal("0.001"),
        min_order_size=Decimal("5"),
        neg_risk=True,
        post_only=False,
        reason="test",
        created_ts=1796372500.0,
    )

    payload, order_hash = signer.build_and_sign_order(
        intent, chain_expiration_ts=0, salt=999, timestamp_ms=1796372500000
    )
    o = payload["order"]
    assert o["maker"] == _TEST_FUNDER
    assert o["signer"] == _TEST_FUNDER
    assert o["signatureType"] == 3

    typed = {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "Order": [
                {"name": "salt", "type": "uint256"},
                {"name": "maker", "type": "address"},
                {"name": "signer", "type": "address"},
                {"name": "tokenId", "type": "uint256"},
                {"name": "makerAmount", "type": "uint256"},
                {"name": "takerAmount", "type": "uint256"},
                {"name": "side", "type": "uint8"},
                {"name": "signatureType", "type": "uint8"},
                {"name": "timestamp", "type": "uint256"},
                {"name": "metadata", "type": "bytes32"},
                {"name": "builder", "type": "bytes32"},
            ],
        },
        "primaryType": "Order",
        "domain": {
            "name": "Polymarket CTF Exchange",
            "version": "3",
            "chainId": CHAIN_ID,
            "verifyingContract": EXCHANGE_V3_ADDR,
        },
        "message": {
            "salt": 999,
            "maker": _TEST_FUNDER,
            "signer": _TEST_FUNDER,
            "tokenId": int(_TEST_TOKEN),
            "makerAmount": 5000000,
            "takerAmount": 5020080,
            "side": 0,
            "signatureType": 3,
            "timestamp": 1796372500000,
            "metadata": b"\x00" * 32,
            "builder": b"\x00" * 32,
        },
    }
    enc = encode_typed_data(full_message=typed)
    from eth_utils import keccak

    expected_hash = "0x" + keccak(b"\x19" + enc.version + enc.header + enc.body).hex()
    assert order_hash == expected_hash
    # Signature embeds appDomainSeparator (Exchange V3) + contentsHash
    sig_raw = bytes.fromhex(o["signature"][2:])
    assert len(sig_raw) > 65 + 32 + 32
    assert sig_raw[65:97] == enc.header
    assert sig_raw[97:129] == enc.body
