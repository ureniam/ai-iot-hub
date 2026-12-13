/*
 * Fana AI-to-IoT Hub - ESP8266 / NodeMCU Firmware (Zero External Libraries)
 *
 * Uses only built-in ESP8266WiFi + ESP8266HTTPClient from the ESP8266 Arduino core.
 * Connects to the AI-to-IoT Hub via HTTP long-polling so it works behind NAT/Wi-Fi
 * with no port forwarding or third-party JSON/WebSocket libraries.
 *
 * Supported actions:
 *   - relay_set:    { "channel": 1..4, "state": "on"|"off"|"toggle" }
 *   - led_set:      { "state": "on"|"off"|"toggle" }
 *   - read_sensors: {} -> returns analog A0, relay states, Wi-Fi RSSI, uptime
 */

#include <ESP8266WiFi.h>
#include <ESP8266HTTPClient.h>
#include <WiFiClient.h>
#include <WiFiClientSecure.h>

// ===================== USER CONFIGURATION =====================
const char* WIFI_SSID = "YOUR_WIFI_SSID";
const char* WIFI_PASS = "YOUR_WIFI_PASSWORD";

// Example: "http://192.168.1.50:8080" (no trailing slash)
const char* HUB_BASE_URL = "https://knpaci.duckdns.org";
// Leave empty "" if IOT_HUB_TOKEN is not set on the server
const char* HUB_TOKEN = "";

const char* DEVICE_ID = "nodemcu-livingroom";
const char* DEVICE_NAME = "NodeMCU Living Room Relays";

// Set true if your relay module turns ON when pin is LOW
const bool ACTIVE_LOW_RELAYS = true;
// ==============================================================

// NodeMCU safe GPIO pins: D1=5, D2=4, D5=14, D6=12
const int RELAY_PINS[4] = {5, 4, 14, 12};
bool relayState[4] = {false, false, false, false};
bool ledOn = false;
bool isRegistered = false;
unsigned long lastTelemetryMs = 0;

void applyRelay(int index, bool on) {
  relayState[index] = on;
  int level = ACTIVE_LOW_RELAYS ? (on ? LOW : HIGH) : (on ? HIGH : LOW);
  digitalWrite(RELAY_PINS[index], level);
}

void applyLed(bool on) {
  ledOn = on;
  // ESP8266 onboard LED_BUILTIN is active LOW
  digitalWrite(LED_BUILTIN, on ? LOW : HIGH);
}

// Lightweight JSON value extractors (no ArduinoJson required)
String extractJsonString(const String& json, const String& key) {
  String needle = "\"" + key + "\"";
  int keyPos = json.indexOf(needle);
  if (keyPos < 0) return "";
  int colonPos = json.indexOf(':', keyPos + needle.length());
  if (colonPos < 0) return "";
  int firstQuote = json.indexOf('"', colonPos + 1);
  if (firstQuote < 0) return "";
  int endQuote = json.indexOf('"', firstQuote + 1);
  if (endQuote < 0) return "";
  return json.substring(firstQuote + 1, endQuote);
}

int extractJsonInt(const String& json, const String& key, int fallback) {
  String needle = "\"" + key + "\"";
  int keyPos = json.indexOf(needle);
  if (keyPos < 0) return fallback;
  int colonPos = json.indexOf(':', keyPos + needle.length());
  if (colonPos < 0) return fallback;
  int pos = colonPos + 1;
  while (pos < (int)json.length() && (json[pos] == ' ' || json[pos] == '\t')) {
    pos++;
  }
  String num = "";
  while (pos < (int)json.length() && (isDigit(json[pos]) || json[pos] == '-')) {
    num += json[pos++];
  }
  return num.length() > 0 ? num.toInt() : fallback;
}

String buildStateJson() {
  String s = "{";
  s += "\"relay_1\":" + String(relayState[0] ? "true" : "false") + ",";
  s += "\"relay_2\":" + String(relayState[1] ? "true" : "false") + ",";
  s += "\"relay_3\":" + String(relayState[2] ? "true" : "false") + ",";
  s += "\"relay_4\":" + String(relayState[3] ? "true" : "false") + ",";
  s += "\"led\":" + String(ledOn ? "true" : "false");
  s += "}";
  return s;
}

String buildTelemetryJson() {
  String t = "{";
  t += "\"analog_a0\":" + String(analogRead(A0)) + ",";
  t += "\"wifi_rssi\":" + String(WiFi.RSSI()) + ",";
  t += "\"uptime_sec\":" + String(millis() / 1000) + ",";
  t += "\"free_heap\":" + String(ESP.getFreeHeap());
  t += "}";
  return t;
}

