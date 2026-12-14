from datetime import datetime, timezone

import numpy as np
from django.test import SimpleTestCase

from assistant import anomaly
from telemetry.demo_data import generate

START = datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)


def arrays(payloads):
    return (np.arange(len(payloads), dtype=float), {
        "battery_v": np.array([p["eps"]["battery_v"] for p in payloads]),
        "battery_i": np.array([p["eps"]["battery_i"] for p in payloads]),
        "temp_c": np.array([p["eps"]["temp_c"] for p in payloads]),
        "sensor_value": np.array([p["payload"]["sensor_value"] for p in payloads]),
    })


class AnomalyTests(SimpleTestCase):
    def test_clean_data_gives_no_false_alarms(self):
        for seed in (1, 2, 3, 4, 5):
            payloads, _ = generate("SAT-01", START, 6 * 3600, seed=seed, faults=())
            report = anomaly.detect(*arrays(payloads))
            self.assertEqual(report.total_episodes, 0, f"seed {seed}: {report.episodes}")

    def test_injected_ramps_are_found_where_they_happened(self):
        forced = [("low_battery", 600), ("high_temp", 1500), ("low_battery", 2400)]
        payloads, schedule = generate("SAT-01", START, 3600, seed=11, faults=(), forced=forced)
        report = anomaly.detect(*arrays(payloads))
        self.assertEqual(report.method, "isolation_forest")
        self.assertEqual(len(schedule), 3)
        for fault in schedule:
            hit = [e for e in report.episodes
                   if e.start <= fault["end_index"] + 60 and e.end >= fault["start_index"] - 5]
            self.assertTrue(hit, f"missed {fault}")
        kinds = {(e.channel, e.direction) for e in report.episodes}
        self.assertIn(("battery_v", "fell"), kinds)
        self.assertIn(("temp_c", "rose"), kinds)

    def test_description_is_plain_english(self):
        payloads, _ = generate("SAT-01", START, 1800, seed=3, faults=(), forced=[("high_temp", 900)])
        report = anomaly.detect(*arrays(payloads))
        self.assertTrue(report.episodes)
        text = report.episodes[0].description
        self.assertTrue(text.startswith("Temperature rose from "), text)
        self.assertIn(" C within about ", text)

    def test_zscore_fallback_without_forest(self):
        payloads, _ = generate("SAT-01", START, 1800, seed=3, faults=(), forced=[("high_temp", 900)])
        report = anomaly.detect(*arrays(payloads), use_forest=False)
        self.assertEqual(report.method, "robust_zscore")
        self.assertTrue(report.episodes)

    def test_too_little_data_is_skipped_not_guessed(self):
        payloads, _ = generate("SAT-01", START, 100, seed=1, faults=())
        report = anomaly.detect(*arrays(payloads))
        self.assertEqual((report.method, report.total_episodes), ("skipped", 0))

    def test_constant_data_does_not_crash_or_alarm(self):
        n = 500
        values = {k: np.full(n, 5.0) for k in anomaly.CHANNELS}
        report = anomaly.detect(np.arange(n, dtype=float), values)
        self.assertEqual(report.total_episodes, 0)

    def test_many_episodes_are_capped_to_the_strongest(self):
        forced = [("high_temp", 300 + 400 * i) for i in range(14)]
        payloads, _ = generate("SAT-01", START, 6500, seed=5, faults=(), forced=forced)
        report = anomaly.detect(*arrays(payloads))
        self.assertGreater(report.total_episodes, anomaly.MAX_EPISODES)
        self.assertEqual(len(report.episodes), anomaly.MAX_EPISODES)
        starts = [e.start for e in report.episodes]
        self.assertEqual(starts, sorted(starts))
