"""Place one resting BTC bid below today's mid and cancel it."""

from local_client import connect, reference_price


def main() -> None:
    exchange = connect()
    # Two percent under the mid rests on the book. Prices take at most five significant figures.
    px = float(f"{reference_price('BTC') * 0.98:.5g}")
    result = exchange.order("BTC", True, 0.001, px, {"limit": {"tif": "Gtc"}})
    item = result["response"]["data"]["statuses"][0]
    if "resting" not in item:
        raise RuntimeError(f"Expected a resting bid. Check account and fills before retrying. {item}")
    oid = item["resting"]["oid"]
    print(f"Resting BTC order {oid}")
    try:
        orders = exchange.info.open_orders(exchange.account_address)
        if not any(row["oid"] == oid for row in orders):
            raise RuntimeError(f"Check order history and fills for {oid}")
    finally:
        cancel = exchange.cancel(name="BTC", oid=oid)
        if cancel["response"]["data"]["statuses"] != ["success"]:
            raise RuntimeError(f"Cancel unconfirmed for {oid}. Check account and fills. {cancel}")
    print(f"Canceled BTC order {oid}")


if __name__ == "__main__":
    main()
