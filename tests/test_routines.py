"""Daily-plan validation, geometry, synthetic provenance and Gemini boundary."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

from har import storage
from har.catalogue import default_catalogue
from har.features import encode_session
from har.routine_llm import InvalidRoutineProposal, suggest_plan
from har.routines import (
    CONTROL_SECONDS, SOURCE_RUN_COUNT, clock_seconds, example_plan, generate_session,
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
        self.assertEqual(cooking["sensor_states"]["temp"]["state"], [])
        self.assertIsNone(cooking["sensors"][-1]["state"])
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
            self.assertEqual(session["frames"][-1]["time_seconds"], CONTROL_SECONDS + 86400)
        model = train_comparison(sessions, "source-house")
        self.assertEqual(model["labels"], ["cooking"])
        split_ids = [set(model[field]) for field in
                     ("source_training_sessions", "source_validation_sessions", "source_test_sessions")]
        self.assertEqual(len(set.union(*split_ids)), SOURCE_RUN_COUNT)
        self.assertTrue(all(not a & b for index, a in enumerate(split_ids) for b in split_ids[index + 1:]))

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


class GeminiRoutineTests(unittest.TestCase):
    def test_invalid_idle_proposal_is_preserved_without_changing_its_truth_or_selecting_objects(self):
        invalid = plan()
        invalid["periods"][-1].update(mode="idle", category=None)
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"finishReason": "STOP", "content": {
            "parts": [{"text": json.dumps(invalid)}]}}]}
        with patch("har.routine_llm.requests.post", return_value=response) as post, \
                self.assertRaises(InvalidRoutineProposal) as caught:
            suggest_plan("Relax while watching TV.", scene(), default_catalogue(), api_key="SECRET")
        self.assertEqual(caught.exception.plan, invalid)
        self.assertEqual(caught.exception.plan["periods"][-1]["labels"], ["relaxing"])
        self.assertEqual(caught.exception.plan["periods"][-1]["mode"], "idle")
        self.assertNotIn("SECRET", str(caught.exception))
        with self.assertRaisesRegex(ValueError, "idle cannot label"):
            validate_plan(caught.exception.plan, default_catalogue())
        post.assert_called_once()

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

    def test_local_validation_still_rejects_values_outside_the_simplified_schema(self):
        cases = []
        for field, value in (("cycle_minutes", -1), ("cycle_minutes", 1441),
                             ("category", "Unknown_Category"), ("start", "25:00"), ("mode", "invented")):
            invalid = plan()
            invalid["periods"][0][field] = value
            cases.append(invalid)
        for periods in ([], [plan()["periods"][0]] * 201):
            cases.append(dict(plan(), periods=periods))
        cases.append(dict(plan(), schema_version=2))
        for invalid in cases:
            response = Mock(status_code=200)
            response.json.return_value = {"candidates": [{"finishReason": "STOP", "content": {
                "parts": [{"text": json.dumps(invalid)}]}}]}
            with self.subTest(invalid=invalid["periods"][:1]), \
                    patch("har.routine_llm.requests.post", return_value=response), self.assertRaises(ValueError):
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
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"finishReason": "STOP", "content": {
            "parts": [{"text": json.dumps(plan())}]}}]}
        for description in ("A student cooks at seven.", "Alle 07:00 preparo il caffè, poi esco di casa.",
                            "Alle 07:00 preparo il caffè, then I leave the house."):
            with self.subTest(description=description), patch("har.routine_llm.requests.post", return_value=response) as post:
                result = suggest_plan(description, scene(), default_catalogue(), api_key="SECRET",
                                      activity_names=["cucinare"])
            self.assertEqual(result["plan"]["name"], "Student")
            request = post.call_args.kwargs
            self.assertEqual(request["headers"], {"x-goog-api-key": "SECRET"})
            self.assertNotIn("SECRET", json.dumps(request["json"]))
            context = json.loads(request["json"]["contents"][0]["parts"][0]["text"])
            self.assertEqual(context["description"], description)
            self.assertEqual(context["existing_activity_names"], ["cucinare"])
            self.assertNotIn("source-house", json.dumps(context))
            self.assertNotIn("sensor_states", context)
            self.assertIn("responseJsonSchema", request["json"]["generationConfig"])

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
