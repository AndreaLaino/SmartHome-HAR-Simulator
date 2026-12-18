#!/usr/bin/env python3
"""Run the within-home and cross-home HAR experiments on a window dataset.

Reads a folder written by scripts/build_window_dataset.py and compares, for two
houses A and B:

- E1 within-home: train on A's training days, test on A's test days (and B->B);
- E2 cross-home: the same model, without retraining, tested on B's test days
  (and B->A), so within-home and cross-home results use the same test days;
- E3 raw IDs vs semantic: E1/E2 with one column group per original sensor ID;
  sensors the training house does not have are ignored, and sensors missing in
  the test house read as 0;
- E4 missing modality: E1/E2 without smart meters (Sensor_Power columns) or
  without presence sensors (Sensor_Presence columns), removed from training
  and test alike.

Every input also runs in a "_time" variant that adds the dataset's context
columns (time of day and synthetic weekday, as sine and cosine). Comparing an
input with its variant shows how much the time alone contributes; datasets
built before context columns existed run without the variants.

Days are split per house by k-fold cross-validation by day: a seeded shuffle
orders each house's days and divides them into k folds of nearly equal size,
the k whose test share 1/k is closest to the requested one (5 folds of 20% by
default; the report states the effective share). Each repetition tests one
fold, so k repetitions test every day exactly once, whatever the number of days
(further repetitions start a new shuffle). Every window of a day stays on the
same side. A and B must be different houses: each needs exactly one house ID,
and they may not share it or a recorded day.
Only windows with a known activity are used. The activity, the house and the
window identity are never model inputs; the time is one only in "_time" inputs. Logistic Regression,
Random Forest and Gradient Boosting are trained on the same rows.

Metrics are accuracy, balanced accuracy and macro-F1 (mean and standard
deviation over repetitions), per-activity precision, recall and F1 (mean over
the repetitions whose test days contain the activity), and confusion matrices
summed over repetitions. These are results on synthetic simulated days, not
measurements on real people. --force replaces only results written earlier by
this script that hold nothing else.

Example:
    python scripts/run_har_experiments.py --dataset saves/har_datasets/<folder> \\
        --house-a "<house A>" --house-b "<house B>"
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sys
import tempfile

import numpy as np
import pandas as pd
import sklearn
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (accuracy_score, balanced_accuracy_score, confusion_matrix, f1_score,
                             precision_recall_fscore_support)
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from har import storage  # noqa: E402
from scripts.output_folder import check_destination, is_earlier_output, publish  # noqa: E402

FORMAT_VERSION = 2
MODELS = ("logistic_regression", "random_forest", "gradient_boosting")
MODEL_NAMES = {"logistic_regression": "Logistic Regression", "random_forest": "Random Forest",
               "gradient_boosting": "Gradient Boosting"}
# (input name, features, removed modality)
BASE_INPUTS = (("semantic", "semantic", None), ("raw_ids", "raw_ids", None),
               ("semantic_no_power", "semantic", "power"), ("semantic_no_presence", "semantic", "presence"))
# (input name, features, removed modality, with context columns): each input without and with time.
INPUTS = tuple((name + suffix, features, removed, timed) for name, features, removed in BASE_INPUTS
               for suffix, timed in (("", False), ("_time", True)))
BASE_NOTES = {
    "semantic": "Dictionary-fixed semantic columns, identical in both houses.",
    "raw_ids": "One column group per original sensor ID of the training house.",
    "semantic_no_power": "Semantic columns without smart meters (all Sensor_Power columns set to 0).",
    "semantic_no_presence": "Semantic columns without presence sensors (all Sensor_Presence columns set to 0).",
}
INPUT_NOTES = {**BASE_NOTES, **{f"{name}_time": f"{note} Plus time of day and synthetic weekday (context columns)."
                                for name, note in BASE_NOTES.items()}}


def make_model(name, seed):
    if name == "logistic_regression":
        return make_pipeline(StandardScaler(), LogisticRegression(max_iter=2000))
    if name == "random_forest":
        return RandomForestClassifier(n_estimators=200, random_state=seed, n_jobs=-1)
    if name == "gradient_boosting":
        return HistGradientBoostingClassifier(random_state=seed)
    raise ValueError(f"Unknown model {name}.")


def experiment_name(features, removed, within):
    scope = "within" if within else "cross"
    if features == "raw_ids":
        return f"E3_raw_ids_{scope}"
    if removed is not None:
        return f"E4_no_{removed}_{scope}"
    return "E1_within_home" if within else "E2_cross_home"


def masked_columns(columns, removed):
    if removed == "power":
        # Datasets of format 1 named meter columns <Device category>__<key>, without the sensor category.
        return [column for column in columns if "__Sensor_Power__" in column
                or (column.startswith("Device_") and column.count("__") == 1)]
    if removed == "presence":
        return [column for column in columns if "__Sensor_Presence__" in column]
    return []


def load_dataset(folder: Path, houses):
    metadata = storage.read_json(folder / "metadata.json")
    identity = {"house": str, "house_id": str, "session_id": str, "activity": str}
    semantic = pd.read_csv(folder / "windows_semantic.csv", keep_default_na=False, na_values=[""], dtype=identity)
    raw = pd.read_csv(folder / "windows_raw_ids.csv", keep_default_na=False, na_values=[""], dtype=identity)
    for name, table in (("windows_semantic.csv", semantic), ("windows_raw_ids.csv", raw)):
        missing = [house for house in houses if house not in set(table["house"])]
        if missing:
            raise ValueError(f"{name} has no windows for {', '.join(missing)}.")
    key = ["house", "session_id", "window"]
    semantic = semantic[semantic["house"].isin(houses) & semantic["activity"].notna()].reset_index(drop=True)
    raw = raw[raw["house"].isin(houses) & raw["activity"].notna()].set_index(key).loc[
        pd.MultiIndex.from_frame(semantic[key])].reset_index()
    if not (raw["activity"].to_numpy() == semantic["activity"].to_numpy()).all():
        raise ValueError("The semantic and raw-ID tables disagree on the activities of the same windows.")
    return metadata, semantic, raw


def fold_count(test_share, days):
    """Folds of the day split: the number whose test share 1/k is closest to the requested one.

    At least 2 folds and at most one per day; a tie takes the smaller number of folds.
    """
    return min(range(2, max(2, days) + 1), key=lambda folds: (abs(1 / folds - test_share), folds))


def split_days(table, houses, seed, test_share, repeat):
    """Test days of one repetition: one fold of a seeded shuffle of each house's days.

    The shuffled days are divided into k folds whose sizes differ by at most one day, so the
    first k repetitions test every day exactly once; later repetitions start a new shuffle.
    """
    splits = {}
    for index, house in enumerate(houses):
        days = sorted(str(day) for day in table.loc[table["house"] == house, "session_id"].unique())
        if len(days) < 2:
            raise ValueError(f"{house} needs at least two recorded days to split training and test days.")
        folds = fold_count(test_share, len(days))
        cycle, fold = divmod(repeat, folds)
        order = list(np.random.RandomState([seed, cycle, index]).permutation(days))
        size, larger = divmod(len(order), folds)  # The first `larger` folds have one more day.
        start = fold * size + min(fold, larger)
        test = order[start:start + size + (fold < larger)]
        splits[house] = {"train": sorted(set(days) - set(test)), "test": sorted(test)}
    return splits


def house_id(semantic, raw, house):
    """The one house ID of a house's windows, the same in both tables."""
    found = []
    for name, table in (("windows_semantic.csv", semantic), ("windows_raw_ids.csv", raw)):
        if "house_id" not in table.columns:
            raise ValueError(f"{name} has no house_id column; rebuild the dataset with build_window_dataset.py.")
        ids = table.loc[table["house"] == house, "house_id"]
        values = set(ids.dropna().str.strip())
        if ids.isna().any() or "" in values or len(values) != 1:
            raise ValueError(f"{house} must have exactly one house ID in {name}; found "
                             f"{', '.join(sorted(values)) or 'none'}{' and empty cells' if ids.isna().any() else ''}.")
        found.append(values.pop())
    if found[0] != found[1]:
        raise ValueError(f"{house} has house ID {found[0]} in windows_semantic.csv but {found[1]} in "
                         "windows_raw_ids.csv.")
    return found[0]


