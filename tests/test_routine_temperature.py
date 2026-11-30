"""Synthetic temperature observations share Manual dynamics without live state."""

from copy import deepcopy
from itertools import islice
import unittest
from unittest.mock import patch

import sensor
from har.catalogue import default_catalogue
from har.routines import CONTROL_SECONDS, generate_session, generate_source_sessions
from models import Device, Fixture, Sensor


def thermal_scene(baseline=18.0):
    return {"devices": [Device("oven", 0, 0, "Oven", 2000, 0, 0, 2000)],
            "sensors": [Sensor("temp", 0, 0, "Temperature", 0, 50, .5, baseline)],
            "walls": [], "doors": [], "rooms": [],
            "har_config": {"house_id": "thermal-house", "house_label": "Thermal"}}


def heating_plan():
    return {"schema_version": 1, "name": "Heat and cool", "periods": [
        {"start": "00:00", "end": "00:10", "labels": [], "mode": "outside"},
        {"start": "00:10", "end": "00:40", "labels": ["cooking"], "mode": "use",
         "category": "Device_Cooking", "device_type": "Oven"},
        {"start": "00:40", "end": "02:00", "labels": [], "mode": "outside"}]}


def temperatures(session):
    return {frame["time_seconds"]: frame["sensor_states"]["temp"]["state"][0]
            for frame in session["frames"]}


