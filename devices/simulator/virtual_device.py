"""Multi-device hardware simulator (ESP8266 HTTP-poll + ESP32 WS + Raspberry Pi WS).

Run this alongside main.py to test the AI Assistant and Web Dashboard immediately
without plugging in physical boards.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
from typing import Any, Optional

import httpx
import websockets


async def simulate_esp8266_http(http_base: str, token: Optional[str]) -> None:
    """Simulates a NodeMCU/ESP8266 4-relay light controller over HTTP long-polling."""
    device_id = "nodemcu-livingroom"
    relays = {1: False, 2: False, 3: False, 4: False}
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    def make_state() -> dict[str, Any]:
        return {f"relay_{k}": v for k, v in relays.items()}

    def make_telemetry() -> dict[str, Any]:
        return {
            "analog_a0": random.randint(320, 410),
            "wifi_rssi": random.randint(-64, -48),
        }

    reg_payload = {
        "device_id": device_id,
        "name": "NodeMCU Living Room Lights (Simulated)",
        "board_type": "esp8266",
        "transport": "http_poll",
        "tags": ["lights", "livingroom", "esp8266"],
        "capabilities": [
            {
                "action": "relay_set",
                "description": "Turn relay/light channel 1-4 on, off, or toggle",
                "params": {
                    "channel": {"type": "integer", "min_value": 1, "max_value": 4},
                    "state": {"type": "string", "choices": ["on", "off", "toggle"]},
                },
            },
            {
                "action": "read_sensors",
                "description": "Read A0 light sensor, Wi-Fi RSSI, and relay states",
                "params": {},
            },
        ],
        "state": make_state(),
        "telemetry": make_telemetry(),
    }

    async with httpx.AsyncClient(timeout=15.0) as client:
        while True:
            try:
                await client.post(
                    f"{http_base.rstrip('/')}/api/devices/{device_id}/register",
                    headers=headers,
                    json=reg_payload,
                )
                print(f"[SIM] {device_id} registered via HTTP long-poll.")

                while True:
                    resp = await client.get(
                        f"{http_base.rstrip('/')}/api/devices/{device_id}/poll?wait=4",
                        headers=headers,
                    )
                    if resp.status_code == 404:
                        break
                    data = resp.json()
                    for cmd in data.get("commands", []):
                        req_id = cmd["request_id"]
                        action = cmd["action"]
                        params = cmd.get("params") or {}
                        ok = True
                        result_data: dict[str, Any] = {}
                        error = None

                        if action == "relay_set":
                            ch = int(params["channel"])
                            st = params["state"]
                            relays[ch] = (not relays[ch]) if st == "toggle" else (st == "on")
                            result_data = {"channel": ch, "on": relays[ch], "state": make_state()}
                        elif action == "read_sensors":
                            result_data = {"telemetry": make_telemetry(), "state": make_state()}
                        else:
                            ok = False
                            error = f"Unsupported action '{action}'"

                        await client.post(
                            f"{http_base.rstrip('/')}/api/devices/{device_id}/result",
                            headers=headers,
                            json={"request_id": req_id, "ok": ok, "data": result_data, "error": error},
                        )
            except Exception as exc:
                print(f"[SIM] {device_id} reconnecting ({exc})...")
                await asyncio.sleep(2)


async def simulate_esp32_ws(ws_base: str, token: Optional[str]) -> None:
    """Simulates an ESP32 climate sensor + PWM LED/fan controller over WebSocket."""
    device_id = "esp32-lab"
    pwm_val = 0
    led_on = False
    url = f"{ws_base.rstrip('/')}/ws/device/{device_id}"
    if token:
        url += f"?token={token}"

    def make_telemetry() -> dict[str, Any]:
        return {
            "temperature_c": round(25.5 + random.uniform(-0.8, 1.2), 1),
            "humidity_pct": round(58.0 + random.uniform(-2.0, 2.5), 1),
            "wifi_rssi": random.randint(-58, -44),
        }

    while True:
        try:
            async with websockets.connect(url) as ws:
                await ws.send(
                    json.dumps(
                        {
                            "type": "register",
                            "device_id": device_id,
                            "name": "ESP32 Lab Sensor & PWM (Simulated)",
                            "board_type": "esp32",
                            "transport": "websocket",
                            "tags": ["lab", "sensor", "pwm", "esp32"],
                            "capabilities": [
                                {
                                    "action": "pwm_set",
                                    "description": "Set fan or LED PWM brightness (0..255)",
                                    "params": {
                                        "channel": {"type": "integer", "min_value": 1, "max_value": 1},
                                        "value": {"type": "integer", "min_value": 0, "max_value": 255},
                                    },
                                },
                                {
                                    "action": "led_set",
                                    "description": "Toggle ESP32 status LED",
                                    "params": {
                                        "state": {"type": "string", "choices": ["on", "off", "toggle"]},
                                    },
                                },
                                {
                                    "action": "read_sensors",
                                    "description": "Read temperature, humidity, and state",
                                    "params": {},
                                },
                            ],
                            "state": {"pwm_1": pwm_val, "led": led_on},
                            "telemetry": make_telemetry(),
                        }
                    )
                )
                print(f"[SIM] {device_id} connected via WebSocket.")

                async def push_loop() -> None:
                    while True:
                        await asyncio.sleep(8)
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "telemetry",
                                    "telemetry": make_telemetry(),
                                    "state": {"pwm_1": pwm_val, "led": led_on},
                                }
                            )
                        )

                telem_task = asyncio.create_task(push_loop())
                try:
                    async for raw in ws:
                        msg = json.loads(raw)
                        if msg.get("type") != "command":
                            continue
                        req_id = msg["request_id"]
                        action = msg["action"]
                        params = msg.get("params") or {}
                        if action == "pwm_set":
                            pwm_val = max(0, min(255, int(params["value"])))
                            data = {"pwm_1": pwm_val, "state": {"pwm_1": pwm_val, "led": led_on}}
                        elif action == "led_set":
                            st = params["state"]
                            led_on = (not led_on) if st == "toggle" else (st == "on")
                            data = {"led": led_on, "state": {"pwm_1": pwm_val, "led": led_on}}
                        elif action == "read_sensors":
                            data = {"telemetry": make_telemetry(), "state": {"pwm_1": pwm_val, "led": led_on}}
                        else:
                            await ws.send(json.dumps({"type": "result", "request_id": req_id, "ok": False, "error": "Unknown action"}))
                            continue
                        await ws.send(json.dumps({"type": "result", "request_id": req_id, "ok": True, "data": data}))
                finally:
                    telem_task.cancel()
        except Exception as exc:
            print(f"[SIM] {device_id} reconnecting ({exc})...")
            await asyncio.sleep(2)


async def run_all(http_base: str, ws_base: str, token: Optional[str]) -> None:
    await asyncio.gather(
        simulate_esp8266_http(http_base, token),
        simulate_esp32_ws(ws_base, token),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run simulated ESP8266 & ESP32 devices against AI-to-IoT Hub")
    parser.add_argument("--http", default="http://127.0.0.1:8080", help="Hub HTTP URL")
    parser.add_argument("--ws", default="ws://127.0.0.1:8080", help="Hub WebSocket URL")
    parser.add_argument("--token", default=os.getenv("IOT_HUB_TOKEN", ""), help="Optional hub auth token")
    args = parser.parse_args()

    asyncio.run(run_all(args.http, args.ws, token=args.token or None))


if __name__ == "__main__":
    main()
