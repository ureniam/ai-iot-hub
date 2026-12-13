/*
 * Fana AI-to-IoT Hub - ESP32 Firmware (Zero External Libraries)
 *
 * Uses built-in WiFi.h + HTTPClient.h from the ESP32 Arduino core.
 * Supported actions:
 *   - relay_set:    { "channel": 1..4, "state": "on"|"off"|"toggle" }
 *   - pwm_set:      { "channel": 1, "value": 0..255 }
 *   - read_sensors: {} -> returns ADC GPIO34, Hall/internal stats, RSSI, uptime
 */

#include <WiFi.h>
#include <HTTPClient.h>
#include <WiFiClientSecure.h>

// ===================== USER CONFIGURATION =====================
const char* WIFI_SSID = "YOUR_WIFI_SSID";
const char* WIFI_PASS = "YOUR_WIFI_PASSWORD";

const char* HUB_BASE_URL = "https://knpaci.duckdns.org";
const char* HUB_TOKEN = "";

const char* DEVICE_ID = "esp32-controller";
const char* DEVICE_NAME = "ESP32 Multi-IO Controller";

const bool ACTIVE_LOW_RELAYS = false;
// ==============================================================

const int RELAY_PINS[4] = {2, 4, 16, 17};
const int PWM_PIN = 18;
const int ADC_PIN = 34;

bool relayState[4] = {false, false, false, false};
int pwmDuty = 0;
bool isRegistered = false;
unsigned long lastTelemetryMs = 0;

void applyRelay(int idx, bool on) {
  relayState[idx] = on;
  int level = ACTIVE_LOW_RELAYS ? (on ? LOW : HIGH) : (on ? HIGH : LOW);
  digitalWrite(RELAY_PINS[idx], level);
}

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
  while (pos < (int)json.length() && (json[pos] == ' ' || json[pos] == '\t')) pos++;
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
  s += "\"pwm_1\":" + String(pwmDuty);
  s += "}";
  return s;
}

String buildTelemetryJson() {
  String t = "{";
  t += "\"adc_34\":" + String(analogRead(ADC_PIN)) + ",";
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
    if (!http.begin(url)) return -1;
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
    if (!http.begin(client, url)) return -1;
    http.setTimeout(timeoutMs);
    if (strlen(HUB_TOKEN) > 0) {
      http.addHeader("Authorization", String("Bearer ") + HUB_TOKEN);
    }
    code = http.GET();
    if (code > 0) responseOut = http.getString();
    http.end();
  } else {
    if (!http.begin(url)) return -1;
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
  payload += "\"board_type\":\"esp32\",";
  payload += "\"transport\":\"http_poll\",";
  payload += "\"tags\":[\"esp32\",\"pwm\",\"relays\"],";
  payload += "\"capabilities\":[";
  payload += "{\"action\":\"relay_set\",\"description\":\"Control ESP32 relay channels 1-4\",";
  payload += "\"params\":{\"channel\":{\"type\":\"integer\",\"min_value\":1,\"max_value\":4},";
  payload += "\"state\":{\"type\":\"string\",\"choices\":[\"on\",\"off\",\"toggle\"]}}},";
  payload += "{\"action\":\"pwm_set\",\"description\":\"Set PWM duty (0-255) on GPIO18\",";
  payload += "\"params\":{\"channel\":{\"type\":\"integer\",\"min_value\":1,\"max_value\":1},";
  payload += "\"value\":{\"type\":\"integer\",\"min_value\":0,\"max_value\":255}}},";
  payload += "{\"action\":\"read_sensors\",\"description\":\"Read ADC34, RSSI, heap, and state\",\"params\":{}}";
  payload += "],";
  payload += "\"state\":" + buildStateJson() + ",";
  payload += "\"telemetry\":" + buildTelemetryJson();
  payload += "}";

  String resp;
  int code = httpPostJson("/api/devices/" + String(DEVICE_ID) + "/register", payload, resp);
  if (code == 200) {
    Serial.println("[HUB] ESP32 registered.");
    isRegistered = true;
    return true;
  }
  Serial.printf("[HUB] Registration failed (HTTP %d)\n", code);
  return false;
}

void reportResult(const String& requestId, bool ok, const String& dataJson, const String& errMsg) {
  String payload = "{\"request_id\":\"" + requestId + "\",\"ok\":" + String(ok ? "true" : "false")
                 + ",\"data\":" + dataJson;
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
  if (requestId.length() == 0 || action.length() == 0) return;

  if (action == "relay_set") {
    int ch = extractJsonInt(cmdJson, "channel", -1);
    String st = extractJsonString(cmdJson, "state");
    if (ch < 1 || ch > 4) {
      reportResult(requestId, false, "{}", "Invalid channel");
      return;
    }
    bool target = relayState[ch - 1];
    if (st == "on") target = true;
    else if (st == "off") target = false;
    else if (st == "toggle") target = !target;
    applyRelay(ch - 1, target);
    reportResult(requestId, true, "{\"channel\":" + String(ch) + ",\"on\":" + String(target ? "true" : "false")
                 + ",\"state\":" + buildStateJson() + "}", "");
    return;
  }

  if (action == "pwm_set") {
    int val = constrain(extractJsonInt(cmdJson, "value", 0), 0, 255);
    pwmDuty = val;
    analogWrite(PWM_PIN, pwmDuty);
    reportResult(requestId, true, "{\"pwm_1\":" + String(pwmDuty) + ",\"state\":" + buildStateJson() + "}", "");
    return;
  }

  if (action == "read_sensors") {
    reportResult(requestId, true, "{\"telemetry\":" + buildTelemetryJson() + ",\"state\":" + buildStateJson() + "}", "");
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
  if (code != 200) return;

  int pos = resp.indexOf("\"request_id\"");
  while (pos >= 0) {
    int start = resp.lastIndexOf('{', pos);
    int nextPos = resp.indexOf("\"request_id\"", pos + 12);
    int end = (nextPos > 0) ? resp.lastIndexOf('}', nextPos) : resp.lastIndexOf('}');
    if (start >= 0 && end > start) {
      executeCommandJson(resp.substring(start, end + 1));
    }
    pos = nextPos;
  }
}

void setup() {
  Serial.begin(115200);
  for (int i = 0; i < 4; i++) {
    pinMode(RELAY_PINS[i], OUTPUT);
    applyRelay(i, false);
  }
  pinMode(PWM_PIN, OUTPUT);
  analogWrite(PWM_PIN, 0);
  pinMode(ADC_PIN, INPUT);

  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
}

void loop() {
  if (WiFi.status() != WL_CONNECTED) {
    delay(500);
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
    String resp;
    int code = httpPostJson(
      "/api/devices/" + String(DEVICE_ID) + "/telemetry",
      "{\"telemetry\":" + buildTelemetryJson() + ",\"state\":" + buildStateJson() + "}",
      resp
    );
    if (code == 404) isRegistered = false;
  }
}
