"""Fixtures generated with Notional's TypeScript signNotionalOrder and readSessionTypedData."""

import json
from pathlib import Path

import pytest
from eth_account import Account

from notional_hl.utils import signing

WALLET = Account().from_key("0x" + "2" * 64)
OWNER = "0x" + "3" * 40
VECTORS = json.loads(Path(__file__).with_name("signing-vectors.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("vector", VECTORS["orders"])
def test_typescript_action_signature(vector):
    assert (
        signing.sign_action(WALLET, vector["action"], vector["nonce"], vector.get("expiry"), vector["mainnet"])
        == vector["signature"]
    )


@pytest.mark.parametrize("vector", VECTORS["reads"])
def test_typescript_read_session(vector):
    assert signing.read_authorization(WALLET, OWNER, vector["mainnet"], 1700000000) == vector["header"]


def test_fixed_width_components():
    action = VECTORS["orders"][0]["action"]
    for nonce in range(30):
        sig = signing.sign_action(WALLET, action, nonce, None, False)
        assert len(sig["r"]) == len(sig["s"]) == 66
        if sig["r"].startswith("0x0") or sig["s"].startswith("0x0"):
            return
    pytest.fail("Fixture should cover a leading zero")


def test_timestamp_matches_upstream_without_state(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(signing.time, "time", lambda: 1700000000.1235)
    assert signing.get_timestamp_ms() == 1700000000123
    assert signing.get_timestamp_ms() == 1700000000123
    assert not list(tmp_path.iterdir())


def test_upstream_order_helpers():
    request: signing.OrderRequest = {
        "coin": "BTC",
        "is_buy": True,
        "sz": 0.1 + 0.2,
        "limit_px": 49000,
        "order_type": {"limit": {"tif": "Gtc"}},
        "reduce_only": False,
    }
    wire: signing.OrderWire = signing.order_request_to_order_wire(request, 0)
    assert wire == {"a": 0, "b": True, "p": "49000", "s": "0.3", "t": {"limit": {"tif": "Gtc"}}, "r": False}
    assert signing.order_wires_to_order_action([wire]) == {"type": "order", "orders": [wire], "grouping": "na"}
    assert signing.float_to_int_for_hashing(0.003 - 0.0029) == 10000
    assert signing.float_to_usd_int(0.1 + 0.2) == 300000
