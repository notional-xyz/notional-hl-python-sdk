# Notional HL Python SDK

Trade Hyperliquid perpetuals, HIP-3 builder DEXs, and supported spot pairs through a funded Notional account. This package forks [Hyperliquid's Python SDK 0.24.1](https://github.com/hyperliquid-dex/hyperliquid-python-sdk/tree/0.24.1) and keeps the upstream method signatures for drop-in migration. Notional handles execution, risk checks and account state; public prices and books come from Hyperliquid.

## Install

```sh
pip install notional-hl-python-sdk
```

Or from a local checkout:

```sh
python -m pip install .
```

The distribution is `notional-hl-python-sdk` and the import package is `notional_hl`. It can coexist with upstream `hyperliquid-python-sdk` in the same virtual environment.

## Migrating from `hyperliquid-python-sdk`

For bots that already use `hyperliquid-python-sdk`, switching to Notional is typically three changes:

1. **Swap imports:** `hyperliquid.*` → `notional_hl.*` (`Exchange`, `Info`, `utils.constants`, `utils.signing`, `utils.types`).
2. **Pass Notional's endpoint:** `Exchange(wallet, MAINNET_API_URL, account_address=owner)` (where `MAINNET_API_URL = "https://api.notional.xyz"`).
3. **Use `exchange.info` for account reads and private streams:** Signed `NotionalRead` credentials are attached to `exchange.info`, so replace standalone `Info(...)` with `exchange.info` for `user_state`, `open_orders`, `frontend_open_orders`, `query_order_by_oid`, `query_order_by_cloid`, `user_fills`, `extra_agents`, and private WebSockets.

## Quickstart (Notional mainnet)

Use a Notional-approved API/agent wallet private key (`NOTIONAL_AGENT_KEY`) and your owner wallet address (`NOTIONAL_ACCOUNT_ADDRESS`). Keep private keys out of source control and shell history.

```python
import os
from eth_account import Account
from notional_hl.exchange import Exchange
from notional_hl.utils.constants import MAINNET_API_URL

wallet = Account.from_key(os.environ["NOTIONAL_AGENT_KEY"])
owner = os.environ["NOTIONAL_ACCOUNT_ADDRESS"]

exchange = Exchange(wallet, MAINNET_API_URL, account_address=owner)
info = exchange.info

# Signed Notional account read + public Hyperliquid mid price
state = info.user_state(owner)
mid = float(info.all_mids()["BTC"])
px = float(f"{mid * 0.95:.5g}")  # rests 5% below mid, <= 5 significant figures

result = exchange.order("BTC", True, 0.001, px, {"limit": {"tif": "Gtc"}})
item = result["response"]["data"]["statuses"][0]
if "resting" in item:
    oid = item["resting"]["oid"]
    try:
        print("Open orders:", info.open_orders(owner))
    finally:
        cancel = exchange.cancel(name="BTC", oid=oid)
        print("Cancel:", cancel["response"]["data"]["statuses"])
else:
    print(item)
```

## Local node testing

To run the bundled examples against a local Notional node connected to Hyperliquid testnet (or a mock matching engine), set:

| Variable | Value |
| --- | --- |
| `NOTIONAL_API_URL` | Local node origin, e.g. `http://localhost:50051` |
| `NOTIONAL_ACCOUNT_ADDRESS` | Funded owner's address |
| `NOTIONAL_AGENT_KEY` | Synthetic approved agent's private key |
| `NOTIONAL_REFERENCE_PX` | Optional. The BTC mid of a mock venue's book. When unset, the examples read today's mid from Hyperliquid testnet |

Run `python examples/basic_order.py` (places a 0.001 BTC bid 2% below mid, checks open orders, then cancels in a `finally` block) or `python examples/basic_market_order.py` (opens and closes a BTC long on an empty test account). The bundled examples require loopback endpoints and synthetic keys by default.

## Routing and authentication

Pass an explicit Notional origin to `Exchange`. The SDK rejects direct Hyperliquid trading URLs, unknown networks and HTTP redirects. It has no direct execution fallback.

| Exchange origin | Signature network | Public market data |
| --- | --- | --- |
| `http://localhost:PORT` or `http://127.0.0.1:PORT` | Testnet | None. Pass a positive `px` for local market orders or omit it for builder entries with default slippage |
| `notional_hl.utils.constants.TESTNET_API_URL` | Testnet | Hyperliquid testnet |
| `notional_hl.utils.constants.MAINNET_API_URL` | Mainnet | Hyperliquid mainnet |

For local private streams, the SDK connects to `/ws/user` on the same host and port as `base_url`. The default local node serves HTTP on port `50051` and WebSockets on `50052`. Set `base_url` to a local reverse proxy such as `http://localhost:8080`. Forward WebSocket upgrades for `/ws/user` to `localhost:50052` and HTTP requests to `localhost:50051`. HTTP-only clients can use `LOCAL_API_URL` directly.

Use a Notional-approved API wallet as `wallet` and the owner's address as `account_address`. Omitting the address selects the signer's own address. Trading actions include `expectedAccount`. Agent approvals use the owner’s separate typed signature. The client signs Notional read sessions locally, renews them before their 15-minute expiry, and uses a separate unauthenticated session for public data. Keep your clock synchronized.

The signer, owner and network are fixed for the life of the client. To change signers, create a new `Exchange` so the read session and private socket use the new signer. Assigning to `exchange.wallet` or `exchange.vault_address` raises `AttributeError`. Vaults are unsupported.

For agent rotation, generate and securely store the agent key first. Using the owner’s wallet, call `exchange.approve_agent_address(agent.address, name="bot")` with the lowercase or checksummed public address. This returns the approval result only. Approval replaces the previous agent under the same name. If the reply is lost, check the name and address in `exchange.info.extra_agents(exchange.account_address)` before attempting another rotation. The convenience method `approve_agent(name)` can only return its generated key when it receives a reply.

Like the upstream SDK, each signed batch takes its nonce from the current Unix time in milliseconds. Coordinate requests using the same signer to avoid same-millisecond collisions. The SDK stores no nonce state on disk.

## Compatibility with Hyperliquid 0.24.1

The fork implements 15 of 55 public methods declared on `Exchange` and 30 of 43 on `Info`. These counts exclude constructors, inherited methods and unsupported stubs. They describe the callable surface. The protocol and account differences below still apply.

| Calls | Behavior |
| --- | --- |
| `Exchange(...)` | Reads Notional `perpMeta`. Supplied venue metadata cannot override Notional trading IDs. Native perps are enabled by default. Include a builder DEX with `perp_dexs=["", "idx"]` and use a qualified name such as `idx:IDX0`. Each requested DEX must have a registered market on Notional or construction raises `KeyError`. Use `perp_dexs=[]` for spot only. |
| `order`, `bulk_orders` | Limit, post-only, IOC, reduce-only, trigger orders and optional 128-bit `Cloid` client order IDs. Pass `grouping="normalTpsl"` for attached orders or `"positionTpsl"` for a position. A size of zero on a reduce-only position trigger tracks position size. Markets can restrict trigger types. In an ungrouped batch, the node can reject a known delisted market and accept other orders. |
| `modify_order`, `bulk_modify_orders_new` | Use an integer ID and preserve the side and market (client order IDs on modifications are not supported yet). The SDK formats every replacement before reading open orders. A formatting error stops the batch, even for a stale ID. The node rejects a zero-size replacement individually and processes valid replacements in the same batch. One signed open-order read supplies the node’s remaining-size check. Use the returned replacement ID for later cancels. Order and modification batches accept 1–20 items. |
| `cancel`, `bulk_cancel` | 1–256 distinct integer IDs. An unknown symbol raises `KeyError` before any cancellation is sent. For known markets, one signed open-order read checks each ID because the node selects by owner and ID. A missing or mismatched order skips that item. A failed read prevents the entire submission. |
| `cancel_by_cloid`, `bulk_cancel_by_cloid` | 1–256 distinct `Cloid` values. An unknown symbol or duplicate `Cloid` fails locally before submission. Verified server-side by `(owner, asset, cloid)` with no extra open-order read. |
| `market_open`, `market_close` | Use the node’s `FrontendMarket` encoding, optional `Cloid` and the [market pricing rules](#market-pricing) below. For `market_close`, omitting `sz` or passing `None` or `0` requests a full close. Use a positive finite size for a partial close. Close returns `None` when flat, even on an unselected DEX. Closing an open position requires the DEX to be enabled and derives the order side from the position. Explicit IOC limits retain `Ioc`. |
| `set_expires_after` | Unix milliseconds for signed trading actions. `None` clears the deadline. |
| `update_leverage`, `update_isolated_margin` | Select a perp market by name. The node determines available margin modes. Pass a signed USD amount for isolated margin. For `status="ok"`, check `reply["response"]["type"]`. A `"default"` result confirms completion. A `"pending"` result includes `reply["response"]["data"]["operationId"]`. A malformed result raises `ServerError`. Check account state before retrying. |
| `approve_agent`, `set_referrer` | Approve with the owner’s wallet. The return tuple includes the newly generated agent’s private key. Keep it secret. An access code grants access without setting `referredBy`. `query_referral_state` reports current authorization in `hasAccess`. Nodes with unrestricted access return `True` even when no code was redeemed. |
| Spot pairs | The first spot symbol lookup loads Notional `spotMeta`. Use `@<pair index>` or a unique pair name such as `BTC/USDC`. Bare `BTC` selects the perp. Spot and perp precision come from their respective markets. |

To trade a newly listed perp, create a new `Exchange` after Notional registers the market. `exchange.info.set_perp_meta(...)` updates public symbol and precision lookups only. The trading client loads Notional market IDs at construction.

Float prices and sizes use upstream `float_to_wire` rounding. The node enforces tick and lot sizes. The order types and formatting helpers in `notional_hl.utils.signing` build upstream wire dictionaries. Use `Exchange` to translate the asset ID and sign for Notional.

### Market pricing

With default slippage, `market_open` reads `activeAssetData` from Notional for perps. Builder-market entries in either margin mode and native isolated entries use 0.5% slippage, capped at 1% on the adverse side of the mark. Native cross entries, spot entries and all `market_close` calls default to 5%.

For `market_open` and `market_close`, pass `px=0` to fetch the current public mid from Hyperliquid or a positive, finite `px` to set the reference price yourself. If you omit `px` or pass `None`, builder entries with default slippage use the node’s mark and all other orders use the public mid.

Passing `slippage` explicitly (for example, `0.005` for 0.5%) skips the margin read and mark cap. The node can still reject an isolated entry outside its admission bound.

The SDK rounds the final limit down for buys and up for sells to stay within the selected slippage. If no positive tick fits, it raises `ValueError` before submission.

### Reads and streams

Use `exchange.info` with the owner's address for private reads. Both standalone `Info` and `exchange.info` support public market data and unsigned Notional `user_role(address)` lookups, including agent addresses.

- `user_state`, `spot_user_state`, `open_orders`, `frontend_open_orders`, `historical_orders`, `query_order_by_oid`, `query_order_by_cloid`, `user_fills`, `user_fills_by_time`, `user_funding_history`, `user_non_funding_ledger_updates`, `extra_agents`, `query_referral_state` and `portfolio` use Notional. Portfolio history needs a node serving replica reads. `extra_agents` reports `validUntil=None` when the node omits expiry.
- For pagination use `page = exchange.info.user_fills_by_time_page(owner, start_time, end_time)`. The node applies its 2,000-row cap before market filtering. Even an empty `page.fills` can have `page.at_limit == True`. The existing `user_fills_by_time` returns only the filtered list.
- `page.raw_count` and `page.last_time` describe the unfiltered response. When `page.at_limit` is true, check that `last_time` exists and advances, then repeat with `start_time=page.last_time` and the same end time. Bounds are inclusive. Deduplicate overlapping venue fills by `tid` and internal fills by `matchId` and lowercase `counterparty`. If the timestamp is missing or fails to advance, stop and flag the gap. A single millisecond can fill the page. The node retains the most recent 10,000 fills including boundary ties, so older history may be unavailable.
- Positions and open orders use the requested DEX. Margin totals, order history, fills and account events span all DEXs, including those omitted from `perp_dexs`. Spot orders use `PURR/USDC` or `@<pair index>` even before the first metadata lookup.
- `frontend_open_orders` returns each attached order at the top level and under its parent's `children`. Use one representation when counting orders. `historical_orders` stays flat. Both methods translate order labels and trigger conditions. When the node retains the trigger condition on an execution, the row keeps its type, such as `Stop Market`, with `triggerCondition="Triggered"`, `isTrigger=False`, `triggerPx="0.0"` and `tif="Gtc"`. The SDK does not synthesize an additional trigger event.
- Funding history exposes `delta.fundingRate` when the node supplies a rate and preserves the sign of `delta.usdc`.
- A full spot sale below the venue minimum can execute internally on eligible markets. In the order’s `filled` result, fill history and `userFills` streams, use `matchId` when `executionSource == "internal"`. These fills have an order ID for the seller and no venue `tid` or `hash`. Venue fills retain their usual identifiers.
- Public `Info` provides `all_mids`, `meta`, `meta_and_asset_ctxs`, `spot_meta`, `spot_meta_and_asset_ctxs`, `perp_dexs`, `funding_history`, `l2_snapshot`, `candles_snapshot`, `query_perp_deploy_auction_status`, `name_to_asset` and `set_perp_meta`. Public subscriptions cover mids, books, trades, candles, BBO and active asset context.
- `subscribe`, `unsubscribe` and `disconnect_websocket` use the upstream call pattern. On testnet and mainnet, use the same `exchange.info` for public and private streams. The first private subscription starts a separate authenticated Notional connection at `/ws/user`. A second `orderUpdates` subscription raises `NotImplementedError`. Private channels are `orderUpdates`, `userFills`, `userFundings`, `userNonFundingLedgerUpdates` and `activeAssetData`. Order updates deliver a list, including the initial node snapshot, which can contain recent cancellations. Fills stream live. Request earlier fills explicitly.
- Outside the callback thread, use `exchange.info.wait_for_websocket_close(private=True, timeout=5)` to monitor the private session. Use `private=False` for public data. A missing or stopped session returns `True`. A timeout returns `False` and does not guarantee fresh data. After a disconnect, call `disconnect_websocket()` to clear both sessions, resubscribe to each stream, and reconcile orders and fills over HTTP. The SDK does not replay writes.

```python
from threading import Event

received = Event()

def on_orders(message):
    print(message["data"])
    received.set()

sub = {"type": "orderUpdates", "user": owner}
subscription_id = exchange.info.subscribe(sub, on_orders)
try:
    if received.wait(timeout=15):
        exchange.info.unsubscribe(sub, subscription_id)
finally:
    exchange.info.disconnect_websocket()
```

### Remaining gaps

The current node lacks equivalent APIs for client order IDs on modifications (`modify_order` / `bulk_modify_orders_new`) and server-side scheduled cancellation. Builder fees, priority grouping, vaults, raw `Exchange.post`, transfers, withdrawals, subaccounts, staking, multisig, account abstraction, validator operations, deployment writes and other chain-specific actions are unavailable. No unsupported action is forwarded to Hyperliquid.

Other unavailable reads include fee and rate-limit queries, TWAP slice fills, spot deployment state, vault equity, staking, delegation, subaccount, multisig and abstraction state. The private `userEvents` and `webData2` streams have no matching implementation.

## Handling results

Inspect **each** item in `reply["response"]["data"]["statuses"]`. An envelope with `status="ok"` can contain rejected or uncertain items.

- `resting` and `filled` have the upstream shape. Store `oid` as a Python integer or decimal text. Notional IDs can require all 128 bits. Avoid floats, JavaScript numbers and 64-bit database columns. A fresh client can cancel with the saved integer. A forced closure can carry a 256-bit fill identity. Its original hex is in `orderId`. Do not use a closure ID for cancellation or modification.
- If the node confirms the quantity before the average price is available, the item has `status="filled"`, `oid` and `totalSz` at the top level. Use the booked quantity, which can be zero for a clamped reduction. Other batch items remain available.
- Reported execution amounts on fills, partial fills and cancellations must be finite. A reported average price requires both a positive price and a positive quantity. Invalid values raise `ServerError` for one order. In a multi-order batch, the affected item has `status="unknown"` and `code="MALFORMED_FILL"`. Reconcile it before considering a new order.
- A confirmed, armed `pending_trigger` has `resting.oid` for cancellation alongside its native `status` and `oid`. A deferred `normalTpsl` child (`pending_parent_fill`) maps to upstream `"waitingForFill"`; read child IDs from `frontend_open_orders` if needed.
- On the first HIP-3 or isolated-margin order, the node waits up to 5 seconds for subaccount preparation so normal cold starts return `resting` or `filled` synchronously (set `timeout >= 10` if configuring an explicit HTTP timeout). If preparation exceeds that window, the node falls back to `status="pending"` with `submissionStatus="preparing"` (and `bulk_modify_orders_new` can return `{"pending": {"cloid": ..., "oid": ...}}`). Inspect `query_order_by_oid`, `query_order_by_cloid`, `open_orders`, `user_state`, or `orderUpdates` rather than retrying immediately.
- A rejection includes `error` and any available reason code. When porting market-order code, handle a result with neither `filled` nor `error`. Partial fills, cancellations with fills and uncertain submissions retain their Notional status and execution details.
- Treat `executedPendingAccounting` as executed. Never submit a replacement based on a delayed balance or position update.
- Each call submits at most once. The constructor’s `timeout` in seconds defaults to `None` and initializes both clients. Change `exchange.timeout` for writes and `exchange.info.timeout` for public and private reads, including the open-order read before cancel or modify. Transport exceptions reach the caller. After a lost reply, check orders, history and fills explicitly before deciding what to do next.
- A confirmed cancel returns `"success"`. A pending cancel is unconfirmed. For OID-based cancels (`cancel` and `bulk_cancel`), an order omitted from the open-order list, including a held reduce-only replacement, cannot be canceled through this SDK, and if the live open-order check fails, the SDK raises the read error and sends no cancellation.
- Unknown trading symbols and missing trigger fields raise `KeyError`. Other local validation can raise `ValueError` or `NotImplementedError`. HTTP rejections raise `ClientError`. Server failures and malformed action results raise `ServerError`. HTTP exceptions retain the server message when available.

## Development

Use `poetry install` and `poetry run pytest tests/` to run the offline tests. Public data cassettes replay with network recording disabled. Signing fixtures compare both networks with the reference TypeScript signer. The tests use synthetic keys.

Upstream copyright and terms are preserved in [LICENSE.md](https://github.com/notional-xyz/notional-hl-python-sdk/blob/main/LICENSE.md).
