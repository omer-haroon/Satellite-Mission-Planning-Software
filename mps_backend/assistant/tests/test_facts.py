from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from django.test import TestCase

from assistant import facts as F
from telemetry.models import Satellite, Telemetry

from .helpers import load_demo

NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
MIDNIGHT = datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)


class ParseQuestionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        Satellite.objects.create(sat_id="SAT-01")
        Satellite.objects.create(sat_id="SAT-02")
        Satellite.objects.create(sat_id="CUBE_7")

    def parse(self, q):
        return F.parse_question(q, NOW)

    def test_default_is_today_for_the_whole_fleet(self):
        q = self.parse("What happened to the satellite today?")
        self.assertEqual((q.sat_id, q.start, q.end, q.label), (None, MIDNIGHT, NOW, "today (UTC)"))

    def test_single_satellite_fleet_means_that_satellite(self):
        Satellite.objects.exclude(sat_id="SAT-01").delete()
        self.assertEqual(self.parse("What happened to the satellite today?").sat_id, "SAT-01")

    def test_named_satellite_and_yesterday(self):
        q = self.parse("how was sat 2 yesterday")
        self.assertEqual((q.sat_id, q.start, q.end), ("SAT-02", MIDNIGHT - timedelta(days=1), MIDNIGHT))

    def test_custom_satellite_ids_are_matched(self):
        self.assertEqual(self.parse("anything wrong with cube_7?").sat_id, "CUBE_7")

    def test_unknown_satellite_is_reported_not_guessed(self):
        q = self.parse("status of SAT-07")
        self.assertEqual((q.sat_id, q.unknown_sat), (None, "SAT-07"))

    def test_relative_windows(self):
        self.assertEqual(self.parse("last 3 hours").start, NOW - timedelta(hours=3))
        q = self.parse("what happened in the last 90 minutes")
        self.assertEqual((q.start, q.label), (NOW - timedelta(minutes=90), "last 90 minutes"))
        self.assertEqual(self.parse("any problem in the last hour?").start, NOW - timedelta(hours=1))
        self.assertEqual(self.parse("how is it right now").start, NOW - timedelta(minutes=10))

    def test_window_is_capped(self):
        q = self.parse("last 500 hours")
        self.assertEqual(q.end - q.start, timedelta(hours=48))

    def test_focus_keywords(self):
        self.assertEqual(set(self.parse("battery and temperature okay?").focus), {"battery", "temperature"})
        self.assertIn("anomalies", self.parse("anything unusual?").focus)

    def test_control_requests_are_recognised_but_status_questions_are_not(self):
        for q in ("reboot SAT-01", "Please send a command to SAT-01", "turn off the payload",
                  "can you restart the obc", "uplink a new schedule"):
            self.assertTrue(F.is_control_request(q), q)
        for q in ("What happened to the satellite today?", "did SAT-01 reset today?",
                  "was there a command failure?", "why did the battery drop"):
            self.assertFalse(F.is_control_request(q), q)


class BuildFactsTests(TestCase):
    def setUp(self):
        patcher = patch("django.utils.timezone.now", return_value=NOW)
        patcher.start()
        self.addCleanup(patcher.stop)

    def facts(self, text="What happened today?"):
        return F.build_facts(F.parse_question(text, NOW), NOW)

    def test_faulty_satellite_is_reported_with_alerts_anomaly_and_status_counts(self):
        forced = [("low_battery", 600), ("comms_loss", 1200)]
        load_demo(seconds=1800, forced=forced, end=NOW)
        f = self.facts()
        sat = f["satellites"][0]
        self.assertEqual((f["scope"], sat["sat_id"], sat["packets_in_window"]), ("satellite", "SAT-01", 1800))
        self.assertEqual(sat["status"], "ATTENTION")          # alerts happened, but none is active any more
        kinds = sat["alerts"]["by_kind"]
        self.assertIn("BATTERY_LOW", kinds)
        self.assertIn("COMMS_LOST", kinds)
        self.assertGreater(sat["non_nominal_packets"]["link"], 0)
        self.assertEqual(sat["non_nominal_packets"]["obc"], 0)
        ml = sat["ml_anomalies"]
        self.assertEqual(ml["method"], "isolation_forest")
        battery = [e for e in ml["listed"] if e["channel"] == "battery_v"]
        self.assertTrue(battery)
        self.assertIn("BATTERY_LOW", battery[0]["also_raised_alert"])
        self.assertIn("fell", battery[0]["description"])
        self.assertEqual(sat["telemetry"]["battery_v"]["min"] < 7.0, True)

    def test_critical_means_a_critical_alert_is_active_right_now(self):
        load_demo(seconds=1800, forced=[("comms_loss", 1790)], end=NOW)   # still LOST at the last packet
        sat = self.facts()["satellites"][0]
        self.assertEqual((sat["status"], sat["alerts"]["active_now"]), ("CRITICAL", 1))
        self.assertTrue(sat["alerts"]["listed"][-1]["active"])

    def test_clean_satellite_is_nominal(self):
        load_demo(seconds=1200, seed=21, end=NOW)
        sat = self.facts()["satellites"][0]
        self.assertEqual(sat["status"], "NOMINAL", sat["alerts"])
        self.assertEqual((sat["alerts"]["count"], sat["data_gaps"]["count"], sat["ml_anomalies"]["count"]),
                         (0, 0, 0))

    def test_data_gap_is_detected(self):
        _, start = load_demo(seconds=1200, seed=21, end=NOW)
        cut_from, cut_to = start + timedelta(seconds=400), start + timedelta(seconds=460)
        Telemetry.objects.filter(timestamp__gte=cut_from, timestamp__lt=cut_to).delete()
        sat = self.facts()["satellites"][0]
        gaps = sat["data_gaps"]
        self.assertEqual(gaps["count"], 1)
        self.assertEqual(gaps["listed"][0]["seconds"], 61)
        self.assertEqual(sat["status"], "ATTENTION")

    def test_satellite_without_data_in_window_is_no_data(self):
        load_demo(seconds=1200, seed=21, end=NOW)
        sat = self.facts("how was SAT-01 yesterday")["satellites"][0]
        self.assertEqual((sat["status"], sat["packets_in_window"], sat["telemetry"]), ("NO_DATA", 0, None))

    def test_fleet_scope_lists_every_satellite_and_overall_status_is_the_worst(self):
        load_demo("SAT-01", seconds=1200, seed=21, end=NOW)
        load_demo("SAT-02", seconds=1200, seed=22, end=NOW, forced=[("obc_fault", 500)], app_id=101)
        f = self.facts()
        self.assertEqual(f["scope"], "fleet")
        self.assertEqual([s["sat_id"] for s in f["satellites"]], ["SAT-01", "SAT-02"])
        self.assertEqual(f["satellites"][0]["status"], "NOMINAL")
        self.assertEqual(f["overall_status"], f["satellites"][1]["status"])
        self.assertIn("OBC_FAULT", f["satellites"][1]["alerts"]["by_kind"])

    def test_times_are_whole_second_utc_strings(self):
        load_demo(seconds=300, seed=21, end=NOW)
        f = self.facts()
        self.assertTrue(f["window_utc"][1].endswith("Z") and "." not in f["window_utc"][1])
