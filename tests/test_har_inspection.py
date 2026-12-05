"""Frozen-model probes: geometry isolation, missing readings, truth and histories."""

from copy import deepcopy
import json
import random
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from har.catalogue import default_catalogue
from har.demo import demo_sessions
from har.features import FeatureEncoder, primitives, primitive_names
from har.inspection import TwoHouseProbe, house_from_csv, house_from_session, sensor_channels
from har.learning import predict_vector, train_comparison


EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "learned_har"


class TwoHouseProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sessions = demo_sessions()
        cls.model = train_comparison(cls.sessions, "demo-source", window_seconds=60)

    def make_probe(self):
        return TwoHouseProbe(self.model, house_from_session(self.sessions[0]), house_from_session(self.sessions[-1]))

    def test_csv_parser_preserves_open_editor_lists_metadata_and_room_overrides(self):
        import read

        lists = [read.coordinates, read.read_walls, read.read_sensors, read.read_devices, read.read_doors]
        before = deepcopy(lists + [read.read_room_overrides, read.read_har_config])
        house = house_from_csv(EXAMPLES / "source_oven_tv.csv", default_catalogue())
        self.assertEqual(lists + [read.read_room_overrides, read.read_har_config], before)
        self.assertTrue(all(actual is original for actual, original in zip(
            [read.coordinates, read.read_walls, read.read_sensors, read.read_devices, read.read_doors], lists)))
        self.assertEqual(house["house_id"], "demo-source")
        self.assertEqual({r["room_type"] for r in house["frame"]["rooms"]}, {"Kitchen", "Living room"})
        self.assertEqual(house["frame"]["pir_context"]["coverage"]["source_kitchen_motion"], ["Device_Cooking"])
        probe = TwoHouseProbe(self.model, house, house_from_csv(EXAMPLES / "target_microwave_console.csv", default_catalogue()))
        self.assertEqual(probe.model["feature_names"], self.model["feature_names"])

    def test_recorded_template_starts_neutral_instead_of_at_its_last_occupant_state(self):
        session = deepcopy(self.sessions[0])
        last = session["frames"][-1]
        for sensor in last["sensors"]:
            # The recording ended with appliances running and occupancy unobserved.
            last["sensor_states"][sensor["name"]] = {"consumption": [500.0], "state": []}
            sensor.update(consumption=500.0, state=None)
        original = deepcopy(session)
        house = house_from_session(session)
        self.assertEqual(session, original)  # The recording itself is never rewritten.
        rows = {(row["sensor"], row["key"]): row["value"] for row in sensor_channels(house)}
        self.assertTrue(rows)
        self.assertEqual(set(rows.values()), {0.0})
        probe = TwoHouseProbe(self.model, house, house_from_session(self.sessions[-1]), simulate_power=True)
        self.assertFalse(any(state["on"] for state in probe.power_states["A"].values()))

    def test_zero_is_observed_and_missing_overrides_cached_nonpower_and_meter_values(self):
        probe = self.make_probe()
        for name, key in probe.readings["A"]:
            probe.set_reading("A", name, key, 0)
        probe.step(labels={"A": []})
        first = dict(zip(probe.model["feature_names"], probe.vectors["A"]))
        self.assertEqual(first["sensor/Sensor_Presence/observed/latest"], 1)
        self.assertEqual(first["sensor/Sensor_Power/observed/latest"], 1)
        self.assertEqual(first["sensor/Sensor_Power/value/latest"], 0)
        for name, key in probe.readings["A"]:
            probe.set_reading("A", name, key, None)
        probe.step(labels={"A": []})
        second = dict(zip(probe.model["feature_names"], probe.vectors["A"]))
        self.assertEqual(second["sensor/Sensor_Presence/observed/latest"], 0)
        self.assertEqual(second["sensor/Sensor_Power/observed/latest"], 0)
        self.assertTrue(all(s["state"] is None and s["consumption"] is None for s in probe.frames["A"][-1]["sensors"]))

    def test_house_histories_and_labels_are_independent_and_never_change_predictions(self):
        probe, other = self.make_probe(), self.make_probe()
        original_model, original_sessions = deepcopy(self.model), deepcopy(self.sessions)
        for candidate in (probe, other):
            for name, key in candidate.readings["B"]:
                candidate.set_reading("B", name, key, 0)
            candidate.step(labels={"A": ["cooking"], "B": []})
            for name, key in candidate.readings["A"]:
                candidate.set_reading("A", name, key, 1 if key == "state" else 1900)
        prediction = probe.step(30, labels={"A": ["cooking"], "B": []})
        changed_truth = other.step(30, labels={"A": ["relaxing", "unseen-activity"], "B": None})
        self.assertEqual(prediction, changed_truth)
        self.assertNotEqual(probe.vectors["A"], probe.vectors["B"])
        self.assertIsNot(probe.encoders["A"].history, probe.encoders["B"].history)
        self.assertEqual(self.model, original_model)
        self.assertEqual(self.sessions, original_sessions)
        self.assertIn("unseen-activity", other.metrics()["A"]["random_forest"]["unknown_activities"])

    def test_unlabelled_context_is_excluded_and_explicit_idle_counts_as_negative(self):
        probe = self.make_probe()
        probe.step()
        self.assertEqual(probe.metrics()["A"]["random_forest"]["labelled_samples"], 0)
        self.assertIsNone(probe.metrics()["A"]["random_forest"]["micro_f1"])
        probe.step(labels={"A": [], "B": ["cooking"]})
        self.assertEqual(probe.metrics()["A"]["random_forest"]["labelled_samples"], 1)
        self.assertEqual(probe.metrics()["A"]["random_forest"]["per_activity"]["cooking"]["support"], 0)
        self.assertEqual(probe.metrics()["B"]["random_forest"]["per_activity"]["cooking"]["support"], 1)

    def test_failed_samples_do_not_advance_either_house_and_reset_keeps_readings_only(self):
        probe = self.make_probe()
        probe.step()
        before = deepcopy(probe.report())
        for seconds, labels in ((-1, None), (float("nan"), None), (float("inf"), None),
                                (30, {"B": [""]}), (True, None)):
            with self.subTest(seconds=seconds, labels=labels), self.assertRaises(ValueError):
                probe.step(seconds, labels=labels)
            self.assertEqual(probe.report(), before)
        for value in (float("nan"), float("inf"), True, "abc"):
            with self.assertRaises(ValueError):
                probe.set_reading("A", "source_kitchen_power", "consumption", value)
        probe.set_reading("A", "source_kitchen_power", "consumption", 0)
        identity = probe.probe_id
        probe.reset()
        self.assertNotEqual(identity, probe.probe_id)
        self.assertIsNone(probe.time_seconds)
        self.assertEqual(probe.encoders["A"].history, [])
        self.assertEqual(probe.frames["B"], [])
        self.assertEqual(probe.readings["A"]["source_kitchen_power", "consumption"], 0)

    def test_provenance_and_full_frames_allow_replaying_saved_probe_with_frozen_model(self):
        probe = self.make_probe()
        for _ in range(3):
            probe.step(labels={"A": ["cooking"], "B": []})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "probe.json"
            from har.storage import atomic_json
            atomic_json(path, probe.report())
            report = json.loads(path.read_text())
        self.assertEqual(report["scope"], "synthetic")
        self.assertEqual(report["kind"], "two-house-synthetic-probe")
        self.assertEqual(report["model_id"], self.model["model_id"])
        for side, house in report["houses"].items():
            encoder = FeatureEncoder(self.model["catalogue"], self.model["window_seconds"],
                                     schema_version=self.model["feature_schema_version"])
            for index, frame in enumerate(house["frames"]):
                vector = encoder.update(frame)
                for algorithm, child in self.model["models"].items():
                    result = predict_vector(child, vector)
                    self.assertEqual(result["activities"], probe.records[side][algorithm][index]["activities"])
                    self.assertEqual(result["probabilities"], probe.records[side][algorithm][index]["probabilities"])
            self.assertEqual(house["latest_features"], dict(zip(self.model["feature_names"], vector)))

    def test_incompatible_units_duplicate_identities_and_duplicate_sensor_names_are_rejected(self):
        a, b = house_from_session(self.sessions[0]), house_from_session(self.sessions[-1])
        with self.assertRaisesRegex(ValueError, "different house"):
            TwoHouseProbe(self.model, a, a)
        wrong_units = deepcopy(b)
        wrong_units["catalogue"]["sensor_categories"]["Sensor_Power"]["unit"] = "kW"
        with self.assertRaisesRegex(ValueError, "Incompatible"):
            TwoHouseProbe(self.model, a, wrong_units)
        b["frame"]["sensors"].append(deepcopy(b["frame"]["sensors"][0]))
        with self.assertRaisesRegex(ValueError, "unique sensor"):
            TwoHouseProbe(self.model, a, b)

    def test_multiple_sensor_categories_and_linked_fixture_use_observations(self):
        a, b = house_from_session(self.sessions[0]), house_from_session(self.sessions[-1])
        a["frame"]["devices"].append({"name": "chair", "type": "Chair", "object_kind": "fixture",
                                       "x": 20, "y": 20, "state": 1, "categories": ["Device_Seating"]})
        a["frame"]["sensors"].append({"name": "load", "type": "Weight", "x": 20, "y": 20,
                                       "min_val": 0, "max_val": 100, "state": 0,
                                       "associated_device": "chair", "categories": ["Sensor_Weight", "Sensor_Generic"]})
        probe = TwoHouseProbe(self.model, a, b)
        self.assertEqual(next(row for row in probe.channels["A"] if row["sensor"] == "load")["categories"],
                         ["Sensor_Weight", "Sensor_Generic"])
        probe.set_reading("A", "load", "state", 75)
        probe.step()
        self.assertEqual(probe.frames["A"][-1]["devices"][-1]["state"], 1)
        probe.set_reading("A", "load", "state", None)
        probe.step()
        self.assertIsNone(probe.frames["A"][-1]["devices"][-1]["state"])
        self.assertEqual(dict(zip(primitive_names(a["catalogue"]), primitives(probe.frames["A"][-1], a["catalogue"])))[
            "sensor/Sensor_Weight/observed"], 0)

    def test_unobserved_fixture_is_excluded_from_aggregate_occupancy_instead_of_being_a_false_zero(self):
        catalogue = default_catalogue()
        frame = {"sensor_states": {}, "sensors": [], "rooms": [], "devices": [
            {"name": "occupied", "type": "Chair", "categories": ["Device_Seating"], "state": 1},
            {"name": "unknown", "type": "Chair", "categories": ["Device_Seating"], "state": None}]}
        values = dict(zip(primitive_names(catalogue), primitives(frame, catalogue)))
        self.assertEqual(values["device/Device_Seating/on_fraction"], 1)
        frame["devices"][1]["state"] = 0
        values = dict(zip(primitive_names(catalogue), primitives(frame, catalogue)))
        self.assertEqual(values["device/Device_Seating/on_fraction"], .5)

    def test_legacy_category_alias_and_numeric_cached_reading_use_the_same_frozen_channel(self):
        a, b = house_from_session(self.sessions[0]), house_from_session(self.sessions[-1])
        sensor = a["frame"]["sensors"][0]
        sensor["categories"] = ["SensorPower"]
        sensor["consumption"] = "42"
        a["frame"]["sensor_states"].pop(sensor["name"])
        probe = TwoHouseProbe(self.model, a, b)
        row = next(row for row in probe.channels["A"] if row["sensor"] == sensor["name"])
        self.assertEqual(row["categories"], ["Sensor_Power"])
        self.assertEqual(row["value"], 42)
        probe.step()
        self.assertEqual(probe.frames["A"][-1]["sensor_states"][sensor["name"]]["consumption"], [42])


class SimulatedAppliancePowerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = train_comparison(demo_sessions(), "demo-source", window_seconds=60)

    def make_probe(self, a=None, b=None):
        catalogue = default_catalogue()
        return TwoHouseProbe(self.model, a or house_from_csv(EXAMPLES / "source_oven_tv.csv", catalogue),
                             b or house_from_csv(EXAMPLES / "target_microwave_console.csv", catalogue), simulate_power=True)

    def test_on_profiles_advance_off_is_zero_and_switching_on_again_restarts_the_cycle(self):
        p = self.make_probe()
        p.set_device_on("A", "source_oven", True)
        preview = p.readings["A"]["source_kitchen_power", "consumption"]
        p.step()
        self.assertEqual(p.time_seconds, 0)
        self.assertEqual(p.readings["A"]["source_kitchen_power", "consumption"], preview)
        self.assertGreater(preview, 0)
        self.assertLess(preview, 1500)  # The oven profile, rather than its 2000 W rated power.
        p.step(180)
        self.assertNotEqual(p.readings["A"]["source_kitchen_power", "consumption"], preview)
        self.assertEqual(p.power_states["A"]["source_oven"]["start_seconds"], 0)
        p.set_device_on("A", "source_oven", False)
        self.assertEqual(p.readings["A"]["source_kitchen_power", "consumption"], 0)
        p.step()
        self.assertEqual(p.frames["A"][-1]["sensor_states"]["source_kitchen_power"]["consumption"], [0])
        p.set_device_on("A", "source_oven", True)
        p.step()
        self.assertEqual(p.power_states["A"]["source_oven"]["start_seconds"], 210)
        p.reset()
        self.assertTrue(p.power_states["A"]["source_oven"]["on"])
        self.assertIsNone(p.time_seconds)
        p.step()
        self.assertEqual(p.readings["A"]["source_kitchen_power", "consumption"], preview)

    def test_switching_on_after_samples_starts_the_profile_at_the_switch_time(self):
        from datetime import datetime

        sessions = demo_sessions(sessions_per_house=3)
        p = self.make_probe(house_from_session(sessions[0]), house_from_session(sessions[-1]))
        for side, states in p.power_states.items():
            for device in states:
                p.set_device_on(side, device, False)
        p.step()
        p.step(300)
        with patch("consumption_profiles.get_device_consumption", return_value=100) as consumption:
            p.set_device_on("A", "source_oven", True)
            self.assertEqual(p.power_states["A"]["source_oven"]["start_seconds"], 300)
            p.step(900)
        calls = [call for call in consumption.call_args_list if call.args[0] == "source_oven"]
        self.assertEqual(calls[-1].args[2], datetime(2000, 1, 1, 0, 20))
        self.assertEqual(calls[-1].args[3]["source_oven"][0], datetime(2000, 1, 1, 0, 5))
        p.set_device_on("A", "source_oven", True)
        self.assertEqual(p.power_states["A"]["source_oven"]["start_seconds"], 300)

    def test_missing_meter_does_not_stop_appliance_and_zero_is_a_valid_observation(self):
        p = self.make_probe()
        p.set_device_on("A", "source_oven", True)
        p.step()
        p.set_power_observed("A", "source_kitchen_power", False)
        p.step(180)
        self.assertTrue(p.power_states["A"]["source_oven"]["on"])
        self.assertIsNone(p.readings["A"]["source_kitchen_power", "consumption"])
        self.assertEqual(p.frames["A"][-1]["sensor_states"]["source_kitchen_power"]["consumption"], [])
        self.assertTrue(all("state" not in d and "current_consumption" not in d for d in p.frames["A"][-1]["devices"]))
        self.assertEqual(dict(zip(p.model["feature_names"], p.vectors["A"]))["device/Device_Cooking/power_observed/latest"], 0)
        p.set_device_on("A", "source_oven", False)
        self.assertIsNone(p.readings["A"]["source_kitchen_power", "consumption"])
        p.set_power_observed("A", "source_kitchen_power", True)
        self.assertEqual(p.readings["A"]["source_kitchen_power", "consumption"], 0)
        with self.assertRaisesRegex(ValueError, "Power is simulated"):
            p.set_reading("A", "source_kitchen_power", "consumption", 123)

    def test_profiles_are_reproducible_independent_of_labels_and_do_not_touch_global_random_state(self):
        p, other = self.make_probe(), self.make_probe()
        before = random.getstate()
        for probe in (p, other):
            probe.set_device_on("A", "source_oven", True)
            probe.set_device_on("B", "target_microwave", True)
        for _ in range(4):
            first = p.step(labels={"A": ["cooking"]})
            second = other.step(labels={"A": ["relaxing"]})
            self.assertEqual(p.readings, other.readings)
            self.assertEqual(first, second)
        self.assertEqual(random.getstate(), before)
        self.assertEqual(p.readings["A"]["source_living_power", "consumption"], 0)
        report = p.report()
        self.assertEqual(report["scope"], "synthetic")
        self.assertEqual(report["power_simulation"]["seed"], 42)
        self.assertEqual(len(report["power_simulation"]["samples"]), 4)
        self.assertIn("definition", report["power_simulation"]["profiles"]["A"]["source_oven"])
        encoder = FeatureEncoder(p.model["catalogue"], p.model["window_seconds"], schema_version=p.model["feature_schema_version"])
        for index, frame in enumerate(report["houses"]["A"]["frames"]):
            vector = encoder.update(frame)
            for algorithm, child in p.models.items():
                self.assertEqual(predict_vector(child, vector)["activities"], p.records["A"][algorithm][index]["activities"])

    def test_duplicate_meters_share_one_appliance_and_unlinked_meter_stays_missing(self):
        a = house_from_csv(EXAMPLES / "source_oven_tv.csv", default_catalogue())
        duplicate = deepcopy(a["frame"]["sensors"][0])
        duplicate["name"] = "second-meter"
        unlinked = deepcopy(duplicate)
        unlinked.update(name="unlinked-meter", associated_device="absent-device")
        a["frame"]["sensors"].extend([duplicate, unlinked])
        p = self.make_probe(a=a)
        p.set_device_on("A", "source_oven", True)
        p.step()
        watts = p.readings["A"]["source_kitchen_power", "consumption"]
        self.assertEqual(p.readings["A"]["second-meter", "consumption"], watts)
        self.assertIsNone(p.readings["A"]["unlinked-meter", "consumption"])
        self.assertEqual(dict(zip(p.model["feature_names"], p.vectors["A"]))["device/Device_Cooking/power_w/latest"], watts)
        with self.assertRaises(ValueError):
            p.set_power_observed("A", "unlinked-meter", True)

    def test_failed_sample_preserves_profiles_time_and_measurements(self):
        p = self.make_probe()
        p.set_device_on("A", "source_oven", True)
        before = deepcopy(p.report())
        readings = deepcopy(p.readings)
        with self.assertRaises(ValueError):
            p.step(labels={"B": [""]})
        self.assertEqual(p.report(), before)
        self.assertEqual(p.readings, readings)
        self.assertIsNone(p.power_states["A"]["source_oven"]["start_seconds"])

    def test_zero_profile_and_lights_do_not_gain_phantom_power_from_noise(self):
        from consumption_profiles import consumption_profiles

        with patch.dict(consumption_profiles, {"Oven": {"standby": 0, "profile": {0: 0, 1: 0}}}):
            p = self.make_probe()
            p.set_device_on("A", "source_oven", True)
            p.step()
            self.assertEqual(p.readings["A"]["source_kitchen_power", "consumption"], 0)
        a = house_from_csv(EXAMPLES / "source_oven_tv.csv", default_catalogue())
        a["frame"]["devices"][0].update(type="Smart Light", power=12)
        p = self.make_probe(a=a)
        p.set_device_on("A", "source_oven", True)
        p.step()
        p.step(120)
        self.assertEqual(p.readings["A"]["source_kitchen_power", "consumption"], 12)
        a["frame"]["devices"][0].update(type="Custom appliance", power=150)
        p = self.make_probe(a=a)
        p.set_device_on("A", "source_oven", True)
        p.step()
        self.assertEqual(p.readings["A"]["source_kitchen_power", "consumption"], 150)
        a["frame"]["devices"][0]["power"] = None
        p = self.make_probe(a=a)
        with self.assertRaisesRegex(ValueError, "rated power"):
            p.set_device_on("A", "source_oven", True)
        self.assertFalse(p.power_states["A"]["source_oven"]["on"])

    def test_power_profiles_reject_categories_in_other_units_instead_of_relabelling_watts(self):
        model = deepcopy(self.model)
        for node in [model, *model["models"].values()]:
            node["catalogue"]["sensor_categories"]["Sensor_Power"]["unit"] = "kW"
        cat = default_catalogue()
        cat["sensor_categories"]["Sensor_Power"]["unit"] = "kW"
        with self.assertRaisesRegex(ValueError, "produce watts"):
            TwoHouseProbe(model, house_from_csv(EXAMPLES / "source_oven_tv.csv", cat),
                          house_from_csv(EXAMPLES / "target_microwave_console.csv", cat), simulate_power=True)


if __name__ == "__main__":
    unittest.main()