int httpPostJson(const String& path, const String& body, String& responseOut) {
  String url = String(HUB_BASE_URL) + path;
  HTTPClient http;
  int code = -1;
  if (url.startsWith("https://")) {
    WiFiClientSecure client;
    client.setInsecure();
    client.setBufferSizes(1024, 1024);
    if (!http.begin(client, url)) return -1;
    http.setTimeout(8000);
    http.addHeader("Content-Type", "application/json");
    if (strlen(HUB_TOKEN) > 0) {
      http.addHeader("Authorization", String("Bearer ") + HUB_TOKEN);
    }
    code = http.POST(body);
    if (code > 0) responseOut = http.getString();
    http.end();
  } else {
    WiFiClient client;
    if (!http.begin(client, url)) return -1;
    http.setTimeout(8000);
    http.addHeader("Content-Type", "application/json");
    if (strlen(HUB_TOKEN) > 0) {
      http.addHeader("Authorization", String("Bearer ") + HUB_TOKEN);
    }
    code = http.POST(body);
    if (code > 0) responseOut = http.getString();
    http.end();
  }
  return code;
}

int httpGet(const String& path, String& responseOut, uint16_t timeoutMs) {
  String url = String(HUB_BASE_URL) + path;
  HTTPClient http;
  int code = -1;
  if (url.startsWith("https://")) {
    WiFiClientSecure client;
    client.setInsecure();
    client.setBufferSizes(1024, 1024);
    if (!http.begin(client, url)) return -1;
    http.setTimeout(timeoutMs);
    if (strlen(HUB_TOKEN) > 0) {
      http.addHeader("Authorization", String("Bearer ") + HUB_TOKEN);
    }
    code = http.GET();
    if (code > 0) responseOut = http.getString();
    http.end();
  } else {
    WiFiClient client;
    if (!http.begin(client, url)) return -1;
    http.setTimeout(timeoutMs);
    if (strlen(HUB_TOKEN) > 0) {
      http.addHeader("Authorization", String("Bearer ") + HUB_TOKEN);
    }
    code = http.GET();
    if (code > 0) responseOut = http.getString();
    http.end();
  }
  return code;
}

bool registerWithHub() {
  String payload = "{";
  payload += "\"device_id\":\"" + String(DEVICE_ID) + "\",";
  payload += "\"name\":\"" + String(DEVICE_NAME) + "\",";
  payload += "\"board_type\":\"esp8266\",";
  payload += "\"transport\":\"http_poll\",";
  payload += "\"tags\":[\"lights\",\"relays\",\"esp8266\"],";
  payload += "\"capabilities\":[";
  payload += "{\"action\":\"relay_set\",\"description\":\"Control relay channels 1-4\",";
  payload += "\"params\":{";
  payload += "\"channel\":{\"type\":\"integer\",\"min_value\":1,\"max_value\":4},";
  payload += "\"state\":{\"type\":\"string\",\"choices\":[\"on\",\"off\",\"toggle\"]}";
  payload += "}},";
  payload += "{\"action\":\"led_set\",\"description\":\"Control onboard LED\",";
  payload += "\"params\":{\"state\":{\"type\":\"string\",\"choices\":[\"on\",\"off\",\"toggle\"]}}},";
  payload += "{\"action\":\"read_sensors\",\"description\":\"Read A0 analog pin, RSSI, and states\",\"params\":{}}";
  payload += "],";
  payload += "\"state\":" + buildStateJson() + ",";
  payload += "\"telemetry\":" + buildTelemetryJson();
  payload += "}";

  String resp;
  int code = httpPostJson("/api/devices/" + String(DEVICE_ID) + "/register", payload, resp);
  if (code == 200) {
    Serial.println("[HUB] Registered successfully.");
    isRegistered = true;
    return true;
  }
  Serial.printf("[HUB] Registration failed (HTTP %d)\n", code);
  return false;
}

void reportResult(const String& requestId, bool ok, const String& dataJson, const String& errMsg) {
  String payload = "{";
  payload += "\"request_id\":\"" + requestId + "\",";
  payload += "\"ok\":" + String(ok ? "true" : "false") + ",";
  payload += "\"data\":" + dataJson;
  if (!ok && errMsg.length() > 0) {
    payload += ",\"error\":\"" + errMsg + "\"";
  }
  payload += "}";

  String resp;
  httpPostJson("/api/devices/" + String(DEVICE_ID) + "/result", payload, resp);
}

