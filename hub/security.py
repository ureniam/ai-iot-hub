"""Authentication, capability validation, rate limiting, and audit logging."""

from __future__ import annotations

import hmac
import json
import os
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional

from hub.protocol import AuditEntry, Capability, ParamSpec


class CommandValidationError(ValueError):
    """Raised when a requested command fails capability or safety checks."""


class RateLimitExceededError(RuntimeError):
    """Raised when a caller exceeds the configured command rate limit."""


class SecurityGuard:
    """Enforces auth tokens, capability allowlists, parameter bounds, and rate limits."""

    def __init__(
        self,
        hub_token: Optional[str] = None,
        rate_limit_per_minute: int = 120,
        audit_log_path: Optional[Path] = None,
        max_memory_audit: int = 500,
    ) -> None:
        token = hub_token if hub_token is not None else os.getenv("IOT_HUB_TOKEN", "")
        self.hub_token: Optional[str] = token.strip() or None
        self.rate_limit_per_minute = max(1, rate_limit_per_minute)
        self._rate_buckets: dict[str, deque[float]] = {}
        self._audit_entries: deque[AuditEntry] = deque(maxlen=max_memory_audit)
        self._audit_log_path = audit_log_path

    def verify_token(self, provided_token: Optional[str]) -> bool:
        """Validate bearer/API token. Allows all requests if no IOT_HUB_TOKEN is configured."""
        if not self.hub_token:
            return True
        if not provided_token:
            return False
        return hmac.compare_digest(provided_token.strip(), self.hub_token)

    def check_rate_limit(self, key: str) -> None:
        """Sliding 60-second rate limiter per source or device key."""
        now = time.monotonic()
        bucket = self._rate_buckets.setdefault(key, deque())
        cutoff = now - 60.0
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self.rate_limit_per_minute:
            raise RateLimitExceededError(
                f"Rate limit exceeded for '{key}' ({self.rate_limit_per_minute}/min)."
            )
        bucket.append(now)

    def validate_command(
        self,
        capabilities: list[Capability],
        action: str,
        params: dict[str, Any],
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Validate action and parameters strictly against device capabilities."""
        cap_map = {cap.action: cap for cap in capabilities}
        if action not in cap_map:
            allowed = ", ".join(sorted(cap_map.keys())) or "none"
            raise CommandValidationError(
                f"Action '{action}' is not declared by this device. Allowed actions: {allowed}"
            )

        capability = cap_map[action]
        if capability.dangerous and not confirm:
            raise CommandValidationError(
                f"Action '{action}' is marked dangerous and requires explicit confirmation (confirm=true)."
            )

        unknown_keys = set(params.keys()) - set(capability.params.keys())
        if unknown_keys:
            unknown_str = ", ".join(sorted(unknown_keys))
            raise CommandValidationError(
                f"Unexpected parameters for '{action}': {unknown_str}"
            )

        validated: dict[str, Any] = {}
        for param_name, spec in capability.params.items():
            if param_name not in params:
                if spec.required:
                    raise CommandValidationError(
                        f"Missing required parameter '{param_name}' for action '{action}'."
                    )
                continue
            validated[param_name] = self._validate_param(param_name, params[param_name], spec)

        return validated

    @staticmethod
    def _validate_param(name: str, value: Any, spec: ParamSpec) -> Any:
        if spec.type == "boolean":
            if not isinstance(value, bool):
                raise CommandValidationError(f"Parameter '{name}' must be a boolean.")
        elif spec.type == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                raise CommandValidationError(f"Parameter '{name}' must be an integer.")
        elif spec.type == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise CommandValidationError(f"Parameter '{name}' must be a number.")
            value = float(value)
        elif spec.type == "string":
            if not isinstance(value, str):
                raise CommandValidationError(f"Parameter '{name}' must be a string.")

        if spec.min_value is not None and isinstance(value, (int, float)):
            if value < spec.min_value:
                raise CommandValidationError(
                    f"Parameter '{name}' ({value}) is below minimum {spec.min_value}."
                )
        if spec.max_value is not None and isinstance(value, (int, float)):
            if value > spec.max_value:
                raise CommandValidationError(
                    f"Parameter '{name}' ({value}) exceeds maximum {spec.max_value}."
                )
        if spec.choices is not None and value not in spec.choices:
            raise CommandValidationError(
                f"Parameter '{name}' ({value}) must be one of {spec.choices}."
            )
        return value

    def record_audit(
        self,
        source: str,
        device_id: str,
        action: str,
        params: dict[str, Any],
        ok: bool,
        detail: str = "",
    ) -> AuditEntry:
        """Append an audit log entry in memory and optionally to JSONL on disk."""
        entry = AuditEntry(
            source=source,
            device_id=device_id,
            action=action,
            params=params,
            ok=ok,
            detail=detail,
        )
        self._audit_entries.append(entry)
        if self._audit_log_path is not None:
            try:
                self._audit_log_path.parent.mkdir(parents=True, exist_ok=True)
                with self._audit_log_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry.model_dump()) + "\n")
            except OSError:
                pass
        return entry

    def recent_audit(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return most recent audit entries newest-first."""
        items = list(self._audit_entries)[-max(1, limit) :]
        items.reverse()
        return [item.model_dump() for item in items]
