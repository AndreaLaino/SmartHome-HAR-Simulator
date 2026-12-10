"""Data-only persistence for learned HAR, separate from legacy recognition data."""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
import re
import tempfile
from threading import RLock
from uuid import uuid4


DATA_DIR = Path(__file__).resolve().parent.parent / "har_data"
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_ACTIVITY_NAMES_LOCK = RLock()
_ARCHIVE_LOCK = RLock()


def safe_identifier(value: str) -> str:
    """Keep names within their data directory, including when loading files."""
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError("Invalid HAR identifier")
    return value


def atomic_json(path: str | Path, payload) -> None:
    """Write complete, finite JSON before atomically replacing a prior file."""
    content = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    _atomic_text(path, content)


def _atomic_text(path: str | Path, content: str, *, encoding="utf-8") -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding=encoding, newline="", dir=destination.parent,
            prefix=f".{destination.name}.", suffix=".tmp", delete=False,
        ) as stream:
            temporary = stream.name
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def read_json(path: str | Path) -> dict:
    def invalid_constant(value):
        raise ValueError(f"Non-finite JSON value: {value}")

    with Path(path).open(encoding="utf-8") as stream:
        data = json.load(stream, parse_constant=invalid_constant)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    # A numeric exponent such as 1e9999 is otherwise accepted as infinity.
    json.dumps(data, allow_nan=False)
    return data


def normalize_activity_name(name: str) -> str:
    """Write activity names in lowercase with underscores: "Returning home" -> "returning_home"."""
    if not isinstance(name, str) or any(char in name for char in ",\r\n"):
        raise ValueError("Provide one nonempty activity name without commas or line breaks.")
    result = re.sub(r"[\s_-]+", "_", name.strip().casefold()).strip("_")
    if not result:
        raise ValueError("Provide one nonempty activity name without commas or line breaks.")
    return result


def _activity_names(names) -> list[str]:
    if not isinstance(names, list):
        raise ValueError("Activity names must be a list.")
    result = []
    for name in names:
        name = normalize_activity_name(name)
        if name not in result:
            result.append(name)
    return result


def _read_activity_registry() -> dict:
    try:
        data = read_json(Path(DATA_DIR) / "activities.json")
    except FileNotFoundError:
        return {"schema_version": 1, "activities": []}
    if data.get("schema_version") != 1:
        raise ValueError("Unsupported activity-name schema.")
    data["activities"] = _activity_names(data.get("activities"))
    return data


def load_activity_names(*, migrate_legacy=False) -> list[str]:
    """Read shared button labels, optionally importing older data once.

    The registry is UI metadata, never a model's label or feature schema.
    """
    with _ACTIVITY_NAMES_LOCK:
        data = _read_activity_registry()
        if migrate_legacy and not data.get("legacy_names_imported", False):
            names = list(data["activities"])
            for session in list_sessions():
                for frame in session["frames"]:
                    names.extend(frame.get("labels") or [])
            for model in list_models():
                names.extend(model.get("labels", []))
            data["activities"] = _activity_names(names)
            data["legacy_names_imported"] = True
            atomic_json(Path(DATA_DIR) / "activities.json", data)
        return data["activities"]


def save_activity_names(names: list[str]) -> Path:
    """Atomically save reusable activity names separately from categories/models."""
    names = _activity_names(names)
    with _ACTIVITY_NAMES_LOCK:
        payload = _read_activity_registry()
        payload["activities"] = names
        path = Path(DATA_DIR) / "activities.json"
        atomic_json(path, payload)
    return path


def register_activity_names(names: list[str]) -> None:
    """Merge new labels without rescanning data or losing concurrent additions."""
    names = _activity_names(names)
    if not names:
        return
    with _ACTIVITY_NAMES_LOCK:
        payload = _read_activity_registry()
        merged = _activity_names([*payload["activities"], *names])
        if merged != payload["activities"]:
            payload["activities"] = merged
            atomic_json(Path(DATA_DIR) / "activities.json", payload)


def new_house_config() -> dict:
    return {"house_id": uuid4().hex, "house_label": "House", "model_id": None}


def validate_house_config(config: dict) -> dict:
    if not isinstance(config, dict):
        raise ValueError("Invalid HAR house configuration")
    result = dict(config)
    safe_identifier(result.get("house_id"))
    label = result.get("house_label", "House")
    if not isinstance(label, str) or not label.strip():
        raise ValueError("House name cannot be empty")
    result["house_label"] = label.strip()
    if result.get("model_id") is not None:
        safe_identifier(result["model_id"])
    result.setdefault("model_id", None)
    # The person profile living in the house is optional; older scenes have none.
    if result.get("profile_id") is not None:
        safe_identifier(result["profile_id"])
    json.dumps(result, allow_nan=False)
    return result


