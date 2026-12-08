/*
  weather_node.ino  -  IoT Weather Network node (board: "ESP32 Dev Module")
  Saif Abdulla Alhammadi, Zayed University (Capstone Project 2)

  Every 10 seconds the node reads:
    - SHT31 temperature and humidity      (I2C: SDA 21, SCL 22, address 0x44)
    - BMP280 pressure and temperature     (I2C: SDA 21, SCL 22, address 0x76)
    - GP2Y1010 dust density               (LED pin 25, Vo pin 34 through a 10k/8.2k divider)
  and publishes one JSON message over MQTT to the broker on the Raspberry Pi.

  The node:
    - joins whichever saved Wi-Fi network is in range
    - finds the Pi by name (weatherhub.local), so no fixed IP address is needed
    - logs in to the broker as "node1"
    - syncs its clock over the internet (NTP) so every reading has a timestamp
    - numbers every reading (seq) so the server can measure packet loss
    - keeps up to 30 minutes of readings in memory when the Pi is unreachable
      and sends them later with their original timestamps

  Libraries (Arduino IDE > Tools > Manage Libraries):
    Adafruit SHT31 Library, Adafruit BMP280 Library, GP2YDustSensor (by Lucian Sabo),
    PubSubClient (by Nick O'Leary)
*/

#include <Wire.h>
#include <WiFi.h>
#include <WiFiMulti.h>
#include <ESPmDNS.h>
#include <PubSubClient.h>
#include <time.h>
#include "Adafruit_SHT31.h"
#include <Adafruit_BMP280.h>
#include <GP2YDustSensor.h>

// ===================== SETTINGS: edit these =====================

// Wi-Fi networks the node may use. It connects to whichever is in range.
// Add the Wi-Fi of every site, plus your phone hotspot as a backup.
struct WifiNet { const char* ssid; const char* pass; };
const WifiNet WIFI_NETWORKS[] = {
  // {"YOUR_WIFI_NAME", "YOUR_WIFI_PASSWORD"},     // shared Wi-Fi: blocks devices from reaching each other, not usable
  {"YOUR_WIFI_NAME", "YOUR_WIFI_PASSWORD"},   // iPhone hotspot backup (name must match the phone exactly)
};

// MQTT broker on the Raspberry Pi. Run  sudo ./run.sh node-login  on the Pi
// to see the password.
const char*    BROKER_NAME = "weatherhub";       // found on the Wi-Fi as weatherhub.local
const uint16_t BROKER_PORT = 1883;
const char*    MQTT_USER   = "node1";
const char*    MQTT_PASS   = "YOUR_NODE_PASSWORD";

// Optional: the Pi's IP address on the current Wi-Fi, used only if the name
// weatherhub.local cannot be found. Leave as 0,0,0,0 to disable.
IPAddress BROKER_FALLBACK_IP(172, 20, 10, 10);   // the Pi's fixed address on the iPhone hotspot

const char*    NODE_ID            = "node1";
const char*    TOPIC              = "weather/node1/data";
const uint32_t SAMPLE_INTERVAL_MS = 10000;     // 10 seconds (as in the ethics approval)

// ================================================================

// --- Sensors (same wiring as the bench test) ---
const int I2C_SDA = 21;
const int I2C_SCL = 22;
Adafruit_SHT31 sht31 = Adafruit_SHT31();
Adafruit_BMP280 bmp;
bool shtOk = false;
bool bmpOk = false;

const uint8_t SHARP_LED_PIN = 25;
const uint8_t SHARP_VO_PIN  = 34;
GP2YDustSensor dustSensor(GP2YDustSensorType::GP2Y1010AU0F, SHARP_LED_PIN, SHARP_VO_PIN);
const float VO_SCALE = (3.3 / 4095.0) * ((10.0 + 8.2) / 8.2) / (5.0 / 1024.0);

// --- Network ---
WiFiMulti wifiMulti;
WiFiClient net;
PubSubClient mqtt(net);
IPAddress brokerIp(0, 0, 0, 0);
bool mdnsStarted = false;

bool isZero(const IPAddress& ip) {
  return ip[0] == 0 && ip[1] == 0 && ip[2] == 0 && ip[3] == 0;
}

// --- State ---
uint32_t seq = 0;
uint32_t lastSampleMs = 0;
uint32_t lastWifiTryMs = 0;
uint32_t lastMqttTryMs = 0;
const time_t MIN_VALID_TIME = 1704067200;   // 1 Jan 2024: earlier means the clock is not synced yet

// --- Offline buffer: up to 180 readings (30 minutes) kept in memory ---
const int BUF_SLOTS = 180;
const int MSG_LEN = 256;
char buffered[BUF_SLOTS][MSG_LEN];
int bufHead = 0;
int bufCount = 0;

void bufferPush(const char* msg) {
  if (bufCount == BUF_SLOTS) {            // full: drop the oldest reading
    bufHead = (bufHead + 1) % BUF_SLOTS;
    bufCount--;
  }
  int idx = (bufHead + bufCount) % BUF_SLOTS;
  strncpy(buffered[idx], msg, MSG_LEN - 1);
  buffered[idx][MSG_LEN - 1] = '\0';
  bufCount++;
}

