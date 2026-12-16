"""Semantic sensor-event export of recorded HAR sessions."""

from contextlib import redirect_stderr, redirect_stdout
import csv
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from har.catalogue import default_catalogue
from scripts import export_har_dataset
from scripts.export_har_dataset import main

KITCHEN = {"room_type": "Kitchen", "polygon": [[0, 0], [100, 0], [100, 100], [0, 100]]}
DEVICES = [
    {"name": "oven_1", "type": "Microwave", "x": 50.0, "y": 50.0, "power": 800.0, "max_consumption": 1000.0,
     "categories": ["Device_Cooking"]},
    {"name": "bed", "type": "Bed", "object_kind": "fixture", "x": 300.0, "y": 300.0, "categories": ["Device_Bed"]},
]
SENSORS = [
    {"name": "meter_7", "type": "Smart Meter", "x": 60.0, "y": 50.0, "min_val": 0.0, "max_val": 5000.0,
     "associated_device": "oven_1", "categories": ["Sensor_Power"]},
    {"name": "PIR_01", "type": "PIR", "x": 10.0, "y": 10.0, "min_val": 0.0, "max_val": 1.0,
     "categories": ["Sensor_Presence"]},
    {"name": "weight_bed", "type": "Weight", "x": 300.0, "y": 300.0, "min_val": 0.0, "max_val": 1.0,
     "associated_device": "bed", "categories": ["Sensor_Weight"]},
]


def frame(seconds, clock, labels, watts, presence, bed):
    return {"time_seconds": seconds, "clock_seconds": clock, "labels": labels, "rooms": [KITCHEN],
            "devices": DEVICES, "sensors": SENSORS,
            "sensor_states": {"meter_7": {"consumption": watts}, "PIR_01": {"state": [presence]},
                              "weight_bed": {"state": [bed]}}}


def session(session_id="s1", house="Home_A"):
    return {
        "schema_version": 1, "session_id": session_id, "simulation_session_id": f"sim-{session_id}",
        "house_id": f"id{house.replace('_', '')}", "house_label": house, "partition": "source",
        "created_at": "2026-12-16T10:00:00+00:00", "provenance": "scripted-synthetic",
        "catalogue": default_catalogue(),
        "generator": {"kind": "daily-routine", "seed": 7, "sample_seconds": 60, "plan": {"name": "Test routine"},
                      "source_batch": {"version": 4, "seed": 7, "index": 0, "count": 1,
                                       "supplementary_episodes": [
                                           {"kind": "isolated-action", "control_start_seconds": 240.0}]}},
        "frames": [
            frame(0.0, 86340.0, [], [0.0], 0.0, 1.0),           # 23:59, nobody active
            frame(60.0, 0.0, ["cooking"], [800.0], 1.0, 0.0),   # midnight: day 2
            frame(120.0, 60.0, ["cooking"], [800.0], 1.0, 0.0),  # unchanged readings
            frame(180.0, 120.0, None, [], 1.0, 0.0),            # missing meter sample, unknown activity
            frame(240.0, 36000.0, ["cooking"], [810.0], 1.0, 0.0),  # new episode at 10:00
        ],
    }


