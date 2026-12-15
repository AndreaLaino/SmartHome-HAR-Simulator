"""Learned activity recognition, interval logging and simulation polling."""

from datetime import datetime
import logging
from uuid import uuid4

from house_state import HouseState
from log import log_activity_start, log_activity_end, log_end_of_simulation, log_har_comparison


logger = logging.getLogger(__name__)


def _activity_state(house_state: HouseState) -> dict:
    state = house_state.activity_state()
    state.setdefault("activity_sessions", {})
    state.setdefault("current_activities", {})
    state.setdefault("monitor_job", None)
    state.setdefault("monitor_canvas", None)
    state.setdefault("monitor_token", None)
    return state


def _activity_log_state(house_state: HouseState) -> dict:
    state = house_state.activity_log_state()
    state.setdefault("activity_log", [])
    state.setdefault("active_activities", {})
    return state


def process_activities(
    activity_label,
    timer_app_instance,
    sensor_states_store,
    house_state: HouseState,
    runtime_sources: dict,
):
    if not timer_app_instance.is_running:
        return

    from har.runtime import process_frame
    from har.temporal import clock_seconds

    state = _activity_state(house_state)
    log_state = _activity_log_state(house_state)
    now = timer_app_instance.get_simulated_time()
    try:
        result = process_frame(
            sensor_states_store,
            runtime_sources,
            state,
            timer_app_instance.elapsed_time.total_seconds() * 60,
            house_state=house_state,
            clock_seconds=clock_seconds(now),
        )
    except (OSError, ValueError) as error:
        logger.warning("Learned activity recognition unavailable: %s", error)
        result = {
            "activities": [],
            "probabilities": {},
            "confidence": None,
            "status": "error",
            "abstained": True,
            "message": f"Recognition unavailable: {error}",
        }
    state["har_prediction"] = result
    if result.get("comparisons"):
        config = runtime_sources.get("har_config", {})
        recording = house_state.values.get("har_recording")
        try:
            log_har_comparison(house_state, {
                "time_seconds": timer_app_instance.elapsed_time.total_seconds() * 60,
                "timestamp_sim": now, "house_id": config.get("house_id"),
                "simulation_session_id": house_state.values.setdefault("har_simulation_id", uuid4().hex),
                "comparison_model_id": result["comparison_model_id"], "model_ids": result["model_ids"],
                "predictions": result["comparisons"],
                "expected": recording["labels"] if recording else None,
            })
        except (OSError, ValueError) as error:
            logger.warning("Unable to save HAR comparison: %s", error)
    confirmed = result.get("status") == "partial" or (
        result.get("status") == "ready" and not result.get("abstained"))
    detected = result.get("activities", []) if confirmed else []
    _attach_routine_context(result, runtime_sources, timer_app_instance, now, state,
                            detected if confirmed else None)
    update_activity_state(now, detected, state, log_state, log_time=_dated(timer_app_instance, now))
    if activity_label is not None:
        show = getattr(type(activity_label), "show_prediction", None)
        if callable(show):
            show(activity_label, result)
        else:
            activity_label.config(text=_learned_activity_text(result))


def _dated(timer_app_instance, clock):
    """Simulated date and time for the activity log, so logs from different saves can be merged by day."""
    date = getattr(timer_app_instance, "current_date", None)
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except (TypeError, ValueError):
        return clock
    return f"{date} {clock}"


def _attach_routine_context(result, runtime_sources, timer_app_instance, now, state=None, recognized=None):
    """Add the person profile's routine at the simulated weekday and time, and score this session.

    The routine is only compared with the recognized activities; it never changes
    the recognition. recognized is None when the prediction is uncertain.
    """
    profile_id = (runtime_sources.get("har_config") or {}).get("profile_id")
    if not profile_id:
        return
    from datetime import timedelta

    from har.consistency import LiveConsistency, live_context, usual_activities
    from har.profiles import load_report
    from har.temporal import clock_seconds

    report = load_report(profile_id)
    if report is None:
        return
    try:
        weekday = datetime.strptime(timer_app_instance.current_date, "%Y-%m-%d").weekday()
        clock = clock_seconds(now)
    except (AttributeError, TypeError, ValueError):
        return
    result["routine"] = live_context(report, weekday, clock)
    result["routine_recognized"] = None if recognized is None else sorted(recognized)
    start = getattr(timer_app_instance, "simulated_start_time", None)
    elapsed = getattr(timer_app_instance, "elapsed_time", None)
    if state is None or not isinstance(start, datetime) or elapsed is None:
        return
    tolerance = report.get("tolerance_minutes", 0)
    key = (profile_id, tolerance, start)
    session = state.get("routine_session")
    if not session or session["key"] != key:
        # A new person, tolerance or simulation start restarts the session score.
        session = state["routine_session"] = {"key": key, "scorer": LiveConsistency(tolerance)}
    scorer = session["scorer"]
    scorer.observe(int(elapsed.total_seconds()), recognized,
                   lambda minute: usual_activities(report, start + timedelta(minutes=minute)))
    result["routine_session"] = scorer.summary()


def reset_activity_display(activity_label):
    if activity_label is not None:
        reset = getattr(type(activity_label), "reset_prediction", None)
        if callable(reset):
            reset(activity_label)
        else:
            activity_label.config(text="Activity: None")


