"""Polymarket CLOB REST adapter, EIP-712 OrderSigner, and multi-RPC Polygon balances."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Any, Literal

from eth_abi import encode as abi_encode
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import is_hex_address, to_checksum_address
from eth_utils import keccak as eth_keccak

from ..config import EnvSettings
from ..domain.orders import OrderIntent, OrderState
from .http_factory import HttpClientFactory

logger = logging.getLogger("PolymarketClobAdapter")

CLOB_BASE_URL = "https://clob.polymarket.com"
DATA_API_V2_URL = "https://data-api.polymarket.com/v2"
CHAIN_ID = 137

CTF_EXCHANGE_ADDR = "0xE111180000d2663C0091e4f400237545B87B996B"
NEGRISK_CTF_EXCHANGE_ADDR = "0xe2222d279d744050d28e00520010520000310F59"
EXCHANGE_V3_ADDR = "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa"
CTF_EXCHANGE_V1_ADDR = "0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E"
NEGRISK_CTF_EXCHANGE_V1_ADDR = "0xC5d563A36AE78145C45a50134d48A1215220f80a"
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
BYTES32_ZERO = "0x0000000000000000000000000000000000000000000000000000000000000000"

PUSD_ADDRESS = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
USDC_E_ADDRESS = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
USDC_NATIVE_ADDRESS = "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"
POSITION_MANAGER_V2_ADDR = "0x006F54F7f9A22e0000CC2AB60031000000ae9fEF"
MAX_UINT256 = (1 << 256) - 1
_ERC20_ALLOWANCE_SELECTOR = "0xdd62ed3e"
_ERC1155_IS_APPROVED_FOR_ALL_SELECTOR = "0xe985e9c5"

_USDC_DECIMALS = Decimal("1000000")
_CTF_V2_DOMAIN_NAME = "Polymarket CTF Exchange"
_CTF_V2_DOMAIN_VERSION = "2"
_ORDER_V2_TYPE_STRING = (
    "Order(uint256 salt,address maker,address signer,uint256 tokenId,"
    "uint256 makerAmount,uint256 takerAmount,uint8 side,uint8 signatureType,"
    "uint256 timestamp,bytes32 metadata,bytes32 builder)"
)
_SOLADY_V2_TYPE_STRING = (
    "TypedDataSign(Order contents,string name,string version,uint256 chainId,"
    "address verifyingContract,bytes32 salt)"
    f"{_ORDER_V2_TYPE_STRING}"
)
_EIP712_DOMAIN_TYPE_STRING = (
    "EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"
)
_ROUNDING_CONFIG: dict[Decimal, tuple[int, int, int]] = {
    Decimal("0.1"): (1, 2, 3),
    Decimal("0.01"): (2, 2, 4),
    Decimal("0.005"): (3, 2, 5),
    Decimal("0.0025"): (4, 2, 6),
    Decimal("0.001"): (3, 2, 5),
    Decimal("0.0001"): (4, 2, 6),
}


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
    return int((val * _USDC_DECIMALS).to_integral_value(rounding=ROUND_HALF_UP))


def _quant_down(val: Decimal, places: int) -> Decimal:
    return val.quantize(Decimal(10) ** -places, rounding=ROUND_DOWN)


def _quant_round(val: Decimal, places: int) -> Decimal:
    return val.quantize(Decimal(10) ** -places, rounding=ROUND_HALF_UP)


def _rounding_for_tick(tick_size: Decimal) -> tuple[int, int, int]:
    norm = tick_size.normalize()
    for k, cfg in _ROUNDING_CONFIG.items():
        if k.normalize() == norm:
            return cfg
    return (3, 2, 5)


def _compute_order_base_amounts(intent: OrderIntent) -> tuple[int, int, int]:
    """Compute CLOB V2 compliant (side_int, maker_amount, taker_amount) in 6-decimal base units."""
    tick = intent.tick_size if intent.tick_size > Decimal("0") else Decimal("0.01")
    _price_dec, size_dec, amt_dec = _rounding_for_tick(tick)
    is_market = intent.order_kind in ("MARKET_IOC", "MARKET_FOK")

    min_p = tick
    max_p = Decimal("1") - tick
    rounding_mode = ROUND_DOWN if is_market else ROUND_HALF_UP
    steps = (intent.limit_price / tick).to_integral_value(rounding=rounding_mode)
    raw_price = steps * tick
    if raw_price < min_p:
        raw_price = min_p
    elif raw_price > max_p:
        raw_price = max_p

    if is_market:
        if intent.side == "BUY":
            raw_maker = _quant_down(intent.amount_usdc, size_dec)
            raw_taker = _quant_down(raw_maker / raw_price, amt_dec)
            side_int, maker_amt, taker_amt = 0, _to_base_units(raw_maker), _to_base_units(raw_taker)
        else:
            raw_maker = _quant_down(intent.shares, size_dec)
            raw_taker = _quant_down(raw_maker * raw_price, amt_dec)
            side_int, maker_amt, taker_amt = 1, _to_base_units(raw_maker), _to_base_units(raw_taker)
    else:
        if intent.side == "BUY":
            raw_taker = _quant_down(intent.shares, size_dec)
            raw_maker = _quant_down(raw_taker * raw_price, amt_dec)
            side_int, maker_amt, taker_amt = 0, _to_base_units(raw_maker), _to_base_units(raw_taker)
        else:
            raw_maker = _quant_down(intent.shares, size_dec)
            raw_taker = _quant_down(raw_maker * raw_price, amt_dec)
            side_int, maker_amt, taker_amt = 1, _to_base_units(raw_maker), _to_base_units(raw_taker)

    if maker_amt <= 0 or taker_amt <= 0:
        raise ValueError(
            f"量化后订单金额/份额无效 (side={intent.side}, shares={intent.shares}, "
            f"makerAmount={maker_amt}, takerAmount={taker_amt})"
        )
    return side_int, maker_amt, taker_amt


def _build_l2_hmac_signature(
    secret_b64: str,
    timestamp: str,
    method: str,
    request_path: str,
    body: str = "",
) -> str:
    cleaned = secret_b64.strip()
    padded = cleaned + "=" * (-len(cleaned) % 4)
    decoded_secret = base64.urlsafe_b64decode(padded)
    msg = f"{timestamp}{method.upper()}{request_path}{body}".encode("utf-8")
    digest = hmac.new(decoded_secret, msg, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("utf-8")


class OrderSigner:
    """Isolated EIP-712 signer; business layers never read raw private key strings."""

    _MAX_TOKEN_VERSION_ENTRIES = 5000

    def __init__(self, env: EnvSettings):
        pk = env.polymarket_private_key.get_secret_value().strip()
        self._account = Account.from_key(pk) if pk else None
        raw_funder = env.polymarket_funder_address.strip() or (
            self._account.address if self._account else ""
        )
        if raw_funder and is_hex_address(raw_funder):
            raw_funder = to_checksum_address(raw_funder)
        self._funder = raw_funder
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
        self._token_exchange_version: dict[str, int] = {}

    def register_token_exchange_version(self, token_id: str, exchange_version: int) -> None:
        """Cache signing exchange version (3 for Protocol V2 / positionIds, 2 for legacy V1)."""
        if token_id and exchange_version in (2, 3):
            tok = str(token_id)
            self._token_exchange_version.pop(tok, None)
            self._token_exchange_version[tok] = exchange_version
            while len(self._token_exchange_version) > self._MAX_TOKEN_VERSION_ENTRIES:
                oldest_tok = next(iter(self._token_exchange_version))
                self._token_exchange_version.pop(oldest_tok, None)

    def prune_tokens(self, active_tokens: set[str]) -> int:
        """Drop cached exchange-version entries for tokens no longer in active_tokens."""
        stale = [tok for tok in self._token_exchange_version if tok not in active_tokens]
        for tok in stale:
            self._token_exchange_version.pop(tok, None)
        return len(stale)

    def _resolve_exchange_version(self, intent: OrderIntent) -> int:
        cached = self._token_exchange_version.get(str(intent.token_id))
        if cached in (2, 3):
            return cached
        meta_ver = str((intent.metadata or {}).get("exchange_version") or "").strip()
        if meta_ver in ("2", "3"):
            return int(meta_ver)
        # Protocol V2 markets allocate sequential YES/NO positionIds (diff == 1) and trade on Exchange V3
        tok = str(intent.token_id).strip()
        ctok = str(intent.counter_token_id).strip()
        if tok.isdigit() and ctok.isdigit() and abs(int(tok) - int(ctok)) == 1:
            return 3
        return 2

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

    def _sign_poly_1271_v2(
        self,
        order_msg: dict[str, Any],
        verifying_contract: str,
        *,
        domain_version: str = _CTF_V2_DOMAIN_VERSION,
    ) -> str:
        """Solady ERC-7739 nested EIP-712 signature for signatureType=3 (POLY_1271)."""
        assert self._account is not None
        app_domain_sep = eth_keccak(
            abi_encode(
                ["bytes32", "bytes32", "bytes32", "uint256", "address"],
                [
                    eth_keccak(text=_EIP712_DOMAIN_TYPE_STRING),
                    eth_keccak(text=_CTF_V2_DOMAIN_NAME),
                    eth_keccak(text=domain_version),
                    CHAIN_ID,
                    verifying_contract,
                ],
            )
        )
        contents_hash = eth_keccak(
            abi_encode(
                [
                    "bytes32",
                    "uint256",
                    "address",
                    "address",
                    "uint256",
                    "uint256",
                    "uint256",
                    "uint8",
                    "uint8",
                    "uint256",
                    "bytes32",
                    "bytes32",
                ],
                [
                    eth_keccak(text=_ORDER_V2_TYPE_STRING),
                    int(order_msg["salt"]),
                    order_msg["maker"],
                    order_msg["signer"],
                    int(order_msg["tokenId"]),
                    int(order_msg["makerAmount"]),
                    int(order_msg["takerAmount"]),
                    int(order_msg["side"]),
                    int(order_msg["signatureType"]),
                    int(order_msg["timestamp"]),
                    order_msg["metadata"],
                    order_msg["builder"],
                ],
            )
        )
        typed_data_sign_hash = eth_keccak(
            abi_encode(
                [
                    "bytes32",
                    "bytes32",
                    "bytes32",
                    "bytes32",
                    "uint256",
                    "address",
                    "bytes32",
                ],
                [
                    eth_keccak(text=_SOLADY_V2_TYPE_STRING),
                    contents_hash,
                    eth_keccak(text="DepositWallet"),
                    eth_keccak(text="1"),
                    CHAIN_ID,
                    order_msg["signer"],
                    b"\x00" * 32,
                ],
            )
        )
        digest = eth_keccak(b"\x19\x01" + app_domain_sep + typed_data_sign_hash)
        signed = self._account.unsafe_sign_hash(digest)
        inner_sig = signed.signature.hex()
        if inner_sig.startswith("0x"):
            inner_sig = inner_sig[2:]
        contents_type = _ORDER_V2_TYPE_STRING.encode("utf-8").hex()
        contents_type_len = len(_ORDER_V2_TYPE_STRING).to_bytes(2, "big").hex()
        return (
            "0x"
            + inner_sig
            + app_domain_sep.hex()
            + contents_hash.hex()
            + contents_type
            + contents_type_len
        )

    def build_and_sign_order(
        self,
        intent: OrderIntent,
        *,
        chain_expiration_ts: int,
        fee_rate_bps: int = 0,  # noqa: ARG002  (removed from CLOB V2 signed Order struct)
        nonce: int = 0,  # noqa: ARG002  (removed from CLOB V2 signed Order struct)
        salt: int | None = None,
        timestamp_ms: int | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Build deterministic CLOB V2 EIP-712 order payload and return (signed_payload, order_hash)."""
        if self._account is None:
            raise RuntimeError("Signer private key not configured")

        eff_salt = salt if salt is not None else (secrets.randbits(40) or 1)
        ts_ms = timestamp_ms if timestamp_ms is not None else (time.time_ns() // 1_000_000)
        side_int, maker_amount, taker_amount = _compute_order_base_amounts(intent)

        exchange_version = self._resolve_exchange_version(intent)
        domain_version = str(exchange_version)
        verifying_contract = (
            EXCHANGE_V3_ADDR
            if exchange_version == 3
            else (NEGRISK_CTF_EXCHANGE_ADDR if intent.neg_risk else CTF_EXCHANGE_ADDR)
        )
        order_signer = self.maker_address if self._sig_type == 3 else self._account.address
        zero_bytes32 = b"\x00" * 32
        order_msg = {
            "salt": eff_salt,
            "maker": self.maker_address,
            "signer": order_signer,
            "tokenId": int(intent.token_id),
            "makerAmount": maker_amount,
            "takerAmount": taker_amount,
            "side": side_int,
            "signatureType": self._sig_type,
            "timestamp": ts_ms,
            "metadata": zero_bytes32,
            "builder": zero_bytes32,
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
                "name": _CTF_V2_DOMAIN_NAME,
                "version": domain_version,
                "chainId": CHAIN_ID,
                "verifyingContract": verifying_contract,
            },
            "message": order_msg,
        }
        signable = encode_typed_data(full_message=typed)
        order_hash = "0x" + eth_keccak(
            b"\x19" + signable.version + signable.header + signable.body
        ).hex()

        if self._sig_type == 3:
            signature_hex = self._sign_poly_1271_v2(
                order_msg, verifying_contract, domain_version=domain_version
            )
        else:
            signed = self._account.sign_message(signable)
            signature_hex = signed.signature.to_0x_hex()

        order_type = {
            "MARKET_IOC": "FAK",
            "MARKET_FOK": "FOK",
            "LIMIT_GTC": "GTC",
            "LIMIT_GTD": "GTD",
        }[intent.order_kind]
        is_market = order_type in ("FAK", "FOK")

        payload = {
            "order": {
                "salt": eff_salt,
                "maker": order_msg["maker"],
                "signer": order_msg["signer"],
                "tokenId": str(intent.token_id),
                "makerAmount": str(maker_amount),
                "takerAmount": str(taker_amount),
                "side": intent.side,
                "expiration": str(int(chain_expiration_ts)),
                "signatureType": self._sig_type,
                "timestamp": str(ts_ms),
                "metadata": BYTES32_ZERO,
                "builder": BYTES32_ZERO,
                "signature": signature_hex,
            },
            "owner": self._creds.api_key if self._creds else "",
            "orderType": order_type,
            "deferExec": False,
            "postOnly": False if is_market else bool(intent.post_only),
        }
        return payload, order_hash


