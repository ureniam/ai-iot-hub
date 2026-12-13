"""Automated unit and live integration tests for Fana AI-to-IoT Hub."""

from __future__ import annotations

import asyncio
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Optional

import httpx
import uvicorn
import websockets

from bridges.arduino_serial_bridge import (
    execute_over_serial,
    format_arduino_command,
    parse_arduino_response,
)
from devices.raspberry_pi.rpi_agent import RaspberryPiHardware
from hub.ai_assistant import AIAssistant, AIConfig
from hub.protocol import Capability, DeviceRegistration, ParamSpec
from hub.registry import DeviceRegistry
from hub.security import CommandValidationError, SecurityGuard
from hub.server import create_app


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _LiveHubServer:
    """Runs the real Starlette/Uvicorn ASGI server in a background thread for integration tests."""

    def __init__(self, app: Any) -> None:
        self.port = _find_free_port()
        self.base_http = f"http://127.0.0.1:{self.port}"
        self.base_ws = f"ws://127.0.0.1:{self.port}"
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def start(self) -> None:
        self._thread.start()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            try:
                resp = httpx.get(f"{self.base_http}/api/health", timeout=0.5)
                if resp.status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.05)
        raise RuntimeError("Live Hub server did not start in time.")

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5.0)


class _MockSerialTransport:
    """In-memory stand-in for an Arduino running arduino_serial.ino."""

    def __init__(self) -> None:
        self.sent_lines: list[str] = []
        self._reply_queue: list[str] = []

    def write_line(self, line: str) -> None:
        self.sent_lines.append(line)
        parts = line.split()
        if len(parts) >= 3 and parts[0] == "CMD":
            req_id = parts[1]
            action = parts[2]
            if action == "digital_write" and len(parts) == 5:
                pin, val = int(parts[3]), int(parts[4])
                self._reply_queue.append(
                    f'RES {{"request_id":"{req_id}","ok":true,"data":{{"pin":{pin},"value":{val}}}}}'
                )
            elif action == "pwm_set" and len(parts) == 5:
                pin, val = int(parts[3]), int(parts[4])
                self._reply_queue.append(
                    f'RES {{"request_id":"{req_id}","ok":true,"data":{{"pin":{pin},"value":{val}}}}}'
                )
            elif action == "read_sensors":
                self._reply_queue.append(
                    f'RES {{"request_id":"{req_id}","ok":true,"data":{{"telemetry":{{"a0":512,"uptime_sec":42}}}}}}'
                )

    def read_line(self, timeout_seconds: float) -> Optional[str]:
        if not self._reply_queue:
            return None
        return self._reply_queue.pop(0)

    def close(self) -> None:
        pass


class TestSecurityAndValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.guard = SecurityGuard(hub_token="secret-123", rate_limit_per_minute=10)
        self.caps = [
            Capability(
                action="relay_set",
                params={
                    "channel": ParamSpec(type="integer", min_value=1, max_value=4),
                    "state": ParamSpec(type="string", choices=["on", "off"]),
                },
            ),
            Capability(
                action="reboot",
                dangerous=True,
                params={},
            ),
        ]

    def test_token_verification(self) -> None:
        self.assertTrue(self.guard.verify_token("secret-123"))
        self.assertFalse(self.guard.verify_token("wrong"))
        self.assertFalse(self.guard.verify_token(None))

    def test_valid_command_passes(self) -> None:
        cleaned = self.guard.validate_command(
            self.caps, "relay_set", {"channel": 2, "state": "on"}
        )
        self.assertEqual(cleaned, {"channel": 2, "state": "on"})

    def test_rejects_bool_as_integer_and_out_of_range(self) -> None:
        with self.assertRaises(CommandValidationError):
            self.guard.validate_command(self.caps, "relay_set", {"channel": True, "state": "on"})
        with self.assertRaises(CommandValidationError):
            self.guard.validate_command(self.caps, "relay_set", {"channel": 9, "state": "on"})
        with self.assertRaises(CommandValidationError):
            self.guard.validate_command(self.caps, "unknown_action", {})

    def test_dangerous_action_requires_confirm(self) -> None:
        with self.assertRaises(CommandValidationError):
            self.guard.validate_command(self.caps, "reboot", {}, confirm=False)
        self.assertEqual(self.guard.validate_command(self.caps, "reboot", {}, confirm=True), {})


