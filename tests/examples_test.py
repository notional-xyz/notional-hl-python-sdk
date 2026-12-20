"""Exercise the local market-order example without a network or a real account."""

import importlib
import runpy
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def run_example(monkeypatch, opened, closed, remaining="0"):
    monkeypatch.syspath_prepend(str(EXAMPLES))
    client = Mock()
    client.info.user_state.side_effect = [
        {"assetPositions": []},
        {"assetPositions": [{"position": {"coin": "BTC", "szi": remaining}}] if remaining != "0" else []},
    ]
    client.market_open.return_value = {"response": {"data": {"statuses": [opened]}}}
    client.market_close.return_value = {"response": {"data": {"statuses": [closed]}}}
    with patch("local_client.connect", return_value=client), patch("local_client.reference_price", return_value=50000):
        runpy.run_path(str(EXAMPLES / "basic_market_order.py"), run_name="__main__")
    return client


def test_order_example_bids_two_percent_below_the_mid(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(EXAMPLES))
    client = Mock()
    client.order.return_value = {"response": {"data": {"statuses": [{"resting": {"oid": 7}}]}}}
    client.info.open_orders.return_value = [{"oid": 7}]
    client.cancel.return_value = {"response": {"data": {"statuses": ["success"]}}}
    with patch("local_client.connect", return_value=client), patch("local_client.reference_price", return_value=44814):
        runpy.run_path(str(EXAMPLES / "basic_order.py"), run_name="__main__")
    client.order.assert_called_once_with("BTC", True, 0.001, 43918.0, {"limit": {"tif": "Gtc"}})
    client.cancel.assert_called_once_with(name="BTC", oid=7)
    assert "Canceled" in capsys.readouterr().out


def test_reference_price_prefers_a_fixed_mock_venue_mid(monkeypatch):
    monkeypatch.syspath_prepend(str(EXAMPLES))
    monkeypatch.setenv("NOTIONAL_REFERENCE_PX", "50000")
    local_client = importlib.import_module("local_client")
    with patch("local_client.Info") as info:
        assert local_client.reference_price("BTC") == 50000
    info.assert_not_called()


def test_market_example_accepts_confirmed_execution_without_price(monkeypatch, capsys):
    opened = {"status": "filled", "oid": 1, "totalSz": "0.001"}
    client = run_example(monkeypatch, opened, dict(opened, oid=2))
    client.market_close.assert_called_once_with("BTC", px=50000)
    assert "Closed" in capsys.readouterr().out


def test_market_example_does_not_report_partial_close_as_flat(monkeypatch, capsys):
    opened = {"filled": {"oid": 1, "totalSz": "0.001", "avgPx": "50000"}}
    partial = {"filled": {"oid": 2, "totalSz": "0.0005", "avgPx": "50000"}}
    with pytest.raises(RuntimeError, match="remaining"):
        run_example(monkeypatch, opened, partial, "0.0005")
    assert "Closed" not in capsys.readouterr().out


def test_market_example_does_not_assume_pending_execution(monkeypatch):
    with pytest.raises(RuntimeError, match="Check position"):
        run_example(monkeypatch, {"status": "executedPendingAccounting", "oid": 1}, {})
