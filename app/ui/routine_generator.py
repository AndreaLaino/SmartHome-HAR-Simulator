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
from app.ui.theme import apply_theme_tree
from har import storage
from har.catalogue import load_catalogue
from har.routines import (
    DEFAULT_MODEL, SOURCE_RUN_COUNT, example_plan, generate_session, generate_source_sessions,
    resolve_plan, validate_plan,
)
from har.runtime import current_runtime


class RoutineGeneratorWindow:
    def __init__(self, ctx):
        self.ctx = ctx
        self.catalogue = load_catalogue()
        self._jobs = queue.Queue()
        self._cancelled = threading.Event()
        self._busy = False
        self._closed = False
        self._success = None
        self._training_editor = None
        self._auto_complete = False
        self.planning = {"provider": "manual"}
        self.window = tk.Toplevel(ctx.window)
        self.window.title("Daily routine generator · experimental")
        self.window.geometry("1120x800")
        self.window.minsize(900, 650)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(2, weight=1)
        ttk.Label(self.window, text=(
            "Describe one person's day → review the routine → generate and activate a model for the current house.\n"
            "You can write in English or Italian. Generated routine text is in English.\n"
            "Examples and virtual sensor readings are generated automatically. Gaps remain unlabelled."),
            wraplength=850, padding=10).grid(row=0, column=0, sticky="ew")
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
        ttk.Label(settings, text="Only “Propose with Gemini” sends the description and object types/categories to Google.",
                  wraplength=850).grid(row=1, column=0, columnspan=4, sticky="w", pady=(4, 0))
        self.tabs = ttk.Notebook(self.window)
        self.tabs.grid(row=2, column=0, sticky="nsew", padx=10, pady=8)
        self.description = ScrolledText(self.tabs, wrap="word", font=("Helvetica", 11))
        self.editor = ScrolledText(self.tabs, wrap="word", font=("Courier", 10))
        preview = ttk.Frame(self.tabs, padding=8)
        preview.rowconfigure(1, weight=1)
        preview.columnconfigure(0, weight=1)
        self.preview_note = ScrolledText(preview, height=5, wrap="word", font=("Helvetica", 10))
        self.preview_note.insert("1.0", "Validate the JSON to preview object assignments and assumptions.")
        self.preview_note.configure(state="disabled")
        self.preview_note.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        self.preview = ttk.Treeview(preview, columns=("time", "labels", "object", "mode"), show="headings")
        for key, title, width in (("time", "Time", 130), ("labels", "True activities", 200),
                                  ("object", "Object in this house", 250), ("mode", "Action", 120)):
            self.preview.heading(key, text=title)
            self.preview.column(key, width=width, minwidth=75)
        self.preview.grid(row=1, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(preview, orient="vertical", command=self.preview.yview)
        scroll.grid(row=1, column=1, sticky="ns")
        self.preview.configure(yscrollcommand=scroll.set)
        for frame, title in ((self.description, "1 · Description"), (self.editor, "2 · Editable JSON"),
                             (preview, "3 · Preview")):
            self.tabs.add(frame, text=title)
        options = ttk.Frame(self.window, padding=(10, 0))
        options.grid(row=3, column=0, sticky="ew")
        self.seed = tk.StringVar(value="42")
        self.sample_seconds = tk.StringVar(value="60")
        self.partition = tk.StringVar(value="source")
        for column, (text, variable) in enumerate((("Seed", self.seed), ("Sample seconds", self.sample_seconds))):
            ttk.Label(options, text=text).grid(row=0, column=column * 2, padx=(0, 6))
            ttk.Entry(options, textvariable=variable, width=10).grid(row=0, column=column * 2 + 1, padx=(0, 15))
        ttk.Label(options, text="Session").grid(row=0, column=4, padx=(0, 6))
        partition_combo = ttk.Combobox(options, textvariable=self.partition, values=("source", "target"),
                                       state="readonly", width=10)
        partition_combo.grid(row=0, column=5)
        self.train_after_save = tk.BooleanVar(value=True)
        self.train_option = ttk.Checkbutton(
            options, text=f"Create {SOURCE_RUN_COUNT} varied source runs, train RF + Gradient Boosting and open Manual",
            variable=self.train_after_save, command=self._generation_mode)
        self.train_option.grid(row=1, column=0, columnspan=6, sticky="w", pady=(6, 0))
        partition_combo.bind("<<ComboboxSelected>>", self._generation_mode)
        actions = ttk.Frame(self.window, padding=10)
        actions.grid(row=4, column=0, sticky="ew")
        self.buttons = []
        for index, (text, callback) in enumerate((
            ("Propose with Gemini", self.propose), ("Local example (no API)", self.load_example),
            ("Validate & preview", self.validate), ("Load routine…", self.load),
            ("Save routine…", self.save), ("Generate & save synthetic session", self.generate),
            ("Train saved source sessions & try on map", self.train_saved),
        )):
            actions.columnconfigure(index % 3, weight=1)
            button = ttk.Button(actions, text=text, command=lambda callback=callback: self._safe(callback))
            button.grid(row=index // 3, column=index % 3, columnspan=3 if index == 6 else 1,
                        sticky="ew", padx=3, pady=3)
            self.buttons.append(button)
        self.generate_button = self.buttons[5]
        self._generation_mode()
        self.status = tk.StringVar(value="Start with a description, a saved routine, or the local example.")
        ttk.Label(self.window, textvariable=self.status, wraplength=850, padding=(10, 0, 10, 10)).grid(
            row=5, column=0, sticky="ew")
        self.description.insert("1.0", "Student: wakes up at 06:30, has breakfast at 07:00, leaves at 08:30, "
                                "returns at 17:00 and uses the computer until 19:00. "
                                "Relaxes after dinner. Suggest any missing durations and list them in the assumptions.")
        apply_theme_tree(self.window, "light")
        self._poll_job = self.window.after(100, self._poll)

    def _generation_mode(self, _event=None):
        source = self.partition.get() == "source"
        self.train_option.configure(state="normal" if source else "disabled")
        self.generate_button.configure(text="Generate model & try on map" if source and self.train_after_save.get()
                                       else "Generate & save synthetic session")

    def _safe(self, callback):
        try:
            if self._busy or (self._training_editor is not None and self._training_editor._busy):
                raise ValueError("Wait for the current operation to finish.")
            return callback()
        except Exception as error:
            self.status.set(str(error))

    def _scene(self):
        scene = deepcopy(current_runtime(self.ctx))
        config = scene["har_config"]
        if config.get("house_label") == "House" and getattr(self.ctx, "current_file", None):
            config["house_label"] = Path(self.ctx.current_file).stem
        return scene

    def _plan(self):
        try:
            value = json.loads(self.editor.get("1.0", "end-1c"))
        except json.JSONDecodeError as error:
            raise ValueError(f"Invalid JSON at line {error.lineno}: {error.msg}") from None
        return validate_plan(value, self.catalogue)

    def _set_plan(self, plan):
        self.editor.delete("1.0", tk.END)
        self.editor.insert("1.0", json.dumps(plan, ensure_ascii=False, indent=2))
        self.tabs.select(self.editor)

    def load_example(self):
        self._set_plan(example_plan(self._scene(), self.catalogue))
        self.planning = {"provider": "local-example"}
        self.status.set("Local example loaded. Edit the JSON and validate it before generating a session.")

    def validate(self):
        plan, resolved = resolve_plan(self._plan(), self._scene(), self.catalogue, seed=int(self.seed.get()))
        self.preview.delete(*self.preview.get_children())
        for period, obj in resolved:
            labels = "Unlabelled" if period["labels"] is None else ", ".join(period["labels"]) or "No tracked activity"
            action = period["mode"]
            if action == "start_cycle":
                action += f" ({period['cycle_minutes']:g} min)"
            self.preview.insert("", "end", values=(f"{period['start']}–{period['end']}", labels,
                                                   obj.name if obj is not None else "—", action))
        assumptions = "\n".join(plan["assumptions"]) or "No additional assumptions."
        self.preview_note.configure(state="normal")
        self.preview_note.delete("1.0", tk.END)
        self.preview_note.insert("1.0", assumptions + "\nOnly PIR, Weight and linked Smart Meter observations are simulated; "
                                 "positions jump between object centres. Review whether your sensors cover these objects.\n"
                                 f"Automatic training creates {SOURCE_RUN_COUNT} source runs: start/end variation up to "
                                 "15 minutes, duration variation up to 20% (maximum 15 minutes), and compatible object "
                                 "choices. Each run starts with a separate 15-minute absence control.")
        self.preview_note.configure(state="disabled")
        self.tabs.select(2)
        self.status.set("Routine validated for the current house. Unspecified intervals will remain unlabelled.")
        return plan

    def _worker(self, job, success):
        from har.routine_llm import InvalidRoutineProposal

        self._busy = True
        self._success = success
        for button in self.buttons:
            button.configure(state="disabled")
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

        description = self.description.get("1.0", "end-1c")
        api_key, model = self.api_key.get(), self.model.get().strip()
        if not api_key.strip():
            raise ValueError("Enter a Gemini API key or set GEMINI_API_KEY. The local example needs no key.")
        scene, catalogue = self._scene(), deepcopy(self.catalogue)
        activities = storage.load_activity_names()

        def success(result):
            self._set_plan(result["plan"])
            self.planning = {"provider": result["provider"], "model": result["model"], "description": description}
            if result.get("validation_error"):
                self.status.set("Gemini proposal needs correction: " + result["validation_error"]
                                + " The original proposal is available in Editable JSON; correct it before generating.")
            else:
                self.status.set("Gemini proposed a routine. Review the JSON and every assumption, then validate.")
        self._worker(lambda: suggest_plan(description, scene, catalogue, api_key=api_key,
                                          model=model, activity_names=activities), success)

    def generate(self):
        plan = self.validate()
        scene, catalogue = self._scene(), deepcopy(self.catalogue)
        seed, sample = int(self.seed.get()), int(self.sample_seconds.get())
        partition, planning = self.partition.get(), deepcopy(self.planning)
        train_after = self.train_after_save.get() and partition == "source"
        cancelled = self._cancelled

        def job():
            if cancelled.is_set():
                return None
            sessions = storage.list_sessions()
            generated = (generate_source_sessions(plan, scene, catalogue, seed=seed, sample_seconds=sample)
                         if train_after else
                         [generate_session(plan, scene, catalogue, seed=seed,
                                           sample_seconds=sample, partition=partition)])
            paths, identifiers, count, reused = [], [], 0, 0
            for session in generated:
                if cancelled.is_set():
                    return None
                session["generator"]["planning"] = planning
                previous = next((item for item in sessions
                                 if item["house_id"] == session["house_id"] and item["partition"] == partition
                                 and item.get("simulation_session_id") == session["simulation_session_id"]), None)
                if previous is not None:
                    if previous["frames"] != session["frames"] or previous["catalogue"] != session["catalogue"]:
                        raise ValueError("This simulation was already saved with different labels or observations. "
                                         "Use a different routine/seed for an independent source run.")
                    session = previous
                    path = storage.DATA_DIR / "sessions" / f"{session['session_id']}.json"
                    reused += 1
                else:
                    if cancelled.is_set():
                        return None
                    path = storage.save_session(session, compact=True)
                    sessions.append(session)
                paths.append(path)
                identifiers.append(session["session_id"])
                count += len(session["frames"])
            models = storage.list_models() if train_after else None
            return {"paths": paths, "frames": count, "sessions": sessions, "models": models,
                    "reused": reused, "source_session_ids": identifiers}

        def success(result):
            if result is not None:
                if train_after:
                    self._train_and_try(scene["har_config"]["house_id"], result["sessions"], result["models"],
                                        source_session_ids=result["source_session_ids"])
                else:
                    prefix = ("Reused the identical saved session" if result["reused"]
                              else f"Saved {result['frames']} synthetic observations")
                    self.status.set(f"{prefix}: {result['paths'][0]}. "
                                    "Use Generate model & try on map for automatic source generation and training.")
        self._worker(job, success)
        if train_after:
            self.status.set(f"Generating {SOURCE_RUN_COUNT} varied source runs and their virtual sensor readings. "
                            "RF + Gradient Boosting training and activation will follow automatically.")

    def train_saved(self):
        house_id = self.ctx.har_config["house_id"]
        self._worker(lambda: (storage.list_sessions(), storage.list_models()),
                     lambda data: self._train_and_try(house_id, *data))

    def _train_and_try(self, house_id, sessions, models, *, source_session_ids=None):
        from app.ui.learned_har import open_learned_har

        if self.ctx.har_config.get("house_id") != house_id:
            self.status.set("Session saved for the previous house. Automatic training was not started.")
            return
        source = [session for session in sessions
                  if session["house_id"] == house_id and session["partition"] == "source"
                  and (source_session_ids is None or session["session_id"] in source_session_ids)]
        groups = {session.get("simulation_session_id", session["session_id"]) for session in source}
        if len(groups) < 3:
            self.status.set(f"Source data saved. This house has {len(groups)}/3 independent source runs. "
                            "Generate different runs or record more examples before training.")
            return
        editor = open_learned_har(self.ctx, sessions=sessions, models=models)
        editor.tabs.select(editor.train_tab)
        for choice, identifier in editor.source_houses.items():
            if identifier == house_id:
                editor.source.set(choice)
                break
        editor._update_session_summary()
        self._auto_complete = False

        def trained(model):
            if self._closed:
                return
            self._auto_complete = True
            if self.ctx.har_config.get("house_id") != house_id:
                self.status.set("Model saved for the previous house; activate it manually in the desired house.")
                return
            try:
                from app.controllers.simulation import activate_manual_interaction

                editor.activate_model()
                activate_manual_interaction(self.ctx)
                timer = getattr(self.ctx, "timer_app_instance", None)
                if timer is None:
                    raise ValueError("Model activated. Add sensors/devices before starting Manual mode.")
                if not timer.is_running:
                    timer.start_stop()
                if not timer.is_running:
                    raise ValueError("Model activated. Check Start hour and press Start Simulation.")
                self.status.set(f"{model['display_name']} activated. Move/interact on the map; "
                                "RF and Gradient Boosting recognize activities from the sensor readings. "
                                "Save the house to retain the model selection.")
                self.ctx.window.lift()
            except Exception as error:
                self.status.set(str(error))

        training_options = {} if source_session_ids is None else {"source_session_ids": source_session_ids}
        if editor.train(on_trained=trained, **training_options):
            self._training_editor = editor
            for button in self.buttons:
                button.configure(state="disabled")
            self.status.set("Session saved. Training RF + Gradient Boosting; the model will activate in this house.")
        else:
            self.status.set("Source data saved. Training cancelled; the active model is unchanged.")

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
        storage.atomic_json(path, {"kind": "daily-routine-profile", "schema_version": 1,
                                   "plan": plan, "planning": deepcopy(self.planning)})
        self.status.set(f"Saved routine to {path}.")

    def load(self):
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
        plan = validate_plan(plan, self.catalogue)
        # Accept only known provenance fields; never restore credentials from a file.
        self.planning = {key: text for key, text in planning.items()
                         if key in {"provider", "model", "description"} and isinstance(text, str)}
        self._set_plan(plan)
        self.status.set("Routine loaded. Validate its object assignments in the current house.")

    def _poll(self):
        if self._closed:
            return
        try:
            result, error = self._jobs.get_nowait()
        except queue.Empty:
            pass
        else:
            self._busy = False
            for button in self.buttons:
                button.configure(state="normal")
            for widget in (self.description, self.editor):
                widget.configure(state="normal")
            success, self._success = self._success, None
            if error:
                self.status.set(error)
            elif success is not None:
                self._safe(lambda: success(result))
        editor = self._training_editor
        if editor is not None and (editor._closed or not editor._busy):
            self._training_editor = None
            for button in self.buttons:
                button.configure(state="normal")
            if not self._auto_complete:
                self.status.set("Training window closed; automatic activation cancelled." if editor._closed
                                else editor.status.get())
        self._poll_job = self.window.after(100, self._poll)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._cancelled.set()
        self._success = None
        self.window.after_cancel(self._poll_job)
        self.api_key.set("")
        if getattr(self.ctx, "_routine_generator_window", None) is self:
            self.ctx._routine_generator_window = None
        self.window.destroy()


def open_routine_generator(ctx):
    existing = getattr(ctx, "_routine_generator_window", None)
    if existing is not None and existing.window.winfo_exists():
        existing.window.lift()
        return existing
    result = RoutineGeneratorWindow(ctx)
    ctx._routine_generator_window = result
    return result
