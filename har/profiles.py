"""Person profiles: one person's weekly routine and activity history across houses.

Routine consistency belongs to the person, not to a house. Days generated or
imported in any house are merged into one activity file per profile; every
row keeps the house it came from, so results can also be filtered by house.
A date already in the profile is overwritten, skipped or added to, as chosen.
"""

import csv
from datetime import datetime, timedelta
import io
from pathlib import Path
from uuid import uuid4

from har import storage
from har.consistency import REPORT_KIND, _timestamp, consistency_report, days_from_events

PROFILE_KIND = "person-profile"
ACTIVITY_FIELDS = ("activity", "start", "end", "house_id", "house_label", "source")
MERGE_POLICIES = ("overwrite", "skip", "add")
DEFAULT_SETTINGS = {"days": 28, "time_shift_minutes": 15, "skip_chance": 0.0, "seed": 42, "tolerance_minutes": 15}
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def profiles_dir():
    return Path(storage.DATA_DIR) / "profiles"


def profile_dir(profile_id):
    return profiles_dir() / storage.safe_identifier(profile_id)


def validate_profile_name(name):
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80 or any(c in name for c in "\r\n"):
        raise ValueError("Enter a profile name of up to 80 characters on one line.")
    return " ".join(name.split())


# Profiles ---------------------------------------------------------------------

def load_profile(profile_id):
    data = storage.read_json(profile_dir(profile_id) / "profile.json")
    if data.get("kind") != PROFILE_KIND or data.get("schema_version") != 1 or data.get("profile_id") != profile_id:
        raise ValueError("Invalid person profile.")
    data["name"] = validate_profile_name(data.get("name"))
    settings = dict(DEFAULT_SETTINGS)
    settings.update(data.get("settings") if isinstance(data.get("settings"), dict) else {})
    data["settings"] = settings
    return data


def save_profile(profile):
    storage.atomic_json(profile_dir(profile["profile_id"]) / "profile.json", profile)


def list_profiles():
    """Readable profiles sorted by name; unreadable folders are skipped, never removed."""
    try:
        folders = [path for path in profiles_dir().iterdir() if path.is_dir()]
    except OSError:
        return []
    result = []
    for folder in folders:
        try:
            profile = load_profile(folder.name)
        except (OSError, ValueError, TypeError):
            continue
        result.append({"profile_id": profile["profile_id"], "name": profile["name"]})
    return sorted(result, key=lambda item: (item["name"].casefold(), item["profile_id"]))


def create_profile(name):
    name = validate_profile_name(name)
    if any(item["name"].casefold() == name.casefold() for item in list_profiles()):
        raise ValueError(f"A profile named {name} already exists.")
    profile = {"schema_version": 1, "kind": PROFILE_KIND, "profile_id": uuid4().hex, "name": name,
               "weekly": None, "settings": dict(DEFAULT_SETTINGS)}
    save_profile(profile)
    return profile


# Activity history ---------------------------------------------------------------

def activities_path(profile_id):
    return profile_dir(profile_id) / "activities.csv"


def rows_from_events(events, house_id, house_label, source):
    """Profile rows split at midnight, so every row belongs to exactly one date."""
    storage.safe_identifier(house_id)
    rows = []
    for activity, start, end in events:
        start, end = start.replace(microsecond=0), end.replace(microsecond=0)
        while start < end:
            midnight = datetime.combine(start.date() + timedelta(days=1), datetime.min.time())
            stop = min(end, midnight)
            rows.append({"activity": activity, "start": start, "end": stop, "house_id": house_id,
                         "house_label": house_label, "source": source})
            start = stop
    return rows


def read_activities(profile_id):
    path = activities_path(profile_id)
    if not path.exists():
        return []
    rows = []
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != ACTIVITY_FIELDS:
            raise ValueError(f"Unexpected columns in {path}.")
        for row in reader:
            rows.append(dict(row, start=_timestamp(row["start"]), end=_timestamp(row["end"])))
    return rows


def write_activities(profile_id, rows):
    """Replace the profile's activity file atomically; a failed write keeps the previous file."""
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(ACTIVITY_FIELDS)
    for row in sorted(rows, key=lambda r: (r["start"], r["end"], r["activity"], r["house_id"])):
        writer.writerow([row["activity"], row["start"].strftime(_TIME_FORMAT), row["end"].strftime(_TIME_FORMAT),
                         row["house_id"], row["house_label"], row["source"]])
    storage._atomic_text(activities_path(profile_id), output.getvalue())


def _dates(rows):
    return {row["start"].date() for row in rows}


def conflicting_dates(existing, new):
    """Dates of the new rows that the profile already has."""
    return sorted(_dates(existing) & _dates(new))


def merge_activities(existing, new, policy):
    """Merge new rows; a date already present is overwritten, skipped or added to (identical rows once)."""
    if policy not in MERGE_POLICIES:
        raise ValueError("Choose overwrite, skip or add.")
    taken, incoming = _dates(existing), _dates(new)
    conflicts = taken & incoming
    if policy == "overwrite":
        merged = [row for row in existing if row["start"].date() not in incoming] + list(new)
    elif policy == "skip":
        merged = list(existing) + [row for row in new if row["start"].date() not in taken]
    else:
        merged, seen = list(existing), set()
        seen.update((r["activity"], r["start"], r["end"], r["house_id"]) for r in existing)
        for row in new:
            key = (row["activity"], row["start"], row["end"], row["house_id"])
            if key not in seen:
                seen.add(key)
                merged.append(row)
    return merged, {"new_days": len(incoming - taken), "conflicting_days": len(conflicts), "policy": policy}


def houses(rows):
    """House identities and their latest names in the profile's history."""
    return {row["house_id"]: row["house_label"] for row in sorted(rows, key=lambda r: r["start"])}


def profile_days(rows, house_id=None):
    return days_from_events([(row["activity"], row["start"], row["end"])
                             for row in rows if house_id is None or row["house_id"] == house_id])


# Report -------------------------------------------------------------------------

def report_path(profile_id):
    return profile_dir(profile_id) / "consistency.json"


def compute_report(rows, *, tolerance_minutes, house_id=None):
    days = profile_days(rows, house_id)
    dates = sorted(_dates([row for row in rows if house_id is None or row["house_id"] == house_id]))
    source = {"kind": "profile", "days": len(days), "house_id": house_id,
              "houses": len(houses(rows)) if house_id is None else 1,
              "first_date": dates[0].isoformat() if dates else None,
              "last_date": dates[-1].isoformat() if dates else None}
    return consistency_report(days, tolerance_minutes=tolerance_minutes, source=source)


def save_report(profile_id, profile_name, report):
    """Save the all-houses report used by the live activity line."""
    payload = dict(report, profile_id=storage.safe_identifier(profile_id), profile_name=profile_name)
    storage.atomic_json(report_path(profile_id), payload)
    return payload


_cache = {}


def load_report(profile_id):
    """The profile's saved report, cached by modification time; None when absent or unreadable."""
    try:
        path = report_path(profile_id)
        stamp = path.stat().st_mtime_ns
    except (OSError, ValueError, TypeError):
        return None
    cached = _cache.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    try:
        report = storage.read_json(path)
    except (OSError, ValueError):
        return None
    if report.get("kind") != REPORT_KIND:
        return None
    _cache[path] = (stamp, report)
    return report
