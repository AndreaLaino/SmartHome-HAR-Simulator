"""Appliance use follows measured watts and PIR in training and Manual."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from har import storage
from har.catalogue import default_catalogue
from har.features import FeatureEncoder, PRESENCE_AT_SCHEMA_VERSION, SIMULATOR_USE_SCHEMA_VERSION
from har.learning import train_comparison
from har.routines import generate_source_sessions
from har.runtime import capture_frame, process_frame
from har.temporal import TIME_SCHEMA_VERSION
from house_state import HouseState
from models import Device, Fixture, Sensor, Wall


ENTERTAINMENT = "Device_Entertainment"


def television_scene(pir_layout="none"):
    runtime = {
        "devices": [Device("television", 60, 40, "TV", 100, 0, 100, 100)],
        "sensors": [Sensor("tv-meter", 75, 40, "Smart Meter", 0, 100, 1, 0, associated_device="television")],
        "rooms": [], "walls": [], "doors": [],
        "har_config": {"house_id": "tv-test", "house_label": "TV test", "model_id": None},
    }
    if pir_layout == "both":
        runtime["sensors"].append(Sensor("tv-pir", 20, 40, "PIR", 0, 1, 1, 0, direction=0))
    if pir_layout in {"both", "elsewhere"}:
        runtime["sensors"].append(Sensor("other-pir", 120, 40, "PIR", 0, 1, 1, 0, direction=0))
    return runtime


class SimulatorUseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalogue = default_catalogue()
        plan = {"schema_version": 1, "name": "Evening routine", "periods": [{
            "start": "18:00", "end": "19:00", "labels": ["relaxing"], "mode": "use",
            "category": ENTERTAINMENT, "device_type": "TV", "time_policy": "flexible",
        }]}
        cls.sessions = {}
        cls.models = {}
        for pir_layout in ("none", "both", "elsewhere"):
            batch = list(generate_source_sessions(plan, television_scene(pir_layout), cls.catalogue,
                                                  seed=42, metered_use=True))
            for i, session in enumerate(batch):
                session["session_id"] = f"tv-source-{i}"
            cls.sessions[pir_layout] = batch
            cls.models[pir_layout] = train_comparison(batch, "tv-test", seed=42)

    def measured_use(self, frame):
        encoder = FeatureEncoder(self.catalogue, schema_version=SIMULATOR_USE_SCHEMA_VERSION)
        features = dict(zip(encoder.feature_names, encoder.update(frame)))
        return tuple(features[f"simulator_use/{ENTERTAINMENT}/{name}/latest"] for name in ("observed", "active"))

    def test_synthetic_observations_distinguish_attended_and_unattended_use(self):
        session = self.sessions["none"][0]
        positive = next(frame for frame in session["frames"] if frame["labels"] == ["relaxing"])
        self.assertNotIn("simulator_use", positive)
        self.assertEqual(self.measured_use(positive), (1, 1))
        self.assertFalse(any(episode["kind"] == "time-matched-unattended"
                             for episode in session["generator"]["source_batch"]["supplementary_episodes"]))

        session = self.sessions["both"][0]
        episode = next(episode for episode in session["generator"]["source_batch"]["supplementary_episodes"]
                       if episode["kind"] == "time-matched-unattended")
        unattended = next(frame for frame in session["frames"]
                          if frame["time_seconds"] == episode["start_seconds"])
        self.assertEqual(unattended["labels"], [])
        self.assertGreater(unattended["sensor_states"]["tv-meter"]["consumption"][0], 0)
        self.assertEqual(self.measured_use(unattended), (1, 0))
        self.assertEqual(unattended["sensor_states"]["other-pir"]["state"], [1])

    def test_simulator_state_and_stored_use_cannot_substitute_for_meter_readings(self):
        frame = next(frame for frame in self.sessions["none"][0]["frames"] if frame["labels"] == ["relaxing"])
        altered = deepcopy(frame)
        altered["devices"][0]["state"] = 0
        altered["simulator_use"] = {ENTERTAINMENT: 0}
        for version in (1, 2, TIME_SCHEMA_VERSION, SIMULATOR_USE_SCHEMA_VERSION):
            with self.subTest(version=version):
                original = FeatureEncoder(self.catalogue, schema_version=version)
                changed = FeatureEncoder(self.catalogue, schema_version=version)
                self.assertEqual(original.update(frame), changed.update(altered))

        altered["devices"][0]["state"] = 1
        altered["simulator_use"] = {ENTERTAINMENT: 1}
        altered["sensors"][0]["consumption"] = 100
        altered["sensor_states"]["tv-meter"]["consumption"] = []
        self.assertEqual(self.measured_use(altered), (0, 0))
        altered["sensor_states"]["tv-meter"]["consumption"] = [0]
        self.assertEqual(self.measured_use(altered), (1, 0))

    def test_pir_cannot_confirm_use_through_a_wall(self):
        runtime = television_scene("both")
        runtime["walls"] = [Wall(43, 0, 43, 90)]
        readings = {"tv-meter": {"consumption": [100]}, "tv-pir": {"state": [1]}}
        self.assertEqual(self.measured_use(capture_frame(readings, runtime, 0, self.catalogue)), (1, 0))

    def test_manual_tv_follows_power_and_pir(self):
        live_catalogue = default_catalogue()
        live_catalogue["device_categories"]["Device_AdditionalCapability"] = "A capability absent in training."
        with TemporaryDirectory() as temp, patch.object(storage, "DATA_DIR", Path(temp)), \
                patch("har.runtime.load_catalogue", return_value=live_catalogue):
            for model in self.models.values():
                self.assertEqual(model["feature_schema_version"], SIMULATOR_USE_SCHEMA_VERSION)
                storage.save_model(model)
            for pir_layout, sequence in (
                ("none", [(1, None, ["relaxing"]), (0, None, [])]),
                ("both", [(0, "tv-pir", []), (1, "tv-pir", ["relaxing"]), (1, "other-pir", []),
                          (1, None, ["relaxing"])]),
                ("elsewhere", [(1, None, ["relaxing"]), (1, "other-pir", [])]),
            ):
                house = HouseState()
                runtime = television_scene(pir_layout)
                runtime["har_config"]["model_id"] = self.models[pir_layout]["model_id"]
                runtime["devices"][0].categories = [ENTERTAINMENT, "Device_AdditionalCapability"]
                for step, (on, active_pir, expected) in enumerate(sequence):
                    with self.subTest(pir_layout=pir_layout, on=on, active_pir=active_pir):
                        runtime["devices"][0].state = 1 - on  # Deliberately contradict the measurement.
                        readings = {sensor.name: {"state": [int(sensor.name == active_pir)]}
                                    for sensor in runtime["sensors"] if sensor.type == "PIR"}
                        readings["tv-meter"] = {"consumption": [100 * on]}
                        elapsed = step * 60
                        result = process_frame(readings, runtime, house.activity_state(), elapsed,
                                               house_state=house, clock_seconds=elapsed)
                        for name, prediction in result["comparisons"].items():
                            self.assertEqual(prediction["activities"], expected, name)


class ActivityPresenceTests(unittest.TestCase):
    def test_viewing_position_is_separate_from_powered_television(self):
        catalogue = default_catalogue()
        scene = television_scene()
        television = scene["devices"][0]
        television.x, television.y = 800, 575
        scene["devices"].extend([Fixture("sofa", 750, 575, "Sofa"), Fixture("dining-chair", 700, 500, "Chair")])
        scene["sensors"].extend([
            Sensor("seat-pir", 625, 400, "PIR", 0, 1, 1, 0, direction=45),
            Sensor("sofa-load", 750, 575, "Weight", 0, 1, 1, 0, associated_device="sofa"),
            Sensor("chair-load", 700, 500, "Weight", 0, 1, 1, 0, associated_device="dining-chair"),
        ])
        plan = {"schema_version": 1, "name": "Meals and television", "periods": [
            {"start": "12:20", "end": "12:50", "mode": "use", "labels": ["eating"],
             "category": "Device_Seating", "device_type": "Chair"},
            {"start": "13:00", "end": "15:00", "mode": "use", "labels": ["relaxing"],
             "category": ENTERTAINMENT, "device_type": "TV", "require_device_on": True,
             "require_presence": True, "presence_at": "Sofa", "presence_sensor": None},
        ]}
        sessions = list(generate_source_sessions(plan, scene, catalogue, sample_seconds=300, metered_use=True))
        for i, session in enumerate(sessions):
            session["session_id"] = f"viewing-source-{i}"
        viewing = next(frame for frame in sessions[0]["frames"] if frame["labels"] == ["relaxing"])
        self.assertEqual(set(viewing["pir_context"]["covered_objects"]["seat-pir"]), {"sofa", "dining-chair"})
        self.assertEqual(viewing["sensor_states"]["seat-pir"]["state"], [1])
        self.assertEqual(viewing["sensor_states"]["sofa-load"]["state"], [1])
        self.assertGreater(viewing["sensor_states"]["tv-meter"]["consumption"][0], 0)

        model = train_comparison(sessions, "tv-test")
        self.assertEqual(model["feature_schema_version"], PRESENCE_AT_SCHEMA_VERSION)
        scene["har_config"]["model_id"] = model["model_id"]
        with TemporaryDirectory() as temp, patch.object(storage, "DATA_DIR", Path(temp)):
            storage.save_model(model)
            for watts, sofa, chair, pir, expected in (
                (97.8, 1, 0, 1, ["relaxing"]),
                (97.8, 1, 0, 0, ["relaxing"]),
                (97.8, 0, 1, 1, ["eating"]),
                (0, 1, 0, 1, []),
                (97.8, None, 0, 1, ["relaxing"]),
                (97.8, None, 0, 0, []),
            ):
                with self.subTest(watts=watts, sofa=sofa, chair=chair, pir=pir):
                    house = HouseState()
                    readings = {"tv-meter": {"consumption": [watts]}, "seat-pir": {"state": [pir]},
                                "chair-load": {"state": [chair]}}
                    runtime = scene
                    if sofa is None:
                        runtime = {**scene, "sensors": [sensor for sensor in scene["sensors"] if sensor.name != "sofa-load"]}
                    else:
                        readings["sofa-load"] = {"state": [sofa]}
                    result = process_frame(readings, runtime, house.activity_state(), 0, house_state=house,
                                           clock_seconds=5 * 3600 + 4 * 60)
                    for prediction in result["comparisons"].values():
                        self.assertEqual(prediction["activities"], expected)

    def test_presence_requirements_distinguish_television_and_oven(self):
        catalogue = default_catalogue()
        scene = television_scene("both")
        scene["devices"].append(Device("oven", 150, 40, "Oven", 1000, 0, 1000, 1000))
        scene["sensors"].append(Sensor("oven-meter", 160, 40, "Smart Meter", 0, 1000, 1, 0,
                                       associated_device="oven"))
        plan = {"schema_version": 1, "name": "Evening routine", "periods": [
            {"start": "17:00", "end": "17:30", "mode": "use", "labels": ["cooking"],
             "category": "Device_Cooking", "require_presence": False},
            {"start": "18:00", "end": "19:00", "mode": "use", "labels": ["relaxing"],
             "category": ENTERTAINMENT, "require_presence": True, "presence_sensor": "tv-pir"},
        ]}
        batch = list(generate_source_sessions(plan, scene, catalogue, sample_seconds=300))
        for i, session in enumerate(batch):
            session["session_id"] = f"presence-source-{i}"
        model = train_comparison(batch, "tv-test")
        self.assertEqual(model["presence_requirements"], {"cooking": {"Device_Cooking": False},
                                                         "relaxing": {ENTERTAINMENT: True}})
        scene["har_config"]["model_id"] = model["model_id"]
        house = HouseState()
        sensors = scene["sensors"][:]
        with TemporaryDirectory() as temp, patch.object(storage, "DATA_DIR", Path(temp)):
            storage.save_model(model)
            for step, (pirs, watts, active, expected) in enumerate((
                (("tv-pir", "other-pir"), 100, None, ["cooking"]),
                (("tv-pir", "other-pir"), 100, "tv-pir", ["cooking", "relaxing"]),
                (("tv-pir", "other-pir"), 100, "other-pir", ["cooking"]),
                (("tv-pir", "other-pir"), 0, "tv-pir", ["cooking"]),
                (("other-pir",), 100, None, ["cooking", "relaxing"]),
                (("other-pir",), 100, "other-pir", ["cooking"]),
                ((), 100, None, ["cooking", "relaxing"]),
                ((), 0, None, ["cooking"]),
            )):
                with self.subTest(pirs=pirs, watts=watts, active=active):
                    scene["sensors"] = [s for s in sensors if s.type != "PIR" or s.name in pirs]
                    readings = {name: {"state": [int(name == active)]} for name in pirs}
                    readings.update({"tv-meter": {"consumption": [watts]}, "oven-meter": {"consumption": [1000]}})
                    result = process_frame(readings, scene, house.activity_state(), step * 60,
                                           house_state=house, clock_seconds=1800 + step * 60)
                    for prediction in result["comparisons"].values():
                        self.assertEqual(prediction["activities"], expected)


if __name__ == "__main__":
    unittest.main()
