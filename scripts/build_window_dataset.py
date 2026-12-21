#!/usr/bin/env python3
"""Build fixed-window feature tables from recorded HAR days.

Each row is one non-overlapping window (60 s by default) of one recorded day.
windows_semantic.csv has the same feature columns for every house: they are
fixed in advance from the shared category dictionary, never from sensor IDs.

Every semantic column is <group>__<Sensor category>__<key>, and each sensor is
described from two views:

- Object view: the group is the category of the object the sensor is linked
  to (Device_Cooking, Device_Toilet...). Meters measure the device's power;
  weight, contact and similar sensors linked to an object describe its use.
  A toilet and a shower in the same bathroom thus have separate columns.
- Room view: the group is the room type of the sensor, or of its linked
  object (kitchen, bathroom...). Meters are included, so a dishwasher in the
  kitchen and a washing machine in the bathroom have separate room columns
  even though both are Device_Cleaning.

Meters (Sensor_Power) report whether a meter exists, the share of samples with
a reading, the share of the window with a device on, the number of switch-ons,
and the mean and maximum power normalized to the device's rated power. Other
sensors report whether one exists, the share of samples with a reading, the
share of the window with a sensor active and the number of activations;
temperature uses its mean normalized value and its change within the window,
and appears only in the room view.
- Object view only, for devices with both a linked meter and a linked contact
  (an appliance door): whether a door is open on a device that has run since
  that door was last closed. It tells unloading (door open after a cycle) from
  loading (door open, no cycle since it was last closed), which otherwise give
  the same readings; each device uses only its own door. It is derived from the
  meter and the contact only and follows the day from its start. The memory is
  unknown at the start of the day and after a missing door reading (a closing
  may have been missed); a missing meter reading also makes "no run yet"
  unknown. It is named under Sensor_Power, so removing meters also removes it.
- Object view only, for objects with a linked contact (the Front Door, an
  appliance door): whether a door is open after someone was detected in the
  house (any presence or weight sensor) while it was closed, since its last
  closing. It tells leaving (detected inside before opening) from entering (the
  house stayed empty after the last closing). The memory freezes while the door
  is open, so a sensor near the door that sees the person at the threshold does
  not count. It is unknown at the start of the day, after a missing door
  reading, and when "nobody seen yet" meets samples without presence readings.
  It is named under Sensor_Presence, so removing presence sensors also removes it.
- For the whole house: the share of the window in which no presence sensor
  detects anyone. It comes from the sensors, not from the routine, so it is
  also 1 when the person is in a room without presence sensors.

Shares of the window count every sample of the window; a sample without a
reading is not counted as on or active.

Context columns follow the features: time of day and weekday, each as sine and
cosine so that 23:59 is close to 00:00. Days have no calendar date, so the
weekday is synthetic: day 1 is a Monday, day 8 the next Monday. Context
columns are not semantic features; experiments add them only in their "_time"
variants.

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
When a house was generated more than once with different settings, only its
most recent generation is used and the others are listed in metadata.json.
Days added later with the same settings (asking for more days) belong to the
same generation; days generated after the house was edited (objects, sensors,
rooms) start a new one. An invalid file of the chosen generation stops the
build rather than leaving its day out. features.md describes every column and
the sensors behind each group. --force replaces only a dataset written earlier
by this script that holds nothing else.

Example:
    python scripts/build_window_dataset.py --house "<house A>" --house "<house B>"
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
import hashlib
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
from har.catalogue import with_later_built_ins  # noqa: E402
from har.features import ROOMS, _known_categories, _room_at, number  # noqa: E402
from har.temporal import DAY_SECONDS  # noqa: E402
from models import is_fixture  # noqa: E402
from scripts.export_har_dataset import (  # noqa: E402
    NO_ACTIVITY, _clock_text, _format_number, independent_day_error, sensor_reading)
from scripts.output_folder import check_destination, is_earlier_output, publish  # noqa: E402

FORMAT_VERSION = 3
DEFAULT_WINDOW_SECONDS = 60
# A device counts as on above this share of its rated power.
ON_THRESHOLD = 0.05
POWER_CATEGORY = "Sensor_Power"
PRESENCE_CATEGORY = "Sensor_Presence"
HOUSE_PRESENCE_COLUMNS = ("house__Sensor_Presence__available", "house__Sensor_Presence__none_fraction")
CONTEXT_COLUMNS = ("time_sin", "time_cos", "weekday_sin", "weekday_cos")
LEVEL_MEASUREMENTS = {"temperature"}
DEVICE_KEYS = ("available", "observed", "on_fraction", "onsets", "power_norm_mean", "power_norm_max")
# Object view only: memory of a device's run since its linked contact last closed.
CYCLE_MEMORY_KEYS = ("door_open_after_cycle_available", "door_open_after_cycle_observed", "door_open_after_cycle_fraction")
RAW_CYCLE_MEMORY_KEYS = ("door_open_after_cycle_observed", "door_open_after_cycle_fraction")
# Object view only: memory of presence in the house since an object's linked contact last closed.
PRESENCE_MEMORY_KEYS = ("door_open_after_presence_available", "door_open_after_presence_observed",
                        "door_open_after_presence_fraction")
RAW_PRESENCE_MEMORY_KEYS = ("door_open_after_presence_observed", "door_open_after_presence_fraction")
# Measurements that show someone in the house.
OCCUPANCY_MEASUREMENTS = {"presence", "weight"}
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
    "<group>__Sensor_Power__available": "1 when a meter measures a device of this category (object view) or in "
                                        "this room type (room view), else 0.",
    "<group>__Sensor_Power__observed": "Share of samples with a power reading for this group.",
    "<group>__Sensor_Power__on_fraction": f"Share of the window's samples with a device above {ON_THRESHOLD:.0%} "
                                          "of its rated power; samples without a reading do not count as on.",
    "<group>__Sensor_Power__onsets": "Number of switch-ons (off to on), counted from the previous sample, which "
                                     "may belong to the previous window.",
    "<group>__Sensor_Power__power_norm_mean": "Mean over the window of the highest power/rated power ratio among "
                                              "the group's devices.",
    "<group>__Sensor_Power__power_norm_max": "Maximum of that ratio within the window.",
    "<group>__Sensor_Power__door_open_after_cycle_available": "Object view only: 1 when a device of this category "
                                                              "has both a meter and a linked contact (its door).",
    "<group>__Sensor_Power__door_open_after_cycle_observed": "Share of samples in which the signal is known: one "
                                                             "such device has its door open after a run, or every "
                                                             "such device has a door reading and, if its door is "
                                                             "open, a known memory of whether it has run since that "
                                                             "door was last closed. "
                                                             "The memory is unknown at the start of the day and "
                                                             "after a missing door reading.",
    "<group>__Sensor_Power__door_open_after_cycle_fraction": "Share of the window's samples in which such a device "
                                                             "has its door open and has run (meter on) since that "
                                                             "door was last closed: 1 while unloading after a cycle, "
                                                             "0 while loading. Derived from the meter and the "
                                                             "contact only.",
    "<group>__Sensor_Presence__door_open_after_presence_available": "Object view only: 1 when an object of this "
                                                                    "category has a linked contact (its door) and "
                                                                    "the house has presence or weight sensors.",
    "<group>__Sensor_Presence__door_open_after_presence_observed": "Share of samples in which the signal is known: "
                                                                   "one such object has its door open after a "
                                                                   "presence, or every such object has a door "
                                                                   "reading and, if its door is open, a known memory "
                                                                   "of whether someone was detected in the house "
                                                                   "while it was closed since its last closing.",
    "<group>__Sensor_Presence__door_open_after_presence_fraction": "Share of the window's samples in which such an "
                                                                   "object has its door open after someone was "
                                                                   "detected in the house (presence or weight "
                                                                   "sensors) while it was closed: 1 when leaving, 0 "
                                                                   "when entering an empty house. Derived from the "
                                                                   "contact and the presence/weight sensors only.",
    "<group>__<Sensor category>__available": "1 when the house has a sensor of this category linked to an object "
                                             "of this category (object view) or in this room type (room view).",
    "<group>__<Sensor category>__observed": "Share of samples with a reading from those sensors.",
    "<group>__<Sensor category>__active_fraction": "Share of the window's samples in which at least one of those "
                                                   "sensors reads above its minimum (presence, contact, load...); "
                                                   "samples without a reading do not count as active.",
    "<group>__<Sensor category>__onsets": "Number of changes from inactive to active, counted from the previous "
                                          "sample, which may belong to the previous window.",
    "<room>__Sensor_Temperature__mean_norm": "Mean temperature scaled to the sensor's configured range.",
    "<room>__Sensor_Temperature__delta_norm": "Last minus first scaled temperature within the window.",
    "house__Sensor_Presence__available": "1 when the house has at least one presence sensor, else 0.",
    "house__Sensor_Presence__none_fraction": "Share of the window's samples in which presence sensors have "
                                             "readings and none detects anyone: the person may be away or in a "
                                             "room without presence sensors. Derived from sensors, not from the "
                                             "routine.",
    "time_sin": "Context, not a semantic feature: sine of the time of day at the window start (24 h period).",
    "time_cos": "Context, not a semantic feature: cosine of the time of day at the window start (24 h period).",
    "weekday_sin": "Context, not a semantic feature: sine of the synthetic weekday (day 1 = Monday, 7 day period).",
    "weekday_cos": "Context, not a semantic feature: cosine of the synthetic weekday (day 1 = Monday, 7 day period).",
    "<sensor_id>__<key>": "windows_raw_ids.csv only: raw readings of one original sensor (watts for meters).",
    "<meter_id>__door_open_after_cycle_<key>": "windows_raw_ids.csv only: the same door-open-after-cycle signal "
                                               "for a meter whose device has a linked contact.",
    "<contact_id>__door_open_after_presence_<key>": "windows_raw_ids.csv only: the same door-open-after-presence "
                                                    "signal for a contact linked to an object.",
}


def _level(category, catalogue):
    return catalogue["sensor_categories"][category]["measurement"] in LEVEL_MEASUREMENTS


def _group_keys(category, catalogue):
    if category == POWER_CATEGORY:
        return DEVICE_KEYS
    return LEVEL_KEYS if _level(category, catalogue) else STATE_KEYS


def feature_columns(catalogue):
    """Semantic feature columns, fixed by the category dictionary and the room types.

    Object view first (device category x sensor category; level measurements such as
    temperature are room-only), then room view (room type x sensor category).
    """
    sensor_categories = sorted(catalogue["sensor_categories"])
    object_categories = [category for category in sensor_categories if not _level(category, catalogue)]
    contacts = any(definition["measurement"] == "contact" for definition in catalogue["sensor_categories"].values())
    devices = set(catalogue["device_categories"])
    columns = []
    for group, categories in ([(device, object_categories) for device in sorted(catalogue["device_categories"])]
                              + [(room, sensor_categories) for room in ROOMS]):
        for category in categories:
            columns.extend(f"{group}__{category}__{key}" for key in _group_keys(category, catalogue))
            if category == POWER_CATEGORY and group in devices and contacts:
                columns.extend(f"{group}__{category}__{key}" for key in CYCLE_MEMORY_KEYS)
            if category == PRESENCE_CATEGORY and group in devices and contacts:
                columns.extend(f"{group}__{category}__{key}" for key in PRESENCE_MEMORY_KEYS)
    if PRESENCE_CATEGORY in catalogue["sensor_categories"]:
        columns.extend(HOUSE_PRESENCE_COLUMNS)
    return columns


def _rated_power(device):
    return max(number(device.get("power")), number(device.get("max_consumption")))


def house_layout(frame, catalogue):
    """Group the house's sensors by (object category or room type, sensor category).

    power_groups hold (meter, rated power) pairs; state_groups hold the other sensors.
    door_cycles holds, for each device with both a meter and a linked contact, its
    contacts, meters and categories (the door-open-after-cycle signal). door_presence
    holds, for each object with a linked contact, its contacts and categories, and
    occupancy_sensors the presence and weight sensors (the door-open-after-presence signal).
    """
    devices = {device["name"]: device for device in frame.get("devices", [])}
    power_groups, state_groups, raw, unused, presence = {}, {}, {}, [], []
    meters_by_device, contacts_by_device, contacts_by_object, occupancy = {}, {}, {}, []
    for sensor in frame.get("sensors", []):
        categories = _known_categories(sensor, "sensor", catalogue)
        device = devices.get(sensor.get("associated_device"))
        objects = _known_categories(device, "device", catalogue) if device is not None else []
        room = _room_at(device if device is not None else sensor, frame.get("rooms", []))
        if POWER_CATEGORY in categories:
            if device is None or is_fixture(device):
                unused.append(sensor["name"])  # A meter measuring no electrical device has no category.
                raw[sensor["name"]] = (sensor, 0.0)
                continue
            rated = _rated_power(device)
            raw[sensor["name"]] = (sensor, rated)
            meters_by_device.setdefault(device["name"], []).append((sensor, rated))
            for group in [*objects, room]:
                power_groups.setdefault((group, POWER_CATEGORY), []).append((sensor, rated))
            continue
        raw[sensor["name"]] = (sensor, None)
        measurements = {catalogue["sensor_categories"][category]["measurement"] for category in categories}
        if device is not None and "contact" in measurements:
            contacts_by_object.setdefault(device["name"], []).append(sensor)
            if not is_fixture(device):
                contacts_by_device.setdefault(device["name"], []).append(sensor)
        if measurements & OCCUPANCY_MEASUREMENTS:
            occupancy.append(sensor)
        if PRESENCE_CATEGORY in categories:
            presence.append(sensor)
        for category in categories:
            groups = [room] if _level(category, catalogue) else [*objects, room]
            for group in groups:
                state_groups.setdefault((group, category), []).append(sensor)
    door_cycles = {name: {"contacts": contacts_by_device[name], "meters": meters,
                          "categories": _known_categories(devices[name], "device", catalogue)}
                   for name, meters in sorted(meters_by_device.items()) if name in contacts_by_device}
    door_presence = ({name: {"contacts": contacts,
                             "categories": _known_categories(devices[name], "device", catalogue)}
                      for name, contacts in sorted(contacts_by_object.items())} if occupancy else {})
    return {"power_groups": power_groups, "state_groups": state_groups, "raw": raw, "unused_meters": unused,
            "presence_sensors": presence, "door_cycles": door_cycles, "door_presence": door_presence,
            "occupancy_sensors": occupancy}


def _scaled(value, sensor):
    low, high = number(sensor.get("min_val")), number(sensor.get("max_val"))
    if high > low:
        return min(1.0, max(0.0, (value - low) / (high - low)))
    return float(value > low)


def _power_on(watts, rated):
    return watts > ON_THRESHOLD * rated if rated > 0 else watts > 0


def device_sample(group, observations, catalogue):
    """(observed, on, highest power/rated ratio) for one group of meters at one sample."""
    readings = [(sensor_reading(sensor, observations, catalogue), rated) for sensor, rated in group]
    readings = [(watts, rated) for watts, rated in readings if watts is not None]
    if not readings:
        return False, False, None
    ratios = [watts / rated for watts, rated in readings if rated > 0]
    return True, any(_power_on(watts, rated) for watts, rated in readings), (max(ratios) if ratios else None)


def room_sample(sensors, observations, catalogue):
    """(observed, active, mean scaled value) for one group of non-power sensors at one sample."""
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
        share = self.active / self.count if self.count else 0.0
        return {"observed": self.observed / self.count if self.count else 0.0, "active_fraction": share,
                "onsets": self.onsets}


class _DoorCycle:
    """One device's door state and whether it has run since that door last closed.

    Closing the door (open to closed) sets "ran" to False; a meter reading above
    the on threshold sets it to True. Everything is unknown (None) at the start
    of the day. A missing door reading makes both unknown, since a closing may
    have been missed; a missing meter reading turns a known "not yet run" into
    unknown, since a run may have been missed. Only sensor readings are used.
    """

    def __init__(self):
        self.ran = None
        self.open = None

    def update(self, is_open, running):
        if is_open is None:
            self.open = self.ran = None
            return
        if self.open is True and is_open is False:
            self.ran = False
        self.open = is_open
        if running is True:
            self.ran = True
        elif running is None and self.ran is False:
            self.ran = None

    def sample(self):
        """(observed, door open after a run) for this sample."""
        return (self.open is not None and (self.open is False or self.ran is not None),
                self.open is True and self.ran is True)


class _DoorPresence:
    """One object's door state and whether someone was detected in the house while it was closed.

    Closing the door (open to closed) sets "seen" to False; a presence or weight
    reading above its minimum while the door is closed sets it to True. While the
    door is open the memory is frozen, so the person at the threshold does not
    count. Everything is unknown at the start of the day; a missing door reading
    makes both unknown; samples without any presence reading turn a known
    "nobody seen" into unknown. Only sensor readings are used.
    """

    def __init__(self):
        self.seen = None
        self.open = None

    def update(self, is_open, someone):
        if is_open is None:
            self.open = self.seen = None
            return
        closing = self.open is True and is_open is False
        self.open = is_open
        if is_open:
            return
        if closing:
            self.seen = False
        if someone is True:
            self.seen = True
        elif someone is None and self.seen is False:
            self.seen = None

    def sample(self):
        """(observed, door open after a presence) for this sample."""
        return (self.open is not None and (self.open is False or self.seen is not None),
                self.open is True and self.seen is True)


def contact_open(contacts, observations, catalogue):
    """Whether any of an object's contacts is open; None when none has a reading."""
    readings = [(sensor_reading(sensor, observations, catalogue), sensor) for sensor in contacts]
    states = [value > number(sensor.get("min_val")) for value, sensor in readings if value is not None]
    return any(states) if states else None


