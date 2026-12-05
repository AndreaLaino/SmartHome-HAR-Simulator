"""Two editable, independent house observations of one saved HAR comparison."""

from copy import deepcopy
import gc
import json
import math
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import ttk

from app.ui.theme import apply_theme_tree
from har.inspection import TwoHouseProbe, house_from_csv, house_from_session
from har.learning import ALGORITHM_NAMES
from har.temporal import DAY_SECONDS, clock_seconds


def _percent(value):
    return "—" if value is None else f"{100 * value:.1f}%"


def _table(parent, columns, *, height=5):
    box = ttk.Frame(parent)
    box.columnconfigure(0, weight=1)
    box.rowconfigure(0, weight=1)
    tree = ttk.Treeview(box, columns=[key for key, _title, _width in columns], show="headings",
                        selectmode="browse", height=height)
    for key, title, width in columns:
        tree.heading(key, text=title)
        tree.column(key, width=width, minwidth=min(70, width), stretch=True)
    tree.grid(row=0, column=0, sticky="nsew")
    vertical = ttk.Scrollbar(box, orient="vertical", command=tree.yview)
    horizontal = ttk.Scrollbar(box, orient="horizontal", command=tree.xview)
    vertical.grid(row=0, column=1, sticky="ns")
    horizontal.grid(row=1, column=0, sticky="ew")
    tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
    return box, tree


