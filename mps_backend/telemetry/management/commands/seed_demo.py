"""Fill the database with simulator-faithful demo telemetry, no broker or C++ program needed.

    python manage.py seed_demo                      # 2 satellites, last 90 minutes, with faults
    python manage.py seed_demo --sats 3 --minutes 240 --flush

The data goes through the real ingest pipeline (validation, sequence check, alert rules), so the
dashboard, the REST API and the AI assistant behave exactly as with live simulator data.
Use EITHER this command OR the live simulator on one database; add --flush when switching.
"""
import json
import logging
from datetime import datetime, timedelta, timezone as dt_timezone

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from telemetry.demo_data import generate
from telemetry.models import Alert, RejectedMessage, Satellite, Telemetry
from telemetry.processing import Ingestor


class Command(BaseCommand):
    help = "Load simulator-like demo telemetry (with injected faults) ending 'now'."

    def add_arguments(self, parser):
        parser.add_argument("--sats", type=int, default=2, help="number of satellites (default 2)")
        parser.add_argument("--minutes", type=int, default=90, help="history length (default 90)")
        parser.add_argument("--fault-interval", type=float, default=400.0,
                            help="mean seconds between random faults per satellite (default 400)")
        parser.add_argument("--seed", type=int, default=1)
        parser.add_argument("--flush", action="store_true", help="delete existing telemetry first")

    def handle(self, *args, **o):
        if not 1 <= o["sats"] <= 20:
            raise CommandError("--sats must be 1..20")
        if not 5 <= o["minutes"] <= 24 * 60:
            raise CommandError("--minutes must be 5..1440")
        if o["flush"]:
            for model in (Alert, Telemetry, RejectedMessage):
                model.objects.all().delete()
            Satellite.objects.all().delete()
        elif Telemetry.objects.exists():
            raise CommandError("the database already holds telemetry: re-run with --flush "
                               "(mixing demo and live data breaks the sequence checks)")

        seconds = o["minutes"] * 60
        end = timezone.now().replace(microsecond=0)
        start = end - timedelta(seconds=seconds - 1)
        logging.getLogger("telemetry").setLevel(logging.ERROR)   # one log line per alert would flood the console
        ingest = Ingestor(push=lambda *a, **k: None)   # no live push while seeding

        with transaction.atomic():
            for n in range(1, o["sats"] + 1):
                sat = f"SAT-{n:02d}"
                payloads, schedule = generate(sat, start, seconds, seed=o["seed"] + n,
                                              mean_fault_interval_s=o["fault_interval"],
                                              application_id=99 + n)
                ingest.handle_message(f"mps/{sat}/status", json.dumps({"sat_id": sat, "state": "online"}).encode(),
                                      received_at=start)
                for p in payloads:
                    ts = datetime.strptime(p["timestamp"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt_timezone.utc)
                    ingest.handle_message(f"mps/{sat}/telemetry/all", json.dumps(p).encode(), received_at=ts)
                self.stdout.write(f"{sat}: {len(payloads)} packets, {len(schedule)} injected fault(s)")
                for f in schedule:
                    t0 = start + timedelta(seconds=f["start_index"])
                    t1 = start + timedelta(seconds=f["end_index"])
                    self.stdout.write(f"    {f['fault'].upper():<12} {t0:%H:%M:%S} - {t1:%H:%M:%S} UTC")
        self.stdout.write(self.style.SUCCESS(
            f"Done. Alerts opened: {ingest.stats['alerts_opened']}. "
            "Now ask the assistant, e.g. 'What happened to the satellite today?'"))
