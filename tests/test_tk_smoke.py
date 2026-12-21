"""Opt-in real Tk smoke checks; run with SIMULATOR_GUI_TESTS=1.

Most checks keep the root withdrawn; mouse and keyboard checks briefly map it.
No credential, hardware, file-picker, or message-box
interaction is allowed, and all mutable files live in a temporary directory.
On Linux, run the opted-in suite under xvfb-run when no display is available.
"""

import copy
from io import BytesIO
import os
import sys
import tempfile
import time
import tkinter as tk
import _tkinter
import unittest
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from PIL import Image

import device
import door
import log
import point
import read
import sensor
import wall
from app import preferences, save_paths
from app.context import AppContext
from app.io import scenario
from app.io import safe_dialog
from app.io.save_dialog import SavePathDialog
from app.ui.main_ui import build_home_ui
from app.ui.rooms import open_rooms_ui
from app.ui import device_inspector as inspector
from app.ui.device_inspector import (
    MapSelection, set_light_control, _append_pasted_object, _redraw_editable_objects,
    _set_selected_objects,
)
from models import Device, Door, Fixture, Point, Sensor, Wall
from sim import interaction, render_simulation_state
from canvas_zoom import set_zoom, to_canvas
from har.catalogue import categories_for, default_catalogue
from har import runtime as har_runtime, storage as har_storage
from lighting import light_switch_position
from utils import set_pir_fov_transparency, set_pir_fov_visibility


GUI_ENABLED = os.environ.get("SIMULATOR_GUI_TESTS") == "1"

# On macOS, Tk never draws the withdrawn root of any later Tk interpreter in
# the same process. After a layout change there (for example the timer panel
# closing on Manual reset) Tk re-queues the same redraw forever, so update(),
# which waits for an empty event queue, never returns. Process the pending
# events one at a time instead, up to a limit that a normal pump never reaches.
PUMP_EVENT_LIMIT = 2000


def pump_events(root, limit=PUMP_EVENT_LIMIT):
    """Process pending Tk events like update(), without waiting forever."""
    root.update_idletasks()
    flags = _tkinter.ALL_EVENTS | _tkinter.DONT_WAIT
    for _ in range(limit):
        if not root.tk.dooneevent(flags):
            break

SMOKE_SCENARIO = """Positions
a,0,0
b,200,0
c,200,200
d,0,200

Walls
a,b
b,c
c,d
d,a

Sensors
motion,50,50,PIR,0,1,1,0,90,None,None

Devices
oven,100,100,Oven,1000,0,100,1000,0,1

Doors
50,0,100,0,close
"""


