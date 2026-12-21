"""One-person daily plans and isolated, explicitly synthetic HAR observations.

Plans describe intentions; explicit "strict" time limits also constrain recognition.
Observed readings and the simulated clock enter new models' features.
No live acquisition, model inference or Tk calls happen here.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import random
from uuid import uuid4

from har import storage
from har.catalogue import categories_for, category_name, validate_categories
from har.features import METERED_USE_POLICY
from har.pir_context import pir_covers, room_index
from har.presence_policy import period_metered_requirement
from har.runtime import capture_frame
from har.temporal import DAY_SECONDS, TimeConstraintError, clock_seconds, habit_context_labels, strict_windows
from har.temperature import THERMAL_SCHEMA_VERSION, ThermalSimulation
from models import is_fixture


MODES = ("use", "start_cycle", "handle", "outside", "idle", "unknown")
# Modes that place the person at a selected object. "handle" means the person is
# at the object without switching it on (for example loading a washing machine);
# a Switch linked to that object reads open for the whole period.
OBJECT_MODES = frozenset({"use", "start_cycle", "handle"})
# Optional intention of a handle period at an appliance's contents. During one
# simulated day each appliance remembers its contents: unknown at the start,
# "loaded" after a load, "washed" after a cycle and "empty" after an unload.
HANDLE_ACTIONS = ("load", "unload")
DEFAULT_MODEL = "gemini-3.5-flash-lite"
SOURCE_RUN_COUNT = 9
CONTROL_SECONDS = 15 * 60
# Independent days vary each activity's duration by at most this much.
INDEPENDENT_DAY_DURATION_JITTER_MINUTES = 5


class PresencePlanError(ValueError):
    """The planned presence observation is incompatible with the active house."""


class CycleOverlapError(ValueError):
    """An appliance would start a cycle, or be used or handled, while its cycle runs.

    With several compatible appliances this can depend on random object
    choices, so varied days retry it; an original plan is reported.
    """


def _appliance_cycles(periods):
    """Running cycles as (start, stop, appliance) from (start, end, period, object) in seconds."""
    cycles = []
    for start, _end, period, obj in periods:
        if period["mode"] == "start_cycle":
            stop = start + period["cycle_minutes"] * 60
            if any(other is obj and max(start, a) < min(stop, b) for a, b, other in cycles):
                raise CycleOverlapError("The same appliance cannot start overlapping cycles.")
            cycles.append((start, stop, obj))
    # A second attended use must not stop/restart a still-running appliance cycle,
    # and its door cannot be loaded or unloaded while the cycle runs.
    for start, end, period, obj in periods:
        if period["mode"] in {"use", "handle"} and not is_fixture(obj):
            if any(other is obj and max(start, a) < min(end, b) for a, b, other in cycles):
                action = "An attended use" if period["mode"] == "use" else "Handling"
                raise CycleOverlapError(f"{action} overlaps a running cycle on the same appliance.")
    return cycles


class ContentConflictError(ValueError):
    """No compatible appliance has contents that allow a load, cycle or unload.

    With several compatible appliances this can depend on earlier random object
    choices, so varied days retry it like an overlapping cycle.
    """


def _validated_plan_header(plan):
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
    return result


def validate_plan(plan, catalogue):
    result = _validated_plan_header(plan)
    previous_end = 0
    for index, period in enumerate(result["periods"], 1):
        if (not isinstance(period, dict)
                or set(period) - {"start", "end", "labels", "mode", "category", "device_type",
                                  "cycle_minutes", "time_policy", "require_device_on", "require_presence",
                                  "presence_sensor", "presence_at", "handle_action"}):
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
            period["labels"] = list(dict.fromkeys(storage.normalize_activity_name(label) for label in labels))
        else:
            period["labels"] = None
        if period["mode"] == "unknown" and period["labels"] is not None:
            raise ValueError(f"Period {index}: an action that cannot be simulated must stay unlabelled.")
        if period["mode"] == "idle" and period["labels"]:
            raise ValueError(f"Period {index}: idle cannot label a tracked activity; select an object with use.")
        category = period.get("category")
        uses_object = period["mode"] in OBJECT_MODES
        if uses_object:
            period["category"] = validate_categories([category], "device", catalogue)[0]
        elif category is not None:
            raise ValueError(f"Period {index}: only use/start_cycle/handle periods can select an object category.")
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
        handle_action = period.get("handle_action")
        if handle_action is None:
            period.pop("handle_action", None)
        elif period["mode"] != "handle" or handle_action not in HANDLE_ACTIONS:
            raise ValueError(f"Period {index}: handle_action is load, unload or null, and only for handle.")
        period.setdefault("time_policy", "flexible")
        if period["time_policy"] not in ("flexible", "strict"):
            raise ValueError(f"Period {index}: time_policy must be flexible or strict.")
        device_on = period.get("require_device_on")
        if device_on is not None and type(device_on) is not bool:
            raise PresencePlanError(f"Period {index}: require_device_on must be true, false or null.")
        if device_on is True and (period["mode"] != "use" or not period["labels"]):
            raise PresencePlanError(f"Period {index}: require_device_on applies to labelled appliance use.")
        required = period.get("require_presence")
        if required is None:
            period.pop("require_presence", None)
        elif type(required) is not bool or period["mode"] != "use" or not period["labels"]:
            raise ValueError(f"Period {index}: require_presence must be true or false for labelled appliance use.")
        if "require_device_on" in period and device_on is not True:
            if required is True:
                raise PresencePlanError(f"Period {index}: enable require_device_on to require presence at a powered appliance.")
            period.pop("require_presence", None)
            required = None
        presence_sensor = period.get("presence_sensor")
        if presence_sensor is None and required is not True:
            period.pop("presence_sensor", None)
        elif presence_sensor is not None and (required is not True
                or not isinstance(presence_sensor, str) or not presence_sensor.strip()):
            raise PresencePlanError(f"Period {index}: select a PIR for appliance use with require_presence enabled.")
        presence_at = period.get("presence_at")
        if presence_at is None:
            period.pop("presence_at", None)
        elif required is not True or not isinstance(presence_at, str) or not presence_at.strip():
            raise PresencePlanError(f"Period {index}: presence_at needs a fixture type and require_presence enabled.")
        else:
            period["presence_at"] = presence_at.strip()
    constraints = strict_windows(result["periods"])
    for period in result["periods"]:
        for label in period["labels"] or []:
            if label in constraints and not any(start <= clock_seconds(period["start"])
                    and clock_seconds(period["end"], end=True) <= end for start, end in constraints[label]):
                raise TimeConstraintError(f"The routine places {label} outside its explicit allowed times.")
    json.dumps(result, allow_nan=False)
    return result


def available_objects(runtime, catalogue):
    return [{"type": obj.type, "categories": categories_for(obj, "device", catalogue)}
            for obj in runtime.get("devices", [])]


def metered_device_names(runtime):
    from lighting import SMART_LIGHT

    linked = {sensor.associated_device for sensor in runtime.get("sensors", [])
              if sensor.type in {"Smart Meter", "Smartmeter"}}
    return {obj.name for obj in runtime.get("devices", [])
            if not is_fixture(obj) and (obj.name in linked or obj.type == SMART_LIGHT)}


def _object_position(obj):
    point = (getattr(obj, "x", None), getattr(obj, "y", None))
    if all(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) for value in point):
        return point
    return None


def pir_at_object(runtime, obj):
    """Return the configured PIR that would detect a person at the object's position."""
    from utils import find_closest_sensor_within_fov, PIR_FOV_ANGLE, PIR_MAX_DISTANCE

    point = _object_position(obj)
    if point is None:
        return None
    pirs = [sensor for sensor in runtime.get("sensors", []) if sensor.type == "PIR" and sensor.direction is not None]
    return find_closest_sensor_within_fov(point, pirs, runtime.get("walls", []), runtime.get("doors", []),
                                          PIR_MAX_DISTANCE, PIR_FOV_ANGLE)


