"""Step 3 of the assistant: turn the fact sheet into a short answer with a LOCAL LLM (Ollama).

Safety design (the model is a *writer*, never a source of truth):
  * it only receives the computed fact sheet, never raw telemetry or database access;
  * the system prompt forbids inventing data and forbids anything but a status summary;
  * its answer is checked: every number it writes must appear in the fact sheet (rounding allowed).
    If not, the answer is thrown away and a deterministic template summary is returned instead;
  * if Ollama is off, slow or errors, the same template summary is returned (the feature never breaks).
The assistant has no tools and no code path to send commands to a satellite.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone as dt_timezone

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are the status assistant of a satellite ground-station dashboard. You are READ-ONLY.
You are given a JSON fact sheet computed from stored telemetry. Answer the operator's question with a short
summary: at most 5 sentences, plain text, no markdown, no lists.

Rules:
- Use ONLY facts from the JSON. Never invent, estimate, round differently or add numbers, times or causes.
- Copy numbers and times exactly as written in the JSON. Times are UTC.
- Mention: whether the satellite(s) are nominal, packets received, battery and temperature ranges,
  alerts raised (by kind), data gaps, and any "ml_anomalies" (unusual episodes found by AI detection).
  If an anomaly lists "also_raised_alert" as empty, say it was detected without a threshold alert.
- If the question has a "focus", cover that topic first.
- If several satellites are nominal, group them in one sentence.
- If status is NO_DATA say that no telemetry was received for the period.
- You cannot control satellites. If asked to, say this assistant is information-only."""

_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_NUM = re.compile(r"\d+(?:\.\d+)?")


class LLMError(Exception):
    pass


# ---------------------------------------------------------------- fact sheet for the model
def _human_seconds(s):
    s = int(s)
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min {s % 60} s"
    return f"{s // 3600} h {(s % 3600) // 60} min"


def llm_view(facts: dict) -> dict:
    """Compact copy of the facts for the model: short times, rounded floats, readable durations."""
    start = datetime.strptime(facts["window_utc"][0], "%Y-%m-%dT%H:%M:%SZ")
    end = datetime.strptime(facts["window_utc"][1], "%Y-%m-%dT%H:%M:%SZ")
    ends_at_midnight = end.hour == end.minute == end.second == 0 and (end - start).total_seconds() <= 86400
    same_day = start.date() == end.date() or ends_at_midnight   # e.g. "yesterday" ends at 00:00 of today
    fmt = "%H:%M:%S" if same_day else "%d %b %H:%M"

    def walk(v):
        if isinstance(v, dict):
            out = {}
            for k, x in v.items():
                out[k] = walk(x)
                if k in ("duration_s", "seconds", "total_s") and isinstance(x, (int, float)):
                    out[k.replace("_s", "").replace("seconds", "duration") + "_text"] = _human_seconds(x)
            return out
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, float):
            return round(v, 2)
        if isinstance(v, str) and _ISO.match(v):
            return datetime.strptime(v, "%Y-%m-%dT%H:%M:%SZ").strftime(fmt) + " UTC"
        return v

    view = walk({k: v for k, v in facts.items() if k not in ("generated_at", "window_utc")})
    view["window"] = [datetime.strptime(x, "%Y-%m-%dT%H:%M:%SZ").strftime(fmt) + " UTC" for x in facts["window_utc"]]
    return view


# ------------------------------------------------------------------- grounding check
def ungrounded_numbers(summary: str, fact_text: str) -> list[str]:
    """Numbers in `summary` that cannot be traced back to `fact_text` (rounding is allowed)."""
    allowed = [float(t) for t in _NUM.findall(fact_text)]
    bad = []
    for token in _NUM.findall(summary):
        decimals = len(token.split(".")[1]) if "." in token else 0
        value = float(token)
        if not any(abs(round(a, decimals) - value) < 1e-9 for a in allowed):
            bad.append(token)
    return bad


