#!/usr/bin/env python3
"""
weather_hub.py
IoT Weather Network for Scalable Environmental Monitoring in the UAE
Saif Abdulla Alhammadi, Zayed University (Capstone Project 2)

This is the central server script that runs on the Raspberry Pi.

What it does
  1. Receives sensor readings from the ESP32 node over MQTT and stores them in InfluxDB.
  2. Checks every reading (valid JSON, plausible ranges) before storing it.
  3. Measures link quality: latency, packet loss and data availability.
  4. Applies live calibration (slope and offset) once calibration coefficients are known,
     and calculates derived values: dew point, heat index, wet-bulb temperature,
     absolute humidity, sea-level pressure, a sensor self-check (SHT31 vs BMP280
     temperature) and, after calibration, the air quality category.
  5. Every 15 minutes, fetches official reference data and stores it next to the node data:
       - PM2.5 and PM10 from the Environment Agency Abu Dhabi (EAD) monitoring network
       - Temperature, dew point and pressure from Zayed International Airport (METAR, OMAA)

Grafana reads the same InfluxDB database to show the live dashboard.
All settings come from the .env file, so nothing in this file needs editing.
"""

import json
import logging
import math
import os
import re
import signal
import ssl
import threading
import time
from collections import deque
from dataclasses import dataclass, field

import requests

log = logging.getLogger("weather_hub")

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

# Plausible ranges for each sensor field. Values outside are rejected as faulty.
FIELD_LIMITS = {
    "temp_c": (-10.0, 70.0),         # SHT31 temperature
    "rh_pct": (0.0, 100.0),          # SHT31 relative humidity
    "pressure_hpa": (850.0, 1100.0), # BMP280 pressure
    "bmp_temp_c": (-10.0, 85.0),     # BMP280 internal temperature
    "dust_ugm3": (0.0, 2000.0),      # GP2Y1010 dust concentration estimate
    "dust_raw_mv": (0.0, 5000.0),    # GP2Y1010 raw output voltage
    "rssi_dbm": (-120.0, 0.0),       # Wi-Fi signal strength
    "uptime_s": (0.0, 1e9),          # seconds since the ESP32 booted
    "tilt_deg": (0.0, 180.0),        # GY-91 accelerometer: angle from level
    "moved": (0.0, 1.0),             # GY-91 accelerometer: 1 if the node was knocked or moved
}

# US EPA (2024) PM2.5 air quality categories, upper limit of each band in ug/m3
AQ_BANDS = ((9.0, 1), (35.4, 2), (55.4, 3), (125.4, 4), (225.4, 5))
# 1 Good, 2 Moderate, 3 Unhealthy for sensitive groups, 4 Unhealthy,
# 5 Very unhealthy, 6 Hazardous

# Fields that can receive a live calibration (slope * value + offset)
CALIBRATABLE = ("temp_c", "rh_pct", "pressure_hpa", "dust_ugm3")

MIN_VALID_TS = 1704067200   # 1 Jan 2024: anything earlier means the clock was not synced
NODE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
STATION_PATTERN = re.compile(r"^[A-Za-z0-9_]{1,40}$")

EAD_URL = ("https://arcgis.sdi.abudhabi.ae/agspublish/rest/services/"
           "ADPHC/AirQuality/MapServer/1/query")
METAR_URL = "https://aviationweather.gov/api/data/metar"
HTTP_HEADERS = {"User-Agent": "capstone-weather-hub/1.0"}


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

def _env(name, default=None, cast=str):
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return cast(value.strip())


def _env_bool(name, default=False):
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def load_calibration():
    """Reads CAL_<FIELD>_SLOPE and CAL_<FIELD>_OFFSET from the environment.
    A field is only calibrated when at least one of the two is set."""
    cal = {}
    for name in CALIBRATABLE:
        slope = _env(f"CAL_{name.upper()}_SLOPE", None, float)
        offset = _env(f"CAL_{name.upper()}_OFFSET", None, float)
        if slope is not None or offset is not None:
            cal[name] = (1.0 if slope is None else slope, 0.0 if offset is None else offset)
    return cal


