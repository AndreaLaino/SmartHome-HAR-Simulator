"""Source-only warnings for contradictory measured histories, not classifier rules."""

from copy import deepcopy
import unittest
from unittest.mock import patch

import numpy as np

from har.catalogue import default_catalogue
from har.demo import demo_sessions
from har.features import FeatureEncoder
from har.learning import predict_vector, train_comparison, train_source, validate_model
from har.observability import analyze_input_overlap, format_input_diagnostics
from har.runtime import capture_frame
from models import Device, Sensor


class InputOverlapTests(unittest.TestCase):
    def setUp(self):
        self.catalogue = default_catalogue()
        self.scene = {"devices": [Device("tv", 100, 0, "TV", 1000, 0, 0, 1000)],
                      "sensors": [Sensor("meter", 100, 0, "Smart Meter", 0, 2000, 1, 0, associated_device="tv")],
                      "walls": [], "doors": [], "rooms": []}

    def vector(self, watts=1000, *, presence=None, clock=72000, past_presence=None):
        scene = deepcopy(self.scene)
        if presence is not None:
            scene["sensors"].append(Sensor("pir", 0, 0, "PIR", 0, 1, 1, 0, direction=0))
        data = {"meter": {"consumption": [] if watts is None else [watts]}}
        if presence is not None:
            data["pir"] = {"state": [presence]}
        encoder = FeatureEncoder(self.catalogue, 600, schema_version=3)
        if past_presence is not None:
            previous = deepcopy(data)
            previous["pir"]["state"] = [past_presence]
            encoder.update(capture_frame(previous, scene, 0, self.catalogue, clock_seconds=clock))
        frame = capture_frame(data, scene, 600 if past_presence is not None else 0,
                              self.catalogue, clock_seconds=clock)
        return encoder.feature_names, encoder.update(frame)

    def report(self, vectors, truths, *, synthetic=None, clocks=None):
        names = self.vector()[0]
        labels = sorted({label for truth in truths for label in truth})
        y = np.asarray([[label in truth for label in labels] for truth in truths], dtype=np.int8)
        return analyze_input_overlap(names, np.asarray(vectors, dtype=np.float32), y, labels, self.catalogue,
                                     synthetic=synthetic or [True] * len(vectors), clocks=clocks or [72000] * len(vectors))

    def test_same_measurements_with_opposite_labels_warn_at_same_time_without_double_counting(self):
        vector = self.vector()[1]
        report = self.report([vector, vector], [["relaxing"], []])
        row = report["activities"]["relaxing"]
        self.assertEqual(row["overlap_positive_samples"], 1)
        self.assertEqual(row["overlap_negative_samples"], 1)
        self.assertEqual(row["same_clock_overlap_positive_samples"], 1)
        self.assertEqual(report["warnings"][0]["kind"], "overlap-without-time-separation")
        self.assertIn("training split only", format_input_diagnostics(report))

    def test_scripted_power_noise_can_overlap_but_other_recordings_require_exact_inputs(self):
        vectors = [self.vector(1000)[1], self.vector(1020)[1]]
        self.assertTrue(self.report(vectors, [["relaxing"], []])["warnings"])
        self.assertEqual(self.report(vectors, [["relaxing"], []], synthetic=[False, False])["warnings"], [])
        # Identical inputs conflict even across different recording provenance.
        self.assertTrue(self.report([vectors[0], vectors[0]], [["relaxing"], []],
                                    synthetic=[True, False])["warnings"])

    def test_independent_presence_and_distinct_past_histories_prevent_false_warnings(self):
        for vectors in ([self.vector(presence=1)[1], self.vector(presence=0)[1]],
                        [self.vector(presence=1, past_presence=1)[1],
                         self.vector(presence=1, past_presence=0)[1]]):
            self.assertEqual(self.report(vectors, [["relaxing"], []])["warnings"], [])

    def test_zero_and_missing_measurements_are_distinct(self):
        report = self.report([self.vector(0)[1], self.vector(None)[1]], [["relaxing"], []])
        self.assertEqual(report["warnings"], [])

    def test_clock_context_is_separate_from_sensor_evidence(self):
        report = self.report([self.vector(clock=72000)[1], self.vector(clock=75600)[1]],
                             [["relaxing"], ["sleeping"]], clocks=[72000, 75600])
        self.assertEqual({row["kind"] for row in report["warnings"]}, {"sensor-overlap-time-context"})
        missing = self.report([self.vector(clock=None)[1], self.vector(clock=None)[1]],
                              [["relaxing"], []], clocks=[None, None])
        self.assertEqual(missing["warnings"][0]["kind"], "overlap-without-time-separation")

    def test_simultaneous_labels_do_not_make_consistent_activities_ambiguous(self):
        vector, off = self.vector()[1], self.vector(0)[1]
        report = self.report([vector, vector, off], [["alpha", "beta"], ["alpha"], []])
        self.assertEqual([row["activity"] for row in report["warnings"]], ["beta"])
        self.assertEqual(report["activities"]["alpha"]["overlap_positive_samples"], 0)


class SourceDiagnosticIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sessions = demo_sessions(sessions_per_house=3)
        cls.callbacks = []
        cls.model = train_comparison(cls.sessions, "demo-source", window_seconds=60,
                                     on_diagnostics=cls.callbacks.append)

    def test_paired_models_share_diagnostics_and_callback_runs_once(self):
        self.assertEqual(len(self.callbacks), 1)
        report = self.model["input_diagnostics"]
        self.assertEqual(report, self.callbacks[0])
        self.assertEqual(report["scope"], "source-training-only")
        self.assertEqual(report["samples"], self.model["training_samples"])
        for child in self.model["models"].values():
            self.assertEqual(child["input_diagnostics"], report)

    def test_diagnostics_ignore_target_and_source_holdout_labels(self):
        altered = deepcopy(self.sessions)
        holdout = self.model["source_validation_sessions"][0]
        for session in altered:
            if session["session_id"] == holdout:
                for frame in session["frames"]:
                    frame["labels"] = ["holdout-poison"]
        altered.append({"house_id": "invalid-target", "partition": "target", "frames": object()})
        result = train_source(altered, "demo-source", window_seconds=60)
        self.assertEqual(result["input_diagnostics"], self.model["input_diagnostics"])
        self.assertNotIn("holdout-poison", result["input_diagnostics"]["activities"])

    def test_warning_metadata_does_not_change_recognition_or_legacy_loading(self):
        model = deepcopy(self.model)
        vector = [0.] * len(model["feature_names"])
        before = predict_vector(model, vector)
        model.pop("input_diagnostics")
        for child in model["models"].values():
            child.pop("input_diagnostics")
        validate_model(model)
        self.assertEqual(before, predict_vector(model, vector))
        broken = deepcopy(self.model)
        broken["input_diagnostics"]["scope"] = "target-data"
        with self.assertRaises(ValueError):
            validate_model(broken)
        broken = deepcopy(self.model)
        broken["input_diagnostics"]["activities"] = None
        with self.assertRaises(ValueError):
            validate_model(broken)
