"""Weekly routine consistency: each weekday is compared only with the same weekday.

The days come either from labelled daily routines assigned to weekdays, varied
by explicit synthetic settings, or from imported activity logs of real people.
Scores describe how much a person repeats their own routine; they are not
model accuracy. No LLM, sensor or trained model is used here. Person profiles
(har.profiles) keep the days and the saved report. During a simulation the live
comparison receives the recognized activities; it never changes recognition.
"""

import csv
from datetime import datetime, time, timedelta
import math
from pathlib import Path
import random
import re
import statistics

from har.routines import validate_plan
from har.storage import normalize_activity_name
from har.temporal import clock_seconds

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
DAY_MINUTES = 1440
REPORT_KIND = "routine-consistency"
WEEKLY_KIND = "weekly-routine"
USUAL_SHARE = .5


def _minutes(value, *, end=False):
    return clock_seconds(value, end=end) // 60


def validate_weekly_plan(weekly, catalogue):
    """Validate a weekly plan: one optional daily routine for each weekday."""
    if not isinstance(weekly, dict) or weekly.get("kind") != WEEKLY_KIND or weekly.get("schema_version") != 1:
        raise ValueError("Unsupported weekly routine file.")
    days = weekly.get("days")
    if not isinstance(days, dict) or set(days) - set(WEEKDAYS):
        raise ValueError("Weekly routine days must be named Monday to Sunday.")
    result = {"schema_version": 1, "kind": WEEKLY_KIND, "name": str(weekly.get("name") or "Weekly routine"),
              "days": {}}
    for name in WEEKDAYS:
        if days.get(name) is not None:
            result["days"][name] = validate_plan(days[name], catalogue)
    if not result["days"]:
        raise ValueError("Assign a daily routine to at least one weekday.")
    return result


def daily_plan_from_file(value):
    """Accept a plain routine or a routine saved by the daily routine generator."""
    if isinstance(value, dict) and value.get("kind") == "daily-routine-profile":
        if value.get("schema_version") != 1:
            raise ValueError("Invalid saved routine.")
        return value.get("plan")
    return value


def _vary_intervals(plan, rng, shift_minutes, skip_chance):
    """Labelled intervals of one day, with start/end shifts and skipped periods."""
    intervals = []
    for period in plan["periods"]:
        if not period.get("labels"):
            continue
        if skip_chance and rng.random() < skip_chance:
            continue
        start, end = _minutes(period["start"]), _minutes(period["end"], end=True)
        if shift_minutes:
            start += rng.randint(-shift_minutes, shift_minutes)
            end += rng.randint(-shift_minutes, shift_minutes)
        start = min(max(start, 0), DAY_MINUTES - 1)
        end = min(max(end, start + 1), DAY_MINUTES)
        intervals.extend((label, start, end) for label in period["labels"])
    return intervals


def generate_events(weekly, catalogue, *, start, count=28, seed=42, shift_minutes=15, skip_chance=0.0):
    """Labelled synthetic activities on count consecutive dates from start.

    Variability comes only from the settings. Each date has its own random
    stream, so the same date and seed always give the same day, and days
    generated later continue the routine instead of repeating earlier ones.
    Weekdays without a routine produce no day.
    """
    weekly = validate_weekly_plan(weekly, catalogue)
    if type(count) is not int or not 1 <= count <= 366:
        raise ValueError("Choose between 1 and 366 days.")
    if type(seed) is not int or not 0 <= seed < 2**32:
        raise ValueError("Seed must be an integer between 0 and 4294967295.")
    if type(shift_minutes) is not int or not 0 <= shift_minutes <= 180:
        raise ValueError("Time shift must be between 0 and 180 minutes.")
    if isinstance(skip_chance, bool) or not isinstance(skip_chance, (int, float)) or not 0 <= skip_chance <= 1:
        raise ValueError("Skip chance must be between 0 and 100%.")
    events = []
    for offset in range(count):
        date = start + timedelta(days=offset)
        plan = weekly["days"].get(WEEKDAYS[date.weekday()])
        if plan is None:
            continue
        rng = random.Random(f"{seed}:{date.isoformat()}")
        midnight = datetime.combine(date, time.min)
        events.extend((label, midnight + timedelta(minutes=first), midnight + timedelta(minutes=last))
                      for label, first, last in _vary_intervals(plan, rng, shift_minutes, skip_chance))
    return events


