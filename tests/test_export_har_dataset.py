"""Semantic sensor-event export of recorded HAR sessions."""

from contextlib import redirect_stderr, redirect_stdout
import csv
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from har.catalogue import default_catalogue
from scripts import export_har_dataset, output_folder
from scripts.build_window_dataset import build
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


def independent_day(session_id, index, *, count, version=2, created_at="2026-12-17T10:00:00+00:00"):
    """One day saved with Generate independent days, as the routine generator records it."""
    item = session(session_id)
    item["created_at"] = created_at
    item["generator"] = {"kind": "daily-routine", "seed": 500 + index, "sample_seconds": 60,
                         "plan": {"name": "Test routine"},
                         "independent_days": {"version": version, "seed": 42, "day_index": index, "count": count,
                                              "day_seed": 500 + index}}
    item["frames"] = [frame(0.0, 0.0, [], [0.0], 0.0, 1.0), frame(60.0, 60.0, ["cooking"], [800.0], 1.0, 0.0)]
    return item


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
            self.write(item)
        self.output = self.root / "export"

    def write(self, item):
        folder = self.archive / f"{item['house_label']}--{item['house_id']}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{item['session_id']}.json").write_text(json.dumps(item), encoding="utf-8")

    def run_main(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = main(["--archive", str(self.archive), *args])
        return code, output.getvalue(), errors.getvalue()

    def test_events_carry_semantics_and_keep_the_ground_truth_separate(self):
        code, output, _ = self.run_main("--house", "home_a", "--all-sessions", "-o", str(self.output))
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
        self.assertEqual({row["generation_day"] for row in inputs}, {""})  # not an independent day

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

    def write_earlier_export(self, folder=None):
        folder = folder or self.output
        folder.mkdir()
        (folder / "events.csv").write_text("previous", encoding="utf-8")
        (folder / "metadata.json").write_text(json.dumps({
            "format_version": 2, "exported_at": "2026-12-16T10:00:00+00:00", "sessions": [],
            "files": {"events.csv": "earlier"}}), encoding="utf-8")

    def test_existing_output_needs_force_and_a_failed_export_keeps_it(self):
        self.write_earlier_export()
        with self.assertRaises(SystemExit):
            self.run_main("--all-sessions", "-o", str(self.output))
        with mock.patch.object(export_har_dataset, "session_events", side_effect=OSError("disk full")):
            code, _, errors = self.run_main("--all-sessions", "-o", str(self.output), "--force")
        self.assertEqual(code, 1)
        self.assertIn("disk full", errors)
        self.assertEqual((self.output / "events.csv").read_text(encoding="utf-8"), "previous")
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["export", "sessions"])
        self.assertEqual(self.run_main("--all-sessions", "-o", str(self.output), "--force")[0], 0)
        self.assertEqual({row["house"] for row in read_rows(self.output / "events.csv")}, {"Home_A", "Home_B"})
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["export", "sessions"])

    def test_force_replaces_only_an_earlier_export(self):
        sessions, _ = export_har_dataset.read_archive(self.archive)
        self.output.mkdir()
        (self.output / "notes.txt").write_text("keep me", encoding="utf-8")
        with self.assertRaisesRegex(FileExistsError, "is not a sensor-event export"):
            export_har_dataset.export(sessions, self.output, replace=True)
        self.assertEqual([path.name for path in self.output.iterdir()], ["notes.txt"])
        # A window dataset is not an export either.
        (self.output / "metadata.json").write_text(json.dumps({"files": {"windows_semantic.csv": "x"}}),
                                                   encoding="utf-8")
        with self.assertRaisesRegex(FileExistsError, "is not a sensor-event export"):
            export_har_dataset.export(sessions, self.output, replace=True)
        self.assertEqual((self.output / "notes.txt").read_text(encoding="utf-8"), "keep me")
        with self.assertRaises(SystemExit):
            self.run_main("--all-sessions", "-o", str(self.output), "--force")
        # A few generic keys do not make an export.
        (self.output / "notes.txt").unlink()
        (self.output / "metadata.json").write_text(json.dumps({"files": {"events.csv": "x"}}), encoding="utf-8")
        with self.assertRaisesRegex(FileExistsError, "is not a sensor-event export"):
            export_har_dataset.export(sessions, self.output, replace=True)

    def test_force_keeps_files_that_are_not_part_of_the_export(self):
        sessions, _ = export_har_dataset.read_archive(self.archive)
        self.write_earlier_export()
        (self.output / "notes.txt").write_text("keep me", encoding="utf-8")
        with self.assertRaisesRegex(FileExistsError, "holding only its own files"):
            export_har_dataset.export(sessions, self.output, replace=True)
        self.assertEqual((self.output / "notes.txt").read_text(encoding="utf-8"), "keep me")
        # Finder's .DS_Store is not user data; a folder named like the old backup is left alone.
        (self.output / "notes.txt").unlink()
        (self.output / ".DS_Store").write_bytes(b"finder")
        neighbour = self.root / ".export.previous"
        neighbour.mkdir()
        (neighbour / "data.txt").write_text("keep me", encoding="utf-8")
        export_har_dataset.export(sessions, self.output, replace=True)
        self.assertNotIn("previous", (self.output / "events.csv").read_text(encoding="utf-8"))
        empty = self.root / "empty"
        empty.mkdir()
        export_har_dataset.export(sessions, empty)  # An empty destination needs no --force.
        self.assertEqual((neighbour / "data.txt").read_text(encoding="utf-8"), "keep me")
        self.assertEqual(sorted(path.name for path in self.root.iterdir()),
                         [".export.previous", "empty", "export", "sessions"])

    def test_force_does_not_take_a_folder_with_an_export_file_name_for_that_file(self):
        sessions, _ = export_har_dataset.read_archive(self.archive)
        self.write_earlier_export()
        (self.output / "events.csv").unlink()
        (self.output / "events.csv").mkdir()  # A folder named like an export file, holding other data.
        (self.output / "events.csv" / "letter.txt").write_text("keep me", encoding="utf-8")
        with self.assertRaisesRegex(FileExistsError, "holding only its own files"):
            export_har_dataset.export(sessions, self.output, replace=True)
        self.assertEqual((self.output / "events.csv" / "letter.txt").read_text(encoding="utf-8"), "keep me")

    def test_files_that_appear_while_exporting_are_not_deleted(self):
        sessions, _ = export_har_dataset.read_archive(self.archive)
        self.output.mkdir()  # Empty: no --force needed when the export starts.
        activities = export_har_dataset.session_activities

        def add_a_file(session):
            (self.output / "notes.txt").write_text("written meanwhile", encoding="utf-8")
            return activities(session)

        with mock.patch.object(export_har_dataset, "session_activities", side_effect=add_a_file), \
                self.assertRaisesRegex(FileExistsError, "already exists"):
            export_har_dataset.export(sessions, self.output)
        self.assertEqual([path.name for path in self.output.iterdir()], ["notes.txt"])
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["export", "sessions"])

    def test_a_failed_final_move_puts_the_earlier_export_back(self):
        self.write_earlier_export()
        replace = os.replace

        def fail_for_new_folder(source, target):
            if Path(source).is_dir() and Path(source).name.endswith(".tmp"):
                raise OSError("rename failed")
            return replace(source, target)

        with mock.patch.object(output_folder.os, "replace", side_effect=fail_for_new_folder):
            code, _, errors = self.run_main("--session", "s1", "-o", str(self.output), "--force")
        self.assertEqual(code, 1)
        self.assertIn("rename failed", errors)
        self.assertEqual((self.output / "events.csv").read_text(encoding="utf-8"), "previous")
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["export", "sessions"])

    def test_default_exports_the_latest_generation_of_independent_days(self):
        self.write(independent_day("old", 0, count=1, version=1, created_at="2026-12-16T10:00:00+00:00"))
        # Two days of one generation: the second was added later by asking for two days.
        self.write(independent_day("day1", 0, count=1))
        self.write(independent_day("day2", 1, count=2, created_at="2026-12-17T11:00:00+00:00"))
        code, output, errors = self.run_main("-o", str(self.output))
        self.assertEqual(code, 0)
        self.assertIn("from 2 sessions", output)
        self.assertIn("Older generation of Home_A left out: 1 days", errors)
        self.assertIn("No independent days for Home_B; use --all-sessions", errors)
        events = read_rows(self.output / "events.csv")
        self.assertEqual({(row["session_id"], row["generation_day"]) for row in events}, {("day1", "1"), ("day2", "2")})
        activities = read_rows(self.output / "activities.csv")
        self.assertEqual([(row["session_id"], row["generation_day"]) for row in activities],
                         [("day1", "1"), ("day2", "2")])
        metadata = json.loads((self.output / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata["selection"], "latest generation of independent days of each house")
        self.assertEqual([(item["house"], item["days"]) for item in metadata["ignored_generations"]], [("Home_A", 1)])
        self.assertEqual([(item["session_id"], item["generation_day"], item["generator"]["routine_seed"])
                          for item in metadata["sessions"]], [("day1", 1, 42), ("day2", 2, 42)])
        self.assertIn("Not a recognizer input", metadata["columns"]["episode_kind"])
        # --all-sessions exports every recorded session; --session exports the chosen ones.
        self.assertIn("from 5 sessions", self.run_main("--all-sessions", "-o", str(self.root / "all"))[1])
        self.assertIn("from 1 sessions", self.run_main("--session", "old", "-o", str(self.root / "one"))[1])
        # A house with recordings but no independent days exports nothing by default.
        code, _, errors = self.run_main("--house", "Home_B", "-o", str(self.root / "none"))
        self.assertEqual(code, 1)
        self.assertIn("No independent days for Home_B", errors)
        self.assertNotIn("No matching sessions", errors)
        self.assertFalse((self.root / "none").exists())

    def test_sessions_left_out_beside_independent_days_are_reported(self):
        self.write(independent_day("day1", 0, count=1))
        code, _, errors = self.run_main("--house", "Home_A", "-o", str(self.output))
        self.assertEqual(code, 0)
        self.assertIn("Home_A: 1 recorded sessions that are not independent days", errors)

    def test_days_generated_after_editing_the_house_are_a_new_generation(self):
        self.write(independent_day("day1", 0, count=2))
        self.write(independent_day("day2", 1, count=2))
        for index in range(3):  # Same routine and seed after raising the appliance's rated power.
            edited = independent_day(f"edited{index}", index, count=3, created_at="2026-12-18T10:00:00+00:00")
            for item in edited["frames"]:
                item["devices"] = [{**device, "max_consumption": 1150.0} if device["name"] == "oven_1" else device
                                   for device in item["devices"]]
            self.write(edited)
        code, output, errors = self.run_main("--house", "Home_A", "-o", str(self.output))
        self.assertEqual(code, 0)
        self.assertIn("from 3 sessions", output)
        self.assertIn("Older generation of Home_A left out: 2 days", errors)
        events = read_rows(self.output / "events.csv")
        self.assertEqual(sorted({row["generation_day"] for row in events}), ["1", "2", "3"])
        self.assertEqual({row["rated_power_w"] for row in events if row["sensor_id"] == "meter_7"}, {"1150"})
        # The window dataset chooses the same days.
        metadata = build(self.archive, self.root / "windows", houses=["Home_A"])
        self.assertEqual(sorted(item["session_id"] for item in metadata["sessions"]), ["edited0", "edited1", "edited2"])

    def test_repeated_days_of_one_generation_are_refused(self):
        self.write(independent_day("day1", 0, count=1))
        again = independent_day("day1-again", 0, count=1)
        again["simulation_session_id"] = "another-simulation"
        self.write(again)
        code, _, errors = self.run_main("--house", "Home_A", "-o", str(self.output))
        self.assertEqual(code, 1)
        self.assertIn("Home_A has day 1 more than once", errors)
        self.assertFalse(self.output.exists())

    def test_an_invalid_day_of_the_latest_generation_stops_both_scripts(self):
        self.write(independent_day("old", 0, count=1, version=1, created_at="2026-12-16T10:00:00+00:00"))
        broken = independent_day("broken", 0, count=1)
        broken["partition"] = "elsewhere"  # Readable, but not a valid session.
        self.write(broken)
        code, _, errors = self.run_main("--house", "Home_A", "-o", str(self.output))
        self.assertEqual(code, 1)
        self.assertIn("broken.json belongs to the most recent generation of independent days of Home_A", errors)
        self.assertFalse(self.output.exists())
        with self.assertRaisesRegex(ValueError, "broken.json belongs to the most recent generation"):
            build(self.archive, self.root / "windows", houses=["Home_A"])
        self.assertFalse((self.root / "windows").exists())
        # --all-sessions does not choose a generation: the invalid file is only skipped.
        code, _, errors = self.run_main("--house", "Home_A", "--all-sessions", "-o", str(self.root / "all"))
        self.assertEqual(code, 0)
        self.assertIn("Skipped broken.json", errors)

    def test_a_newer_day_without_frames_or_day_number_does_not_replace_a_good_export(self):
        self.write(independent_day("day1", 0, count=1))
        self.assertEqual(self.run_main("--house", "Home_A", "-o", str(self.output))[0], 0)
        before = (self.output / "events.csv").read_text(encoding="utf-8")
        empty = independent_day("empty", 1, count=2, created_at="2026-12-18T10:00:00+00:00")
        empty["frames"] = []
        unnumbered = independent_day("unnumbered", 1, count=2, created_at="2026-12-18T11:00:00+00:00")
        del unnumbered["generator"]["independent_days"]["day_index"]
        for broken, problem in ((empty, "no recorded frames"), (unnumbered, "day_index")):
            self.write(broken)
            code, _, errors = self.run_main("--house", "Home_A", "-o", str(self.output), "--force")
            self.assertEqual(code, 1)
            self.assertIn(f"{broken['session_id']}.json belongs to the most recent generation", errors)
            self.assertIn(problem, errors)
            self.assertEqual((self.output / "events.csv").read_text(encoding="utf-8"), before)
            with self.assertRaisesRegex(ValueError, f"{broken['session_id']}.json belongs to the most recent"):
                build(self.archive, self.root / "windows", houses=["Home_A"])
            (self.archive / "Home_A--idHomeA" / f"{broken['session_id']}.json").unlink()

    def test_sensors_described_differently_across_sessions_are_reported(self):
        edited = session("s9")
        for item in edited["frames"]:
            item["devices"] = [{**device, "max_consumption": 1150.0} if device["name"] == "oven_1" else device
                               for device in item["devices"]]
        self.write(edited)
        code, _, errors = self.run_main("--house", "Home_A", "--all-sessions", "-o", str(self.output))
        self.assertEqual(code, 0)
        self.assertIn("Sensors described differently in different sessions", errors)
        self.assertIn("meter_7 (Home_A)", errors)
        metadata = json.loads((self.output / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata["sensors_described_differently"], [{"house": "Home_A", "sensor_id": "meter_7"}])
        events = read_rows(self.output / "events.csv")
        self.assertEqual({row["rated_power_w"] for row in events if row["sensor_id"] == "meter_7"}, {"1000", "1150"})

    def test_unknown_house_lists_the_houses_with_sessions(self):
        code, _, errors = self.run_main("--house", "Home_C", "-o", str(self.output))
        self.assertEqual(code, 1)
        self.assertIn("Home_A (1), Home_B (1)", errors)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