def raw_columns_for(raw, house, columns):
    """Raw-ID columns of the sensors the house has (non-empty in its windows)."""
    rows = raw[raw["house"] == house]
    return [column for column in columns if rows[column].notna().any()]


def evaluate(truth, predicted, labels):
    precision, recall, f1, support = precision_recall_fscore_support(
        truth, predicted, labels=labels, zero_division=0)
    present = [label for label in labels if label in set(truth)]
    return {
        "accuracy": float(accuracy_score(truth, predicted)),
        "balanced_accuracy": float(balanced_accuracy_score(truth, predicted)),
        "macro_f1": float(f1_score(truth, predicted, labels=present, average="macro", zero_division=0)),
        "per_activity": {label: {"precision": float(p), "recall": float(r), "f1": float(f), "support": int(s)}
                         for label, p, r, f, s in zip(labels, precision, recall, f1, support)},
        "confusion_matrix": confusion_matrix(truth, predicted, labels=labels).tolist(),
        "test_windows": len(truth),
    }


def run(folder: Path, house_a: str, house_b: str, *, repeats=5, seed=0, test_share=0.2, models=MODELS,
        progress=None):
    houses = [house_a, house_b]
    if house_a == house_b:
        raise ValueError("Choose two different houses.")
    if not 0 < test_share <= 0.5:
        raise ValueError("The test share must be above 0 and at most 0.5, so that there are at least two folds.")
    if type(repeats) is not int or repeats < 1:
        raise ValueError("Repetitions must be a positive integer.")
    metadata, semantic, raw = load_dataset(folder, houses)
    identity = house_id(semantic, raw, house_a)
    if house_id(semantic, raw, house_b) == identity:
        raise ValueError(f"{house_a} and {house_b} have the same house ID ({identity}): they are one house under "
                         "two names, so cross-home results would not compare different houses.")
    if set(semantic.loc[semantic["house"] == house_a, "session_id"]) & set(
            semantic.loc[semantic["house"] == house_b, "session_id"]):
        raise ValueError("The two houses share recorded days; a day must belong to one house.")
    folds = {house: fold_count(test_share, semantic.loc[semantic["house"] == house, "session_id"].nunique())
             for house in houses}
    labels = sorted(semantic["activity"].unique())
    semantic_columns = metadata["feature_columns"]
    raw_all = metadata["raw_feature_columns"]
    context = list(metadata.get("context_columns") or [])
    inputs = [item for item in INPUTS if context or not item[3]]
    evaluations, splits = [], []
    for repeat in range(repeats):
        split_seed = seed + repeat
        split = split_days(semantic, houses, seed, test_share, repeat)
        splits.append({"repeat": repeat, "model_seed": split_seed, "houses": split})
        for train_house in houses:
            train_days = set(split[train_house]["train"])
            train_rows = (semantic["house"] == train_house) & semantic["session_id"].isin(train_days)
            for input_name, features, removed, timed in inputs:
                if features == "semantic":
                    table, columns = semantic, semantic_columns
                else:
                    table, columns = raw, raw_columns_for(raw, train_house, raw_all)
                hidden = masked_columns(columns, removed)
                x_train = table.loc[train_rows, columns].fillna(0).to_numpy(dtype=float)
                if hidden:
                    x_train[:, [columns.index(column) for column in hidden]] = 0
                if timed:
                    x_train = np.hstack([x_train, semantic.loc[train_rows, context].fillna(0).to_numpy(dtype=float)])
                y_train = semantic.loc[train_rows, "activity"].to_numpy()
                for model_name in models:
                    model = make_model(model_name, split_seed).fit(x_train, y_train)
                    for test_house in houses:
                        test_days = set(split[test_house]["test"])
                        if test_house == train_house and test_days & train_days:
                            raise ValueError("A day is in both the training and the test set.")
                        test_rows = (semantic["house"] == test_house) & semantic["session_id"].isin(test_days)
                        x_test = table.loc[test_rows, columns].fillna(0).to_numpy(dtype=float)
                        if hidden:
                            x_test[:, [columns.index(column) for column in hidden]] = 0
                        if timed:
                            x_test = np.hstack([x_test, semantic.loc[test_rows, context].fillna(0).to_numpy(dtype=float)])
                        truth = semantic.loc[test_rows, "activity"].to_numpy()
                        result = evaluate(truth, model.predict(x_test), labels)
                        evaluations.append({
                            "experiment": experiment_name(features, removed, train_house == test_house),
                            "train_house": train_house, "test_house": test_house, "input": input_name,
                            "model": model_name, "repeat": repeat, "seed": split_seed,
                            "train_windows": int(train_rows.sum()), "train_days": len(train_days),
                            "test_days": len(test_days), "features": len(columns) + (len(context) if timed else 0),
                            "masked_features": len(hidden), **result})
                    if progress is not None:
                        progress(f"repeat {repeat + 1}/{repeats}: trained {MODEL_NAMES[model_name]} on "
                                 f"{train_house} ({input_name})")
    # Share of each house's days tested, averaged over the repetitions actually run.
    effective = {house: round(float(np.mean([len(split["houses"][house]["test"]) / (
        len(split["houses"][house]["test"]) + len(split["houses"][house]["train"])) for split in splits])), 4)
        for house in houses}
    return {"labels": labels, "evaluations": evaluations, "splits": splits, "folds": folds,
            "effective_test_share": effective, "metadata": metadata,
            "inputs": [item[0] for item in inputs],
            "windows": {house: semantic.loc[semantic["house"] == house, "activity"].value_counts().sort_index()
                        .to_dict() for house in houses}}