class HouseComparisonPanel:
    def __init__(self, owner, frame):
        self.owner, self.frame = owner, frame
        self.probe = None
        self.house_choices, self.model_choices = {}, {}
        self._added_paths = set()
        self._active_choices = None
        self._cell_editor = None
        self._cell_target = None
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(3, weight=1, minsize=165)
        frame.rowconfigure(5, weight=2, minsize=150)
        self.intro = ttk.Label(frame, text=(
            "SYNTHETIC PROBE · Power and temperature: click On to switch a linked appliance; click Observed for a missing sensor. "
            "Other readings: double-click Value. Sample / advance updates consumption and heating/cooling."),
            wraplength=1000)
        self.intro.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        choices = ttk.Frame(frame)
        choices.grid(row=1, column=0, sticky="ew")
        choices.columnconfigure(1, weight=1)
        self.house_variables, self.house_combos = {}, {}
        for row, side in enumerate(("A", "B")):
            self.house_variables[side] = tk.StringVar(master=frame)
            ttk.Label(choices, text=f"House {side}").grid(row=row, column=0, sticky="w")
            combo = ttk.Combobox(choices, textvariable=self.house_variables[side], state="readonly")
            combo.grid(row=row, column=1, sticky="ew", padx=8, pady=2)
            self.house_combos[side] = combo
            ttk.Button(choices, text="Choose CSV…", command=lambda s=side: owner._safe(lambda: self.browse(s))).grid(
                row=row, column=2, padx=(0, 6))
        self.model = tk.StringVar(master=frame)
        ttk.Label(choices, text="Saved model").grid(row=2, column=0, sticky="w")
        self.model_combo = ttk.Combobox(choices, textvariable=self.model, state="readonly")
        self.model_combo.grid(row=2, column=1, sticky="ew", padx=8, pady=2)
        ttk.Button(choices, text="Load comparison", command=lambda: owner._safe(self.start_comparison)).grid(row=2, column=2)
        ttk.Button(choices, text="Refresh", command=lambda: owner._safe(owner.refresh_data)).grid(row=2, column=3, padx=6)
        self.summary = tk.StringVar(master=frame, value="Choose a saved model and two different house identities.")
        self.summary_label = ttk.Label(frame, textvariable=self.summary, wraplength=1000)
        self.summary_label.grid(row=2, column=0, sticky="ew", pady=4)
        sensors = ttk.Frame(frame)
        sensors.grid(row=3, column=0, sticky="nsew")
        sensors.columnconfigure((0, 1), weight=1, uniform="houses")
        sensors.rowconfigure(0, weight=1)
        self.sensor_trees, self.channel_rows = {}, {"A": {}, "B": {}}
        self.truth_vars, self.idle_vars = {}, {}
        for column, side in enumerate(("A", "B")):
            box = ttk.LabelFrame(sensors, text=f"House {side} · sensor readings", padding=5)
            box.grid(row=0, column=column, sticky="nsew", padx=(0, 6) if column == 0 else (6, 0))
            box.columnconfigure(0, weight=1)
            box.rowconfigure(0, weight=1)
            table, tree = _table(box, (("sensor", "Sensor", 125), ("category", "Categories", 160),
                                       ("unit", "Unit", 55), ("value", "Value", 70),
                                       ("observed", "Observed", 65), ("device", "Linked object", 110),
                                       ("on", "On", 50)), height=4)
            table.grid(row=0, column=0, sticky="nsew")
            self.sensor_trees[side] = tree
            tree.tag_configure("generated_power", foreground="#6b7280")
            tree.tag_configure("generated_temperature", foreground="#6b7280")
            tree.bind("<Button-1>", lambda event, s=side: owner._safe(lambda: self._click_sensor_control(s, event)))
            tree.bind("<space>", lambda _event, s=side: owner._safe(lambda: self._toggle_selected_appliance(s)))
            tree.bind("<Double-Button-1>", lambda event, s=side: owner._safe(lambda: self._edit_value(s, event)))
            tree.bind("<Configure>", lambda _event: self._commit_cell_edit())
            for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                tree.bind(sequence, lambda _event: None if self._commit_cell_edit() else "break")
            truth = ttk.Frame(box)
            truth.grid(row=1, column=0, sticky="ew", pady=(4, 0))
            truth.columnconfigure(1, weight=1)
            self.truth_vars[side] = tk.StringVar(master=frame)
            self.idle_vars[side] = tk.BooleanVar(master=frame, value=False)
            ttk.Label(truth, text="True labels").grid(row=0, column=0)
            ttk.Entry(truth, textvariable=self.truth_vars[side], width=14).grid(row=0, column=1, sticky="ew", padx=4)
            ttk.Checkbutton(truth, text="No activity", variable=self.idle_vars[side]).grid(row=0, column=2)
        controls = ttk.Frame(frame)
        controls.grid(row=4, column=0, sticky="ew", pady=5)
        timing = ttk.Frame(controls)
        timing.pack(fill="x")
        actions = ttk.Frame(controls)
        actions.pack(fill="x", pady=(3, 0))
        self.start_hour = tk.StringVar(master=frame, value="00:00")
        ttk.Label(timing, text="Start time (HH:MM)").pack(side="left")
        ttk.Entry(timing, textvariable=self.start_hour, width=6).pack(side="left", padx=(4, 12))
        self.step_seconds = tk.StringVar(master=frame, value="30")
        ttk.Label(timing, text="Step (simulated seconds)").pack(side="left")
        ttk.Entry(timing, textvariable=self.step_seconds, width=7).pack(side="left", padx=4)
        ttk.Button(actions, text="Sample / advance both houses", command=lambda: owner._safe(self.advance)).pack(side="left")
        ttk.Button(actions, text="Reset probe", command=lambda: owner._safe(self.reset)).pack(side="left", padx=6)
        ttk.Button(actions, text="Save probe…", command=lambda: owner._safe(self.save)).pack(side="left")
        self.clock = tk.StringVar(master=frame, value="No samples")
        ttk.Label(timing, textvariable=self.clock).pack(side="right")
        results = ttk.Notebook(frame)
        results.grid(row=5, column=0, sticky="nsew")
        labels_tab, totals_tab, metrics_tab, model_tab, inputs_tab = (ttk.Frame(results, padding=4) for _ in range(5))
        for tab, title in ((labels_tab, "Predicted labels"), (totals_tab, "Overall metrics"),
                           (metrics_tab, "Activity metrics"), (model_tab, "Model"), (inputs_tab, "Inputs")):
            results.add(tab, text=title)
            tab.columnconfigure(0, weight=1)
            tab.rowconfigure(0, weight=1)
        box, self.predictions = _table(labels_tab, (
            ("house", "House", 55), ("algorithm", "Algorithm", 130), ("label", "Activity", 140),
            ("decision", "Decision", 100), ("score", "Model score*", 100),
            ("certainty", "Certainty*", 100), ("truth", "True label", 100)), height=5)
        box.grid(row=0, column=0, sticky="nsew")
        self.label_note = ttk.Label(labels_tab, text="* Uncalibrated model scores before explicit time limits, not measured accuracy. Blank labels mean unknown; No activity supplies explicit negatives.",
                                    wraplength=990)
        self.label_note.grid(row=1, column=0, sticky="ew")
        box, self.totals = _table(totals_tab, (
            ("house", "House", 55), ("algorithm", "Algorithm", 140), ("n", "Labelled samples", 110),
            ("exact", "Exact-set accuracy", 125), ("micro", "Micro F1", 90), ("macro", "Macro F1", 90),
            ("coverage", "All-decided coverage", 140)), height=4)
        box.grid(row=0, column=0, sticky="nsew")
        box, self.metrics_tree = _table(metrics_tab, (
            ("house", "House", 50), ("algorithm", "Algorithm", 130), ("label", "Activity", 120),
            ("precision", "Precision", 75), ("recall", "Recall", 75), ("f1", "F1", 70),
            ("coverage", "Coverage", 75), ("support", "Support", 65), ("tp", "TP", 45),
            ("fp", "FP", 45), ("fn", "FN", 45)), height=3)
        box.grid(row=0, column=0, sticky="nsew")
        self.parameters = tk.Text(model_tab, height=5, wrap="word", state="disabled")
        self.parameters.grid(row=0, column=0, sticky="nsew")
        params_scroll = ttk.Scrollbar(model_tab, command=self.parameters.yview)
        params_scroll.grid(row=0, column=1, sticky="ns")
        self.parameters.configure(yscrollcommand=params_scroll.set)
        box, self.inputs = _table(inputs_tab, (("feature", "Frozen model input", 650),
                                               ("a", "House A", 130), ("b", "House B", 130)), height=4)
        box.grid(row=0, column=0, sticky="nsew")
        frame.bind("<Configure>", self._wrap)
        owner.window.bind("<Button-1>", self._click_outside_editor, add="+")

    def _wrap(self, event):
        for label in (self.intro, self.summary_label, self.label_note):
            label.configure(wraplength=max(250, event.width - 20))

    def refresh(self, sessions, models, model_names, *, preferred_model_id=None):
        old_model = self.model_choices.get(self.model.get())
        self.model_choices = {model_names[m["model_id"]]: m["model_id"] for m in models}
        self.model_combo.configure(values=list(self.model_choices))
        preferred = old_model or preferred_model_id
        self.model.set(next((name for name, identifier in self.model_choices.items() if identifier == preferred),
                            next(iter(self.model_choices), "")))
        self.house_choices = {}
        for session in sorted(sessions, key=lambda s: (str(s.get("created_at") or ""), s["session_id"])):
            if session.get("frame_count", len(session.get("frames", []))):
                self.house_choices[f"Recorded scene: {session['house_label']} [{session['house_id'][:8]}]"] = ("session", session)
        root = Path(__file__).resolve().parents[2]
        paths = set((root / "houses").glob("*.csv")) | set((root / "examples" / "learned_har").glob("*.csv")) | self._added_paths
        current = getattr(self.owner.ctx, "current_file", None)
        if current and Path(current).is_file():
            paths.add(Path(current).resolve())
        for path in sorted(paths):
            self.house_choices[f"CSV: {path}"] = ("csv", path)
        source_id = next((m.get("source_house_id") for m in models if m["model_id"] == self.model_choices.get(self.model.get())), None)
        default_a = next((choice for choice, (kind, value) in self.house_choices.items()
                          if kind == "session" and value["house_id"] == source_id), next(iter(self.house_choices), ""))
        for side, combo in self.house_combos.items():
            combo.configure(values=list(self.house_choices))
            if self.house_variables[side].get() not in self.house_choices:
                self.house_variables[side].set(default_a if side == "A" else next(
                    (choice for choice in self.house_choices if choice != self.house_variables["A"].get()), ""))

    def browse(self, side):
        from app.io.safe_dialog import ask_open_file

        path = ask_open_file(title=f"Choose house {side} (probe only)", filetypes=[("House scenario", "*.csv")])
        if path:
            path = Path(path).resolve()
            self._added_paths.add(path)
            choice = f"CSV: {path}"
            self.house_choices[choice] = ("csv", path)
            for combo in self.house_combos.values():
                combo.configure(values=list(self.house_choices))
            self.house_variables[side].set(choice)

    def _choices(self):
        return (self.model_choices.get(self.model.get()), *(self.house_variables[s].get() for s in ("A", "B")))

    def start_comparison(self):
        if not self._commit_cell_edit():
            return
        model_id, a, b = choices = self._choices()
        if not model_id or a not in self.house_choices or b not in self.house_choices:
            raise ValueError("Choose a saved model and a scene for each house.")
        sources = [self.house_choices[key] for key in (a, b)]
        start_clock = clock_seconds(self.start_hour.get().strip())
        catalogue = deepcopy(self.owner.catalogue)
        storage = self.owner.storage
        retained = {}
        if self.probe is not None and self._active_choices is not None:
            for index, side in enumerate(("A", "B"), 1):
                if choices[index] == self._active_choices[index]:
                    retained[side] = {"house_id": self.probe.houses[side]["house_id"],
                                      "readings": dict(self.probe.readings[side]),
                                      "channels": {(row["sensor"], row["key"]): row for row in self.probe.channels[side]},
                                      "power_states": deepcopy(self.probe.power_states[side]),
                                      "power_observed": dict(self.probe.power_observed[side]),
                                      "temperature_observed": dict(self.probe.temperature_observed[side]),
                                      "labels": self.truth_vars[side].get(), "idle": self.idle_vars[side].get()}

        def job():
            model = storage.load_model(model_id)
            houses = [house_from_csv(value, catalogue) if kind == "csv" else
                      house_from_session(value if "frames" in value else storage.load_session(value["session_id"]))
                      for kind, value in sources]
            return TwoHouseProbe(model, *houses, simulate_power=True, start_clock_seconds=start_clock)

        def success(probe):
            self.probe, self._active_choices = probe, choices
            for side, rows in probe.channels.items():
                previous = retained.get(side)
                if previous is not None and previous["house_id"] == probe.houses[side]["house_id"]:
                    for row in rows:
                        key = row["sensor"], row["key"]
                        old_row = previous["channels"].get(key)
                        if old_row is not None and all(row[field] == old_row[field] for field in
                                                      ("type", "categories", "unit", "linked_device")):
                            temperature = self._temperature_row(side, row)
                            if row["key"] == "consumption" or temperature:
                                device = (probe.temperature_links[side].get(row["sensor"]) if temperature
                                          else row["linked_device"])
                                if device in probe.power_states[side] and device in previous["power_states"]:
                                    probe.set_device_on(side, device, previous["power_states"][device]["on"])
                                if temperature:
                                    probe.set_temperature_observed(side, row["sensor"], previous["temperature_observed"][row["sensor"]])
                                elif device in probe.power_states[side] and device in previous["power_states"]:
                                    probe.set_power_observed(side, row["sensor"], previous["power_observed"][row["sensor"]])
                            else:
                                # Membership preserves both a valid zero and an explicitly missing reading.
                                probe.set_reading(side, *key, previous["readings"][key])
                    self.truth_vars[side].set(previous["labels"])
                    self.idle_vars[side].set(previous["idle"])
                else:
                    self.truth_vars[side].set("")
                    self.idle_vars[side].set(False)
                self.sensor_trees[side].delete(*self.sensor_trees[side].get_children())
                self.channel_rows[side].clear()
                for number, row in enumerate(rows):
                    iid = str(number)
                    self.channel_rows[side][iid] = row
                    self.sensor_trees[side].insert("", "end", iid=iid, values=self._reading_display(side, row),
                                                   tags=(("generated_temperature",) if self._temperature_row(side, row)
                                                         else ("generated_power",) if row["key"] == "consumption" else ()))
                if rows:
                    self.sensor_trees[side].selection_set("0")
            identity = "A matches source identity" if probe.houses["A"]["house_id"] == probe.model["source_house_id"] else \
                "A differs from source identity (not a source hold-out)"
            self.summary.set(f"Loaded {probe.model.get('display_name', model_id)} · {identity}. "
                             f"A: {probe.houses['A']['house_label']} · B: {probe.houses['B']['house_label']}")
            self._render()
            self.owner.status.set("Comparison loaded. Switches and compatible sensor inputs of unchanged houses are retained; "
                                  "time, power profiles and scores restart. Click On to switch an appliance, then sample both houses.")
        self.owner._run_worker(job, success)

    def _require_probe(self):
        if self.probe is None:
            raise ValueError("Load the comparison first.")
        if self._active_choices != self._choices():
            raise ValueError("House/model selection changed. Load comparison to start a new isolated sequence; save the previous probe first if needed.")
        if self.owner._busy:
            raise ValueError("Wait for the current experiment to finish.")

    def _temperature_row(self, side, row):
        return row["key"] == "state" and self.probe.temperature_simulated(side, row["sensor"])

    def _reading_display(self, side, row):
        value = self.probe.readings[side][row["sensor"], row["key"]]
        power = row["key"] == "consumption" and self.probe.simulate_power
        temperature = self._temperature_row(side, row)
        device = (self.probe.temperature_links[side].get(row["sensor"]) if temperature else
                  self.probe.power_links[side].get(row["sensor"]) if power else None)
        on = ("☑" if self.probe.power_states[side][device]["on"] else "☐") if device is not None else "—" if power or temperature else ""
        return (row["sensor"], ", ".join(row["categories"]) or "Unclassified", row["unit"],
                "—" if value is None else f"{value:g}", "No" if value is None else "Yes", row["linked_device"], on)

    def _sensor_cell(self, side, event):
        tree = self.sensor_trees[side]
        iid, column = tree.identify_row(event.y), tree.identify_column(event.x)
        if not iid or tree.identify_region(event.x, event.y) != "cell" or column == "#0":
            return None, None
        return iid, tree["columns"][int(column[1:]) - 1]

    def _refresh_power_rows(self):
        for side, rows in self.channel_rows.items():
            for iid, row in rows.items():
                if row["key"] == "consumption" or self._temperature_row(side, row):
                    self.sensor_trees[side].item(iid, values=self._reading_display(side, row))

    def _click_sensor_control(self, side, event):
        iid, column = self._sensor_cell(side, event)
        if iid is None or column not in ("on", "observed"):
            return
        row = self.channel_rows[side][iid]
        temperature = self._temperature_row(side, row)
        if row["key"] != "consumption" and not temperature:
            return
        if not self._commit_cell_edit():
            return "break"
        self._require_probe()
        self.sensor_trees[side].selection_set(iid)
        self.sensor_trees[side].focus(iid)
        if column == "on":
            self._toggle_appliance(side, row)
        else:
            if temperature:
                self.probe.set_temperature_observed(side, row["sensor"], not self.probe.temperature_observed[side][row["sensor"]])
            else:
                self.probe.set_power_observed(side, row["sensor"], not self.probe.power_observed[side][row["sensor"]])
            self._refresh_power_rows()
            self.owner.status.set("Sensor availability updated. A missing reading is separate from an appliance being off.")
        return "break"

    def _toggle_appliance(self, side, row):
        temperature = self._temperature_row(side, row)
        device = (self.probe.temperature_links[side].get(row["sensor"]) if temperature
                  else self.probe.power_links[side].get(row["sensor"]))
        if device is None:
            raise ValueError("This sensor has no linked electrical appliance to switch.")
        self.probe.set_device_on(side, device, not self.probe.power_states[side][device]["on"])
        self._refresh_power_rows()
        self.owner.status.set("Appliance switch updated. Sample / advance updates consumption and temperature; true labels remain separate.")

    def _toggle_selected_appliance(self, side):
        selected = self.sensor_trees[side].selection()
        if selected and (self.channel_rows[side][selected[0]]["key"] == "consumption" or
                         self._temperature_row(side, self.channel_rows[side][selected[0]])):
            if self._commit_cell_edit():
                self._require_probe()
                self._toggle_appliance(side, self.channel_rows[side][selected[0]])
            return "break"

    def _edit_value(self, side, event):
        tree = self.sensor_trees[side]
        iid, column = self._sensor_cell(side, event)
        if iid is None or column != "value":
            return
        if not self._commit_cell_edit():
            return "break"
        self._require_probe()
        if self._temperature_row(side, self.channel_rows[side][iid]):
            self.owner.status.set("Temperature is read-only and follows simulated heating/cooling. Use On for its linked appliance.")
            return "break"
        if self.channel_rows[side][iid]["key"] == "consumption" and self.probe.simulate_power:
            self.owner.status.set("Power is read-only and follows the appliance profile. Click its On checkbox to switch it.")
            return "break"
        box = tree.bbox(iid, "value")
        if not box:
            return
        row = self.channel_rows[side][iid]
        value = self.probe.readings[side][row["sensor"], row["key"]]
        entry = ttk.Entry(tree)
        self._cell_editor, self._cell_target = entry, (self.probe, side, iid, row)
        entry.insert(0, "" if value is None else str(value))
        entry.place(x=box[0], y=box[1], width=box[2], height=box[3])
        entry.selection_range(0, "end")
        entry.focus_set()
        entry.bind("<Return>", self._confirm_cell_edit)
        entry.bind("<KP_Enter>", self._confirm_cell_edit)
        entry.bind("<Escape>", self._cancel_cell_edit)
        entry.bind("<FocusOut>", lambda event: self._commit_cell_edit() if self._cell_editor is event.widget else None)
        return "break"

    def _confirm_cell_edit(self, _event):
        self._commit_cell_edit()
        return "break"

    def _cancel_cell_edit(self, _event=None):
        entry, self._cell_editor = self._cell_editor, None
        self._cell_target = None
        if entry is not None:
            entry.destroy()
        return "break"

    def _click_outside_editor(self, event):
        if self._cell_editor is not None and event.widget is not self._cell_editor:
            self._commit_cell_edit()

    def _commit_cell_edit(self):
        entry = self._cell_editor
        if entry is None:
            return True
        probe, side, iid, row = self._cell_target
        try:
            text = entry.get().strip()
            value = float(text) if text else None
            if value is not None and row["unit"].strip().casefold() in {"binary", "boolean", "bool"}:
                if not math.isfinite(value):
                    raise ValueError("A binary reading must be finite.")
                value = float(value != 0)
            probe.set_reading(side, row["sensor"], row["key"], value)
        except ValueError:
            entry.state(["invalid"])
            self.owner.status.set("Enter a finite numeric value, or leave the cell empty for a missing reading. Esc cancels the edit.")
            entry.focus_set()
            return False
        self._cancel_cell_edit()
        self.sensor_trees[side].item(iid, values=self._reading_display(side, row))
        self.owner.status.set(f"House {side} reading updated. Sample / advance to observe the prediction.")
        return True

    def advance(self):
        from app.ui.learned_har import parse_labels

        if not self._commit_cell_edit():
            return
        self._require_probe()
        if self.probe.start_clock_seconds != clock_seconds(self.start_hour.get().strip()):
            raise ValueError("Start time changed. Reset probe or load the comparison to apply it.")
        labels = {}
        for side in ("A", "B"):
            truth = parse_labels(self.truth_vars[side].get())
            if truth and self.idle_vars[side].get():
                raise ValueError(f"House {side}: clear labels when choosing No activity.")
            labels[side] = truth if truth or self.idle_vars[side].get() else None
        try:
            seconds = float(self.step_seconds.get())
        except ValueError:
            raise ValueError("Enter a positive step in simulated seconds.") from None
        self.probe.step(seconds, labels=labels)
        self._refresh_power_rows()
        self._render()
        self.owner.status.set("Synthetic sample added. Metrics use only labelled samples; no model was retrained.")

    def reset(self):
        if not self._commit_cell_edit():
            return
        self._require_probe()
        self.probe.start_clock_seconds = clock_seconds(self.start_hour.get().strip())
        self.probe.reset()
        self._refresh_power_rows()
        self._render()
        self.owner.status.set("Both histories and scores reset. Switches and other readings are retained; power profiles restart.")

    def _render(self):
        probe = self.probe
        for tree in (self.predictions, self.totals, self.metrics_tree, self.inputs):
            tree.delete(*tree.get_children())
        self.clock.set("No samples" if probe.time_seconds is None else
                       f"t = {probe.time_seconds:g} s · {len(probe.frames['A'])} samples")
        if probe.time_seconds is not None and probe.start_clock_seconds is not None:
            current = int((probe.start_clock_seconds + probe.time_seconds) % DAY_SECONDS)
            self.clock.set(f"{current // 3600:02d}:{current % 3600 // 60:02d} · " + self.clock.get())
        for side, algorithms in probe.metrics().items():
            for algorithm, scores in algorithms.items():
                name, count = ALGORITHM_NAMES.get(algorithm, algorithm), scores["labelled_samples"]
                self.totals.insert("", "end", values=(side, name, count, *(_percent(scores[key]) for key in
                                    ("exact_match_accuracy", "micro_f1", "macro_f1", "coverage"))))
                last = probe.records[side][algorithm][-1] if probe.records[side][algorithm] else None
                for label in scores["per_activity"]:
                    activity = scores["per_activity"][label]
                    self.metrics_tree.insert("", "end", values=(side, name, label,
                        *(_percent(activity[key] if count else None) for key in ("precision", "recall", "f1")),
                        _percent(scores["per_activity_coverage"].get(label)), activity["support"],
                        activity["tp"], activity["fp"], activity["fn"]))
                    if last is not None:
                        known = label in probe.model["labels"]
                        uncertain = label in last.get("uncertain_activities", probe.model["labels"] if last["abstained"] else [])
                        excluded = label in last.get("time_excluded_activities", [])
                        decision = "Unsupported" if not known else "Outside allowed time" if excluded else "Uncertain" if uncertain else \
                            "Detected" if label in last["activities"] else "Not detected"
                        truth = "Unknown" if last["expected"] is None else "Yes" if label in last["expected"] else "No"
                        self.predictions.insert("", "end", values=(side, name, label, decision,
                            _percent(last.get("probabilities", {}).get(label)),
                            _percent(last.get("activity_confidences", {}).get(label, last.get("confidence") if known else None)), truth))
        parameters = {"model": probe.model.get("display_name", probe.model["model_id"]),
                      "model_id": probe.model["model_id"], "source_house_id": probe.model["source_house_id"],
                      "window_seconds": probe.model["window_seconds"], "seed": probe.model["seed"],
                      "feature_schema_version": probe.model.get("feature_schema_version", 1),
                      "time_context": probe.model.get("time_context"),
                      "input_diagnostics": probe.model.get("input_diagnostics"),
                      "training_provenance": probe.model.get("training_provenance", []),
                      "activities": probe.model["labels"],
                      "algorithms": {name: {"hyperparameters": child.get("hyperparameters", {}),
                                            "sklearn_version": child.get("sklearn_version"),
                                            "decisions": {label: {key: detector.get(key) for key in ("threshold", "minimum_certainty")}
                                                          for label, detector in child.get("classifiers", {}).items()}}
                                     for name, child in probe.models.items()},
                      "template_origins": {side: house["origin"] for side, house in probe.houses.items()}}
        self.parameters.configure(state="normal")
        self.parameters.delete("1.0", "end")
        self.parameters.insert("1.0", "SYNTHETIC PROBE. Recorded-template provenance does not change edited readings into real data.\n" +
                               json.dumps(parameters, ensure_ascii=False, indent=2))
        self.parameters.configure(state="disabled")
        for index, feature in enumerate(probe.model["feature_names"]):
            self.inputs.insert("", "end", values=(feature, *(f"{probe.vectors[side][index]:.7g}" if side in probe.vectors else "—"
                                                             for side in ("A", "B"))))

    def save(self):
        from app.io.safe_dialog import ask_save_file

        if not self._commit_cell_edit():
            return
        if not self.probe or not self.probe.frames["A"]:
            raise ValueError("Sample the probe before saving it.")
        path = ask_save_file(title="Save synthetic two-house probe", initialdir=str(self.owner.storage.DATA_DIR / "reports"),
                             initialfile=f"probe_{self.probe.probe_id}.json", defaultextension=".json",
                             filetypes=[("Probe report", "*.json")])
        if path:
            self.owner.storage.atomic_json(path, self.probe.report())
            self.owner.status.set(f"Synthetic probe saved: {path}. This is separate from training recordings and held-out evaluations.")


