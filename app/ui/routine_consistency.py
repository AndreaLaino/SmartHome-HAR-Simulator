"""Weekly routine consistency of a person profile: each weekday is compared with the same weekday."""

from datetime import date, datetime, timedelta
from pathlib import Path
import queue
import re
import threading
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog

from app.io.safe_dialog import ask_open_file, ask_open_files, ask_save_file
from app.ui.theme import apply_theme_tree
from har import profiles, storage
from har.catalogue import load_catalogue
from har.consistency import (
    WEEKDAYS, WEEKLY_KIND, daily_plan_from_file, generate_events, read_activity_events, validate_weekly_plan,
)
from har.routines import validate_plan

ALL_HOUSES = "All houses"
POLICY_CHOICES = (("overwrite", "Overwrite those days"), ("skip", "Keep existing days"),
                  ("add", "Add to existing days"))


def _percent(value):
    return "–" if value is None else f"{value:.0%}"


def ask_merge_policy(parent, profile_name, dates):
    """Ask what happens to dates already in the profile: overwrite, skip or add. None cancels."""
    dialog = tk.Toplevel(parent)
    dialog.title("Days already in the profile")
    dialog.transient(parent)
    dialog.resizable(False, False)
    shown = ", ".join(day.isoformat() for day in dates[:6]) + (f" and {len(dates) - 6} more" if len(dates) > 6 else "")
    ttk.Label(dialog, wraplength=460, padding=12, text=(
        f"{len(dates)} day(s) are already in {profile_name}: {shown}.\n\n"
        "Overwrite replaces those days with the new activities. Keep existing ignores the new activities on "
        "those days. Add keeps both, so the same day may contain overlapping activities.")).pack(fill="x")
    choice = {"value": None}
    buttons = ttk.Frame(dialog, padding=(12, 0, 12, 12))
    buttons.pack(fill="x")

    def choose(value):
        choice["value"] = value
        dialog.destroy()
    for value, text in POLICY_CHOICES:
        ttk.Button(buttons, text=text, command=lambda v=value: choose(v)).pack(side="left", padx=(0, 6))
    ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right")
    dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
    apply_theme_tree(dialog, "light")
    dialog.grab_set()
    dialog.wait_window()
    return choice["value"]


