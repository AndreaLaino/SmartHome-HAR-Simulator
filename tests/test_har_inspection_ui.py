"""Real Tk workflows for editable house probes and optional tree export."""

from copy import deepcopy
import os
from pathlib import Path
import tempfile
import threading
import time
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import patch

from app.context import AppContext
from app.ui.har_comparison import open_house_comparison
from app.ui.learned_har import LearnedHARWindow, ModelNameDialog
from har import storage
from har.demo import demo_sessions
from har.inspection import TwoHouseProbe, house_from_session
from har.learning import train_comparison
from models import Device, Sensor
from tests.test_tk_smoke import pump_events


class _HARWindowTestSupport:
    @classmethod
    def setUpClass(cls):
        cls.sessions = demo_sessions()
        cls.model = train_comparison(cls.sessions, "demo-source", window_seconds=60)
        cls.model["display_name"] = "Frozen source model"

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        data_patch = patch.object(storage, "DATA_DIR", Path(self.temporary.name))
        data_patch.start()
        self.addCleanup(data_patch.stop)
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.errors = []
        self.root.report_callback_exception = lambda _type, error, _trace: self.errors.append(error)
        for session in self.sessions:
            storage.save_session(session)
        storage.save_model(self.model)
        self.ctx = AppContext(window=self.root, load_active=True)
        self.ctx.read_devices = [Device("open_oven", 20, 20, "Oven", 1000, 0, 0, 1000)]
        self.ctx.read_sensors = [Sensor("open_pir", 30, 30, "PIR", 0, 1, 1, 0)]
        self.ui = self.make_ui()
        self.addCleanup(self.ui.close)
        self.pump()

    def pump(self):
        pump_events(self.root)
        self.assertEqual(self.errors, [])

    def wait(self):
        deadline = time.monotonic() + 30
        while self.ui._busy and time.monotonic() < deadline:
            self.pump()
            time.sleep(.02)
        self.assertFalse(self.ui._busy, self.ui.status.get())
        self.pump()