def door_cycle_sample(item, observations, catalogue):
    """(door open, device on) for one device with a meter and a contact; None when unread."""
    readings = [(sensor_reading(sensor, observations, catalogue), sensor) for sensor in item["contacts"]]
    states = [value > number(sensor.get("min_val")) for value, sensor in readings if value is not None]
    observed, running, _ratio = device_sample(item["meters"], observations, catalogue)
    return (any(states) if states else None), (running if observed else None)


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
    power_tracks = {key: _Track() for key in layout["power_groups"]}
    state_tracks = {key: _Track() for key in layout["state_groups"]}
    raw_tracks = {name: _Track() for name in layout["raw"]}
    door_cycles = layout.get("door_cycles", {})
    memories = {name: _DoorCycle() for name in door_cycles}  # Kept for the whole day, across windows.
    cycle_tracks = {category: _Track() for item in door_cycles.values() for category in item["categories"]}
    raw_cycle_tracks = {meter["name"]: _Track() for item in door_cycles.values() for meter, _rated in item["meters"]}
    door_presence, occupancy = layout.get("door_presence", {}), layout.get("occupancy_sensors", [])
    presence_memories = {name: _DoorPresence() for name in door_presence}  # Kept for the whole day.
    presence_tracks = {category: _Track() for item in door_presence.values() for category in item["categories"]}
    raw_presence_tracks = {sensor["name"]: _Track() for item in door_presence.values() for sensor in item["contacts"]}
    presence = layout["presence_sensors"]
    windows = int((frames[-1]["time_seconds"] - start) // window_seconds)
    position = 0
    base = {"house": session["house_label"], "house_id": session["house_id"], "session_id": session["session_id"],
            "day": days["day_index"] + 1, "routine_seed": days["seed"], "day_seed": days["day_seed"]}
    for window in range(windows):
        end = start + (window + 1) * window_seconds
        for track in (*power_tracks.values(), *state_tracks.values(), *raw_tracks.values(),
                      *cycle_tracks.values(), *raw_cycle_tracks.values(),
                      *presence_tracks.values(), *raw_presence_tracks.values()):
            track.reset()
        tokens, nobody = [], 0
        while position < len(frames) and frames[position]["time_seconds"] < end:
            frame = frames[position]
            observations = frame.get("sensor_states", {})
            tokens.append(_label_token(frame.get("labels")))
            for key, group in layout["power_groups"].items():
                power_tracks[key].add(*device_sample(group, observations, catalogue))
            for key, sensors in layout["state_groups"].items():
                state_tracks[key].add(*room_sample(sensors, observations, catalogue))
            for name, (sensor, rated) in layout["raw"].items():
                raw_tracks[name].add(*raw_sample(sensor, rated, observations, catalogue))
            states = {}
            for name, item in door_cycles.items():
                memories[name].update(*door_cycle_sample(item, observations, catalogue))
                states[name] = memories[name].sample()
            for category, track in cycle_tracks.items():
                members = [states[name] for name, item in door_cycles.items() if category in item["categories"]]
                # Each device answers for its own door: another device's finished cycle never marks this one.
                # The group is known when one device is known active or every device is known.
                active = any(item_active for _observed, item_active in members)
                track.add(active or all(observed for observed, _active in members), active, None)
            for name, item in door_cycles.items():
                for meter, _rated in item["meters"]:
                    raw_cycle_tracks[meter["name"]].add(*states[name], None)
            if door_presence:
                observed_someone, someone, _value = room_sample(occupancy, observations, catalogue)
                someone = someone if observed_someone else None
                presence_states = {}
                for name, item in door_presence.items():
                    presence_memories[name].update(contact_open(item["contacts"], observations, catalogue), someone)
                    presence_states[name] = presence_memories[name].sample()
                for category, track in presence_tracks.items():
                    members = [presence_states[name] for name, item in door_presence.items()
                               if category in item["categories"]]
                    active = any(item_active for _observed, item_active in members)
                    track.add(active or all(observed for observed, _active in members), active, None)
                for name, item in door_presence.items():
                    for contact in item["contacts"]:
                        raw_presence_tracks[contact["name"]].add(*presence_states[name], None)
            if presence:
                observed, active, _value = room_sample(presence, observations, catalogue)
                nobody += observed and not active
            position += 1
        if not tokens:
            continue
        label, purity = _majority(tokens)
        clock = (clock_offset + start + window * window_seconds) % DAY_SECONDS
        identity = {**base, "window": window, "window_start": _clock_text(clock),
                    "window_start_seconds": _format_number(clock), "samples": len(tokens),
                    "activity": label or "", "activity_purity": _format_number(purity)}
        features = dict.fromkeys(columns, 0)
        for (group, category), track in power_tracks.items():
            prefix, values, state = f"{group}__{category}__", track.values, track.state()
            if f"{prefix}available" not in features:
                raise ValueError(f"No column for {group} {category}; the category dictionary changed.")
            features.update({f"{prefix}available": 1, f"{prefix}observed": state["observed"],
                             f"{prefix}on_fraction": state["active_fraction"], f"{prefix}onsets": state["onsets"],
                             f"{prefix}power_norm_mean": sum(values) / len(values) if values else 0.0,
                             f"{prefix}power_norm_max": max(values) if values else 0.0})
        for group, track in cycle_tracks.items():
            prefix, state = f"{group}__{POWER_CATEGORY}__door_open_after_cycle_", track.state()
            if f"{prefix}available" not in features:
                raise ValueError(f"No door-open-after-cycle column for {group}; the category dictionary changed.")
            features.update({f"{prefix}available": 1, f"{prefix}observed": state["observed"],
                             f"{prefix}fraction": state["active_fraction"]})
        for group, track in presence_tracks.items():
            prefix, state = f"{group}__{PRESENCE_CATEGORY}__door_open_after_presence_", track.state()
            if f"{prefix}available" not in features:
                raise ValueError(f"No door-open-after-presence column for {group}; the category dictionary changed.")
            features.update({f"{prefix}available": 1, f"{prefix}observed": state["observed"],
                             f"{prefix}fraction": state["active_fraction"]})
        for (group, category), track in state_tracks.items():
            prefix = f"{group}__{category}__"
            if f"{prefix}available" not in features:
                raise ValueError(f"No column for {group} {category}; the category dictionary changed.")
            features[f"{prefix}available"] = 1
            if f"{prefix}mean_norm" in features:
                values = track.values
                features.update({f"{prefix}observed": track.state()["observed"],
                                 f"{prefix}mean_norm": sum(values) / len(values) if values else 0.0,
                                 f"{prefix}delta_norm": values[-1] - values[0] if len(values) > 1 else 0.0})
            else:
                features.update({f"{prefix}{key}": value for key, value in track.state().items()})
        if presence and HOUSE_PRESENCE_COLUMNS[0] in features:
            features.update(dict(zip(HOUSE_PRESENCE_COLUMNS, (1, nobody / len(tokens)))))
        time_angle, weekday_angle = 2 * math.pi * clock / DAY_SECONDS, 2 * math.pi * (days["day_index"] % 7) / 7
        context = dict(zip(CONTEXT_COLUMNS, (math.sin(time_angle), math.cos(time_angle),
                                             math.sin(weekday_angle), math.cos(weekday_angle))))
        raw = dict.fromkeys(raw_columns, "")
        for name, track in raw_tracks.items():
            values = track.values
            raw.update({f"{name}__{key}": value for key, value in track.state().items()})
            raw.update({f"{name}__mean": sum(values) / len(values) if values else 0.0,
                        f"{name}__max": max(values) if values else 0.0})
        for name, track in raw_cycle_tracks.items():
            state = track.state()
            raw.update({f"{name}__door_open_after_cycle_observed": state["observed"],
                        f"{name}__door_open_after_cycle_fraction": state["active_fraction"]})
        for name, track in raw_presence_tracks.items():
            state = track.state()
            raw.update({f"{name}__door_open_after_presence_observed": state["observed"],
                        f"{name}__door_open_after_presence_fraction": state["active_fraction"]})
        yield ({**identity, **{name: _format_number(value) for name, value in {**features, **context}.items()}},
               {**identity, **{name: value if value == "" else _format_number(value) for name, value in raw.items()}})


def _independent_days(archive: Path, houses=()):
    """Yield (path, data or None, error or None) for the selected houses' independent-day files."""
    wanted = {house.casefold() for house in houses}
    for path in sorted({*archive.glob("*.json"), *archive.glob("*/*.json")}):
        try:
            data = storage.read_json(path)
        except (OSError, ValueError, TypeError) as error:
            yield path, None, str(error)
            continue
        if not isinstance(data, dict):
            continue
        generator = data.get("generator")
        if not (isinstance(generator, dict) and isinstance(generator.get("independent_days"), dict)):
            continue
        if wanted and str(data.get("house_label", "")).casefold() not in wanted and data.get("house_id") not in houses:
            continue
        yield path, data, None


def house_signature(session):
    """Fingerprint of the house as recorded in a day's first frame: objects, sensors, rooms and PIR coverage.

    Readings are left out, so every day generated from the same house has the same fingerprint,
    and days generated after the house was edited (a moved sensor, another rated power) do not.
    Works on stored files as they are, including the compact frame encoding.
    """
    frames = session.get("frames")
    first = frames[0] if isinstance(frames, list) and frames and isinstance(frames[0], dict) else {}
    if "frame_encoding" in session:
        first = first.get("set") if isinstance(first.get("set"), dict) else {}

    def without(items, fields):
        items = items if isinstance(items, list) else []
        return sorted(({key: value for key, value in item.items() if key not in fields}
                       for item in items if isinstance(item, dict)), key=lambda item: json.dumps(item, sort_keys=True))

    scene = {"devices": without(first.get("devices"), ("state",)),
             "sensors": without(first.get("sensors"), ("state", "consumption")),
             "rooms": without(first.get("rooms"), ()), "pir_context": first.get("pir_context")}
    return hashlib.sha256(json.dumps(scene, sort_keys=True).encode("utf-8")).hexdigest()


def generation_key(session):
    """House identity, house configuration and settings shared by the days of one generation.

    All settings but the day number, the day seed, the number of days requested and the routine's
    name and assumptions: asking for more days with the same settings reuses the saved days and
    adds new ones to the same generation.
    Day seeds depend on the house identity, so a house given a new identity starts a new
    generation, and so do days sampled at another interval, with other starting temperatures,
    or after the house was edited. Walls and doors count only through the recorded PIR coverage.
    """
    generator = session["generator"]
    settings = {key: value for key, value in generator["independent_days"].items()
                if key not in ("day_index", "day_seed", "count")}
    # The routine's name and assumptions do not change any observation: days the generator
    # reused under a renamed routine stay in the same generation as the new ones.
    if isinstance(settings.get("original_plan"), dict):
        settings["original_plan"] = {key: value for key, value in settings["original_plan"].items()
                                     if key not in ("name", "assumptions")}
    return json.dumps({"house_id": session.get("house_id"), "house_signature": house_signature(session),
                       "sample_seconds": generator.get("sample_seconds"),
                       "temperature_simulation": generator.get("temperature_simulation"), **settings}, sort_keys=True)


def choose_generations(sessions):
    """Most recent generation of each house among independent-day sessions, and a summary of the older ones."""
    found = {}
    for data in sessions:
        entry = found.setdefault(str(data.get("house_label")), {}).setdefault(
            generation_key(data), {"days": 0, "created_at": ""})
        entry["days"] += 1
        entry["created_at"] = max(entry["created_at"], str(data.get("created_at", "")))
    chosen, ignored = {}, []
    for house, generations in found.items():
        chosen[house] = max(generations, key=lambda key: generations[key]["created_at"])
        for key, entry in generations.items():
            if key != chosen[house]:
                settings = json.loads(key)
                settings.pop("original_plan", None)
                ignored.append({"house": house, "days": entry["days"], "created_at": entry["created_at"],
                                "settings": settings})
    return chosen, sorted(ignored, key=lambda item: (item["house"].casefold(), item["created_at"]))


def invalid_day_message(path: Path, house: str, error) -> str:
    return (f"{path.name} belongs to the most recent generation of independent days of {house} but is not a valid "
            f"session ({error}). Repair it or move it out of the session folder, so that no day is left out.")


def latest_generations(archive: Path, houses=()):
    """Most recent generation of each house in the archive, and a summary of the older ones that are left out."""
    return choose_generations(data for _path, data, error in _independent_days(archive, houses) if error is None)


def read_days(archive: Path, houses=(), generations=None):
    """Yield independent-day sessions of the selected houses, one at a time, and report skipped files.

    With generations ({house: generation key}), other generations are left out, and an invalid
    day of a chosen generation stops the build rather than leaving that day out.
    """
    for path, data, error in _independent_days(archive, houses):
        if error is not None:
            yield None, (path, error)
            continue
        try:
            session = storage.validate_session(data)
            problem = independent_day_error(session)
            if problem is not None:
                raise ValueError(f"Independent day not usable: {problem}")
        except (ValueError, TypeError) as error:
            house = str(data.get("house_label"))
            if generations is not None and generations.get(house) == generation_key(data):
                raise ValueError(invalid_day_message(path, house, error)) from None
            yield None, (path, str(error))
            continue
        if generations is None or generations.get(session["house_label"]) == generation_key(session):
            yield session, None


def _layout_summary(layout):
    groups = {key: [sensor["name"] for sensor, _ in group] for key, group in layout["power_groups"].items()}
    groups.update({key: [sensor["name"] for sensor in sensors] for key, sensors in layout["state_groups"].items()})

    def view(rooms):
        return {f"{group}__{category}": sorted(sensors)
                for (group, category), sensors in sorted(groups.items()) if (group in ROOMS) == rooms}

    cycles = {}
    for item in layout.get("door_cycles", {}).values():
        for category in item["categories"]:
            cycles.setdefault(f"{category}__{POWER_CATEGORY}__door_open_after_cycle", []).extend(
                [meter["name"] for meter, _rated in item["meters"]] + [sensor["name"] for sensor in item["contacts"]])
    presence = {}
    if layout.get("door_presence"):
        occupancy = [sensor["name"] for sensor in layout.get("occupancy_sensors", [])]
        for item in layout["door_presence"].values():
            for category in item["categories"]:
                presence.setdefault(f"{category}__{PRESENCE_CATEGORY}__door_open_after_presence", set()).update(
                    [sensor["name"] for sensor in item["contacts"]] + occupancy)
    return {"object_groups": view(False), "room_groups": view(True),
            "door_cycle_groups": {group: sorted(sensors) for group, sensors in sorted(cycles.items())},
            "door_presence_groups": {group: sorted(sensors) for group, sensors in sorted(presence.items())},
            "meters_without_device": sorted(layout["unused_meters"])}


def _table(rows, header=("Column", "Meaning")):
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(str(cell).replace("|", "\\|") for cell in row) + " |" for row in rows]
    return lines


