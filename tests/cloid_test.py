import json
from unittest.mock import Mock, patch

import pytest

from notional_hl.exchange import Exchange
from notional_hl.info import Info
from notional_hl.perps import wire_oid
from notional_hl.utils import constants
from notional_hl.utils.error import ServerError
from notional_hl.utils.types import Cloid
from tests.exchange_test import (
    BTC,
    GTC,
    IDX,
    META,
    ORDER,
    OWNER,
    WALLET,
    envelope,
    exchange_fixture,
    http_fixture,
    opened,
    order,
    outcomes,
)

__all__ = ("exchange_fixture", "http_fixture")


def test_order_and_market_orders_with_cloid(exchange, http):
    cloid_1 = Cloid.from_str("0x0123456789ABCDEF0123456789ABCDEF")
    cloid_2 = Cloid.from_int(2)
    cloid_3 = Cloid.from_int(3)
    cloid_4 = Cloid.from_int(4)
    cloid_1_lower = cloid_1.to_raw().lower()

    http.reply(
        envelope(
            "order",
            order(1, "accepted", cloid=cloid_1_lower),
            order(2, "filled", totalSz="0.001", avgPx="49000", cloid=cloid_2.to_raw()),
            order(3, "pending_trigger", cloid=cloid_3.to_raw()),
            order(4, "pending", submissionStatus="preparing", cloid=cloid_4.to_raw()),
            order(5, "rejected", error="Duplicate cloid"),
        ),
        envelope("order", order(6, "filled", totalSz="0.001", avgPx="50100", cloid=cloid_1_lower)),
        {"assetPositions": [{"position": {"coin": "BTC", "szi": "0.001"}}]},
        envelope("order", order(7, "filled", totalSz="0.001", avgPx="49900", cloid=cloid_2.to_raw())),
    )

    trigger = {"trigger": {"isMarket": True, "triggerPx": 45000, "tpsl": "sl"}}
    reply = exchange.bulk_orders(
        [
            {**ORDER, "cloid": cloid_1},
            {**ORDER, "cloid": cloid_2},
            {**ORDER, "order_type": trigger, "reduce_only": True, "cloid": cloid_3},
            {**ORDER, "cloid": cloid_4},
            {**ORDER, "cloid": cloid_1},
        ]
    )
    signed_orders = http.calls[-1][1]["action"]["orders"]
    assert signed_orders[0]["c"] == cloid_1.to_raw()
    assert signed_orders[1]["c"] == cloid_2.to_raw()
    assert outcomes(reply) == [
        {"resting": {"oid": 1, "cloid": cloid_1_lower}},
        {"filled": {"oid": 2, "totalSz": "0.001", "avgPx": "49000", "cloid": cloid_2.to_raw()}},
        {
            "oid": 3,
            "status": "pending_trigger",
            "cloid": cloid_3.to_raw(),
            "resting": {"oid": 3, "cloid": cloid_3.to_raw()},
        },
        {"oid": 4, "status": "pending", "submissionStatus": "preparing", "cloid": cloid_4.to_raw()},
        {"oid": 5, "status": "rejected", "error": "Duplicate cloid"},
    ]

    opened_reply = exchange.market_open("BTC", True, 0.001, px=50000, slippage=0.01, cloid=cloid_1)
    assert http.calls[-1][1]["action"]["orders"][0]["c"] == cloid_1.to_raw()
    assert outcomes(opened_reply) == [
        {"filled": {"oid": 6, "totalSz": "0.001", "avgPx": "50100", "cloid": cloid_1_lower}}
    ]

    closed_reply = exchange.market_close("BTC", px=50000, slippage=0.01, cloid=cloid_2)
    assert http.calls[-1][1]["action"]["orders"][0]["c"] == cloid_2.to_raw()
    assert outcomes(closed_reply) == [
        {"filled": {"oid": 7, "totalSz": "0.001", "avgPx": "49900", "cloid": cloid_2.to_raw()}}
    ]


@pytest.mark.parametrize("bad_cloid", ["", 123, None])
def test_malformed_order_cloid_is_server_error(exchange, http, bad_cloid):
    http.reply(envelope("order", order(1, "accepted", cloid=bad_cloid)))
    with pytest.raises(ServerError):
        exchange.order("BTC", True, 0.001, 49000, GTC)


