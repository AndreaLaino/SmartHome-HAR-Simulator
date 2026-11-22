"""One-person daily plans and isolated, explicitly synthetic HAR observations.

Plans describe intentions, not recognition rules. Only the generated observations
enter HAR features. No live acquisition, model inference or Tk calls happen here.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import random
import re
from uuid import uuid4

from har import storage
from har.catalogue import categories_for, validate_categories
from har.runtime import capture_frame
from models import is_fixture


MODES = ("use", "start_cycle", "outside", "idle", "unknown")
DEFAULT_MODEL = "gemini-3.5-flash-lite"
SOURCE_RUN_COUNT = 9
CONTROL_SECONDS = 15 * 60
_CLOCK = re.compile(r"([01]\d|2[0-3]):([0-5]\d)\Z")


def clock_seconds(value, *, end=False):
    if end and value == "24:00":
        return 86400
    if not isinstance(value, str) or not _CLOCK.fullmatch(value):
        raise ValueError("Use HH:MM times; 24:00 is allowed only for an end.")
    hours, minutes = map(int, value.split(":"))
    return hours * 3600 + minutes * 60


def validate_plan(plan, catalogue):
    if not isinstance(plan, dict) or type(plan.get("schema_version")) is not int or plan["schema_version"] != 1:
        raise ValueError("Unsupported routine schema.")
    if set(plan) - {"schema_version", "name", "assumptions", "periods"}:
        raise ValueError("Unknown routine fields.")
    if not isinstance(plan.get("name"), str) or not plan["name"].strip():
        raise ValueError("Give the routine a name.")
    assumptions = plan.get("assumptions", [])
    if not isinstance(assumptions, list) or any(not isinstance(text, str) for text in assumptions):
        raise ValueError("Routine assumptions must be a list of text.")
    periods = plan.get("periods")
    if not isinstance(periods, list) or not 1 <= len(periods) <= 200:
        raise ValueError("Provide between 1 and 200 periods for one day.")
    result = deepcopy(plan)
    result["name"] = result["name"].strip()
    result["assumptions"] = list(assumptions)
    previous_end = 0
    for index, period in enumerate(result["periods"], 1):
        if (not isinstance(period, dict)
                or set(period) - {"start", "end", "labels", "mode", "category", "device_type", "cycle_minutes"}):
            raise ValueError(f"Period {index}: invalid fields.")
        start, end = clock_seconds(period.get("start")), clock_seconds(period.get("end"), end=True)
        if not previous_end <= start < end:
            raise ValueError(f"Period {index}: times must be ordered, nonoverlapping and have positive duration.")
        previous_end = end
        if period.get("mode") not in MODES:
            raise ValueError(f"Period {index}: choose one of {', '.join(MODES)}.")
        labels = period.get("labels")
        if labels is not None and (not isinstance(labels, list)
                or any(not isinstance(label, str) or not label.strip()
                       or any(char in label for char in ",\r\n") for label in labels)):
            raise ValueError(f"Period {index}: labels must be null or a list of activity names.")
        if labels is not None:
            period["labels"] = list(dict.fromkeys(label.strip() for label in labels))
        else:
            period["labels"] = None
        if period["mode"] == "unknown" and period["labels"] is not None:
            raise ValueError(f"Period {index}: an action that cannot be simulated must stay unlabelled.")
        if period["mode"] == "idle" and period["labels"]:
            raise ValueError(f"Period {index}: idle cannot label a tracked activity; select an object with use.")
        category = period.get("category")
        uses_object = period["mode"] in {"use", "start_cycle"}
        if uses_object:
            period["category"] = validate_categories([category], "device", catalogue)[0]
        elif category is not None:
            raise ValueError(f"Period {index}: only use/start_cycle periods can select an object category.")
        preferred = period.get("device_type")
        if preferred is not None and (not isinstance(preferred, str) or not preferred.strip()):
            raise ValueError(f"Period {index}: invalid device_type.")
        if not uses_object and preferred is not None:
            raise ValueError(f"Period {index}: device_type requires an object.")
        duration = period.get("cycle_minutes", 0)
        if (isinstance(duration, bool) or not isinstance(duration, (int, float))
                or not math.isfinite(duration) or not 0 <= duration <= 1440):
            raise ValueError(f"Period {index}: cycle_minutes must be between 0 and 1440.")
        if period["mode"] == "start_cycle":
            if duration * 60 < end - start:
                raise ValueError(f"Period {index}: the machine cycle cannot end before the person's interaction.")
        elif duration:
            raise ValueError(f"Period {index}: cycle_minutes is only for start_cycle.")
        period.setdefault("category", None)
        period.setdefault("device_type", None)
        period["cycle_minutes"] = duration
    json.dumps(result, allow_nan=False)
    return result


def available_objects(runtime, catalogue):
    return [{"type": obj.type, "categories": categories_for(obj, "device", catalogue)}
            for obj in runtime.get("devices", [])]


def _candidates(period, runtime, catalogue):
    return [obj for obj in runtime.get("devices", [])
            if period["category"] in categories_for(obj, "device", catalogue)
            and (period.get("device_type") is None or obj.type == period["device_type"])
            and (period["mode"] != "start_cycle" or not is_fixture(obj))]


def resolve_plan(plan, runtime, catalogue, *, seed=42):
    """Bind intentions to this scene; labels never participate in object choice."""
    plan = validate_plan(plan, catalogue)
    rng = random.Random(seed)
    resolved = []
    for index, period in enumerate(plan["periods"], 1):
        obj = None
        if period["mode"] in {"use", "start_cycle"}:
            choices = _candidates(period, runtime, catalogue)
            if not choices:
                raise ValueError(f"Period {index}: no compatible {period['category']} object"
                                 + (f" of type {period['device_type']}" if period["device_type"] else "")
                                 + " in this house. Edit the plan or use unknown.")
            obj = rng.choice(choices)
            if not all(not isinstance(getattr(obj, key, None), bool)
                       and isinstance(getattr(obj, key, None), (int, float))
                       and math.isfinite(getattr(obj, key)) for key in ("x", "y")):
                raise ValueError(f"Period {index}: the selected object has no valid position.")
        resolved.append((period, obj))
    return plan, resolved


def example_plan(runtime, catalogue):
    periods = []
    for category, start, end, label in (
        ("Device_Cooking", "07:00", "07:20", "cooking"),
        ("Device_Computer", "17:00", "19:00", "computer_work"),
        ("Device_Seating", "20:00", "20:30", "relaxing"),
    ):
        if any(category in obj["categories"] for obj in available_objects(runtime, catalogue)):
            periods.append({"start": start, "end": end, "labels": [label], "mode": "use", "category": category})
    if not any(period["start"] == "20:00" for period in periods):
        if any("Device_Entertainment" in obj["categories"] for obj in available_objects(runtime, catalogue)):
            periods.append({"start": "20:00", "end": "20:30", "labels": ["relaxing"],
                            "mode": "use", "category": "Device_Entertainment"})
    periods.append({"start": "08:30", "end": "17:00", "labels": [], "mode": "outside"})
    periods.sort(key=lambda item: item["start"])
    return validate_plan({"schema_version": 1, "name": "Local example",
                          "assumptions": ["Illustrative timetable; edit it before generating data."],
                          "periods": periods}, catalogue)


def _vary_plan(plan, rng):
    """Vary action times within separate slots, retaining order and intentions."""
    varied = deepcopy(plan)
    intervals = [(clock_seconds(p["start"]) // 60, clock_seconds(p["end"], end=True) // 60)
                 for p in plan["periods"]]
    for index, (period, (start, end)) in enumerate(zip(varied["periods"], intervals)):
        left = (intervals[index - 1][1] + start) // 2 if index else 0
        right = (end + intervals[index + 1][0]) // 2 if index + 1 < len(intervals) else 1440
        duration = end - start
        spread = min(15, int(duration * .2))
        maximum = min(right - left, duration + spread)
        if period["mode"] == "start_cycle":
            maximum = min(maximum, int(period["cycle_minutes"]))
        duration = rng.randint(max(1, duration - spread), maximum)
        earliest = max(left, start - 15, end - 15 - duration)
        latest = min(right - duration, start + 15, end + 15 - duration)
        shifted = rng.randint(earliest, latest)
        period["start"] = f"{shifted // 60:02d}:{shifted % 60:02d}"
        stop = shifted + duration
        period["end"] = f"{stop // 60:02d}:{stop % 60:02d}"
    return varied


def generate_source_sessions(plan, runtime, catalogue, *, seed=42, sample_seconds=60):
    """Generate a reproducible source batch, including explicit negative controls.

    A separate 15-minute absence control precedes each varied day. Undescribed
    intervals in the user's day remain unlabelled. No LLM or live sensors run.
    """
    plan, _ = resolve_plan(plan, runtime, catalogue, seed=seed)
    if not any(period["labels"] for period in plan["periods"]):
        raise ValueError("The routine needs at least one labelled activity to generate a model.")
    control = generate_session({
        "schema_version": 1, "name": "Synthetic absence control", "periods": [
            {"start": "00:00", "end": "00:15", "mode": "outside", "labels": []}],
    }, runtime, catalogue, seed=seed, sample_seconds=sample_seconds)
    control_frames = [frame for frame in control["frames"] if frame["time_seconds"] < CONTROL_SECONDS]
    rng, traces, accepted = random.Random(seed), set(), 0
    for attempt in range(SOURCE_RUN_COUNT * 20):
        varied = plan if attempt == 0 else _vary_plan(plan, rng)
        run_seed = seed if attempt == 0 else rng.randrange(2**32)
        try:
            session = generate_session(varied, runtime, catalogue, seed=run_seed, sample_seconds=sample_seconds)
        except ValueError as error:
            # Timing/device choices can conflict with a still-running cycle.
            # Retry those variants, while reporting invalid original plans.
            if attempt == 0 or "overlap" not in str(error):
                raise
            continue
        for frame in session["frames"]:
            frame["time_seconds"] += CONTROL_SECONDS
        session["frames"] = deepcopy(control_frames) + session["frames"]
        trace = hashlib.sha256(json.dumps(
            [{key: value for key, value in frame.items() if key != "labels"} for frame in session["frames"]],
            sort_keys=True, allow_nan=False).encode()).hexdigest()
        if trace in traces:
            continue
        traces.add(trace)
        identity = "routine-source-batch-v1:" + session["simulation_session_id"]
        session["simulation_session_id"] = "routine-" + hashlib.sha256(identity.encode()).hexdigest()[:32]
        session["generator"]["source_batch"] = {
            "version": 1, "seed": seed, "index": accepted, "count": SOURCE_RUN_COUNT,
            "control_seconds": CONTROL_SECONDS, "time_jitter_minutes": 15,
            "duration_jitter_fraction": .2, "duration_jitter_max_minutes": 15,
            "original_plan": deepcopy(plan),
        }
        yield session
        accepted += 1
        if accepted == SOURCE_RUN_COUNT:
            return
    raise ValueError("Could not generate enough distinct valid source examples from this routine. "
                     "Check that its actions allow different timings or compatible objects.")


def generate_session(plan, runtime, catalogue, *, seed=42, sample_seconds=60, partition="source"):
    """Sample an isolated virtual scene, retaining unknown intervals as unknown.

    Occupancy jumps between selected object centres; there is no animated route.
    Unsupported sensor modalities remain missing. Appliance power uses existing
    predefined curves or the simulator's constant rated-power fallback.
    """
    from consumption_profiles import consumption_profiles, get_device_consumption
    from lighting import with_integrated_light_meters
    from utils import find_closest_sensor_within_fov, PIR_MAX_DISTANCE, PIR_FOV_ANGLE

    if type(seed) is not int or not 0 <= seed < 2**32:
        raise ValueError("Seed must be an integer between 0 and 4294967295.")
    if type(sample_seconds) is not int or not 10 <= sample_seconds <= 300:
        raise ValueError("Sample interval must be an integer between 10 and 300 seconds.")
    if partition not in {"source", "target"}:
        raise ValueError("Choose source or target.")
    scene = deepcopy(runtime)
    config = storage.validate_house_config(scene.get("har_config"))
    names = [obj.name for obj in scene.get("devices", [])]
    if len(set(names)) != len(names):
        raise ValueError("Objects need distinct names.")
    scene["sensors"] = with_integrated_light_meters(scene.get("sensors", []), scene.get("devices", []))
    sensor_names = [sensor.name for sensor in scene["sensors"]]
    if not sensor_names or len(set(sensor_names)) != len(sensor_names):
        raise ValueError("The house needs sensors with distinct names.")
    for sensor in scene["sensors"]:
        sensor.state = sensor.consumption = None  # Readings live in sensor_states, not configuration.
    for obj in scene["devices"]:
        obj.state = 0
    plan, resolved = resolve_plan(plan, scene, catalogue, seed=seed)
    base_frame = capture_frame({}, scene, 0, catalogue)
    identity = json.dumps({"house": config["house_id"], "scene": base_frame,
                           "periods": [{key: value for key, value in period.items() if key != "labels"}
                                       for period in plan["periods"]],
                           "seed": seed, "sample_seconds": sample_seconds}, sort_keys=True)
    run_id = "routine-" + hashlib.sha256(identity.encode()).hexdigest()[:32]
    rng = random.Random(seed)
    epoch = datetime(2000, 1, 1)
    periods = [(clock_seconds(p["start"]), clock_seconds(p["end"], end=True), p, obj) for p, obj in resolved]
    times = sorted(set(range(0, 86401, sample_seconds)) | {0, 86400}
                   | {time for start, end, _, _ in periods for time in (start, end)})
    cycles = []
    for start, _end, period, obj in periods:
        if period["mode"] == "start_cycle":
            stop = start + period["cycle_minutes"] * 60
            if any(other is obj and max(start, a) < min(stop, b) for a, b, other in cycles):
                raise ValueError("The same appliance cannot start overlapping cycles.")
            cycles.append((start, stop, obj))
    # A second attended use must not stop/restart a still-running appliance cycle.
    for start, end, period, obj in periods:
        if period["mode"] == "use" and not is_fixture(obj):
            if any(other is obj and max(start, a) < min(end, b) for a, b, other in cycles):
                raise ValueError("An attended use overlaps a running cycle on the same appliance.")
    times = sorted(set(times) | {stop for _start, stop, _obj in cycles if stop <= 86400})
    frames = []
    devices = {obj.name: obj for obj in scene["devices"]}
    for seconds in times:
        current = next(((p, obj) for start, end, p, obj in periods if start <= seconds < end), (None, None))
        period, selected = current
        position = (selected.x, selected.y) if selected is not None else None
        outside = period is not None and period["mode"] == "outside"
        pirs = [s for s in scene["sensors"] if s.type == "PIR" and s.direction is not None]
        active_pir = (find_closest_sensor_within_fov(position, pirs, scene.get("walls", []),
                                                    scene.get("doors", []), PIR_MAX_DISTANCE, PIR_FOV_ANGLE)
                      if position is not None else None)
        power = {}
        for obj in scene["devices"]:
            if is_fixture(obj):
                obj.state = None
                continue
            obj.state = 0
            cycle = next(((start, stop) for start, stop, item in cycles if item is obj and start <= seconds < stop), None)
            attended = selected is obj and period["mode"] == "use"
            background = "Device_FoodStorage" in categories_for(obj, "device", catalogue)
            obj.state = int(bool(cycle or attended or background))
            if obj.state:
                start = cycle[0] if cycle else next((a for a, b, _p, item in periods
                                                    if item is obj and a <= seconds < b), 0)
                if obj.type in consumption_profiles:
                    watts = get_device_consumption(obj.name, obj.type, epoch + timedelta(seconds=seconds),
                                                   {obj.name: (epoch + timedelta(seconds=start), obj.type)},
                                                   add_random_noise=False)
                else:
                    watts = float(obj.power)
                if not math.isfinite(watts) or watts < 0:
                    raise ValueError("Appliance power must be finite and nonnegative.")
                power[obj.name] = max(0, watts * rng.uniform(.98, 1.02))
            else:
                power[obj.name] = 0.0
        readings = {}
        for sensor in scene["sensors"]:
            target = devices.get(sensor.associated_device)
            value = None
            if sensor.type == "PIR":
                if outside or (position is not None and sensor.direction is not None):
                    value = int(active_pir is sensor)
            elif sensor.type == "Weight":
                if outside or position is not None:
                    target_position = (target.x, target.y) if target is not None else (sensor.x, sensor.y)
                    occupied = position is not None and math.dist(position, target_position) < 10
                    value = sensor.max_val if occupied else sensor.min_val
                    if target is not None and is_fixture(target):
                        target.state = int(bool(target.state) or occupied)
            elif sensor.type in {"Smart Meter", "Smartmeter"}:
                value = power.get(sensor.associated_device)
            key = "consumption" if sensor.type in {"Smart Meter", "Smartmeter"} else "state"
            readings[sensor.name] = {key: [] if value is None else [float(value)]}
        frame = capture_frame(readings, scene, seconds, catalogue)
        frame["labels"] = deepcopy(period["labels"]) if period is not None else None
        frames.append(frame)
    return storage.validate_session({
        "schema_version": 1, "session_id": uuid4().hex, "simulation_session_id": run_id,
        "house_id": config["house_id"], "house_label": config["house_label"], "partition": partition,
        "created_at": datetime.now(timezone.utc).isoformat(), "provenance": "scripted-synthetic",
        "catalogue": deepcopy(catalogue), "frames": frames,
        "generator": {"kind": "daily-routine", "version": 1, "seed": seed, "sample_seconds": sample_seconds,
                      "plan": plan, "limits": ["Instant moves between object centres; fixed walls and doors.",
                                              "Predefined/rated appliance loads with seeded 2% variability.",
                                              "Food-storage devices run in the background; other unused devices are off.",
                                              "Only virtual PIR, Weight and linked Smart Meter readings are generated.",
                                              "Unknown positions and unsupported readings remain missing."]},
    })
