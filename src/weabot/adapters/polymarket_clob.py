"""Polymarket CLOB REST adapter, EIP-712 OrderSigner, and multi-RPC Polygon balances."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from typing import Any

from eth_account import Account
from eth_account.messages import encode_typed_data

from ..config import EnvSettings
from ..domain.orders import OrderIntent, OrderState
from .http_factory import HttpClientFactory

logger = logging.getLogger("PolymarketClobAdapter")

CLOB_BASE_URL = "https://clob.polymarket.com"
CHAIN_ID = 137

CTF_EXCHANGE_ADDR = "0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E"
NEGRISK_CTF_EXCHANGE_ADDR = "0xC5d563A36AE78145C45a50134d48A1215220f80a"
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"

USDC_E_ADDRESS = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
USDC_NATIVE_ADDRESS = "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"

_USDC_DECIMALS = Decimal("1000000")


@dataclass(frozen=True)
class ClobApiCreds:
    api_key: str
    api_secret: str
    api_passphrase: str


@dataclass(frozen=True)
class ClobSubmitResult:
    mapped_state: OrderState
    clob_order_id: str | None
    order_hash: str
    filled_shares: Decimal
    avg_fill_price: Decimal
    error_msg: str
    raw_status: str


def map_clob_status_to_order_state(
    resp: dict[str, Any],
    *,
    is_limit: bool,
) -> tuple[OrderState, str]:
    """Map CLOB HTTP 200 payload cleanly; `delayed` NEVER fails into re-buy loop!"""
    if resp.get("success") is False:
        return "FAILED_FINAL", str(resp.get("errorMsg") or resp.get("error") or "CLOB success=False")
    err = str(resp.get("errorMsg") or resp.get("error") or "").strip()
    if err:
        return "FAILED_FINAL", err

    status = str(resp.get("status") or "").strip().lower()
    if status == "matched":
        return "FILLED", ""
    if status == "delayed":
        return "LIVE_DELAYED", ""
    if status == "live":
        return "LIVE_OPEN", ""
    if status in ("unmatched", "canceled", "cancelled", "rejected", "failed", "invalid"):
        return "FAILED_FINAL", f"CLOB order {status}"
    if is_limit and (resp.get("orderID") or resp.get("id")):
        return "LIVE_OPEN", ""
    if resp.get("orderID") or resp.get("id"):
        return "RECONCILING", "Ambiguous CLOB status; handed to reconciler"
    return "FAILED_FINAL", "Empty CLOB order response"


def _to_base_units(val: Decimal) -> int:
    return int((val * _USDC_DECIMALS).to_integral_value(rounding=ROUND_DOWN))


def _build_l2_hmac_signature(
    secret_b64: str,
    timestamp: str,
    method: str,
    request_path: str,
    body: str = "",
) -> str:
    decoded_secret = base64.urlsafe_b64decode(secret_b64)
    msg = f"{timestamp}{method.upper()}{request_path}{body}".encode("utf-8")
    digest = hmac.new(decoded_secret, msg, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("utf-8")


class OrderSigner:
    """Isolated EIP-712 signer; business layers never read raw private key strings."""

    def __init__(self, env: EnvSettings):
        pk = env.polymarket_private_key.get_secret_value().strip()
        self._account = Account.from_key(pk) if pk else None
        self._funder = env.polymarket_funder_address.strip() or (
            self._account.address if self._account else ""
        )
        self._sig_type = env.polymarket_signature_type
        self._creds: ClobApiCreds | None = (
            ClobApiCreds(
                api_key=env.clob_api_key.get_secret_value().strip(),
                api_secret=env.clob_api_secret.get_secret_value().strip(),
                api_passphrase=env.clob_api_passphrase.get_secret_value().strip(),
            )
            if env.has_preconfigured_clob_creds
            else None
        )

    @property
    def is_ready(self) -> bool:
        return self._account is not None

    @property
    def signer_address(self) -> str:
        return self._account.address if self._account else ""

    @property
    def maker_address(self) -> str:
        if self._sig_type == 0:
            return self.signer_address
        return self._funder or self.signer_address

    @property
    def creds(self) -> ClobApiCreds | None:
        return self._creds

    def set_creds(self, creds: ClobApiCreds) -> None:
        self._creds = creds

    def sign_l1_auth_headers(self, nonce: int = 0) -> dict[str, str]:
        if self._account is None:
            raise RuntimeError("Signer private key not configured")
        ts = str(int(time.time()))
        typed = {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                ],
                "ClobAuth": [
                    {"name": "address", "type": "address"},
                    {"name": "timestamp", "type": "string"},
                    {"name": "nonce", "type": "uint256"},
                    {"name": "message", "type": "string"},
                ],
            },
            "primaryType": "ClobAuth",
            "domain": {
                "name": "ClobAuthDomain",
                "version": "1",
                "chainId": CHAIN_ID,
            },
            "message": {
                "address": self._account.address,
                "timestamp": ts,
                "nonce": nonce,
                "message": "This message attests that I control the given wallet",
            },
        }
        signable = encode_typed_data(full_message=typed)
        signed = self._account.sign_message(signable)
        return {
            "POLY_ADDRESS": self._account.address,
            "POLY_SIGNATURE": signed.signature.to_0x_hex(),
            "POLY_TIMESTAMP": ts,
            "POLY_NONCE": str(nonce),
        }

    def sign_l2_headers(self, method: str, request_path: str, body: str = "") -> dict[str, str]:
        if self._account is None or self._creds is None:
            raise RuntimeError("CLOB L2 API credentials not initialized")
        ts = str(int(time.time()))
        sig = _build_l2_hmac_signature(self._creds.api_secret, ts, method, request_path, body)
        return {
            "POLY_ADDRESS": self._account.address,
            "POLY_SIGNATURE": sig,
            "POLY_TIMESTAMP": ts,
            "POLY_API_KEY": self._creds.api_key,
            "POLY_PASSPHRASE": self._creds.api_passphrase,
        }

    def build_and_sign_order(
        self,
        intent: OrderIntent,
        *,
        chain_expiration_ts: int,
        fee_rate_bps: int = 0,
        nonce: int = 0,
    ) -> tuple[dict[str, Any], str]:
        """Build deterministic EIP-712 order payload and return (signed_payload, order_hash)."""
        if self._account is None:
            raise RuntimeError("Signer private key not configured")

        salt = secrets.randbits(48)
        if intent.side == "BUY":
            maker_amount = _to_base_units(intent.shares * intent.limit_price)
            taker_amount = _to_base_units(intent.shares)
            side_int = 0
        else:
            maker_amount = _to_base_units(intent.shares)
            taker_amount = _to_base_units(intent.shares * intent.limit_price)
            side_int = 1

        verifying_contract = NEGRISK_CTF_EXCHANGE_ADDR if intent.neg_risk else CTF_EXCHANGE_ADDR
        order_msg = {
            "salt": salt,
            "maker": self.maker_address,
            "signer": self._account.address,
            "taker": ZERO_ADDRESS,
            "tokenId": int(intent.token_id),
            "makerAmount": maker_amount,
            "takerAmount": taker_amount,
            "expiration": int(chain_expiration_ts),
            "nonce": nonce,
            "feeRateBps": fee_rate_bps,
            "side": side_int,
            "signatureType": self._sig_type,
        }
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
                    {"name": "taker", "type": "address"},
                    {"name": "tokenId", "type": "uint256"},
                    {"name": "makerAmount", "type": "uint256"},
                    {"name": "takerAmount", "type": "uint256"},
                    {"name": "expiration", "type": "uint256"},
                    {"name": "nonce", "type": "uint256"},
                    {"name": "feeRateBps", "type": "uint256"},
                    {"name": "side", "type": "uint8"},
                    {"name": "signatureType", "type": "uint8"},
                ],
            },
            "primaryType": "Order",
            "domain": {
                "name": "Polymarket CTF Exchange",
                "version": "1",
                "chainId": CHAIN_ID,
                "verifyingContract": verifying_contract,
            },
            "message": order_msg,
        }
        signable = encode_typed_data(full_message=typed)
        signed = self._account.sign_message(signable)
        order_hash = "0x" + signable.body.hex()

        payload = {
            "order": {
                "salt": salt,
                "maker": order_msg["maker"],
                "signer": order_msg["signer"],
                "taker": order_msg["taker"],
                "tokenId": str(intent.token_id),
                "makerAmount": str(maker_amount),
                "takerAmount": str(taker_amount),
                "expiration": str(order_msg["expiration"]),
                "nonce": str(nonce),
                "feeRateBps": str(fee_rate_bps),
                "side": intent.side,
                "signatureType": self._sig_type,
                "signature": signed.signature.to_0x_hex(),
            },
            "owner": self._creds.api_key if self._creds else "",
            "orderType": {
                "MARKET_IOC": "FAK",
                "MARKET_FOK": "FOK",
                "LIMIT_GTC": "GTC",
                "LIMIT_GTD": "GTD",
            }[intent.order_kind],
            "postOnly": intent.post_only,
        }
        return payload, order_hash


class PolymarketClobAdapter:
    """Async Polymarket CLOB REST & Polygon RPC adapter."""

    def __init__(self, http_factory: HttpClientFactory, env: EnvSettings, signer: OrderSigner):
        self._http = http_factory
        self._env = env
        self._signer = signer

    async def ensure_api_creds(self) -> ClobApiCreds:
        if self._signer.creds is not None:
            return self._signer.creds
        client = self._http.get("polymarket")
        headers = self._signer.sign_l1_auth_headers()
        resp = await client.get(f"{CLOB_BASE_URL}/auth/derive-api-key", headers=headers, timeout=10.0)
        if resp.status_code != 200:
            resp = await client.post(f"{CLOB_BASE_URL}/auth/api-key", headers=headers, timeout=10.0)
        if resp.status_code != 200:
            raise RuntimeError(f"CLOB API key derivation failed: HTTP {resp.status_code}")
        data = resp.json()
        creds = ClobApiCreds(
            api_key=str(data["apiKey"]),
            api_secret=str(data["secret"]),
            api_passphrase=str(data["passphrase"]),
        )
        self._signer.set_creds(creds)
        return creds

    async def get_orderbook(
        self, token_id: str
    ) -> tuple[list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]] | None:
        client = self._http.get("polymarket")
        try:
            resp = await client.get(
                f"{CLOB_BASE_URL}/book",
                params={"token_id": token_id},
                timeout=8.0,
            )
            if resp.status_code != 200:
                return None
            data = resp.json()
            bids = [
                (Decimal(str(b["price"])), Decimal(str(b["size"])))
                for b in (data.get("bids") or [])
                if b.get("price") and b.get("size")
            ]
            asks = [
                (Decimal(str(a["price"])), Decimal(str(a["size"])))
                for a in (data.get("asks") or [])
                if a.get("price") and a.get("size")
            ]
            return bids, asks
        except Exception as e:
            logger.debug(f"[CLOB] get_orderbook({token_id}) error: {e}")
            return None

    async def post_signed_order(
        self,
        payload: dict[str, Any],
        order_hash: str,
        *,
        is_limit: bool,
    ) -> ClobSubmitResult:
        await self.ensure_api_creds()
        payload["owner"] = self._signer.creds.api_key  # type: ignore[union-attr]
        body = json.dumps(payload, separators=(",", ":"))
        headers = self._signer.sign_l2_headers("POST", "/order", body)
        headers["Content-Type"] = "application/json"

        client = self._http.get("polymarket")
        try:
            resp = await client.post(
                f"{CLOB_BASE_URL}/order",
                content=body,
                headers=headers,
                timeout=12.0,
            )
            if resp.status_code >= 500:
                return ClobSubmitResult(
                    mapped_state="RECONCILING",
                    clob_order_id=None,
                    order_hash=order_hash,
                    filled_shares=Decimal("0"),
                    avg_fill_price=Decimal("0"),
                    error_msg=f"HTTP {resp.status_code}",
                    raw_status="server_error",
                )
            data = resp.json()
            if resp.status_code != 200:
                return ClobSubmitResult(
                    mapped_state="FAILED_FINAL",
                    clob_order_id=None,
                    order_hash=order_hash,
                    filled_shares=Decimal("0"),
                    avg_fill_price=Decimal("0"),
                    error_msg=str(data.get("error") or data.get("errorMsg") or f"HTTP {resp.status_code}"),
                    raw_status=str(data.get("status") or ""),
                )

            mapped, err = map_clob_status_to_order_state(data, is_limit=is_limit)
            clob_id = data.get("orderID") or data.get("id")
            taking = Decimal(str(data.get("takingAmount") or "0"))
            making = Decimal(str(data.get("makingAmount") or "0"))
            avg_p = Decimal("0")
            filled_sh = Decimal("0")
            if mapped == "FILLED" and taking > 0 and making > 0:
                side = payload["order"]["side"]
                if side == "BUY":
                    filled_sh = taking
                    avg_p = making / taking
                else:
                    filled_sh = making
                    avg_p = taking / making
            return ClobSubmitResult(
                mapped_state=mapped,
                clob_order_id=str(clob_id) if clob_id else None,
                order_hash=order_hash,
                filled_shares=filled_sh,
                avg_fill_price=avg_p,
                error_msg=err,
                raw_status=str(data.get("status") or ""),
            )
        except Exception as e:
            # Timeout / network disconnect: hand off to reconciler rather than double-buying!
            return ClobSubmitResult(
                mapped_state="RECONCILING",
                clob_order_id=None,
                order_hash=order_hash,
                filled_shares=Decimal("0"),
                avg_fill_price=Decimal("0"),
                error_msg=str(e),
                raw_status="network_uncertain",
            )

    async def get_order(self, clob_order_id: str) -> dict[str, Any] | None:
        try:
            await self.ensure_api_creds()
            path = f"/data/order/{clob_order_id}"
            headers = self._signer.sign_l2_headers("GET", path, "")
            client = self._http.get("polymarket")
            resp = await client.get(f"{CLOB_BASE_URL}{path}", headers=headers, timeout=8.0)
            if resp.status_code == 200:
                return resp.json()
        except Exception as e:
            logger.debug(f"[CLOB] get_order({clob_order_id}) error: {e}")
        return None

    async def cancel_orders(self, clob_order_ids: list[str]) -> bool:
        if not clob_order_ids:
            return True
        try:
            await self.ensure_api_creds()
            body = json.dumps(clob_order_ids, separators=(",", ":"))
            headers = self._signer.sign_l2_headers("DELETE", "/orders", body)
            headers["Content-Type"] = "application/json"
            client = self._http.get("polymarket")
            resp = await client.request("DELETE", f"{CLOB_BASE_URL}/orders", content=body, headers=headers, timeout=10.0)
            return resp.status_code == 200
        except Exception as e:
            logger.warning(f"[CLOB] cancel_orders error: {e}")
            return False

    async def cancel_all(self) -> bool:
        try:
            await self.ensure_api_creds()
            headers = self._signer.sign_l2_headers("DELETE", "/cancel-all", "")
            client = self._http.get("polymarket")
            resp = await client.request("DELETE", f"{CLOB_BASE_URL}/cancel-all", headers=headers, timeout=10.0)
            return resp.status_code == 200
        except Exception as e:
            logger.warning(f"[CLOB] cancel_all error: {e}")
            return False

    async def get_onchain_balances(self, wallet_address: str | None = None) -> dict[str, Any]:
        """Fail-closed Polygon RPC balance check (returns query_success=False on RPC failure)."""
        addr = (wallet_address or self._signer.maker_address or "").strip()
        if not addr.startswith("0x") or len(addr) != 42:
            return {"query_success": False, "usdc_total": Decimal("0"), "pol": Decimal("0")}

        padded = addr[2:].lower().rjust(64, "0")
        erc20_data = "0x70a08231" + padded
        client = self._http.get("polymarket")

        for rpc in self._env.rpc_urls:
            try:
                batch = [
                    {"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": USDC_E_ADDRESS, "data": erc20_data}, "latest"]},
                    {"jsonrpc": "2.0", "id": 2, "method": "eth_call", "params": [{"to": USDC_NATIVE_ADDRESS, "data": erc20_data}, "latest"]},
                    {"jsonrpc": "2.0", "id": 3, "method": "eth_getBalance", "params": [addr, "latest"]},
                ]
                resp = await client.post(rpc, json=batch, timeout=6.0)
                if resp.status_code != 200:
                    continue
                res = {item["id"]: item.get("result") for item in resp.json() if isinstance(item, dict)}
                usdc_e = Decimal(int(res.get(1) or "0x0", 16)) / _USDC_DECIMALS
                usdc_n = Decimal(int(res.get(2) or "0x0", 16)) / _USDC_DECIMALS
                pol = Decimal(int(res.get(3) or "0x0", 16)) / Decimal("1000000000000000000")
                return {
                    "query_success": True,
                    "usdc_e": usdc_e,
                    "usdc_native": usdc_n,
                    "usdc_total": usdc_e + usdc_n,
                    "pol": pol,
                }
            except Exception as e:
                logger.debug(f"[PolygonRPC] Balance query failed on {rpc}: {e}")
                continue
        return {"query_success": False, "usdc_total": Decimal("0"), "pol": Decimal("0")}
