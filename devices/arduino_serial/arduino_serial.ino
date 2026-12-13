/*
 * Fana AI-to-IoT Hub - Arduino Uno / Nano / Mega USB Serial Firmware
 *
 * Pair this sketch with bridges/arduino_serial_bridge.py on your PC, Linux server,
 * or Raspberry Pi. Uses 115200 baud with a compact line protocol (zero external libs).
 *
 * Inbound commands (one per line):
 *   CMD <request_id> digital_write <pin> <0|1>
 *   CMD <request_id> pwm_set <pin> <0..255>
 *   CMD <request_id> read_sensors
 *   CMD <request_id> ping
 *
 * Outbound replies:
 *   RES {"request_id":"...","ok":true,"data":{...}}
 */

String inputBuffer = "";

bool isSafeDigitalPin(int pin) {
  return pin >= 2 && pin <= 13;
}

bool isPwmPin(int pin) {
  return pin == 3 || pin == 5 || pin == 6 || pin == 9 || pin == 10 || pin == 11;
}

void sendResult(const String& reqId, bool ok, const String& dataJson, const String& errMsg) {
  Serial.print("RES {\"request_id\":\"");
  Serial.print(reqId);
  Serial.print("\",\"ok\":");
  Serial.print(ok ? "true" : "false");
  Serial.print(",\"data\":");
  Serial.print(dataJson);
  if (!ok && errMsg.length() > 0) {
    Serial.print(",\"error\":\"");
    Serial.print(errMsg);
    Serial.print("\"");
  }
  Serial.println("}");
}

void handleLine(String line) {
  line.trim();
  if (!line.startsWith("CMD ")) return;

  // Split up to 5 whitespace-separated tokens: CMD req_id action arg1 arg2
  String parts[5];
  int count = 0;
  int start = 0;
  while (count < 5) {
    int space = line.indexOf(' ', start);
    if (space < 0) {
      parts[count++] = line.substring(start);
      break;
    }
    parts[count++] = line.substring(start, space);
    start = space + 1;
    while (start < (int)line.length() && line[start] == ' ') start++;
  }

  if (count < 3) return;
  String reqId = parts[1];
  String action = parts[2];

  if (action == "ping") {
    sendResult(reqId, true, "{\"pong\":true}", "");
    return;
  }

  if (action == "digital_write" && count >= 5) {
    int pin = parts[3].toInt();
    int val = parts[4].toInt();
    if (!isSafeDigitalPin(pin)) {
      sendResult(reqId, false, "{}", "Pin must be in range 2..13");
      return;
    }
    pinMode(pin, OUTPUT);
    digitalWrite(pin, val ? HIGH : LOW);
    String data = "{\"pin\":" + String(pin) + ",\"value\":" + String(val ? 1 : 0)
                + ",\"state\":{\"pin_" + String(pin) + "\":" + String(val ? 1 : 0) + "}}";
    sendResult(reqId, true, data, "");
    return;
  }

  if (action == "pwm_set" && count >= 5) {
    int pin = parts[3].toInt();
    int val = constrain(parts[4].toInt(), 0, 255);
    if (!isPwmPin(pin)) {
      sendResult(reqId, false, "{}", "Pin is not PWM capable (use 3,5,6,9,10,11)");
      return;
    }
    pinMode(pin, OUTPUT);
    analogWrite(pin, val);
    String data = "{\"pin\":" + String(pin) + ",\"value\":" + String(val)
                + ",\"state\":{\"pwm_" + String(pin) + "\":" + String(val) + "}}";
    sendResult(reqId, true, data, "");
    return;
  }

  if (action == "read_sensors") {
    String data = "{\"telemetry\":{";
    data += "\"a0\":" + String(analogRead(A0)) + ",";
    data += "\"a1\":" + String(analogRead(A1)) + ",";
    data += "\"a2\":" + String(analogRead(A2)) + ",";
    data += "\"a3\":" + String(analogRead(A3)) + ",";
    data += "\"uptime_sec\":" + String(millis() / 1000);
    data += "}}";
    sendResult(reqId, true, data, "");
    return;
  }

  sendResult(reqId, false, "{}", "Unknown Arduino command");
}

void setup() {
  Serial.begin(115200);
  pinMode(13, OUTPUT);
  digitalWrite(13, LOW);
  Serial.println("READY arduino_serial");
}

void loop() {
  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\n') {
      handleLine(inputBuffer);
      inputBuffer = "";
    } else if (c != '\r' && inputBuffer.length() < 160) {
      inputBuffer += c;
    }
  }
}
