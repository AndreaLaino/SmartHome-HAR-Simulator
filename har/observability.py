"""Source-training input overlap diagnostics, independent of model scores."""

import hashlib


def _noise_steps(names, values, catalogue):
    import numpy as np

    steps = np.full(len(names), 1e-6)
    for column, name in enumerate(names):
        parts = name.split("/")
        if name == "observed_window_seconds" or parts[-1] == "age_since_change":
            steps[column] = 60.0
        elif parts[-1] == "changes":
            steps[column] = 1.0
        else:
            category = parts[1] if parts[0] == "sensor" else parts[2] if parts[0] == "room" else None
            measurement = catalogue["sensor_categories"].get(category, {}).get("measurement")
            primitive = parts[-2] if len(parts) > 1 else ""
            if primitive in {"normalized", "power_fraction"} and measurement not in {"presence", "contact"}:
                steps[column] = .05
            elif primitive == "value" and measurement == "temperature":
                steps[column] = .2
            elif primitive == "power_w" or primitive == "value" and measurement not in {"presence", "contact"}:
                positive = np.abs(values[:, column])
                positive = positive[positive > 0]
                steps[column] = max(.001, float(np.median(positive)) * .05) if len(positive) else .001
    return steps


def analyze_input_overlap(names, x, y, labels, catalogue, *, synthetic, clocks):
    """Find conflicting binary labels for equal/nearby measured histories.

    Clock features are checked separately. Only explicitly scripted synthetic
    data use noise bands; other observations require exact float32 model inputs.
    This is a conservative warning about observed overlaps, not a proof of
    unobservability or a change to the recognition thresholds/decisions.
    """
    import numpy as np

    if not np.isfinite(x).all():
        raise ValueError("Observation features exceed the model's numeric range.")
    columns = [index for index, name in enumerate(names) if not name.startswith("clock/")]
    selected = x[:, columns]
    varying = np.flatnonzero(selected.max(axis=0) != selected.min(axis=0))
    columns = [columns[index] for index in varying]
    values = x[:, columns].astype(np.float64)
    values[values == 0] = 0.0  # Canonicalize signed zero without losing observations.
    synthetic = np.asarray(synthetic, dtype=bool)
    steps = _noise_steps([names[index] for index in columns], values[synthetic], catalogue) if synthetic.any() else np.ones(len(columns))
    quantized = np.rint(values[synthetic] / steps) if synthetic.any() else None
    if quantized is not None:
        quantized[quantized == 0] = 0.0
    groups, members, match_kinds = {}, [], []

    def add_group(key, index, kind):
        group = groups.get(key)
        if group is None:
            group = groups[key] = len(members)
            members.append([])
            match_kinds.append(kind)
        members[group].append(index)

    for index in range(len(x)):
        add_group(("exact", hashlib.sha256(values[index].tobytes()).digest()), index, "exact")
    for row, index in enumerate(np.flatnonzero(synthetic)):
        add_group(("synthetic", hashlib.sha256(quantized[row].tobytes()).digest()), int(index), "synthetic-noise-band")
    overlap = np.zeros(y.shape, dtype=bool)
    simultaneous = np.zeros(y.shape, dtype=bool)
    unknown_clock = np.zeros(y.shape, dtype=bool)
    examples, best_support = {}, {}
    for indices, match_kind in zip(members, match_kinds):
        if len(indices) < 2:
            continue
        counts = y[indices].sum(axis=0)
        conflict = (counts > 0) & (counts < len(indices))
        if not conflict.any():
            continue
        columns_in_conflict = np.flatnonzero(conflict)
        overlap[np.ix_(indices, columns_in_conflict)] = True
        by_clock = {}
        for index in indices:
            minute = int(clocks[index] // 60) if clocks[index] is not None else None
            by_clock.setdefault(minute, []).append(index)
        if None in by_clock:
            unknown_clock[np.ix_(by_clock[None], columns_in_conflict)] = True
        for minute, clock_indices in by_clock.items():
            if minute is None:
                continue
            count = y[clock_indices].sum(axis=0)
            columns_at_same_time = np.flatnonzero((count > 0) & (count < len(clock_indices)))
            simultaneous[np.ix_(clock_indices, columns_at_same_time)] = True
        for column in np.flatnonzero(conflict):
            support = min(int(counts[column]), len(indices) - int(counts[column]))
            if support <= best_support.get(column, 0):
                continue
            best_support[column] = support
            present = next(index for index in indices if y[index, column])
            absent = next(index for index in indices if not y[index, column])
            examples[labels[column]] = {
                "positive_row": present, "negative_row": absent,
                "positive_labels": [label for label, value in zip(labels, y[present]) if value],
                "negative_labels": [label for label, value in zip(labels, y[absent]) if value],
                "positive_clock_seconds": clocks[present], "negative_clock_seconds": clocks[absent],
                "match_kind": match_kind,
            }
    activities, warnings = {}, []
    for column, label in enumerate(labels):
        positives = int(np.count_nonzero(overlap[:, column] & (y[:, column] > 0)))
        negatives = int(np.count_nonzero(overlap[:, column] & (y[:, column] == 0)))
        same_time = int(np.count_nonzero(simultaneous[:, column] & (y[:, column] > 0)))
        missing_time = int(np.count_nonzero(unknown_clock[:, column]))
        activities[label] = {"positive_samples": int(y[:, column].sum()),
                             "overlap_positive_samples": positives,
                             "overlap_negative_samples": negatives,
                             "same_clock_overlap_positive_samples": same_time,
                             "missing_clock_overlap_samples": missing_time,
                             "example": examples.get(label)}
        if not positives:
            continue
        unresolved = bool(same_time or missing_time)
        detail = ("Conflicts also occur in the same recorded minute or without a recorded clock."
                  if unresolved else "Recorded routine times separate these examples; sensors alone do not.")
        warnings.append({"activity": label, "kind": "overlap-without-time-separation" if unresolved else "sensor-overlap-time-context",
                         "message": f"{label}: similar sensor histories have conflicting labels "
                                    f"({positives} windows with this label and {negatives} without it). {detail}"})
    warnings.sort(key=lambda item: (item["kind"] != "overlap-without-time-separation",
                                   -activities[item["activity"]]["overlap_positive_samples"]
                                   / max(1, activities[item["activity"]]["positive_samples"]),
                                   item["activity"]))
    return {"schema_version": 1, "kind": "source-training-input-overlap", "scope": "source-training-only",
            "samples": len(x), "activities": activities, "warnings": warnings,
            "row_order": "source_training_sessions order, labelled frames only",
            "matching": {"history_features": len(columns), "synthetic_relative_band": .05,
                         "synthetic_normalized_band": .05, "synthetic_temperature_band_c": .2,
                         "synthetic_time_band_seconds": 60,
                         "other_data": "exact-float32-model-inputs", "clock_compared_separately": True},
            "note": "Similar scripted synthetic inputs are grouped within small noise bands; other observations require exact model inputs. "
                    "This check can miss overlaps at band boundaries and does not prove that an activity is observable or measure accuracy. "
                    "Review labels and independent presence/interaction measurements. Model confidence does not establish the person's activity."}


def format_input_diagnostics(report, *, limit=None):
    if not report:
        return ""
    warnings = report.get("warnings", [])
    lines = ["Source input check (training split only)"]
    if warnings:
        lines.extend("• " + item["message"] for item in (warnings if limit is None else warnings[:limit]))
        if limit is not None and len(warnings) > limit:
            lines.append(f"{len(warnings) - limit} more activities: see Preview or the model report.")
        lines.append("Review labels and independent sensor measurements; confidence alone does not establish an activity.")
    else:
        lines.append("No overlapping input patterns found at this check's resolution. This does not establish accuracy or guarantee observability.")
    return "\n".join(lines)
