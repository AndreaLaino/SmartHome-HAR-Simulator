"""Observed simulated clocks and explicit, user-authored activity time limits."""

import math
import random
import re


DAY_SECONDS = 86400
TIME_SCHEMA_VERSION = 3
CLOCK_FEATURES = ("clock/observed", "clock/sin", "clock/cos", "clock/seconds_since_midnight")
FLEXIBLE_CLOCK_SHIFT_PROBABILITY = .75


class TimeConstraintError(ValueError):
    """Contradictory explicit time limits must remain visible for correction."""


def clock_seconds(value, *, end=False):
    if end and value == "24:00":
        return DAY_SECONDS
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("Use HH:MM times; 24:00 is allowed only for an end.")
    hours, minutes = map(int, value.split(":"))
    return hours * 3600 + minutes * 60


def validate_clock(value):
    if value is None:
        return None
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not 0 <= value < DAY_SECONDS):
        raise ValueError("The simulated clock must be seconds since midnight, from 0 to less than 86400.")
    return float(value)


def clock_features(frame):
    seconds = validate_clock(frame.get("clock_seconds"))
    if seconds is None:
        return [0.0] * len(CLOCK_FEATURES)
    angle = 2 * math.pi * seconds / DAY_SECONDS
    return [1.0, math.sin(angle), math.cos(angle), seconds]


def strict_windows(periods):
    if not isinstance(periods, list):
        raise ValueError("Routine time periods must be a list.")
    windows = {}
    for period in periods:
        if not isinstance(period, dict):
            raise ValueError("Invalid routine time period.")
        if period.get("time_policy", "flexible") == "strict":
            for label in period.get("labels") or []:
                windows.setdefault(label, []).append([clock_seconds(period["start"]),
                                                      clock_seconds(period["end"], end=True)])
    for label, intervals in windows.items():
        merged = []
        for start, end in sorted(intervals):
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        windows[label] = merged
    return windows


def training_routine_plans(sessions):
    """Read original plans from the supplied source training split."""
    for session in sessions:
        generator = session.get("generator")
        if not isinstance(generator, dict):
            continue
        batch = generator.get("source_batch")
        plan = batch.get("original_plan") if isinstance(batch, dict) else None
        if plan is None:
            plan = generator.get("plan")
        if isinstance(plan, dict):
            yield plan


def training_time_constraints(sessions, labels):
    """Read explicit constraints from training plans only, never held-out data."""
    result = {}
    for plan in training_routine_plans(sessions):
        for label, intervals in strict_windows(plan.get("periods", [])).items():
            if label not in labels:
                continue
            if label in result and result[label] != intervals:
                raise ValueError(f"Source training routines have conflicting allowed times for {label}.")
            result[label] = intervals
    return result


def habit_context_labels(plan):
    """Different flexible intentions described with the same planned action."""
    constraints = strict_windows(plan["periods"])
    intentions = {}
    for period in plan["periods"]:
        if (period.get("mode") not in {"use", "start_cycle", "handle"} or not period.get("labels")
                or any(label in constraints for label in period["labels"])):
            continue
        key = (period["mode"], period.get("category"), period.get("device_type"))
        intentions.setdefault(key, set()).add(tuple(sorted(period["labels"])))
    return {label for choices in intentions.values() if len(choices) > 1
            for labels in choices for label in labels}


def training_clock_augmentation(sessions, seed):
    """Alternative clocks for synthetic flexible training windows, never recordings.

    A window's past sensor history and truth stay together. Moving its clock
    represents the same flexible action at another hour, without duplicating
    rows or changing the raw encoder cache used for held-out evaluations.
    Keep one quarter of eligible windows at their observed hour as habit context.
    """
    rng = random.Random(seed)
    clocks = []
    for session in sessions:
        generator = session.get("generator")
        batch = generator.get("source_batch") if isinstance(generator, dict) else None
        eligible = (session.get("partition") == "source"
                    and session.get("provenance") == "scripted-synthetic"
                    and isinstance(batch, dict)
                    and batch.get("version") == 4)
        blocked = []
        if eligible:
            plan = batch["original_plan"]
            constraints = strict_windows(plan["periods"])
            contextual = habit_context_labels(plan)
            offset = batch["control_seconds"]
            blocked.extend((offset + start, offset + end)
                           for intervals in constraints.values() for start, end in intervals)
            actual_plan = generator.get("plan", plan)
            blocked.extend((offset + clock_seconds(period["start"]), offset + clock_seconds(period["end"], end=True))
                           for period in actual_plan["periods"]
                           if any(label in contextual for label in period.get("labels") or []))
            for episode in batch["supplementary_episodes"]:
                if any(label in constraints or label in contextual for index in episode["period_indices"]
                       for label in plan["periods"][index]["labels"] or []):
                    # Preserve habit context when the plan assigns different
                    # intentions to the same action (e.g. two uses of one TV),
                    # as well as strict actions and all their matched controls.
                    blocked.append((episode["control_start_seconds"], episode["end_seconds"]))
        for frame in session["frames"]:
            if frame.get("labels") is None:
                continue
            shift = (eligible and frame.get("clock_seconds") is not None
                     and not any(start <= frame["time_seconds"] <= end for start, end in blocked)
                     and rng.random() < FLEXIBLE_CLOCK_SHIFT_PROBABILITY)
            clocks.append(rng.randrange(DAY_SECONDS // 60) * 60 if shift else None)
    return clocks


def validate_time_context(context, labels):
    if (not isinstance(context, dict) or context.get("kind") != "sensors-and-routine-clock"
            or type(context.get("observed_training_samples")) is not int
            or context["observed_training_samples"] <= 0
            or not isinstance(context.get("strict_windows"), dict)):
        raise ValueError("Invalid routine time context.")
    for label, intervals in context["strict_windows"].items():
        if label not in labels or not isinstance(intervals, list) or not intervals:
            raise ValueError("Invalid activity time constraints.")
        previous = -1
        for interval in intervals:
            if (not isinstance(interval, list) or len(interval) != 2
                    or any(isinstance(value, bool) or not isinstance(value, (int, float))
                           or not math.isfinite(value) for value in interval)
                    or not previous < interval[0] < interval[1] <= DAY_SECONDS or interval[0] < 0):
                raise ValueError("Invalid activity time interval.")
            previous = interval[1]
    return context