class RoutineConsistencyWindow:
    def __init__(self, ctx):
        self.ctx = ctx
        self.catalogue = load_catalogue()
        self.days = {name: None for name in WEEKDAYS}
        self.rows = []
        self.profile = None
        self._profile_ids = {}
        self._house_filters = {ALL_HOUSES: None}
        self._jobs = queue.Queue()
        self._busy = False
        self._closed = False
        self.window = tk.Toplevel(ctx.window)
        self.window.title("Weekly routine consistency")
        self.window.geometry("1000x860")
        self.window.minsize(840, 680)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(4, weight=1)

        header = ttk.Frame(self.window, padding=10)
        header.grid(row=0, column=0, sticky="ew")
        chooser = ttk.Frame(header)
        chooser.pack(fill="x")
        ttk.Label(chooser, text="Person profile", font="TkHeadingFont").pack(side="left")
        self.profile_name = tk.StringVar(master=ctx.window)
        self.profile_combo = ttk.Combobox(chooser, textvariable=self.profile_name, state="readonly", width=28,
                                          postcommand=self._fill_profiles)
        self.profile_combo.pack(side="left", padx=8)
        self.profile_combo.bind("<<ComboboxSelected>>", lambda _e: self._safe(self.choose_profile))
        ttk.Button(chooser, text="New profile…", command=lambda: self._safe(self.new_profile)).pack(side="left")
        self.house_heading = ttk.Label(header)
        self.house_heading.pack(fill="x", pady=(6, 4))
        ttk.Label(header, wraplength=920, text=(
            "A profile is one person: their weekly routine and the days they lived, in any house. "
            "Each Monday is compared only with the other Mondays, each Tuesday with the other Tuesdays, and so on. "
            "The score shows how regular the routine is; it is not model accuracy.")).pack(fill="x")

        week = ttk.LabelFrame(self.window, text="Weekly routine", padding=8)
        week.grid(row=1, column=0, sticky="ew", padx=10)
        week.columnconfigure(1, weight=1)
        self.day_labels = {}
        for row, name in enumerate(WEEKDAYS):
            ttk.Label(week, text=name, width=11).grid(row=row, column=0, sticky="w")
            label = ttk.Label(week, text="No routine")
            label.grid(row=row, column=1, sticky="w", padx=6)
            self.day_labels[name] = label
            ttk.Button(week, text="Choose…", command=lambda n=name: self._safe(lambda: self.choose_day(n))).grid(
                row=row, column=2, padx=2)
            ttk.Button(week, text="Copy to weekdays" if name == "Monday" else "Clear",
                       command=lambda n=name: self._safe(lambda: self.copy_or_clear(n))).grid(row=row, column=3, padx=2)
        files = ttk.Frame(week)
        files.grid(row=len(WEEKDAYS), column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Button(files, text="Load weekly routine…", command=lambda: self._safe(self.load_weekly)).pack(side="left")
        ttk.Button(files, text="Save weekly routine…", command=lambda: self._safe(self.save_weekly)).pack(
            side="left", padx=6)

        settings = ttk.LabelFrame(self.window, text="Add days in this house", padding=8)
        settings.grid(row=2, column=0, sticky="ew", padx=10, pady=8)
        self.day_count = tk.StringVar(master=ctx.window, value="28")
        self.first_date = tk.StringVar(master=ctx.window)
        self.shift = tk.StringVar(master=ctx.window, value="15")
        self.skip = tk.StringVar(master=ctx.window, value="0")
        self.seed = tk.StringVar(master=ctx.window, value="42")
        for column, (text, variable, width) in enumerate((
                ("Days", self.day_count, 6), ("First date", self.first_date, 11),
                ("Time shift ± min", self.shift, 6), ("Skip chance %", self.skip, 6), ("Seed", self.seed, 8))):
            ttk.Label(settings, text=text).grid(row=0, column=column * 2, sticky="w", padx=(0 if column == 0 else 10, 4))
            ttk.Entry(settings, textvariable=variable, width=width).grid(row=0, column=column * 2 + 1, sticky="w")
        ttk.Label(settings, wraplength=920, text=(
            "Generated days contain the routine's true activities from the first date on; time shift moves each "
            "labelled period by up to the given minutes and skip chance is the probability that a period does not "
            "happen that day, so the score reflects these settings, not a real person. Each weekday needs at least "
            "two days to be compared. Imported logs (activity,start,end CSV with dates, CASAS annotations, or the "
            "activity_log.csv saved with each simulation) are assigned to this house. Logs saved before dates "
            "were added contain only times and cannot be imported.")).grid(
            row=1, column=0, columnspan=10, sticky="w", pady=(6, 0))
        actions = ttk.Frame(settings)
        actions.grid(row=2, column=0, columnspan=10, sticky="w", pady=(6, 0))
        self.buttons = [
            ttk.Button(actions, text="Generate days in this house", command=lambda: self._safe(self.generate)),
            ttk.Button(actions, text="Import activity logs…", command=lambda: self._safe(self.import_logs)),
        ]
        for button in self.buttons:
            button.pack(side="left", padx=(0, 6))

        view = ttk.Frame(self.window, padding=(10, 0))
        view.grid(row=3, column=0, sticky="ew")
        ttk.Label(view, text="Show").pack(side="left")
        self.house_filter = tk.StringVar(master=ctx.window, value=ALL_HOUSES)
        self.filter_combo = ttk.Combobox(view, textvariable=self.house_filter, state="readonly", width=30,
                                         values=[ALL_HOUSES])
        self.filter_combo.pack(side="left", padx=6)
        self.filter_combo.bind("<<ComboboxSelected>>", lambda _e: self._safe(self.show_filtered))
        ttk.Label(view, text="Tolerance ± min").pack(side="left", padx=(12, 4))
        self.tolerance = tk.StringVar(master=ctx.window, value="15")
        ttk.Entry(view, textvariable=self.tolerance, width=6).pack(side="left")
        recompute = ttk.Button(view, text="Recompute", command=lambda: self._safe(self.recompute))
        recompute.pack(side="left", padx=6)
        self.buttons.append(recompute)

        results = ttk.Frame(self.window, padding=(10, 6, 10, 0))
        results.grid(row=4, column=0, sticky="nsew")
        results.columnconfigure(0, weight=1)
        results.rowconfigure(2, weight=1)
        self.overall = ttk.Label(results, font="TkHeadingFont", text="Choose or create a person profile.")
        self.overall.grid(row=0, column=0, sticky="w", pady=(0, 4))
        self.summary = ttk.Treeview(results, columns=("weekday", "days", "consistency"), show="headings", height=7)
        for key, title, width in (("weekday", "Weekday", 160), ("days", "Days compared", 140),
                                  ("consistency", "Consistency", 140)):
            self.summary.heading(key, text=title)
            self.summary.column(key, width=width, minwidth=80)
        self.summary.grid(row=1, column=0, sticky="ew")
        columns = ("weekday", "activity", "present", "start", "shift", "consistency")
        self.detail = ttk.Treeview(results, columns=columns, show="headings")
        for key, title, width in (("weekday", "Weekday", 110), ("activity", "Activity", 200),
                                  ("present", "Present", 90), ("start", "Usual start", 110),
                                  ("shift", "Median start shift", 150), ("consistency", "Consistency", 110)):
            self.detail.heading(key, text=title)
            self.detail.column(key, width=width, minwidth=70)
        self.detail.grid(row=2, column=0, sticky="nsew", pady=(6, 0))
        scroll = ttk.Scrollbar(results, orient="vertical", command=self.detail.yview)
        scroll.grid(row=2, column=1, sticky="ns", pady=(6, 0))
        self.detail.configure(yscrollcommand=scroll.set)
        ttk.Label(results, wraplength=920, text=(
            "The live activity line and House setup use the profile's all-houses report: each recognized activity "
            "is marked usual, occasional or unusual for the simulated weekday and time. The trained model may "
            "already use routine time, so it tends to agree with the usual routine.")).grid(
            row=3, column=0, sticky="w", pady=(6, 0))
        self.status = tk.StringVar(master=ctx.window, value="Choose daily routines, then generate or import days.")
        ttk.Label(self.window, textvariable=self.status, wraplength=920, padding=10).grid(row=5, column=0, sticky="ew")
        self.refresh_house()
        apply_theme_tree(self.window, "light")
        self._poll_job = self.window.after(100, self._poll)

    # House and profile ---------------------------------------------------------
    def _house(self):
        config = storage.validate_house_config(self.ctx.har_config)
        return config["house_id"], config.get("house_label", "House")

    def _fill_profiles(self):
        self._profile_ids = {item["name"]: item["profile_id"] for item in profiles.list_profiles()}
        self.profile_combo.configure(values=list(self._profile_ids))

    def refresh_house(self):
        """Follow the open house and the person living in it."""
        _house_id, label = self._house()
        self.house_heading.configure(text=f"Active house: {label}. New days are added in this house.")
        self._fill_profiles()
        profile_id = self.ctx.har_config.get("profile_id")
        try:
            self._load_profile(profile_id if profile_id in self._profile_ids.values() else None)
        except (OSError, ValueError, TypeError) as error:
            self._load_profile(None)
            self.status.set(f"The person profile of this house cannot be read: {error}")

    def _load_profile(self, profile_id):
        self.profile = profiles.load_profile(profile_id) if profile_id else None
        self.profile_name.set(self.profile["name"] if self.profile else "")
        weekly = (self.profile or {}).get("weekly") or {"days": {}}
        for name in WEEKDAYS:
            plan = weekly["days"].get(name)
            self._set_day(name, validate_plan(plan, self.catalogue) if plan else None)
        settings = (self.profile or {}).get("settings", profiles.DEFAULT_SETTINGS)
        self.day_count.set(str(settings["days"]))
        self.shift.set(str(settings["time_shift_minutes"]))
        self.skip.set(str(round(settings["skip_chance"] * 100)))
        self.seed.set(str(settings["seed"]))
        self.tolerance.set(str(settings["tolerance_minutes"]))
        self.rows = profiles.read_activities(profile_id) if profile_id else []
        self._update_house_filters()
        self.first_date.set(self._next_date().isoformat())
        if self.profile is None:
            self.show_report(None)
        else:
            self.show_report(profiles.load_report(profile_id) if self.house_filter.get() == ALL_HOUSES else None)

    def _next_date(self):
        if self.rows:
            return max(row["start"].date() for row in self.rows) + timedelta(days=1)
        timer = getattr(self.ctx, "timer_app_instance", None)
        try:
            return datetime.strptime(timer.current_date, "%Y-%m-%d").date()
        except (AttributeError, TypeError, ValueError):
            return date.today()

    def _update_house_filters(self):
        self._house_filters = {ALL_HOUSES: None}
        for house_id, label in profiles.houses(self.rows).items():
            self._house_filters[f"{label} [{house_id[:8]}]"] = house_id
        self.filter_combo.configure(values=list(self._house_filters))
        if self.house_filter.get() not in self._house_filters:
            self.house_filter.set(ALL_HOUSES)

    def choose_profile(self):
        profile_id = self._profile_ids.get(self.profile_name.get())
        if not profile_id:
            return
        # The person chosen here lives in the open house, as in House setup.
        self.ctx.har_config["profile_id"] = profile_id
        self.house_filter.set(ALL_HOUSES)
        self._load_profile(profile_id)
        self.status.set(f"{self.profile['name']} lives in this house. Save the scenario to keep this choice.")

    def new_profile(self):
        name = simpledialog.askstring("New person profile", "Name of the person:", parent=self.window)
        if name is None:
            return
        profile = profiles.create_profile(name)
        self._fill_profiles()
        self.profile_name.set(profile["name"])
        self.choose_profile()

    def _require_profile(self):
        if self.profile is None:
            raise ValueError("Choose or create a person profile first.")
        return self.profile

    # Results -------------------------------------------------------------------
    def show_report(self, report):
        self.summary.delete(*self.summary.get_children())
        self.detail.delete(*self.detail.get_children())
        if self.profile is None:
            self.overall.configure(text="Choose or create a person profile.")
            return
        if report is None:
            self.overall.configure(text=f"No days for {self.profile['name']} yet.")
            return
        source = report.get("source", {})
        where = (f"{source.get('houses', 0)} house(s)" if source.get("house_id") is None
                 else self.house_filter.get())
        period = (f" from {source['first_date']} to {source['last_date']}" if source.get("first_date") else "")
        self.overall.configure(text=f"Overall consistency of {self.profile['name']}: {_percent(report.get('overall'))}"
                                    f" · {source.get('days', 0)} days{period} · {where}")
        for row in report.get("weekdays", []):
            days = row["days"] if row["consistency"] is not None else f"{row['days']} (needs 2)"
            self.summary.insert("", "end", values=(row["weekday"], days, _percent(row["consistency"])))
        for row in report.get("activities", []):
            shift = "–" if row["median_start_shift_minutes"] is None else f"{row['median_start_shift_minutes']} min"
            self.detail.insert("", "end", values=(
                row["weekday"], row["activity"], f"{row['present_days']}/{row['days']}", row["usual_start"] or "–",
                shift, _percent(row["consistency"])))

    def show_filtered(self):
        profile = self._require_profile()
        house_id = self._house_filters.get(self.house_filter.get())
        tolerance = self._integer(self.tolerance, "Tolerance")
        if house_id is None:
            self.show_report(profiles.load_report(profile["profile_id"]))
            return
        rows = list(self.rows)
        self._run(lambda: {"report": profiles.compute_report(rows, tolerance_minutes=tolerance, house_id=house_id)},
                  self._show_result, f"Computing consistency in {self.house_filter.get()}…")

    def recompute(self):
        profile = self._require_profile()
        tolerance = self._integer(self.tolerance, "Tolerance")
        if not 0 <= tolerance <= 120:
            raise ValueError("Tolerance must be between 0 and 120 minutes.")
        profile["settings"]["tolerance_minutes"] = tolerance
        profiles.save_profile(profile)
        rows, house_id = list(self.rows), self._house_filters.get(self.house_filter.get())

        def work():
            report = profiles.save_report(profile["profile_id"], profile["name"],
                                          profiles.compute_report(rows, tolerance_minutes=tolerance))
            if house_id is not None:
                report = profiles.compute_report(rows, tolerance_minutes=tolerance, house_id=house_id)
            return {"report": report}
        self._run(work, self._show_result, "Computing consistency…")

    def _show_result(self, result):
        self.show_report(result["report"])
        self.status.set(result.get("message", "Consistency updated."))

    # Weekly routine ---------------------------------------------------------
    def _set_day(self, name, plan):
        self.days[name] = plan
        self.day_labels[name].configure(text=plan["name"] if plan else "No routine")

    def choose_day(self, name):
        path = ask_open_file(title=f"Daily routine for {name}", initialdir=str(storage.DATA_DIR),
                             filetypes=[("Daily routine", "*.json")])
        if path:
            self._set_day(name, validate_plan(daily_plan_from_file(storage.read_json(path)), self.catalogue))

    def copy_or_clear(self, name):
        if name != "Monday":
            self._set_day(name, None)
            return
        if self.days["Monday"] is None:
            raise ValueError("Choose a routine for Monday first.")
        for other in WEEKDAYS[1:5]:
            self._set_day(other, self.days["Monday"])

    def _weekly(self, name="Weekly routine"):
        return {"schema_version": 1, "kind": WEEKLY_KIND, "name": name,
                "days": {day: plan for day, plan in self.days.items() if plan is not None}}

    def load_weekly(self):
        path = ask_open_file(title="Load weekly routine", initialdir=str(storage.DATA_DIR),
                             filetypes=[("Weekly routine", "*.json")])
        if not path:
            return
        weekly = validate_weekly_plan(storage.read_json(path), self.catalogue)
        for name in WEEKDAYS:
            self._set_day(name, weekly["days"].get(name))
        self.status.set(f"Loaded {weekly['name']}.")

    def save_weekly(self):
        weekly = validate_weekly_plan(self._weekly(), self.catalogue)
        path = ask_save_file(title="Save weekly routine", initialdir=str(storage.DATA_DIR),
                             initialfile="weekly_routine.json", defaultextension=".json",
                             filetypes=[("Weekly routine", "*.json")])
        if not path:
            return
        if Path(path).exists() and not messagebox.askyesno("Replace routine", f"Replace {path}?", parent=self.window):
            return
        weekly["name"] = re.sub(r"\.json$", "", Path(path).name, flags=re.IGNORECASE) or weekly["name"]
        storage.atomic_json(path, weekly)
        self.status.set(f"Saved weekly routine to {path}.")

    # Adding days ----------------------------------------------------------------
    def _integer(self, variable, name):
        try:
            return int(variable.get().strip())
        except ValueError:
            raise ValueError(f"{name} must be a whole number.") from None

    def generate(self):
        profile = self._require_profile()
        weekly = validate_weekly_plan(self._weekly(profile["name"]), self.catalogue)
        count, shift = self._integer(self.day_count, "Days"), self._integer(self.shift, "Time shift")
        skip, seed = self._integer(self.skip, "Skip chance"), self._integer(self.seed, "Seed")
        tolerance = self._integer(self.tolerance, "Tolerance")
        if not 0 <= skip <= 100:
            raise ValueError("Skip chance must be between 0 and 100%.")
        try:
            first = datetime.strptime(self.first_date.get().strip(), "%Y-%m-%d").date()
        except ValueError:
            raise ValueError("First date must be written as YYYY-MM-DD.") from None
        house_id, label = self._house()
        events = generate_events(weekly, self.catalogue, start=first, count=count, seed=seed,
                                 shift_minutes=shift, skip_chance=skip / 100)
        if not events:
            raise ValueError("No routine applies to these dates.")
        profile["weekly"] = weekly
        profile["settings"].update(days=count, time_shift_minutes=shift, skip_chance=skip / 100, seed=seed,
                                   tolerance_minutes=tolerance)
        profiles.save_profile(profile)
        self._merge(profiles.rows_from_events(events, house_id, label, "generated"), tolerance,
                    f"Generated {count} days from {first.isoformat()} in {label}")

    def import_logs(self):
        self._require_profile()
        paths = ask_open_files(title="Import activity logs", initialdir=str(Path.cwd()),
                               filetypes=[("Activity log", "*.csv *.txt"), ("All files", "*")])
        if not paths:
            return
        tolerance = self._integer(self.tolerance, "Tolerance")
        house_id, label = self._house()

        def work():
            rows = []
            for path in paths:
                try:
                    events = read_activity_events(path)
                except ValueError as error:
                    raise ValueError(f"{Path(path).name}: {error}") from None
                rows.extend(profiles.rows_from_events(events, house_id, label, "imported"))
            return {"rows": rows}
        names = ", ".join(Path(path).name for path in paths)
        self._run(work, lambda result: self._merge(result["rows"], tolerance, f"Imported {names} in {label}"),
                  f"Reading {names}…")

    def _merge(self, new_rows, tolerance, message):
        profile = self.profile
        conflicts = profiles.conflicting_dates(self.rows, new_rows)
        policy = "add"
        if conflicts:
            policy = ask_merge_policy(self.window, profile["name"], conflicts)
            if policy is None:
                self.status.set("Nothing was added.")
                return
        existing = list(self.rows)

        def work():
            merged, summary = profiles.merge_activities(existing, new_rows, policy)
            profiles.write_activities(profile["profile_id"], merged)
            report = profiles.save_report(profile["profile_id"], profile["name"],
                                          profiles.compute_report(merged, tolerance_minutes=tolerance))
            return {"rows": merged, "report": report, "summary": summary}

        def done(result):
            self.rows = result["rows"]
            self.house_filter.set(ALL_HOUSES)
            self._update_house_filters()
            self.first_date.set(self._next_date().isoformat())
            summary = result["summary"]
            detail = f"{summary['new_days']} new day(s)"
            if summary["conflicting_days"]:
                verb = {"overwrite": "overwritten", "skip": "kept unchanged", "add": "added to"}[summary["policy"]]
                detail += f", {summary['conflicting_days']} existing day(s) {verb}"
            self._show_result({"report": result["report"],
                               "message": f"{message}: {detail}. Saved in profile {profile['name']}."})
        self._run(work, done, "Saving days in the profile…")

    # Background work ------------------------------------------------------------
    def _run(self, work, done, message):
        self._busy = True
        for button in self.buttons:
            button.state(["disabled"])
        self.status.set(message)

        def target():
            try:
                self._jobs.put(("done", done, work()))
            except (OSError, ValueError, TypeError) as error:
                self._jobs.put(("error", None, str(error)))
        threading.Thread(target=target, name="routine-consistency", daemon=True).start()

    def _poll(self):
        if self._closed:
            return
        try:
            while True:
                kind, done, value = self._jobs.get_nowait()
                self._busy = False
                for button in self.buttons:
                    button.state(["!disabled"])
                if kind == "done":
                    try:
                        done(value)
                    except (OSError, ValueError, TypeError) as error:
                        self.status.set(str(error))
                else:
                    self.status.set(value)
        except queue.Empty:
            pass
        self._poll_job = self.window.after(100, self._poll)

    def _safe(self, callback):
        if self._busy:
            self.status.set("Wait for the current computation to finish.")
            return
        try:
            callback()
        except (OSError, ValueError, TypeError) as error:
            self.status.set(str(error))

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.window.after_cancel(self._poll_job)
        if getattr(self.ctx, "_routine_consistency_window", None) is self:
            self.ctx._routine_consistency_window = None
        self.window.destroy()


def open_routine_consistency(ctx):
    existing = getattr(ctx, "_routine_consistency_window", None)
    if existing is not None and existing.window.winfo_exists():
        existing.window.deiconify()
        existing.refresh_house()
        existing.window.lift()
        return existing
    result = RoutineConsistencyWindow(ctx)
    ctx._routine_consistency_window = result
    return result