class HouseComparisonWindow:
    """Own the probe's data loading and callbacks independently of HAR training."""

    def __init__(self, ctx, *, sessions=None, models=None):
        from har import catalogue, storage

        self.ctx, self.storage = ctx, storage
        self.catalogue = catalogue.load_catalogue()
        self._jobs = queue.Queue()
        self._busy, self._closed = False, False
        self._success_callback = None
        self._poll_job = None
        self.window = tk.Toplevel(ctx.window)
        self.window.title("Compare houses")
        self.window.geometry("1120x780")
        self.window.minsize(900, 650)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(0, weight=1)
        frame = ttk.Frame(self.window, padding=10)
        frame.grid(row=0, column=0, sticky="nsew")
        self.status = tk.StringVar(master=self.window, value="Loading saved houses and models…")
        status_label = ttk.Label(self.window, textvariable=self.status, wraplength=1050, padding=10)
        status_label.grid(row=1, column=0, sticky="ew")
        status_label.bind("<Configure>", lambda event: status_label.configure(wraplength=max(250, event.width - 20)))
        self.panel = HouseComparisonPanel(self, frame)
        apply_theme_tree(self.window, "light")
        self._poll_job = self.window.after(100, self._poll)
        self.refresh_data(sessions=sessions, models=models)

    def _safe(self, callback):
        try:
            return callback()
        except Exception as error:
            self.status.set(str(error))
            return None

    def refresh_data(self, *, sessions=None, models=None):
        from app.ui.learned_har import model_display_names

        storage = self.storage
        preferred_id = (getattr(self.ctx, "har_config", None) or {}).get("model_id")

        def job():
            # Names and scene identities need summaries only. Load comparison
            # reads and fully validates the selected files in its own worker.
            saved_sessions = storage.list_session_metadata() if sessions is None else sessions
            saved_models = storage.list_model_metadata() if models is None else models
            return saved_sessions, saved_models, model_display_names(saved_models, saved_sessions)

        def success(result):
            saved_sessions, saved_models, names = result
            self.panel.refresh(saved_sessions, saved_models, names, preferred_model_id=preferred_id)
            self.status.set("Choose house A, house B and a saved model, then Load comparison. Sensor edits create a synthetic probe.")

        self._run_worker(job, success)

    def _run_worker(self, job, success):
        if self._closed:
            return
        if self._busy:
            raise ValueError("Wait for the current comparison operation to finish.")
        self._busy = True
        self._success_callback = success
        self.status.set("Loading comparison data…")
        # Collect discarded Tk objects on their owning thread before allocating in a worker.
        gc.collect()
        results = self._jobs

        def work():
            try:
                results.put((job(), None))
            except Exception as error:
                results.put((None, str(error)))

        threading.Thread(target=work, name="har-house-comparison", daemon=True).start()

    def _poll(self):
        if self._closed:
            return
        try:
            result, error = self._jobs.get_nowait()
        except queue.Empty:
            pass
        else:
            self._busy = False
            success, self._success_callback = self._success_callback, None
            if error:
                self.status.set(error)
            elif success is not None:
                self._safe(lambda: success(result))
        if not self._closed:
            self._poll_job = self.window.after(100, self._poll)

    def close(self):
        if self._closed:
            return
        self.panel._cancel_cell_edit()
        self._closed = True
        self._success_callback = None
        if self._poll_job is not None:
            self.window.after_cancel(self._poll_job)
        if getattr(self.ctx, "_house_comparison_window", None) is self:
            self.ctx._house_comparison_window = None
        self.window.destroy()


def open_house_comparison(ctx, *, sessions=None, models=None):
    existing = getattr(ctx, "_house_comparison_window", None)
    if existing is not None and existing.window.winfo_exists():
        existing.window.deiconify()
        existing.window.lift()
        return existing
    result = HouseComparisonWindow(ctx, sessions=sessions, models=models)
    ctx._house_comparison_window = result
    return result
