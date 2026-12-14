import json
from datetime import datetime, timedelta, timezone as dt_timezone

from django.utils import timezone

from telemetry.demo_data import generate
from telemetry.processing import Ingestor


def load_demo(sat="SAT-01", seconds=1800, forced=(), seed=7, end=None, interval=1e9, app_id=100):
    """Ingest simulator-faithful data ending `end` (default: now) through the real pipeline.
    Returns the fault schedule (ground truth) and the start time."""
    end = (end or timezone.now()).replace(microsecond=0)
    start = end - timedelta(seconds=seconds - 1)
    payloads, schedule = generate(sat, start, seconds, seed=seed, mean_fault_interval_s=interval,
                                  application_id=app_id, forced=forced)
    ing = Ingestor(push=lambda *a, **k: None)
    ing.handle_message(f"mps/{sat}/status", json.dumps({"sat_id": sat, "state": "online"}).encode(), received_at=start)
    for p in payloads:
        ts = datetime.strptime(p["timestamp"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt_timezone.utc)
        ing.handle_message(f"mps/{sat}/telemetry/all", json.dumps(p).encode(), received_at=ts)
    return schedule, start