def summarize(evaluations):
    table = pd.DataFrame([{key: value for key, value in item.items()
                           if key not in ("per_activity", "confusion_matrix")} for item in evaluations])
    group = ["experiment", "train_house", "test_house", "input", "model"]
    summary = table.groupby(group, sort=False).agg(
        accuracy_mean=("accuracy", "mean"), accuracy_std=("accuracy", "std"),
        balanced_accuracy_mean=("balanced_accuracy", "mean"), balanced_accuracy_std=("balanced_accuracy", "std"),
        macro_f1_mean=("macro_f1", "mean"), macro_f1_std=("macro_f1", "std"),
        repeats=("repeat", "count"), train_days=("train_days", "mean"), test_days=("test_days", "mean"),
        test_windows_per_repeat=("test_windows", "mean"), features=("features", "first")).reset_index()
    for column in ("train_days", "test_days"):
        # Folds may differ by one day, which gives a fractional mean; whole numbers stay integers.
        if (summary[column] % 1 == 0).all():
            summary[column] = summary[column].astype(int)
    return summary.fillna({"accuracy_std": 0.0, "balanced_accuracy_std": 0.0, "macro_f1_std": 0.0})


def per_activity(evaluations, labels):
    rows = []
    group = {}
    for item in evaluations:
        key = (item["experiment"], item["train_house"], item["test_house"], item["input"], item["model"])
        group.setdefault(key, []).append(item)
    for key, items in group.items():
        for label in labels:
            values = [item["per_activity"][label] for item in items]
            # A repetition whose test days lack the activity has no score for it, not a score of 0.
            present = [value for value in values if value["support"] > 0]
            rows.append({**dict(zip(("experiment", "train_house", "test_house", "input", "model"), key)),
                         "activity": label,
                         **{metric: float(np.mean([value[metric] for value in present])) if present else np.nan
                            for metric in ("precision", "recall", "f1")},
                         "repeats_with_activity": len(present),
                         "support_total": int(sum(value["support"] for value in values))})
    return pd.DataFrame(rows)


