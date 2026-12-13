"""CLI launcher for the Universal AI-to-IoT Hub."""

from __future__ import annotations

import os
from pathlib import Path

import uvicorn

from hub.server import create_app


def load_dotenv(env_path: Path) -> None:
    """Minimal zero-dependency .env file loader (does not overwrite existing env vars)."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def main() -> None:
    root = Path(__file__).resolve().parent
    load_dotenv(root / ".env")

    host = os.getenv("IOT_HUB_HOST", "0.0.0.0")
    port = int(os.getenv("IOT_HUB_PORT", "8080"))
    app = create_app()

    print(f"[AI-IoT-Hub] Starting server on http://{host}:{port}")
    print(f"[AI-IoT-Hub] Web dashboard: http://127.0.0.1:{port}/")
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
