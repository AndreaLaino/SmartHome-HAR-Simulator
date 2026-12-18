#!/usr/bin/env python3
"""Export recorded HAR sessions as semantic sensor-event tables.

Each row of events.csv is one sensor reading when its value changes, with the
sensor's original ID and its meaning in the shared category dictionary: the
semantic category (a meter takes the category of the device it measures), the
room type, the measurement and the unit. A power reading becomes an event only
when the measured device turns on or off, or when its power changes by at least
10% of the rated power since the last event, so that small fluctuations of a
running appliance do not repeat the same event. The ground-truth activity is kept out
of events.csv: activities.csv lists the annotated intervals, and
events_with_activity.csv repeats the events with a true_activity column for
reading and reporting. sensors.csv describes each sensor once and metadata.json
records the sessions, generator seeds and column meanings.

Sessions are read from the HAR archive (har_data/sessions) or --archive. By
default only days saved with "Generate independent days" are exported, from the
most recent generation of each house, the same days that
scripts/build_window_dataset.py uses; generation_day numbers them like the day
column of the window dataset. Both scripts choose the generation in the same
way and stop on an invalid day of it or a repeated day. --all-sessions exports
every recorded session instead, and --session exports the chosen ones.
Sessions carry the simulated time of day but no calendar date, so timestamps
are a day number within the session plus HH:MM:SS. --force replaces only an
export written earlier by this script that holds nothing else.

Example:
    python scripts/export_har_dataset.py --house "<house name>"
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import shutil
import sys
import tempfile

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from har import storage  # noqa: E402
from har.features import _known_categories, _room_at, number  # noqa: E402
from har.temporal import DAY_SECONDS  # noqa: E402
from models import is_fixture  # noqa: E402
from scripts.output_folder import check_destination, is_earlier_output, publish  # noqa: E402

FORMAT_VERSION = 3
NO_ACTIVITY = "no_activity"
# A device counts as on above this share of its rated power.
POWER_ON_THRESHOLD = 0.05
# A running device's power is reported again after changing by this share of its rated power.
POWER_EVENT_STEP = 0.10
SENSOR_COLUMNS = ["house", "sensor_id", "sensor_type", "modality", "measurement", "unit", "room",
                  "device_id", "device_type", "semantic_category", "rated_power_w"]
EVENT_COLUMNS = ["house", "session_id", "generation_day", "episode", "episode_kind", "day", "time", "elapsed_seconds",
                 *SENSOR_COLUMNS[1:], "value"]
ACTIVITY_COLUMNS = ["house", "session_id", "generation_day", "episode", "episode_kind", "activity", "start_day",
                    "start_time", "end_day", "end_time", "start_seconds", "end_seconds", "duration_seconds"]
COLUMN_NOTES = {
    "generation_day": "For days saved with Generate independent days: the day number within the generation, "
                      "starting at 1, as in the day column of the window dataset. Empty for other sessions.",
    "episode": "0 for the recorded routine; each later number is a supplementary generator experiment "
               "that restarts the scene and the clock.",
    "episode_kind": "routine, or the generator's experiment kind (for example isolated-action or time-matched-idle). "
                    "Not a recognizer input: the kind of experiment can reveal the activity (an idle experiment "
                    "has none).",
    "day": "Day number within the episode, starting at 1; it increases when the simulated clock passes midnight.",
    "time": "Simulated time of day, HH:MM:SS. Sessions have no calendar date.",
    "elapsed_seconds": "Simulated seconds since the start of the session.",
    "sensor_id": "Original sensor name in the house; not meant as a model input.",
    "modality": "Sensor category of the shared dictionary, for example Sensor_Presence or Sensor_Power.",
    "measurement": "Canonical measurement of the sensor category (presence, power, weight, temperature...).",
    "unit": "Unit of the sensor category; 'configured' means the sensor's own scale.",
    "room": "Room type containing the sensor, or the measured device for a sensor linked to a device; "
            "'unknown' when no room contains it.",
    "device_id": "Original name of the device or fixture the sensor observes, if any.",
    "device_type": "Type of that device or fixture, for example Oven or Microwave.",
    "semantic_category": "Category of the observed device or fixture (several joined by '|'), "
                         "otherwise the sensor category.",
    "rated_power_w": "Rated power of the observed electrical device in watts, if known.",
    "value": "Reading at that moment. An empty cell is a missing reading, which differs from 0. Power is "
             f"reported when the device turns on or off (above {POWER_ON_THRESHOLD:.0%} of rated power) or "
             f"changes by at least {POWER_EVENT_STEP:.0%} of rated power since the last reported value.",
    "true_activity": f"Ground truth: activities joined by '|', '{NO_ACTIVITY}' when the person did nothing "
                     "labelled, empty when the activity is unknown. Not a recognizer input.",
}


def _format_number(value):
    if value is None:
        return ""
    value = round(float(value), 3)
    return str(int(value)) if value.is_integer() else repr(value)


def _clock_text(seconds):
    if seconds is None:
        return ""
    seconds = int(round(seconds)) % DAY_SECONDS
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def _activity_text(labels):
    if labels is None:
        return ""
    return "|".join(labels) if labels else NO_ACTIVITY


def sensor_description(sensor, frame, catalogue):
    """Describe one sensor through the dictionary, without its readings."""
    categories = _known_categories(sensor, "sensor", catalogue)
    definitions = [catalogue["sensor_categories"][name] for name in categories]
    devices = {device["name"]: device for device in frame.get("devices", [])}
    device = devices.get(sensor.get("associated_device"))
    rated = None
    if device is not None:
        semantic = _known_categories(device, "device", catalogue)
        if not is_fixture(device):
            rated = max(number(device.get("power")), number(device.get("max_consumption"))) or None
    else:
        semantic = categories
    return {
        "sensor_id": sensor["name"], "sensor_type": sensor["type"], "modality": "|".join(categories),
        "measurement": "|".join(dict.fromkeys(item["measurement"] for item in definitions)),
        "unit": "|".join(dict.fromkeys(item["unit"] for item in definitions)),
        "room": _room_at(device if device is not None else sensor, frame.get("rooms", [])),
        "device_id": device["name"] if device is not None else "",
        "device_type": device["type"] if device is not None else "",
        "semantic_category": "|".join(semantic), "rated_power_w": _format_number(rated),
    }


def sensor_reading(sensor, observations, catalogue):
    """Read a value as the feature encoder does; None is a missing reading."""
    categories = _known_categories(sensor, "sensor", catalogue)
    measurement = catalogue["sensor_categories"][categories[0]]["measurement"] if categories else None
    key = "consumption" if measurement == "power" else "state"
    data = observations.get(sensor["name"], {})
    value = data.get(key)
    if isinstance(value, (list, tuple)):
        value = value[-1] if value else None
    value = number(value, None) if value is not None else None
    # An explicit missing meter sample is missing; other sensors fall back to the
    # recorded configuration value only when the frame has no reading at all.
    if value is None and ((measurement != "power" and key not in data) or sensor["name"] not in observations):
        value = number(sensor.get(key), None)
    return value


def _power_reference(sensor, frame, catalogue):
    """Rated power of the device a power sensor measures: 0 when unknown, None for other sensors."""
    categories = _known_categories(sensor, "sensor", catalogue)
    if not categories or catalogue["sensor_categories"][categories[0]]["measurement"] != "power":
        return None
    device = next((item for item in frame.get("devices", []) if item["name"] == sensor.get("associated_device")),
                  None)
    if device is None or is_fixture(device):
        return 0.0
    return max(number(device.get("power")), number(device.get("max_consumption")))


def _power_changed(previous, value, rated):
    """Whether a power reading differs enough from the last reported one to be a new event."""
    if previous is None or value is None:
        return previous is not value
    if rated > 0:
        threshold = POWER_ON_THRESHOLD * rated
        return (previous > threshold) != (value > threshold) or abs(value - previous) >= POWER_EVENT_STEP * rated
    # Without a rated power: on/off, or a change of 10% of the last reported value.
    return (previous > 0) != (value > 0) or abs(value - previous) >= POWER_EVENT_STEP * abs(previous)


def _independent_days(session):
    """The generator's record of a day saved with Generate independent days, or None."""
    generator = session.get("generator")
    days = generator.get("independent_days") if isinstance(generator, dict) else None
    return days if isinstance(days, dict) else None


