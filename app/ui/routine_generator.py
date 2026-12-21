"""Editable daily routine experiment, isolated from the live manual simulation."""

from copy import deepcopy
import gc
import json
import os
from pathlib import Path
import queue
import re
import threading
import tkinter as tk
from tkinter import ttk, messagebox
from tkinter.scrolledtext import ScrolledText

from app.io.safe_dialog import ask_open_file, ask_save_file
from app.ui.status_text import fixed_status_box
from app.ui.theme import apply_theme_tree
from har import storage
from har.catalogue import load_catalogue, with_later_built_ins
from har.presence_policy import period_metered_requirement
from har.routines import (
    DEFAULT_MODEL, SOURCE_RUN_COUNT, example_plan, generate_independent_days, generate_session,
    generate_source_sessions, resolve_plan,
)
from har.runtime import current_runtime


def _load_training_archive(house_id, selected_sources):
    sessions = []
    for metadata in storage.list_session_metadata():
        session_id = metadata["session_id"]
        is_target = metadata["partition"] == "target" and metadata["house_id"] != house_id
        if session_id not in selected_sources and not is_target:
            # Evaluation still checks archive identities for simulation overlap.
            sessions.append(metadata)
            continue
        try:
            sessions.append(storage.load_session(session_id))
        except (OSError, ValueError, TypeError):
            # Match archive loading: skip unreadable entries. The caller checks
            # that every selected source session was loaded successfully.
            continue
    return sessions