def read_rows(path):
    with path.open(newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


class ExportHarDatasetTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.archive = self.root / "sessions"
        for item in (session(), session("s2", "Home_B")):
            folder = self.archive / f"{item['house_label']}--{item['house_id']}"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{item['session_id']}.json").write_text(json.dumps(item), encoding="utf-8")
        self.output = self.root / "export"

    def run_main(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = main(["--archive", str(self.archive), *args])
        return code, output.getvalue(), errors.getvalue()

    def test_events_carry_semantics_and_keep_the_ground_truth_separate(self):
        code, output, _ = self.run_main("--house", "home_a", "-o", str(self.output))
        self.assertEqual(code, 0)
        self.assertIn("from 1 sessions", output)
        self.assertEqual(sorted(path.name for path in self.output.iterdir()), [
            "activities.csv", "events.csv", "events_with_activity.csv", "metadata.json", "sensors.csv"])
        inputs = read_rows(self.output / "events.csv")
        labelled = read_rows(self.output / "events_with_activity.csv")
        self.assertNotIn("true_activity", inputs[0])
        self.assertEqual([{key: value for key, value in row.items() if key != "true_activity"} for row in labelled],
                         inputs)
        self.assertEqual({row["house"] for row in inputs}, {"Home_A"})

        meter = [row for row in labelled if row["sensor_id"] == "meter_7"]
        self.assertEqual({key: meter[0][key] for key in (
            "modality", "measurement", "unit", "room", "device_id", "device_type", "semantic_category",
            "rated_power_w")}, {
            "modality": "Sensor_Power", "measurement": "power", "unit": "W", "room": "kitchen",
            "device_id": "oven_1", "device_type": "Microwave", "semantic_category": "Device_Cooking",
            "rated_power_w": "1000"})
        # A row only when the value changes; a missing sample is empty, not 0.
        self.assertEqual([(row["episode"], row["day"], row["time"], row["value"], row["true_activity"])
                          for row in meter], [
            ("0", "1", "23:59:00", "0", "no_activity"), ("0", "2", "00:00:00", "800", "cooking"),
            ("0", "2", "00:02:00", "", ""), ("1", "1", "10:00:00", "810", "cooking")])
        pir = [row for row in labelled if row["sensor_id"] == "PIR_01"]
        self.assertEqual([(row["semantic_category"], row["room"], row["device_id"], row["value"]) for row in pir], [
            ("Sensor_Presence", "kitchen", "", "0"), ("Sensor_Presence", "kitchen", "", "1"),
            ("Sensor_Presence", "kitchen", "", "1")])  # Re-reported when the new episode restarts the scene.
        self.assertEqual(pir[-1]["episode_kind"], "isolated-action")
        bed = [row for row in labelled if row["sensor_id"] == "weight_bed"][0]
        self.assertEqual((bed["semantic_category"], bed["device_type"], bed["room"], bed["rated_power_w"]),
                         ("Device_Bed", "Bed", "unknown", ""))

    def test_power_events_only_for_on_off_and_changes_of_a_tenth_of_rated_power(self):
        # oven_1 is rated 1000 W (max consumption): on above 50 W, a new event after 100 W.
        watts = [0.0, 800.0, 790.0, 880.0, 905.0, 30.0, 20.0, None, 0.0]
        item = session("s3", "Home_C")
        item["generator"] = {"kind": "daily-routine", "seed": 1, "sample_seconds": 60}
        item["frames"] = [frame(60.0 * index, 60.0 * index, ["cooking"], [] if value is None else [value], 1.0, 0.0)
                          for index, value in enumerate(watts)]
        meter = [row["value"] for row, _activity in export_har_dataset.session_events(item)
                 if row["sensor_id"] == "meter_7"]
        self.assertEqual(meter, ["0", "800", "905", "30", "", "0"])
        presence = [row for row, _activity in export_har_dataset.session_events(item) if row["sensor_id"] == "PIR_01"]
        self.assertEqual(len(presence), 1)  # unchanged binary readings are still reported once

    def test_activity_intervals_end_at_unknown_frames_and_new_episodes(self):
        self.assertEqual(self.run_main("--session", "s1", "-o", str(self.output))[0], 0)
        intervals = read_rows(self.output / "activities.csv")
        self.assertEqual([(row["episode"], row["activity"], row["start_day"], row["start_time"], row["end_day"],
                           row["end_time"], row["duration_seconds"]) for row in intervals], [
            ("0", "cooking", "2", "00:00:00", "2", "00:02:00", "120"),
            ("1", "cooking", "1", "10:00:00", "1", "10:01:00", "60")])
        metadata = json.loads((self.output / "metadata.json").read_text(encoding="utf-8"))
        summary = metadata["sessions"][0]
        self.assertEqual((summary["frames"], summary["labelled_frames"], summary["no_activity_frames"],
                          summary["unknown_frames"]), (5, 4, 1, 1))
        self.assertEqual(summary["episodes"], {"isolated-action": 1, "routine": 1})
        self.assertEqual(summary["generator"]["plan_name"], "Test routine")
        self.assertEqual(metadata["events"], len(read_rows(self.output / "events.csv")))
        self.assertIn("true_activity", metadata["columns"])
        sensors = read_rows(self.output / "sensors.csv")
        self.assertEqual([row["sensor_id"] for row in sensors], ["meter_7", "PIR_01", "weight_bed"])

    def test_existing_output_needs_force_and_a_failed_export_keeps_it(self):
        self.output.mkdir()
        (self.output / "events.csv").write_text("previous", encoding="utf-8")
        with self.assertRaises(SystemExit):
            self.run_main("-o", str(self.output))
        with mock.patch.object(export_har_dataset, "session_events", side_effect=OSError("disk full")):
            code, _, errors = self.run_main("-o", str(self.output), "--force")
        self.assertEqual(code, 1)
        self.assertIn("disk full", errors)
        self.assertEqual((self.output / "events.csv").read_text(encoding="utf-8"), "previous")
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["export", "sessions"])
        self.assertEqual(self.run_main("-o", str(self.output), "--force")[0], 0)
        self.assertEqual({row["house"] for row in read_rows(self.output / "events.csv")}, {"Home_A", "Home_B"})
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["export", "sessions"])

    def test_unknown_house_lists_the_houses_with_sessions(self):
        code, _, errors = self.run_main("--house", "Home_C", "-o", str(self.output))
        self.assertEqual(code, 1)
        self.assertIn("Home_A (1), Home_B (1)", errors)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