@unittest.skipUnless(GUI_ENABLED, "Set SIMULATOR_GUI_TESTS=1 to run real Tk smoke tests")
class TkSmokeTests(unittest.TestCase):
    def setUp(self):
        try:
            self.window = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.window.withdraw()
        self.addCleanup(self.close_window)
        self.callback_errors = []
        self.window.report_callback_exception = lambda _type, error, _traceback: self.callback_errors.append(error)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.object(preferences, "PREFERENCES_PATH", self.root / "settings.json"))
        self.stack.enter_context(patch.object(save_paths, "SAVES_DIR", self.root / "saves"))
        self.stack.enter_context(patch.object(save_paths, "HOUSES_DIR", self.root / "houses"))
        self.stack.enter_context(patch.object(save_paths, "DEVICES_DIR", self.root / "devices"))
        self.stack.enter_context(patch.object(save_paths, "_current_session_dir", None))
        self.stack.enter_context(patch("app.ui.bindings.autostart_bound_ip_loggers"))
        self.stack.enter_context(patch("app.ui.bindings.autostart_bound_gpio_loggers"))
        self.stack.enter_context(patch.object(sensor, "_load_sensor_map", return_value={}))
        self.stack.enter_context(patch.object(device, "load_catalogue", return_value=default_catalogue()))
        self.stack.enter_context(patch.object(har_storage, "DATA_DIR", self.root / "har_data"))
        # Fail immediately if a callback accidentally attempts an external call
        # or a dialog. Catch callback exceptions below because Tk reports them
        # instead of propagating them through Button.invoke().
        self.stack.enter_context(patch("requests.sessions.Session.request", side_effect=AssertionError("Smoke tests cannot access the network")))
        for name in ("showinfo", "showwarning", "showerror", "askyesno", "askyesnocancel"):
            self.stack.enter_context(patch(f"tkinter.messagebox.{name}", side_effect=AssertionError("Smoke tests cannot open dialogs")))

        stores = [point.points, wall.walls, wall.walls_coordinates, sensor.sensors, device.devices, door.doors,
                  read.coordinates, read.read_walls, read.read_walls_coordinates, read.read_sensors, read.read_devices, read.read_doors]
        seen = set()
        for store in stores:
            if id(store) not in seen:
                seen.add(id(store))
                original = store[:]
                store.clear()
                self.addCleanup(lambda target=store, previous=original: target.__setitem__(slice(None), previous))
        old_rooms = read.read_room_overrides.copy()
        read.read_room_overrides.clear()
        self.addCleanup(lambda: read.read_room_overrides.update(old_rooms))
        settings = preferences.DEFAULT_PREFERENCES.copy()
        settings.update({"start_time": "midnight", "show_grid": False, "confirm_save_scenario": False})
        self.ctx = AppContext(window=self.window, preferences=settings)
        self.addCleanup(lambda: log.stop_interaction_log_session(self.ctx.house_state))
        build_home_ui(self.ctx)
        self.pump()

    def close_window(self):
        if not self.window.winfo_exists():
            return
        # Cancel callbacks explicitly so destroying multiple Tk interpreters
        # in one test process cannot leave stale Tcl command names behind.
        for job in self.window.tk.splitlist(self.window.tk.call("after", "info")):
            # Keep callback commands registered until their owning widgets are
            # destroyed. Root.after_cancel would remove a child-owned command
            # while leaving it in the child's cleanup list.
            self.window.tk.call("after", "cancel", job)
        self.window.destroy()

    def pump(self):
        pump_events(self.window)
        self.assertEqual(self.callback_errors, [], f"Tk callback errors: {self.callback_errors}")

    def load_home(self):
        path = self.root / "smoke-home.csv"
        path.write_text(SMOKE_SCENARIO, encoding="utf-8")
        self.assertTrue(scenario.load_scenario_from_path(self.ctx, self.ctx.canvas, path))
        self.pump()
        return path

    def test_main_ui_builds_real_widgets_and_settings_save_to_temporary_file(self):
        self.assertIsInstance(self.ctx.canvas, tk.Canvas)
        self.assertIsInstance(self.ctx.timer_frame, tk.Frame)
        self.assertIsInstance(self.ctx.scenario_menu, tk.Menu)
        self.assertIsInstance(self.ctx.training_menu, tk.Menu)
        self.assertEqual(self.ctx.simulation_menu.entrycget("Manual", "state"), "normal")
        self.assertTrue(self.ctx.canvas.bind("<Button-1>"))
        original_frame, original_canvas = self.ctx.home_frame, self.ctx.canvas
        build_home_ui(self.ctx)
        self.assertIs(self.ctx.home_frame, original_frame)
        self.assertIs(self.ctx.canvas, original_canvas)
        menubar = self.window.nametowidget(self.window.cget("menu"))
        settings = self.window.nametowidget(menubar.entrycget("Settings", "menu"))
        settings.invoke("Show grid")
        self.pump()
        self.assertTrue(self.ctx.canvas._show_grid)
        self.assertTrue(preferences.load_preferences(self.root / "settings.json")["show_grid"])

    def test_training_menu_groups_har_and_routines_after_scenario_in_requested_order(self):
        menubar = self.window.nametowidget(self.window.cget("menu"))
        self.assertEqual([menubar.entrycget(index, "label") for index in range(menubar.index("end") + 1)
                          if menubar.type(index) == "cascade"],
                         ["File", "Settings", "Simulation", "Scenario", "Training"])
        training = self.window.nametowidget(menubar.entrycget("Training", "menu"))
        self.assertIs(training, self.ctx.training_menu)
        labels = [training.entrycget(index, "label") for index in range(training.index("end") + 1)]
        self.assertEqual(labels, ["Learned activity recognition…", "Generate daily routine…",
                                  "Weekly routine consistency…", "Compare houses…"])
        scenario_labels = [self.ctx.scenario_menu.entrycget(index, "label")
                           for index in range(self.ctx.scenario_menu.index("end") + 1)
                           if self.ctx.scenario_menu.type(index) == "command"]
        self.assertEqual(scenario_labels, ["Add points", "Add devices", "Add walls", "Add doors", "Add sensors", "Recognize rooms"])
        self.assertIn(training, self.ctx._theme_menus)
        self.assertEqual(self.ctx.simulation_menu.type(self.ctx.simulation_menu.index("LLM Smart Meter")), "command")
        with patch("app.ui.learned_har.open_learned_har") as open_har:
            training.invoke("Learned activity recognition…")
            open_har.assert_not_called()
            self.pump()
            open_har.assert_called_once_with(self.ctx)
        with patch("app.ui.har_comparison.open_house_comparison") as open_comparison:
            training.invoke("Compare houses…")
            open_comparison.assert_not_called()
            self.pump()
            open_comparison.assert_called_once_with(self.ctx)

    def test_comparison_menu_opens_a_separate_window_without_starting_training(self):
        from app.ui.har_comparison import open_house_comparison

        self.ctx.training_menu.invoke("Compare houses…")
        self.pump()
        comparison = self.ctx._house_comparison_window
        self.addCleanup(comparison.close)
        self.assertEqual(comparison.window.title(), "Compare houses")
        self.assertIsNone(getattr(self.ctx, "_learned_har_window", None))
        self.assertIs(open_house_comparison(self.ctx), comparison)

    def test_activity_and_confidence_fit_the_panel_after_resizing(self):
        from activity import _learned_activity_text

        self.load_home()
        self.window.geometry("1480x900")
        self.window.deiconify()
        self.ctx.simulation_menu.invoke("Manual")
        self.pump()
        label = self.ctx.activity_label
        text = _learned_activity_text({
            "status": "ready", "activities": ["cooking"], "confidence": .75,
        })
        self.assertEqual(text.splitlines(), [
            "Activities (ML): cooking", "Model confidence: 75% (uncalibrated)",
        ])
        for panel_width in (420, 320):
            self.ctx.activity_frame.master.configure(width=panel_width)
            for result in (
                {"status": "ready", "activities": ["cooking"], "confidence": .75},
                {"status": "ready", "activities": ["cooking", "relaxing"], "confidence": .75},
                {"status": "ready", "activities": ["eating", "relaxing"],
                 "activity_confidences": {"eating": .8, "relaxing": .9}},
                {"status": "ready", "activities": ["eating", "relaxing"],
                 "activity_confidences": {"eating": .8, "relaxing": .9},
                 "routine": {"weekday": "Monday", "consistency": .78, "days": 4,
                             "shares": {"eating": .75, "cooking": .5}}},
                {"status": "partial", "activities": ["relaxing"], "abstained": True,
                 "activity_confidences": {"eating": .52, "relaxing": .9}, "uncertain_activities": ["eating"]},
                {"status": "uncertain", "activities": [], "abstained": True,
                 "activity_confidences": {"eating": .52, "relaxing": .51}, "uncertain_activities": ["eating", "relaxing"]},
                {"status": "no_model"},
            ):
                label.show_prediction(result)
                self.pump()
                self.assertGreater(label.winfo_width(), 1)
                self.assertLessEqual(int(label.cget("wraplength")), label.winfo_width() - 8)
                self.assertLessEqual(label.winfo_reqwidth(), label.winfo_width())
                self.assertLessEqual(label.winfo_reqheight(), label.winfo_height())

    def test_comparison_columns_fit_and_clear_on_model_change_and_reset(self):
        from activity import reset_activity_display

        self.load_home()
        self.window.geometry("1480x900")
        self.window.deiconify()
        self.ctx.simulation_menu.invoke("Manual")
        self.pump()
        label = self.ctx.activity_label
        rf = {"status": "partial", "activities": ["relaxing"], "abstained": True,
              "activity_confidences": {"eating": .52, "relaxing": .9}, "uncertain_activities": ["eating"]}
        gb = {"status": "ready", "activities": ["eating", "relaxing"],
              "activity_confidences": {"eating": .8, "relaxing": .95}}
        for panel_width in (420, 320):
            self.ctx.activity_frame.master.configure(width=panel_width)
            label.show_prediction({"comparisons": {"random_forest": rf, "gradient_boosting": gb}})
            self.pump()
            self.assertTrue(label.secondary.winfo_ismapped())
            self.assertEqual([title.cget("text") for title in label.titles], ["Random Forest", "Gradient Boosting"])
            self.assertLess(label.winfo_rootx(), label.secondary.winfo_rootx())
            self.assertIn("Uncertain: eating", label.cget("text"))
            self.assertIn("eating (80%)", label.secondary.cget("text"))
            for widget in (label, label.secondary):
                self.assertLessEqual(widget.winfo_reqwidth(), widget.winfo_width())
                self.assertLessEqual(widget.winfo_reqheight(), widget.winfo_height())
        reset_activity_display(label)
        self.pump()
        self.assertEqual(label.cget("text"), "Activity: None")
        self.assertEqual(label.secondary.cget("text"), "Activity: None")
        label.show_prediction({"status": "no_model"})
        self.pump()
        self.assertIn("no trained model", label.cget("text"))
        self.assertIn("no trained model", label.secondary.cget("text"))
        self.assertTrue(label.secondary.winfo_ismapped())
        label.show_prediction(rf)
        self.pump()
        self.assertTrue(label.secondary.winfo_ismapped())
        self.assertIn("Uncertain: eating", label.cget("text"))
        self.assertIn("Activate the RF + Gradient Boosting comparison", label.secondary.cget("text"))
        label.show_prediction({**gb, "algorithm": "gradient_boosting"})
        self.pump()
        self.assertIn("Activate the RF + Gradient Boosting comparison", label.cget("text"))
        self.assertIn("eating (80%)", label.secondary.cget("text"))

    def test_activity_results_keep_their_height_when_timer_space_is_limited(self):
        self.load_home()
        self.window.geometry("1480x720")
        self.window.deiconify()
        self.ctx.simulation_menu.invoke("Manual")
        self.pump()
        label = self.ctx.activity_label
        # Larger fonts also exercise the wrapping needed on other platforms.
        for widget in (label, label.secondary):
            widget.configure(font=("Helvetica", 14))
        result = {"status": "ready", "activities": ["eating", "relaxing"],
                  "activity_confidences": {"eating": .8, "relaxing": .95}}
        # The live routine panel shows all its lines, as during a simulation of a
        # house whose person has a routine history.
        routine_context = {
            "weekday": "Monday", "clock": "18:30", "profile": "Test person", "days": 4, "consistency": .78,
            "tolerance_minutes": 15, "shares": {"relaxing": .75, "cooking": .5, "eating": .25},
            "most_likely": {"activity": "relaxing", "share": .75},
            "next": {"activity": "sleeping", "start": "22:45", "share": .75}}
        for panel_width in (420, 320):
            with self.subTest(panel_width=panel_width):
                panel = self.ctx.activity_frame
                panel.master.configure(width=panel_width)
                label.show_prediction({"comparisons": {"random_forest": result, "gradient_boosting": result},
                                       "routine": routine_context, "routine_recognized": ["eating", "relaxing"],
                                       "routine_session": {"score": 82, "minutes": 240}})
                self.pump()
                self.assertTrue(panel.winfo_ismapped())
                for widget in (label, label.secondary):
                    self.assertTrue(widget.winfo_ismapped())
                    self.assertLessEqual(widget.winfo_reqwidth(), widget.winfo_width())
                    self.assertLessEqual(widget.winfo_reqheight(), widget.winfo_height())
                timer = self.ctx.timer_frame.master
                self.assertTrue(timer.winfo_ismapped())
                self.assertGreater(timer.winfo_height(), 0)
                self.assertLessEqual(timer.winfo_y() + timer.winfo_height(), panel.winfo_y())
                self.assertLessEqual(panel.winfo_y() + panel.winfo_height(), panel.master.winfo_height())
                # The routine panel stays between House setup and the predictions.
                routine = self.ctx._routine_now.frame
                self.assertIn("Session consistency: 82/100", self.ctx._routine_now.text.get())
                self.assertLessEqual(routine.winfo_y() + routine.winfo_height(), panel.winfo_y())

    def test_routine_generator_simplified_controls_and_automatic_preview_reject_stale_invalid_json(self):
        from app.ui.routine_generator import open_routine_generator

        self.load_home()
        routine = open_routine_generator(self.ctx)
        self.addCleanup(routine.close)
        routine.window.geometry("900x650")
        routine.window.deiconify()
        self.pump()
        self.assertEqual((routine.seed.get(), routine.sample_seconds.get(), routine.partition.get()),
                         ("42", "60", "source"))
        self.assertTrue(routine.train_after_save.get())
        self.assertEqual([button.cget("text") for button in routine.buttons], [
            "Propose with Gemini", "Load routine…", "Save routine…", "Generate model & try on map",
            "Generate independent days (no training)"])
        self.assertEqual((routine.day_count.get(), routine.day_sample_seconds.get()), ("35", "15"))
        for button in routine.buttons:
            self.assertTrue(button.winfo_ismapped())
            self.assertLessEqual(button.winfo_rootx() + button.winfo_width(),
                                 routine.window.winfo_rootx() + routine.window.winfo_width())
            self.assertLessEqual(button.winfo_rooty() + button.winfo_height(),
                                 routine.window.winfo_rooty() + routine.window.winfo_height())
        routine.load_example()
        routine.tabs.select(2)
        self.pump()
        self.assertGreater(len(routine.preview.get_children()), 0)
        routine.tabs.select(routine.editor)
        self.pump()
        routine.editor.delete("1.0", tk.END)
        routine.editor.insert("1.0", "{")
        routine.tabs.select(2)
        self.pump()
        self.assertEqual(routine.preview.get_children(), ())
        self.assertIn("Preview unavailable", routine.preview_note.get("1.0", "end-1c"))
        self.assertIn("Invalid JSON", routine.status.get())
        with patch.object(routine, "_worker") as worker:
            routine.generate_button.invoke()
            worker.assert_not_called()
        self.assertEqual(har_storage.list_sessions(), [])
        routine.load_example()
        routine.tabs.select(2)
        self.pump()
        self.assertGreater(len(routine.preview.get_children()), 0)
        self.assertIn("Routine validated", routine.status.get())

    def test_manual_har_receives_the_start_hour_and_rollover_instead_of_elapsed_time_as_clock(self):
        from datetime import timedelta
        from activity import process_activities

        self.load_home()
        self.ctx.simulation_menu.invoke("Manual")
        self.pump()
        timer = self.ctx.timer_app_instance
        timer.start_hour_entry.delete(0, tk.END)
        timer.start_hour_entry.insert(0, "23:59")
        timer.start_stop()
        timer.elapsed_time = timedelta(seconds=2)
        with patch("har.runtime.process_frame", return_value={"status": "no_model", "activities": []}) as process:
            process_activities(None, timer, self.ctx.house_state.sensor_states(),
                               self.ctx.house_state, self.ctx._manual_runtime_sources)
        self.assertEqual(process.call_args.args[3], 120)
        self.assertEqual(process.call_args.kwargs["clock_seconds"], 60)
        timer.start_stop()

    def test_routine_preview_exposes_explicit_time_limits_in_english(self):
        from app.ui.routine_generator import open_routine_generator
        from har.routines import example_plan
        from har.runtime import current_runtime

        self.load_home()
        routine = open_routine_generator(self.ctx)
        self.addCleanup(routine.close)
        plan = example_plan(current_runtime(self.ctx), routine.catalogue)
        plan["periods"] = [period for period in plan["periods"] if period["labels"]]
        plan["periods"][0]["time_policy"] = "strict"
        routine._set_plan(plan)
        routine.validate()
        self.pump()
        rows = [routine.preview.item(iid, "values") for iid in routine.preview.get_children()]
        self.assertEqual(rows[0][4], "Only these hours")

    def test_routine_generator_local_example_save_load_and_generation_leave_house_untouched(self):
        from app.ui.routine_generator import open_routine_generator

        self.load_home()
        before = copy.deepcopy((self.ctx.read_devices, self.ctx.read_sensors, self.ctx.har_config))
        self.ctx.training_menu.invoke("Generate daily routine…")
        self.pump()
        routine = self.ctx._routine_generator_window
        self.addCleanup(routine.close)
        self.assertIs(open_routine_generator(self.ctx), routine)
        routine.window.geometry("900x650")
        self.pump()
        for button in routine.buttons:
            self.assertTrue(button.winfo_ismapped())
            self.assertLessEqual(button.winfo_rootx() + button.winfo_width(),
                                 routine.window.winfo_rootx() + routine.window.winfo_width())
        routine.load_example()
        routine.validate()
        self.assertGreater(len(routine.preview.get_children()), 0)
        routine.api_key.set("NOT_TO_BE_SAVED")
        path = self.root / "routine.json"
        with patch("app.ui.routine_generator.ask_save_file", return_value=str(path)):
            routine.save()
        self.assertNotIn("NOT_TO_BE_SAVED", path.read_text())
        with patch("app.ui.routine_generator.ask_open_file", return_value=str(path)):
            routine.load()
        routine.sample_seconds.set("300")
        routine.train_after_save.set(False)
        routine.generate()
        deadline = time.monotonic() + 10
        while routine._busy and time.monotonic() < deadline:
            self.pump()
            time.sleep(.01)
        self.pump()
        self.assertFalse(routine._busy)
        self.assertIn("Saved", routine.status.get())
        sessions = har_storage.list_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["provenance"], "scripted-synthetic")
        self.assertIn("frame_encoding", har_storage.read_json(har_storage.session_path(sessions[0]["session_id"])))
        self.assertEqual((self.ctx.read_devices, self.ctx.read_sensors, self.ctx.har_config), before)
        self.assertIsNone(getattr(self.ctx, "timer_app_instance", None))

    def test_routine_generator_saves_independent_days_without_training(self):
        from app.ui.routine_generator import open_routine_generator

        self.load_home()
        before = copy.deepcopy((self.ctx.read_devices, self.ctx.read_sensors, self.ctx.har_config))
        routine = open_routine_generator(self.ctx)
        self.addCleanup(routine.close)
        routine.load_example()
        routine.day_count.set("0")
        with patch.object(routine, "_worker") as worker:
            routine.generate_days_button.invoke()
            worker.assert_not_called()
        self.assertIn("between 1 and 366", routine.status.get())
        routine.day_count.set("2")
        routine.day_sample_seconds.set("300")
        with patch.object(routine, "_train_and_try") as train:
            routine.generate_days_button.invoke()
            self._wait_for_routine(routine)
        train.assert_not_called()
        self.assertIn("2 independent days", routine.status.get())
        self.assertIn("No model was trained", routine.status.get())
        sessions = [har_storage.load_session(item["session_id"]) for item in har_storage.list_sessions()]
        self.assertEqual(len(sessions), 2)
        self.assertEqual(sorted(session["generator"]["independent_days"]["day_index"] for session in sessions),
                         [0, 1])
        self.assertEqual({session["generator"]["sample_seconds"] for session in sessions}, {300})
        self.assertEqual(har_storage.list_model_metadata(), [])
        self.assertEqual((self.ctx.read_devices, self.ctx.read_sensors, self.ctx.har_config), before)
        # Days saved before Device_Entrance existed are reused when more days are requested.
        for session in sessions:
            path = har_storage.session_path(session["session_id"])
            stored = har_storage.read_json(path)
            del stored["catalogue"]["device_categories"]["Device_Entrance"]
            del stored["catalogue"]["device_types"]["Front Door"]
            har_storage.atomic_json(path, stored)
        routine.day_count.set("3")
        with patch.object(routine, "_train_and_try"):
            routine.generate_days_button.invoke()
            self._wait_for_routine(routine)
        self.assertIn("3 independent days", routine.status.get())
        catalogues = [har_storage.read_json(har_storage.session_path(item["session_id"]))["catalogue"]
                      for item in har_storage.list_sessions()]
        self.assertEqual(sorted("Device_Entrance" in catalogue["device_categories"] for catalogue in catalogues),
                         [False, False, True])

    def test_routine_generator_shows_active_house_and_blocks_proposal_for_empty_map(self):
        from app.ui.routine_generator import open_routine_generator

        routine = open_routine_generator(self.ctx)
        self.addCleanup(routine.close)
        self.pump()
        self.assertTrue(routine.house_heading.winfo_ismapped())
        self.assertEqual(routine.house_heading.cget("text"), "Active house: House (unsaved)")
        routine.api_key.set("")
        with patch("har.routine_llm.requests.post") as post:
            routine.buttons[0].invoke()
            self._wait_for_routine(routine)
        post.assert_not_called()
        self.assertIn("active house has no usable objects", routine.status.get())

        self.load_home()
        self.assertTrue(routine._closed)
        loaded = open_routine_generator(self.ctx)
        self.addCleanup(loaded.close)
        self.assertEqual(loaded.house_heading.cget("text"), "Active house: smoke-home")
        self.ctx.har_config["house_label"] = "Casa di Teo"
        self.assertIs(open_routine_generator(self.ctx), loaded)
        self.assertEqual(loaded.house_heading.cget("text"), "Active house: Casa di Teo")

    def test_routine_generator_gemini_worker_returns_to_ui_and_house_change_closes_window(self):
        from app.ui.routine_generator import open_routine_generator
        from har.routines import example_plan
        from har.runtime import current_runtime
        import threading

        self.load_home()
        routine = open_routine_generator(self.ctx)
        self.addCleanup(routine.close)
        value = example_plan(current_runtime(self.ctx), routine.catalogue)
        routine.api_key.set("FAKE")
        main_thread = threading.get_ident()
        called = []

        def propose(*args, **kwargs):
            called.append(threading.get_ident())
            return {"plan": value, "provider": "gemini", "model": "test-model"}

        with patch("har.routine_llm.suggest_plan", side_effect=propose):
            routine.propose()
            deadline = time.monotonic() + 5
            while routine._busy and time.monotonic() < deadline:
                self.pump()
                time.sleep(.01)
        self.assertTrue(called)
        self.assertNotEqual(called[0], main_thread)
        self.assertEqual(routine._plan()["name"], value["name"])
        self.assertEqual(routine.planning["provider"], "gemini")
        scenario._clear_scenario(self.ctx, self.ctx.canvas)
        self.pump()
        self.assertTrue(routine._closed)
        self.assertIsNone(self.ctx._routine_generator_window)

    def test_routine_now_panel_follows_the_start_date_and_resets_with_manual(self):
        from har import profiles
        from har.consistency import consistency_report

        self.load_home()
        panel = self.ctx._routine_now
        self.assertIn("Choose the person living here", panel.text.get())
        profile = profiles.create_profile("Andrea")
        days = [{"label": "day", "weekday": 0, "intervals": [("cooking", 660, 720)]} for _ in range(3)]
        profiles.save_report(profile["profile_id"], "Andrea", consistency_report(days))
        self.ctx.har_config["profile_id"] = profile["profile_id"]
        self.ctx._house_setup.refresh()
        self.assertEqual(panel.text.get(), panel.IDLE)

        self.ctx.simulation_menu.invoke("Manual")
        self.pump()
        timer = self.ctx.timer_app_instance
        self.assertIs(self.ctx.activity_label.routine_panel, panel)
        timer.start_hour_entry.delete(0, tk.END)
        timer.start_hour_entry.insert(0, "10:00")
        timer.start_date_entry.delete(0, tk.END)
        timer.start_date_entry.insert(0, "2026-01-05")  # a Monday
        timer.start_stop_button.invoke()
        self.pump()
        timer.advance_button.invoke()
        self.pump()
        text = panel.text.get()
        self.assertIn("Andrea · Monday 10:15", text)
        self.assertIn("Next likely: cooking at 11:00 (100% of Mondays)", text)
        self.assertIn("Session consistency: 100/100", text)
        self.assertLessEqual(panel.label.winfo_reqwidth(), panel.frame.winfo_width())

        timer.reset_button.invoke()
        self.pump()
        self.window.after(150)
        self.pump()
        self.assertEqual(panel.text.get(), panel.IDLE)
        self.ctx.simulation_menu.invoke("Manual")
        self.pump()
        self.assertEqual(self.ctx.timer_app_instance.start_date_entry.get(), "2026-01-05")

    def test_person_profile_days_are_generated_merged_and_shown_in_house_setup(self):
        from app.ui.routine_consistency import open_routine_consistency
        from har import profiles
        from har.routines import example_plan
        from har.runtime import current_runtime

        self.load_home()
        setup = self.ctx._house_setup
        self.assertEqual((setup.model.get(), setup.profile.get()), ("None", "None"))
        with patch("app.ui.house_setup.simpledialog.askstring", return_value="Andrea"):
            setup.new_profile()
        self.pump()
        window = self.ctx._routine_consistency_window
        self.addCleanup(window.close)
        profile_id = self.ctx.har_config["profile_id"]
        self.assertEqual((setup.profile.get(), window.profile_name.get()), ("Andrea", "Andrea"))
        self.assertIs(open_routine_consistency(self.ctx), window)
        self.ctx.training_menu.invoke("Weekly routine consistency…")
        self.pump()
        self.assertIs(self.ctx._routine_consistency_window, window)
        plan = example_plan(current_runtime(self.ctx), window.catalogue)
        day_path, week_path = self.root / "day.json", self.root / "week.json"
        har_storage.atomic_json(day_path, plan)
        with patch("app.ui.routine_consistency.ask_open_file", return_value=str(day_path)):
            window.choose_day("Monday")
        window.copy_or_clear("Monday")
        self.assertEqual(window.day_labels["Friday"].cget("text"), plan["name"])
        with patch("app.ui.routine_consistency.ask_save_file", return_value=str(week_path)):
            window.save_weekly()
        window.copy_or_clear("Friday")
        self.assertEqual(window.day_labels["Friday"].cget("text"), "No routine")
        with patch("app.ui.routine_consistency.ask_open_file", return_value=str(week_path)):
            window.load_weekly()
        self.assertEqual(window.day_labels["Friday"].cget("text"), plan["name"])

        def wait():
            deadline = time.monotonic() + 10
            while window._busy and time.monotonic() < deadline:
                self.pump()
                time.sleep(.01)
            self.pump()
        window.day_count.set("14")
        window.first_date.set("2026-01-05")
        window.generate()
        wait()
        self.assertEqual(len(window.summary.get_children()), 5)
        self.assertGreater(len(window.detail.get_children()), 0)
        self.assertIn("Overall consistency of Andrea", window.overall.cget("text"))
        self.assertEqual(window.first_date.get(), "2026-01-17")  # the next day after the weekdays generated
        self.assertIsNotNone(profiles.load_report(profile_id))
        self.assertEqual(profiles.load_profile(profile_id)["settings"]["days"], 14)
        setup.refresh()
        self.assertIn("Routine consistency of Andrea", setup.status.get())

        # A date already in the profile asks what to do; here the existing day is kept.
        window.day_count.set("1")
        window.first_date.set("2026-01-05")
        with patch("app.ui.routine_consistency.ask_merge_policy", return_value="skip") as ask:
            window.generate()
            wait()
        ask.assert_called_once()
        self.assertIn("1 existing day(s) kept unchanged", window.status.get())
        log = self.root / "activity_log.csv"
        log.write_text("activity,start,end\ncooking,2026-02-02 12:00,2026-02-02 12:30\n", encoding="utf-8")
        with patch("app.ui.routine_consistency.ask_open_files", return_value=[str(log)]):
            window.import_logs()
            wait()
        self.assertIn("Imported activity_log.csv", window.status.get())
        self.assertEqual(max(row["start"] for row in profiles.read_activities(profile_id)).date().isoformat(),
                         "2026-02-02")
        self.assertEqual(len(window.filter_combo.cget("values")), 2)
        window.house_filter.set(window.filter_combo.cget("values")[1])
        window.show_filtered()
        wait()
        self.assertIn(self.ctx.har_config["house_label"], window.overall.cget("text"))
        setup.model.set("None")
        setup.choose_model()
        self.assertIsNone(self.ctx.har_config["model_id"])
        scenario._clear_scenario(self.ctx, self.ctx.canvas)
        self.pump()
        self.assertTrue(window._closed)
        self.assertIsNone(self.ctx._routine_consistency_window)

    def test_routine_generator_displays_sanitized_google_error_and_allows_retry(self):
        from app.ui.routine_generator import open_routine_generator

        self.load_home()
        routine = open_routine_generator(self.ctx)
        self.addCleanup(routine.close)
        routine.api_key.set("PRIVATE_TEST_KEY")
        response = SimpleNamespace(status_code=400, json=lambda: {"error": {
            "status": "INVALID_ARGUMENT", "message": "API key not valid: PRIVATE_TEST_KEY",
            "details": [{"reason": "API_KEY_INVALID"}]}})
        with patch("har.routine_llm.requests.post", return_value=response):
            routine.propose()
            deadline = time.monotonic() + 5
            while routine._busy and time.monotonic() < deadline:
                self.pump()
                time.sleep(.01)
        self.assertFalse(routine._busy)
        self.assertIn("API_KEY_INVALID", routine.status.get())
        self.assertNotIn("PRIVATE_TEST_KEY", routine.status.get())
        self.assertTrue(all(str(button.cget("state")) == "normal" for button in routine.buttons))
        self.assertEqual(har_storage.list_sessions(), [])

    def test_routine_generator_long_gemini_error_keeps_layout_and_buttons_clickable(self):
        from app.ui.routine_generator import open_routine_generator
        from har.routine_llm import InvalidRoutineProposal
        from har.routines import example_plan
        from har.runtime import current_runtime

        self.load_home()
        routine = open_routine_generator(self.ctx)
        self.addCleanup(routine.close)
        routine.window.geometry("1120x800")
        routine.window.deiconify()
        routine.window.lift()
        self.pump()

        def layout():
            return [(widget.winfo_rootx(), widget.winfo_rooty(), widget.winfo_width(), widget.winfo_height())
                    for widget in (*routine.buttons, routine.tabs, routine.status_box)]

        before = layout()
        message = "Period 3: the proposed appliance needs a covering PIR and measured power. " * 60
        plan = example_plan(current_runtime(self.ctx), routine.catalogue)
        routine.api_key.set("FAKE")
        with patch("har.routine_llm.suggest_plan",
                   side_effect=InvalidRoutineProposal(plan, "test-model", message)):
            routine.propose()
            deadline = time.monotonic() + 5
            while routine._busy and time.monotonic() < deadline:
                self.pump()
                time.sleep(.01)
        self.pump()
        self.assertFalse(routine._busy)
        self.assertIn(message.strip(), routine.status.get())
        self.assertEqual(routine.status_box.get("1.0", "end-1c"), routine.status.get())
        self.assertEqual(layout(), before)
        window_bottom = routine.window.winfo_rooty() + routine.window.winfo_height()
        for button in routine.buttons:
            self.assertEqual(str(button.cget("state")), "normal")
            self.assertLessEqual(button.winfo_rooty() + button.winfo_height(), window_bottom)
            x = button.winfo_rootx() + button.winfo_width() // 2
            y = button.winfo_rooty() + button.winfo_height() // 2
            self.assertIs(routine.window.winfo_containing(x, y), button)
        load = routine.buttons[1]
        with patch("app.ui.routine_generator.ask_open_file", return_value="") as ask:
            load.event_generate("<ButtonPress-1>", x=load.winfo_width() // 2, y=load.winfo_height() // 2)
            load.event_generate("<ButtonRelease-1>", x=load.winfo_width() // 2, y=load.winfo_height() // 2)
            self.pump()
        ask.assert_called_once()
        # The loading modal withdraws this window; its Text is refreshed only once shown again.
        shown = routine.status_box.get("1.0", "end-1c")
        routine.window.withdraw()
        self.pump()
        routine.status.set("Updated while the loading window owns focus.")
        self.pump()
        self.assertEqual(routine.status_box.get("1.0", "end-1c"), shown)
        routine.window.deiconify()
        self.pump()
        self.assertEqual(routine.status_box.get("1.0", "end-1c"), "Updated while the loading window owns focus.")

    def test_long_status_messages_do_not_move_controls_in_har_windows(self):
        from tkinter import ttk
        from app.ui.har_comparison import open_house_comparison
        from app.ui.learned_har import open_learned_har

        def controls(top):
            found, pending = [], [top]
            while pending:
                widget = pending.pop()
                pending.extend(widget.winfo_children())
                if isinstance(widget, (ttk.Button, tk.Button, ttk.Checkbutton, tk.Checkbutton,
                                       ttk.Combobox, ttk.Entry)) and widget.winfo_ismapped():
                    found.append(widget)
            return found

        def assert_fixed(top, variable):
            self.pump()
            widgets = controls(top)
            self.assertTrue(widgets)
            before = [(widget.winfo_rootx(), widget.winfo_rooty(), widget.winfo_height()) for widget in widgets]
            variable.set("A long error that previously wrapped over many lines. " * 60)
            self.pump()
            self.assertEqual([(widget.winfo_rootx(), widget.winfo_rooty(), widget.winfo_height())
                              for widget in widgets], before)

        self.load_home()
        learned = open_learned_har(self.ctx)
        learned.window.deiconify()
        for index in range(3):
            learned.tabs.select(index)
            assert_fixed(learned.window, learned.status)
        self.assertEqual(learned.status_box.get("1.0", "end-1c"), learned.status.get())
        learned.close()
        comparison = open_house_comparison(self.ctx)
        comparison.window.deiconify()
        assert_fixed(comparison.window, comparison.status)
        comparison.close()
        self.pump()
        panel, _hat = self.open_training_panel()
        assert_fixed(self.window, panel.status)

    def test_routine_activity_policy_blocks_new_proposals_until_enabled_and_registers_only_saved_examples(self):
        import json
        import threading

        routine = self._routine_training_house(source_count=0)
        har_storage.save_activity_names(["cooking"])
        routine.window.geometry("900x650")
        routine.window.deiconify()
        self.pump()
        self.assertTrue(routine.allow_new_activities.get())
        self.assertTrue(routine.new_activity_option.winfo_ismapped())
        self.assertLessEqual(routine.new_activity_option.winfo_rooty() + routine.new_activity_option.winfo_height(),
                             routine.window.winfo_rooty() + routine.window.winfo_height())
        value = routine._plan()
        value["periods"] = value["periods"][:1]
        value["periods"][0]["labels"] = ["baking bread"]
        routine.api_key.set("FAKE_POLICY_KEY")
        routine.allow_new_activities.set(False)
        started, release = threading.Event(), threading.Event()
        response = SimpleNamespace(status_code=200, json=lambda: {"candidates": [{
            "finishReason": "STOP", "content": {"parts": [{"text": json.dumps(value)}]}}]})

        def respond(*_args, **_kwargs):
            started.set()
            if not release.wait(5):
                raise AssertionError("Test did not release the mocked Gemini response")
            return response

        with patch("har.routine_llm.requests.post", side_effect=respond) as post:
            routine.propose()
            try:
                self.assertTrue(started.wait(2))
                self.assertEqual(str(routine.new_activity_option.cget("state")), "disabled")
                # Programmatic changes cannot change a request's captured policy.
                routine.allow_new_activities.set(True)
            finally:
                release.set()
            self._wait_for_routine(routine)
        post.assert_called_once()
        self.assertIn("needs correction", routine.status.get())
        self.assertEqual(json.loads(routine.editor.get("1.0", "end-1c")), value)
        self.assertEqual(har_storage.load_activity_names(), ["cooking"])
        self.assertEqual(har_storage.list_sessions(), [])
        self.assertEqual(str(routine.new_activity_option.cget("state")), "normal")
        routine.allow_new_activities.set(False)
        with self.assertRaises(ValueError):
            routine.generate()
        routine.allow_new_activities.set(True)
        routine.validate()
        self.assertEqual(har_storage.load_activity_names(), ["cooking"])
        routine.train_after_save.set(False)
        routine.generate()
        self._wait_for_routine(routine)
        self.assertEqual(har_storage.load_activity_names(), ["cooking", "baking_bread"])
        sessions = har_storage.list_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertTrue(sessions[0]["generator"]["planning"]["allow_new_activities"])

    def test_routine_activity_policy_persists_and_a_new_english_activity_trains_and_recognizes(self):
        self.window.geometry("1480x900")
        self.window.deiconify()
        routine = self._routine_training_house(source_count=0)
        har_storage.save_activity_names(["cooking"])
        routine.allow_new_activities.set(False)
        routine.api_key.set("PRIVATE_POLICY_KEY_NOT_SAVED")
        path = self.root / "routine-policy.json"
        with patch("app.ui.routine_generator.ask_save_file", return_value=str(path)):
            routine.save()
        saved = har_storage.read_json(path)
        self.assertIs(saved["planning"]["allow_new_activities"], False)
        self.assertNotIn("PRIVATE_POLICY_KEY_NOT_SAVED", path.read_text())
        routine.allow_new_activities.set(True)
        with patch("app.ui.routine_generator.ask_open_file", return_value=str(path)):
            routine.load()
        self.assertFalse(routine.allow_new_activities.get())
        saved["planning"].pop("allow_new_activities")
        legacy = self.root / "legacy-routine-policy.json"
        har_storage.atomic_json(legacy, saved)
        for current in (True, False):
            routine.allow_new_activities.set(current)
            with patch("app.ui.routine_generator.ask_open_file", return_value=str(legacy)):
                routine.load()
            self.assertIs(routine.allow_new_activities.get(), current)

        value = routine._plan()
        value["periods"] = value["periods"][:1]
        value["periods"][0]["labels"] = ["baking bread"]
        routine._set_plan(value)
        routine.allow_new_activities.set(True)
        custom_path = self.root / "custom-activity-routine.json"
        with patch("app.ui.routine_generator.ask_save_file", return_value=str(custom_path)):
            routine.save()
        self.assertIs(har_storage.read_json(custom_path)["planning"]["allow_new_activities"], True)
        self.assertEqual(har_storage.load_activity_names(), ["cooking"])
        with patch("app.ui.learned_har.ask_model_name", return_value="New English activity comparison"), \
                patch("sensor._get_llm_smartmeter_consumption", return_value=None):
            routine.generate()
            self._wait_for_routine(routine)
            self.assertIsNone(getattr(self.ctx, "_learned_har_window", None))
            model = har_storage.list_models()[0]
            self.assertEqual(model["labels"], ["baking_bread"])
            self.assertEqual(self.ctx.har_config["model_id"], model["model_id"])
            self.assertIn("baking_bread", har_storage.load_activity_names())
            x, y = to_canvas(self.ctx.canvas, 100, 100)
            interaction(self.ctx.canvas, self.ctx.timer_app_instance, SimpleNamespace(x=x, y=y),
                        self.ctx.activity_label, self.ctx.house_state, self.ctx._manual_runtime_sources)
            self.ctx.timer_app_instance.advance_button.invoke()
            self.pump()
            for prediction in self.ctx.house_state.activity_state()["har_prediction"]["comparisons"].values():
                self.assertIn("baking_bread", prediction["activities"])

    def test_gemini_skips_unknown_labelled_periods_and_saved_gaps_are_not_negative_examples(self):
        import json

        routine = self._routine_training_house(source_count=0)
        value = {"schema_version": 1, "name": "Partly supported day", "assumptions": [], "periods": [
            {"start": "07:00", "end": "08:00", "labels": ["cooking"], "mode": "use",
             "category": "Device_Cooking", "device_type": "Oven"},
            {"start": "17:00", "end": "19:00", "labels": ["working"], "mode": "unknown",
             "category": None, "device_type": None},
        ]}
        response = SimpleNamespace(status_code=200, json=lambda: {"candidates": [{
            "finishReason": "STOP", "content": {"parts": [{"text": json.dumps(value)}]}}]})
        routine.api_key.set("FAKE_KEY")
        with patch("har.routine_llm.requests.post", return_value=response) as post:
            routine.propose()
            self._wait_for_routine(routine)
            self.assertEqual(len(routine._plan()["periods"]), 1)
            self.assertIn("skipped", routine.status.get())
            self.assertIn("working", " ".join(routine._plan()["assumptions"]))
            routine.tabs.select(2)
            self.pump()
            self.assertEqual(len(routine.preview.get_children()), 1)
            # An older, already generated draft is cleaned without another API call.
            routine._set_plan(value)
            routine.train_after_save.set(False)
            routine.generate()
            self._wait_for_routine(routine)
            self.assertEqual(len(json.loads(routine.editor.get("1.0", "end-1c"))["periods"]), 1)
            post.assert_called_once()
        session = har_storage.list_sessions()[0]
        self.assertIsNone(next(frame for frame in session["frames"] if frame["time_seconds"] == 17 * 3600)["labels"])
        self.assertNotIn("working", har_storage.load_activity_names())
        self.assertIsNone(self.ctx.har_config["model_id"])

    def test_invalid_gemini_proposal_stays_editable_and_cannot_generate_until_corrected(self):
        from app.ui.routine_generator import open_routine_generator
        from har.routines import example_plan
        from har.runtime import current_runtime
        import json

        self.load_home()
        routine = open_routine_generator(self.ctx)
        self.addCleanup(routine.close)
        invalid = example_plan(current_runtime(self.ctx), routine.catalogue)
        invalid["periods"][0].update(mode="idle", category=None)
        routine.api_key.set("PRIVATE_TEST_KEY")
        response = SimpleNamespace(status_code=200, json=lambda: {"candidates": [{
            "finishReason": "STOP", "content": {"parts": [{"text": json.dumps(invalid)}]}}]})
        with patch("har.routine_llm.requests.post", return_value=response) as post:
            routine.propose()
            deadline = time.monotonic() + 5
            while routine._busy and time.monotonic() < deadline:
                self.pump()
                time.sleep(.01)
        self.assertFalse(routine._busy)
        self.assertEqual(json.loads(routine.editor.get("1.0", "end-1c")), invalid)
        self.assertIn("needs correction", routine.status.get())
        self.assertNotIn("PRIVATE_TEST_KEY", routine.status.get())
        with self.assertRaisesRegex(ValueError, "No supported labelled activities"):
            routine.generate()
        self.assertEqual(har_storage.list_sessions(), [])
        invalid["periods"][0].update(mode="use", category="Device_Cooking")
        routine._set_plan(invalid)
        routine.validate()
        self.assertGreater(len(routine.preview.get_children()), 0)
        post.assert_called_once()

    def test_routine_generator_invalid_plan_does_not_create_a_session(self):
        from app.ui.routine_generator import open_routine_generator

        self.load_home()
        routine = open_routine_generator(self.ctx)
        self.addCleanup(routine.close)
        routine.editor.insert("1.0", '{"invalid": true}')
        routine._safe(routine.generate)
        self.assertIn("schema", routine.status.get())
        self.assertFalse(routine._busy)
        self.assertEqual(har_storage.list_sessions(), [])

    def test_closing_routine_generator_cancels_pending_session_save(self):
        from app.ui.routine_generator import open_routine_generator
        import threading

        self.load_home()
        routine = open_routine_generator(self.ctx)
        self.addCleanup(routine.close)
        routine.load_example()
        started, release = threading.Event(), threading.Event()

        def generate(*args, **kwargs):
            started.set()
            if not release.wait(5):
                raise AssertionError("Test did not release the generator")
            yield {"generator": {}}

        with patch("app.ui.routine_generator.generate_source_sessions", side_effect=generate), \
                patch("app.ui.routine_generator.storage.save_session") as save:
            routine.generate()
            self.assertTrue(started.wait(2))
            routine.close()
            release.set()
            result, error = routine._jobs.get(timeout=5)
            self.assertIsNone(error)
            self.assertIsNone(result)
            save.assert_not_called()
        self.pump()

    def _routine_training_house(self, source_count=2):
        from app.ui.routine_generator import open_routine_generator
        from har.routines import example_plan, generate_session
        from har.runtime import current_runtime

        self.load_home()
        self.ctx.read_sensors[0].direction = 45
        self.ctx.read_sensors.append(Sensor("routine-meter", 100, 100, "Smart Meter", 0, 2500, 1, 0,
                                            associated_device="oven"))
        runtime = current_runtime(self.ctx)
        routine = open_routine_generator(self.ctx)
        self.addCleanup(routine.close)
        value = example_plan(runtime, routine.catalogue)
        for seed in range(10, 10 + source_count):
            session = generate_session(value, runtime, routine.catalogue, seed=seed, sample_seconds=300)
            har_storage.save_session(session, compact=True)
        routine._set_plan(value)
        routine.sample_seconds.set("300")
        return routine

    def _wait_for_routine(self, routine):
        deadline = time.monotonic() + 15
        while routine._busy and time.monotonic() < deadline:
            self.pump()
            time.sleep(.01)
        self.pump()
        self.assertFalse(routine._busy)
        self.assertIsNone(routine._loading_window)

    def test_routine_loading_bar_updates_on_ui_thread_and_failure_restores_the_generator(self):
        import threading

        self.window.deiconify()
        routine = self._routine_training_house(source_count=0)
        previous_model = "a" * 32
        self.ctx.har_config["model_id"] = previous_model
        released, started = threading.Event(), threading.Event()
        self.addCleanup(released.set)
        main_thread = threading.get_ident()
        changes = []
        routine.progress.trace_add("write", lambda *_: changes.append((threading.get_ident(), routine.progress.get())))

        def fail(*args, **kwargs):
            routine._report_progress(12)
            started.set()
            released.wait(5)
            raise ValueError("Forced generation failure")

        with patch("app.ui.routine_generator.generate_source_sessions", side_effect=fail), \
                patch("app.ui.learned_har.open_learned_har") as open_training:
            routine.generate()
            self.assertTrue(started.wait(3))
            observed = {}

            def inspect_loading():
                try:
                    loading = routine._loading_window
                    observed.update(mapped=bool(loading.winfo_ismapped()),
                                    grabbed=loading.grab_current() == loading,
                                    state=routine.window.state(), progress=routine.progress.get())
                    routine._safe(lambda: self.fail("A second operation cannot start while loading"))
                    observed["loading_retained"] = routine._loading_window is loading
                finally:
                    released.set()

            self.window.after(250, inspect_loading)
            self._wait_for_routine(routine)
            open_training.assert_not_called()
        self.assertEqual(observed, {"mapped": True, "grabbed": True, "state": "withdrawn", "progress": 12,
                                    "loading_retained": True})
        self.assertTrue(changes)
        self.assertTrue(all(thread == main_thread for thread, _value in changes))
        self.assertEqual(routine.window.state(), "normal")
        self.assertIn("Forced generation failure", routine.status.get())
        self.assertEqual(self.ctx.har_config["model_id"], previous_model)
        self.assertEqual(har_storage.list_sessions(), [])

    def test_routine_input_warning_is_rendered_before_worker_continues_and_survives_preview_refresh(self):
        import threading

        routine = self._routine_training_house(source_count=0)
        routine._diagnostic_plan = routine.validate()
        routine._show_loading()
        rendered = threading.Event()
        seen = []
        report = {"warnings": [{"activity": "cooking", "message": "Cooking inputs overlap with no tracked activity."}]}
        original = routine._apply_input_diagnostics
        main_thread = threading.get_ident()

        def display(value):
            # The modal owns focus: do not rewrite the withdrawn Preview Text.
            with patch.object(routine.preview_note, "insert", side_effect=AssertionError("Hidden Preview update")):
                original(value)
            seen.append((threading.get_ident(), routine._diagnostic_box.get("1.0", "end-1c")))
            self.assertEqual(str(routine._diagnostic_box["state"]), "disabled")
            rendered.set()

        def job():
            routine._report_input_diagnostics(report)
            self.assertTrue(rendered.is_set())
            return True

        with patch.object(routine, "_apply_input_diagnostics", side_effect=display):
            routine._worker(job, lambda _result: routine._finish_loading(restore=True))
            self._wait_for_routine(routine)
        self.assertEqual(seen[0][0], main_thread)
        self.assertIn("Cooking inputs overlap", seen[0][1])
        from app.ui.routine_generator import open_routine_generator

        self.assertIs(open_routine_generator(self.ctx), routine)
        self.assertIn("Cooking inputs overlap", routine.preview_note.get("1.0", "end-1c"))

    def test_closing_generator_cancels_pending_input_warning_without_starting_fit(self):
        import threading

        routine = self._routine_training_house(source_count=0)
        finished, fitted = threading.Event(), threading.Event()
        errors = []

        def work():
            try:
                routine._report_input_diagnostics({"warnings": []})
                fitted.set()
            except RuntimeError as error:
                errors.append(str(error))
            finally:
                finished.set()

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        routine.close()
        self.assertTrue(finished.wait(3))
        thread.join(1)
        self.assertFalse(fitted.is_set())
        self.assertEqual(errors, ["Model preparation cancelled."])

    def test_closing_loading_bar_cancels_training_before_model_save_and_activation(self):
        import threading

        routine = self._routine_training_house(source_count=3)
        sessions = har_storage.list_sessions()
        started, released, finished = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(released.set)

        def train(*args, progress, **kwargs):
            try:
                progress(0, 1)
                started.set()
                released.wait(5)
                progress(1, 1)
                self.fail("Cancelled training must stop before returning a model")
            finally:
                finished.set()

        with patch("app.ui.learned_har.ask_model_name", return_value="Cancelled model"), \
                patch("har.learning.train_comparison", side_effect=train), \
                patch("app.ui.routine_generator.storage.save_model") as save_model:
            routine._train_and_try(self.ctx.har_config["house_id"], sessions, [])
            self.assertTrue(started.wait(3))
            loading = routine._loading_window
            routine.close()
            released.set()
            self.assertTrue(finished.wait(3))
            save_model.assert_not_called()
        self.assertFalse(loading.winfo_exists())
        self.assertIsNone(self.ctx._routine_generator_window)
        self.assertIsNone(self.ctx.har_config["model_id"])
        self.assertEqual(len(har_storage.list_sessions()), 3)

    def test_generated_source_data_trains_activates_and_recognizes_manual_interaction(self):
        import csv
        import json

        self.window.geometry("1480x900")
        self.window.deiconify()
        routine = self._routine_training_house(source_count=0)
        self.assertEqual(har_storage.list_sessions(), [])
        self.assertTrue(routine.train_after_save.get())
        proposed = routine._plan()
        proposed["periods"] = proposed["periods"][:1]
        proposed["periods"][0]["require_device_on"] = True
        proposed["periods"][0]["require_presence"] = False
        routine.api_key.set("FAKE_TEST_KEY")
        response = SimpleNamespace(status_code=200, json=lambda: {"candidates": [{
            "finishReason": "STOP", "content": {"parts": [{"text": json.dumps(proposed)}]}}]})
        list_saved_models = har_storage.list_models
        with patch("app.ui.learned_har.ask_model_name", return_value="Generated routine comparison"), \
                patch("sensor._get_llm_smartmeter_consumption", return_value=None), \
                patch("har.routine_llm.requests.post", return_value=response) as post, \
                patch.object(har_storage, "list_sessions", wraps=har_storage.list_sessions) as read_sessions, \
                patch.object(har_storage, "list_models", side_effect=AssertionError("Model trees loaded just for names")):
            routine.propose()
            self._wait_for_routine(routine)
            routine.generate()
            self._wait_for_routine(routine)
            self.assertIsNone(getattr(self.ctx, "_learned_har_window", None))
            self.assertEqual(routine.progress.get(), 100)
            self.assertEqual(routine.window.state(), "withdrawn")
            read_sessions.assert_not_called()
            models = list_saved_models()
            self.assertEqual(len(models), 1, routine.status.get())
            model = models[0]
            self.assertEqual(model["display_name"], "Generated routine comparison")
            folder = har_storage.house_directory("models", model["source_house_id"], model["source_house_label"])
            model_path = folder / f"{model['model_id']}.json"
            self.assertTrue(model_path.is_file())
            with har_storage.sensor_csv_path(model_path).open(encoding="utf-8-sig", newline="") as stream:
                row, = csv.DictReader(stream)
            self.assertEqual((row["Activity"], row["routine-meter"]), ("cooking", "on"))
            self.assertEqual(self.ctx.har_config["model_id"], model["model_id"])
            self.assertEqual(set(model["models"]), {"random_forest", "gradient_boosting"})
            self.assertTrue(self.ctx.timer_app_instance.is_running)
            self.assertEqual(self.ctx._canvas_mode, "manual")
            self.assertTrue(self.ctx.canvas.bind("<Button-1>"))
            x, y = to_canvas(self.ctx.canvas, 100, 100)
            interaction(self.ctx.canvas, self.ctx.timer_app_instance, SimpleNamespace(x=x, y=y),
                        self.ctx.activity_label, self.ctx.house_state, self.ctx._manual_runtime_sources)
            self.ctx.timer_app_instance.advance_button.invoke()
            self.pump()
            predictions = self.ctx.house_state.activity_state()["har_prediction"]["comparisons"]
            for result in predictions.values():
                self.assertIn("cooking", result["activities"])
            sessions = har_storage.list_sessions()
            self.assertEqual(len(sessions), 9)
            used = set().union(*(set(model[field]) for field in (
                "source_training_sessions", "source_validation_sessions", "source_test_sessions")))
            self.assertEqual(used, {session["session_id"] for session in sessions})
            self.assertTrue(all("source_batch" in session["generator"] for session in sessions))
            post.assert_called_once()

    def test_data_only_and_target_generation_never_train_and_saved_training_still_needs_independent_runs(self):
        routine = self._routine_training_house(source_count=0)
        routine.train_after_save.set(False)
        with patch("app.ui.routine_generator.storage.save_model") as save_model:
            routine.generate()
            self._wait_for_routine(routine)
            routine.train_saved()
            self._wait_for_routine(routine)
            self.assertIn("1/3 independent", routine.status.get())
            routine.train_after_save.set(True)
            routine.partition.set("target")
            routine.generate()
            self._wait_for_routine(routine)
            save_model.assert_not_called()
        self.assertEqual(len(har_storage.list_sessions()), 2)
        self.assertIsNone(self.ctx.har_config["model_id"])
        self.assertIsNone(getattr(self.ctx, "timer_app_instance", None))

    def test_cancelled_training_keeps_session_and_retry_reuses_identical_observations(self):
        routine = self._routine_training_house(source_count=0)
        with patch("app.ui.learned_har.ask_model_name", return_value=None):
            routine.generate()
            self._wait_for_routine(routine)
            self.assertIsNone(getattr(self.ctx, "_learned_har_window", None))
            self.assertEqual(routine.window.state(), "normal")
            self.assertIn("Training cancelled", routine.status.get())
            original = {session["session_id"] for session in har_storage.list_sessions()}
            self.assertEqual(len(original), 9)
            routine.generate()
            self._wait_for_routine(routine)
            self.assertEqual({session["session_id"] for session in har_storage.list_sessions()}, original)
            routine.train_saved()
            self._wait_for_routine(routine)
            self.assertEqual({session["session_id"] for session in har_storage.list_sessions()}, original)
        self.assertEqual(har_storage.list_models(), [])
        self.assertIsNone(self.ctx.har_config["model_id"])

    def test_automatic_model_preserves_older_recordings_and_survives_optional_tree_export_failure(self):
        from har.demo import demo_sessions
        from har.learning import evaluate_model

        routine = self._routine_training_house(source_count=1)
        original = har_storage.list_sessions()[0]
        original_path = har_storage.session_path(original["session_id"])
        original_bytes = original_path.read_bytes()
        target = next(item for item in demo_sessions(sessions_per_house=3) if item["partition"] == "target")
        har_storage.save_session(target, compact=True)
        routine.export_trees.set(True)
        with patch("app.ui.learned_har.ask_model_name", return_value="New routine batch") as ask_name, \
                patch("har.tree_export.export_tree_images", side_effect=OSError("Forced tree export failure")) as export, \
                patch.object(har_storage, "load_session", wraps=har_storage.load_session) as load_session:
            routine.generate()
            self._wait_for_routine(routine)
            export.assert_called_once()
            self.assertIs(ask_name.call_args.kwargs["export_trees"], routine.export_trees)
        self.assertIsNone(getattr(self.ctx, "_learned_har_window", None))
        models = har_storage.list_models()
        self.assertEqual(len(models), 1, routine.status.get())
        used = set().union(*(set(models[0][field]) for field in (
            "source_training_sessions", "source_validation_sessions", "source_test_sessions")))
        self.assertEqual(len(used), 9)
        self.assertNotIn(original["session_id"], used)
        self.assertCountEqual([call.args[0] for call in load_session.call_args_list], [*used, target["session_id"]])
        self.assertEqual(original_path.read_bytes(), original_bytes)
        sessions = har_storage.list_sessions()
        self.assertEqual(len(sessions), 11)
        self.assertEqual(self.ctx.har_config["model_id"], models[0]["model_id"])
        report = har_storage.read_json(har_storage.DATA_DIR / "reports" / f"{models[0]['model_id']}_evaluation.json")
        self.assertEqual(report, evaluate_model(models[0], sessions))
        self.assertTrue(all(result["target_sessions"] == 1 for result in report["algorithms"].values()))
        self.assertIn("Tree export incomplete", routine.status.get())
        self.assertEqual(routine.window.state(), "normal")

    def test_late_training_completion_cannot_activate_in_another_house(self):
        routine = self._routine_training_house(source_count=3)
        sessions = har_storage.list_sessions()
        callbacks = []
        source_id = self.ctx.har_config["house_id"]

        def worker(job, success):
            callbacks.append(success)

        with patch("app.ui.learned_har.ask_model_name", return_value="Previous-house model"), \
                patch.object(routine, "_worker", side_effect=worker):
            routine._train_and_try(source_id, sessions, [])
        self.ctx.har_config["house_id"] = "replacement-house"
        # The training worker returns the model, its sensor CSV and any tree-export error.
        callbacks[0](({"display_name": "Previous-house model"}, None, None))
        self._wait_for_routine(routine)
        self.assertIsNone(self.ctx.har_config["model_id"])
        self.assertIsNone(getattr(self.ctx, "timer_app_instance", None))
        self.assertIn("previous house", routine.status.get())

    def test_manual_mode_displays_both_saved_algorithms_from_live_observations(self):
        from har.demo import demo_sessions
        from har.learning import train_comparison

        self.load_home()
        self.window.geometry("1480x900")
        self.window.deiconify()
        model = train_comparison(demo_sessions(sessions_per_house=3), "demo-source")
        har_storage.save_model(model)
        self.ctx.har_config["model_id"] = model["model_id"]
        self.ctx.simulation_menu.invoke("Manual")
        self.pump()
        self.ctx.timer_app_instance.start_stop_button.invoke()
        self.pump()
        label = self.ctx.activity_label
        predictions = self.ctx.house_state.activity_state()["har_prediction"]["comparisons"]
        from activity import _learned_activity_text

        self.assertEqual(label.cget("text"), _learned_activity_text(predictions["random_forest"]))
        self.assertEqual(label.secondary.cget("text"), _learned_activity_text(predictions["gradient_boosting"]))
        self.assertTrue(label.winfo_ismapped())
        self.assertTrue(label.secondary.winfo_ismapped())
        self.assertNotIn("No prediction", label.secondary.cget("text"))

    def open_training_panel(self):
        self.window.geometry("1480x900")
        self.window.deiconify()
        self.pump()
        hat = self.ctx._tool_palette._buttons["learn"]
        self.assertTrue(hasattr(hat, "_tool_icon_image"))
        hat.event_generate("<Button-1>", x=17, y=17)
        self.pump()
        panel = self.ctx._training_panel
        self.assertTrue(panel.frame.winfo_ismapped())
        return panel, hat

    def test_training_activities_scroll_over_buttons_without_changing_labels_or_map_zoom(self):
        from canvas_zoom import get_zoom

        self.load_home()
        panel, hat = self.open_training_panel()
        panel.activity_buttons["cooking"].invoke()
        panel.new_activity.set("reading")
        panel.add_activity()
        self.pump()
        selected = panel.selected_labels()
        zoom = get_zoom(self.ctx.canvas)
        delta = 1 if self.window.tk.call("tk", "windowingsystem") == "aqua" else 120

        for widget in (panel.activity_canvas, panel.activity_grid, panel.no_activity_button,
                       panel.activity_buttons["cooking"], panel.activity_buttons["reading"]):
            with self.subTest(widget=widget):
                panel.activity_canvas.yview_moveto(.3)
                before = panel.activity_canvas.yview()[0]
                widget.event_generate("<MouseWheel>", delta=-delta)
                self.pump()
                after = panel.activity_canvas.yview()[0]
                self.assertGreater(after, before)
                widget.event_generate("<MouseWheel>", delta=delta)
                self.pump()
                self.assertLess(panel.activity_canvas.yview()[0], after)
                self.assertEqual(panel.selected_labels(), selected)
                self.assertEqual(get_zoom(self.ctx.canvas), zoom)

        before = panel.activity_canvas.yview()
        panel.record_button.event_generate("<MouseWheel>", delta=-delta)
        self.pump()
        self.assertEqual(panel.activity_canvas.yview(), before)
        hat.event_generate("<Button-1>", x=17, y=17)
        hat.event_generate("<Button-1>", x=17, y=17)
        self.pump()
        before = panel.activity_canvas.yview()[0]
        panel.activity_buttons["cooking"].event_generate("<MouseWheel>", delta=-delta)
        self.pump()
        self.assertGreater(panel.activity_canvas.yview()[0], before)

    def test_training_activity_selection_uses_cyan_and_survives_theme_and_recording_sync(self):
        from app.ui.theme import apply_theme_tree
        from app.ui.training_panel import ACTIVITY_SELECTED_COLOR

        self.load_home()
        panel, hat = self.open_training_panel()
        cooking = panel.activity_buttons["cooking"]
        relaxing = panel.activity_buttons["relaxing"]
        inactive = cooking.cget("background")
        self.assertNotEqual(inactive, ACTIVITY_SELECTED_COLOR)
        cooking.invoke()
        relaxing.invoke()
        for button in (cooking, relaxing):
            self.assertEqual(button.cget("background"), ACTIVITY_SELECTED_COLOR)
            self.assertEqual(button.cget("activebackground"), ACTIVITY_SELECTED_COLOR)
            self.assertEqual(button.cget("selectcolor"), ACTIVITY_SELECTED_COLOR)
            self.assertEqual(button.cget("foreground"), "#111827")
        apply_theme_tree(self.ctx.home_frame, "light")
        self.assertEqual(cooking.cget("background"), ACTIVITY_SELECTED_COLOR)
        cooking.invoke()
        self.assertEqual(cooking.cget("background"), inactive)
        self.assertEqual(relaxing.cget("background"), ACTIVITY_SELECTED_COLOR)
        panel.no_activity_button.invoke()
        self.assertEqual(relaxing.cget("background"), inactive)
        self.assertEqual(panel.no_activity_button.cget("background"), ACTIVITY_SELECTED_COLOR)

        panel.new_activity.set("reading")
        panel.add_activity()
        panel.activity_buttons["reading"].invoke()
        self.assertEqual(panel.activity_buttons["reading"].cget("background"), ACTIVITY_SELECTED_COLOR)
        self.assertEqual(panel.no_activity_button.cget("background"), inactive)
        panel.record_button.invoke()
        har_runtime.set_recording_labels(self.ctx, ["cooking", "reading"])
        panel.refresh()
        self.assertEqual(cooking.cget("background"), ACTIVITY_SELECTED_COLOR)
        self.assertEqual(panel.activity_buttons["reading"].cget("background"), ACTIVITY_SELECTED_COLOR)
        hat.event_generate("<Button-1>", x=17, y=17)
        hat.event_generate("<Button-1>", x=17, y=17)
        self.pump()
        self.assertEqual(cooking.cget("background"), ACTIVITY_SELECTED_COLOR)
        panel.stop_button.invoke()

    def test_training_panel_is_ready_before_first_display_and_reopening(self):
        from app.ui import training_panel
        from app.ui.theme import get_theme_palette

        self.load_home()
        preparing = []
        first_display = []
        original_load = training_panel.TrainingPanel.load_activities
        original_theme = training_panel.apply_theme_tree

        def load_activities(panel):
            if not first_display:
                def on_map(_event):
                    first_display.append((
                        panel.frame.cget("background"),
                        panel.activity_canvas.cget("background"),
                        panel.house_text.get(), panel.recording_text.get(),
                        set(panel.activity_buttons),
                    ))
                panel.frame.bind("<Map>", on_map, add="+")
            # Even if Tk redraws while preparing, the incomplete panel must stay hidden.
            self.window.update_idletasks()
            preparing.append(panel.frame.winfo_ismapped())
            return original_load(panel)

        def apply_theme(widget, *args, **kwargs):
            if widget.master is self.ctx.canvas.master:
                self.window.update_idletasks()
                preparing.append(widget.winfo_ismapped())
            return original_theme(widget, *args, **kwargs)

        with patch.object(training_panel.TrainingPanel, "load_activities", load_activities), \
                patch.object(training_panel, "apply_theme_tree", apply_theme):
            panel, hat = self.open_training_panel()
            hat.event_generate("<Button-1>", x=17, y=17)
            self.pump()
            self.assertFalse(panel.frame.winfo_ismapped())
            hat.event_generate("<Button-1>", x=17, y=17)
            self.pump()
        self.assertEqual(preparing, [False, False, False])
        self.assertEqual(len(first_display), 2)
        palette = get_theme_palette("light")
        for frame_bg, canvas_bg, house, recording, activities in first_display:
            self.assertEqual(frame_bg, palette["background"])
            self.assertEqual(canvas_bg, palette["background"])
            self.assertEqual(house, "House: " + self.ctx.har_config["house_label"])
            self.assertTrue(recording.startswith("Not recording"))
            self.assertIn("cooking", activities)
        self.assertTrue(panel.frame.winfo_ismapped())
        self.assertIsNotNone(panel._poll_job)

    def test_training_panel_reopening_keeps_solid_backgrounds_and_does_not_reset_styles(self):
        from tkinter import ttk
        from app.ui.theme import get_theme_palette

        self.load_home()
        panel, hat = self.open_training_panel()
        background = get_theme_palette("light")["background"]
        containers = (panel.frame, panel.record_button.master, panel.partition_combo.master,
                      panel.activity_canvas.master, panel.activity_grid, panel.add_row)
        for container in containers:
            self.assertIn("background", container.keys())
            self.assertEqual(container.cget("background"), background)
        panel.activity_buttons["cooking"].invoke()
        panel.record_button.invoke()
        session_id = har_runtime.recording_status(self.ctx)["session_id"]
        style_changes = []
        original_configure = ttk.Style.configure

        def configure_style(style, name, query_opt=None, **options):
            if options:
                style_changes.append(name)
            return original_configure(style, name, query_opt, **options)

        with patch.object(ttk.Style, "configure", configure_style):
            for _ in range(5):
                hat.event_generate("<Button-1>", x=17, y=17)
                self.pump()
                self.assertFalse(panel.frame.winfo_ismapped())
                self.assertIsNone(panel._poll_job)
                hat.event_generate("<Button-1>", x=17, y=17)
                self.pump()
                self.assertTrue(panel.frame.winfo_ismapped())
                for container in containers:
                    self.assertEqual(container.cget("background"), background)
                self.assertEqual(panel.selected_labels(), ["cooking"])
                self.assertEqual(har_runtime.recording_status(self.ctx)["session_id"], session_id)
                self.assertIsNotNone(panel._poll_job)
        self.assertEqual(style_changes, [])
        panel.stop_button.invoke()

    def test_training_panel_reopens_without_loading_recordings_or_models(self):
        self.load_home()
        har_storage.save_activity_names(["reading"])
        panel, hat = self.open_training_panel()
        self.assertIn("reading", panel.activity_buttons)
        har_storage.register_activity_names(["custom from saved recording"])
        with patch.object(har_storage, "list_sessions", side_effect=AssertionError("history scanned")), \
                patch.object(har_storage, "list_models", side_effect=AssertionError("models loaded")):
            hat.event_generate("<Button-1>", x=17, y=17)
            self.pump()
            hat.event_generate("<Button-1>", x=17, y=17)
            self.pump()
        self.assertTrue(panel.visible)
        self.assertIn("custom_from_saved_recording", panel.activity_buttons)
        self.assertIn("cooking", panel.activity_buttons)
        self.assertNotIn("history scanned", panel.status.get())
        self.assertNotIn("models loaded", panel.status.get())

    def test_training_hat_records_truth_saves_custom_names_and_preserves_failed_saves(self):
        self.load_home()
        panel, hat = self.open_training_panel()
        self.assertEqual(set(panel.activity_buttons), {
            "cooking", "eating", "relaxing", "sleeping", "working", "cleaning",
            "doing_laundry", "washing_dishes", "toileting", "showering",
            "leaving_home", "returning_home",
        })
        panel.activity_canvas.yview_moveto(1)
        self.pump()
        last_button = panel.activity_buttons["returning_home"]
        self.assertGreaterEqual(last_button.winfo_rooty(), panel.activity_canvas.winfo_rooty())
        self.assertLessEqual(
            last_button.winfo_rooty() + last_button.winfo_height(),
            panel.activity_canvas.winfo_rooty() + panel.activity_canvas.winfo_height(),
        )
        panel.activity_canvas.yview_moveto(0)
        self.assertGreaterEqual(panel.frame.winfo_y(), self.ctx.canvas.winfo_y() + self.ctx.canvas.winfo_height())
        self.assertGreater(self.ctx.canvas.winfo_height(), 180)
        panel.no_activity_button.invoke()
        panel.record_button.invoke()
        timer = self.ctx.timer_app_instance
        self.assertTrue(timer.is_running)
        session = self.ctx.house_state.values["har_recording"]["session"]
        self.assertEqual(session["partition"], "source")
        self.assertEqual(session["frames"][0]["labels"], [])
        self.assertEqual(str(panel.partition_combo.cget("state")), "disabled")
        last_button.invoke()
        timer.advance_button.invoke()
        self.assertEqual(session["frames"][-1]["labels"], ["returning_home"])
        last_button.invoke()
        panel.activity_buttons["cooking"].invoke()
        panel.activity_buttons["relaxing"].invoke()
        self.assertFalse(panel.no_activity.get())
        timer.advance_button.invoke()
        self.assertEqual(session["frames"][-1]["labels"], ["cooking", "relaxing"])
        self.assertIn("no trained model", self.ctx.activity_label.cget("text"))
        self.assertEqual(self.ctx.house_state.activity_state()["har_prediction"]["status"], "no_model")

        panel.add_button.invoke()
        panel.new_activity.set("reading")
        panel.save_activity_button.invoke()
        self.assertEqual(har_storage.load_activity_names(), ["reading"])
        self.assertEqual(har_runtime.recording_status(self.ctx)["labels"], ["cooking", "relaxing"])
        panel.activity_buttons["reading"].invoke()
        timer.advance_button.invoke()
        self.assertEqual(session["frames"][-1]["labels"], ["cooking", "reading", "relaxing"])

        with patch.object(har_storage, "save_session", side_effect=OSError("disk full")):
            panel.stop_button.invoke()
        self.assertIn("disk full", panel.status.get())
        self.assertTrue(har_runtime.recording_status(self.ctx)["recording"])
        self.assertEqual(str(panel.stop_button.cget("state")), "normal")
        identifier = session["session_id"]
        hat.event_generate("<Button-1>", x=17, y=17)
        self.pump()
        self.assertFalse(panel.visible)
        self.assertIsNone(panel._poll_job)
        timer.advance_button.invoke()
        hat.event_generate("<Button-1>", x=17, y=17)
        self.pump()
        self.assertTrue(panel.visible)
        self.assertEqual(har_runtime.recording_status(self.ctx)["session_id"], identifier)
        self.assertEqual(panel.selected_labels(), ["cooking", "reading", "relaxing"])
        panel.stop_button.invoke()
        saved, = har_storage.list_sessions()
        self.assertEqual(saved["session_id"], identifier)
        self.assertTrue(any(frame["labels"] == ["returning_home"] for frame in saved["frames"]))
        self.assertGreaterEqual(len(saved["frames"]), 45)
        self.assertFalse(har_runtime.recording_status(self.ctx)["recording"])
        self.assertTrue(timer.is_running)  # Stop & save affects recording, not the clock.

    def test_training_record_resumes_existing_timer_and_starts_fresh_after_reset(self):
        self.load_home()
        self.ctx.simulation_menu.invoke("Manual")
        timer = self.ctx.timer_app_instance
        panel, _hat = self.open_training_panel()
        panel.partition.set("Target (test)")
        panel.activity_buttons["cooking"].invoke()
        panel.record_button.invoke()
        self.assertIs(self.ctx.timer_app_instance, timer)
        self.assertTrue(timer.is_running)
        first = self.ctx.house_state.values["har_recording"]["session"]
        self.assertEqual(first["partition"], "target")
        self.assertEqual(first["frames"][0]["labels"], ["cooking"])
        timer.advance_button.invoke()
        panel.stop_button.invoke()
        elapsed = timer.elapsed_time
        panel.record_button.invoke()
        self.assertEqual(timer.elapsed_time, elapsed)
        second = self.ctx.house_state.values["har_recording"]["session"]
        self.assertEqual(second["simulation_session_id"], first["simulation_session_id"])
        timer.advance_button.invoke()
        timer.reset_button.invoke()
        self.assertTrue(self.ctx._manual_reset_pending)
        with self.assertRaisesRegex(ValueError, "Reset is finishing"):
            panel.record()
        self.assertFalse(har_runtime.recording_status(self.ctx)["recording"])
        deadline = time.monotonic() + 2
        while (self.ctx.timer_app_instance is not None or str(panel.record_button.cget("state")) != "normal") and time.monotonic() < deadline:
            self.pump()
            time.sleep(.02)
        self.assertIsNone(self.ctx.timer_app_instance)
        self.assertIsNone(panel.selected_labels())
        self.assertEqual(panel.partition.get(), "Target (test)")
        panel.activity_buttons["cooking"].invoke()
        panel.record_button.invoke()
        self.assertIsNot(self.ctx.timer_app_instance, timer)
        self.assertTrue(self.ctx.timer_app_instance.is_running)
        third = self.ctx.house_state.values["har_recording"]["session"]
        self.assertNotEqual(third["simulation_session_id"], first["simulation_session_id"])
        self.assertEqual(third["partition"], "target")
        self.assertEqual(third["frames"][0]["labels"], ["cooking"])
        panel.stop_button.invoke()
        self.assertEqual(len(har_storage.list_sessions()), 3)

    def test_training_panel_tracks_advanced_recording_house_change_and_shared_activity_names(self):
        self.load_home()
        har_storage.save_activity_names(["reading a very long book while sitting comfortably"])
        panel, _hat = self.open_training_panel()
        panel.models_button.invoke()
        editor = self.ctx._learned_har_window
        self.assertEqual(editor.tabs.select(), str(editor.train_tab))
        self.ctx.simulation_menu.invoke("Manual")
        editor.house_name.set("Source with custom activity")
        editor.partition.set("target")
        editor.start_button.invoke()
        editor.labels.set("custom from advanced UI")
        editor.apply_labels()
        panel.refresh()
        self.assertEqual(panel.selected_labels(), ["custom_from_advanced_ui"])
        self.assertEqual(panel.partition.get(), "Target (test)")
        self.assertEqual(str(panel.record_button.cget("state")), "disabled")
        self.ctx.timer_app_instance.start_stop_button.invoke()
        self.ctx.timer_app_instance.advance_button.invoke()
        old_id = self.ctx.har_config["house_id"]
        self.load_home()  # This must save, close the old editor and detach the old timer.
        panel.refresh()
        self.assertNotEqual(self.ctx.har_config["house_id"], old_id)
        self.assertIsNone(panel.selected_labels())
        self.assertEqual(panel.partition.get(), "Source (training)")
        self.assertIsNone(self.ctx._learned_har_window)
        saved, = har_storage.list_sessions()
        self.assertEqual(saved["frames"][-1]["labels"], ["custom_from_advanced_ui"])
        panel.frame.destroy()
        self.assertIsNone(self.ctx._training_panel)
        self.assertIsNone(panel._poll_job)
        replacement, _hat = self.open_training_panel()
        long_name = "reading_a_very_long_book_while_sitting_comfortably"
        self.assertIn(long_name, replacement.activity_buttons)
        self.assertIn("custom_from_advanced_ui", replacement.activity_buttons)
        observed_columns = []
        for geometry in ("1480x900", "720x800", "1480x900"):
            self.window.geometry(geometry)
            self.pump()
            observed_columns.append(replacement._columns)
            for button in [replacement.no_activity_button, *replacement.activity_buttons.values()]:
                self.assertLessEqual(int(button.cget("wraplength")), button.winfo_width())
                self.assertGreaterEqual(button.winfo_width(), 100)
            hat = self.ctx._tool_palette._buttons["learn"]
            self.assertLessEqual(hat.winfo_y() + hat.winfo_height(), hat.master.winfo_height())
        self.assertLess(observed_columns[1], observed_columns[0])
        self.assertEqual(observed_columns[2], observed_columns[0])

    def test_pir_slider_preserves_real_alpha_zoom_and_image_lifecycle(self):
        self.load_home()
        # Tk dispatches Scale commands during display; exercise a mapped window.
        self.window.geometry("1000x700")
        self.window.deiconify()
        self.pump()
        canvas = self.ctx.canvas
        menubar = self.window.nametowidget(self.window.cget("menu"))
        settings = self.window.nametowidget(menubar.entrycget("Settings", "menu"))
        settings.invoke("Show PIR fields of view")
        settings.invoke("PIR transparency...")
        self.pump()
        dialog = next(child for child in self.window.winfo_children()
                      if isinstance(child, tk.Toplevel) and child.title() == "PIR transparency")
        slider = next(child for child in dialog.winfo_children() if isinstance(child, tk.Scale))
        self.assertTrue(slider.winfo_ismapped())

        def rendered_image():
            item, = canvas.find_withtag("fov")
            name = canvas.itemcget(item, "image")
            data = canvas.tk.call(name, "data", "-format", "png")
            return item, name, Image.open(BytesIO(data)).convert("RGBA")

        first_item = rendered_image()[0]
        for transparency, alpha in ((0, 255), (50, 128), (100, 0), (75, 64), (68, 82)):
            previous_name = rendered_image()[1]
            slider.set(transparency)
            self.pump()
            self.assertEqual(canvas._pir_fov_transparency, transparency)
            item, _name, image = rendered_image()
            left, top = canvas.coords(item)
            self.assertEqual(item, first_item)
            self.assertNotEqual(_name, previous_name)
            self.assertNotIn(previous_name, canvas.tk.call("image", "names"))
            self.assertEqual(image.getpixel((round(50 - left), round(100 - top)))[3], alpha)
            if transparency == 100:
                self.assertEqual(image.getchannel("A").getextrema(), (0, 0))
        next(child for child in dialog.winfo_children()
             if isinstance(child, tk.Button) and child.cget("text") == "Save").invoke()
        self.pump()
        self.assertEqual(preferences.load_preferences(self.root / "settings.json")["pir_fov_transparency"], 68)

        _item, original_name, original_image = rendered_image()
        set_zoom(canvas, 2.0, screen_x=0, screen_y=0)
        self.pump()
        item, zoomed_name, zoomed_image = rendered_image()
        self.assertGreater(zoomed_image.width, original_image.width * 1.8)
        self.assertNotIn(original_name, canvas.tk.call("image", "names"))
        left, top = canvas.coords(item)
        self.assertEqual(zoomed_image.getpixel((round(100 - left), round(200 - top)))[3], 82)
        self.assertEqual((self.ctx.read_sensors[0].x, self.ctx.read_sensors[0].y), (50, 50))
        far_pir = Sensor("far-pir", 1600, 1600, "PIR", 0, 1, 1, 0, direction=0)
        set_pir_fov_visibility(canvas, [far_pir], True)
        canvas._redraw_zoom_background()
        set_pir_fov_transparency(canvas, 100)
        set_zoom(canvas, 2.5, screen_x=0, screen_y=0)
        set_pir_fov_transparency(canvas, 68)
        self.pump()
        grid = next(item for item in canvas.find_withtag("background_grid")
                    if canvas.type(item) == "rectangle")
        self.assertGreaterEqual(canvas.coords(grid)[2], canvas.bbox("fov")[2])
        self.assertGreaterEqual(canvas.coords(grid)[3], canvas.bbox("fov")[3])
        final_name = rendered_image()[1]
        settings.invoke("Show PIR fields of view")
        self.pump()
        self.assertEqual(canvas.find_withtag("fov"), ())
        self.assertEqual(canvas._pir_fov_images, {})
        self.assertNotIn(zoomed_name, canvas.tk.call("image", "names"))
        self.assertNotIn(final_name, canvas.tk.call("image", "names"))

    def test_scenario_load_renders_real_canvas_items_and_survives_save_reload(self):
        path = self.load_home()
        self.assertEqual(len(self.ctx.canvas.find_withtag("point")), 4)
        self.assertEqual(len(self.ctx.canvas.find_withtag("wall")), 4)
        self.assertTrue(self.ctx.canvas.find_withtag("sensor"))
        self.assertTrue(self.ctx.canvas.find_withtag("device"))
        self.assertEqual(len(self.ctx.canvas.find_withtag("door")), 1)
        self.assertEqual(len(self.ctx.rooms), 1)
        saved = self.root / "round-trip.csv"
        # Only the informational message is suppressed for an authorized save.
        with patch("tkinter.messagebox.showinfo"):
            self.assertTrue(scenario._write_scenario(self.ctx, saved))
        self.assertTrue(scenario.load_scenario_from_path(self.ctx, self.ctx.canvas, saved))
        self.pump()
        self.assertEqual(len(self.ctx.canvas.find_withtag("wall")), 4)
        self.assertEqual(len(self.ctx.read_sensors), 1)
        self.assertTrue(os.path.isabs(self.ctx.current_file))
        self.assertTrue(os.path.samefile(self.ctx.current_file, saved))
        self.assertTrue(path.exists())

    def test_save_as_tk_chooser_confirmation_and_reload_leave_application_running(self):
        self.load_home()
        self.window.geometry("1000x700")
        self.window.deiconify()
        self.pump()
        self.ctx.preferences["confirm_save_scenario"] = True
        light = Device("lamp", 100, 100, "Smart Light", 7.5, 0, 7.5, 7.5)
        self.ctx.read_devices.append(light)
        _redraw_editable_objects(self.ctx)
        light.light_switches[0].x, light.light_switches[0].y = 25, 150
        destination = self.root / "saved home.csv"
        original_choose = SavePathDialog.choose
        confirmed = []

        def find_button(parent, label):
            for child in parent.winfo_children():
                if isinstance(child, tk.Button) and child.cget("text") == label:
                    return child
                result = find_button(child, label)
                if result is not None:
                    return result
            return None

        def confirm_save():
            dialog = next((child for child in self.window.winfo_children()
                           if isinstance(child, tk.Toplevel) and child.title() == "Save"), None)
            if dialog is None:
                self.window.after(10, confirm_save)
                return
            confirmed.append(True)
            find_button(dialog, "Yes").invoke()

        def complete_chooser(dialog, *args, **kwargs):
            def save():
                dialog.set_selection("saved home")
                self.window.after_idle(confirm_save)
                dialog.ok_button.invoke()

            self.window.after(100, save)
            return original_choose(dialog, *args, **kwargs)

        with patch.object(safe_dialog.sys, "platform", "darwin"), \
                patch.object(SavePathDialog, "choose", new=complete_chooser), \
                patch.object(scenario, "ensure_houses_dir", return_value=self.root), \
                patch("tkinter.filedialog.asksaveasfilename", side_effect=AssertionError("Native save panel must not be used")), \
                patch.object(safe_dialog, "_run_helper", side_effect=AssertionError("Native helper must not be used")), \
                patch.object(self.window, "quit", side_effect=AssertionError("Saving must not quit the application")), \
                patch.object(scenario.messagebox, "showinfo") as info:
            self.ctx.file_menu.invoke("Save As")
            self.pump()
            self.assertEqual(confirmed, [True])
            self.assertEqual(self.ctx.current_file, str(destination))
            self.assertTrue(destination.is_file())
            self.assertTrue(self.window.winfo_exists())
            info.assert_called_once()
        self.assertTrue(scenario.load_scenario_from_path(self.ctx, self.ctx.canvas, destination))
        self.pump()
        loaded = next(device for device in self.ctx.read_devices if device.name == "lamp")
        self.assertEqual((loaded.light_switches[0].x, loaded.light_switches[0].y), (25, 150))

        def cancel_chooser(dialog, *args, **kwargs):
            self.window.after(100, dialog.cancel_command)
            return original_choose(dialog, *args, **kwargs)

        with patch.object(safe_dialog.sys, "platform", "darwin"), \
                patch.object(SavePathDialog, "choose", new=cancel_chooser), \
                patch.object(scenario, "ensure_houses_dir", return_value=self.root), \
                patch.object(self.window, "quit", side_effect=AssertionError("Cancel must not quit the application")):
            self.ctx.file_menu.invoke("Save As")
            self.pump()
        self.assertEqual(self.ctx.current_file, str(destination))
        alive = []
        self.window.after_idle(lambda: alive.append(True))
        self.pump()
        self.assertEqual(alive, [True])
        self.window.withdraw()

    def test_new_menu_returns_before_opening_the_confirmation(self):
        with patch("app.ui.main_ui.delete_scenario") as new:
            self.ctx.file_menu.invoke("New")
            new.assert_not_called()
            self.pump()
            new.assert_called_once_with(self.ctx, self.ctx.canvas)

    def test_new_menu_confirmation_preserves_or_clears_the_home(self):
        self.window.deiconify()
        self.pump()
        for answer in ("No", "Yes"):
            with self.subTest(answer=answer):
                path = self.load_home()
                previous_devices = self.ctx.read_devices[:]
                previous_house_id = self.ctx.har_config["house_id"]
                answered = []

                def respond():
                    for dialog in self.window.winfo_children():
                        if not isinstance(dialog, tk.Toplevel) or dialog.title() != "Clear current home":
                            continue
                        children = dialog.winfo_children()
                        while children:
                            widget = children.pop()
                            children.extend(widget.winfo_children())
                            if isinstance(widget, tk.Button) and widget.cget("text") == answer:
                                answered.append(answer)
                                widget.invoke()
                                return

                def dismiss_if_stuck():
                    for dialog in self.window.winfo_children():
                        if isinstance(dialog, tk.Toplevel) and dialog.title() == "Clear current home":
                            dialog.destroy()

                self.window.after(50, respond)
                watchdog = self.window.after(2000, dismiss_if_stuck)
                try:
                    self.ctx.file_menu.invoke("New")
                    self.pump()
                finally:
                    self.window.after_cancel(watchdog)
                self.assertEqual(answered, [answer])
                self.assertTrue(self.window.winfo_exists())
                self.assertTrue(path.is_file())
                if answer == "No":
                    self.assertEqual(self.ctx.read_devices, previous_devices)
                    self.assertEqual(self.ctx.current_file, str(path))
                    self.assertEqual(self.ctx.har_config["house_id"], previous_house_id)
                else:
                    self.assertTrue(all(not objects for objects in (
                        self.ctx.r_points, self.ctx.read_walls, self.ctx.read_sensors,
                        self.ctx.read_devices, self.ctx.read_doors, self.ctx.rooms,
                    )))
                    self.assertIsNone(self.ctx.current_file)
                    self.assertNotEqual(self.ctx.har_config["house_id"], previous_house_id)

    def test_save_menu_actions_return_before_opening_modal_windows(self):
        # A direct Menu.invoke() alone misses the macOS menu-tracking loop.
        # No save dialog/confirmation may start on the menu callback's stack.
        for label, action in (("Save", "save_scenario"), ("Save As", "save_scenario_as")):
            with self.subTest(label=label), patch(f"app.ui.main_ui.{action}") as save:
                self.ctx.file_menu.invoke(label)
                save.assert_not_called()
                self.pump()
                save.assert_called_once_with(self.ctx)

    def test_delete_undo_redo_buttons_and_native_shortcuts_restore_selected_device(self):
        self.load_home()
        # Mouse/key events need a mapped target; this check briefly shows the window.
        self.window.geometry("1000x700")
        self.window.deiconify()
        self.pump()
        device = self.ctx.read_devices[0]
        _set_selected_objects(self.ctx, [MapSelection("device", device)])
        self.ctx.preferences["confirm_delete_device"] = False
        palette = self.ctx._tool_palette
        for key in ("delete", "undo", "redo"):
            self.assertTrue(palette._buttons[key].find_all(), f"{key} must have a visible icon")
        palette._buttons["delete"].event_generate("<Button-1>", x=17, y=17)
        self.pump()
        self.assertEqual(self.ctx.read_devices, [])
        palette._buttons["undo"].event_generate("<Button-1>", x=17, y=17)
        self.pump()
        self.assertIs(self.ctx.read_devices[0], device)
        palette._buttons["redo"].event_generate("<Button-1>", x=17, y=17)
        self.pump()
        self.assertEqual(self.ctx.read_devices, [])
        palette._buttons["undo"].event_generate("<Button-1>", x=17, y=17)
        self.pump()
        self.assertIs(self.ctx.read_devices[0], device)

        canvas = self.ctx.canvas
        delete_keys = ("<Command-BackSpace>", "<Command-Delete>", "<BackSpace>") if sys.platform == "darwin" else ("<Delete>",)
        undo_key = "<Command-z>" if sys.platform == "darwin" else "<Control-z>"
        redo_keys = (("<Command-Shift-z>", "<Command-Shift-Z>") if sys.platform == "darwin"
                     else ("<Control-Shift-z>", "<Control-Shift-Z>", "<Control-y>"))
        for delete_key in delete_keys:
            canvas.focus_force()
            self.pump()
            canvas.event_generate(delete_key)
            self.pump()
            self.assertEqual(self.ctx.read_devices, [], delete_key)
            canvas.event_generate(undo_key)
            self.pump()
            self.assertIs(self.ctx.read_devices[0], device)
        for redo_key in redo_keys:
            canvas.event_generate(redo_key)
            self.pump()
            self.assertEqual(self.ctx.read_devices, [], redo_key)
            canvas.event_generate(undo_key)
            self.pump()
            self.assertIs(self.ctx.read_devices[0], device)

        entry = tk.Entry(self.ctx.timer_frame)
        entry.pack()
        entry.insert(0, "editable text")
        entry.focus_force()
        self.pump()
        entry.event_generate(delete_keys[0])
        entry.event_generate(redo_keys[0])
        self.pump()
        self.assertIs(self.ctx.read_devices[0], device, "text editing must not delete map objects")
        self.assertTrue(self.ctx._movement_redo_stack)
        self.load_home()
        self.assertEqual(self.ctx._movement_undo_stack, [])
        self.assertEqual(self.ctx._movement_redo_stack, [])
        self.window.withdraw()

    def test_manual_buttons_start_pause_skip_resume_and_reset_real_timer(self):
        self.load_home()
        self.ctx.simulation_menu.invoke("Manual")
        self.pump()
        timer = self.ctx.timer_app_instance
        self.assertFalse(timer.is_running)
        self.assertEqual(timer.start_hour_entry.get(), "00:00")
        timer.start_stop_button.invoke()
        self.pump()
        self.assertTrue(timer.is_running)
        timer.advance_button.invoke()
        self.pump()
        self.assertEqual(timer.get_simulated_time(), "00:15")
        self.assertIn("motion", self.ctx.house_state.sensor_states())
        timer.start_stop_button.invoke()
        self.pump()
        self.assertFalse(timer.is_running)
        elapsed = timer.elapsed_time
        timer.advance_hour_button.invoke()
        self.assertEqual(timer.elapsed_time, elapsed)
        timer.start_stop_button.invoke()
        timer.advance_hour_button.invoke()
        self.pump()
        self.assertTrue(timer.is_running)
        self.assertEqual(timer.get_simulated_time(), "01:15")
        log_path = Path(self.ctx.house_state.interaction_log_state()["interaction_file_path"])
        self.assertTrue(log_path.is_relative_to(self.root))
        timer.reset_button.invoke()
        deadline = time.monotonic() + 2
        while self.ctx.timer_app_instance is not None and time.monotonic() < deadline:
            self.pump()
            time.sleep(0.01)
        self.assertIsNone(self.ctx.timer_app_instance)
        self.assertFalse(timer.is_running)
        self.assertEqual(timer.get_simulated_time(), "00:00")
        self.assertEqual(self.ctx._canvas_mode, "select")
        self.assertIsNone(self.ctx.house_state.interaction_log_state()["interaction_file"])
        self.assertTrue(log_path.is_file())

    def test_lighting_dialog_shows_configurable_watts(self):
        frame = tk.Frame(self.window)
        dialog = device.DeviceDialog.__new__(device.DeviceDialog)
        dialog.body(frame)
        self.assertIn("Normal Light", dialog.device_type["values"])
        self.assertIn("Smart Light", dialog.device_type["values"])
        self.assertEqual(dialog.lighting_power.get(), "10")
        self.assertEqual(dialog.lighting_power.winfo_manager(), "")
        dialog.device_category.set("Device_Lighting")
        dialog.device_category.event_generate("<<ComboboxSelected>>")
        self.pump()
        self.assertEqual(dialog.device_type["values"], ("Normal Light", "Smart Light"))
        dialog.device_type.set("Normal Light")
        dialog.device_type.event_generate("<<ComboboxSelected>>")
        self.pump()
        self.assertEqual(dialog.lighting_power.winfo_manager(), "grid")
        self.assertIn("separate Smart Meter", dialog.lighting_meter_label.cget("text"))
        dialog.device_type.set("Smart Light")
        dialog.device_type.event_generate("<<ComboboxSelected>>")
        self.pump()
        self.assertEqual(dialog.lighting_power.winfo_manager(), "grid")
        self.assertIn("integrated", dialog.lighting_meter_label.cget("text"))
        self.assertEqual(dialog.lighting_control.get(), "Manual")
        self.assertEqual(dialog.lighting_control.winfo_manager(), "grid")
        dialog.lighting_control.set("Automatic")
        dialog.device_name.insert(0, "automatic light")
        self.assertTrue(dialog.validate())
        dialog.apply()
        self.assertEqual(dialog.result[5], "automatic")
        self.assertIsNone(dialog.result[6])
        dialog.device_category.set("Device_Cooking")
        dialog.device_category.event_generate("<<ComboboxSelected>>")
        self.pump()
        self.assertEqual(dialog.device_type.get(), "Oven")
        self.assertEqual(dialog.lighting_power.winfo_manager(), "")
        self.assertEqual(dialog.lighting_control.winfo_manager(), "")
        dialog.device_category.set("Device_Lighting")
        dialog.device_category.event_generate("<<ComboboxSelected>>")
        self.pump()
        self.assertEqual(dialog.lighting_power.winfo_manager(), "grid")
        self.assertEqual(dialog.lighting_control.get(), "Automatic")
        self.assertEqual(dialog.lighting_power.get(), "10")
        frame.destroy()

    def test_device_category_filters_choices_without_restricting_created_device_roles(self):
        frame = tk.Frame(self.window)
        dialog = device.DeviceDialog.__new__(device.DeviceDialog)
        dialog.body(frame)
        self.assertEqual(dialog.device_category.get(), "All devices")
        self.assertEqual(dialog.device_type["values"], device.DEVICE_TYPES)
        dialog.device_category.set("Device_Cooking")
        dialog.device_category.event_generate("<<ComboboxSelected>>")
        self.pump()
        self.assertEqual(dialog.device_type["values"], ("Oven", "Microwave", "Toaster"))
        dialog.device_type.set("Microwave")
        dialog.device_category.set("All devices")
        dialog.device_category.event_generate("<<ComboboxSelected>>")
        self.pump()
        self.assertEqual(dialog.device_type["values"], device.DEVICE_TYPES)
        self.assertEqual(dialog.device_type.get(), "Microwave")
        for category in ("Device_Computer", "Device_Entertainment"):
            dialog.device_category.set(category)
            dialog.device_category.event_generate("<<ComboboxSelected>>")
            self.pump()
            self.assertEqual(dialog.device_type.get(), "Computer")
        self.assertIn("TV", dialog.device_type["values"])
        self.assertIn("PlayStation", dialog.device_type["values"])
        dialog.device_name.insert(0, "computer added through Entertainment")
        self.assertTrue(dialog.validate())
        dialog.apply()
        with patch.object(device, "DeviceDialog", return_value=dialog), \
                patch.object(device, "event_to_logical", return_value=(100, 100)), \
                patch.object(device, "draw_device"):
            self.assertTrue(device.add_device(self.ctx.canvas, object(), False))
        created = device.devices[-1]
        self.assertEqual(created.type, "Computer")
        self.assertIsNone(created.categories)
        self.assertEqual(categories_for(created, "device", default_catalogue()), [
            "Device_Computer", "Device_Entertainment",
        ])
        frame.destroy()

    def test_door_tool_replaces_the_wall_on_the_zoomed_map_and_undo_restores_it(self):
        self.load_home()
        self.window.geometry("1200x800")
        self.window.deiconify()
        self.pump()
        canvas = self.ctx.canvas
        original = next(w for w in self.ctx.read_walls if w.x1 == w.x2 == 200)
        old_doors = self.ctx.read_doors[:]
        set_zoom(canvas, 1.5, screen_x=0, screen_y=0)
        self.ctx._tool_palette._buttons["door"].event_generate("<Button-1>", x=17, y=17)
        for x, y in ((200, 75), (200, 125)):
            x, y = to_canvas(canvas, x, y)
            canvas.event_generate("<Button-1>", x=round(x - canvas.canvasx(0)), y=round(y - canvas.canvasy(0)))
            self.pump()
        self.ctx._cancel_canvas_action()
        self.pump()
        self.assertEqual(len(self.ctx.read_doors), len(old_doors) + 1)
        door = self.ctx.read_doors[-1]
        self.assertEqual((door.x1, door.y1, door.x2, door.y2), (200, 75, 200, 125))
        self.assertNotIn(original, self.ctx.read_walls)
        self.assertIn(Wall(200, 0, 200, 75), self.ctx.read_walls)
        self.assertIn(Wall(200, 125, 200, 200), self.ctx.read_walls)
        self.assertNotIn(list((*to_canvas(canvas, 200, 0), *to_canvas(canvas, 200, 200))),
                         [canvas.coords(item) for item in canvas.find_withtag("wall")])
        self.assertEqual(len(self.ctx.rooms), 1)
        inspector.undo_last_movement(self.ctx)
        self.pump()
        self.assertIn(original, self.ctx.read_walls)
        self.assertEqual(self.ctx.read_doors, old_doors)
        inspector.redo_last_movement(self.ctx)
        self.pump()
        self.assertIs(self.ctx.read_doors[-1], door)
        self.assertNotIn(original, self.ctx.read_walls)

    def test_sensor_visibility_is_independent_of_pir_and_keeps_observations(self):
        from utils import draw_sensor, update_sensor_color

        self.load_home()
        canvas = self.ctx.canvas
        fixture = Fixture("bed", 100, 150, "Bed")
        self.ctx.read_devices.append(fixture)
        weight = sensor.create_associated_sensor(fixture, "Weight", self.ctx.read_sensors, self.ctx.rooms)
        self.ctx.read_sensors.append(weight)
        meter = sensor.create_associated_sensor(self.ctx.read_devices[0], "Smart Meter", self.ctx.read_sensors, self.ctx.rooms)
        meter.consumption = 12.5
        self.ctx.read_sensors.append(meter)
        inspector._redraw_editable_objects(self.ctx)
        menubar = self.window.nametowidget(self.window.cget("menu"))
        settings = self.window.nametowidget(menubar.entrycget("Settings", "menu"))
        ordinary = self.window.nametowidget(settings.entrycget("Sensors", "menu"))
        pirs = self.window.nametowidget(settings.entrycget("PIR sensors", "menu"))
        settings.invoke("Show PIR fields of view")
        self.pump()
        sources = {"devices": self.ctx.read_devices, "sensors": self.ctx.read_sensors, "rooms": self.ctx.rooms}
        before = har_runtime.capture_frame({}, sources, 0, default_catalogue())

        def state(name, part):
            return canvas.itemcget(canvas.find_withtag(f"{name}_{part}_sensor")[0], "state")

        ordinary.invoke("Markers only")
        self.pump()
        self.assertEqual((state(weight.name, "rect"), state(weight.name, "text")), ("normal", "hidden"))
        self.assertEqual(state("motion", "text"), "normal")
        ordinary.invoke("Hidden")
        self.pump()
        self.assertEqual(state(weight.name, "rect"), "hidden")
        self.assertEqual(state(meter.name, "rect"), "hidden")
        self.assertEqual(state("motion", "rect"), "normal")
        self.assertTrue(canvas.find_withtag("fov"))
        pirs.invoke("Markers only")
        self.pump()
        self.assertEqual((state("motion", "rect"), state("motion", "text")), ("normal", "hidden"))
        self.assertTrue(canvas.find_withtag("fov"))
        pirs.invoke("Hidden")
        self.pump()
        self.assertEqual(state("motion", "rect"), "hidden")
        self.assertTrue(canvas.find_withtag("fov"))
        self.assertTrue(canvas._show_pir_fov)  # Preserve the independent overlay choice.
        update_sensor_color(canvas, meter.name, 100, 0)
        self.assertEqual(state(meter.name, "rect"), "hidden")
        self.assertEqual(canvas.itemcget(f"{meter.name}_rect_sensor", "fill"), "green")
        extra = sensor.create_associated_sensor(fixture, "Weight", self.ctx.read_sensors, self.ctx.rooms)
        draw_sensor(canvas, extra)
        self.assertEqual((state(extra.name, "rect"), state(extra.name, "text")), ("hidden", "hidden"))
        self.assertFalse(any(selection.kind == "sensor" for selection in
                             inspector._selections_in_rectangle(self.ctx, 0, 0, 200, 200)))
        inspector._redraw_editable_objects(self.ctx)
        self.pump()
        self.assertEqual(state(weight.name, "rect"), "hidden")
        self.assertEqual(state("motion", "rect"), "hidden")
        self.assertEqual(before, har_runtime.capture_frame({}, sources, 0, default_catalogue()))
        ordinary.invoke("With names")
        self.pump()
        self.assertEqual(state(weight.name, "text"), "normal")
        self.assertEqual(state("motion", "rect"), "hidden")
        pirs.invoke("With names")
        self.pump()
        self.assertEqual(state("motion", "text"), "normal")
        self.assertTrue(canvas.find_withtag("fov"))
        ordinary.invoke("Markers only")
        pirs.invoke("Hidden")
        self.pump()
        saved = preferences.load_preferences(self.root / "settings.json")
        self.assertEqual((saved["sensor_visibility"], saved["pir_visibility"]), ("markers", "hidden"))
        self.load_home()
        self.assertEqual(state("motion", "rect"), "hidden")
        self.assertTrue(canvas.find_withtag("fov"))

    def test_associated_meter_visibility_follows_menu_values_and_survives_redraw(self):
        from app.ui import main_ui

        self.load_home()
        canvas = self.ctx.canvas
        menubar = self.window.nametowidget(self.window.cget("menu"))
        settings = self.window.nametowidget(menubar.entrycget("Settings", "menu"))
        ordinary = self.window.nametowidget(settings.entrycget("Sensors", "menu"))
        pirs = self.window.nametowidget(settings.entrycget("PIR sensors", "menu"))
        with patch.object(main_ui, "begin_placement_mode") as begin:
            main_ui._menu_add_device(self.ctx)
        create_at_click = begin.call_args.args[2]

        def create_meter(name):
            dialog = SimpleNamespace(result=(name, "Oven", 2000, 1500, 2000, "manual", "Smart Meter"))
            with patch.object(device, "DeviceDialog", return_value=dialog):
                self.assertTrue(create_at_click(SimpleNamespace(x=130, y=130)))
            return next(s for s in self.ctx.read_sensors if s.associated_device == name)

        meter = create_meter("first_oven")

        def states(sensor):
            return tuple(canvas.itemcget(f"{sensor.name}_{part}_sensor", "state") for part in ("rect", "text"))

        for mode, expected in (("markers", ("normal", "hidden")), ("hidden", ("hidden", "hidden"))):
            ordinary._visibility_variable.set(mode)
            self.pump()
            self.assertEqual(states(meter), expected)
            self.assertEqual(self.ctx.preferences["sensor_visibility"], mode)
        second_meter = create_meter("second_oven")
        self.assertEqual(states(second_meter), ("hidden", "hidden"))
        inspector._redraw_editable_objects(self.ctx)
        self.assertEqual(states(meter), ("hidden", "hidden"))
        self.assertEqual(states(second_meter), ("hidden", "hidden"))
        pirs._visibility_variable.set("hidden")
        settings._show_pir_fov_variable.set(True)
        self.pump()
        self.assertEqual(states(self.ctx.read_sensors[0]), ("hidden", "hidden"))
        self.assertTrue(canvas.find_withtag("fov"))
        settings._show_pir_fov_variable.set(False)
        self.pump()
        self.assertFalse(canvas.find_withtag("fov"))
        ordinary._visibility_variable.set("full")
        self.assertEqual(states(meter), ("normal", "normal"))
        self.assertEqual(states(second_meter), ("normal", "normal"))

    def test_door_drag_and_endpoint_cleanup_keep_visible_geometry_and_history_connected(self):
        self.load_home()
        a, b = Point("a", 50, 50), Point("b", 150, 50)
        c, d = Point("c", 150, 150), Point("d", 50, 150)
        standalone = Point("standalone", 200, 200)
        left, right = Wall(50, 50, 50, 150), Wall(150, 50, 150, 150)
        door = Door(50, 50, 150, 50, "close")
        self.ctx.r_points[:] = [a, b, c, d, standalone]
        self.ctx.read_walls[:] = [left, right]
        read.read_walls_coordinates[:] = [left, right]
        self.ctx.read_doors[:] = [door]
        self.ctx.read_sensors.clear()
        self.ctx.read_devices.clear()
        _redraw_editable_objects(self.ctx)
        self.window.geometry("1000x700")
        self.window.deiconify()
        self.pump()
        canvas = self.ctx.canvas

        def event_at(x, y):
            x, y = to_canvas(canvas, x, y)
            return SimpleNamespace(x=x - canvas.canvasx(0), y=y - canvas.canvasy(0))

        def drawn_point_positions():
            positions = set()
            for marker in canvas.find_withtag("point"):
                x1, y1, x2, y2 = canvas.coords(marker)
                positions.add(((x1 + x2) / 2, (y1 + y2) / 2))
            return positions

        inspector.begin_selection_drag(self.ctx, event_at(100, 50))
        self.assertIs(self.ctx._selected_object.value, door)
        inspector.drag_selected_object(self.ctx, event_at(125, 75))
        self.assertEqual((a.x, a.y, b.x, b.y), (50, 50, 150, 50))
        inspector.finish_selection_drag(self.ctx, event_at(125, 75))
        self.pump()
        self.assertEqual((a.x, a.y, b.x, b.y), (75, 75, 175, 75))
        self.assertEqual((door.x1, door.y1, door.x2, door.y2), (75, 75, 175, 75))
        self.assertEqual((left.x1, left.y1, right.x1, right.y1), (75, 75, 175, 75))
        self.assertIn(to_canvas(canvas, a.x, a.y), drawn_point_positions())
        self.assertIn(to_canvas(canvas, b.x, b.y), drawn_point_positions())
        self.assertNotIn(to_canvas(canvas, 50, 50), drawn_point_positions())
        self.assertEqual(tuple(canvas.coords(canvas.find_withtag("door")[0])),
                         (*to_canvas(canvas, a.x, a.y), *to_canvas(canvas, b.x, b.y)))
        inspector.undo_last_movement(self.ctx)
        self.assertEqual((a.x, a.y, b.x, b.y), (50, 50, 150, 50))
        inspector.redo_last_movement(self.ctx)
        self.assertEqual((a.x, a.y, b.x, b.y), (75, 75, 175, 75))

        inspector.delete_map_selection(self.ctx, MapSelection("door", door), confirm=False)
        self.assertIn(a, self.ctx.r_points)
        self.assertIn(b, self.ctx.r_points)
        inspector.delete_map_selection(self.ctx, MapSelection("wall", left), confirm=False)
        self.assertNotIn(a, self.ctx.r_points)
        self.assertNotIn(d, self.ctx.r_points)
        self.assertNotIn(to_canvas(canvas, a.x, a.y), drawn_point_positions())
        self.assertIn(b, self.ctx.r_points)
        self.assertIn(standalone, self.ctx.r_points)
        inspector.undo_last_movement(self.ctx)
        self.assertIs(self.ctx.r_points[0], a)
        self.assertIn(to_canvas(canvas, a.x, a.y), drawn_point_positions())
        inspector.undo_last_movement(self.ctx)
        self.assertIs(self.ctx.read_doors[0], door)
        self.assertEqual(self.ctx.r_points, [a, b, c, d, standalone])

        path = self.root / "connected-door.csv"
        with patch.object(scenario.messagebox, "showinfo"):
            self.assertTrue(scenario._write_scenario(self.ctx, path))
        self.assertTrue(scenario.load_scenario_from_path(self.ctx, canvas, path))
        self.pump()
        self.assertEqual([(p.name, p.x, p.y) for p in self.ctx.r_points],
                         [(p.name, p.x, p.y) for p in (a, b, c, d, standalone)])
        self.assertEqual(self.ctx.read_walls, [left, right])
        self.assertEqual(self.ctx.read_doors, [door])

    def test_fixture_dialog_creates_an_independent_sensor_and_supports_undo_redo(self):
        from app.ui.main_ui import _menu_add_device

        self.load_home()
        self.window.geometry("1000x700")
        self.window.deiconify()
        self.pump()
        frame = tk.Frame(self.window)
        dialog = device.DeviceDialog.__new__(device.DeviceDialog)
        dialog.body(frame)
        dialog.object_kind.set("Non-electrical object")
        dialog.object_kind.event_generate("<<ComboboxSelected>>")
        self.pump()
        self.assertEqual(dialog.device_type["values"], device.FIXTURE_TYPES)
        self.assertNotIn("Device_Cooking", dialog.device_category["values"])
        dialog.device_category.set("Device_Toilet")
        dialog.device_category.event_generate("<<ComboboxSelected>>")
        self.pump()
        self.assertEqual(dialog.device_type.get(), "Toilet")
        self.assertEqual(dialog.lighting_power.winfo_manager(), "")
        dialog.add_sensor_checkbox.invoke()
        self.assertEqual(dialog.sensor_type.get(), "Weight")
        self.assertNotIn("Smart Meter", dialog.sensor_type["values"])
        self.assertEqual(dialog.sensor_type.winfo_manager(), "grid")
        dialog.device_name.insert(0, "wc")
        self.assertTrue(dialog.validate())
        dialog.apply()

        _menu_add_device(self.ctx)
        with patch.object(device, "DeviceDialog", return_value=dialog):
            self.ctx.canvas.event_generate("<Button-1>", x=130, y=130)
            self.pump()
        obj = next(obj for obj in self.ctx.read_devices if obj.name == "wc")
        linked = next(s for s in self.ctx.read_sensors if s.associated_device == obj.name)
        self.assertIsInstance(obj, Fixture)
        self.assertFalse(linked.integrated)
        self.assertTrue(self.ctx.canvas.find_withtag(f"{linked.name}_rect_sensor"))
        self.assertNotEqual((obj.x, obj.y), (linked.x, linked.y))
        inspector.undo_last_movement(self.ctx)
        self.assertNotIn(obj, self.ctx.read_devices)
        self.assertNotIn(linked, self.ctx.read_sensors)
        inspector.redo_last_movement(self.ctx)
        self.assertIn(obj, self.ctx.read_devices)
        self.assertIn(linked, self.ctx.read_sensors)
        self.assertEqual(linked.associated_device, obj.name)

        inspector.activate_select_mode(self.ctx)
        inspector.clear_selection(self.ctx)

        def event_at(x, y):
            x, y = to_canvas(self.ctx.canvas, x, y)
            return SimpleNamespace(x=x - self.ctx.canvas.canvasx(0), y=y - self.ctx.canvas.canvasy(0))

        original = (obj.x, obj.y)
        start = (linked.x, linked.y)
        inspector.begin_selection_drag(self.ctx, event_at(*start))
        self.assertIs(self.ctx._selected_object.value, linked)
        inspector.drag_selected_object(self.ctx, event_at(start[0] + 30, start[1] + 30))
        inspector.finish_selection_drag(self.ctx, event_at(start[0] + 30, start[1] + 30))
        self.assertEqual((obj.x, obj.y), original)
        self.assertNotEqual((linked.x, linked.y), start)
        self.assertEqual(linked.associated_device, obj.name)
        frame.destroy()

    def test_sensor_dialog_links_weight_to_fixtures_and_meters_only_to_electrical_devices(self):
        self.load_home()
        self.ctx.read_devices.extend([Fixture("wc", 100, 130, "Toilet"),
                                      Device("lamp", 140, 140, "Smart Light", 10, 0, 10, 10)])
        frame = tk.Frame(self.window)
        dialog = sensor.SensorDialog.__new__(sensor.SensorDialog)
        dialog._preloaded_device_names = []
        dialog.body(frame)
        dialog.sensor_type.set("Weight")
        dialog.sensor_type.event_generate("<<ComboboxSelected>>")
        self.pump()
        self.assertIn("wc", dialog.associated_device_combobox["values"])
        self.assertEqual(dialog.associated_device_combobox.get(), "None")
        dialog.associated_device_combobox.set("wc")
        dialog.sensor_name.insert(0, "occupancy")
        self.assertTrue(dialog.validate())
        dialog.apply()
        self.assertEqual(dialog.result[-1], "wc")
        dialog.sensor_type.set("Smart Meter")
        dialog.sensor_type.event_generate("<<ComboboxSelected>>")
        self.pump()
        self.assertIn("oven", dialog.associated_device_combobox["values"])
        self.assertNotIn("wc", dialog.associated_device_combobox["values"])
        self.assertNotIn("lamp", dialog.associated_device_combobox["values"])
        # A Switch may be linked to an object (its door) or left unlinked to follow map doors.
        self.ctx.read_devices.append(Fixture("entrance", 160, 130, "Front Door"))
        dialog.sensor_type.set("Switch")
        dialog.sensor_type.event_generate("<<ComboboxSelected>>")
        self.pump()
        self.assertEqual(dialog.associated_device_combobox.winfo_manager(), "grid")
        self.assertEqual(dialog.associated_device_combobox.get(), "None")
        self.assertTrue({"oven", "entrance"} <= set(dialog.associated_device_combobox["values"]))
        dialog.apply()
        self.assertIsNone(dialog.result[-1])
        dialog.associated_device_combobox.set("oven")
        dialog.apply()
        self.assertEqual((dialog.result[1], dialog.result[-1]), ("Switch", "oven"))
        frame.destroy()

    def test_device_dialog_offers_a_door_contact_for_appliances_and_the_front_door(self):
        self.load_home()
        frame = tk.Frame(self.window)
        dialog = device.DeviceDialog.__new__(device.DeviceDialog)
        dialog.body(frame)
        dialog.add_sensor_checkbox.invoke()
        self.assertIn("Switch", dialog.sensor_type["values"])
        dialog.object_kind.set("Non-electrical object")
        dialog.object_kind.event_generate("<<ComboboxSelected>>")
        dialog.device_category.set("Device_Entrance")
        dialog.device_category.event_generate("<<ComboboxSelected>>")
        self.pump()
        self.assertEqual(dialog.device_type.get(), "Front Door")
        self.assertIn("Switch", dialog.sensor_type["values"])
        self.assertNotIn("Smart Meter", dialog.sensor_type["values"])
        frame.destroy()

    def test_fixture_occupancy_and_external_meter_do_not_interrupt_advance_or_recording(self):
        self.load_home()
        obj = Fixture("wc", 100, 130, "Toilet")
        linked = sensor.create_associated_sensor(obj, "Weight", self.ctx.read_sensors, self.ctx.rooms)
        oven = self.ctx.read_devices[0]
        meter = sensor.create_associated_sensor(oven, "Smart Meter", [*self.ctx.read_sensors, linked], self.ctx.rooms)
        self.ctx.read_devices.append(obj)
        self.ctx.read_sensors.extend([linked, meter])
        _redraw_editable_objects(self.ctx)
        self.ctx.simulation_menu.invoke("Manual")
        timer = self.ctx.timer_app_instance
        session = har_runtime.start_recording(self.ctx)
        har_runtime.set_recording_labels(self.ctx, ["using the bathroom"])
        timer.start_stop_button.invoke()
        self.pump()
        x, y = to_canvas(self.ctx.canvas, obj.x, obj.y)
        interaction(self.ctx.canvas, timer,
                    SimpleNamespace(x=x - self.ctx.canvas.canvasx(0), y=y - self.ctx.canvas.canvasy(0)),
                    self.ctx.activity_label, self.ctx.house_state, self.ctx._manual_runtime_sources)
        self.assertEqual((obj.state, linked.state), (1, 1))
        timer.advance_button.invoke()
        self.pump()
        self.assertEqual(timer.get_simulated_time(), "00:15")
        # The clock keeps running between start and advance, so a slow runner
        # can add a fraction of a simulated second after the 15-minute jump.
        self.assertGreaterEqual(session["frames"][-1]["time_seconds"], 900)
        self.assertLess(session["frames"][-1]["time_seconds"], 960)
        saved_obj = next(item for item in session["frames"][-1]["devices"] if item["name"] == "wc")
        self.assertNotIn("power", saved_obj)
        self.assertNotIn("current_consumption", saved_obj)
        self.assertEqual(session["frames"][-1]["sensor_states"][linked.name]["state"], [1])
        har_runtime.finish_recording(self.ctx.house_state)
        path = self.root / "fixtures.csv"
        with patch.object(scenario.messagebox, "showinfo"):
            self.assertTrue(scenario._write_scenario(self.ctx, path))
        self.assertIn("Fixtures", path.read_text(encoding="utf-8"))

    def test_recording_freezes_pir_object_coverage_and_door_visibility(self):
        import json

        from activity import process_activities
        from har.runtime import start_recording, finish_recording

        self.load_home()
        self.ctx.read_devices[:] = [Device("oven", 80, 100, "Oven", 1000, 0, 0, 1000),
                                    Fixture("sofa", 160, 100, "Sofa")]
        self.ctx.read_sensors[:] = [Sensor("left", 100, 100, "PIR", 0, 1, 1, 0, direction=180),
                                    Sensor("right", 140, 100, "PIR", 0, 1, 1, 0, direction=0)]
        _redraw_editable_objects(self.ctx)
        self.ctx.simulation_menu.invoke("Manual")
        self.pump()
        session = start_recording(self.ctx, "source")
        timer = self.ctx.timer_app_instance
        timer.start_stop_button.invoke()
        self.pump()
        runtime = self.ctx._manual_runtime_sources

        def observe():
            timer.elapsed_time += timedelta(seconds=1)
            process_activities(self.ctx.activity_label, timer, self.ctx.house_state.sensor_states(),
                               self.ctx.house_state, runtime)
            return session["frames"][-1]["pir_context"]["coverage"]

        self.assertEqual(observe(), {"left": ["Device_Cooking"], "right": ["Device_Seating"]})
        closed_door = Door(150, 50, 150, 150, "close")
        runtime["doors"].append(closed_door)
        self.assertEqual(observe(), {"left": ["Device_Cooking"], "right": []})
        closed_snapshot = copy.deepcopy(session["frames"][-1])
        closed_door.state = "open"
        self.assertEqual(observe(), {"left": ["Device_Cooking"], "right": ["Device_Seating"]})
        path = finish_recording(self.ctx.house_state)
        saved = har_storage.read_json(path)
        self.assertIn(json.loads(json.dumps(closed_snapshot)), saved["frames"])
        self.assertEqual(saved["frames"][-1]["pir_context"]["coverage"]["right"], ["Device_Seating"])

    def test_target_model_records_full_advances_and_restarts_recording_after_reset(self):
        from app.ui.learned_har import LearnedHARWindow
        from har import storage
        from har.demo import demo_sessions
        from har.learning import train_source
        from har.runtime import recording_status

        self.load_home()
        self.ctx.read_devices[:] = [
            Device("microwave", 100, 100, "Microwave", 1000, 0, 1000, 1000),
            Device("tv", 150, 100, "TV", 100, 0, 100, 100),
        ]
        self.ctx.read_sensors.extend(
            Sensor(f"meter_{item.name}", item.x, item.y, "Smart Meter", 0, 2000, 1, 0,
                   associated_device=item.name) for item in self.ctx.read_devices
        )
        _redraw_editable_objects(self.ctx)

        def click_device(appliance):
            x, y = to_canvas(self.ctx.canvas, appliance.x, appliance.y)
            event = SimpleNamespace(x=x - self.ctx.canvas.canvasx(0), y=y - self.ctx.canvas.canvasy(0))
            interaction(self.ctx.canvas, self.ctx.timer_app_instance, event, self.ctx.activity_label,
                        self.ctx.house_state, self.ctx._manual_runtime_sources)

        with patch.object(storage, "DATA_DIR", self.root / "har_data"):
            model = train_source(demo_sessions(sessions_per_house=3), "demo-source")
            storage.save_model(model)
            ui = LearnedHARWindow(self.ctx)
            try:
                ui.house_name.set("Target house")
                ui.partition.set("target")
                ui.activate_button.invoke()
                self.assertEqual(self.ctx.har_config["model_id"], model["model_id"])
                for _run in range(2):
                    self.ctx.simulation_menu.invoke("Manual")
                    self.pump()
                    timer = self.ctx.timer_app_instance
                    ui.start_button.invoke()
                    self.assertTrue(recording_status(self.ctx)["recording"])
                    ui.labels.set("cooking")
                    ui.apply_labels()
                    timer.start_stop_button.invoke()
                    for appliance in self.ctx.read_devices:
                        click_device(appliance)
                    before = timer.elapsed_time
                    timer.advance_button.invoke()
                    self.assertEqual(timer.elapsed_time - before, timedelta(seconds=15))
                    timer.start_stop_button.invoke()  # Pause while inspecting and saving.
                    count = recording_status(self.ctx)["frames"]
                    self.assertGreaterEqual(count, 15)
                    deadline = time.monotonic() + 2
                    while f"Frames: {count}" not in ui.recording_text.get() and time.monotonic() < deadline:
                        self.pump()
                        time.sleep(.02)
                    self.assertIn(f"Frames: {count}", ui.recording_text.get())
                    self.assertTrue(all(item.state == 1 for item in self.ctx.read_devices))
                    prediction = self.ctx.house_state.activity_state()["har_prediction"]
                    self.assertIn(prediction["status"], ("ready", "partial", "uncertain"))
                    self.assertFalse(set(prediction["activities"]) & set(prediction["uncertain_activities"]))
                    ui.stop_button.invoke()
                    timer.start_stop_button.invoke()
                    for appliance in self.ctx.read_devices:
                        click_device(appliance)
                    timer.reset_button.invoke()
                    deadline = time.monotonic() + 2
                    while self.ctx.timer_app_instance is not None and time.monotonic() < deadline:
                        self.pump()
                        time.sleep(.02)
                    self.assertIsNone(self.ctx.timer_app_instance)
                saved = storage.list_sessions()
                self.assertEqual(len(saved), 2)
                self.assertTrue(all(session["partition"] == "target" and len(session["frames"]) >= 15 for session in saved))
                self.assertEqual(len({session["simulation_session_id"] for session in saved}), 2)
            finally:
                ui.close()

    def check_light_only_manual_simulation(self, light_type):
        content = SMOKE_SCENARIO.replace("motion,50,50,PIR,0,1,1,0,90,None,None\n", "")
        content = content.replace("oven,100,100,Oven,1000,0,100,1000,0,1",
                                  f"lamp,100,100,{light_type},7.5,0,7.5,7.5,0,1")
        path = self.root / "lights-only.csv"
        path.write_text(content, encoding="utf-8")
        self.assertTrue(scenario.load_scenario_from_path(self.ctx, self.ctx.canvas, path))
        self.ctx.simulation_menu.invoke("Manual")
        self.pump()
        timer = self.ctx.timer_app_instance
        timer.start_stop_button.invoke()
        self.pump()
        light = self.ctx.read_devices[0]
        x, y = to_canvas(self.ctx.canvas, *light_switch_position(light))
        event = SimpleNamespace(x=x - self.ctx.canvas.canvasx(0), y=y - self.ctx.canvas.canvasy(0))
        interaction(self.ctx.canvas, timer, event, self.ctx.activity_label,
                    self.ctx.house_state, self.ctx._manual_runtime_sources)
        timer.advance_button.invoke()
        self.pump()
        self.assertEqual(self.ctx.read_devices[0].state, 1)
        self.assertEqual(self.ctx.read_devices[0].current_consumption, 7.5)
        self.assertEqual(self.ctx.canvas.itemcget("light_switch_label:lamp", "text"), "Switch: ON")
        self.assertEqual(self.ctx.read_sensors, [])
        if light_type == "Smart Light":
            self.assertEqual(self.ctx.rooms[0].total_power_w, 7.5)
            self.assertEqual(self.ctx.house_state.sensor_states()["smartmeter_lamp"]["consumption"][-1], 7.5)
        else:
            self.assertEqual(self.ctx.rooms[0].smartmeter_names, [])
            self.assertEqual(self.ctx.rooms[0].total_power_w, 0)
        interaction(self.ctx.canvas, timer, event, self.ctx.activity_label,
                    self.ctx.house_state, self.ctx._manual_runtime_sources)
        self.pump()
        self.assertEqual(light.state, 0)
        self.assertEqual(self.ctx.canvas.itemcget("light_switch_label:lamp", "text"), "Switch: OFF")

    def test_smart_light_operates_with_no_separate_sensors(self):
        self.check_light_only_manual_simulation("Smart Light")

    def test_normal_light_operates_without_a_meter(self):
        self.check_light_only_manual_simulation("Normal Light")

    def test_automatic_light_follows_room_presence_and_control_change_adds_switch(self):
        content = SMOKE_SCENARIO.replace("motion,50,50,PIR,0,1,1,0,90,None,None\n", "")
        content = content.replace("oven,100,100,Oven,1000,0,100,1000,0,1",
                                  "lamp,100,100,Smart Light,7.5,0,7.5,7.5,0,1,automatic")
        path = self.root / "automatic-light.csv"
        path.write_text(content, encoding="utf-8")
        self.assertTrue(scenario.load_scenario_from_path(self.ctx, self.ctx.canvas, path))
        self.assertFalse(self.ctx.canvas.find_withtag("light_switch"))
        self.ctx.simulation_menu.invoke("Manual")
        self.pump()
        timer = self.ctx.timer_app_instance
        timer.start_stop_button.invoke()
        self.pump()
        light = self.ctx.read_devices[0]
        runtime = self.ctx._manual_runtime_sources
        for position, expected in (((50, 150), 1), ((250, 150), 0)):
            x, y = to_canvas(self.ctx.canvas, *position)
            event = SimpleNamespace(x=x - self.ctx.canvas.canvasx(0), y=y - self.ctx.canvas.canvasy(0))
            interaction(self.ctx.canvas, timer, event, self.ctx.activity_label, self.ctx.house_state, runtime)
            timer.advance_button.invoke()
            self.pump()
            self.assertEqual(light.state, expected)
            self.assertEqual(self.ctx.rooms[0].total_power_w, expected * 7.5)
            self.assertFalse(self.ctx.canvas.find_withtag("light_switch"))

        set_light_control(self.ctx, light, "manual")
        self.pump()
        self.assertTrue(self.ctx.canvas.find_withtag("light_switch:lamp"))
        duplicate = copy.deepcopy(light)
        duplicate.x += 25
        _append_pasted_object(self.ctx, MapSelection("device", duplicate))
        _redraw_editable_objects(self.ctx)
        self.pump()
        self.assertTrue(self.ctx.canvas.find_withtag(f"light_switch:{duplicate.name}"))
        set_light_control(self.ctx, light, "automatic")
        self.pump()
        self.assertFalse(self.ctx.canvas.find_withtag("light_switch:lamp"))
        self.assertTrue(self.ctx.canvas.find_withtag(f"light_switch:{duplicate.name}"))

    def test_independent_switch_drag_double_click_details_and_switch_management(self):
        self.load_home()
        light = Device("lamp", 100, 100, "Smart Light", 7.5, 0, 7.5, 7.5)
        self.ctx.read_devices[:] = [light]
        self.ctx.preferences["confirm_delete_light_switch"] = False
        _redraw_editable_objects(self.ctx)
        self.window.geometry("1000x700")
        self.window.deiconify()
        self.pump()
        canvas = self.ctx.canvas

        def event_at(x, y):
            x, y = to_canvas(canvas, x, y)
            return SimpleNamespace(x=x - canvas.canvasx(0), y=y - canvas.canvasy(0))

        switch = light.light_switches[0]
        inspector.begin_selection_drag(self.ctx, event_at(switch.x, switch.y))
        self.assertEqual(self.ctx._selected_object.kind, "light_switch")
        inspector.finish_selection_drag(self.ctx, event_at(25, 150))
        self.pump()
        self.assertEqual((switch.x, switch.y, light.x, light.y), (25, 150, 100, 100))
        inspector.begin_selection_drag(self.ctx, event_at(light.x, light.y))
        inspector.finish_selection_drag(self.ctx, event_at(150, 100))
        self.pump()
        self.assertEqual((switch.x, switch.y, light.x, light.y), (25, 150, 150, 100))

        def double_click(timestamp):
            event = event_at(light.x, light.y)
            for sequence, delay in (("<ButtonPress-1>", 0), ("<ButtonRelease-1>", 10),
                                    ("<ButtonPress-1>", 100), ("<ButtonRelease-1>", 110)):
                canvas.event_generate(sequence, x=int(event.x), y=int(event.y), time=timestamp + delay)
                self.pump()

        def button(parent, text):
            for child in parent.winfo_children():
                if isinstance(child, tk.Button) and child.cget("text") == text:
                    return child
                found = button(child, text)
                if found is not None:
                    return found
            return None

        double_click(1000)
        details = self.ctx._light_details_windows[id(light)]
        self.assertEqual(details._light_info_values["Type"].get(), "Smart Light")
        self.assertEqual(details._light_info_values["Position"].get(), "(150, 100)")
        self.assertEqual(details._light_info_values["Metering"].get(), "Integrated Smart Meter")
        tree = details._light_switch_tree
        self.assertEqual(len(tree.get_children()), 1)
        button(details, "Add switch").invoke()
        self.pump()
        self.assertEqual(len(light.light_switches), 2)
        self.assertEqual(len(tree.get_children()), 2)
        button(details, "Remove selected switch").invoke()
        self.pump()
        self.assertEqual(light.light_switches, [switch])
        inspector.undo_last_movement(self.ctx)
        deadline = time.monotonic() + 1
        while len(tree.get_children()) != 2 and time.monotonic() < deadline:
            self.pump()
            time.sleep(0.01)
        self.assertEqual(len(tree.get_children()), 2)
        for switch_name in list(tree.get_children()):
            tree.selection_set(switch_name)
            self.pump()
            button(details, "Remove selected switch").invoke()
            self.pump()
        self.assertEqual(light.light_switches, [])
        self.assertEqual(self.ctx.read_devices, [light])
        details.destroy()
        self.ctx.simulation_menu.invoke("Manual")
        self.pump()
        self.ctx.timer_app_instance.start_stop_button.invoke()
        self.pump()
        double_click(2000)
        details = self.ctx._light_details_windows[id(light)]
        self.assertEqual(len(details._light_switch_tree.get_children()), 0)
        self.assertEqual(light.state, 0)
        details.destroy()
        self.window.withdraw()

    def test_room_map_and_window_show_live_meter_watts_and_cancel_refresh_on_close(self):
        self.load_home()
        self.ctx.read_devices.append(Device("lamp", 75, 75, "Lighting", 7.5, 1, 7.5, 7.5))
        meter = Sensor("light meter", 75, 75, "Smart Meter", 0, 5000, 1, 0,
                       consumption=7.5, associated_device="lamp")
        self.ctx.read_sensors.append(meter)
        open_rooms_ui(self.ctx)
        self.pump()
        room_window = next(child for child in self.window.winfo_children()
                           if isinstance(child, tk.Toplevel) and child.title() == "Room recognition")

        def labels(parent):
            result = []
            for child in parent.winfo_children():
                if isinstance(child, tk.Label):
                    result.append(child.cget("text"))
                result.extend(labels(child))
            return result

        self.assertIn("7.5 W", labels(room_window))
        meter.consumption = 12.5
        render_simulation_state(self.ctx.canvas, {
            "devices": self.ctx.read_devices, "sensors": self.ctx.read_sensors, "rooms": self.ctx.rooms,
        })
        room_text = self.ctx.canvas.itemcget(f"room_label:{self.ctx.rooms[0].room_id}", "text")
        self.assertIn("Power: 12.5 W", room_text)
        deadline = time.monotonic() + 0.6
        while time.monotonic() < deadline:
            self.pump()
            time.sleep(0.01)
        self.assertIn("12.5 W", labels(room_window))
        jobs_before = set(self.window.tk.splitlist(self.window.tk.call("after", "info")))
        room_window.destroy()
        self.pump()
        jobs_after = set(self.window.tk.splitlist(self.window.tk.call("after", "info")))
        self.assertEqual(len(jobs_before - jobs_after), 1)


if __name__ == "__main__":
    unittest.main()
