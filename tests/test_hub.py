"""Unit tests for weather_hub.py. Run with:  python3 -m unittest discover tests"""

import json
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "hub"))

import weather_hub as wh          # noqa: E402
import simulate_node as sim       # noqa: E402

NOW = 1793910600.0  # 5 Nov 2026 20:30 UTC


def msg(**overrides):
    base = {"node_id": "node1", "seq": 10, "ts": int(NOW) - 1, "temp_c": 27.4, "rh_pct": 55.2,
            "pressure_hpa": 1012.3, "bmp_temp_c": 28.1, "dust_ugm3": 45.3, "dust_raw_mv": 912,
            "rssi_dbm": -67, "uptime_s": 3600}
    base.update(overrides)
    return json.dumps(base).encode()


class TestParseReading(unittest.TestCase):
    def test_valid_message(self):
        r = wh.parse_reading(msg(), NOW)
        self.assertEqual(r.node, "node1")
        self.assertEqual(r.seq, 10)
        self.assertTrue(r.ts_valid)
        self.assertTrue(r.live)
        self.assertAlmostEqual(r.delay_s, 1.0)
        self.assertEqual(r.fields["temp_c"], 27.4)
        self.assertEqual(r.rejected, [])

    def test_invalid_json_rejected(self):
        with self.assertRaises(ValueError):
            wh.parse_reading(b"{not json", NOW)

    def test_missing_seq_rejected(self):
        data = json.loads(msg())
        del data["seq"]
        with self.assertRaises(ValueError):
            wh.parse_reading(json.dumps(data).encode(), NOW)

    def test_bad_node_id_rejected(self):
        with self.assertRaises(ValueError):
            wh.parse_reading(msg(node_id="x; drop"), NOW)

    def test_out_of_range_values_dropped(self):
        r = wh.parse_reading(msg(temp_c=150, rh_pct=-5, pressure_hpa="abc"), NOW)
        self.assertNotIn("temp_c", r.fields)
        self.assertNotIn("rh_pct", r.fields)
        self.assertNotIn("pressure_hpa", r.fields)
        self.assertEqual(sorted(r.rejected), ["pressure_hpa", "rh_pct", "temp_c"])
        self.assertIn("dust_ugm3", r.fields)

    def test_nan_rejected(self):
        r = wh.parse_reading(b'{"node_id":"node1","seq":1,"ts":1793910599,"temp_c":NaN}', NOW)
        self.assertNotIn("temp_c", r.fields)

    def test_unsynced_clock_uses_arrival_time(self):
        r = wh.parse_reading(msg(ts=12345), NOW)
        self.assertFalse(r.ts_valid)
        self.assertEqual(r.t, NOW)
        self.assertIsNone(r.delay_s)
        self.assertFalse(r.live)

    def test_future_timestamp_not_trusted(self):
        r = wh.parse_reading(msg(ts=int(NOW) + 3600), NOW)
        self.assertFalse(r.ts_valid)

    def test_replayed_message_detected(self):
        r = wh.parse_reading(msg(ts=int(NOW) - 600), NOW)
        self.assertTrue(r.ts_valid)
        self.assertFalse(r.live)
        self.assertAlmostEqual(r.delay_s, 600)

    def test_calibration_applied(self):
        cal = {"temp_c": (0.97, -0.5), "dust_ugm3": (0.7, -12.0)}
        r = wh.parse_reading(msg(), NOW, calibration=cal)
        self.assertAlmostEqual(r.fields["temp_c_cal"], 0.97 * 27.4 - 0.5)
        self.assertAlmostEqual(r.fields["dust_ugm3_cal"], 0.7 * 45.3 - 12.0)
        self.assertNotIn("rh_pct_cal", r.fields)

    def test_boot_identifier_stable_within_boot(self):
        a = wh.parse_reading(msg(seq=1, ts=int(NOW) - 100, uptime_s=500), NOW)
        b = wh.parse_reading(msg(seq=11, ts=int(NOW), uptime_s=600), NOW)
        self.assertEqual(a.boot, b.boot)