def presence_place(period, appliance, runtime):
    """Resolve where the person is during use, separately from the appliance."""
    point = _object_position(appliance)
    if point is None or "presence_at" not in period:
        return appliance
    rooms = runtime.get("rooms", [])
    room = room_index(rooms, *point)
    planned_pir = period.get("presence_sensor")
    return next((obj for obj in runtime.get("devices", []) if is_fixture(obj)
                 and obj.type.casefold() == period["presence_at"].casefold()
                 and _object_position(obj) is not None and room_index(rooms, obj.x, obj.y) == room
                 and (planned_pir is None or getattr(pir_at_object(runtime, obj), "name", None) == planned_pir)), None)


def matches_routine_object(period, obj, catalogue):
    object_type = obj.get("type") if isinstance(obj, dict) else obj.type
    category = category_name(period.get("category"), "device", catalogue)
    return (category is not None and category in categories_for(obj, "device", catalogue)
            and period.get("device_type") in (None, object_type)
            and ((period["mode"] != "start_cycle" and period_metered_requirement(period) is None)
                 or not is_fixture(obj)))


def _candidates(period, runtime, catalogue):
    choices = [obj for obj in runtime.get("devices", []) if matches_routine_object(period, obj, catalogue)]
    if choices and period.get("require_device_on") is True:
        metered = metered_device_names(runtime)
        choices = [obj for obj in choices if obj.name in metered]
        if not choices:
            raise PresencePlanError("A required appliance needs a linked Smart Meter to measure whether it is on.")
    if choices and "presence_at" in period:
        compatible = [obj for obj in choices if presence_place(period, obj, runtime) is not None]
        if not compatible:
            raise PresencePlanError(f"Choose a compatible {period['presence_at']} and PIR in the appliance's area.")
        return compatible
    if "presence_sensor" not in period or not choices:
        return choices
    planned = period["presence_sensor"]
    eligible = [obj for obj in choices if getattr(pir_at_object(runtime, obj), "name", None) == planned]
    if not eligible:
        if planned is None:
            raise PresencePlanError("Select the PIR that detects the chosen appliance in this house.")
        raise PresencePlanError(f"PIR {planned} cannot detect presence at a compatible appliance in this house.")
    return eligible


