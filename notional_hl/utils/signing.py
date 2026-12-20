"""Signing for Notional orders, cancels and live reads. No venue signing."""

from typing import Any, Literal, Optional, TypedDict, Union

import base64
import json
import math
import time
from decimal import Decimal

import msgpack
from eth_account.messages import encode_typed_data
from eth_account.signers.local import LocalAccount
from eth_utils import keccak

from notional_hl.utils.types import Cloid, NotRequired

Tif = Literal["Alo", "Ioc", "Gtc", "FrontendMarket"]
Tpsl = Literal["tp", "sl"]


class LimitOrderType(TypedDict):
    tif: Tif


class TriggerOrderType(TypedDict):
    triggerPx: float
    isMarket: bool
    tpsl: Tpsl


class TriggerOrderTypeWire(TypedDict):
    triggerPx: str
    isMarket: bool
    tpsl: Tpsl


class OrderType(TypedDict, total=False):
    """Specify exactly one of limit or trigger. For supported stop limits, use trigger with isMarket=False."""

    limit: LimitOrderType
    trigger: TriggerOrderType


class OrderTypeWire(TypedDict, total=False):
    limit: LimitOrderType
    trigger: TriggerOrderTypeWire


class OrderRequest(TypedDict, total=False):
    coin: str
    is_buy: bool
    sz: Union[float, Decimal]
    limit_px: Union[float, Decimal]
    order_type: OrderType
    reduce_only: bool
    cloid: NotRequired[Optional[Cloid]]


OidOrCloid = Union[int, Cloid]


class ModifyRequest(TypedDict, total=False):
    oid: OidOrCloid
    order: OrderRequest


class CancelRequest(TypedDict):
    coin: str
    oid: int


class CancelByCloidRequest(TypedDict):
    coin: str
    cloid: Cloid


class PriorityGrouping(TypedDict):
    p: int


Grouping = Union[Literal["na", "normalTpsl", "positionTpsl"], PriorityGrouping]


class Order(TypedDict):
    asset: int
    isBuy: bool
    limitPx: float
    sz: float
    reduceOnly: bool
    cloid: Optional[Cloid]


class OrderWire(TypedDict):
    a: int
    b: bool
    p: str
    s: str
    r: bool
    t: OrderTypeWire
    c: NotRequired[Optional[str]]


class ModifyWire(TypedDict):
    oid: int
    order: OrderWire


Action = dict[str, Any]


class Signature(TypedDict):
    r: str
    s: str
    v: int


_AGENT = [{"name": "source", "type": "string"}, {"name": "connectionId", "type": "bytes32"}]
_READ = [
    {"name": "credentialVersion", "type": "uint32"},
    {"name": "notionalChain", "type": "string"},
    {"name": "user", "type": "address"},
    {"name": "issuedAt", "type": "uint64"},
    {"name": "expiresAt", "type": "uint64"},
]


def get_timestamp_ms() -> int:
    return int(time.time() * 1000)


def _domain(name: str, chain_id: int = 1337) -> dict[str, Any]:
    return {"name": name, "version": "1", "chainId": chain_id, "verifyingContract": "0x" + "00" * 20}


def action_hash(action: Action, nonce: int, expires_after: Optional[int]) -> bytes:
    """Upstream action hash for already-canonical wire fields, with no vault."""
    data = msgpack.packb(action, use_bin_type=True)
    data += nonce.to_bytes(8, "big") + b"\x00"
    if expires_after is not None:
        data += b"\x00" + expires_after.to_bytes(8, "big")
    return keccak(data)


def sign_action(
    wallet: LocalAccount, action: Action, nonce: int, expires_after: Optional[int], is_mainnet: bool
) -> Signature:
    message = {"source": "a" if is_mainnet else "b", "connectionId": action_hash(action, nonce, expires_after)}
    typed = encode_typed_data(_domain("NotionalExchange"), {"Agent": _AGENT}, message)
    return _sign(wallet, typed)


def _sign(wallet: LocalAccount, typed: Any) -> Signature:
    signed = wallet.sign_message(typed)
    return {"r": f"0x{signed.r:064x}", "s": f"0x{signed.s:064x}", "v": signed.v}