# Imported activity logs -------------------------------------------------------

# CASAS activity names (normalized) and the simulator's activity names. This
# translates names of the same activity; it never infers activities from devices.
CASAS_ACTIVITY_NAMES = {
    "meal_preparation": "cooking", "relax": "relaxing", "sleeping": "sleeping", "eating": "eating",
    "work": "working", "bed_to_toilet": "toileting", "wash_dishes": "washing_dishes",
    "enter_home": "returning_home", "leave_home": "leaving_home", "housekeeping": "cleaning",
}


def simulator_activity_name(name):
    """Simulator name for an imported activity; other names only become lowercase with underscores."""
    normalized = normalize_activity_name(name)
    return CASAS_ACTIVITY_NAMES.get(normalized, normalized)


def _timestamp(text):
    text = str(text).strip().replace("T", " ")
    for pattern in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            continue
    raise ValueError(f"Unrecognized date and time: {text!r}. Use YYYY-MM-DD HH:MM[:SS].")


def days_from_events(events):
    """Split dated intervals at midnight; only dates with labelled activity count as observed."""
    by_date = {}
    for activity, start, end in events:
        if end <= start:
            continue
        cursor = start
        while cursor < end:
            midnight = datetime.combine(cursor.date() + timedelta(days=1), datetime.min.time())
            stop = min(end, midnight)
            first = cursor.hour * 60 + cursor.minute
            last = DAY_MINUTES if stop == midnight else stop.hour * 60 + stop.minute
            if last > first:
                by_date.setdefault(cursor.date(), []).append((activity, first, last))
            cursor = stop
    return [{"label": date.isoformat(), "weekday": date.weekday(), "intervals": intervals}
            for date, intervals in sorted(by_date.items())]


def _read_interval_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        fields = {name.strip().casefold(): name for name in reader.fieldnames or []}
        if not {"activity", "start", "end"} <= set(fields):
            raise ValueError("The CSV needs activity, start and end columns.")
        events = []
        for row in reader:
            activity = (row[fields["activity"]] or "").strip()
            if activity:
                events.append((simulator_activity_name(activity), _timestamp(row[fields["start"]]),
                               _timestamp(row[fields["end"]])))
    return events


_CASAS_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2}(?:\.\d+)?)\s+\S+\s+\S+\s+(.+?)\s+(begin|end)\s*$",
                         re.IGNORECASE)


def read_casas_events(path, *, keep_names=False):
    """CASAS annotated text: date time sensor value [activity begin|end].

    Begin and end are paired by the original name; names are then translated to
    the simulator's names unless keep_names is set.
    """
    events, open_since = [], {}
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            match = _CASAS_LINE.match(line.strip())
            if not match:
                continue
            date, time, activity, marker = match.groups()
            activity = re.sub(r"\s+", "_", activity.strip())
            moment = _timestamp(f"{date} {time}")
            if marker.casefold() == "begin":
                open_since.setdefault(activity, moment)
            elif activity in open_since:
                name = activity if keep_names else simulator_activity_name(activity)
                events.append((name, open_since.pop(activity), moment))
    if not events:
        raise ValueError("No complete activity begin/end annotations were found.")
    return events


def read_activity_events(path):
    """Dated activities (name, start, end) from an interval CSV or a CASAS annotated file."""
    path = Path(path)
    with open(path, encoding="utf-8-sig", errors="replace") as handle:
        first = handle.readline()
    events = _read_interval_csv(path) if "," in first and "activity" in first.casefold() else read_casas_events(path)
    if not any(end > start for _, start, end in events):
        raise ValueError("The file contains no activity with a positive duration.")
    return events


def import_activity_log(path):
    """Read real labelled activities from an interval CSV or a CASAS annotated file, by day."""
    return days_from_events(read_activity_events(path))


# Consistency -----------------------------------------------------------------