@unittest.skipUnless(os.environ.get("SIMULATOR_GUI_TESTS") == "1", "Set SIMULATOR_GUI_TESTS=1 for real Tk tests")
class HARInspectionWindowTests(_HARWindowTestSupport, unittest.TestCase):
    def make_ui(self):
        # A non-power numeric channel continues to exercise the inline editor.
        sessions = deepcopy(self.sessions)
        for session in sessions:
            for frame in session["frames"]:
                frame["sensors"].append({"name": "probe-flow", "type": "Water Flow", "x": 0, "y": 0,
                                         "min_val": 0, "max_val": 100, "state": 20, "categories": ["Sensor_WaterFlow"]})
                frame["sensor_states"]["probe-flow"] = {"state": [20]}
                frame["sensors"].append({"name": "probe-temperature", "type": "Temperature", "x": 80, "y": 80,
                                         "min_val": 0, "max_val": 100, "state": 20,
                                         "associated_device": frame["devices"][0]["name"],
                                         "categories": ["Sensor_Temperature"]})
                frame["sensor_states"]["probe-temperature"] = {"state": [20]}
                frame["sensors"].append({"name": "ambient-temperature", "type": "Temperature", "x": 0, "y": 100,
                                         "min_val": 0, "max_val": 100, "state": 20,
                                         "categories": ["Sensor_Temperature"]})
                frame["sensor_states"]["ambient-temperature"] = {"state": [20]}
                frame["devices"].append({"name": "temperature-only-appliance", "type": "Oven", "x": 10, "y": 100,
                                         "power": 1000, "min_consumption": 0, "max_consumption": 1000,
                                         "categories": ["Device_Cooking"]})
                frame["sensors"].append({"name": "temperature-only", "type": "Temperature", "x": 10, "y": 100,
                                         "min_val": 0, "max_val": 100, "state": 20,
                                         "associated_device": "temperature-only-appliance",
                                         "categories": ["Sensor_Temperature"]})
                frame["sensor_states"]["temperature-only"] = {"state": [20]}
            storage.save_session(session)
        return open_house_comparison(self.ctx, sessions=sessions, models=[self.model])

    def setUp(self):
        super().setUp()
        self.panel = self.ui.panel
        self.wait()
        for side, house_id in (("A", "demo-source"), ("B", "demo-target")):
            choice = next(key for key, (kind, value) in self.panel.house_choices.items()
                          if kind == "session" and value["house_id"] == house_id)
            self.panel.house_variables[side].set(choice)
        self.pump()

    def load_probe(self):
        self.panel.start_comparison()
        self.wait()
        self.assertIsNotNone(self.panel.probe, self.ui.status.get())

    def test_metadata_refresh_loads_only_selected_recordings_and_model_with_identical_probe_results(self):
        panel = self.panel
        expected_choices = {name: value["session_id"] for name, (kind, value) in panel.house_choices.items()
                            if kind == "session"}
        empty = dict(self.sessions[0], session_id="empty-scene", frames=[], created_at="2099-01-01")
        storage.save_session(empty)
        with patch.object(storage, "list_sessions", side_effect=AssertionError("Full archive loaded")), \
                patch.object(storage, "list_models", side_effect=AssertionError("All model trees loaded")), \
                patch.object(storage, "load_session", wraps=storage.load_session) as load_session, \
                patch.object(storage, "load_model", wraps=storage.load_model) as load_model:
            self.ui.refresh_data()
            self.wait()
            self.assertEqual({name: value["session_id"] for name, (kind, value) in panel.house_choices.items()
                              if kind == "session"}, expected_choices)
            self.assertTrue(all("frames" not in value and value["frame_count"] > 0
                                for kind, value in panel.house_choices.values() if kind == "session"))
            load_session.assert_not_called()
            load_model.assert_not_called()
            selected_ids = [panel.house_choices[panel.house_variables[side].get()][1]["session_id"]
                            for side in ("A", "B")]
            self.load_probe()
            self.assertEqual([call.args[0] for call in load_session.call_args_list], selected_ids)
            load_model.assert_called_once_with(self.model["model_id"])
        reference = TwoHouseProbe(self.model, *(house_from_session(storage.load_session(identifier))
                                                for identifier in selected_ids), simulate_power=True)
        self.assertEqual(panel.probe.houses, reference.houses)
        for side in ("A", "B"):
            panel.truth_vars[side].set("cooking")
        for _ in range(2):
            panel.advance()
            reference.step(30, labels={"A": ["cooking"], "B": ["cooking"]})
        self.assertEqual(panel.probe.records, reference.records)
        self.assertEqual(panel.probe.vectors, reference.vectors)
        self.assertEqual(panel.probe.metrics(), reference.metrics())

    def test_selected_files_are_read_fresh_and_invalid_recordings_cannot_replace_the_probe(self):
        self.ui.refresh_data()
        self.wait()
        identifier = self.panel.house_choices[self.panel.house_variables["B"].get()][1]["session_id"]
        changed = storage.load_session(identifier)
        # Occupancy-like readings start neutral; a recorded temperature is kept from the file.
        changed["frames"][-1]["sensor_states"]["ambient-temperature"]["state"] = [31]
        path = storage.save_session(changed, compact=True)
        model = dict(self.model, display_name="Updated saved model")
        storage.save_model(model)
        self.load_probe()
        self.assertEqual(self.panel.probe.model["display_name"], "Updated saved model")
        self.assertEqual(self.panel.probe.readings["B"]["ambient-temperature", "state"], 31)
        original = self.panel.probe
        changed["frames"][-1]["sensor_states"] = "invalid observations"
        storage.atomic_json(path, changed)
        self.panel.start_comparison()
        self.wait()
        self.assertIs(self.panel.probe, original)
        self.assertIn("sensor_states must be an object", self.ui.status.get())

    def test_start_time_rolls_over_at_midnight_and_changes_require_an_explicit_reset(self):
        panel = self.panel
        panel.start_hour.set("23:59")
        panel.step_seconds.set("120")
        self.load_probe()
        panel.advance()
        self.assertEqual(panel.probe.frames["A"][-1]["clock_seconds"], 86340)
        panel.advance()
        self.assertEqual(panel.probe.frames["A"][-1]["clock_seconds"], 60)
        self.assertIn("00:01", panel.clock.get())
        panel.start_hour.set("25:00")
        self.ui._safe(panel.reset)
        self.assertIn("HH:MM", self.ui.status.get())
        self.assertEqual(len(panel.probe.frames["A"]), 2)
        panel.start_hour.set("12:30")
        with self.assertRaisesRegex(ValueError, "Start time changed"):
            panel.advance()
        panel.reset()
        panel.advance()
        self.assertEqual(panel.probe.frames["A"][-1]["clock_seconds"], 45000)
        self.assertEqual(panel.probe.report()["start_clock_seconds"], 45000)

    def edit_value(self, side, iid, text, *, confirm=True, editable=True):
        tree = self.panel.sensor_trees[side]
        tree.see(iid)
        tree.xview_moveto(0)
        self.pump()
        x, y, width, height = tree.bbox(iid, "value")
        self._click_time = getattr(self, "_click_time", 1000) + 1000
        for offset in (0, 100):
            tree.event_generate("<ButtonPress-1>", x=x + width // 2, y=y + height // 2, time=self._click_time + offset)
            tree.event_generate("<ButtonRelease-1>", x=x + width // 2, y=y + height // 2, time=self._click_time + offset + 10)
        self.pump()
        editor = self.panel._cell_editor
        if not editable:
            self.assertIsNone(editor, "A generated power cell unexpectedly opened an editor")
            return None
        self.assertIsNotNone(editor, "Double-click did not open the Value editor")
        editor.focus_force()
        editor.delete(0, "end")
        editor.insert(0, text)
        self.pump()
        if confirm:
            editor.event_generate("<Return>")
            self.pump()
        return editor

    def click_control(self, side, iid, column):
        tree = self.panel.sensor_trees[side]
        tree.see(iid)
        tree.xview_moveto(1)
        self.pump()
        x, y, width, height = tree.bbox(iid, column)
        self._click_time = getattr(self, "_click_time", 1000) + 1000
        tree.event_generate("<ButtonPress-1>", x=x + width // 2, y=y + height // 2, time=self._click_time)
        tree.event_generate("<ButtonRelease-1>", x=x + width // 2, y=y + height // 2, time=self._click_time + 10)
        self.pump()

    def test_sensor_edits_predictions_truth_metrics_and_reset_preserve_open_house(self):
        self.assertEqual(self.panel.predictions.heading("score", "text"), "Model score*")
        self.assertIn("before explicit time limits", self.panel.label_note.cget("text"))
        before = deepcopy((self.ctx.har_config, self.ctx.read_sensors, self.ctx.read_devices))
        self.load_probe()
        panel = self.panel
        row = next((iid, row) for iid, row in panel.channel_rows["B"].items() if row["sensor"] == "probe-flow")
        self.edit_value("B", row[0], "0")
        self.assertEqual(panel.sensor_trees["B"].item(row[0], "values")[3:5], ("0", "Yes"))
        panel.advance()
        self.assertTrue(all(panel.totals.item(iid, "values")[2] == "0" for iid in panel.totals.get_children()))
        panel.truth_vars["A"].set("cooking")
        panel.idle_vars["B"].set(True)
        panel.advance()
        self.assertEqual(panel.probe.time_seconds, 30)
        self.assertTrue(all(panel.totals.item(iid, "values")[2] == "1" for iid in panel.totals.get_children()))
        self.assertEqual(len(panel.predictions.get_children()), 8)
        for iid in panel.predictions.get_children():
            side, algorithm, label, _decision, _score, certainty, _truth = panel.predictions.item(iid, "values")
            algorithm = "random_forest" if algorithm == "Random Forest" else "gradient_boosting"
            expected = panel.probe.records[side][algorithm][-1]["activity_confidences"][label]
            self.assertEqual(certainty, f"{100 * expected:.1f}%")
        self.edit_value("B", row[0], "")
        self.assertEqual(panel.sensor_trees["B"].item(row[0], "values")[3:5], ("—", "No"))
        panel.advance()
        self.assertEqual(len(panel.inputs.get_children()), len(self.model["feature_names"]))
        panel.reset()
        self.assertEqual(panel.clock.get(), "No samples")
        self.assertEqual(panel.predictions.get_children(), ())
        self.assertIsNone(panel.probe.readings["B"][row[1]["sensor"], "state"])
        self.assertEqual((self.ctx.har_config, self.ctx.read_sensors, self.ctx.read_devices), before)

    def test_inline_value_click_away_focus_out_escape_and_validation(self):
        self.load_probe()
        panel = self.panel
        iid, row = next((iid, row) for iid, row in panel.channel_rows["A"].items() if row["sensor"] == "probe-flow")
        key = row["sensor"], row["key"]
        self.edit_value("A", iid, "123.45678901234567", confirm=False)
        panel.summary_label.event_generate("<ButtonPress-1>", x=3, y=3)
        panel.summary_label.event_generate("<ButtonRelease-1>", x=3, y=3)
        self.pump()
        self.assertIsNone(panel._cell_editor)
        self.assertEqual(panel.probe.readings["A"][key], 123.45678901234567)
        editor = self.edit_value("A", iid, "7", confirm=False)
        panel.model_combo.focus_force()
        self.pump()
        self.assertIsNone(panel._cell_editor)
        self.assertEqual(panel.probe.readings["A"][key], 7)
        editor = self.edit_value("A", iid, "99", confirm=False)
        editor.event_generate("<Escape>")
        self.pump()
        self.assertIsNone(panel._cell_editor)
        self.assertEqual(panel.probe.readings["A"][key], 7)
        for invalid in ("not-a-number", "nan", "inf"):
            with self.subTest(invalid=invalid):
                editor = self.edit_value("A", iid, invalid, confirm=False)
                editor.event_generate("<Return>")
                self.pump()
                self.assertIs(panel._cell_editor, editor)
                self.assertIn("finite numeric", self.ui.status.get())
                panel.advance()
                self.assertEqual(panel.probe.readings["A"][key], 7)
                self.assertEqual(panel.probe.frames["A"], [])
                editor.event_generate("<Escape>")
                self.pump()

    def test_model_changes_keep_current_values_missing_flags_and_truth_but_reset_history(self):
        self.load_probe()
        panel = self.panel
        a_iid = next(iid for iid, row in panel.channel_rows["A"].items() if row["sensor"] == "probe-flow")
        b_iid = next(iid for iid, row in panel.channel_rows["B"].items() if row["sensor"] == "probe-flow")
        self.edit_value("A", a_iid, "0")
        self.edit_value("B", b_iid, "")
        panel.probe.set_device_on("A", "source_oven", True)
        panel.probe.set_power_observed("B", "target_kitchen_power", False)
        panel.probe.set_temperature_observed("B", "probe-temperature", False)
        panel._refresh_power_rows()
        panel.truth_vars["A"].set("cooking")
        panel.idle_vars["B"].set(True)
        panel.advance()
        panel.advance()
        original = panel.probe
        old_model_name = panel.model.get()
        second = deepcopy(self.model)
        second.update(model_id="other-comparison", display_name="Another model", window_seconds=120)
        for child in second["models"].values():
            child["window_seconds"] = 120
        storage.save_model(second)
        self.ui.refresh_data()
        self.wait()
        # An unconfirmed cell must also be saved before replacing its model.
        row = next((iid, row) for iid, row in panel.channel_rows["A"].items() if row["key"] == "state")
        self.edit_value("A", row[0], "1", confirm=False)
        panel.model.set("Another model")
        panel.start_comparison()
        self.wait()
        self.assertIsNot(panel.probe, original)
        self.assertEqual(panel.probe.model["model_id"], "other-comparison")
        self.assertEqual(panel.probe.model["window_seconds"], 120)
        for side in ("A", "B"):
            self.assertEqual({key: value for key, value in panel.probe.readings[side].items()
                              if key[1] != "consumption" and not panel.probe.temperature_simulated(side, key[0])},
                             {key: value for key, value in original.readings[side].items()
                              if key[1] != "consumption" and not original.temperature_simulated(side, key[0])})
            self.assertEqual({key: value["on"] for key, value in panel.probe.power_states[side].items()},
                             {key: value["on"] for key, value in original.power_states[side].items()})
        self.assertEqual(panel.probe.power_observed, original.power_observed)
        self.assertEqual(panel.probe.temperature_observed, original.temperature_observed)
        self.assertEqual(panel.probe.readings["A"]["probe-temperature", "state"], 20)
        self.assertIsNone(panel.probe.readings["B"]["probe-temperature", "state"])
        self.assertEqual(panel.probe.readings["A"]["source_kitchen_power", "consumption"], panel.probe._device_watts("A", "source_oven", 0, {"on": True, "start_seconds": 0}))
        self.assertEqual(panel.probe.readings["A"][row[1]["sensor"], "state"], 1)
        self.assertEqual(panel.sensor_trees["A"].item(a_iid, "values")[3:5], ("0", "Yes"))
        self.assertEqual(panel.sensor_trees["B"].item(b_iid, "values")[3:5], ("—", "No"))
        self.assertEqual(panel.truth_vars["A"].get(), "cooking")
        self.assertTrue(panel.idle_vars["B"].get())
        self.assertIsNone(panel.probe.time_seconds)
        self.assertEqual(panel.probe.frames, {"A": [], "B": []})
        self.assertEqual(panel.probe.metrics()["A"]["random_forest"]["labelled_samples"], 0)
        expected = deepcopy(panel.probe.readings)
        panel.model.set(old_model_name)
        panel.start_comparison()
        self.wait()
        self.assertEqual(panel.probe.model["model_id"], self.model["model_id"])
        self.assertEqual(panel.probe.readings, expected)

    def test_temperature_is_readonly_and_shares_switches_while_availability_remains_independent(self):
        self.load_probe()
        panel = self.panel
        tree = panel.sensor_trees["A"]
        iid, row = next((iid, row) for iid, row in panel.channel_rows["A"].items()
                        if row["sensor"] == "probe-temperature")
        power_iid = next(iid for iid, item in panel.channel_rows["A"].items()
                         if item["linked_device"] == row["linked_device"] and item["key"] == "consumption")
        device = panel.probe.temperature_links["A"][row["sensor"]]
        panel.probe.set_device_on("A", device, False)
        panel._refresh_power_rows()
        self.assertIn("generated_temperature", tree.item(iid, "tags"))
        self.assertEqual(tree.item(iid, "values")[6], "☐")
        self.edit_value("A", iid, "99", editable=False)
        self.assertIn("read-only", self.ui.status.get())
        self.click_control("A", iid, "on")
        self.assertEqual(tree.item(iid, "values")[6], "☑")
        self.assertEqual(tree.item(power_iid, "values")[6], "☑")
        baseline = panel.probe.readings["A"][row["sensor"], "state"]
        panel.step_seconds.set("60")
        for _ in range(11):
            panel.advance()
        heated = panel.probe.readings["A"][row["sensor"], "state"]
        self.assertGreater(heated, baseline)
        self.assertEqual(tree.item(iid, "values")[3], f"{heated:g}")
        self.click_control("A", iid, "observed")
        self.assertIsNone(panel.probe.readings["A"][row["sensor"], "state"])
        self.assertEqual(tree.item(iid, "values")[3:5], ("—", "No"))
        self.assertTrue(panel.probe.power_observed["A"][panel.channel_rows["A"][power_iid]["sensor"]])
        panel.advance()
        self.click_control("A", iid, "observed")
        self.assertGreaterEqual(panel.probe.readings["A"][row["sensor"], "state"], heated)
        self.click_control("A", power_iid, "on")
        self.assertEqual(tree.item(iid, "values")[6], "☐")
        cooling_from = panel.probe.readings["A"][row["sensor"], "state"]
        # The shared thermal model retains appliance and room heat after Off.
        # Check eventual cooling rather than erasing that physical inertia.
        panel.step_seconds.set("600")
        for _ in range(12):
            panel.advance()
        self.assertLess(panel.probe.readings["A"][row["sensor"], "state"], cooling_from)
        ambient_iid = next(iid for iid, item in panel.channel_rows["A"].items()
                           if item["sensor"] == "ambient-temperature")
        self.assertEqual(tree.item(ambient_iid, "values")[6], "—")
        self.edit_value("A", ambient_iid, "99", editable=False)
        self.click_control("A", ambient_iid, "observed")
        self.assertIsNone(panel.probe.readings["A"]["ambient-temperature", "state"])
        self.click_control("A", ambient_iid, "observed")
        self.assertIsNotNone(panel.probe.readings["A"]["ambient-temperature", "state"])

    def test_binary_cells_convert_finite_nonzero_values_to_one_and_preserve_missing(self):
        self.load_probe()
        panel = self.panel
        iid, row = next((iid, row) for iid, row in panel.channel_rows["A"].items() if row["unit"] == "binary")
        key = row["sensor"], row["key"]
        for text, expected in (("0", 0), ("-0", 0), ("1", 1), ("2", 1), ("-5", 1), ("0.25", 1)):
            with self.subTest(text=text):
                self.edit_value("A", iid, text)
                self.assertEqual(panel.probe.readings["A"][key], expected)
                self.assertEqual(panel.sensor_trees["A"].item(iid, "values")[3:5], (str(expected), "Yes"))
        self.edit_value("A", iid, "")
        self.assertIsNone(panel.probe.readings["A"][key])
        self.assertEqual(panel.sensor_trees["A"].item(iid, "values")[3:5], ("—", "No"))
        self.edit_value("A", iid, "12", confirm=False)
        panel.summary_label.event_generate("<ButtonPress-1>", x=3, y=3)
        panel.summary_label.event_generate("<ButtonRelease-1>", x=3, y=3)
        self.pump()
        self.assertEqual(panel.probe.readings["A"][key], 1)
        for text in ("nan", "inf", "-inf", "text"):
            with self.subTest(text=text):
                editor = self.edit_value("A", iid, text)
                self.assertIs(panel._cell_editor, editor)
                self.assertEqual(panel.probe.readings["A"][key], 1)
                editor.event_generate("<Escape>")
                self.pump()
        numeric_iid, numeric_row = next((iid, row) for iid, row in panel.channel_rows["A"].items() if row["sensor"] == "probe-flow")
        self.edit_value("A", numeric_iid, "0.25")
        self.assertEqual(panel.probe.readings["A"][numeric_row["sensor"], numeric_row["key"]], .25)

    def test_temperature_can_switch_an_appliance_without_a_power_meter(self):
        self.load_probe()
        panel = self.panel
        iid = next(iid for iid, row in panel.channel_rows["A"].items() if row["sensor"] == "temperature-only")
        device = "temperature-only-appliance"
        self.assertFalse(any(row["linked_device"] == device and row["key"] == "consumption"
                             for row in panel.channel_rows["A"].values()))
        self.click_control("A", iid, "on")
        self.assertTrue(panel.probe.power_states["A"][device]["on"])
        panel.step_seconds.set("300")
        panel.advance()
        initial = panel.probe.readings["A"]["temperature-only", "state"]
        panel.advance()
        self.assertGreater(panel.probe.readings["A"]["temperature-only", "state"], initial)
        self.assertEqual(panel.truth_vars["A"].get(), "")

    def test_power_checkbox_readonly_watts_follow_profile_and_meter_availability_is_independent(self):
        self.load_probe()
        panel = self.panel
        iid, row = next((iid, row) for iid, row in panel.channel_rows["A"].items() if row["key"] == "consumption")
        device, key = row["linked_device"], (row["sensor"], row["key"])
        panel.probe.set_device_on("A", device, False)
        panel._refresh_power_rows()
        self.assertEqual(panel.sensor_trees["A"].item(iid, "values")[6], "☐")
        self.assertIn("generated_power", panel.sensor_trees["A"].item(iid, "tags"))
        self.click_control("A", iid, "on")
        self.assertTrue(panel.probe.power_states["A"][device]["on"])
        self.assertEqual(panel.sensor_trees["A"].item(iid, "values")[6], "☑")
        initial = panel.probe.readings["A"][key]
        self.assertGreater(initial, 0)
        self.edit_value("A", iid, "99999", editable=False)
        self.assertIn("read-only", self.ui.status.get())
        self.assertEqual(panel.probe.readings["A"][key], initial)
        panel.advance()
        panel.advance()
        self.assertNotEqual(panel.probe.readings["A"][key], initial)
        self.assertEqual(panel.sensor_trees["A"].item(iid, "values")[3], f"{panel.probe.readings['A'][key]:g}")
        self.assertEqual(panel.truth_vars["A"].get(), "")
        self.assertEqual(panel.probe.metrics()["A"]["random_forest"]["labelled_samples"], 0)
        self.click_control("A", iid, "on")
        self.assertEqual(panel.probe.readings["A"][key], 0)
        self.click_control("A", iid, "observed")
        self.assertIsNone(panel.probe.readings["A"][key])
        self.click_control("A", iid, "on")
        self.assertTrue(panel.probe.power_states["A"][device]["on"])
        self.assertIsNone(panel.probe.readings["A"][key])
        self.click_control("A", iid, "observed")
        self.assertGreater(panel.probe.readings["A"][key], 0)
        panel.sensor_trees["A"].focus_force()
        panel.sensor_trees["A"].event_generate("<space>")
        self.pump()
        self.assertFalse(panel.probe.power_states["A"][device]["on"])
        self.assertEqual(panel.probe.readings["A"][key], 0)

    def test_changing_one_house_retains_only_the_other_house_inputs(self):
        self.load_probe()
        panel = self.panel
        for side in ("A", "B"):
            iid = next(iid for iid, row in panel.channel_rows[side].items() if row["sensor"] == "probe-flow")
            self.edit_value(side, iid, "23.25")
            panel.truth_vars[side].set("cooking")
        old_a = deepcopy(panel.probe.readings["A"])
        path = Path(self.temporary.name) / "another-house.csv"
        path.write_text(
            "Positions\n\nWalls\n\nSensors\n"
            "target_kitchen_power,260,160,Smart Meter,0,1100,1,0,None,0,target_microwave\n\n"
            "Devices\ntarget_microwave,200,160,Microwave,1100,0,1100,1100,0,1\n",
            encoding="utf-8")
        with patch("app.io.safe_dialog.ask_open_file", return_value=str(path)):
            panel.browse("B")
        panel.start_comparison()
        self.wait()
        self.assertEqual(panel.probe.readings["A"], old_a)
        self.assertEqual(panel.truth_vars["A"].get(), "cooking")
        self.assertEqual(panel.truth_vars["B"].get(), "")
        self.assertEqual(panel.probe.readings["B"]["target_kitchen_power", "consumption"], 0)

    def test_probe_report_is_synthetic_separate_and_selection_changes_cannot_mix_histories(self):
        self.load_probe()
        self.panel.advance()
        inventory = {str(p): p.read_bytes() for p in storage.DATA_DIR.rglob("*.json")}
        self.panel.house_variables["B"].set(self.panel.house_variables["A"].get())
        with self.assertRaisesRegex(ValueError, "selection changed"):
            self.panel.advance()
        path = storage.DATA_DIR / "reports" / "probe.json"
        with patch("app.io.safe_dialog.ask_save_file", return_value=str(path)):
            self.panel.save()
        report = storage.read_json(path)
        self.assertEqual(report["scope"], "synthetic")
        self.assertEqual(report["model_id"], self.model["model_id"])
        self.assertNotEqual(report["houses"]["A"]["house_id"], report["houses"]["B"]["house_id"])
        for filename, content in inventory.items():
            self.assertEqual(Path(filename).read_bytes(), content)

    def test_minimum_window_size_keeps_sensor_and_result_rows_accessible(self):
        self.load_probe()
        self.ui.window.geometry("900x650")
        self.pump()
        row_height = int(ttk.Style(self.root).lookup("Treeview", "rowheight") or 20)
        for tree in (*self.panel.sensor_trees.values(), self.panel.predictions):
            self.assertGreaterEqual(tree.winfo_height(), row_height * 2)

    def test_comparison_opens_without_training_and_reuses_its_own_window_and_probe(self):
        self.assertIsNone(getattr(self.ctx, "_learned_har_window", None))
        self.assertEqual(self.ui.window.title(), "Compare houses")
        self.load_probe()
        self.panel.advance()
        self.assertIs(open_house_comparison(self.ctx), self.ui)
        self.assertEqual(len(self.panel.probe.frames["A"]), 1)
        training = LearnedHARWindow(self.ctx)
        self.addCleanup(training.close)
        self.assertEqual([training.tabs.tab(tab, "text") for tab in training.tabs.tabs()],
                         ["1 · Categories", "2 · Record sessions", "3 · Train & evaluate"])
        self.assertFalse(hasattr(training, "comparison_panel"))
        self.ui.close()
        self.pump()
        self.assertTrue(training.window.winfo_exists())
        self.assertIsNone(getattr(self.ctx, "_house_comparison_window", None))
        reopened = open_house_comparison(self.ctx, sessions=self.sessions, models=[self.model])
        self.addCleanup(reopened.close)
        self.assertIsNot(reopened, self.ui)
        self.assertIsNone(reopened.panel.probe)

    def test_closing_during_loading_discards_result_and_cancels_only_its_own_callbacks(self):
        release, done = threading.Event(), threading.Event()
        original = storage.list_session_metadata

        def delayed_sessions():
            try:
                if not release.wait(5):
                    raise RuntimeError("Test did not release the comparison worker.")
                return original()
            finally:
                done.set()

        with patch.object(storage, "list_session_metadata", side_effect=delayed_sessions):
            self.ui.refresh_data()
            callback = self.ui._poll_job
            self.assertTrue(self.ui._busy)
            self.ui.close()
            self.assertNotIn(callback, self.root.tk.splitlist(self.root.tk.call("after", "info")))
            release.set()
            self.assertTrue(done.wait(5))
            self.ui._jobs.get(timeout=5)
        self.pump()
        self.assertIsNone(getattr(self.ctx, "_house_comparison_window", None))


@unittest.skipUnless(os.environ.get("SIMULATOR_GUI_TESTS") == "1", "Set SIMULATOR_GUI_TESTS=1 for real Tk tests")
class HARTreeExportWindowTests(_HARWindowTestSupport, unittest.TestCase):
    def make_ui(self):
        return LearnedHARWindow(self.ctx)

    def test_name_dialog_checkbox_also_serves_automatic_routine_training(self):
        def accept():
            dialog = next(w for w in self.ui.window.winfo_children() if isinstance(w, ModelNameDialog))
            self.assertIs(dialog.export_trees, self.ui.export_trees)
            self.assertFalse(dialog.export_trees.get())
            dialog.export_trees.set(True)
            dialog.ok()
        self.ui.window.after(50, accept)
        dialog = ModelNameDialog(self.ui.window, "Name", export_trees=self.ui.export_trees)
        self.assertEqual(dialog.result, "Name")
        self.assertTrue(self.ui.export_trees.get())

    def test_optional_export_runs_in_worker_after_save_and_failures_preserve_model_and_callback(self):
        self.ui.export_trees.set(True)
        main_thread = threading.get_ident()
        trained = []

        def export(model, parent, **kwargs):
            self.assertNotEqual(threading.get_ident(), main_thread)
            self.assertTrue((Path(parent) / f"{model['model_id']}.json").is_file())
            kwargs["progress"](1, 512)
            raise OSError("export disk full")

        with patch("app.ui.learned_har.ask_model_name", return_value="With tree export") as dialog, \
                patch("har.tree_export.export_tree_images", side_effect=export) as exporter:
            self.ui.train(on_trained=trained.append)
            self.wait()
        self.assertIs(dialog.call_args.kwargs["export_trees"], self.ui.export_trees)
        exporter.assert_called_once()
        self.assertEqual(len(trained), 1)
        model = trained[0]
        self.assertTrue((storage.DATA_DIR / "models" / f"{model['model_id']}.json").is_file())
        self.assertTrue((storage.DATA_DIR / "reports" / f"{model['model_id']}_evaluation.json").is_file())
        self.assertIn("export disk full", self.ui.report_text.get("1.0", "end"))
        self.assertIn("model saved", self.ui.status.get())

    def test_default_training_does_not_export_and_successful_export_reports_its_folder(self):
        self.assertFalse(self.ui.export_trees.get())
        with patch("app.ui.learned_har.ask_model_name", return_value="No images"), \
                patch("har.tree_export.export_tree_images") as export:
            self.ui.train()
            self.wait()
            export.assert_not_called()
        self.ui.export_trees.set(True)
        folder = storage.DATA_DIR / "models" / "images"
        with patch("app.ui.learned_har.ask_model_name", return_value="With images"), \
                patch("har.tree_export.export_tree_images", return_value=folder) as export:
            self.ui.train()
            self.wait()
            export.assert_called_once()
        self.assertIn(str(folder), self.ui.report_text.get("1.0", "end"))
        self.assertIn(str(folder), self.ui.status.get())


if __name__ == "__main__":
    unittest.main()
