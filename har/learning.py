"""Supervised category-based HAR with source-only fitting and held-out tests.

Models contain portable JSON trees. Category names define measurements, not
activity rules; activity classes come exclusively from labelled source examples.
Activities use independent binary classifiers; original JSON models remain readable.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import random
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from uuid import uuid4

from har.catalogue import category_name, validate_catalogue, validate_catalogue_compatibility
from har.features import (CYCLE_POWER_SCHEMA_VERSION, FEATURE_SCHEMA_VERSION, METERED_USE_POLICY, PRESENCE_AT_SCHEMA_VERSION,
                          PRESENCE_SCHEMA_VERSION, SIMULATOR_USE_SCHEMA_VERSION, FeatureEncoder, cycle_type_key,
                          encode_session)
from har.observability import analyze_input_overlap
from har.presence_policy import activity_eligible, activity_requirements, requirement_channels
from har.storage import safe_identifier, validate_session
from har.temporal import (
    FLEXIBLE_CLOCK_SHIFT_PROBABILITY, TIME_SCHEMA_VERSION, clock_features, habit_context_labels,
    training_clock_augmentation, training_routine_plans, training_time_constraints, validate_time_context,
)
from models import is_fixture


ALGORITHM_NAMES = {"random_forest": "Random Forest", "gradient_boosting": "Gradient Boosting"}
COMPARISON_KIND = "activity_model_comparison"
_SHARED_FIELDS = (
    "source_house_id", "catalogue", "labels", "feature_names", "window_seconds", "seed",
    "source_training_sessions", "source_validation_sessions", "source_test_sessions",
    "source_session_fingerprints", "source_simulation_ids", "source_observation_fingerprints",
    "training_provenance", "training_samples",
)


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _observation_fingerprint(session):
    return _fingerprint([{key: value for key, value in frame.items() if key != "labels"}
                         for frame in session["frames"]])


def _check_dictionary(session, catalogue):
    validate_catalogue_compatibility(catalogue, session["catalogue"])
    # A recording freezes resolved categories, so later type-default changes
    # cannot rewrite the observations used for training or evaluation.
    for frame in session["frames"]:
        for kind in ("device", "sensor"):
            for obj in frame[f"{kind}s"]:
                categories = obj.get("categories")
                if not isinstance(categories, list) or any(not isinstance(name, str) for name in categories):
                    raise ValueError("Recorded objects need resolved category lists.")
                if any(name not in session["catalogue"][f"{kind}_categories"] for name in categories):
                    raise ValueError("A recorded object uses a category absent from its frozen dictionary.")


def _tree_features(tree, columns):
    features = tree.feature.tolist()
    return features if columns is None else [columns[index] if index >= 0 else index for index in features]


def _export_forest(forest, label_count, columns=None):
    classes = forest.classes_ if label_count > 1 else [forest.classes_]
    result = []
    for estimator in forest.estimators_:
        tree = estimator.tree_
        positive = []
        for node in tree.value:
            probabilities = []
            for output, labels in enumerate(classes):
                values = node[output, :len(labels)]
                total = float(values.sum())
                index = list(labels).index(1)
                probabilities.append(float(values[index]) / total if total else 0.0)
            positive.append(probabilities)
        result.append({"left": tree.children_left.tolist(), "right": tree.children_right.tolist(),
                       "feature": _tree_features(tree, columns), "threshold": tree.threshold.tolist(), "positive": positive})
    return result


def _export_boosting(estimator, columns=None):
    """Export binary log-loss boosting without pickles or sklearn at inference."""
    probability = float(estimator.init_.class_prior_[1])
    trees = []
    for stage in estimator.estimators_:
        tree = stage[0].tree_
        trees.append({"left": tree.children_left.tolist(), "right": tree.children_right.tolist(),
                      "feature": _tree_features(tree, columns), "threshold": tree.threshold.tolist(),
                      "values": tree.value[:, 0, 0].tolist()})
    return {"trees": trees, "initial_log_odds": math.log(probability / (1 - probability)),
            "learning_rate": float(estimator.learning_rate), "threshold": .5, "minimum_certainty": .55}


def validate_model(model):
    try:
        return _validate_model(model)
    except (TypeError, KeyError, AttributeError, IndexError) as error:
        raise ValueError("Invalid learned model structure.") from error


def _validate_model(model):
    if not isinstance(model, dict) or (model.get("schema_version"), model.get("kind")) not in {
        (1, "category_random_forest"), (2, "independent_category_random_forest"),
        (2, "independent_gradient_boosting"), (3, COMPARISON_KIND),
    }:
        raise ValueError("This is not a learned category-based HAR model.")
    safe_identifier(model.get("model_id"))
    safe_identifier(model.get("source_house_id"))
    catalogue = validate_catalogue(model.get("catalogue"))
    labels = model.get("labels")
    if not isinstance(labels, list) or not labels or any(not isinstance(label, str) or not label.strip() for label in labels):
        raise ValueError("The model needs activity labels learned from source examples.")
    if len(set(labels)) != len(labels):
        raise ValueError("Model activity labels must be unique.")
    diagnostics = model.get("input_diagnostics")
    if diagnostics is not None and (
            not isinstance(diagnostics, dict) or diagnostics.get("schema_version") != 1
            or diagnostics.get("kind") != "source-training-input-overlap"
            or diagnostics.get("scope") != "source-training-only"
            or diagnostics.get("source_house_id") != model.get("source_house_id")
            or type(diagnostics.get("samples")) is not int
            or diagnostics["samples"] < 0
            or diagnostics["samples"] != model.get("training_samples")
            or not isinstance(diagnostics.get("activities"), dict)
            or set(diagnostics.get("activities", {})) != set(labels)
            or not isinstance(diagnostics.get("warnings"), list)
            or any(not isinstance(item, dict) or item.get("activity") not in labels
                   or not isinstance(item.get("message"), str) for item in diagnostics["warnings"])):
        raise ValueError("Invalid source input diagnostics.")
    used_sessions = set()
    for key in ("source_training_sessions", "source_validation_sessions", "source_test_sessions"):
        identifiers = model.get(key)
        if not isinstance(identifiers, list) or not identifiers:
            raise ValueError("The model must identify its separate source training, validation and test sessions.")
        for identifier in identifiers:
            safe_identifier(identifier)
            if identifier in used_sessions:
                raise ValueError("Model source partitions overlap.")
            used_sessions.add(identifier)
    if set(model.get("source_session_fingerprints", {})) != used_sessions:
        raise ValueError("The model is missing its frozen source-session fingerprints.")
    for key in ("source_simulation_ids", "source_observation_fingerprints"):
        if not isinstance(model.get(key), list) or not model[key] or any(not isinstance(value, str) for value in model[key]):
            raise ValueError("The model must preserve independent source-session provenance.")
    encoder = FeatureEncoder(catalogue, model.get("window_seconds"), schema_version=model.get("feature_schema_version", 1))
    if model.get("feature_names") != encoder.feature_names:
        raise ValueError("Model input schema does not match its category dictionary.")
    if encoder.schema_version >= TIME_SCHEMA_VERSION:
        validate_time_context(model.get("time_context"), labels)
    elif "time_context" in model:
        raise ValueError("Routine time context requires the clock-aware feature schema.")
    requirements = model.get("presence_requirements", {})
    if not isinstance(requirements, dict) or (requirements and encoder.schema_version < PRESENCE_SCHEMA_VERSION) or any(
            label not in labels or not isinstance(alternatives, dict) or not alternatives
            or any(category not in catalogue["device_categories"] or (
                type(required) is not bool and (
                    encoder.schema_version < PRESENCE_AT_SCHEMA_VERSION or not isinstance(required, list) or not required
                    or any(place is not None and place not in catalogue.get("presence_locations", {}).get(category, ())
                           for place in required)))
                   for category, required in alternatives.items())
            for label, alternatives in requirements.items()):
        raise ValueError("Invalid activity presence requirements.")
    cycle_types = model.get("cycle_types_by_activity", {})
    if (not isinstance(cycle_types, dict)
            or bool(cycle_types) != (encoder.schema_version >= CYCLE_POWER_SCHEMA_VERSION)
            or any(label not in labels or not isinstance(types, list) or not types
                   or any(kind not in catalogue["cycle_power_types"] for kind in types)
                   for label, types in cycle_types.items())):
        raise ValueError("Invalid activity cycle meter types.")
    if model["kind"] == COMPARISON_KIND:
        models = model.get("models")
        if not isinstance(models, dict) or set(models) != set(ALGORITHM_NAMES):
            raise ValueError("A comparison needs both Random Forest and Gradient Boosting.")
        identities = {model["model_id"]}
        for algorithm, kind in (("random_forest", "independent_category_random_forest"),
                                ("gradient_boosting", "independent_gradient_boosting")):
            child = models[algorithm]
            if not isinstance(child, dict) or child.get("kind") != kind:
                raise ValueError("Invalid comparison algorithm.")
            validate_model(child)
            if child.get("feature_schema_version", 1) != model.get("feature_schema_version", 1):
                raise ValueError("Compared models must use the same feature schema version.")
            if child.get("time_context") != model.get("time_context"):
                raise ValueError("Compared models must use identical routine time context.")
            if child.get("presence_requirements", {}) != requirements:
                raise ValueError("Compared models must use identical activity presence requirements.")
            if child.get("cycle_types_by_activity", {}) != cycle_types:
                raise ValueError("Compared models must use identical cycle meter types.")
            if child.get("input_diagnostics") != model.get("input_diagnostics"):
                raise ValueError("Compared models must use identical source input diagnostics.")
            if any(field not in model or child.get(field) != model[field] for field in _SHARED_FIELDS):
                raise ValueError("Compared models must use identical source splits and feature schemas.")
            if child["model_id"] in identities:
                raise ValueError("Compared models must have distinct identities.")
            identities.add(child["model_id"])
        return model
    if model["schema_version"] == 1:
        detectors = [(model, len(labels))]
    else:
        classifiers = model.get("classifiers")
        if not isinstance(classifiers, dict) or set(classifiers) != set(labels):
            raise ValueError("Each activity needs its own trained classifier.")
        detectors = [(classifiers[label], 1) for label in labels]
    for detector, output_count in detectors:
        if not isinstance(detector, dict):
            raise ValueError("Invalid activity classifier.")
        for field in ("threshold", "minimum_certainty"):
            value = detector.get(field)
            if not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError(f"Invalid model {field}.")
        boosting = model["kind"] == "independent_gradient_boosting"
        if boosting:
            initial, rate = detector.get("initial_log_odds"), detector.get("learning_rate")
            if not isinstance(initial, (int, float)) or not math.isfinite(initial):
                raise ValueError("Invalid boosting initial log odds.")
            if not isinstance(rate, (int, float)) or not math.isfinite(rate) or not 0 < rate <= 1:
                raise ValueError("Invalid boosting learning rate.")
        _validate_forest(detector.get("trees"), len(encoder.feature_names), output_count, regression=boosting)
    return model


def _validate_forest(trees, feature_count, output_count, *, regression=False):
    if not isinstance(trees, list) or not trees:
        raise ValueError("The model has no trained trees.")
    for tree in trees:
        value_key = "values" if regression else "positive"
        if not isinstance(tree, dict) or any(not isinstance(tree.get(key), list)
                                             for key in ("left", "right", "feature", "threshold", value_key)):
            raise ValueError("Invalid trained tree arrays.")
        size = len(tree.get("left", []))
        if not size or any(len(tree.get(key, [])) != size for key in ("right", "feature", "threshold", value_key)):
            raise ValueError("Invalid trained tree arrays.")
        for index in range(size):
            left, right = tree["left"][index], tree["right"][index]
            if any(not isinstance(value, int) or isinstance(value, bool)
                   for value in (left, right, tree["feature"][index])):
                raise ValueError("Trained tree indices must be integers.")
            if (left == -1) != (right == -1):
                raise ValueError("Invalid trained tree children.")
            if left != -1 and (not 0 <= left < size or not 0 <= right < size
                               or not 0 <= tree["feature"][index] < feature_count):
                raise ValueError("Invalid trained tree input or child index.")
            values = tree[value_key][index]
            if regression:
                if not isinstance(values, (int, float)) or not math.isfinite(values):
                    raise ValueError("Invalid boosting tree values.")
            elif not isinstance(values, list) or len(values) != output_count or any(not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 1 for v in values):
                raise ValueError("Invalid trained probabilities.")
            if not isinstance(tree["threshold"][index], (int, float)) or not math.isfinite(tree["threshold"][index]):
                raise ValueError("Invalid tree threshold.")
        pending, reached = [0], set()
        while pending:
            index = pending.pop()
            if index in reached:
                raise ValueError("Trained trees must not have cycles or shared children.")
            reached.add(index)
            if tree["left"][index] != -1:
                pending.extend((tree["left"][index], tree["right"][index]))
        if len(reached) != size:
            raise ValueError("Trained tree has unreachable nodes.")


def predict_vector(model, vector):
    if model.get("kind") == COMPARISON_KIND:
        predictions = {algorithm: predict_vector(child, vector) for algorithm, child in model["models"].items()}
        # Existing interval consumers retain the RF result; both predictions
        # remain available to the comparison display and synchronized log.
        return {**predictions["random_forest"], "comparisons": predictions,
                "comparison_model_id": model["model_id"],
                "model_ids": {algorithm: child["model_id"] for algorithm, child in model["models"].items()}}
    if len(vector) != len(model["feature_names"]) or any(not math.isfinite(value) for value in vector):
        raise ValueError("Observation features do not match the trained model.")
    context = model.get("time_context")
    clock = vector[-1] if context and vector[-4] else None
    # sklearn fits and traverses trees using float32 inputs; use the same
    # conversion for the portable JSON predictor, including near split points.
    import numpy as np
    with np.errstate(over="ignore"):
        vector = np.asarray(vector, dtype=np.float32).tolist()
    if any(not math.isfinite(value) for value in vector):
        raise ValueError("Observation features exceed the model's numeric range.")
    if model.get("kind") in {"independent_category_random_forest", "independent_gradient_boosting"}:
        boosting = model["kind"] == "independent_gradient_boosting"
        scores, confidences, uncertain, activities, excluded = {}, {}, [], [], []
        requirements = model.get("presence_requirements", {})
        cycle_types = model.get("cycle_types_by_activity", {})
        measured = dict(zip(model["feature_names"], vector)) if requirements or cycle_types else {}
        observations_missing = bool(context) and not any(value > 0 for name, value in zip(model["feature_names"], vector)
            if name.startswith("sensor/") and name.endswith("/observed/latest"))
        for label in model["labels"]:
            detector = model["classifiers"][label]
            probability = (_boosting_probability(detector, vector) if boosting
                           else _forest_probabilities(detector["trees"], vector, 1)[0])
            scores[label] = probability
            certainty = confidences[label] = max(probability, 1 - probability)
            intervals = context["strict_windows"].get(label) if context else None
            eligible = activity_eligible(requirements[label], measured) if label in requirements else True
            cycle_unobserved = label in cycle_types and not any(
                measured[f"cycle_power/{kind}/observed/latest"] for kind in cycle_types[label])
            if intervals and clock is not None and not any(start <= clock < end for start, end in intervals):
                excluded.append(label)
            elif eligible is False:
                continue
            elif eligible is None or cycle_unobserved or (context and (clock is None or observations_missing)):
                uncertain.append(label)
            elif certainty + 1e-12 < detector["minimum_certainty"]:
                uncertain.append(label)
            elif probability >= detector["threshold"]:
                activities.append(label)
        status = "ready" if not uncertain else ("uncertain" if len(uncertain) == len(scores) else "partial")
        result = {"activities": activities, "probabilities": scores, "activity_confidences": confidences,
                "algorithm": "gradient_boosting" if boosting else "random_forest",
                "uncertain_activities": uncertain, "confidence": min(confidences.values()),
                "abstained": bool(uncertain), "status": status,
                "message": "Independent activity predictions (uncalibrated model confidence)."}
        if context:
            result.update(time_context="sensors-and-routine-clock", clock_seconds=clock,
                          time_excluded_activities=excluded, clock_missing=clock is None,
                          message="Predictions use sensor observations and routine time context; scores are uncalibrated.")
        return result
    # Preserve the original joint model's whole-set abstention semantics.
    probabilities = _forest_probabilities(model["trees"], vector, len(model["labels"]))
    scores = dict(zip(model["labels"], probabilities))
    confidence = min(max(value, 1 - value) for value in probabilities)
    abstained = confidence + 1e-12 < model["minimum_certainty"]
    activities = [label for label, probability in scores.items() if probability >= model["threshold"]]
    return {"activities": [] if abstained else activities, "probabilities": scores, "confidence": confidence,
            "algorithm": "random_forest",
            "abstained": abstained, "status": "uncertain" if abstained else "ready",
            "message": "Model uncertain." if abstained else "Trained model prediction (uncalibrated forest votes)."}


def _leaf_index(tree, vector):
    index, visited = 0, 0
    while tree["left"][index] != -1:
        visited += 1
        if visited > len(tree["left"]):
            raise ValueError("Invalid cycle in trained tree.")
        feature = tree["feature"][index]
        index = tree["left"][index] if vector[feature] <= tree["threshold"][index] else tree["right"][index]
    return index


def _boosting_probability(detector, vector):
    raw = detector["initial_log_odds"]
    for tree in detector["trees"]:
        raw += detector["learning_rate"] * tree["values"][_leaf_index(tree, vector)]
    if raw >= 0:
        return 1 / (1 + math.exp(-raw))
    exp = math.exp(raw)
    return exp / (1 + exp)


def _forest_probabilities(trees, vector, output_count):
    probabilities = [0.0] * output_count
    for tree in trees:
        index = _leaf_index(tree, vector)
        for column, value in enumerate(tree["positive"][index]):
            probabilities[column] += value / len(trees)
    return probabilities


def _encoded_session(session, catalogue, window_seconds, schema_version, cache, fingerprint=None):
    if cache is None:
        return encode_session(session, catalogue, window_seconds, schema_version=schema_version)
    # Include truth and reset metadata too: changed labels/experiments cannot
    # reuse stale rows, even if a caller supplies the same session identifier.
    # A precomputed fingerprint is passed only for training's private copies,
    # which are never modified after it is computed.
    if fingerprint is None:
        fingerprint = _fingerprint(session)
    key = _fingerprint([fingerprint, catalogue, float(window_seconds), schema_version])
    if key not in cache:
        cache[key] = encode_session(session, catalogue, window_seconds, schema_version=schema_version)
    return cache[key]


def _score(model, sessions, *, _encoding_cache=None, _fingerprints=None):
    records = []
    for session in sessions:
        _check_dictionary(session, model["catalogue"])
        names, rows = _encoded_session(session, model["catalogue"], model["window_seconds"],
                                       model.get("feature_schema_version", 1), _encoding_cache,
                                       None if _fingerprints is None else _fingerprints.get(id(session)))
        if names != model["feature_names"]:
            raise ValueError("Session feature schema differs from the trained model.")
        for vector, labels in rows:
            result = predict_vector(model, vector)
            records.append({"session_id": session["session_id"], "house_id": session["house_id"],
                            "expected": labels, **result})
    return score_predictions(model["labels"], records)


def score_predictions(labels, records):
    """Score labelled observations only, preserving the runtime's abstentions."""
    records = [row for row in records if row.get("expected") is not None]
    expected = [set(row["expected"]) for row in records]
    predicted = [set(row["activities"]) for row in records]
    classes = sorted(set(labels) | {label for truth in expected for label in truth})
    per_activity = {}
    tp_total = fp_total = fn_total = 0
    for label in classes:
        tp = sum(label in truth and label in guess for truth, guess in zip(expected, predicted))
        fp = sum(label not in truth and label in guess for truth, guess in zip(expected, predicted))
        fn = sum(label in truth and label not in guess for truth, guess in zip(expected, predicted))
        precision, recall = tp / (tp + fp) if tp + fp else 0.0, tp / (tp + fn) if tp + fn else 0.0
        per_activity[label] = {"precision": precision, "recall": recall,
                               "f1": 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else 0.0,
                               "support": tp + fn, "tp": tp, "fp": fp, "fn": fn}
        tp_total, fp_total, fn_total = tp_total + tp, fp_total + fp, fn_total + fn
    denominator = 2 * tp_total + fp_total + fn_total
    # An uncertain activity abstains only for itself: decisions about the other
    # activities in the same observation are still scored.
    undecided = [set(row.get("uncertain_activities", labels if row["abstained"] else [])) for row in records]
    decided = [set(labels) - uncertain for uncertain in undecided]
    per_activity_coverage = {label: sum(label in known for known in decided) / len(records) if records else None
                             for label in labels}
    return {"labelled_samples": len(expected),
            "exact_match_accuracy": sum(bool(known) and truth - uncertain == guess - uncertain
                                        for truth, guess, uncertain, known in zip(expected, predicted, undecided, decided))
                                    / len(expected) if expected else None,
            "micro_f1": 2 * tp_total / denominator if expected and denominator else None,
            "macro_f1": sum(row["f1"] for row in per_activity.values()) / len(classes) if expected and classes else None,
            "per_activity": per_activity, "unknown_activities": sorted(set(classes) - set(labels)),
            "coverage": ((sum(per_activity_coverage.values()) / len(labels) if labels
                          else sum(not row["abstained"] for row in records) / len(records)) if records else None),
            "per_activity_coverage": per_activity_coverage,
            "predictions": records}