class TestLinkTracker(unittest.TestCase):
    def feed(self, tracker, seqs, start_t, boot_t, interval=10):
        for s in seqs:
            t = start_t + s * interval
            r = wh.parse_reading(msg(seq=s, ts=int(t), uptime_s=int(t - boot_t)), t + 1)
            tracker.observe(r, t + 1)

    def test_no_loss(self):
        tr = wh.LinkTracker(10)
        start = NOW - 3600
        self.feed(tr, range(360), start, start - 5)
        st = tr.stats("node1", start + 3600)
        self.assertEqual(st["received_1h"], 360)
        self.assertAlmostEqual(st["packet_loss_pct"], 0.0)
        self.assertGreater(st["availability_pct"], 99.0)

    def test_loss_counted(self):
        tr = wh.LinkTracker(10)
        start = NOW - 3600
        seqs = [s for s in range(360) if s % 20 != 7]  # 18 missing = 5%
        self.feed(tr, seqs, start, start - 5)
        st = tr.stats("node1", start + 3600)
        self.assertAlmostEqual(st["packet_loss_pct"], 5.0, places=1)

    def test_duplicates_and_replays_not_double_counted(self):
        tr = wh.LinkTracker(10)
        start = NOW - 3600
        self.feed(tr, range(360), start, start - 5)
        self.feed(tr, range(100, 150), start, start - 5)  # replayed again
        st = tr.stats("node1", start + 3600)
        self.assertEqual(st["received_1h"], 360)
        self.assertAlmostEqual(st["packet_loss_pct"], 0.0)

    def test_reboot_does_not_count_as_loss(self):
        tr = wh.LinkTracker(10)
        start = NOW - 3600
        self.feed(tr, range(180), start, start - 5)                    # first boot
        second_start = start + 1800
        self.feed(tr, range(180), second_start, second_start - 5)      # reboot, seq restarts
        st = tr.stats("node1", start + 3600)
        self.assertEqual(st["received_1h"], 360)
        self.assertAlmostEqual(st["packet_loss_pct"], 0.0)

    def test_outage_lowers_availability_not_loss(self):
        tr = wh.LinkTracker(10)
        start = NOW - 3600
        self.feed(tr, range(180), start, start - 5)   # node then switched off for 30 min
        st = tr.stats("node1", start + 3600)
        self.assertAlmostEqual(st["packet_loss_pct"], 0.0)
        self.assertAlmostEqual(st["availability_pct"], 50.0, delta=1.0)


