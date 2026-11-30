"""Observed clocks, flexible routines and explicit time restrictions."""

from copy import deepcopy
import json
import unittest
from unittest.mock import Mock, patch

from har.catalogue import default_catalogue
from har.features import FeatureEncoder
from har.inspection import TwoHouseProbe, house_from_session
from har.learning import predict_vector, train_comparison, validate_model
from har.routine_llm import prepare_routine_plan, suggest_plan
from har.routines import CONTROL_SECONDS, generate_session, generate_source_sessions, validate_plan
from har.runtime import capture_frame, process_frame
from har.session_codec import pack_session, unpack_session
from har.temporal import (
    CLOCK_FEATURES, DAY_SECONDS, TIME_SCHEMA_VERSION, TimeConstraintError,
    clock_seconds, habit_context_labels, strict_windows, training_clock_augmentation, training_time_constraints,
)
from models import Device, Sensor


def television_scene():
    return {"devices": [Device("television", 80, 0, "TV", 100, 0, 0, 100)],
            "sensors": [Sensor("motion", 0, 0, "PIR", 0, 1, 1, 0, direction=0),
                        Sensor("meter", 80, 0, "Smart Meter", 0, 100, 1, 0, associated_device="television")],
            "walls": [], "doors": [], "rooms": [],
            "har_config": {"house_id": "time-source", "house_label": "Source", "model_id": None}}


def evening_plan(policy="flexible"):
    return {"schema_version": 1, "name": "Evening routine", "periods": [
        {"start": "20:00", "end": "21:00", "labels": ["relaxing"], "mode": "use",
         "category": "Device_Entertainment", "device_type": "TV", "time_policy": policy},
        {"start": "21:00", "end": "22:00", "labels": ["sleeping"], "mode": "use",
         "category": "Device_Entertainment", "device_type": "TV", "time_policy": policy}]}


