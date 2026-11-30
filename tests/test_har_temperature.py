"""Isolated virtual heat, missing observations and atomic two-house probes."""

from contextlib import ExitStack
from copy import deepcopy
import math
import unittest
from unittest.mock import patch

import sensor
from har.demo import demo_sessions
from har.inspection import TwoHouseProbe, house_from_session
from har.learning import train_comparison
from har.temperature import ThermalSimulation
from models import Device, Sensor


class SimulatedTemperatureProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sessions = demo_sessions(sessions_per_house=3)
        cls.model = train_comparison(sessions, "demo-source", window_seconds=60)
        cls.houses = [house_from_session(sessions[0]), house_from_session(sessions[-1])]

    def make_probe(self, *, metered=True, simulate=True, baseline=20, lower=0, upper=100):
        houses = deepcopy(self.houses)
        for house in houses:
            frame = house["frame"]
            device = frame["devices"][0]
            if not metered:
                removed = {item["name"] for item in frame["sensors"]
                           if item.get("associated_device") == device["name"]}
                frame["sensors"] = [item for item in frame["sensors"] if item["name"] not in removed]
                for name in removed:
                    frame["sensor_states"].pop(name, None)
            frame["sensors"].append({"name": "temperature", "type": "Temperature", "x": device["x"],
                "y": device["y"], "state": baseline, "min_val": lower, "max_val": upper,
                "categories": ["Sensor_Temperature"], "associated_device": device["name"]})
            frame["sensor_states"]["temperature"] = {"state": [] if baseline is None else [baseline]}
        probe = TwoHouseProbe(self.model, *houses, simulate_power=simulate)
        if simulate:
            for side, states in probe.power_states.items():
                for device in states:
                    probe.set_device_on(side, device, False)
        return probe

    @staticmethod
    def temperature(probe, side="A"):
        return probe.readings[side]["temperature", "state"]

    def test_same_sensor_names_in_two_houses_have_independent_thermal_histories(self):
        probe = self.make_probe()
        probe.set_device_on("A", "source_oven", True)
        probe.step()
        probe.step(600)
        self.assertGreater(self.temperature(probe, "A"), 20)
        self.assertEqual(self.temperature(probe, "B"), 20)
        probe.set_device_on("B", "target_microwave", True)
        probe.step(600)
        self.assertGreater(self.temperature(probe, "B"), 20)
        self.assertGreater(self.temperature(probe, "A"), self.temperature(probe, "B"))

    def test_temperature_only_appliance_can_heat_without_an_electrical_measurement(self):
        probe = self.make_probe(metered=False)
        self.assertFalse(any(name == "source_oven" for name in probe.power_links["A"].values()))
        self.assertEqual(probe.temperature_links["A"]["temperature"], "source_oven")
        probe.set_device_on("A", "source_oven", True)
        probe.step()
        probe.step(600)
        self.assertGreater(self.temperature(probe), 20)
        self.assertIsNotNone(probe.report().get("temperature_simulation"))

    def test_temperature_and_meter_share_switch_but_have_independent_missing_flags(self):
        probe = self.make_probe()
        probe.set_device_on("A", "source_oven", True)
        probe.set_power_observed("A", "source_kitchen_power", False)
        probe.step()
        probe.step(600)
        self.assertIsNone(probe.readings["A"]["source_kitchen_power", "consumption"])
        self.assertGreater(self.temperature(probe), 20)
        probe.set_power_observed("A", "source_kitchen_power", True)
        self.assertGreater(probe.readings["A"]["source_kitchen_power", "consumption"], 0)
        probe.set_temperature_observed("A", "temperature", False)
        probe.step(600)
        self.assertIsNone(self.temperature(probe))
        self.assertGreater(probe.readings["A"]["source_kitchen_power", "consumption"], 0)

    def test_temperature_keeps_evolving_while_sensor_is_missing_and_reset_restores_baseline(self):
        probe = self.make_probe()
        probe.set_device_on("A", "source_oven", True)
        probe.step()
        probe.step(600)
        earlier = self.temperature(probe)
        probe.set_temperature_observed("A", "temperature", False)
        probe.step(600)
        self.assertIsNone(self.temperature(probe))
        probe.set_temperature_observed("A", "temperature", True)
        self.assertGreater(self.temperature(probe), earlier)
        probe.reset()
        self.assertEqual(self.temperature(probe), 20)
        self.assertEqual(probe.frames, {"A": [], "B": []})
        self.assertTrue(probe.power_states["A"]["source_oven"]["on"])
        probe.set_temperature_observed("A", "temperature", False)
        probe.reset()
        self.assertIsNone(self.temperature(probe))
        probe.set_temperature_observed("A", "temperature", True)
        self.assertEqual(self.temperature(probe), 20)

    def test_virtual_temperature_is_readonly_but_manual_probe_keeps_editable_values(self):
        probe = self.make_probe()
        with self.assertRaisesRegex(ValueError, "Temperature is simulated"):
            probe.set_reading("A", "temperature", "state", 99)
        manual = self.make_probe(simulate=False)
        manual.set_reading("A", "temperature", "state", 33.25)
        manual.step()
        manual.step(600)
        self.assertEqual(self.temperature(manual), 33.25)

    def test_failed_sample_cannot_advance_temperature_or_either_house_and_retry_matches_clean_probe(self):
        probe, reference = self.make_probe(), self.make_probe()
        for item in (probe, reference):
            item.set_device_on("A", "source_oven", True)
            item.step()
        before = deepcopy(probe.report())
        with patch("har.inspection.predict_vector", side_effect=ValueError("Inference failed")):
            with self.assertRaisesRegex(ValueError, "Inference failed"):
                probe.step(600)
        self.assertEqual(probe.report(), before)
        self.assertEqual(probe._thermal["A"].time_seconds, 0)
        self.assertEqual(probe._thermal["B"].time_seconds, 0)
        self.assertEqual(probe.step(600), reference.step(600))
        self.assertEqual(probe.readings, reference.readings)
        self.assertEqual(probe.frames, reference.frames)
        self.assertEqual(probe.vectors, reference.vectors)

    def test_valid_zero_baseline_is_observed_and_missing_range_limits_have_safe_defaults(self):
        zero = self.make_probe(baseline=0)
        self.assertEqual(self.temperature(zero), 0)
        self.assertTrue(zero.temperature_observed["A"]["temperature"])
        zero.step()
        self.assertEqual(zero.frames["A"][-1]["sensor_states"]["temperature"]["state"], [0])
        missing = self.make_probe(baseline=None, lower=None, upper=None)
        self.assertIsNone(self.temperature(missing))
        missing.set_temperature_observed("A", "temperature", True)
        self.assertEqual(self.temperature(missing), 20)
        missing.step()
        missing.step(600)
        self.assertTrue(math.isfinite(self.temperature(missing)))

    def test_virtual_heat_never_reads_personal_replays_or_mutates_global_temperature_caches(self):
        names = ("TEMP_RECENT", "TEMP_GREEN_UNTIL", "TEMP_BASELINE", "TEMP_CSV_BASELINE",
                 "TEMP_DEVICE_OFFSET", "TEMP_DEVICE_HEAT", "TEMP_SOURCE_MODE", "TEMP_LAST_DATETIME", "TEMP_SIM_MIN")
        with ExitStack() as stack:
            sentinels = {}
            for name in names:
                values = {"private-sensor-sentinel": 123}
                stack.enter_context(patch.object(sensor, name, values))
                sentinels[name] = deepcopy(values)
            replay = stack.enter_context(patch("sensor.get_replay_temperature", side_effect=AssertionError("No replay")))
            stack.enter_context(patch("requests.sessions.Session.request", side_effect=AssertionError("No network")))
            probe = self.make_probe()
            probe.set_device_on("A", "source_oven", True)
            probe.step()
            probe.step(600)
            replay.assert_not_called()
            self.assertGreater(self.temperature(probe), 20)
            for name in names:
                self.assertEqual(getattr(sensor, name), sentinels[name], name)