class TestReference(unittest.TestCase):
    def test_relative_humidity(self):
        self.assertAlmostEqual(wh.relative_humidity(27, 20), 65.4, delta=0.5)
        self.assertAlmostEqual(wh.relative_humidity(20, 20), 100.0)

    def test_pressure_at_altitude(self):
        self.assertAlmostEqual(wh.pressure_at_altitude(1014, 0), 1014)
        self.assertAlmostEqual(wh.pressure_at_altitude(1014, 10), 1012.8, delta=0.1)

    def test_parse_ead(self):
        payload = {"features": [
            {"attributes": {"StationName": "EAD_KhalifaCity", "ObservedAt": 1793890800000,
                            "PM25": 21.0, "PM10": 80.0, "AQI": 55}},
            {"attributes": {"StationName": "EAD_KhalifaCity", "ObservedAt": 1793887200000,
                            "PM25": None, "PM10": 70.0, "AQI": None}},
            {"attributes": {"StationName": "EAD_Mussafah", "ObservedAt": 1793890800000, "PM25": 41.0}},
        ]}
        rows = wh.parse_ead(payload, "EAD_KhalifaCity", 14400)
        self.assertEqual(len(rows), 2)
        t, fields = rows[0]
        self.assertEqual(t, 1793890800 - 14400)
        self.assertEqual(fields, {"pm25": 21.0, "pm10": 80.0, "aqi": 55.0})
        self.assertNotIn("pm25", rows[1][1])

    def test_parse_ead_error(self):
        with self.assertRaises(ValueError):
            wh.parse_ead({"error": {"code": 400}}, "EAD_KhalifaCity", 14400)

    def test_metar_visibility(self):
        f = wh.metar_visibility_km
        self.assertEqual(f({"rawOb": "METAR OMAA 291100Z 19007KT 140V220 CAVOK 31/10 Q1016"}), (10.0, True))
        self.assertEqual(f({"rawOb": "METAR OMAD 291100Z 32009KT 290V350 9999 FEW045 29/15 Q1016"}), (10.0, True))
        self.assertEqual(f({"rawOb": "METAR OMAA 011000Z 30015KT 3000 DU NSC 33/12 Q1010"}), (3.0, False))
        self.assertEqual(f({"rawOb": "METAR OMAA 011000Z 30015KT 0800NDV BR 25/24 Q1012"}), (0.8, False))
        self.assertEqual(f({"rawOb": "", "visib": "6+"}), (10.0, True))
        self.assertEqual(f({"rawOb": "", "visib": 2}), (3.22, False))
        self.assertEqual(f({"rawOb": "", "visib": "1 1/2"}), (2.41, False))
        self.assertEqual(f({}), (None, False))
        rows = wh.parse_metar([{"obsTime": 1793910600, "temp": 32, "dewp": 24, "altim": 1012,
                                "rawOb": "METAR OMAA 011000Z 30015KT 3000 DU NSC 32/24 Q1012"}], 10)
        self.assertEqual(rows[0][1]["visibility_km"], 3.0)
        self.assertEqual(rows[0][1]["visibility_capped"], 0)

    def test_parse_metar(self):
        payload = [{"icaoId": "OMAA", "obsTime": 1793910600, "temp": 27, "dewp": 20, "altim": 1014},
                   {"icaoId": "OMAA", "obsTime": 1793908800, "temp": None, "dewp": None, "altim": 1014}]
        rows = wh.parse_metar(payload, 10)
        self.assertEqual(len(rows), 2)
        t, f = rows[0]
        self.assertEqual(t, 1793910600)
        self.assertEqual(f["temp_c"], 27.0)
        self.assertAlmostEqual(f["rh_pct"], 65.4, delta=0.5)
        self.assertEqual(f["qnh_hpa"], 1014.0)
        self.assertIn("pressure_node_hpa", f)
        self.assertNotIn("temp_c", rows[1][1])


class TestDerived(unittest.TestCase):
    def test_dew_point_round_trip(self):
        for t, rh in ((27, 65), (35, 30), (20, 95), (42, 12)):
            td = wh.dew_point(t, rh)
            self.assertAlmostEqual(wh.relative_humidity(t, td), rh, places=6)

    def test_dew_point_reference(self):
        self.assertAlmostEqual(wh.dew_point(30, 50), 18.4, delta=0.2)

    def test_heat_index_matches_nws_table(self):
        # NWS chart: 90 F and 60% RH -> 100 F; 100 F and 40% RH -> 109 F
        self.assertAlmostEqual(wh.heat_index((90 - 32) * 5 / 9, 60), (100 - 32) * 5 / 9, delta=0.6)
        self.assertAlmostEqual(wh.heat_index((100 - 32) * 5 / 9, 40), (109 - 32) * 5 / 9, delta=0.6)

    def test_heat_index_mild_conditions_close_to_air_temp(self):
        self.assertAlmostEqual(wh.heat_index(22, 50), 22, delta=1.0)

    def test_wet_bulb_stull_reference(self):
        # Stull (2011) worked example: 20 C and 50% RH -> 13.7 C
        self.assertAlmostEqual(wh.wet_bulb(20, 50), 13.7, delta=0.1)

    def test_absolute_humidity(self):
        # Saturated air at 25 C holds about 23 g/m3
        self.assertAlmostEqual(wh.absolute_humidity(25, 100), 23.0, delta=0.3)

    def test_sea_level_pressure_inverts_altitude_conversion(self):
        self.assertAlmostEqual(wh.sea_level_pressure(wh.pressure_at_altitude(1013.2, 25), 25), 1013.2)

    def test_air_quality_categories(self):
        self.assertEqual(wh.air_quality_category(5), 1)
        self.assertEqual(wh.air_quality_category(20), 2)
        self.assertEqual(wh.air_quality_category(50), 3)
        self.assertEqual(wh.air_quality_category(100), 4)
        self.assertEqual(wh.air_quality_category(200), 5)
        self.assertEqual(wh.air_quality_category(400), 6)

    def test_derived_fields_added_to_reading(self):
        r = wh.parse_reading(msg(), NOW, altitude_m=10)
        for name in ("dewpoint_c", "heat_index_c", "wetbulb_c", "abs_humidity_gm3",
                     "pressure_msl_hpa", "temp_gap_c"):
            self.assertIn(name, r.fields)
        self.assertAlmostEqual(r.fields["temp_gap_c"], 28.1 - 27.4)
        self.assertGreater(r.fields["pressure_msl_hpa"], 1012.3)
        self.assertNotIn("aq_category", r.fields)      # only after calibration

    def test_air_quality_only_after_calibration(self):
        r = wh.parse_reading(msg(), NOW, calibration={"dust_ugm3": (0.5, 0.0)})
        self.assertEqual(r.fields["aq_category"], 2.0)  # 45.3 * 0.5 = 22.7 -> Moderate

    def test_tilt_and_movement_accepted(self):
        r = wh.parse_reading(msg(tilt_deg=2.1, moved=1), NOW)
        self.assertEqual(r.fields["tilt_deg"], 2.1)
        self.assertEqual(r.fields["moved"], 1.0)

    def test_metar_derived_fields(self):
        rows = wh.parse_metar([{"obsTime": 1793910600, "temp": 32, "dewp": 24, "altim": 1012}], 10)
        f = rows[0][1]
        for name in ("heat_index_c", "wetbulb_c", "abs_humidity_gm3"):
            self.assertIn(name, f)