def features_markdown(metadata):
    """Readable description of the dataset's columns and of the sensors behind each group."""
    notes, houses = metadata["columns"], metadata["houses"]
    columns = metadata["feature_columns"]
    present = {group for house in houses.values() for view in ("object_groups", "room_groups")
               for group in house[view]}
    cycles = {group for house in houses.values() for key in ("door_cycle_groups", "door_presence_groups")
              for group in house.get(key, {})}
    used = {column for column in columns if column.rsplit("__", 1)[0] in present
            and "__door_open_after_" not in column}
    used |= {column for column in columns if column.rsplit("_", 1)[0] in cycles}
    used |= {column for column in columns if column.startswith("house__")}
    lines = [
        "# Window dataset: columns and features", "",
        f"Built {metadata['built_at']} with {metadata['window_seconds']} s windows. A device counts as on above "
        f"{metadata['on_threshold']:.0%} of its rated power.", "",
        "## Where things are", "",
        "- `windows_semantic.csv`: one row per window. Its columns, in order, are identity, label, semantic "
        "features and context (time) columns, described below. Columns are identical for every house.",
        "- `windows_raw_ids.csv`: the same windows described by original sensor IDs (input of experiment E3).",
        "- `metadata.json`: the same descriptions in machine-readable form, the sessions used and the window counts.",
        "- The `report.md` of `scripts/run_har_experiments.py` shows only results; the inputs of each experiment "
        "are listed at the end of this file.", "",
        "## Days and windows per house", "",
    ]
    lines += _table([(house, sum(item["house"] == house for item in metadata["sessions"]),
                      ", ".join(f"{label or 'unknown'} {count}" for label, count in metadata["windows"][house].items()))
                     for house in metadata["windows"]], ("House", "Days", "Windows per activity"))
    if metadata.get("ignored_generations"):
        lines += ["", "Older generations left out: " + "; ".join(
            f"{item['house']} ({item['days']} days, created {item['created_at']})"
            for item in metadata["ignored_generations"]) + "."]
    lines += ["", "## 1. Identity and label (never model inputs)", ""]
    lines += _table([(column, notes.get(column, "")) for column in
                     [*metadata["identity_columns"], *metadata["label_columns"]]])
    lines += ["", "## 2. Semantic features", "",
              f"{len(columns)} columns, fixed in advance by the category dictionary. {len(used)} of them come from "
              "sensors that at least one house has; the others are always 0 here and stay for other houses. "
              "An `available` column of 0 means the house has no such sensor; `observed` 0 means it is installed "
              "but has no readings.", "",
              "Every column is `<group>__<Sensor category>__<key>`. Each sensor appears in two views: in the "
              "object view the group is the category of the object it is linked to (a meter's device, the "
              "fixture under a weight sensor...); in the room view it is the room type. Sensors not linked to an "
              "object (such as PIRs) and temperature appear only in the room view.", "",
              "Keys of meters (`Sensor_Power`):", ""]
    lines += _table([(f"`{key}`", notes[f"<group>__Sensor_Power__{key}"]) for key in (*DEVICE_KEYS, *CYCLE_MEMORY_KEYS)],
                    ("Key", "Meaning"))
    lines += ["", "Keys of other sensors (temperature uses `mean_norm` and `delta_norm` instead of "
              "`active_fraction` and `onsets`):", ""]
    lines += _table([(f"`{key}`", notes.get(f"<group>__<Sensor category>__{key}")
                      or notes.get(f"<room>__Sensor_Temperature__{key}", ""))
                     for key in dict.fromkeys([*STATE_KEYS, *LEVEL_KEYS])], ("Key", "Meaning"))
    lines += ["", "Extra keys of the object view's `Sensor_Presence` group (objects with a linked contact):", ""]
    lines += _table([(f"`{key}`", notes[f"<group>__Sensor_Presence__{key}"]) for key in PRESENCE_MEMORY_KEYS],
                    ("Key", "Meaning"))
    for title, view, label in (("2a. Object view", "object_groups", "Object and sensor category"),
                               ("2b. Room view", "room_groups", "Room and sensor category")):
        shown = sorted({group for house in houses.values() for group in house[view]})
        lines += ["", f"### {title}", "", "Sensors of each group in each house (groups that no house has are "
                  "omitted; their columns are always 0):", ""]
        lines += _table([(group, *(", ".join(houses[house][view].get(group, [])) or "-" for house in houses))
                         for group in shown], (label, *houses))
    for key, title in (("door_cycle_groups", "Meters and contacts behind the door-open-after-cycle signal "
                                             "(`door_open_after_cycle_*`):"),
                       ("door_presence_groups", "Contacts and presence/weight sensors behind the "
                                                "door-open-after-presence signal (`door_open_after_presence_*`):")):
        shown = sorted({group for house in houses.values() for group in house.get(key, {})})
        if shown:
            lines += ["", title, ""]
            lines += _table([(group, *(", ".join(houses[house].get(key, {}).get(group, [])) or "-"
                                       for house in houses)) for group in shown], ("Group", *houses))
    house_columns = [column for column in columns if column.startswith("house__")]
    if house_columns:
        lines += ["", "### 2c. Whole house", ""]
        lines += _table([(column, notes[column]) for column in house_columns])
    lines += ["", "## 3. Context columns (time)", "",
              "Not semantic features: experiments add them only in the `_time` variants.", ""]
    lines += _table([(column, notes[column]) for column in metadata.get("context_columns", [])])
    lines += ["", "## 4. Raw-ID table", "",
              "`windows_raw_ids.csv` has, for each original sensor, `<sensor_id>__<key>` with key "
              + ", ".join(f"`{key}`" for key in RAW_KEYS) + ": raw values (watts for meters, 0/1 for presence). "
              "A meter whose device has a linked contact also has "
              + ", ".join(f"`{key}`" for key in RAW_CYCLE_MEMORY_KEYS) + ", and a contact linked to an object "
              + ", ".join(f"`{key}`" for key in RAW_PRESENCE_MEMORY_KEYS) + ". "
              "A sensor that the house does not have is left empty.", "",
              "## 5. Inputs of the experiments (scripts/run_har_experiments.py)", ""]
    lines += _table([
        ("`semantic`", "E1/E2", "Semantic features (sections 2a-2c)."),
        ("`raw_ids`", "E3", "Raw-ID columns of the training house's sensors (section 4)."),
        ("`semantic_no_power`", "E4", "Semantic features with every `Sensor_Power` column set to 0."),
        ("`semantic_no_presence`", "E4", "Semantic features with every `Sensor_Presence` column set to 0."),
        ("`<input>_time`", "same", "The same input plus the context columns of section 3."),
    ], ("Input", "Experiment", "Columns"))
    return "\n".join(lines) + "\n"


