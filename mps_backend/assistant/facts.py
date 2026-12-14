"""Step 1-2 of the assistant: understand the question, then compute the facts.

Everything here is READ-ONLY (SELECT queries only) and plain code: the language model never
queries the database and never sees raw telemetry, only the small, already-checked fact sheet
that `build_facts` returns.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone as dt_timezone

import numpy as np
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from telemetry.models import Alert, Satellite, Telemetry
from telemetry.payloads import iso as _iso

from . import anomaly

MAX_SATELLITES = 10          # a fleet answer covers at most this many satellites
MAX_ROWS_PER_SAT = 100_000   # about 27 h at 1 Hz; older rows of a longer window are ignored
MAX_GAPS_LISTED = 5
MAX_ALERTS_LISTED = 8

def iso(dt):
    """ISO-8601 UTC 'Z' string in whole seconds (the assistant never needs fractions)."""
    return None if dt is None else _iso(dt.replace(microsecond=0))


SEVERITY_RANK = {"warning": 1, "critical": 2}

# ----------------------------------------------------------------- the question
_CONTROL_START = re.compile(
    r"^\s*(please\s+)?(can|could|would|will)?\s*(you\s+)?(please\s+)?"
    r"(send|command|uplink|reboot|restart|reset|shut\s?down|power\s+(on|off)|turn|switch|re-?orient|"
    r"re-?point|fire|deploy|upload|execute|set|change|enable|disable)\b", re.I)
_CONTROL_ANY = re.compile(r"\b(telecommand|uplink|send a command|issue a command)\b", re.I)
_SAT_LOOSE = re.compile(r"\bSAT[-_\s]?(\d+)\b", re.I)
_LAST_N = re.compile(r"\b(?:last|past|previous)\s+(\d+)\s*(minute|min|hour|hr|day)s?\b", re.I)
_FOCUS = {
    "battery": r"battery|power|voltage|eps|current",
    "temperature": r"temp|thermal|hot|heat|cold",
    "alerts": r"alert|alarm|fault|warning|problem|issue",
    "link": r"link|comm|signal|contact|connect",
    "anomalies": r"anomal|unusual|strange|odd|abnormal|unexpected|wrong",
}


@dataclass
class Query:
    sat_id: str | None            # None = whole fleet
    unknown_sat: str | None       # a satellite name was given but does not exist
    start: datetime
    end: datetime
    label: str
    focus: list = field(default_factory=list)
    control_request: bool = False


def is_control_request(question: str) -> bool:
    return bool(_CONTROL_START.search(question) or _CONTROL_ANY.search(question))


def parse_question(question: str, now: datetime | None = None) -> Query:
    now = (now or timezone.now()).replace(microsecond=0)
    q = question.strip()
    ql = q.lower()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    max_h = settings.ASSISTANT_MAX_WINDOW_H

    # ---- which satellite? first the exact ids we know, then the "SAT 2" style
    known = list(Satellite.objects.values_list("sat_id", flat=True))
    sat_id, unknown = None, None
    for sid in sorted(known, key=len, reverse=True):
        if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(sid)}(?![A-Za-z0-9_-])", q, re.I):
            sat_id = sid
            break
    if sat_id is None:
        m = _SAT_LOOSE.search(q)
        if m:
            n = int(m.group(1))
            candidates = {f"SAT-{n:02d}", f"SAT-{n}"}
            hit = [s for s in known if s in candidates]
            sat_id, unknown = (hit[0], None) if hit else (None, f"SAT-{n:02d}")
    # a single-satellite fleet means "the satellite" is unambiguous
    if sat_id is None and unknown is None and len(known) == 1:
        sat_id = known[0]

    # ---- which time window?
    m = _LAST_N.search(q)
    if "yesterday" in ql:
        start, end, label = midnight - timedelta(days=1), midnight, "yesterday (UTC)"
    elif m:
        n, unit = int(m.group(1)), m.group(2).lower()
        hours = n / 60 if unit.startswith("min") else n * (24 if unit == "day" else 1)
        hours = max(1 / 60, min(hours, max_h))
        start, end = now - timedelta(hours=hours), now
        label = f"last {int(round(hours * 60))} minutes" if hours < 2 else f"last {hours:g} hours"
    elif re.search(r"\b(last|past)\s+(hour|day)\b", ql):
        hours = 24 if re.search(r"\b(last|past)\s+day\b", ql) else 1
        start, end, label = now - timedelta(hours=hours), now, f"last {hours} hour{'s' if hours > 1 else ''}"
    elif re.search(r"\b(right now|currently|at the moment|current|now)\b", ql):
        start, end, label = now - timedelta(minutes=10), now, "last 10 minutes"
    else:
        start, end, label = midnight, now, "today (UTC)"

    focus = [name for name, rx in _FOCUS.items() if re.search(rx, ql)]
    return Query(sat_id, unknown, start, end, label, focus, is_control_request(q))


# -------------------------------------------------------------------- the facts
def _stats(a):
    return {"min": round(float(a.min()), 2), "max": round(float(a.max()), 2), "avg": round(float(a.mean()), 2)}


def _build_for_satellite(sat: Satellite, start, end, now):
    rows = list(
        Telemetry.objects.filter(satellite=sat, timestamp__gte=start, timestamp__lt=end)
        .order_by("-timestamp", "-id")
        .values_list("timestamp", "battery_v", "battery_i", "temp_c", "sensor_value",
                     "obc_status", "adcs_mode", "link_status")[:MAX_ROWS_PER_SAT]
    )
    rows.reverse()  # oldest first
    age = None if sat.last_seen is None else max(0.0, (now - sat.last_seen).total_seconds())
    out = {
        "sat_id": sat.sat_id,
        "state": sat.state,
        "no_recent_data": age is None or age > settings.MPS_STALE_AFTER_S,
        "last_seen": iso(sat.last_seen),
        "packets_lost_total": sat.packets_lost,
        "packets_in_window": len(rows),
    }

    # ---- alerts that overlap the window (rule-based: thresholds and status flags)
    alerts_qs = (Alert.objects.filter(satellite=sat, opened_at__lt=end)
                 .filter(Q(resolved_at__isnull=True) | Q(resolved_at__gte=start))
                 .order_by("opened_at", "id"))
    alerts = []
    for a in alerts_qs[:200]:
        closed = a.resolved_at
        alerts.append({
            "kind": a.kind, "severity": a.severity, "message": a.message, "value": a.value,
            "opened_at": iso(a.opened_at), "resolved_at": iso(closed), "active": closed is None,
            "duration_s": int(((closed or end) - a.opened_at).total_seconds()),
            "_open": a.opened_at, "_close": closed,
        })
    by_kind = {}
    for a in alerts:
        by_kind[a["kind"]] = by_kind.get(a["kind"], 0) + 1
    out["alerts"] = {
        "count": len(alerts),
        "by_kind": by_kind,
        "active_now": sum(1 for a in alerts if a["active"]),
        "worst_severity": max((a["severity"] for a in alerts), key=SEVERITY_RANK.get, default=None),
        "listed": [{k: v for k, v in a.items() if not k.startswith("_")} for a in alerts[-MAX_ALERTS_LISTED:]],
    }

    if not rows:
        return {**out, "status": "NO_DATA", "telemetry": None,
                "data_gaps": {"count": 0, "total_s": 0, "listed": []},
                "ml_anomalies": {"method": "skipped", "count": 0, "listed": [], "note": "no data"},
                "non_nominal_packets": {"obc": 0, "adcs": 0, "link": 0}}

    epoch = np.array([r[0].timestamp() for r in rows])
    cols = np.array([[r[1], r[2], r[3], r[4]] for r in rows], dtype=float)
    out["telemetry"] = {
        "battery_v": _stats(cols[:, 0]), "battery_a": _stats(cols[:, 1]),
        "temp_c": _stats(cols[:, 2]), "sensor": _stats(cols[:, 3]),
        "latest": {"time": iso(rows[-1][0]), "battery_v": rows[-1][1], "temp_c": rows[-1][3],
                   "obc": rows[-1][5], "adcs": rows[-1][6], "link": rows[-1][7]},
    }
    out["non_nominal_packets"] = {
        "obc": sum(1 for r in rows if r[5] != "NOMINAL"),
        "adcs": sum(1 for r in rows if r[6] == "FAULT"),
        "link": sum(1 for r in rows if r[7] != "OK"),
    }

    # ---- gaps in the data stream (no packets for longer than ASSISTANT_GAP_S)
    gaps = []
    for i in np.flatnonzero(np.diff(epoch) > settings.ASSISTANT_GAP_S):
        gaps.append({"from": iso(rows[i][0]), "to": iso(rows[i + 1][0]), "seconds": int(epoch[i + 1] - epoch[i])})
    out["data_gaps"] = {"count": len(gaps), "total_s": sum(g["seconds"] for g in gaps),
                        "listed": gaps[:MAX_GAPS_LISTED]}

    # ---- AI anomaly detection on the numeric channels
    report = anomaly.detect(epoch, {"battery_v": cols[:, 0], "battery_i": cols[:, 1],
                                    "temp_c": cols[:, 2], "sensor_value": cols[:, 3]})
    listed = []
    for e in report.episodes:
        s_dt = datetime.fromtimestamp(e.start, dt_timezone.utc)
        e_dt = datetime.fromtimestamp(e.end, dt_timezone.utc)
        covering = [a["kind"] for a in alerts
                    if a["_open"] <= e_dt + timedelta(seconds=60)
                    and (a["_close"] is None or a["_close"] >= s_dt - timedelta(seconds=60))]
        listed.append({
            "from": iso(s_dt), "to": iso(e_dt), "duration_s": int(e.duration_s),
            "channel": e.channel, "description": e.description, "peak_z": e.peak_z,
            "also_raised_alert": sorted(set(covering)),
        })
    out["ml_anomalies"] = {"method": report.method, "count": report.total_episodes or len(listed),
                           "listed": listed, "note": report.note}

    # ---- overall verdict
    if out["alerts"]["active_now"] and out["alerts"]["worst_severity"] == "critical":
        status = "CRITICAL"
    elif (out["alerts"]["count"] or out["data_gaps"]["count"] or out["ml_anomalies"]["count"]
          or out["no_recent_data"] or sat.state == "offline"):
        status = "ATTENTION"
    else:
        status = "NOMINAL"
    out["status"] = status
    return out


def build_facts(query: Query, now: datetime | None = None) -> dict:
    now = (now or timezone.now()).replace(microsecond=0)
    sats = Satellite.objects.all()
    if query.sat_id:
        sats = sats.filter(sat_id=query.sat_id)
    sats = list(sats.order_by("sat_id")[:MAX_SATELLITES])
    # a window that ends "now" must include the packet stamped exactly `now` (end is exclusive)
    query_end = query.end + timedelta(seconds=1) if query.end >= now else query.end
    reports = [_build_for_satellite(s, query.start, query_end, now) for s in sats]
    order = {"NO_DATA": 0, "NOMINAL": 1, "ATTENTION": 2, "CRITICAL": 3}
    worst = max((r["status"] for r in reports), key=order.get, default="NO_DATA")
    return {
        "scope": "satellite" if query.sat_id else "fleet",
        "period": query.label,
        "window_utc": [iso(query.start), iso(query.end)],
        "generated_at": iso(now),
        "focus": query.focus,
        "overall_status": worst,
        "satellites": reports,
    }