class Config:
    def __init__(self):
        self.influx_url = _env("INFLUX_URL", "http://influxdb:8086")
        self.influx_token = _env("INFLUX_TOKEN")
        self.influx_org = _env("INFLUX_ORG", "capstone")
        self.bucket = _env("INFLUX_BUCKET", "weather")

        self.mqtt_host = _env("MQTT_HOST", "mosquitto")
        self.mqtt_port = _env("MQTT_PORT", 8883, int)
        self.mqtt_tls = _env_bool("MQTT_TLS", True)
        self.mqtt_user = _env("MQTT_USER")
        self.mqtt_pass = _env("MQTT_PASS")
        self.mqtt_topic = _env("MQTT_TOPIC", "weather/+/data")

        self.site = _env("SITE_NAME", "Unassigned")
        self.ead_station = _env("EAD_STATION", "EAD_KhalifaCity")
        self.metar_station = _env("METAR_STATION", "OMAA")
        self.node_altitude_m = _env("NODE_ALTITUDE_M", 10.0, float)

        self.sample_interval_s = _env("SAMPLE_INTERVAL_S", 10, int)
        self.reference_interval_s = _env("REFERENCE_INTERVAL_S", 900, int)
        # EAD timestamps are UAE local time labelled as UTC, so 4 hours are subtracted.
        self.ead_time_offset_s = _env("EAD_TIME_OFFSET_S", 14400, int)
        self.fetch_reference = _env_bool("FETCH_REFERENCE", True)

        self.calibration = load_calibration()

    def validate(self):
        problems = []
        if not self.influx_token:
            problems.append("INFLUX_TOKEN is empty")
        if not STATION_PATTERN.match(self.ead_station or ""):
            problems.append("EAD_STATION has unexpected characters")
        if not STATION_PATTERN.match(self.metar_station or ""):
            problems.append("METAR_STATION has unexpected characters")
        if problems:
            raise SystemExit("Configuration error: " + "; ".join(problems))


# --------------------------------------------------------------------------
# Conversions
# --------------------------------------------------------------------------

def relative_humidity(temp_c, dewpoint_c):
    """Relative humidity (%) from temperature and dew point (Magnus formula)."""
    a, b = 17.625, 243.04
    rh = 100.0 * math.exp(a * dewpoint_c / (b + dewpoint_c)) / math.exp(a * temp_c / (b + temp_c))
    return max(0.0, min(100.0, rh))


def pressure_at_altitude(qnh_hpa, altitude_m):
    """Converts sea level pressure (QNH) to the pressure expected at the node's
    altitude, so it can be compared directly with the BMP280 reading."""
    return qnh_hpa * (1.0 - 2.25577e-5 * altitude_m) ** 5.25588


def sea_level_pressure(station_hpa, altitude_m):
    """Converts pressure measured at the node to sea level (same basis as airport QNH)."""
    return station_hpa / (1.0 - 2.25577e-5 * altitude_m) ** 5.25588


def dew_point(temp_c, rh_pct):
    """Dew point (C) from temperature and relative humidity (Magnus formula)."""
    a, b = 17.625, 243.04
    gamma = math.log(max(rh_pct, 0.1) / 100.0) + a * temp_c / (b + temp_c)
    return b * gamma / (a - gamma)


def heat_index(temp_c, rh_pct):
    """Heat index / 'feels like' temperature (C), US National Weather Service method."""
    t = temp_c * 9 / 5 + 32
    rh = rh_pct
    hi = 0.5 * (t + 61.0 + (t - 68.0) * 1.2 + rh * 0.094)
    if (hi + t) / 2 >= 80:
        hi = (-42.379 + 2.04901523 * t + 10.14333127 * rh - 0.22475541 * t * rh
              - 0.00683783 * t * t - 0.05481717 * rh * rh + 0.00122874 * t * t * rh
              + 0.00085282 * t * rh * rh - 0.00000199 * t * t * rh * rh)
        if rh < 13 and 80 <= t <= 112:
            hi -= ((13 - rh) / 4) * math.sqrt((17 - abs(t - 95)) / 17)
        elif rh > 85 and 80 <= t <= 87:
            hi += ((rh - 85) / 10) * ((87 - t) / 5)
    return (hi - 32) * 5 / 9


