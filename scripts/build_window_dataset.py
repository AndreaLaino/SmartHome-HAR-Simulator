#!/usr/bin/env python3
"""Build fixed-window feature tables from recorded HAR days.

Each row is one non-overlapping window (60 s by default) of one recorded day.
windows_semantic.csv has the same feature columns for every house: they are
fixed in advance from the shared category dictionary, never from sensor IDs.

- Per device category (Device_Cooking, Device_Computer...): whether a meter
  measures a device of that category, the share of samples with a reading,
  the share of samples with the device on, and the mean and maximum power
  normalized to the device's rated power.
- Per room type and sensor category (kitchen x Sensor_Presence...): whether such
  a sensor exists, the share of samples with a reading, the share of samples
  with the sensor active and the number of activations; temperature uses the
  mean normalized value and its change within the window instead.

A missing sensor differs from a sensor that detects nothing: every group has an
'available' column (0 when the house has no such sensor) and an 'observed'
column (share of samples with a reading). When a group is unavailable or not
observed, its value columns are 0 and those two columns say why.

windows_raw_ids.csv describes the same windows with one group of columns per
original sensor ID and raw values (watts, 0/1), for comparing ID-based inputs
with semantic ones. A sensor that a house does not have is left empty there.

The true activity of each window is the majority label of its samples; it is
ground truth for training and evaluation, not an input. Windows whose majority
is unknown keep an empty activity. Only sessions generated as independent days
are used; each session is one day, which is the unit for train/test splits.

Example:
    python scripts/build_window_dataset.py --house "<house A>" --house "<house B>"
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
import sys
import tempfile

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from har import storage  # noqa: E402
from har.features import ROOMS, _known_categories, _room_at, number  # noqa: E402
from har.temporal import DAY_SECONDS  # noqa: E402
from models import is_fixture  # noqa: E402
from scripts.export_har_dataset import NO_ACTIVITY, _clock_text, _format_number, sensor_reading  # noqa: E402

FORMAT_VERSION = 1
DEFAULT_WINDOW_SECONDS = 60
# A device counts as on above this share of its rated power.
ON_THRESHOLD = 0.05
POWER_CATEGORY = "Sensor_Power"
LEVEL_MEASUREMENTS = {"temperature"}
DEVICE_KEYS = ("available", "observed", "on_fraction", "power_norm_mean", "power_norm_max")
STATE_KEYS = ("available", "observed", "active_fraction", "onsets")
LEVEL_KEYS = ("available", "observed", "mean_norm", "delta_norm")
RAW_KEYS = ("observed", "mean", "max", "active_fraction", "onsets")
ID_COLUMNS = ["house", "house_id", "session_id", "day", "routine_seed", "day_seed", "window", "window_start",
              "window_start_seconds", "samples"]
LABEL_COLUMNS = ["activity", "activity_purity"]
COLUMN_NOTES = {
    "house": "House name. Identifies the row; not a model input.",
    "session_id": "Recorded day. All windows of one session belong to the same day and the same split.",
    "day": "Day number of the independent-days generation, starting at 1.",
    "routine_seed": "Seed given to the routine generator.",
    "day_seed": "Seed of this day's simulation.",
    "window": "Window number within the day, starting at 0.",
    "window_start": "Simulated time of day at the start of the window, HH:MM:SS. Not a feature by default.",
    "window_start_seconds": "The same time in seconds since midnight.",
    "samples": "Number of sensor samples in the window.",
    "activity": f"Ground truth: majority label of the window's samples; '{NO_ACTIVITY}' when the person did "
                "nothing labelled; empty when the majority is unknown. Not a model input.",
    "activity_purity": "Share of the window's samples that carry the majority label.",
    "<Device category>__available": "1 when a meter measures a device of this category in the house, else 0.",
    "<Device category>__observed": "Share of samples with a power reading for this category.",
    "<Device category>__on_fraction": f"Share of observed samples with a device above {ON_THRESHOLD:.0%} "
                                      "of its rated power.",
    "<Device category>__power_norm_mean": "Mean over the window of the highest power/rated power ratio among "
                                          "the category's devices.",
    "<Device category>__power_norm_max": "Maximum of that ratio within the window.",
    "<room>__<Sensor category>__available": "1 when the house has a sensor of this category in this room type.",
    "<room>__<Sensor category>__observed": "Share of samples with a reading from those sensors.",
    "<room>__<Sensor category>__active_fraction": "Share of observed samples in which at least one of those "
                                                  "sensors reads above its minimum (presence, contact, load...).",
    "<room>__<Sensor category>__onsets": "Number of changes from inactive to active, counted from the previous "
                                         "sample, which may belong to the previous window.",
    "<room>__Sensor_Temperature__mean_norm": "Mean temperature scaled to the sensor's configured range.",
    "<room>__Sensor_Temperature__delta_norm": "Last minus first scaled temperature within the window.",
    "<sensor_id>__<key>": "windows_raw_ids.csv only: raw readings of one original sensor (watts for meters).",
}


def feature_columns(catalogue):
    """Semantic feature columns, fixed by the category dictionary and the room types."""
    columns = [f"{category}__{key}" for category in sorted(catalogue["device_categories"]) for key in DEVICE_KEYS]
    for room in ROOMS:
        for category in sorted(catalogue["sensor_categories"]):
            if category == POWER_CATEGORY:
                continue  # Power is described per device category.
            measurement = catalogue["sensor_categories"][category]["measurement"]
            keys = LEVEL_KEYS if measurement in LEVEL_MEASUREMENTS else STATE_KEYS
            columns.extend(f"{room}__{category}__{key}" for key in keys)
    return columns


def _rated_power(device):
    return max(number(device.get("power")), number(device.get("max_consumption")))


def house_layout(frame, catalogue):
    """Group the house's sensors by device category and by room type and sensor category."""
    devices = {device["name"]: device for device in frame.get("devices", [])}
    device_groups, room_groups, raw, unused = {}, {}, {}, []
    for sensor in frame.get("sensors", []):
        categories = _known_categories(sensor, "sensor", catalogue)
        device = devices.get(sensor.get("associated_device"))
        if POWER_CATEGORY in categories:
            if device is None or is_fixture(device):
                unused.append(sensor["name"])  # A meter measuring no electrical device has no category.
                raw[sensor["name"]] = (sensor, 0.0)
                continue
            rated = _rated_power(device)
            raw[sensor["name"]] = (sensor, rated)
            for category in _known_categories(device, "device", catalogue):
                device_groups.setdefault(category, []).append((sensor, rated))
            continue
        raw[sensor["name"]] = (sensor, None)
        room = _room_at(device if device is not None else sensor, frame.get("rooms", []))
        for category in categories:
            room_groups.setdefault((room, category), []).append(sensor)
    return {"device_groups": device_groups, "room_groups": room_groups, "raw": raw, "unused_meters": unused}