def _cycle_meter_types(sessions, labels, catalogue):
    """Find activities whose planned actions are all starts of metered cycles."""
    from har.routines import matches_routine_object

    cycle_types, other_actions = {}, set()
    measurements = catalogue["sensor_categories"]
    for session in sessions:
        plan = next(training_routine_plans([session]), None)
        if plan is None:
            other_actions.update(label for frame in session["frames"] for label in frame.get("labels") or ())
            continue
        layout = session["frames"][0]
        metered = {sensor.get("associated_device") for sensor in layout["sensors"] if any(
            measurements.get(category_name(category, "sensor", catalogue), {}).get("measurement") == "power"
            for category in sensor["categories"])}
        for period in plan.get("periods", []):
            activities = labels.intersection(period.get("labels") or ())
            if not activities:
                continue
            if period["mode"] != "start_cycle":
                other_actions.update(activities)
                continue
            objects = [obj for obj in layout["devices"] if matches_routine_object(period, obj, catalogue)]
            if not objects or any(obj["name"] not in metered for obj in objects):
                other_actions.update(activities)
                continue
            for label in activities:
                cycle_types.setdefault(label, set()).update(cycle_type_key(obj["type"]) for obj in objects)
    return {label: sorted(types) for label, types in cycle_types.items() if label not in other_actions}


