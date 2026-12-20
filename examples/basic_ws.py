"""Listen to the public Hyperliquid testnet BTC book for ten seconds."""

import time

from notional_hl.info import Info
from notional_hl.utils.constants import HL_TESTNET


def main() -> None:
    info = Info(HL_TESTNET)
    try:
        info.subscribe({"type": "l2Book", "coin": "BTC"}, print)
        time.sleep(10)
    finally:
        info.disconnect_websocket()


if __name__ == "__main__":
    main()