def wet_bulb(temp_c, rh_pct):
    """Wet-bulb temperature (C), Stull (2011) formula. Valid for RH 5-99%, T -20 to 50 C."""
    t, rh = temp_c, min(max(rh_pct, 5.0), 99.0)
    return (t * math.atan(0.151977 * math.sqrt(rh + 8.313659)) + math.atan(t + rh)
            - math.atan(rh - 1.676331) + 0.00391838 * rh ** 1.5 * math.atan(0.023101 * rh)
            - 4.686035)


def absolute_humidity(temp_c, rh_pct):
    """Water vapour content of the air in grams per cubic metre."""
    return 6.112 * math.exp(17.67 * temp_c / (temp_c + 243.5)) * rh_pct * 2.1674 / (273.15 + temp_c)


def air_quality_category(pm25):
    """US EPA PM2.5 category: 1 Good ... 6 Hazardous."""
    for upper, category in AQ_BANDS:
        if pm25 <= upper:
            return category
    return 6


def add_derived(fields, altitude_m=None):
    """Adds values calculated from the measured ones. Raw values are never changed."""
    t, rh = fields.get("temp_c"), fields.get("rh_pct")
    if t is not None and rh is not None and rh > 0:
        fields["dewpoint_c"] = dew_point(t, rh)
        fields["heat_index_c"] = heat_index(t, rh)
        fields["wetbulb_c"] = wet_bulb(t, rh)
        fields["abs_humidity_gm3"] = absolute_humidity(t, rh)
    tc = fields.get("temp_c_cal", t)
    rhc = fields.get("rh_pct_cal", rh)
    if ("temp_c_cal" in fields or "rh_pct_cal" in fields) and tc is not None and rhc:
        fields["dewpoint_c_cal"] = dew_point(tc, min(max(rhc, 0.1), 100.0))
    if altitude_m is not None and "pressure_hpa" in fields:
        fields["pressure_msl_hpa"] = sea_level_pressure(fields["pressure_hpa"], altitude_m)
        if "pressure_hpa_cal" in fields:
            fields["pressure_msl_hpa_cal"] = sea_level_pressure(fields["pressure_hpa_cal"], altitude_m)
    if t is not None and "bmp_temp_c" in fields:
        fields["temp_gap_c"] = fields["bmp_temp_c"] - t
    if "dust_ugm3_cal" in fields:
        fields["aq_category"] = float(air_quality_category(max(0.0, fields["dust_ugm3_cal"])))
    return fields


# --------------------------------------------------------------------------
# Node readings
# --------------------------------------------------------------------------

@dataclass
class Reading:
    node: str
    seq: int
    t: float              # measurement time (Unix seconds, UTC)
    ts_valid: bool        # True when the ESP32 clock was synced
    fields: dict
    rejected: list
    delay_s: float = None # arrival time minus measurement time
    live: bool = False    # True when delivered straight away (not replayed from the buffer)
    boot: int = 0         # identifies one power cycle of the ESP32


