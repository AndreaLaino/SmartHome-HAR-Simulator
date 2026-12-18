"""Within-home and cross-home HAR experiments on a window dataset."""

from contextlib import redirect_stderr, redirect_stdout
import csv
import io
import json
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import numpy as np
import pandas as pd

from scripts import output_folder, run_har_experiments
from scripts.run_har_experiments import fold_count, main, masked_columns, per_activity, run, split_days, summarize

SEMANTIC = ["Device_Cooking__Sensor_Power__on_fraction", "Device_Computer__Sensor_Power__on_fraction",
            "kitchen__Sensor_Presence__active_fraction"]
IDS = ["house", "house_id", "session_id", "day", "routine_seed", "day_seed", "window", "window_start",
       "window_start_seconds", "samples", "activity", "activity_purity"]
# Activity -> (cooking device on, computer on, kitchen presence)
PATTERNS = {"cooking": (1, 0, 1), "using_computer": (0, 1, 0), "relaxing": (0, 0, 1)}
RAW = {"Home_A": ("meter_oven", "meter_pc", "pir_1"), "Home_B": ("plug_mw", "plug_laptop", "pir_9")}
CONTEXT = ["time_sin", "time_cos", "weekday_sin", "weekday_cos"]


def write_dataset(folder, days=5, context=True, house_ids=None):
    semantic, raw = [], []
    house_ids = house_ids or {house: house.lower() for house in RAW}
    for house in ("Home_A", "Home_B"):
        for day in range(days):
            session = f"{house}-day{day}"
            for window, activity in enumerate(["cooking"] * 3 + ["using_computer"] * 4 + ["relaxing"] * 4 + [""]):
                identity = {"house": house, "house_id": house_ids[house], "session_id": session, "day": day + 1,
                            "routine_seed": 42, "day_seed": day, "window": window, "window_start": "",
                            "window_start_seconds": window * 60, "samples": 4, "activity": activity,
                            "activity_purity": 1}
                values = PATTERNS.get(activity, (0, 0, 0))
                angle, weekday = 2 * math.pi * window * 3600 / 86400, 2 * math.pi * (day % 7) / 7
                times = dict(zip(CONTEXT, (math.sin(angle), math.cos(angle), math.sin(weekday), math.cos(weekday))))
                semantic.append({**identity, **dict(zip(SEMANTIC, values)), **(times if context else {})})
                raw.append({**identity, **{f"{name}__mean": value for name, value in zip(RAW[house], values)}})
    raw_columns = sorted(f"{name}__mean" for names in RAW.values() for name in names)
    for name, rows, columns in (("windows_semantic.csv", semantic, SEMANTIC + (CONTEXT if context else [])),
                                ("windows_raw_ids.csv", raw, raw_columns)):
        with (folder / name).open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=[*IDS, *columns], restval="")
            writer.writeheader()
            writer.writerows(rows)
    (folder / "metadata.json").write_text(json.dumps({
        "feature_columns": SEMANTIC, "raw_feature_columns": raw_columns, "window_seconds": 60,
        **({"context_columns": CONTEXT} if context else {}),
        "houses": {house: {} for house in RAW}}), encoding="utf-8")


class RunHarExperimentsTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.dataset = self.root / "windows"
        self.dataset.mkdir()
        write_dataset(self.dataset)

    def results(self, **options):
        result = run(self.dataset, "Home_A", "Home_B", **{"repeats": 2, "models": ("random_forest",), **options})
        return result, {(item["input"], item["train_house"], item["test_house"], item["repeat"]): item
                        for item in result["evaluations"]}

    def test_days_are_split_per_house_and_never_shared_by_training_and_test(self):
        result, _ = self.results()
        for split in result["splits"]:
            for house, days in split["houses"].items():
                self.assertEqual((len(days["train"]), len(days["test"])), (4, 1))
                self.assertFalse(set(days["train"]) & set(days["test"]))
                self.assertTrue(all(day.startswith(house) for day in days["train"] + days["test"]))
        # Repetitions take different blocks of days: with 5 days and 5 repetitions each day is tested once.
        folds, _ = self.results(repeats=5)
        for house in ("Home_A", "Home_B"):
            tested = [day for split in folds["splits"] for day in split["houses"][house]["test"]]
            self.assertEqual(sorted(tested), [f"{house}-day{day}" for day in range(5)])
        self.assertEqual(result["labels"], ["cooking", "relaxing", "using_computer"])  # unknown windows dropped
        again, _ = self.results()
        self.assertEqual(again["splits"], result["splits"])

    def test_folds_test_every_day_once_whatever_the_number_of_days(self):
        for count in (2, 3, 6, 9, 11, 35):
            days = [f"day{index:02d}" for index in range(count)]
            table = pd.DataFrame({"house": ["Home_A"] * count + ["Home_B"] * count, "session_id": days * 2})
            folds = min(count, 5)
            splits = [split_days(table, ["Home_A", "Home_B"], 0, 0.2, repeat) for repeat in range(folds + 1)]
            for house in ("Home_A", "Home_B"):
                tests = [split[house]["test"] for split in splits[:folds]]
                self.assertEqual(sorted(day for test in tests for day in test), days, count)
                self.assertLessEqual(max(map(len, tests)) - min(map(len, tests)), 1)
                self.assertTrue(all(split[house]["train"] for split in splits))
                # The next repetition starts a new shuffle and is again a valid split.
                after = splits[folds][house]
                self.assertEqual(sorted(after["train"] + after["test"]), days)
        # With 35 days the folds are the consecutive blocks of 7 days used before folds of unequal size existed.
        days = [f"day{index:02d}" for index in range(35)]
        table = pd.DataFrame({"house": ["Home_A"] * 35, "session_id": days})
        order = list(np.random.RandomState([0, 0, 0]).permutation(days))
        for repeat in range(5):
            self.assertEqual(split_days(table, ["Home_A"], 0, 0.2, repeat)["Home_A"]["test"],
                             sorted(order[7 * repeat:7 * repeat + 7]))
        with self.assertRaisesRegex(ValueError, "at most 0.5"):
            run(self.dataset, "Home_A", "Home_B", test_share=0.6)

    def test_the_number_of_folds_gives_the_test_share_closest_to_the_requested_one(self):
        shares = {0.1: 10, 0.2: 5, 0.25: 4, 0.3: 3, 0.35: 3, 0.4: 3, 0.45: 2, 0.5: 2}
        self.assertEqual({share: fold_count(share, 35) for share in shares}, shares)
        self.assertEqual((fold_count(0.2, 3), fold_count(0.2, 2), fold_count(0.1, 6)), (3, 2, 6))

    def test_the_effective_test_share_is_measured_on_the_repetitions_run(self):
        six = self.root / "six"
        six.mkdir()
        write_dataset(six, days=6)
        # Six days in five folds: the first fold has two days, so one repetition tests 2 of 6 days.
        result = run(six, "Home_A", "Home_B", repeats=1, models=("logistic_regression",))
        self.assertEqual(result["folds"], {"Home_A": 5, "Home_B": 5})
        self.assertEqual(result["effective_test_share"], {"Home_A": 0.3333, "Home_B": 0.3333})

    def test_one_house_under_two_names_is_not_a_cross_home_pair(self):
        same = self.root / "same"
        same.mkdir()
        write_dataset(same, house_ids={"Home_A": "f00d", "Home_B": "f00d"})
        with self.assertRaisesRegex(ValueError, "same house ID \\(f00d\\)"):
            run(same, "Home_A", "Home_B", repeats=1, models=("random_forest",))

    def test_each_house_needs_one_house_id_in_both_tables(self):
        def rewrite(name, change):
            path = self.dataset / name
            table = pd.read_csv(path, keep_default_na=False, dtype=str)
            change(table)
            table.to_csv(path, index=False)

        def first_window(table):
            table.loc[(table["house"] == "Home_A") & (table["window"] == "0") & (table["day"] == "1"),
                      "house_id"] = "other"

        cases = [("windows_semantic.csv", lambda table: table.drop(columns="house_id", inplace=True),
                  "windows_semantic.csv has no house_id column"),
                 ("windows_semantic.csv", first_window, "Home_A must have exactly one house ID"),
                 ("windows_raw_ids.csv", lambda table: table.replace({"house_id": {"home_b": "home_x"}},
                                                                    inplace=True),
                  "Home_B has house ID home_b in windows_semantic.csv but home_x")]
        for name, change, message in cases:
            write_dataset(self.dataset)
            rewrite(name, change)
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                run(self.dataset, "Home_A", "Home_B", repeats=1, models=("random_forest",))

    def test_activity_scores_average_only_the_repetitions_that_test_the_activity(self):
        def evaluation(repeat, scores):
            return {"experiment": "E1_within_home", "train_house": "Home_A", "test_house": "Home_A",
                    "input": "semantic", "model": "random_forest", "repeat": repeat,
                    "per_activity": {label: {"precision": f1, "recall": f1, "f1": f1, "support": support}
                                     for label, (f1, support) in scores.items()}}

        # laundry appears in one repetition out of five and is recognized perfectly there.
        evaluations = [evaluation(0, {"cooking": (1.0, 10), "laundry": (1.0, 4), "sleeping": (0.0, 0)})] + [
            evaluation(repeat, {"cooking": (0.5, 10), "laundry": (0.0, 0), "sleeping": (0.0, 0)})
            for repeat in range(1, 5)]
        rows = per_activity(evaluations, ["cooking", "laundry", "sleeping"]).set_index("activity")
        self.assertEqual((rows.loc["laundry", "f1"], rows.loc["laundry", "repeats_with_activity"]), (1.0, 1))
        self.assertEqual((rows.loc["cooking", "f1"], rows.loc["cooking", "repeats_with_activity"]), (0.6, 5))
        self.assertTrue(math.isnan(rows.loc["sleeping", "f1"]))
        self.assertEqual((rows.loc["sleeping", "repeats_with_activity"], rows.loc["sleeping", "support_total"]), (0, 0))

    def test_summary_reports_mean_training_and_test_days(self):
        def evaluation(repeat, train_days, test_days):
            return {"experiment": "E1_within_home", "train_house": "Home_A", "test_house": "Home_A",
                    "input": "semantic", "model": "random_forest", "repeat": repeat, "accuracy": 1.0,
                    "balanced_accuracy": 1.0, "macro_f1": 1.0, "train_days": train_days, "test_days": test_days,
                    "test_windows": 10, "features": 3}

        uneven = summarize([evaluation(repeat, 6 - test, test) for repeat, test in enumerate([2, 1, 1, 1, 1])])
        self.assertEqual((uneven.loc[0, "train_days"], uneven.loc[0, "test_days"]), (4.8, 1.2))
        even = summarize([evaluation(repeat, 28, 7) for repeat in range(5)])
        self.assertEqual((even.loc[0, "train_days"], even.loc[0, "test_days"]), (28, 7))
        self.assertEqual(even["test_days"].dtype.kind, "i")

    def test_semantic_inputs_transfer_while_raw_ids_do_not(self):
        _, items = self.results()
        within, cross = items[("semantic", "Home_A", "Home_A", 0)], items[("semantic", "Home_A", "Home_B", 0)]
        self.assertEqual((within["experiment"], cross["experiment"]), ("E1_within_home", "E2_cross_home"))
        self.assertEqual((within["accuracy"], cross["accuracy"], cross["macro_f1"]), (1.0, 1.0, 1.0))
        self.assertEqual(cross["test_windows"], 11)  # one test day of Home_B, unknown window excluded
        raw_within, raw_cross = items[("raw_ids", "Home_A", "Home_A", 0)], items[("raw_ids", "Home_A", "Home_B", 0)]
        self.assertEqual(raw_within["features"], 3)  # only Home_A's own sensor IDs
        self.assertEqual(raw_within["accuracy"], 1.0)
        self.assertLess(raw_cross["accuracy"], 0.5)
        self.assertEqual(raw_cross["experiment"], "E3_raw_ids_cross")

    def test_removed_modalities_are_hidden_in_training_and_test(self):
        _, items = self.results()
        no_power = items[("semantic_no_power", "Home_A", "Home_A", 0)]
        self.assertEqual((no_power["experiment"], no_power["masked_features"]), ("E4_no_power_within", 2))
        # Presence alone separates using_computer but not cooking from relaxing.
        matrix = no_power["confusion_matrix"]
        self.assertEqual(matrix[2], [0, 0, 4])
        self.assertLess(no_power["accuracy"], 1.0)
        no_presence = items[("semantic_no_presence", "Home_B", "Home_A", 0)]
        self.assertEqual((no_presence["masked_features"], no_presence["accuracy"]), (1, 1.0))

    def test_time_variants_add_only_the_context_columns(self):
        _, items = self.results()
        plain, timed = items[("semantic_no_power", "Home_A", "Home_B", 0)], items[("semantic_no_power_time",
                                                                                   "Home_A", "Home_B", 0)]
        self.assertEqual((plain["features"], timed["features"]), (3, 7))
        self.assertEqual((timed["experiment"], timed["masked_features"]), ("E4_no_power_cross", 2))
        # Without meters, cooking and relaxing look alike; their different hours separate them.
        self.assertLess(plain["accuracy"], 1.0)
        self.assertEqual(timed["accuracy"], 1.0)
        self.assertEqual(items[("raw_ids_time", "Home_A", "Home_A", 0)]["features"], 7)

    def test_power_masking_covers_both_views_and_older_column_names(self):
        columns = ["Device_Cooking__Sensor_Power__on_fraction", "kitchen__Sensor_Power__on_fraction",
                   "Device_Toilet__Sensor_Weight__active_fraction", "Device_Cooking__on_fraction",
                   "kitchen__Sensor_Presence__onsets", "house__Sensor_Presence__none_fraction"]
        self.assertEqual(masked_columns(columns, "power"), columns[:2] + columns[3:4])
        self.assertEqual(masked_columns(columns, "presence"), columns[4:])

    def test_datasets_without_context_columns_run_without_time_variants(self):
        old = self.root / "old"
        old.mkdir()
        write_dataset(old, context=False)
        result = run(old, "Home_A", "Home_B", repeats=1, models=("random_forest",))
        self.assertEqual(result["inputs"], ["semantic", "raw_ids", "semantic_no_power", "semantic_no_presence"])
        self.assertFalse(any(item["input"].endswith("_time") for item in result["evaluations"]))

    def test_outputs_are_written_and_kept_unless_forced(self):
        output = self.root / "results"
        arguments = ["--dataset", str(self.dataset), "--house-a", "Home_A", "--house-b", "Home_B",
                     "--repeats", "2", "--model", "logistic_regression", "-o", str(output)]
        printed = io.StringIO()
        with redirect_stdout(printed), redirect_stderr(io.StringIO()):
            self.assertEqual(main(arguments), 0)
        self.assertIn("E2_cross_home", printed.getvalue())
        self.assertEqual(sorted(path.name for path in output.iterdir()),
                         ["confusion_matrices.csv", "per_activity.csv", "report.md", "results.json", "summary.csv"])
        with (output / "summary.csv").open(encoding="utf-8") as file:
            rows = list(csv.DictReader(file))
        self.assertEqual(len(rows), 32)  # 8 inputs (4 with and without time) x 2 x 2 houses, one model
        report = (output / "report.md").read_text(encoding="utf-8")
        self.assertIn("| semantic | Logistic Regression | Home_A → Home_B |", report)
        self.assertIn("| semantic_time | Logistic Regression | Home_A → Home_B |", report)
        results = json.loads((output / "results.json").read_text(encoding="utf-8"))
        self.assertEqual((results["repeats"], len(results["splits"])), (2, 2))
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(arguments)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main([*arguments, "--force"]), 0)
            self.assertEqual(main(["--dataset", str(self.dataset), "--house-a", "Home_A", "--house-b", "Nowhere",
                                   "-o", str(self.root / "none")]), 1)
        self.assertFalse((self.root / "none").exists())
        self.assertEqual(results["folds"], {"Home_A": 5, "Home_B": 5})
        self.assertEqual(results["effective_test_share"], {"Home_A": 0.2, "Home_B": 0.2})
        self.assertIn("5 folds of nearly equal size", report)
        self.assertIn("requested test share of 20%", report)
        self.assertIn("tested on average 20.0% of the days", report)
        with (output / "per_activity.csv").open(encoding="utf-8") as file:
            self.assertIn("repeats_with_activity", next(csv.reader(file)))

    def test_force_replaces_only_earlier_results_and_puts_them_back_on_failure(self):
        arguments = ["--dataset", str(self.dataset), "--house-a", "Home_A", "--house-b", "Home_B",
                     "--repeats", "1", "--model", "logistic_regression"]
        other = self.root / "notes"
        other.mkdir()
        (other / "notes.txt").write_text("keep me", encoding="utf-8")
        errors = io.StringIO()
        with mock.patch.object(run_har_experiments, "run") as experiments, redirect_stdout(io.StringIO()), \
                redirect_stderr(errors), self.assertRaises(SystemExit):
            main([*arguments, "-o", str(other), "--force"])
        experiments.assert_not_called()  # Refused before the experiments run.
        self.assertIn("is not a folder of experiment results", errors.getvalue())
        self.assertEqual([path.name for path in other.iterdir()], ["notes.txt"])
        output = self.root / "results"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main([*arguments, "-o", str(output)]), 0)
        before = (output / "results.json").read_text(encoding="utf-8")
        replace = os.replace

        def fail_for_new_folder(source, target):
            if Path(source).is_dir() and Path(source).name.endswith(".tmp"):
                raise OSError("rename failed")
            return replace(source, target)

        errors = io.StringIO()
        with mock.patch.object(output_folder.os, "replace", side_effect=fail_for_new_folder), \
                redirect_stdout(io.StringIO()), redirect_stderr(errors):
            self.assertEqual(main([*arguments, "-o", str(output), "--force"]), 1)
        self.assertIn("rename failed", errors.getvalue())
        self.assertEqual((output / "results.json").read_text(encoding="utf-8"), before)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["notes", "results", "windows"])
        # Earlier results with a file the script did not write are not replaced either.
        (output / "notes.txt").write_text("keep me", encoding="utf-8")
        with mock.patch.object(run_har_experiments, "run") as experiments, redirect_stdout(io.StringIO()), \
                redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main([*arguments, "-o", str(output), "--force"])
        experiments.assert_not_called()
        self.assertEqual((output / "notes.txt").read_text(encoding="utf-8"), "keep me")


if __name__ == "__main__":
    unittest.main()