def _scaled(value, sensor):
    low, high = number(sensor.get("min_val")), number(sensor.get("max_val"))
    if high > low:
        return min(1.0, max(0.0, (value - low) / (high - low)))
    return float(value > low)


def _power_on(watts, rated):
    return watts > ON_THRESHOLD * rated if rated > 0 else watts > 0


def device_sample(group, observations, catalogue):
    """(observed, on, highest power/rated ratio) for one device category at one sample."""
    readings = [(sensor_reading(sensor, observations, catalogue), rated) for sensor, rated in group]
    readings = [(watts, rated) for watts, rated in readings if watts is not None]
    if not readings:
        return False, False, None
    ratios = [watts / rated for watts, rated in readings if rated > 0]
    return True, any(_power_on(watts, rated) for watts, rated in readings), (max(ratios) if ratios else None)


def room_sample(sensors, observations, catalogue):
    """(observed, active, mean scaled value) for one room/sensor-category group at one sample."""
    readings = [(sensor_reading(sensor, observations, catalogue), sensor) for sensor in sensors]
    readings = [(value, sensor) for value, sensor in readings if value is not None]
    if not readings:
        return False, False, None
    active = any(value > number(sensor.get("min_val")) for value, sensor in readings)
    return True, active, sum(_scaled(value, sensor) for value, sensor in readings) / len(readings)


def raw_sample(sensor, rated, observations, catalogue):
    value = sensor_reading(sensor, observations, catalogue)
    if value is None:
        return False, False, None
    active = _power_on(value, rated) if rated is not None else value > number(sensor.get("min_val"))
    return True, active, value


