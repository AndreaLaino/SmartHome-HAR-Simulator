"""Report declared prerequisites and the routine's sensor inputs in the source house."""

from collections import defaultdict
import csv
import io

from har.catalogue import category_name
from har.features import cycle_type_key
from har.pir_context import room_index
from har.routines import matches_routine_object
from har.temporal import training_routine_plans
from models import is_fixture


def _linked_sensors(frame, catalogue):
    meters, weights, contacts, pirs = defaultdict(list), defaultdict(list), defaultdict(list), []
    definitions = catalogue["sensor_categories"]
    for sensor in frame["sensors"]:
        measurements = {definitions.get(category_name(category, "sensor", catalogue), {}).get("measurement")
                        for category in sensor["categories"]}
        if "power" in measurements and sensor.get("associated_device"):
            meters[sensor["associated_device"]].append(sensor["name"])
        if "weight" in measurements and sensor.get("associated_device"):
            weights[sensor["associated_device"]].append(sensor["name"])
        if "contact" in measurements and sensor.get("associated_device"):
            contacts[sensor["associated_device"]].append(sensor["name"])
        if sensor["type"].upper() == "PIR" and "presence" in measurements:
            pirs.append(sensor["name"])
    return meters, weights, pirs, contacts


def _presence_places(frame, device, place):
    if place is None:
        return [device["name"]]
    rooms = frame["rooms"]
    appliance_room = room_index(rooms, device.get("x"), device.get("y"))
    return [obj["name"] for obj in frame["devices"] if is_fixture(obj)
            and obj["type"].casefold() == place.casefold()
            and room_index(rooms, obj.get("x"), obj.get("y")) == appliance_room]


def _conditions(frame, alternatives, catalogue, links):
    meters, weights, pirs, _contacts = links
    coverage = (frame.get("pir_context") or {}).get("covered_objects", {})
    for device in frame["devices"]:
        name = device["name"]
        if is_fixture(device) or name not in meters:
            continue
        categories = (category_name(category, "device", catalogue) for category in device["categories"])
        rules = [alternatives[category] for category in categories if category in alternatives]
        if False in rules:
            for meter in meters[name]:
                yield {meter: "on"}
            continue
        locations = [location for rule in rules for place in (rule if isinstance(rule, list) else [None])
                     for location in _presence_places(frame, device, place)]
        for location in dict.fromkeys(locations):
            covering = [pir for pir in pirs if coverage.get(pir) is not None and location in coverage[pir]]
            witnesses = weights.get(location) if location != name else None
            for meter in meters[name]:
                for sensor in witnesses or covering:
                    yield {meter: "on", sensor: "on"}
                if not witnesses and not covering and all(coverage.get(pir) is not None for pir in pirs):
                    yield {meter: "on", **dict.fromkeys(pirs, "off")}


def _cycle_conditions(frame, kinds, links):
    """A cycle activity is learned only from its appliance meter's cycle start."""
    meters = links[0]
    for device in frame["devices"]:
        if not is_fixture(device) and cycle_type_key(device["type"]) in kinds:
            for meter in meters.get(device["name"], ()):
                yield {meter: "on"}


def _routine_inputs(sources, catalogue, labels):
    objects_by_label, sensors_by_label = defaultdict(set), defaultdict(set)
    for session, frame, (meters, weights, pirs, contacts) in sources:
        plan = next(training_routine_plans([session]), None)
        if plan is None:
            continue
        coverage = (frame.get("pir_context") or {}).get("covered_objects", {})
        for period in plan["periods"]:
            activities = labels.intersection(period.get("labels") or ())
            if not activities or period["mode"] not in {"use", "start_cycle", "handle"}:
                continue
            for obj in frame["devices"]:
                if not matches_routine_object(period, obj, catalogue):
                    continue
                name = obj["name"]
                # A handled object is not switched on: its linked contact and the person's
                # presence there are the routine's inputs, not its meter.
                handled = period["mode"] == "handle"
                sensors = set(contacts.get(name, ()) if handled else meters.get(name, ()))
                if handled or not sensors or is_fixture(obj) or period.get("require_presence") is True:
                    places = _presence_places(frame, obj, period.get("presence_at"))
                    for place in places:
                        sensors.update(weights.get(place) or
                                       (pir for pir in pirs if period.get("presence_sensor") in (None, pir)
                                        and place in (coverage.get(pir) or ())))
                if period["mode"] == "start_cycle":
                    name += " (cycle start)"
                elif handled:
                    name += " (handled)"
                for label in activities:
                    objects_by_label[label].add(name)
                    sensors_by_label[label].update(sensors)
    return objects_by_label, sensors_by_label


def sensor_requirements_csv(model, sessions):
    """Use only the model's frozen source training layouts and original plans."""
    training_ids = set(model["source_training_sessions"])
    catalogue = model["catalogue"]
    sources = []
    for session in sessions:
        if (session["session_id"] in training_ids and session["house_id"] == model["source_house_id"]
                and session["partition"] == "source" and session["frames"]):
            frame = session["frames"][0]
            sources.append((session, frame, _linked_sensors(frame, catalogue)))
    sensors = list(dict.fromkeys(sensor["name"] for _, frame, _ in sources for sensor in frame["sensors"]))
    objects_by_label, sensors_by_label = _routine_inputs(sources, catalogue, set(model["labels"]))
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["Activity", "Routine objects", "Routine sensors", *sensors, "Notes"])
    requirements = model.get("presence_requirements", {})
    cycle_types = model.get("cycle_types_by_activity", {})
    for label in model["labels"]:
        rows = set()
        routine = (", ".join(sorted(objects_by_label[label])), ", ".join(sorted(sensors_by_label[label])))
        for _, frame, links in sources:
            installed = {sensor["name"] for sensor in frame["sensors"]}
            if label in requirements:
                conditions = _conditions(frame, requirements[label], catalogue, links)
            elif label in cycle_types:
                conditions = _cycle_conditions(frame, {cycle_type_key(kind) for kind in cycle_types[label]}, links)
            else:
                # No fixed condition: the model learns this activity from every sensor.
                conditions = [{}]
            for condition in conditions:
                rows.add(tuple(condition.get(sensor, "independent") if sensor in installed else "" for sensor in sensors))
        if rows:
            if label in requirements or label in cycle_types:
                note = "Alternative condition for this activity." if len(rows) > 1 else ""
                if label in cycle_types:
                    note = " ".join(filter(None, ["Learned only from the appliance's cycle start.", note]))
            else:
                note = "No fixed sensor condition is declared; the model learns this activity from all sensors."
            for row in sorted(rows):
                writer.writerow([label, *routine, *row, note])
        else:
            note = ("Sensor requirement could not be resolved in the source layout."
                    if label in requirements or label in cycle_types
                    else "No source layout is available for this activity.")
            writer.writerow([label, *routine, *([""] * len(sensors)), note])
    return output.getvalue()
