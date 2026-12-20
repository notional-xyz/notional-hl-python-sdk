"""Open and close a long on an empty local test account."""

from typing import Any

from local_client import connect, reference_price


def confirmed_fill(item: dict[str, Any]) -> bool:
    # A committed fill can arrive before the average price is available.
    return "filled" in item or item.get("status") == "filled"


def main() -> None:
    exchange = connect()
    if exchange.info.user_state(exchange.account_address)["assetPositions"]:
        raise RuntimeError("Use an empty local test account")
    # A local node serves no public prices, so pass today's mid as the reference price.
    px = reference_price("BTC")
    result = exchange.market_open("BTC", True, 0.001, px=px)
    item = result["response"]["data"]["statuses"][0]
    if not confirmed_fill(item):
        raise RuntimeError(f"Check position and fills before retrying. {item}")
    print("Opened", item)
    result = exchange.market_close("BTC", px=px)
    close = result["response"]["data"]["statuses"][0] if result is not None else None
    if not close or not confirmed_fill(close):
        raise RuntimeError(f"Close unconfirmed. Check position and fills. {result}")
    positions = exchange.info.user_state(exchange.account_address)["assetPositions"]
    for entry in positions:
        position = entry["position"]
        if position["coin"] == "BTC" and float(position["szi"]):
            raise RuntimeError(f"{position['szi']} BTC remaining after close. Check position and fills.")
    print("Closed", close)


if __name__ == "__main__":
    main()