def parse_reading(raw, recv_time, sample_interval_s=10, calibration=None, altitude_m=None):
    """Turns one MQTT message into a Reading. Raises ValueError if unusable."""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"not valid JSON ({exc})")
    if not isinstance(data, dict):
        raise ValueError("message is not a JSON object")

    node = str(data.get("node_id", "")).strip()
    if not NODE_ID_PATTERN.match(node):
        raise ValueError("missing or invalid node_id")

    try:
        seq = int(data["seq"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("missing or invalid seq")
    if seq < 0:
        raise ValueError("negative seq")

    ts = data.get("ts")
    ts_valid = (isinstance(ts, (int, float)) and not isinstance(ts, bool)
                and MIN_VALID_TS <= ts <= recv_time + 300)
    t = float(ts) if ts_valid else recv_time

    fields, rejected = {}, []
    for name, (low, high) in FIELD_LIMITS.items():
        if name not in data or data[name] is None:
            continue
        try:
            value = float(data[name])
        except (TypeError, ValueError):
            rejected.append(name)
            continue
        if math.isfinite(value) and low <= value <= high:
            fields[name] = value
        else:
            rejected.append(name)

    for name, (slope, offset) in (calibration or {}).items():
        if name in fields:
            fields[f"{name}_cal"] = slope * fields[name] + offset

    add_derived(fields, altitude_m)

    delay = (recv_time - t) if ts_valid else None
    live = delay is not None and delay <= max(60.0, 6 * sample_interval_s)

    uptime = fields.get("uptime_s")
    boot = int(round((t - uptime) / 60.0)) if (ts_valid and uptime is not None) else 0

    return Reading(node=node, seq=seq, t=t, ts_valid=ts_valid, fields=fields,
                   rejected=rejected, delay_s=delay, live=live, boot=boot)


class LinkTracker:
    """Tracks which readings arrived, to measure packet loss and availability.

    packet loss  = readings missing from the sequence while the node was running
    availability = readings received / readings expected over the window
                   (also counts time when the node was off or offline)
    Readings replayed from the ESP32 buffer count as received, and duplicates
    are ignored. A reboot is detected from the boot time (ts - uptime).
    """

    def __init__(self, sample_interval_s=10, window_s=3600):
        self.interval = sample_interval_s
        self.window = window_s
        self.seen = {}        # node -> {(boot, seq): t}
        self.first_seen = {}  # node -> earliest measurement time
        self.last_recv = {}   # node -> arrival time of the latest message
        self.lock = threading.Lock()

    def observe(self, reading, recv_time):
        with self.lock:
            self.seen.setdefault(reading.node, {})[(reading.boot, reading.seq)] = reading.t
            first = self.first_seen.get(reading.node)
            self.first_seen[reading.node] = reading.t if first is None else min(first, reading.t)
            self.last_recv[reading.node] = recv_time

    def nodes(self):
        with self.lock:
            return list(self.seen.keys())

    def stats(self, node, now):
        with self.lock:
            entries = self.seen.get(node, {})
            start = now - self.window
            for key in [k for k, t in entries.items() if t < start - self.window]:
                del entries[key]

            in_window = [k for k, t in entries.items() if start <= t <= now + 300]
            received = len(in_window)

            ranges = {}
            for boot, seq in in_window:
                low, high = ranges.get(boot, (seq, seq))
                ranges[boot] = (min(low, seq), max(high, seq))
            expected_seq = sum(high - low + 1 for low, high in ranges.values())
            packet_loss = 100.0 * (1 - received / expected_seq) if expected_seq else None

            span = now - max(start, self.first_seen.get(node, now))
            expected_slots = span / self.interval
            availability = (min(100.0, 100.0 * received / expected_slots)
                            if expected_slots >= 1 else None)

            last = self.last_recv.get(node)
            return {
                "received_1h": received,
                "expected_seq_1h": expected_seq,
                "packet_loss_pct": packet_loss,
                "availability_pct": availability,
                "last_seen_age_s": (now - last) if last is not None else None,
            }


# --------------------------------------------------------------------------
# Official reference data
# --------------------------------------------------------------------------

def parse_ead(payload, station, time_offset_s):
    """Parses the EAD/ADPHC hourly table. Returns [(unix_time, fields)]."""
    if not isinstance(payload, dict):
        raise ValueError("unexpected EAD response")
    if "error" in payload:
        raise ValueError(f"EAD service error: {payload['error']}")
    rows = []
    for feature in payload.get("features", []):
        attr = feature.get("attributes", {})
        if attr.get("StationName") != station or attr.get("ObservedAt") is None:
            continue
        t = attr["ObservedAt"] / 1000.0 - time_offset_s
        fields = {}
        for source, target in (("PM25", "pm25"), ("PM10", "pm10"), ("AQI", "aqi")):
            value = attr.get(source)
            if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
                fields[target] = float(value)
        if fields:
            rows.append((t, fields))
    return rows


MILES_TO_KM = 1.609344


def metar_visibility_km(obs):
    """Prevailing visibility in km from a METAR observation.

    Uses the raw report first (UAE stations report metres, e.g. 9999 or 3000;
    CAVOK means 10 km or more), then the decoded statute-mile value.
    Returns (km, capped) where capped=True means "this far or more".
    """
    raw = obs.get("rawOb") or ""
    tokens = raw.split()
    if "CAVOK" in tokens:
        return 10.0, True
    for tok in tokens[3:]:
        core = tok[:-3] if tok.endswith("NDV") else tok
        if len(core) == 4 and core.isdigit():
            metres = int(core)
            return (10.0, True) if metres >= 9999 else (metres / 1000.0, False)
    vis = obs.get("visib")
    if isinstance(vis, (int, float)):
        return round(float(vis) * MILES_TO_KM, 2), False
    if isinstance(vis, str):
        text = vis.strip().upper().lstrip("P")
        capped = text.endswith("+") or vis.strip().upper().startswith("P")
        text = text.rstrip("+")
        try:
            if " " in text:
                whole, frac = text.split(" ", 1)
                num, den = frac.split("/")
                miles = float(whole) + float(num) / float(den)
            elif "/" in text:
                num, den = text.split("/")
                miles = float(num) / float(den)
            else:
                miles = float(text)
        except (ValueError, ZeroDivisionError):
            return None, False
        km = round(miles * MILES_TO_KM, 2)
        if capped and km >= 9.6:
            return 10.0, True
        return km, capped
    return None, False


def parse_metar(payload, node_altitude_m):
    """Parses aviationweather.gov METAR JSON. Returns [(unix_time, fields)]."""
    if not isinstance(payload, list):
        raise ValueError("unexpected METAR response")
    rows = []
    for obs in payload:
        t = obs.get("obsTime")
        temp, dew, qnh = obs.get("temp"), obs.get("dewp"), obs.get("altim")
        if not isinstance(t, (int, float)):
            continue
        fields = {}
        if isinstance(temp, (int, float)):
            fields["temp_c"] = float(temp)
        if isinstance(dew, (int, float)):
            fields["dewpoint_c"] = float(dew)
        if "temp_c" in fields and "dewpoint_c" in fields:
            fields["rh_pct"] = relative_humidity(fields["temp_c"], fields["dewpoint_c"])
            fields["heat_index_c"] = heat_index(fields["temp_c"], fields["rh_pct"])
            fields["wetbulb_c"] = wet_bulb(fields["temp_c"], fields["rh_pct"])
            fields["abs_humidity_gm3"] = absolute_humidity(fields["temp_c"], fields["rh_pct"])
        if isinstance(qnh, (int, float)) and 850 <= qnh <= 1100:
            fields["qnh_hpa"] = float(qnh)
            fields["pressure_node_hpa"] = pressure_at_altitude(float(qnh), node_altitude_m)
        vis_km, vis_capped = metar_visibility_km(obs)
        if vis_km is not None:
            fields["visibility_km"] = vis_km
            fields["visibility_capped"] = 1 if vis_capped else 0
        if fields:
            rows.append((float(t), fields))
    return rows


def fetch_ead(session, cfg):
    params = {
        "where": f"StationName='{cfg.ead_station}'",
        "outFields": "StationName,ObservedAt,PM25,PM10,AQI",
        "orderByFields": "ObservedAt DESC",
        "resultRecordCount": 96,
        "f": "json",
    }
    response = session.get(EAD_URL, params=params, headers=HTTP_HEADERS, timeout=30)
    response.raise_for_status()
    return parse_ead(response.json(), cfg.ead_station, cfg.ead_time_offset_s)


def fetch_metar(session, cfg):
    params = {"ids": cfg.metar_station, "format": "json", "hours": 48}
    response = session.get(METAR_URL, params=params, headers=HTTP_HEADERS, timeout=30)
    response.raise_for_status()
    if not response.text.strip():
        return []
    return parse_metar(response.json(), cfg.node_altitude_m)


# --------------------------------------------------------------------------
# Database writer (keeps points in memory if InfluxDB is briefly unavailable)
# --------------------------------------------------------------------------

class SafeWriter:
    def __init__(self, write_api, bucket, org, max_pending=50000):
        self.write_api = write_api
        self.bucket = bucket
        self.org = org
        self.pending = deque(maxlen=max_pending)
        self.lock = threading.Lock()

    def write(self, points):
        if not isinstance(points, list):
            points = [points]
        with self.lock:
            try:
                self.write_api.write(bucket=self.bucket, org=self.org, record=points)
            except Exception as exc:  # database restarting, disk busy, etc.
                self.pending.extend(points)
                log.warning("Database write failed (%s); %d points waiting", exc, len(self.pending))

    def flush(self):
        with self.lock:
            if not self.pending:
                return
            batch = list(self.pending)
            try:
                self.write_api.write(bucket=self.bucket, org=self.org, record=batch)
                self.pending.clear()
                log.info("Wrote %d delayed points", len(batch))
            except Exception as exc:
                log.warning("Still cannot write to database (%s)", exc)


# --------------------------------------------------------------------------
# The hub
# --------------------------------------------------------------------------

class WeatherHub:
    def __init__(self, cfg, writer, point_cls, precision):
        self.cfg = cfg
        self.writer = writer
        self.Point = point_cls
        self.precision = precision
        self.tracker = LinkTracker(cfg.sample_interval_s)
        self.stop_event = threading.Event()
        self.invalid_count = 0

    # ---- node data ----------------------------------------------------
    def handle_message(self, raw, recv_time=None):
        recv_time = time.time() if recv_time is None else recv_time
        try:
            r = parse_reading(raw, recv_time, self.cfg.sample_interval_s, self.cfg.calibration,
                              self.cfg.node_altitude_m)
        except ValueError as exc:
            self.invalid_count += 1
            log.warning("Rejected message: %s", exc)
            return None

        p = (self.Point("node")
             .tag("node_id", r.node)
             .tag("site", self.cfg.site)
             .tag("ead_station", self.cfg.ead_station))
        for name, value in r.fields.items():
            p = p.field(name, float(value))
        p = p.field("seq", int(r.seq)).field("ts_valid", bool(r.ts_valid))
        if r.live:
            p = p.field("latency_s", float(r.delay_s))
        elif r.delay_s is not None:
            p = p.field("replay_delay_s", float(r.delay_s))
        if r.rejected:
            p = p.field("rejected_fields", int(len(r.rejected)))
        p = p.time(int(r.t * 1e9), self.precision)

        self.writer.write(p)
        self.tracker.observe(r, recv_time)
        if r.rejected:
            log.warning("%s seq %d: out of range fields %s", r.node, r.seq, r.rejected)
        log.debug("%s seq %d stored", r.node, r.seq)
        return r

    # ---- link quality -------------------------------------------------
    def write_link_stats(self, now=None):
        now = time.time() if now is None else now
        for node in self.tracker.nodes():
            stats = self.tracker.stats(node, now)
            p = self.Point("link").tag("node_id", node).tag("site", self.cfg.site)
            for name, value in stats.items():
                if value is not None:
                    p = p.field(name, float(value))
            self.writer.write(p.time(int(now * 1e9), self.precision))

    def link_loop(self):
        while not self.stop_event.wait(60):
            try:
                self.writer.flush()
                self.write_link_stats()
            except Exception:
                log.exception("Link statistics failed")

    # ---- reference data -----------------------------------------------
    def fetch_reference_once(self, session):
        jobs = (
            ("EAD", self.cfg.ead_station, fetch_ead),
            ("METAR", self.cfg.metar_station, fetch_metar),
        )
        for source, station, fetcher in jobs:
            try:
                rows = fetcher(session, self.cfg)
            except Exception as exc:
                log.warning("%s fetch failed: %s", source, exc)
                continue
            points = []
            for t, fields in rows:
                p = self.Point("reference").tag("source", source).tag("station", station)
                for name, value in fields.items():
                    p = p.field(name, float(value))
                points.append(p.time(int(t * 1e9), self.precision))
            if points:
                self.writer.write(points)
            log.info("%s %s: %d observations stored", source, station, len(points))

    def reference_loop(self):
        session = requests.Session()
        while not self.stop_event.is_set():
            self.fetch_reference_once(session)
            if self.stop_event.wait(self.cfg.reference_interval_s):
                break


# --------------------------------------------------------------------------
# Start-up
# --------------------------------------------------------------------------

def wait_for_influx(client, timeout_s=180):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if client.ping():
                return
        except Exception:
            pass
        log.info("Waiting for InfluxDB...")
        time.sleep(3)
    raise SystemExit("InfluxDB did not start in time")


def ensure_bucket(client, bucket, org):
    buckets = client.buckets_api()
    if buckets.find_bucket_by_name(bucket) is None:
        buckets.create_bucket(bucket_name=bucket, org=org)
        log.info("Created bucket '%s'", bucket)


def main():
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config()
    cfg.validate()

    import paho.mqtt.client as mqtt
    from influxdb_client import InfluxDBClient, Point, WritePrecision
    from influxdb_client.client.write_api import SYNCHRONOUS

    client = InfluxDBClient(url=cfg.influx_url, token=cfg.influx_token,
                            org=cfg.influx_org, timeout=15000)
    wait_for_influx(client)
    ensure_bucket(client, cfg.bucket, cfg.influx_org)

    writer = SafeWriter(client.write_api(write_options=SYNCHRONOUS), cfg.bucket, cfg.influx_org)
    hub = WeatherHub(cfg, writer, Point, WritePrecision.NS)

    log.info("Site: %s | EAD station: %s | METAR: %s | bucket: %s",
             cfg.site, cfg.ead_station, cfg.metar_station, cfg.bucket)
    if cfg.calibration:
        log.info("Live calibration active: %s", cfg.calibration)

    threading.Thread(target=hub.link_loop, daemon=True, name="link").start()
    if cfg.fetch_reference:
        threading.Thread(target=hub.reference_loop, daemon=True, name="reference").start()

    mq = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                     client_id=f"weather-hub-{cfg.bucket}",
                     clean_session=False, protocol=mqtt.MQTTv311)
    if cfg.mqtt_user:
        mq.username_pw_set(cfg.mqtt_user, cfg.mqtt_pass)
    if cfg.mqtt_tls:
        mq.tls_set(cert_reqs=ssl.CERT_REQUIRED)
    mq.reconnect_delay_set(min_delay=1, max_delay=60)

    def on_connect(c, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.error("MQTT connection refused: %s", reason_code)
            return
        c.subscribe(cfg.mqtt_topic, qos=1)
        log.info("Connected to MQTT %s:%s, listening on %s",
                 cfg.mqtt_host, cfg.mqtt_port, cfg.mqtt_topic)

    def on_disconnect(c, userdata, flags, reason_code, properties):
        log.warning("MQTT disconnected (%s); reconnecting", reason_code)

    def on_message(c, userdata, msg):
        hub.handle_message(msg.payload)

    mq.on_connect = on_connect
    mq.on_disconnect = on_disconnect
    mq.on_message = on_message

    def shutdown(signum, frame):
        log.info("Shutting down")
        hub.stop_event.set()
        mq.disconnect()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    mq.connect_async(cfg.mqtt_host, cfg.mqtt_port, keepalive=60)
    mq.loop_forever(retry_first_connection=True)

    writer.flush()
    client.close()


if __name__ == "__main__":
    main()
