"""USB Serial-to-WebSocket bridge for Arduino Uno / Nano / Mega boards."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from typing import Any, Optional, Protocol

import serial
import websockets


class SerialLineTransport(Protocol):
    """Minimal synchronous line I/O contract so real pyserial and mock streams share logic."""

    def write_line(self, line: str) -> None: ...
    def read_line(self, timeout_seconds: float) -> Optional[str]: ...
    def close(self) -> None: ...


class PySerialTransport:
    """pyserial wrapper for USB-connected Arduino boards."""

    def __init__(self, port: str, baudrate: int = 115200, timeout: float = 2.0) -> None:
        self._ser = serial.Serial(port=port, baudrate=baudrate, timeout=timeout)

    def write_line(self, line: str) -> None:
        data = (line.rstrip("\r\n") + "\n").encode("ascii")
        self._ser.write(data)
        self._ser.flush()

    def read_line(self, timeout_seconds: float) -> Optional[str]:
        self._ser.timeout = timeout_seconds
        raw = self._ser.readline()
        if not raw:
            return None
        return raw.decode("ascii", errors="ignore").strip()

    def close(self) -> None:
        if self._ser.is_open:
            self._ser.close()


def format_arduino_command(request_id: str, action: str, params: dict[str, Any]) -> str:
    """Translate a Hub JSON command into the compact Arduino Serial line format."""
    if action == "digital_write":
        return f"CMD {request_id} digital_write {int(params['pin'])} {int(params['value'])}"
    if action == "pwm_set":
        return f"CMD {request_id} pwm_set {int(params['pin'])} {int(params['value'])}"
    if action == "read_sensors":
        return f"CMD {request_id} read_sensors"
    raise ValueError(f"Unsupported Arduino bridge action: {action}")


def parse_arduino_response(line: str) -> Optional[dict[str, Any]]:
    """Parse a 'RES {...}' line returned by arduino_serial.ino."""
    cleaned = line.strip()
    if not cleaned.startswith("RES "):
        return None
    payload = json.loads(cleaned[4:].strip())
    return {
        "type": "result",
        "request_id": str(payload.get("request_id", "")),
        "ok": bool(payload.get("ok", False)),
        "data": payload.get("data") if isinstance(payload.get("data"), dict) else {},
        "error": payload.get("error"),
    }


def build_registration_payload(device_id: str, name: str) -> dict[str, Any]:
    return {
        "type": "register",
        "device_id": device_id,
        "name": name,
        "board_type": "arduino",
        "transport": "serial_bridge",
        "tags": ["arduino", "usb", "gpio"],
        "capabilities": [
            {
                "action": "digital_write",
                "description": "Set Arduino digital pin (2..13) to 0 (LOW) or 1 (HIGH)",
                "params": {
                    "pin": {"type": "integer", "min_value": 2, "max_value": 13},
                    "value": {"type": "integer", "choices": [0, 1]},
                },
            },
            {
                "action": "pwm_set",
                "description": "Set Arduino PWM pin (3,5,6,9,10,11) duty 0..255",
                "params": {
                    "pin": {"type": "integer", "choices": [3, 5, 6, 9, 10, 11]},
                    "value": {"type": "integer", "min_value": 0, "max_value": 255},
                },
            },
            {
                "action": "read_sensors",
                "description": "Read analog pins A0..A3 and Arduino uptime",
                "params": {},
            },
        ],
        "state": {"pin_13": 0},
        "telemetry": {},
    }


async def execute_over_serial(
    transport: SerialLineTransport,
    request_id: str,
    action: str,
    params: dict[str, Any],
    timeout_seconds: float = 4.0,
) -> dict[str, Any]:
    """Send a single command over serial and wait for the matching RES JSON line."""
    try:
        cmd_line = format_arduino_command(request_id, action, params)
    except (KeyError, ValueError) as exc:
        return {
            "type": "result",
            "request_id": request_id,
            "ok": False,
            "data": {},
            "error": str(exc),
        }

    def _roundtrip() -> dict[str, Any]:
        transport.write_line(cmd_line)
        for _ in range(5):
            line = transport.read_line(timeout_seconds)
            if line is None:
                break
            parsed = parse_arduino_response(line)
            if parsed is not None and parsed["request_id"] == request_id:
                return parsed
        return {
            "type": "result",
            "request_id": request_id,
            "ok": False,
            "data": {},
            "error": "No valid response received from Arduino over serial.",
        }

    return await asyncio.to_thread(_roundtrip)


async def run_bridge(
    hub_ws_url: str,
    device_id: str,
    name: str,
    transport: SerialLineTransport,
    token: Optional[str] = None,
) -> None:
    """Keep the Arduino linked to the AI-to-IoT Hub over WebSocket with auto-reconnect."""
    url = f"{hub_ws_url.rstrip('/')}/ws/device/{device_id}"
    if token:
        url += f"?token={token}"

    while True:
        try:
            async with websockets.connect(url) as ws:
                await ws.send(json.dumps(build_registration_payload(device_id, name)))
                print(f"[ARDUINO-BRIDGE] Connected {device_id} -> {hub_ws_url}")

                async for raw_msg in ws:
                    msg = json.loads(raw_msg)
                    if msg.get("type") != "command":
                        continue
                    result = await execute_over_serial(
                        transport=transport,
                        request_id=str(msg.get("request_id", "")),
                        action=str(msg.get("action", "")),
                        params=msg.get("params") or {},
                    )
                    await ws.send(json.dumps(result))
        except Exception as exc:
            print(f"[ARDUINO-BRIDGE] Disconnected ({exc}); reconnecting in 3s...")
            await asyncio.sleep(3)


def main() -> None:
    parser = argparse.ArgumentParser(description="Bridge an Arduino over USB Serial to AI-to-IoT Hub")
    parser.add_argument("--port", required=True, help="Serial port (e.g. /dev/ttyUSB0, /dev/ttyACM0, COM3)")
    parser.add_argument("--baud", type=int, default=115200, help="Baud rate (default: 115200)")
    parser.add_argument("--hub", default=os.getenv("IOT_HUB_WS", "ws://127.0.0.1:8080"), help="Hub WebSocket base URL")
    parser.add_argument("--device-id", default="arduino-uno-1", help="Unique device ID")
    parser.add_argument("--name", default="Arduino Uno USB Bridge", help="Friendly display name")
    parser.add_argument("--token", default=os.getenv("IOT_HUB_TOKEN", ""), help="Optional hub auth token")
    args = parser.parse_args()

    transport = PySerialTransport(port=args.port, baudrate=args.baud)
    try:
        # Arduino resets briefly when serial port opens
        import time

        time.sleep(2.0)
        asyncio.run(run_bridge(args.hub, args.device_id, args.name, transport, token=args.token or None))
    finally:
        transport.close()


if __name__ == "__main__":
    main()
