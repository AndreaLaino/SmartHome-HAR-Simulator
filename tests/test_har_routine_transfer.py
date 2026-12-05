"""Routine-generated models on an independent day and in a differently named house."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from har import storage
from har.catalogue import default_catalogue
from har.learning import evaluate_model, train_comparison
from har.routines import generate_session, generate_source_sessions
from models import Device, Fixture, Sensor


def source_house():
    return {"devices": [Device("oven", 80, 0, "Oven", 2000, 0, 0, 2000),
                        Fixture("chair", 160, 20, "Chair"),
                        Device("tv", 600, 0, "TV", 140, 0, 0, 140),
                        Device("washer", 300, 300, "Washing_Machine", 500, 0, 0, 500)],
            "sensors": [Sensor("pir_k", 0, 0, "PIR", 0, 1, 1, 0, direction=0),
                        Sensor("pir_l", 760, 0, "PIR", 0, 1, 1, 0, direction=180),
                        Sensor("m_oven", 80, 0, "Smart Meter", 0, 2500, 1, 0, associated_device="oven"),
                        Sensor("m_tv", 600, 0, "Smart Meter", 0, 200, 1, 0, associated_device="tv"),
                        Sensor("m_wash", 300, 300, "Smart Meter", 0, 600, 1, 0, associated_device="washer"),
                        Sensor("w_chair", 160, 20, "Weight", 0, 100, 1, 0, associated_device="chair")],
            "walls": [], "doors": [], "rooms": [],
            "har_config": {"house_id": "transfer-a", "house_label": "Transfer A", "model_id": None}}


def target_house():
    # Other names, positions and type spellings; never used for training.
    return {"devices": [Device("mw", 1000, 500, "Microwave", 900, 0, 0, 900),
                        Fixture("stool", 1050, 560, "Chair"),
                        Device("tele", 300, 900, "Television", 110, 0, 0, 110),
                        Device("wm", 900, 100, "Washing Machine", 450, 0, 0, 450)],
            "sensors": [Sensor("motion_kitchen", 1200, 520, "PIR", 0, 1, 1, 0, direction=180),
                        Sensor("motion_living", 300, 1050, "PIR", 0, 1, 1, 0, direction=270),
                        Sensor("p_mw", 1000, 500, "Smart Meter", 0, 1200, 1, 0, associated_device="mw"),
                        Sensor("p_tele", 300, 900, "Smart Meter", 0, 200, 1, 0, associated_device="tele"),
                        Sensor("p_wm", 900, 100, "Smart Meter", 0, 600, 1, 0, associated_device="wm"),
                        Sensor("w_stool", 1050, 560, "Weight", 0, 100, 1, 0, associated_device="stool")],
            "walls": [], "doors": [], "rooms": [],
            "har_config": {"house_id": "transfer-b", "house_label": "Transfer B", "model_id": None}}


def period(start, end, labels, mode, category=None, **extra):
    return {"start": start, "end": end, "labels": labels, "mode": mode, "category": category,
            "device_type": None, "cycle_minutes": 0, "time_policy": "flexible", **extra}


def day(name, shift, *, tv, cooking_pir, living_pir):
    """One person's day; shift moves the independent evaluation day away from the source habits."""
    def clock(hour, minute=0):
        return f"{hour + shift:02d}:{minute:02d}"

    return {"schema_version": 1, "name": name, "assumptions": [], "periods": [
        period(clock(7), clock(7, 25), ["cooking"], "use", "Device_Cooking",
               require_device_on=True, require_presence=True, presence_sensor=cooking_pir),
        period(clock(7, 30), clock(7, 50), ["eating"], "use", "Device_Seating", device_type="Chair"),
        period(clock(8, 30), clock(12), [], "outside"),
        period(clock(12), clock(12, 10), ["laundry"], "start_cycle", "Device_Cleaning", cycle_minutes=90),
        period(clock(14), clock(15, 30), ["relaxing"], "use", "Device_Entertainment", device_type=tv,
               require_device_on=True, require_presence=True, presence_sensor=living_pir),
    ]}


class RoutineTransferTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalogue = default_catalogue()
        cls.temporary = TemporaryDirectory()
        cls.data_dir = patch.object(storage, "DATA_DIR", Path(cls.temporary.name))
        cls.data_dir.start()
        source = day("Source weekday", 0, tv="TV", cooking_pir="pir_k", living_pir="pir_l")
        sessions = list(generate_source_sessions(source, source_house(), cls.catalogue, seed=42,
                                                 sample_seconds=60, metered_use=True))
        cls.model = train_comparison(sessions, "transfer-a", window_seconds=600, seed=42)

    @classmethod
    def tearDownClass(cls):
        cls.data_dir.stop()
        cls.temporary.cleanup()

    def reports(self, session):
        return {algorithm: evaluate_model(child, [session]) for algorithm, child in self.model["models"].items()}

    def test_appliance_running_with_nobody_home_is_not_cooking(self):
        probe = {"schema_version": 1, "name": "Unattended oven", "assumptions": [], "periods": [
            period("09:00", "09:05", [], "start_cycle", "Device_Cooking", device_type="Oven", cycle_minutes=65),
            period("09:05", "10:05", [], "outside")]}
        # Same layout under another identity: evaluation never reuses the source house.
        house = source_house()
        house["har_config"].update(house_id="transfer-a-probe", house_label="Transfer A probe")
        session = generate_session(probe, house, self.catalogue, seed=3, sample_seconds=60, partition="target")
        for algorithm, report in self.reports(session).items():
            # Labelled frames start at 09:00; skip the five minutes spent starting the oven.
            away = report["predictions"][5:]
            with self.subTest(algorithm=algorithm):
                self.assertGreater(len(away), 50)
                self.assertEqual(sum("cooking" in row["activities"] for row in away), 0)

    def test_independent_day_in_a_differently_named_house_is_recognized(self):
        target = day("Target weekend", 1, tv="Television", cooking_pir="motion_kitchen", living_pir="motion_living")
        session = generate_session(target, target_house(), self.catalogue, seed=7, sample_seconds=60,
                                   partition="target")
        self.assertEqual(self.model["cycle_types_by_activity"], {"laundry": ["washing_machine"]})
        for algorithm, report in self.reports(session).items():
            with self.subTest(algorithm=algorithm):
                # "Washing Machine" is observed as the same cycle appliance as "Washing_Machine".
                self.assertEqual(report["per_activity_coverage"]["laundry"], 1)
                self.assertGreater(report["coverage"], .9)
                for label in ("cooking", "eating", "laundry", "relaxing"):
                    self.assertGreater(report["per_activity"][label]["f1"], .5, label)
                self.assertGreater(report["macro_f1"], .7)


if __name__ == "__main__":
    unittest.main()
