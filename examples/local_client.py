"""Use a dedicated, funded local test account and a synthetic approved agent."""

import os

from eth_account import Account

from notional_hl.exchange import Exchange
from notional_hl.info import Info
from notional_hl.utils.constants import HL_TESTNET, is_local


def connect() -> Exchange:
    url = os.environ["NOTIONAL_API_URL"]
    if not is_local(url):
        raise ValueError("These trading examples run against loopback fixtures only")
    return Exchange(
        Account().from_key(os.environ["NOTIONAL_AGENT_KEY"]),
        base_url=url,
        account_address=os.environ["NOTIONAL_ACCOUNT_ADDRESS"],
    )


def reference_price(name: str = "BTC") -> float:
    """Return today's mid. A local node serves no public prices, so ask the testnet venue it trades on."""
    fixed = os.environ.get("NOTIONAL_REFERENCE_PX")
    if fixed:
        # A mock venue has its own book. Pass its mid instead.
        return float(fixed)
    return float(Info(HL_TESTNET, skip_ws=True, timeout=10).all_mids()[name])