class PolymarketClobAdapter:
    """Async Polymarket CLOB REST & Polygon RPC adapter."""

    def __init__(self, http_factory: HttpClientFactory, env: EnvSettings, signer: OrderSigner):
        self._http = http_factory
        self._env = env
        self._signer = signer
        self._creds_lock = asyncio.Lock()
        self._book_tick_sizes: dict[str, Decimal] = {}
        self._book_meta: dict[str, dict[str, Any]] = {}

    def get_book_tick_size(self, token_id: str) -> Decimal | None:
        return self._book_tick_sizes.get(token_id)

    def get_book_meta(self, token_id: str) -> dict[str, Any] | None:
        meta = self._book_meta.get(token_id)
        return dict(meta) if meta is not None else None

    def prune_tokens(self, active_tokens: set[str]) -> None:
        for tok in [t for t in self._book_tick_sizes if t not in active_tokens]:
            self._book_tick_sizes.pop(tok, None)
        for tok in [t for t in self._book_meta if t not in active_tokens]:
            self._book_meta.pop(tok, None)

    async def ensure_api_creds(self) -> ClobApiCreds:
        if self._signer.creds is not None:
            return self._signer.creds
        async with self._creds_lock:
            if self._signer.creds is not None:
                return self._signer.creds
            client = self._http.get("polymarket")
            headers = self._signer.sign_l1_auth_headers()
            resp = await client.get(f"{CLOB_BASE_URL}/auth/derive-api-key", headers=headers, timeout=10.0)
            if resp.status_code in (400, 404):
                resp = await client.post(f"{CLOB_BASE_URL}/auth/api-key", headers=headers, timeout=10.0)
            if resp.status_code != 200:
                raise RuntimeError(f"CLOB API key derivation failed: HTTP {resp.status_code}")
            data = resp.json()
            creds = ClobApiCreds(
                api_key=str(data["apiKey"]),
                api_secret=str(data["secret"]),
                api_passphrase=str(data["passphrase"]),
            )
            from ..logging_utils import register_redact_secrets

            register_redact_secrets(creds.api_secret, creds.api_passphrase)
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
            raw_tick = data.get("tick_size") or data.get("minimum_tick_size")
            if raw_tick is not None:
                try:
                    tick_val = Decimal(str(raw_tick))
                    if tick_val > Decimal("0"):
                        self._book_tick_sizes[token_id] = tick_val
                except Exception:
                    pass
            raw_epoch = data.get("epoch")
            epoch_val = str(raw_epoch).strip() if raw_epoch is not None and str(raw_epoch).strip() else None
            raw_seq = data.get("seq")
            seq_val: int | None = None
            if raw_seq is not None and not isinstance(raw_seq, bool):
                try:
                    parsed_seq = int(raw_seq)
                    if parsed_seq >= 0:
                        seq_val = parsed_seq
                except (TypeError, ValueError):
                    pass
            raw_ts = data.get("timestamp")
            ts_ms: int | None = None
            if raw_ts is not None and not isinstance(raw_ts, bool):
                try:
                    parsed_ts = int(str(raw_ts).strip())
                    if parsed_ts > 0:
                        ts_ms = parsed_ts
                except (TypeError, ValueError):
                    pass
            self._book_meta[token_id] = {
                "epoch": epoch_val,
                "seq": seq_val,
                "server_ts_ms": ts_ms,
            }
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
        try:
            await self.ensure_api_creds()
            send_payload = dict(payload)
            send_payload["owner"] = self._signer.creds.api_key  # type: ignore[union-attr]
            body = json.dumps(send_payload, separators=(",", ":"))
            headers = self._signer.sign_l2_headers("POST", "/order", body)
            headers["Content-Type"] = "application/json"
            client = self._http.get("polymarket")
        except Exception as exc:
            return ClobSubmitResult(
                mapped_state="FAILED_FINAL",
                clob_order_id=None,
                order_hash=order_hash,
                filled_shares=Decimal("0"),
                avg_fill_price=Decimal("0"),
                error_msg=f"Pre-POST auth/signing error: {exc}",
                raw_status="pre_post_error",
            )
        try:
            resp = await client.post(
                f"{CLOB_BASE_URL}/order",
                content=body,
                headers=headers,
                timeout=12.0,
            )
            if resp.status_code == 408 or resp.status_code >= 500:
                return ClobSubmitResult(
                    mapped_state="RECONCILING",
                    clob_order_id=None,
                    order_hash=order_hash,
                    filled_shares=Decimal("0"),
                    avg_fill_price=Decimal("0"),
                    error_msg=f"HTTP {resp.status_code}",
                    raw_status="timeout" if resp.status_code == 408 else "server_error",
                )
            try:
                data = resp.json()
            except Exception:
                data = {"error": (resp.text or f"HTTP {resp.status_code}")[:240]}
            if not isinstance(data, dict):
                data = {"error": str(data)[:240]}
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
            avg_p = Decimal("0")
            filled_sh = Decimal("0")
            try:
                taking = Decimal(str(data.get("takingAmount") or "0"))
                making = Decimal(str(data.get("makingAmount") or "0"))
                if (
                    mapped in ("FILLED", "LIVE_OPEN", "PARTIALLY_FILLED")
                    and taking > 0
                    and making > 0
                ):
                    side = send_payload["order"]["side"]
                    if side == "BUY":
                        filled_sh = taking
                        avg_p = making / taking
                    else:
                        filled_sh = making
                        avg_p = taking / making
            except Exception as parse_err:
                logger.warning(
                    f"[CLOB] Failed parsing fill amounts for order {clob_id or order_hash}: {parse_err}"
                )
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

    async def lookup_order(
        self, order_id_or_hash: str
    ) -> tuple[Literal["FOUND", "NOT_FOUND", "ERROR"], dict[str, Any] | None]:
        """Distinguish definitive CLOB 404/null (NOT_FOUND) from transient HTTP/network failures (ERROR)."""
        if not order_id_or_hash:
            return "ERROR", None
        try:
            await self.ensure_api_creds()
            path = f"/data/order/{order_id_or_hash}"
            headers = self._signer.sign_l2_headers("GET", path, "")
            client = self._http.get("polymarket")
            resp = await client.get(f"{CLOB_BASE_URL}{path}", headers=headers, timeout=8.0)
            if resp.status_code == 404:
                return "NOT_FOUND", None
            if resp.status_code == 200:
                data = resp.json()
                if data is None:
                    return "NOT_FOUND", None
                if isinstance(data, dict) and (data.get("id") or data.get("orderID") or data.get("status")):
                    return "FOUND", data
                if isinstance(data, dict) and not data:
                    return "NOT_FOUND", None
                return "ERROR", None
            return "ERROR", None
        except Exception as e:
            logger.debug(f"[CLOB] lookup_order({order_id_or_hash}) error: {e}")
            return "ERROR", None

    async def get_order(self, clob_order_id: str) -> dict[str, Any] | None:
        status, data = await self.lookup_order(clob_order_id)
        return data if status == "FOUND" else None

    async def get_trades(self) -> list[dict[str, Any]] | None:
        """Query authenticated user trades (/data/trades) to verify instant-filled orphan orders."""
        try:
            await self.ensure_api_creds()
            path = "/data/trades"
            headers = self._signer.sign_l2_headers("GET", path, "")
            client = self._http.get("polymarket")
            resp = await client.get(f"{CLOB_BASE_URL}{path}", headers=headers, timeout=10.0)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, list):
                    return [x for x in data if isinstance(x, dict)]
                if isinstance(data, dict) and isinstance(data.get("data"), list):
                    return [x for x in data["data"] if isinstance(x, dict)]
                return []
        except Exception as e:
            logger.debug(f"[CLOB] get_trades() error: {e}")
        return None

    async def get_open_orders(self) -> list[dict[str, Any]] | None:
        """Query authenticated live open orders from CLOB to recover orphaned RECONCILING orders."""
        try:
            await self.ensure_api_creds()
            path = "/data/orders"
            headers = self._signer.sign_l2_headers("GET", path, "")
            client = self._http.get("polymarket")
            resp = await client.get(f"{CLOB_BASE_URL}{path}", headers=headers, timeout=10.0)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, list):
                    return [x for x in data if isinstance(x, dict)]
                if isinstance(data, dict) and isinstance(data.get("data"), list):
                    return [x for x in data["data"] if isinstance(x, dict)]
                return []
        except Exception as e:
            logger.debug(f"[CLOB] get_open_orders() error: {e}")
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
            resp = await client.request(
                "DELETE", f"{CLOB_BASE_URL}/orders", content=body, headers=headers, timeout=10.0
            )
            if resp.status_code != 200:
                return False
            try:
                data = resp.json()
            except Exception:
                return True
            if isinstance(data, dict):
                not_canceled = data.get("not_canceled")
                req_ids = {str(cid).lower() for cid in clob_order_ids if cid}
                failed_ids: list[str] = []
                if isinstance(not_canceled, dict) and not_canceled:
                    failed_ids = [str(k) for k in not_canceled.keys() if str(k).lower() in req_ids]
                elif isinstance(not_canceled, list) and not_canceled:
                    for item in not_canceled:
                        if isinstance(item, dict):
                            item_id = str(
                                item.get("id") or item.get("orderID") or item.get("order_id") or ""
                            )
                        else:
                            item_id = str(item)
                        if item_id and item_id.lower() in req_ids:
                            failed_ids.append(item_id)
                if failed_ids:
                    logger.warning(
                        f"[CLOB] cancel_orders not_canceled={not_canceled} for requested={clob_order_ids}"
                    )
                    return False
            return True
        except Exception as e:
            logger.warning(f"[CLOB] cancel_orders error: {e}")
            return False

    async def cancel_all(self) -> bool:
        try:
            await self.ensure_api_creds()
            headers = self._signer.sign_l2_headers("DELETE", "/cancel-all", "")
            client = self._http.get("polymarket")
            resp = await client.request("DELETE", f"{CLOB_BASE_URL}/cancel-all", headers=headers, timeout=10.0)
            if resp.status_code != 200:
                return False
            if not resp.content or not resp.text.strip():
                return True
            try:
                data = resp.json()
            except Exception as parse_err:
                logger.warning(f"[CLOB] cancel_all invalid JSON response: {parse_err}")
                return False
            if isinstance(data, dict):
                not_canceled = data.get("not_canceled")
                has_not_canceled = (
                    (isinstance(not_canceled, dict) and len(not_canceled) > 0)
                    or (isinstance(not_canceled, list) and len(not_canceled) > 0)
                    or (
                        not_canceled is not None
                        and not isinstance(not_canceled, (dict, list))
                        and bool(not_canceled)
                    )
                )
                if has_not_canceled:
                    logger.warning(f"[CLOB] cancel_all not_canceled={not_canceled}")
                    return False
            return True
        except Exception as e:
            logger.warning(f"[CLOB] cancel_all error: {e}")
            return False

    async def get_onchain_balances(self, wallet_address: str | None = None) -> dict[str, Any]:
        """Fail-closed Polygon RPC balance check (pUSD + USDC.e + USDC + POL).

        Returns query_success=False if all RPC endpoints fail or return malformed/error payloads.
        """
        addr = (wallet_address or self._signer.maker_address or "").strip()
        if not is_hex_address(addr):
            return {
                "query_success": False,
                "usdc_collateral": Decimal("0"),
                "usdc_total": Decimal("0"),
                "pol": Decimal("0"),
            }

        padded = addr[2:].lower().rjust(64, "0")
        erc20_data = "0x70a08231" + padded
        client = self._http.get("polymarket")

        for rpc in self._env.rpc_urls:
            try:
                batch = [
                    {"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": PUSD_ADDRESS, "data": erc20_data}, "latest"]},
                    {"jsonrpc": "2.0", "id": 2, "method": "eth_call", "params": [{"to": USDC_E_ADDRESS, "data": erc20_data}, "latest"]},
                    {"jsonrpc": "2.0", "id": 3, "method": "eth_call", "params": [{"to": USDC_NATIVE_ADDRESS, "data": erc20_data}, "latest"]},
                    {"jsonrpc": "2.0", "id": 4, "method": "eth_getBalance", "params": [addr, "latest"]},
                ]
                resp = await client.post(rpc, json=batch, timeout=6.0)
                if resp.status_code != 200:
                    continue
                payload = resp.json()
                if not isinstance(payload, list):
                    logger.debug(f"[PolygonRPC] Non-batch response from {rpc}: {str(payload)[:160]}")
                    continue
                res: dict[int, str] = {}
                has_error = False
                for item in payload:
                    if not isinstance(item, dict) or "error" in item:
                        has_error = True
                        break
                    item_id = item.get("id")
                    result_val = item.get("result")
                    if isinstance(item_id, int) and isinstance(result_val, str) and result_val.startswith("0x"):
                        res[item_id] = result_val
                if has_error or not all(k in res for k in (1, 2, 3, 4)):
                    logger.debug(f"[PolygonRPC] Incomplete/error batch from {rpc}: keys={list(res.keys())}")
                    continue

                pusd = Decimal(int(res[1], 16)) / _USDC_DECIMALS
                usdc_e = Decimal(int(res[2], 16)) / _USDC_DECIMALS
                usdc_n = Decimal(int(res[3], 16)) / _USDC_DECIMALS
                pol = Decimal(int(res[4], 16)) / Decimal("1000000000000000000")
                return {
                    "query_success": True,
                    "pusd": pusd,
                    "usdc_e": usdc_e,
                    "usdc_native": usdc_n,
                    "usdc_collateral": pusd + usdc_e,
                    "usdc_total": pusd + usdc_e + usdc_n,
                    "pol": pol,
                }
            except Exception as e:
                logger.debug(f"[PolygonRPC] Balance query failed on {rpc}: {e}")
                continue
        return {
            "query_success": False,
            "usdc_collateral": Decimal("0"),
            "usdc_total": Decimal("0"),
            "pol": Decimal("0"),
        }

    async def get_v2_allowance_health(self, wallet_address: str | None = None) -> dict[str, Any]:
        """Read-only Polygon RPC check for Protocol V2 / ExchangeV3 & max pUSD allowances."""
        addr = (wallet_address or self._signer.maker_address or "").strip()
        if not is_hex_address(addr):
            return {
                "query_success": False,
                "healthy": False,
                "wallet_address": addr,
                "exchange_v3": EXCHANGE_V3_ADDR,
                "position_manager_v2": POSITION_MANAGER_V2_ADDR,
                "pusd_allowance_v3_is_max": False,
                "pusd_allowance_v3_display": "UNKNOWN",
                "v2_position_approved_v3": False,
                "pusd_allowance_ctf_is_max": False,
                "pusd_allowance_negrisk_is_max": False,
                "issues": ["钱包地址无效，无法检查链上授权状态"],
            }

        def _pad(a: str) -> str:
            return a[2:].lower().rjust(64, "0")

        owner_pad = _pad(addr)
        v3_pad = _pad(EXCHANGE_V3_ADDR)
        ctf2_pad = _pad(CTF_EXCHANGE_ADDR)
        nr2_pad = _pad(NEGRISK_CTF_EXCHANGE_ADDR)
        client = self._http.get("polymarket")

        batch = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_call",
                "params": [{"to": PUSD_ADDRESS, "data": _ERC20_ALLOWANCE_SELECTOR + owner_pad + v3_pad}, "latest"],
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "eth_call",
                "params": [
                    {
                        "to": POSITION_MANAGER_V2_ADDR,
                        "data": _ERC1155_IS_APPROVED_FOR_ALL_SELECTOR + owner_pad + v3_pad,
                    },
                    "latest",
                ],
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "eth_call",
                "params": [{"to": PUSD_ADDRESS, "data": _ERC20_ALLOWANCE_SELECTOR + owner_pad + ctf2_pad}, "latest"],
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "eth_call",
                "params": [{"to": PUSD_ADDRESS, "data": _ERC20_ALLOWANCE_SELECTOR + owner_pad + nr2_pad}, "latest"],
            },
        ]

        for rpc in self._env.rpc_urls:
            try:
                resp = await client.post(rpc, json=batch, timeout=6.0)
                if resp.status_code != 200:
                    continue
                payload = resp.json()
                if not isinstance(payload, list):
                    logger.debug(f"[PolygonRPC] Non-batch allowance response from {rpc}: {str(payload)[:160]}")
                    continue
                res: dict[int, str] = {}
                err_ids: set[int] = set()
                for item in payload:
                    if not isinstance(item, dict):
                        continue
                    item_id = item.get("id")
                    if "error" in item:
                        if isinstance(item_id, int):
                            err_ids.add(item_id)
                        continue
                    result_val = item.get("result")
                    if (
                        isinstance(item_id, int)
                        and isinstance(result_val, str)
                        and result_val.startswith("0x")
                        and len(result_val) > 2
                    ):
                        res[item_id] = result_val
                if 1 in err_ids or 2 in err_ids or 1 not in res or 2 not in res:
                    logger.debug(
                        f"[PolygonRPC] Incomplete/error essential allowance batch from {rpc}: "
                        f"keys={list(res.keys())} err_ids={sorted(err_ids)}"
                    )
                    continue

                allow_v3_raw = int(res[1], 16)
                pusd_v3_is_max = allow_v3_raw == MAX_UINT256
                pusd_v3_display = (
                    "MAX"
                    if pusd_v3_is_max
                    else str((Decimal(allow_v3_raw) / _USDC_DECIMALS).quantize(Decimal("0.01")))
                )
                pos_v3_approved = bool(int(res[2], 16))
                pusd_ctf_is_max = (int(res[3], 16) == MAX_UINT256) if 3 in res else False
                pusd_nr_is_max = (int(res[4], 16) == MAX_UINT256) if 4 in res else False

                issues: list[str] = []
                if not pusd_v3_is_max:
                    issues.append(
                        f"pUSD 对 ExchangeV3 当前授权额度为 {pusd_v3_display}（非最大额度 uint256.max），12/29 后买单将被拒单"
                    )
                if not pos_v3_approved:
                    issues.append(
                        "Protocol V2 仓位合约 (PositionManager) 未对 ExchangeV3 开启 setApprovalForAll，卖出/止损/资金回流将被拒单"
                    )
                healthy = pusd_v3_is_max and pos_v3_approved
                return {
                    "query_success": True,
                    "healthy": healthy,
                    "wallet_address": addr,
                    "exchange_v3": EXCHANGE_V3_ADDR,
                    "position_manager_v2": POSITION_MANAGER_V2_ADDR,
                    "pusd_allowance_v3_is_max": pusd_v3_is_max,
                    "pusd_allowance_v3_display": pusd_v3_display,
                    "v2_position_approved_v3": pos_v3_approved,
                    "pusd_allowance_ctf_is_max": pusd_ctf_is_max,
                    "pusd_allowance_negrisk_is_max": pusd_nr_is_max,
                    "issues": issues,
                }
            except Exception as e:
                logger.debug(f"[PolygonRPC] Allowance check failed on {rpc}: {e}")
                continue

        return {
            "query_success": False,
            "healthy": False,
            "wallet_address": addr,
            "exchange_v3": EXCHANGE_V3_ADDR,
            "position_manager_v2": POSITION_MANAGER_V2_ADDR,
            "pusd_allowance_v3_is_max": False,
            "pusd_allowance_v3_display": "UNKNOWN",
            "v2_position_approved_v3": False,
            "pusd_allowance_ctf_is_max": False,
            "pusd_allowance_negrisk_is_max": False,
            "issues": ["链上授权状态查询失败 (Polygon RPC 不可用)"],
        }

    async def get_remote_position_value(self, wallet_address: str | None = None) -> dict[str, Any]:
        """Fetch live Polymarket account position value via Data API v2."""
        addr = (wallet_address or self._signer.maker_address or "").strip()
        if not addr.startswith("0x") or len(addr) != 42:
            return {"query_success": False, "position_value_usdc": Decimal("0")}

        client = self._http.get("polymarket")
        try:
            resp = await client.get(
                f"{DATA_API_V2_URL}/value",
                params={"user": addr},
                timeout=6.0,
            )
            if resp.status_code != 200:
                logger.debug(f"[DataAPI] /v2/value HTTP {resp.status_code} for {addr[:10]}...")
                return {"query_success": False, "position_value_usdc": Decimal("0")}
            payload = resp.json()
            raw_val: Any = None
            if isinstance(payload, dict):
                inner = payload.get("data")
                if isinstance(inner, dict) and "value" in inner:
                    raw_val = inner["value"]
                elif "value" in payload:
                    raw_val = payload["value"]
            elif isinstance(payload, list) and payload and isinstance(payload[0], dict):
                raw_val = payload[0].get("value")
            if raw_val is None:
                return {"query_success": False, "position_value_usdc": Decimal("0")}
            val = Decimal(str(raw_val))
            if val < Decimal("0"):
                val = Decimal("0")
            return {"query_success": True, "position_value_usdc": val}
        except Exception as e:
            logger.debug(f"[DataAPI] /v2/value query failed: {e}")
            return {"query_success": False, "position_value_usdc": Decimal("0")}