def confusion_rows(evaluations, labels):
    totals = {}
    for item in evaluations:
        key = (item["experiment"], item["train_house"], item["test_house"], item["input"], item["model"])
        matrix = np.array(item["confusion_matrix"])
        totals[key] = totals.get(key, 0) + matrix
    rows = []
    for key, matrix in totals.items():
        for i, true in enumerate(labels):
            for j, predicted in enumerate(labels):
                rows.append({**dict(zip(("experiment", "train_house", "test_house", "input", "model"), key)),
                             "true_activity": true, "predicted_activity": predicted, "windows": int(matrix[i, j])})
    return pd.DataFrame(rows)


def _percent(mean, std):
    return f"{100 * mean:.1f} ± {100 * std:.1f}"


def markdown_report(result, summary, confusion, *, dataset, house_a, house_b, repeats, test_share):
    labels = result["labels"]
    folds, effective = result["folds"], result["effective_test_share"]
    fold_counts = sorted(set(folds.values()))
    fold_text = (f"{fold_counts[0]} folds" if len(fold_counts) == 1
                 else " and ".join(f"{count} folds for {house}" for house, count in folds.items()))
    shares = sorted(set(effective.values()))
    share_text = (f"{shares[0]:.1%}" if len(shares) == 1
                  else " and ".join(f"{share:.1%} for {house}" for house, share in effective.items()))
    lines = [
        "# HAR experiments: within-home and cross-home",
        "",
        f"Dataset: `{dataset}`. Houses: A = {house_a}, B = {house_b}. "
        f"Cross-validation by day: a seeded shuffle divides each house's days into {fold_text} of nearly equal "
        f"size, the number of folds closest to the requested test share of {test_share:.0%}. Each of the "
        f"{repeats} repetitions tests one fold, so as many repetitions as folds test every day once; the "
        f"repetitions run tested on average {share_text} of the days (effective test share). All windows "
        "of a day stay on one side. Cross-home tests use the other house's test days of the same repetition. "
        "Values are mean ± standard deviation over repetitions, in percent.",
        "Inputs never include the activity, the house or the window identity. Inputs ending in `_time` add the "
        "time of day and the synthetic weekday (sine and cosine); the others have no time. With a routine at "
        "about the same hours every day, time alone can identify activities, so compare each input with its "
        "`_time` variant. The dataset's `features.md` describes every column. "
        "Results come from synthetic simulated days, not from real people.",
        "",
        "Windows with a known activity: "
        + "; ".join(f"{house}: " + ", ".join(f"{label} {count}" for label, count in counts.items())
                    for house, counts in result["windows"].items()) + ".",
        "",
    ]
    for title, inputs in (("E1/E2: semantic inputs", ["semantic", "semantic_time"]),
                          ("E3: raw sensor IDs", ["raw_ids", "raw_ids_time"]),
                          ("E4: missing modality", ["semantic_no_power", "semantic_no_power_time",
                                                    "semantic_no_presence", "semantic_no_presence_time"])):
        lines += [f"## {title}", "",
                  "| Input | Model | Train → test | Accuracy | Balanced accuracy | Macro-F1 |",
                  "|---|---|---|---|---|---|"]
        for _, row in summary[summary["input"].isin(inputs)].iterrows():
            lines.append(f"| {row['input']} | {MODEL_NAMES[row['model']]} | {row['train_house']} → "
                         f"{row['test_house']} | {_percent(row['accuracy_mean'], row['accuracy_std'])} | "
                         f"{_percent(row['balanced_accuracy_mean'], row['balanced_accuracy_std'])} | "
                         f"{_percent(row['macro_f1_mean'], row['macro_f1_std'])} |")
        lines.append("")
    lines += ["## Confusion matrices (Random Forest, semantic inputs, summed over repetitions)", "",
              "Rows are true activities, columns predicted activities, values are windows.", ""]
    chosen = confusion[confusion["input"].isin(["semantic", "semantic_time"]) & (confusion["model"] == "random_forest")]
    for (name, train, test), part in chosen.groupby(["input", "train_house", "test_house"], sort=False):
        lines += [f"### {name}: {train} → {test}", "", "| True \\ predicted | " + " | ".join(labels) + " |",
                  "|---|" + "---|" * len(labels)]
        for true in labels:
            cells = part[part["true_activity"] == true].set_index("predicted_activity")["windows"]
            lines.append(f"| {true} | " + " | ".join(str(int(cells.get(label, 0))) for label in labels) + " |")
        lines.append("")
    return "\n".join(lines)