def _training_workers():
    """Threads for one fitting stage; fitted trees do not depend on this count."""
    return max(1, min(8, os.cpu_count() or 1))


def _prepare_source(sessions, source_house_id):
    """Validate private copies of independent source sessions once per training run."""
    source = [copy.deepcopy(session) for session in sessions
              if session.get("house_id") == source_house_id and session.get("partition") == "source"]
    if len(source) < 3:
        raise ValueError("Record at least 3 independent source sessions, resetting the simulation between sessions.")
    identities, traces = set(), set()
    for index, session in enumerate(source):
        session = validate_session(session)
        source[index] = session
        identity = session.get("simulation_session_id", session["session_id"])
        if identity in identities:
            raise ValueError("Several recordings belong to one simulation session. Reset between independent source sessions.")
        identities.add(identity)
        trace = _observation_fingerprint(session)
        if trace in traces:
            raise ValueError("Copied observation traces are not independent source sessions.")
        traces.add(trace)
    # Training only reads these copies, so their fingerprints stay valid for
    # the model record and the encoding cache of every algorithm.
    return {"sessions": source, "identities": identities, "traces": traces,
            "fingerprints": {id(session): _fingerprint(session) for session in source}}


def _fit_concurrently(labels, fit, advance):
    """Fit independent per-activity classifiers in threads, keeping label order.

    ``fit(column, label, stop)`` must end early once ``stop`` is set. A
    cancellation raised by ``advance`` stops running fits and drops queued ones.
    """
    stop, results = threading.Event(), {}
    executor = ThreadPoolExecutor(max_workers=min(_training_workers(), len(labels)),
                                  thread_name_prefix="har-training")
    try:
        pending = {executor.submit(fit, column, label, stop): label for column, label in enumerate(labels)}
        while pending:
            done, _ = wait(pending, timeout=.1, return_when=FIRST_COMPLETED)
            for future in done:
                results[pending.pop(future)] = future.result()
            # Report while waiting too, so a cancelled preparation raises promptly.
            advance(len(results))
    except BaseException:
        stop.set()
        raise
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
    return {label: results[label] for label in labels}


