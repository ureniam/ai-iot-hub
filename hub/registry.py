"""Device registry, transport router, command dispatcher, and live event bus."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional

from starlette.websockets import WebSocket

from hub.protocol import CommandResult, DeviceRegistration, utc_now_iso
from hub.security import CommandValidationError, RateLimitExceededError, SecurityGuard


@dataclass
class DeviceSession:
    """Live runtime state for a single registered IoT device."""

    registration: DeviceRegistration
    online: bool = True
    connected_at: str = field(default_factory=utc_now_iso)
    last_seen_monotonic: float = field(default_factory=time.monotonic)
    last_seen_iso: str = field(default_factory=utc_now_iso)
    state: dict[str, Any] = field(default_factory=dict)
    telemetry: dict[str, Any] = field(default_factory=dict)
    websocket: Optional[WebSocket] = None
    http_queue: deque[dict[str, Any]] = field(default_factory=deque)
    http_wakeup: asyncio.Event = field(default_factory=asyncio.Event)

    def to_summary(self, online_override: Optional[bool] = None) -> dict[str, Any]:
        is_online = self.online if online_override is None else online_override
        return {
            "device_id": self.registration.device_id,
            "name": self.registration.name,
            "board_type": self.registration.board_type,
            "transport": self.registration.transport,
            "tags": list(self.registration.tags),
            "online": is_online,
            "connected_at": self.connected_at,
            "last_seen": self.last_seen_iso,
            "capabilities": [cap.model_dump() for cap in self.registration.capabilities],
            "state": dict(self.state),
            "telemetry": dict(self.telemetry),
        }


class DeviceRegistry:
    """Manages WebSocket and HTTP-polling IoT devices and dispatches commands safely."""

    def __init__(
        self,
        security: SecurityGuard,
        http_online_ttl_seconds: float = 30.0,
    ) -> None:
        self.security = security
        self.http_online_ttl_seconds = http_online_ttl_seconds
        self._devices: dict[str, DeviceSession] = {}
        self._pending_futures: dict[str, asyncio.Future[CommandResult]] = {}
        self._event_subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def _is_effectively_online(self, session: DeviceSession) -> bool:
        if session.websocket is not None:
            return session.online
        if session.registration.transport == "http_poll":
            age = time.monotonic() - session.last_seen_monotonic
            return session.online and age <= self.http_online_ttl_seconds
        return session.online

    async def register_device(
        self,
        registration: DeviceRegistration,
        websocket: Optional[WebSocket] = None,
    ) -> dict[str, Any]:
        """Register or refresh an IoT device connection."""
        now_mono = time.monotonic()
        now_iso = utc_now_iso()
        existing = self._devices.get(registration.device_id)
        if existing is None:
            session = DeviceSession(
                registration=registration,
                online=True,
                connected_at=now_iso,
                last_seen_monotonic=now_mono,
                last_seen_iso=now_iso,
                state=dict(registration.state),
                telemetry=dict(registration.telemetry),
                websocket=websocket,
            )
            self._devices[registration.device_id] = session
        else:
            existing.registration = registration
            existing.online = True
            existing.last_seen_monotonic = now_mono
            existing.last_seen_iso = now_iso
            existing.websocket = websocket
            if registration.state:
                existing.state.update(registration.state)
            if registration.telemetry:
                existing.telemetry.update(registration.telemetry)
            session = existing

        summary = session.to_summary(online_override=True)
        await self.publish_event({"event": "device_online", "device": summary})
        return summary

    async def mark_offline(
        self,
        device_id: str,
        websocket: Optional[WebSocket] = None,
    ) -> None:
        """Mark a device offline (guards against stale disconnect racing a new reconnect)."""
        session = self._devices.get(device_id)
        if session is None:
            return
        if websocket is not None and session.websocket is not websocket:
            return
        session.online = False
        session.websocket = None
        await self.publish_event(
            {"event": "device_offline", "device": session.to_summary(online_override=False)}
        )

    async def update_telemetry(
        self,
        device_id: str,
        telemetry: dict[str, Any],
        state: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        """Update sensor telemetry and/or pin state for a device."""
        session = self._devices.get(device_id)
        if session is None:
            return None
        session.last_seen_monotonic = time.monotonic()
        session.last_seen_iso = utc_now_iso()
        session.online = True
        if telemetry:
            session.telemetry.update(telemetry)
        if state:
            session.state.update(state)
        summary = session.to_summary(online_override=True)
        await self.publish_event({"event": "telemetry", "device": summary})
        return summary

    def list_devices(self, tag: Optional[str] = None) -> list[dict[str, Any]]:
        """Return summaries of all known devices, optionally filtered by tag."""
        result: list[dict[str, Any]] = []
        for session in self._devices.values():
            if tag and tag not in session.registration.tags:
                continue
            result.append(session.to_summary(online_override=self._is_effectively_online(session)))
        result.sort(key=lambda item: (not item["online"], item["device_id"]))
        return result

    def get_device(self, device_id: str) -> Optional[dict[str, Any]]:
        """Return detailed state for a single device."""
        session = self._devices.get(device_id)
        if session is None:
            return None
        return session.to_summary(online_override=self._is_effectively_online(session))

    async def send_command(
        self,
        device_id: str,
        action: str,
        params: Optional[dict[str, Any]] = None,
        source: str = "api",
        confirm: bool = False,
        timeout_seconds: float = 10.0,
    ) -> CommandResult:
        """Validate, route, and await execution of a hardware command."""
        request_id = uuid.uuid4().hex[:12]
        raw_params = dict(params or {})

        session = self._devices.get(device_id)
        if session is None:
            err = f"Unknown device '{device_id}'."
            self.security.record_audit(source, device_id, action, raw_params, False, err)
            return CommandResult(request_id=request_id, device_id=device_id, ok=False, error=err)

        if not self._is_effectively_online(session):
            err = f"Device '{device_id}' is currently offline."
            self.security.record_audit(source, device_id, action, raw_params, False, err)
            return CommandResult(request_id=request_id, device_id=device_id, ok=False, error=err)

        try:
            self.security.check_rate_limit(f"{source}:{device_id}")
            validated_params = self.security.validate_command(
                session.registration.capabilities,
                action=action,
                params=raw_params,
                confirm=confirm,
            )
        except (CommandValidationError, RateLimitExceededError) as exc:
            err = str(exc)
            self.security.record_audit(source, device_id, action, raw_params, False, err)
            return CommandResult(request_id=request_id, device_id=device_id, ok=False, error=err)

        payload = {
            "type": "command",
            "request_id": request_id,
            "action": action,
            "params": validated_params,
        }

        loop = asyncio.get_running_loop()
        future: asyncio.Future[CommandResult] = loop.create_future()
        self._pending_futures[request_id] = future
        started = time.monotonic()

        try:
            if session.websocket is not None:
                await session.websocket.send_json(payload)
            elif session.registration.transport == "http_poll":
                session.http_queue.append(payload)
                session.http_wakeup.set()
            else:
                raise RuntimeError(
                    f"Device '{device_id}' has no active transport handler ({session.registration.transport})."
                )

            result = await asyncio.wait_for(future, timeout=timeout_seconds)
            result.latency_ms = round((time.monotonic() - started) * 1000.0, 2)
        except asyncio.TimeoutError:
            result = CommandResult(
                request_id=request_id,
                device_id=device_id,
                ok=False,
                error=f"Timed out after {timeout_seconds:.1f}s waiting for device '{device_id}'.",
                latency_ms=round((time.monotonic() - started) * 1000.0, 2),
            )
        except Exception as exc:
            result = CommandResult(
                request_id=request_id,
                device_id=device_id,
                ok=False,
                error=f"Transport failure: {exc}",
                latency_ms=round((time.monotonic() - started) * 1000.0, 2),
            )
        finally:
            self._pending_futures.pop(request_id, None)

        detail = "ok" if result.ok else (result.error or "device error")
        self.security.record_audit(source, device_id, action, validated_params, result.ok, detail)
        await self.publish_event(
            {
                "event": "command_result",
                "source": source,
                "action": action,
                "params": validated_params,
                "result": result.model_dump(),
            }
        )
        return result

    async def pop_http_commands(
        self,
        device_id: str,
        wait_seconds: float = 0.0,
    ) -> list[dict[str, Any]]:
        """Dequeue pending commands for an HTTP-polling device (supports optional long-poll)."""
        session = self._devices.get(device_id)
        if session is None:
            return []

        session.last_seen_monotonic = time.monotonic()
        session.last_seen_iso = utc_now_iso()
        session.online = True

        if not session.http_queue and wait_seconds > 0:
            session.http_wakeup.clear()
            try:
                await asyncio.wait_for(session.http_wakeup.wait(), timeout=min(wait_seconds, 20.0))
            except asyncio.TimeoutError:
                pass
            session.last_seen_monotonic = time.monotonic()
            session.last_seen_iso = utc_now_iso()

        commands: list[dict[str, Any]] = []
        while session.http_queue:
            commands.append(session.http_queue.popleft())
        return commands

    async def resolve_command_result(
        self,
        device_id: str,
        request_id: str,
        ok: bool,
        data: Optional[dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> bool:
        """Complete a pending command future when a device acknowledges execution."""
        session = self._devices.get(device_id)
        payload_data = dict(data or {})
        if session is not None:
            session.last_seen_monotonic = time.monotonic()
            session.last_seen_iso = utc_now_iso()
            session.online = True
            if isinstance(payload_data.get("state"), dict):
                session.state.update(payload_data["state"])
            if isinstance(payload_data.get("telemetry"), dict):
                session.telemetry.update(payload_data["telemetry"])
            await self.publish_event(
                {"event": "device_state", "device": session.to_summary(online_override=True)}
            )

        future = self._pending_futures.get(request_id)
        if future is None or future.done():
            return False

        future.set_result(
            CommandResult(
                request_id=request_id,
                device_id=device_id,
                ok=ok,
                data=payload_data,
                error=error,
            )
        )
        return True

    async def broadcast_command(
        self,
        action: str,
        params: Optional[dict[str, Any]] = None,
        tag: Optional[str] = None,
        source: str = "api",
        confirm: bool = False,
        timeout_seconds: float = 10.0,
    ) -> list[CommandResult]:
        """Dispatch a command concurrently to all online devices that support the action."""
        targets = [
            session.registration.device_id
            for session in self._devices.values()
            if self._is_effectively_online(session)
            and (tag is None or tag in session.registration.tags)
            and any(cap.action == action for cap in session.registration.capabilities)
        ]
        if not targets:
            return []
        tasks = [
            self.send_command(
                device_id=target_id,
                action=action,
                params=params,
                source=source,
                confirm=confirm,
                timeout_seconds=timeout_seconds,
            )
            for target_id in targets
        ]
        return list(await asyncio.gather(*tasks))

    def subscribe_events(self) -> asyncio.Queue[dict[str, Any]]:
        """Subscribe a dashboard WebSocket listener to live hub events."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self._event_subscribers.add(queue)
        return queue

    def unsubscribe_events(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._event_subscribers.discard(queue)

    async def publish_event(self, event: dict[str, Any]) -> None:
        stale: list[asyncio.Queue[dict[str, Any]]] = []
        for queue in list(self._event_subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                stale.append(queue)
        for queue in stale:
            self._event_subscribers.discard(queue)