def _mask(intervals):
    masks = {}
    for activity, start, end in intervals:
        mask = masks.setdefault(activity, bytearray(DAY_MINUTES))
        mask[start:end] = b"\x01" * (end - start)
    return masks


def _dilate(mask, tolerance):
    if not tolerance:
        return mask
    prefix = [0]
    for value in mask:
        prefix.append(prefix[-1] + value)
    return bytearray(1 if prefix[min(DAY_MINUTES, m + tolerance + 1)] - prefix[max(0, m - tolerance)] else 0
                     for m in range(DAY_MINUTES))


def _matching_minutes(own, own_near, usual):
    """Matched and compared minutes of one activity on one day.

    Day minutes inside the usual window match, and so do usual minutes within
    the tolerance of the day's own activity. Identical days match completely.
    """
    matched = sum(1 for m in range(DAY_MINUTES) if own[m] and usual[m])
    matched += sum(1 for m in range(DAY_MINUTES) if usual[m] and own_near[m])
    return matched, sum(own) + sum(usual)


def _first_start(intervals, activity):
    starts = [start for name, start, _ in intervals if name == activity]
    return min(starts) if starts else None


def _clock(minutes):
    minutes = int(round(minutes)) % DAY_MINUTES
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def consistency_report(days, *, tolerance_minutes=15, source=None):
    """Compare every day with the other days of the same weekday (leave one out)."""
    if type(tolerance_minutes) is not int or not 0 <= tolerance_minutes <= 120:
        raise ValueError("Tolerance must be between 0 and 120 minutes.")
    by_weekday = {}
    for day in days:
        by_weekday.setdefault(day["weekday"], []).append(day)
    weekday_rows, activity_rows, profile = [], [], {}
    for weekday in range(7):
        group = by_weekday.get(weekday, [])
        masks = [_mask(day["intervals"]) for day in group]
        # Tolerance is applied before counting, so short activities at slightly
        # different times still form a usual window.
        near = [{name: _dilate(values, tolerance_minutes) for name, values in mask.items()} for mask in masks]
        activities = sorted({name for mask in masks for name in mask})
        counts = {name: [0] * DAY_MINUTES for name in activities}
        for mask in near:
            for name, values in mask.items():
                row = counts[name]
                for m in range(DAY_MINUTES):
                    row[m] += values[m]
        if group:
            # share: days with the activity within the tolerance (usual windows);
            # presence: days with the activity at that exact minute (usual start times).
            profile[WEEKDAYS[weekday]] = {
                "days": len(group),
                "share": {name: [round(c / len(group), 4) for c in counts[name]] for name in activities},
                "presence": {name: [round(sum(mask[name][m] for mask in masks if name in mask) / len(group), 4)
                                    for m in range(DAY_MINUTES)] for name in activities}}
        others = len(group) - 1
        if others < 1:
            if group:
                weekday_rows.append({"weekday": WEEKDAYS[weekday], "days": len(group), "consistency": None})
            continue
        day_scores, per_activity = [], {name: [0, 0] for name in activities}
        empty = bytearray(DAY_MINUTES)
        for mask, mask_near in zip(masks, near):
            day_matched = day_compared = 0
            for name in activities:
                own, own_near = mask.get(name, empty), mask_near.get(name, empty)
                # Usual window: within the tolerance of the activity in more than
                # half of the other same-weekday days; the day itself never counts.
                usual = bytearray(1 if (counts[name][m] - own_near[m]) * 2 > others else 0
                                  for m in range(DAY_MINUTES))
                matched, compared = _matching_minutes(own, own_near, usual)
                day_matched += matched
                day_compared += compared
                per_activity[name][0] += matched
                per_activity[name][1] += compared
            # Weighted by time: long activities count more than one-minute events.
            if day_compared:
                day_scores.append(day_matched / day_compared)
        weekday_rows.append({"weekday": WEEKDAYS[weekday], "days": len(group),
                             "consistency": statistics.fmean(day_scores) if day_scores else None})
        for name in activities:
            starts = [_first_start(day["intervals"], name) for day in group]
            present = [start for start in starts if start is not None]
            shifts = []
            for index, start in enumerate(starts):
                rest = [other for position, other in enumerate(starts) if position != index and other is not None]
                if start is not None and rest:
                    shifts.append(abs(start - statistics.median(rest)))
            activity_rows.append({
                "weekday": WEEKDAYS[weekday], "activity": name, "present_days": len(present), "days": len(group),
                "usual_start": _clock(statistics.median(present)) if present else None,
                "median_start_shift_minutes": round(statistics.median(shifts)) if shifts else None,
                "consistency": per_activity[name][0] / per_activity[name][1] if per_activity[name][1] else None})
    scored = [row["consistency"] for row in weekday_rows if row["consistency"] is not None]
    weeks = max((row["days"] for row in weekday_rows), default=0)
    return {"schema_version": 1, "kind": REPORT_KIND, "source": source or {},
            "tolerance_minutes": tolerance_minutes, "usual_share": USUAL_SHARE,
            "overall": statistics.fmean(scored) if scored else None, "weeks": weeks,
            "weekdays": weekday_rows, "activities": activity_rows, "profile": profile,
            "note": "Consistency compares each day only with the same weekday in other weeks, weighted by "
                    "time. It measures how regular the routine is, not model accuracy."}


