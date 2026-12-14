from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from django.core.cache import cache
from rest_framework.test import APITestCase
from rest_framework.throttling import ScopedRateThrottle

from telemetry.models import Alert, RejectedMessage, Satellite, Telemetry

from .helpers import load_demo

NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
URL = "/api/assistant/ask/"


class AskApiTests(APITestCase):
    def setUp(self):
        cache.clear()   # the throttle counters live in the cache
        p = patch("django.utils.timezone.now", return_value=NOW)
        p.start()
        self.addCleanup(p.stop)
        q = patch("assistant.llm.requests.post", side_effect=requests.ConnectionError("no ollama"))
        q.start()
        self.addCleanup(q.stop)

    def ask(self, question, expect=200):
        r = self.client.post(URL, {"question": question}, format="json")
        self.assertEqual(r.status_code, expect, r.content)
        return r.json()

    def test_no_satellites_yet(self):
        d = self.ask("What happened to the satellite today?")
        self.assertEqual(d["source"], "system")
        self.assertIn("No satellites", d["summary"])

    def test_the_headline_question(self):
        load_demo(seconds=1800, seed=7, end=NOW, forced=[("low_battery", 600)])
        d = self.ask("What happened to the satellite today?")
        self.assertEqual(set(d), {"question", "period", "window_utc", "summary", "source", "model", "grounded",
                                  "note", "facts"})
        self.assertEqual(d["period"], "today (UTC)")
        self.assertIn("SAT-01", d["summary"])
        self.assertIn("BATTERY_LOW", d["summary"])
        self.assertEqual(d["facts"]["satellites"][0]["ml_anomalies"]["method"], "isolation_forest")

    def test_llm_answer_is_returned_when_grounded(self):
        load_demo(seconds=900, seed=21, end=NOW)
        reply = MagicMock()
        reply.json.return_value = {"message": {"content": "SAT-01 is nominal and sent 900 packets."}}
        with patch("assistant.llm.requests.post", return_value=reply):
            d = self.ask("What happened today?")
        self.assertEqual((d["source"], d["summary"]), ("llm", "SAT-01 is nominal and sent 900 packets."))

    def test_control_requests_are_refused_without_touching_data_or_llm(self):
        load_demo(seconds=300, seed=21, end=NOW)
        with patch("assistant.llm.requests.post") as post:
            d = self.ask("Please reboot SAT-01 now")
        post.assert_not_called()
        self.assertEqual(d["source"], "system")
        self.assertIn("information-only", d["summary"])
        self.assertIsNone(d["facts"])

    def test_unknown_satellite(self):
        load_demo(seconds=300, seed=21, end=NOW)
        d = self.ask("How is SAT-09?")
        self.assertIn("SAT-09", d["summary"])
        self.assertIn("SAT-01", d["summary"])

    def test_bad_input(self):
        for body in ({}, {"question": ""}, {"question": "   "}, {"question": 5}, {"question": "x" * 301}):
            r = self.client.post(URL, body, format="json")
            self.assertEqual(r.status_code, 400, body)
            self.assertIn("question", r.json())

    def test_get_is_not_allowed(self):
        self.assertEqual(self.client.get(URL).status_code, 405)

    def test_asking_never_changes_any_data(self):
        load_demo(seconds=900, seed=21, end=NOW, forced=[("high_temp", 300)])
        before = [m.objects.count() for m in (Satellite, Telemetry, Alert, RejectedMessage)]
        sat_before = list(Satellite.objects.values())
        for q in ("What happened today?", "reboot SAT-01", "SAT-01 last hour", "SAT-42?"):
            self.ask(q)
        self.assertEqual(before, [m.objects.count() for m in (Satellite, Telemetry, Alert, RejectedMessage)])
        self.assertEqual(sat_before, list(Satellite.objects.values()))

    def test_requests_are_rate_limited(self):
        load_demo(seconds=300, seed=21, end=NOW)
        with patch.object(ScopedRateThrottle, "THROTTLE_RATES", {"assistant": "3/min"}):
            codes = [self.client.post(URL, {"question": "status"}, format="json").status_code for _ in range(5)]
        self.assertEqual(codes, [200, 200, 200, 429, 429])

    def test_status_endpoint(self):
        with patch("assistant.llm.requests.get", side_effect=requests.ConnectionError("no ollama")):
            d = self.client.get("/api/assistant/status/").json()
        self.assertEqual(d["llm"]["reachable"], False)
        self.assertEqual(d["anomaly_detector"], "isolation_forest")


class ReadOnlyGuaranteeTests(APITestCase):
    """The assistant package must stay information-only: no writes, no MQTT, no command code."""

    FORBIDDEN = (".save(", ".create(", ".update(", ".delete(", "bulk_create", "bulk_update", "get_or_create",
                 "update_or_create", "paho", "publish(", "mqtt", ".raw(", ".execute(")

    def test_no_write_or_command_code_in_the_assistant_package(self):
        package = Path(__file__).resolve().parent.parent
        offenders = []
        for path in package.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            for token in self.FORBIDDEN:
                if token in text:
                    offenders.append(f"{path.name}: {token}")
        self.assertEqual(offenders, [])