def read_authorization(wallet: LocalAccount, owner: str, is_mainnet: bool, now: int) -> str:
    message = {
        "credentialVersion": 1,
        "notionalChain": "Mainnet" if is_mainnet else "Testnet",
        "user": owner.lower(),
        "issuedAt": now,
        "expiresAt": now + 900,
    }
    typed = encode_typed_data(_domain("NotionalRead"), {"NotionalReadSession": _READ}, message)
    signature = "0x" + bytes(wallet.sign_message(typed).signature).hex()
    token = json.dumps({"message": message, "signature": signature}, separators=(",", ":")).encode()
    return "NotionalRead " + base64.urlsafe_b64encode(token).decode().rstrip("=")


def sign_agent(wallet: LocalAccount, action: Action, is_mainnet: bool) -> Signature:
    fields = [
        {"name": "notionalChain", "type": "string"},
        {"name": "agentAddress", "type": "address"},
        {"name": "agentName", "type": "string"},
        {"name": "nonce", "type": "uint64"},
    ]
    message = {
        "notionalChain": "Mainnet" if is_mainnet else "Testnet",
        "agentAddress": action["agentAddress"],
        "agentName": action.get("agentName", ""),
        "nonce": action["nonce"],
    }
    domain = _domain("NotionalSignTransaction", int(action["signatureChainId"], 16))
    return _sign(wallet, encode_typed_data(domain, {"NotionalTransaction:ApproveAgent": fields}, message))


def float_to_wire(x: Union[float, Decimal]) -> str:
    if isinstance(x, bool):
        raise ValueError("Boolean values are not valid amounts")
    # Preserve exact decimal input, including the node's remaining-size precondition.
    if isinstance(x, Decimal):
        if not x.is_finite() or abs(x.adjusted()) > 308:
            raise ValueError("Expected a finite decimal amount")
        text = format(x, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    if not math.isfinite(x):
        raise ValueError("Expected a finite amount")
    rounded = f"{x:.8f}"
    if abs(float(rounded) - x) >= 1e-12:
        raise ValueError("float_to_wire causes rounding", x)
    # Decimal.normalize() would round the validated value to the caller's precision.
    return rounded.rstrip("0").rstrip(".")


def float_to_int_for_hashing(x: float) -> int:
    return float_to_int(x, 8)


def float_to_usd_int(x: float) -> int:
    return float_to_int(x, 6)


def float_to_int(x: float, power: int) -> int:
    if isinstance(x, bool):
        raise ValueError("Boolean values are not valid amounts")
    with_decimals = x * 10**power
    if abs(round(with_decimals) - with_decimals) >= 1e-3:
        raise ValueError("float_to_int causes rounding", x)
    res: int = round(with_decimals)
    return res


def order_type_to_wire(order_type: OrderType) -> OrderTypeWire:
    if ("limit" in order_type) == ("trigger" in order_type):
        raise ValueError("Expected exactly one of 'limit' or 'trigger'")
    if "limit" in order_type:
        return {"limit": order_type["limit"]}
    trigger = order_type["trigger"]
    return {
        "trigger": {
            "isMarket": trigger["isMarket"],
            "triggerPx": float_to_wire(trigger["triggerPx"]),
            "tpsl": trigger["tpsl"],
        }
    }


def order_request_to_order_wire(order: OrderRequest, asset: int) -> OrderWire:
    order_wire: OrderWire = {
        "a": asset,
        "b": order["is_buy"],
        "p": float_to_wire(order["limit_px"]),
        "s": float_to_wire(order["sz"]),
        "r": order["reduce_only"],
        "t": order_type_to_wire(order["order_type"]),
    }
    if "cloid" in order and order["cloid"] is not None:
        order_wire["c"] = order["cloid"].to_raw()
    return order_wire


def order_wires_to_order_action(order_wires: list[OrderWire], builder: Any = None, grouping: Grouping = "na") -> Any:
    action = {
        "type": "order",
        "orders": order_wires,
        "grouping": grouping,
    }
    if builder:
        action["builder"] = builder
    return action
