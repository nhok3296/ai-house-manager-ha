"""Async Home Assistant WebSocket client with automatic reconnection."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable

import websockets
from websockets.exceptions import WebSocketException

logger = logging.getLogger(__name__)

EventCallback = Callable[[dict[str, Any]], Awaitable[None]]


class HAWebSocketClient:
    """Maintains a persistent WebSocket subscription to Home Assistant events."""

    def __init__(
        self,
        base_url: str,
        token: str,
        on_event: EventCallback,
        on_reconnect: Callable[[], Awaitable[Any]] | None = None,
        reconnect_min_sec: float = 2.0,
        reconnect_max_sec: float = 60.0,
        heartbeat_sec: float = 30.0,
        event_types: tuple[str, ...] | list[str] = (
            "mobile_app_notification_action",
            "zalo_bot_message",
            "zalo_bot_message_received",
            "ai_house_manager_command",
            "state_changed",
        ),
        subscribe_timeout_sec: float = 15.0,
    ) -> None:
        self.ws_url = self._to_ws_url(base_url)
        self._token = token
        self._on_event = on_event
        self._on_reconnect = on_reconnect
        self._reconnect_min = reconnect_min_sec
        self._reconnect_max = reconnect_max_sec
        self._heartbeat_sec = heartbeat_sec
        self._subscribe_timeout_sec = max(1.0, float(subscribe_timeout_sec))
        raw_types = [str(e).strip() for e in event_types if str(e).strip()]
        if not raw_types:
            raw_types = ["state_changed"]
        # Always subscribe to state_changed LAST so high-volume state events don't flood earlier acks
        non_state = [e for e in raw_types if e != "state_changed"]
        self._event_types = tuple(non_state + (["state_changed"] if "state_changed" in raw_types else []))

        self._stop_event = asyncio.Event()
        self._connected = False
        self._last_message_ts: float = 0.0
        self._reconnect_count = 0
        self._msg_id = 1

    @staticmethod
    def _to_ws_url(base_url: str) -> str:
        url = base_url.rstrip("/")
        # Home Assistant Supervisor proxy exposes Core WebSocket at ws://supervisor/core/websocket (without /api)
        if url.endswith("/core") and "supervisor" in url:
            if url.startswith("https://"):
                return "wss://" + url[len("https://") :] + "/websocket"
            if url.startswith("http://"):
                return "ws://" + url[len("http://") :] + "/websocket"
        if url.startswith("https://"):
            return "wss://" + url[len("https://") :] + "/api/websocket"
        if url.startswith("http://"):
            return "ws://" + url[len("http://") :] + "/api/websocket"
        return url + "/api/websocket"

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def last_message_age_sec(self) -> float | None:
        if self._last_message_ts == 0.0:
            return None
        return max(0.0, time.time() - self._last_message_ts)

    @property
    def reconnect_count(self) -> int:
        return self._reconnect_count

    def stop(self) -> None:
        self._stop_event.set()

    def _next_id(self) -> int:
        current = self._msg_id
        self._msg_id += 1
        return current

    async def run_forever(self) -> None:
        """Connect, authenticate, subscribe to state_changed, and auto-reconnect."""
        backoff = self._reconnect_min
        while not self._stop_event.is_set():
            try:
                if not self._token or self._token == "replace_with_long_lived_access_token":
                    logger.warning("HA_TOKEN is not configured; WebSocket listener paused.")
                    await asyncio.sleep(5)
                    continue

                logger.info("Connecting to Home Assistant WebSocket: %s", self.ws_url)
                async with websockets.connect(
                    self.ws_url,
                    ping_interval=self._heartbeat_sec,
                    ping_timeout=self._heartbeat_sec,
                    max_size=10 * 1024 * 1024,
                ) as ws:
                    await self._authenticate(ws)
                    for ev_type in self._event_types:
                        await self._subscribe_events(ws, ev_type)
                    self._connected = True
                    self._last_message_ts = time.time()
                    backoff = self._reconnect_min
                    logger.info("Home Assistant WebSocket connected and subscribed.")
                    if self._reconnect_count > 0 and self._on_reconnect is not None:
                        try:
                            await self._on_reconnect()
                        except Exception:
                            logger.exception("Error in HA WebSocket on_reconnect callback")

                    ping_task = asyncio.create_task(self._app_ping_loop(ws), name="ha_ws_app_ping")
                    try:
                        async for raw in ws:
                            if self._stop_event.is_set():
                                break
                            self._last_message_ts = time.time()
                            await self._handle_message(raw)
                    finally:
                        ping_task.cancel()
                        try:
                            await ping_task
                        except asyncio.CancelledError:
                            pass

            except asyncio.CancelledError:
                break
            except (WebSocketException, OSError, ValueError, RuntimeError) as exc:
                self._connected = False
                self._reconnect_count += 1
                logger.warning(
                    "HA WebSocket disconnected (%s). Reconnecting in %.1fs...",
                    exc,
                    backoff,
                )
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, self._reconnect_max)
            finally:
                self._connected = False

    async def _authenticate(self, ws: Any) -> None:
        auth_req = json.loads(await ws.recv())
        if auth_req.get("type") != "auth_required":
            raise RuntimeError(f"Unexpected WebSocket greeting: {auth_req}")

        await ws.send(json.dumps({"type": "auth", "access_token": self._token}))
        auth_resp = json.loads(await ws.recv())
        if auth_resp.get("type") != "auth_ok":
            raise RuntimeError(f"HA WebSocket authentication failed: {auth_resp}")

    async def _subscribe_events(
        self,
        ws: Any,
        event_type: str,
        timeout_sec: float | None = None,
    ) -> None:
        sub_id = self._next_id()
        await ws.send(
            json.dumps(
                {
                    "id": sub_id,
                    "type": "subscribe_events",
                    "event_type": event_type,
                }
            )
        )
        eff_timeout = float(timeout_sec) if timeout_sec is not None else self._subscribe_timeout_sec
        deadline = time.monotonic() + eff_timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"Timed out waiting for subscribe ack for {event_type}")
            try:
                raw_msg = await asyncio.wait_for(ws.recv(), timeout=remaining)
            except asyncio.TimeoutError as exc:
                raise RuntimeError(f"Timed out waiting for subscribe ack for {event_type}") from exc
            ack = json.loads(raw_msg)
            if ack.get("type") == "result" and ack.get("id") == sub_id:
                if not ack.get("success", False):
                    raise RuntimeError(f"Failed to subscribe to {event_type}: {ack}")
                return

    async def _app_ping_loop(self, ws: Any) -> None:
        """Send periodic HA application-level ping so quiet nights never trigger false stale-WS warnings."""
        interval = max(10.0, float(self._heartbeat_sec))
        while not self._stop_event.is_set():
            await asyncio.sleep(interval)
            if self._stop_event.is_set():
                break
            try:
                await ws.send(json.dumps({"id": self._next_id(), "type": "ping"}))
            except Exception:
                break

    async def _handle_message(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            logger.debug("Non-JSON WebSocket message ignored")
            return

        if msg.get("type") == "pong":
            self._last_message_ts = time.time()
            return

        if msg.get("type") == "event" and "event" in msg:
            try:
                await self._on_event(msg["event"])
            except Exception:
                logger.exception("Error handling HA WebSocket event (connection kept alive)")
