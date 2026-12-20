from typing import Any, Callable, NamedTuple, Optional, cast

from decimal import Decimal, InvalidOperation
from itertools import count

import requests

from notional_hl.api import NotionalAPI, post
from notional_hl.perps import (
    PERP_ASSET,
    Market,
    dex_name,
    parse_fill_oid,
    parse_oid,
    perp_markets,
    spot_coin,
    spot_markets,
    wire_cloid,
    wire_oid,
)
from notional_hl.utils.constants import HL_MAINNET, HL_TESTNET, MAINNET_API_URL, TESTNET_API_URL, market_endpoint
from notional_hl.utils.error import ServerError
from notional_hl.utils.types import Cloid, Meta, SpotMeta, SpotMetaAndAssetCtxs, Subscription
from notional_hl.websocket_manager import USER_CHANNELS, UserWebsocketManager, WebsocketManager


class FillPage(NamedTuple):
    """One oldest-first response, with the boundary measured before market filtering."""

    fills: list[dict[str, Any]]
    raw_count: int
    last_time: Optional[int]

    @property
    def at_limit(self) -> bool:
        return self.raw_count >= 2000


class Info:  # pylint: disable=too-many-instance-attributes
    """Public Hyperliquid data. Exchange.info also has authenticated Notional reads."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        skip_ws: Optional[bool] = False,
        meta: Optional[Meta] = None,
        spot_meta: Optional[SpotMeta] = None,
        perp_dexs: Optional[list[str]] = None,
        timeout: Optional[float] = None,
    ):
        dexs = [""] if perp_dexs is None else perp_dexs
        self._spot_loaded = False
        self.timeout = timeout
        self._account: Optional[NotionalAPI] = None
        self._public = requests.Session()
        self.base_url = market_endpoint(base_url)
        self._markets: dict[str, Market] = {}
        self.coin_to_asset: dict[str, int] = {}
        self.name_to_coin: dict[str, str] = {}
        self.asset_to_sz_decimals: dict[int, int] = {}
        self._set_spot_meta(spot_meta if spot_meta is not None else self.spot_meta())
        offsets = {"": 0}
        if any(dexs):
            offsets.update({row["name"]: 110000 + 10000 * i for i, row in enumerate(self.perp_dexs()[1:])})
        for dex in dexs:
            offset = offsets[dex]
            self.set_perp_meta(meta if meta is not None and not dex else self.meta(dex), offset)
        self._skip_ws = skip_ws
        self._subscription_ids = count(1)
        self.ws_manager: Optional[WebsocketManager] = None
        self._user_ws: Optional[UserWebsocketManager] = None
        if not skip_ws:
            self.ws_manager = WebsocketManager(self.base_url, self._subscription_ids)
            self.ws_manager.start()

    def _set_spot_meta(self, meta: SpotMeta) -> None:
        tokens = {token["index"]: token for token in meta["tokens"]}
        for pair in meta["universe"]:
            index = pair["index"] + 10000
            coin = pair["name"]
            base, quote = (tokens[token] for token in pair["tokens"])
            self.coin_to_asset[coin] = index
            self.asset_to_sz_decimals[index] = base["szDecimals"]
            self.name_to_coin[coin] = coin
            self.name_to_coin.setdefault(f'{base["name"]}/{quote["name"]}', coin)

    @classmethod
    def _for_account(cls, account: NotionalAPI, perp_dexs: Optional[list[str]]) -> "Info":
        # Do not query the public venue while initializing a signed client.
        info = cls(account.base_url, True, {"universe": []}, {"tokens": [], "universe": []}, timeout=account.timeout)
        info._account = account
        meta = account.read("perpMeta", timeout=info.timeout)
        info._register(perp_markets(meta, [""] if perp_dexs is None else perp_dexs))
        return info

    def _register(self, markets: dict[str, Market]) -> None:
        self._markets.update(markets)
        for coin, market in markets.items():
            index = market.venue_index
            self.coin_to_asset[coin] = index
            self.name_to_coin[coin] = coin
            self.asset_to_sz_decimals[index] = market.sz_decimals

    def _coin(self, name: str) -> str:
        if self._account and not self._spot_loaded and (name.startswith("@") or "/" in name):
            markets, aliases = spot_markets(self._account.read("spotMeta", timeout=self.timeout))
            self._register(markets)
            self.name_to_coin.update(aliases)
            self._spot_loaded = True
        return self.name_to_coin[name]

    def _market(self, name: str) -> Market:
        return self._markets[self._coin(name)]

    def post(self, url_path: str, payload: Optional[dict[str, Any]] = None) -> Any:
        if (
            url_path != "/info"
            or not payload
            or payload.get("type")
            not in {
                "meta",
                "allMids",
                "metaAndAssetCtxs",
                "fundingHistory",
                "l2Book",
                "candleSnapshot",
                "recentTrades",
                "perpDeployAuctionStatus",
                "perpDexs",
                "spotMeta",
                "spotMetaAndAssetCtxs",
            }
        ):
            raise NotImplementedError("This client only sends public market queries to Hyperliquid")
        if self._account and self.base_url == self._account.base_url:
            raise ValueError("Local Notional nodes do not serve public venue data. Supply an explicit price.")
        return post(self._public, self.base_url + url_path, payload, self.timeout)

    def _read(self, kind: str, address: str, **params: Any) -> Any:
        if not self._account:
            raise ValueError("Use exchange.info for signed Notional reads")
        if address.lower() != self._account.owner:
            raise ValueError("Expected the configured owner")
        return self._account.read(kind, timeout=self.timeout, **params)

    @staticmethod
    def _position(row: dict[str, Any]) -> dict[str, Any]:
        position = row["position"]
        roe = position.get("returnOnEquity")
        if roe is None:
            return row
        try:
            ratio = Decimal(str(roe)) / Decimal(100)
        except InvalidOperation:
            return row
        if not ratio.is_finite():
            return row
        normalized = format(ratio.normalize(), "f")
        if normalized == "-0":
            normalized = "0"
        return dict(row, position=dict(position, returnOnEquity=normalized))

    def user_state(self, address: str, dex: str = "") -> Any:
        state = self._read("account", address)
        # Notional reports one margin account across DEXs and percentage ROE; Hyperliquid uses a decimal ratio.
        return dict(
            state,
            assetPositions=[
                self._position(row) for row in state["assetPositions"] if dex_name(row["position"]["coin"]) == dex
            ],
        )

    @staticmethod
    def _row(row: dict[str, Any], key: str = "oid") -> Optional[dict[str, Any]]:
        # History spans every DEX, independent of the markets loaded for trading.
        asset = row.get("marketAssetId") or ""
        coin = row["coin"]
        if asset.startswith("0003") and len(asset) == 8:
            coin = spot_coin(asset, coin)
        elif not PERP_ASSET.fullmatch(asset):
            return None
        oid = parse_fill_oid(row[key]) if key == "orderId" else parse_oid(row[key])
        return dict(row, coin=coin, oid=oid)

    def _open_orders(self, address: str, dex: Optional[str] = None) -> list[dict[str, Any]]:
        orders = self._read("openOrders", address)
        return [
            mapped for row in orders if (mapped := self._row(row)) and (dex is None or dex_name(mapped["coin"]) == dex)
        ]

    def open_orders(self, address: str, dex: str = "") -> Any:
        return self._open_orders(address, dex)

    def frontend_open_orders(self, address: str, dex: str = "") -> Any:
        rows = self.open_orders(address, dex)
        by_id = {row["oid"]: row for row in rows}
        for row in rows:
            row["children"] = []
            self._order_labels(row)
        for row in rows:
            parent = row.get("parentOrderId")
            if parent and (parent_id := parse_oid(parent)) in by_id:
                by_id[parent_id]["children"].append(row)
        return rows

    @staticmethod
    def _order_labels(row: dict[str, Any]) -> None:
        kind = row.get("orderType")
        condition = row.get("triggerCondition")
        if not row.get("isTrigger"):
            if condition in ("tp", "sl") and kind in ("limit", "market", "Limit", "Market"):
                # Hyperliquid labels the execution separately from the armed trigger, even for a market stop.
                label = "Take Profit" if condition == "tp" else "Stop"
                row.update(
                    orderType=f"{label} {kind.title()}",
                    isTrigger=False,
                    triggerCondition="Triggered",
                    triggerPx="0.0",
                    tif="Gtc",
                )
                return
            if kind in ("limit", "market"):
                row["orderType"] = kind.title()
            row.setdefault("triggerCondition", "N/A")
            row.setdefault("triggerPx", "0.0")
            return
        side = row.get("side")
        if condition not in ("tp", "sl") or side not in ("B", "A") or not row.get("triggerPx"):
            return
        direction = "above" if (side, condition) in (("A", "tp"), ("B", "sl")) else "below"
        row["triggerCondition"] = f'Price {direction} {row["triggerPx"]}'
        if kind in ("stop_market", "stop_limit"):
            label = "Take Profit" if condition == "tp" else "Stop"
            row["orderType"] = f'{label} {kind.split("_")[-1].title()}'
            row["tif"] = None
        elif kind in ("Stop Market", "Stop Limit", "Take Profit Market", "Take Profit Limit"):
            row["tif"] = None

    def user_fills(self, address: str) -> Any:
        return self._fills(self._read("userFills", address))

    def user_fills_by_time(
        self, address: str, start_time: int, end_time: Optional[int] = None, aggregate_by_time: Optional[bool] = False
    ) -> Any:
        """Return filtered fills. Use user_fills_by_time_page for pagination."""
        return self.user_fills_by_time_page(address, start_time, end_time, aggregate_by_time).fills

    def user_fills_by_time_page(
        self, address: str, start_time: int, end_time: Optional[int] = None, aggregate_by_time: Optional[bool] = False
    ) -> FillPage:
        """Read one page. At the limit, resume inclusively at last_time and deduplicate overlaps."""
        rows = self._read(
            "userFillsByTime", address, startTime=start_time, endTime=end_time, aggregateByTime=aggregate_by_time
        )
        last = rows[-1].get("time") if rows else None
        if (
            not isinstance(last, int)
            or isinstance(last, bool)
            or not start_time <= last < 2**53
            or (end_time is not None and last > end_time)
        ):
            last = None
        return FillPage(self._fills(rows), len(rows), last)

    def _fills(self, fills: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [mapped for row in fills if row.get("orderId") and (mapped := self._row(row, "orderId"))]

    def historical_orders(self, user: str) -> Any:
        history = self._orders(self._read("historicalOrders", user))
        for entry in history:
            self._order_labels(entry["order"])
        return history

    def _orders(self, history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [dict(entry, order=row) for entry in history if (row := self._row(entry["order"]))]

    def _order_status(self, user: str, raw_oid: str) -> Any:
        reply = self._read("orderStatus", user, oid=raw_oid)
        if not isinstance(reply, dict):
            raise ServerError(200, "Malformed orderStatus response")
        status = reply.get("status")
        if status == "unknownOid":
            return {"status": "unknownOid"}
        entry = reply.get("order")
        if status != "order" or not isinstance(entry, dict) or not isinstance(entry.get("order"), dict):
            raise ServerError(200, "Malformed orderStatus response")
        entry_status = entry.get("status")
        timestamp = entry.get("statusTimestamp")
        if not isinstance(entry_status, str) or not entry_status:
            raise ServerError(200, "Malformed orderStatus response")
        if not isinstance(timestamp, int) or isinstance(timestamp, bool):
            raise ServerError(200, "Malformed orderStatus response")
        try:
            mapped = self._row(entry["order"])
        except (KeyError, ValueError, TypeError) as exc:
            raise ServerError(200, "Malformed orderStatus response") from exc
        if mapped is None:
            return {"status": "unknownOid"}
        self._order_labels(mapped)
        return {**reply, "order": {**entry, "order": mapped}}

    def query_order_by_oid(self, user: str, oid: int) -> Any:
        return self._order_status(user, wire_oid(oid))

    def query_order_by_cloid(self, user: str, cloid: Cloid) -> Any:
        return self._order_status(user, wire_cloid(cloid))

    def query_perp_deploy_auction_status(self) -> Any:
        return self.post("/info", {"type": "perpDeployAuctionStatus"})

    def spot_user_state(self, address: str) -> Any:
        return self._read("spotClearinghouseState", address)

    def user_funding_history(self, user: str, startTime: int, endTime: Optional[int] = None) -> Any:
        entries = self._read("userFundings", user, startTime=startTime, endTime=endTime)
        for entry in entries:
            delta = entry["delta"]
            if "rate" in delta:
                delta.setdefault("fundingRate", delta["rate"])
        return entries

    def user_non_funding_ledger_updates(self, user: str, startTime: int, endTime: Optional[int] = None) -> Any:
        return self._read("userNonFundingLedgerUpdates", user, startTime=startTime, endTime=endTime)

    def query_referral_state(self, user: str) -> Any:
        state = self._read("referrals", user)
        # An access code has no referrer, so the node reports its grant as access and not as referredBy.
        state["hasAccess"] = self._read("checkAccess", user)["isAuthorized"]
        return state

    def user_role(self, user: str) -> Any:
        # userRole is public on the Notional leader, including agent lookups.
        origin = {HL_MAINNET: MAINNET_API_URL, HL_TESTNET: TESTNET_API_URL}.get(self.base_url, self.base_url)
        return post(self._public, origin + "/info", {"type": "userRole", "user": user}, self.timeout)

    def extra_agents(self, user: str) -> Any:
        return [
            {"address": row["agentAddress"], "name": row.get("agentName", ""), "validUntil": row.get("expiresAt")}
            for row in self._read("extraAgents", user)
        ]

    def portfolio(self, user: str) -> Any:
        return self._read("portfolio", user)

    def perp_dexs(self) -> Any:
        return self.post("/info", {"type": "perpDexs"})

    def spot_meta(self) -> SpotMeta:
        return cast(SpotMeta, self.post("/info", {"type": "spotMeta"}))

    def spot_meta_and_asset_ctxs(self) -> SpotMetaAndAssetCtxs:
        return cast(SpotMetaAndAssetCtxs, self.post("/info", {"type": "spotMetaAndAssetCtxs"}))

    def set_perp_meta(self, meta: Meta, offset: int) -> Any:
        for asset, asset_info in enumerate(meta["universe"]):
            asset += offset
            self.coin_to_asset[asset_info["name"]] = asset
            self.name_to_coin[asset_info["name"]] = asset_info["name"]
            self.asset_to_sz_decimals[asset] = asset_info["szDecimals"]

    def wait_for_websocket_close(self, *, private: bool, timeout: Optional[float] = None) -> bool:
        """Wait for the selected session to stop. Return True if absent or stopped, False on timeout."""
        manager = self._user_ws if private else self.ws_manager
        return manager is None or manager.stop_event.wait(timeout)

    def disconnect_websocket(self):
        if self._skip_ws and self._account is None:
            raise RuntimeError("Cannot call disconnect_websocket since skip_ws was used")
        if self.ws_manager:
            self.ws_manager.stop()
            self.ws_manager = None
        if self._user_ws:
            self._user_ws.stop()
            self._user_ws = None

    def all_mids(self, dex: str = "") -> Any:
        """Retrieve all mids for all actively traded coins.

        POST /info

        Returns:
            {
              ATOM: float string,
              BTC: float string,
              any other coins which are trading: float string
            }
        """
        return self.post("/info", {"type": "allMids", "dex": dex})

    def meta(self, dex: str = "") -> Meta:
        """Retrieve exchange perp metadata

        POST /info

        Returns:
            {
                universe: [
                    {
                        name: str,
                        szDecimals: int
                    },
                    ...
                ]
            }
        """
        return cast(Meta, self.post("/info", {"type": "meta", "dex": dex}))

    def meta_and_asset_ctxs(self) -> Any:
        """Retrieve exchange MetaAndAssetCtxs

        POST /info

        Returns:
            [
                {
                    universe: [
                        {
                            'name': str,
                            'szDecimals': int
                            'maxLeverage': int,
                            'onlyIsolated': bool,
                        },
                        ...
                    ]
                },
            [
                {
                    "dayNtlVlm": float string,
                    "funding": float string,
                    "impactPxs": Optional([float string, float string]),
                    "markPx": Optional(float string),
                    "midPx": Optional(float string),
                    "openInterest": float string,
                    "oraclePx": float string,
                    "premium": Optional(float string),
                    "prevDayPx": float string
                },
                ...
            ]
        """
        return self.post("/info", {"type": "metaAndAssetCtxs"})

    def funding_history(self, name: str, startTime: int, endTime: Optional[int] = None) -> Any:
        """Retrieve funding history for a given coin

        POST /info

        Args:
            name (str): Coin to retrieve funding history for.
            startTime (int): Unix timestamp in milliseconds.
            endTime (int): Unix timestamp in milliseconds.

        Returns:
            [
                {
                    coin: str,
                    fundingRate: float string,
                    premium: float string,
                    time: int
                },
                ...
            ]
        """
        coin = self._coin(name)
        if endTime is not None:
            return self.post(
                "/info", {"type": "fundingHistory", "coin": coin, "startTime": startTime, "endTime": endTime}
            )
        return self.post("/info", {"type": "fundingHistory", "coin": coin, "startTime": startTime})

    def l2_snapshot(self, name: str) -> Any:
        """Retrieve L2 snapshot for a given coin

        POST /info

        Args:
            name (str): Coin to retrieve L2 snapshot for.

        Returns:
            {
                coin: str,
                levels: [
                    [
                        {
                            n: int,
                            px: float string,
                            sz: float string
                        },
                        ...
                    ],
                    ...
                ],
                time: int
            }
        """
        return self.post("/info", {"type": "l2Book", "coin": self._coin(name)})

    def candles_snapshot(self, name: str, interval: str, startTime: int, endTime: int) -> Any:
        """Retrieve candles snapshot for a given coin

        POST /info

        Args:
            name (str): Coin to retrieve candles snapshot for.
            interval (str): Candlestick interval.
            startTime (int): Unix timestamp in milliseconds.
            endTime (int): Unix timestamp in milliseconds.

        Returns:
            [
                {
                    T: int,
                    c: float string,
                    h: float string,
                    i: str,
                    l: float string,
                    n: int,
                    o: float string,
                    s: string,
                    t: int,
                    v: float string
                },
                ...
            ]
        """
        req = {"coin": self._coin(name), "interval": interval, "startTime": startTime, "endTime": endTime}
        return self.post("/info", {"type": "candleSnapshot", "req": req})

    def _remap_coin_subscription(self, subscription: Subscription) -> None:
        if (
            subscription["type"] == "l2Book"
            or subscription["type"] == "trades"
            or subscription["type"] == "candle"
            or subscription["type"] == "bbo"
            or subscription["type"] == "activeAssetCtx"
        ):
            subscription["coin"] = self._coin(subscription["coin"])

    def _user_data(self, channel: str, data: dict[str, Any]) -> Any:
        if channel == "orderUpdates":
            return self._orders(data["orders"])
        if channel == "userFills":
            return dict(data, fills=self._fills(data["fills"]))
        return data

    def _socket(self, subscription: Subscription, create: bool) -> WebsocketManager:
        if "user" in subscription or subscription["type"] in USER_CHANNELS:
            if subscription["type"] not in USER_CHANNELS:
                raise NotImplementedError("Unsupported Notional subscription")
            if not self._account or str(subscription.get("user")).lower() != self._account.owner:
                raise ValueError("Use exchange.info with the configured owner")
            if not self._user_ws and create:
                self._user_ws = UserWebsocketManager(self._account, self._user_data, self._subscription_ids)
                self._user_ws.start()
            if not self._user_ws:
                raise RuntimeError("No active account connection")
            return self._user_ws
        self._remap_coin_subscription(subscription)
        if self.ws_manager is None and create and (self._account or not self._skip_ws):
            if self._account and self.base_url == self._account.base_url:
                raise ValueError("Local Notional nodes do not serve public venue streams")
            self.ws_manager = WebsocketManager(self.base_url, self._subscription_ids)
            self.ws_manager.start()
        if self.ws_manager is None:
            raise RuntimeError("Cannot subscribe to public data since skip_ws was used")
        return self.ws_manager

    def subscribe(self, subscription: Subscription, callback: Callable[[Any], None]) -> int:
        return self._socket(subscription, True).subscribe(subscription, callback)

    def unsubscribe(self, subscription: Subscription, subscription_id: int) -> bool:
        return self._socket(subscription, False).unsubscribe(subscription, subscription_id)

    def name_to_asset(self, name: str) -> int:
        return self.coin_to_asset[self._coin(name)]
