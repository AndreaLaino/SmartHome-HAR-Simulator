"""Weekly routine consistency: same-weekday comparison, person profiles, imports and the live line."""

from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from har import profiles, storage
from har.catalogue import default_catalogue
from har.consistency import (
    WEEKDAYS, consistency_report, days_from_events, format_live_line, generate_events, import_activity_log,
    live_context, read_casas_events, routine_status, validate_weekly_plan,
)

MONDAY = date(2026, 1, 5)


def period(start, end, labels, category="Device_Cooking"):
    return {"start": start, "end": end, "labels": labels, "mode": "use", "category": category}


def plan(name, *periods):
    return {"schema_version": 1, "name": name, "assumptions": [], "periods": list(periods)}


COOKING_DAY = plan("Cooking day", period("11:00", "12:00", ["cooking"]),
                   period("16:00", "18:00", ["relaxing"], "Device_Entertainment"))
OTHER_DAY = plan("Other day", period("08:00", "09:00", ["working"], "Device_Computer"))


def weekly(**days):
    return {"schema_version": 1, "kind": "weekly-routine", "name": "Test week", "days": days}


def day(weekday, *intervals, label="day"):
    return {"label": label, "weekday": weekday, "intervals": list(intervals)}


def weekly_days(routine, weeks, **settings):
    events = generate_events(routine, default_catalogue(), start=MONDAY, count=7 * weeks, **settings)
    return days_from_events(events)