# Live context -----------------------------------------------------------------

def _usual_set(shares):
    return {name for name, share in shares.items() if share >= USUAL_SHARE}


def _next_usual(profile, minute, tolerance):
    """The next activity that becomes usual later today, after the usual windows around now.

    Start times come from the exact-minute presence; reports saved before it
    existed use the usual window shifted by the tolerance instead.
    """
    windows = profile.get("share", {})
    exact = profile.get("presence")
    starts = exact if exact else windows
    shift = 0 if exact else tolerance
    best = None
    for name, values in starts.items():
        window = windows.get(name, values)
        m = minute + 1
        while m < DAY_MINUTES and window[m] >= USUAL_SHARE:
            m += 1  # still inside the usual window around now
        while m < DAY_MINUTES and values[m] < USUAL_SHARE:
            m += 1
        if m >= DAY_MINUTES:
            continue
        end = m
        while end < DAY_MINUTES and values[end] >= USUAL_SHARE:
            end += 1
        start = min(m + shift, end - 1)
        candidate = (start, -max(values[m:end]), name)
        if best is None or candidate < best:
            best = candidate
    if best is None:
        return None
    return {"activity": best[2], "start": _clock(best[0]), "share": -best[1]}


def live_context(report, weekday, clock_seconds_value):
    """Routine context at a simulated weekday and time, for the live routine panel."""
    if report is None or weekday is None or clock_seconds_value is None:
        return None
    name = WEEKDAYS[weekday]
    row = next((row for row in report.get("weekdays", []) if row.get("weekday") == name), None)
    profile = report.get("profile", {}).get(name) or {}
    minute = int(clock_seconds_value // 60) % DAY_MINUTES
    shares = {activity: values[minute] for activity, values in profile.get("share", {}).items()}
    ranked = sorted((-share, activity) for activity, share in shares.items() if share > 0)
    likely = (-ranked[0][0], ranked[0][1]) if ranked else None
    return {"weekday": name, "clock": _clock(minute), "consistency": row.get("consistency") if row else None,
            "days": row.get("days", 0) if row else 0, "shares": shares, "profile": report.get("profile_name"),
            "tolerance_minutes": report.get("tolerance_minutes", 0),
            "most_likely": {"activity": likely[1], "share": likely[0]} if likely else None,
            "next": _next_usual(profile, minute, report.get("tolerance_minutes", 0)) if profile else None}


def usual_activities(report, when):
    """Activities usual at a simulated datetime: within the tolerance on at least half of those weekdays."""
    profile = report.get("profile", {}).get(WEEKDAYS[when.weekday()]) or {}
    minute = when.hour * 60 + when.minute
    return _usual_set({name: values[minute] for name, values in profile.get("share", {}).items()})


def routine_status(share):
    if share is None or share <= 0:
        return "unusual"
    return "usual" if share >= USUAL_SHARE else "occasional"


class LiveConsistency:
    """Consistency of one simulation with the person's usual routine, from 0 to 100.

    Each simulated minute is compared like a day in the report, weighted by time:
    a recognized activity matches when it is usual at that minute, and a usual
    activity matches when it is recognized within the tolerance. A usual minute
    is therefore judged only once the tolerance has passed, so starting a little
    late is not penalized. Minutes with an uncertain prediction are not compared,
    and minutes where nothing happens and nothing is usual do not count.
    """

    MAX_GAP_MINUTES = 5  # missed polls are filled with the latest observation up to this gap

    def __init__(self, tolerance_minutes):
        self.tolerance = int(tolerance_minutes or 0)
        self.matched = self.compared = self.minutes = 0
        self.last_minute = None
        self._own = {}
        self._pending = []

    def observe(self, minute, recognized, usual_at):
        """Add simulated minute `minute`; recognized is a set of activities or None when uncertain."""
        if self.last_minute is not None and minute <= self.last_minute:
            return
        first = minute if self.last_minute is None else max(self.last_minute + 1, minute - self.MAX_GAP_MINUTES)
        for m in range(first, minute + 1):
            self._add(m, None if recognized is None else frozenset(recognized), usual_at(m))
        self.last_minute = minute
        self._resolve(minute)

    def _add(self, minute, own, usual):
        self._own[minute] = own
        if own is None:
            return
        for name in own:
            self.compared += 1
            self.matched += name in usual
        self._pending.extend((minute, name) for name in usual)
        if own or usual:
            self.minutes += 1

    def _resolve(self, now):
        waiting = []
        for minute, name in self._pending:
            if minute + self.tolerance > now:
                waiting.append((minute, name))
                continue
            self.compared += 1
            self.matched += any(name in (self._own.get(m) or ()) for m in
                                range(minute - self.tolerance, minute + self.tolerance + 1))
        self._pending = waiting
        horizon = now - 2 * self.tolerance - 1
        for minute in [m for m in self._own if m < horizon]:
            del self._own[minute]

    def score(self):
        return 100 if not self.compared else round(100 * self.matched / self.compared)

    def summary(self):
        return {"score": self.score(), "minutes": self.minutes}


def format_routine_panel(context, activities, session=None):
    """Text of the live routine panel; activities is None when the prediction is uncertain."""
    if not context:
        return None
    owner = context.get("profile") or "this person"
    weekday = context["weekday"]
    plural = weekday + "s"
    lines = [f"{owner} · {weekday} {context.get('clock', '')}".rstrip()]
    shares = context.get("shares", {})
    present = sorted(((share, name) for name, share in shares.items() if share > 0), key=lambda i: (-i[0], i[1]))
    if not context.get("days"):
        lines.append(f"No {plural} in the history yet.")
    else:
        lines.append("Usually now: " + (", ".join(f"{name} {share:.0%}" for share, name in present[:3])
                                        or "nothing"))
        likely = context.get("most_likely")
        lines.append("Most likely now: " + (f"{likely['activity']} ({likely['share']:.0%} of {plural})"
                                            if likely else "nothing"))
        upcoming = context.get("next")
        lines.append("Next likely: " + (f"{upcoming['activity']} at {upcoming['start']} "
                                        f"({upcoming['share']:.0%} of {plural})" if upcoming
                                        else "nothing else usual today"))
    if activities is None:
        lines.append("Recognized now: uncertain")
    else:
        lines.append("Recognized now: " + (", ".join(f"{name} ({routine_status(shares.get(name))})"
                                                     for name in sorted(activities)) or "nothing"))
    if session is not None:
        lines.append(f"Session consistency: {session['score']}/100 over {session['minutes']} compared min")
    consistency = context.get("consistency")
    history = (f"{consistency:.0%} on {plural} over {context['days']} weeks"
               if consistency is not None and math.isfinite(consistency) else "not enough history")
    lines.append(f"History consistency: {history}")
    lines.append(f"% = {plural} with the activity within ±{context.get('tolerance_minutes', 0)} min; "
                 "they need not add up to 100%.")
    return "\n".join(lines)
