"""Within-home and cross-home HAR experiments on a window dataset."""

from contextlib import redirect_stderr, redirect_stdout
import csv
import io
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts.run_har_experiments import main, masked_columns, run

SEMANTIC = ["Device_Cooking__Sensor_Power__on_fraction", "Device_Computer__Sensor_Power__on_fraction",
            "kitchen__Sensor_Presence__active_fraction"]
IDS = ["house", "house_id", "session_id", "day", "routine_seed", "day_seed", "window", "window_start",
       "window_start_seconds", "samples", "activity", "activity_purity"]
# Activity -> (cooking device on, computer on, kitchen presence)
PATTERNS = {"cooking": (1, 0, 1), "using_computer": (0, 1, 0), "relaxing": (0, 0, 1)}
RAW = {"Home_A": ("meter_oven", "meter_pc", "pir_1"), "Home_B": ("plug_mw", "plug_laptop", "pir_9")}
CONTEXT = ["time_sin", "time_cos", "weekday_sin", "weekday_cos"]


def write_dataset(folder, days=5, context=True):
    semantic, raw = [], []
    for house in ("Home_A", "Home_B"):
        for day in range(days):
            session = f"{house}-day{day}"
            for window, activity in enumerate(["cooking"] * 3 + ["using_computer"] * 4 + ["relaxing"] * 4 + [""]):
                identity = {"house": house, "house_id": house.lower(), "session_id": session, "day": day + 1,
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


if __name__ == "__main__":
    unittest.main()