void executeCommandJson(const String& cmdJson) {
  String requestId = extractJsonString(cmdJson, "request_id");
  String action = extractJsonString(cmdJson, "action");
  if (requestId.length() == 0 || action.length() == 0) {
    return;
  }

  Serial.printf("[CMD] id=%s action=%s\n", requestId.c_str(), action.c_str());

  if (action == "relay_set") {
    int channel = extractJsonInt(cmdJson, "channel", -1);
    String st = extractJsonString(cmdJson, "state");
    if (channel < 1 || channel > 4) {
      reportResult(requestId, false, "{}", "Invalid relay channel (must be 1-4)");
      return;
    }
    int idx = channel - 1;
    bool target = relayState[idx];
    if (st == "on") target = true;
    else if (st == "off") target = false;
    else if (st == "toggle") target = !target;
    else {
      reportResult(requestId, false, "{}", "Invalid relay state");
      return;
    }
    applyRelay(idx, target);
    String data = "{\"channel\":" + String(channel) + ",\"on\":" + String(target ? "true" : "false")
                + ",\"state\":" + buildStateJson() + "}";
    reportResult(requestId, true, data, "");
    return;
  }

  if (action == "led_set") {
    String st = extractJsonString(cmdJson, "state");
    bool target = ledOn;
    if (st == "on") target = true;
    else if (st == "off") target = false;
    else if (st == "toggle") target = !target;
    applyLed(target);
    String data = "{\"led\":" + String(target ? "true" : "false") + ",\"state\":" + buildStateJson() + "}";
    reportResult(requestId, true, data, "");
    return;
  }

  if (action == "read_sensors") {
    String data = "{\"telemetry\":" + buildTelemetryJson() + ",\"state\":" + buildStateJson() + "}";
    reportResult(requestId, true, data, "");
    return;
  }

  reportResult(requestId, false, "{}", "Unsupported action");
}

void pollHubCommands() {
  String resp;
  int code = httpGet("/api/devices/" + String(DEVICE_ID) + "/poll?wait=4", resp, 7500);
  if (code == 404) {
    isRegistered = false;
    return;
  }
  if (code != 200) {
    return;
  }

  // Parse each command object inside "commands":[{...},{...}]
  int pos = resp.indexOf("\"request_id\"");
  while (pos >= 0) {
    int start = resp.lastIndexOf('{', pos);
    int nextPos = resp.indexOf("\"request_id\"", pos + 12);
    int end = (nextPos > 0) ? resp.lastIndexOf('}', nextPos) : resp.lastIndexOf('}');
    if (start >= 0 && end > start) {
      String cmdSlice = resp.substring(start, end + 1);
      executeCommandJson(cmdSlice);
    }
    pos = nextPos;
  }
}

void pushTelemetry() {
  String payload = "{\"telemetry\":" + buildTelemetryJson() + ",\"state\":" + buildStateJson() + "}";
  String resp;
  int code = httpPostJson("/api/devices/" + String(DEVICE_ID) + "/telemetry", payload, resp);
  if (code == 404) {
    isRegistered = false;
  }
}

void ensureWifi() {
  if (WiFi.status() == WL_CONNECTED) return;
  Serial.printf("[WIFI] Connecting to %s", WIFI_SSID);
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  unsigned long start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < 15000) {
    delay(400);
    Serial.print(".");
  }
  if (WiFi.status() == WL_CONNECTED) {
    Serial.printf("\n[WIFI] Connected! IP: %s\n", WiFi.localIP().toString().c_str());
  } else {
    Serial.println("\n[WIFI] Connection timeout, retrying...");
  }
}

void setup() {
  Serial.begin(115200);
  delay(200);

  pinMode(LED_BUILTIN, OUTPUT);
  applyLed(false);
  for (int i = 0; i < 4; i++) {
    pinMode(RELAY_PINS[i], OUTPUT);
    applyRelay(i, false);
  }

  ensureWifi();
}

void loop() {
  ensureWifi();
  if (WiFi.status() != WL_CONNECTED) {
    delay(1500);
    return;
  }

  if (!isRegistered) {
    if (!registerWithHub()) {
      delay(3000);
      return;
    }
  }

  pollHubCommands();

  if (millis() - lastTelemetryMs >= 10000) {
    lastTelemetryMs = millis();
    pushTelemetry();
  }
}
