"""Frozen, scene-derived PIR coverage; no activity labels or occupant position."""

import math

from har.catalogue import category_name, validate_categories


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def room_index(rooms, x, y):
    from room_recognition import point_in_polygon

    if not _finite(x) or not _finite(y):
        return None
    for index, room in enumerate(rooms):
        polygon = room.get("polygon", []) if isinstance(room, dict) else room.polygon
        if point_in_polygon(x, y, polygon):
            return index
    return None


def pir_covers(runtime, sensor, x, y):
    from utils import PIR_MAX_DISTANCE, PIR_FOV_ANGLE, is_path_blocked_by_walls, is_within_fov

    return (is_within_fov(sensor, x, y, PIR_MAX_DISTANCE, PIR_FOV_ANGLE)
            and not is_path_blocked_by_walls(sensor.x, sensor.y, x, y,
                                             runtime.get("walls") or (), runtime.get("doors") or ()))


def capture_context(sensors, objects, runtime):
    """Record which object centres and categories each PIR covers.

    None means unknown geometry; [] means a known field covering no classified
    objects. Persist the relation so later scene changes cannot rewrite training.
    """
    from utils import PIR_MAX_DISTANCE, PIR_FOV_ANGLE

    coverage, covered_objects = {}, {}
    objects_known = all(not obj["categories"] or all(_finite(obj.get(field)) for field in ("x", "y"))
                        for obj in objects)
    for sensor in sensors:
        if str(sensor.type).upper() != "PIR":
            continue
        coverage[sensor.name] = None
        covered_objects[sensor.name] = None
        if (not objects_known or runtime.get("walls") is None or runtime.get("doors") is None
                or not all(_finite(getattr(sensor, field, None)) for field in ("x", "y", "direction"))):
            continue
        covered = [obj for obj in objects if obj["categories"] and pir_covers(runtime, sensor, obj["x"], obj["y"])]
        coverage[sensor.name] = sorted({category for obj in covered for category in obj["categories"]})
        covered_objects[sensor.name] = sorted({obj["name"] for obj in covered})
    return {"schema_version": 1, "max_distance": PIR_MAX_DISTANCE, "fov_angle": PIR_FOV_ANGLE,
            "coverage": coverage, "covered_objects": covered_objects}


def validate_context(frame, catalogue, *, allow_extra_categories=False):
    """Validate optional new snapshots without inventing context for old data."""
    if "pir_context" not in frame:
        return None
    context = frame["pir_context"]
    if (not isinstance(context, dict) or type(context.get("schema_version")) is not int
            or context["schema_version"] != 1):
        raise ValueError("Invalid PIR context snapshot version.")
    if (not _finite(context.get("max_distance")) or context["max_distance"] <= 0
            or not _finite(context.get("fov_angle")) or not 0 < context["fov_angle"] <= 360):
        raise ValueError("Invalid PIR context field of view.")
    coverage = context.get("coverage")
    identifiers = {sensor["name"] for sensor in frame["sensors"] if str(sensor["type"]).upper() == "PIR"}
    if not isinstance(coverage, dict) or set(coverage) != identifiers:
        raise ValueError("PIR context must identify each recorded PIR exactly once.")
    if "covered_objects" in context:
        objects = context["covered_objects"]
        names = {obj["name"] for obj in frame["devices"]}
        if not isinstance(objects, dict) or set(objects) != identifiers or any(
                covered is not None and (not isinstance(covered, list)
                    or any(not isinstance(name, str) or name not in names for name in covered))
                for covered in objects.values()):
            raise ValueError("PIR object coverage must refer to recorded objects and PIRs.")
    available = {category_name(name, "device", catalogue) for obj in frame["devices"]
                 for name in (obj.get("categories") or [])}
    for categories in coverage.values():
        if categories is None:
            continue
        if (not isinstance(categories, list) or any(not isinstance(name, str) or not name.strip() for name in categories)
                or len(set(categories)) != len(categories)):
            raise ValueError("PIR context needs unique object category lists or unknown geometry.")
        if not allow_extra_categories:
            validate_categories(categories, "device", catalogue)
        if any(category_name(name, "device", catalogue) not in available for name in categories):
            raise ValueError("PIR context refers to an object category absent from this frame.")
    return context
