"""Fixed-window semantic feature tables built from recorded independent days."""

from contextlib import redirect_stderr, redirect_stdout
import csv
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from har.catalogue import default_catalogue
from scripts.build_window_dataset import build, feature_columns, main

KITCHEN = {"room_type": "Kitchen", "polygon": [[0, 0], [100, 0], [100, 100], [0, 100]]}
OFFICE = {"room_type": "Office", "polygon": [[200, 0], [300, 0], [300, 100], [200, 100]]}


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


def day(session_id, house, layout, readings, *, index=0, generator=None, sample=30):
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
            "created_at": "2026-12-16T10:00:00+00:00", "provenance": "scripted-synthetic",
            "catalogue": default_catalogue(), "generator": generator, "frames": frames}


A_DAY = [  # 30 s samples: windows [0, 60), [60, 120), [120, 180); the last sample is an incomplete window.
    ([], 0.0, 0.0), ([], 0.0, 1.0),
    (["cooking"], 1000.0, 1.0), (["cooking"], 2000.0, 1.0),
    (["cooking"], 50.0, 0.0), (None, None, None),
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
        self.assertEqual(header[-len(columns):], columns)
        self.assertFalse(any(name in column for column in columns
                             for name in ("meter_7", "PIR_01", "plug_mw", "oven", "Microwave")))
        self.assertEqual(sorted({row["session_id"] for row in self.rows().values()}), ["a1", "b1"])
        self.assertEqual(metadata["houses"]["Home_A"]["device_categories"], {"Device_Cooking": ["meter_7"]})
        self.assertEqual(metadata["houses"]["Home_B"]["room_sensor_groups"], {"office__Sensor_Presence": ["PIR_office"]})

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
        self.assertEqual((a["Device_Cooking__power_norm_mean"], a["Device_Cooking__power_norm_max"],
                          a["Device_Cooking__on_fraction"]), ("0.75", "1", "1"))
        self.assertEqual((b["Device_Cooking__power_norm_mean"], b["Device_Cooking__on_fraction"]), ("1", "1"))
        # 50 W of a 2000 W oven is below 5% of rated power: off, but still measured.
        tail = rows[("Home_A", 2)]
        self.assertEqual((tail["Device_Cooking__on_fraction"], tail["Device_Cooking__observed"],
                          tail["Device_Cooking__power_norm_mean"]), ("0", "0.5", "0.025"))
        self.assertEqual(rows[("Home_A", 0)]["Device_Computer__available"], "0")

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


if __name__ == "__main__":
    unittest.main()