class ConsistencyTests(unittest.TestCase):
    catalogue = default_catalogue()

    def test_repeated_weeks_are_fully_consistent(self):
        report = consistency_report(weekly_days(weekly(Monday=COOKING_DAY), 3, shift_minutes=0))
        self.assertEqual(report["overall"], 1)
        self.assertEqual(report["weekdays"], [{"weekday": "Monday", "days": 3, "consistency": 1}])

    def test_each_weekday_is_compared_only_with_the_same_weekday(self):
        # Monday and Tuesday share nothing, yet each repeats exactly every week.
        report = consistency_report(weekly_days(weekly(Monday=COOKING_DAY, Tuesday=OTHER_DAY), 2, shift_minutes=0))
        self.assertEqual({row["weekday"]: row["consistency"] for row in report["weekdays"]},
                         {"Monday": 1, "Tuesday": 1})

    def test_a_day_is_not_part_of_its_own_usual_routine(self):
        # One Monday out of two cooks: the other Monday never did, so it is not usual.
        report = consistency_report([day(0, ("cooking", 660, 720)), day(0, ("relaxing", 960, 1080)),
                                     day(0, ("relaxing", 960, 1080))])
        rows = {row["activity"]: row for row in report["activities"]}
        self.assertEqual(rows["cooking"]["consistency"], 0)
        self.assertEqual(rows["cooking"]["present_days"], 1)
        self.assertLess(report["overall"], 1)

    def test_shifted_times_lower_consistency_and_tolerance_softens_small_shifts(self):
        days = [day(0, ("cooking", 660, 720)), day(0, ("cooking", 690, 750))]
        self.assertAlmostEqual(consistency_report(days, tolerance_minutes=0)["overall"], .5)
        self.assertAlmostEqual(consistency_report(days, tolerance_minutes=30)["overall"], 5 / 6)
        row = consistency_report(days)["activities"][0]
        self.assertEqual((row["usual_start"], row["median_start_shift_minutes"]), ("11:15", 30))

    def test_short_regular_activity_at_slightly_different_times_forms_a_habit(self):
        # Six-minute meals that never share the same minute on most Mondays.
        days = [day(0, ("meal", start, start + 6)) for start in (450, 440, 460, 455)]
        self.assertEqual(consistency_report(days, tolerance_minutes=0)["overall"], 0)
        self.assertGreater(consistency_report(days, tolerance_minutes=15)["overall"], .75)

    def test_scores_are_weighted_by_time(self):
        # A rare one-minute event barely changes a day dominated by a regular long activity.
        sleep = ("sleeping", 0, 420)
        days = [day(0, sleep, ("visit", 600, 601)), day(0, sleep), day(0, sleep)]
        report = consistency_report(days)
        self.assertGreater(report["weekdays"][0]["consistency"], .99)
        rows = {row["activity"]: row["consistency"] for row in report["activities"]}
        self.assertEqual((rows["sleeping"], rows["visit"]), (1, 0))

    def test_more_variability_gives_lower_scores(self):
        base = weekly(Monday=COOKING_DAY, Wednesday=COOKING_DAY)
        calm = consistency_report(weekly_days(base, 6, shift_minutes=5))["overall"]
        loose = consistency_report(weekly_days(base, 6, shift_minutes=60, skip_chance=.3))["overall"]
        self.assertGreater(calm, loose)

    def test_generated_days_are_dated_and_later_days_continue_the_routine(self):
        routine = weekly(Monday=COOKING_DAY, Wednesday=OTHER_DAY)
        together = generate_events(routine, self.catalogue, start=MONDAY, count=14, seed=7)
        first = generate_events(routine, self.catalogue, start=MONDAY, count=7, seed=7)
        later = generate_events(routine, self.catalogue, start=MONDAY + timedelta(days=7), count=7, seed=7)
        self.assertEqual(together, first + later)
        self.assertEqual(sorted({start.date() for _, start, _ in together}),
                         [MONDAY, date(2026, 1, 7), date(2026, 1, 12), date(2026, 1, 14)])
        # Each date has its own variation, so two Mondays are not copies of each other.
        mondays = [[(name, start.time()) for name, start, _ in together if start.date() == when]
                   for when in (MONDAY, MONDAY + timedelta(days=7))]
        self.assertNotEqual(mondays[0], mondays[1])

    def test_single_occurrence_has_not_enough_history(self):
        report = consistency_report([day(0, ("cooking", 660, 720)), day(0, ("cooking", 660, 720)),
                                     day(2, ("working", 480, 540))])
        rows = {row["weekday"]: row for row in report["weekdays"]}
        self.assertIsNone(rows["Wednesday"]["consistency"])
        self.assertEqual(report["overall"], 1)
        context = live_context(report, 2, 500 * 60)
        self.assertEqual(format_live_line(context, []), "Routine consistency (Wed): not enough history")

    def test_generated_settings_are_validated(self):
        with self.assertRaises(ValueError):
            validate_weekly_plan(weekly(Funday=COOKING_DAY), self.catalogue)
        with self.assertRaises(ValueError):
            validate_weekly_plan(weekly(), self.catalogue)
        for settings in ({"count": 0}, {"count": 367}, {"skip_chance": 2}, {"shift_minutes": -1}, {"seed": -1}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                generate_events(weekly(Monday=COOKING_DAY), self.catalogue, start=MONDAY, **settings)
        skipped = weekly_days(weekly(Monday=COOKING_DAY), 2, skip_chance=1)
        self.assertEqual(consistency_report(skipped)["overall"], None)


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)

    def write(self, name, text):
        path = Path(self.temporary.name) / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_interval_csv_uses_real_dates_and_splits_midnight(self):
        path = self.write("log.csv", "activity,start,end\n"
                          "sleeping,2026-01-05 23:00,2026-01-06 07:00\n"  # Monday night into Tuesday
                          "cooking,2026-01-12T11:00:00,2026-01-12T12:00:00\n")
        days = import_activity_log(path)
        self.assertEqual([(d["label"], WEEKDAYS[d["weekday"]]) for d in days],
                         [("2026-01-05", "Monday"), ("2026-01-06", "Tuesday"), ("2026-01-12", "Monday")])
        self.assertEqual(days[0]["intervals"], [("sleeping", 1380, 1440)])
        self.assertEqual(days[1]["intervals"], [("sleeping", 0, 420)])

    def test_casas_annotations_pair_begin_and_end_and_use_simulator_names(self):
        path = self.write("data.txt", "2010-11-01 07:00:01.5 M004 ON Meal_Preparation begin\n"
                          "2010-11-01 07:10:00 M005 OFF\n"
                          "2010-11-01 07:30:00 M004 OFF Meal_Preparation end\n"
                          "2010-11-01 07:40:00 M001 ON Enter_Home begin\n"
                          "2010-11-01 07:41:00 M001 OFF Enter_Home end\n"
                          "2010-11-01 07:50:00 M002 ON Night_Wandering begin\n"
                          "2010-11-01 07:55:00 M002 OFF Night_Wandering end\n"
                          "2010-11-01 08:00:00 M004 ON Relax end\n")
        self.assertEqual(import_activity_log(path), [{"label": "2010-11-01", "weekday": 0, "intervals": [
            ("cooking", 420, 450), ("returning_home", 460, 461), ("night_wandering", 470, 475)]}])
        self.assertEqual([event[0] for event in read_casas_events(path, keep_names=True)],
                         ["Meal_Preparation", "Enter_Home", "Night_Wandering"])

    def test_csv_activity_names_are_written_like_the_simulator(self):
        path = self.write("log.csv", "activity,start,end\nWatching TV,2026-01-05 20:00,2026-01-05 21:00\n"
                          "Meal_Preparation,2026-01-05 12:00,2026-01-05 12:30\n")
        self.assertEqual(import_activity_log(path)[0]["intervals"], [("watching_tv", 1200, 1260),
                                                                     ("cooking", 720, 750)])

    def test_invalid_files_are_rejected(self):
        with self.assertRaises(ValueError):
            import_activity_log(self.write("bad.csv", "activity,begin\ncooking,x\n"))
        with self.assertRaises(ValueError):
            import_activity_log(self.write("bad.txt", "nothing useful\n"))
        # Activity logs saved before dates were added contain only times.
        with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
            import_activity_log(self.write("old.csv", "activity,start,end\ncooking,12:00,12:30\n"))


class ProfileTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        data_dir = patch.object(storage, "DATA_DIR", Path(temporary.name))
        data_dir.start()
        self.addCleanup(data_dir.stop)
        profiles._cache.clear()
        self.profile = profiles.create_profile("  Andrea  ")

    def rows(self, house, *events):
        return profiles.rows_from_events([(name, datetime.fromisoformat(start), datetime.fromisoformat(end))
                                          for name, start, end in events], house, house.upper(), "generated")

    def test_profiles_are_listed_by_name_and_names_are_unique(self):
        profiles.create_profile("bea")
        self.assertEqual([item["name"] for item in profiles.list_profiles()], ["Andrea", "bea"])
        for name in ("andrea", "", "two\nlines", "x" * 81):
            with self.subTest(name=name), self.assertRaises(ValueError):
                profiles.create_profile(name)
        loaded = profiles.load_profile(self.profile["profile_id"])
        self.assertEqual((loaded["name"], loaded["settings"]), ("Andrea", profiles.DEFAULT_SETTINGS))

    def test_rows_are_split_at_midnight_and_saved_atomically(self):
        rows = self.rows("house-a", ("sleeping", "2026-01-05 23:00:30.500", "2026-01-06 07:00"))
        self.assertEqual([(r["start"].isoformat(" "), r["end"].isoformat(" ")) for r in rows],
                         [("2026-01-05 23:00:30", "2026-01-06 00:00:00"),
                          ("2026-01-06 00:00:00", "2026-01-06 07:00:00")])
        profiles.write_activities(self.profile["profile_id"], rows)
        self.assertEqual(profiles.read_activities(self.profile["profile_id"]), rows)
        path = profiles.activities_path(self.profile["profile_id"])
        self.assertEqual(path.read_text(encoding="utf-8").splitlines()[0],
                         "activity,start,end,house_id,house_label,source")
        with patch.object(storage, "_atomic_text", side_effect=OSError("disk full")), self.assertRaises(OSError):
            profiles.write_activities(self.profile["profile_id"], [])
        self.assertEqual(profiles.read_activities(self.profile["profile_id"]), rows)

    def test_days_already_present_are_overwritten_skipped_or_added_to(self):
        existing = self.rows("house-a", ("cooking", "2026-01-05 11:00", "2026-01-05 12:00"),
                             ("cooking", "2026-01-06 11:00", "2026-01-06 12:00"))
        new = self.rows("house-b", ("eating", "2026-01-06 12:00", "2026-01-06 12:30"),
                        ("cooking", "2026-01-07 11:00", "2026-01-07 12:00"))
        self.assertEqual(profiles.conflicting_dates(existing, new), [date(2026, 1, 6)])

        def summary(policy):
            merged, info = profiles.merge_activities(existing, new, policy)
            return sorted((r["start"].date().day, r["activity"]) for r in merged), info
        self.assertEqual(summary("overwrite"), ([(5, "cooking"), (6, "eating"), (7, "cooking")],
                                                {"new_days": 1, "conflicting_days": 1, "policy": "overwrite"}))
        self.assertEqual(summary("skip")[0], [(5, "cooking"), (6, "cooking"), (7, "cooking")])
        self.assertEqual(summary("add")[0], [(5, "cooking"), (6, "cooking"), (6, "eating"), (7, "cooking")])
        # Adding the same rows again does not duplicate them.
        self.assertEqual(len(profiles.merge_activities(existing, existing, "add")[0]), len(existing))
        with self.assertRaises(ValueError):
            profiles.merge_activities(existing, new, "replace")

    def test_consistency_belongs_to_the_profile_and_can_be_filtered_by_house(self):
        meal = [("cooking", f"2026-01-{d:02d} 11:00", f"2026-01-{d:02d} 12:00") for d in (5, 12)]
        other = [("cooking", "2026-01-19 18:00", "2026-01-19 19:00")]
        rows = self.rows("house-a", *meal) + self.rows("house-b", *other)
        everywhere = profiles.compute_report(rows, tolerance_minutes=15)
        self.assertEqual((everywhere["source"]["days"], everywhere["source"]["houses"]), (3, 2))
        in_a = profiles.compute_report(rows, tolerance_minutes=15, house_id="house-a")
        self.assertEqual((in_a["overall"], in_a["source"]["last_date"]), (1, "2026-01-12"))
        self.assertLess(everywhere["overall"], in_a["overall"])
        self.assertEqual(profiles.houses(rows), {"house-a": "HOUSE-A", "house-b": "HOUSE-B"})
        saved = profiles.save_report(self.profile["profile_id"], "Andrea", everywhere)
        self.assertEqual(profiles.load_report(self.profile["profile_id"]), saved)
        self.assertIsNone(profiles.load_report("someone-else"))

    def test_house_configuration_keeps_a_valid_profile(self):
        config = storage.validate_house_config({"house_id": "h1", "profile_id": self.profile["profile_id"]})
        self.assertEqual(config["profile_id"], self.profile["profile_id"])
        self.assertNotIn("profile_id", storage.validate_house_config({"house_id": "h1"}))
        with self.assertRaises(ValueError):
            storage.validate_house_config({"house_id": "h1", "profile_id": "../other"})


class LiveLineTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        data_dir = patch.object(storage, "DATA_DIR", Path(temporary.name))
        data_dir.start()
        self.addCleanup(data_dir.stop)
        profiles._cache.clear()
        days = [day(0, ("cooking", 660, 720)), day(0, ("cooking", 660, 720)), day(0, ("eating", 700, 720))]
        self.report = consistency_report(days, source={"kind": "synthetic"})
        self.profile = profiles.create_profile("Andrea")

    def test_status_thresholds(self):
        self.assertEqual([routine_status(v) for v in (None, 0, .3, .5, 1)],
                         ["unusual", "unusual", "occasional", "usual", "usual"])

    def test_live_line_marks_detected_and_expected_activities(self):
        context = live_context(self.report, 0, 11 * 3600 + 50 * 60)
        self.assertEqual(format_live_line(context, ["eating", "sleeping"]),
                         f"Routine consistency (Mon): {self.report['weekdays'][0]['consistency']:.0%} over 3 weeks"
                         " · eating now: occasional, sleeping now: unusual\nUsually at this time: cooking")
        self.assertIsNone(format_live_line(None, ["cooking"]))

    def test_profile_report_of_the_house_reaches_the_activity_text(self):
        import activity

        profiles.save_report(self.profile["profile_id"], "Andrea", self.report)
        result = {"status": "ready", "abstained": False, "activities": ["cooking"],
                  "activity_confidences": {"cooking": .8}, "time_context": "sensors-and-routine-clock"}
        timer = SimpleNamespace(current_date="2026-01-05")  # a Monday
        config = {"house_id": "house-1", "profile_id": self.profile["profile_id"]}
        activity._attach_routine_context(result, {"har_config": config}, timer, "11:30")
        text = activity._learned_activity_text(result)
        self.assertTrue(text.startswith("Activities (ML, uncalibrated %): cooking (80%)"))
        self.assertIn("Routine consistency of Andrea (Mon):", text)
        self.assertIn("cooking now: usual", text)
        self.assertNotIn("Uses sensors and routine time", text)
        self.assertNotIn("Confidence is uncalibrated", text)

    def test_missing_profile_report_or_date_leaves_the_text_unchanged(self):
        import activity

        result = {"status": "ready", "abstained": False, "activities": [], "activity_confidences": {}}
        config = {"house_id": "house-1", "profile_id": self.profile["profile_id"]}
        activity._attach_routine_context(result, {"har_config": config}, SimpleNamespace(current_date="2026-01-05"),
                                         "11:30")
        self.assertNotIn("routine", result)
        profiles.save_report(self.profile["profile_id"], "Andrea", self.report)
        activity._attach_routine_context(result, {"har_config": {"house_id": "house-1"}},
                                         SimpleNamespace(current_date="2026-01-05"), "11:30")
        self.assertNotIn("routine", result)
        activity._attach_routine_context(result, {"har_config": config}, SimpleNamespace(), "11:30")
        self.assertNotIn("routine", result)
        self.assertEqual(activity._learned_activity_text(result), "Activities (ML, uncalibrated %): None")

    def test_activity_log_times_carry_the_simulated_date(self):
        import activity

        self.assertEqual(activity._dated(SimpleNamespace(current_date="2026-01-05"), "11:30"), "2026-01-05 11:30")
        self.assertEqual(activity._dated(SimpleNamespace(), "11:30"), "11:30")


if __name__ == "__main__":
    unittest.main()