void rememberSent(const char* msg);   // defined below

void flushBuffer() {
  int sent = 0;
  while (bufCount > 0 && mqtt.connected() && sent < 20) {   // 20 per pass keeps the loop responsive
    if (!mqtt.publish(TOPIC, buffered[bufHead])) break;
    rememberSent(buffered[bufHead]);
    bufHead = (bufHead + 1) % BUF_SLOTS;
    bufCount--;
    sent++;
    mqtt.loop();
    delay(20);
  }
  if (sent > 0) {
    Serial.printf("Sent %d buffered readings, %d still waiting\n", sent, bufCount);
  }
}

// --- Recently sent readings: re-sent after a reconnect ---
// If the Pi loses power while Wi-Fi stays up, the ESP32 only notices after the
// MQTT keep-alive times out, so readings "sent" in that window are lost.
// Keeping the last 8 (80 s) and re-sending them on reconnect closes that gap;
// duplicates are harmless (the database overwrites the same timestamp and the
// hub ignores repeated sequence numbers).
const int RECENT_SLOTS = 8;
char recentSent[RECENT_SLOTS][MSG_LEN];
int recentHead = 0;
int recentCount = 0;
bool wasConnected = false;

void rememberSent(const char* msg) {
  if (strstr(msg, "\"ts\":") == nullptr) return;   // only readings with a real timestamp can be safely re-sent
  int idx = (recentHead + recentCount) % RECENT_SLOTS;
  if (recentCount == RECENT_SLOTS) recentHead = (recentHead + 1) % RECENT_SLOTS;
  else recentCount++;
  strncpy(recentSent[idx], msg, MSG_LEN - 1);
  recentSent[idx][MSG_LEN - 1] = '\0';
}

void resendRecent() {
  int sent = 0;
  for (int i = 0; i < recentCount && mqtt.connected(); i++) {
    if (mqtt.publish(TOPIC, recentSent[(recentHead + i) % RECENT_SLOTS])) sent++;
    mqtt.loop();
    delay(20);
  }
  if (sent > 0) Serial.printf("Re-sent the last %d readings in case they were lost\n", sent);
  recentCount = 0;
}

// --- Wi-Fi ---
void ensureWifi() {
  if (WiFi.status() == WL_CONNECTED) return;
  if (millis() - lastWifiTryMs < 5000 && lastWifiTryMs != 0) return;
  lastWifiTryMs = millis();
  Serial.println("Looking for a saved Wi-Fi network...");
  if (wifiMulti.run(8000) == WL_CONNECTED) {
    Serial.printf("Wi-Fi connected: %s  (IP %s, signal %d dBm)\n",
                  WiFi.SSID().c_str(), WiFi.localIP().toString().c_str(), WiFi.RSSI());
    brokerIp = IPAddress(0, 0, 0, 0);       // new network: look the Pi up again
    if (!mdnsStarted) mdnsStarted = MDNS.begin("weather-node1");
  }
}

// --- Find the Pi and log in to its broker ---
bool resolveBroker() {
  if (!isZero(brokerIp)) return true;
  if (mdnsStarted) {
    IPAddress ip = MDNS.queryHost(BROKER_NAME, 3000);
    if (!isZero(ip)) {
      brokerIp = ip;
      Serial.printf("Found the Pi: %s.local = %s\n", BROKER_NAME, ip.toString().c_str());
      return true;
    }
  }
  if (!isZero(BROKER_FALLBACK_IP)) {
    brokerIp = BROKER_FALLBACK_IP;
    Serial.printf("Using the fallback Pi address %s\n", brokerIp.toString().c_str());
    return true;
  }
  Serial.println("Could not find weatherhub.local on this Wi-Fi (is the Pi on the same network?)");
  return false;
}

void ensureMqtt() {
  if (mqtt.connected() || WiFi.status() != WL_CONNECTED) return;
  if (millis() - lastMqttTryMs < 5000 && lastMqttTryMs != 0) return;
  lastMqttTryMs = millis();
  if (!resolveBroker()) return;
  mqtt.setServer(brokerIp, BROKER_PORT);
  Serial.printf("Connecting to the broker at %s:%u as %s... ", brokerIp.toString().c_str(), BROKER_PORT, MQTT_USER);
  if (mqtt.connect(NODE_ID, MQTT_USER, MQTT_PASS)) {
    Serial.println("connected!");
    if (wasConnected) resendRecent();
    wasConnected = true;
  } else {
    // state 4 or 5 = wrong username or password; -2 = Pi not reachable
    Serial.printf("failed (state %d)\n", mqtt.state());
    if (mqtt.state() == -2) brokerIp = IPAddress(0, 0, 0, 0);   // look the Pi up again next time
  }
}

// --- Build one reading as JSON ---
void addField(char* out, size_t size, const char* key, float value, int decimals) {
  if (isnan(value)) return;                 // sensor missing: leave the field out
  size_t len = strlen(out);
  snprintf(out + len, size - len, ",\"%s\":%.*f", key, decimals, value);
}

