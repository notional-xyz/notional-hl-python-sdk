"""Translate only equivalent outcomes. Never collapse an uncertain order into a rejection."""

from typing import Any

from decimal import Decimal, InvalidOperation

from notional_hl.perps import parse_oid
from notional_hl.utils.error import ServerError


def statuses(reply: Any, kind: str, count: int, *, allow_success: bool = False) -> list[Any]:
    try:
        response = reply["response"]
        items = response["data"]["statuses"]
        if (
            reply["status"] == "ok"
            and response["type"] == kind
            and isinstance(items, list)
            and len(items) == count
            and all(isinstance(item, dict) or (allow_success and item == "success") for item in items)
        ):
            return items
    except (TypeError, KeyError):
        pass
    raise ServerError(200, f"Malformed {kind} response. Outcome unknown.")


def result(kind: str, items: list[Any]) -> dict[str, Any]:
    return {"status": "ok", "response": {"type": kind, "data": {"statuses": items}}}


def _valid_amount(value: Any, *, allow_zero: bool = False) -> bool:
    if not isinstance(value, str) or not value.isascii() or "_" in value or value.strip() != value:
        return False
    try:
        amount = Decimal(value)
    except InvalidOperation:
        return False
    return amount.is_finite() and (amount > 0 or (allow_zero and amount.is_zero()))


def order_status(item: dict[str, Any], *, in_batch: bool = False) -> Any:
    try:
        oid = parse_oid(item["oid"])
        status = item["status"]
    except (KeyError, ValueError) as exc:
        raise ServerError(200, "Malformed order result") from exc
    if not isinstance(status, str) or not status:
        raise ServerError(200, "Malformed order status")
    cloid = item.get("cloid")
    if "cloid" in item and (not isinstance(cloid, str) or not cloid):
        raise ServerError(200, "Malformed order cloid")
    if status == "accepted":
        resting: dict[str, Any] = {"oid": oid}
        if cloid is not None:
            resting["cloid"] = cloid
        return {"resting": resting}
    if status == "pending_trigger":
        # A committed, armed stop is already cancellable, even before it fires.
        resting = {"oid": oid}
        if cloid is not None:
            resting["cloid"] = cloid
        return {**item, "oid": oid, "resting": resting}
    if status == "pending_parent_fill":
        return "waitingForFill"
    if status == "rejected":
        if not isinstance(item.get("error"), str):
            raise ServerError(200, "Malformed rejection")
        return {**item, "oid": oid}
    if status == "filled" or (status in ("partialFill", "canceled") and ("totalSz" in item or "avgPx" in item)):
        # The node may book zero for a clamped reduction or a cancellation, without an average.
        priced = "avgPx" in item
        if not _valid_amount(item.get("totalSz"), allow_zero=not priced) or (
            priced and not _valid_amount(item["avgPx"])
        ):
            if in_batch:
                return {"oid": oid, "status": "unknown", "code": "MALFORMED_FILL"}
            raise ServerError(200, "Malformed fill. Outcome unknown.")
    if status == "filled":
        # The node can confirm the executed quantity before the average price is available.
        if "avgPx" in item:
            filled: dict[str, Any] = {"oid": oid, "totalSz": item["totalSz"], "avgPx": item["avgPx"]}
            if cloid is not None:
                filled["cloid"] = cloid
            for field in ("executionSource", "matchId", "counterparty"):
                if field in item:
                    filled[field] = item[field]
            return {"filled": filled}
    return {**item, "oid": oid}


def cancel_status(item: dict[str, Any], oid: int) -> Any:
    if len(item.keys() & {"success", "pending", "error"}) == 1:
        if isinstance(item.get("pending"), dict):
            return {"pending": {**item["pending"], "oid": oid}}
        if isinstance(item.get("error"), str):
            return {"error": item["error"]}
        if item.get("success") is True:
            return "success"
    raise ServerError(200, "Malformed cancel result")


def cancel_by_cloid_status(item: Any) -> Any:
    if item == "success":
        return "success"
    if isinstance(item, dict) and len(item.keys() & {"pending", "error"}) == 1:
        pending = item.get("pending")
        if isinstance(pending, dict) and isinstance(pending.get("cloid"), str) and pending["cloid"]:
            return {"pending": dict(pending)}
        if isinstance(item.get("error"), str):
            return {"error": item["error"]}
    raise ServerError(200, "Malformed cancelByCloid result")


def modify_status(item: dict[str, Any]) -> dict[str, Any]:
    if len(item.keys() & {"resting", "pending", "unknown", "error"}) != 1:
        raise ServerError(200, "Malformed modify result")
    for kind in ("resting", "pending", "unknown"):
        if kind in item:
            try:
                details = item[kind]
                oid = parse_oid(details["oid" if kind == "resting" else "cloid"])
                return {**item, kind: {**details, "oid": oid}}
            except (ValueError, TypeError, KeyError) as exc:
                raise ServerError(200, "Malformed modify result") from exc
    if isinstance(item.get("error"), str):
        return item
    raise ServerError(200, "Malformed modify result")


def account_update_response(reply: Any) -> dict[str, Any]:
    """Validate native leverage and margin outcomes without dropping pending operation IDs."""
    if isinstance(reply, dict):
        response = reply.get("response")
        if reply.get("status") == "err" and isinstance(response, str):
            return reply
        if reply.get("status") == "ok" and isinstance(response, dict):
            if response.get("type") == "default":
                return reply
            data = response.get("data")
            if response.get("type") == "pending" and isinstance(data, dict):
                operation_id = data.get("operationId")
                if isinstance(operation_id, str) and operation_id.strip():
                    return reply
    raise ServerError(200, "Malformed account update response. Outcome unknown.")


def account_status(reply: Any) -> dict[str, Any]:
    if not isinstance(reply, dict) or not isinstance(reply.get("success"), bool):
        raise ServerError(200, "Malformed account update result")
    if reply["success"]:
        return {"status": "ok", "response": {"type": "default"}}
    return {"status": "err", "response": reply.get("message") or reply.get("error") or "Request rejected"}