def test_order_response_rejects_bare_success_string(exchange, http):
    http.reply(envelope("order", "success"))
    with pytest.raises(ServerError):
        exchange.order("BTC", True, 0.001, 49000, GTC)


def test_cancel_by_cloid_and_bulk_cancel_by_cloid(http):
    cloid_1 = Cloid.from_str("0x0123456789ABCDEF0123456789ABCDEF")
    cloid_2 = Cloid.from_int(2)
    cloid_3 = Cloid.from_int(3)
    spot_pair = "000304c5"
    meta = {
        "perpMarkets": {
            **META["perpMarkets"],
            IDX: {"assetId": IDX, "venueName": "idx:IDX0", "marketConfig": {"szDecimals": 2}},
        }
    }
    spot_meta = {
        "assets": {
            "00010000": {"symbol": "USDC", "szDecimals": 6},
            "00010001": {"symbol": "UBTC", "szDecimals": 5},
        },
        "spotPairs": {
            spot_pair: {"pairId": spot_pair, "name": "UBTC/USDC", "tokens": ["00010001", "00010000"]},
        },
    }
    http.reply(
        meta,
        envelope("cancel", "success"),
        spot_meta,
        envelope(
            "cancel",
            "success",
            {"pending": {"cloid": cloid_2.to_raw()}},
            {"error": "Order was never placed, already canceled, or filled."},
        ),
    )
    client = Exchange(WALLET, constants.TESTNET_API_URL, account_address=OWNER, perp_dexs=["", "idx"])

    single = client.cancel_by_cloid("BTC", cloid_1)
    assert single == {"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success"]}}}
    # No pre-flight openOrders read — only perpMeta + cancelByCloid.
    assert [body["type"] for _, body, _ in http.calls if "type" in body] == ["perpMeta"]
    assert http.calls[-1][1]["action"] == {
        "type": "cancelByCloid",
        "cancels": [{"asset": BTC, "cloid": cloid_1.to_raw()}],
    }

    batch = client.bulk_cancel_by_cloid(
        [
            {"coin": "BTC", "cloid": cloid_1},
            {"coin": "UBTC/USDC", "cloid": cloid_2},
            {"coin": "idx:IDX0", "cloid": cloid_3},
        ]
    )
    assert outcomes(batch) == [
        "success",
        {"pending": {"cloid": cloid_2.to_raw()}},
        {"error": "Order was never placed, already canceled, or filled."},
    ]
    assert http.calls[-1][1]["action"] == {
        "type": "cancelByCloid",
        "cancels": [
            {"asset": BTC, "cloid": cloid_1.to_raw()},
            {"asset": spot_pair, "cloid": cloid_2.to_raw()},
            {"asset": IDX, "cloid": cloid_3.to_raw()},
        ],
    }


def test_cancel_by_cloid_validation_and_malformed_responses(exchange, http):
    cloid_1 = Cloid.from_str("0x0123456789abcdef0123456789abcdef")
    cloid_1_upper = Cloid.from_str("0x0123456789ABCDEF0123456789ABCDEF")

    with pytest.raises(ValueError):
        exchange.bulk_cancel_by_cloid([])
    with pytest.raises(ValueError):
        exchange.bulk_cancel_by_cloid([{"coin": "BTC", "cloid": Cloid.from_int(i + 1)} for i in range(257)])
    with pytest.raises(ValueError):
        exchange.bulk_cancel_by_cloid([{"coin": "BTC", "cloid": cloid_1}, {"coin": "ETH", "cloid": cloid_1_upper}])
    with pytest.raises(ValueError):
        exchange.cancel_by_cloid("BTC", "0x" + "11" * 16)
    with pytest.raises(KeyError):
        exchange.cancel_by_cloid("UNKNOWN", cloid_1)
    assert len(http.calls) == 1

    for bad in [{}, {"success": True}, {"pending": {}}, {"pending": {"cloid": ""}, "error": "x"}, "other"]:
        http.reply(envelope("cancel", bad))
        with pytest.raises(ServerError):
            exchange.cancel_by_cloid("BTC", cloid_1)