# Contents that allow each action, the contents preferred when several appliances
# qualify (the one just loaded starts, the one just washed is unloaded), and the
# contents the action leaves.
_CONTENT_RULES = {
    "load": ({"unknown", "empty"}, "empty", "loaded"),
    "start_cycle": ({"unknown", "loaded", "washed"}, "loaded", "washed"),
    "unload": ({"unknown", "washed"}, "washed", "empty"),
}
_CONTENT_ERRORS = {
    "load": "every compatible appliance is already loaded; unload it first",
    "start_cycle": "every compatible appliance was emptied; load it before starting a cycle",
    "unload": "no compatible appliance has finished a cycle since it was loaded",
}


def _content_allows(action, state, ready_at, start):
    """Whether contents allow the action; an unload also needs the cycle to have ended."""
    allowed, _preferred, _after = _CONTENT_RULES[action]
    return state in allowed and not (action == "unload" and state == "washed" and ready_at > start)


def _content_action(period):
    return period["mode"] if period["mode"] == "start_cycle" else period.get("handle_action")


def resolve_plan(plan, runtime, catalogue, *, seed=42):
    """Bind intentions to this scene; labels never participate in object choice.

    Each appliance's contents are remembered across the day (load, cycle,
    unload), so a load, cycle or unload selects an appliance whose contents
    allow it. Plans without load/unload never see an emptied appliance.
    """
    plan = validate_plan(plan, catalogue)
    rng = random.Random(seed)
    resolved, contents, ready_at = [], {}, {}
    for index, period in enumerate(plan["periods"], 1):
        obj = None
        if period["mode"] in OBJECT_MODES:
            try:
                choices = _candidates(period, runtime, catalogue)
            except PresencePlanError as error:
                raise PresencePlanError(f"Period {index}: {error}") from None
            if not choices:
                raise ValueError(f"Period {index}: no compatible {period['category']} object"
                                 + (f" of type {period['device_type']}" if period["device_type"] else "")
                                 + " in this house. Edit the plan or use unknown.")
            action = _content_action(period)
            if action is not None:
                if action != "start_cycle":
                    choices = [obj for obj in choices if not is_fixture(obj)]
                    if not choices:
                        raise ValueError(f"Period {index}: {action} needs an electrical appliance, not a fixture.")
                start = clock_seconds(period["start"])
                _allowed, preferred, after = _CONTENT_RULES[action]
                choices = [obj for obj in choices if _content_allows(
                    action, contents.get(obj.name, "unknown"), ready_at.get(obj.name, 0), start)]
                if not choices:
                    raise ContentConflictError(
                        f"Period {index}: cannot {action.replace('_', ' ')}: {_CONTENT_ERRORS[action]}.")
                choices = [obj for obj in choices if contents.get(obj.name) == preferred] or choices
            obj = rng.choice(choices)
            if action is not None:
                contents[obj.name] = after
                if action == "start_cycle":
                    ready_at[obj.name] = start + period["cycle_minutes"] * 60
            if _object_position(obj) is None:
                raise ValueError(f"Period {index}: the selected object has no valid position.")
        resolved.append((period, obj))
    # Check running cycles here too, so that an impossible original plan is
    # reported before varied days could move its actions apart.
    _appliance_cycles([(clock_seconds(period["start"]), clock_seconds(period["end"], end=True), period, obj)
                       for period, obj in resolved if obj is not None])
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