class ThermalSimulationBoundaryTests(unittest.TestCase):
    def test_virtual_seconds_match_the_manual_temperature_curve_in_simulated_minutes(self):
        device = Device("oven", 20, 0, "Oven", 1000, 1, 0, 1000)
        configured = Sensor("temperature", 0, 0, "Temperature", 0, 50, .1, 20,
                            associated_device="oven")
        direct, state = deepcopy(configured), {}
        virtual = ThermalSimulation([configured], [device])
        elapsed_seconds = 0
        for enabled, minutes in ((True, 10), (False, 120)):
            device.state = int(enabled)
            for _ in range(minutes):
                direct.state = sensor.compute_temperature(direct, 0, 1, active_devices=[device],
                                                          runtime_state=state, allow_replay=False)
            elapsed_seconds += 60 * minutes
            self.assertEqual(virtual.advance(elapsed_seconds)["temperature"], direct.state)
        self.assertEqual(configured.state, 20)

    def test_fahrenheit_category_is_rejected_instead_of_reporting_celsius_as_fahrenheit(self):
        from har.catalogue import default_catalogue

        catalogue = default_catalogue()
        catalogue["sensor_categories"]["Sensor_Temperature"]["unit"] = "°F"
        temperature = Sensor("temperature", 0, 0, "Temperature", 0, 100, .1, 68)
        with self.assertRaisesRegex(ValueError, "Celsius"):
            ThermalSimulation([temperature], [], catalogue=catalogue)
        self.assertEqual(temperature.state, 68)

    def test_nonfinite_or_missing_baseline_and_ranges_are_finite_without_overwriting_zero(self):
        device = Device("oven", 0, 0, "Oven", 1000, 1, 0, 1000)
        for baseline, minimum, maximum, expected in ((0, 0, 50, 0), (None, None, None, 20),
                (float("nan"), float("nan"), float("inf"), 20), (20, 15, 10, 15)):
            with self.subTest(baseline=baseline, lower=minimum, upper=maximum):
                temperature = Sensor("temperature", 0, 0, "Temperature", minimum, maximum, .1,
                                     baseline, associated_device="oven")
                simulation = ThermalSimulation([temperature], [device])
                self.assertEqual(simulation.advance(0)["temperature"], expected)
                self.assertTrue(math.isfinite(simulation.advance(600)["temperature"]))