def test_query_order_by_oid_and_cloid(exchange, http):
    cloid = Cloid.from_int(7)
    resting_order = {
        "coin": "BTC",
        "marketAssetId": BTC,
        "side": "B",
        "limitPx": "49000",
        "sz": "0.001",
        "oid": wire_oid(42),
        "timestamp": 1700000000000,
        "origSz": "0.001",
        "cloid": cloid.to_raw(),
        "orderType": "Limit",
        "tif": "Gtc",
        "reduceOnly": False,
        "triggerCondition": "N/A",
        "isTrigger": False,
        "triggerPx": "0.0",
        "isPositionTpsl": False,
        "children": [],
    }
    spot_order = {
        **resting_order,
        "coin": "UBTC",
        "marketAssetId": "000304c5",
        "oid": wire_oid(99),
        "cloid": None,
    }
    armed_trigger = {
        **resting_order,
        "oid": wire_oid(100),
        "side": "A",
        "orderType": "Stop Market",
        "isTrigger": True,
        "triggerCondition": "sl",
        "triggerPx": "45000",
        "tif": "Gtc",
    }
    fired_trigger = {
        **resting_order,
        "oid": wire_oid(101),
        "side": "A",
        "orderType": "Market",
        "isTrigger": False,
        "triggerCondition": "sl",
        "triggerPx": "45000",
        "tif": "FrontendMarket",
    }
    polymarket_order = {
        **resting_order,
        "coin": "polymarket:123",
        "marketAssetId": "1001" + "aa" * 32,
        "oid": wire_oid(102),
    }

    http.reply(
        {"status": "order", "order": {"order": resting_order, "status": "open", "statusTimestamp": 1700000000001}},
        {"status": "order", "order": {"order": spot_order, "status": "filled", "statusTimestamp": 1700000000002}},
        {"status": "order", "order": {"order": armed_trigger, "status": "open", "statusTimestamp": 1700000000003}},
        {"status": "order", "order": {"order": fired_trigger, "status": "filled", "statusTimestamp": 1700000000004}},
        {"status": "order", "order": {"order": polymarket_order, "status": "open", "statusTimestamp": 1700000000005}},
        {"status": "unknownOid"},
    )

    by_oid = exchange.info.query_order_by_oid(OWNER, 42)
    assert http.calls[-1][1] == {"type": "orderStatus", "user": OWNER, "oid": wire_oid(42)}
    assert by_oid["status"] == "order"
    assert by_oid["order"]["status"] == "open"
    assert by_oid["order"]["order"]["oid"] == 42
    assert by_oid["order"]["order"]["cloid"] == cloid.to_raw()
    assert by_oid["order"]["order"]["orderType"] == "Limit"
    assert by_oid["order"]["order"]["tif"] == "Gtc"

    by_cloid = exchange.info.query_order_by_cloid(OWNER, cloid)
    assert http.calls[-1][1] == {"type": "orderStatus", "user": OWNER, "oid": cloid.to_raw()}
    assert by_cloid["order"]["order"]["oid"] == 99
    assert by_cloid["order"]["order"]["coin"] == "@1221"
    assert by_cloid["order"]["order"]["cloid"] is None

    armed = exchange.info.query_order_by_oid(OWNER, 100)
    assert armed["order"]["order"]["orderType"] == "Stop Market"
    assert armed["order"]["order"]["triggerCondition"] == "Price below 45000"
    assert armed["order"]["order"]["tif"] is None

    fired = exchange.info.query_order_by_oid(OWNER, 101)
    assert (
        fired["order"]["order"]["orderType"],
        fired["order"]["order"]["isTrigger"],
        fired["order"]["order"]["triggerCondition"],
        fired["order"]["order"]["triggerPx"],
        fired["order"]["order"]["tif"],
    ) == ("Stop Market", False, "Triggered", "0.0", "Gtc")

    assert exchange.info.query_order_by_oid(OWNER, 102) == {"status": "unknownOid"}
    assert exchange.info.query_order_by_cloid(OWNER, Cloid.from_int(999)) == {"status": "unknownOid"}


