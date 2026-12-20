import json
import logging
import threading
import traceback
from collections import defaultdict
from collections.abc import Iterator, Sequence
from copy import deepcopy
from itertools import count

import websocket

from notional_hl.api import NotionalAPI
from notional_hl.utils.types import Any, Callable, Dict, List, NamedTuple, Optional, Subscription, WsMsg

ActiveSubscription = NamedTuple("ActiveSubscription", [("callback", Callable[[Any], None]), ("subscription_id", int)])


def subscription_to_identifier(subscription: Subscription) -> str:
    if subscription["type"] == "allMids":
        return "allMids"
    elif subscription["type"] == "l2Book":
        return f'l2Book:{subscription["coin"].lower()}'
    elif subscription["type"] == "trades":
        return f'trades:{subscription["coin"].lower()}'
    elif subscription["type"] == "candle":
        return f'candle:{subscription["coin"].lower()},{subscription["interval"]}'
    elif subscription["type"] == "bbo":
        return f'bbo:{subscription["coin"].lower()}'
    elif subscription["type"] == "activeAssetCtx":
        return f'activeAssetCtx:{subscription["coin"].lower()}'
    raise NotImplementedError("Only public market streams are supported")


def ws_msg_to_identifier(ws_msg: WsMsg) -> Optional[str]:
    if ws_msg["channel"] == "pong":
        return "pong"
    elif ws_msg["channel"] == "allMids":
        return "allMids"
    elif ws_msg["channel"] == "l2Book":
        return f'l2Book:{ws_msg["data"]["coin"].lower()}'
    elif ws_msg["channel"] == "trades":
        trades = ws_msg["data"]
        if len(trades) == 0:
            return None
        else:
            return f'trades:{trades[0]["coin"].lower()}'
    elif ws_msg["channel"] == "candle":
        return f'candle:{ws_msg["data"]["s"].lower()},{ws_msg["data"]["i"]}'
    elif ws_msg["channel"] == "bbo":
        return f'bbo:{ws_msg["data"]["coin"].lower()}'
    elif ws_msg["channel"] == "activeAssetCtx" or ws_msg["channel"] == "activeSpotAssetCtx":
        return f'activeAssetCtx:{ws_msg["data"]["coin"].lower()}'
    return None


USER_CHANNELS = {"orderUpdates", "userFills", "userFundings", "userNonFundingLedgerUpdates", "activeAssetData"}