class TestArduinoAndRpiAdapters(unittest.IsolatedAsyncioTestCase):
    async def test_arduino_serial_bridge_roundtrip(self) -> None:
        self.assertEqual(
            format_arduino_command("r1", "digital_write", {"pin": 13, "value": 1}),
            "CMD r1 digital_write 13 1",
        )
        parsed = parse_arduino_response('RES {"request_id":"r1","ok":true,"data":{"pin":13,"value":1}}')
        assert parsed is not None
        self.assertTrue(parsed["ok"])

        mock_serial = _MockSerialTransport()
        res_write = await execute_over_serial(mock_serial, "req-1", "digital_write", {"pin": 13, "value": 1})
        self.assertTrue(res_write["ok"])
        self.assertEqual(res_write["data"], {"pin": 13, "value": 1})

        res_sensors = await execute_over_serial(mock_serial, "req-2", "read_sensors", {})
        self.assertTrue(res_sensors["ok"])
        self.assertEqual(res_sensors["data"]["telemetry"]["a0"], 512)

    async def test_rpi_hardware_dry_run(self) -> None:
        hw = RaspberryPiHardware(dry_run=True)
        out = hw.gpio_write(17, 1)
        self.assertEqual(out["value"], 1)
        self.assertEqual(hw.pin_states["gpio_17"], 1)

        pwm = hw.pwm_set(18, 128)
        self.assertEqual(pwm["value"], 128)
        with self.assertRaises(ValueError):
            hw.gpio_write(99, 1)


class TestAIToolCallingLoop(unittest.IsolatedAsyncioTestCase):
    async def test_openai_compatible_tool_calling_end_to_end(self) -> None:
        guard = SecurityGuard(hub_token="")
        registry = DeviceRegistry(security=guard)

        # Register an HTTP-polling NodeMCU device
        reg = DeviceRegistration(
            device_id="nodemcu-test",
            name="NodeMCU Test Relays",
            board_type="esp8266",
            transport="http_poll",
            capabilities=[
                Capability(
                    action="relay_set",
                    params={
                        "channel": ParamSpec(type="integer", min_value=1, max_value=4),
                        "state": ParamSpec(type="string", choices=["on", "off"]),
                    },
                )
            ],
            state={"relay_1": False},
        )
        await registry.register_device(reg)

        # Background coroutine simulating the ESP8266 polling and acknowledging
        async def fake_esp_loop() -> None:
            cmds = await registry.pop_http_commands("nodemcu-test", wait_seconds=3.0)
            for cmd in cmds:
                await registry.resolve_command_result(
                    device_id="nodemcu-test",
                    request_id=cmd["request_id"],
                    ok=True,
                    data={"channel": 1, "on": True, "state": {"relay_1": True}},
                )

        esp_task = asyncio.create_task(fake_esp_loop())

        # Mock LLM server that does 2 tool calls (list_devices -> send_device_command) then replies
        call_counter = {"n": 0}

        def mock_llm_handler(request: httpx.Request) -> httpx.Response:
            call_counter["n"] += 1
            if call_counter["n"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "call_1",
                                            "type": "function",
                                            "function": {"name": "list_devices", "arguments": "{}"},
                                        }
                                    ],
                                }
                            }
                        ]
                    },
                )
            if call_counter["n"] == 2:
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "call_2",
                                            "type": "function",
                                            "function": {
                                                "name": "send_device_command",
                                                "arguments": json.dumps(
                                                    {
                                                        "device_id": "nodemcu-test",
                                                        "action": "relay_set",
                                                        "params": {"channel": 1, "state": "on"},
                                                    }
                                                ),
                                            },
                                        }
                                    ],
                                }
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "Relay 1 on nodemcu-test is now ON.",
                            }
                        }
                    ]
                },
            )

        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(mock_llm_handler))
        assistant = AIAssistant(
            registry=registry,
            config=AIConfig(base_url="https://mock.llm/v1", api_key="test-key", model="mock-gpt"),
            http_client=mock_client,
        )
        try:
            result = await assistant.chat("Please turn on light 1")
            await esp_task
        finally:
            await mock_client.aclose()

        self.assertEqual(result["reply"], "Relay 1 on nodemcu-test is now ON.")
        self.assertEqual(len(result["tool_calls"]), 2)
        self.assertTrue(result["tool_calls"][1]["result"]["ok"])
        dev = registry.get_device("nodemcu-test")
        assert dev is not None
        self.assertTrue(dev["state"]["relay_1"])


