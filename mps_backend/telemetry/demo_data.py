"""Simulator-faithful telemetry generator (pure Python, no Django).

It re-implements the maths of the C++ simulator (`satellite_simulator.cpp`) so the dashboard
and the AI assistant can be tried and tested WITHOUT Mosquitto and the C++ program:

* every second battery voltage, temperature and the payload sensor take a small random step,
  the battery current is 0.40 A +- noise;
* every satellite occasionally develops ONE fault (low battery, high temperature, comms loss,
  OBC fault, ADCS fault) that lasts a random time, with the same ramps as the simulator
  (battery sinks 0.04 V/s towards ~6.6 V, temperature climbs 1.5 C/s towards ~75 C).

Used by `manage.py seed_demo` and by the assistant's tests.
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

FAULTS = {  # name: (min_seconds, max_seconds)  (same as FAULT_PROFILES in the simulator)
    "low_battery": (45, 90),
    "high_temp": (30, 75),
    "comms_loss": (10, 30),
    "obc_fault": (10, 40),
    "adcs_fault": (15, 45),
}
LOW_BATTERY_FLOOR_V, HIGH_TEMP_PEAK_C = 6.6, 75.0
BATTERY_STEP_V, HEATING_STEP_C, COOLING_STEP_C = 0.04, 1.5, 1.0


def _approach(current, target, step):
    if current < target:
        return min(current + step, target)
    return max(current - step, target)


def generate(sat_id, start, seconds, seed=1, mean_fault_interval_s=300.0, faults=tuple(FAULTS),
             application_id=100, first_sequence=0, forced=()):
    """Return (payloads, schedule).

    payloads: list of dicts shaped exactly like an `mps/<sat>/telemetry/all` message, one per second
              beginning at `start` (aware UTC datetime).
    schedule: list of {"fault", "start_index", "end_index"} (indices into payloads) - the ground
              truth, used by tests to check that anomalies are found where faults were injected.
    forced:   optional [(fault_name, start_index), ...] that are injected at exactly that second
              (used by tests and by `seed_demo --demo-faults` so a demo always contains faults).
    """
    forced = {int(i): name for name, i in forced}
    rnd = random.Random(seed)
    battery = 8.20 + rnd.uniform(-0.15, 0.15)
    temperature = 41.00 + rnd.uniform(-3.0, 3.0)
    sensor = 100.0 + rnd.uniform(-5.0, 5.0)
    batt_off = temp_off = 0.0
    active, ticks_left, fault_start = None, 0, 0
    payloads, schedule = [], []

    for i in range(seconds):
        battery += rnd.uniform(-0.01, 0.01)
        current = 0.40 + rnd.uniform(-0.05, 0.05)
        temperature += rnd.uniform(-0.5, 0.5)
        sensor += rnd.uniform(-0.5, 0.5)

        # ---- fault state machine (same order as Satellite::update_faults)
        if active is not None:
            ticks_left -= 1
            if ticks_left <= 0:
                schedule.append({"fault": active, "start_index": fault_start, "end_index": i})
                active = None
        elif i in forced or (faults and rnd.random() < 1.0 / mean_fault_interval_s):
            active = forced[i] if i in forced else rnd.choice(list(faults))
            ticks_left = rnd.randint(*FAULTS[active])
            fault_start = i
        target = 0.0
        if active == "low_battery":
            target = min(0.0, LOW_BATTERY_FLOOR_V + rnd.uniform(-0.03, 0.03) - battery)
        batt_off = _approach(batt_off, target, BATTERY_STEP_V)
        target = 0.0
        if active == "high_temp":
            target = max(0.0, HIGH_TEMP_PEAK_C + rnd.uniform(-1.0, 1.0) - temperature)
        temp_off = _approach(temp_off, target, HEATING_STEP_C if target > temp_off else COOLING_STEP_C)

        ts = (start + timedelta(seconds=i)).astimezone(timezone.utc)
        payloads.append({
            "sat_id": sat_id,
            "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "packet": {"version": 1, "type": 1, "application_id": application_id,
                       "sequence": (first_sequence + i) & 0xFFFF, "payload_length": 16, "size_bytes": 24},
            "eps": {"battery_v": round(max(0.0, battery + batt_off), 2), "battery_i": round(current, 2),
                    "temp_c": round(temperature + temp_off, 2)},
            "obc": {"status": "FAULT" if active == "obc_fault" else "NOMINAL"},
            "adcs": {"mode": "FAULT" if active == "adcs_fault" else "SUN_POINTING"},
            "comms": {"link_status": "LOST" if active == "comms_loss" else "OK"},
            "payload": {"payload_on": True, "sensor_value": round(sensor, 2)},
        })
    if active is not None:
        schedule.append({"fault": active, "start_index": fault_start, "end_index": seconds - 1})
    return payloads, schedule
