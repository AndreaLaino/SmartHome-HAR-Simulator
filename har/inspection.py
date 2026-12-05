"""Isolated, explicitly synthetic two-house probes of a frozen HAR model."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import random
from uuid import uuid4

from har.catalogue import category_name, validate_catalogue_compatibility
from har.features import FeatureEncoder, latest, number
from har.learning import predict_vector, score_predictions, validate_model
from har.runtime import capture_frame
from har.storage import validate_session
from models import Sensor, is_fixture
from har.temperature import ThermalSimulation, THERMAL_SCHEMA_VERSION
from har.temporal import DAY_SECONDS, validate_clock


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def house_from_csv(path, catalogue):
    """Read geometry and categories without opening a house or starting hardware."""
    from read import read_scenario_data
    from room_recognition import recognize_rooms

    scene = read_scenario_data(path)
    scene["rooms"] = recognize_rooms(scene["walls"], scene["doors"], scene["sensors"],
                                     scene["devices"], scene["points"], scene["room_overrides"])
    config = scene["har_config"]
    digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    return {"house_id": config.get("house_id", "scene-" + digest[:24]),
            "house_label": config.get("house_label", Path(path).stem),
            "catalogue": deepcopy(catalogue), "frame": capture_frame({}, scene, 0, catalogue),
            "origin": {"kind": "scenario-csv", "path": str(Path(path).resolve()), "sha256": digest}}


NEUTRAL_MEASUREMENTS = {"power", "presence", "contact", "weight", "water_flow"}


def _neutral_frame(frame, catalogue):
    """Start like a scenario CSV: the recording supplies the layout, not its last occupant state.

    Appliances are off and presence, contact, load and flow are observed at zero;
    temperature and generic readings keep their last recorded values.
    """
    definitions = catalogue["sensor_categories"]
    for sensor in frame["sensors"]:
        measurements = {definitions.get(category_name(category, "sensor", catalogue), {}).get("measurement")
                        for category in sensor.get("categories", [])}
        if not measurements and sensor["type"] in ("Smart Meter", "Smartmeter"):
            measurements = {"power"}
        states = frame["sensor_states"].setdefault(sensor["name"], {})
        for key, kinds in (("consumption", {"power"}), ("state", NEUTRAL_MEASUREMENTS - {"power"})):
            if measurements & kinds:
                states[key], sensor[key] = [0.0], 0.0
    return frame


def house_from_session(session):
    """Use a frozen scene as a template; edits never rewrite its recording."""
    session = validate_session(deepcopy(session))
    if not session["frames"]:
        raise ValueError("This recording contains no scene observations.")
    return {"house_id": session["house_id"], "house_label": session["house_label"],
            "catalogue": session["catalogue"], "frame": _neutral_frame(session["frames"][-1], session["catalogue"]),
            "temperature_baselines": deepcopy((session.get("generator", {}).get("temperature_simulation") or {}).get("baselines", {})),
            "origin": {"kind": "recorded-template", "session_id": session["session_id"],
                       "provenance": session.get("provenance", "unverified"),
                       "sha256": fingerprint(session)}}


def sensor_channels(house):
    """One editable row per sensor reading, preserving multi-category metadata."""
    frame, catalogue = house["frame"], house["catalogue"]
    rows = []
    names = [sensor["name"] for sensor in frame["sensors"]]
    if len(set(names)) != len(names):
        raise ValueError("A comparison house must have unique sensor names.")
    for sensor in frame["sensors"]:
        groups = {}
        for category in sensor.get("categories", []):
            category = category_name(category, "sensor", catalogue)
            definition = catalogue["sensor_categories"][category]
            key = "consumption" if definition["measurement"] == "power" else "state"
            groups.setdefault(key, []).append(category)
        if not groups:
            key = "consumption" if sensor["type"] in ("Smart Meter", "Smartmeter") else "state"
            groups[key] = []
        for key, categories in groups.items():
            observed = frame["sensor_states"].get(sensor["name"], {})
            value = latest(observed, key) if key in observed else number(sensor.get(key), None)
            rows.append({"sensor": sensor["name"], "type": sensor["type"], "key": key,
                         "categories": categories,
                         "unit": ", ".join(dict.fromkeys(catalogue["sensor_categories"][c]["unit"]
                                                        for c in categories)) or "configured",
                         "linked_device": sensor.get("associated_device") or "",
                         "value": value})
    return rows


class TwoHouseProbe:
    """Independent histories, the model's frozen inputs, and labels used only to score."""

    def __init__(self, model, house_a, house_b, *, simulate_power=False, power_seed=42, start_clock_seconds=None):
        self.model = deepcopy(validate_model(model))
        self.houses = {"A": deepcopy(house_a), "B": deepcopy(house_b)}
        if house_a["house_id"] == house_b["house_id"]:
            raise ValueError("Choose two different house identities. Give a copied scenario its own identity first.")
        self.channels = {}
        for side, house in self.houses.items():
            validate_catalogue_compatibility(model["catalogue"], house["catalogue"])
            validate_session({"schema_version": 1, "session_id": "probe-template",
                              "house_id": house["house_id"], "house_label": house["house_label"],
                              "partition": "target", "catalogue": house["catalogue"], "frames": [house["frame"]]})
            self.channels[side] = sensor_channels(house)
        self.models = self.model.get("models", {self.model.get("algorithm", "random_forest"): self.model})
        self.readings = {side: {(row["sensor"], row["key"]): row["value"] for row in rows}
                         for side, rows in self.channels.items()}
        if type(power_seed) is not int or not 0 <= power_seed < 2**32:
            raise ValueError("The power simulation seed must be an integer between 0 and 4294967295.")
        self.simulate_power, self.power_seed = bool(simulate_power), power_seed
        self.start_clock_seconds = validate_clock(start_clock_seconds)
        self.power_devices, self.power_links, self.power_states, self.power_observed = {}, {}, {}, {}
        self.temperature_links, self.temperature_observed, self._temperature_sensors = {}, {}, {}
        for side, house in self.houses.items():
            devices = [device for device in house["frame"]["devices"] if not is_fixture(device)]
            if self.simulate_power and len({d["name"] for d in devices}) != len(devices):
                raise ValueError("Power simulation requires unique appliance names.")
            if self.simulate_power:
                for row in self.channels[side]:
                    if row["key"] == "consumption" and row["categories"] and row["unit"].strip().casefold() not in {"w", "watt", "watts"}:
                        raise ValueError("Simulated appliance profiles produce watts. Configure the power sensor categories in W.")
            self.power_devices[side] = {device["name"]: device for device in devices}
            temperatures = [sensor for sensor in house["frame"]["sensors"]
                            if self.simulate_power and sensor["type"] == "Temperature"]
            self.temperature_links[side] = {sensor["name"]: sensor.get("associated_device")
                if sensor.get("associated_device") in self.power_devices[side] else None for sensor in temperatures}
            self.temperature_observed[side] = {sensor["name"]: self.readings[side].get((sensor["name"], "state")) is not None
                                                for sensor in temperatures}
            self._temperature_sensors[side] = [Sensor(sensor["name"], sensor.get("x", 0), sensor.get("y", 0),
                "Temperature", sensor.get("min_val", 0), sensor.get("max_val", 50), 0.1,
                house.get("temperature_baselines", {}).get(sensor["name"],
                    self.readings[side].get((sensor["name"], "state"))),
                associated_device=sensor.get("associated_device"), categories=sensor.get("categories"))
                for sensor in temperatures]
            self.power_links[side] = {row["sensor"]: row["linked_device"] if row["linked_device"] in self.power_devices[side] else None
                                      for row in self.channels[side] if row["key"] == "consumption"}
            self.power_observed[side] = {sensor: device is not None and self.readings[side][sensor, "consumption"] is not None
                                         for sensor, device in self.power_links[side].items()}
            self.power_states[side] = {
                device: {"on": any(self.readings[side][sensor, "consumption"] is not None
                                    and self.readings[side][sensor, "consumption"] > 0
                                    for sensor, linked in self.power_links[side].items() if linked == device),
                         "start_seconds": None}
                for device in set(self.power_links[side].values()) | set(self.temperature_links[side].values()) if device is not None}
        self.reset()

    def reset(self):
        self.probe_id = uuid4().hex
        self.created_at = datetime.now(timezone.utc).isoformat()
        self.time_seconds = None
        self.encoders = {side: FeatureEncoder(self.model["catalogue"], self.model["window_seconds"],
                                            schema_version=self.model.get("feature_schema_version", 1))
                         for side in self.houses}
        self.frames = {side: [] for side in self.houses}
        self.records = {side: {algorithm: [] for algorithm in self.models} for side in self.houses}
        self.vectors = {}
        self._power_history = []
        self._thermal = {side: ThermalSimulation(self._temperature_sensors[side], deepcopy(list(self.power_devices[side].values())),
                                                catalogue=self.houses[side]["catalogue"])
                         for side in self.houses}
        if self.simulate_power:
            for states in self.power_states.values():
                for state in states.values():
                    state["start_seconds"] = None
            self.readings = self._power_readings(0)
            self._temperature_readings(0, self.readings, self.power_states, self._thermal)

    def temperature_simulated(self, side, sensor):
        return self.simulate_power and sensor in self.temperature_links[side]

    def _temperature_readings(self, seconds, readings, states, simulations):
        for side, thermal in simulations.items():
            for device in thermal.devices:
                device["state"] = int(states[side].get(device["name"], {}).get("on", False))
            for name, value in thermal.advance(seconds).items():
                readings[side][name, "state"] = value if self.temperature_observed[side][name] else None

    def set_temperature_observed(self, side, sensor, observed):
        if not self.temperature_simulated(side, sensor) or type(observed) is not bool:
            raise ValueError("Choose a simulated temperature sensor and its availability.")
        self.temperature_observed[side][sensor] = observed
        self._temperature_readings(0 if self.time_seconds is None else self.time_seconds,
                                   self.readings, self.power_states, self._thermal)

    def _device_watts(self, side, name, seconds, state):
        from consumption_profiles import consumption_profiles, get_device_consumption
        from lighting import LIGHT_TYPES

        if not state["on"]:
            return 0.0
        device = self.power_devices[side][name]
        kind = device["type"]
        if kind in LIGHT_TYPES or kind not in consumption_profiles:
            rated = number(device.get("power"), None)
            if rated is None or rated < 0:
                raise ValueError("An appliance without a profile needs a valid nonnegative rated power.")
            return rated
        start = state["start_seconds"] if state["start_seconds"] is not None else seconds
        epoch = datetime(2000, 1, 1)
        value = get_device_consumption(name, kind, epoch + timedelta(seconds=seconds),
                                       {name: (epoch + timedelta(seconds=start), kind)}, add_random_noise=False)
        if not math.isfinite(value) or value < 0:
            raise ValueError("The appliance profile must produce finite nonnegative watts.")
        if value == 0:
            return 0.0
        # Same noise scale as normal profile simulation, without touching its global RNG.
        identity = f"{self.power_seed}/{self.houses[side]['house_id']}/{name}/{start:g}/{seconds:g}"
        rng = random.Random(hashlib.sha256(identity.encode()).digest())
        return max(0.0, rng.gauss(value, max(3.0, abs(value) * .02)))

    def _power_readings(self, seconds, *, states=None, observed=None):
        states = self.power_states if states is None else states
        observed = self.power_observed if observed is None else observed
        readings = deepcopy(self.readings)
        for side, links in self.power_links.items():
            # Generate once per appliance: all of its meters see the same load.
            watts = {name: self._device_watts(side, name, seconds, state) for name, state in states[side].items()}
            for sensor, device in links.items():
                readings[side][sensor, "consumption"] = watts[device] if device is not None and observed[side][sensor] else None
        return readings

    def set_device_on(self, side, device, on):
        if not self.simulate_power or device not in self.power_states[side] or type(on) is not bool:
            raise ValueError("Choose a linked electrical appliance and an On/Off state.")
        states = deepcopy(self.power_states)
        if states[side][device]["on"] != on:
            states[side][device] = {"on": on, "start_seconds": self.time_seconds if on else None}
        readings = self._power_readings(0 if self.time_seconds is None else self.time_seconds, states=states)
        self.power_states, self.readings = states, readings

    def set_power_observed(self, side, sensor, observed):
        if not self.simulate_power or not self.power_links[side].get(sensor) or type(observed) is not bool:
            raise ValueError("A simulated power reading needs a meter linked to an electrical appliance.")
        available = deepcopy(self.power_observed)
        available[side][sensor] = observed
        readings = self._power_readings(0 if self.time_seconds is None else self.time_seconds, observed=available)
        self.power_observed, self.readings = available, readings

    def set_reading(self, side, sensor, key, value):
        if (sensor, key) not in self.readings[side]:
            raise ValueError("Select an available sensor reading.")
        if self.simulate_power and key == "consumption":
            raise ValueError("Power is simulated. Use the appliance On switch and the meter Observed control.")
        if key == "state" and self.temperature_simulated(side, sensor):
            raise ValueError("Temperature is simulated. Use the linked appliance On switch and the sensor Observed control.")
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError("A reading must be a finite number or explicitly missing.")
            value = float(value)
        self.readings[side][sensor, key] = value

    def _frame(self, side, now, labels, *, readings=None):
        if labels is not None:
            if (not isinstance(labels, list)
                    or any(not isinstance(label, str) or not label.strip() for label in labels)):
                raise ValueError("True activities must be a list of names, [] for no activity, or unknown.")
            labels = list(dict.fromkeys(label.strip() for label in labels))
        frame = deepcopy(self.houses[side]["frame"])
        frame.update(time_seconds=now, labels=labels, sensor_states={})
        frame.pop("clock_seconds", None)
        if self.start_clock_seconds is not None:
            frame["clock_seconds"] = (self.start_clock_seconds + now) % DAY_SECONDS
        readings = self.readings[side] if readings is None else readings
        fixture_readings = {}
        for sensor in frame["sensors"]:
            data = {}
            for key in ("state", "consumption"):
                value = readings.get((sensor["name"], key))
                # Clear cached values too: non-power channels can fall back to them.
                sensor[key] = value
                data[key] = [] if value is None else [value]
            frame["sensor_states"][sensor["name"]] = data
            if sensor["type"] == "Weight" and sensor.get("associated_device"):
                value = sensor["state"]
                fixture_readings.setdefault(sensor["associated_device"], []).append(
                    None if value is None else int(value > sensor.get("min_val", 0)))
        for device in frame["devices"]:
            if is_fixture(device):
                values = [v for v in fixture_readings.get(device["name"], []) if v is not None]
                device["state"] = max(values) if values else None
            elif self.simulate_power:
                device.pop("state", None)
                device.pop("current_consumption", None)
        return frame

    def step(self, seconds=30, *, labels=None):
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("The step must be a positive, finite number of simulated seconds.")
        now = 0.0 if self.time_seconds is None else self.time_seconds + seconds
        if not math.isfinite(now):
            raise ValueError("The simulated time is too large.")
        if labels is not None and not isinstance(labels, dict):
            raise ValueError("Provide true labels separately for houses A and B.")
        labels = labels or {}
        power_states = deepcopy(self.power_states)
        thermal = deepcopy(self._thermal)
        if self.simulate_power:
            for states in power_states.values():
                for state in states.values():
                    if state["on"] and state["start_seconds"] is None:
                        state["start_seconds"] = now
            readings = self._power_readings(now, states=power_states)
            self._temperature_readings(now, readings, power_states, thermal)
        else:
            readings = self.readings
        frames = {side: self._frame(side, now, labels.get(side), readings=readings[side]) for side in self.houses}
        # Stage both histories so a failed sample cannot advance only one house.
        encoders = deepcopy(self.encoders)
        vectors = {side: encoders[side].update(frame) for side, frame in frames.items()}
        predictions = {side: {algorithm: predict_vector(model, vectors[side])
                              for algorithm, model in self.models.items()} for side in self.houses}
        self.encoders, self.vectors, self.time_seconds = encoders, vectors, now
        if self.simulate_power:
            self.power_states, self.readings = power_states, readings
            self._thermal = thermal
            self._power_history.append({"time_seconds": now, "states": deepcopy(power_states),
                                        "observed": deepcopy(self.power_observed)})
        for side, frame in frames.items():
            self.frames[side].append(frame)
            for algorithm, result in predictions[side].items():
                self.records[side][algorithm].append({"time_seconds": now, "expected": frame["labels"],
                                                      "house_id": self.houses[side]["house_id"], **result})
        return predictions

    def metrics(self):
        return {side: {algorithm: score_predictions(self.model["labels"], records)
                       for algorithm, records in algorithms.items()}
                for side, algorithms in self.records.items()}

    def report(self):
        report = {"schema_version": 1, "kind": "two-house-synthetic-probe", "scope": "synthetic",
                "probe_id": self.probe_id, "created_at": self.created_at,
                "model_id": self.model["model_id"], "model_sha256": fingerprint(self.model),
                "source_house_id": self.model["source_house_id"],
                "feature_schema_version": self.model.get("feature_schema_version", 1),
                "window_seconds": self.model["window_seconds"], "seed": self.model["seed"],
                "start_clock_seconds": self.start_clock_seconds,
                "time_context": deepcopy(self.model.get("time_context")),
                "training_provenance": self.model.get("training_provenance", []),
                "houses": {side: {"house_id": house["house_id"], "house_label": house["house_label"],
                                   "template_origin": house["origin"], "catalogue": house["catalogue"],
                                   "frames": deepcopy(self.frames[side]),
                                   "latest_features": dict(zip(self.model["feature_names"], self.vectors.get(side, [])))}
                           for side, house in self.houses.items()},
                "metrics": self.metrics(),
                "note": "Edited sensor readings are synthetic, including when based on a physical recording. "
                        "Labels only score this interactive sequence; results are not an independent cross-home test. "
                        "Model scores are uncalibrated. No training or scenario changes were performed."}
        if self.simulate_power:
            from consumption_profiles import consumption_profiles

            report["power_simulation"] = {
                "kind": "predefined-device-profiles", "seed": self.power_seed,
                "noise": {"profile_relative_std": .02, "profile_min_abs_std_w": 3.0},
                "profiles": {side: {name: {"type": self.power_devices[side][name]["type"],
                                            "rated_w": self.power_devices[side][name].get("power"),
                                            "definition": deepcopy(consumption_profiles.get(self.power_devices[side][name]["type"]))}
                                    for name in states} for side, states in self.power_states.items()},
                "current_states": deepcopy(self.power_states), "current_observed": deepcopy(self.power_observed),
                "samples": deepcopy(self._power_history),
                "note": "Off is 0 W; lights and unknown profiles use constant rated power. "
                        "Known profiles use elapsed simulated time and reproducible measurement noise. "
                        "Switch states are experiment controls, not HAR feature inputs."}
            report["temperature_simulation"] = {"version": THERMAL_SCHEMA_VERSION,
                "kind": "existing-local-device-heat-model", "replay": False,
                "baselines": {side: dict(thermal.baselines) for side, thermal in self._thermal.items()},
                "current_observed": deepcopy(self.temperature_observed),
                "note": "Temperatures evolve gradually using nearby appliance states; availability does not stop the thermal simulation."}
        return report