# ------------------------------------------------------------------ template fallback
def template_summary(facts: dict) -> str:
    view = llm_view(facts)
    period = facts["period"]
    sats = view["satellites"]
    if not sats:
        return "No satellites have reported telemetry yet."
    lines = []
    quiet = []
    for s in sats:
        sid = s["sat_id"]
        if s["status"] == "NO_DATA":
            lines.append(f"No telemetry was received from {sid} for {period}.")
            continue
        t = s["telemetry"]
        al, gaps, ml = s["alerts"], s["data_gaps"], s["ml_anomalies"]
        if s["status"] == "NOMINAL":
            quiet.append(s)
            continue
        headline = "has critical issues" if s["status"] == "CRITICAL" else "has issues to review"
        parts = [f"{sid} {headline}: {s['packets_in_window']} packets, "
                 f"battery {t['battery_v']['min']}-{t['battery_v']['max']} V, "
                 f"temperature {t['temp_c']['min']}-{t['temp_c']['max']} C."]
        if al["count"]:
            kinds = ", ".join(f"{k} x{n}" for k, n in al["by_kind"].items())
            parts.append(f"{al['count']} alert(s) ({kinds}), {al['active_now']} still active.")
        if gaps["count"]:
            parts.append(f"{gaps['count']} data gap(s), {gaps['total_text']} in total.")
        if ml["count"]:
            first = ml["listed"][0]
            extra = "" if first["also_raised_alert"] else " (no threshold alert was raised)"
            parts.append(f"AI detection found {ml['count']} unusual episode(s), first: "
                         f"{first['description']} at {first['from']}{extra}.")
        if s["no_recent_data"]:
            parts.append("No recent data is arriving.")
        lines.append(" ".join(parts))
    if quiet:
        names = ", ".join(s["sat_id"] for s in quiet)
        s0 = quiet[0]["telemetry"]
        total = sum(s["packets_in_window"] for s in quiet)
        lines.insert(0, f"{names} {'is' if len(quiet) == 1 else 'are'} nominal for {period}: {total} packets, "
                        f"battery {s0['battery_v']['min']}-{s0['battery_v']['max']} V, "
                        f"temperature {s0['temp_c']['min']}-{s0['temp_c']['max']} C, "
                        f"no alerts, data gaps or anomalies.")
    return " ".join(lines)


# ------------------------------------------------------------------------- Ollama
def _ollama(question: str, view: dict) -> str:
    payload = {
        "model": settings.OLLAMA_MODEL,
        "stream": False,
        "keep_alive": "10m",
        "options": {"temperature": 0.1, "num_predict": 400, "num_ctx": 4096},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"Question: {question}\n\nFact sheet (JSON):\n"
                                        f"{json.dumps(view, separators=(',', ':'))}"},
        ],
    }
    try:
        r = requests.post(f"{settings.OLLAMA_URL.rstrip('/')}/api/chat", json=payload,
                          timeout=settings.OLLAMA_TIMEOUT_S)
        r.raise_for_status()
        text = (r.json().get("message") or {}).get("content", "").strip()
    except (requests.RequestException, ValueError) as exc:
        raise LLMError(f"Ollama request failed: {exc}") from None
    if not text:
        raise LLMError("Ollama returned an empty answer")
    return text


def summarize(question: str, facts: dict) -> dict:
    """Return {"summary", "source", "model", "grounded", "note"}."""
    template = template_summary(facts)
    if not settings.ASSISTANT_LLM_ENABLED:
        return {"summary": template, "source": "template", "model": None, "grounded": True,
                "note": "LLM disabled (ASSISTANT_LLM=0)"}
    view = llm_view(facts)
    try:
        text = _ollama(question, view)
    except LLMError as exc:
        logger.warning("assistant: %s", exc)
        return {"summary": template, "source": "template", "model": None, "grounded": True,
                "note": "Local LLM unavailable, showing the rule-based summary"}
    bad = ungrounded_numbers(text, json.dumps(view))
    if bad:
        logger.warning("assistant: LLM answer rejected, numbers not in the facts: %s", bad)
        return {"summary": template, "source": "template", "model": settings.OLLAMA_MODEL, "grounded": False,
                "note": f"The model's answer contained numbers not found in the data ({', '.join(bad[:5])}); "
                        "showing the rule-based summary instead"}
    return {"summary": text, "source": "llm", "model": settings.OLLAMA_MODEL, "grounded": True, "note": ""}


def ollama_status() -> dict:
    """Is the local LLM reachable, and is the configured model pulled?"""
    info = {"enabled": settings.ASSISTANT_LLM_ENABLED, "url": settings.OLLAMA_URL,
            "model": settings.OLLAMA_MODEL, "reachable": False, "model_available": False}
    if not settings.ASSISTANT_LLM_ENABLED:
        return info
    try:
        r = requests.get(f"{settings.OLLAMA_URL.rstrip('/')}/api/tags", timeout=2)
        r.raise_for_status()
        names = [m.get("name", "") for m in r.json().get("models", [])]
        info["reachable"] = True
        want = settings.OLLAMA_MODEL
        info["model_available"] = any(n == want or n.split(":")[0] == want.split(":")[0] and ":" not in want
                                      for n in names)
    except (requests.RequestException, ValueError):
        pass
    return info