OUTPUT_FILES = ("windows_semantic.csv", "windows_raw_ids.csv", "features.md")


def _is_dataset_metadata(metadata) -> bool:
    files = metadata.get("files")
    return (type(metadata.get("format_version")) is int and "built_at" in metadata
            and isinstance(metadata.get("feature_columns"), list)
            and isinstance(files, dict) and "windows_semantic.csv" in files)


def _check_destination(output: Path, replace: bool) -> None:
    """A destination must be new or empty; --force replaces only an earlier dataset of this script."""
    check_destination(output, replace, description="a window dataset",
                      is_earlier=lambda folder: is_earlier_output(folder, "metadata.json", OUTPUT_FILES,
                                                                  _is_dataset_metadata))


def build(archive: Path, output: Path, *, houses=(), window_seconds=DEFAULT_WINDOW_SECONDS, replace=False) -> dict:
    """Write both tables to a temporary folder first; keep a previous dataset on failure."""
    if type(window_seconds) is not int or not 10 <= window_seconds <= 3600:
        raise ValueError("Window length must be an integer between 10 and 3600 seconds.")
    _check_destination(output, replace)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(dir=output.parent, prefix=f".{output.name}.", suffix=".tmp"))
    try:
        columns = schema = None
        raw_rows, sessions, layouts, skipped, simulations, day_numbers = [], [], {}, [], set(), set()
        counts = Counter()
        generations, ignored = latest_generations(archive, houses)
        with (temporary / "windows_semantic.csv").open("w", newline="", encoding="utf-8") as file:
            writer = None
            for session, problem in read_days(archive, houses, generations):
                if problem is not None:
                    skipped.append({"file": str(problem[0]), "error": problem[1]})
                    continue
                # Days recorded before a built-in category existed cannot use it: in memory only, add
                # such later built-ins so that older and newer days of a house share one column set.
                catalogue = session["catalogue"] = with_later_built_ins(session["catalogue"])
                categories = (sorted(catalogue["device_categories"]), sorted(catalogue["sensor_categories"]),
                              {name: catalogue["sensor_categories"][name]["measurement"]
                               for name in catalogue["sensor_categories"]})
                if schema is None:
                    schema, columns = categories, feature_columns(catalogue)
                    writer = csv.DictWriter(file, fieldnames=[*ID_COLUMNS, *LABEL_COLUMNS, *columns,
                                                              *CONTEXT_COLUMNS])
                    writer.writeheader()
                elif categories != schema:
                    raise ValueError(f"Session {session['session_id']} uses a different category dictionary; "
                                     "the feature columns would differ between sessions.")
                identity = (session["house_id"], session.get("simulation_session_id", session["session_id"]))
                if identity in simulations:
                    raise ValueError(f"Duplicated simulation {identity[1]} in {session['house_label']}.")
                simulations.add(identity)
                day_number = (session["house_label"], session["generator"]["independent_days"]["day_index"])
                if day_number in day_numbers:
                    raise ValueError(f"{session['house_label']} has day {day_number[1] + 1} more than once: the days "
                                     "were generated twice with the same settings. Move one generation out of the "
                                     "session folder or use --archive.")
                day_numbers.add(day_number)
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
                "features.md": "Readable description of every column and of each house's sensor groups.",
            },
            "rules": [
                "Windows are consecutive and do not overlap; a day's incomplete last window is dropped.",
                "The activity is the majority label of the window's samples; ties go to the earlier label.",
                "An unavailable group has available=0 and value columns 0; an available group without "
                "readings has observed=0 and value columns 0.",
                "Power is normalized to the measured device's rated power; meters without a device are not "
                "part of the semantic features.",
                "Shares of the window count all its samples; a sample without a reading is not on or active.",
                "Labels, house and sensor identities are not part of the semantic feature columns.",
                "Time of day and the synthetic weekday (day 1 = Monday) are context columns, separate from the "
                "semantic features.",
                "Only the most recent generation of independent days of each house is used.",
            ],
            "columns": COLUMN_NOTES,
            "identity_columns": ID_COLUMNS, "label_columns": LABEL_COLUMNS,
            "feature_columns": columns, "context_columns": list(CONTEXT_COLUMNS), "raw_feature_columns": raw_names,
            "houses": layouts,
            "windows": {house: dict(sorted((label, count) for (name, label), count in counts.items() if name == house))
                        for house in sorted(layouts)},
            "sessions": sorted(sessions, key=lambda item: (item["house"].casefold(), item["day"], item["session_id"])),
            "skipped_files": skipped, "ignored_generations": ignored,
        }
        storage.atomic_json(temporary / "metadata.json", metadata)
        (temporary / "features.md").write_text(features_markdown(metadata), encoding="utf-8")
        publish(temporary, output, lambda: _check_destination(output, replace))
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
    parser.add_argument("--force", action="store_true",
                        help="Replace an earlier dataset of this script in the destination folder.")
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
    for item in metadata["ignored_generations"]:
        print(f"Older generation of {item['house']} left out: {item['days']} days, last created "
              f"{item['created_at']}", file=sys.stderr)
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
