from typing import Any

import json
from collections import deque
from decimal import ROUND_DOWN, ROUND_UP, Decimal, localcontext
from unittest.mock import Mock, patch

import pytest
import requests
from eth_account import Account

from notional_hl.exchange import Exchange
from notional_hl.info import Info
from notional_hl.perps import parse_oid, wire_oid
from notional_hl.utils import constants, signing
from notional_hl.utils.error import ClientError, ServerError
from notional_hl.utils.types import Cloid, Fill
from notional_hl.websocket_manager import subscription_to_identifier

WALLET = Account().from_key("0x" + "2" * 64)
OWNER = "0x" + "3" * 40
GTC: signing.OrderType = {"limit": {"tif": "Gtc"}}
BTC = "00020000"
ETH = "00020001"
MAX_ID = 2**128 - 1
IDX = "00050000001e3660"
CLOSURE = "0x" + "a1" * 32
FILLS = [
    {"orderId": wire_oid(MAX_ID), "marketAssetId": BTC, "coin": "BTC"},
    {"orderId": CLOSURE, "marketAssetId": BTC, "coin": "BTC", "forcedClosureType": "adl"},
    {"orderId": wire_oid(3), "marketAssetId": IDX, "coin": "idx:IDX0"},
]
META = {
    "perpMarkets": {
        BTC: {"assetId": BTC, "venueName": "BTC", "marketConfig": {"szDecimals": 5}},
        ETH: {"assetId": ETH, "venueName": "ETH", "marketConfig": {"szDecimals": 4}},
        "00030001": {"venueName": "BTC"},
    }
}
ORDER: signing.OrderRequest = {
    "coin": "BTC",
    "is_buy": True,
    "sz": 0.001,
    "limit_px": 49000,
    "order_type": GTC,
    "reduce_only": False,
}


def envelope(kind, *items):
    return {"status": "ok", "response": {"type": kind, "data": {"statuses": list(items)}}}


def order(oid=1, status="accepted", **details):
    return {"oid": wire_oid(oid), "status": status, **details}


def opened(oid=1, coin="BTC", asset=BTC):
    return {"coin": coin, "oid": wire_oid(oid), "marketAssetId": asset}


def outcomes(result):
    return result["response"]["data"]["statuses"]


class Transport:
    def __init__(self):
        self.calls = []
        self.timeouts = []
        self.queue: deque[Any] = deque()

    def reply(self, *responses):
        self.queue.extend(responses)

    def post(self, url, **kwargs):
        assert kwargs["allow_redirects"] is False
        self.timeouts.append(kwargs["timeout"])
        body = kwargs["json"]
        auth = kwargs["headers"].get("Authorization")
        self.calls.append((url, body, auth))
        if url.endswith("/exchange"):
            assert url in (constants.TESTNET_API_URL + "/exchange", constants.MAINNET_API_URL + "/exchange")
            assert not auth
        elif body["type"] == "userRole":
            assert url in (constants.TESTNET_API_URL + "/info", constants.MAINNET_API_URL + "/info")
            assert not auth
        elif url.startswith((constants.TESTNET_API_URL, constants.MAINNET_API_URL)):
            assert auth.startswith("NotionalRead ")
            if body["type"] in ("perpMeta", "spotMeta"):
                assert "user" not in body
            else:
                assert body["user"] == OWNER
        else:
            assert url.endswith("/info") and not auth and "user" not in body
        value = self.queue.popleft()
        if isinstance(value, Exception):
            raise value
        code, data = value if isinstance(value, tuple) else (200, value)
        response = Mock(status_code=code, headers={}, text=data if isinstance(data, str) else json.dumps(data))
        if isinstance(data, str):
            response.json.side_effect = ValueError
        else:
            response.json.return_value = data
        return response


@pytest.fixture(name="http")
def http_fixture(monkeypatch):
    transport = Transport()
    monkeypatch.setattr(requests.Session, "post", transport.post)
    yield transport
    assert not transport.queue


@pytest.fixture(name="exchange")
def exchange_fixture(http):
    http.reply(META)
    return Exchange(WALLET, constants.TESTNET_API_URL, account_address=OWNER)


@pytest.mark.parametrize(
    "url",
    [
        None,
        constants.HL_MAINNET,
        constants.HL_TESTNET,
        "https://api.notional.xyz.example.com",
        "http://localhost:8000/exchange",
    ],
)
def test_block_unrecognized_trading_routes(http, url):
    with pytest.raises(ValueError):
        Exchange(WALLET, url)
    assert not http.calls


def test_routing_and_keyword_interface(exchange, http):
    assert len(http.calls) == 1 and http.calls[0][:2] == (constants.TESTNET_API_URL + "/info", {"type": "perpMeta"})
    http.reply({"BTC": "50000"}, {"assetPositions": []}, envelope("order", order(MAX_ID)))
    assert exchange.info.all_mids()["BTC"] == "50000"
    assert http.calls[-1][0] == constants.HL_TESTNET + "/info"
    assert exchange.info.user_state(address=OWNER) == {"assetPositions": []}
    assert http.calls[-1][1] == {"type": "account", "user": OWNER}
    result = exchange.order(name="BTC", is_buy=True, sz=Decimal("0.00100"), limit_px=49000.0, order_type=GTC)
    assert result == envelope("order", {"resting": {"oid": MAX_ID}})
    url, payload, _ = http.calls[-1]
    assert url == constants.TESTNET_API_URL + "/exchange"
    assert set(payload) == {"signature", "nonce", "action", "expectedAccount"}
    assert payload["expectedAccount"] == OWNER
    action = {
        "type": "order",
        "orders": [{"a": BTC, "b": True, "p": "49000", "s": "0.001", "r": False, "t": GTC}],
        "grouping": "na",
    }
    assert payload["action"] == action
    assert payload["signature"] == signing.sign_action(WALLET, action, payload["nonce"], None, False)


def test_public_client_has_no_private_routes(http):
    info = Info(
        constants.TESTNET_API_URL,
        skip_ws=True,
        meta={"universe": [{"name": "BTC", "szDecimals": 5}]},
        spot_meta={"tokens": [], "universe": []},
    )
    with pytest.raises(ValueError):
        info.open_orders(OWNER)
    with pytest.raises(NotImplementedError):
        info.post("/exchange", {"type": "order"})
    with pytest.raises(NotImplementedError):
        info.post("/info", {"type": "account"})
    with pytest.raises(NotImplementedError):
        subscription_to_identifier({"type": "userFills", "user": OWNER})
    assert not http.calls


def test_read_renewal_and_owner_binding(http):
    http.reply(META, [], [], (401, {"error": "Revoked"}))
    with patch("notional_hl.api.time.time", return_value=1700000000) as clock:
        ex = Exchange(WALLET, constants.MAINNET_API_URL, account_address=OWNER)
        with pytest.raises(ValueError):
            ex.info.open_orders(WALLET.address)
        clock.return_value += 839
        ex.info.open_orders(OWNER)
        assert http.calls[0][2] == http.calls[1][2]
        clock.return_value += 1
        ex.info.open_orders(OWNER)
        assert http.calls[0][2] != http.calls[-1][2]
        with pytest.raises(ClientError, match="Revoked"):
            ex.info.user_state(OWNER)


@pytest.mark.parametrize("bad", [True, -1, 1.1, 2**53, "123"])
def test_reject_invalid_expiry(exchange, bad):
    with pytest.raises(ValueError):
        exchange.set_expires_after(bad)


