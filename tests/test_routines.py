"""Daily-plan validation, geometry, synthetic provenance and Gemini boundary."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests

from har import storage
from har.catalogue import default_catalogue
from har.features import encode_session
from har.routine_llm import InvalidRoutineProposal, suggest_plan
from har.routines import (
    CONTROL_SECONDS, SOURCE_RUN_COUNT, clock_seconds, example_plan, generate_independent_days, generate_session,
    generate_source_sessions, resolve_plan, validate_plan,
)
from har.session_codec import pack_session, unpack_session
from models import Device, Door, Fixture, Sensor, Wall


def scene():
    return {"devices": [Device("oven", 80, 0, "Oven", 2000, 0, 0, 2000),
                        Device("pc", 520, 0, "Computer", 180, 0, 0, 180),
                        Fixture("seat", 520, 10, "Chair")],
            "sensors": [Sensor("pir-a", 0, 0, "PIR", 0, 1, 1, 0, direction=0),
                        Sensor("pir-b", 600, 0, "PIR", 0, 1, 1, 0, direction=180),
                        Sensor("meter", 80, 0, "Smart Meter", 0, 2500, 1, 0, associated_device="oven"),
                        Sensor("weight", 520, 10, "Weight", 0, 100, 1, 0, associated_device="seat"),
                        Sensor("temp", 520, 0, "Temperature", 0, 50, 1, 20)],
            "walls": [], "doors": [], "rooms": [],
            "har_config": {"house_id": "source-house", "house_label": "Casa A", "model_id": None}}


def plan():
    return {"schema_version": 1, "name": "Student", "assumptions": [], "periods": [
        {"start": "07:00", "end": "07:20", "labels": ["cooking"], "mode": "use", "category": "Device_Cooking"},
        {"start": "08:30", "end": "17:00", "labels": [], "mode": "outside"},
        {"start": "17:00", "end": "19:00", "labels": ["computer_work"], "mode": "use", "category": "Device_Computer"},
        {"start": "20:00", "end": "20:30", "labels": ["relaxing"], "mode": "use", "category": "Device_Seating"},
    ]}


def at(session, time):
    seconds = clock_seconds(time, end=True)
    return next(frame for frame in session["frames"] if frame["time_seconds"] == seconds)


class RoutineTests(unittest.TestCase):
    def setUp(self):
        self.catalogue = default_catalogue()

    def test_switched_off_control_never_contradicts_another_activity_at_the_same_place(self):
        runtime = {"devices": [Device("tv", 100, 0, "TV", 120, 0, 0, 120), Fixture("sofa", 60, 0, "Sofa")],
                   "sensors": [Sensor("pir", 0, 0, "PIR", 0, 1, 1, 0, direction=0),
                               Sensor("tv-meter", 100, 0, "Smart Meter", 0, 200, 1, 0, associated_device="tv"),
                               Sensor("sofa-load", 60, 0, "Weight", 0, 100, 1, 0, associated_device="sofa")],
                   "walls": [], "doors": [], "rooms": [],
                   "har_config": {"house_id": "sofa-house", "house_label": "Sofa house", "model_id": None}}
        watching = {"start": "20:00", "end": "21:00", "labels": ["watching_tv"], "mode": "use",
                    "category": "Device_Entertainment", "device_type": "TV",
                    "require_device_on": True, "require_presence": True, "presence_at": "Sofa"}
        relaxing = {"start": "18:00", "end": "18:30", "labels": ["relaxing"], "mode": "use",
                    "category": "Device_Seating", "device_type": "Sofa"}

        def sofa_controls(periods):
            value = {"schema_version": 1, "name": "Evening", "periods": periods}
            session = next(generate_source_sessions(value, runtime, self.catalogue, sample_seconds=300,
                                                    metered_use=True))
            episodes = session["generator"]["source_batch"]["supplementary_episodes"]
            return [episode for episode in episodes if episode["kind"] == "time-matched-idle"
                    and episode["plan"]["periods"][0]["mode"] == "idle"]

        # Alone, watching TV gets a negative example on the sofa with the TV switched off.
        self.assertEqual(len(sofa_controls([watching])), 1)
        # Relaxing on that sofa is the plan's truth there, so no unlabelled sofa control is added.
        self.assertEqual(sofa_controls([relaxing, watching]), [])

    def test_device_use_only_requires_power_when_the_plan_declares_it(self):
        from har.presence_policy import activity_requirements

        value = plan()
        value["periods"] = value["periods"][:1]
        for required, expected in ((True, {"cooking": {"Device_Cooking": False}}), (False, {})):
            value["periods"][0]["require_device_on"] = required
            prepared, resolved = resolve_plan(value, scene(), self.catalogue)
            self.assertEqual(resolved[0][1].name, "oven")
            self.assertEqual(activity_requirements([prepared], {"cooking"}), expected)

    def test_plan_rejects_bad_clocks_overlaps_unknown_fields_categories_and_cycles(self):
        for change in (
            {"start": "24:00"}, {"end": "25:00"}, {"end": "07:00"},
            {"category": "MadeUp"}, {"labels": ["a,b"]}, {"labels": "cooking"},
            {"mode": "magic"}, {"cycle_minutes": True}, {"cycle_minutes": float("nan")},
            {"mode": "start_cycle", "cycle_minutes": 1},
            {"mode": "outside", "category": "Device_Cooking"}, {"api_key": "no"},
            {"mode": "unknown", "category": None, "labels": ["invented"]},
        ):
            value = plan()
            value["periods"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_plan(value, self.catalogue)
        value = plan()
        value["periods"][1]["start"] = "07:10"
        with self.assertRaises(ValueError):
            validate_plan(value, self.catalogue)
        value = plan()
        value["periods"][-1]["end"] = "24:00"
        self.assertEqual(validate_plan(value, self.catalogue)["periods"][-1]["end"], "24:00")

    def test_selection_uses_categories_and_type_never_activity_label_or_object_name(self):
        value, runtime = plan(), scene()
        before = deepcopy((value, runtime))
        canonical, resolved = resolve_plan(value, runtime, self.catalogue)
        self.assertEqual(resolved[0][1].name, "oven")
        value["periods"][0]["labels"] = ["any completely different activity"]
        runtime["devices"][0].name = "renamed"
        self.assertIs(resolve_plan(value, runtime, self.catalogue)[1][0][1], runtime["devices"][0])
        value["periods"][0]["device_type"] = "Toaster"
        with self.assertRaisesRegex(ValueError, "no compatible"):
            resolve_plan(value, runtime, self.catalogue)
        self.assertEqual(canonical["periods"][0]["labels"], before[0]["periods"][0]["labels"])

    def test_generation_is_isolated_missing_is_not_zero_and_fixture_occupancy_is_measured(self):
        runtime = scene()
        before = deepcopy(runtime)
        session = generate_session(plan(), runtime, self.catalogue, sample_seconds=300)
        self.assertEqual(runtime, before)
        self.assertEqual(session["provenance"], "scripted-synthetic")
        gap, cooking, outside, resting = (at(session, t) for t in ("00:00", "07:00", "09:00", "20:00"))
        self.assertIsNone(gap["labels"])
        self.assertEqual(gap["sensor_states"]["pir-a"]["state"], [])
        self.assertEqual(outside["labels"], [])
        self.assertEqual(outside["sensor_states"]["pir-a"]["state"], [0])
        self.assertEqual(outside["sensor_states"]["meter"]["consumption"], [0])
        self.assertEqual(cooking["sensor_states"]["pir-a"]["state"], [1])
        self.assertGreater(cooking["sensor_states"]["meter"]["consumption"][0], 0)
        self.assertEqual(cooking["sensor_states"]["temp"]["state"], [20])
        self.assertEqual(cooking["sensors"][-1]["state"], 20)
        self.assertEqual(resting["sensor_states"]["weight"]["state"], [100])
        self.assertEqual(next(obj for obj in resting["devices"] if obj["name"] == "seat")["state"], 1)
        self.assertIn("Device_Cooking", cooking["pir_context"]["coverage"]["pir-a"])

    def test_presence_uses_current_walls_closed_doors_and_range(self):
        runtime = scene()
        for blockers in ({"walls": [Wall(40, -50, 40, 50)]},
                         {"doors": [Door(40, -50, 40, 50, "close")]}):
            blocked = dict(runtime, **blockers)
            frame = at(generate_session(plan(), blocked, self.catalogue, sample_seconds=300), "07:00")
            self.assertEqual(frame["sensor_states"]["pir-a"]["state"], [0])
        runtime["doors"] = [Door(40, -50, 40, 50, "open")]
        frame = at(generate_session(plan(), runtime, self.catalogue, sample_seconds=300), "07:00")
        self.assertEqual(frame["sensor_states"]["pir-a"]["state"], [1])

    def test_laundry_cycle_continues_after_the_person_leaves_and_stops_on_time(self):
        runtime = scene()
        runtime["devices"][0].type = "Washing_Machine"
        value = {"schema_version": 1, "name": "Laundry", "periods": [
            {"start": "07:00", "end": "07:05", "labels": ["laundry"], "mode": "start_cycle",
             "category": "Device_Cleaning", "cycle_minutes": 90},
            {"start": "07:05", "end": "17:00", "labels": [], "mode": "outside"}]}
        session = generate_session(value, runtime, self.catalogue, sample_seconds=300)
        unattended = at(session, "07:10")
        self.assertEqual(unattended["labels"], [])
        self.assertEqual(unattended["sensor_states"]["pir-a"]["state"], [0])
        self.assertGreater(unattended["sensor_states"]["meter"]["consumption"][0], 0)
        self.assertEqual(at(session, "08:30")["sensor_states"]["meter"]["consumption"], [0])

    def test_seed_and_labels_preserve_reproducibility_and_simulation_grouping(self):
        first = generate_session(plan(), scene(), self.catalogue, seed=42, sample_seconds=300)
        second = generate_session(plan(), scene(), self.catalogue, seed=42, sample_seconds=300)
        self.assertEqual(first["frames"], second["frames"])
        self.assertEqual(first["simulation_session_id"], second["simulation_session_id"])
        self.assertNotEqual(first["session_id"], second["session_id"])
        value = plan()
        value["name"] = "Another display name"
        value["periods"][0]["labels"] = ["different truth"]
        relabelled = generate_session(value, scene(), self.catalogue, seed=42, sample_seconds=300)
        self.assertEqual(first["simulation_session_id"], relabelled["simulation_session_id"])
        a = [dict(frame, labels=None) for frame in first["frames"]]
        b = [dict(frame, labels=None) for frame in relabelled["frames"]]
        self.assertEqual(a, b)
        third = generate_session(plan(), scene(), self.catalogue, seed=43, sample_seconds=300)
        self.assertNotEqual(first["frames"], third["frames"])

    def test_source_batch_varies_times_durations_and_objects_without_changing_the_house(self):
        runtime = scene()
        runtime["devices"].append(Device("other-oven", 100, 20, "Oven", 2000, 0, 0, 2000))
        runtime["sensors"].append(Sensor("other-meter", 100, 20, "Smart Meter", 0, 2500, 1, 0,
                                         associated_device="other-oven"))
        before = deepcopy(runtime)
        with patch("requests.sessions.Session.request", side_effect=AssertionError("No external services")):
            sessions = list(generate_source_sessions(plan(), runtime, self.catalogue, sample_seconds=300))
        self.assertEqual(runtime, before)
        self.assertEqual(len(sessions), SOURCE_RUN_COUNT)
        self.assertEqual(len({s["simulation_session_id"] for s in sessions}), SOURCE_RUN_COUNT)
        starts, durations, observed_ovens = set(), set(), set()
        original = validate_plan(plan(), self.catalogue)
        for session in sessions:
            self.assertEqual(session["partition"], "source")
            self.assertEqual(session["provenance"], "scripted-synthetic")
            metadata = session["generator"]
            self.assertEqual(metadata["source_batch"]["original_plan"], original)
            varied = validate_plan(metadata["plan"], self.catalogue)
            for base, period in zip(original["periods"], varied["periods"]):
                self.assertEqual(period["labels"], base["labels"])
                self.assertEqual((period["mode"], period["category"], period["device_type"]),
                                 (base["mode"], base["category"], base["device_type"]))
                start, end = clock_seconds(period["start"]), clock_seconds(period["end"], end=True)
                base_start, base_end = clock_seconds(base["start"]), clock_seconds(base["end"], end=True)
                self.assertLessEqual(abs(start - base_start), 900)
                self.assertLessEqual(abs(end - base_end), 900)
                self.assertLessEqual(abs((end - start) - (base_end - base_start)),
                                     min(900, int((base_end - base_start) * .2)))
            first = varied["periods"][0]
            starts.add(first["start"])
            durations.add(clock_seconds(first["end"]) - clock_seconds(first["start"]))
            active = next(frame for frame in session["frames"]
                          if frame["time_seconds"] == CONTROL_SECONDS + clock_seconds(first["start"]))
            observed_ovens.update(name for name in ("meter", "other-meter")
                                 if active["sensor_states"][name]["consumption"][0] > 0)
            storage.validate_session(session)
        self.assertGreater(len(starts), 1)
        self.assertGreater(len(durations), 1)
        self.assertEqual(observed_ovens, {"meter", "other-meter"})

    def test_independent_days_vary_one_day_each_without_episodes_and_differ_between_houses(self):
        runtime = scene()
        before = deepcopy(runtime)
        with patch("requests.sessions.Session.request", side_effect=AssertionError("No external services")):
            days = list(generate_independent_days(plan(), runtime, self.catalogue, days=4, sample_seconds=300))
        self.assertEqual(runtime, before)
        self.assertEqual(len(days), 4)
        self.assertEqual(len({day["simulation_session_id"] for day in days}), 4)
        original = validate_plan(plan(), self.catalogue)
        starts = set()
        for index, day in enumerate(days):
            storage.validate_session(day)
            self.assertEqual(day["partition"], "source")
            self.assertNotIn("source_batch", day["generator"])
            metadata = day["generator"]["independent_days"]
            self.assertEqual((metadata["day_index"], metadata["count"], metadata["seed"]), (index, 4, 42))
            self.assertEqual(metadata["original_plan"], original)
            self.assertEqual(day["generator"]["seed"], metadata["day_seed"])
            # One simulated day only: no supplementary episodes after midnight.
            self.assertEqual(day["frames"][-1]["time_seconds"], 86400)
            varied = validate_plan(day["generator"]["plan"], self.catalogue)
            for base, period in zip(original["periods"], varied["periods"]):
                self.assertEqual((period["labels"], period["mode"], period["category"]),
                                 (base["labels"], base["mode"], base["category"]))
                self.assertLessEqual(abs(clock_seconds(period["start"]) - clock_seconds(base["start"])), 900)
                durations = [clock_seconds(item["end"], end=True) - clock_seconds(item["start"])
                             for item in (base, period)]
                self.assertLessEqual(abs(durations[1] - durations[0]), 300)
            self.assertEqual((metadata["version"], metadata["duration_jitter_max_minutes"]), (2, 5))
            starts.add(varied["periods"][0]["start"])
        self.assertGreater(len(starts), 1)
        again = list(generate_independent_days(plan(), scene(), self.catalogue, days=4, sample_seconds=300))
        self.assertEqual([day["frames"] for day in again], [day["frames"] for day in days])
        other_house = scene()
        other_house["har_config"] = {**other_house["har_config"], "house_id": "target-house"}
        other = list(generate_independent_days(plan(), other_house, self.catalogue, days=4, sample_seconds=300))
        self.assertNotEqual([day["generator"]["plan"] for day in other], [day["generator"]["plan"] for day in days])
        for count in (0, 367, True, 2.5):
            with self.subTest(days=count), self.assertRaises(ValueError):
                next(generate_independent_days(plan(), scene(), self.catalogue, days=count))

    def test_source_batch_controls_enable_single_activity_training_and_keep_gaps_unlabelled(self):
        from har.learning import train_comparison

        value = plan()
        value["periods"] = value["periods"][:1]
        sessions = list(generate_source_sessions(value, scene(), self.catalogue, sample_seconds=300))
        for session in sessions:
            controls = [frame for frame in session["frames"] if frame["time_seconds"] < CONTROL_SECONDS]
            self.assertTrue(controls)
            for frame in controls:
                self.assertEqual(frame["labels"], [])
                self.assertEqual(frame["sensor_states"]["pir-a"]["state"], [0])
                self.assertEqual(frame["sensor_states"]["meter"]["consumption"], [0])
                self.assertEqual(frame["sensor_states"]["weight"]["state"], [0])
            original_start = next(frame for frame in session["frames"] if frame["time_seconds"] == CONTROL_SECONDS)
            self.assertIsNone(original_start["labels"])
            self.assertEqual(original_start["sensor_states"]["pir-a"]["state"], [])
            metadata = session["generator"]["source_batch"]
            self.assertEqual(metadata["routine_end_seconds"], CONTROL_SECONDS + 86400)
            self.assertTrue(any(frame["time_seconds"] == metadata["routine_end_seconds"]
                                for frame in session["frames"]))
            self.assertEqual(session["frames"][-1]["time_seconds"],
                             metadata["supplementary_episodes"][-1]["end_seconds"])
        model = train_comparison(sessions, "source-house")
        self.assertEqual(model["labels"], ["cooking"])
        split_ids = [set(model[field]) for field in
                     ("source_training_sessions", "source_validation_sessions", "source_test_sessions")]
        self.assertEqual(len(set.union(*split_ids)), SOURCE_RUN_COUNT)
        self.assertTrue(all(not a & b for index, a in enumerate(split_ids) for b in split_ids[index + 1:]))

    def test_strict_seating_only_routine_generates_independent_runs_within_the_allowed_slot(self):
        runtime = {"devices": [Fixture("chair", 0, 0, "Chair")],
                   "sensors": [Sensor("load", 0, 0, "Weight", 0, 1, 1, 0, associated_device="chair")],
                   "rooms": [], "walls": [], "doors": [],
                   "har_config": {"house_id": "strict-home", "house_label": "Strict"}}
        value = {"schema_version": 1, "name": "Breakfast", "periods": [
            {"start": "07:30", "end": "08:00", "labels": ["breakfast"], "mode": "use",
             "category": "Device_Seating", "device_type": "Chair", "time_policy": "strict"}]}
        sessions = list(generate_source_sessions(value, runtime, self.catalogue, sample_seconds=300))
        self.assertEqual(len(sessions), SOURCE_RUN_COUNT)
        self.assertEqual(len({session["simulation_session_id"] for session in sessions}), SOURCE_RUN_COUNT)
        timings = set()
        for session in sessions:
            metadata = session["generator"]["source_batch"]
            self.assertEqual(metadata["original_plan"], validate_plan(value, self.catalogue))
            period = session["generator"]["plan"]["periods"][0]
            timings.add((period["start"], period["end"]))
            for frame in session["frames"]:
                if frame.get("labels") == ["breakfast"]:
                    self.assertTrue(27000 <= frame["clock_seconds"] < 28800)
        self.assertGreater(len(timings), 1)

    def test_source_group_identity_changes_when_observed_appliance_profiles_change(self):
        from consumption_profiles import get_device_consumption

        value = plan()
        value["periods"] = value["periods"][:1]
        original = next(generate_source_sessions(value, scene(), self.catalogue, sample_seconds=300))
        with patch("consumption_profiles.get_device_consumption",
                   side_effect=lambda *args, **kwargs: 2 * get_device_consumption(*args, **kwargs)):
            changed = next(generate_source_sessions(value, scene(), self.catalogue, sample_seconds=300))
        self.assertNotEqual(original["frames"], changed["frames"])
        self.assertNotEqual(original["simulation_session_id"], changed["simulation_session_id"])
        self.assertEqual(original["generator"]["plan"], changed["generator"]["plan"])
        self.assertEqual(original["generator"]["seed"], changed["generator"]["seed"])

    def test_source_batch_is_reproducible_and_labels_do_not_change_observations_or_grouping(self):
        first = list(generate_source_sessions(plan(), scene(), self.catalogue, sample_seconds=300))
        relabelled = plan()
        relabelled["name"] = "Another name"
        relabelled["periods"][0]["labels"] = ["another truth"]
        second = list(generate_source_sessions(relabelled, scene(), self.catalogue, sample_seconds=300))
        for original, changed in zip(first, second):
            self.assertEqual(original["simulation_session_id"], changed["simulation_session_id"])
            self.assertNotEqual(original["session_id"], changed["session_id"])
            self.assertEqual([{key: value for key, value in frame.items() if key != "labels"}
                              for frame in original["frames"]],
                             [{key: value for key, value in frame.items() if key != "labels"}
                              for frame in changed["frames"]])

    def test_source_variants_preserve_midnight_boundaries_and_appliance_cycle_constraints(self):
        runtime = scene()
        runtime["devices"][0].type = "Washing_Machine"
        value = {"schema_version": 1, "name": "Night laundry", "periods": [
            {"start": "00:00", "end": "00:05", "labels": ["laundry"], "mode": "start_cycle",
             "category": "Device_Cleaning", "cycle_minutes": 90},
            {"start": "00:05", "end": "22:00", "labels": [], "mode": "outside"},
            {"start": "22:00", "end": "24:00", "labels": ["computer_work"], "mode": "use",
             "category": "Device_Computer"}]}
        sessions = list(generate_source_sessions(value, runtime, self.catalogue, sample_seconds=300))
        self.assertEqual(len(sessions), SOURCE_RUN_COUNT)
        for session in sessions:
            varied = validate_plan(session["generator"]["plan"], self.catalogue)
            cycle = varied["periods"][0]
            self.assertGreaterEqual(cycle["cycle_minutes"] * 60,
                                    clock_seconds(cycle["end"]) - clock_seconds(cycle["start"]))
            self.assertTrue(all(a["time_seconds"] < b["time_seconds"]
                                for a, b in zip(session["frames"], session["frames"][1:])))
        value["periods"] = [{"start": "08:00", "end": "09:00", "labels": [], "mode": "outside"}]
        with self.assertRaisesRegex(ValueError, "at least one labelled activity"):
            list(generate_source_sessions(value, runtime, self.catalogue))

    def test_compact_save_round_trip_features_and_training_use_expanded_sessions(self):
        from har.learning import train_comparison, evaluate_model

        with tempfile.TemporaryDirectory() as directory, patch.object(storage, "DATA_DIR", Path(directory)):
            sessions = []
            for seed in (40, 41, 42):
                session = generate_session(plan(), scene(), self.catalogue, seed=seed, sample_seconds=300)
                path = storage.save_session(session, compact=True)
                encoded = storage.read_json(path)
                self.assertLess(len(json.dumps(encoded)), len(json.dumps(session)) / 2)
                decoded = storage.validate_session(encoded)
                self.assertEqual(decoded, session)
                self.assertEqual(encode_session(decoded, self.catalogue, 60),
                                 encode_session(session, self.catalogue, 60))
                sessions.append(session)
            loaded = storage.list_sessions()
            self.assertEqual({s["session_id"] for s in loaded}, {s["session_id"] for s in sessions})
            model = train_comparison(loaded, "source-house", window_seconds=60)
            self.assertEqual(model["training_provenance"], ["scripted-synthetic"])
            target_scene = scene()
            target_scene["har_config"]["house_id"] = "target-house"
            target = generate_session(plan(), target_scene, self.catalogue, seed=100, sample_seconds=300, partition="target")
            report = evaluate_model(model, [target])
            self.assertTrue(all(child["scope"] == "synthetic" for child in report["algorithms"].values()))

    def test_delta_codec_preserves_deleted_fields_unknown_and_zero_without_aliasing(self):
        session = generate_session(plan(), scene(), self.catalogue, sample_seconds=300)
        session["frames"][1].pop("pir_context")
        encoded = pack_session(session)
        decoded = unpack_session(encoded)
        self.assertEqual(decoded, session)
        decoded["frames"][0]["devices"][0]["name"] = "changed"
        self.assertNotEqual(decoded["frames"][1]["devices"][0]["name"], "changed")
        for changes in ({"frame_encoding": "future"},
                        {"frames": [{"set": {}, "remove": ["absent"]}]},
                        {"frames": [{"set": [], "remove": []}]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                unpack_session(dict(encoded, **changes))

    def test_example_uses_available_objects_and_can_be_created_without_api_access(self):
        value = example_plan(scene(), self.catalogue)
        resolve_plan(value, scene(), self.catalogue)
        empty = dict(scene(), devices=[])
        self.assertEqual(example_plan(empty, self.catalogue)["periods"][0]["mode"], "outside")

    def test_unsupported_activity_is_unlabelled_and_invalid_generation_parameters_are_rejected(self):
        value = {"schema_version": 1, "name": "Unknown", "periods": [
            {"start": "19:00", "end": "21:00", "mode": "unknown", "labels": None}]}
        session = generate_session(value, scene(), self.catalogue, sample_seconds=300)
        frame = at(session, "19:00")
        self.assertIsNone(frame["labels"])
        self.assertEqual(frame["sensor_states"]["pir-a"]["state"], [])
        for options in ({"seed": True}, {"seed": -1}, {"sample_seconds": 0},
                        {"sample_seconds": 1.5}, {"partition": "both"}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                generate_session(plan(), scene(), self.catalogue, **options)


def door_scene(second_cleaner=False):
    """Washing machine with meter, door contact and floor mat; front door with contact; one unlinked Switch."""
    devices = [Device("washer", 100, 0, "Washing_Machine", 500, 0, 0, 500), Fixture("entrance", 300, 0, "Front Door")]
    sensors = [Sensor("pir", 0, 0, "PIR", 0, 1, 1, 0, direction=0),
               Sensor("washer-meter", 100, 0, "Smart Meter", 0, 2500, 1, 0, associated_device="washer"),
               Sensor("washer-door", 110, 0, "Switch", 0, 1, 1, 0, associated_device="washer"),
               Sensor("washer-mat", 100, 10, "Weight", 0, 1, 1, 0, associated_device="washer"),
               Sensor("entrance-door", 300, 10, "Switch", 0, 1, 1, 0, associated_device="entrance"),
               Sensor("hall-door", 500, 0, "Switch", 0, 1, 1, 0)]
    if second_cleaner:
        devices.append(Device("dishwasher", 200, 0, "Dishwasher", 1800, 0, 0, 1800))
        sensors.append(Sensor("dish-meter", 200, 0, "Smart Meter", 0, 2500, 1, 0, associated_device="dishwasher"))
    return {"devices": devices, "sensors": sensors, "walls": [], "doors": [], "rooms": [],
            "har_config": {"house_id": "door-house", "house_label": "Door house", "model_id": None}}


def laundry_day():
    return {"schema_version": 1, "name": "Laundry", "assumptions": [], "periods": [
        {"start": "07:00", "end": "07:05", "labels": ["loading_laundry"], "mode": "handle",
         "category": "Device_Cleaning", "handle_action": "load"},
        {"start": "07:05", "end": "07:10", "labels": [], "mode": "start_cycle", "category": "Device_Cleaning",
         "cycle_minutes": 60},
        {"start": "08:00", "end": "08:05", "labels": ["leaving_home"], "mode": "handle",
         "category": "Device_Entrance"},
        {"start": "08:05", "end": "09:00", "labels": [], "mode": "outside"},
        {"start": "09:00", "end": "09:05", "labels": ["entering_home"], "mode": "handle",
         "category": "Device_Entrance"},
        {"start": "09:10", "end": "09:15", "labels": ["unloading_laundry"], "mode": "handle",
         "category": "Device_Cleaning", "handle_action": "unload"},
    ]}


class HandleAndContactTests(unittest.TestCase):
    def setUp(self):
        self.catalogue = default_catalogue()

    @staticmethod
    def reading(frame, name, key="state"):
        values = frame["sensor_states"][name][key]
        return values[0] if values else None

    def test_handle_keeps_the_appliance_off_and_opens_only_its_linked_switch(self):
        session = generate_session(laundry_day(), door_scene(), self.catalogue)
        loading, running, leaving = at(session, "07:02"), at(session, "07:30"), at(session, "08:02")
        away, unloading = at(session, "08:30"), at(session, "09:12")
        self.assertEqual((self.reading(loading, "washer-door"), self.reading(loading, "washer-meter", "consumption"),
                          self.reading(loading, "washer-mat"), self.reading(loading, "entrance-door")),
                         (1.0, 0.0, 1.0, 0.0))
        self.assertEqual(loading["labels"], ["loading_laundry"])
        starting = at(session, "07:07")
        self.assertEqual(self.reading(starting, "washer-door"), 0.0)
        self.assertGreater(self.reading(starting, "washer-meter", "consumption"), 0)
        # In an unlabelled gap nobody handles the door: like appliance power, it is known (closed).
        self.assertEqual(self.reading(running, "washer-door"), 0.0)
        self.assertIsNone(self.reading(running, "washer-mat"))
        self.assertGreater(self.reading(running, "washer-meter", "consumption"), 0)
        self.assertEqual((self.reading(leaving, "entrance-door"), self.reading(leaving, "washer-door")), (1.0, 0.0))
        self.assertEqual(leaving["labels"], ["leaving_home"])
        # Outside, linked contacts are known to be closed; an unlinked Switch follows fixed map doors: missing.
        self.assertEqual((self.reading(away, "entrance-door"), self.reading(away, "washer-door")), (0.0, 0.0))
        self.assertTrue(all(self.reading(frame, "hall-door") is None for frame in session["frames"]))
        self.assertEqual((self.reading(unloading, "washer-door"),
                          self.reading(unloading, "washer-meter", "consumption")), (1.0, 0.0))
        self.assertEqual(unloading["labels"], ["unloading_laundry"])
        entrance = next(item for item in loading["devices"] if item["name"] == "entrance")
        self.assertEqual(entrance["categories"], ["Device_Entrance"])

    def test_handling_a_running_appliance_is_an_overlap(self):
        day = laundry_day()
        day["periods"][-1].update(start="07:30", end="07:35")
        del day["periods"][-1]["handle_action"]
        day["periods"] = [day["periods"][0], day["periods"][1], day["periods"][-1]]
        with self.assertRaisesRegex(ValueError, "Handling overlaps a running cycle"):
            generate_session(day, door_scene(), self.catalogue)

    def test_appliance_contents_are_remembered_during_the_day(self):
        load, cycle, unload = (deepcopy(laundry_day()["periods"][index]) for index in (0, 1, 5))
        unload.update(start="09:10", end="09:15")

        def periods(*items):
            return {"schema_version": 1, "name": "Contents", "periods": list(items)}

        resolve_plan(periods(load, cycle, unload), door_scene(), self.catalogue)
        # Unloading needs a finished cycle; loading needs an empty or unknown appliance.
        with self.assertRaisesRegex(ValueError, "cannot unload"):
            resolve_plan(periods(load, {**unload, "start": "07:20", "end": "07:25"}), door_scene(), self.catalogue)
        with self.assertRaisesRegex(ValueError, "cannot load"):
            resolve_plan(periods(load, {**load, "start": "07:20", "end": "07:25"}), door_scene(), self.catalogue)
        with self.assertRaisesRegex(ValueError, "cannot start cycle"):
            resolve_plan(periods(load, cycle, unload, {**cycle, "start": "10:00", "end": "10:05"}),
                         door_scene(), self.catalogue)
        # The contents at the start of the day are unknown: a first unload is allowed.
        resolve_plan(periods(unload), door_scene(), self.catalogue)
        # Load/unload are for appliance contents, not fixtures, and only for handle.
        with self.assertRaisesRegex(ValueError, "electrical appliance"):
            resolve_plan(periods({**load, "category": "Device_Entrance"}), door_scene(), self.catalogue)
        with self.assertRaisesRegex(ValueError, "handle_action"):
            validate_plan(periods({**cycle, "handle_action": "load"}), self.catalogue)
        # With two compatible machines, the loaded one starts and the washed one is unloaded.
        for seed in range(12):
            _plan, resolved = resolve_plan(periods(load, cycle, unload), door_scene(True), self.catalogue, seed=seed)
            self.assertEqual(len({obj.name for _period, obj in resolved}), 1, seed)

    def test_unload_selects_an_appliance_whose_cycle_has_ended(self):
        load, cycle, unload = (deepcopy(laundry_day()["periods"][index]) for index in (0, 1, 5))
        periods = [{**load, "device_type": "Washing_Machine"}, {**cycle, "device_type": "Washing_Machine"},
                   {**load, "start": "08:50", "end": "08:55", "device_type": "Dishwasher"},
                   {**cycle, "start": "09:00", "end": "09:05", "device_type": "Dishwasher"}, unload]
        value = {"schema_version": 1, "name": "Two cycles", "periods": periods}
        for seed in range(12):
            _plan, resolved = resolve_plan(value, door_scene(True), self.catalogue, seed=seed)
            self.assertEqual(resolved[-1][1].name, "washer", seed)  # The dishwasher still runs at 09:10.
            generate_session(value, door_scene(True), self.catalogue, seed=seed, sample_seconds=300)
        # With one machine, unloading while its cycle runs finds no appliance to unload.
        early = {**value, "periods": [load, cycle, {**unload, "start": "07:30", "end": "07:35"}]}
        with self.assertRaisesRegex(ValueError, "cannot unload"):
            resolve_plan(early, door_scene(), self.catalogue)

    def test_impossible_original_plans_are_reported_and_stay_editable(self):
        from har.routine_llm import prepare_routine_plan
        from har.routines import ContentConflictError, CycleOverlapError

        load, cycle, unload = (deepcopy(laundry_day()["periods"][index]) for index in (0, 1, 5))
        early = {"schema_version": 1, "name": "Early unload", "periods": [
            load, cycle, {**unload, "start": "07:55", "end": "08:00"}]}
        handled = deepcopy(early)
        del handled["periods"][-1]["handle_action"]
        # The editor's preparation reports the impossible period instead of silently dropping it.
        with self.assertRaises(ContentConflictError):
            prepare_routine_plan(early, door_scene(), self.catalogue)
        with self.assertRaisesRegex(CycleOverlapError, "Handling overlaps"):
            prepare_routine_plan(handled, door_scene(), self.catalogue)
        # Varied independent days must not move the original impossible handle out of the cycle.
        for value, error in ((early, ContentConflictError), (handled, CycleOverlapError)):
            with self.assertRaises(error):
                list(generate_independent_days(value, door_scene(), self.catalogue, days=2, sample_seconds=300))
            with self.assertRaises(error):
                next(generate_source_sessions(value, door_scene(), self.catalogue, sample_seconds=300))

    def test_varied_days_retry_contents_that_depend_on_a_random_object_choice(self):
        load = deepcopy(laundry_day()["periods"][0])
        value = {"schema_version": 1, "name": "Two loads", "periods": [
            load, {**load, "start": "07:10", "end": "07:15", "device_type": "Dishwasher"}]}
        resolve_plan(value, door_scene(True), self.catalogue, seed=42)  # Valid preview for this seed.
        days = list(generate_independent_days(value, door_scene(True), self.catalogue, days=4, seed=42,
                                              sample_seconds=300))
        self.assertEqual(len(days), 4)
        sessions = list(generate_source_sessions(value, door_scene(True), self.catalogue, seed=42,
                                                 sample_seconds=300))
        self.assertEqual(len(sessions), SOURCE_RUN_COUNT)

    def test_handling_a_background_appliance_does_not_restart_its_load_profile(self):
        runtime = door_scene()
        runtime["devices"].append(Device("fridge", 200, 0, "Fridge", 150, 0, 50, 150))
        runtime["sensors"].append(Sensor("fridge-meter", 200, 0, "Smart Meter", 0, 500, 1, 0,
                                         associated_device="fridge"))
        quiet = {"schema_version": 1, "name": "Night", "periods": [
            {"start": "01:00", "end": "01:05", "labels": [], "mode": "outside"}]}
        opened = {"schema_version": 1, "name": "Night", "periods": [
            {"start": "01:00", "end": "01:05", "labels": [], "mode": "outside"},
            {"start": "02:00", "end": "02:05", "labels": ["getting_food"], "mode": "handle",
             "category": "Device_FoodStorage"}]}
        watts = [self.reading(at(generate_session(value, runtime, self.catalogue, seed=7), "02:02"),
                              "fridge-meter", "consumption") for value in (quiet, opened)]
        self.assertEqual(watts[0], watts[1])

    def test_plans_without_load_or_unload_resolve_as_before(self):
        cycle = deepcopy(laundry_day()["periods"][1])
        value = {"schema_version": 1, "name": "Cycles", "periods": [
            cycle, {**cycle, "start": "12:00", "end": "12:05"}, {**cycle, "start": "18:00", "end": "18:05"}]}
        validated = validate_plan(value, self.catalogue)
        self.assertTrue(all("handle_action" not in period for period in validated["periods"]))
        for seed in range(6):
            _plan, resolved = resolve_plan(value, door_scene(True), self.catalogue, seed=seed)
            rng = __import__("random").Random(seed)
            names = ["washer", "dishwasher"]
            self.assertEqual([obj.name for _period, obj in resolved], [rng.choice(names) for _ in range(3)])

    def test_sensor_requirements_list_the_handled_object_contact_and_mat_not_its_meter(self):
        from har.sensor_requirements import _linked_sensors, _routine_inputs

        session = generate_session(laundry_day(), door_scene(), self.catalogue, sample_seconds=300)
        frame = session["frames"][0]
        objects, sensors = _routine_inputs([(session, frame, _linked_sensors(frame, self.catalogue))], self.catalogue,
                                           {"loading_laundry", "leaving_home"})
        self.assertEqual(objects, {"loading_laundry": {"washer (handled)"}, "leaving_home": {"entrance (handled)"}})
        self.assertEqual(sensors["loading_laundry"], {"washer-door", "washer-mat"})
        self.assertEqual(sensors["leaving_home"], {"entrance-door"})

    def test_gemini_schema_and_context_describe_handle_load_unload_and_contacts(self):
        from har.routine_llm import _planning_objects, response_schema

        period = response_schema(self.catalogue)["properties"]["periods"]["items"]
        self.assertIn("handle", period["properties"]["mode"]["enum"])
        self.assertEqual(period["properties"]["handle_action"]["type"], ["string", "null"])
        self.assertIn("handle_action", period["required"])
        objects, _references = _planning_objects(door_scene(), self.catalogue)
        contacts = {entry["type"]: entry["contact_sensor"] for entry in objects}
        self.assertEqual(contacts, {"Washing_Machine": True, "Front Door": True})

    def test_source_batch_includes_isolated_handle_actions(self):
        session = next(generate_source_sessions(laundry_day(), door_scene(), self.catalogue, sample_seconds=300))
        episodes = session["generator"]["source_batch"]["supplementary_episodes"]
        handled = [episode for episode in episodes if episode["kind"] == "isolated-action"
                   and episode["plan"]["periods"][0]["mode"] == "handle"]
        self.assertEqual(len(handled), 4)


class SourceCycleRobustnessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from har.learning import train_comparison

        cls.catalogue = default_catalogue()
        cls.runtime = {
            "devices": [Device("first-machine", 50, 50, "Washing_Machine", 500, 0, 0, 500),
                        Device("second-machine", 250, 50, "Dishwasher", 1800, 0, 0, 1800)],
            "sensors": [Sensor("first-meter", 50, 50, "Smart Meter", 0, 5000, 1, 0,
                               associated_device="first-machine"),
                        Sensor("second-meter", 250, 50, "Smart Meter", 0, 5000, 1, 0,
                               associated_device="second-machine")],
            "walls": [], "doors": [],
            "rooms": [SimpleNamespace(room_type="Laundry", polygon=[(0, 0), (100, 0), (100, 100), (0, 100)]),
                      SimpleNamespace(room_type="Kitchen", polygon=[(200, 0), (300, 0), (300, 100), (200, 100)])],
            "har_config": {"house_id": "cycle-source", "house_label": "Source", "model_id": None},
        }
        # Arbitrary labels deliberately carry no "washing" vocabulary.
        cls.plan = {"schema_version": 1, "name": "Two sequential cycles", "periods": [
            {"start": "19:00", "end": "19:12", "labels": ["alpha"], "mode": "start_cycle",
             "category": "Device_Cleaning", "device_type": "Washing_Machine", "cycle_minutes": 60},
            {"start": "19:12", "end": "19:24", "labels": ["beta"], "mode": "start_cycle",
             "category": "Device_Cleaning", "device_type": "Dishwasher", "cycle_minutes": 60},
        ]}
        cls.sessions = list(generate_source_sessions(cls.plan, cls.runtime, cls.catalogue,
                                                     seed=42, sample_seconds=120))
        cls.model = train_comparison(cls.sessions, "cycle-source", window_seconds=600, seed=42)

    def test_each_action_occurs_alone_and_with_another_running_cycle_without_changing_the_original_day(self):
        from har.features import latest

        for session in self.sessions:
            configurations = {"alpha": set(), "beta": set()}
            unattended = False
            for frame in session["frames"]:
                states = tuple(latest(frame["sensor_states"][name], "consumption", 0) > 0
                               for name in ("first-meter", "second-meter"))
                for label in frame.get("labels") or []:
                    configurations[label].add(states)
                unattended |= frame.get("labels") == [] and any(states)
            self.assertTrue({(True, False), (True, True)} <= configurations["alpha"])
            self.assertTrue({(False, True), (True, True)} <= configurations["beta"])
            self.assertTrue(unattended)
            metadata = session["generator"]["source_batch"]
            self.assertEqual(metadata["version"], 4)
            self.assertEqual(metadata["original_plan"], validate_plan(self.plan, self.catalogue))
            self.assertEqual(metadata["skipped_episodes"], [])
            self.assertTrue(all(frame["time_seconds"] > metadata["routine_end_seconds"]
                                for frame in session["frames"]
                                if frame["time_seconds"] >= metadata["supplementary_episodes"][0]["control_start_seconds"]))

    def test_trained_models_recognize_independently_started_cycles_and_reverse_order(self):
        from datetime import datetime, timedelta
        from consumption_profiles import get_device_consumption
        from har.features import FeatureEncoder
        from har.learning import predict_vector

        epoch = datetime(2000, 1, 1)
        cases = (({"first-machine": 0}, 300, "alpha"),
                 ({"second-machine": 0}, 300, "beta"),
                 ({"first-machine": 0, "second-machine": 900}, 960, "beta"),
                 ({"second-machine": 0, "first-machine": 900}, 960, "alpha"))
        for starts, end, expected in cases:
            encoder = FeatureEncoder(self.model["catalogue"], 600,
                                     schema_version=self.model["feature_schema_version"])
            for seconds in range(0, end + 1, 30):
                frame = deepcopy(self.sessions[0]["frames"][0])
                frame["time_seconds"] = seconds
                for meter, device, kind in (("first-meter", "first-machine", "Washing_Machine"),
                                            ("second-meter", "second-machine", "Dishwasher")):
                    watts = get_device_consumption(device, kind, epoch + timedelta(seconds=seconds),
                        {device: (epoch + timedelta(seconds=starts[device]), kind)}, add_random_noise=False
                    ) if device in starts and seconds >= starts[device] else 0.0
                    frame["sensor_states"][meter] = {"consumption": [watts]}
                vector = encoder.update(frame)
            for algorithm, model in self.model["models"].items():
                with self.subTest(starts=starts, expected=expected, algorithm=algorithm):
                    self.assertEqual(predict_vector(model, vector)["activities"], [expected])

    def test_cycle_start_uses_meter_transition_despite_changing_watts_and_a_missing_sample(self):
        from har.features import FeatureEncoder
        from har.learning import predict_vector

        model = self.model
        self.assertEqual(model["cycle_types_by_activity"], {"alpha": ["washing_machine"], "beta": ["dishwasher"]})
        encoder = FeatureEncoder(model["catalogue"], window_seconds=model["window_seconds"],
                                 schema_version=model["feature_schema_version"])
        frame = deepcopy(self.sessions[0]["frames"][0])
        for seconds, watts, activities, uncertain in (
            (0, 0, [], []),
            (60, 900, ["alpha"], []),
            (120, 55, ["alpha"], []),
            (480, None, [], ["alpha"]),
            (540, 221, ["alpha"], []),
            (960, 428, [], []),
        ):
            with self.subTest(seconds=seconds, watts=watts):
                frame.update(time_seconds=seconds, clock_seconds=seconds)
                frame["sensor_states"]["first-meter"] = {"consumption": [] if watts is None else [watts]}
                frame["sensor_states"]["second-meter"] = {"consumption": [0]}
                for prediction in predict_vector(model, encoder.update(frame))["comparisons"].values():
                    self.assertEqual(prediction["activities"], activities)
                    self.assertEqual(prediction["uncertain_activities"], uncertain)

    def test_short_generation_stops_exactly_at_the_requested_time_and_has_a_distinct_identity(self):
        short = generate_session(self.plan, self.runtime, self.catalogue, sample_seconds=120, stop_seconds=253)
        self.assertEqual([frame["time_seconds"] for frame in short["frames"]], [0, 120, 240, 253])
        longer = generate_session(self.plan, self.runtime, self.catalogue, sample_seconds=120, stop_seconds=300)
        self.assertNotEqual(short["simulation_session_id"], longer["simulation_session_id"])
        for stop in (0, -1, 86401, True, 2.5):
            with self.subTest(stop=stop), self.assertRaises(ValueError):
                generate_session(self.plan, self.runtime, self.catalogue, stop_seconds=stop)

    def test_experiment_histories_restart_and_include_cold_and_warm_positive_examples(self):
        observed = {"alpha": set(), "beta": set()}
        for session in self.sessions:
            names, rows = encode_session(session, self.catalogue, 600)
            column = names.index("observed_window_seconds")
            by_time = {frame["time_seconds"]: vector for frame, (vector, _labels) in
                       zip((frame for frame in session["frames"] if frame.get("labels") is not None), rows)}
            for episode in session["generator"]["source_batch"]["supplementary_episodes"]:
                if episode["kind"] != "isolated-action":
                    continue
                label = episode["plan"]["periods"][0]["labels"][0]
                elapsed = by_time[episode["start_seconds"]][column]
                self.assertEqual(elapsed, min(600, episode["control_seconds"]))
                observed[label].add(elapsed)
        self.assertEqual(observed, {"alpha": {0, 300, 600}, "beta": {0, 300, 600}})
        for stamp in (float("nan"), -1, True, "0", 1.2345):
            changed = deepcopy(self.sessions[0])
            changed["generator"]["source_batch"]["supplementary_episodes"][0]["control_start_seconds"] = stamp
            with self.subTest(stamp=stamp), self.assertRaises(ValueError):
                encode_session(changed, self.catalogue, 600)

    def test_impossible_overlapping_controls_are_reported_without_inventing_an_appliance(self):
        runtime = deepcopy(self.runtime)
        runtime["devices"] = runtime["devices"][:1]
        runtime["sensors"] = runtime["sensors"][:1]
        value = deepcopy(self.plan)
        value["periods"][1].update(start="21:00", end="21:12", device_type="Washing_Machine")
        session = next(generate_source_sessions(value, runtime, self.catalogue, sample_seconds=120))
        metadata = session["generator"]["source_batch"]
        self.assertEqual(len(metadata["skipped_episodes"]), 2)
        self.assertTrue(all("overlap" in skipped["reason"] for skipped in metadata["skipped_episodes"]))
        self.assertTrue(all(len(frame["devices"]) == 1 for frame in session["frames"]))
        storage.validate_session(session)


class GeminiRoutineTests(unittest.TestCase):
    def test_suggestion_requires_a_categorized_object_before_sending_request(self):
        runtime = scene()
        unclassified = runtime["devices"][0]
        unclassified.categories = []
        for objects in ([], [unclassified]):
            runtime["devices"] = objects
            with self.subTest(has_uncategorized_object=bool(objects)), \
                    patch("har.routine_llm.requests.post") as post:
                with self.assertRaisesRegex(ValueError, "active house has no usable objects"):
                    suggest_plan("A day", runtime, default_catalogue(), api_key="SECRET")
                post.assert_not_called()

    def test_new_activity_policy_normalizes_labels_and_returns_ordered_new_names(self):
        from har.routine_llm import validate_activity_policy

        value = plan()
        value["periods"][0]["labels"] = ["cucinare", "baking bread", "baking bread"]
        value["periods"][2]["labels"] = ["reading", "baking bread"]
        prepared = validate_plan(value, default_catalogue())
        original = deepcopy(prepared)
        self.assertEqual(prepared["periods"][0]["labels"], ["cucinare", "baking_bread"])
        self.assertEqual(validate_activity_policy(prepared, ["cucinare", "relaxing"]),
                         ["baking_bread", "reading"])
        self.assertEqual(prepared, original)
        self.assertEqual(validate_activity_policy(prepared,
            ["cucinare", "relaxing", "baking bread", "reading"], allow_new_activities=False), [])
        with self.assertRaises(ValueError):
            validate_activity_policy(prepared, ["cucinare", "relaxing"], allow_new_activities=False)

    def test_new_activity_policy_accepts_a_new_english_label_without_registering_a_proposal(self):
        value = plan()
        value["periods"] = value["periods"][:1]
        value["periods"][0]["labels"] = ["baking bread"]
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"finishReason": "STOP", "content": {
            "parts": [{"text": json.dumps(value)}]}}]}
        with patch("har.routine_llm.requests.post", return_value=response) as post, \
                patch("har.storage.register_activity_names") as register:
            result = suggest_plan("Bake bread with the oven.", scene(), default_catalogue(), api_key="SECRET",
                                  activity_names=["cooking"], allow_new_activities=True)
        self.assertEqual(result["plan"]["periods"][0]["labels"], ["baking_bread"])
        self.assertNotIn("SECRET", json.dumps(result))
        register.assert_not_called()
        post.assert_called_once()

    def test_existing_only_activity_policy_rejects_novel_response_and_preserves_editable_plan(self):
        value = plan()
        value["periods"] = value["periods"][:1]
        value["periods"][0]["labels"] = ["baking bread"]
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"finishReason": "STOP", "content": {
            "parts": [{"text": json.dumps(value)}]}}]}
        with patch("har.routine_llm.requests.post", return_value=response) as post, \
                patch("har.storage.register_activity_names") as register, \
                self.assertRaises(InvalidRoutineProposal) as caught:
            suggest_plan("Bake bread with the oven.", scene(), default_catalogue(), api_key="SECRET",
                         activity_names=["cooking"], allow_new_activities=False)
        self.assertEqual(caught.exception.plan, value)
        self.assertNotIn("SECRET", str(caught.exception))
        register.assert_not_called()
        post.assert_called_once()

    def test_existing_only_activity_policy_requires_saved_names_before_network_request(self):
        with patch("har.routine_llm.requests.post") as post, \
                patch("har.storage.register_activity_names") as register, self.assertRaises(ValueError):
            suggest_plan("Cook with the oven.", scene(), default_catalogue(), api_key="SECRET",
                         activity_names=[], allow_new_activities=False)
        post.assert_not_called()
        register.assert_not_called()

    def test_invalid_idle_period_is_skipped_without_inventing_truth_or_selecting_objects(self):
        invalid = plan()
        invalid["periods"][-1].update(mode="idle", category=None)
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"finishReason": "STOP", "content": {
            "parts": [{"text": json.dumps(invalid)}]}}]}
        with patch("har.routine_llm.requests.post", return_value=response) as post:
            result = suggest_plan("Relax while watching TV.", scene(), default_catalogue(), api_key="SECRET")
        self.assertEqual(result["plan"]["periods"], validate_plan(plan(), default_catalogue())["periods"][:-1])
        self.assertEqual(invalid["periods"][-1]["labels"], ["relaxing"])
        self.assertEqual(invalid["periods"][-1]["mode"], "idle")
        self.assertIn("relaxing", result["skipped_periods"][0])
        self.assertIn("idle cannot label", result["skipped_periods"][0])
        self.assertNotIn("SECRET", json.dumps(result))
        with self.assertRaisesRegex(ValueError, "idle cannot label"):
            validate_plan(invalid, default_catalogue())
        post.assert_called_once()

    def test_generated_powered_use_without_presence_requires_the_person(self):
        from har.presence_policy import activity_requirements

        value = plan()
        value["periods"] = value["periods"][:2]
        value["periods"][0].update(require_device_on=True, require_presence=False, presence_sensor=None)
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"finishReason": "STOP", "content": {
            "parts": [{"text": json.dumps(value)}]}}]}
        with patch("har.routine_llm.requests.post", return_value=response) as post:
            result = suggest_plan("Cook with the oven.", scene(), default_catalogue(), api_key="SECRET")
        cooking = result["plan"]["periods"][0]
        self.assertIs(cooking["require_presence"], True)
        self.assertNotIn("presence_sensor", cooking)
        self.assertIn("presence is required", " ".join(result["plan"]["assumptions"]))
        # A running appliance alone can no longer be the activity's only evidence.
        self.assertEqual(activity_requirements([result["plan"]], {"cooking"}), {"cooking": {"Device_Cooking": True}})
        instructions = post.call_args.kwargs["json"]["systemInstruction"]["parts"][0]["text"]
        self.assertNotIn("oven cooking that continues", instructions)
        self.assertIn("start_cycle", instructions)
        # Hand-written plans keep their explicit choice.
        self.assertIs(validate_plan(value, default_catalogue())["periods"][0]["require_presence"], False)

    def test_unknown_null_and_unavailable_actions_are_omitted_and_leave_unlabelled_gaps(self):
        value = plan()
        value["periods"][2].update(mode="unknown", category=None, labels=["working"])
        value["periods"][-1]["labels"] = None
        value["periods"].append({"start": "21:00", "end": "22:00", "labels": ["sleeping"],
                                  "mode": "use", "category": "Device_Bed", "device_type": "Bed"})
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"finishReason": "STOP", "content": {
            "parts": [{"text": json.dumps(value)}]}}]}
        with patch("har.routine_llm.requests.post", return_value=response) as post:
            result = suggest_plan("Cook, work, relax and sleep.", scene(), default_catalogue(), api_key="SECRET")
        self.assertEqual(len(result["plan"]["periods"]), 2)
        self.assertEqual(len(result["skipped_periods"]), 3)
        self.assertIn("working", " ".join(result["plan"]["assumptions"]))
        self.assertEqual(result["new_activity_names"], ["cooking"])
        session = generate_session(result["plan"], scene(), default_catalogue(), sample_seconds=300)
        self.assertIsNone(at(session, "17:00")["labels"])
        self.assertIsNone(at(session, "20:00")["labels"])
        self.assertIsNone(at(session, "21:00")["labels"])
        self.assertEqual(at(session, "09:00")["labels"], [])
        post.assert_called_once()

    def test_a_proposal_with_no_supported_activity_cannot_create_a_model(self):
        value = plan()
        for period in value["periods"]:
            period.update(mode="unknown", category=None, labels=None)
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"finishReason": "STOP", "content": {
            "parts": [{"text": json.dumps(value)}]}}]}
        with patch("har.routine_llm.requests.post", return_value=response), \
                self.assertRaisesRegex(InvalidRoutineProposal, "No supported labelled activities") as caught:
            suggest_plan("Unsupported actions", scene(), default_catalogue(), api_key="SECRET")
        self.assertEqual(caught.exception.plan, value)

    def test_skipping_an_overlapping_period_preserves_other_truth_and_only_leaves_real_gaps_unlabelled(self):
        value = plan()
        value["periods"].insert(1, {"start": "07:10", "end": "07:30", "labels": ["overlapping_work"],
                                     "mode": "use", "category": "Device_Computer"})
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"finishReason": "STOP", "content": {
            "parts": [{"text": json.dumps(value)}]}}]}
        with patch("har.routine_llm.requests.post", return_value=response):
            result = suggest_plan("A day", scene(), default_catalogue(), api_key="SECRET")
        self.assertEqual(result["plan"]["periods"], validate_plan(plan(), default_catalogue())["periods"])
        self.assertEqual(len(result["skipped_periods"]), 1)
        self.assertIn("overlapping_work", result["skipped_periods"][0])
        session = generate_session(result["plan"], scene(), default_catalogue(), sample_seconds=300)
        self.assertEqual(at(session, "07:10")["labels"], ["cooking"])
        self.assertIsNone(at(session, "07:25")["labels"])

    def test_generation_schema_avoids_state_explosion_from_bounds_and_category_enums(self):
        def serve(_url, **request):
            def expensive(node):
                if isinstance(node, dict):
                    if set(node) & {"minItems", "maxItems", "minimum", "maximum", "pattern", "format"}:
                        return True
                    if "enum" in node and len(node["enum"]) > 8:
                        return True
                    return any(expensive(value) for value in node.values())
                return isinstance(node, list) and any(expensive(value) for value in node)

            schema = request["json"]["generationConfig"]["responseJsonSchema"]
            response = Mock()
            if expensive(schema):
                response.status_code = 400
                response.json.return_value = {"error": {
                    "status": "INVALID_ARGUMENT",
                    "message": "The specified schema produces a constraint that has too many states for serving."}}
            else:
                response.status_code = 200
                response.json.return_value = {"candidates": [{"finishReason": "STOP", "content": {
                    "parts": [{"text": json.dumps(plan())}]}}]}
            return response

        with patch("har.routine_llm.requests.post", side_effect=serve) as post:
            result = suggest_plan("Cook with the oven, then relax.", scene(), default_catalogue(), api_key="SECRET")
        self.assertEqual(result["plan"], validate_plan(plan(), default_catalogue()))
        post.assert_called_once()

    def test_bad_generated_periods_are_skipped_but_manual_validation_remains_strict(self):
        cases = []
        for field, value in (("cycle_minutes", -1), ("cycle_minutes", 1441),
                             ("category", "Unknown_Category"), ("start", "25:00"), ("mode", "invented")):
            invalid = plan()
            invalid["periods"][0][field] = value
            cases.append(invalid)
        for invalid in cases:
            response = Mock(status_code=200)
            response.json.return_value = {"candidates": [{"finishReason": "STOP", "content": {
                "parts": [{"text": json.dumps(invalid)}]}}]}
            with self.subTest(invalid=invalid["periods"][:1]), \
                    patch("har.routine_llm.requests.post", return_value=response):
                result = suggest_plan("A day", scene(), default_catalogue(), api_key="SECRET")
                self.assertEqual(result["plan"]["periods"], validate_plan(plan(), default_catalogue())["periods"][1:])
                self.assertEqual(len(result["skipped_periods"]), 1)
                with self.assertRaises(ValueError):
                    validate_plan(invalid, default_catalogue())

    def test_invalid_plan_headers_and_collections_remain_errors(self):
        for invalid in (dict(plan(), periods=[]), dict(plan(), periods=[plan()["periods"][0]] * 201),
                        dict(plan(), schema_version=2), dict(plan(), assumptions="invalid")):
            response = Mock(status_code=200)
            response.json.return_value = {"candidates": [{"finishReason": "STOP", "content": {
                "parts": [{"text": json.dumps(invalid)}]}}]}
            with self.subTest(invalid=invalid), patch("har.routine_llm.requests.post", return_value=response), \
                    self.assertRaises(InvalidRoutineProposal):
                suggest_plan("A day", scene(), default_catalogue(), api_key="SECRET")

    def test_http_400_distinguishes_invalid_keys_from_schema_errors_without_exposing_secrets(self):
        key = "AIzaExamplePrivateKeyThatMustNotBeShown"
        for error, expected in (
            ({"status": "INVALID_ARGUMENT",
              "message": f"API key not valid. Please pass a valid API key. Received {key}",
              "details": [{"reason": "API_KEY_INVALID", "metadata": {"key": key}}]},
             "API_KEY_INVALID"),
            ({"status": "INVALID_ARGUMENT",
              "message": "Invalid JSON payload received. Unknown name responseJsonSchema at generation_config."},
             "Unknown name responseJsonSchema"),
        ):
            response = Mock(status_code=400)
            response.json.return_value = {"error": error, "unrelated": key}
            with self.subTest(expected=expected), \
                    patch("har.routine_llm.requests.post", return_value=response) as post, \
                    self.assertRaises(ValueError) as caught:
                suggest_plan("A day", scene(), default_catalogue(), api_key=key)
            text = str(caught.exception)
            self.assertIn(expected, text)
            self.assertNotIn(key, text)
            post.assert_called_once()

    def test_error_details_handle_non_json_and_malformed_bodies_and_redact_before_truncation(self):
        key = "AIzaExamplePrivateKeyThatMustNotBeShown"
        for body in (None, [], {"error": []}, {"error": {"message": None, "details": {}}}):
            response = Mock(status_code=400)
            response.json.return_value = body
            with self.subTest(body=body), patch("har.routine_llm.requests.post", return_value=response), \
                    self.assertRaisesRegex(ValueError, "HTTP 400"):
                suggest_plan("A day", scene(), default_catalogue(), api_key=key)
        response = Mock(status_code=400)
        response.json.side_effect = ValueError("Not JSON")
        with patch("har.routine_llm.requests.post", return_value=response), self.assertRaisesRegex(ValueError, "HTTP 400"):
            suggest_plan("A day", scene(), default_catalogue(), api_key=key)
        response.json.side_effect = None
        response.json.return_value = {"error": {"message": "\n" + key + " " + "x" * 2000,
                                               "status": key, "details": [{"reason": key}]}}
        with patch("har.routine_llm.requests.post", return_value=response), self.assertRaises(ValueError) as caught:
            suggest_plan("A day", scene(), default_catalogue(), api_key=key)
        self.assertNotIn(key, str(caught.exception))
        self.assertNotIn("\n", str(caught.exception))
        self.assertLessEqual(len(str(caught.exception)), 1000)

    def test_request_uses_schema_and_minimal_house_context_and_validates_response(self):
        runtime = scene()
        runtime["devices"].append(Device("uncategorized", 70, 0, "Custom", 10, 0, 0, 10))
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"finishReason": "STOP", "content": {
            "parts": [{"text": json.dumps(plan())}]}}]}
        for description in ("A student cooks at seven.", "Alle 07:00 preparo il caffè, poi esco di casa.",
                            "Alle 07:00 preparo il caffè, then I leave the house."):
            with self.subTest(description=description), patch("har.routine_llm.requests.post", return_value=response) as post:
                result = suggest_plan(description, runtime, default_catalogue(), api_key="SECRET",
                                      activity_names=["cucinare"])
            self.assertEqual(result["plan"]["name"], "Student")
            request = post.call_args.kwargs
            self.assertEqual(request["headers"], {"x-goog-api-key": "SECRET"})
            self.assertNotIn("SECRET", json.dumps(request["json"]))
            context = json.loads(request["json"]["contents"][0]["parts"][0]["text"])
            self.assertEqual(context["description"], description)
            self.assertEqual(context["existing_activity_names"], ["cucinare"])
            self.assertEqual([obj["type"] for obj in context["available_objects"]], ["Oven", "Computer", "Chair"])
            self.assertNotIn("Casa A", json.dumps(context))
            self.assertNotIn("source-house", json.dumps(context))
            self.assertNotIn("sensor_states", context)
            self.assertIn("responseJsonSchema", request["json"]["generationConfig"])

    def test_gemini_plans_the_pir_observation_from_anonymous_coverage(self):
        runtime = scene()
        runtime["devices"] = [Device("private-tv", 520, 0, "TV", 120, 0, 0, 120)]
        runtime["sensors"].append(Sensor("private-meter", 520, 0, "Smart Meter", 0, 150, 1, 0,
                                         associated_device="private-tv"))
        catalogue = default_catalogue()

        def propose(*args, **kwargs):
            context = kwargs["json"]["contents"][0]["parts"][0]["text"]
            objects = json.loads(context)["available_objects"]
            self.assertEqual(objects, [{"type": "TV", "categories": ["Device_Entertainment"],
                                        "metered_power": True, "contact_sensor": False, "presence_pir": "PIR_1"}])
            for name in ("private-tv", "private-meter", "pir-a", "pir-b"):
                self.assertNotIn(name, context)
            plan = {"schema_version": 1, "name": "Evening TV", "periods": [{
                "start": "00:00", "end": "00:05", "mode": "use", "labels": ["relaxing"],
                "category": "Device_Entertainment", "device_type": "TV", "require_device_on": True,
                "require_presence": True,
                "presence_sensor": objects[0]["presence_pir"],
            }]}
            response = Mock(status_code=200)
            response.json.return_value = {"candidates": [{"finishReason": "STOP", "content": {
                "parts": [{"text": json.dumps(plan)}]}}]}
            return response

        with patch("har.routine_llm.requests.post", side_effect=propose):
            result = suggest_plan("A person relaxes by watching TV.", runtime, catalogue, api_key="TEST")
        period = result["plan"]["periods"][0]
        self.assertEqual(period["presence_sensor"], "pir-b")
        generated = generate_session(result["plan"], runtime, catalogue, stop_seconds=60)
        observed = generated["frames"][0]["sensor_states"]
        self.assertEqual(observed["pir-b"]["state"], [1])
        self.assertEqual(observed["pir-a"]["state"], [0])
        self.assertGreater(observed["private-meter"]["consumption"][0], 0)
        period["presence_sensor"] = "pir-a"
        with self.assertRaisesRegex(ValueError, "cannot detect presence"):
            resolve_plan(result["plan"], runtime, catalogue)

    def test_api_errors_and_truncation_do_not_leak_keys_or_server_response_bodies(self):
        for status in (400, 403, 404, 429, 500):
            response = Mock(status_code=status, text="SECRET")
            with patch("har.routine_llm.requests.post", return_value=response), self.assertRaises(ValueError) as caught:
                suggest_plan("A day", scene(), default_catalogue(), api_key="SECRET")
            self.assertNotIn("SECRET", str(caught.exception))
        with patch("har.routine_llm.requests.post", side_effect=requests.ConnectionError("SECRET")), \
                self.assertRaises(ValueError) as caught:
            suggest_plan("A day", scene(), default_catalogue(), api_key="SECRET")
        self.assertNotIn("SECRET", str(caught.exception))
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"finishReason": "MAX_TOKENS"}]}
        with patch("har.routine_llm.requests.post", return_value=response), self.assertRaisesRegex(ValueError, "complete"):
            suggest_plan("A day", scene(), default_catalogue(), api_key="SECRET")


if __name__ == "__main__":
    unittest.main()
