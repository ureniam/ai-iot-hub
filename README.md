# Fana AI-to-IoT Hub

Universal software that connects any AI Assistant (OpenRouter, Groq, OpenAI, local Ollama, or external MCP/REST agent) to real IoT hardware:

- **ESP8266 / NodeMCU** (Wi-Fi HTTP long-polling, zero external Arduino libraries)
- **ESP32** (Wi-Fi HTTP long-polling, relays + PWM + ADC, zero external Arduino libraries)
- **Arduino Uno / Nano / Mega** (USB Serial firmware + Python Serial-to-WebSocket bridge)
- **Raspberry Pi** (Python async WebSocket agent with `gpiozero` + CPU temp telemetry + dry-run mode)
- **Virtual Hardware Simulator** (test the whole pipeline immediately with zero hardware)

## Architecture

```
User (Web UI / API / External AI)
         |
         v
  [ AI Assistant Engine ]  <-->  OpenRouter / Groq / OpenAI / Ollama (Tool Calling)
         |                       or built-in offline local parser
         v
  [ Security & Capability Guard ]  (Auth token, pin allowlist, rate limit, audit log)
         |
         v
  [ Multi-Transport Hub Server (Starlette + Uvicorn) ]
     |                |                      |
     | HTTP Long-Poll | WebSocket            | WebSocket <-> USB Serial
     v                v                      v
  ESP8266 / ESP32   Raspberry Pi / Sim    Arduino Serial Bridge -> Arduino Uno/Nano
```

## Quick Start (Test Immediately With Simulator)

1. Copy `.env.example` to `.env` (optional: add `AI_API_KEY` for full LLM control; without a key, built-in local mode works out of the box):
   ```bash
   cd /home/ubuntu/ai-iot-hub
   cp .env.example .env
   ```

2. Start the Hub Server:
   ```bash
   python3 main.py
   ```

3. In another terminal, start the Virtual Simulator (or connect a real device):
   ```bash
   python3 devices/simulator/virtual_device.py
   ```

4. Open the Web Dashboard in your browser:
   ```
   http://127.0.0.1:8080/
   ```

## Connecting Real Hardware

### 1. ESP8266 / NodeMCU
- Open `devices/esp8266_nodemcu/esp8266_nodemcu.ino` in Arduino IDE or `arduino-cli`.
- Edit `WIFI_SSID`, `WIFI_PASS`, `HUB_BASE_URL` (your server LAN IP, e.g. `http://192.168.1.50:8080`), and optional `HUB_TOKEN`.
- Flash to NodeMCU (`esp8266:esp8266:nodemcuv2`). Zero extra Arduino libraries are needed.

### 2. ESP32
- Open `devices/esp32/esp32_client.ino`, set Wi-Fi and `HUB_BASE_URL`, and flash to your ESP32 board.

### 3. Arduino Uno / Nano / Mega (USB)
- Flash `devices/arduino_serial/arduino_serial.ino` to your Arduino.
- Run the bridge on the PC, Linux server, or Raspberry Pi where the Arduino is plugged in:
  ```bash
  python3 bridges/arduino_serial_bridge.py --port /dev/ttyUSB0 --hub ws://127.0.0.1:8080 --device-id arduino-uno-1
  ```

### 4. Raspberry Pi
- Copy `devices/raspberry_pi/rpi_agent.py` to your Raspberry Pi (`pip install websockets gpiozero`).
- Run:
  ```bash
  python3 devices/raspberry_pi/rpi_agent.py --hub ws://192.168.1.50:8080 --device-id rpi-home
  ```
- Pass `--dry-run` to test on any regular Linux machine without GPIO pins.

## Key API Endpoints

- `GET /` - Live Web Control & AI Chat Dashboard
- `GET /api/health` - Hub health and AI mode status
- `GET /api/devices` - List all registered devices, states, capabilities, and telemetry
- `POST /api/devices/{device_id}/command` - Execute a validated command directly
- `POST /api/chat` - Natural language chat with AI tool-calling loop
- `GET /api/tools` & `POST /api/tools/call` - External AI agent / MCP bridge endpoints
- `GET /api/audit` - Hardware command audit log
- `WS /ws/device/{device_id}` - Real-time WebSocket device protocol
- `WS /ws/events` - Real-time dashboard event stream

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```