def test_expiry_and_restart(http, monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    timestamps = iter([1700000000000, 1700000000001])
    monkeypatch.setattr("notional_hl.api.get_timestamp_ms", lambda: next(timestamps))
    expiry = 1700000060000
    http.reply(META, envelope("order", order()), META, [opened()], envelope("cancel", {"success": True}))
    ex = Exchange(WALLET, constants.MAINNET_API_URL, account_address=OWNER)
    ex.set_expires_after(expiry)
    ex.order("BTC", True, 0.001, 49000, GTC)
    first = http.calls[-1][1]
    fresh = Exchange(WALLET, constants.MAINNET_API_URL, account_address=OWNER)
    fresh.set_expires_after(expiry)
    assert fresh.cancel("BTC", 1) == envelope("cancel", "success")
    second = http.calls[-1][1]
    assert (first["nonce"], second["nonce"]) == (1700000000000, 1700000000001)
    assert not list(tmp_path.iterdir())
    assert second["action"] == {"type": "cancel", "cancels": [{"a": BTC, "o": "0x" + "0" * 31 + "1"}]}
    for payload in [first, second]:
        assert payload["expiresAfter"] == expiry
        assert payload["signature"] == signing.sign_action(WALLET, payload["action"], payload["nonce"], expiry, True)


@pytest.mark.parametrize("oid", [0, 1, 2**64, MAX_ID])
def test_lossless_ids(oid):
    assert len(wire_oid(oid)) == 34
    assert parse_oid(wire_oid(oid)) == oid


@pytest.mark.parametrize("invalid", [-1, True, 1.0, "1", MAX_ID + 1])
def test_reject_invalid_ids(exchange, http, invalid):
    with pytest.raises(ValueError):
        exchange.cancel("BTC", invalid)
    assert len(http.calls) == 1


@pytest.mark.parametrize(
    "fields",
    [
        {"sz": 0},
        {"sz": 0.000000001},
        {"sz": float("inf")},
        {"sz": -1},
        {"sz": True},
        {"limit_px": True},
        {"order_type": {"trigger": {"isMarket": True, "tpsl": "sl", "triggerPx": False}}},
        {"limit_px": Decimal("NaN")},
        {"cloid": "custom"},
        {"is_buy": 1},
    ],
)
def test_unsupported_inputs_never_submit(exchange, http, fields):
    with pytest.raises(ValueError):
        exchange.bulk_orders([ORDER, {**ORDER, **fields}])
    assert len(http.calls) == 1


@pytest.mark.parametrize("order_type", [{}, {**GTC, "trigger": {"isMarket": True, "triggerPx": 49000, "tpsl": "sl"}}])
def test_order_type_requires_exactly_one_variant_before_submission(exchange, http, order_type):
    stop = dict(ORDER, is_buy=False, reduce_only=True, limit_px=48000, order_type=order_type)
    with pytest.raises(ValueError, match="exactly one"):
        exchange.bulk_orders([ORDER, stop])
    with pytest.raises(ValueError, match="exactly one"):
        exchange.bulk_modify_orders_new([{"oid": 1, "order": ORDER}, {"oid": 2, "order": stop}])
    assert [body["type"] for _, body, _ in http.calls] == ["perpMeta"]


@pytest.mark.parametrize("trigger, missing", [({}, "isMarket"), ({"isMarket": True, "triggerPx": 45000}, "tpsl")])
def test_missing_trigger_fields_match_upstream(exchange, http, trigger, missing):
    with pytest.raises(KeyError) as placed:
        exchange.order("BTC", False, 0.001, 44000, {"trigger": trigger}, True)
    with pytest.raises(KeyError) as modified:
        exchange.modify_order(1, "BTC", False, 0.001, 44000, {"trigger": trigger}, True)
    assert placed.value.args == modified.value.args == (missing,)
    assert len(http.calls) == 1


@pytest.mark.parametrize("coin", ["btc", "dex:BTC"])
def test_unknown_symbol_stops_batch_before_submission(exchange, http, coin):
    with pytest.raises(KeyError) as error:
        exchange.bulk_orders([ORDER, dict(ORDER, coin=coin)])
    assert error.value.args == (coin,)
    with pytest.raises(KeyError) as error:
        exchange.bulk_cancel([{"coin": "BTC", "oid": 2}, {"coin": coin, "oid": 1}])
    assert error.value.args == (coin,)
    assert [body["type"] for _, body, _ in http.calls] == ["perpMeta"]


def test_known_delisted_market_is_decided_per_item_by_node(http):
    asset = "00020002"
    old = {"assetId": asset, "venueName": "OLD", "marketConfig": {"szDecimals": 3}, "isDelisted": True}
    http.reply(
        {"perpMarkets": {**META["perpMarkets"], asset: old}},
        envelope("order", order(1), order(2, "rejected", error="OLD has been delisted")),
        [dict(opened(3, "OLD", asset), side="B", sz="1")],
        envelope("batchModify", {"error": "OLD has been delisted"}),
    )
    client = Exchange(WALLET, constants.TESTNET_API_URL, account_address=OWNER)
    batch = client.bulk_orders([ORDER, {**ORDER, "coin": "OLD", "sz": 1, "limit_px": 500}])
    accepted, rejected = outcomes(batch)
    assert accepted == {"resting": {"oid": 1}}
    assert rejected["oid"] == 2 and rejected["error"] == "OLD has been delisted"
    assert [wire["a"] for wire in http.calls[-1][1]["action"]["orders"]] == [BTC, asset]
    assert outcomes(client.modify_order(3, "OLD", True, 1, 450, GTC)) == [{"error": "OLD has been delisted"}]
    assert [body["action"]["type"] for _, body, _ in http.calls if "action" in body] == ["order", "batchModify"]


def test_computed_quantities_and_trigger_prices(exchange, http):
    trigger = {"trigger": {"isMarket": True, "tpsl": "tp", "triggerPx": 0.1 + 0.2}}
    http.reply(
        envelope("order", order(), order(2, "pending_trigger")),
        [{**opened(), "side": "B", "sz": "0.00010000"}],
        envelope("batchModify", {"resting": {"oid": wire_oid(3)}}),
        envelope("order", order(4)),
    )
    result = exchange.bulk_orders([dict(ORDER, sz=0.1 + 0.2), dict(ORDER, sz=0.003 - 0.0029, order_type=trigger)])
    first, second = http.calls[-1][1]["action"]["orders"]
    assert first["s"] == "0.3" and second["s"] == "0.0001"
    assert second["t"]["trigger"]["triggerPx"] == "0.3"
    assert outcomes(result)[1]["resting"]["oid"] == 2
    exchange.modify_order(1, "BTC", True, 0.1 + 0.2, 49000, GTC)
    modified = http.calls[-1][1]["action"]["modifies"][0]["order"]
    assert modified["s"] == "0.3" and modified["replacement"]["expectedRemainingSz"] == "0.0001"
    exchange.market_open("BTC", True, 0.003 - 0.0029, px=50000, slippage=0.05)
    assert http.calls[-1][1]["action"]["orders"][0]["s"] == "0.0001"


@pytest.mark.parametrize("precision,rounding", [(4, ROUND_UP), (3, ROUND_DOWN)])
def test_order_wire_ignores_decimal_context(exchange, http, precision, rounding):
    trigger = {"trigger": {"isMarket": False, "tpsl": "sl", "triggerPx": 50001.0}}
    http.reply(envelope("order", order(status="pending_trigger")))
    with localcontext() as context:
        context.prec = precision
        context.rounding = rounding
        exchange.order("BTC", False, 1.23456, 49999.0, trigger, reduce_only=True)
    wire = http.calls[-1][1]["action"]["orders"][0]
    assert (wire["s"], wire["p"], wire["t"]["trigger"]["triggerPx"]) == ("1.23456", "49999", "50001")


def test_node_checks_market_precision(exchange, http):
    http.reply((400, {"message": "invalid size or price"}))
    with pytest.raises(ClientError, match="invalid size or price"):
        exchange.order("BTC", True, Decimal("0.000001"), Decimal("49000.1"), GTC)
    wire = http.calls[-1][1]["action"]["orders"][0]
    assert (wire["s"], wire["p"]) == ("0.000001", "49000.1")


@pytest.mark.parametrize("code,error", [(429, ClientError), (503, ServerError)])
def test_plain_http_error_message(exchange, http, code, error):
    http.reply((code, "Please slow down"))
    with pytest.raises(error, match="Please slow down") as exc:
        exchange.order("BTC", True, 0.001, 49000, GTC)
    assert exc.value.status_code == code


def test_reject_unsupported_options(exchange, http):
    with pytest.raises(NotImplementedError):
        Exchange(WALLET, constants.TESTNET_API_URL, vault_address=OWNER)
    with pytest.raises(NotImplementedError):
        exchange.bulk_orders([ORDER], builder={"b": OWNER, "f": 10})
    with pytest.raises(NotImplementedError):
        exchange.bulk_orders([ORDER], grouping="invalid")
    with pytest.raises(ValueError):
        exchange.market_open("BTC", True, 0.001, cloid="foo")
    with pytest.raises(ValueError):
        exchange.market_close("BTC", cloid="foo")
    with pytest.raises(ValueError):
        exchange.bulk_orders([ORDER] * 21)
    with pytest.raises(ValueError):
        exchange.bulk_cancel([{"coin": "BTC", "oid": i} for i in range(257)])
    with pytest.raises(ValueError):
        exchange.bulk_cancel([{"coin": "BTC", "oid": 1}] * 2)
    assert len(http.calls) == 1


@pytest.mark.parametrize("field", ["totalSz", "avgPx"])
@pytest.mark.parametrize("bad", ["", "NaN", "Infinity", "0", "-0.01", "1_000"])
def test_invalid_fill_amount_is_uncertain(exchange, http, field, bad):
    amounts = {"totalSz": "0.001", "avgPx": "49000"}
    amounts[field] = bad
    http.reply(envelope("order", order(status="filled", **amounts)))
    with pytest.raises(ServerError, match="Outcome unknown"):
        exchange.bulk_orders([ORDER])
    assert len(http.calls) == 2


@pytest.mark.parametrize("status", ["filled", "partialFill", "canceled"])
def test_zero_booked_size_without_average_is_preserved(exchange, http, status):
    http.reply(envelope("order", order(1, status, totalSz="0")))
    assert outcomes(exchange.bulk_orders([ORDER])) == [{"oid": 1, "status": status, "totalSz": "0"}]


@pytest.mark.parametrize("status", ["partialFill", "canceled"])
def test_invalid_partial_execution_is_uncertain(exchange, http, status):
    http.reply(envelope("order", order(1, status, totalSz="1", avgPx="NaN")))
    with pytest.raises(ServerError, match="Outcome unknown"):
        exchange.bulk_orders([ORDER])


def test_invalid_fill_keeps_sibling_results(exchange, http):
    http.reply(envelope("order", order(1), order(2, "filled", totalSz="NaN"), order(3, "filled", totalSz="1e-5")))
    first, uncertain, last = outcomes(exchange.bulk_orders([ORDER] * 3))
    assert first == {"resting": {"oid": 1}}
    assert uncertain["status"] == "unknown" and uncertain["oid"] == 2
    assert "filled" not in uncertain and "error" not in uncertain
    assert last == {"status": "filled", "oid": 3, "totalSz": "1e-5"}
    assert len(http.calls) == 2


def test_mixed_order_responses(exchange, http):
    details = {"totalSz": "0.0005", "avgPx": "49000"}
    items = [
        order(1),
        order(2, "filled", **details),
        order(3, "partialFill", **details),
        order(4, "canceled", **details),
        order(5, "pending"),
        order(6, "unknown", code="RETRY_OUTCOME_UNKNOWN"),
        order(7, "executedPendingAccounting", executionSummary={"sz": "0.001"}),
        order(8, "rejected", error="Insufficient margin", code="INSUFFICIENT_MARGIN"),
    ]
    http.reply(envelope("order", *items))
    reply = exchange.bulk_orders([ORDER] * len(items))
    assert outcomes(reply) == [
        {"resting": {"oid": 1}},
        {"filled": {"oid": 2, **details}},
        *[dict(item, oid=i) for i, item in enumerate(items[2:], 3)],
    ]
    assert len(http.calls) == 2


@pytest.mark.parametrize("timeout", [None, 2.5])
def test_timeout_is_passed_through(http, timeout):
    http.reply(META, {"BTC": "50000"}, envelope("order", order()), [opened()], envelope("cancel", {"success": True}))
    options = {} if timeout is None else {"timeout": timeout}
    ex = Exchange(WALLET, constants.TESTNET_API_URL, account_address=OWNER, **options)
    ex.info.all_mids()
    ex.order("BTC", True, 0.001, 49000, GTC)
    ex.cancel("BTC", 1)
    assert http.timeouts == [timeout] * 5


def test_signer_and_vault_cannot_be_silently_reassigned(exchange, http):
    with pytest.raises(AttributeError):
        exchange.wallet = Account().from_key("0x" + "4" * 64)
    with pytest.raises(AttributeError):
        exchange.vault_address = OWNER
    assert exchange.wallet is WALLET and exchange.vault_address is None
    http.reply(envelope("order", order()))
    exchange.order("BTC", True, 0.001, 49000, GTC)
    payload = http.calls[-1][1]
    assert payload["signature"] == signing.sign_action(WALLET, payload["action"], payload["nonce"], None, False)


def test_order_and_info_timeouts_are_independent(http):
    http.reply(
        META,
        envelope("order", order()),
        {"BTC": "50000"},
        {"assetPositions": []},
        {"spotPairs": {}, "assets": {}},
        [opened()],
        envelope("cancel", {"success": True}),
    )
    ex = Exchange(WALLET, constants.TESTNET_API_URL, account_address=OWNER, timeout=5)
    ex.timeout = 2
    ex.info.timeout = 3
    ex.order("BTC", True, 0.001, 49000, GTC)
    ex.info.all_mids()
    ex.info.user_state(OWNER)
    with pytest.raises(KeyError):
        ex.info.name_to_asset("@99")
    ex.info.timeout = None
    ex.cancel("BTC", 1)
    assert http.timeouts == [5, 2, 3, 3, 3, None, 2]


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize(
    "failure, error",
    [
        (requests.Timeout(), requests.Timeout),
        (requests.ConnectionError(), requests.ConnectionError),
        ((429, {"error": "Slow down"}), ClientError),
        ((503, {}), ServerError),
        ((307, {}), ServerError),
    ],
)
def test_submit_once_and_propagate_errors(exchange, http, cancel, failure, error):
    if cancel:
        http.reply([opened()])
    http.reply(failure)
    with pytest.raises(error):
        if cancel:
            exchange.cancel("BTC", 1)
        else:
            exchange.bulk_orders([ORDER])
    assert [body.get("type", "write") for _, body, _ in http.calls[1:]] == (
        ["openOrders", "write"] if cancel else ["write"]
    )


@pytest.mark.parametrize(
    "reply",
    [
        envelope("order"),
        envelope("order", {"status": "accepted"}),
        envelope("order", order(status="filled")),
        envelope("order", order(status="filled", totalSz="1", avgPx=123)),
        envelope("order", order(status="filled", totalSz=1)),
        envelope("order", order(status=None)),
        envelope("order", order(status="rejected")),
        {},
    ],
)
def test_malformed_order_is_an_error(exchange, http, reply):
    http.reply(reply)
    with pytest.raises(ServerError):
        exchange.bulk_orders([ORDER])
    assert len(http.calls) == 2


@pytest.mark.parametrize("item", [{}, {"success": False}, {"pending": True}, {"success": True, "error": "invalid"}])
def test_malformed_cancel_is_an_error(exchange, http, item):
    http.reply([opened()], envelope("cancel", item))
    with pytest.raises(ServerError):
        exchange.cancel("BTC", 1)
    assert len(http.calls) == 3


def test_same_symbol_spot_and_perp(exchange, http):
    spot = opened(2, asset="00010001")
    http.reply(
        [spot, opened()],
        [{"order": spot}, {"order": opened()}],
        [dict(row, orderId=row["oid"]) for row in [spot, opened()]],
    )
    assert [o["oid"] for o in exchange.info.open_orders(OWNER)] == [1]
    assert [o["order"]["oid"] for o in exchange.info.historical_orders(OWNER)] == [1]
    assert [f["oid"] for f in exchange.info.user_fills(OWNER)] == [1]


def test_mixed_cancel_one_open_read_and_ordered_outcomes(exchange, http):
    http.reply(
        [opened(), opened(2), opened(3, "ETH", ETH), opened(4)],
        envelope("cancel", {"success": True}, {"pending": {"cloid": wire_oid(3)}}, {"error": "Failed"}),
    )
    reply = exchange.bulk_cancel([{"coin": "ETH" if i in (1, 3) else "BTC", "oid": i} for i in range(1, 6)])
    assert [body.get("type", "write") for _, body, _ in http.calls] == [
        "perpMeta",
        "openOrders",
        "write",
    ]
    assert http.calls[2][1]["action"]["cancels"] == [
        {"a": BTC, "o": wire_oid(2)},
        {"a": ETH, "o": wire_oid(3)},
        {"a": BTC, "o": wire_oid(4)},
    ]
    statuses = outcomes(reply)
    assert "error" in statuses[0]
    assert statuses[1:4] == ["success", {"pending": {"oid": 3, "cloid": wire_oid(3)}}, {"error": "Failed"}]
    assert statuses[4] == {"error": "Cancel not sent. No matching open order.", "oid": 5}


@pytest.mark.parametrize(
    "failure,error", [((401, {}), ClientError), ((503, {}), ServerError), (requests.Timeout(), requests.Timeout)]
)
def test_cancel_needs_live_preflight(exchange, http, failure, error):
    http.reply(failure)
    with pytest.raises(error):
        exchange.cancel("BTC", 1)
    assert [body["type"] for _, body, _ in http.calls] == ["perpMeta", "openOrders"]


def test_fill_racing_cancel_is_only_read_on_request(exchange, http):
    fill = {"coin": "BTC", "marketAssetId": BTC, "orderId": wire_oid(1), "sz": "0.001"}
    http.reply([opened()], requests.Timeout())
    with pytest.raises(requests.Timeout):
        exchange.cancel("BTC", 1)
    assert len(http.calls) == 3
    http.reply([], [fill])
    assert not exchange.info.open_orders(OWNER)
    assert exchange.info.user_fills(OWNER) == [dict(fill, oid=1)]


def test_oversized_cancel_is_rejected_before_reading_items(exchange, http):
    with pytest.raises(ValueError, match="256"):
        exchange.bulk_cancel([{}] * 257)
    assert len(http.calls) == 1


def test_cancel_uses_original_market_and_id_across_requests(exchange, http):
    selection = [{"coin": "BTC", "oid": 1}, {"coin": "ETH", "oid": 2}]

    def reuse_requests(url, **kwargs):
        if kwargs["json"].get("type") == "openOrders":
            selection[0]["oid"] = 3
        else:
            assert kwargs["json"]["action"]["cancels"] == [{"a": ETH, "o": wire_oid(2)}]
            selection[1]["oid"] = 4
        return http.post(url, **kwargs)

    http.reply(
        [opened(1, "ETH", ETH), opened(2, "ETH", ETH), opened(3)],
        envelope("cancel", {"pending": {"cloid": wire_oid(2)}}),
    )
    with patch.object(requests.Session, "post", side_effect=reuse_requests):
        results = outcomes(exchange.bulk_cancel(selection))
    assert "error" in results[0]
    assert results[1]["pending"]["oid"] == 2


def test_missing_order_never_sends_cancel(exchange, http):
    http.reply([])
    item = outcomes(exchange.cancel("BTC", 1))[0]
    assert "error" in item and len(http.calls) == 2


def test_market_open_close_and_explicit_ioc(exchange, http):
    filled = envelope("order", order(status="filled", totalSz="0.001", avgPx="50000"))
    http.reply(
        {"leverage": {"type": "cross", "value": 5}, "markPx": "49000"},
        {"BTC": "50000.4"},
        filled,
        {"assetPositions": [{"position": {"coin": "BTC", "szi": "0.001"}}]},
        {"BTC": "50000.4"},
        filled,
        filled,
        {"assetPositions": []},
    )
    exchange.market_open("BTC", True, 0.001)
    exchange.market_close(coin="BTC")
    exchange.order("BTC", True, 0.001, 49000, {"limit": {"tif": "Ioc"}})
    assert exchange.market_close("BTC") is None
    wires = [body["action"]["orders"][0] for _, body, _ in http.calls if "action" in body]
    assert [(w["b"], w["p"], w["s"], w["r"], w["t"]["limit"]["tif"]) for w in wires] == [
        (True, "54000", "0.001", False, "FrontendMarket"),
        (False, "46001", "0.001", True, "FrontendMarket"),
        (True, "49000", "0.001", False, "Ioc"),
    ]
    assert http.calls[1][1] == {"type": "activeAssetData", "user": OWNER, "coin": "BTC"}


@pytest.mark.parametrize(
    "is_buy,px,mark,limit",
    [
        (True, 2000, "2000", "2010"),
        (False, 2000, "2000", "1990"),
        # The slippage limit itself must round inward even when the mark bound is looser.
        (True, 2000.55, "2000.55", "2010.5"),
        (False, 2000.55, "2000.55", "1990.6"),
        # A mid away from the mark is held at the node's 1% entry bound, rounded toward the mark.
        (True, 2030, "2000.57", "2020.5"),
        (False, 1960, "2000.57", "1980.6"),
    ],
)
def test_isolated_entry_defaults_to_half_a_percent_within_the_mark_bound(exchange, http, is_buy, px, mark, limit):
    http.reply(
        {"leverage": {"type": "isolated", "value": 3, "rawUsd": "0"}, "markPx": mark}, envelope("order", order())
    )
    exchange.market_open("ETH", is_buy, 0.01, px=px)
    assert http.calls[-2][1] == {"type": "activeAssetData", "user": OWNER, "coin": "ETH"}
    assert http.calls[-1][1]["action"]["orders"][0]["p"] == limit


@pytest.mark.parametrize(
    "is_buy,px", [(False, -1), (True, float("inf")), (False, float("-inf")), (True, 0), (False, float("nan"))]
)
def test_invalid_reference_never_becomes_a_mark_bound(exchange, http, is_buy, px):
    http.reply({"leverage": {"type": "isolated"}, "markPx": "2000"})
    with pytest.raises(ValueError, match="price"):
        exchange.market_open("ETH", is_buy, 0.01, px=px)
    assert [body["type"] for _, body, _ in http.calls] == ["perpMeta", "activeAssetData"]


@pytest.mark.parametrize("mark", [None, "0", "-1", "NaN", "Infinity", "invalid"])
def test_unusable_mark_prevents_default_entry(exchange, http, mark):
    http.reply({"leverage": {"type": "isolated"}, "markPx": mark})
    with pytest.raises(ValueError, match="price"):
        exchange.market_open("ETH", True, 0.01, px=2000)
    assert len(http.calls) == 2


def test_native_entry_uses_selected_mode_and_public_mid(exchange, http):
    http.reply(
        {"executionMode": {"selected": "isolated"}, "leverage": {"type": "cross"}, "markPx": "2000"},
        {"ETH": "2005"},
        envelope("order", order()),
    )
    exchange.market_open("ETH", True, 0.01)
    assert http.calls[-1][1]["action"]["orders"][0]["p"] == "2015"


@pytest.mark.parametrize("slippage", [-0.01, float("nan"), float("inf")])
def test_invalid_slippage_cannot_reach_submission(exchange, http, slippage):
    with pytest.raises(ValueError, match="slippage"):
        exchange.market_open("ETH", True, 0.01, px=2000, slippage=slippage)
    assert len(http.calls) == 1


@pytest.mark.parametrize(
    "is_buy,px,limit",
    [
        (True, 100006.75, "100006"),
        (False, 100006.75, "100007"),
        (True, 12.349, "12.34"),
        (False, 12.341, "12.35"),
    ],
)
def test_zero_slippage_rounds_inward_on_the_market_grid(exchange, http, is_buy, px, limit):
    http.reply(envelope("order", order()))
    exchange.market_open("ETH", is_buy, 1, px=px, slippage=0)
    assert http.calls[-1][1]["action"]["orders"][0]["p"] == limit


def test_sub_tick_buy_cannot_be_sent_as_zero(exchange, http):
    with pytest.raises(ValueError, match="price"):
        exchange.market_open("ETH", True, 1, px=0.009, slippage=0)
    assert len(http.calls) == 1


@pytest.mark.parametrize(
    "mode,is_buy,px,limit",
    [
        ("isolated", True, None, "2010"),
        ("cross", False, None, "1990"),
        ("cross", True, 2005, "2015"),
        ("isolated", False, 1960, "1980"),
    ],
)
def test_builder_entry_defaults_use_mark_without_public_mid(http, mode, is_buy, px, limit):
    coin = "idx:IDX0"
    builder = {"assetId": IDX, "venueName": coin, "marketConfig": {"szDecimals": 3}}
    http.reply(
        {"perpMarkets": {IDX: builder}},
        {"leverage": {"type": mode}, "markPx": "2000"},
        envelope("order", order()),
    )
    ex = Exchange(WALLET, constants.TESTNET_API_URL, account_address=OWNER, perp_dexs=["idx"])
    ex.market_open(coin, is_buy, 0.01, px=px)
    assert http.calls[1][1] == {"type": "activeAssetData", "user": OWNER, "coin": coin}
    wire = http.calls[2][1]["action"]["orders"][0]
    assert (wire["a"], wire["p"]) == (IDX, limit)


def test_builder_explicit_slippage_uses_dex_mid_without_mark_cap(http):
    coin = "idx:IDX0"
    builder = {"assetId": IDX, "venueName": coin, "marketConfig": {"szDecimals": 3}}
    http.reply({"perpMarkets": {IDX: builder}}, {coin: "2012"}, envelope("order", order()))
    ex = Exchange(WALLET, constants.TESTNET_API_URL, account_address=OWNER, perp_dexs=["idx"])
    ex.market_open(coin, True, 0.01, slippage=0.05)
    assert http.calls[1][1] == {"type": "allMids", "dex": "idx"}
    assert http.calls[2][1]["action"]["orders"][0]["p"] == "2112.6"


def test_explicit_slippage_and_spot_entries_skip_the_margin_mode_read(exchange, http):
    pair = "00030000"
    http.reply(
        envelope("order", order()),
        {
            "spotPairs": {pair: {"pairId": pair, "name": "PURR/USDC", "tokens": ["base", "quote"]}},
            "assets": {"base": {"symbol": "PURR", "szDecimals": 0}, "quote": {"symbol": "USDC"}},
        },
        envelope("order", order(2)),
    )
    exchange.market_open("ETH", True, 0.01, px=2000, slippage=0.03)
    exchange.market_open("PURR/USDC", True, 5, px=4.5)
    assert [body["type"] for _, body, _ in http.calls[1:] if "type" in body] == ["spotMeta"]
    assert [body["action"]["orders"][0]["p"] for _, body, _ in http.calls if "action" in body] == ["2060", "4.86"]


def test_close_on_unselected_dex_only_resolves_market_for_a_position(exchange, http):
    coin = "idx:IDX0"
    http.reply(
        {"assetPositions": [{"position": {"coin": "BTC", "szi": "0.1"}}]},
        {"assetPositions": [{"position": {"coin": coin, "szi": "0.05"}}]},
    )
    assert exchange.market_close(coin, px=2000) is None
    with pytest.raises(KeyError, match=coin):
        exchange.market_close(coin, px=2000)
    assert [body["type"] for _, body, _ in http.calls[1:]] == ["account", "account"]


@pytest.mark.parametrize("szi,is_buy", [("2.5", False), ("-2.5", True)])
def test_zero_close_size_is_not_a_full_close(exchange, http, szi, is_buy):
    http.reply({"assetPositions": [{"position": {"coin": "BTC", "szi": szi}}]}, envelope("order", order()))
    with pytest.raises(ValueError, match="close size"):
        exchange.market_close("BTC", sz=0.0, px=50000)
    exchange.market_close("BTC", sz=None, px=50000)
    wire = http.calls[-1][1]["action"]["orders"][0]
    assert (wire["b"], wire["s"], wire["r"]) == (is_buy, "2.5", True)


@pytest.mark.parametrize("sz", [True, False, -1, float("nan"), float("inf"), Decimal("-0")])
def test_invalid_close_size_stops_before_account_read(exchange, http, sz):
    with pytest.raises(ValueError, match="close size"):
        exchange.market_close("BTC", sz=sz)
    assert [body["type"] for _, body, _ in http.calls] == ["perpMeta"]


def test_short_partial_close_and_explicit_price(exchange, http):
    position = {"assetPositions": [{"position": {"coin": "BTC", "szi": "-0.01"}}]}
    http.reply(position, envelope("order", order()))
    exchange.market_close("BTC", 0.001, px=50000, slippage=0)
    wire = http.calls[-1][1]["action"]["orders"][0]
    assert wire["b"] and wire["r"] and wire["s"] == "0.001" and wire["p"] == "50000"


def test_confirmed_fill_without_average_preserves_armed_child(exchange, http):
    trigger = {"trigger": {"isMarket": True, "triggerPx": 45000, "tpsl": "sl"}}
    parent = dict(ORDER, sz=1)
    child = dict(parent, is_buy=False, reduce_only=True, limit_px=44000, order_type=trigger)
    http.reply(envelope("order", order(1, "filled", totalSz="1"), order(2, "pending_trigger")))
    reply = exchange.bulk_orders([parent, child], grouping="normalTpsl")
    filled, armed = outcomes(reply)
    assert filled == {"oid": 1, "status": "filled", "totalSz": "1"}
    assert armed["resting"]["oid"] == 2
    assert len(http.calls) == 2


def test_batch_limits_inclusive(exchange, http):
    http.reply(envelope("order", *[order(i) for i in range(20)]))
    assert len(outcomes(exchange.bulk_orders([ORDER] * 20))) == 20
    http.reply([opened(i) for i in range(256)], envelope("cancel", *[{"success": True}] * 256))
    items = outcomes(exchange.bulk_cancel([{"coin": "BTC", "oid": i} for i in range(256)]))
    assert items == ["success"] * 256


@pytest.mark.parametrize(
    "invalid, error",
    [
        ({"sz": -0.001}, ValueError),
        ({"sz": True}, ValueError),
        ({"sz": 0.001000001}, ValueError),
        ({"limit_px": 49000.000000001}, ValueError),
        ({"coin": "UNKNOWN"}, KeyError),
    ],
)
def test_invalid_replacement_stops_entire_batch_before_open_orders_read(exchange, http, invalid, error):
    with pytest.raises(error):
        exchange.bulk_modify_orders_new([{"oid": 1, "order": dict(ORDER, **invalid)}, {"oid": 2, "order": ORDER}])
    assert [body["type"] for _, body, _ in http.calls] == ["perpMeta"]


def test_zero_size_replacement_does_not_block_valid_modification(exchange, http):
    rejection = {"error": "New size must be positive and finite"}
    http.reply(
        [dict(opened(oid), side="B", sz="0.002") for oid in (1, 2)],
        envelope("batchModify", rejection, {"resting": {"oid": wire_oid(3)}}),
    )
    reply = exchange.bulk_modify_orders_new([{"oid": 1, "order": dict(ORDER, sz=0)}, {"oid": 2, "order": ORDER}])

    assert [body.get("type", "write") for _, body, _ in http.calls[1:]] == ["openOrders", "write"]
    action = http.calls[-1][1]["action"]
    assert action["type"] == "batchModify"
    assert [(m["oid"], m["order"]["s"]) for m in action["modifies"]] == [(wire_oid(1), "0"), (wire_oid(2), "0.001")]
    assert outcomes(reply) == [rejection, {"resting": {"oid": 3}}]


def test_modify_validates_side_market_and_remaining_size(exchange, http):
    http.reply(
        [{**opened(), "side": "B", "sz": "0.00050"}], envelope("batchModify", {"resting": {"oid": wire_oid(MAX_ID)}})
    )
    reply = exchange.bulk_modify_orders_new(
        [
            {"oid": 1, "order": dict(ORDER, is_buy=False)},
            {"oid": 1, "order": ORDER},
            {"oid": 1, "order": dict(ORDER, coin="ETH")},
            {"oid": 2, "order": ORDER},
        ]
    )
    a, b, c, d = outcomes(reply)
    assert b == {"resting": {"oid": MAX_ID}}
    assert all("error" in i for i in [a, c, d])
    assert [body.get("type", "write") for _, body, _ in http.calls[1:]] == ["openOrders", "write"]
    assert http.calls[-1][1]["action"] == {
        "type": "batchModify",
        "modifies": [
            {
                "oid": wire_oid(1),
                "order": {
                    "p": "49000",
                    "s": "0.001",
                    "r": False,
                    "t": GTC,
                    "replacement": {"version": 1, "expectedRemainingSz": "0.0005"},
                },
            }
        ],
    }


@pytest.mark.parametrize("status", ["pending", "unknown", "error"])
def test_modify_uncertain_or_rejected(exchange, http, status):
    node_item: dict[str, Any] = {status: {"cloid": wire_oid(1)}} if status != "error" else {"error": "already filled"}
    http.reply([{**opened(), "side": "B", "sz": "0.001"}], envelope("batchModify", node_item))
    item = outcomes(exchange.modify_order(1, "BTC", True, 0.001, 48000, GTC))[0]
    expected: dict[str, Any] = node_item if status == "error" else {status: {"cloid": wire_oid(1), "oid": 1}}
    assert item == expected
    assert len(http.calls) == 3


def test_modify_rejects_cloid_and_propagates_read_error(exchange, http):
    with pytest.raises(NotImplementedError):
        exchange.modify_order(Cloid.from_int(1), "BTC", True, 0.002, 48000, GTC)
    with pytest.raises(NotImplementedError):
        exchange.modify_order(1, "BTC", True, 0.002, 48000, GTC, cloid=Cloid.from_int(1))
    assert len(http.calls) == 1
    http.reply(requests.Timeout())
    with pytest.raises(requests.Timeout):
        exchange.modify_order(1, "BTC", True, 0.002, 48000, GTC)
    assert len(http.calls) == 2


@pytest.mark.parametrize("amount", [True, False])
def test_boolean_margin_never_submits(exchange, http, amount):
    with pytest.raises(ValueError):
        exchange.update_isolated_margin(amount, "BTC")
    assert len(http.calls) == 1


def test_false_cannot_track_position_size(exchange, http):
    trigger = {"trigger": {"isMarket": True, "triggerPx": 45000, "tpsl": "sl"}}
    child = dict(ORDER, is_buy=False, reduce_only=True, sz=False, order_type=trigger)
    with pytest.raises(ValueError):
        exchange.bulk_orders([child], grouping="positionTpsl")
    assert len(http.calls) == 1


def test_trigger_groups(exchange, http):
    trigger = {"trigger": {"isMarket": True, "triggerPx": 45000, "tpsl": "sl"}}
    child = dict(ORDER, is_buy=False, reduce_only=True, limit_px=44000, order_type=trigger)
    http.reply(
        envelope("order", order(), order(2, "pending_parent_fill")), envelope("order", order(3, "pending_trigger"))
    )
    reply = exchange.bulk_orders([ORDER, child], grouping="normalTpsl")
    assert outcomes(reply) == [{"resting": {"oid": 1}}, "waitingForFill"]
    assert http.calls[-1][1]["action"]["grouping"] == "normalTpsl"
    result = exchange.bulk_orders([dict(child, sz=0)], grouping="positionTpsl")
    assert outcomes(result) == [{"oid": 3, "status": "pending_trigger", "resting": {"oid": 3}}]
    signed = http.calls[-1][1]["action"]
    assert signed["grouping"] == "positionTpsl"
    assert signed["orders"][0] == {
        "a": BTC,
        "s": "0",
        "b": False,
        "r": True,
        "p": "44000",
        "t": {"trigger": {"isMarket": True, "triggerPx": "45000", "tpsl": "sl"}},
    }
    with pytest.raises(ValueError):
        exchange.bulk_orders([dict(child, sz=0)])


def test_approve_saved_agent_address(exchange, http):
    agent = Account().create()
    with pytest.raises(ValueError, match="owner"):
        exchange.approve_agent_address(agent.address, "bot")
    http.reply(META, {"success": True})
    owner = Exchange(WALLET, constants.TESTNET_API_URL)
    reply = owner.approve_agent_address(agent.address, " bot ")
    assert reply == {"status": "ok", "response": {"type": "default"}}
    payload = http.calls[-1][1]
    assert payload["action"]["agentAddress"] == agent.address.lower()
    assert payload["action"]["agentName"] == "bot"
    assert payload["signature"] == signing.sign_agent(WALLET, payload["action"], False)
    assert bytes(agent.key).hex() not in str(payload)


def test_approval_timeout_preserves_saved_agent_identity(http):
    http.reply(META, requests.Timeout())
    owner = Exchange(WALLET, constants.TESTNET_API_URL)
    agent = Account().create()
    with pytest.raises(requests.Timeout):
        owner.approve_agent_address(agent.address.lower())
    assert len(http.calls) == 2
    action = http.calls[-1][1]["action"]
    assert action["agentAddress"] == Account().from_key(agent.key).address.lower()
    assert action["agentName"] == ""


@pytest.mark.parametrize(
    "address", ["0x" + "0" * 40, WALLET.address, "0x1234", "0x" + "a" * 64, "a" * 40, "0x" + "a" * 39 + "A"]
)
def test_invalid_agent_address_never_submits(http, address):
    http.reply(META)
    owner = Exchange(WALLET, constants.TESTNET_API_URL)
    with pytest.raises(ValueError) as exc:
        owner.approve_agent_address(address)
    assert address not in str(exc.value)
    assert len(http.calls) == 1


def test_agent_approval_is_owner_signed(exchange, http):
    with pytest.raises(ValueError, match="owner"):
        exchange.approve_agent("bot")
    http.reply(META, {"success": True})
    ex = Exchange(WALLET, constants.MAINNET_API_URL)
    reply, key = ex.approve_agent("bot")
    assert reply == {"status": "ok", "response": {"type": "default"}}
    url, payload, _ = http.calls[-1]
    assert url == constants.MAINNET_API_URL + "/exchange"
    assert payload["action"]["agentAddress"] == Account().from_key(key).address.lower()
    assert payload["action"]["agentName"] == "bot"
    assert payload["action"]["hyperliquidChain"] == "Mainnet"
    assert payload["signature"] == signing.sign_agent(WALLET, payload["action"], True)
    assert key not in str(payload)


def test_account_updates(exchange, http):
    ok = {"status": "ok", "response": {"type": "default"}}
    http.reply(ok, {"status": "err", "response": "no isolated position"}, {"success": False, "message": "invalid code"})
    assert exchange.update_leverage(3, "ETH", False) == ok
    assert http.calls[-1][1]["action"] == {"type": "updateLeverage", "asset": 1, "isCross": False, "leverage": 3}
    assert exchange.update_isolated_margin(-1.234567, "BTC")["status"] == "err"
    assert http.calls[-1][1]["action"] == {"type": "updateIsolatedMargin", "asset": 0, "isBuy": True, "ntli": -1234567}
    with pytest.raises(ValueError):
        exchange.update_isolated_margin(0.0000008, "BTC")
    assert exchange.set_referrer("ABC") == {"status": "err", "response": "invalid code"}


def test_pending_account_updates_keep_operation_id(exchange, http):
    pending = {"status": "ok", "response": {"type": "pending", "data": {"operationId": "op-1", "extra": 1}}}
    http.reply(pending, pending)
    assert exchange.update_leverage(3, "ETH") == pending
    assert exchange.update_isolated_margin(1.5, "BTC") == pending


@pytest.mark.parametrize("method", ["update_isolated_margin", "update_leverage"])
@pytest.mark.parametrize(
    "reply",
    [
        None,
        {"status": "ok"},
        {"status": "ok", "response": "default"},
        {"status": "ok", "response": {"type": "unknown"}},
        {"status": "ok", "response": {"type": "pending"}},
        {"status": "ok", "response": {"type": "pending", "data": {"operationId": 1}}},
        {"status": "ok", "response": {"type": "pending", "data": {"operationId": " "}}},
        {"status": "err", "response": {"type": "default"}},
    ],
)
def test_malformed_account_update_is_uncertain(exchange, http, method, reply):
    http.reply(reply)
    with pytest.raises(ServerError, match="Outcome unknown"):
        getattr(exchange, method)(3, "BTC")


def test_scoped_reads_and_frontend_children(exchange, http):
    info = exchange.info
    http.reply(
        [dict(opened(3), parentOrderId=wire_oid(1)), dict(opened(2), parentOrderId=wire_oid(1)), opened()],
        [{"coin": "BTC", "orderId": wire_oid(MAX_ID), "marketAssetId": BTC, "time": 100}],
        [],
        [],
        [{"agentName": "bot", "agentAddress": WALLET.address, "expiresAt": 1234}],
        {"role": "user"},
        {"balances": []},
        [],
        {"cumVlm": "1"},
        {"isAuthorized": True, "relationship": None},
    )
    rows = info.frontend_open_orders(OWNER)
    assert [row["oid"] for row in rows] == [3, 2, 1]
    assert rows[2]["children"] == rows[:2]
    assert rows[0]["children"] == rows[1]["children"] == []
    assert info.user_fills_by_time(OWNER, 50, 150, True)[0]["oid"] == MAX_ID
    assert http.calls[-1][1] == {
        "type": "userFillsByTime",
        "user": OWNER,
        "startTime": 50,
        "endTime": 150,
        "aggregateByTime": True,
    }
    assert info.user_funding_history(OWNER, 1) == []
    assert http.calls[-1][1] == {"type": "userFundings", "user": OWNER, "startTime": 1}
    assert info.user_non_funding_ledger_updates(OWNER, 1, 2) == []
    assert http.calls[-1][1] == {"type": "userNonFundingLedgerUpdates", "user": OWNER, "startTime": 1, "endTime": 2}
    assert info.extra_agents(OWNER) == [{"name": "bot", "address": WALLET.address, "validUntil": 1234}]
    assert info.user_role(OWNER) == {"role": "user"}
    assert info.spot_user_state(OWNER) == {"balances": []}
    assert info.portfolio(OWNER) == []
    assert info.query_referral_state(OWNER) == {"cumVlm": "1", "hasAccess": True}
    assert [body["type"] for _, body, _ in http.calls[-2:]] == ["referrals", "checkAccess"]


@pytest.fixture(name="internal_spot_fill")
def internal_spot_fill_fixture():
    # A seller can have a real Notional order and match but no venue trade ID.
    fill: Fill = {
        "coin": "@69",
        "oid": 7,
        "executionSource": "internal",
        "matchId": "0x" + "a" * 64,
        "counterparty": "0x" + "b" * 40,
        "originatingOrderId": wire_oid(7),
        "px": "4",
        "sz": "2",
        "side": "A",
        "time": 1000,
        "startPosition": "2",
        "dir": "Sell",
        "closedPnl": "0",
        "crossed": False,
        "fee": "0.004",
        "feeToken": "USDC",
    }
    raw = dict(fill, coin="BTC", orderId=wire_oid(7), marketAssetId="00030045")
    del raw["oid"]
    return raw, dict(fill, orderId=wire_oid(7), marketAssetId="00030045")


def test_internal_spot_order_preserves_match_identity(exchange, http, internal_spot_fill):
    raw, _ = internal_spot_fill
    receipt = {field: raw[field] for field in ("executionSource", "matchId", "counterparty")}
    http.reply(
        {
            "spotPairs": {"00030045": {"pairId": "00030045", "name": "BTC/USDC", "tokens": ["base", "quote"]}},
            "assets": {"base": {"symbol": "UBTC", "szDecimals": 5}, "quote": {"symbol": "USDC"}},
        },
        envelope("order", order(7, "filled", totalSz="2", avgPx="4", **receipt)),
    )
    reply = exchange.market_open("BTC/USDC", False, 2, px=4)
    assert outcomes(reply) == [{"filled": {"oid": 7, "totalSz": "2", "avgPx": "4", **receipt}}]


def test_internal_spot_fill_preserves_match_identity(exchange, http, internal_spot_fill):
    raw, expected = internal_spot_fill
    http.reply([raw], [raw])
    info = exchange.info
    assert info.user_fills(OWNER) == info.user_fills_by_time(OWNER, 0) == [expected]


def test_account_fills_include_closures_and_unselected_dex(exchange, http):
    info = exchange.info
    http.reply(FILLS, FILLS)
    for rows in [info.user_fills(OWNER), info.user_fills_by_time(OWNER, 100)]:
        assert [row["oid"] for row in rows] == [MAX_ID, int(CLOSURE, 16), 3]
        assert rows[1]["orderId"] == CLOSURE and rows[1]["forcedClosureType"] == "adl"
        assert rows[2]["coin"] == "idx:IDX0"
    with pytest.raises(ValueError, match="128-bit"):
        exchange.cancel("BTC", int(CLOSURE, 16))
    with pytest.raises(ValueError, match="128-bit"):
        exchange.modify_order(int(CLOSURE, 16), "BTC", True, 0.001, 49000, GTC)
    http.reply([dict(opened(), oid=CLOSURE)])
    with pytest.raises(ValueError, match="order ID"):
        info.open_orders(OWNER)
    assert all(url.endswith("/info") for url, _, _ in http.calls)


@pytest.mark.parametrize("visible", [0, 1999])
def test_fill_page_uses_unfiltered_count_and_boundary(exchange, http, visible):
    foreign = {"orderId": wire_oid(1), "coin": "other", "marketAssetId": "1001" + "0" * 64, "time": 2000}
    rows = [dict(FILLS[0], time=i, tid=i) for i in range(1, visible + 1)]
    rows.extend(dict(foreign, time=i, tid=i) for i in range(visible + 1, 2001))
    http.reply(rows, [rows[-1], dict(FILLS[0], time=2001, tid=2001)])
    page = exchange.info.user_fills_by_time_page(OWNER, 1, 2001)
    assert len(page.fills) == visible and page.raw_count == 2000
    assert page.at_limit and page.last_time == 2000
    more = exchange.info.user_fills_by_time_page(OWNER, page.last_time, 2001)
    assert not more.at_limit and more.raw_count == 2
    assert [row["tid"] for row in more.fills] == [2001]
    assert [body["startTime"] for _, body, _ in http.calls[1:]] == [1, 2000]


@pytest.mark.parametrize("time", [None, True, "42", 40, 2001, 2**53])
def test_invalid_fill_time_cannot_advance_page(exchange, http, time):
    http.reply([dict(FILLS[0], time=time)] * 2000)
    page = exchange.info.user_fills_by_time_page(OWNER, 41, 2000)
    assert page.at_limit and page.last_time is None


def test_empty_fill_page_has_no_boundary(exchange, http):
    http.reply([])
    page = exchange.info.user_fills_by_time_page(OWNER, 0)
    assert page.fills == [] and page.raw_count == 0
    assert page.last_time is None and not page.at_limit


def test_history_and_dex_filters_are_independent_of_trading(exchange, http):
    rows = [opened(), opened(2, "idx:IDX0", IDX)]
    http.reply(
        [{"order": row} for row in rows],
        rows,
        rows,
        {"assetPositions": [{"position": {"coin": row["coin"]}} for row in rows]},
    )
    info = exchange.info
    assert [row["order"]["oid"] for row in info.historical_orders(OWNER)] == [1, 2]
    assert [row["oid"] for row in info.open_orders(OWNER)] == [1]
    assert [row["oid"] for row in info.open_orders(OWNER, "idx")] == [2]
    assert info.user_state(OWNER, "idx")["assetPositions"] == [{"position": {"coin": "idx:IDX0"}}]
    with pytest.raises(KeyError, match="idx:IDX0"):
        exchange.order("idx:IDX0", True, 0.05, 2000, GTC)


def test_user_state_normalizes_return_on_equity_ratio(exchange, http):
    http.reply(
        {
            "assetPositions": [
                {"position": {"coin": "BTC", "returnOnEquity": "-0.04"}},
                {"position": {"coin": "ETH", "returnOnEquity": "25.00"}},
                {"position": {"coin": "SOL", "returnOnEquity": "18000.00"}},
                {"position": {"coin": "HYPE", "returnOnEquity": "-0.00"}},
                {"position": {"coin": "DOGE"}},
            ]
        }
    )
    positions = [row["position"] for row in exchange.info.user_state(OWNER)["assetPositions"]]
    assert positions == [
        {"coin": "BTC", "returnOnEquity": "-0.0004"},
        {"coin": "ETH", "returnOnEquity": "0.25"},
        {"coin": "SOL", "returnOnEquity": "180"},
        {"coin": "HYPE", "returnOnEquity": "0"},
        {"coin": "DOGE"},
    ]


def test_funding_history_rates_and_signed_amounts(exchange, http):
    http.reply(
        [{"delta": {"coin": "BTC", "rate": "0.0001", "usdc": "-2.5"}}, {"delta": {"coin": "ETH", "usdc": "1.2"}}]
    )
    debit, credit = exchange.info.user_funding_history(OWNER, 1)
    assert debit["delta"]["fundingRate"] == debit["delta"]["rate"] == "0.0001"
    assert debit["delta"]["usdc"] == "-2.5"
    assert credit["delta"] == {"coin": "ETH", "usdc": "1.2"}


def test_public_agent_role_uses_notional_without_credentials(exchange, http):
    agent = {"role": "agent", "data": {"user": OWNER}}
    public = Info(constants.HL_TESTNET, True, {"universe": []}, {"tokens": [], "universe": []})
    for info in [public, exchange.info]:
        http.reply(agent)
        assert info.user_role(WALLET.address) == agent
        assert http.calls[-1] == (
            constants.TESTNET_API_URL + "/info",
            {"type": "userRole", "user": WALLET.address},
            None,
        )
        with pytest.raises(ValueError):
            info.user_fills(WALLET.address)


@pytest.mark.parametrize(
    "side,condition,kind,label,direction",
    [
        ("A", "sl", "stop_market", "Stop Market", "below"),
        ("B", "sl", "stop_limit", "Stop Limit", "above"),
        ("A", "tp", "stop_limit", "Take Profit Limit", "above"),
        ("B", "tp", "stop_market", "Take Profit Market", "below"),
    ],
)
def test_frontend_labels(exchange, http, side, condition, kind, label, direction):
    http.reply(
        [
            dict(opened(), orderType="limit", isTrigger=False),
            dict(
                opened(2),
                parentOrderId=wire_oid(1),
                isTrigger=True,
                side=side,
                triggerCondition=condition,
                triggerPx="45000",
                orderType=kind,
                tif="Gtc",
            ),
        ]
    )
    parent, child = exchange.info.frontend_open_orders(OWNER)
    assert (parent["orderType"], parent["triggerCondition"]) == ("Limit", "N/A")
    assert parent["children"] == [child]
    assert (child["orderType"], child["triggerCondition"], child["tif"]) == (label, f"Price {direction} 45000", None)


def test_historical_order_labels_keep_flat_records(exchange, http):
    limit = dict(opened(), orderType="limit", isTrigger=False, children=[])
    stop = dict(
        opened(2),
        parentOrderId=wire_oid(1),
        isTrigger=True,
        orderType="stop_market",
        side="A",
        triggerCondition="sl",
        triggerPx="45000",
        tif="Gtc",
        children=[],
    )
    http.reply([{"order": row, "status": "canceled", "statusTimestamp": 101} for row in (limit, stop)])
    history = exchange.info.historical_orders(OWNER)
    assert [(item["status"], item["statusTimestamp"]) for item in history] == [("canceled", 101)] * 2
    parent, child = (item["order"] for item in history)
    assert (parent["orderType"], parent["triggerCondition"], parent["triggerPx"]) == ("Limit", "N/A", "0.0")
    assert parent["children"] == [] and child["parentOrderId"] == wire_oid(1)
    assert (child["orderType"], child["triggerCondition"], child["tif"]) == ("Stop Market", "Price below 45000", None)


@pytest.mark.parametrize(
    "condition,kind,label",
    [("sl", "market", "Stop Market"), ("tp", "market", "Take Profit Market"), ("sl", "limit", "Stop Limit")],
)
def test_fired_trigger_matches_hyperliquid_execution_fields(exchange, http, condition, kind, label):
    # Once a trigger fires, the node reports the order it became and keeps the raw condition.
    fired = dict(
        opened(),
        orderType=kind,
        isTrigger=False,
        side="A",
        triggerCondition=condition,
        triggerPx="44580",
        tif="FrontendMarket" if kind == "market" else "Gtc",
        children=[],
    )
    http.reply([{"order": fired, "status": "filled", "statusTimestamp": 101}])
    entry = exchange.info.historical_orders(OWNER)[0]
    assert entry["status"] == "filled"
    # Fields observed together on filled Stop Market, Take Profit Market and Stop Limit rows.
    row = entry["order"]
    assert (row["orderType"], row["isTrigger"], row["triggerCondition"]) == (label, False, "Triggered")
    assert (row["triggerPx"], row["tif"]) == ("0.0", "Gtc")


def test_fired_limit_remains_executable_in_frontend_open_orders(exchange, http):
    fired = dict(opened(), orderType="limit", isTrigger=False, triggerCondition="tp", triggerPx="52000", tif="Gtc")
    http.reply([fired], [fired])
    row = exchange.info.frontend_open_orders(OWNER)[0]
    assert (row["orderType"], row["isTrigger"], row["triggerCondition"]) == ("Take Profit Limit", False, "Triggered")
    assert (row["triggerPx"], row["tif"]) == ("0.0", "Gtc")
    assert exchange.info.open_orders(OWNER)[0] == dict(fired, oid=1)


@pytest.mark.parametrize("symbol", ["PURR", "PURR/USDC"])
def test_purr_name_independent_of_spot_metadata(exchange, http, symbol):
    pair = "00030000"
    rows = [opened(42, symbol, pair)]
    http.reply(
        rows,
        {
            "spotPairs": {pair: {"pairId": pair, "name": "PURR/USDC", "tokens": ["base", "quote"]}},
            "assets": {"base": {"symbol": "PURR", "szDecimals": 0}, "quote": {"symbol": "USDC"}},
        },
        rows,
        META,
        rows,
    )
    assert exchange.info.open_orders(OWNER)[0]["coin"] == "PURR/USDC"
    assert exchange.info.name_to_asset("PURR/USDC") == 10000
    assert exchange.info.open_orders(OWNER)[0]["coin"] == "PURR/USDC"
    fresh = Exchange(WALLET, constants.TESTNET_API_URL, account_address=OWNER)
    assert fresh.info.open_orders(OWNER)[0]["coin"] == "PURR/USDC"


def test_spot_pair_does_not_alias_perp(exchange, http):
    pair = "00030045"
    http.reply(
        {
            "spotPairs": {pair: {"pairId": pair, "name": "BTC/USDC", "tokens": ["base", "quote"]}},
            "assets": {"base": {"symbol": "UBTC", "szDecimals": 5}, "quote": {"symbol": "USDC"}},
        },
        envelope("order", order(4)),
        [opened(4, "BTC", pair)],
        [opened(4, "BTC", pair)],
        envelope("cancel", {"success": True}),
    )
    assert exchange.info.name_to_asset("BTC/USDC") == exchange.info.name_to_asset("UBTC/USDC") == 10069
    assert exchange.info.name_to_asset("BTC") == 0
    exchange.order("@69", True, 0.001, 12.345, GTC)
    assert http.calls[-1][1]["action"]["orders"][0]["a"] == pair
    assert "error" in outcomes(exchange.cancel("BTC", 4))[0]
    assert outcomes(exchange.cancel("BTC/USDC", 4)) == ["success"]
    assert http.calls[-1][1]["action"]["cancels"] == [{"a": pair, "o": wire_oid(4)}]
    with pytest.raises(ValueError):
        exchange.update_leverage(2, "@69")


@pytest.mark.parametrize("dexs", [["", "typo"], ["typo"], ["idx", "typo"]])
def test_exchange_rejects_each_unknown_dex(http, dexs):
    builder = {"assetId": IDX, "venueName": "idx:IDX0", "marketConfig": {"szDecimals": 3}, "isDelisted": True}
    http.reply({"perpMarkets": {**META["perpMarkets"], IDX: builder}})
    with pytest.raises(KeyError) as error:
        Exchange(WALLET, constants.TESTNET_API_URL, account_address=OWNER, perp_dexs=dexs)
    assert error.value.args == ("typo",)
    assert [body["type"] for _, body, _ in http.calls] == ["perpMeta"]


def test_empty_perp_selection_still_allows_spot_only_client(http):
    http.reply(META)
    ex = Exchange(WALLET, constants.TESTNET_API_URL, account_address=OWNER, perp_dexs=[])
    assert not ex.info.coin_to_asset


def test_public_info_rejects_unknown_dex_before_meta_request(http):
    http.reply([None, {"name": "idx"}])
    with pytest.raises(KeyError) as error:
        Info(constants.TESTNET_API_URL, True, {"universe": []}, {"tokens": [], "universe": []}, ["", "typo"])
    assert error.value.args == ("typo",)
    assert [body["type"] for _, body, _ in http.calls] == ["perpDexs"]


def test_hip3_dex_market_close(http):
    coin = "idx:IDX0"
    asset = IDX
    http.reply(
        {
            "perpMarkets": {
                **META["perpMarkets"],
                asset: {"assetId": asset, "venueName": coin, "marketConfig": {"szDecimals": 3}},
            }
        },
        {"assetPositions": [{"position": {"coin": "BTC", "szi": "0.1"}}, {"position": {"coin": coin, "szi": "-0.05"}}]},
        {coin: "2000"},
        envelope("order", order(4, "pending", submissionStatus="preparing")),
        [opened(), opened(4, coin, asset)],
    )
    ex = Exchange(WALLET, constants.TESTNET_API_URL, account_address=OWNER, perp_dexs=["", "idx"])
    assert ex.info.name_to_asset(coin) == 1980000
    assert outcomes(ex.market_close(coin))[0]["submissionStatus"] == "preparing"
    assert http.calls[-2][:2] == (constants.HL_TESTNET + "/info", {"type": "allMids", "dex": "idx"})
    wire = http.calls[-1][1]["action"]["orders"][0]
    assert (wire["a"], wire["b"], wire["s"], wire["r"]) == (asset, True, "0.05", True)
    assert [row["oid"] for row in ex.info.open_orders(OWNER, "idx")] == [4]


@pytest.mark.parametrize("authenticated", [True, False])
def test_stopped_private_socket_requires_explicit_recovery(exchange, authenticated):
    info = exchange.info
    sub = {"type": "orderUpdates", "user": OWNER}
    with patch("notional_hl.websocket_manager.websocket.WebSocketApp") as app, patch(
        "notional_hl.websocket_manager.WebsocketManager.start"
    ):
        first = info.subscribe(sub, Mock())
        ws = app.return_value
        worker = info._user_ws  # pylint: disable=protected-access
        if authenticated:
            app.call_args.kwargs["on_open"](ws)
            ack = {"channel": "authResponse", "data": {"ok": True, "kind": "user", "user": OWNER}}
            app.call_args.kwargs["on_message"](ws, json.dumps(ack))
            assert worker.ws_ready
        worker.run()
        assert not worker.ws_ready
        with pytest.raises(RuntimeError, match="disconnect_websocket"):
            info.subscribe(sub, Mock())
        with pytest.raises(RuntimeError, match="disconnect_websocket"):
            info.unsubscribe(sub, first)
        worker.on_open(ws)
        assert not worker.ws_ready
        assert info.wait_for_websocket_close(private=True, timeout=0)
        info.disconnect_websocket()
        assert info.subscribe(sub, Mock()) != first
        assert app.call_count == 2
        assert not info.wait_for_websocket_close(private=True, timeout=0)
        info.disconnect_websocket()


def test_rejected_private_auth_marks_socket_stopped(exchange):
    info = exchange.info
    sub = {"type": "orderUpdates", "user": OWNER}
    with patch("notional_hl.websocket_manager.websocket.WebSocketApp") as app, patch(
        "notional_hl.websocket_manager.WebsocketManager.start"
    ):
        sub_id = info.subscribe(sub, Mock())
        ws = app.return_value
        app.call_args.kwargs["on_open"](ws)
        app.call_args.kwargs["on_message"](
            ws, json.dumps({"channel": "authResponse", "data": {"ok": False, "kind": "user", "user": OWNER}})
        )
        assert info.wait_for_websocket_close(private=True, timeout=0)
        with pytest.raises(RuntimeError, match="disconnect_websocket"):
            info.subscribe({"type": "userFills", "user": OWNER}, Mock())
        with pytest.raises(RuntimeError, match="disconnect_websocket"):
            info.unsubscribe(sub, sub_id)
        info.disconnect_websocket()


def test_public_socket_can_restart_after_disconnect():
    with patch("notional_hl.websocket_manager.websocket.WebSocketApp") as app, patch(
        "notional_hl.websocket_manager.WebsocketManager.start"
    ):
        info = Info(meta={"universe": []}, spot_meta={"tokens": [], "universe": []})
        info.disconnect_websocket()
        info.subscribe({"type": "allMids"}, Mock())
        assert app.call_count == 2
        info.disconnect_websocket()


def test_disconnect_twice_and_explicit_skip_ws():
    with patch("notional_hl.websocket_manager.WebsocketManager.start"):
        info = Info(meta={"universe": []}, spot_meta={"tokens": [], "universe": []})
        info.disconnect_websocket()
        info.disconnect_websocket()
    skipped = Info(skip_ws=True, meta={"universe": []}, spot_meta={"tokens": [], "universe": []})
    with pytest.raises(RuntimeError, match="skip_ws"):
        skipped.disconnect_websocket()


def test_one_info_supports_both_streams(exchange):
    info = exchange.info
    public, private = Mock(), Mock()
    with patch("notional_hl.websocket_manager.websocket.WebSocketApp", side_effect=[public, private]) as app, patch(
        "notional_hl.websocket_manager.WebsocketManager.start"
    ):
        mids = {"type": "allMids"}
        first = info.subscribe(mids, Mock())
        second = info.subscribe({"type": "userFills", "user": OWNER}, Mock())
        direct_callback = Mock()
        third = info.ws_manager.subscribe(mids, direct_callback)
        assert len({first, second, third}) == 3
        venue, node = app.call_args_list
        assert venue.args[0] == "wss://api.hyperliquid-testnet.xyz/ws"
        assert node.args[0] == "wss://api.notional-testnet.xyz/ws/user"
        venue.kwargs["on_open"](public)
        node.kwargs["on_open"](private)
        assert [json.loads(call.args[0]) for call in public.send.call_args_list] == [
            {"method": "subscribe", "subscription": mids}
        ] * 2
        assert json.loads(private.send.call_args.args[0])["method"] == "auth"
        assert info.unsubscribe(mids, first)
        frame = {"channel": "allMids", "data": {"mids": {"BTC": "50000"}}}
        venue.kwargs["on_message"](public, json.dumps(frame))
        direct_callback.assert_called_once_with(frame)
        assert info.ws_manager.unsubscribe(mids, third)
        info.disconnect_websocket()
        info.disconnect_websocket()
        public.close.assert_called_once()
        private.close.assert_called_once()


def test_private_streams_authenticate_before_subscribe(exchange):
    info = exchange.info
    sub = {"type": "orderUpdates", "user": OWNER}
    callback = Mock()
    with patch("notional_hl.websocket_manager.websocket.WebSocketApp") as app, patch(
        "notional_hl.websocket_manager.UserWebsocketManager.start"
    ):
        with pytest.raises(ValueError):
            info.subscribe(dict(sub, user=WALLET.address), callback)
        with pytest.raises(NotImplementedError):
            info.subscribe({"type": "webData2", "user": OWNER}, callback)
        app.assert_not_called()
        sub_id = info.subscribe(sub, callback)
        with pytest.raises(NotImplementedError, match="multiple times"):
            info.subscribe(sub, callback)
        ws = app.return_value
        assert app.call_args.args[0] == "wss://api.notional-testnet.xyz/ws/user"
        app.call_args.kwargs["on_open"](ws)
        auth = json.loads(ws.send.call_args.args[0])
        assert auth["method"] == "auth" and auth["credential"].startswith("NotionalRead ")
        message = app.call_args.kwargs["on_message"]
        data = {
            "user": OWNER,
            "isSnapshot": True,
            "orders": [
                {"order": opened(MAX_ID), "status": "open", "statusTimestamp": 101},
                {"order": opened(3, "idx:IDX0", IDX), "status": "open", "statusTimestamp": 102},
            ],
        }
        frame = {"channel": "orderUpdates", "data": data}
        message(ws, json.dumps(frame))
        callback.assert_not_called()
        assert ws.send.call_count == 1
        ack = {"channel": "authResponse", "data": {"ok": True, "user": OWNER, "kind": "user"}}
        message(ws, json.dumps(ack))
        message(ws, json.dumps(ack))
        assert ws.send.call_count == 2
        assert json.loads(ws.send.call_args.args[0]) == {"method": "subscribe", "subscription": sub}
        message(ws, json.dumps(dict(frame, data=dict(data, user=WALLET.address))))
        callback.assert_not_called()
        message(ws, json.dumps(frame))
        callback.assert_called_once()
        with pytest.raises(NotImplementedError, match="multiple times"):
            info.subscribe(sub, callback)
        update, builder = callback.call_args.args[0]["data"]
        assert builder["order"]["coin"] == "idx:IDX0"
        assert update["order"]["oid"] == MAX_ID and update["statusTimestamp"] == 101
        assert info.unsubscribe(sub, sub_id)
        assert json.loads(ws.send.call_args.args[0]) == {"method": "unsubscribe", "subscription": sub}
        info.disconnect_websocket()
        ws.close.assert_called_once()


@pytest.mark.parametrize("auth", [{"ok": False}, {"ok": True, "user": WALLET.address, "kind": "user"}])
def test_rejected_session_never_subscribes(exchange, auth):
    with patch("notional_hl.websocket_manager.websocket.WebSocketApp") as app, patch(
        "notional_hl.websocket_manager.UserWebsocketManager.start"
    ):
        exchange.info.subscribe({"type": "userFills", "user": OWNER}, Mock())
        ws = app.return_value
        app.call_args.kwargs["on_message"](ws, json.dumps({"channel": "authResponse", "data": auth}))
        ws.send.assert_not_called()
        ws.close.assert_called_once()


@pytest.mark.parametrize("private", [True, False])
def test_callback_failure_does_not_suppress_other_subscribers(exchange, caplog, private):
    def failing_consumer(frame):
        if private:
            frame["data"]["fills"].clear()
        else:
            frame["data"]["mids"].clear()
        raise ValueError("sensitive details")

    with patch("notional_hl.websocket_manager.websocket.WebSocketApp") as app, patch(
        "notional_hl.websocket_manager.WebsocketManager.start"
    ):
        sub = {"type": "userFills", "user": OWNER} if private else {"type": "allMids"}
        first = exchange.info.subscribe(sub, failing_consumer)
        other = Mock()
        exchange.info.subscribe(sub, other)
        ws = app.return_value
        message = app.call_args.kwargs["on_message"]
        app.call_args.kwargs["on_open"](ws)
        if private:
            message(ws, json.dumps({"channel": "authResponse", "data": {"ok": True, "user": OWNER, "kind": "user"}}))
            data: dict[str, Any] = {"user": OWNER, "fills": FILLS}
        else:
            data = {"mids": {"BTC": "50000"}}
        message(ws, json.dumps({"channel": sub["type"], "data": data}))
        other.assert_called_once()
        delivered = other.call_args.args[0]["data"]
        if private:
            assert delivered["fills"][0]["oid"] == MAX_ID
        else:
            assert delivered["mids"] == {"BTC": "50000"}
        assert f"subscription {first}" in caplog.text
        assert "ValueError" in caplog.text and "failing_consumer" in caplog.text
        assert "sensitive details" not in caplog.text and OWNER not in caplog.text
        exchange.info.disconnect_websocket()


def test_stream_fill_ids_and_coin_filter(exchange, internal_spot_fill):
    with patch("notional_hl.websocket_manager.websocket.WebSocketApp") as app, patch(
        "notional_hl.websocket_manager.UserWebsocketManager.start"
    ):
        callbacks = [Mock(), Mock()]
        exchange.info.subscribe({"type": "userFills", "user": OWNER}, callbacks[0])
        exchange.info.subscribe({"type": "activeAssetData", "user": OWNER, "coin": "ETH"}, callbacks[1])

        def deliver(channel, **fields):
            app.call_args.kwargs["on_message"](
                app.return_value, json.dumps({"channel": channel, "data": {"user": OWNER, **fields}})
            )

        deliver("authResponse", ok=True, kind="user")
        deliver("activeAssetData", coin="BTC")
        callbacks[1].assert_not_called()
        deliver("activeAssetData", coin="ETH")
        callbacks[1].assert_called_once()
        deliver("userFills", isSnapshot=False, fills=FILLS)
        assert [row["oid"] for row in callbacks[0].call_args.args[0]["data"]["fills"]] == [MAX_ID, int(CLOSURE, 16), 3]
        raw, expected = internal_spot_fill
        deliver("userFills", isSnapshot=False, fills=[raw])
        assert callbacks[0].call_args.args[0]["data"]["fills"] == [expected]
        exchange.info.disconnect_websocket()


def test_public_dexs_and_spot_symbols(http):
    http.reply([None, {"name": "idx"}], {"universe": [{"name": "idx:IDX0", "szDecimals": 3}]}, {"levels": []}, {})
    meta: Any = {
        "tokens": [{"name": "UBTC", "index": 9, "szDecimals": 5}, {"name": "USDC", "index": 0, "szDecimals": 6}],
        "universe": [{"index": 69, "tokens": [9, 0], "name": "@69"}],
    }
    info = Info(constants.TESTNET_API_URL, True, {"universe": []}, meta, ["", "idx"])
    assert info.name_to_asset("idx:IDX0") == 110000
    assert info.name_to_asset("UBTC/USDC") == 10069
    info.l2_snapshot("UBTC/USDC")
    assert http.calls[-1][1] == {"type": "l2Book", "coin": "@69"}
    info.query_perp_deploy_auction_status()
    assert all(url == constants.HL_TESTNET + "/info" and not auth for url, _, auth in http.calls)


@pytest.mark.parametrize(
    "invalid",
    [{}, {"resting": {"oid": "123"}}, {"pending": {}}, {"error": "rejected", "resting": {"oid": wire_oid(1)}}],
)
def test_malformed_modify_is_an_error(exchange, http, invalid):
    http.reply([{**opened(), "side": "B", "sz": "0.001"}], envelope("batchModify", invalid))
    with pytest.raises(ServerError):
        exchange.modify_order(1, "BTC", True, 0.002, 48000, GTC)
    assert len(http.calls) == 3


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
