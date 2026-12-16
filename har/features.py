"""House-independent measurements and past-only temporal features.

Categories select input channels, never activities. No activity rules, predicted
labels, device names, or future observations enter a feature vector.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict

from har.catalogue import categories_for, category_name
from har.pir_context import room_index, validate_context
from models import is_fixture
from har.temporal import CLOCK_FEATURES, DAY_SECONDS, TIME_SCHEMA_VERSION, clock_features


ROOMS = ("unknown", "kitchen", "livingroom", "bedroom", "bathroom", "office", "hallway", "diningroom", "laundry", "other")
FEATURE_SCHEMA_VERSION = 2
SIMULATOR_USE_SCHEMA_VERSION = 4
PRESENCE_SCHEMA_VERSION = 5
PRESENCE_AT_SCHEMA_VERSION = 6
CYCLE_POWER_SCHEMA_VERSION = 7
METERED_USE_POLICY = "meter-and-pir-v1"


def cycle_type_key(object_type):
    """Spell one appliance type identically across houses, e.g. Washing_Machine and washing machine."""
    return re.sub(r"[\s_-]+", "_", str(object_type).strip().casefold())


def number(value, default=0.0):
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (ValueError, TypeError):
        return default


def latest(data, key, default=None):
    value = data.get(key)
    if isinstance(value, (tuple, list)):
        value = value[-1] if value else None
    return number(value, default) if value is not None else default


_ROOM_ALIASES = {"hall": "hallway"}  # Room recognition names the hallway "Hall".


def _room_type(value):
    key = "".join(char for char in str(value).casefold() if char.isalnum())
    key = _ROOM_ALIASES.get(key, key)
    return key if key in ROOMS else "other"


def _room_at(obj, rooms):
    from room_recognition import point_in_polygon
    for room in rooms:
        if point_in_polygon(number(obj.get("x")), number(obj.get("y")), room.get("polygon", [])):
            return _room_type(room.get("room_type", "unknown"))
    return "unknown"


def primitive_names(catalogue, *, schema_version=FEATURE_SCHEMA_VERSION):
    supported = (1, FEATURE_SCHEMA_VERSION, TIME_SCHEMA_VERSION, SIMULATOR_USE_SCHEMA_VERSION,
                 PRESENCE_SCHEMA_VERSION, PRESENCE_AT_SCHEMA_VERSION, CYCLE_POWER_SCHEMA_VERSION)
    if type(schema_version) is not int or schema_version not in supported:
        raise ValueError("Unsupported HAR feature schema version.")
    names = []
    for category in sorted(catalogue["device_categories"]):
        names.extend(f"device/{category}/{key}" for key in
                     ("available", "on_fraction", "power_w", "power_fraction", "power_observed"))
    for category in sorted(catalogue["sensor_categories"]):
        names.extend(f"sensor/{category}/{key}" for key in ("available", "observed", "value", "normalized"))
        names.extend(f"room/{room}/{category}/{key}" for room in ROOMS for key in ("observed", "normalized"))
    if schema_version >= 2:
        names.extend(("pir_context/recorded", "pir_context/geometry_observed"))
        for category in sorted(catalogue["device_categories"]):
            names.extend(f"pir_context/{category}/{key}" for key in ("available", "observed", "normalized"))
    if schema_version >= SIMULATOR_USE_SCHEMA_VERSION:
        for category in sorted(catalogue["device_categories"]):
            names.extend(f"simulator_use/{category}/{key}" for key in ("observed", "active"))
    if schema_version >= PRESENCE_SCHEMA_VERSION:
        for category in sorted(catalogue["device_categories"]):
            for measurement in ("metered_power", "metered_presence"):
                names.extend(f"{measurement}/{category}/{key}" for key in ("observed", "active"))
    if schema_version >= PRESENCE_AT_SCHEMA_VERSION:
        for place in catalogue.get("presence_location_types", []):
            names.extend(f"location_presence/{place}/{key}" for key in ("observed", "active"))
        for category, places in sorted(catalogue.get("presence_locations", {}).items()):
            for place in places:
                names.extend(f"metered_presence_at/{category}/{place}/{key}" for key in ("observed", "active"))
    if schema_version >= CYCLE_POWER_SCHEMA_VERSION:
        types = catalogue.get("cycle_power_types", [])
        if (not isinstance(types, list) or not types
                or any(not isinstance(kind, str) or not kind or kind != kind.strip().casefold() for kind in types)
                or types != sorted(set(types))):
            raise ValueError("Invalid metered cycle device types.")
        for kind in types:
            names.extend(f"cycle_power/{kind}/{key}" for key in ("observed", "active"))
    return names


def _normalized(value, sensor):
    lower, upper = number(sensor.get("min_val")), number(sensor.get("max_val"), 1)
    if upper > lower:
        return max(0.0, min(1.0, (value - lower) / (upper - lower)))
    return value


def _known_categories(obj, kind, catalogue):
    # Frames are validated against their own dictionary at capture/evaluation.
    # Additional target categories must not remove its already known channels.
    explicit = obj.get("categories")
    if explicit is not None:
        resolved = (category_name(name, kind, catalogue) for name in explicit)
        return list(dict.fromkeys(name for name in resolved if name in catalogue[f"{kind}_categories"]))
    return categories_for(obj, kind, catalogue)


def _metered_use(power, name, presence_coverage):
    if power is None or power == 0:
        return power  # Preserve an explicit zero and missing wattage.
    if not presence_coverage or any(names is not None and name in names for names in presence_coverage):
        return 1
    return None if None in presence_coverage else 0


def _presence_use(power, name, pir_readings):
    """Use a covering PIR when installed, otherwise check for presence elsewhere."""
    if power is None or power == 0:
        return power
    covering = [active for objects, active in pir_readings if objects is not None and name in objects]
    if True in covering:
        return 1
    if covering and None not in covering:
        return 0
    if any(objects is None or active is None for objects, active in pir_readings):
        return None
    return int(not any(active for _, active in pir_readings))


def primitives(frame, catalogue, *, schema_version=FEATURE_SCHEMA_VERSION):
    """Aggregate current readings by category, with a frozen source schema."""
    pools = defaultdict(list)
    device_power = defaultdict(list)
    fixture_loads = defaultdict(list)
    pir_states = {}
    use_feature = schema_version >= SIMULATOR_USE_SCHEMA_VERSION
    presence_feature = schema_version >= PRESENCE_SCHEMA_VERSION
    observations = frame.get("sensor_states", {})
    rooms = frame.get("rooms", [])
    for sensor in frame.get("sensors", []):
        data = observations.get(sensor["name"], {})
        for category in _known_categories(sensor, "sensor", catalogue):
            if category not in catalogue["sensor_categories"]:
                continue
            definition = catalogue["sensor_categories"][category]
            measurement = definition["measurement"]
            # Power in watts is authoritative, including an explicit zero.
            reading = "consumption" if measurement == "power" else "state"
            value = latest(data, reading)
            # An explicit missing meter sample overrides any cached sensor value.
            if value is None and ((measurement != "power" and reading not in data)
                                  or sensor["name"] not in observations):
                value = number(sensor.get(reading), None)
            if measurement == "weight" and sensor.get("associated_device"):
                fixture_loads[sensor["associated_device"]].append(
                    None if value is None else float(value > number(sensor.get("min_val"))))
            key = f"sensor/{category}"
            pools[f"{key}/available"].append(1.0)
            pools[f"{key}/observed"].append(float(value is not None))
            room_key = f"room/{_room_at(sensor, rooms)}/{category}"
            pools[f"{room_key}/observed"].append(float(value is not None))
            if use_feature and measurement == "presence" and sensor["type"].upper() == "PIR":
                pir_states[sensor["name"]] = None if value is None else _normalized(value, sensor) > 0
            if value is None:
                continue
            pools[f"{key}/value"].append(value)
            normalized = _normalized(value, sensor)
            pools[f"{key}/normalized"].append(normalized)
            pools[f"{room_key}/normalized"].append(normalized)
            if measurement == "power" and sensor.get("associated_device"):
                device_power[sensor["associated_device"]].append(max(0.0, value))

    context = validate_context(frame, catalogue, allow_extra_categories=True) if schema_version >= 2 else None
    covered_objects = (context or {}).get("covered_objects", {})
    presence_coverage = [covered_objects.get(name) for name, active in pir_states.items() if active]
    pir_readings = [(covered_objects.get(name), active) for name, active in pir_states.items()]
    measured = {}
    fixtures_by_room = defaultdict(list)
    fixture_readings = {}
    locations = catalogue.get("presence_locations", {}) if schema_version >= PRESENCE_AT_SCHEMA_VERSION else {}
    # Models saved before type normalization keep their stored channel names.
    cycle_types = ({cycle_type_key(kind): kind for kind in catalogue.get("cycle_power_types", [])}
                   if schema_version >= CYCLE_POWER_SCHEMA_VERSION else {})
    if schema_version >= PRESENCE_AT_SCHEMA_VERSION:
        for fixture in frame.get("devices", []):
            if not is_fixture(fixture):
                continue
            name, place = fixture["name"], fixture["type"].casefold()
            room = room_index(rooms, fixture.get("x"), fixture.get("y"))
            fixtures_by_room[room, place].append(name)
            if name in fixture_loads:
                fixture_readings[name] = max((value for value in fixture_loads[name] if value is not None), default=None)
            elif any(objects is not None and name in objects for objects, _ in pir_readings):
                fixture_readings[name] = _presence_use(1, name, pir_readings)
            value = fixture_readings.get(name)
            if value is not None:
                key = f"location_presence/{place}"
                measured[key] = max(value, measured.get(key, 0))
    for device in frame.get("devices", []):
        meter_values = device_power.get(device["name"])
        # Multiple whole-appliance meters observe the same load. Keep the
        # largest reading, independent of sensor names, rather than doubling it.
        power = max(meter_values) if meter_values is not None else None
        passive = is_fixture(device)
        if passive:
            power = None
        if power is not None and cycle_types:
            kind = cycle_types.get(cycle_type_key(device["type"]))
            if kind is not None:
                key = f"cycle_power/{kind}"
                measured[key] = max(int(power > 0), measured.get(key, 0))
        # Electrical state is measured load, never the simulator's actuator state.
        # Passive-object occupancy continues to follow its associated load sensor.
        occupancy = number(device.get("state"), None) if passive and not use_feature else None
        if passive and device["name"] in fixture_loads:
            loads = [value for value in fixture_loads[device["name"]] if value is not None]
            occupancy = max(loads) if loads else None
        state = (occupancy > 0 if occupancy is not None else None) if passive else (power > 0 if power is not None else None)
        rated = max(number(device.get("power")), number(device.get("max_consumption")))
        metered_use = _metered_use(power, device["name"], presence_coverage) if use_feature else None
        measurements = {"simulator_use": metered_use}
        if presence_feature:
            measurements["metered_power"] = None if power is None else int(power > 0)
            measurements["metered_presence"] = _presence_use(power, device["name"], pir_readings)
        for category in _known_categories(device, "device", catalogue):
            if category not in catalogue["device_categories"]:
                continue
            key = f"device/{category}"
            pools[f"{key}/available"].append(1.0)
            if state is not None:
                pools[f"{key}/on_fraction"].append(float(state))
            pools[f"{key}/power_observed"].append(float(power is not None))
            if power is not None:
                pools[f"{key}/power_w"].append(max(0.0, power))
                pools[f"{key}/power_fraction"].append(max(0.0, power) / rated if rated > 0 else 0.0)
            for measurement, active in measurements.items():
                if active is not None:
                    key = f"{measurement}/{category}"
                    measured[key] = max(active, measured.get(key, 0))
            if category in locations and power is not None:
                room = room_index(rooms, device.get("x"), device.get("y"))
                for place in locations[category]:
                    candidates = fixtures_by_room[room, place]
                    observations_at_place = [fixture_readings[name] if name in fixture_readings
                                             else _presence_use(1, name, pir_readings) for name in candidates]
                    active = 0 if power == 0 else max((value for value in observations_at_place if value is not None),
                                                       default=None)
                    if active is not None:
                        key = f"metered_presence_at/{category}/{place}"
                        measured[key] = max(active, measured.get(key, 0))
    if schema_version >= 2:
        pools["pir_context/recorded"].append(float(context is not None))
        if context is not None:
            for sensor in frame.get("sensors", []):
                if str(sensor["type"]).upper() != "PIR":
                    continue
                if not any(catalogue["sensor_categories"][category]["measurement"] == "presence"
                           for category in _known_categories(sensor, "sensor", catalogue)):
                    continue
                categories = context["coverage"][sensor["name"]]
                pools["pir_context/geometry_observed"].append(float(categories is not None))
                if categories is None:
                    continue
                data = observations.get(sensor["name"], {})
                # Explicitly missing presence is unknown, never a cached ON/OFF.
                value = latest(data, "state") if "state" in data else number(sensor.get("state"), None)
                for category in dict.fromkeys(category_name(name, "device", catalogue) for name in categories):
                    if category not in catalogue["device_categories"]:
                        continue
                    key = f"pir_context/{category}"
                    pools[f"{key}/available"].append(1.0)
                    pools[f"{key}/observed"].append(float(value is not None))
                    if value is not None:
                        pools[f"{key}/normalized"].append(_normalized(value, sensor))
    for measurement, active in measured.items():
        pools[f"{measurement}/observed"].append(1.0)
        pools[f"{measurement}/active"].append(float(active))
    return [sum(pools[name]) / len(pools[name]) if pools[name] else 0.0
            for name in primitive_names(catalogue, schema_version=schema_version)]


class FeatureEncoder:
    """Independent history per simulation/session; elapsed units are sim seconds."""

    def __init__(self, catalogue, window_seconds=600.0, *, schema_version=FEATURE_SCHEMA_VERSION):
        self.catalogue = catalogue
        self.window_seconds = number(window_seconds, 0)
        if self.window_seconds <= 0:
            raise ValueError("The observation window must be positive simulated seconds.")
        self.schema_version = schema_version
        self.names = primitive_names(catalogue, schema_version=schema_version)
        self._cycle_observed = {index: self.names.index(name.removesuffix("/active") + "/observed")
                                for index, name in enumerate(self.names)
                                if name.startswith("cycle_power/") and name.endswith("/active")}
        self.feature_names = [f"{name}/{stat}" for name in self.names
                              for stat in ("latest", "mean", "changes", "age_since_change")]
        self.feature_names.append("observed_window_seconds")
        if schema_version >= TIME_SCHEMA_VERSION:
            self.feature_names.extend(CLOCK_FEATURES)
        self.history = []
        self.last_change = []
        self._changes_before_latest = []

    def update(self, frame):
        clock = clock_features(frame) if self.schema_version >= TIME_SCHEMA_VERSION else None
        now = number(frame.get("time_seconds"), -1)
        if now < 0 or (self.history and now < self.history[-1][0]):
            raise ValueError("Observation timestamps must be finite, nonnegative and ordered.")
        values = primitives(frame, self.catalogue, schema_version=self.schema_version)
        repeated = bool(self.history) and now == self.history[-1][0]
        if repeated:
            self.last_change = list(self._changes_before_latest)
            previous = self.history[-2][1] if len(self.history) > 1 else None
        else:
            self._changes_before_latest = list(self.last_change)
            previous = self.history[-1][1] if self.history else None
        # A missing meter reading cannot reset the last measured power transition.
        missing_cycles = {active for active, observed in self._cycle_observed.items() if not values[observed]}
        if previous is not None:
            for active in missing_cycles:
                values[active] = previous[active]
        if previous is None:
            self.last_change = [now] * len(values)
        else:
            for index, (before, after) in enumerate(zip(previous, values)):
                if abs(before - after) > 1e-9:
                    self.last_change[index] = now
        # Repeated callbacks at one instant replace, rather than lengthen, history.
        if self.history and now == self.history[-1][0]:
            self.history[-1] = (now, values)
        else:
            self.history.append((now, values))
        while len(self.history) > 1 and self.history[1][0] <= now - self.window_seconds:
            self.history.pop(0)
        start = max(self.history[0][0], now - self.window_seconds)
        elapsed = now - start
        means, changes = [0.0] * len(values), [0.0] * len(values)
        for index, (stamp, observed) in enumerate(self.history):
            end = self.history[index + 1][0] if index + 1 < len(self.history) else now
            duration = max(0.0, min(end, now) - max(stamp, start))
            for column, value in enumerate(observed):
                means[column] += value * duration
                if index and stamp > start and abs(value - self.history[index - 1][1][column]) > 1e-9:
                    changes[column] += 1
        vector = []
        for column, value in enumerate(values):
            age_limit = DAY_SECONDS if column in self._cycle_observed else self.window_seconds
            vector.extend((0.0 if column in missing_cycles else value,
                           means[column] / elapsed if elapsed else value, changes[column],
                           min(age_limit, now - self.last_change[column])))
        vector.append(elapsed)
        if clock is not None:
            vector.extend(clock)
        return vector


def encode_session(session, catalogue, window_seconds, *, schema_version=FEATURE_SCHEMA_VERSION):
    encoder = FeatureEncoder(catalogue, window_seconds, schema_version=schema_version)
    generator = session.get("generator")
    batch = generator.get("source_batch") if isinstance(generator, dict) else None
    resets = set()
    if isinstance(batch, dict) and batch.get("version") in (2, 3, 4):
        # Supplementary source experiments start with a fresh scene, just like
        # Manual after Reset. Keep their source group together for splitting,
        # while preventing one experiment's past from entering the next one.
        episodes = batch.get("supplementary_episodes", [])
        if not isinstance(episodes, list) or any(not isinstance(episode, dict) for episode in episodes):
            raise ValueError("Invalid source experiment metadata.")
        for episode in episodes:
            stamp = episode.get("control_start_seconds")
            if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not math.isfinite(stamp) or stamp < 0:
                raise ValueError("Invalid source experiment reset timestamp.")
            resets.add(stamp)
        if not resets <= {frame["time_seconds"] for frame in session.get("frames", [])}:
            raise ValueError("A source experiment reset does not match an observation.")
    rows = []
    for frame in session.get("frames", []):
        if frame["time_seconds"] in resets:
            encoder = FeatureEncoder(catalogue, window_seconds, schema_version=schema_version)
        vector = encoder.update(frame)
        if frame.get("labels") is not None:
            rows.append((vector, list(frame["labels"])))
    return encoder.feature_names, rows
