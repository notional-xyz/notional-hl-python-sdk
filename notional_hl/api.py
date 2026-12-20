from typing import Any, Optional

import time
from threading import Lock

import requests
from eth_account.signers.local import LocalAccount
from eth_utils import is_address, is_checksum_address, is_normalized_address

from notional_hl.utils.constants import MAINNET_API_URL, trading_endpoint
from notional_hl.utils.error import ClientError, ServerError
from notional_hl.utils.signing import Action, get_timestamp_ms, read_authorization, sign_action, sign_agent


def post(
    session: requests.Session, url: str, payload: Action, timeout: Optional[float], authorization: Optional[str] = None
) -> Any:
    headers = {"Authorization": authorization} if authorization else {}
    response = session.post(url, json=payload, headers=headers, timeout=timeout, allow_redirects=False)
    if 400 <= response.status_code < 500:
        try:
            err = response.json()
        except ValueError:
            err = None
        if not isinstance(err, dict):
            err = {}
        raise ClientError(
            response.status_code,
            err.get("code"),
            err.get("error") or err.get("msg") or err.get("message") or response.text or "Request rejected",
            response.headers,
            err.get("data"),
        )
    if response.status_code != 200:
        raise ServerError(response.status_code, response.text or "Unexpected HTTP status")
    try:
        return response.json()
    except ValueError as exc:
        raise ServerError(response.status_code, "Invalid JSON response") from exc


class NotionalAPI:
    """One owner, signer and network per client. No private session on the market data client."""

    def __init__(self, wallet: LocalAccount, base_url: Optional[str], owner: Optional[str], timeout: Optional[float]):
        self.base_url = trading_endpoint(base_url)
        self.wallet = wallet
        self.owner = wallet.address if owner is None else owner
        if not is_address(self.owner):
            raise ValueError("Invalid account_address")
        self.owner = self.owner.lower()
        self.timeout = timeout
        self.session = requests.Session()
        self._lock = Lock()
        self._credential: Optional[tuple[str, int]] = None

    @property
    def mainnet(self) -> bool:
        return self.base_url == MAINNET_API_URL

    def authorization(self) -> str:
        with self._lock:
            now = int(time.time())
            if self._credential is None or now >= self._credential[1]:
                header = read_authorization(self.wallet, self.owner, self.mainnet, now)
                self._credential = (header, now + 840)
            return self._credential[0]

    def read(self, kind: str, *, timeout: Optional[float] = None, **params: Any) -> Any:
        payload = {"type": kind, **{k: v for k, v in params.items() if v is not None}}
        if kind not in ("perpMeta", "spotMeta"):
            payload["user"] = self.owner
        try:
            return post(self.session, self.base_url + "/info", payload, timeout, self.authorization())
        except ClientError as exc:
            if exc.status_code == 401:
                with self._lock:
                    self._credential = None
            raise

    def submit(self, action: Action, expires_after: Optional[int]) -> Any:
        nonce = get_timestamp_ms()
        payload = {
            "action": action,
            "nonce": nonce,
            "signature": sign_action(self.wallet, action, nonce, expires_after, self.mainnet),
            "expectedAccount": self.owner,
        }
        if expires_after is not None:
            payload["expiresAfter"] = expires_after
        return post(self.session, self.base_url + "/exchange", payload, self.timeout)

    def approve_agent(self, address: str, name: Optional[str]) -> Any:
        if self.wallet.address.lower() != self.owner:
            raise ValueError("Agent approval requires the owner's wallet")
        if not (is_normalized_address(address) or is_checksum_address(address)):
            raise ValueError("Expected a lowercase or checksummed 0x agent address")
        # The node interprets the zero address as revocation by name.
        if address.lower() in (self.owner, "0x" + "0" * 40):
            raise ValueError("Expected a nonzero agent address distinct from the owner")
        nonce = get_timestamp_ms()
        action = {
            "type": "approveAgent",
            "hyperliquidChain": "Mainnet" if self.mainnet else "Testnet",
            "signatureChainId": "0x1",
            "agentAddress": address.lower(),
            "agentName": (name or "").strip(),
            "nonce": nonce,
        }
        payload = {"action": action, "nonce": nonce, "signature": sign_agent(self.wallet, action, self.mainnet)}
        return post(self.session, self.base_url + "/exchange", payload, self.timeout)