class RoutineTemperatureTests(unittest.TestCase):
    def test_temperature_starts_at_configured_baseline_and_does_not_heat_before_switch_on(self):
        runtime = thermal_scene()
        before = deepcopy(runtime)
        result = generate_session(heating_plan(), runtime, default_catalogue(),
                                  sample_seconds=300, stop_seconds=7200)
        values = temperatures(result)
        self.assertEqual(values[0], 18)
        self.assertEqual(values[300], 18)
        self.assertEqual(values[600], 18)
        self.assertGreater(values[900], 18)
        self.assertGreater(values[2400], values[900])
        self.assertGreater(values[7200], 18)
        self.assertLess(values[7200], max(values.values()))
        self.assertEqual(runtime, before)
        self.assertEqual(result["generator"]["temperature_simulation"],
                         {"version": 2, "baselines": {"temp": 18}})
        self.assertEqual({frame["time_seconds"]: frame["sensors"][0]["state"] for frame in result["frames"]},
                         values)

    def test_temperature_dynamics_are_consistent_for_one_and_five_minute_observation_steps(self):
        short = temperatures(generate_session(heating_plan(), thermal_scene(), default_catalogue(),
                                             sample_seconds=60, stop_seconds=7200))
        long = temperatures(generate_session(heating_plan(), thermal_scene(), default_catalogue(),
                                            sample_seconds=300, stop_seconds=7200))
        self.assertEqual(long, {time: short[time] for time in long})

    def test_synthetic_generation_never_reads_replay_or_changes_live_temperature_caches(self):
        runtime_maps = ("TEMP_BASELINE", "TEMP_DEVICE_HEAT", "TEMP_DEVICE_OFFSET", "TEMP_RECENT",
                        "TEMP_GREEN_UNTIL", "TEMP_SIM_MIN", "TEMP_SOURCE_MODE", "TEMP_LAST_DATETIME",
                        "TEMP_CSV_BASELINE", "TEMP_SERIES", "TEMP_SERIES_SIGNATURE")
        before = {name: deepcopy(getattr(sensor, name)) for name in runtime_maps}
        with patch("sensor.get_replay_temperature", side_effect=AssertionError("No real replay in synthetic data")), \
                patch("requests.sessions.Session.request", side_effect=AssertionError("No external services")):
            generated = generate_session(heating_plan(), thermal_scene(), default_catalogue(),
                                         sample_seconds=60, stop_seconds=7200)
        self.assertEqual(before, {name: getattr(sensor, name) for name in runtime_maps})
        self.assertEqual(generated["provenance"], "scripted-synthetic")

    def test_zero_is_a_valid_baseline_and_missing_initial_value_defaults_to_twenty(self):
        for initial, expected in ((0, 0), (None, 20)):
            with self.subTest(initial=initial):
                result = generate_session(heating_plan(), thermal_scene(initial), default_catalogue(),
                                          sample_seconds=300, stop_seconds=900)
                self.assertEqual(temperatures(result)[0], expected)
                self.assertEqual(result["generator"]["temperature_simulation"]["baselines"]["temp"], expected)

    def test_baseline_changes_have_distinct_observation_identities_and_labels_do_not(self):
        original = generate_session(heating_plan(), thermal_scene(18), default_catalogue(), stop_seconds=900)
        changed = generate_session(heating_plan(), thermal_scene(22), default_catalogue(), stop_seconds=900)
        self.assertNotEqual(original["simulation_session_id"], changed["simulation_session_id"])
        relabelled = heating_plan()
        relabelled["periods"][1]["labels"] = ["a different intention"]
        same = generate_session(relabelled, thermal_scene(18), default_catalogue(), stop_seconds=900)
        self.assertEqual(original["simulation_session_id"], same["simulation_session_id"])
        self.assertEqual([{key: value for key, value in frame.items() if key != "labels"}
                          for frame in original["frames"]],
                         [{key: value for key, value in frame.items() if key != "labels"}
                          for frame in same["frames"]])

    def test_background_heat_stays_continuous_at_source_day_and_warm_episode_boundaries(self):
        runtime = thermal_scene(20)
        runtime["devices"] = [Device("fridge", 0, 0, "Fridge", 100, 0, 0, 100),
                              Fixture("bed", 500, 0, "Bed")]
        runtime["sensors"].append(Sensor("bed-load", 500, 0, "Weight", 0, 1, 1, 0, associated_device="bed"))
        plan = {"schema_version": 1, "name": "Midnight", "periods": [
            {"start": "00:00", "end": "00:30", "labels": ["sleeping"], "mode": "use",
             "category": "Device_Bed", "device_type": "Bed"}]}
        absent = {"schema_version": 1, "name": "Background reference", "periods": [
            {"start": "00:00", "end": "00:30", "labels": [], "mode": "outside"}]}
        reference = temperatures(generate_session(absent, runtime, default_catalogue(),
                                                  sample_seconds=60, stop_seconds=1800))
        sessions = list(islice(generate_source_sessions(plan, runtime, default_catalogue(), sample_seconds=60), 2))
        leads = set()
        for session in sessions:
            values = temperatures(session)
            self.assertEqual(values[CONTROL_SECONDS], reference[CONTROL_SECONDS])
            self.assertLessEqual(values[CONTROL_SECONDS - 60], values[CONTROL_SECONDS])
            self.assertEqual(session["generator"]["temperature_simulation"]["warmup_seconds"], CONTROL_SECONDS)
            for episode in session["generator"]["source_batch"]["supplementary_episodes"]:
                lead = episode["control_seconds"]
                if lead:
                    leads.add(lead)
                    start = episode["start_seconds"]
                    self.assertEqual(values[start], reference[lead])
                    self.assertLessEqual(values[start - 60], values[start])
        self.assertEqual(leads, {300, CONTROL_SECONDS})

    def test_temperature_warmup_does_not_change_non_temperature_observations_or_identity(self):
        runtime = thermal_scene()
        runtime["sensors"] = [Sensor("meter", 0, 0, "Smart Meter", 0, 2000, 1, 0, associated_device="oven")]
        original = generate_session(heating_plan(), runtime, default_catalogue(), stop_seconds=900)
        warm = generate_session(heating_plan(), runtime, default_catalogue(), stop_seconds=900,
                                _temperature_warmup_seconds=CONTROL_SECONDS)
        self.assertEqual(original["frames"], warm["frames"])
        self.assertEqual(original["simulation_session_id"], warm["simulation_session_id"])
        self.assertNotIn("temperature_simulation", warm["generator"])
        for invalid in (-1, True, 1.5, float("nan"), 86401):
            with self.subTest(warmup=invalid), self.assertRaises(ValueError):
                generate_session(heating_plan(), runtime, default_catalogue(), _temperature_warmup_seconds=invalid)