class _Track:
    """Aggregates one group's samples over a window, remembering the last state for onsets."""

    def __init__(self):
        self.previous = None
        self.reset()

    def reset(self):
        self.count = self.observed = self.active = self.onsets = 0
        self.values = []

    def add(self, observed, active, value):
        self.count += 1
        if not observed:
            return
        self.observed += 1
        self.active += bool(active)
        if self.previous is False and active:
            self.onsets += 1
        self.previous = bool(active)
        if value is not None:
            self.values.append(value)

    def state(self):
        share = self.active / self.observed if self.observed else 0.0
        return {"observed": self.observed / self.count if self.count else 0.0, "active_fraction": share,
                "onsets": self.onsets}


def _majority(tokens):
    """Majority label; ties go to the label seen first. None stands for unknown."""
    counts = Counter(tokens)
    best = max(counts.values())
    label = next(token for token in tokens if counts[token] == best)
    return label, best / len(tokens)


def _label_token(labels):
    if labels is None:
        return None
    return "|".join(sorted(labels)) if labels else NO_ACTIVITY


def session_windows(session, layout, columns, raw_columns, window_seconds):
    """Yield (semantic row, raw row) for each complete window of one recorded day."""
    catalogue = session["catalogue"]
    days = session["generator"]["independent_days"]
    frames = sorted(session["frames"], key=lambda frame: frame["time_seconds"])
    start = frames[0]["time_seconds"]
    clock_offset = (frames[0].get("clock_seconds", start) - start) % DAY_SECONDS
    device_tracks = {category: _Track() for category in layout["device_groups"]}
    room_tracks = {key: _Track() for key in layout["room_groups"]}
    raw_tracks = {name: _Track() for name in layout["raw"]}
    windows = int((frames[-1]["time_seconds"] - start) // window_seconds)
    position = 0
    base = {"house": session["house_label"], "house_id": session["house_id"], "session_id": session["session_id"],
            "day": days["day_index"] + 1, "routine_seed": days["seed"], "day_seed": days["day_seed"]}
    for window in range(windows):
        end = start + (window + 1) * window_seconds
        for track in (*device_tracks.values(), *room_tracks.values(), *raw_tracks.values()):
            track.reset()
        tokens = []
        while position < len(frames) and frames[position]["time_seconds"] < end:
            frame = frames[position]
            observations = frame.get("sensor_states", {})
            tokens.append(_label_token(frame.get("labels")))
            for category, group in layout["device_groups"].items():
                device_tracks[category].add(*device_sample(group, observations, catalogue))
            for key, sensors in layout["room_groups"].items():
                room_tracks[key].add(*room_sample(sensors, observations, catalogue))
            for name, (sensor, rated) in layout["raw"].items():
                raw_tracks[name].add(*raw_sample(sensor, rated, observations, catalogue))
            position += 1
        if not tokens:
            continue
        label, purity = _majority(tokens)
        clock = (clock_offset + start + window * window_seconds) % DAY_SECONDS
        identity = {**base, "window": window, "window_start": _clock_text(clock),
                    "window_start_seconds": _format_number(clock), "samples": len(tokens),
                    "activity": label or "", "activity_purity": _format_number(purity)}
        features = dict.fromkeys(columns, 0)
        for category, track in device_tracks.items():
            values = track.values
            features.update({f"{category}__available": 1, f"{category}__observed": track.state()["observed"],
                             f"{category}__on_fraction": track.state()["active_fraction"],
                             f"{category}__power_norm_mean": sum(values) / len(values) if values else 0.0,
                             f"{category}__power_norm_max": max(values) if values else 0.0})
        for (room, category), track in room_tracks.items():
            prefix = f"{room}__{category}__"
            if f"{prefix}available" not in features:
                raise ValueError(f"No column for {room} {category}; the category dictionary changed.")
            features[f"{prefix}available"] = 1
            if f"{prefix}mean_norm" in features:
                values = track.values
                features.update({f"{prefix}observed": track.state()["observed"],
                                 f"{prefix}mean_norm": sum(values) / len(values) if values else 0.0,
                                 f"{prefix}delta_norm": values[-1] - values[0] if len(values) > 1 else 0.0})
            else:
                features.update({f"{prefix}{key}": value for key, value in track.state().items()})
        raw = dict.fromkeys(raw_columns, "")
        for name, track in raw_tracks.items():
            values = track.values
            raw.update({f"{name}__{key}": value for key, value in track.state().items()})
            raw.update({f"{name}__mean": sum(values) / len(values) if values else 0.0,
                        f"{name}__max": max(values) if values else 0.0})
        yield ({**identity, **{name: _format_number(value) for name, value in features.items()}},
               {**identity, **{name: value if value == "" else _format_number(value) for name, value in raw.items()}})


def read_days(archive: Path, houses=()):
    """Yield independent-day sessions of the selected houses, one at a time, and report skipped files."""
    wanted = {house.casefold() for house in houses}
    for path in sorted({*archive.glob("*.json"), *archive.glob("*/*.json")}):
        try:
            data = storage.read_json(path)
        except (OSError, ValueError, TypeError) as error:
            yield None, (path, str(error))
            continue
        if not isinstance(data, dict):
            continue
        generator = data.get("generator")
        if not (isinstance(generator, dict) and isinstance(generator.get("independent_days"), dict)):
            continue
        if wanted and str(data.get("house_label", "")).casefold() not in wanted and data.get("house_id") not in houses:
            continue
        try:
            yield storage.validate_session(data), None
        except (ValueError, TypeError) as error:
            yield None, (path, str(error))


def _layout_summary(layout):
    return {
        "device_categories": {category: [sensor["name"] for sensor, _ in group]
                              for category, group in sorted(layout["device_groups"].items())},
        "room_sensor_groups": {f"{room}__{category}": [sensor["name"] for sensor in sensors]
                               for (room, category), sensors in sorted(layout["room_groups"].items())},
        "meters_without_device": sorted(layout["unused_meters"]),
    }


def build(archive: Path, output: Path, *, houses=(), window_seconds=DEFAULT_WINDOW_SECONDS, replace=False) -> dict:
    """Write both tables to a temporary folder first; keep a previous dataset on failure."""
    if type(window_seconds) is not int or not 10 <= window_seconds <= 3600:
        raise ValueError("Window length must be an integer between 10 and 3600 seconds.")
    if output.exists() and (not output.is_dir() or (any(output.iterdir()) and not replace)):
        raise FileExistsError(f"{output} already exists; use --force to replace it.")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(dir=output.parent, prefix=f".{output.name}.", suffix=".tmp"))
    try:
        columns = schema = None
        raw_rows, sessions, layouts, skipped, simulations = [], [], {}, [], set()
        counts = Counter()
        with (temporary / "windows_semantic.csv").open("w", newline="", encoding="utf-8") as file:
            writer = None
            for session, problem in read_days(archive, houses):
                if problem is not None:
                    skipped.append({"file": str(problem[0]), "error": problem[1]})
                    continue
                catalogue = session["catalogue"]
                categories = (sorted(catalogue["device_categories"]), sorted(catalogue["sensor_categories"]),
                              {name: catalogue["sensor_categories"][name]["measurement"]
                               for name in catalogue["sensor_categories"]})
                if schema is None:
                    schema, columns = categories, feature_columns(catalogue)
                    writer = csv.DictWriter(file, fieldnames=[*ID_COLUMNS, *LABEL_COLUMNS, *columns])
                    writer.writeheader()
                elif categories != schema:
                    raise ValueError(f"Session {session['session_id']} uses a different category dictionary; "
                                     "the feature columns would differ between sessions.")
                identity = (session["house_id"], session.get("simulation_session_id", session["session_id"]))
                if identity in simulations:
                    raise ValueError(f"Duplicated simulation {identity[1]} in {session['house_label']}.")
                simulations.add(identity)
                layout = house_layout(session["frames"][0], catalogue)
                summary = _layout_summary(layout)
                previous = layouts.setdefault(session["house_label"], summary)
                if previous != summary:
                    raise ValueError(f"The sensors of {session['house_label']} differ between its recorded days.")
                raw_columns = [f"{name}__{key}" for name in sorted(layout["raw"]) for key in RAW_KEYS]
                for row, raw in session_windows(session, layout, columns, raw_columns, window_seconds):
                    writer.writerow(row)
                    raw_rows.append(raw)
                    counts[(session["house_label"], row["activity"] or "unknown")] += 1
                days = session["generator"]["independent_days"]
                sessions.append({"house": session["house_label"], "house_id": session["house_id"],
                                 "session_id": session["session_id"],
                                 "simulation_session_id": session.get("simulation_session_id"),
                                 "day": days["day_index"] + 1, "routine_seed": days["seed"],
                                 "day_seed": days["day_seed"],
                                 "sample_seconds": session["generator"].get("sample_seconds"),
                                 "routine": session["generator"].get("plan", {}).get("name")})
        if not sessions:
            raise ValueError("No independent-day sessions found for the selected houses.")
        raw_names = sorted({key for row in raw_rows for key in row} - set(ID_COLUMNS) - set(LABEL_COLUMNS))
        with (temporary / "windows_raw_ids.csv").open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=[*ID_COLUMNS, *LABEL_COLUMNS, *raw_names], restval="")
            writer.writeheader()
            writer.writerows(raw_rows)
        metadata = {
            "format_version": FORMAT_VERSION,
            "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source_archive": str(archive), "window_seconds": window_seconds, "on_threshold": ON_THRESHOLD,
            "files": {
                "windows_semantic.csv": "One row per window; identical feature columns for every house.",
                "windows_raw_ids.csv": "The same windows described by original sensor IDs and raw values.",
            },
            "rules": [
                "Windows are consecutive and do not overlap; a day's incomplete last window is dropped.",
                "The activity is the majority label of the window's samples; ties go to the earlier label.",
                "An unavailable group has available=0 and value columns 0; an available group without "
                "readings has observed=0 and value columns 0.",
                "Power is normalized to the measured device's rated power; meters without a device are not "
                "part of the semantic features.",
                "Labels, times of day, house and sensor identities are not part of the semantic feature columns.",
            ],
            "columns": COLUMN_NOTES,
            "identity_columns": ID_COLUMNS, "label_columns": LABEL_COLUMNS,
            "feature_columns": columns, "raw_feature_columns": raw_names,
            "houses": layouts,
            "windows": {house: dict(sorted((label, count) for (name, label), count in counts.items() if name == house))
                        for house in sorted(layouts)},
            "sessions": sorted(sessions, key=lambda item: (item["house"].casefold(), item["day"], item["session_id"])),
            "skipped_files": skipped,
        }
        storage.atomic_json(temporary / "metadata.json", metadata)
        previous = None
        if output.exists():
            previous = output.with_name(f".{output.name}.previous")
            shutil.rmtree(previous, ignore_errors=True)
            os.replace(output, previous)
        os.replace(temporary, output)
        if previous is not None:
            shutil.rmtree(previous, ignore_errors=True)
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return metadata


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build fixed-window semantic feature tables from recorded HAR days.")
    parser.add_argument("--house", action="append", default=[],
                        help="House name or ID to include; repeat for several (default: every house).")
    parser.add_argument("--window-seconds", type=int, default=DEFAULT_WINDOW_SECONDS,
                        help=f"Window length in seconds (default: {DEFAULT_WINDOW_SECONDS}).")
    parser.add_argument("--archive", help="Folder of recorded sessions (default: har_data/sessions).")
    parser.add_argument("-o", "--output",
                        help="Destination folder (default: saves/har_datasets/windows_<date>_<time>).")
    parser.add_argument("--force", action="store_true", help="Replace an existing destination folder.")
    args = parser.parse_args(argv)

    archive = Path(args.archive).expanduser() if args.archive else Path(storage.DATA_DIR) / "sessions"
    if not archive.is_dir():
        parser.error(f"Session folder not found: {archive}")
    output = (Path(args.output).expanduser() if args.output else
              PROJECT_ROOT / "saves" / "har_datasets" / f"windows_{datetime.now():%Y%m%d_%H%M%S}")
    try:
        metadata = build(archive, output, houses=args.house, window_seconds=args.window_seconds, replace=args.force)
    except FileExistsError as error:
        parser.error(str(error))
    except (OSError, ValueError) as error:
        print(f"Dataset not built: {error}", file=sys.stderr)
        return 1
    for item in metadata["skipped_files"]:
        print(f"Skipped {Path(item['file']).name}: {item['error']}", file=sys.stderr)
    for house, windows in metadata["windows"].items():
        days = sum(item["house"] == house for item in metadata["sessions"])
        summary = ", ".join(f"{label} {count}" for label, count in windows.items())
        print(f"{house}: {days} days, windows: {summary}")
        unused = metadata["houses"][house]["meters_without_device"]
        if unused:
            print(f"  Meters without a measured device (not in semantic features): {', '.join(unused)}",
                  file=sys.stderr)
    print(f"Saved {len(metadata['feature_columns'])} semantic and {len(metadata['raw_feature_columns'])} raw-ID "
          f"feature columns to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