def test_query_order_validation_and_malformed_responses(exchange, http):
    cloid = Cloid.from_int(1)
    non_hex_cloid = Cloid.from_str("0x" + "z" * 32)
    with pytest.raises(ValueError):
        exchange.info.query_order_by_oid("0x" + "9" * 40, 1)
    with pytest.raises(ValueError):
        exchange.info.query_order_by_oid(OWNER, -1)
    with pytest.raises(ValueError):
        exchange.info.query_order_by_cloid(OWNER, "0x" + "11" * 16)
    with pytest.raises(ValueError):
        exchange.info.query_order_by_cloid(OWNER, non_hex_cloid)
    with pytest.raises(ValueError):
        exchange.order("BTC", True, 0.001, 49000, {"limit": {"tif": "Gtc"}}, cloid=non_hex_cloid)
    with pytest.raises(ValueError):
        exchange.cancel_by_cloid("BTC", non_hex_cloid)
    assert len(http.calls) == 1

    public_info = Info(constants.TESTNET_API_URL, True, {"universe": []}, {"tokens": [], "universe": []})
    with pytest.raises(ValueError):
        public_info.query_order_by_oid(OWNER, 1)
    with pytest.raises(ValueError):
        public_info.query_order_by_cloid(OWNER, cloid)

    valid_row = {
        "coin": "BTC",
        "marketAssetId": BTC,
        "oid": wire_oid(1),
        "orderType": "Limit",
        "isTrigger": False,
        "triggerCondition": "N/A",
    }
    for bad in [
        "oops",
        {},
        {"status": "other"},
        {"status": "order", "order": {}},
        {"status": "order", "order": {"order": valid_row, "statusTimestamp": 1}},
        {"status": "order", "order": {"order": valid_row, "status": "", "statusTimestamp": 1}},
        {"status": "order", "order": {"order": valid_row, "status": "open", "statusTimestamp": True}},
        {"status": "order", "order": {"order": {"marketAssetId": BTC}, "status": "open", "statusTimestamp": 1}},
        {
            "status": "order",
            "order": {
                "order": {"coin": "BTC", "marketAssetId": BTC, "oid": "not-hex"},
                "status": "open",
                "statusTimestamp": 1,
            },
        },
    ]:
        http.reply(bad)
        with pytest.raises(ServerError):
            exchange.info.query_order_by_oid(OWNER, 1)


def test_cloid_preserved_in_open_historical_and_ws_order_updates(exchange, http):
    cloid = Cloid.from_int(11).to_raw()
    open_with_cloid = {**opened(1), "cloid": cloid, "orderType": "limit", "isTrigger": False}
    open_without_cloid = {**opened(2), "orderType": "limit", "isTrigger": False}
    http.reply(
        [open_with_cloid, open_without_cloid],
        [open_with_cloid, open_without_cloid],
        [
            {"order": {**open_with_cloid}, "status": "filled", "statusTimestamp": 100},
            {"order": {**open_without_cloid, "cloid": None}, "status": "canceled", "statusTimestamp": 101},
        ],
    )

    open_rows = exchange.info.open_orders(OWNER)
    assert open_rows[0]["cloid"] == cloid
    assert "cloid" not in open_rows[1]

    fe_rows = exchange.info.frontend_open_orders(OWNER)
    assert fe_rows[0]["cloid"] == cloid
    assert "cloid" not in fe_rows[1]

    hist_rows = exchange.info.historical_orders(OWNER)
    assert hist_rows[0]["order"]["cloid"] == cloid
    assert hist_rows[1]["order"]["cloid"] is None

    with patch("notional_hl.websocket_manager.websocket.WebSocketApp") as app, patch(
        "notional_hl.websocket_manager.UserWebsocketManager.start"
    ):
        callback = Mock()
        exchange.info.subscribe({"type": "orderUpdates", "user": OWNER}, callback)
        app.call_args.kwargs["on_message"](
            app.return_value,
            json.dumps({"channel": "authResponse", "data": {"user": OWNER, "ok": True, "kind": "user"}}),
        )
        app.call_args.kwargs["on_message"](
            app.return_value,
            json.dumps(
                {
                    "channel": "orderUpdates",
                    "data": {
                        "user": OWNER,
                        "orders": [
                            {"order": open_with_cloid, "status": "open", "statusTimestamp": 102},
                            {"order": open_without_cloid, "status": "open", "statusTimestamp": 103},
                        ],
                    },
                }
            ),
        )
        delivered = callback.call_args.args[0]["data"]
        assert delivered[0]["order"]["cloid"] == cloid
        assert "cloid" not in delivered[1]["order"]
        exchange.info.disconnect_websocket()
