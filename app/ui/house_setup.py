"""Quick choice of the active model and of the person living in the open house."""

import logging
import tkinter as tk
from tkinter import simpledialog, ttk

from app.ui.theme import set_theme_role

logger = logging.getLogger(__name__)
NONE = "None"
POLL_MS = 1000


def _percent(value):
    return "–" if value is None else f"{value:.0%}"


class HouseSetupPanel:
    """Model and person profile of the open house; both are saved with the scenario."""

    def __init__(self, ctx, parent):
        self.ctx = ctx
        self._model_ids, self._profile_ids = {}, {}
        self._shown = None
        self.frame = set_theme_role(tk.LabelFrame(
            parent, text="House setup", bg="lightgrey", fg="black", font=("Helvetica", 11, "bold"),
            padx=10, pady=6, bd=1, relief=tk.GROOVE), "panel")
        self.frame.columnconfigure(1, weight=1)
        for row, text in enumerate(("Model", "Person")):
            set_theme_role(tk.Label(self.frame, text=text, bg="lightgrey", fg="black", font=("Helvetica", 10)),
                           "panel").grid(row=row, column=0, sticky="w", padx=(0, 6), pady=2)
        self.model = tk.StringVar(master=ctx.window, value=NONE)
        self.model_combo = ttk.Combobox(self.frame, textvariable=self.model, state="readonly", width=22,
                                        postcommand=self._fill_models)
        self.model_combo.grid(row=0, column=1, columnspan=3, sticky="ew", pady=2)
        self.model_combo.bind("<<ComboboxSelected>>", lambda _event: self._safe(self.choose_model))
        self.profile = tk.StringVar(master=ctx.window, value=NONE)
        self.profile_combo = ttk.Combobox(self.frame, textvariable=self.profile, state="readonly", width=12,
                                          postcommand=self._fill_profiles)
        self.profile_combo.grid(row=1, column=1, sticky="ew", pady=2)
        self.profile_combo.bind("<<ComboboxSelected>>", lambda _event: self._safe(self.choose_profile))
        ttk.Button(self.frame, text="New…", width=6, command=lambda: self._safe(self.new_profile)).grid(
            row=1, column=2, padx=(4, 0))
        ttk.Button(self.frame, text="Routine…", width=9, command=lambda: self._safe(self.open_routine)).grid(
            row=1, column=3, padx=(4, 0))
        self.status = tk.StringVar(master=ctx.window)
        set_theme_role(tk.Label(self.frame, textvariable=self.status, bg="lightgrey", fg="black",
                                font=("Helvetica", 9), wraplength=360, justify="left", anchor="w"),
                       "panel").grid(row=2, column=0, columnspan=4, sticky="ew", pady=(4, 0))
        self.refresh()
        self._poll_job = ctx.window.after(POLL_MS, self._poll)

    # Current house ------------------------------------------------------------
    def _config(self):
        if not isinstance(getattr(self.ctx, "har_config", None), dict):
            self.ctx.har_config = {}
        return self.ctx.har_config

    def _model_names(self):
        from app.ui.learned_har import model_display_names
        from har import storage

        return model_display_names(storage.list_model_metadata(), storage.list_session_metadata())

    def _fill_models(self):
        names = self._model_names()
        self._model_ids = {name: identifier for identifier, name in names.items()}
        self.model_combo.configure(values=[NONE, *self._model_ids])

    def _fill_profiles(self):
        from har.profiles import list_profiles

        self._profile_ids = {item["name"]: item["profile_id"] for item in list_profiles()}
        self.profile_combo.configure(values=[NONE, *self._profile_ids])

    def _signature(self):
        config = self._config()
        return config.get("house_id"), config.get("model_id"), config.get("profile_id")

    def refresh(self):
        """Show the open house's model and profile, and the profile's consistency."""
        from har.profiles import load_profile, load_report

        config = self._config()
        model_id, profile_id = config.get("model_id"), config.get("profile_id")
        try:
            model_name = self._model_names().get(model_id, "unavailable model") if model_id else NONE
        except (OSError, ValueError, TypeError):
            model_name = "unavailable model"
        self.model.set(model_name)
        lines = []
        if profile_id:
            try:
                profile = load_profile(profile_id)
            except (OSError, ValueError, TypeError):
                self.profile.set("unavailable profile")
                lines.append("The saved person profile cannot be read.")
            else:
                self.profile.set(profile["name"])
                report = load_report(profile_id)
                if report is None:
                    lines.append(f"No days for {profile['name']} yet: use Routine… to generate or import them.")
                else:
                    source = report.get("source", {})
                    lines.append(f"Routine consistency of {profile['name']}: {_percent(report.get('overall'))} "
                                 f"over {source.get('days', 0)} days in {source.get('houses', 0)} house(s)")
        else:
            self.profile.set(NONE)
            lines.append("Choose the person living here to see their routine consistency.")
        self.status.set("\n".join(lines))
        self._shown = (self._signature(), self._report_stamp(profile_id))
        routine = getattr(self.ctx, "_routine_now", None)
        timer = getattr(self.ctx, "timer_app_instance", None)
        if routine is not None and not getattr(timer, "is_running", False):
            # A running simulation updates the routine panel with each prediction.
            routine.reset()

    def _report_stamp(self, profile_id):
        from har.profiles import report_path

        try:
            return report_path(profile_id).stat().st_mtime_ns if profile_id else None
        except (OSError, ValueError, TypeError):
            return None

    def _poll(self):
        # A scene load, another window or a new report can change what is shown.
        try:
            profile_id = self._config().get("profile_id")
            if self._shown != (self._signature(), self._report_stamp(profile_id)):
                self.refresh()
        except tk.TclError:
            return
        self._poll_job = self.ctx.window.after(POLL_MS, self._poll)

    # Choices --------------------------------------------------------------------
    def choose_model(self):
        from app.ui.learned_har import activate_model_in_house

        choice = self.model.get()
        if choice == NONE:
            self._config()["model_id"] = None
            message = "No model active in this house."
        else:
            if choice not in self._model_ids:
                self._fill_models()
            extra = activate_model_in_house(self.ctx, self._model_ids[choice])
            message = f"Model {choice} active in this house."
            if extra:
                message += " Extra categories unused by this model: " + ", ".join(sorted(extra)) + "."
        self.refresh()
        self.status.set(message + " Save the scenario to keep this choice.")

    def choose_profile(self):
        choice = self.profile.get()
        if choice != NONE and choice not in self._profile_ids:
            self._fill_profiles()
        self._config()["profile_id"] = None if choice == NONE else self._profile_ids[choice]
        self.refresh()
        self.status.set(self.status.get() + "\nSave the scenario to keep this choice.")

    def new_profile(self):
        from har.profiles import create_profile

        name = simpledialog.askstring("New person profile", "Name of the person:", parent=self.ctx.window)
        if name is None:
            return
        profile = create_profile(name)
        self._config()["profile_id"] = profile["profile_id"]
        self.refresh()
        self.open_routine()

    def open_routine(self):
        from app.ui.routine_consistency import open_routine_consistency

        open_routine_consistency(self.ctx)

    def _safe(self, callback):
        try:
            callback()
        except (OSError, ValueError, TypeError, KeyError) as error:
            self.refresh()
            self.status.set(str(error))


