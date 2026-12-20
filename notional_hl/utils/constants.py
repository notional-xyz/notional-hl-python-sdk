"""Exchange URLs select the Notional signing network, independently of public data."""

from typing import Optional

import re

MAINNET_API_URL = "https://api.notional.xyz"
TESTNET_API_URL = "https://api.notional-testnet.xyz"
LOCAL_API_URL = "http://localhost:50051"

HL_MAINNET = "https://api.hyperliquid.xyz"
HL_TESTNET = "https://api.hyperliquid-testnet.xyz"


def is_local(url: str) -> bool:
    match = re.fullmatch(r"http://(?:localhost|127\.0\.0\.1):([1-9][0-9]{0,4})", url)
    return bool(match and int(match[1]) <= 65535)


def trading_endpoint(url: Optional[str]) -> str:
    url = (url or "").rstrip("/")
    if url not in (MAINNET_API_URL, TESTNET_API_URL) and not is_local(url):
        raise ValueError("Pass an explicit Notional mainnet, testnet or local mock URL")
    return url


def market_endpoint(url: Optional[str]) -> str:
    url = (url or HL_MAINNET).rstrip("/")
    if url in (MAINNET_API_URL, HL_MAINNET):
        return HL_MAINNET
    if url in (TESTNET_API_URL, HL_TESTNET):
        return HL_TESTNET
    if is_local(url):
        return url
    raise ValueError("Unknown market data network")
