"""Lossless frame deltas for generated sessions; existing files remain readable."""

from copy import deepcopy


ENCODING = "frame-delta-v1"


def pack_session(session):
    result = deepcopy({key: value for key, value in session.items() if key != "frames"})
    result["frame_encoding"] = ENCODING
    result["frames"] = []
    previous = {}
    for frame in session["frames"]:
        delta = {"set": {key: deepcopy(value) for key, value in frame.items()
                         if key not in previous or value != previous[key]}}
        removed = sorted(set(previous) - set(frame))
        if removed:
            delta["remove"] = removed
        result["frames"].append(delta)
        previous = frame
    return result


def unpack_session(session):
    if "frame_encoding" not in session:
        return session
    if session["frame_encoding"] != ENCODING:
        raise ValueError("Unsupported HAR frame encoding.")
    if not isinstance(session.get("frames"), list):
        raise ValueError("Session frame deltas must be a list.")
    result = deepcopy({key: value for key, value in session.items()
                       if key not in {"frames", "frame_encoding"}})
    result["frames"] = []
    current = {}
    for delta in session["frames"]:
        if not isinstance(delta, dict) or set(delta) - {"set", "remove"}:
            raise ValueError("Invalid HAR frame delta.")
        updates, removed = delta.get("set"), delta.get("remove", [])
        if (not isinstance(updates, dict) or not isinstance(removed, list)
                or any(not isinstance(key, str) for key in removed)
                or len(set(removed)) != len(removed)
                or set(removed) & set(updates) or set(removed) - set(current)):
            raise ValueError("Invalid HAR delta fields.")
        for key in removed:
            del current[key]
        current.update(deepcopy(updates))
        result["frames"].append(deepcopy(current))
    return result
