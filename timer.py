import tkinter as tk
from datetime import datetime, timedelta


class TimerApp:
    def __init__(
        self,
        parent,
        start_callback=None,
        stop_callback=None,
        pause_callback=None,
        reset_callback=None,
        start_time_mode="computer",
        start_date=None,
    ):
        self.start_callback = start_callback
        self.stop_callback = stop_callback
        self.pause_callback = pause_callback
        self.reset_callback = reset_callback
        self.start_time_mode = (
            "midnight" if start_time_mode == "midnight" else "computer"
        )

        self.on_advance_step = None
        self.on_advance_complete = None
        self._advance_reset_job = None
        self._advance_reset_token = None
        self._advance_batch_job = None
        self._advance_batch_token = None
        self._timer_update_job = None
        self._closed = False

        self.timer_frame = tk.Frame(parent, width=400, height=500, bg="lightgrey", bd=2, relief="sunken")
        self.timer_frame.pack(side="right", fill="both", padx=6, pady=4, expand=True)

        self.is_running = False
        self.start_time = None
        self.elapsed_time = timedelta()
        self.simulated_start_time = None
        self.advanced = False
        self.current_date = self._valid_date(start_date) or datetime.today().strftime("%Y-%m-%d")
        self.advance_remaining = 0  # Track remaining seconds to advance
        self.advance_speed = 1
        self.last_update = None
        initial_start_hour = self._initial_start_hour()

        self.timer_frame.columnconfigure((0, 1), weight=1, uniform="timer")

        self.label = tk.Label(
            self.timer_frame,
            text=f"Time: {initial_start_hour} \n Date: {self.current_date}",
            font=("Helvetica", 16),
            bg="lightgrey",
        )
        self.label.grid(row=0, column=0, columnspan=2, pady=(10, 6), padx=5, sticky="ew")

        # Start time and simulated start date share one row, so the timer keeps
        # its height; the date sets the weekday used by the person's routine.
        start_frame = tk.Frame(self.timer_frame, bg="lightgrey")
        start_frame.grid(row=1, column=0, columnspan=2, pady=4, padx=12, sticky="ew")
        start_frame.columnconfigure((1, 3), weight=1)
        self.start_hour_label = tk.Label(
            start_frame,
            text="Start (HH:MM):",
            font=("Helvetica", 11),
            bg="lightgrey",
        )
        self.start_hour_label.grid(row=0, column=0, padx=(0, 4), sticky="e")

        self.start_hour_entry = tk.Entry(start_frame, font=("Helvetica", 12), width=6, justify="center")
        self.start_hour_entry.grid(row=0, column=1, padx=(0, 8), ipady=3, sticky="ew")

        self.start_hour_entry.insert(0, initial_start_hour)

        self.start_date_label = tk.Label(
            start_frame,
            text="Date:",
            font=("Helvetica", 11),
            bg="lightgrey",
        )
        self.start_date_label.grid(row=0, column=2, padx=(0, 4), sticky="e")
        self.start_date_entry = tk.Entry(start_frame, font=("Helvetica", 12), width=10, justify="center")
        self.start_date_entry.grid(row=0, column=3, ipady=3, sticky="ew")
        self.start_date_entry.insert(0, self.current_date)

        # Start/Stop and Reset buttons
        self.start_stop_button = tk.Button(self.timer_frame, text="Start", font=("Helvetica", 12, "bold"), command=self.start_stop)
        self.start_stop_button.grid(row=2, column=0, pady=4, padx=(12, 4), sticky="ew", ipady=4)

        self.reset_button = tk.Button(self.timer_frame, text="Reset", font=("Helvetica", 12), command=self.reset)
        self.reset_button.grid(row=2, column=1, pady=4, padx=(4, 12), sticky="ew", ipady=4)

        # Speed controls
        speed_frame = tk.Frame(self.timer_frame, bg="lightgrey")
        speed_frame.grid(row=3, column=0, columnspan=2, pady=4, padx=12, sticky="ew")
        speed_frame.columnconfigure((0, 1, 2, 3), weight=1)

        tk.Label(speed_frame, text="Speed", font=("Helvetica", 11), bg="lightgrey").grid(row=0, column=0, padx=4)
        self.speed_1x_button = tk.Button(speed_frame, text="1x", font=("Helvetica", 11), command=lambda: self.set_speed(1))
        self.speed_2x_button = tk.Button(speed_frame, text="2x", font=("Helvetica", 11), command=lambda: self.set_speed(2))
        self.speed_5x_button = tk.Button(speed_frame, text="5x", font=("Helvetica", 11), command=lambda: self.set_speed(5))
        self.speed_1x_button.grid(row=0, column=1, padx=4, sticky="ew")
        self.speed_2x_button.grid(row=0, column=2, padx=4, sticky="ew")
        self.speed_5x_button.grid(row=0, column=3, padx=4, sticky="ew")
        self._update_speed_buttons()

        # Advance buttons
        self.advance_button = tk.Button(self.timer_frame, text="Advance 15 min", font=("Helvetica", 11), command=self.advance_time)
        self.advance_button.grid(row=4, column=0, pady=(4, 10), padx=(12, 4), sticky="ew", ipady=4)

        self.advance_hour_button = tk.Button(self.timer_frame, text="Advance 1 hour", font=("Helvetica", 11), command=self.advance_hour)
        self.advance_hour_button.grid(row=4, column=1, pady=(4, 10), padx=(4, 12), sticky="ew", ipady=4)

        self.update_timer()

    def _initial_start_hour(self):
        if getattr(self, "start_time_mode", "midnight") == "midnight":
            return "00:00"
        return datetime.now().strftime("%H:%M")

    @staticmethod
    def _valid_date(value):
        """The date as YYYY-MM-DD, or None when it is missing or invalid."""
        try:
            return datetime.strptime(str(value).strip(), "%Y-%m-%d").strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            return None

    def _entered_start_date(self):
        """The simulated start date; without a date field (older callers) it is today."""
        entry = getattr(self, "start_date_entry", None)
        if entry is None:
            return datetime.today().date()
        return datetime.strptime(entry.get().strip(), "%Y-%m-%d").date()

    def start_stop(self):
        if not self.is_running:
            if self.start_time is None:
                start_hour_str = self.start_hour_entry.get()
                try:
                    start_date = self._entered_start_date()
                except ValueError:
                    print("Invalid date format. Use YYYY-MM-DD.")
                    return
                try:
                    simulated_start_time = datetime.strptime(start_hour_str, "%H:%M").time()
                    self.simulated_start_time = datetime.combine(start_date, simulated_start_time)
                    self.current_date = start_date.strftime("%Y-%m-%d")

                    self.start_time = datetime.now()
                    self.elapsed_time = timedelta()
                    self.is_running = True
                    self.start_stop_button.config(text="Stop")
                    self.last_update = datetime.now()
                    if self.start_callback:
                        self.start_callback()
                except ValueError:
                    print("Invalid time format. Use HH:MM.")
            else:
                self.is_running = True
                self.start_stop_button.config(text="Stop")
                self.last_update = datetime.now()
                if self.start_callback:
                    self.start_callback()
        else:
            self.is_running = False
            self.start_stop_button.config(text="Start")
            self.last_update = None
            callback = self.pause_callback or self.stop_callback
            if callback:
                callback()

    def advance_time(self):
        """Advance the simulated time by 15 simulated minutes with smooth batch processing."""
        jump_seconds = 15  # 1 sec = 1 simulated minute
        self._do_advance_instant(jump_seconds)

    def advance_hour(self):
        """Advance the simulated time by 60 simulated minutes with smooth batch processing."""
        jump_seconds = 60  # 1 sec = 1 simulated minute
        self._do_advance_instant(jump_seconds)

    def set_speed(self, speed):
        self.advance_speed = int(speed)
        self._update_speed_buttons()

    def _update_speed_buttons(self):
        active_bg = "#cfe8cf"
        # Use the timer frame background as the inactive button background so it's portable
        try:
            inactive_bg = self.timer_frame.cget("bg")
        except Exception:
            inactive_bg = "lightgrey"
        self.speed_1x_button.config(bg=active_bg if self.advance_speed == 1 else inactive_bg)
        self.speed_2x_button.config(bg=active_bg if self.advance_speed == 2 else inactive_bg)
        self.speed_5x_button.config(bg=active_bg if self.advance_speed == 5 else inactive_bg)

    def _do_advance_batch(self):
        """Process advance steps with short yields to keep UI responsive."""
        self._cancel_advance_batch()
        self._cancel_advance_reset()
        if not self.is_running or self.simulated_start_time is None:
            self.advance_remaining = 0
            return

        if self.advance_remaining <= 0:
            self.advanced = True
            self._complete_advance()
            return

        step = min(self.advance_speed, self.advance_remaining)
        self.elapsed_time += timedelta(seconds=step)
        self.advance_remaining -= step
        if self.is_running:
            self.last_update = datetime.now()

        if callable(self.on_advance_step):
            self.on_advance_step(step)

        if not self.is_running or self.simulated_start_time is None:
            self.advance_remaining = 0
            return
        
        # Update display
        simulated_time = self.get_simulated_time()
        self.label.config(text=f"Time: {simulated_time} \n Date: {self.current_date}")
        
        # Schedule next step with a short delay to keep UI responsive
        token = object()
        self._advance_batch_token = token

        def next_batch():
            if self._advance_batch_token is not token:
                return
            self._advance_batch_job = None
            self._advance_batch_token = None
            self._do_advance_batch()

        self._advance_batch_job = self.timer_frame.after(10, next_batch)

    def _do_advance_instant(self, jump_seconds):
        """Advance in a single step (skip) to avoid UI lag."""
        if jump_seconds <= 0 or not self.is_running or self.simulated_start_time is None:
            return

        self._cancel_advance_batch()
        self._cancel_advance_reset()
        self.advanced = True
        self.advance_remaining = 0

        remaining = int(jump_seconds)
        step_size = 1
        while remaining > 0 and self.is_running and self.simulated_start_time is not None:
            step = step_size if remaining >= step_size else remaining
            self.elapsed_time += timedelta(seconds=step)
            if self.is_running:
                self.last_update = datetime.now()

            if callable(self.on_advance_step):
                self.on_advance_step(step)

            remaining -= step

        if self.simulated_start_time is None:
            return

        simulated_time = self.get_simulated_time()
        self.label.config(text=f"Time: {simulated_time} \n Date: {self.current_date}")
        self._complete_advance()

    def _cancel_advance_batch(self):
        job = getattr(self, "_advance_batch_job", None)
        self._advance_batch_job = None
        self._advance_batch_token = None
        if job is not None:
            self.timer_frame.after_cancel(job)

    def _cancel_advance_reset(self):
        job = getattr(self, "_advance_reset_job", None)
        self._advance_reset_job = None
        self._advance_reset_token = None
        if job is not None:
            self.timer_frame.after_cancel(job)

    def _complete_advance(self):
        callback = getattr(self, "on_advance_complete", None)
        if callable(callback):
            callback()
        self._cancel_advance_reset()
        token = object()
        self._advance_reset_token = token

        def clear_advance_flag():
            if self._advance_reset_token is not token:
                return
            self._advance_reset_job = None
            self._advance_reset_token = None
            self.reset_flag()

        self._advance_reset_job = self.timer_frame.after(200, clear_advance_flag)

    def reset_flag(self):
        self._cancel_advance_batch()
        self._cancel_advance_reset()
        self.advanced = False
        self.advance_remaining = 0

    def get_simulated_time(self):
        if self.simulated_start_time is None:
            return "00:00"

        total_seconds = self.elapsed_time.total_seconds()
        simulated_minutes = int(total_seconds)  # 1 sec reale = 1 min simulato
        simulated_time = self.simulated_start_time + timedelta(minutes=simulated_minutes)

        if simulated_time.date() != datetime.strptime(self.current_date, "%Y-%m-%d").date():
            self.current_date = simulated_time.date().strftime("%Y-%m-%d")

        return simulated_time.strftime("%H:%M")

    def reset(self):
        had_session = self.start_time is not None or self.simulated_start_time is not None
        self.is_running = False
        callback = self.reset_callback or self.stop_callback
        if had_session and callback:
            try:
                if callback() is False:
                    # A recording that could not be saved keeps its clock and
                    # session so the user can retry without losing examples.
                    self.last_update = None
                    self.start_stop_button.config(text="Start")
                    return
            except Exception:
                pass

        self.start_time = None
        self.elapsed_time = timedelta()
        self.simulated_start_time = None
        self.reset_flag()
        # The entered start date is kept; an invalid entry falls back to today.
        entry = getattr(self, "start_date_entry", None)
        self.current_date = (self._valid_date(entry.get()) if entry is not None else None) \
            or datetime.today().strftime("%Y-%m-%d")
        self.last_update = None

        self.start_hour_entry.delete(0, tk.END)
        initial_start_hour = self._initial_start_hour()
        self.start_hour_entry.insert(0, initial_start_hour)

        self.start_stop_button.config(text="Start")
        self.label.config(
            text=f"Time: {initial_start_hour} \n Date: {self.current_date}"
        )
        try:
            from sensor import reset_llm_runtime_state, reset_temperature_runtime_state
            reset_llm_runtime_state()
            reset_temperature_runtime_state()
        except Exception:
            pass

    def update_timer(self):
        if getattr(self, "_closed", False):
            return
        self._timer_update_job = None
        if self.is_running:
            now = datetime.now()
            if self.last_update is None:
                self.last_update = now
            else:
                delta = now - self.last_update
                self.elapsed_time += delta * self.advance_speed
                self.last_update = now
            simulated_time = self.get_simulated_time()
            self.label.config(text=f"Time: {simulated_time} \n Date: {self.current_date}")

        self._timer_update_job = self.timer_frame.after(100, self.update_timer)

    def close(self):
        """Cancel owned callbacks before destroying an obsolete timer panel."""
        if getattr(self, "_closed", False):
            return
        self._closed = True
        self.is_running = False
        self._cancel_advance_batch()
        self._cancel_advance_reset()
        job = getattr(self, "_timer_update_job", None)
        self._timer_update_job = None
        if job is not None:
            self.timer_frame.after_cancel(job)
        self.timer_frame.destroy()
