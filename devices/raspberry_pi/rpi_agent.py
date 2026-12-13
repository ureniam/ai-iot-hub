"""Raspberry Pi WebSocket agent for the Universal AI-to-IoT Hub.

Automatically uses gpiozero if running on a Raspberry Pi, or safely falls back
to dry-run virtual GPIO state when tested on a regular Linux PC/server.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from typing import Any, Optional

import websockets

try:
    from gpiozero import OutputDevice, PWMOutputDevice  # type: ignore

    HAS_GPIOZERO = True
except Exception:
    HAS_GPIOZERO = False


SAFE_BCM_PINS = [4, 17, 18, 22, 23, 24, 25, 27]


class RaspberryPiHardware:
    """Hardware abstraction supporting real gpiozero or dry-run Linux simulation."""

    def __init__(self, dry_run: bool = False) -> None:
        self.dry_run = dry_run or not HAS_GPIOZERO
        self._digital_devices: dict[int, Any] = {}
        self._pwm_devices: dict[int, Any] = {}
        self.pin_states: dict[str, Any] = {}

    def gpio_write(self, pin: int, value: int) -> dict[str, Any]:
        if pin not in SAFE_BCM_PINS:
            raise ValueError(f"BCM pin {pin} is not in allowed safe pins {SAFE_BCM_PINS}.")
        val = 1 if int(value) else 0
        if not self.dry_run:
            if pin in self._pwm_devices:
                self._pwm_devices.pop(pin).close()
            if pin not in self._digital_devices:
                self._digital_devices[pin] = OutputDevice(pin)
            if val:
                self._digital_devices[pin].on()
            else:
                self._digital_devices[pin].off()
        self.pin_states[f"gpio_{pin}"] = val
        return {"pin": pin, "value": val, "dry_run": self.dry_run, "state": dict(self.pin_states)}

    def pwm_set(self, pin: int, value: int) -> dict[str, Any]:
        if pin not in SAFE_BCM_PINS:
            raise ValueError(f"BCM pin {pin} is not in allowed safe pins {SAFE_BCM_PINS}.")
        clamped = max(0, min(255, int(value)))
        duty = round(clamped / 255.0, 4)
        if not self.dry_run:
            if pin in self._digital_devices:
                self._digital_devices.pop(pin).close()
            if pin not in self._pwm_devices:
                self._pwm_devices[pin] = PWMOutputDevice(pin)
            self._pwm_devices[pin].value = duty
        self.pin_states[f"pwm_{pin}"] = clamped
        return {"pin": pin, "value": clamped, "duty": duty, "dry_run": self.dry_run, "state": dict(self.pin_states)}

    def read_sensors(self) -> dict[str, Any]:
        cpu_temp_c = self._read_cpu_temp()
        load_1m = round(os.getloadavg()[0], 2) if hasattr(os, "getloadavg") else 0.0
        telemetry = {
            "cpu_temp_c": cpu_temp_c,
            "load_1m": load_1m,
            "gpio_backend": "gpiozero" if not self.dry_run else "simulated",
        }
        return {"telemetry": telemetry, "state": dict(self.pin_states)}

    @staticmethod
    def _read_cpu_temp() -> Optional[float]:
        thermal = Path("/sys/class/thermal/thermal_zone0/temp")
        if thermal.exists():
            try:
                return round(int(thermal.read_text(encoding="utf-8").strip()) / 1000.0, 2)
            except (OSError, ValueError):
                return None
        return None


async def run_rpi_agent(
    hub_ws_url: str,
    device_id: str,
    name: str,
    token: Optional[str] = None,
    dry_run: bool = False,
) -> None:
    hw = RaspberryPiHardware(dry_run=dry_run)
    url = f"{hub_ws_url.rstrip('/')}/ws/device/{device_id}"
    if token:
        url += f"?token={token}"

    registration = {
        "type": "register",
        "device_id": device_id,
        "name": name,
        "board_type": "raspberry_pi",
        "transport": "websocket",
        "tags": ["raspberry_pi", "linux", "gpio"],
        "capabilities": [
            {
                "action": "gpio_write",
                "description": "Set Raspberry Pi BCM GPIO pin HIGH (1) or LOW (0)",
                "params": {
                    "pin": {"type": "integer", "choices": SAFE_BCM_PINS},
                    "value": {"type": "integer", "choices": [0, 1]},
                },
            },
            {
                "action": "pwm_set",
                "description": "Set PWM duty (0..255) on a Raspberry Pi BCM pin",
                "params": {
                    "pin": {"type": "integer", "choices": SAFE_BCM_PINS},
                    "value": {"type": "integer", "min_value": 0, "max_value": 255},
                },
            },
            {
                "action": "read_sensors",
                "description": "Read Raspberry Pi CPU temperature, load, and GPIO states",
                "params": {},
            },
        ],
        "state": hw.pin_states,
        "telemetry": hw.read_sensors()["telemetry"],
    }

    while True:
        try:
            async with websockets.connect(url) as ws:
                await ws.send(json.dumps(registration))
                print(f"[RPI-AGENT] Connected {device_id} (dry_run={hw.dry_run}) -> {hub_ws_url}")

                async def telemetry_loop() -> None:
                    while True:
                        await asyncio.sleep(10)
                        snap = hw.read_sensors()
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "telemetry",
                                    "telemetry": snap["telemetry"],
                                    "state": snap["state"],
                                }
                            )
                        )

                telem_task = asyncio.create_task(telemetry_loop())
                try:
                    async for raw_msg in ws:
                        msg = json.loads(raw_msg)
                        if msg.get("type") != "command":
                            continue
                        req_id = str(msg.get("request_id", ""))
                        action = str(msg.get("action", ""))
                        params = msg.get("params") or {}
                        try:
                            if action == "gpio_write":
                                data = hw.gpio_write(int(params["pin"]), int(params["value"]))
                            elif action == "pwm_set":
                                data = hw.pwm_set(int(params["pin"]), int(params["value"]))
                            elif action == "read_sensors":
                                data = hw.read_sensors()
                            else:
                                raise ValueError(f"Unsupported action '{action}'")
                            await ws.send(json.dumps({"type": "result", "request_id": req_id, "ok": True, "data": data}))
                        except Exception as exc:
                            await ws.send(
                                json.dumps(
                                    {
                                        "type": "result",
                                        "request_id": req_id,
                                        "ok": False,
                                        "data": {},
                                        "error": str(exc),
                                    }
                                )
                            )
                finally:
                    telem_task.cancel()
        except Exception as exc:
            print(f"[RPI-AGENT] Disconnected ({exc}); retrying in 3s...")
            await asyncio.sleep(3)


def main() -> None:
    parser = argparse.ArgumentParser(description="Raspberry Pi agent for AI-to-IoT Hub")
    parser.add_argument("--hub", default=os.getenv("IOT_HUB_WS", "ws://127.0.0.1:8080"))
    parser.add_argument("--device-id", default="rpi-home")
    parser.add_argument("--name", default="Raspberry Pi Home Controller")
    parser.add_argument("--token", default=os.getenv("IOT_HUB_TOKEN", ""))
    parser.add_argument("--dry-run", action="store_true", help="Force simulated GPIO mode")
    args = parser.parse_args()

    asyncio.run(
        run_rpi_agent(
            hub_ws_url=args.hub,
            device_id=args.device_id,
            name=args.name,
            token=args.token or None,
            dry_run=args.dry_run,
        )
    )


if __name__ == "__main__":
    main()