def _vary_plan(plan, rng, *, duration_max_minutes=15):
    """Vary action times within separate slots, retaining order and intentions.

    Durations change by up to 20%, capped at duration_max_minutes.
    """
    varied = deepcopy(plan)
    intervals = [(clock_seconds(p["start"]) // 60, clock_seconds(p["end"], end=True) // 60)
                 for p in plan["periods"]]
    constraints = strict_windows(plan["periods"])
    for index, (period, (start, end)) in enumerate(zip(varied["periods"], intervals)):
        if any(label in constraints for label in period["labels"] or []):
            # "Only these hours" is an allowed window, not a requirement to
            # occupy its entire duration in every independent synthetic run.
            # Vary attendance inside the original slot without moving any
            # observation beyond the user's explicit bounds.
            duration = rng.randint(max(1, end - start - min(duration_max_minutes, int((end - start) * .2))),
                                   end - start)
            shifted = rng.randint(start, end - duration)
            period["start"] = f"{shifted // 60:02d}:{shifted % 60:02d}"
            stop = shifted + duration
            period["end"] = f"{stop // 60:02d}:{stop % 60:02d}"
            continue
        left = (intervals[index - 1][1] + start) // 2 if index else 0
        right = (end + intervals[index + 1][0]) // 2 if index + 1 < len(intervals) else 1440
        duration = end - start
        spread = min(duration_max_minutes, int(duration * .2))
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


def _pir_control_positions(runtime):
    from utils import find_closest_sensor_within_fov, PIR_FOV_ANGLE, PIR_MAX_DISTANCE

    pirs = [sensor for sensor in runtime.get("sensors", [])
            if sensor.type == "PIR" and sensor.direction is not None]
    for sensor in pirs:
        direction = math.radians(sensor.direction)
        position = [sensor.x + math.cos(direction), sensor.y + math.sin(direction)]
        if find_closest_sensor_within_fov(position, pirs, runtime.get("walls", []), runtime.get("doors", []),
                                         PIR_MAX_DISTANCE, PIR_FOV_ANGLE) is sensor:
            yield sensor, position


def _source_episodes(plan, rng, runtime, catalogue, *, metered_use=False, pir_positions=()):
    """Additional controlled intentions, independent of activity-name spelling."""
    actions = [(index, period) for index, period in enumerate(plan["periods"])
               if period["mode"] in OBJECT_MODES]
    metered = metered_device_names(runtime)
    weighted = {sensor.associated_device for sensor in runtime.get("sensors", []) if sensor.type == "Weight"}

    def other_activity_places(index):
        """Objects where the plan places a different labelled activity."""
        own = set(plan["periods"][index]["labels"] or ())
        names = set()
        for other, period in actions:
            if other != index and period["mode"] in {"use", "handle"} and set(period["labels"] or ()) - own:
                names.update(getattr(presence_place(period, obj, runtime), "name", None)
                             for obj in _candidates(period, runtime, catalogue))
        return names

    def place(period, start):
        duration = (clock_seconds(period["end"], end=True) - clock_seconds(period["start"])) // 60
        shifted = deepcopy(period)
        shifted["start"] = f"{start // 60:02d}:{start % 60:02d}"
        stop = start + duration
        shifted["end"] = f"{stop // 60:02d}:{stop % 60:02d}"
        return shifted, stop

    def finish(periods, stop, kind, indices, control_position=None):
        end = min(1440, stop + CONTROL_SECONDS // 60)
        if stop < end:
            periods.append({"start": f"{stop // 60:02d}:{stop % 60:02d}",
                            "end": f"{end // 60:02d}:{end % 60:02d}",
                            "mode": "outside", "labels": []})
        metadata = {"kind": kind, "period_indices": indices}
        if control_position is not None:
            metadata["control_position"] = control_position
        return ({"schema_version": 1, "name": "Synthetic source experiment", "periods": periods}, metadata, end * 60)

    for index, period in actions:
        shifted, stop = place(period, 0)
        yield finish([shifted], stop, "isolated-action", [index])
        candidates = _candidates(period, runtime, catalogue)
        powered = [obj for obj in candidates if not is_fixture(obj)]
        places = [presence_place(period, obj, runtime) for obj in powered]
        measured = bool(powered) and all(obj.name in metered for obj in powered)
        idle = {"start": "00:00", "end": shifted["end"], "mode": "outside", "labels": []}
        idle_position = None
        if (pir_positions or "presence_at" in period) and measured and period["mode"] == "use" and len(powered) == len(candidates) and all(
                "Device_FoodStorage" not in categories_for(obj, "device", catalogue) for obj in powered):
            # Same position as an attended use, with the appliance switched off.
            # Skip places where the plan labels another activity, such as relaxing
            # on the sofa: an unlabelled control there would contradict that truth.
            busy = other_activity_places(index)
            free = [obj for obj in places if obj.name not in busy]
            if free:
                obj = rng.choice(free)
                idle["mode"] = "idle"
                idle_position = [obj.x, obj.y]
        yield finish([idle], stop, "time-matched-idle", [index], idle_position)
        if period["mode"] != "use" or not powered:
            continue
        running = {**shifted, "labels": [], "mode": "start_cycle", "cycle_minutes": stop, "time_policy": "flexible"}
        required = period_metered_requirement(shifted)
        running.pop("require_device_on", None)
        running.pop("require_presence", None)
        running.pop("presence_sensor", None)
        running.pop("presence_at", None)
        if metered_use and measured:
            away = next((position for sensor, position in pir_positions
                         if not any(pir_covers(runtime, sensor, obj.x, obj.y) for obj in places)), None)
            if required is False:
                if away is not None:
                    # The routine explicitly treats appliance operation as the activity.
                    running["labels"] = shifted["labels"]
                    yield finish([running], stop, "time-matched-power", [index], away)
                continue
            covering = required is True and stop > 1 and all(
                obj.name in weighted or any(pir_covers(runtime, sensor, obj.x, obj.y) for sensor, _ in pir_positions)
                for obj in places)
            if away is not None and (not covering or rng.randrange(2)):
                yield finish([running], stop, "time-matched-unattended", [index], away)
                continue
            if not covering:
                continue
        elif metered_use or stop <= 1:
            continue
        running["end"] = "00:01"
        absent = {"start": "00:01", "end": shifted["end"], "mode": "outside", "labels": []}
        yield finish([running, absent], stop, "time-matched-unattended", [index])

    constraints = strict_windows(plan["periods"])
    cycles = [(index, period) for index, period in actions
              if period["mode"] == "start_cycle" and not any(label in constraints for label in period["labels"] or [])]
    if len(cycles) < 2:
        return
    rng.shuffle(cycles)
    # Each cycle is also started with another cycle already running. The
    # reversed orders remove a fixed predecessor as a surrogate for the label.
    for (first_index, first), (second_index, second) in zip(cycles, cycles[1:] + cycles[:1]):
        preceding, stop = place(first, 0)
        remaining = first["cycle_minutes"] - stop
        if remaining <= 0:
            continue
        gap = rng.randint(0, min(5, max(0, math.ceil(remaining) - 1)))
        following, end = place(second, stop + gap)
        if end > 1440:
            continue
        periods = [preceding]
        if gap:
            periods.append({"start": preceding["end"], "end": following["start"],
                            "mode": "outside", "labels": []})
        periods.append(following)
        yield finish(periods, end, "preceding-cycle", [first_index, second_index])


def generate_source_sessions(plan, runtime, catalogue, *, seed=42, sample_seconds=60, metered_use=False):
    """Generate source days plus isolated actions and varied preceding cycles.

    Controlled episodes include cold starts and varied absence lead-ins. Labels
    describe the person's action and explicit departure, not a running machine.
    Original day gaps stay unlabelled. A whole source run stays in one split.
    No LLM or live sensors run here.
    """
    plan, _ = resolve_plan(plan, runtime, catalogue, seed=seed)
    metered_use = metered_use or any(period_metered_requirement(period) is not None for period in plan["periods"])
    if not any(period["labels"] for period in plan["periods"]):
        raise ValueError("The routine needs at least one labelled activity to generate a model.")
    control = generate_session({
        "schema_version": 1, "name": "Synthetic absence control", "periods": [
            {"start": "00:00", "end": "00:15", "mode": "outside", "labels": []}],
    }, runtime, catalogue, seed=seed, sample_seconds=sample_seconds, stop_seconds=CONTROL_SECONDS,
        metered_use=metered_use)
    control_frames = [frame for frame in control["frames"] if frame["time_seconds"] < CONTROL_SECONDS]
    pir_positions = tuple(_pir_control_positions(runtime)) if metered_use else ()
    rng, traces, accepted = random.Random(seed), set(), 0
    # Stratify the controlled experiments over the whole clock, independently
    # of attendance lead-ins and the RNG selecting physical scene variations.
    # Keeping most experiments at the usual hour turned flexible habits into
    # accidental learned restrictions. The original day still teaches habits.
    clock_shifts = [index * DAY_SECONDS // SOURCE_RUN_COUNT for index in range(SOURCE_RUN_COUNT)]
    phase = random.Random(seed).randrange(SOURCE_RUN_COUNT)
    clock_shifts = clock_shifts[phase:] + clock_shifts[:phase]
    contextual_labels = habit_context_labels(plan)
    for attempt in range(SOURCE_RUN_COUNT * 20):
        varied = plan if attempt == 0 else _vary_plan(plan, rng)
        run_seed = seed if attempt == 0 else rng.randrange(2**32)
        try:
            session = generate_session(varied, runtime, catalogue, seed=run_seed, sample_seconds=sample_seconds,
                                       metered_use=metered_use,
                                       _temperature_warmup_seconds=CONTROL_SECONDS)
        except ValueError as error:
            # Timing/device choices can conflict with a still-running cycle or
            # with appliance contents. Retry those variants, while reporting
            # invalid original plans.
            if attempt == 0 or ("overlap" not in str(error) and not isinstance(error, ContentConflictError)):
                raise
            continue
        for frame in session["frames"]:
            frame["time_seconds"] += CONTROL_SECONDS
        prefix = deepcopy(control_frames)
        for frame in prefix:
            frame["clock_seconds"] = (frame["time_seconds"] - CONTROL_SECONDS) % DAY_SECONDS
        session["frames"] = prefix + session["frames"]
        routine_end = session["frames"][-1]["time_seconds"]
        offset = routine_end + sample_seconds
        episodes, skipped = [], []
        episode_rng = random.Random(run_seed)
        clock_anchors = {}
        constraints = strict_windows(plan["periods"])
        for episode_index, (episode_plan, metadata, stop) in enumerate(
                _source_episodes(session["generator"]["plan"], episode_rng, runtime, catalogue,
                                 metered_use=metered_use, pir_positions=pir_positions)):
            episode_seed = episode_rng.randrange(2**32)
            # Match the independently sampled absence prefix's thermal age.
            # Other observations retain their existing warm/cold history.
            lead = (0, 300, CONTROL_SECONDS)[(accepted + episode_index) % 3]
            try:
                episode = generate_session(episode_plan, runtime, catalogue, seed=episode_seed,
                                           sample_seconds=sample_seconds, stop_seconds=stop,
                                           metered_use=metered_use,
                                           _control_position=metadata.get("control_position"),
                                           _temperature_warmup_seconds=lead)
            except ValueError as error:
                # Two intended cycles can resolve to the same appliance. Do
                # not invent a second object or change the original truth.
                if metadata["kind"] != "preceding-cycle" or "overlap" not in str(error):
                    raise
                skipped.append({**metadata, "reason": str(error)})
                continue
            if metadata["kind"] == "time-matched-unattended" and "control_position" not in metadata:
                # Start the observation after the person has left. The switch-on
                # prelude is not a negative example of an attended activity.
                episode["frames"] = [frame for frame in episode["frames"] if frame["time_seconds"] >= 60]
                for frame in episode["frames"]:
                    frame["time_seconds"] -= 60
                stop -= 60
                metadata = {**metadata, "unrecorded_prelude_seconds": 60}
            # Nine source groups provide three cold, three short-history and
            # three warm-history examples of every action before splitting.
            period_index = metadata["period_indices"][-1]
            original = session["generator"]["plan"]["periods"][period_index]
            if period_index not in clock_anchors:
                anchor = clock_seconds(original["start"])
                contextual = any(label in contextual_labels for label in original["labels"] or [])
                if (not any(label in constraints for label in original["labels"] or [])
                        and (not contextual or accepted % 3 == 2)):
                    anchor = (anchor + clock_shifts[accepted]) % DAY_SECONDS
                clock_anchors[period_index] = anchor
            anchor = clock_anchors[period_index]
            for frame in deepcopy(control_frames):
                if frame["time_seconds"] >= lead:
                    continue
                frame["clock_seconds"] = (anchor - lead + frame["time_seconds"]) % DAY_SECONDS
                frame["time_seconds"] += offset
                session["frames"].append(frame)
            start = offset + lead
            for frame in episode["frames"]:
                frame["clock_seconds"] = (anchor + frame["time_seconds"]) % DAY_SECONDS
                frame["time_seconds"] += start
                session["frames"].append(frame)
            episodes.append({**metadata, "seed": episode_seed, "plan": episode["generator"]["plan"],
                             "control_start_seconds": offset, "control_seconds": lead, "start_seconds": start,
                             "end_seconds": start + stop, "clock_start_seconds": anchor})
            offset = start + stop + sample_seconds
        trace = hashlib.sha256(json.dumps(
            [{key: value for key, value in frame.items() if key != "labels"} for frame in session["frames"]],
            sort_keys=True, allow_nan=False).encode()).hexdigest()
        if trace in traces:
            continue
        traces.add(trace)
        identity = "routine-source-batch-v4:" + session["simulation_session_id"] + ":" + trace
        session["simulation_session_id"] = "routine-" + hashlib.sha256(identity.encode()).hexdigest()[:32]
        session["generator"]["source_batch"] = {
            "version": 4, "seed": seed, "index": accepted, "count": SOURCE_RUN_COUNT,
            "control_seconds": CONTROL_SECONDS, "time_jitter_minutes": 15,
            "duration_jitter_fraction": .2, "duration_jitter_max_minutes": 15,
            "original_plan": deepcopy(plan), "routine_end_seconds": routine_end,
            "clock_context_version": 2, "flexible_clock_shift_seconds": clock_shifts[accepted],
            "habit_context_activities": sorted(contextual_labels),
            "supplementary_episodes": episodes, "skipped_episodes": skipped,
        }
        session["generator"]["limits"].append(
            "Source augmentation adds controlled isolated actions and preceding cycles after the original day. "
            "Observation history resets at each experiment boundary; source groups remain intact when split. "
            "These synthetic experiments do not establish real-world recognition performance.")
        yield session
        accepted += 1
        if accepted == SOURCE_RUN_COUNT:
            return
    raise ValueError("Could not generate enough distinct valid source examples from this routine. "
                     "Check that its actions allow different timings or compatible objects.")


def generate_independent_days(plan, runtime, catalogue, *, days, seed=42, sample_seconds=60, metered_use=False):
    """Generate one varied day per session, for datasets split by day.

    Every day applies the source-run time variation to the original plan with
    its own seed; durations vary by up to 20%, capped at
    INDEPENDENT_DAY_DURATION_JITTER_MINUTES. No supplementary episodes are added and
    nothing is trained. Day seeds also depend on the house identity, so two
    houses generated with the same seed do not repeat the same timetable.
    """
    if type(days) is not int or not 1 <= days <= 366:
        raise ValueError("Number of days must be an integer between 1 and 366.")
    plan, _ = resolve_plan(plan, runtime, catalogue, seed=seed)
    metered_use = metered_use or any(period_metered_requirement(period) is not None for period in plan["periods"])
    if not any(period["labels"] for period in plan["periods"]):
        raise ValueError("The routine needs at least one labelled activity to generate days.")
    house_id = storage.validate_house_config(runtime.get("har_config"))["house_id"]
    rng, traces, accepted = random.Random(f"independent-days-v1:{seed}:{house_id}"), set(), 0
    for _attempt in range(days * 20):
        varied = _vary_plan(plan, rng, duration_max_minutes=INDEPENDENT_DAY_DURATION_JITTER_MINUTES)
        day_seed = rng.randrange(2**32)
        try:
            session = generate_session(varied, runtime, catalogue, seed=day_seed, sample_seconds=sample_seconds,
                                       metered_use=metered_use, _temperature_warmup_seconds=CONTROL_SECONDS)
        except ValueError as error:
            # As for source runs, retry timings or object choices that overlap a
            # running cycle or conflict with appliance contents.
            if "overlap" not in str(error) and not isinstance(error, ContentConflictError):
                raise
            continue
        trace = hashlib.sha256(json.dumps(
            [{key: value for key, value in frame.items() if key != "labels"} for frame in session["frames"]],
            sort_keys=True, allow_nan=False).encode()).hexdigest()
        if trace in traces:
            continue
        traces.add(trace)
        session["generator"]["independent_days"] = {
            "version": 2, "seed": seed, "day_index": accepted, "count": days, "day_seed": day_seed,
            "time_jitter_minutes": 15, "duration_jitter_fraction": .2,
            "duration_jitter_max_minutes": INDEPENDENT_DAY_DURATION_JITTER_MINUTES,
            "temperature_warmup_seconds": CONTROL_SECONDS, "original_plan": deepcopy(plan),
        }
        session["generator"]["limits"].append(
            "Each session is one independently varied day of the routine, without supplementary episodes. "
            "Days are not calendar dates and differ only in timings, durations and compatible object choices.")
        yield session
        accepted += 1
        if accepted == days:
            return
    raise ValueError("Could not generate enough distinct valid days from this routine. "
                     "Check that its actions allow different timings or compatible objects.")


def generate_session(plan, runtime, catalogue, *, seed=42, sample_seconds=60, partition="source", stop_seconds=86400,
                     metered_use=False, _control_position=None, _temperature_warmup_seconds=0):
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
    if type(stop_seconds) is not int or not 0 < stop_seconds <= 86400:
        raise ValueError("Stop time must be between 1 and 86400 simulated seconds.")
    if type(_temperature_warmup_seconds) is not int or not 0 <= _temperature_warmup_seconds <= DAY_SECONDS:
        raise ValueError("Temperature warm-up must be between 0 and 86400 simulated seconds.")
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
    thermal = (ThermalSimulation(scene["sensors"], scene["devices"], catalogue=catalogue)
               if any(sensor.type == "Temperature" for sensor in scene["sensors"]) else None)
    thermal_metadata = ({"version": THERMAL_SCHEMA_VERSION, "baselines": dict(thermal.baselines)}
                        if thermal is not None else None)
    if thermal_metadata is not None and _temperature_warmup_seconds:
        thermal_metadata["warmup_seconds"] = _temperature_warmup_seconds
    for sensor in scene["sensors"]:
        sensor.state = sensor.consumption = None  # Readings live in sensor_states, not configuration.
    for obj in scene["devices"]:
        obj.state = 0
    plan, resolved = resolve_plan(plan, scene, catalogue, seed=seed)
    base_frame = capture_frame({}, scene, 0, catalogue)
    identity_data = {"house": config["house_id"], "scene": base_frame,
                     "periods": [{key: value for key, value in period.items() if key != "labels"}
                                 for period in plan["periods"]],
                     "seed": seed, "sample_seconds": sample_seconds}
    if metered_use:
        identity_data["appliance_use_policy"] = METERED_USE_POLICY
    if _control_position is not None:
        identity_data["control_position"] = _control_position
    if thermal_metadata is not None:
        identity_data["temperature_simulation"] = thermal_metadata
    if stop_seconds != 86400:
        identity_data["stop_seconds"] = stop_seconds
    identity = json.dumps(identity_data, sort_keys=True)
    run_id = "routine-" + hashlib.sha256(identity.encode()).hexdigest()[:32]
    if thermal is not None and _temperature_warmup_seconds:
        for obj in scene["devices"]:
            obj.state = int(not is_fixture(obj) and "Device_FoodStorage" in categories_for(obj, "device", catalogue))
        thermal.advance(_temperature_warmup_seconds)
    rng = random.Random(seed)
    epoch = datetime(2000, 1, 1)
    periods = [(clock_seconds(p["start"]), clock_seconds(p["end"], end=True), p, obj) for p, obj in resolved]
    positions = {id(period): _object_position(presence_place(period, obj, scene))
                 for period, obj in resolved if obj is not None}
    times = sorted(set(range(0, stop_seconds + 1, sample_seconds)) | {0, stop_seconds}
                   | {time for start, end, _, _ in periods for time in (start, end) if time <= stop_seconds})
    cycles = _appliance_cycles(periods)
    times = sorted(set(times) | {stop for _start, stop, _obj in cycles if stop <= stop_seconds})
    frames = []
    devices = {obj.name: obj for obj in scene["devices"]}
    pirs = [s for s in scene["sensors"] if s.type == "PIR" and s.direction is not None]
    pirs_by_name = {s.name: s for s in pirs}
    for seconds in times:
        # Integrate the previous interval before applying this instant's new
        # appliance states. Switching on cannot warm an earlier observation.
        temperatures = thermal.advance(_temperature_warmup_seconds + seconds) if thermal is not None else {}
        current = next(((p, obj) for start, end, p, obj in periods if start <= seconds < end), (None, None))
        period, selected = current
        position = positions.get(id(period))
        if _control_position is not None and period is not None and period["mode"] in {"idle", "start_cycle"}:
            position = _control_position
        outside = period is not None and period["mode"] == "outside"
        if period is not None and "presence_sensor" in period and (period["presence_sensor"] is not None
                                                                  or "presence_at" not in period):
            active_pir = pirs_by_name.get(period["presence_sensor"])
        else:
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
                # Only an attended use restarts the load profile; handling a
                # background appliance (opening a fridge) leaves it running.
                start = cycle[0] if cycle else next((a for a, b, p, item in periods
                                                    if item is obj and p["mode"] == "use" and a <= seconds < b), 0)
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
            elif sensor.type == "Switch" and sensor.associated_device:
                # The object's own contact opens only while the person handles it. Like
                # appliance power, it is an object state, known also in unlabelled gaps.
                # Unlinked Switches follow map doors, which are fixed here: missing.
                handled = (period is not None and period["mode"] == "handle"
                           and selected is not None and selected.name == sensor.associated_device)
                value = sensor.max_val if handled else sensor.min_val
            elif sensor.type in {"Smart Meter", "Smartmeter"}:
                value = power.get(sensor.associated_device)
            elif sensor.type == "Temperature":
                value = temperatures[sensor.name]
            key = "consumption" if sensor.type in {"Smart Meter", "Smartmeter"} else "state"
            readings[sensor.name] = {key: [] if value is None else [float(value)]}
        frame = capture_frame(readings, scene, seconds, catalogue, clock_seconds=seconds % DAY_SECONDS)
        frame["labels"] = deepcopy(period["labels"]) if period is not None else None
        frames.append(frame)
    return storage.validate_session({
        "schema_version": 1, "session_id": uuid4().hex, "simulation_session_id": run_id,
        "house_id": config["house_id"], "house_label": config["house_label"], "partition": partition,
        "created_at": datetime.now(timezone.utc).isoformat(), "provenance": "scripted-synthetic",
        "catalogue": deepcopy(catalogue), "frames": frames,
        "generator": {"kind": "daily-routine", "version": 1, "seed": seed, "sample_seconds": sample_seconds,
                      "stop_seconds": stop_seconds,
                      **({"appliance_use_policy": METERED_USE_POLICY} if metered_use else {}),
                      **({"control_position": _control_position} if _control_position is not None else {}),
                      **({"temperature_simulation": thermal_metadata} if thermal_metadata is not None else {}),
                      "plan": plan, "limits": ["Instant moves between object centres; fixed walls and doors.",
                                              "Predefined/rated appliance loads with seeded 2% variability.",
                                              "Food-storage devices run in the background; other unused devices are off.",
                                              "Virtual PIR, Weight, linked Smart Meter, object-linked Switch and synthetic "
                                              "Temperature readings are generated.",
                                              "A Switch linked to an object is open only during handle periods at it, "
                                              "closed at all other times.",
                                              "Temperature follows the local heating/cooling model without real-data replay.",
                                              "Unknown positions and unsupported readings remain missing."]},
    })