def build_house_setup(ctx, parent):
    panel = HouseSetupPanel(ctx, parent)
    ctx._house_setup = panel
    return panel


class RoutineNowPanel:
    """Live comparison of the simulation with the usual routine of the house's person.

    It shows the routine expected now and next, the recognized activities and the
    session consistency. It only displays the comparison; recognition never uses it.
    """

    IDLE = "Routine comparison appears while Manual simulation runs."

    def __init__(self, ctx, parent):
        self.ctx = ctx
        self.frame = set_theme_role(tk.LabelFrame(
            parent, text="Routine now", bg="lightgrey", fg="black", font=("Helvetica", 11, "bold"),
            padx=10, pady=6, bd=1, relief=tk.GROOVE), "panel")
        self.text = tk.StringVar(master=ctx.window)
        self.label = set_theme_role(tk.Label(self.frame, textvariable=self.text, bg="lightgrey", fg="black",
                                             font=("Helvetica", 10), wraplength=360, justify="left", anchor="w"),
                                    "panel")
        self.label.pack(fill=tk.X)
        self.frame.bind("<Configure>", self._resize)
        self.reset()

    def _resize(self, event):
        width = max(120, event.width - 24)
        if int(self.label.cget("wraplength")) != width:
            self.label.configure(wraplength=width)

    def _missing_text(self):
        from har.profiles import load_report

        config = getattr(self.ctx, "har_config", None)
        profile_id = config.get("profile_id") if isinstance(config, dict) else None
        if not profile_id:
            return "Choose the person living here in House setup to compare with their routine."
        if load_report(profile_id) is None:
            return "No routine history for this person yet: use Routine… in House setup to add days."
        return self.IDLE

    def show(self, result):
        from har.consistency import format_routine_panel

        text = format_routine_panel(result.get("routine"), result.get("routine_recognized"),
                                    result.get("routine_session")) if result else None
        self.text.set(text or self._missing_text())

    def reset(self):
        try:
            self.text.set(self._missing_text())
        except (OSError, ValueError, TypeError):
            self.text.set(self.IDLE)


def build_routine_now(ctx, parent):
    panel = RoutineNowPanel(ctx, parent)
    ctx._routine_now = panel
    return panel