class TestLiveHubIntegration(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        audit_path = Path(self._tmp.name) / "audit.jsonl"
        self.token = "live-test-token"
        app = create_app(
            security=SecurityGuard(hub_token=self.token, audit_log_path=audit_path),
            ai_config=AIConfig(base_url="https://openrouter.ai/api/v1", api_key="", model="local"),
        )
        self.server = _LiveHubServer(app)
        self.server.start()
        self.headers = {"Authorization": f"Bearer {self.token}"}

    def tearDown(self) -> None:
        self.server.stop()
        self._tmp.cleanup()

    async def test_auth_http_poll_ws_and_local_ai_chat(self) -> None:
        async with httpx.AsyncClient(base_url=self.server.base_http, timeout=10.0) as client:
            # 1. Auth enforcement check
            unauth = await client.get("/api/devices")
            self.assertEqual(unauth.status_code, 401)

            # 2. HTTP long-poll device (ESP8266/NodeMCU flow)
            reg_resp = await client.post(
                "/api/devices/nodemcu-1/register",
                headers=self.headers,
                json={
                    "name": "NodeMCU 1",
                    "board_type": "esp8266",
                    "transport": "http_poll",
                    "capabilities": [
                        {
                            "action": "relay_set",
                            "params": {
                                "channel": {"type": "integer", "min_value": 1, "max_value": 4},
                                "state": {"type": "string", "choices": ["on", "off"]},
                            },
                        }
                    ],
                    "state": {"relay_1": False},
                },
            )
            self.assertEqual(reg_resp.status_code, 200)

            async def esp_poll_once() -> None:
                poll = await client.get("/api/devices/nodemcu-1/poll?wait=3", headers=self.headers)
                cmds = poll.json()["commands"]
                self.assertEqual(len(cmds), 1)
                req_id = cmds[0]["request_id"]
                await client.post(
                    "/api/devices/nodemcu-1/result",
                    headers=self.headers,
                    json={"request_id": req_id, "ok": True, "data": {"channel": 1, "on": True, "state": {"relay_1": True}}},
                )

            poll_task = asyncio.create_task(esp_poll_once())
            await asyncio.sleep(0.1)

            chat_resp = await client.post(
                "/api/chat",
                headers=self.headers,
                json={"message": "turn on light 1 on nodemcu-1", "force_local": True},
            )
            await poll_task
            self.assertEqual(chat_resp.status_code, 200)
            chat_body = chat_resp.json()
            self.assertTrue(chat_body["tool_calls"][0]["result"]["ok"])

            # 3. Real WebSocket device flow (Raspberry Pi / ESP32-WS)
            ws_url = f"{self.server.base_ws}/ws/device/rpi-test?token={self.token}"
            async with websockets.connect(ws_url) as ws:
                await ws.send(
                    json.dumps(
                        {
                            "type": "register",
                            "device_id": "rpi-test",
                            "name": "Raspberry Pi Test",
                            "board_type": "raspberry_pi",
                            "capabilities": [
                                {"action": "read_sensors", "params": {}},
                            ],
                        }
                    )
                )
                reg_ack = json.loads(await ws.recv())
                self.assertEqual(reg_ack["type"], "registered")

                async def rpi_responder() -> None:
                    cmd = json.loads(await ws.recv())
                    self.assertEqual(cmd["action"], "read_sensors")
                    await ws.send(
                        json.dumps(
                            {
                                "type": "result",
                                "request_id": cmd["request_id"],
                                "ok": True,
                                "data": {"telemetry": {"cpu_temp_c": 46.2}},
                            }
                        )
                    )

                rpi_task = asyncio.create_task(rpi_responder())
                tool_resp = await client.post(
                    "/api/tools/call",
                    headers=self.headers,
                    json={
                        "name": "send_device_command",
                        "arguments": {"device_id": "rpi-test", "action": "read_sensors", "params": {}},
                    },
                )
                await rpi_task
                self.assertEqual(tool_resp.status_code, 200)
                self.assertEqual(tool_resp.json()["data"]["telemetry"]["cpu_temp_c"], 46.2)

            # 3b. Firmware template download endpoint (allowlisted boards only)
            fw_ok = await client.get("/api/firmware/esp8266")
            self.assertEqual(fw_ok.status_code, 200)
            self.assertIn("ESP8266WiFi.h", fw_ok.text)
            fw_bad = await client.get("/api/firmware/nonexistent")
            self.assertEqual(fw_bad.status_code, 404)

            # 4. Audit log recorded commands
            audit = await client.get("/api/audit?limit=10", headers=self.headers)
            self.assertGreaterEqual(len(audit.json()["entries"]), 2)


if __name__ == "__main__":
    unittest.main()
