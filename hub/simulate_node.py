#!/usr/bin/env python3
"""
simulate_node.py
Pretends to be the ESP32 node so the whole system can be tested before the
hardware is ready. It sends the exact same JSON format as the real firmware.

The simulated node deliberately has sensor errors (bias) so the calibration
and dashboard comparisons behave like real data, and it occasionally:
  - drops a message (to test packet loss measurement)
  - goes offline for one minute and then replays the buffered readings
    (to test the offline buffer handling)

This is for testing only. Simulated data goes to the separate test dataset.
"""

import json
import math
import os
import random
import ssl
import time

NODE_ID = os.getenv("SIM_NODE_ID", "node1")
INTERVAL_S = float(os.getenv("SAMPLE_INTERVAL_S", "10"))
DROP_RATE = float(os.getenv("SIM_DROP_RATE", "0.02"))
OFFLINE_EVERY_S = float(os.getenv("SIM_OFFLINE_EVERY_S", "1800"))
OFFLINE_FOR_S = float(os.getenv("SIM_OFFLINE_FOR_S", "60"))


def true_conditions(t):
    """A smooth daily cycle for Abu Dhabi in November (local time = UTC+4)."""
    hour = ((t / 3600.0) + 4) % 24
    day = math.sin(2 * math.pi * (hour - 9) / 24)        # peaks mid afternoon
    temp = 27.0 + 5.0 * day
    rh = 58.0 - 18.0 * day
    pressure = 1013.0 + 1.2 * math.sin(2 * math.pi * (hour - 10) / 12)
    dust = 35.0 + 12.0 * math.sin(2 * math.pi * (hour - 7) / 24)
    return temp, rh, pressure, dust


def make_reading(seq, t, uptime_s, rng=random):
    temp, rh, pressure, dust = true_conditions(t)
    # Sensor errors on purpose (what calibration will later correct)
    node_temp = 1.03 * temp + 0.6 + rng.gauss(0, 0.15)
    node_rh = 0.92 * rh + 3.0 + rng.gauss(0, 0.8)
    node_pressure = pressure - 1.4 + rng.gauss(0, 0.08)
    node_dust = max(0.0, 1.4 * dust + 18.0 + rng.gauss(0, 8.0))
    # GP2Y1010 relation: dust (mg/m3) = 0.17 * V - 0.1  ->  V = (dust + 0.1) / 0.17
    raw_mv = (node_dust / 1000.0 + 0.1) / 0.17 * 1000.0
    # The BMP280 sits inside the enclosure, so it warms more in the midday sun
    hour = ((t / 3600.0) + 4) % 24
    sun = max(0.0, math.sin(math.pi * (hour - 6) / 12)) if 6 <= hour <= 18 else 0.0
    bmp_temp = node_temp + 0.8 + 2.5 * sun + rng.gauss(0, 0.1)
    moved = 1 if rng.random() < 0.0005 else 0
    return {
        "node_id": NODE_ID,
        "seq": seq,
        "ts": int(t),
        "temp_c": round(node_temp, 2),
        "rh_pct": round(min(100.0, max(0.0, node_rh)), 1),
        "pressure_hpa": round(node_pressure, 2),
        "bmp_temp_c": round(bmp_temp, 2),
        "dust_ugm3": round(node_dust, 1),
        "dust_raw_mv": int(raw_mv),
        "rssi_dbm": int(-62 + rng.gauss(0, 5)),
        "uptime_s": int(uptime_s),
        "tilt_deg": round(1.8 + rng.gauss(0, 0.1) + (6.0 if moved else 0.0), 1),
        "moved": moved,
    }


def main():
    import paho.mqtt.client as mqtt

    host = os.getenv("MQTT_HOST", "mosquitto")
    port = int(os.getenv("MQTT_PORT", "1883"))
    topic = f"weather/{NODE_ID}/data"

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"sim-{NODE_ID}")
    if os.getenv("MQTT_USER"):
        client.username_pw_set(os.getenv("MQTT_USER"), os.getenv("MQTT_PASS"))
    if os.getenv("MQTT_TLS", "false").lower() in ("1", "true", "yes"):
        client.tls_set(cert_reqs=ssl.CERT_REQUIRED)
    client.connect(host, port, keepalive=60)
    client.loop_start()
    print(f"Simulated node '{NODE_ID}' sending to {host}:{port} topic {topic}", flush=True)

    boot = time.time()
    seq = 0
    buffer = []
    next_offline = boot + OFFLINE_EVERY_S
    offline_until = 0.0

    while True:
        now = time.time()
        reading = make_reading(seq, now, now - boot)
        seq += 1

        if now >= next_offline:
            offline_until = now + OFFLINE_FOR_S
            next_offline = now + OFFLINE_EVERY_S
            print("Simulating Wi-Fi loss: buffering readings", flush=True)

        if now < offline_until:
            buffer.append(reading)
        elif random.random() < DROP_RATE:
            pass  # message lost on the way
        else:
            if buffer:
                print(f"Wi-Fi back: replaying {len(buffer)} buffered readings", flush=True)
                for old in buffer:
                    client.publish(topic, json.dumps(old), qos=1)
                buffer.clear()
            client.publish(topic, json.dumps(reading), qos=1)

        time.sleep(max(0.0, INTERVAL_S - (time.time() - now)))


if __name__ == "__main__":
    main()