def independent_day_error(session):
    """Why a session saved as an independent day cannot be used as one, or None.

    Checks what generations and day numbers rely on, beyond the session schema: a day number
    and at least one recorded frame. Works on stored files and on validated sessions.
    """
    days = _independent_days(session)
    if days is None:
        return None
    index = days.get("day_index")
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        return "its day number (day_index) is missing or invalid"
    frames = session.get("frames")
    if not isinstance(frames, list) or not frames:
        return "it has no recorded frames"
    return None


def _generation_day(session):
    """Day number within a generation of independent days, from 1; empty for other sessions."""
    index = (_independent_days(session) or {}).get("day_index")
    return index + 1 if isinstance(index, int) and not isinstance(index, bool) else ""


def _episode_starts(session):
    """Supplementary generator experiments restart the scene, like Manual after Reset."""
    generator = session.get("generator")
    batch = generator.get("source_batch") if isinstance(generator, dict) else None
    episodes = batch.get("supplementary_episodes") if isinstance(batch, dict) else None
    if not isinstance(episodes, list):
        return {}
    return {episode["control_start_seconds"]: str(episode.get("kind") or "supplementary")
            for episode in episodes if isinstance(episode, dict)
            and isinstance(episode.get("control_start_seconds"), (int, float))}


def _session_clock(session):
    """Map each frame to (episode, episode kind, day, seconds since midnight).

    Episode 0 is the recorded routine; each supplementary experiment of the
    generator is a new episode. Days count midnight crossings within an episode.
    """
    starts = _episode_starts(session)
    episode, kind, day, previous, result = 0, "routine", 1, None, []
    for frame in session["frames"]:
        clock = frame.get("clock_seconds")
        if frame["time_seconds"] in starts:
            episode, kind, day, previous = episode + 1, starts[frame["time_seconds"]], 1, None
        elif clock is not None and previous is not None and clock < previous:
            day += 1
        if clock is not None:
            previous = clock
        result.append((episode, kind, day, clock))
    return result