def ensure_data() -> Path:
    """Create the shared dictionary and directories without loading recursively."""
    for name in ("sessions", "models", "reports"):
        (Path(DATA_DIR) / name).mkdir(parents=True, exist_ok=True)
    dictionary = Path(DATA_DIR) / "catalogue.json"
    if not dictionary.exists():
        from har.catalogue import default_catalogue

        atomic_json(dictionary, default_catalogue())
    return Path(DATA_DIR)


def house_directory(kind: str, house_id: str, house_label: str) -> Path:
    """Find a house's archive folder by its stable identifier, even after a rename."""
    if kind not in {"sessions", "models"}:
        raise ValueError("Invalid HAR archive type")
    parent = Path(DATA_DIR) / kind
    identifier = safe_identifier(house_id)
    suffix = f"--{identifier}"
    existing = sorted(path for path in parent.glob(f"*{suffix}")
                      if path.is_dir() and path.name.partition("--")[2] == identifier)
    if existing:
        return existing[0]
    name = re.sub(r"[^A-Za-z0-9_]+", "_", house_label).strip("_")[:40] or "House"
    return parent / f"{name}{suffix}"


def _archive_files(kind: str, filename="*.json"):
    """Read both legacy flat files and house folders, excluding nested exports."""
    parent = Path(DATA_DIR) / kind
    seen = set()
    for pattern in (filename, f"*--*/{filename}"):
        for path in sorted(parent.glob(pattern)):
            if path.name not in seen and path.is_file():
                seen.add(path.name)
                yield path


def _archive_path(kind: str, identifier: str) -> Path:
    name = f"{safe_identifier(identifier)}.json"
    return next(_archive_files(kind, name), Path(DATA_DIR) / kind / name)


def session_path(session_id: str) -> Path:
    return _archive_path("sessions", session_id)


def validate_session(session: dict) -> dict:
    if not isinstance(session, dict) or session.get("schema_version") != 1:
        raise ValueError("Unsupported HAR session schema")
    if "frame_encoding" in session:
        from har.session_codec import unpack_session

        return validate_session(unpack_session(session))
    safe_identifier(session.get("session_id"))
    validate_house_config({
        "house_id": session.get("house_id"),
        "house_label": session.get("house_label"),
    })
    if session.get("partition") not in ("source", "target"):
        raise ValueError("Session partition must be source or target")
    from har.catalogue import validate_catalogue, validate_categories

    validate_catalogue(session.get("catalogue"))
    frames = session.get("frames")
    if not isinstance(frames, list):
        raise ValueError("Session frames must be a list")
    previous_time = None
    from har.temporal import validate_clock

    for frame in frames:
        if not isinstance(frame, dict):
            raise ValueError("Invalid session frame")
        validate_clock(frame.get("clock_seconds"))
        seconds = frame.get("time_seconds")
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds < 0:
            raise ValueError("Frame time must be a nonnegative number")
        if previous_time is not None and seconds < previous_time:
            raise ValueError("Frame times must be chronological")
        previous_time = seconds
        for key in ("devices", "sensors", "rooms"):
            if not isinstance(frame.get(key), list):
                raise ValueError(f"Frame {key} must be a list")
        for kind in ("device", "sensor"):
            for obj in frame[f"{kind}s"]:
                if not isinstance(obj, dict) or any(
                    not isinstance(obj.get(field), str) or not obj[field].strip()
                    for field in ("name", "type")
                ):
                    raise ValueError(f"Each {kind} observation needs a name and type")
                if obj.get("categories") is not None:
                    validate_categories(obj["categories"], kind, session["catalogue"])
        if not isinstance(frame.get("sensor_states"), dict):
            raise ValueError("Frame sensor_states must be an object")
        if any(not isinstance(values, dict) for values in frame["sensor_states"].values()):
            raise ValueError("Each sensor's readings must be an object")
        for room in frame["rooms"]:
            if not isinstance(room, dict) or not isinstance(room.get("room_type"), str):
                raise ValueError("Each room observation needs a room_type")
            polygon = room.get("polygon")
            if not isinstance(polygon, (list, tuple)) or any(
                not isinstance(point, (list, tuple)) or len(point) != 2
                or any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in point)
                for point in polygon
            ):
                raise ValueError("Room polygons must contain numeric coordinate pairs")
        from har.pir_context import validate_context

        validate_context(frame, session["catalogue"])
        labels = frame.get("labels")
        if labels is not None and (
            not isinstance(labels, list)
            or any(not isinstance(label, str) or not label.strip() for label in labels)
        ):
            raise ValueError("Labels must be null or a list of nonempty activity names")
    json.dumps(session, allow_nan=False)
    return session