def train_source(sessions, source_house_id, *, window_seconds=600, seed=42, algorithm="random_forest",
                 feature_schema_version=None, progress=None, on_diagnostics=None, _encoding_cache=None,
                 _prepared=None):
    """Fit on source sessions; target observations and labels are never inspected."""
    safe_identifier(source_house_id)
    if algorithm not in ALGORITHM_NAMES:
        raise ValueError("Unsupported HAR training algorithm.")
    prepared = _prepare_source(sessions, source_house_id) if _prepared is None else _prepared
    source, identities, traces = list(prepared["sessions"]), prepared["identities"], prepared["traces"]
    fingerprints = prepared["fingerprints"]
    source.sort(key=lambda session: session["session_id"])
    random.Random(seed).shuffle(source)
    held_out = max(1, len(source) // 5)
    training, validation, testing = source[2 * held_out:], source[:held_out], source[held_out:2 * held_out]
    training_labels = {label for session in training for frame in session["frames"] for label in (frame.get("labels") or [])}
    plans = list(training_routine_plans(training))
    requirements = activity_requirements(plans, training_labels)
    catalogue = validate_catalogue(training[0]["catalogue"])
    cycle_types = (_cycle_meter_types(training, training_labels, catalogue)
                   if feature_schema_version is None or feature_schema_version >= CYCLE_POWER_SCHEMA_VERSION else {})
    presence_locations = {}
    for plan in plans:
        for period in plan.get("periods", []):
            place = period.get("presence_at")
            if place is not None and training_labels.intersection(period.get("labels") or ()):
                presence_locations.setdefault(period["category"], set()).add(place.casefold())
    if feature_schema_version is None:
        if cycle_types:
            feature_schema_version = CYCLE_POWER_SCHEMA_VERSION
        elif presence_locations:
            feature_schema_version = PRESENCE_AT_SCHEMA_VERSION
        elif requirements:
            feature_schema_version = PRESENCE_SCHEMA_VERSION
        elif any(session["generator"].get("appliance_use_policy") == METERED_USE_POLICY
               for session in training if isinstance(session.get("generator"), dict)):
            feature_schema_version = SIMULATOR_USE_SCHEMA_VERSION
        else:
            feature_schema_version = (TIME_SCHEMA_VERSION if any(frame.get("clock_seconds") is not None
                for session in training for frame in session["frames"]) else FEATURE_SCHEMA_VERSION)
    if cycle_types:
        catalogue["cycle_power_types"] = sorted({kind for types in cycle_types.values() for kind in types})
    if presence_locations:
        if feature_schema_version < PRESENCE_AT_SCHEMA_VERSION:
            raise ValueError("Presence at a fixture requires the location-aware feature schema.")
        catalogue["presence_locations"] = {category: sorted(places) for category, places in presence_locations.items()}
        catalogue["presence_location_types"] = sorted({device["type"].casefold() for session in training
            for frame in session["frames"][:1] for device in frame["devices"] if is_fixture(device)})
    names = FeatureEncoder(catalogue, window_seconds, schema_version=feature_schema_version).feature_names
    clock_aware = feature_schema_version >= TIME_SCHEMA_VERSION
    if requirements and feature_schema_version < PRESENCE_SCHEMA_VERSION:
        raise ValueError("Activity presence requirements need the metered presence feature schema.")
    activity_count = len(training_labels)
    total_steps = len(training) + activity_count + 2

    def advance(done):
        if progress is not None:
            progress(done, total_steps)

    advance(0)
    rows = []
    for index, session in enumerate(training, 1):
        _check_dictionary(session, catalogue)
        _, encoded = _encoded_session(session, catalogue, window_seconds, feature_schema_version, _encoding_cache,
                                      fingerprints[id(session)])
        rows.extend(encoded)
        advance(index)
    context_columns = [index for index, name in enumerate(names)
                       if name.startswith("pir_context/") and name.endswith("/observed/latest")]
    context_samples = sum(any(vector[index] > 0 for index in context_columns) for vector, _ in rows)
    labels = sorted({label for _, truth in rows for label in truth})
    if not labels:
        raise ValueError("Training sessions need labelled positive activities as well as explicit no-activity examples.")
    constraints = training_time_constraints(training, labels)
    if constraints and not clock_aware:
        raise ValueError("Explicit activity time limits require training with observed simulated clocks.")
    import numpy as np
    import sklearn
    from sklearn.ensemble import RandomForestClassifier, GradientBoostingClassifier
    from sklearn.utils.class_weight import compute_sample_weight
    x = np.asarray([vector for vector, _ in rows], dtype=np.float32)
    y = np.asarray([[int(label in truth) for label in labels] for _, truth in rows], dtype=np.int8)
    if any(len(set(y[:, column])) < 2 for column in range(len(labels))):
        raise ValueError("Each training activity needs positive and negative examples. Label idle frames as No activity.")
    labelled_frames = [(session, frame) for session in training for frame in session["frames"]
                       if frame.get("labels") is not None]
    diagnostics = analyze_input_overlap(names, x, y, labels, catalogue,
        synthetic=[session.get("provenance") == "scripted-synthetic" for session, _ in labelled_frames],
        clocks=[frame.get("clock_seconds") if clock_aware else None
                for _, frame in labelled_frames])
    diagnostics["source_house_id"] = source_house_id
    if on_diagnostics is not None:
        on_diagnostics(copy.deepcopy(diagnostics))
    augmented_clocks = 0
    if clock_aware:
        clocks = training_clock_augmentation(training, seed)
        for index, clock in enumerate(clocks):
            if clock is not None:
                x[index, -4:] = clock_features({"clock_seconds": clock})
                augmented_clocks += 1
    contextual_labels = {label for plan in plans for label in habit_context_labels(plan)}
    # A forest's per-tree seeds are drawn before its threads start, so n_jobs
    # changes speed only; it is recorded as the value actually used.
    parameters = ({"n_estimators": 128, "max_depth": 12, "min_samples_leaf": 2,
                   "max_features": 1.0, "class_weight": "balanced_subsample", "random_state": seed,
                   "n_jobs": _training_workers()}
                  if algorithm == "random_forest" else
                  {"n_estimators": 128, "learning_rate": .1, "max_depth": 3,
                   "min_samples_leaf": 2, "loss": "log_loss", "random_state": seed})

    def fit_classifier(column, label, stop=None):
        selected = None
        if label in requirements:
            channels = {name for pair in requirement_channels(requirements[label]) for name in pair}
        elif label in cycle_types:
            channels = {f"cycle_power/{kind}/{measurement}" for kind in cycle_types[label] for measurement in
                        ("observed/latest", "active/latest", "active/age_since_change")}
        else:
            channels = set()
        if channels:
            selected = [index for index, name in enumerate(names)
                        if name in channels or (label in contextual_labels and name.startswith("clock/"))]
        inputs = x if selected is None else x[:, selected]
        # With sparse category channels, random feature subsets can favor the
        # absence of another activity over this activity's own sensor evidence.
        # Let each binary tree compare every observed input at each split.
        if algorithm == "random_forest":
            forest = RandomForestClassifier(**parameters).fit(inputs, y[:, column])
            return {"trees": _export_forest(forest, 1, selected), "threshold": .5, "minimum_certainty": .55}
        weights = compute_sample_weight("balanced", y[:, column])
        estimator = GradientBoostingClassifier(**parameters).fit(
            inputs, y[:, column], sample_weight=weights,
            monitor=None if stop is None else (lambda *_: stop.is_set()))
        return _export_boosting(estimator, selected)

    if algorithm == "random_forest":
        # Each forest already spreads its trees over threads.
        classifiers = {}
        for column, label in enumerate(labels):
            classifiers[label] = fit_classifier(column, label)
            advance(len(training) + column + 1)
    else:
        # Boosting stages are sequential, so independent activities run in parallel.
        classifiers = _fit_concurrently(labels, fit_classifier, lambda done: advance(len(training) + done))
    model = {"schema_version": 2,
             "kind": "independent_category_random_forest" if algorithm == "random_forest" else "independent_gradient_boosting",
             "algorithm": algorithm, "hyperparameters": parameters, "sklearn_version": sklearn.__version__,
             "sample_weighting": "balanced_subsample" if algorithm == "random_forest" else "balanced",
             "model_id": uuid4().hex,
             "created_at": datetime.now(timezone.utc).isoformat(), "source_house_id": source_house_id,
             "labels": labels, "catalogue": catalogue, "feature_names": names,
             "feature_schema_version": feature_schema_version,
             "input_diagnostics": diagnostics,
             "pir_context_training_samples": context_samples,
             "window_seconds": float(window_seconds), "classifiers": classifiers,
             "source_training_sessions": [session["session_id"] for session in training],
             "source_validation_sessions": [session["session_id"] for session in validation],
             "source_test_sessions": [session["session_id"] for session in testing],
             "source_session_fingerprints": {session["session_id"]: fingerprints[id(session)] for session in source},
             "source_simulation_ids": sorted(identities),
             "source_observation_fingerprints": sorted(traces),
             "training_provenance": sorted({session.get("provenance", "human-labelled") for session in training}),
             "seed": seed, "training_samples": len(rows),
             "confidence_note": "Model confidence is uncalibrated, including on another house."}
    if cycle_types:
        model["cycle_types_by_activity"] = cycle_types
    if diagnostics["warnings"]:
        model["confidence_note"] += " Source training contains conflicting sensor-input patterns; review input_diagnostics."
    if clock_aware:
        observed = sum(vector[-4] > 0 for vector, _ in rows)
        model["time_context"] = {"kind": "sensors-and-routine-clock", "strict_windows": constraints,
                                 "observed_training_samples": observed}
        if augmented_clocks:
            model["time_context"]["training_clock_augmentation"] = {
                "kind": "synthetic-flexible-window-shifts", "version": 1, "seed": seed,
                "shifted_windows": augmented_clocks,
                "eligible_shift_probability": FLEXIBLE_CLOCK_SHIFT_PROBABILITY,
            }
        model["confidence_note"] += " Predictions also depend on the person's routine and simulated clock."
    if feature_schema_version >= SIMULATOR_USE_SCHEMA_VERSION:
        model["confidence_note"] += " Appliance-use features are derived from meter and PIR readings."
    if requirements:
        model["presence_requirements"] = requirements
    validate_model(model)
    model["source_validation_metrics"] = _score(model, validation, _encoding_cache=_encoding_cache,
                                                _fingerprints=fingerprints)
    advance(total_steps - 1)
    model["source_test_metrics"] = _score(model, testing, _encoding_cache=_encoding_cache,
                                          _fingerprints=fingerprints)
    advance(total_steps)
    return model


def train_comparison(sessions, source_house_id, *, window_seconds=600, seed=42, progress=None,
                     on_diagnostics=None, _encoding_cache=None):
    """Fit a reproducible pair with the same source-only split and inputs."""
    models = {}
    encoding_cache = {} if _encoding_cache is None else _encoding_cache
    safe_identifier(source_house_id)
    # Both algorithms read the same private, validated source copies.
    prepared = _prepare_source(sessions, source_house_id)
    for index, algorithm in enumerate(ALGORITHM_NAMES):
        update = (lambda done, total, index=index: progress(index + done / total, len(ALGORITHM_NAMES))) \
                 if progress is not None else None
        models[algorithm] = train_source(sessions, source_house_id, window_seconds=window_seconds,
                                         seed=seed, algorithm=algorithm, progress=update,
                                         on_diagnostics=on_diagnostics if index == 0 else None,
                                         _encoding_cache=encoding_cache, _prepared=prepared)
    primary = models["random_forest"]
    model = {field: copy.deepcopy(primary[field]) for field in _SHARED_FIELDS}
    model.update(schema_version=3, kind=COMPARISON_KIND, model_id=uuid4().hex,
                 feature_schema_version=primary["feature_schema_version"],
                 pir_context_training_samples=primary["pir_context_training_samples"],
                 input_diagnostics=copy.deepcopy(primary["input_diagnostics"]),
                 created_at=datetime.now(timezone.utc).isoformat(), models=models,
                 confidence_note="Both models have uncalibrated confidence; compare held-out labelled metrics.")
    if "time_context" in primary:
        model["time_context"] = copy.deepcopy(primary["time_context"])
        model["confidence_note"] += " Predictions also depend on the person's routine and simulated clock."
    if model["feature_schema_version"] >= SIMULATOR_USE_SCHEMA_VERSION:
        model["confidence_note"] += " Appliance-use features are derived from meter and PIR readings."
    if "presence_requirements" in primary:
        model["presence_requirements"] = copy.deepcopy(primary["presence_requirements"])
    if "cycle_types_by_activity" in primary:
        model["cycle_types_by_activity"] = copy.deepcopy(primary["cycle_types_by_activity"])
    for field in ("source_validation_metrics", "source_test_metrics"):
        model[field] = {"algorithms": {algorithm: child[field] for algorithm, child in models.items()}}
    return validate_model(model)


def evaluate_model(model, sessions, *, _encoding_cache=None):
    """Score held-out source and other-house target sessions using full frames.

    Remaining entries may be metadata summaries for archive identity checks.
    """
    validate_model(model)
    if model["kind"] == COMPARISON_KIND:
        reports = {algorithm: evaluate_model(child, sessions, _encoding_cache=_encoding_cache)
                   for algorithm, child in model["models"].items()}
        return {"model_id": model["model_id"], "source_house_id": model["source_house_id"],
                "kind": COMPARISON_KIND, "algorithms": reports,
                "source_training_sessions": model["source_training_sessions"],
                "source_validation_sessions": model["source_validation_sessions"],
                "source_test_sessions": model["source_test_sessions"], "seed": model["seed"],
                "window_seconds": model["window_seconds"], "training_samples": model["training_samples"],
                "feature_schema_version": model.get("feature_schema_version", 1),
                "time_context": copy.deepcopy(model.get("time_context")),
                "input_diagnostics": copy.deepcopy(model.get("input_diagnostics")),
                "pir_context_training_samples": model.get("pir_context_training_samples", 0),
                "source_validation": {"algorithms": {
                    algorithm: child["source_validation_metrics"] for algorithm, child in model["models"].items()}},
                "note": "Paired source-only training; identical splits and inputs. Target data is evaluation only."}
    source_id = model["source_house_id"]
    target, source_test, ignored = [], [], []
    source_simulations = set(model.get("source_simulation_ids", []))
    source_traces = set(model.get("source_observation_fingerprints", []))
    for session in sessions:
        if session.get("house_id") == source_id:
            source_simulations.add(session.get("simulation_session_id", session.get("session_id")))
    seen = set()
    for session in sessions:
        session_id = session.get("session_id")
        if session_id in seen:
            raise ValueError("A session was supplied more than once.")
        seen.add(session_id)
        if session.get("house_id") == source_id:
            ignored.append(session_id)
            if session_id in model["source_test_sessions"]:
                session = validate_session(session)
                if _fingerprint(session) != model["source_session_fingerprints"].get(session_id):
                    raise ValueError("A held-out source session changed after training.")
                source_test.append(session)
        elif session.get("partition") == "target":
            session = validate_session(session)
            if session.get("simulation_session_id", session_id) in source_simulations:
                raise ValueError("A target session shares a source simulation identity. Record it independently.")
            if _observation_fingerprint(session) in source_traces:
                raise ValueError("A target session copies source observations. Record it independently.")
            target.append(session)
    report = _score(model, target, _encoding_cache=_encoding_cache)
    report.update({"model_id": model["model_id"], "source_house_id": source_id,
                   "feature_schema_version": model.get("feature_schema_version", 1),
                   "pir_context_training_samples": model.get("pir_context_training_samples", 0),
                   "test_houses": len({session["house_id"] for session in target}),
                   "target_sessions": len(target), "excluded_source_sessions": ignored,
                   "target_independent_sessions": len({session.get("simulation_session_id", session["session_id"]) for session in target}),
                   "scope": "synthetic" if ("scripted-synthetic" in model.get("training_provenance", [])
                                              or any(session.get("provenance") == "scripted-synthetic" for session in target)) else "human-labelled",
                   "source_test": _score(model, source_test, _encoding_cache=_encoding_cache),
                   "time_context": copy.deepcopy(model.get("time_context")),
                   "input_diagnostics": copy.deepcopy(model.get("input_diagnostics")),
                   "note": "Only labelled frames are scored; unlabelled frames supply temporal context. Target data is never used to train."})
    return report