class WebsocketManager(threading.Thread):  # pylint: disable=too-many-instance-attributes
    path = "/ws"

    @staticmethod
    def _identifier(subscription: Subscription) -> str:
        return subscription_to_identifier(subscription)

    def __init__(self, base_url: str, subscription_ids: Optional[Iterator[int]] = None):
        super().__init__()
        self._lock = threading.Lock()
        self._subscription_ids = subscription_ids if subscription_ids is not None else count(1)
        self.ws_ready = False
        self.queued_subscriptions: List[Subscription] = []
        self.active_subscriptions: Dict[str, List[ActiveSubscription]] = defaultdict(list)
        ws_url = "ws" + base_url[len("http") :] + self.path
        self.ws = websocket.WebSocketApp(ws_url, on_message=self.on_message, on_open=self.on_open)
        self.ping_sender = threading.Thread(target=self.send_ping)
        self.stop_event = threading.Event()

    def run(self):
        if self.stop_event.is_set():
            return
        try:
            self.ping_sender.start()
            # Each manager owns one session. A fresh connection must authenticate and resubscribe.
            self.ws.run_forever(reconnect=0)
        finally:
            self._mark_stopped()

    def _mark_stopped(self) -> None:
        with self._lock:
            self.ws_ready = False
            self.stop_event.set()

    def send_ping(self):
        while not self.stop_event.wait(50):
            if not self.ws.keep_running:
                break
            self._before_ping()
            self.ws.send(json.dumps({"method": "ping"}))
        logging.debug("Websocket ping sender stopped")

    def _before_ping(self):
        pass

    def stop(self):
        self._mark_stopped()
        self.ws.close()
        if self.ping_sender.is_alive():
            self.ping_sender.join()

    def on_message(self, _ws, message):
        if message == "Websocket connection established.":
            logging.debug(message)
            return
        logging.debug(f"on_message {message}")
        ws_msg: WsMsg = json.loads(message)
        identifier = ws_msg_to_identifier(ws_msg)
        if identifier == "pong":
            logging.debug("Websocket received pong")
            return
        if identifier is None:
            logging.debug("Websocket not handling empty message")
            return
        with self._lock:
            active_subscriptions = tuple(self.active_subscriptions[identifier])
        if len(active_subscriptions) == 0:
            print("Websocket message from an unexpected subscription:", message, identifier)
        else:
            self._dispatch(active_subscriptions, ws_msg)

    @staticmethod
    def _dispatch(subscriptions: Sequence[ActiveSubscription], frame: Any) -> None:
        subscribers = tuple(subscriptions)
        for i, active in enumerate(subscribers):
            try:
                # A callback may consume its copy. Only the last can safely reuse the frame.
                active.callback(frame if i == len(subscribers) - 1 else deepcopy(frame))
            except Exception as exc:  # pylint: disable=broad-exception-caught
                # Omit str(exc) and source lines because a consumer's exception may contain private frame data.
                frames = traceback.extract_tb(exc.__traceback__)
                where = f" at {frames[-1].filename}:{frames[-1].lineno} in {frames[-1].name}" if frames else ""
                logging.error(
                    "WebSocket callback failed for subscription %s (%s%s)",
                    active.subscription_id,
                    type(exc).__name__,
                    where,
                )

    def on_open(self, _ws):
        with self._lock:
            if self.stop_event.is_set():
                should_close = True
                queued: List[Subscription] = []
            else:
                should_close = False
                logging.debug("on_open")
                self.ws_ready = True
                queued = list(self.queued_subscriptions)
                self.queued_subscriptions.clear()
        if should_close:
            _ws.close()
            return
        for subscription in queued:
            self._send_subscribe(subscription)

    def _send_subscribe(self, subscription: Subscription) -> None:
        self.ws.send(json.dumps({"method": "subscribe", "subscription": subscription}))

    def subscribe(
        self, subscription: Subscription, callback: Callable[[Any], None], subscription_id: Optional[int] = None
    ) -> int:
        with self._lock:
            if self.stop_event.is_set():
                raise RuntimeError("WebSocket stopped. Call disconnect_websocket() and resubscribe.")
            identifier = self._identifier(subscription)
            if subscription_id is None:
                subscription_id = next(self._subscription_ids)
            if identifier == "orderUpdates" and self.active_subscriptions[identifier]:
                raise NotImplementedError("Cannot subscribe to orderUpdates multiple times")
            self.active_subscriptions[identifier].append(ActiveSubscription(callback, subscription_id))
            send_now = self.ws_ready
            if not send_now:
                self.queued_subscriptions.append(subscription)
        if send_now:
            self._send_subscribe(subscription)
        return subscription_id

    def unsubscribe(self, subscription: Subscription, subscription_id: int) -> bool:
        with self._lock:
            if self.stop_event.is_set():
                raise RuntimeError("WebSocket stopped. Call disconnect_websocket() and resubscribe.")
            if not self.ws_ready:
                raise NotImplementedError("Can't unsubscribe before websocket connected")
            identifier = self._identifier(subscription)
            active_subscriptions = self.active_subscriptions[identifier]
            new_active_subscriptions = [x for x in active_subscriptions if x.subscription_id != subscription_id]
            send_unsub = len(new_active_subscriptions) == 0
            self.active_subscriptions[identifier] = new_active_subscriptions
            removed = len(active_subscriptions) != len(new_active_subscriptions)
        if send_unsub:
            self.ws.send(json.dumps({"method": "unsubscribe", "subscription": subscription}))
        return removed


class UserWebsocketManager(WebsocketManager):
    """Bind private subscriptions to one signed Notional read session."""

    path = "/ws/user"

    def __init__(
        self,
        account: NotionalAPI,
        adapt: Callable[[str, dict[str, Any]], Any],
        subscription_ids: Optional[Iterator[int]] = None,
    ):
        super().__init__(account.base_url, subscription_ids)
        self.account = account
        self.adapt = adapt
        self._credential = ""

    @staticmethod
    def _identifier(subscription: Subscription) -> str:
        kind = subscription["type"]
        if subscription["type"] == "activeAssetData":
            return f'{kind}:{subscription["coin"].lower()}'
        if kind not in USER_CHANNELS:
            raise NotImplementedError("Unsupported Notional subscription")
        return kind

    def _before_ping(self):
        credential = self.account.authorization()
        if credential != self._credential:
            self.ws.send(json.dumps({"method": "auth", "credential": credential}))
            self._credential = credential

    def on_open(self, _ws):
        with self._lock:
            stopped = self.stop_event.is_set()
        if stopped:
            _ws.close()
            return
        self._before_ping()

    def on_message(self, ws, message):
        frame = json.loads(message)
        channel = frame["channel"]
        data = frame.get("data", {})
        if channel == "authResponse":
            if not data.get("ok") or data.get("kind") != "user" or data.get("user", "").lower() != self.account.owner:
                logging.error("Notional WebSocket authorization failed")
                self._mark_stopped()
                ws.close()
            else:
                with self._lock:
                    ready = self.ws_ready
                if not ready:
                    super().on_open(ws)
            return
        if channel == "error":
            logging.error("Notional WebSocket request failed")
            return
        with self._lock:
            if not self.ws_ready or channel not in USER_CHANNELS or data.get("user", "").lower() != self.account.owner:
                return
            key = channel if channel != "activeAssetData" else f'{channel}:{data["coin"].lower()}'
            subscribers = tuple(self.active_subscriptions.get(key, ()))
        frame["data"] = self.adapt(channel, data)
        self._dispatch(subscribers, frame)
