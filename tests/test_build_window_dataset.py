"""Fixed-window semantic feature tables built from recorded independent days."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import csv
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from har.catalogue import default_catalogue
from scripts import output_folder
from scripts.build_window_dataset import CONTEXT_COLUMNS, build, feature_columns, main

KITCHEN = {"room_type": "Kitchen", "polygon": [[0, 0], [100, 0], [100, 100], [0, 100]]}
OFFICE = {"room_type": "Office", "polygon": [[200, 0], [300, 0], [300, 100], [200, 100]]}
BATHROOM = {"room_type": "Bathroom", "polygon": [[0, 200], [100, 200], [100, 300], [0, 300]]}


def home_a():
    devices = [{"name": "oven_1", "type": "Oven", "x": 50.0, "y": 50.0, "power": 2000.0, "max_consumption": 2000.0,
                "categories": ["Device_Cooking"]}]
    sensors = [{"name": "meter_7", "type": "Smart Meter", "x": 60.0, "y": 50.0, "min_val": 0.0, "max_val": 5000.0,
                "associated_device": "oven_1", "categories": ["Sensor_Power"]},
               {"name": "PIR_01", "type": "PIR", "x": 10.0, "y": 10.0, "min_val": 0.0, "max_val": 1.0,
                "categories": ["Sensor_Presence"]}]
    return devices, sensors


def home_b():
    # Different IDs and appliance; no PIR in the kitchen, but one in the office.
    devices = [{"name": "mw", "type": "Microwave", "x": 40.0, "y": 40.0, "power": 1000.0,
                "max_consumption": 1000.0, "categories": ["Device_Cooking"]}]
    sensors = [{"name": "plug_mw", "type": "Smart Meter", "x": 40.0, "y": 45.0, "min_val": 0.0, "max_val": 5000.0,
                "associated_device": "mw", "categories": ["Sensor_Power"]},
               {"name": "PIR_office", "type": "PIR", "x": 250.0, "y": 50.0, "min_val": 0.0, "max_val": 1.0,
                "categories": ["Sensor_Presence"]}]
    return devices, sensors


def day(session_id, house, layout, readings, *, index=0, generator=None, sample=30,
        created_at="2026-12-16T10:00:00+00:00"):
    """readings: one (labels, watts, presence) per sample, starting at midnight."""
    devices, sensors = layout
    meter, pir = sensors[0]["name"], sensors[1]["name"]
    frames = [{"time_seconds": float(step * sample), "clock_seconds": float(step * sample), "labels": labels,
               "rooms": [KITCHEN, OFFICE], "devices": devices, "sensors": sensors,
               "sensor_states": {meter: {"consumption": [] if watts is None else [watts]},
                                 pir: {"state": [] if presence is None else [presence]}}}
              for step, (labels, watts, presence) in enumerate(readings)]
    generator = generator if generator is not None else {
        "kind": "daily-routine", "seed": 1000 + index, "sample_seconds": sample, "plan": {"name": "Test routine"},
        "independent_days": {"version": 1, "seed": 42, "day_index": index, "count": 2, "day_seed": 1000 + index}}
    return {"schema_version": 1, "session_id": session_id, "simulation_session_id": f"sim-{session_id}",
            "house_id": f"id{house.replace('_', '')}", "house_label": house, "partition": "source",
            "created_at": created_at, "provenance": "scripted-synthetic",
            "catalogue": default_catalogue(), "generator": generator, "frames": frames}


A_DAY = [  # 30 s samples: windows [0, 60), [60, 120), [120, 180); the last sample is an incomplete window.
    ([], 0.0, 0.0), ([], 0.0, 1.0),
    (["cooking"], 1000.0, 1.0), (["cooking"], 2000.0, 1.0),
    (["cooking"], 50.0, 1.0), (None, None, None),
    (None, 0.0, 0.0),
]
B_DAY = [
    ([], 0.0, 0.0), ([], 0.0, 0.0),
    (["cooking"], 1000.0, 0.0), (["cooking"], 1000.0, 0.0),
    (None, 0.0, None), (None, 0.0, None),
    (None, 0.0, 0.0),
]


def read_rows(path):
    with path.open(newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


class BuildWindowDatasetTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.archive = self.root / "sessions"
        self.output = self.root / "windows"
        self.write(day("a1", "Home_A", home_a(), A_DAY))
        self.write(day("b1", "Home_B", home_b(), B_DAY))
        # A source batch from the old generator is not an independent day and is ignored.
        self.write(day("a-old", "Home_A", home_a(), A_DAY,
                       generator={"kind": "daily-routine", "seed": 7, "sample_seconds": 30, "plan": {"name": "x"}}))

    def write(self, session):
        folder = self.archive / f"{session['house_label']}--{session['house_id']}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{session['session_id']}.json").write_text(json.dumps(session), encoding="utf-8")

    def rows(self, name="windows_semantic.csv"):
        return {(row["house"], int(row["window"])): row for row in read_rows(self.output / name)}

    def test_columns_are_fixed_by_the_dictionary_and_identical_for_both_houses(self):
        metadata = build(self.archive, self.output)
        with (self.output / "windows_semantic.csv").open(encoding="utf-8") as file:
            header = next(csv.reader(file))
        columns = feature_columns(default_catalogue())
        self.assertEqual(metadata["feature_columns"], columns)
        self.assertEqual(header[-len(columns) - len(CONTEXT_COLUMNS):], [*columns, *CONTEXT_COLUMNS])
        self.assertEqual(metadata["context_columns"], list(CONTEXT_COLUMNS))
        self.assertFalse(set(CONTEXT_COLUMNS) & set(columns))
        self.assertFalse(any(name in column for column in columns
                             for name in ("meter_7", "PIR_01", "plug_mw", "oven", "Microwave")))
        self.assertEqual(sorted({row["session_id"] for row in self.rows().values()}), ["a1", "b1"])
        self.assertTrue(all(column.count("__") == 2 for column in columns))
        self.assertEqual(metadata["houses"]["Home_A"]["object_groups"], {"Device_Cooking__Sensor_Power": ["meter_7"]})
        self.assertEqual(metadata["houses"]["Home_B"]["room_groups"],
                         {"kitchen__Sensor_Power": ["plug_mw"], "office__Sensor_Presence": ["PIR_office"]})

    def test_missing_sensor_differs_from_a_sensor_that_detects_nothing(self):
        build(self.archive, self.output)
        rows = self.rows()
        a, b = rows[("Home_A", 1)], rows[("Home_B", 1)]
        # Home_B has no kitchen PIR: unavailable. Home_A has one that reads 0 in window 2.
        self.assertEqual((b["kitchen__Sensor_Presence__available"], b["kitchen__Sensor_Presence__observed"]),
                         ("0", "0"))
        quiet = rows[("Home_B", 0)]
        self.assertEqual((quiet["office__Sensor_Presence__available"], quiet["office__Sensor_Presence__observed"],
                          quiet["office__Sensor_Presence__active_fraction"]), ("1", "1", "0"))
        self.assertEqual(a["kitchen__Sensor_Presence__available"], "1")
        # An installed sensor without readings is available but not observed.
        missing = rows[("Home_B", 2)]
        self.assertEqual((missing["office__Sensor_Presence__available"],
                          missing["office__Sensor_Presence__observed"]), ("1", "0"))
        self.assertEqual(rows[("Home_A", 2)]["kitchen__Sensor_Presence__observed"], "0.5")

    def test_power_is_normalized_to_rated_power_with_an_on_threshold(self):
        build(self.archive, self.output)
        rows = self.rows()
        a, b = rows[("Home_A", 1)], rows[("Home_B", 1)]
        cooking = "Device_Cooking__Sensor_Power__"
        self.assertEqual((a[f"{cooking}power_norm_mean"], a[f"{cooking}power_norm_max"], a[f"{cooking}on_fraction"]),
                         ("0.75", "1", "1"))
        self.assertEqual((b[f"{cooking}power_norm_mean"], b[f"{cooking}on_fraction"]), ("1", "1"))
        # The same meters in the room view.
        self.assertEqual((a["kitchen__Sensor_Power__power_norm_mean"], b["kitchen__Sensor_Power__on_fraction"]),
                         ("0.75", "1"))
        # 50 W of a 2000 W oven is below 5% of rated power: off, but still measured.
        tail = rows[("Home_A", 2)]
        self.assertEqual((tail[f"{cooking}on_fraction"], tail[f"{cooking}observed"],
                          tail[f"{cooking}power_norm_mean"]), ("0", "0.5", "0.025"))
        self.assertEqual(rows[("Home_A", 0)]["Device_Computer__Sensor_Power__available"], "0")

    def test_labels_use_the_window_majority_and_unknown_stays_empty(self):
        build(self.archive, self.output)
        rows = self.rows()
        self.assertEqual([rows[("Home_A", window)]["activity"] for window in range(3)],
                         ["no_activity", "cooking", "cooking"])
        self.assertEqual(rows[("Home_A", 2)]["activity_purity"], "0.5")  # tie: the earlier label wins
        self.assertEqual(rows[("Home_B", 2)]["activity"], "")
        self.assertNotIn(("Home_A", 3), rows)  # incomplete last window dropped
        self.assertEqual((rows[("Home_A", 1)]["window_start"], rows[("Home_A", 1)]["day"],
                          rows[("Home_A", 1)]["day_seed"]), ("00:01:00", "1", "1000"))

    def test_activations_are_counted_across_window_boundaries(self):
        build(self.archive, self.output)
        rows = self.rows()
        self.assertEqual(rows[("Home_A", 0)]["kitchen__Sensor_Presence__onsets"], "1")
        self.assertEqual(rows[("Home_A", 1)]["kitchen__Sensor_Presence__onsets"], "0")  # still active
        self.assertEqual([rows[("Home_A", window)]["Device_Cooking__Sensor_Power__onsets"] for window in range(3)],
                         ["0", "1", "0"])

    def test_shares_cover_the_whole_window_and_missing_readings_are_not_active(self):
        build(self.archive, self.output)
        rows = self.rows()
        # One active sample and one without a reading: active for half of the window.
        tail = rows[("Home_A", 2)]
        self.assertEqual((tail["kitchen__Sensor_Presence__observed"],
                          tail["kitchen__Sensor_Presence__active_fraction"]), ("0.5", "0.5"))
        self.assertEqual(rows[("Home_A", 0)]["kitchen__Sensor_Presence__active_fraction"], "0.5")

    def test_house_presence_reports_windows_in_which_no_sensor_detects_anyone(self):
        build(self.archive, self.output)
        rows = self.rows()
        self.assertEqual([rows[("Home_A", window)]["house__Sensor_Presence__none_fraction"] for window in range(3)],
                         ["0.5", "0", "0"])
        # Readings missing in both samples: not counted as "nobody".
        self.assertEqual([rows[("Home_B", window)]["house__Sensor_Presence__none_fraction"] for window in range(3)],
                         ["1", "1", "0"])
        self.assertEqual(rows[("Home_B", 0)]["house__Sensor_Presence__available"], "1")

    def test_time_and_synthetic_weekday_are_context_columns(self):
        self.write(day("a-thu", "Home_A", home_a(), A_DAY, index=3))
        build(self.archive, self.output)
        rows = {(row["session_id"], int(row["window"])): row for row in read_rows(self.output / "windows_semantic.csv")}
        first = rows[("a1", 0)]  # midnight of day 1, a Monday
        self.assertEqual([first[column] for column in CONTEXT_COLUMNS], ["0", "1", "0", "1"])
        self.assertEqual((rows[("a1", 1)]["time_sin"], rows[("a1", 1)]["time_cos"]), ("0.004", "1"))
        thursday = rows[("a-thu", 0)]  # day 4
        self.assertEqual((thursday["weekday_sin"], thursday["weekday_cos"]), ("0.434", "-0.901"))

    def test_raw_id_table_leaves_sensors_of_other_houses_empty(self):
        build(self.archive, self.output)
        rows = self.rows("windows_raw_ids.csv")
        a, b = rows[("Home_A", 1)], rows[("Home_B", 1)]
        self.assertEqual((a["meter_7__mean"], a["meter_7__max"]), ("1500", "2000"))
        self.assertEqual((a["plug_mw__mean"], b["meter_7__mean"]), ("", ""))
        self.assertEqual(b["plug_mw__mean"], "1000")
        self.assertNotIn("Device_Cooking__on_fraction", a)

    def test_house_selection_duplicates_and_dictionary_changes(self):
        metadata = build(self.archive, self.output, houses=["home_b"])
        self.assertEqual([item["house"] for item in metadata["sessions"]], ["Home_B"])
        duplicate = day("a2", "Home_A", home_a(), A_DAY)
        duplicate["simulation_session_id"] = "sim-a1"
        self.write(duplicate)
        with self.assertRaisesRegex(ValueError, "Duplicated simulation"):
            build(self.archive, self.root / "other")
        (self.archive / "Home_A--idHomeA" / "a2.json").unlink()
        changed = day("a3", "Home_A", home_a(), A_DAY, index=1)
        del changed["catalogue"]["device_categories"]["Device_Toilet"]
        changed["catalogue"]["device_types"] = {name: [category for category in categories if category != "Device_Toilet"]
                                                for name, categories in changed["catalogue"]["device_types"].items()}
        self.write(changed)
        with self.assertRaisesRegex(ValueError, "different category dictionary"):
            build(self.archive, self.root / "third")
        self.assertFalse((self.root / "third").exists())

    def test_objects_of_one_room_and_rooms_of_one_category_have_separate_columns(self):
        devices = [{"name": "wc", "type": "Toilet", "x": 20.0, "y": 250.0, "object_kind": "fixture",
                    "categories": ["Device_Toilet"]},
                   {"name": "shower", "type": "Shower", "x": 80.0, "y": 250.0, "object_kind": "fixture",
                    "categories": ["Device_WaterFixture"]},
                   {"name": "dishwasher", "type": "Dishwasher", "x": 50.0, "y": 50.0, "power": 1800.0,
                    "max_consumption": 1800.0, "categories": ["Device_Cleaning"]},
                   {"name": "washer", "type": "Washing_Machine", "x": 50.0, "y": 280.0, "power": 500.0,
                    "max_consumption": 500.0, "categories": ["Device_Cleaning"]}]
        sensors = [{"name": f"{name}_{kind}", "type": kind, "x": 0.0, "y": 0.0, "min_val": 0.0,
                    "max_val": 5000.0 if kind == "Smart Meter" else 1.0, "associated_device": name,
                    "categories": ["Sensor_Power" if kind == "Smart Meter" else "Sensor_Weight"]}
                   for name, kind in (("wc", "Weight"), ("shower", "Weight"), ("dishwasher", "Smart Meter"),
                                      ("washer", "Smart Meter"))]
        # Window 0: toilet and dishwasher; window 1: shower and washing machine.
        samples = [(1.0, 0.0, 1800.0, 0.0)] * 2 + [(0.0, 1.0, 0.0, 500.0)] * 2
        frames = [{"time_seconds": 30.0 * step, "clock_seconds": 30.0 * step, "labels": [],
                   "rooms": [KITCHEN, BATHROOM], "devices": devices, "sensors": sensors,
                   "sensor_states": {"wc_Weight": {"state": [wc]}, "shower_Weight": {"state": [shower]},
                                     "dishwasher_Smart Meter": {"consumption": [dish]},
                                     "washer_Smart Meter": {"consumption": [washer]}}}
                  for step, (wc, shower, dish, washer) in enumerate([*samples, samples[-1]])]
        session = day("c1", "Home_C", home_a(), A_DAY)
        session["frames"] = frames
        self.write(session)
        metadata = build(self.archive, self.output, houses=["Home_C"])
        rows = self.rows()
        columns = ("Device_Toilet__Sensor_Weight__active_fraction", "Device_WaterFixture__Sensor_Weight__active_fraction",
                   "kitchen__Sensor_Power__on_fraction", "bathroom__Sensor_Power__on_fraction",
                   "Device_Cleaning__Sensor_Power__on_fraction", "bathroom__Sensor_Weight__active_fraction")
        self.assertEqual([rows[("Home_C", 0)][column] for column in columns], ["1", "0", "1", "0", "1", "1"])
        self.assertEqual([rows[("Home_C", 1)][column] for column in columns], ["0", "1", "0", "1", "1", "1"])
        groups = metadata["houses"]["Home_C"]
        self.assertEqual(groups["object_groups"]["Device_Cleaning__Sensor_Power"],
                         ["dishwasher_Smart Meter", "washer_Smart Meter"])
        self.assertEqual(groups["room_groups"]["bathroom__Sensor_Weight"], ["shower_Weight", "wc_Weight"])

    def test_door_open_after_a_cycle_tells_loading_from_unloading(self):
        from scripts.run_har_experiments import masked_columns

        devices = [{"name": "washer", "type": "Washing_Machine", "x": 50.0, "y": 50.0, "power": 500.0,
                    "max_consumption": 500.0, "categories": ["Device_Cleaning"]},
                   {"name": "oven", "type": "Oven", "x": 20.0, "y": 20.0, "power": 2000.0,
                    "max_consumption": 2000.0, "categories": ["Device_Cooking"]}]
        sensors = [{"name": "washer_meter", "type": "Smart Meter", "x": 0.0, "y": 0.0, "min_val": 0.0,
                    "max_val": 5000.0, "associated_device": "washer", "categories": ["Sensor_Power"]},
                   {"name": "washer_door", "type": "Switch", "x": 0.0, "y": 0.0, "min_val": 0.0, "max_val": 1.0,
                    "associated_device": "washer", "categories": ["Sensor_Contact"]},
                   # A meter without a linked contact has no run-since-door-closed memory.
                   {"name": "oven_meter", "type": "Smart Meter", "x": 0.0, "y": 0.0, "min_val": 0.0,
                    "max_val": 5000.0, "associated_device": "oven", "categories": ["Sensor_Power"]}]
        # Two 30 s samples per 60 s window: (door, watts) per window.
        plan = [(0, 0.0), (1, 0.0), (0, 0.0), (0, 500.0), (1, 0.0), (0, 0.0)]
        samples = [sample for sample in plan for _ in range(2)] + [plan[-1]]
        frames = [{"time_seconds": 30.0 * step, "clock_seconds": 30.0 * step, "labels": [],
                   "rooms": [KITCHEN], "devices": devices, "sensors": sensors,
                   "sensor_states": {"washer_meter": {"consumption": [watts]}, "washer_door": {"state": [door]},
                                     "oven_meter": {"consumption": [0.0]}}}
                  for step, (door, watts) in enumerate(samples)]
        session = day("d1", "Home_D", home_a(), A_DAY)
        session["frames"] = frames
        self.write(session)
        metadata = build(self.archive, self.output, houses=["Home_D"])
        rows = self.rows()
        prefix = "Device_Cleaning__Sensor_Power__door_open_after_cycle_"
        values = [(rows[("Home_D", window)][f"{prefix}observed"], rows[("Home_D", window)][f"{prefix}fraction"])
                  for window in range(6)]
        # Closed: known and 0. Open before any observed closing: unknown. Loading after a closing: 0.
        # Running with the door closed: 0. Open after the cycle (unloading): 1. Closed again: 0.
        self.assertEqual(values, [("1", "0"), ("0", "0"), ("1", "0"), ("1", "0"), ("1", "1"), ("1", "0")])
        self.assertTrue(all(rows[("Home_D", window)][f"{prefix}available"] == "1" for window in range(6)))
        self.assertTrue(all(rows[("Home_D", window)]["Device_Cooking__Sensor_Power__door_open_after_cycle_available"]
                            == "0" for window in range(6)))
        raw = self.rows("windows_raw_ids.csv")
        self.assertEqual([raw[("Home_D", window)]["washer_meter__door_open_after_cycle_fraction"] for window in range(6)],
                         ["0", "0", "0", "0", "1", "0"])
        self.assertNotIn("oven_meter__door_open_after_cycle_fraction", raw[("Home_D", 0)])
        self.assertEqual(metadata["houses"]["Home_D"]["door_cycle_groups"],
                         {"Device_Cleaning__Sensor_Power__door_open_after_cycle": ["washer_door", "washer_meter"]})
        # The memory needs the meter, so removing meters (E4) removes it too.
        self.assertTrue({f"{prefix}{key}" for key in ("available", "observed", "fraction")}
                        <= set(masked_columns(metadata["feature_columns"], "power")))
        self.assertIn("door_open_after_cycle_fraction", (self.output / "features.md").read_text(encoding="utf-8"))

    def test_door_signal_uses_each_device_own_door_and_missing_readings_make_it_unknown(self):
        devices = [{"name": name, "type": kind, "x": 50.0, "y": 50.0, "power": watts, "max_consumption": watts,
                    "categories": ["Device_Cleaning"]}
                   for name, kind, watts in (("washer", "Washing_Machine", 500.0), ("dish", "Dishwasher", 1800.0))]
        sensors = [sensor for name in ("washer", "dish") for sensor in (
            {"name": f"{name}_meter", "type": "Smart Meter", "x": 0.0, "y": 0.0, "min_val": 0.0, "max_val": 5000.0,
             "associated_device": name, "categories": ["Sensor_Power"]},
            {"name": f"{name}_door", "type": "Switch", "x": 0.0, "y": 0.0, "min_val": 0.0, "max_val": 1.0,
             "associated_device": name, "categories": ["Sensor_Contact"]})]
        # (washer door, washer watts, dishwasher door, dishwasher watts) per 60 s window; None is missing.
        plan = [(0, 500.0, 1, 0.0), (0, 0.0, 0, 0.0), (0, 0.0, 1, 0.0),  # washer ran; dishwasher loaded
                (1, 0.0, 0, 0.0),                                           # washer unloaded
                (None, 0.0, 0, 0.0), (1, 0.0, 0, 0.0),                      # closing not observed, opened again
                (0, 0.0, 0, 0.0), (0, None, 0, 0.0), (1, 0.0, 0, 0.0)]       # meter missing, then opened
        samples = [sample for sample in plan for _ in range(2)] + [plan[-1]]

        def reading(value, key="state"):
            return {key: [] if value is None else [value]}

        frames = [{"time_seconds": 30.0 * step, "clock_seconds": 30.0 * step, "labels": [],
                   "rooms": [KITCHEN], "devices": devices, "sensors": sensors,
                   "sensor_states": {"washer_door": reading(wd), "washer_meter": reading(ww, "consumption"),
                                     "dish_door": reading(dd), "dish_meter": reading(dw, "consumption")}}
                  for step, (wd, ww, dd, dw) in enumerate(samples)]
        session = day("e1", "Home_E", home_a(), A_DAY)
        session["frames"] = frames
        self.write(session)
        build(self.archive, self.output, houses=["Home_E"])
        rows, raw = self.rows(), self.rows("windows_raw_ids.csv")
        prefix = "Device_Cleaning__Sensor_Power__door_open_after_cycle_"
        self.assertEqual([(rows[("Home_E", window)][f"{prefix}observed"], rows[("Home_E", window)][f"{prefix}fraction"])
                          for window in range(9)],
                         [("0", "0"), ("1", "0"), ("1", "0"), ("1", "1"), ("0", "0"), ("0", "0"),
                          ("1", "0"), ("1", "0"), ("0", "0")])
        self.assertEqual([(raw[("Home_E", window)]["washer_meter__door_open_after_cycle_observed"],
                           raw[("Home_E", window)]["washer_meter__door_open_after_cycle_fraction"])
                          for window in range(9)],
                         [("1", "0"), ("1", "0"), ("1", "0"), ("1", "1"), ("0", "0"), ("0", "0"),
                          ("1", "0"), ("1", "0"), ("0", "0")])
        self.assertEqual(raw[("Home_E", 2)]["dish_meter__door_open_after_cycle_fraction"], "0")

    def test_door_open_after_presence_tells_leaving_from_entering(self):
        from scripts.run_har_experiments import masked_columns

        devices = [{"name": "entrance", "type": "Front Door", "x": 50.0, "y": 90.0, "object_kind": "fixture",
                    "categories": ["Device_Entrance"]}]
        sensors = [{"name": "door_contact", "type": "Switch", "x": 0.0, "y": 0.0, "min_val": 0.0, "max_val": 1.0,
                    "associated_device": "entrance", "categories": ["Sensor_Contact"]},
                   {"name": "hall_pir", "type": "PIR", "x": 10.0, "y": 10.0, "min_val": 0.0, "max_val": 1.0,
                    "categories": ["Sensor_Presence"]}]
        # (door, presence) per 60 s window; the PIR also sees the person at the open door.
        plan = [(0, 1), (1, 1), (0, 0), (0, None),  # inside, leaving, outside, presence reading missing
                (1, 1), (0, 1),                     # entering after the missing reading: unknown
                (1, 1), (0, 0), (1, 1)]             # leaving again, outside, entering
        samples = [sample for sample in plan for _ in range(2)] + [plan[-1]]
        frames = [{"time_seconds": 30.0 * step, "clock_seconds": 30.0 * step, "labels": [],
                   "rooms": [KITCHEN], "devices": devices, "sensors": sensors,
                   "sensor_states": {"door_contact": {"state": [door]},
                                     "hall_pir": {"state": [] if pir is None else [pir]}}}
                  for step, (door, pir) in enumerate(samples)]
        session = day("f1", "Home_F", home_a(), A_DAY)
        session["frames"] = frames
        self.write(session)
        metadata = build(self.archive, self.output, houses=["Home_F"])
        rows, raw = self.rows(), self.rows("windows_raw_ids.csv")
        prefix = "Device_Entrance__Sensor_Presence__door_open_after_presence_"
        expected = [("1", "0"), ("1", "1"), ("1", "0"), ("1", "0"), ("0", "0"), ("1", "0"),
                    ("1", "1"), ("1", "0"), ("1", "0")]
        self.assertEqual([(rows[("Home_F", window)][f"{prefix}observed"], rows[("Home_F", window)][f"{prefix}fraction"])
                          for window in range(9)], expected)
        self.assertEqual([(raw[("Home_F", window)]["door_contact__door_open_after_presence_observed"],
                           raw[("Home_F", window)]["door_contact__door_open_after_presence_fraction"])
                          for window in range(9)], expected)
        self.assertEqual(rows[("Home_F", 0)][f"{prefix}available"], "1")
        self.assertEqual(metadata["houses"]["Home_F"]["door_presence_groups"],
                         {"Device_Entrance__Sensor_Presence__door_open_after_presence": ["door_contact", "hall_pir"]})
        # The memory needs presence sensors, so removing them (E4) removes it too.
        self.assertTrue({f"{prefix}{key}" for key in ("available", "observed", "fraction")}
                        <= set(masked_columns(metadata["feature_columns"], "presence")))
        self.assertIn("door_open_after_presence_fraction", (self.output / "features.md").read_text(encoding="utf-8"))

    def test_days_recorded_before_a_later_built_in_category_share_the_columns(self):
        old = day("a2", "Home_A", home_a(), A_DAY, index=1)
        del old["catalogue"]["device_categories"]["Device_Entrance"]
        del old["catalogue"]["device_types"]["Front Door"]
        self.write(old)
        metadata = build(self.archive, self.output, houses=["Home_A"])
        self.assertEqual(sorted(item["session_id"] for item in metadata["sessions"]), ["a1", "a2"])
        self.assertIn("Device_Entrance__Sensor_Contact__available", metadata["feature_columns"])
        stored = json.loads((self.archive / "Home_A--idHomeA" / "a2.json").read_text(encoding="utf-8"))
        self.assertNotIn("Device_Entrance", stored["catalogue"]["device_categories"])

    def test_only_the_latest_generation_of_each_house_is_used(self):
        newer = {"kind": "daily-routine", "seed": 9, "sample_seconds": 30, "plan": {"name": "Test routine"},
                 "independent_days": {"version": 2, "seed": 42, "day_index": 0, "count": 1, "day_seed": 9,
                                      "duration_jitter_max_minutes": 5}}
        self.write(day("a-new", "Home_A", home_a(), A_DAY, generator=newer, created_at="2026-12-17T10:00:00+00:00"))
        metadata = build(self.archive, self.output)
        self.assertEqual(sorted(item["session_id"] for item in metadata["sessions"]), ["a-new", "b1"])
        self.assertEqual([(item["house"], item["days"]) for item in metadata["ignored_generations"]], [("Home_A", 1)])
        self.assertEqual(metadata["ignored_generations"][0]["settings"]["version"], 1)
        # The same settings generated twice would repeat day numbers.
        twice = day("a-new-again", "Home_A", home_a(), A_DAY, generator=deepcopy(newer),
                    created_at="2026-12-17T11:00:00+00:00")
        self.write(twice)
        with self.assertRaisesRegex(ValueError, "day 1 more than once"):
            build(self.archive, self.root / "other")
        # The same settings in a house given a new identity: a new generation, which replaces the old one.
        renamed = day("a-renamed", "Home_A", home_a(), A_DAY, generator=deepcopy(newer),
                      created_at="2026-12-17T12:00:00+00:00")
        renamed["house_id"] = "new-identity"
        self.write(renamed)
        metadata = build(self.archive, self.root / "renamed")
        self.assertEqual(sorted(item["session_id"] for item in metadata["sessions"]), ["a-renamed", "b1"])
        self.assertEqual(len(metadata["ignored_generations"]), 2)

    def test_more_days_with_the_same_settings_join_the_generation(self):
        # Asking for 3 days after 2 reuses the saved days and saves only the new one, with count 3.
        added = day("a2", "Home_A", home_a(), A_DAY, index=1, created_at="2026-12-16T11:00:00+00:00")
        added["generator"]["independent_days"]["count"] = 3
        self.write(added)
        metadata = build(self.archive, self.output)
        self.assertEqual([(item["house"], item["day"]) for item in metadata["sessions"]],
                         [("Home_A", 1), ("Home_A", 2), ("Home_B", 1)])
        self.assertEqual(metadata["ignored_generations"], [])
        # Days sampled at another interval are another generation, here the most recent one.
        faster = day("a-15s", "Home_A", home_a(), A_DAY, sample=15, created_at="2026-12-16T12:00:00+00:00")
        self.write(faster)
        metadata = build(self.archive, self.root / "faster")
        self.assertEqual(sorted(item["session_id"] for item in metadata["sessions"]), ["a-15s", "b1"])
        self.assertEqual([(item["house"], item["days"], item["settings"]["sample_seconds"])
                          for item in metadata["ignored_generations"]], [("Home_A", 2, 30)])

    def test_a_renamed_routine_keeps_reused_days_in_the_generation(self):
        # The generator reuses identical days under a renamed routine; the dataset must use them all.
        routine = {"schema_version": 1, "name": "Weekday", "assumptions": [], "periods": [
            {"start": "00:00", "end": "00:02", "labels": ["cooking"], "mode": "use", "category": "Device_Cooking"}]}
        for session_id, index, name in (("r1", 0, "Weekday"), ("r2", 1, "Weekday"), ("r3", 2, "Renamed")):
            session = day(session_id, "Home_R", home_a(), A_DAY, index=index)
            session["generator"]["independent_days"]["original_plan"] = {
                **routine, "name": name, "assumptions": [] if name == "Weekday" else ["Edited text."]}
            self.write(session)
        metadata = build(self.archive, self.output, houses=["Home_R"])
        self.assertEqual(sorted(item["session_id"] for item in metadata["sessions"]), ["r1", "r2", "r3"])
        self.assertEqual(metadata["ignored_generations"], [])
        # A different timetable is still another generation.
        changed = day("r4", "Home_R", home_a(), A_DAY, index=0, created_at="2026-12-17T10:00:00+00:00")
        changed["generator"]["independent_days"]["original_plan"] = {
            **routine, "periods": [{**routine["periods"][0], "end": "00:03"}]}
        self.write(changed)
        metadata = build(self.archive, self.root / "changed", houses=["Home_R"])
        self.assertEqual([item["session_id"] for item in metadata["sessions"]], ["r4"])

    def test_features_file_describes_columns_and_sensors(self):
        build(self.archive, self.output)
        text = (self.output / "features.md").read_text(encoding="utf-8")
        self.assertIn("| Device_Cooking__Sensor_Power | meter_7 | plug_mw |", text)
        self.assertIn("| kitchen__Sensor_Power | meter_7 | plug_mw |", text)
        self.assertIn("| office__Sensor_Presence | - | PIR_office |", text)
        for column in ("house__Sensor_Presence__none_fraction", "time_cos", "weekday_sin", "`onsets`", "`<input>_time`"):
            self.assertIn(column, text)

    def test_existing_output_is_kept_unless_forced(self):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(main(["--archive", str(self.archive), "-o", str(self.output)]), 0)
        self.assertIn("Home_A: 1 days, windows: cooking 2, no_activity 1", output.getvalue())
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["--archive", str(self.archive), "-o", str(self.output)])
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--archive", str(self.archive), "-o", str(self.output), "--force",
                                   "--house", "Home_B"]), 0)
        metadata = json.loads((self.output / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(list(metadata["windows"]), ["Home_B"])
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--archive", str(self.archive), "--house", "Nowhere",
                                   "-o", str(self.root / "none")]), 1)

    def test_force_replaces_only_an_earlier_dataset_and_puts_it_back_on_failure(self):
        other = self.root / "notes"
        other.mkdir()
        (other / "notes.txt").write_text("keep me", encoding="utf-8")
        with self.assertRaisesRegex(FileExistsError, "is not a window dataset"):
            build(self.archive, other, replace=True)
        self.assertEqual([path.name for path in other.iterdir()], ["notes.txt"])
        build(self.archive, self.output)
        before = (self.output / "windows_semantic.csv").read_text(encoding="utf-8")
        replace = os.replace

        def fail_for_new_folder(source, target):
            if Path(source).is_dir() and Path(source).name.endswith(".tmp"):
                raise OSError("rename failed")
            return replace(source, target)

        with mock.patch.object(output_folder.os, "replace", side_effect=fail_for_new_folder), \
                self.assertRaisesRegex(OSError, "rename failed"):
            build(self.archive, self.output, houses=["Home_B"], replace=True)
        self.assertEqual((self.output / "windows_semantic.csv").read_text(encoding="utf-8"), before)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["notes", "sessions", "windows"])
        # Files the script did not write keep an earlier dataset from being replaced.
        (self.output / "notes.txt").write_text("keep me", encoding="utf-8")
        with self.assertRaisesRegex(FileExistsError, "holding only its own files"):
            build(self.archive, self.output, houses=["Home_B"], replace=True)
        (self.output / "notes.txt").unlink()
        neighbour = self.root / ".windows.previous"
        neighbour.mkdir()
        (neighbour / "data.txt").write_text("keep me", encoding="utf-8")
        build(self.archive, self.output, houses=["Home_B"], replace=True)
        self.assertEqual({row["house"] for row in read_rows(self.output / "windows_semantic.csv")}, {"Home_B"})
        self.assertEqual((neighbour / "data.txt").read_text(encoding="utf-8"), "keep me")
        # Generic keys in metadata.json do not make a window dataset.
        fake = self.root / "fake"
        fake.mkdir()
        (fake / "metadata.json").write_text(json.dumps({"files": {"windows_semantic.csv": "x"}}), encoding="utf-8")
        with self.assertRaisesRegex(FileExistsError, "is not a window dataset"):
            build(self.archive, fake, replace=True)

    def test_days_generated_after_editing_the_house_are_a_new_generation(self):
        # Same routine settings and day numbers, but the oven was rated 2300 W instead of 2000 W.
        devices, sensors = home_a()
        devices = [{**devices[0], "power": 2300.0, "max_consumption": 2300.0}]
        self.write(day("a-edited", "Home_A", (devices, sensors), A_DAY, created_at="2026-12-16T12:00:00+00:00"))
        metadata = build(self.archive, self.output)
        self.assertEqual(sorted(item["session_id"] for item in metadata["sessions"]), ["a-edited", "b1"])
        self.assertEqual([(item["house"], item["days"]) for item in metadata["ignored_generations"]], [("Home_A", 1)])

    def test_days_generated_with_other_starting_temperatures_are_a_new_generation(self):
        warmer = day("a-warmer", "Home_A", home_a(), A_DAY, created_at="2026-12-16T12:00:00+00:00")
        warmer["generator"]["temperature_simulation"] = {"version": 1, "baselines": {"t1": 25.0}}
        self.write(warmer)
        metadata = build(self.archive, self.output)
        self.assertEqual(sorted(item["session_id"] for item in metadata["sessions"]), ["a-warmer", "b1"])

    def test_force_does_not_take_a_folder_with_a_dataset_file_name_for_that_file(self):
        build(self.archive, self.output)
        (self.output / "features.md").unlink()
        (self.output / "features.md").mkdir()
        (self.output / "features.md" / "letter.txt").write_text("keep me", encoding="utf-8")
        with self.assertRaisesRegex(FileExistsError, "holding only its own files"):
            build(self.archive, self.output, replace=True)
        self.assertEqual((self.output / "features.md" / "letter.txt").read_text(encoding="utf-8"), "keep me")


if __name__ == "__main__":
    unittest.main()