class FakePoint:
    def __init__(self, measurement):
        self.measurement, self.tags, self.fields, self.t = measurement, {}, {}, None

    def tag(self, k, v):
        self.tags[k] = v
        return self

    def field(self, k, v):
        self.fields[k] = v
        return self

    def time(self, t, precision):
        self.t = t
        return self


class FakeWriter:
    def __init__(self):
        self.points = []

    def write(self, points):
        self.points.extend(points if isinstance(points, list) else [points])

    def flush(self):
        pass


class TestHub(unittest.TestCase):
    def setUp(self):
        os.environ.update({"INFLUX_TOKEN": "x", "SITE_NAME": "Test site",
                           "EAD_STATION": "EAD_KhalifaCity", "CAL_DUST_UGM3_SLOPE": "0.7"})
        self.cfg = wh.Config()
        self.writer = FakeWriter()
        self.hub = wh.WeatherHub(self.cfg, self.writer, FakePoint, "ns")

    def tearDown(self):
        os.environ.pop("CAL_DUST_UGM3_SLOPE", None)

    def test_message_stored_with_tags_and_latency(self):
        self.hub.handle_message(msg(), NOW)
        p = self.writer.points[0]
        self.assertEqual(p.measurement, "node")
        self.assertEqual(p.tags, {"node_id": "node1", "site": "Test site", "ead_station": "EAD_KhalifaCity"})
        self.assertAlmostEqual(p.fields["latency_s"], 1.0)
        self.assertIsInstance(p.fields["seq"], int)
        self.assertAlmostEqual(p.fields["dust_ugm3_cal"], 0.7 * 45.3)
        self.assertEqual(p.t, int((NOW - 1) * 1e9))

    def test_bad_message_counted_not_stored(self):
        self.hub.handle_message(b"garbage", NOW)
        self.assertEqual(self.writer.points, [])
        self.assertEqual(self.hub.invalid_count, 1)

    def test_link_stats_written(self):
        self.hub.handle_message(msg(), NOW)
        self.hub.write_link_stats(NOW + 5)
        link = [p for p in self.writer.points if p.measurement == "link"]
        self.assertEqual(len(link), 1)
        self.assertIn("last_seen_age_s", link[0].fields)


class TestSimulator(unittest.TestCase):
    def test_simulated_readings_pass_validation(self):
        rng = random.Random(1)
        for i in range(500):
            t = NOW + i * 97
            raw = json.dumps(sim.make_reading(i, t, 1000 + i * 10, rng)).encode()
            r = wh.parse_reading(raw, t + 0.5)
            self.assertEqual(r.rejected, [], raw)
            self.assertTrue(r.live)


if __name__ == "__main__":
    unittest.main()