def _learned_activity_text(result):
    if result.get("comparisons"):
        from har.learning import ALGORITHM_NAMES

        return "\n\n".join(f"{name}:\n{_learned_activity_text(result['comparisons'][algorithm])}"
                            for algorithm, name in ALGORITHM_NAMES.items())
    status = result.get("status")
    if status in {"ready", "partial", "uncertain"} and "activity_confidences" in result:
        confidences = result["activity_confidences"]
        activities = ", ".join(f"{name} ({confidences[name]:.0%})" for name in sorted(result["activities"]))
        text = "Activities (ML, uncalibrated %): " + (activities or ("None" if status == "ready" else "none confirmed"))
        uncertain = result.get("uncertain_activities", [])
        if uncertain:
            text += "\nUncertain: " + ", ".join(f"{name} ({confidences[name]:.0%})" for name in uncertain)
        if result.get("time_context"):
            if result.get("clock_missing"):
                text += "\nSimulated clock unavailable."
            if result.get("time_excluded_activities"):
                text += "\nOutside allowed time: " + ", ".join(result["time_excluded_activities"])
        return text
    if status == "ready" and not result.get("abstained"):
        activities = ", ".join(sorted(result.get("activities", []))) or "None"
        text = "Activities (ML): " + activities
        confidence = result.get("confidence")
        if confidence is not None:
            text += f"\nModel confidence: {confidence:.0%} (uncalibrated)"
        return text
    if status == "no_model":
        return "Activity recognition: no trained model · record labelled examples and train a model"
    if status == "uncertain" or (result.get("abstained") and status != "error"):
        return "Activity recognition: uncertain · " + result.get("message", "no confident prediction")
    return "Activity recognition: " + result.get("message", "model unavailable")


def _cancel_activity_monitor(state):
    job = state.get("monitor_job")
    canvas = state.get("monitor_canvas")
    state["monitor_job"] = None
    state["monitor_canvas"] = None
    state["monitor_token"] = None
    if job is not None and canvas is not None:
        canvas.after_cancel(job)


def monitor_activities(canvas, activity_label, timer_app_instance, sensor_states_store, house_state: HouseState, runtime_sources: dict):
    state = _activity_state(house_state)
    _cancel_activity_monitor(state)
    process_activities(
        activity_label,
        timer_app_instance,
        sensor_states_store,
        house_state,
        runtime_sources,
    )
    if timer_app_instance.is_running and canvas is not None:
        token = object()
        state["monitor_token"] = token

        def poll_activities():
            if house_state.activity_state() is not state or state["monitor_token"] is not token:
                return
            state["monitor_job"] = None
            state["monitor_canvas"] = None
            state["monitor_token"] = None
            monitor_activities(canvas, activity_label, timer_app_instance,
                               sensor_states_store, house_state, runtime_sources)

        state["monitor_canvas"] = canvas
        state["monitor_job"] = canvas.after(1000, poll_activities)


def update_activity_state(current_time, detected_activities, state: dict, log_state: dict, log_time=None):
    current_activities = state["current_activities"]
    activity_sessions = state["activity_sessions"]
    log_time = current_time if log_time is None else log_time

    for activity in sorted(detected_activities):
        if activity not in current_activities:
            current_activities[activity] = current_time
            log_activity_start(activity, log_time, log_state)

    ended = [activity for activity in current_activities if activity not in detected_activities]
    for activity in ended:
        start = current_activities.pop(activity)
        activity_sessions.setdefault(activity, []).append({"start": start, "end": current_time})
        log_activity_end(activity, log_time, log_state)


def close_current_activity(timer_app_instance, activity_label=None, house_state: HouseState | None = None):
    state = _activity_state(house_state) if house_state is not None else {
        "current_activities": {},
        "activity_sessions": {},
    }
    log_state = _activity_log_state(house_state) if house_state is not None else {
        "activity_log": [],
        "active_activities": {},
    }
    _cancel_activity_monitor(state)
    current_activities = state["current_activities"]
    activity_sessions = state["activity_sessions"]

    now = timer_app_instance.get_simulated_time()
    log_time = _dated(timer_app_instance, now)

    for act, start in list(current_activities.items()):
        activity_sessions.setdefault(act, []).append({"start": start, "end": now})
        log_activity_end(act, log_time, log_state)
    current_activities.clear()

    if activity_label:
        reset_activity_display(activity_label)

    log_end_of_simulation(log_time, log_state)
    if house_state is not None:
        _save_activity_log_with_session(house_state, log_state)


def _save_activity_log_with_session(house_state, log_state):
    """Keep the recognized activities next to the simulation's interaction log."""
    if not log_state["activity_log"]:
        return
    from pathlib import Path

    from app.save_paths import get_session_subdir
    from log import _interaction_log_state, save_activity_log

    session_dir = _interaction_log_state(house_state).get("interaction_session_dir")
    if not session_dir or not Path(session_dir).is_dir():
        return
    try:
        save_activity_log(str(get_session_subdir("activities", Path(session_dir)) / "activity_log.csv"), log_state)
    except (OSError, ValueError) as error:
        logger.warning("Unable to save the activity log: %s", error)
