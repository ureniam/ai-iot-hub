"""Starlette ASGI server for the Universal AI-to-IoT Hub."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Optional

from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from hub.ai_assistant import AIAssistant, AIConfig
from hub.protocol import (
    CommandRequest,
    DeviceCommandAck,
    DeviceRegistration,
    TelemetryUpdate,
)
from hub.registry import DeviceRegistry
from hub.security import SecurityGuard

BASE_DIR = Path(__file__).resolve().parent.parent
WEB_INDEX = BASE_DIR / "web" / "index.html"
FIRMWARE_TEMPLATES: dict[str, Path] = {
    "esp8266": BASE_DIR / "devices" / "esp8266_nodemcu" / "esp8266_nodemcu.ino",
    "esp32": BASE_DIR / "devices" / "esp32" / "esp32_client.ino",
    "arduino": BASE_DIR / "devices" / "arduino_serial" / "arduino_serial.ino",
}


def _extract_token(headers: Any, query_params: Any) -> Optional[str]:
    auth_header = headers.get("authorization") or ""
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    api_key = headers.get("x-api-key")
    if api_key:
        return api_key.strip()
    return query_params.get("token")


def create_app(
    security: Optional[SecurityGuard] = None,
    ai_config: Optional[AIConfig] = None,
    http_online_ttl_seconds: float = 30.0,
    audit_log_path: Optional[Path] = None,
) -> Starlette:
    """Create and configure the AI-to-IoT Hub ASGI application."""
    guard = security or SecurityGuard(
        audit_log_path=audit_log_path or (BASE_DIR / "logs" / "audit.jsonl")
    )
    registry = DeviceRegistry(security=guard, http_online_ttl_seconds=http_online_ttl_seconds)
    assistant = AIAssistant(registry=registry, config=ai_config)

    def check_http_auth(request: Request) -> Optional[JSONResponse]:
        token = _extract_token(request.headers, request.query_params)
        if not guard.verify_token(token):
            return JSONResponse({"ok": False, "error": "Unauthorized: invalid or missing hub token."}, status_code=401)
        return None

    async def index_page(request: Request) -> Response:
        if WEB_INDEX.exists():
            return HTMLResponse(WEB_INDEX.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>AI-to-IoT Hub</h1><p>Dashboard file web/index.html not found.</p>")

    async def get_firmware_template(request: Request) -> Response:
        board = str(request.path_params.get("board", "")).strip().lower()
        target = FIRMWARE_TEMPLATES.get(board)
        if target is None or not target.exists():
            return JSONResponse(
                {"ok": False, "error": f"Unknown firmware board '{board}'."},
                status_code=404,
            )
        return PlainTextResponse(target.read_text(encoding="utf-8"))

    async def health(request: Request) -> JSONResponse:
        devices = registry.list_devices()
        online_count = sum(1 for item in devices if item["online"])
        return JSONResponse(
            {
                "ok": True,
                "service": "ai-iot-hub",
                "devices_total": len(devices),
                "devices_online": online_count,
                "auth_required": guard.hub_token is not None,
                "ai_mode": f"llm:{assistant.config.model}" if assistant.config.llm_enabled else "local",
            }
        )

    async def list_devices(request: Request) -> JSONResponse:
        denied = check_http_auth(request)
        if denied:
            return denied
        tag = request.query_params.get("tag")
        return JSONResponse({"ok": True, "devices": registry.list_devices(tag=tag)})

    async def get_device(request: Request) -> JSONResponse:
        denied = check_http_auth(request)
        if denied:
            return denied
        device_id = request.path_params["device_id"]
        device = registry.get_device(device_id)
        if device is None:
            return JSONResponse({"ok": False, "error": f"Device '{device_id}' not found."}, status_code=404)
        return JSONResponse({"ok": True, "device": device})

    async def send_command_endpoint(request: Request) -> JSONResponse:
        denied = check_http_auth(request)
        if denied:
            return denied
        device_id = request.path_params["device_id"]
        try:
            body = await request.json()
            cmd = CommandRequest.model_validate(body)
        except (json.JSONDecodeError, ValidationError) as exc:
            return JSONResponse({"ok": False, "error": f"Invalid command payload: {exc}"}, status_code=400)

        result = await registry.send_command(
            device_id=device_id,
            action=cmd.action,
            params=cmd.params,
            source="api",
            confirm=cmd.confirm,
            timeout_seconds=cmd.timeout_seconds,
        )
        status_code = 200 if result.ok else 400
        return JSONResponse(result.model_dump(), status_code=status_code)

    # --- HTTP-polling device endpoints (ESP8266 / NodeMCU / ESP32 without WS library) ---

    async def http_register_device(request: Request) -> JSONResponse:
        denied = check_http_auth(request)
        if denied:
            return denied
        device_id = request.path_params["device_id"]
        try:
            body = await request.json()
            body.setdefault("device_id", device_id)
            body.setdefault("transport", "http_poll")
            reg = DeviceRegistration.model_validate(body)
        except (json.JSONDecodeError, ValidationError) as exc:
            return JSONResponse({"ok": False, "error": f"Invalid registration: {exc}"}, status_code=400)
        summary = await registry.register_device(reg, websocket=None)
        return JSONResponse({"ok": True, "device": summary})

    async def http_poll_commands(request: Request) -> JSONResponse:
        denied = check_http_auth(request)
        if denied:
            return denied
        device_id = request.path_params["device_id"]
        if registry.get_device(device_id) is None:
            return JSONResponse(
                {"ok": False, "error": "Device not registered. Call /register first.", "commands": []},
                status_code=404,
            )
        try:
            wait = float(request.query_params.get("wait", "0"))
        except ValueError:
            wait = 0.0
        commands = await registry.pop_http_commands(device_id, wait_seconds=max(0.0, min(wait, 20.0)))
        return JSONResponse({"ok": True, "commands": commands})

    async def http_report_result(request: Request) -> JSONResponse:
        denied = check_http_auth(request)
        if denied:
            return denied
        device_id = request.path_params["device_id"]
        try:
            body = await request.json()
            ack = DeviceCommandAck.model_validate(body)
        except (json.JSONDecodeError, ValidationError) as exc:
            return JSONResponse({"ok": False, "error": f"Invalid ack payload: {exc}"}, status_code=400)
        matched = await registry.resolve_command_result(
            device_id=device_id,
            request_id=ack.request_id,
            ok=ack.ok,
            data=ack.data,
            error=ack.error,
        )
        return JSONResponse({"ok": True, "matched": matched})

    async def http_push_telemetry(request: Request) -> JSONResponse:
        denied = check_http_auth(request)
        if denied:
            return denied
        device_id = request.path_params["device_id"]
        try:
            body = await request.json()
            update = TelemetryUpdate.model_validate(body)
        except (json.JSONDecodeError, ValidationError) as exc:
            return JSONResponse({"ok": False, "error": f"Invalid telemetry payload: {exc}"}, status_code=400)
        summary = await registry.update_telemetry(device_id, update.telemetry, update.state)
        if summary is None:
            return JSONResponse({"ok": False, "error": f"Device '{device_id}' not registered."}, status_code=404)
        return JSONResponse({"ok": True, "device": summary})

    # --- AI Assistant & Tool Bridge endpoints ---

    async def ai_chat_endpoint(request: Request) -> JSONResponse:
        denied = check_http_auth(request)
        if denied:
            return denied
        try:
            body = await request.json()
        except json.JSONDecodeError as exc:
            return JSONResponse({"ok": False, "error": f"Invalid JSON: {exc}"}, status_code=400)
        message = str(body.get("message", ""))
        history = body.get("history") if isinstance(body.get("history"), list) else []
        force_local = bool(body.get("force_local", False))
        result = await assistant.chat(message=message, history=history, force_local=force_local)
        return JSONResponse({"ok": True, **result})

    async def list_tools_endpoint(request: Request) -> JSONResponse:
        denied = check_http_auth(request)
        if denied:
            return denied
        return JSONResponse({"ok": True, "tools": assistant.tool_schemas()})

    async def call_tool_endpoint(request: Request) -> JSONResponse:
        denied = check_http_auth(request)
        if denied:
            return denied
        try:
            body = await request.json()
        except json.JSONDecodeError as exc:
            return JSONResponse({"ok": False, "error": f"Invalid JSON: {exc}"}, status_code=400)
        name = str(body.get("name", "")).strip()
        arguments = body.get("arguments") if isinstance(body.get("arguments"), dict) else {}
        result = await assistant.execute_tool(name=name, arguments=arguments, source="tool_api")
        return JSONResponse(result)

    async def audit_endpoint(request: Request) -> JSONResponse:
        denied = check_http_auth(request)
        if denied:
            return denied
        try:
            limit = int(request.query_params.get("limit", "50"))
        except ValueError:
            limit = 50
        return JSONResponse({"ok": True, "entries": guard.recent_audit(limit=limit)})

    # --- WebSocket Device Transport (Raspberry Pi, ESP32/8266 WS, Serial Bridge, Simulator) ---

    async def device_websocket(websocket: WebSocket) -> None:
        token = _extract_token(websocket.headers, websocket.query_params)
        if not guard.verify_token(token):
            await websocket.close(code=4401, reason="Unauthorized")
            return

        device_id = websocket.path_params["device_id"]
        await websocket.accept()
        registered = False

        try:
            while True:
                msg = await websocket.receive_json()
                msg_type = msg.get("type")

                if msg_type == "register":
                    payload = dict(msg)
                    payload.pop("type", None)
                    payload.setdefault("device_id", device_id)
                    payload.setdefault("transport", "websocket")
                    reg = DeviceRegistration.model_validate(payload)
                    await registry.register_device(reg, websocket=websocket)
                    registered = True
                    await websocket.send_json({"type": "registered", "device_id": reg.device_id})

                elif msg_type == "telemetry":
                    await registry.update_telemetry(
                        device_id=device_id,
                        telemetry=msg.get("telemetry") or {},
                        state=msg.get("state"),
                    )

                elif msg_type == "result":
                    await registry.resolve_command_result(
                        device_id=device_id,
                        request_id=str(msg.get("request_id", "")),
                        ok=bool(msg.get("ok", True)),
                        data=msg.get("data") if isinstance(msg.get("data"), dict) else {},
                        error=msg.get("error"),
                    )

                elif msg_type == "ping":
                    await registry.update_telemetry(device_id, {}, None)
                    await websocket.send_json({"type": "pong"})

                else:
                    await websocket.send_json(
                        {"type": "error", "error": f"Unknown message type '{msg_type}'."}
                    )

        except WebSocketDisconnect:
            pass
        except (ValidationError, ValueError, KeyError) as exc:
            try:
                await websocket.send_json({"type": "error", "error": str(exc)})
                await websocket.close(code=1003)
            except Exception:
                pass
        finally:
            if registered:
                await registry.mark_offline(device_id, websocket=websocket)

    async def events_websocket(websocket: WebSocket) -> None:
        token = _extract_token(websocket.headers, websocket.query_params)
        if not guard.verify_token(token):
            await websocket.close(code=4401, reason="Unauthorized")
            return
        await websocket.accept()
        queue = registry.subscribe_events()
        try:
            await websocket.send_json({"event": "snapshot", "devices": registry.list_devices()})
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=25.0)
                    await websocket.send_json(event)
                except asyncio.TimeoutError:
                    await websocket.send_json({"event": "heartbeat"})
        except WebSocketDisconnect:
            pass
        finally:
            registry.unsubscribe_events(queue)

    routes = [
        Route("/", index_page, methods=["GET"]),
        Route("/api/health", health, methods=["GET"]),
        Route("/api/firmware/{board}", get_firmware_template, methods=["GET"]),
        Route("/api/devices", list_devices, methods=["GET"]),
        Route("/api/devices/{device_id}", get_device, methods=["GET"]),
        Route("/api/devices/{device_id}/command", send_command_endpoint, methods=["POST"]),
        Route("/api/devices/{device_id}/register", http_register_device, methods=["POST"]),
        Route("/api/devices/{device_id}/poll", http_poll_commands, methods=["GET"]),
        Route("/api/devices/{device_id}/result", http_report_result, methods=["POST"]),
        Route("/api/devices/{device_id}/telemetry", http_push_telemetry, methods=["POST"]),
        Route("/api/chat", ai_chat_endpoint, methods=["POST"]),
        Route("/api/tools", list_tools_endpoint, methods=["GET"]),
        Route("/api/tools/call", call_tool_endpoint, methods=["POST"]),
        Route("/api/audit", audit_endpoint, methods=["GET"]),
        WebSocketRoute("/ws/device/{device_id}", device_websocket),
        WebSocketRoute("/ws/events", events_websocket),
    ]

    app = Starlette(
        routes=routes,
        middleware=[
            Middleware(
                CORSMiddleware,
                allow_origins=["*"],
                allow_methods=["*"],
                allow_headers=["*"],
            )
        ],
    )
    app.state.registry = registry
    app.state.security = guard
    app.state.assistant = assistant
    return app
