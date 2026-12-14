"""AI anomaly detection for numeric telemetry (Isolation Forest + robust statistics).

Why this exists
---------------
The backend's alert rules (`telemetry/rules.py`) are fixed thresholds: temperature > 60 C,
battery < 7.0 V, and OBC/ADCS/comms status flags. They cannot see *how* a value is moving.
This module learns what "normal movement" looks like for a satellite in the question's time
window and reports episodes that deviate from it, typically a fast ramp that is still below
the alert threshold (an early warning), or a ramp on a channel that has no rule at all.

How it works (all in-process, no external service)
--------------------------------------------------
1. Features: for every numeric channel (battery V, battery A, temperature, payload sensor) the
   change over the last 15 and 60 samples. Normal telemetry wanders slowly (random walk), a fault
   is a steep ramp, so *rate of change* separates them far better than absolute values.
2. Each feature is scaled robustly (median / MAD), so the faults themselves do not distort the
   notion of "normal" and the same code works for any satellite.
3. An Isolation Forest (scikit-learn, unsupervised, fixed random seed => repeatable) scores every
   sample. A sample is flagged only if the forest isolates it AND at least one feature is far
   outside the normal spread (robust z >= MIN_Z): this guard keeps false alarms near zero.
4. Flagged samples that are close together are merged into *episodes* with a plain-English
   description ("Temperature rose from 41.2 to 63.8").

If scikit-learn is not installed the same pipeline runs with the robust z-score alone.
Discrete faults (OBC/ADCS/comms flags) are not numeric; they stay with the alert rules.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

try:  # scikit-learn is optional at import time so the rest of the backend never breaks
    from sklearn.ensemble import IsolationForest
except ImportError:  # pragma: no cover
    IsolationForest = None

CHANNELS = {  # key: (label, unit, minimum meaningful scale used when the data is almost constant)
    "battery_v": ("Battery voltage", "V", 0.005),
    "battery_i": ("Battery current", "A", 0.01),
    "temp_c": ("Temperature", "C", 0.25),
    "sensor_value": ("Payload sensor", "", 0.25),
}
LAGS = (15, 60)            # samples (about seconds at 1 Hz)
MIN_ROWS = 200             # fewer samples than this cannot define "normal"
MIN_Z = 7.0                # robust z-score a flagged sample must reach on at least one feature
MERGE_GAP_S = 30.0         # flagged samples closer than this belong to one episode
MIN_EPISODE_SAMPLES = 3
MAX_FIT_ROWS = 20000       # the forest is trained on at most this many samples (evenly spread)
MAX_EPISODES = 10


@dataclass
class Episode:
    start: float                # epoch seconds
    end: float
    samples: int
    channel: str                # e.g. "temp_c"
    direction: str              # "rose" | "fell"
    from_value: float
    to_value: float
    peak_z: float
    description: str

    @property
    def duration_s(self):
        return self.end - self.start


@dataclass
class Report:
    method: str                 # "isolation_forest" | "robust_zscore" | "skipped"
    samples: int
    flagged: int = 0
    episodes: list = field(default_factory=list)
    total_episodes: int = 0     # may exceed len(episodes): only the strongest MAX_EPISODES are kept
    note: str = ""


def _lag_diff(x, k):
    d = np.zeros_like(x)
    if len(x) > k:
        d[k:] = x[k:] - x[:-k]
    return d


def _features(values):
    """Return (names, matrix) of lagged differences, shape (n, channels*lags)."""
    names, cols = [], []
    for key in CHANNELS:
        for k in LAGS:
            names.append((key, k))
            cols.append(_lag_diff(values[key], k))
    return names, np.column_stack(cols)


def _robust_z(matrix, names):
    med = np.median(matrix, axis=0)
    mad = np.median(np.abs(matrix - med), axis=0) * 1.4826
    floor = np.array([CHANNELS[key][2] * (k ** 0.5) for key, k in names])  # random walks grow with sqrt(lag)
    scale = np.maximum(mad, floor)
    return (matrix - med) / scale


def detect(epoch, values, use_forest=True):
    """epoch: 1-D array of sample times (seconds, ascending). values: dict channel -> 1-D array."""
    n = len(epoch)
    if n < MIN_ROWS:
        return Report("skipped", n, note=f"needs at least {MIN_ROWS} samples, got {n}")

    arrays = {k: np.asarray(values[k], dtype=float) for k in CHANNELS}
    names, feats = _features(arrays)
    z = _robust_z(feats, names)
    zmax = np.abs(z).max(axis=1)

    if use_forest and IsolationForest is not None:
        method = "isolation_forest"
        step = max(1, n // MAX_FIT_ROWS)
        forest = IsolationForest(n_estimators=100, contamination="auto", random_state=0, n_jobs=1)
        forest.fit(z[::step])
        isolated = forest.predict(z) == -1
        flagged = isolated & (zmax >= MIN_Z)
    else:
        method = "robust_zscore"
        flagged = zmax >= MIN_Z

    idx = np.flatnonzero(flagged)
    report = Report(method, n, flagged=int(len(idx)))
    if len(idx) == 0:
        return report

    # ---- group flagged samples into episodes
    groups, cur = [], [idx[0]]
    for a, b in zip(idx, idx[1:]):
        if epoch[b] - epoch[a] <= MERGE_GAP_S:
            cur.append(b)
        else:
            groups.append(cur)
            cur = [b]
    groups.append(cur)

    for g in groups:
        if len(g) < MIN_EPISODE_SAMPLES:
            continue
        i0, i1 = g[0], g[-1]
        zz = np.abs(z[g])
        col = int(np.unravel_index(np.argmax(zz), zz.shape)[1])   # strongest feature in the episode
        key, lag = names[col]
        label, unit, _ = CHANNELS[key]
        series = arrays[key]
        before = float(series[max(0, i0 - lag)])                  # value just before the episode began
        seg = series[max(0, i0 - lag): i1 + 1]
        far = int(np.argmax(np.abs(seg - before)))                # the point that moved furthest
        extreme = float(seg[far])
        direction = "rose" if extreme >= before else "fell"
        report.episodes.append(Episode(
            start=float(epoch[i0]), end=float(epoch[i1]), samples=len(g), channel=key,
            direction=direction, from_value=round(before, 2), to_value=round(extreme, 2),
            peak_z=round(float(zz[:, col].max()), 1),
            description=f"{label} {direction} from {before:.2f} to {extreme:.2f}{(' ' + unit) if unit else ''}"
                        f" within about {lag} s",
        ))
    report.total_episodes = len(report.episodes)
    if report.total_episodes > MAX_EPISODES:   # keep the strongest ones, back in time order
        keep = sorted(sorted(report.episodes, key=lambda e: -e.peak_z)[:MAX_EPISODES], key=lambda e: e.start)
        report.episodes = keep
    return report
