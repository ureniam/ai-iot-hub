"""AI assistant engine with OpenAI-compatible tool calling and local fallback."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from hub.registry import DeviceRegistry


SYSTEM_PROMPT = (
    "You are Fana IoT Assistant, an AI controller connected to real hardware devices "
    "(ESP32, ESP8266/NodeMCU, Arduino, Raspberry Pi, and simulators). "
    "ALWAYS inspect connected devices with list_devices before issuing commands unless "
    "you already know the exact device_id and capability schema. "
    "Never invent device IDs, actions, or pin numbers. "
    "When hardware returns sensor data or command results, report the exact measured values clearly. "
    "If an action is marked dangerous, ask the user for confirmation before passing confirm=true."
)


IOT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_devices",
            "description": (
                "List all registered IoT devices, their online status, board_type, "
                "declared capabilities, current state, and latest sensor telemetry."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tag": {
                        "type": "string",
                        "description": "Optional tag filter such as 'lights', 'livingroom', or 'sensor'.",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_device_state",
            "description": "Fetch full live state, telemetry, and capabilities for one device_id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {
                        "type": "string",
                        "description": "Exact device_id from list_devices.",
                    }
                },
                "required": ["device_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_device_command",
            "description": (
                "Send a validated hardware action to a specific online IoT device and await its response."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {
                        "type": "string",
                        "description": "Target device_id.",
                    },
                    "action": {
                        "type": "string",
                        "description": "Action name declared in the device capabilities.",
                    },
                    "params": {
                        "type": "object",
                        "description": "Action parameters matching the capability schema.",
                    },
                    "confirm": {
                        "type": "boolean",
                        "description": "Set true only when the user explicitly confirmed a dangerous action.",
                    },
                },
                "required": ["device_id", "action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "broadcast_command",
            "description": (
                "Send an action concurrently to all online devices (optionally filtered by tag) "
                "that support that action."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "Action name to execute across matching devices.",
                    },
                    "params": {
                        "type": "object",
                        "description": "Parameters for the action.",
                    },
                    "tag": {
                        "type": "string",
                        "description": "Optional tag filter.",
                    },
                    "confirm": {
                        "type": "boolean",
                        "description": "Set true only when the user explicitly confirmed a dangerous action.",
                    },
                },
                "required": ["action"],
            },
        },
    },
]


@dataclass
class AIConfig:
    """Configuration for connecting to any OpenAI-compatible LLM endpoint."""

    base_url: str
    api_key: str
    model: str
    timeout_seconds: float = 45.0
    max_tool_rounds: int = 6

    @classmethod
    def from_env(cls) -> "AIConfig":
        return cls(
            base_url=os.getenv("AI_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/"),
            api_key=os.getenv("AI_API_KEY", "").strip(),
            model=os.getenv("AI_MODEL", "openai/gpt-4o-mini").strip(),
            timeout_seconds=float(os.getenv("AI_TIMEOUT_SECONDS", "45")),
            max_tool_rounds=int(os.getenv("AI_MAX_TOOL_ROUNDS", "6")),
        )

    @property
    def llm_enabled(self) -> bool:
        if self.api_key:
            return True
        # Local Ollama or vLLM servers often work without an API key
        return "localhost" in self.base_url or "127.0.0.1" in self.base_url


class AIAssistant:
    """Bridges natural language user messages to IoT device commands via tool calling."""

    def __init__(
        self,
        registry: DeviceRegistry,
        config: Optional[AIConfig] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.registry = registry
        self.config = config or AIConfig.from_env()
        self._external_client = http_client

    def tool_schemas(self) -> list[dict[str, Any]]:
        """Return OpenAI-format tool definitions for LLM or external MCP callers."""
        return IOT_TOOLS

    async def execute_tool(
        self,
        name: str,
        arguments: Optional[dict[str, Any]] = None,
        source: str = "ai",
    ) -> dict[str, Any]:
        """Execute one of the registered IoT hub tools safely."""
        args = dict(arguments or {})

        if name == "list_devices":
            devices = self.registry.list_devices(tag=args.get("tag"))
            return {"ok": True, "count": len(devices), "devices": devices}

        if name == "get_device_state":
            device_id = str(args.get("device_id", "")).strip()
            device = self.registry.get_device(device_id)
            if device is None:
                return {"ok": False, "error": f"Device '{device_id}' not found."}
            return {"ok": True, "device": device}

        if name == "send_device_command":
            device_id = str(args.get("device_id", "")).strip()
            action = str(args.get("action", "")).strip()
            params = args.get("params") if isinstance(args.get("params"), dict) else {}
            confirm = bool(args.get("confirm", False))
            res = await self.registry.send_command(
                device_id=device_id,
                action=action,
                params=params,
                source=source,
                confirm=confirm,
            )
            return res.model_dump()

        if name == "broadcast_command":
            action = str(args.get("action", "")).strip()
            params = args.get("params") if isinstance(args.get("params"), dict) else {}
            tag = args.get("tag")
            confirm = bool(args.get("confirm", False))
            results = await self.registry.broadcast_command(
                action=action,
                params=params,
                tag=str(tag) if tag else None,
                source=source,
                confirm=confirm,
            )
            return {
                "ok": all(item.ok for item in results) if results else False,
                "matched": len(results),
                "results": [item.model_dump() for item in results],
            }

        return {"ok": False, "error": f"Unknown tool '{name}'."}

    async def chat(
        self,
        message: str,
        history: Optional[list[dict[str, Any]]] = None,
        force_local: bool = False,
    ) -> dict[str, Any]:
        """Handle a user message via LLM tool-calling or local fallback parser."""
        cleaned = message.strip()
        if not cleaned:
            return {
                "reply": "Please enter a command or question for your IoT devices.",
                "mode": "local",
                "tool_calls": [],
            }

        if force_local or not self.config.llm_enabled:
            return await self._local_fallback_chat(cleaned)

        return await self._llm_tool_loop(cleaned, history or [])

    async def _llm_tool_loop(
        self,
        message: str,
        history: list[dict[str, Any]],
    ) -> dict[str, Any]:
        messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        for item in history[-12:]:
            role = item.get("role")
            content = item.get("content")
            if role in ("user", "assistant") and isinstance(content, str):
                messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": message})

        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"

        tool_trace: list[dict[str, Any]] = []
        owns_client = self._external_client is None
        client = self._external_client or httpx.AsyncClient(timeout=self.config.timeout_seconds)

        try:
            for _ in range(self.config.max_tool_rounds):
                response = await client.post(
                    f"{self.config.base_url}/chat/completions",
                    headers=headers,
                    json={
                        "model": self.config.model,
                        "messages": messages,
                        "tools": IOT_TOOLS,
                        "tool_choice": "auto",
                        "temperature": 0.2,
                    },
                )
                response.raise_for_status()
                body = response.json()
                choice = body["choices"][0]
                assistant_msg = choice["message"]
                messages.append(assistant_msg)

                raw_tool_calls = assistant_msg.get("tool_calls") or []
                if not raw_tool_calls:
                    return {
                        "reply": assistant_msg.get("content") or "Done.",
                        "mode": f"llm:{self.config.model}",
                        "tool_calls": tool_trace,
                    }

                for call in raw_tool_calls:
                    fn_name = call["function"]["name"]
                    raw_args = call["function"].get("arguments") or "{}"
                    try:
                        parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    except json.JSONDecodeError:
                        parsed_args = {}

                    tool_output = await self.execute_tool(fn_name, parsed_args, source="ai")
                    tool_trace.append(
                        {
                            "tool": fn_name,
                            "arguments": parsed_args,
                            "result": tool_output,
                        }
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": json.dumps(tool_output),
                        }
                    )

            return {
                "reply": "Reached maximum tool-calling steps before finishing.",
                "mode": f"llm:{self.config.model}",
                "tool_calls": tool_trace,
            }
        except httpx.HTTPError as exc:
            return {
                "reply": f"LLM API request failed: {exc}. You can test with local mode or check AI_BASE_URL/AI_API_KEY.",
                "mode": "error",
                "tool_calls": tool_trace,
            }
        finally:
            if owns_client:
                await client.aclose()

    async def _local_fallback_chat(self, message: str) -> dict[str, Any]:
        """Deterministic offline command parser so users can test hardware with zero API key."""
        lower = message.lower()
        devices = self.registry.list_devices()
        tool_trace: list[dict[str, Any]] = []

        if any(word in lower for word in ("list", "devices", "connected", "status", "help")):
            if not devices:
                return {
                    "reply": (
                        "No IoT devices are connected yet. Start the simulator "
                        "(python3 devices/simulator/virtual_device.py) or connect your ESP/Arduino/Raspberry Pi."
                    ),
                    "mode": "local",
                    "tool_calls": [],
                }
            lines = [f"Connected/known devices ({len(devices)}):"]
            for dev in devices:
                status = "ONLINE" if dev["online"] else "OFFLINE"
                actions = ", ".join(cap["action"] for cap in dev["capabilities"])
                lines.append(
                    f"- {dev['device_id']} ({dev['board_type']}, {status}): actions=[{actions}], "
                    f"state={dev['state']}, telemetry={dev['telemetry']}"
                )
            return {"reply": "\n".join(lines), "mode": "local", "tool_calls": []}

        online_devices = [dev for dev in devices if dev["online"]]
        if not online_devices:
            return {
                "reply": "No online IoT devices are available right now.",
                "mode": "local",
                "tool_calls": [],
            }

        target = self._pick_device(lower, online_devices)

        # Sensor read intent
        if any(word in lower for word in ("temp", "humid", "sensor", "read", "cpu", "distance", "analog")):
            sensor_dev = self._find_with_action(target, online_devices, "read_sensors")
            if sensor_dev is not None:
                res = await self.execute_tool(
                    "send_device_command",
                    {"device_id": sensor_dev["device_id"], "action": "read_sensors", "params": {}},
                    source="ai_local",
                )
                tool_trace.append({"tool": "send_device_command", "arguments": {"device_id": sensor_dev["device_id"], "action": "read_sensors"}, "result": res})
                if res.get("ok"):
                    return {
                        "reply": f"Sensor reading from {sensor_dev['device_id']}: {json.dumps(res.get('data', {}))}",
                        "mode": "local",
                        "tool_calls": tool_trace,
                    }
                return {
                    "reply": f"Failed to read sensors from {sensor_dev['device_id']}: {res.get('error')}",
                    "mode": "local",
                    "tool_calls": tool_trace,
                }

        # PWM / brightness / speed intent
        pwm_match = re.search(r"\b(?:pwm|brightness|dim|speed|fan)\b.*?(\d+)", lower)
        if pwm_match:
            value = int(pwm_match.group(1))
            pwm_dev = self._find_with_action(target, online_devices, "pwm_set")
            if pwm_dev is not None:
                pin_match = re.search(r"\bpin\s*(\d+)", lower)
                params: dict[str, Any] = {"value": value}
                cap = next(c for c in pwm_dev["capabilities"] if c["action"] == "pwm_set")
                if "pin" in cap["params"]:
                    params["pin"] = int(pin_match.group(1)) if pin_match else 5
                elif "channel" in cap["params"]:
                    params["channel"] = int(pin_match.group(1)) if pin_match else 1
                res = await self.execute_tool(
                    "send_device_command",
                    {"device_id": pwm_dev["device_id"], "action": "pwm_set", "params": params},
                    source="ai_local",
                )
                tool_trace.append({"tool": "send_device_command", "arguments": {"device_id": pwm_dev["device_id"], "action": "pwm_set", "params": params}, "result": res})
                return {
                    "reply": f"Set PWM on {pwm_dev['device_id']} -> ok={res.get('ok')} ({res.get('data') or res.get('error')})",
                    "mode": "local",
                    "tool_calls": tool_trace,
                }

        # On / off toggle intent for relays, lights, LEDs, or GPIO
        state_match = re.search(r"\b(on|off|toggle)\b", lower)
        if state_match:
            desired_state = state_match.group(1)
            num_match = re.search(r"\b(?:light|relay|channel|pin|led|lamp)\s*(\d+)", lower)
            channel_or_pin = int(num_match.group(1)) if num_match else 1

            for candidate_action in ("relay_set", "led_set", "gpio_write", "digital_write"):
                dev = self._find_with_action(target, online_devices, candidate_action)
                if dev is None:
                    continue
                cap = next(c for c in dev["capabilities"] if c["action"] == candidate_action)
                params = {}
                if "channel" in cap["params"]:
                    params["channel"] = channel_or_pin
                elif "pin" in cap["params"]:
                    params["pin"] = channel_or_pin
                if "state" in cap["params"]:
                    spec = cap["params"]["state"]
                    if spec["type"] == "boolean":
                        params["state"] = desired_state == "on"
                    else:
                        params["state"] = desired_state
                elif "value" in cap["params"]:
                    params["value"] = 1 if desired_state == "on" else 0

                res = await self.execute_tool(
                    "send_device_command",
                    {
                        "device_id": dev["device_id"],
                        "action": candidate_action,
                        "params": params,
                    },
                    source="ai_local",
                )
                tool_trace.append(
                    {
                        "tool": "send_device_command",
                        "arguments": {
                            "device_id": dev["device_id"],
                            "action": candidate_action,
                            "params": params,
                        },
                        "result": res,
                    }
                )
                if res.get("ok"):
                    return {
                        "reply": f"Executed {candidate_action}({params}) on {dev['device_id']}: {res.get('data')}",
                        "mode": "local",
                        "tool_calls": tool_trace,
                    }
                return {
                    "reply": f"Command rejected by {dev['device_id']}: {res.get('error')}",
                    "mode": "local",
                    "tool_calls": tool_trace,
                }

        return {
            "reply": (
                "Local fallback mode did not match a command. Try 'list devices', "
                "'turn on light 1', 'turn off relay 2', 'set pwm 180', or 'read sensors'. "
                "Set AI_API_KEY in .env for full natural-language LLM control."
            ),
            "mode": "local",
            "tool_calls": tool_trace,
        }

    @staticmethod
    def _pick_device(lower_text: str, devices: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        for dev in devices:
            if dev["device_id"].lower() in lower_text or dev["name"].lower() in lower_text:
                return dev
            if dev["board_type"].lower() in lower_text:
                return dev
        return None

    @staticmethod
    def _find_with_action(
        preferred: Optional[dict[str, Any]],
        devices: list[dict[str, Any]],
        action: str,
    ) -> Optional[dict[str, Any]]:
        if preferred is not None and any(c["action"] == action for c in preferred["capabilities"]):
            return preferred
        for dev in devices:
            if any(c["action"] == action for c in dev["capabilities"]):
                return dev
        return None