OUTPUT_FILES = ("summary.csv", "per_activity.csv", "confusion_matrices.csv", "report.md")


def _is_results(results) -> bool:
    return (type(results.get("format_version")) is int and "run_at" in results
            and isinstance(results.get("evaluations"), list) and isinstance(results.get("splits"), list))


def _check_destination(output: Path, replace: bool) -> None:
    """A destination must be new or empty; --force replaces only earlier results of this script."""
    check_destination(output, replace, description="a folder of experiment results",
                      is_earlier=lambda folder: is_earlier_output(folder, "results.json", OUTPUT_FILES, _is_results))


def write_outputs(result, output: Path, *, dataset, house_a, house_b, repeats, seed, test_share, models,
                  replace=False):
    _check_destination(output, replace)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(dir=output.parent, prefix=f".{output.name}.", suffix=".tmp"))
    try:
        labels = result["labels"]
        summary = summarize(result["evaluations"])
        confusion = confusion_rows(result["evaluations"], labels)
        summary.to_csv(temporary / "summary.csv", index=False, float_format="%.4f")
        per_activity(result["evaluations"], labels).to_csv(temporary / "per_activity.csv", index=False,
                                                           float_format="%.4f")
        confusion.to_csv(temporary / "confusion_matrices.csv", index=False)
        (temporary / "report.md").write_text(markdown_report(
            result, summary, confusion, dataset=dataset, house_a=house_a, house_b=house_b, repeats=repeats,
            test_share=test_share), encoding="utf-8")
        storage.atomic_json(temporary / "results.json", {
            "format_version": FORMAT_VERSION,
            "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "dataset": str(dataset), "dataset_built_at": result["metadata"].get("built_at"),
            "window_seconds": result["metadata"].get("window_seconds"),
            "houses": {"A": house_a, "B": house_b}, "repeats": repeats, "seed": seed, "test_share": test_share,
            "models": {name: MODEL_NAMES[name] for name in models},
            "inputs": {name: INPUT_NOTES[name] for name in result["inputs"]},
            "context_columns": result["metadata"].get("context_columns") or [],
            "scikit_learn": sklearn.__version__, "labels": labels, "windows": result["windows"],
            "house_sensors": {house: result["metadata"]["houses"].get(house) for house in (house_a, house_b)},
            "checks": ["Houses A and B have different house IDs and no recorded day in common.",
                       "Training rows come only from the training house's training days.",
                       "Within-home test days never appear in training.",
                       "Cross-home tests use the other house's test days and never train on that house.",
                       "As many repetitions as folds test every day of each house once.",
                       "Activity, house and window identity are not model inputs.",
                       "Time of day and weekday are inputs only in the _time variants."],
            "folds": result["folds"],
            "effective_test_share": result["effective_test_share"],
            "splits": result["splits"], "evaluations": result["evaluations"],
        })
        publish(temporary, output, lambda: _check_destination(output, replace))
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run within-home and cross-home HAR experiments on a window dataset.")
    parser.add_argument("--dataset", required=True, help="Folder written by build_window_dataset.py.")
    parser.add_argument("--house-a", required=True, help="Name of house A.")
    parser.add_argument("--house-b", required=True, help="Name of house B.")
    parser.add_argument("--repeats", type=int, default=5, help="Repetitions with different day splits (default: 5).")
    parser.add_argument("--seed", type=int, default=0, help="Seed of the day shuffle (default: 0).")
    parser.add_argument("--test-share", type=float, default=0.2,
                        help="Requested share of each house's days in one test fold, at most 0.5; the days are "
                             "divided into the number of folds closest to it (default: 0.2, five folds).")
    parser.add_argument("--model", action="append", choices=MODELS,
                        help="Model to run; repeat for several (default: all three).")
    parser.add_argument("-o", "--output",
                        help="Destination folder (default: saves/har_experiments/<dataset>_<date>_<time>).")
    parser.add_argument("--force", action="store_true",
                        help="Replace earlier results of this script in the destination folder.")
    args = parser.parse_args(argv)

    dataset = Path(args.dataset).expanduser()
    if not (dataset / "metadata.json").is_file():
        parser.error(f"No window dataset in {dataset}")
    models = tuple(dict.fromkeys(args.model)) if args.model else MODELS
    output = (Path(args.output).expanduser() if args.output else PROJECT_ROOT / "saves" / "har_experiments"
              / f"{dataset.name}_{datetime.now():%Y%m%d_%H%M%S}")
    try:
        _check_destination(output, args.force)  # Before the experiments, which take minutes.
        result = run(dataset, args.house_a, args.house_b, repeats=args.repeats, seed=args.seed,
                     test_share=args.test_share, models=models,
                     progress=lambda text: print(text, file=sys.stderr))
        summary = write_outputs(result, output, dataset=dataset, house_a=args.house_a, house_b=args.house_b,
                                repeats=args.repeats, seed=args.seed, test_share=args.test_share, models=models,
                                replace=args.force)
    except FileExistsError as error:
        parser.error(str(error))
    except (OSError, ValueError, KeyError) as error:
        print(f"Experiments not run: {error}", file=sys.stderr)
        return 1
    for _, row in summary.iterrows():
        print(f"{row['experiment']:<24} {row['input']:<26} {MODEL_NAMES[row['model']]:<20} "
              f"{row['train_house']} -> {row['test_house']}: accuracy {100 * row['accuracy_mean']:.1f}%, "
              f"macro-F1 {100 * row['macro_f1_mean']:.1f}%")
    print(f"Saved results to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