class RoutineClockTests(unittest.TestCase):
    def test_habit_context_depends_on_distinct_intentions_for_the_same_action_not_label_spelling(self):
        plan = evening_plan()
        self.assertEqual(habit_context_labels(plan), {"relaxing", "sleeping"})
        plan["periods"][0]["labels"], plan["periods"][1]["labels"] = ["alpha"], ["beta"]
        self.assertEqual(habit_context_labels(plan), {"alpha", "beta"})
        plan["periods"][1]["device_type"] = "Computer"
        self.assertEqual(habit_context_labels(plan), set())
        simultaneous = evening_plan()
        simultaneous["periods"] = [dict(simultaneous["periods"][0], labels=["alpha", "beta"])]
        self.assertEqual(habit_context_labels(simultaneous), set())

    def test_training_clock_augmentation_preserves_strict_actions_controls_and_raw_observations(self):
        periods = [
            {"start": "03:00", "end": "04:00", "labels": ["cooking"], "time_policy": "flexible"},
            {"start": "12:00", "end": "13:00", "labels": ["lunch"], "time_policy": "strict"},
        ]
        flexible = [{"time_seconds": 100000 + minute * 60, "clock_seconds": 10800 + minute * 60,
                     "labels": ["cooking"] if minute % 2 else []} for minute in range(60)]
        strict = [{"time_seconds": CONTROL_SECONDS + 43200, "clock_seconds": 43200, "labels": ["lunch"]},
                  {"time_seconds": 110000, "clock_seconds": 43200, "labels": ["lunch"]},
                  {"time_seconds": 110060, "clock_seconds": 43260, "labels": []}]
        session = {"partition": "source", "provenance": "scripted-synthetic", "frames": flexible + strict,
                   "generator": {"source_batch": {"version": 4, "original_plan": {"periods": periods},
                       "control_seconds": CONTROL_SECONDS, "supplementary_episodes": [
                           {"period_indices": [0], "control_start_seconds": 100000, "end_seconds": 103600},
                           {"period_indices": [1], "control_start_seconds": 110000, "end_seconds": 113600}]}}}
        before = deepcopy(session)
        clocks = training_clock_augmentation([session], 42)
        self.assertEqual(len(clocks), len(session["frames"]))
        self.assertGreater(sum(value is not None for value in clocks[:60]), 30)
        self.assertGreater(sum(value is None for value in clocks[:60]), 0)
        self.assertEqual(clocks[-3:], [None] * 3)
        self.assertEqual(clocks, training_clock_augmentation([session], 42))
        self.assertNotEqual(clocks, training_clock_augmentation([session], 43))
        self.assertEqual(session, before)
        for value in clocks:
            if value is not None:
                self.assertTrue(0 <= value < DAY_SECONDS and value % 60 == 0)
        for field, value in (("partition", "target"), ("provenance", "human-labelled"), ("generator", None)):
            with self.subTest(field=field):
                self.assertEqual(training_clock_augmentation([dict(session, **{field: value})], 42), [None] * len(clocks))
        legacy = deepcopy(session)
        legacy["generator"]["source_batch"]["version"] = 3
        self.assertEqual(training_clock_augmentation([legacy], 42), [None] * len(clocks))

    def test_cyclic_clock_is_separate_from_elapsed_time_and_missing_is_not_midnight(self):
        catalogue = default_catalogue()
        frame = capture_frame({"motion": {"state": [1]}, "meter": {"consumption": [100]}},
                              television_scene(), 123, catalogue, clock_seconds=0)
        encoder = FeatureEncoder(catalogue, schema_version=TIME_SCHEMA_VERSION)
        midnight = dict(zip(encoder.feature_names, encoder.update(frame)))
        self.assertEqual([midnight[name] for name in CLOCK_FEATURES], [1, 0, 1, 0])
        legacy = FeatureEncoder(catalogue, schema_version=2)
        legacy_vector = legacy.update(frame)
        self.assertEqual(list(midnight.values())[:-4], legacy_vector)
        no_clock = deepcopy(frame)
        no_clock.pop("clock_seconds")
        unknown = FeatureEncoder(catalogue, schema_version=TIME_SCHEMA_VERSION).update(no_clock)
        self.assertEqual(unknown[-4:], [0, 0, 0, 0])
        before = dict(frame, clock_seconds=DAY_SECONDS - 1)
        near_midnight = FeatureEncoder(catalogue, schema_version=TIME_SCHEMA_VERSION).update(before)
        self.assertAlmostEqual(near_midnight[-2], midnight["clock/cos"], places=6)
        self.assertEqual(unpack_session(pack_session({"frames": [frame, before]}))["frames"], [frame, before])
        for invalid in (-1, DAY_SECONDS, True, float("nan"), "21:00"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                capture_frame({}, television_scene(), 0, catalogue, clock_seconds=invalid)
        before_history = deepcopy(encoder.history)
        with self.assertRaises(ValueError):
            encoder.update(dict(frame, time_seconds=999, clock_seconds=DAY_SECONDS))
        self.assertEqual(encoder.history, before_history)

    def test_legacy_routines_default_to_flexible_and_overnight_constraints_keep_both_parts(self):
        plan = evening_plan()
        for period in plan["periods"]:
            period.pop("time_policy")
        checked = validate_plan(plan, default_catalogue())
        self.assertEqual([p["time_policy"] for p in checked["periods"]], ["flexible", "flexible"])
        sleeping = evening_plan("strict")["periods"][-1]
        overnight = {"schema_version": 1, "name": "Night", "periods": [
            dict(sleeping, start="00:00", end="06:00"), dict(sleeping, start="22:00", end="24:00")]}
        self.assertEqual(strict_windows(validate_plan(overnight, default_catalogue())["periods"]),
                         {"sleeping": [[0, 21600], [79200, 86400]]})
        overnight["periods"].insert(1, dict(sleeping, start="13:00", end="14:00", time_policy="flexible"))
        with self.assertRaises(TimeConstraintError):
            prepare_routine_plan(overnight, television_scene(), default_catalogue())

    def test_gemini_receives_the_real_inventory_and_the_explicit_only_policy_without_a_live_request(self):
        proposal = evening_plan("strict")
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"finishReason": "STOP", "content": {
            "parts": [{"text": json.dumps(proposal)}]}}]}
        with patch("har.routine_llm.requests.post", return_value=response) as post:
            result = suggest_plan("Solo dalle 20 alle 21 guarda la TV; solo dalle 21 alle 22 dorme.",
                                  television_scene(), default_catalogue(), api_key="TEST-ONLY")
        request = post.call_args.kwargs["json"]
        payload = json.loads(request["contents"][0]["parts"][0]["text"])
        self.assertEqual(payload["available_objects"][0]["type"], "TV")
        self.assertIn("time_policy=strict ONLY", request["systemInstruction"]["parts"][0]["text"])
        self.assertEqual([p["time_policy"] for p in result["plan"]["periods"]], ["strict", "strict"])


class RoutineAwareRecognitionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalogue = default_catalogue()
        cls.sessions = list(generate_source_sessions(evening_plan(), television_scene(), cls.catalogue))
        # This invalid target must not influence the feature schema, constraints or fitting.
        target = {"house_id": "different-house", "partition": "target", "frames": "not training data",
                  "generator": {"plan": evening_plan("strict")}}
        cls.model = train_comparison([*cls.sessions, target], "time-source")
        cls.a = house_from_session(cls.sessions[0])
        cls.b = deepcopy(cls.a)
        cls.b["house_id"] = "independent-probe"

    def probe(self, hour, *, on=True, present=True):
        probe = TwoHouseProbe(self.model, self.a, self.b, simulate_power=True,
                              start_clock_seconds=clock_seconds(hour) if hour is not None else None)
        for side in ("A", "B"):
            probe.set_device_on(side, "television", on)
            probe.set_reading(side, "motion", "state", int(present))
        return probe

    def test_same_tv_observations_are_distinguished_by_the_observed_clock(self):
        self.assertEqual(self.model["feature_schema_version"], TIME_SCHEMA_VERSION)
        self.assertEqual(self.model["time_context"]["strict_windows"], {})
        for hour, expected in (("20:30", "relaxing"), ("21:30", "sleeping")):
            probe = self.probe(hour)
            for iteration in range(21):
                predictions = probe.step()
                if iteration in (0, 20):
                    for algorithm, prediction in predictions["A"].items():
                        self.assertEqual(prediction["activities"], [expected], (hour, iteration, algorithm))

    def test_clock_schema_requires_its_explicit_context_and_comparison_children_must_agree(self):
        invalid = deepcopy(self.model)
        invalid.pop("time_context")
        with self.assertRaisesRegex(ValueError, "time context"):
            validate_model(invalid)
        invalid = deepcopy(self.model)
        invalid["models"]["gradient_boosting"]["time_context"]["strict_windows"] = {"sleeping": [[0, 86400]]}
        with self.assertRaisesRegex(ValueError, "identical routine time context"):
            validate_model(invalid)

    def test_time_alone_and_an_unattended_tv_do_not_start_an_activity(self):
        for hour in ("20:30", "21:30"):
            for on in (False, True):
                with self.subTest(hour=hour, television=on):
                    probe = self.probe(hour, on=on, present=False)
                    for _ in range(21):
                        predictions = probe.step()
                    for prediction in predictions["A"].values():
                        self.assertEqual(prediction["activities"], [])

    def test_missing_clock_or_sensor_observations_remain_uncertain(self):
        for missing_clock in (False, True):
            probe = self.probe(None if missing_clock else "21:30")
            if not missing_clock:
                for side in ("A", "B"):
                    probe.set_power_observed(side, "meter", False)
                    probe.set_reading(side, "motion", "state", None)
            for prediction in probe.step()["A"].values():
                self.assertEqual(prediction["activities"], [])
                self.assertEqual(set(prediction["uncertain_activities"]), {"relaxing", "sleeping"})
                self.assertEqual(prediction["clock_missing"], missing_clock)

    def test_explicit_windows_exclude_predictions_at_the_exact_end_and_wrap_at_midnight(self):
        model = deepcopy(self.model["models"]["random_forest"])
        model["time_context"]["strict_windows"] = {"sleeping": [[0, 21600], [79200, 86400]]}
        for label, detector in model["classifiers"].items():
            detector["trees"] = [{"left": [-1], "right": [-1], "feature": [-2], "threshold": [-2.0],
                                  "positive": [[.99 if label == "sleeping" else .01]]}]
        validate_model(model)
        for hour, allowed in (("00:00", True), ("05:59", True), ("06:00", False),
                              ("21:59", False), ("22:00", True), ("23:59", True)):
            probe = self.probe(hour)
            probe.step()
            result = predict_vector(model, probe.vectors["A"])
            self.assertEqual("sleeping" in result["activities"], allowed, hour)
            self.assertEqual("sleeping" in result["time_excluded_activities"], not allowed, hour)
        model["time_context"]["strict_windows"] = {}
        self.assertIn("sleeping", predict_vector(model, self.probe_vector("12:00"))["activities"])

    def probe_vector(self, hour):
        probe = self.probe(hour)
        probe.step()
        return probe.vectors["A"]

    def test_source_clocks_survive_offsets_and_strict_variants_stay_within_the_original_windows(self):
        session = self.sessions[0]
        end = session["generator"]["source_batch"]["routine_end_seconds"]
        for frame in session["frames"]:
            if CONTROL_SECONDS <= frame["time_seconds"] <= end:
                self.assertEqual(frame["clock_seconds"], (frame["time_seconds"] - CONTROL_SECONDS) % DAY_SECONDS)
        kinds = {episode["kind"] for episode in session["generator"]["source_batch"]["supplementary_episodes"]}
        self.assertTrue({"time-matched-idle", "time-matched-unattended"} <= kinds)
        strict = list(generate_source_sessions(evening_plan("strict"), television_scene(), self.catalogue,
                                              sample_seconds=300))
        expected = {"relaxing": [[72000, 75600]], "sleeping": [[75600, 79200]]}
        self.assertEqual(training_time_constraints(strict, ["relaxing", "sleeping"]), expected)
        for item in strict:
            for frame in item["frames"]:
                for label in frame.get("labels") or []:
                    self.assertTrue(any(start <= frame["clock_seconds"] < stop for start, stop in expected[label]))

    def test_probe_midnight_rollover_and_live_recorded_clock_use_the_same_units(self):
        probe = self.probe("23:59")
        probe.step(120)
        probe.step(120)
        self.assertEqual(probe.frames["A"][-1]["time_seconds"], 120)
        self.assertEqual(probe.frames["A"][-1]["clock_seconds"], 60)
        runtime = television_scene()
        runtime["har_config"]["model_id"] = self.model["model_id"]
        with patch("har.runtime.storage.load_model", return_value=self.model), \
                patch("har.runtime.load_catalogue", return_value=self.catalogue):
            result = process_frame({"motion": {"state": [1]}, "meter": {"consumption": [100]}},
                                   runtime, {}, 0, clock_seconds=clock_seconds("21:30"))
        self.assertEqual(result["clock_seconds"], 77400)
        self.assertEqual(result["activities"], ["sleeping"])


class FlexibleHoursTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalogue = default_catalogue()
        cls.scene = television_scene()
        cls.scene["devices"].append(Device("oven", 140, 0, "Oven", 2000, 0, 0, 2000))
        cls.scene["sensors"].append(Sensor("oven-meter", 140, 0, "Smart Meter", 0, 2500, 1, 0,
                                           associated_device="oven"))
        cls.plan = evening_plan()
        cls.plan["periods"].insert(0, {"start": "12:00", "end": "12:30", "labels": ["cooking"],
            "mode": "use", "category": "Device_Cooking", "device_type": "Oven"})
        cls.sessions = list(generate_source_sessions(cls.plan, cls.scene, cls.catalogue))
        cls.model = train_comparison(cls.sessions, "time-source")

    def test_flexible_action_and_matched_controls_cover_the_day_without_more_source_runs(self):
        anchors = {index: [] for index in range(len(self.plan["periods"]))}
        by_history = {}
        self.assertEqual(len(self.sessions), 9)
        for session in self.sessions:
            per_period = {}
            for episode in session["generator"]["source_batch"]["supplementary_episodes"]:
                if episode["kind"] not in {"isolated-action", "time-matched-idle", "time-matched-unattended"}:
                    continue
                index = episode["period_indices"][-1]
                per_period.setdefault(index, set()).add(episode["clock_start_seconds"])
                if episode["kind"] == "isolated-action":
                    anchors[index].append(episode["clock_start_seconds"])
                    by_history.setdefault((index, episode["control_seconds"]), []).append(episode["clock_start_seconds"])
            self.assertTrue(all(len(values) == 1 for values in per_period.values()))
        for index, times in anchors.items():
            ordered = sorted(times)
            gaps = [end - start for start, end in zip(ordered, ordered[1:] + [ordered[0] + DAY_SECONDS])]
            contextual = any(label in habit_context_labels(self.plan) for label in self.plan["periods"][index]["labels"])
            self.assertLessEqual(max(gaps), (9 if contextual else 4) * 3600, index)
            if contextual:
                habitual = clock_seconds(self.plan["periods"][index]["start"])
                self.assertGreaterEqual(sum(min((stamp - habitual) % DAY_SECONDS,
                                                (habitual - stamp) % DAY_SECONDS) <= 900 for stamp in times), 6)
        for key, times in by_history.items():
            if key[0] != 0:  # The two TV intentions deliberately retain habitual context.
                continue
            ordered = sorted(times)
            gaps = [end - start for start, end in zip(ordered, ordered[1:] + [ordered[0] + DAY_SECONDS])]
            self.assertLessEqual(max(gaps), 9 * 3600, key)

    def test_observable_cooking_is_recognized_at_unfamiliar_hours_with_identical_sensor_history(self):
        plan = {"schema_version": 1, "name": "Independent cooking", "periods": [
            {"start": "00:00", "end": "00:30", "labels": ["cooking"], "mode": "use",
             "category": "Device_Cooking", "device_type": "Oven"}]}
        sample = generate_session(plan, self.scene, self.catalogue, stop_seconds=900)
        for hour in (0, 3, 6, 9, 12, 15, 18, 21, 23):
            encoder = FeatureEncoder(self.catalogue, 600, schema_version=TIME_SCHEMA_VERSION)
            for original in sample["frames"]:
                frame = dict(original, clock_seconds=(hour * 3600 + original["time_seconds"]) % DAY_SECONDS)
                vector = encoder.update(frame)
                for algorithm, model in self.model["models"].items():
                    result = predict_vector(model, vector)
                    self.assertIn("cooking", result["activities"], (hour, frame["time_seconds"], algorithm))
                    self.assertEqual(result["time_excluded_activities"], [])

    def test_paired_models_record_the_same_source_only_clock_augmentation(self):
        context = self.model["time_context"]["training_clock_augmentation"]
        self.assertGreater(context["shifted_windows"], 0)
        self.assertEqual(context["seed"], self.model["seed"])
        for child in self.model["models"].values():
            self.assertEqual(child["time_context"], self.model["time_context"])

    def test_shared_tv_signals_still_use_the_habitual_time_as_context(self):
        for hour, expected in ((20, "relaxing"), (21, "sleeping")):
            sample = generate_session({"schema_version": 1, "name": "Independent TV use", "periods": [
                {"start": "00:00", "end": "00:30", "labels": [expected], "mode": "use",
                 "category": "Device_Entertainment", "device_type": "TV"}]},
                self.scene, self.catalogue, stop_seconds=900)
            encoder = FeatureEncoder(self.catalogue, 600, schema_version=TIME_SCHEMA_VERSION)
            for original in sample["frames"]:
                frame = dict(original, clock_seconds=hour * 3600 + 1800 + original["time_seconds"])
                vector = encoder.update(frame)
            for algorithm, model in self.model["models"].items():
                self.assertEqual(predict_vector(model, vector)["activities"], [expected], algorithm)
