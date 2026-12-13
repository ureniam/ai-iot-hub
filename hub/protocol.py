"""Unified device protocol models for AI-to-IoT Hub."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

BoardType = Literal[
    "esp8266",
    "esp32",
    "arduino",
    "raspberry_pi",
    "simulator",
    "custom",
]

TransportType = Literal[
    "websocket",
    "http_poll",
    "serial_bridge",
    "mqtt",
]

ParamType = Literal["string", "integer", "number", "boolean"]


def utc_now_iso() -> str:
    """Return current UTC time as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


class ParamSpec(BaseModel):
    """Validation specification for a single capability parameter."""

    type: ParamType
    required: bool = True
    min_value: Optional[float] = None
    max_value: Optional[float] = None
    choices: Optional[list[Any]] = None
    description: str = ""


class Capability(BaseModel):
    """Describes an action a device supports and can safely execute."""

    action: str = Field(..., min_length=1, max_length=64)
    description: str = ""
    params: dict[str, ParamSpec] = Field(default_factory=dict)
    dangerous: bool = False


class DeviceRegistration(BaseModel):
    """Handshake payload sent by any IoT device or bridge on connect."""

    device_id: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9._-]+$")
    name: str = Field(..., min_length=1, max_length=100)
    board_type: BoardType = "custom"
    transport: TransportType = "websocket"
    tags: list[str] = Field(default_factory=list)
    capabilities: list[Capability] = Field(default_factory=list)
    state: dict[str, Any] = Field(default_factory=dict)
    telemetry: dict[str, Any] = Field(default_factory=dict)


class TelemetryUpdate(BaseModel):
    """Periodic or event-driven telemetry and state update from a device."""

    telemetry: dict[str, Any] = Field(default_factory=dict)
    state: Optional[dict[str, Any]] = None


class CommandRequest(BaseModel):
    """Inbound command request from AI assistant, API, or web UI."""

    action: str = Field(..., min_length=1, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict)
    confirm: bool = False
    timeout_seconds: float = Field(default=10.0, gt=0.1, le=60.0)


class CommandResult(BaseModel):
    """Structured outcome returned after executing a command on a device."""

    request_id: str
    device_id: str
    ok: bool
    data: dict[str, Any] = Field(default_factory=dict)
    error: Optional[str] = None
    latency_ms: Optional[float] = None


class DeviceCommandAck(BaseModel):
    """Result payload reported back by an HTTP-polling or WS device."""

    request_id: str
    ok: bool = True
    data: dict[str, Any] = Field(default_factory=dict)
    error: Optional[str] = None


class AuditEntry(BaseModel):
    """Immutable audit record for every hardware command attempt."""

    timestamp: str = Field(default_factory=utc_now_iso)
    source: str
    device_id: str
    action: str
    params: dict[str, Any] = Field(default_factory=dict)
    ok: bool
    detail: str = ""