def _sample_seconds(session):
    generator = session.get("generator")
    seconds = generator.get("sample_seconds") if isinstance(generator, dict) else None
    if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds > 0:
        return float(seconds)
    times = [frame["time_seconds"] for frame in session["frames"]]
    steps = sorted(after - before for before, after in zip(times, times[1:]) if after > before)
    return steps[len(steps) // 2] if steps else 0.0


def session_events(session):
    """Yield (event row, true activity) whenever a sensor's reading changes."""
    catalogue = session["catalogue"]
    house, generation_day = session["house_label"], _generation_day(session)
    previous, current_episode = {}, 0
    for frame, (episode, kind, day, clock) in zip(session["frames"], _session_clock(session)):
        if episode != current_episode:
            previous, current_episode = {}, episode  # A restarted scene reports every sensor again.
        observations = frame.get("sensor_states", {})
        for sensor in frame.get("sensors", []):
            value = sensor_reading(sensor, observations, catalogue)
            name = sensor["name"]
            if name in previous:
                rated = _power_reference(sensor, frame, catalogue)
                if previous[name] == value or (rated is not None and not _power_changed(previous[name], value, rated)):
                    continue
            previous[name] = value
            description = sensor_description(sensor, frame, catalogue)
            row = {"house": house, "session_id": session["session_id"], "generation_day": generation_day,
                   "episode": episode, "episode_kind": kind, "day": day,
                   "time": _clock_text(clock), "elapsed_seconds": _format_number(frame["time_seconds"]),
                   **description, "value": _format_number(value)}
            yield row, _activity_text(frame.get("labels"))


def _after(position, seconds):
    """The position one sample later, for an activity still running at a boundary."""
    episode, kind, day, clock = position
    if clock is None:
        return position
    clock += seconds
    return episode, kind, day + int(clock // DAY_SECONDS), clock % DAY_SECONDS


def session_activities(session):
    """Turn frame labels into intervals.

    An unknown frame or the start of a new episode ends every open interval; an
    activity still labelled on the last sample lasts one more sample period.
    """
    frames, positions = session["frames"], _session_clock(session)
    step, generation_day = _sample_seconds(session), _generation_day(session)
    open_since, intervals = {}, []

    def close(label, end_seconds, end):
        start_seconds, start = open_since.pop(label)
        intervals.append({"house": session["house_label"], "session_id": session["session_id"],
                          "generation_day": generation_day,
                          "episode": start[0], "episode_kind": start[1], "activity": label,
                          "start_day": start[2], "start_time": _clock_text(start[3]),
                          "end_day": end[2], "end_time": _clock_text(end[3]),
                          "start_seconds": _format_number(start_seconds), "end_seconds": _format_number(end_seconds),
                          "duration_seconds": _format_number(end_seconds - start_seconds)})

    previous = None
    for frame, position in zip(frames, positions):
        if previous is not None and position[0] != previous[1][0]:
            for label in sorted(open_since):
                close(label, previous[0]["time_seconds"] + step, _after(previous[1], step))
        known = frame.get("labels") is not None
        labels = set(frame.get("labels") or ())
        for label in sorted(set(open_since) - labels if known else open_since):
            close(label, frame["time_seconds"], position)
        if known:
            for label in sorted(labels - set(open_since)):
                open_since[label] = (frame["time_seconds"], position)
        previous = frame, position
    for label in sorted(open_since):
        close(label, frames[-1]["time_seconds"] + step, _after(positions[-1], step))
    return sorted(intervals, key=lambda row: (float(row["start_seconds"]), row["activity"]))


def session_summary(session):
    generator = session.get("generator") if isinstance(session.get("generator"), dict) else {}
    batch = generator.get("source_batch") if isinstance(generator.get("source_batch"), dict) else {}
    plan = generator.get("plan") if isinstance(generator.get("plan"), dict) else {}
    days = _independent_days(session) or {}
    frames = session["frames"]
    labels = Counter(label for frame in frames for label in (frame.get("labels") or ()))
    return {
        "session_id": session["session_id"],
        "simulation_session_id": session.get("simulation_session_id", session["session_id"]),
        "house_id": session["house_id"], "house_label": session["house_label"],
        "partition": session["partition"], "provenance": session.get("provenance", "human-labelled"),
        "recorded_at": session.get("created_at"), "generation_day": _generation_day(session) or None,
        "generator": {key: value for key, value in {
            "kind": generator.get("kind"), "seed": generator.get("seed"),
            "sample_seconds": generator.get("sample_seconds"), "plan_name": plan.get("name"),
            "routine_seed": days.get("seed"),
            "batch_seed": batch.get("seed"), "batch_index": batch.get("index"), "batch_count": batch.get("count"),
        }.items() if value is not None},
        "frames": len(frames),
        "labelled_frames": sum(frame.get("labels") is not None for frame in frames),
        "no_activity_frames": sum(frame.get("labels") == [] for frame in frames),
        "unknown_frames": sum(frame.get("labels") is None for frame in frames),
        "duration_seconds": (frames[-1]["time_seconds"] - frames[0]["time_seconds"] + _sample_seconds(session))
                            if frames else 0,
        "episodes": dict(sorted(Counter(kind for kind in dict(
            (episode, kind) for episode, kind, _, _ in _session_clock(session)).values()).items())),
        "activity_frames": dict(sorted(labels.items())),
    }


def read_archive(archive: Path):
    """Read session files from an archive folder.

    Returns the valid sessions and, for every other file, (path, error, its JSON object or None
    when it could not be read), so that an invalid day can still be placed in its generation.
    """
    sessions, skipped = [], []
    for path in sorted({*archive.glob("*.json"), *archive.glob("*/*.json")}):
        data = None
        try:
            data = storage.read_json(path)
            session = storage.validate_session(data)
        except (OSError, ValueError, TypeError) as error:
            skipped.append((path, str(error), data))
            continue
        problem = independent_day_error(session)
        if problem is not None:
            skipped.append((path, f"Independent day not usable: {problem}", data))
        else:
            sessions.append(session)
    return sessions, skipped


def select_sessions(sessions, *, houses=(), session_ids=(), partition="all"):
    wanted = {house.casefold() for house in houses}
    result = [session for session in sessions
              if (not wanted or session["house_label"].casefold() in wanted or session["house_id"] in houses)
              and (not session_ids or session["session_id"] in session_ids)
              and (partition == "all" or session["partition"] == partition)]
    return sorted(result, key=lambda session: (session["house_label"].casefold(), session.get("created_at") or "",
                                               session["session_id"]))


def matches_selection(data, *, houses=(), partition="all"):
    """select_sessions' house and partition filter, for files that are not valid sessions."""
    wanted = {house.casefold() for house in houses}
    return ((not wanted or str(data.get("house_label", "")).casefold() in wanted or data.get("house_id") in houses)
            and (partition == "all" or data.get("partition") == partition))


def latest_generations(sessions, invalid=()):
    """Keep the most recent generation of independent days of each house, as the window dataset does.

    invalid holds (path, error, JSON object) for readable files that are not valid sessions, as
    read_archive reports them. As in the window dataset, generations are chosen among all files,
    and an invalid day of a chosen generation stops the export rather than being left out. Days
    repeated within a generation are refused. Returns the kept sessions, in their order, and a
    summary of the older generations.
    """
    # Imported here because build_window_dataset imports this module.
    from scripts.build_window_dataset import choose_generations, generation_key, invalid_day_message

    days = [session for session in sessions if _independent_days(session) is not None]
    broken = [(path, error, data) for path, error, data in invalid
              if isinstance(data, dict) and _independent_days(data) is not None]
    chosen, ignored = choose_generations([*days, *(data for _path, _error, data in broken)])
    for path, error, data in broken:
        house = str(data.get("house_label"))
        if chosen.get(house) == generation_key(data):
            raise ValueError(invalid_day_message(path, house, error))
    kept = [session for session in days if generation_key(session) == chosen[session["house_label"]]]
    numbers, simulations = set(), set()
    for session in kept:
        number_key = (session["house_label"], _generation_day(session))
        if number_key in numbers:
            raise ValueError(f"{number_key[0]} has day {number_key[1]} more than once: the days were generated twice "
                             "with the same settings. Move one generation out of the session folder or use --archive.")
        simulation = (session["house_id"], session.get("simulation_session_id", session["session_id"]))
        if simulation in simulations:
            raise ValueError(f"Duplicated simulation {simulation[1]} in {session['house_label']}.")
        numbers.add(number_key)
        simulations.add(simulation)
    return kept, ignored


OUTPUT_FILES = ("events.csv", "events_with_activity.csv", "activities.csv", "sensors.csv")


def _is_export_metadata(metadata) -> bool:
    files = metadata.get("files")
    return (type(metadata.get("format_version")) is int and "exported_at" in metadata
            and isinstance(metadata.get("sessions"), list)
            and isinstance(files, dict) and "events.csv" in files)


def _check_destination(output: Path, replace: bool) -> None:
    """A destination must be new or empty; --force replaces only an earlier export of this script."""
    check_destination(output, replace, description="a sensor-event export",
                      is_earlier=lambda folder: is_earlier_output(folder, "metadata.json", OUTPUT_FILES,
                                                                  _is_export_metadata))


def _write_csv(path, columns, rows):
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def export(sessions, output: Path, *, archive: Path | None = None, replace=False, selection=None,
           ignored_generations=()) -> dict:
    """Write all tables to a temporary folder first; keep the previous export on failure."""
    if not sessions:
        raise ValueError("No sessions to export.")
    _check_destination(output, replace)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(dir=output.parent, prefix=f".{output.name}.", suffix=".tmp"))
    try:
        counts = Counter()
        sensors, conflicts = {}, set()
        with (temporary / "events.csv").open("w", newline="", encoding="utf-8") as inputs, \
                (temporary / "events_with_activity.csv").open("w", newline="", encoding="utf-8") as labelled:
            input_writer = csv.DictWriter(inputs, fieldnames=EVENT_COLUMNS)
            labelled_writer = csv.DictWriter(labelled, fieldnames=[*EVENT_COLUMNS, "true_activity"])
            input_writer.writeheader()
            labelled_writer.writeheader()
            for session in sessions:
                for row, activity in session_events(session):
                    input_writer.writerow(row)
                    labelled_writer.writerow({**row, "true_activity": activity})
                    counts["events"] += 1
                    description = {column: row[column] for column in SENSOR_COLUMNS}
                    if sensors.setdefault((row["house"], row["sensor_id"]), description) != description:
                        conflicts.add((row["house"], row["sensor_id"]))
        activities = [row for session in sessions for row in session_activities(session)]
        _write_csv(temporary / "activities.csv", ACTIVITY_COLUMNS, activities)
        _write_csv(temporary / "sensors.csv", SENSOR_COLUMNS, sensors.values())
        metadata = {
            "format_version": FORMAT_VERSION,
            "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source_archive": str(archive) if archive is not None else None,
            "selection": selection, "ignored_generations": list(ignored_generations),
            "files": {
                "events.csv": "Recognizer inputs: one row per sensor reading change (power: on/off or a change of "
                              f"at least {POWER_EVENT_STEP:.0%} of rated power), without activities. Identifier "
                              "and episode columns describe the row and are not inputs; see columns.",
                "events_with_activity.csv": "The same events with the ground-truth activity, for reading and reports.",
                "activities.csv": "Ground-truth activity intervals.",
                "sensors.csv": "Static semantic description of each sensor.",
            },
            "columns": COLUMN_NOTES,
            "events": counts["events"], "activity_intervals": len(activities),
            # The house changed between sessions: sensors.csv keeps the first description of these
            # sensors, while each events.csv row carries the description of its own session.
            "sensors_described_differently": [{"house": house, "sensor_id": sensor}
                                              for house, sensor in sorted(conflicts)],
            "sessions": [session_summary(session) for session in sessions],
        }
        storage.atomic_json(temporary / "metadata.json", metadata)
        publish(temporary, output, lambda: _check_destination(output, replace))
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return {"events": counts["events"], "activities": len(activities), "sensors": list(sensors.values()),
            "sessions": len(sessions), "conflicts": sorted(conflicts)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export recorded HAR sessions as semantic sensor-event CSV tables.")
    parser.add_argument("--house", action="append", default=[],
                        help="House name or ID to export; repeat for several (default: every house).")
    parser.add_argument("--session", action="append", default=[],
                        help="Session ID to export, of any kind; repeat for several.")
    parser.add_argument("--all-sessions", action="store_true",
                        help="Export every recorded session, not only the latest generation of independent days.")
    parser.add_argument("--partition", choices=("all", "source", "target"), default="all",
                        help="Only sessions recorded for training (source) or evaluation (target).")
    parser.add_argument("--archive", help="Folder of recorded sessions (default: har_data/sessions).")
    parser.add_argument("-o", "--output",
                        help="Destination folder (default: saves/har_datasets/<house>_<date>_<time>).")
    parser.add_argument("--force", action="store_true",
                        help="Replace an earlier export of this script in the destination folder.")
    args = parser.parse_args(argv)

    archive = Path(args.archive).expanduser() if args.archive else Path(storage.DATA_DIR) / "sessions"
    if not archive.is_dir():
        parser.error(f"Session folder not found: {archive}")
    sessions, skipped = read_archive(archive)
    for path, error, _data in skipped:
        print(f"Skipped {path.name}: {error}", file=sys.stderr)
    selected = select_sessions(sessions, houses=args.house, session_ids=set(args.session),
                               partition=args.partition)
    ignored, left_out, others = [], [], Counter()
    if args.session:
        selection = "sessions chosen with --session"
    elif args.all_sessions:
        selection = "every recorded session"
    else:
        selection = "latest generation of independent days of each house"
        invalid = [item for item in skipped if isinstance(item[2], dict)
                   and matches_selection(item[2], houses=args.house, partition=args.partition)]
        houses = {session["house_label"] for session in selected}
        try:
            chosen, ignored = latest_generations(selected, invalid)
        except ValueError as error:
            print(f"Export failed: {error}", file=sys.stderr)
            return 1
        exported = {session["house_label"] for session in chosen}
        left_out = sorted(houses - exported, key=str.casefold)
        others = Counter(session["house_label"] for session in selected
                         if session["house_label"] in exported and _independent_days(session) is None)
        selected = chosen
    for item in ignored:
        print(f"Older generation of {item['house']} left out: {item['days']} days, last created "
              f"{item['created_at']}", file=sys.stderr)
    for house, count in sorted(others.items()):
        print(f"{house}: {count} recorded sessions that are not independent days (Manual recordings or generator "
              "source runs) left out; use --all-sessions to include them.", file=sys.stderr)
    if left_out:
        print(f"No independent days for {', '.join(left_out)}; use --all-sessions to export every recorded "
              "session.", file=sys.stderr)
    if not selected:
        if not left_out:
            houses = Counter(session["house_label"] for session in sessions)
            available = ", ".join(f"{name} ({count})" for name, count in sorted(houses.items())) or "none"
            print(f"No matching sessions. Houses with sessions: {available}.", file=sys.stderr)
        return 1
    if args.output:
        output = Path(args.output).expanduser()
    else:
        names = sorted({session["house_label"] for session in selected})
        label = names[0] if len(names) == 1 else "houses"
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe = "".join(char if char.isalnum() or char in "-_" else "_" for char in label)
        output = PROJECT_ROOT / "saves" / "har_datasets" / f"{safe}_{stamp}"
    try:
        result = export(selected, output, archive=archive, replace=args.force, selection=selection,
                        ignored_generations=ignored)
    except FileExistsError as error:
        parser.error(str(error))
    except (OSError, ValueError) as error:
        print(f"Export failed: {error}", file=sys.stderr)
        return 1
    print(f"Exported {result['events']} events and {result['activities']} activity intervals "
          f"from {result['sessions']} sessions to {output}")
    unplaced = sorted(row["sensor_id"] for row in result["sensors"] if row["room"] in ("unknown", "other"))
    if unplaced:
        print(f"Sensors without a recognized room type: {', '.join(unplaced)}", file=sys.stderr)
    if result["conflicts"]:
        print("Sensors described differently in different sessions (the house was edited between them): "
              + ", ".join(f"{sensor} ({house})" for house, sensor in result["conflicts"])
              + ". sensors.csv keeps the first description; each events.csv row has its own session's.",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
