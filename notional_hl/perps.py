"""Notional market identifiers and exact wire amounts."""

import re
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from notional_hl.utils.signing import Action, OrderRequest, order_request_to_order_wire
from notional_hl.utils.types import Cloid

PERP_ASSET = re.compile("0002[0-9a-f]{4}|0005[0-9a-f]{12}")


def parse_oid(raw: str) -> int:
    if not isinstance(raw, str) or not re.fullmatch("0x[0-9a-fA-F]{32}", raw):
        raise ValueError("Invalid Notional order ID")
    return int(raw, 16)


def wire_oid(oid: int) -> str:
    if not isinstance(oid, int) or isinstance(oid, bool) or not 0 <= oid < 2**128:
        raise ValueError("Expected a 128-bit Notional order ID")
    return f"0x{oid:032x}"


def wire_cloid(cloid: object) -> str:
    if not isinstance(cloid, Cloid):
        raise ValueError("Expected a Cloid")
    raw = cloid.to_raw()
    if not isinstance(raw, str) or not re.fullmatch("0x[0-9a-fA-F]{32}", raw):
        raise ValueError("Expected a 128-bit hex Cloid")
    return raw


def parse_fill_oid(raw: str) -> int:
    # Forced closures identify the fill by a 32-byte allocation or transaction hash.
    if isinstance(raw, str) and re.fullmatch("0x[0-9a-fA-F]{64}", raw):
        return int(raw, 16)
    return parse_oid(raw)


@dataclass(frozen=True)
class Market:
    asset: str
    sz_decimals: int

    @property
    def is_spot(self) -> bool:
        return self.asset.startswith("0003")

    @property
    def is_builder_perp(self) -> bool:
        return self.asset.startswith("0005")

    @property
    def venue_index(self) -> int:
        return int(self.asset[4:], 16) + (10000 if self.is_spot else 0)

    @property
    def decimal_limit(self) -> int:
        return (8 if self.is_spot else 6) - self.sz_decimals

    def round_limit(self, price: Decimal, is_buy: bool) -> Decimal:
        """Round once inside the buy maximum or sell minimum. Integer prices always qualify."""
        places = min(self.decimal_limit, max(0, 4 - price.adjusted()))
        tick = Decimal(1).scaleb(-places)
        limit = price.quantize(tick, rounding=ROUND_FLOOR if is_buy else ROUND_CEILING)
        if limit <= 0:
            raise ValueError("No positive price tick within the slippage limit")
        return limit

    def order_wire(self, order: OrderRequest) -> Action:
        if order.get("cloid") is not None:
            wire_cloid(order["cloid"])
        if not isinstance(order["is_buy"], bool) or not isinstance(order["reduce_only"], bool):
            raise ValueError("is_buy and reduce_only must be booleans")
        wire = order_request_to_order_wire(order, self.venue_index)
        if wire["s"].startswith("-"):
            raise ValueError("Order size cannot be negative")
        return {**wire, "a": self.asset}


def dex_name(coin: str) -> str:
    return coin.rpartition(":")[0]


def perp_markets(metadata: Action, dexs: list[str]) -> dict[str, Market]:
    markets = {}
    for asset, row in metadata["perpMarkets"].items():
        if not PERP_ASSET.fullmatch(asset):
            continue
        coin = row["venueName"]
        if dex_name(coin) not in dexs:
            continue
        decimals = row["marketConfig"]["szDecimals"]
        precision_valid = isinstance(decimals, int) and not isinstance(decimals, bool) and 0 <= decimals <= 6
        market = Market(asset, decimals)
        if (
            row["assetId"] != asset
            or bool(dex_name(coin)) != market.is_builder_perp
            or coin in markets
            or not precision_valid
        ):
            raise ValueError(f"Invalid or ambiguous perpetual market metadata for {coin}")
        markets[coin] = market
    available = {dex_name(coin) for coin in markets}
    for dex in dexs:
        if dex not in available:
            raise KeyError(dex)
    return markets


def spot_coin(asset: str, symbol: str) -> str:
    # Spot account rows carry the base symbol. Only PURR/USDC uses a named venue book.
    if symbol in ("PURR", "PURR/USDC"):
        return "PURR/USDC"
    return f"@{int(asset[4:], 16)}"


def spot_markets(metadata: Action) -> tuple[dict[str, Market], dict[str, str]]:
    markets = {}
    aliases: dict[str, str] = {}
    for asset, row in metadata["spotPairs"].items():
        if not re.fullmatch("0003[0-9a-f]{4}", asset) or row["pairId"] != asset:
            raise ValueError("Invalid Notional spot pair")
        base, quote = (metadata["assets"][token] for token in row["tokens"])
        symbol = f'{base["symbol"]}/{quote["symbol"]}'
        coin = spot_coin(asset, symbol)
        if coin in markets:
            raise ValueError(f"Ambiguous spot pair {coin}")
        markets[coin] = Market(asset, base["szDecimals"])
        for name in (row["name"], symbol, f"@{int(asset[4:], 16)}"):
            if name in aliases and aliases[name] != coin:
                # Only canonical pair IDs disambiguate duplicate display names.
                aliases[name] = ""
            else:
                aliases[name] = coin
    return markets, {name: coin for name, coin in aliases.items() if coin}