// Raw GP2Y1010 output voltage (mV), measured with the datasheet timing:
// LED on, wait 280 us, sample, LED off; repeated and averaged.
// This is what gets calibrated against the official EAD PM2.5.
float readDustRawMv(int samples = 20) {
  uint32_t total = 0;
  for (int i = 0; i < samples; i++) {
    digitalWrite(SHARP_LED_PIN, LOW);            // LED on
    delayMicroseconds(280);
    total += analogReadMilliVolts(SHARP_VO_PIN);
    delayMicroseconds(40);
    digitalWrite(SHARP_LED_PIN, HIGH);           // LED off
    delayMicroseconds(9680);
  }
  return (total / (float)samples) * ((10.0f + 8.2f) / 8.2f);   // undo the 10k/8.2k divider
}

void buildReading(char* out, size_t size) {
  time_t now = time(nullptr);
  snprintf(out, size, "{\"node_id\":\"%s\",\"seq\":%lu", NODE_ID, (unsigned long)seq);
  if (now >= MIN_VALID_TIME) {
    size_t len = strlen(out);
    snprintf(out + len, size - len, ",\"ts\":%ld", (long)now);
  }

  float temp = shtOk ? sht31.readTemperature() : NAN;
  float hum  = shtOk ? sht31.readHumidity() : NAN;
  float pres = bmpOk ? bmp.readPressure() / 100.0F : NAN;
  float bmpT = bmpOk ? bmp.readTemperature() : NAN;
  float dust = (float)dustSensor.getDustDensity();     // ug/m3 (library estimate, clips low values to 0)
  float dustMv = readDustRawMv();                      // raw sensor voltage, used for calibration

  addField(out, size, "temp_c", temp, 2);
  addField(out, size, "rh_pct", hum, 1);
  addField(out, size, "pressure_hpa", pres, 2);
  addField(out, size, "bmp_temp_c", bmpT, 2);
  addField(out, size, "dust_ugm3", dust, 1);
  addField(out, size, "dust_raw_mv", dustMv, 0);
  addField(out, size, "rssi_dbm", WiFi.status() == WL_CONNECTED ? (float)WiFi.RSSI() : NAN, 0);
  addField(out, size, "uptime_s", millis() / 1000.0f, 0);

  size_t len = strlen(out);
  snprintf(out + len, size - len, "}");
  seq++;
}

void setup() {
  Serial.begin(115200);
  delay(1000);
  Serial.println("\n=== IoT Weather Network node ===");

  Wire.begin(I2C_SDA, I2C_SCL);

  shtOk = sht31.begin(0x44);
  Serial.println(shtOk ? "SHT31 ready" : "SHT31 NOT FOUND - check wiring");

  bmpOk = bmp.begin(0x76);
  if (bmpOk) {
    bmp.setSampling(Adafruit_BMP280::MODE_NORMAL,
                    Adafruit_BMP280::SAMPLING_X2,
                    Adafruit_BMP280::SAMPLING_X16,
                    Adafruit_BMP280::FILTER_X16,
                    Adafruit_BMP280::STANDBY_MS_500);
  }
  Serial.println(bmpOk ? "BMP280 ready" : "BMP280 NOT FOUND - check wiring");

  dustSensor.setCalibrationFactor(VO_SCALE);
  dustSensor.begin();
  Serial.println("Dust sensor ready");

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);                     // steadier connection
  for (const WifiNet& n : WIFI_NETWORKS) wifiMulti.addAP(n.ssid, n.pass);
  ensureWifi();

  // Clock: UTC from internet time servers
  configTime(0, 0, "pool.ntp.org", "time.google.com", "time.cloudflare.com");
  Serial.print("Syncing the clock");
  for (int i = 0; i < 20 && time(nullptr) < MIN_VALID_TIME; i++) {
    delay(500);
    Serial.print(".");
  }
  Serial.println(time(nullptr) >= MIN_VALID_TIME ? " done" : " not yet (will keep trying)");

  mqtt.setBufferSize(512);
  mqtt.setKeepAlive(15);
  ensureMqtt();
  lastSampleMs = millis() - SAMPLE_INTERVAL_MS;   // take the first reading straight away
}

void loop() {
  ensureWifi();
  ensureMqtt();
  if (mqtt.connected()) mqtt.loop();

  if (millis() - lastSampleMs >= SAMPLE_INTERVAL_MS) {
    lastSampleMs = millis();
    char msg[MSG_LEN];
    buildReading(msg, sizeof(msg));
    if (mqtt.connected() && bufCount == 0 && mqtt.publish(TOPIC, msg)) {
      rememberSent(msg);
      Serial.printf("Sent: %s\n", msg);
    } else {
      bufferPush(msg);
      Serial.printf("Saved for later (%d waiting): %s\n", bufCount, msg);
    }
  }

  if (mqtt.connected() && bufCount > 0) flushBuffer();
  delay(10);
}