class RoutineGeneratorWindow:
    def __init__(self, ctx):
        self.ctx = ctx
        self.catalogue = load_catalogue()
        self._jobs = queue.Queue()
        self._progress_updates = queue.Queue()
        self._diagnostic_updates = queue.Queue()
        self._cancelled = threading.Event()
        self._busy = False
        self._closed = False
        self._success = None
        self._loading_window = None
        self._diagnostic_box = None
        self._input_diagnostics = None
        self._diagnostic_plan = None
        self.progress = tk.DoubleVar(master=ctx.window, value=0)
        self.export_trees = tk.BooleanVar(master=ctx.window, value=False)
        self.planning = {"provider": "manual"}
        self.window = tk.Toplevel(ctx.window)
        self.window.title("Daily routine generator · experimental")
        self.window.geometry("1120x800")
        self.window.minsize(900, 650)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(2, weight=1)
        header = ttk.Frame(self.window, padding=10)
        header.grid(row=0, column=0, sticky="ew")
        self.house_heading = ttk.Label(header, font="TkHeadingFont", wraplength=850)
        self.house_heading.pack(fill="x", pady=(0, 4))
        self._refresh_house_heading()
        self.window.bind("<FocusIn>", self._refresh_house_heading)
        ttk.Label(header, text=(
            "Describe one person's day → review the routine → generate and activate a model for the current house.\n"
            "You can write in English or Italian. Generated routine text is in English.\n"
            "Examples and virtual sensor readings are generated automatically. Gaps remain unlabelled."),
            wraplength=850).pack(fill="x")
        settings = ttk.Frame(self.window, padding=(10, 0))
        settings.grid(row=1, column=0, sticky="ew")
        settings.columnconfigure(1, weight=1)
        settings.columnconfigure(3, weight=1)
        self.model = tk.StringVar(value=os.environ.get("GEMINI_MODEL", DEFAULT_MODEL))
        self.api_key = tk.StringVar(value=os.environ.get("GEMINI_API_KEY", ""))
        ttk.Label(settings, text="Gemini model").grid(row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Entry(settings, textvariable=self.model).grid(row=0, column=1, sticky="ew")
        ttk.Label(settings, text="API key (not saved)").grid(row=0, column=2, padx=8)
        self.key_entry = ttk.Entry(settings, textvariable=self.api_key, show="*")
        self.key_entry.grid(row=0, column=3, sticky="ew")
        ttk.Label(settings, text="“Propose with Gemini” sends the description, object types/categories, "
                  "anonymized room associations, and sensor coverage to Google.",
                  wraplength=850).grid(row=1, column=0, columnspan=4, sticky="w", pady=(4, 0))
        self.allow_new_activities = tk.BooleanVar(value=True)
        self.new_activity_option = ttk.Checkbutton(settings, text="Allow new activities (English)",
                                                   variable=self.allow_new_activities)
        self.new_activity_option.grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))
        ttk.Label(settings, text="New activities are learned from generated examples during training. Similar sensor readings may cause confusion between activities.",
                  wraplength=430).grid(row=2, column=2, columnspan=2, sticky="w", padx=8)
        self.tabs = ttk.Notebook(self.window)
        self.tabs.grid(row=2, column=0, sticky="nsew", padx=10, pady=8)
        self.description = ScrolledText(self.tabs, wrap="word", font=("Helvetica", 11))
        self.editor = ScrolledText(self.tabs, wrap="word", font=("Courier", 10))
        preview = ttk.Frame(self.tabs, padding=8)
        preview.rowconfigure(1, weight=1)
        preview.columnconfigure(0, weight=1)
        self.preview_note = ScrolledText(preview, height=5, wrap="word", font=("Helvetica", 10))
        self.preview_note.insert("1.0", "Open Preview to review object assignments and assumptions.")
        self.preview_note.configure(state="disabled")
        self.preview_note.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        columns = ("time", "labels", "object", "mode", "time_policy", "presence")
        self.preview = ttk.Treeview(preview, columns=columns, show="headings")
        for key, title, width in (("time", "Time", 130), ("labels", "True activities", 200),
                             ("object", "Object in this house", 250), ("mode", "Action", 120),
                             ("time_policy", "Time restriction", 135), ("presence", "Presence", 150)):
            self.preview.heading(key, text=title)
            self.preview.column(key, width=width, minwidth=75)
        self.preview.grid(row=1, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(preview, orient="vertical", command=self.preview.yview)
        scroll.grid(row=1, column=1, sticky="ns")
        self.preview.configure(yscrollcommand=scroll.set)
        for frame, title in ((self.description, "1 · Description"), (self.editor, "2 · Editable JSON"),
                             (preview, "3 · Preview")):
            self.tabs.add(frame, text=title)
        self.tabs.bind("<<NotebookTabChanged>>", self._preview_selected)
        options = ttk.Frame(self.window, padding=(10, 0))
        options.grid(row=3, column=0, sticky="ew")
        self.seed = tk.StringVar(value="42")
        self.sample_seconds = tk.StringVar(value="60")
        self.partition = tk.StringVar(value="source")
        ttk.Label(options, text="Generate model samples sensor data once per simulated minute.").grid(
            row=0, column=0, columnspan=5, sticky="w")
        self.day_count = tk.StringVar(value="35")
        self.day_sample_seconds = tk.StringVar(value="15")
        ttk.Label(options, text="Dataset days:").grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Spinbox(options, from_=1, to=366, width=5, textvariable=self.day_count).grid(
            row=1, column=1, sticky="w", padx=(4, 8), pady=(4, 0))
        ttk.Label(options, text="Sample every (s):").grid(row=1, column=2, sticky="w", pady=(4, 0))
        ttk.Spinbox(options, from_=10, to=300, width=5, textvariable=self.day_sample_seconds).grid(
            row=1, column=3, sticky="w", padx=(4, 8), pady=(4, 0))
        self.train_after_save = tk.BooleanVar(value=True)
        actions = ttk.Frame(self.window, padding=10)
        actions.grid(row=4, column=0, sticky="ew")
        self.buttons = []
        for column in range(3):
            actions.columnconfigure(column, weight=1)
        for row, column, span, text, callback in (
            (0, 0, 1, "Propose with Gemini", self.propose),
            (0, 1, 1, "Load routine…", self.load),
            (0, 2, 1, "Save routine…", self.save),
            (1, 0, 3, "Generate model & try on map", self.generate),
        ):
            button = ttk.Button(actions, text=text, command=lambda callback=callback: self._safe(callback))
            button.grid(row=row, column=column, columnspan=span,
                        sticky="ew", padx=3, pady=3)
            self.buttons.append(button)
            if callback == self.generate:
                self.generate_button = button
        self.generate_days_button = ttk.Button(options, text="Generate independent days (no training)",
                                               command=lambda: self._safe(self.generate_days))
        self.generate_days_button.grid(row=1, column=4, sticky="w", pady=(4, 0))
        self.buttons.append(self.generate_days_button)
        self.status = tk.StringVar(value="Start with a description or a saved routine.")
        self.status_box = fixed_status_box(self.window, self.status)
        self.status_box.grid(row=5, column=0, sticky="ew", padx=10, pady=(0, 10))
        self.description.insert("1.0", "Student: wakes up at 06:30, has breakfast at 07:00, leaves at 08:30, "
                                "returns at 17:00 and uses the computer until 19:00. "
                                "Relaxes after dinner. Suggest any missing durations and list them in the assumptions.")
        apply_theme_tree(self.window, "light")
        self._poll_job = self.window.after(100, self._poll)

    def _safe(self, callback):
        if self._busy:
            self.status.set("Wait for the current operation to finish.")
            return
        try:
            return callback()
        except Exception as error:
            self.status.set(str(error))
            self._finish_loading(restore=True)

    def _show_loading(self):
        if self._loading_window is not None:
            return
        self.progress.set(0)
        self.window.withdraw()
        self.ctx.window.deiconify()
        self.ctx.window.lift()
        loading = tk.Toplevel(self.ctx.window)
        loading.withdraw()
        self._loading_window = loading
        loading.title("Preparing model")
        loading.transient(self.ctx.window)
        loading.resizable(False, False)
        loading.protocol("WM_DELETE_WINDOW", self.close)
        ttk.Progressbar(loading, variable=self.progress, maximum=100, mode="determinate",
                        length=360).pack(padx=24, pady=24)
        # Build the complete modal layout before mapping it, keeping its geometry
        # stable while the diagnostic text and main map are updated.
        self._diagnostic_box = ScrolledText(loading, height=7, width=76, wrap="word")
        self._diagnostic_box.pack(padx=24, pady=(0, 20), fill="both")
        self._diagnostic_box.insert("1.0", "Checking source training inputs before fitting…")
        self._diagnostic_box.configure(state="disabled")
        apply_theme_tree(loading, "light")
        loading.update_idletasks()
        x = self.ctx.window.winfo_rootx() + max(0, (self.ctx.window.winfo_width() - loading.winfo_width()) // 2)
        y = self.ctx.window.winfo_rooty() + max(0, (self.ctx.window.winfo_height() - loading.winfo_height()) // 2)
        loading.geometry(f"+{x}+{y}")
        loading.deiconify()
        loading.grab_set()

    def _finish_loading(self, *, restore=False):
        loading, self._loading_window = self._loading_window, None
        self._diagnostic_box = None
        if loading is not None:
            if loading.grab_current() == loading:
                loading.grab_release()
            loading.destroy()
        if restore and not self._closed:
            self.window.deiconify()
            self.window.lift()

    def _report_progress(self, value):
        # Workers only enqueue updates; Tk is updated by _poll on the UI thread.
        if self._cancelled.is_set():
            raise RuntimeError("Model preparation cancelled.")
        self._progress_updates.put(value)

    def _apply_input_diagnostics(self, report):
        from har.observability import format_input_diagnostics

        self._input_diagnostics = report
        # Refresh Preview on demand. Rewriting its withdrawn Text widget while
        # the loading modal owns focus can stall Tk's macOS event loop.
        if self._diagnostic_box is not None:
            self._diagnostic_box.configure(state="normal")
            self._diagnostic_box.delete("1.0", tk.END)
            self._diagnostic_box.insert("1.0", format_input_diagnostics(report, limit=3))
            self._diagnostic_box.configure(state="disabled")
        self.ctx.window.update_idletasks()

    def _report_input_diagnostics(self, report):
        # Render the nonblocking warning before the worker starts fitting trees.
        if self._closed:
            raise RuntimeError("Model preparation cancelled.")
        if threading.current_thread() is threading.main_thread():
            self._apply_input_diagnostics(report)
            return
        displayed = threading.Event()
        self._diagnostic_updates.put((report, displayed))
        while not displayed.wait(.1):
            if self._cancelled.is_set():
                raise RuntimeError("Model preparation cancelled.")
        if self._cancelled.is_set():
            raise RuntimeError("Model preparation cancelled.")

    def _active_house_name(self):
        name = self.ctx.har_config.get("house_label", "House")
        filename = getattr(self.ctx, "current_file", None)
        if name == "House" and filename:
            return Path(filename).stem
        return name

    def _refresh_house_heading(self, _event=None):
        text = f"Active house: {self._active_house_name()}"
        if not getattr(self.ctx, "current_file", None):
            text += " (unsaved)"
        if self.house_heading.cget("text") != text:
            self.house_heading.configure(text=text)

    def _scene(self):
        scene = deepcopy(current_runtime(self.ctx))
        scene["har_config"]["house_label"] = self._active_house_name()
        return scene

    def _plan(self):
        from har.routine_llm import prepare_routine_plan

        try:
            value = json.loads(self.editor.get("1.0", "end-1c"))
        except json.JSONDecodeError as error:
            raise ValueError(f"Invalid JSON at line {error.lineno}: {error.msg}") from None
        plan, skipped = prepare_routine_plan(value, self._scene(), self.catalogue)
        if skipped:
            self.editor.delete("1.0", tk.END)
            self.editor.insert("1.0", json.dumps(plan, ensure_ascii=False, indent=2))
        return plan

    def _set_plan(self, plan):
        self.editor.delete("1.0", tk.END)
        self.editor.insert("1.0", json.dumps(plan, ensure_ascii=False, indent=2))
        self.tabs.select(self.editor)

    def load_example(self):
        self._set_plan(example_plan(self._scene(), self.catalogue))
        self.planning = {"provider": "local-example"}
        self.status.set("Local example loaded. Review Editable JSON and Preview before generating.")

    def _preview_selected(self, _event=None):
        if self.tabs.index("current") == 2 and not self._busy:
            self._safe(lambda: self.validate(select_preview=False))

    def validate(self, *, select_preview=True):
        from har.routine_llm import validate_activity_policy

        self.preview.delete(*self.preview.get_children())
        self.preview_note.configure(state="normal")
        self.preview_note.delete("1.0", tk.END)
        self.preview_note.insert("1.0", "Preview unavailable. Correct the routine using the error shown below.")
        self.preview_note.configure(state="disabled")
        plan, resolved = resolve_plan(self._plan(), self._scene(), self.catalogue, seed=int(self.seed.get()))
        new_names = validate_activity_policy(plan, storage.load_activity_names(),
                                             allow_new_activities=self.allow_new_activities.get())
        for period, obj in resolved:
            labels = "Unlabelled" if period["labels"] is None else ", ".join(period["labels"]) or "No tracked activity"
            action = period["mode"]
            if action == "start_cycle":
                action += f" ({period['cycle_minutes']:g} min)"
            elif action == "handle":
                action += f" ({period['handle_action']}, not switched on, door open)" if "handle_action" in period \
                    else " (not switched on, door open)"
            presence = {True: "Require presence", False: "Power only", None: "—"}[period_metered_requirement(period)]
            if period.get("require_device_on") is False:
                presence = "Learned"
            if period.get("presence_at") is not None:
                presence = f"At {period['presence_at']}"
                if period.get("presence_sensor") is not None:
                    presence += f" ({period['presence_sensor']})"
            elif period.get("presence_sensor") is not None:
                presence += f" ({period['presence_sensor']})"
            elif "presence_sensor" in period:
                presence = "No covering PIR"
            self.preview.insert("", "end", values=(f"{period['start']}–{period['end']}", labels,
                                                   obj.name if obj is not None else "—", action,
                                                   "Only these hours" if period["time_policy"] == "strict" else "Flexible habit",
                                                   presence))
        assumptions = "\n".join(plan["assumptions"]) or "No additional assumptions."
        if new_names:
            assumptions += "\nNew activities to register when examples are saved: " + ", ".join(new_names)
        self.preview_note.configure(state="normal")
        self.preview_note.delete("1.0", tk.END)
        self.preview_note.insert("1.0", assumptions + "\nPIR, Weight, linked Smart Meter, object-linked Switch and synthetic "
                                 "Temperature observations are simulated; positions jump between object centres. "
                                 "A handle action does not switch the object on and opens its linked Switch. "
                                 "Review whether your sensors cover these objects.\n"
                                 "New models also use the simulated clock. Times are flexible habits unless marked 'strict'; "
                                 "explicit limits apply only within their allowed hours. Set Start hour in Manual, "
                                 "or Start time in Compare houses.\n"
                                 f"Automatic training creates {SOURCE_RUN_COUNT} source runs: start/end variation up to "
                                 "15 minutes, duration variation up to 20% (maximum 15 minutes), and compatible object "
                                 "choices. Each run also includes isolated actions, varied preceding cycles and explicit "
                                 "departures, with cold starts and varied absence controls. These supplementary experiments "
                                 "extend beyond the original day and increase training time. Flexible action experiments "
                                 "cover different hours throughout the day; strict activities stay inside their allowed windows.")
        if self._input_diagnostics is not None and self._diagnostic_plan == plan:
            from har.observability import format_input_diagnostics

            self.preview_note.insert("end", "\n\n" + format_input_diagnostics(self._input_diagnostics))
        self.preview_note.configure(state="disabled")
        if select_preview:
            self.tabs.select(2)
        self.status.set("Routine validated for the current house. Unspecified intervals will remain unlabelled.")
        return plan

    def _worker(self, job, success):
        from har.routine_llm import InvalidRoutineProposal

        self._busy = True
        self._success = success
        for button in self.buttons:
            button.configure(state="disabled")
        self.new_activity_option.configure(state="disabled")
        for widget in (self.description, self.editor):
            widget.configure(state="disabled")
        self.status.set("Working… You can continue using the simulator.")
        gc.collect()  # Dispose of Tk cycles on the UI thread before a worker allocates objects.
        results = self._jobs

        def work():
            try:
                results.put((job(), None))
            except InvalidRoutineProposal as error:
                results.put(({"plan": error.plan, "model": error.model, "provider": "gemini",
                              "validation_error": str(error)}, None))
            except Exception as error:
                results.put((None, str(error)))
        threading.Thread(target=work, name="daily-routine", daemon=True).start()

    def propose(self):
        from har.routine_llm import suggest_plan

        self._refresh_house_heading()
        description = self.description.get("1.0", "end-1c")
        api_key, model = self.api_key.get(), self.model.get().strip()
        scene, catalogue = self._scene(), deepcopy(self.catalogue)
        activities = storage.load_activity_names()
        allow_new = self.allow_new_activities.get()

        def success(result):
            self._set_plan(result["plan"])
            self.planning = {"provider": result["provider"], "model": result["model"], "description": description,
                             "allow_new_activities": allow_new}
            if result.get("validation_error"):
                self.status.set("Gemini proposal needs correction: " + result["validation_error"]
                                + " The original proposal is available in Editable JSON; correct it before generating.")
            else:
                self.status.set("Gemini proposed a routine. Review Editable JSON, Preview and every assumption before generating.")
                if result.get("skipped_periods"):
                    self.status.set("Gemini proposed a routine. Unsupported or invalid periods were skipped; "
                                    "review the assumptions in Preview before generating.")
        self._worker(lambda: suggest_plan(description, scene, catalogue, api_key=api_key,
                                          model=model, activity_names=activities, allow_new_activities=allow_new), success)

    def generate_days(self):
        try:
            days, sample = int(self.day_count.get()), int(self.day_sample_seconds.get())
        except ValueError:
            raise ValueError("Enter whole numbers for dataset days and sample interval.") from None
        if not 1 <= days <= 366:
            raise ValueError("Number of days must be an integer between 1 and 366.")
        if not 10 <= sample <= 300:
            raise ValueError("Sample interval must be an integer between 10 and 300 seconds.")
        self.generate(days=days, sample_seconds=sample)

    def generate(self, *, days=None, sample_seconds=None):
        self._input_diagnostics = None
        plan = self.validate()
        self._diagnostic_plan = deepcopy(plan)
        scene, catalogue = self._scene(), deepcopy(self.catalogue)
        seed = int(self.seed.get())
        sample = int(self.sample_seconds.get()) if sample_seconds is None else sample_seconds
        partition, planning = ("source" if days else self.partition.get()), deepcopy(self.planning)
        planning["allow_new_activities"] = self.allow_new_activities.get()
        train_after = not days and self.train_after_save.get() and partition == "source"
        cancelled = self._cancelled
        if train_after:
            self._show_loading()

        def job():
            if cancelled.is_set():
                return None
            # The archive is only an identity/name index here. Expand a previous
            # recording only if this exact simulation needs to be reused.
            sessions = {item["session_id"]: item for item in storage.list_session_metadata()}
            if days:
                generated = generate_independent_days(plan, scene, catalogue, days=days, seed=seed,
                                                      sample_seconds=sample, metered_use=True)
            elif train_after:
                generated = generate_source_sessions(plan, scene, catalogue, seed=seed, sample_seconds=sample,
                                                     metered_use=True)
            else:
                generated = [generate_session(plan, scene, catalogue, seed=seed,
                                              sample_seconds=sample, partition=partition)]
            paths, identifiers, count, reused = [], [], 0, 0
            for session in generated:
                if cancelled.is_set():
                    return None
                session["generator"]["planning"] = planning
                previous = None
                for item in sessions.values():
                    if (item["house_id"] != session["house_id"] or item["partition"] != partition
                            or item.get("simulation_session_id") != session["simulation_session_id"]):
                        continue
                    try:
                        previous = storage.load_session(item["session_id"])
                        break
                    except (OSError, ValueError, TypeError):
                        continue
                if previous is not None:
                    # Compare as saved (JSON turns room vertex tuples into lists). Built-in categories
                    # added after the previous recording (unused there) do not make it different; the
                    # saved recording is reused unchanged.
                    if (previous["frames"] != json.loads(json.dumps(session["frames"]))
                            or with_later_built_ins(previous["catalogue"]) != with_later_built_ins(session["catalogue"])):
                        raise ValueError("This simulation was already saved with different labels or observations. "
                                         "Use a different routine/seed for an independent source run.")
                    session = previous
                    path = storage.session_path(session["session_id"])
                    reused += 1
                else:
                    if cancelled.is_set():
                        return None
                    path = storage.save_session(session, compact=True)
                sessions[session["session_id"]] = session
                paths.append(path)
                identifiers.append(session["session_id"])
                count += len(session["frames"])
                if train_after:
                    self._report_progress(20 * len(identifiers) / SOURCE_RUN_COUNT)
            models = storage.list_model_metadata() if train_after else None
            return {"paths": paths, "frames": count, "sessions": list(sessions.values()), "models": models,
                    "reused": reused, "source_session_ids": identifiers}

        def success(result):
            if result is not None:
                panel = getattr(self.ctx, "_training_panel", None)
                if panel is not None:
                    panel.load_activities()
                if train_after:
                    self._train_and_try(scene["har_config"]["house_id"], result["sessions"], result["models"],
                                        source_session_ids=result["source_session_ids"])
                elif days:
                    saved = len(result["paths"]) - result["reused"]
                    self.status.set(f"{len(result['paths'])} independent days for {house_name}: {saved} saved, "
                                    f"{result['reused']} identical days reused, {result['frames']} observations "
                                    f"sampled every {sample} s, seed {seed}. No model was trained.")
                else:
                    prefix = ("Reused the identical saved session" if result["reused"]
                              else f"Saved {result['frames']} synthetic observations")
                    self.status.set(f"{prefix}: {result['paths'][0]}. "
                                    "Use Generate model & try on map for automatic source generation and training.")
        house_name = self._active_house_name()
        self._worker(job, success)
        if days:
            self.status.set(f"Generating {days} independent days for {house_name}, sampled every {sample} s. "
                            "You can continue using the simulator.")
        if train_after:
            self.status.set(f"Generating {SOURCE_RUN_COUNT} varied source runs and their virtual sensor readings. "
                            "RF + Gradient Boosting training and activation will follow automatically.")

    def train_saved(self):
        self._input_diagnostics = self._diagnostic_plan = None
        house_id = self.ctx.har_config["house_id"]
        self._worker(lambda: (storage.list_session_metadata(), storage.list_model_metadata()),
                     lambda data: self._train_and_try(house_id, *data))

    def _train_and_try(self, house_id, sessions, models, *, source_session_ids=None):
        from app.ui.learned_har import (
            ask_model_name, model_display_names, suggested_model_name, training_house_name, validate_model_name,
        )

        if self.ctx.har_config.get("house_id") != house_id:
            self.status.set("Session saved for the previous house. Automatic training was not started.")
            self._finish_loading(restore=True)
            return
        source = [session for session in sessions
                  if session["house_id"] == house_id and session["partition"] == "source"
                  and (source_session_ids is None or session["session_id"] in source_session_ids)]
        groups = {session.get("simulation_session_id", session["session_id"]) for session in source}
        if len(groups) < 3:
            self.status.set(f"Source data saved. This house has {len(groups)}/3 independent source runs. "
                            "Generate different runs or record more examples before training.")
            self._finish_loading(restore=True)
            return
        source_label = training_house_name(self.ctx, sessions, house_id)
        existing_names = model_display_names(models, sessions).values()
        chosen_name = ask_model_name(self.ctx.window, initial_name=suggested_model_name(source_label, house_id),
                                     existing_names=existing_names, export_trees=self.export_trees)
        if self._closed:
            return
        if chosen_name is None:
            self.status.set("Source data saved. Training cancelled; the active model is unchanged.")
            self._finish_loading(restore=True)
            return
        chosen_name = validate_model_name(chosen_name, existing_names)
        export_trees = self.export_trees.get()
        selected_sources = frozenset(session["session_id"] for session in source)
        self._show_loading()
        self._loading_window.grab_set()

        def job():
            from har.learning import train_comparison, evaluate_model
            from har.sensor_requirements import sensor_requirements_csv

            self._report_progress(20)
            current_sessions = _load_training_archive(house_id, selected_sources)
            validate_model_name(chosen_name, model_display_names(storage.list_model_metadata(), current_sessions).values())
            training_sessions = [session for session in current_sessions
                                 if session["session_id"] in selected_sources
                                 and session["house_id"] == house_id and session["partition"] == "source"]
            if {session["session_id"] for session in training_sessions} != selected_sources:
                raise ValueError("Some source examples are no longer available. Generate the model again.")
            encoding_cache = {}
            model = train_comparison(training_sessions, house_id, window_seconds=600, seed=42,
                                     progress=lambda done, total: self._report_progress(20 + 60 * done / total),
                                     on_diagnostics=self._report_input_diagnostics,
                                     _encoding_cache=encoding_cache)
            model["source_house_label"] = source_label
            model["display_name"] = chosen_name
            self._report_progress(80)
            model_path = storage.save_model(model, group_by_house=True,
                                            sensor_csv=sensor_requirements_csv(model, training_sessions))
            self._report_progress(85)
            report = evaluate_model(model, current_sessions, _encoding_cache=encoding_cache)
            path = storage.DATA_DIR / "reports" / f"{model['model_id']}_evaluation.json"
            storage.atomic_json(path, report)
            self._report_progress(90)
            export_error = None
            if export_trees:
                from har.tree_export import export_tree_images
                try:
                    export_tree_images(model, model_path.parent, cancelled=self._cancelled,
                                       progress=lambda done, total: self._report_progress(90 + 9 * done / total))
                except Exception as error:
                    export_error = str(error)
            self._report_progress(99)
            return model, storage.sensor_csv_path(model_path), export_error

        def trained(result):
            if self._closed:
                return
            model, csv_path, export_error = result
            if self.ctx.har_config.get("house_id") != house_id:
                self.status.set("Model saved for the previous house; activate it manually in the desired house.")
                self._finish_loading(restore=True)
                return
            from app.controllers.simulation import activate_manual_interaction
            from har.catalogue import validate_catalogue_compatibility
            from har.learning import validate_model

            validate_model(model)
            validate_catalogue_compatibility(model["catalogue"], load_catalogue())
            self.ctx.har_config["model_id"] = model["model_id"]
            activate_manual_interaction(self.ctx)
            timer = getattr(self.ctx, "timer_app_instance", None)
            if timer is None:
                raise ValueError("Model activated. Add sensors/devices before starting Manual mode.")
            if not timer.is_running:
                timer.start_stop()
            if not timer.is_running:
                raise ValueError("Model activated. Check Start hour and press Start Simulation.")
            self.progress.set(100)
            self.status.set(f"{model['display_name']} activated. Move/interact on the map; "
                            "RF and Gradient Boosting recognize activities from the sensor readings. "
                            f"Save the house to retain the model selection. Sensor requirements CSV: {csv_path}")
            if export_error:
                self.status.set(self.status.get() + f" Tree export incomplete: {export_error}. Model and report were saved.")
            self._finish_loading(restore=bool(export_error))
            if not export_error:
                self.ctx.window.lift()

        self._worker(job, trained)

    def save(self):
        plan = self._plan()
        initial = re.sub(r"[^A-Za-z0-9_-]", "_", plan["name"])[:70] or "routine"
        path = ask_save_file(title="Save daily routine", initialdir=str(storage.DATA_DIR),
                             initialfile=initial + ".json", defaultextension=".json",
                             filetypes=[("Daily routine", "*.json")])
        if not path:
            return
        if Path(path).exists() and not messagebox.askyesno("Replace routine", f"Replace {path}?", parent=self.window):
            return
        planning = {**self.planning, "allow_new_activities": self.allow_new_activities.get()}
        storage.atomic_json(path, {"kind": "daily-routine-profile", "schema_version": 1,
                                   "plan": plan, "planning": planning})
        self.status.set(f"Saved routine to {path}.")

    def load(self):
        from har.routine_llm import prepare_routine_plan

        path = ask_open_file(title="Load daily routine", initialdir=str(storage.DATA_DIR),
                             filetypes=[("Daily routine", "*.json")])
        if not path:
            return
        value = storage.read_json(path)
        if value.get("kind") == "daily-routine-profile":
            plan, planning = value.get("plan"), value.get("planning", {"provider": "manual"})
            if value.get("schema_version") != 1 or not isinstance(planning, dict):
                raise ValueError("Invalid saved routine.")
        else:
            plan, planning = value, {"provider": "manual"}
        plan, skipped = prepare_routine_plan(plan, self._scene(), self.catalogue)
        # Accept only known provenance fields; never restore credentials from a file.
        self.planning = {key: text for key, text in planning.items()
                         if key in {"provider", "model", "description"} and isinstance(text, str)}
        if type(planning.get("allow_new_activities")) is bool:
            self.allow_new_activities.set(planning["allow_new_activities"])
            self.planning["allow_new_activities"] = planning["allow_new_activities"]
        self._set_plan(plan)
        self.status.set("Routine loaded. Unsupported or invalid periods were skipped; review Preview." if skipped else
                        "Routine loaded. Open Preview to review object assignments in the current house.")

    def _poll(self):
        if self._closed:
            return
        while True:
            try:
                report, displayed = self._diagnostic_updates.get_nowait()
            except queue.Empty:
                break
            try:
                self._apply_input_diagnostics(report)
            finally:
                displayed.set()
        while True:
            try:
                value = self._progress_updates.get_nowait()
            except queue.Empty:
                break
            self.progress.set(max(self.progress.get(), min(99, value)))
        try:
            result, error = self._jobs.get_nowait()
        except queue.Empty:
            pass
        else:
            self._busy = False
            for button in self.buttons:
                button.configure(state="normal")
            self.new_activity_option.configure(state="normal")
            for widget in (self.description, self.editor):
                widget.configure(state="normal")
            success, self._success = self._success, None
            if error:
                self.status.set(error)
                self._finish_loading(restore=True)
            elif success is not None:
                self._safe(lambda: success(result))
        if not self._closed:
            self._poll_job = self.window.after(100, self._poll)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._cancelled.set()
        self._success = None
        self.window.after_cancel(self._poll_job)
        self._finish_loading()
        self.api_key.set("")
        if getattr(self.ctx, "_routine_generator_window", None) is self:
            self.ctx._routine_generator_window = None
        self.window.destroy()


def open_routine_generator(ctx):
    existing = getattr(ctx, "_routine_generator_window", None)
    if existing is not None and existing.window.winfo_exists():
        if not existing._busy:
            existing.window.deiconify()
            existing._refresh_house_heading()
        elif existing._loading_window is not None:
            existing._loading_window.lift()
            return existing
        existing.window.lift()
        if not existing._busy and existing._input_diagnostics is not None:
            existing._preview_selected()
        return existing
    result = RoutineGeneratorWindow(ctx)
    ctx._routine_generator_window = result
    return result
