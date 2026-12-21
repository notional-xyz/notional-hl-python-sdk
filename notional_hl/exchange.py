from typing import Any, Optional, Union

import math
from decimal import Decimal, InvalidOperation, localcontext

from eth_account import Account
from eth_account.signers.local import LocalAccount

from notional_hl.api import NotionalAPI
from notional_hl.info import Info
from notional_hl.perps import dex_name, wire_cloid, wire_oid
from notional_hl.responses import (
    account_status,
    account_update_response,
    cancel_by_cloid_status,
    cancel_status,
    modify_status,
    order_status,
    result,
    statuses,
)
from notional_hl.utils.signing import (
    CancelByCloidRequest,
    CancelRequest,
    Grouping,
    ModifyRequest,
    OidOrCloid,
    OrderRequest,
    OrderType,
    float_to_usd_int,
    float_to_wire,
)
from notional_hl.utils.types import BuilderInfo, Cloid, Meta, SpotMeta


def _positive_price(value: Union[str, float]) -> Decimal:
    try:
        price = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Expected a positive finite price") from exc
    if not price.is_finite() or price <= 0:
        raise ValueError("Expected a positive finite price")
    return price


# Exchange and Info share private market resolution and cross-DEX order reads.
class Exchange:  # pylint: disable=protected-access
    """Trade supported markets on the owner's Notional account."""

    # Match Hyperliquid's SDK for native cross entries, spot entries and all market closes.
    DEFAULT_SLIPPAGE = 0.05
    # Builder markets and native isolated entries use the tighter frontend defaults.
    BOUNDED_ENTRY_SLIPPAGE = 0.005
    ENTRY_MARK_BOUND = Decimal("0.01")

    def __init__(
        self,
        wallet: LocalAccount,
        base_url: Optional[str] = None,
        meta: Optional[Meta] = None,
        vault_address: Optional[str] = None,
        account_address: Optional[str] = None,
        spot_meta: Optional[SpotMeta] = None,
        perp_dexs: Optional[list[str]] = None,
        timeout: Optional[float] = None,
    ):
        if vault_address is not None:
            raise NotImplementedError("Notional does not support user-specified vaults")
        self._api = NotionalAPI(wallet, base_url, account_address, timeout)
        # Venue metadata passed by an upstream caller cannot identify Notional markets.
        del meta, spot_meta
        self.info = Info._for_account(self._api, perp_dexs)
        self.expires_after: Optional[int] = None

    @property
    def base_url(self) -> str:
        return self._api.base_url

    @property
    def account_address(self) -> str:
        return self._api.owner

    @property
    def wallet(self) -> LocalAccount:
        """The signer is bound to the client's authenticated reads and private socket."""
        return self._api.wallet

    @property
    def vault_address(self) -> None:
        return None

    @property
    def timeout(self) -> Optional[float]:
        return self._api.timeout

    @timeout.setter
    def timeout(self, seconds: Optional[float]) -> None:
        self._api.timeout = seconds

    def set_expires_after(self, expires_after: Optional[int]) -> None:
        if expires_after is not None and (
            not isinstance(expires_after, int) or isinstance(expires_after, bool) or not 0 <= expires_after < 2**53
        ):
            raise ValueError("expires_after must be an integer Unix timestamp in milliseconds")
        self.expires_after = expires_after

    def order(
        self,
        name: str,
        is_buy: bool,
        sz: float,
        limit_px: Union[float, Decimal],
        order_type: OrderType,
        reduce_only: bool = False,
        cloid: Optional[Cloid] = None,
        builder: Optional[BuilderInfo] = None,
    ) -> Any:
        order: OrderRequest = {
            "coin": name,
            "is_buy": is_buy,
            "sz": sz,
            "limit_px": limit_px,
            "order_type": order_type,
            "reduce_only": reduce_only,
            "cloid": cloid,
        }
        return self.bulk_orders([order], builder)

    def bulk_orders(
        self, order_requests: list[OrderRequest], builder: Optional[BuilderInfo] = None, grouping: Grouping = "na"
    ) -> Any:
        if builder is not None or grouping not in ("na", "normalTpsl", "positionTpsl"):
            raise NotImplementedError("Builder fees and priority grouping are unsupported")
        if not 1 <= len(order_requests) <= 20:
            raise ValueError("Expected 1–20 orders")
        wires = []
        for order in order_requests:
            wire = self.info._market(order["coin"]).order_wire(order)
            # Zero is a placement instruction. The node rejects zero-size modifications per item.
            track_position = grouping == "positionTpsl" and "trigger" in wire["t"] and wire["r"] and order["sz"] == 0
            if wire["s"] == "0" and not track_position:
                raise ValueError("Expected positive size or a position-tracking trigger")
            wires.append(wire)
        action = {"type": "order", "orders": wires, "grouping": grouping}
        reply = self._api.submit(action, self.expires_after)
        items = statuses(reply, "order", len(wires))
        return result("order", [order_status(item, in_batch=len(items) > 1) for item in items])

    def _entry_defaults(self, name: str) -> tuple[float, Optional[Decimal]]:
        market = self.info._market(name)
        if market.is_spot:
            return self.DEFAULT_SLIPPAGE, None
        active = self.info._read("activeAssetData", self.account_address, coin=self.info._coin(name))
        if not market.is_builder_perp:
            # Existing leverage can describe a different mode from the selection for new orders.
            mode = active.get("executionMode", {}).get("selected") or active["leverage"]["type"]
            if mode == "cross":
                return self.DEFAULT_SLIPPAGE, None
            if mode != "isolated":
                raise ValueError("Unknown entry margin mode")
        return self.BOUNDED_ENTRY_SLIPPAGE, _positive_price(active.get("markPx"))

    def _slippage_price(
        self, name: str, is_buy: bool, slippage: float, px: Optional[float] = None, mark: Optional[Decimal] = None
    ) -> Decimal:
        market = self.info._market(name)
        if px is None and market.is_builder_perp and mark is not None:
            reference = mark
        elif px is None or (not isinstance(px, bool) and px == 0):
            reference = _positive_price(self.info.all_mids(dex_name(name))[self.info.name_to_coin[name]])
        else:
            reference = _positive_price(px)

        tolerance = Decimal(str(slippage))
        if not tolerance.is_finite() or tolerance < 0:
            raise ValueError("Expected finite non-negative slippage")
        direction = 1 if is_buy else -1
        with localcontext() as context:
            # Keep intermediate calculations independent of the caller's decimal precision.
            context.prec = 50
            limit = reference * (1 + direction * tolerance)
            if mark is not None:
                bound = mark * (1 + direction * self.ENTRY_MARK_BOUND)
                limit = min(limit, bound) if is_buy else max(limit, bound)
            return market.round_limit(limit, is_buy)

    def market_open(
        self,
        name: str,
        is_buy: bool,
        sz: float,
        px: Optional[float] = None,
        slippage: Optional[float] = None,
        cloid: Optional[Cloid] = None,
        builder: Optional[BuilderInfo] = None,
    ) -> Any:
        if builder is not None:
            raise NotImplementedError("Builder fees are unsupported")
        if cloid is not None:
            wire_cloid(cloid)
        mark = None
        if slippage is None:
            slippage, mark = self._entry_defaults(name)
        limit = self._slippage_price(name, is_buy, slippage, px, mark)
        return self.order(name, is_buy, sz, limit, {"limit": {"tif": "FrontendMarket"}}, False, cloid, builder)

    def market_close(
        self,
        coin: str,
        sz: Optional[float] = None,
        px: Optional[float] = None,
        slippage: float = DEFAULT_SLIPPAGE,
        cloid: Optional[Cloid] = None,
        builder: Optional[BuilderInfo] = None,
    ) -> Any:
        """Omit sz, pass None, or pass zero for a full close. Use a positive finite size for a partial close."""
        if builder is not None:
            raise NotImplementedError("Builder fees are unsupported")
        if cloid is not None:
            wire_cloid(cloid)
        if sz is not None and (isinstance(sz, bool) or not math.isfinite(sz) or sz < 0):
            raise ValueError("Expected a non-negative finite close size")
        for entry in self.info.user_state(self.account_address, dex_name(coin))["assetPositions"]:
            position = entry["position"]
            if position["coin"] != coin:
                continue
            signed_size = float(position["szi"])
            if not signed_size:
                return None
            size = abs(signed_size) if sz is None or sz == 0 else sz
            is_buy = signed_size < 0
            limit = self._slippage_price(coin, is_buy, slippage, px)
            return self.order(coin, is_buy, size, limit, {"limit": {"tif": "FrontendMarket"}}, True, cloid, builder)
        return None

    def cancel(self, name: str, oid: int) -> Any:
        return self.bulk_cancel([{"coin": name, "oid": oid}])

    def bulk_cancel(self, cancel_requests: list[CancelRequest]) -> Any:
        # Snapshot caller-owned fields before spot metadata or open orders can block.
        batch = cancel_requests[:257]
        if not 1 <= len(batch) <= 256:
            raise ValueError("Expected 1–256 cancellations")
        selection = [(req["coin"], req["oid"]) for req in batch]
        ids = [wire_oid(oid) for _, oid in selection]
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate cancel order ID")
        assets = [self.info._market(coin).asset for coin, _ in selection]
        # The node selects by owner and ID alone. Verify the market before sending.
        opened = {row["oid"]: row["marketAssetId"] for row in self.info._open_orders(self.account_address)}
        output: list[Any] = [None] * len(ids)
        cancels = []
        indices = []
        for i, asset in enumerate(assets):
            oid = selection[i][1]
            if oid not in opened:
                output[i] = {"error": "Cancel not sent. No matching open order.", "oid": oid}
            elif opened[oid] != asset:
                output[i] = {"error": "Cancel not sent. Market does not match the order."}
            else:
                cancels.append({"a": asset, "o": ids[i]})
                indices.append(i)

        if cancels:
            reply = self._api.submit({"type": "cancel", "cancels": cancels}, self.expires_after)
            for i, item in zip(indices, statuses(reply, "cancel", len(cancels))):
                output[i] = cancel_status(item, selection[i][1])
        return result("cancel", output)

    def cancel_by_cloid(self, name: str, cloid: Cloid) -> Any:
        return self.bulk_cancel_by_cloid([{"coin": name, "cloid": cloid}])

    def bulk_cancel_by_cloid(self, cancel_requests: list[CancelByCloidRequest]) -> Any:
        if not 1 <= len(cancel_requests) <= 256:
            raise ValueError("Expected 1–256 cancellations")
        cloids = [wire_cloid(req["cloid"]) for req in cancel_requests]
        if len({value.lower() for value in cloids}) != len(cloids):
            raise ValueError("Duplicate cancel cloid")
        cancels = [
            {"asset": self.info._market(req["coin"]).asset, "cloid": raw} for req, raw in zip(cancel_requests, cloids)
        ]
        reply = self._api.submit({"type": "cancelByCloid", "cancels": cancels}, self.expires_after)
        items = statuses(reply, "cancel", len(cancels), allow_success=True)
        return result("cancel", [cancel_by_cloid_status(item) for item in items])

    def modify_order(
        self,
        oid: OidOrCloid,
        name: str,
        is_buy: bool,
        sz: float,
        limit_px: float,
        order_type: OrderType,
        reduce_only: bool = False,
        cloid: Optional[Cloid] = None,
    ) -> Any:
        order: OrderRequest = {
            "coin": name,
            "is_buy": is_buy,
            "sz": sz,
            "limit_px": limit_px,
            "order_type": order_type,
            "reduce_only": reduce_only,
            "cloid": cloid,
        }
        return self.bulk_modify_orders_new([{"oid": oid, "order": order}])

    def bulk_modify_orders_new(self, modify_requests: list[ModifyRequest]) -> Any:
        if not 1 <= len(modify_requests) <= 20:
            raise ValueError("Expected 1–20 modifications")
        # Format the whole batch before a stale order can hide an invalid replacement.
        prepared = [self._prepare_modify(req) for req in modify_requests]
        # The node takes side and asset from the existing order. Its signed size
        # precondition prevents a stale replacement after a partial fill.
        opened = {row["oid"]: row for row in self.info._open_orders(self.account_address)}
        output: list[Any] = [None] * len(modify_requests)
        modifies = []
        indices = []
        for i, (oid, raw, wire) in enumerate(prepared):
            current = opened.get(oid)
            if not current or wire["a"] != current["marketAssetId"] or wire["b"] != (current["side"] == "B"):
                output[i] = {"error": "Modify not sent. No open order matching ID, market and side."}
                continue
            del wire["a"], wire["b"]
            if not current.get("isTrigger"):
                remaining = float_to_wire(Decimal(current["sz"]))
                wire["replacement"] = {"version": 1, "expectedRemainingSz": remaining}
            modifies.append({"oid": raw, "order": wire})
            indices.append(i)
        if modifies:
            reply = self._api.submit({"type": "batchModify", "modifies": modifies}, self.expires_after)
            for i, item in zip(indices, statuses(reply, "batchModify", len(modifies))):
                output[i] = modify_status(item)
        return result("order", output)

    def _prepare_modify(self, req: ModifyRequest) -> tuple[int, str, dict[str, Any]]:
        oid, order = req["oid"], req["order"]
        if isinstance(oid, Cloid) or order.get("cloid") is not None:
            raise NotImplementedError("Use the integer Notional order ID")
        return oid, wire_oid(oid), self.info._market(order["coin"]).order_wire(order)

    def _perp_index(self, name: str) -> int:
        market = self.info._market(name)
        if market.is_spot:
            raise ValueError("Margin settings require a perpetual market")
        return market.venue_index

    def update_leverage(self, leverage: int, name: str, is_cross: bool = True) -> Any:
        action = {"type": "updateLeverage", "asset": self._perp_index(name), "isCross": is_cross, "leverage": leverage}
        return account_update_response(self._api.submit(action, self.expires_after))

    def update_isolated_margin(self, amount: float, name: str) -> Any:
        action = {
            "type": "updateIsolatedMargin",
            "asset": self._perp_index(name),
            "isBuy": True,
            "ntli": float_to_usd_int(amount),
        }
        return account_update_response(self._api.submit(action, self.expires_after))

    def set_referrer(self, code: str) -> Any:
        return account_status(self._api.submit({"type": "setReferrer", "code": code}, self.expires_after))

    def approve_agent(self, name: Optional[str] = None) -> tuple[Any, str]:
        agent = Account().create()
        return self.approve_agent_address(agent.address, name), "0x" + bytes(agent.key).hex()

    def approve_agent_address(self, address: str, name: Optional[str] = None) -> dict[str, Any]:
        """Approve a public address after storing its private key securely."""
        return account_status(self._api.approve_agent(address, name))
