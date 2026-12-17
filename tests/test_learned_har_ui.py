"""UI workflow checks; real Tk tests opt in with SIMULATOR_GUI_TESTS=1."""
from copy import deepcopy
from datetime import datetime, timezone
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import patch

from app.context import AppContext
from app.ui.learned_har import (
    LearnedHARWindow, ModelNameDialog, format_evaluation, model_display_names,
    parse_labels, suggested_model_name, training_house_name, validate_model_name,
)
from har import catalogue, storage
from models import Device, Sensor
from tests.test_tk_smoke import pump_events


class LearnedHARPresentationTests(unittest.TestCase):
    def test_suggested_model_name_leaves_the_suffix_for_the_user(self):
        now = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
        self.assertEqual(suggested_model_name("  Casa   A  ", "3c5e83fe325946de", now=now), "Casa_A_[3c5e83fe]_2026-11-18_")
        self.assertEqual(suggested_model_name("  ", "another-house", now=now), "House_[another-]_2026-11-18_")

    def test_current_source_uses_scenario_name_when_har_label_is_still_house(self):
        ctx = SimpleNamespace(har_config={"house_id": "source", "house_label": "House"}, current_file="/saved/Casa_A.csv")
        sessions = [{"house_id": "source", "house_label": "House", "partition": "source"}]
        self.assertEqual(training_house_name(ctx, sessions, "source", edited_name="House"), "Casa_A")
        self.assertEqual(training_house_name(ctx, sessions, "source", edited_name="Casa rinominata"), "Casa rinominata")
        ctx.har_config["house_label"] = "Explicit name"
        self.assertEqual(training_house_name(ctx, sessions, "source"), "Explicit name")

    def test_open_target_name_and_id_do_not_replace_the_selected_source(self):
        ctx = SimpleNamespace(har_config={"house_id": "target", "house_label": "Casa_B"}, current_file="/saved/Casa_B.csv")
        sessions = [{"house_id": "source", "house_label": "Casa_A", "partition": "source"},
                    {"house_id": "target", "house_label": "Casa_B", "partition": "target"}]
        self.assertEqual(training_house_name(ctx, sessions, "source", edited_name="Casa_B"), "Casa_A")
        sessions[0]["house_label"] = "House"
        self.assertEqual(training_house_name(ctx, sessions, "source", edited_name="Casa_B"), "House")

    def test_custom_recorded_source_name_takes_priority_over_generic_current_label(self):
        ctx = SimpleNamespace(har_config={"house_id": "source", "house_label": "House"}, current_file="/saved/Copy.csv")
        sessions = [{"house_id": "source", "house_label": "Casa_A", "partition": "source"}]
        self.assertEqual(training_house_name(ctx, sessions, "source", edited_name="House"), "Casa_A")

    def test_custom_names_are_free_text_and_empty_or_duplicate_names_are_rejected(self):
        self.assertEqual(validate_model_name("  Prova caffè / PIR  "), "Prova caffè / PIR")
        for value in (None, "", "  ", "two\nlines", "null\0character", "Existing"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_model_name(value, ["Existing"])

    def test_plain_activity_label_formats_each_comparison_result_separately(self):
        from activity import _learned_activity_text

        text = _learned_activity_text({"comparisons": {
            "random_forest": {"status": "ready", "activities": ["cooking"], "confidence": .9},
            "gradient_boosting": {"status": "ready", "activities": ["relaxing"], "confidence": .8},
        }})
        self.assertIn("Random Forest:\nActivities (ML): cooking\nModel confidence: 90%", text)
        self.assertIn("Gradient Boosting:\nActivities (ML): relaxing\nModel confidence: 80%", text)

    def test_labels_are_multiple_observed_activities(self):
        self.assertEqual(parse_labels(" cooking, relaxing, cooking,  "), ["cooking", "relaxing"])
        self.assertEqual(parse_labels(""), [])

    def test_model_names_use_source_metadata_or_source_recordings_and_creation_order(self):
        models = [
            {"model_id": "later", "source_house_id": "source-a", "created_at": "2026-10-28T13:00:00+00:00"},
            {"model_id": "first", "source_house_id": "source-a", "created_at": "2026-10-28T12:00:00+00:00"},
            {"model_id": "next-day", "source_house_id": "source-a", "created_at": "2026-10-29T12:00:00+00:00"},
            {"model_id": "other", "source_house_id": "source-b", "source_house_label": "House B",
             "created_at": "2026-10-28T12:00:00+00:00"},
        ]
        sessions = [
            {"house_id": "source-a", "house_label": "House A", "partition": "source"},
            {"house_id": "source-a", "house_label": "Wrong target label", "partition": "target"},
            {"house_id": "source-b", "house_label": "Old house name", "partition": "source"},
        ]
        before = deepcopy((models, sessions))
        expected = {
            "first": "House_A_2026-10-28_001", "later": "House_A_2026-10-28_002",
            "next-day": "House_A_2026-10-29_001", "other": "House_B_2026-10-28_001",
        }
        self.assertEqual(model_display_names(models, sessions), expected)
        self.assertEqual(model_display_names(list(reversed(models)), list(reversed(sessions))), expected)
        self.assertEqual((models, sessions), before)

    def test_model_names_keep_saved_names_and_disambiguate_same_visible_house_names(self):
        models = [
            {"model_id": "legacy", "source_house_id": "a", "source_house_label": "House A",
             "created_at": "2026-10-28T12:00:00+00:00"},
            {"model_id": "saved", "source_house_id": "a", "source_house_label": "House A",
             "created_at": "2026-10-28T13:00:00+00:00", "display_name": "House_A_2026-10-28_002"},
            {"model_id": "fresh", "source_house_id": "a", "source_house_label": "House A",
             "created_at": "2026-10-28T14:00:00+00:00"},
            {"model_id": "different-house", "source_house_id": "b", "source_house_label": "House_A",
             "created_at": "2026-10-28T15:00:00+00:00"},
            {"model_id": "unicode", "source_house_id": "c", "source_house_label": "  Mia   càsa  ",
             "created_at": "2026-10-28T12:00:00+00:00"},
            {"model_id": "unknown", "source_house_id": "d"},
        ]
        before = deepcopy(models)
        names = model_display_names(models, [])
        self.assertEqual(names["legacy"], "House_A_2026-10-28_001")
        self.assertEqual(names["saved"], "House_A_2026-10-28_002")
        self.assertEqual(names["fresh"], "House_A_2026-10-28_003")
        self.assertEqual(names["different-house"], "House_A_2026-10-28_004")
        self.assertEqual(names["unicode"], "Mia_càsa_2026-10-28_001")
        self.assertEqual(names["unknown"], "Unknown_house_undated_001")
        self.assertEqual(len(set(names.values())), len(models))
        self.assertEqual(models, before)

    def test_model_names_have_deterministic_ties_and_safe_missing_metadata_fallbacks(self):
        models = [
            {"model_id": "b", "source_house_id": "unknown", "created_at": "invalid"},
            {"model_id": "a", "source_house_id": "unknown", "created_at": None},
            {"model_id": "c", "source_house_id": "unknown", "display_name": "Kept readable name"},
            {"model_id": "d", "source_house_id": "unknown", "display_name": "Kept readable name"},
        ]
        names = model_display_names(models, [
            {"house_id": "unknown", "partition": "target", "house_label": "Not the source name"},
        ])
        self.assertEqual(names["a"], "Unknown_house_undated_001")
        self.assertEqual(names["b"], "Unknown_house_undated_002")
        self.assertEqual(names["c"], "Kept readable name")
        self.assertEqual(len(set(names.values())), len(models))
        self.assertEqual(model_display_names(list(reversed(models)), []), names)

    def test_report_distinguishes_evaluation_from_confidence(self):
        text = format_evaluation({"labelled_samples": 10, "exact_match_accuracy": .8,
                                  "micro_f1": .9, "test_houses": ["target"],
                                  "excluded_source_sessions": 3,
                                  "per_activity_coverage": {"cooking": .8},
                                  "per_activity": {"cooking": {"precision": 1, "recall": .75, "f1": .86}}})
        self.assertIn("Exact activity-set accuracy: 80.0%", text)
        self.assertIn("cooking: precision 100.0%", text)
        self.assertIn("coverage 80.0%", text)
        self.assertIn("Source sessions excluded: 3", text)

    def test_comparison_report_names_both_algorithms_and_includes_f1_and_coverage(self):
        scores = {"labelled_samples": 10, "micro_f1": .8, "macro_f1": .7, "coverage": .9}
        text = format_evaluation({"algorithms": {"random_forest": scores, "gradient_boosting": scores}})
        self.assertIn("Random Forest:\n", text)
        self.assertIn("Gradient Boosting:\n", text)
        self.assertEqual(text.count("Macro F1: 70.0%"), 2)
        self.assertEqual(text.count("Coverage (activity decisions made): 90.0%"), 2)
        self.assertIn("Record labelled target sessions", format_evaluation({"labelled_samples": 0}))
        self.assertIn("SYNTHETIC DEMONSTRATION", format_evaluation({"labelled_samples": 10, "scope": "synthetic"}))
        self.assertIn("DATA ORIGIN UNVERIFIED", format_evaluation({"labelled_samples": 10, "scope": "human-labelled"}))


@unittest.skipUnless(os.environ.get("SIMULATOR_GUI_TESTS") == "1", "Set SIMULATOR_GUI_TESTS=1 for real Tk tests")
class LearnedHARWindowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(patch.stopall)
        self.ask_name = patch("app.ui.learned_har.ask_model_name", return_value="My test model").start()
        patch.object(storage, "DATA_DIR", Path(self.temp.name)).start()
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        self.root.withdraw()
        self.errors = []
        self.root.report_callback_exception = lambda _type, error, _trace: self.errors.append(error)
        self.addCleanup(self.close_root)
        self.oven = Device("source_oven", 20, 20, "Oven", 1000, 0, 1000, 1000)
        self.pir = Sensor("source_motion", 30, 30, "PIR", 0, 1, 1, 0)
        self.ctx = AppContext(window=self.root, load_active=True)
        self.ctx.read_devices = [self.oven]
        self.ctx.read_sensors = [self.pir]
        self.ui = LearnedHARWindow(self.ctx)
        self.pump()

    def close_root(self):
        if self.root.winfo_exists():
            for job in self.root.tk.splitlist(self.root.tk.call("after", "info")):
                self.root.tk.call("after", "cancel", job)
            self.root.destroy()

    def pump(self):
        pump_events(self.root)
        self.assertEqual(self.errors, [])

    def test_source_input_warning_is_displayed_on_tk_thread_before_fitting_can_continue(self):
        import threading
        import time

        rendered = threading.Event()
        main_thread = threading.get_ident()
        seen = []
        report = {"warnings": [{"activity": "relaxing", "message": "Relaxing inputs also occur without a tracked activity."}]}
        original = self.ui._apply_input_diagnostics

        def display(value):
            original(value)
            seen.append(threading.get_ident())
            rendered.set()

        def job():
            self.ui._report_input_diagnostics(report)
            self.assertTrue(rendered.is_set())
            return True

        with patch.object(self.ui, "_apply_input_diagnostics", side_effect=display):
            self.ui._run_worker(job, lambda _result: None)
            deadline = time.monotonic() + 5
            while self.ui._busy and time.monotonic() < deadline:
                self.pump()
                time.sleep(.01)
        self.assertFalse(self.ui._busy)
        self.assertEqual(seen, [main_thread])
        self.assertIn("Relaxing inputs", self.ui.report_text.get("1.0", "end-1c"))

    def interact_with_name_dialog(self, callback, *, existing_names=()):
        def interact():
            dialog = next(child for child in self.ui.window.winfo_children() if isinstance(child, ModelNameDialog))
            try:
                callback(dialog)
            finally:
                if dialog.winfo_exists():
                    dialog.cancel()

        self.ui.window.after(50, interact)
        result = ModelNameDialog(self.ui.window, "Source_[3c5e83fe]_2026-11-18_", existing_names).result
        self.pump()
        return result

    def test_name_dialog_appends_at_the_end_and_allows_replacing_everything(self):
        def append(dialog):
            self.assertEqual(dialog.entry.get(), "Source_[3c5e83fe]_2026-11-18_")
            self.assertEqual(dialog.entry.index(tk.INSERT), len(dialog.entry.get()))
            self.assertFalse(dialog.entry.selection_present())
            dialog.entry.insert(tk.INSERT, "PIR")
            dialog.ok()
        self.assertEqual(self.interact_with_name_dialog(append), "Source_[3c5e83fe]_2026-11-18_PIR")

        def replace(dialog):
            dialog.entry.delete(0, tk.END)
            dialog.entry.insert(0, "Completely custom name")
            dialog.ok()
        self.assertEqual(self.interact_with_name_dialog(replace), "Completely custom name")

    def test_name_dialog_keeps_invalid_names_editable_and_supports_cancel(self):
        def correct(dialog):
            dialog.name.set(" ")
            dialog.ok()
            self.assertTrue(dialog.winfo_exists())
            self.assertIn("Enter a model name", dialog.error.get())
            dialog.name.set("Existing")
            dialog.ok()
            self.assertIn("already uses", dialog.error.get())
            dialog.name.set("New name")
            dialog.ok()
        self.assertEqual(self.interact_with_name_dialog(correct, existing_names=["Existing"]), "New name")
        self.assertIsNone(self.interact_with_name_dialog(lambda dialog: dialog.cancel()))

    def test_cancelled_name_does_not_start_training_or_write_files(self):
        self.ui.source_houses = {"Source": "source_house"}
        self.ui.source.set("Source")
        self.ask_name.return_value = None
        with patch.object(self.ui, "_run_worker") as worker, \
                patch.object(storage, "list_sessions") as read_sessions, patch.object(storage, "save_model") as save:
            self.ui.train()
        worker.assert_not_called()
        read_sessions.assert_not_called()
        save.assert_not_called()
        self.assertIn("cancelled", self.ui.status.get())

    def test_model_name_suggestion_uses_current_house_file_and_persistent_house_id(self):
        identifier = "3c5e83fe325946de83e6bf21437dca9d"
        self.ctx.har_config.update(house_id=identifier, house_label="House")
        self.ctx.current_file = str(Path(self.temp.name) / "Casa_A.csv")
        self.ui.house_name.set("House")
        self.ui.sessions = [{"house_id": identifier, "house_label": "House", "partition": "source"}]
        self.ui.source_houses = {"House": identifier}
        self.ui.source.set("House")
        self.ask_name.return_value = None
        self.ui.train()
        self.assertRegex(self.ask_name.call_args.kwargs["initial_name"], r"^Casa_A_\[3c5e83fe\]_\d{4}-\d{2}-\d{2}_$")
        self.assertEqual(self.ctx.har_config["house_id"], identifier)
        self.assertFalse(self.ui._busy)

    def select_object(self, name):
        key = next(key for key, (_, obj) in self.ui.objects.items() if obj.name == name)
        self.ui.object_tree.selection_set(key)
        self.ui._select_object()
        self.pump()

    def choose_categories(self, names):
        self.ui.category_list.selection_clear(0, tk.END)
        for index in range(self.ui.category_list.size()):
            if self.ui.category_list.get(index) in names:
                self.ui.category_list.selection_set(index)

    def test_categories_are_shared_type_defaults_without_activity_assignment(self):
        self.select_object("source_oven")
        self.assertEqual(self.ui._chosen_categories(), ["Device_Cooking"])
        self.choose_categories(["Device_Cooking", "Device_Cleaning"])
        self.ui.apply_categories()
        self.assertEqual(set(self.oven.categories), {"Device_Cooking", "Device_Cleaning"})
        self.ui.save_type_defaults()
        self.assertIsNone(self.oven.categories)
        other_oven = Device("another_house_oven", 0, 0, "Oven", 1000, 0, 1000, 1000)
        self.assertEqual(set(catalogue.categories_for(other_oven, "device")), {"Device_Cooking", "Device_Cleaning"})
        self.assertNotIn("activities", catalogue.load_catalogue())
        self.ui.new_kind.set("sensor")
        self.ui.new_category.set("Sensor_DoorPresence")
        self.ui.new_description.set("Presence at a doorway")
        self.ui.new_measurement.set("presence")
        self.ui.new_unit.set("binary")
        self.ui.add_category()
        self.assertEqual(catalogue.load_catalogue()["sensor_categories"]["Sensor_DoorPresence"]["measurement"], "presence")
        self.select_object("source_motion")
        self.choose_categories([])
        self.ui.apply_categories()
        self.assertEqual(self.pir.categories, [])

    def test_ground_truth_requires_explicit_no_activity_and_identity_cannot_change_mid_recording(self):
        calls = []
        with patch("har.runtime.set_recording_labels", side_effect=lambda ctx, labels: calls.append(labels)), \
                patch("har.runtime.recording_status", return_value={"recording": True, "frames": 4, "labels": None}):
            with self.assertRaisesRegex(ValueError, "Enter an activity"):
                self.ui.apply_labels()
            self.ui.labels.set("cooking, relaxing")
            self.ui.apply_labels()
            self.assertEqual(calls[-1], ["cooking", "relaxing"])
            self.ui.no_activity.set(True)
            with self.assertRaisesRegex(ValueError, "Clear activity"):
                self.ui.apply_labels()
            self.ui.labels.set("")
            self.ui.apply_labels()
            self.assertEqual(calls[-1], [])
            self.ui.house_name.set("Copied house")
            with self.assertRaisesRegex(ValueError, "Stop and save"):
                self.ui.new_identity()
            self.select_object("source_oven")
            self.choose_categories([])
            with self.assertRaisesRegex(ValueError, "Stop and save"):
                self.ui.apply_categories()
            self.assertIsNone(self.oven.categories)
        self.ui.house_name.set("Target house")
        self.ui.new_identity()
        self.assertEqual(self.ctx.har_config["house_label"], "Target house")
        self.assertIsNone(self.ctx.har_config["model_id"])

    def test_worker_returns_to_main_thread_and_saved_model_activates(self):
        seen = []
        self.ui._run_worker(lambda: {"answer": 42}, lambda value: seen.append(value))
        deadline = time.monotonic() + 5
        while not seen and time.monotonic() < deadline:
            self.pump()
            time.sleep(.02)
        self.assertEqual(seen, [{"answer": 42}])
        self.assertFalse(self.ui._busy)
        saved = {"model_id": "test_model", "source_house_id": "source_house", "catalogue": catalogue.load_catalogue()}
        storage.save_model(saved)
        self.ui.refresh_data()
        with patch("har.learning.validate_model", return_value=saved):
            self.ui.activate_model()
        self.assertEqual(self.ctx.har_config["model_id"], "test_model")
        self.ui.deactivate_model()
        self.assertIsNone(self.ctx.har_config["model_id"])

    def test_opening_uses_only_metadata_and_preserves_names_counts_and_active_selection(self):
        dictionary = catalogue.load_catalogue()
        storage.save_session({"schema_version": 1, "session_id": "fast-session", "house_id": "source-house",
                              "house_label": "Source house", "partition": "source", "catalogue": dictionary,
                              "frames": []}, compact=True)
        storage.save_model({"model_id": "fast-model", "source_house_id": "source-house",
                            "display_name": "Saved model", "trees": []})
        self.ctx.har_config["model_id"] = "fast-model"
        self.ui.close()
        with patch.object(storage, "list_sessions", side_effect=AssertionError("Full sessions loaded while opening")), \
                patch.object(storage, "list_models", side_effect=AssertionError("Full models loaded while opening")), \
                patch.object(storage, "validate_session", side_effect=AssertionError("Frames validated while opening")):
            self.ui = LearnedHARWindow(self.ctx)
            self.pump()
            self.ui.refresh_data()
        self.assertEqual(self.ui.source_houses[self.ui.source.get()], "source-house")
        self.assertEqual(self.ui.model_choices[self.ui.model.get()], "fast-model")
        self.assertIn("Saved model", self.ui.model_status.get())
        self.assertEqual(self.ui.session_summary.get(), "Source sessions: 1 · Target sessions in other houses: 0")
        self.assertNotIn("frames", self.ui.sessions[0])

    def test_session_loading_keeps_tk_responsive_and_reports_read_errors(self):
        self.ui.source_houses = {"Source": "source_house"}
        self.ui.source.set("Source")
        main_thread = threading.get_ident()
        loading, release, heartbeat = threading.Event(), threading.Event(), threading.Event()

        def slow_read():
            self.assertNotEqual(threading.get_ident(), main_thread)
            loading.set()
            if not release.wait(5):
                raise AssertionError("The UI did not release the test reader")
            raise OSError("Recording read failed in test")

        with patch.object(storage, "list_sessions", side_effect=slow_read):
            try:
                self.ui.train()
                deadline = time.monotonic() + 3
                while not loading.is_set() and time.monotonic() < deadline:
                    self.pump()
                    time.sleep(.01)
                self.assertTrue(loading.is_set())
                self.assertTrue(self.ui._busy)
                self.ui.window.after(0, heartbeat.set)
                self.pump()
                self.assertTrue(heartbeat.is_set())
            finally:
                release.set()
            deadline = time.monotonic() + 3
            while self.ui._busy and time.monotonic() < deadline:
                self.pump()
                time.sleep(.01)
        self.assertFalse(self.ui._busy)
        self.assertIn("Recording read failed in test", self.ui.status.get())
        self.assertEqual(str(self.ui.train_button.cget("state")), "normal")

    def test_readable_legacy_model_choices_preserve_selection_ids_and_saved_files(self):
        dictionary = catalogue.load_catalogue()
        session_path = storage.save_session({
            "schema_version": 1, "session_id": "legacy-source-session", "house_id": "source-house",
            "house_label": "House A", "partition": "source", "catalogue": dictionary, "frames": [],
        })
        first_id, selected_id, added_id = "a" * 32, "b" * 32, "c" * 32
        models = [
            {"model_id": first_id, "source_house_id": "source-house", "catalogue": dictionary,
             "created_at": "2026-10-28T12:00:00+00:00"},
            {"model_id": selected_id, "source_house_id": "source-house", "catalogue": dictionary,
             "created_at": "2026-10-28T13:00:00+00:00"},
        ]
        paths = [storage.save_model(model) for model in models]
        original_files = {path: path.read_bytes() for path in [*paths, session_path]}
        self.ctx.har_config.update(house_label="House B", model_id=selected_id)
        config_before = self.ctx.har_config.copy()
        self.ui.refresh_data()
        self.assertEqual(set(self.ui.model_choices), {"House_A_2026-10-28_001", "House_A_2026-10-28_002"})
        choice = next(label for label, identifier in self.ui.model_choices.items() if identifier == selected_id)
        self.ui.model.set(choice)
        with patch("har.learning.validate_model", side_effect=lambda model: model):
            self.ui.activate_button.invoke()
        self.assertIn(choice, self.ui.model_status.get())
        self.assertNotIn(selected_id, self.ui.model_status.get())
        self.assertEqual(self.ctx.har_config, config_before)

        # Adding an earlier legacy model can renumber fallback labels; selection
        # must continue to identify the same model rather than follow its old text.
        added = dict(models[0], model_id=added_id, created_at="2026-10-28T12:30:00+00:00")
        storage.save_model(added)
        self.ui.refresh_data()
        self.assertEqual(self.ui.model_choices[self.ui.model.get()], selected_id)
        self.assertIn(self.ui.model.get(), self.ui.model_status.get())
        self.ui.close()
        self.ui = LearnedHARWindow(self.ctx)
        self.pump()
        active_name = next(label for label, identifier in self.ui.model_choices.items() if identifier == selected_id)
        self.assertIn(active_name, self.ui.model_status.get())
        self.assertEqual(self.ctx.har_config, config_before)
        for path, content in original_files.items():
            self.assertEqual(path.read_bytes(), content)
        self.assertEqual({path.name for path in (storage.DATA_DIR / "models").glob("*.json")}, {
            f"{first_id}.json", f"{selected_id}.json", f"{added_id}.json",
        })

    def test_recording_can_start_paused_and_saves_unlabelled_and_labelled_frames(self):
        from types import SimpleNamespace
        from har.runtime import current_runtime, process_frame

        self.ui.house_name.set("Recorded source")
        with self.assertRaisesRegex(ValueError, "Simulation → Manual"):
            self.ui.start_recording()
        self.ctx.timer_app_instance = SimpleNamespace(is_running=False)
        self.ui.start_recording()
        process_frame({}, current_runtime(self.ctx), {}, 0, house_state=self.ctx.house_state)
        self.ui.labels.set("cooking")
        self.ui.apply_labels()
        process_frame({}, current_runtime(self.ctx), {}, 60, house_state=self.ctx.house_state)
        self.ui.stop_recording()
        sessions = storage.list_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["house_label"], "Recorded source")
        self.assertIsNone(sessions[0]["frames"][0]["labels"])
        self.assertEqual(sessions[0]["frames"][1]["labels"], ["cooking"])
        self.assertEqual(str(self.ui.stop_button.cget("state")), "disabled")

    def test_real_source_training_target_evaluation_and_activation(self):
        self.ask_name.return_value = "My entirely custom comparison"
        dictionary = catalogue.load_catalogue()
        self.ctx.har_config.update(house_id="target_house", house_label="Target")
        for index in range(4):
            source = index < 3
            frames = []
            for tick in range(12):
                on = int(tick >= 6)
                frames.append({
                    "time_seconds": tick * (60 + index * 5), "labels": ["cooking"] if on else [],
                    "devices": [{"name": "oven" if source else "renamed_microwave", "type": "Oven" if source else "Microwave",
                                 "x": 0, "y": 0, "categories": ["Device_Cooking"], "state": on,
                                 "power": 1000 if source else 700, "max_consumption": 1000 if source else 700,
                                 "current_consumption": on * (1000 if source else 700)}],
                    "sensors": [], "sensor_states": {}, "rooms": [],
                })
            storage.save_session({
                "schema_version": 1, "session_id": f"session_{index}", "simulation_session_id": f"simulation_{index}",
                "house_id": "source_house" if source else "target_house", "house_label": "Source" if source else "Target",
                "partition": "source" if source else "target", "catalogue": dictionary, "frames": frames,
            })
        self.ui.refresh_data()
        main_thread = threading.get_ident()
        read_sessions, read_models = storage.list_sessions, storage.list_models

        def background_read(reader):
            self.assertNotEqual(threading.get_ident(), main_thread, "Experiment file I/O ran on the Tk thread")
            return reader()

        with patch.object(storage, "list_sessions", side_effect=lambda: background_read(read_sessions)), \
                patch.object(storage, "list_models", side_effect=lambda: background_read(read_models)):
            self.ui.train()
            deadline = time.monotonic() + 30
            while self.ui._busy and time.monotonic() < deadline:
                self.pump()
                time.sleep(.02)
        self.assertFalse(self.ui._busy)
        self.assertIn("Training completed", self.ui.status.get())
        self.assertIn("Labelled test observations: 12", self.ui.report_text.get("1.0", tk.END))
        self.ui.activate_model()
        model = storage.load_model(self.ctx.har_config["model_id"])
        self.assertEqual(model["kind"], "activity_model_comparison")
        self.assertEqual(set(model["models"]), {"random_forest", "gradient_boosting"})
        for name in ("Random Forest", "Gradient Boosting"):
            self.assertIn(name, self.ui.report_text.get("1.0", tk.END))
        self.assertIn("Source validation (model comparison)", self.ui.report_text.get("1.0", tk.END))
        self.assertIn("PIR object context observed in 0/", self.ui.report_text.get("1.0", tk.END))
        self.assertIn("Record new sessions", self.ui.report_text.get("1.0", tk.END))
        self.assertEqual(model["source_house_id"], "source_house")
        self.assertEqual(model["source_house_label"], "Source")
        self.assertEqual(model["display_name"], "My entirely custom comparison")
        self.assertRegex(self.ask_name.call_args.kwargs["initial_name"], r"^Source_\[source_h\]_\d{4}-\d{2}-\d{2}_$")
        self.assertIn(model["display_name"], self.ui.model_status.get())
        self.assertEqual(self.ui.model_choices[self.ui.model.get()], model["model_id"])
        model_path = storage.DATA_DIR / "models" / f"{model['model_id']}.json"
        self.assertTrue(model_path.is_file())
        self.assertTrue(storage.sensor_csv_path(model_path).is_file())
        self.assertTrue(list((storage.DATA_DIR / "reports").glob("*_evaluation.json")))
        dictionary["device_categories"]["Device_Defrosting"] = "Additional appliance capability."
        catalogue.save_catalogue(dictionary)
        self.oven.categories = ["Device_Cooking", "Device_Defrosting"]
        self.ui.activate_model()
        self.assertIn("Extra categories unused", self.ui.status.get())
        self.ui.deactivate_model()
        dictionary["sensor_categories"]["Sensor_Power"]["unit"] = "kW"
        catalogue.save_catalogue(dictionary)
        with self.assertRaises(ValueError):
            self.ui.activate_model()
        self.assertIsNone(self.ctx.har_config["model_id"])

    def test_synthetic_demo_is_explicit_repeatable_and_does_not_change_current_house(self):
        config_before = self.ctx.har_config.copy()
        self.ui.add_demo_sessions()
        self.assertEqual(len(storage.list_sessions()), 10)
        self.assertEqual(self.ui.source_houses[self.ui.source.get()], "demo-source")
        self.assertIn("Synthetic demonstration only", self.ui.report_text.get("1.0", tk.END))
        self.assertEqual(self.ctx.har_config, config_before)
        self.ui.add_demo_sessions()
        sessions = storage.list_sessions()
        self.assertEqual(len(sessions), 10)
        self.assertTrue(all(session.get("provenance") == "scripted-synthetic" for session in sessions))

    def test_layout_keeps_primary_controls_inside_minimum_window(self):
        self.ui.window.geometry("900x650")
        for tab in (self.ui.category_tab, self.ui.record_tab, self.ui.train_tab):
            self.ui.tabs.select(tab)
            self.pump()
            for widget in (self.ui.category_list,) if tab is self.ui.category_tab else \
                    (self.ui.start_button, self.ui.stop_button) if tab is self.ui.record_tab else \
                    (self.ui.train_button, self.ui.activate_button, self.ui.evaluate_button, self.ui.demo_button):
                bottom = widget.winfo_rooty() + widget.winfo_height()
                self.assertLessEqual(bottom, self.ui.window.winfo_rooty() + self.ui.window.winfo_height())
                self.assertGreater(widget.winfo_width(), 1)
