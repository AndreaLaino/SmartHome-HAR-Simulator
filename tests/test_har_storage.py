"""Persistence and category contracts for learned, cross-house HAR."""

from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
import csv
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.context import AppContext
from app.io import scenario
from har import catalogue, storage
from models import Device, LightSwitch, Sensor
import read


class CategoryStorageTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.object(storage, "DATA_DIR", self.root / "har_data"))

    def session(self, identifier="session-a"):
        house = storage.new_house_config()
        return {
            "schema_version": 1, "session_id": identifier,
            "house_id": house["house_id"], "house_label": "Kitchen A",
            "partition": "source", "catalogue": catalogue.default_catalogue(),
            "frames": [{
                "time_seconds": 0, "devices": [], "sensors": [],
                "sensor_states": {}, "rooms": [], "labels": None,
            }, {
                "time_seconds": 10, "devices": [], "sensors": [],
                "sensor_states": {}, "rooms": [], "labels": [],
            }, {
                "time_seconds": 20, "devices": [], "sensors": [],
                "sensor_states": {}, "rooms": [], "labels": ["cooking", "talking"],
            }],
        }

    def legacy_dictionary(self):
        return {
            "schema_version": 1,
            "device_categories": {"DeviceCooking": "Custom food preparation description."},
            "sensor_categories": {
                "SensorPower": {"description": "House meter.", "measurement": "power", "unit": "W"},
            },
            "device_types": {"Oven": ["DeviceCooking"], "Unclassified appliance": []},
            "sensor_types": {"Smart Meter": ["SensorPower"], "Unclassified sensor": []},
        }

    def test_display_metadata_does_not_unpack_frames_or_keep_model_trees(self):
        session = self.session()
        session_path = storage.save_session(session, compact=True)
        model = {"model_id": "summary-model", "source_house_id": session["house_id"],
                 "display_name": "Named model", "created_at": "2026-11-28T10:00:00+00:00",
                 "labels": ["cooking"], "trees": [{"large": [1, 2, 3]}]}
        model_path = storage.save_model(model)
        before = {path: path.read_bytes() for path in (session_path, model_path)}
        with patch.object(storage, "validate_session", side_effect=AssertionError("Frames decoded for the display")), \
                patch("har.session_codec.unpack_session", side_effect=AssertionError("Frames expanded for the display")), \
                patch.object(storage, "load_model", side_effect=AssertionError("Full model loaded for the display")):
            sessions = storage.list_session_metadata()
            models = storage.list_model_metadata()
        self.assertEqual(sessions, [{"session_id": session["session_id"], "house_id": session["house_id"],
                                     "house_label": "Kitchen A", "partition": "source", "frame_count": 3}])
        self.assertEqual(models, [{key: model[key] for key in (
            "model_id", "source_house_id", "display_name", "created_at")}])
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_one_session_can_be_loaded_fresh_by_id_and_metadata_preserves_simulation_identity(self):
        session = self.session()
        session["simulation_session_id"] = "independent-simulation"
        path = storage.save_session(session, compact=True)
        self.assertEqual(storage.list_session_metadata()[0]["simulation_session_id"], "independent-simulation")
        loaded = storage.load_session(session["session_id"])
        self.assertEqual(loaded, session)
        loaded["frames"][-1]["labels"] = ["changed in memory"]
        self.assertEqual(storage.load_session(session["session_id"]), session)
        storage.atomic_json(path, dict(session, session_id="different-session"))
        with self.assertRaisesRegex(ValueError, "identifier does not match"):
            storage.load_session(session["session_id"])
        with self.assertRaises(ValueError):
            storage.load_session("../outside")

    def test_grouped_and_flat_archives_can_be_loaded_by_id(self):
        session = self.session()
        path = storage.save_session(session, compact=True)
        self.assertIn("Kitchen_A", path.parent.name)
        self.assertEqual(path.parent.parent, storage.DATA_DIR / "sessions")
        renamed = dict(session, session_id="second-session", house_label="Renamed kitchen")
        self.assertEqual(storage.save_session(renamed).parent, path.parent)
        legacy = self.session("legacy-session")
        storage.atomic_json(storage.DATA_DIR / "sessions" / "legacy-session.json", legacy)
        self.assertEqual(storage.load_session("legacy-session"), legacy)
        self.assertCountEqual([row["session_id"] for row in storage.list_session_metadata()],
                              ["session-a", "second-session", "legacy-session"])

        model = {"model_id": "grouped-model", "source_house_id": session["house_id"],
                 "source_house_label": session["house_label"], "labels": ["cooking"]}
        table = "Activity,oven-meter\r\ncooking,on\r\n"
        model_path = storage.save_model(model, group_by_house=True, sensor_csv=table)
        self.assertEqual(model_path.parent.name, path.parent.name)
        self.assertEqual(storage.load_model(model["model_id"]), model)
        self.assertEqual(storage.list_model_metadata()[0]["model_id"], model["model_id"])
        with storage.sensor_csv_path(model_path).open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual(stream.read(), table)

    def test_sensor_csv_uses_source_requirements_and_marks_missing_conditions(self):
        from har.runtime import capture_frame
        from har.sensor_requirements import sensor_requirements_csv

        session = self.session()
        runtime = {"devices": [Device("oven", 50, 0, "Oven", 1000, 0, 0, 1000),
                               Device("tv", 400, 0, "TV", 120, 0, 0, 120)],
                   "sensors": [Sensor("sm1", 50, 5, "Smart Meter", 0, 1000, 1, 0, associated_device="oven"),
                               Sensor("sm2", 400, 5, "Smart Meter", 0, 120, 1, 0, associated_device="tv"),
                               Sensor("pir1", 0, 0, "PIR", 0, 1, 1, 0, direction=0),
                               Sensor("pir_tv", 390, 0, "PIR", 0, 1, 1, 0, direction=0)],
                   "walls": [], "doors": []}
        model = {"source_house_id": session["house_id"], "source_training_sessions": [session["session_id"]],
                 "catalogue": session["catalogue"], "labels": ["cooking", "relaxing", "reading"],
                 "presence_requirements": {"cooking": {"Device_Cooking": False},
                                           "relaxing": {"Device_Entertainment": True}}}

        def table():
            session["frames"] = [capture_frame({}, runtime, 0, session["catalogue"])]
            return {row["Activity"]: row for row in csv.DictReader(io.StringIO(sensor_requirements_csv(model, [session])))}

        rows = table()
        self.assertEqual(rows["cooking"], {"Activity": "cooking", "Routine objects": "", "Routine sensors": "",
                                          "sm1": "on", "sm2": "independent",
                                          "pir1": "independent", "pir_tv": "independent", "Notes": ""})
        self.assertEqual(rows["relaxing"], {"Activity": "relaxing", "Routine objects": "", "Routine sensors": "",
                                           "sm1": "independent", "sm2": "on",
                                           "pir1": "independent", "pir_tv": "on", "Notes": ""})
        self.assertEqual((rows["reading"]["sm2"], rows["reading"]["pir1"]), ("independent", "independent"))
        self.assertIn("learns this activity from all sensors", rows["reading"]["Notes"])
        runtime["sensors"].pop()
        self.assertEqual(table()["relaxing"]["pir1"], "off")

    def test_sensor_csv_reports_objects_and_signals_for_activities_without_fixed_conditions(self):
        from har.catalogue import default_catalogue
        from har.routines import generate_session
        from har.sensor_requirements import sensor_requirements_csv
        from models import Fixture

        model = {"source_house_id": "routine-house", "catalogue": default_catalogue(),
                 "labels": ["eating", "laundry"], "cycle_types_by_activity": {"laundry": ["washing_machine"]}}
        runtime = {"har_config": {"house_id": "routine-house", "house_label": "Routine house", "model_id": None},
                   "devices": [Fixture("dining-chair", 50, 50, "Chair"), Fixture("sofa", 60, 50, "Sofa"),
                               Device("washer", 100, 100, "Washing_Machine", 440, 0, 0, 440)],
                   "sensors": [Sensor("chair-load", 50, 50, "Weight", 0, 1, 1, 0, associated_device="dining-chair"),
                               Sensor("sofa-load", 60, 50, "Weight", 0, 1, 1, 0, associated_device="sofa"),
                               Sensor("washer-meter", 100, 100, "Smart Meter", 0, 440, 1, 0, associated_device="washer")],
                   "walls": [], "doors": []}
        plan = {"schema_version": 1, "name": "Chair and washer", "periods": [
            {"start": "00:00", "end": "00:05", "mode": "use", "labels": ["eating"],
             "category": "Device_Seating", "device_type": "Chair"},
            {"start": "00:05", "end": "00:10", "mode": "start_cycle", "labels": ["laundry"],
             "category": "Device_Cleaning", "device_type": "Washing_Machine", "cycle_minutes": 90},
        ]}
        session = generate_session(plan, runtime, model["catalogue"], sample_seconds=300, stop_seconds=600)
        model["source_training_sessions"] = [session["session_id"]]
        rows = {row["Activity"]: row for row in csv.DictReader(io.StringIO(sensor_requirements_csv(model, [session])))}
        self.assertEqual((rows["eating"]["Routine objects"], rows["eating"]["Routine sensors"]),
                         ("dining-chair", "chair-load"))
        self.assertEqual((rows["laundry"]["Routine objects"], rows["laundry"]["Routine sensors"]),
                         ("washer (cycle start)", "washer-meter"))
        self.assertEqual((rows["laundry"]["washer-meter"], rows["laundry"]["chair-load"]), ("on", "independent"))
        self.assertEqual((rows["eating"]["chair-load"], rows["eating"]["washer-meter"]), ("independent", "independent"))

    def test_metadata_cache_reuses_unchanged_files_and_detects_replacements_and_removals(self):
        session = self.session()
        session_path = storage.save_session(session, compact=True)
        model = {"model_id": "cached-model", "display_name": "Old name"}
        model_path = storage.save_model(model)
        with patch.object(storage, "read_json", wraps=storage.read_json) as read:
            first = storage.list_session_metadata()
            storage.list_model_metadata()
            self.assertEqual(read.call_count, 2)
            first[0]["house_label"] = "Caller changed its copy"
            self.assertEqual(storage.list_session_metadata()[0]["house_label"], "Kitchen A")
            storage.list_model_metadata()
            self.assertEqual(read.call_count, 2)
            session["house_label"] = "Kitchen B"
            storage.atomic_json(session_path, session)
            self.assertEqual(storage.list_session_metadata()[0]["house_label"], "Kitchen B")
            self.assertEqual(read.call_count, 3)
            storage.atomic_json(model_path, dict(model, display_name="New name"))
            self.assertEqual(storage.list_model_metadata()[0]["display_name"], "New name")
            self.assertEqual(read.call_count, 4)
            session_path.unlink()
            model_path.unlink()
            self.assertEqual(storage.list_session_metadata(), [])
            self.assertEqual(storage.list_model_metadata(), [])

    def test_metadata_is_only_an_index_and_full_loading_still_rejects_invalid_frames(self):
        session = self.session()
        session["frames"][1]["time_seconds"] = -1
        path = storage.ensure_data() / "sessions" / f"{session['session_id']}.json"
        storage.atomic_json(path, session)
        before = path.read_bytes()
        self.assertEqual(storage.list_session_metadata()[0]["frame_count"], 3)
        self.assertEqual(storage.list_sessions(), [])
        self.assertEqual(path.read_bytes(), before)

    def test_missing_metadata_directories_are_read_only_and_bad_headers_are_ignored(self):
        self.assertEqual(storage.list_session_metadata(), [])
        self.assertEqual(storage.list_model_metadata(), [])
        self.assertFalse(storage.DATA_DIR.exists())
        session = self.session()
        folder = storage.ensure_data() / "sessions"
        storage.atomic_json(folder / "wrong-id.json", session)
        storage.atomic_json(folder / f"{session['session_id']}.json", dict(session, frame_encoding="unknown"))
        storage.atomic_json(storage.DATA_DIR / "models" / "wrong-id.json", {"model_id": "another-id"})
        self.assertEqual(storage.list_session_metadata(), [])
        self.assertEqual(storage.list_model_metadata(), [])

    def test_shared_activity_names_are_optional_and_written_lowercase_with_underscores(self):
        self.assertEqual(storage.load_activity_names(), [])
        self.assertFalse(storage.DATA_DIR.exists())
        path = storage.save_activity_names([" cooking ", "relaxing", "cooking", "Cooking", "attività personale",
                                            "Returning  home", "bed-to_toilet"])
        self.assertEqual(path, storage.DATA_DIR / "activities.json")
        expected = ["cooking", "relaxing", "attività_personale", "returning_home", "bed_to_toilet"]
        self.assertEqual(storage.load_activity_names(), expected)
        self.assertEqual(storage.read_json(path), {"schema_version": 1, "activities": expected})
        self.assertEqual(list(storage.DATA_DIR.iterdir()), [path])
        storage.save_activity_names([])
        self.assertEqual(storage.load_activity_names(), [])

    def test_recorded_routine_and_typed_labels_are_written_lowercase_with_underscores(self):
        from app.ui.learned_har import parse_labels
        from har.catalogue import default_catalogue
        from har.routines import validate_plan
        from har.runtime import set_recording_labels

        ctx = AppContext(window=None)
        ctx.house_state.values["har_recording"] = {"session": self.session(), "labels": None}
        set_recording_labels(ctx, ["Returning home", "returning_home", "Watching TV"])
        self.assertEqual(ctx.house_state.values["har_recording"]["labels"], ["returning_home", "watching_tv"])
        self.assertEqual(parse_labels("Leaving Home, leaving-home, cooking"), ["leaving_home", "cooking"])
        plan = validate_plan({"schema_version": 1, "name": "Day", "periods": [
            {"start": "08:00", "end": "09:00", "mode": "use", "category": "Device_Cooking",
             "labels": ["Washing dishes", "washing_dishes"]}]}, default_catalogue())
        self.assertEqual(plan["periods"][0]["labels"], ["washing_dishes"])
        for name in ("   ", "_ - _", "a,b"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                storage.normalize_activity_name(name)

    def test_invalid_activity_names_do_not_replace_the_saved_registry(self):
        path = storage.save_activity_names(["cooking"])
        before = path.read_bytes()
        for names in (None, "cooking", [None], [""], ["  "], ["cooking, relaxing"], ["cooking\n"], ["a\rb"]):
            with self.subTest(names=names), self.assertRaises(ValueError):
                storage.save_activity_names(names)
            self.assertEqual(path.read_bytes(), before)

    def test_activity_registry_imports_existing_names_once_and_preserves_custom_names(self):
        session = self.session()
        session_path = storage.ensure_data() / "sessions" / "session-a.json"
        model_path = storage.DATA_DIR / "models" / "legacy-model.json"
        storage.atomic_json(session_path, session)
        storage.atomic_json(model_path, {"model_id": "legacy-model", "labels": ["reading", "Cooking"]})
        path = storage.save_activity_names(["custom activity"])
        originals = {p: p.read_bytes() for p in (session_path, model_path)}

        # "Cooking" from the legacy model is the same activity as "cooking".
        self.assertEqual(storage.load_activity_names(migrate_legacy=True),
                         ["custom_activity", "cooking", "talking", "reading"])
        self.assertTrue(storage.read_json(path)["legacy_names_imported"])
        self.assertEqual({p: p.read_bytes() for p in originals}, originals)

        with patch.object(storage, "list_sessions", side_effect=AssertionError("history scanned")), \
                patch.object(storage, "list_models", side_effect=AssertionError("models loaded")):
            storage.register_activity_names(["new activity"])
            storage.save_activity_names(storage.load_activity_names())
            self.assertEqual(storage.load_activity_names(migrate_legacy=True),
                             ["custom_activity", "cooking", "talking", "reading", "new_activity"])

    def test_activity_panel_reads_only_registry_after_initial_import(self):
        from app.ui.training_panel import TrainingPanel

        storage.load_activity_names(migrate_legacy=True)
        storage.register_activity_names(["custom activity"])
        panel = TrainingPanel.__new__(TrainingPanel)
        panel._ensure_activities = Mock()
        with patch.object(storage, "list_sessions", side_effect=AssertionError("history scanned")), \
                patch.object(storage, "list_models", side_effect=AssertionError("models loaded")):
            panel.load_activities()
            panel.load_activities()
        names = panel._ensure_activities.call_args.args[0]
        self.assertIn("custom_activity", names)
        self.assertIn("cooking", names)
        self.assertEqual(len(names), 13)

    def test_failed_activity_import_preserves_registry_and_retries_next_time(self):
        session_path = storage.ensure_data() / "sessions" / "session-a.json"
        storage.atomic_json(session_path, self.session())
        path = storage.save_activity_names(["custom activity"])
        before = path.read_bytes()
        with patch.object(storage.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                storage.load_activity_names(migrate_legacy=True)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(storage.load_activity_names(migrate_legacy=True),
                         ["custom_activity", "cooking", "talking"])

    def test_session_and_model_saves_register_labels_without_scanning_other_files(self):
        storage.load_activity_names(migrate_legacy=True)
        session = self.session()
        model = {"model_id": "new-model", "labels": ["reading", "cooking"]}
        with patch.object(storage, "list_sessions", side_effect=AssertionError("history scanned")), \
                patch.object(storage, "list_models", side_effect=AssertionError("models loaded")):
            session_path = storage.save_session(session)
            model_path = storage.save_model(model)
            self.assertEqual(storage.load_activity_names(migrate_legacy=True),
                             ["cooking", "talking", "reading"])
        self.assertEqual(storage.read_json(session_path), session)
        self.assertEqual(storage.read_json(model_path), model)

    def test_failed_registry_update_preserves_saved_and_in_memory_recording(self):
        from har.runtime import finish_recording

        session = self.session()
        path = storage.save_session(session)
        before = path.read_bytes()
        registry = storage.DATA_DIR / "activities.json"
        registry_before = registry.read_bytes()
        session["frames"][-1]["labels"] = ["new activity"]
        ctx = AppContext(window=None)
        recording = {"session": session, "labels": ["new activity"]}
        ctx.house_state.values["har_recording"] = recording
        with patch.object(storage.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                finish_recording(ctx.house_state)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(registry.read_bytes(), registry_before)
        self.assertIs(ctx.house_state.values["har_recording"], recording)
        self.assertEqual(finish_recording(ctx.house_state), path)
        self.assertNotIn("har_recording", ctx.house_state.values)
        self.assertEqual(storage.read_json(path), session)
        self.assertIn("new_activity", storage.load_activity_names())

    def test_concurrent_activity_additions_preserve_all_names_and_import_marker(self):
        storage.load_activity_names(migrate_legacy=True)
        names = [f"custom activity {index}" for index in range(24)]
        with ThreadPoolExecutor(max_workers=4) as workers:
            list(workers.map(lambda name: storage.register_activity_names([name]), names))
        self.assertEqual(set(storage.load_activity_names()), {name.replace(" ", "_") for name in names})
        self.assertTrue(storage.read_json(storage.DATA_DIR / "activities.json")["legacy_names_imported"])

    def test_corrupt_activity_registry_is_reported_without_rewriting_it(self):
        path = storage.save_activity_names(["cooking"])
        for data in ({"schema_version": 2, "activities": ["cooking"]},
                     {"schema_version": 1},
                     {"schema_version": 1, "activities": "cooking"},
                     {"schema_version": 1, "activities": ["cooking, relaxing"]}):
            storage.atomic_json(path, data)
            before = path.read_bytes()
            with self.subTest(data=data), self.assertRaises(ValueError):
                storage.load_activity_names()
            self.assertEqual(path.read_bytes(), before)
        path.write_text("{unfinished", encoding="utf-8")
        with self.assertRaises(ValueError):
            storage.load_activity_names()
        self.assertEqual(path.read_text(encoding="utf-8"), "{unfinished")

    def test_categories_are_reused_across_types_without_assigning_activities(self):
        dictionary = catalogue.default_catalogue()
        oven = Device("different name", 0, 0, "Oven", 100, 0, 0, 100)
        microwave = Device("appliance b", 0, 0, "Microwave", 100, 0, 0, 100)
        self.assertEqual(catalogue.categories_for(oven, "device", dictionary), ["Device_Cooking"])
        self.assertEqual(catalogue.categories_for(microwave, "device", dictionary), ["Device_Cooking"])
        self.assertNotIn("activities", dictionary)
        self.assertEqual(catalogue.categories_for({"type": "computer"}, "device", dictionary), [
            "Device_Computer", "Device_Entertainment",
        ])

    def test_explicit_empty_and_multiple_categories_override_type_defaults(self):
        dictionary = catalogue.default_catalogue()
        device = Device("oven", 0, 0, "Oven", 100, 0, 0, 100, categories=[])
        self.assertEqual(catalogue.categories_for(device, "device", dictionary), [])
        device.categories = ["Device_Cooking", "Device_Computer", "Device_Cooking"]
        self.assertEqual(catalogue.categories_for(device, "device", dictionary), ["Device_Cooking", "Device_Computer"])
        self.assertEqual(catalogue.categories_for({"type": "Unknown"}, "device", dictionary), [])
        self.assertEqual(catalogue.categories_for({"type": "PIR"}, "sensor", dictionary), ["Sensor_Presence"])

    def test_old_and_new_explicit_categories_resolve_against_the_requested_dictionary(self):
        current = catalogue.default_catalogue()
        frozen = self.legacy_dictionary()
        before = json.loads(json.dumps(frozen))
        for kind, old_name, new_name in (
            ("device", "DeviceCooking", "Device_Cooking"),
            ("sensor", "SensorPower", "Sensor_Power"),
        ):
            with self.subTest(kind=kind):
                self.assertEqual(catalogue.categories_for(
                    {"categories": [old_name, new_name]}, kind, current,
                ), [new_name])
                self.assertEqual(catalogue.categories_for(
                    {"categories": [new_name, old_name]}, kind, frozen,
                ), [old_name])
        self.assertEqual(catalogue.validate_catalogue(frozen), before)
        self.assertEqual(frozen, before)

    def test_loading_legacy_shared_dictionary_upgrades_names_without_losing_customization(self):
        dictionary = self.legacy_dictionary()
        dictionary["device_categories"]["DeviceInstrument"] = "A custom category, not a built-in alias."
        dictionary["device_types"]["Piano"] = ["DeviceInstrument"]
        dictionary["sensor_categories"]["SensorPower"]["unit"] = "kW"
        dictionary["sensor_categories"]["SensorHumidity"] = {
            "description": "Relative humidity.", "measurement": "generic", "unit": "%",
        }
        dictionary["sensor_types"]["Humidity"] = ["SensorHumidity"]
        path = storage.ensure_data() / "catalogue.json"
        storage.atomic_json(path, dictionary)

        upgraded = catalogue.load_catalogue()

        # Later built-in categories (Device_Entrance) are added; customizations stay.
        self.assertEqual(upgraded["device_categories"], {
            "Device_Cooking": "Custom food preparation description.",
            "DeviceInstrument": "A custom category, not a built-in alias.",
            "Device_Entrance": "Door between the house and the outside.",
        })
        self.assertEqual(upgraded["sensor_categories"], {
            "Sensor_Power": {"description": "House meter.", "measurement": "power", "unit": "kW"},
            "SensorHumidity": {"description": "Relative humidity.", "measurement": "generic", "unit": "%"},
        })
        self.assertEqual(upgraded["device_types"], {
            "Oven": ["Device_Cooking"], "Unclassified appliance": [], "Piano": ["DeviceInstrument"],
            "Front Door": ["Device_Entrance"],
        })
        self.assertEqual(upgraded["sensor_types"], {
            "Smart Meter": ["Sensor_Power"], "Unclassified sensor": [], "Humidity": ["SensorHumidity"],
        })
        self.assertEqual(storage.read_json(path), upgraded)
        self.assertEqual(catalogue.load_catalogue(), upgraded)

    def test_loading_a_dictionary_without_laptop_adds_it_and_keeps_existing_mappings(self):
        dictionary = catalogue.default_catalogue()
        del dictionary["device_types"]["Laptop"]
        del dictionary["device_types"]["Toaster"]  # trimmed on purpose: an older built-in stays absent
        dictionary["device_types"]["Microwave"] = ["Device_Cleaning"]
        dictionary["device_types"]["TV"] = []
        path = storage.ensure_data() / "catalogue.json"
        storage.atomic_json(path, dictionary)

        upgraded = catalogue.load_catalogue()

        self.assertEqual(upgraded["device_types"]["Laptop"], ["Device_Computer", "Device_Entertainment"])
        self.assertNotIn("Toaster", upgraded["device_types"])
        self.assertEqual(upgraded["device_types"]["Microwave"], ["Device_Cleaning"])
        self.assertEqual(upgraded["device_types"]["TV"], [])
        self.assertEqual(storage.read_json(path), upgraded)

    def test_laptop_upgrade_keeps_custom_spellings_and_needs_its_categories(self):
        dictionary = catalogue.default_catalogue()
        del dictionary["device_types"]["Laptop"]
        dictionary["device_types"]["laptop"] = ["Device_Cooking"]
        storage.atomic_json(storage.ensure_data() / "catalogue.json", dictionary)
        upgraded = catalogue.load_catalogue()
        self.assertEqual(upgraded["device_types"]["laptop"], ["Device_Cooking"])
        self.assertNotIn("Laptop", upgraded["device_types"])

        # A dictionary without the computer categories cannot map a laptop.
        legacy = self.legacy_dictionary()
        storage.atomic_json(storage.DATA_DIR / "catalogue.json", legacy)
        self.assertNotIn("Laptop", catalogue.load_catalogue()["device_types"])

    def test_conflicting_legacy_and_current_shared_definitions_do_not_replace_the_file(self):
        path = storage.ensure_data() / "catalogue.json"
        for kind in ("device", "sensor"):
            with self.subTest(kind=kind):
                dictionary = self.legacy_dictionary()
                if kind == "device":
                    dictionary["device_categories"]["Device_Cooking"] = "A different definition."
                else:
                    dictionary["sensor_categories"]["Sensor_Power"] = {
                        "description": "House meter.", "measurement": "power", "unit": "kW",
                    }
                storage.atomic_json(path, dictionary)
                before = path.read_bytes()
                with self.assertRaises(ValueError):
                    catalogue.load_catalogue()
                self.assertEqual(path.read_bytes(), before)
                with self.assertRaises(ValueError):
                    catalogue.save_catalogue(dictionary)
                self.assertEqual(path.read_bytes(), before)

    def test_unknown_categories_and_wrong_kind_are_rejected(self):
        dictionary = catalogue.default_catalogue()
        for values, kind in ((["cooking"], "device"), (["Device_Cooking"], "sensor"), ("Device_Cooking", "device")):
            with self.subTest(values=values, kind=kind), self.assertRaises(ValueError):
                catalogue.validate_categories(values, kind, dictionary)

    def test_frozen_dictionaries_without_later_built_ins_compare_equal_in_memory(self):
        old = catalogue.default_catalogue()
        del old["device_categories"]["Device_Entrance"]
        del old["device_types"]["Front Door"]
        frozen = json.loads(json.dumps(old))
        self.assertEqual(catalogue.with_later_built_ins(old), catalogue.default_catalogue())
        self.assertEqual(old, frozen)  # The recording's own dictionary is not modified.
        old["device_types"]["Oven"] = ["Device_Cleaning"]
        self.assertNotEqual(catalogue.with_later_built_ins(old), catalogue.default_catalogue())

    def test_later_built_in_category_keeps_a_custom_definition_with_the_same_name(self):
        dictionary = catalogue.default_catalogue()
        dictionary["device_categories"]["Device_Entrance"] = "My own entrance meaning."
        del dictionary["device_types"]["Front Door"]
        storage.atomic_json(storage.ensure_data() / "catalogue.json", dictionary)
        upgraded = catalogue.load_catalogue()
        self.assertEqual(upgraded["device_categories"]["Device_Entrance"], "My own entrance meaning.")
        self.assertEqual(upgraded["device_types"]["Front Door"], ["Device_Entrance"])

    def test_shared_dictionary_customization_round_trips(self):
        dictionary = catalogue.load_catalogue()
        dictionary["device_categories"]["Device_Instrument"] = "Musical instrument."
        dictionary["device_types"]["Piano"] = ["Device_Instrument"]
        catalogue.save_catalogue(dictionary)
        reloaded = catalogue.load_catalogue()
        self.assertEqual(catalogue.categories_for({"type": "Piano"}, "device", reloaded), ["Device_Instrument"])
        self.assertEqual(set(path.name for path in storage.DATA_DIR.iterdir()), {"catalogue.json", "models", "sessions", "reports"})
        self.assertEqual(reloaded["sensor_categories"]["Sensor_Power"]["unit"], "W")
        self.assertEqual(reloaded["sensor_categories"]["Sensor_Weight"]["unit"], "configured")

    def test_invalid_measurements_and_ambiguous_type_names_are_rejected(self):
        dictionary = catalogue.default_catalogue()
        dictionary["sensor_categories"]["Sensor_Power"]["measurement"] = "activity"
        with self.assertRaises(ValueError):
            catalogue.save_catalogue(dictionary)
        dictionary = catalogue.default_catalogue()
        dictionary["device_types"]["oven"] = ["Device_Cleaning"]
        with self.assertRaises(ValueError):
            catalogue.save_catalogue(dictionary)

    def test_category_compatibility_rejects_different_physical_meanings(self):
        source = catalogue.default_catalogue()
        target = catalogue.default_catalogue()
        target["sensor_categories"]["Sensor_Power"]["description"] = "Another meter."
        target["sensor_categories"]["Sensor_Extra"] = {
            "description": "Target-only reading.", "measurement": "generic", "unit": "configured",
        }
        catalogue.validate_catalogue_compatibility(source, target)
        target["sensor_categories"]["Sensor_Power"]["unit"] = "kW"
        with self.assertRaisesRegex(ValueError, "Sensor_Power.*unit"):
            catalogue.validate_catalogue_compatibility(source, target)
        target = catalogue.default_catalogue()
        target["sensor_categories"]["Sensor_Power"]["measurement"] = "temperature"
        with self.assertRaisesRegex(ValueError, "Sensor_Power.*measurement"):
            catalogue.validate_catalogue_compatibility(source, target)

    def test_sessions_preserve_frozen_dictionary_and_label_semantics(self):
        session = self.session()
        storage.save_session(session)
        dictionary = catalogue.load_catalogue()
        dictionary["device_types"]["Oven"] = ["Device_Cleaning"]
        catalogue.save_catalogue(dictionary)
        self.assertEqual(storage.list_sessions(), [session])
        self.assertEqual(storage.list_sessions()[0]["catalogue"]["device_types"]["Oven"], ["Device_Cooking"])

    def test_non_finite_data_does_not_replace_existing_json(self):
        path = self.root / "existing.json"
        storage.atomic_json(path, {"reading": 1})
        for value in (float("inf"), float("nan"), float("-inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                storage.atomic_json(path, {"reading": value})
            self.assertEqual(json.loads(path.read_text()), {"reading": 1})
        session = self.session()
        session["frames"][0]["sensor_states"] = {"meter": {"state": [float("nan")]}}
        with self.assertRaises(ValueError):
            storage.save_session(session)

    def test_json_numeric_overflow_is_rejected_on_read(self):
        path = self.root / "bad.json"
        path.write_text('{"reading":1e9999}', encoding="utf-8")
        with self.assertRaises(ValueError):
            storage.read_json(path)

    def test_failed_atomic_replace_preserves_previous_data_and_cleans_temporary_file(self):
        path = self.root / "model.json"
        storage.atomic_json(path, {"version": 1})
        with patch.object(storage.os, "replace", side_effect=PermissionError("read only")):
            with self.assertRaises(PermissionError):
                storage.atomic_json(path, {"version": 2})
        self.assertEqual(json.loads(path.read_text()), {"version": 1})
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_sessions_reject_invalid_times_and_labels(self):
        for replacement in ({"time_seconds": -1}, {"time_seconds": "0"}, {"labels": "cooking"}):
            session = self.session()
            session["frames"][0].update(replacement)
            with self.subTest(replacement=replacement), self.assertRaises(ValueError):
                storage.save_session(session)
        session = self.session()
        session["frames"][1]["time_seconds"] = 30
        with self.assertRaises(ValueError):
            storage.save_session(session)

    def test_session_categories_are_validated_against_its_own_dictionary(self):
        session = self.session()
        session["frames"][0]["devices"] = [{
            "name": "appliance", "type": "Custom", "categories": ["UnknownCategory"],
        }]
        with self.assertRaisesRegex(ValueError, "Unknown device category"):
            storage.validate_session(session)
        session["catalogue"]["device_categories"]["UnknownCategory"] = "A new target capability."
        self.assertIs(storage.validate_session(session), session)

    def test_safe_model_round_trip_and_invalid_identifiers(self):
        model = {"model_id": "learned-model-1", "schema_version": 1, "estimator": {"trees": []}}
        storage.save_model(model)
        self.assertEqual(storage.load_model(model["model_id"]), model)
        self.assertEqual(storage.list_models(), [model])
        for identifier in ("../escape", "..", "a/b", "a\\b", "", None):
            with self.subTest(identifier=identifier), self.assertRaises(ValueError):
                storage.load_model(identifier)
        session = self.session("../escape")
        with self.assertRaises(ValueError):
            storage.save_session(session)
        self.assertFalse((self.root / "escape.json").exists())


class HARScenarioTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        for key in ("coordinates", "read_walls", "read_sensors", "read_devices", "read_doors", "read_walls_coordinates"):
            self.stack.enter_context(patch.object(read, key, []))
        for key in ("read_room_overrides", "read_har_config"):
            self.stack.enter_context(patch.object(read, key, {}))

    def test_each_house_and_new_scenario_gets_distinct_identity(self):
        first = AppContext(window=None)
        second = AppContext(window=None)
        self.assertNotEqual(first.har_config["house_id"], second.har_config["house_id"])
        before = first.har_config["house_id"]
        with patch("label_layout.forget_canvas_labels"), patch("sensor.reset_temperature_runtime_state"):
            scenario._clear_scenario(first, Mock())
        self.assertNotEqual(first.har_config["house_id"], before)

    def test_failed_recording_save_preserves_scene_before_new_or_load(self):
        ctx = AppContext(window=None, load_active=True, current_file="original.csv")
        original_config = dict(ctx.har_config)
        original_device = Device("oven", 0, 0, "Oven", 1, 0, 0, 1)
        ctx.read_devices = [original_device]
        ctx._learned_har_window = Mock()
        canvas = Mock()
        for operation in (
            lambda: scenario._clear_scenario(ctx, canvas),
            lambda: scenario._load_scenario(ctx, canvas, "replacement.csv"),
        ):
            with patch("har.runtime.finish_recording", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    operation()
            self.assertEqual(ctx.har_config, original_config)
            self.assertEqual(ctx.read_devices, [original_device])
            self.assertEqual(ctx.current_file, "original.csv")
            self.assertTrue(ctx.load_active)
            canvas.delete.assert_not_called()
            ctx._learned_har_window.close.assert_not_called()

    def test_house_editor_closes_only_after_recording_is_saved(self):
        ctx = AppContext(window=None)
        ctx._learned_har_window = Mock()
        events = []
        ctx._learned_har_window.close.side_effect = lambda: events.append("close")
        with patch("har.runtime.finish_recording", side_effect=lambda _: events.append("save")):
            scenario._prepare_har_scene_change(ctx)
        self.assertEqual(events, ["save", "close"])

    def test_csv_round_trip_preserves_identity_categories_and_light_switches(self):
        ctx = AppContext(window=None, load_active=True)
        ctx.har_config.update(house_label="House A", model_id="model-1")
        ctx.read_devices = [
            Device("oven", 0, 0, "Oven", 2000, 0, 0, 2000, categories=["Device_Cooking", "Device_Computer"]),
            Device("lamp", 5, 5, "Smart Light", 10, 0, 0, 10, light_control="automatic",
                   light_switches=[LightSwitch("wall switch", 100, 50, "lamp")], categories=[]),
            Device("other", 10, 10, "Microwave", 1000, 0, 0, 1000),
        ]
        ctx.read_sensors = [Sensor("pir", 0, 0, "PIR", 0, 1, 1, 0, categories=["Sensor_Presence"])]
        path = self.root / "house.csv"
        path.write_text(scenario._serialize_scenario(ctx), encoding="utf-8")
        _, _, sensors, devices, _ = read.read_coordinates_from_file(path)
        self.assertEqual(read.read_har_config, ctx.har_config)
        self.assertEqual(devices[0].categories, ["Device_Cooking", "Device_Computer"])
        self.assertEqual(devices[1].categories, [])
        self.assertIsNone(devices[2].categories)
        self.assertEqual(sensors[0].categories, ["Sensor_Presence"])
        self.assertEqual(devices[1].light_control, "automatic")
        self.assertEqual(devices[1].light_switches, ctx.read_devices[1].light_switches)

    def test_legacy_csv_explicit_categories_remain_usable_with_current_dictionary(self):
        ctx = AppContext(window=None, load_active=True)
        ctx.read_devices = [Device(
            "old oven", 0, 0, "Oven", 2000, 0, 0, 2000, categories=["DeviceCooking"],
        )]
        ctx.read_sensors = [Sensor(
            "old meter", 0, 0, "Smart Meter", 0, 2000, 1, 0,
            associated_device="old oven", categories=["SensorPower"],
        )]
        path = self.root / "legacy-categories.csv"
        path.write_text(scenario._serialize_scenario(ctx), encoding="utf-8")

        _, _, sensors, devices, _ = read.read_coordinates_from_file(path)

        dictionary = catalogue.default_catalogue()
        self.assertEqual(catalogue.categories_for(devices[0], "device", dictionary), ["Device_Cooking"])
        self.assertEqual(catalogue.categories_for(sensors[0], "sensor", dictionary), ["Sensor_Power"])

    def test_load_restores_saved_identity_and_legacy_load_creates_a_new_one(self):
        config = storage.new_house_config()
        path = self.root / "house.csv"
        import csv
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["HAR metadata"])
            writer.writerow(["config", json.dumps(config)])
        ctx = AppContext(window=None)
        with ExitStack() as local:
            for name in ("draw_points", "draw_walls", "draw_sensors", "draw_devices", "draw_doors"):
                local.enter_context(patch.object(scenario, name))
            local.enter_context(patch("utils.refresh_pir_fov"))
            local.enter_context(patch("utils.set_pir_fov_sources"))
            local.enter_context(patch("app.ui.rooms.refresh_rooms"))
            local.enter_context(patch("app.ui.bindings.autostart_bound_ip_loggers"))
            local.enter_context(patch("app.ui.bindings.autostart_bound_gpio_loggers"))
            scenario._load_scenario(ctx, Mock(), str(path))
            self.assertEqual(ctx.har_config, config)
            path.write_text("Devices\nold,0,0,Oven,100,0,0,100,0,1\n", encoding="utf-8")
            scenario._load_scenario(ctx, Mock(), str(path))
        self.assertNotEqual(ctx.har_config["house_id"], config["house_id"])
        self.assertIsNone(ctx.read_devices[0].categories)

    def test_custom_categories_and_object_names_are_safely_quoted(self):
        ctx = AppContext(window=None, load_active=True)
        path = self.root / "quoted.csv"
        for newline in ("\n", "\r\n", "\r"):
            with self.subTest(newline=repr(newline)):
                ctx.read_devices = [Device(f'device,"a"{newline}row', 0, 0, "Custom", 1, 0, 0, 1,
                                           categories=['Custom,"category"'])]
                with patch.object(scenario, "ask_confirmation", return_value=True), \
                        patch.object(scenario.messagebox, "showinfo"):
                    self.assertTrue(scenario._write_scenario(ctx, path))
                *_, devices, doors = read.read_coordinates_from_file(path)
                self.assertEqual(devices[0].name, ctx.read_devices[0].name)
                self.assertEqual(devices[0].categories, ctx.read_devices[0].categories)


if __name__ == "__main__":
    unittest.main()