def save_session(session: dict, *, compact=False) -> Path:
    session = validate_session(session)
    ensure_data()
    # Register first: failures leave the previous session and live recording intact.
    register_activity_names(list(dict.fromkeys(
        label for frame in session["frames"] for label in (frame.get("labels") or [])
    )))
    payload = session
    if compact:
        from har.session_codec import pack_session

        payload = pack_session(session)
    with _ARCHIVE_LOCK:
        path = session_path(session["session_id"])
        if not path.is_file():
            path = house_directory("sessions", session["house_id"], session["house_label"]) / path.name
        atomic_json(path, payload)
    return path


def list_sessions() -> list[dict]:
    sessions = []
    ensure_data()
    for path in _archive_files("sessions"):
        try:
            sessions.append(_read_session(path))
        except (OSError, ValueError, TypeError):
            continue
    return sessions


def load_session(session_id: str) -> dict:
    """Read and fully validate one recording, expanding lossless deltas if present."""
    return _read_session(session_path(session_id))


def _read_session(path: Path) -> dict:
    session = validate_session(read_json(path))
    if session["session_id"] != path.stem:
        raise ValueError("Session identifier does not match its file")
    return session


def sensor_csv_path(model_path: Path) -> Path:
    return model_path.with_name(f"{model_path.stem}_sensor_requirements.csv")


def save_model(model: dict, *, group_by_house=False, sensor_csv=None) -> Path:
    if not isinstance(model, dict):
        raise ValueError("A model must be a JSON object")
    identifier = safe_identifier(model.get("model_id"))
    ensure_data()
    register_activity_names(model.get("labels", []))
    with _ARCHIVE_LOCK:
        path = _archive_path("models", identifier)
        if group_by_house and not path.is_file():
            path = house_directory("models", model["source_house_id"], model.get("source_house_label", "House")) / path.name
        if sensor_csv is None:
            atomic_json(path, model)
        else:
            csv_path = sensor_csv_path(path)
            if path.exists() or csv_path.exists():
                raise FileExistsError("A model or its sensor requirements CSV already exists for this identifier.")
            _atomic_text(csv_path, sensor_csv, encoding="utf-8-sig")
            try:
                atomic_json(path, model)
            except BaseException:
                csv_path.unlink(missing_ok=True)
                raise
    return path


def load_model(model_id: str) -> dict:
    return _read_model(_archive_path("models", model_id))


def _read_model(path: Path) -> dict:
    data = read_json(path)
    if data.get("model_id") != path.stem:
        raise ValueError("Model identifier does not match its file")
    return data


def list_models() -> list[dict]:
    result = []
    ensure_data()
    for path in _archive_files("models"):
        try:
            result.append(_read_model(path))
        except (OSError, ValueError, TypeError):
            continue
    return result


@lru_cache(maxsize=512)
def _file_metadata(filename: str, kind: str, signature: tuple) -> dict:
    """Cache small summaries; the file signature invalidates replaced/edited files."""
    path = Path(filename)
    data = read_json(path)
    if kind == "sessions":
        if data.get("schema_version") != 1 or not isinstance(data.get("frames"), list):
            raise ValueError("Invalid HAR session header")
        if safe_identifier(data.get("session_id")) != path.stem:
            raise ValueError("Session identifier does not match its file")
        validate_house_config({"house_id": data.get("house_id"), "house_label": data.get("house_label")})
        if data.get("partition") not in ("source", "target"):
            raise ValueError("Session partition must be source or target")
        from har.catalogue import validate_catalogue
        from har.session_codec import ENCODING

        validate_catalogue(data.get("catalogue"))
        if "frame_encoding" in data and data["frame_encoding"] != ENCODING:
            raise ValueError("Unsupported HAR frame encoding")
        fields = ("session_id", "simulation_session_id", "house_id", "house_label", "partition", "created_at")
        summary = {key: data[key] for key in fields if key in data and not isinstance(data[key], (dict, list))}
        summary["frame_count"] = len(data["frames"])
        return summary
    if safe_identifier(data.get("model_id")) != path.stem:
        raise ValueError("Model identifier does not match its file")
    fields = ("model_id", "source_house_id", "source_house_label", "display_name", "created_at")
    return {key: data[key] for key in fields if key in data and not isinstance(data[key], (dict, list))}


def _list_metadata(kind: str) -> list[dict]:
    result = []
    for path in _archive_files(kind):
        try:
            info = path.stat()
            signature = (info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino)
            result.append(dict(_file_metadata(str(path.absolute()), kind, signature)))
        except (OSError, ValueError, TypeError):
            continue
    return result


def list_session_metadata() -> list[dict]:
    """List headers/counts without expanding or validating observation frames.

    These are display and identity summaries. Fitting and scoring use full frames.
    """
    return _list_metadata("sessions")


def list_model_metadata() -> list[dict]:
    """List model names and identities without keeping trees in the UI cache."""
    return _list_metadata("models")
