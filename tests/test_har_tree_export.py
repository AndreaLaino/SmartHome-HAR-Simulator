"""Export inventory, stored node fidelity, safe paths and atomic cancellation."""

from copy import deepcopy
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from PIL import Image

from har.demo import demo_sessions
from har.learning import train_comparison
from har.storage import read_json
from har.tree_export import export_tree_images, render_tree, TreeExportCancelled


class HARTreeExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = train_comparison(demo_sessions(), "demo-source", window_seconds=60)
        cls.model["display_name"] = "My model / trees"

    def test_inventory_contains_all_128_trees_for_each_activity_and_algorithm(self):
        with tempfile.TemporaryDirectory() as directory, patch("har.tree_export.render_tree") as render:
            progress = []
            destination = export_tree_images(self.model, directory, progress=lambda n, total: progress.append((n, total)))
            index = read_json(destination / "index.json")
            expected = 128 * len(self.model["labels"]) * 2
            self.assertEqual(render.call_count, expected)
            self.assertEqual(index["tree_count"], expected)
            self.assertEqual(index["png_count"], expected)
            self.assertEqual(index["svg_count"], expected)
            self.assertEqual(progress[-1], (expected, expected))
            self.assertEqual(len({row["png"] for row in index["trees"]}), expected)
            for algorithm in self.model["models"]:
                for label in self.model["labels"]:
                    rows = [row for row in index["trees"] if row["algorithm"] == algorithm and row["activity"] == label]
                    self.assertEqual([row["tree"] for row in rows], list(range(1, 129)))
            self.assertEqual(index["model_id"], self.model["model_id"])
            with self.assertRaises(FileExistsError):
                export_tree_images(self.model, directory)
            self.assertEqual(read_json(destination / "index.json"), index)

    def test_actual_images_preserve_split_names_thresholds_leaf_values_and_branch_polarity(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            for algorithm, child in self.model["models"].items():
                label = child["labels"][0]
                tree = child["classifiers"][label]["trees"][0]
                render_tree(tree, child["feature_names"], path / "tree.png", path / "tree.svg", title="Test <tree>",
                            boosting=algorithm == "gradient_boosting")
                with Image.open(path / "tree.png") as im:
                    im.verify()
                root = ET.parse(path / "tree.svg").getroot()
                captions = [node.text for node in root.iter("{http://www.w3.org/2000/svg}text")]
                text = "\n".join(captions)
                for node in range(len(tree["left"])):
                    self.assertIn(f"Node {node}", captions)
                    if tree["left"][node] != -1:
                        self.assertIn(f"<= {tree['threshold'][node]:.7g}", captions)
                    else:
                        value = tree["values"][node] if algorithm == "gradient_boosting" else tree["positive"][node][0]
                        self.assertIn(f"{'Raw contribution' if algorithm == 'gradient_boosting' else 'P(activity)'}: {value:.7g}", captions)
                self.assertIn("True", captions)
                self.assertIn("False", captions)
                self.assertIn("Test <tree>", text)

    def test_activity_folder_names_cannot_escape_destination_or_collide_after_sanitizing(self):
        model = deepcopy(self.model)
        old_labels = list(model["labels"])
        new_labels = ["../../Cooking / relax", "..\\..\\Cooking \\ relax"]
        model["labels"] = new_labels
        # Source input diagnostics are keyed by activity and validated against
        # the labels, so rename them consistently with the classifiers.
        renamed = dict(zip(old_labels, new_labels))
        diagnostics = model["input_diagnostics"]
        diagnostics["activities"] = {renamed[old]: value for old, value in diagnostics["activities"].items()}
        for warning in diagnostics["warnings"]:
            warning["activity"] = renamed[warning["activity"]]
        for child in model["models"].values():
            if "input_diagnostics" in child:
                child["input_diagnostics"] = deepcopy(diagnostics)
            child["labels"] = new_labels
            child["classifiers"] = {new: child["classifiers"][old] for old, new in zip(old_labels, new_labels)}
            for detector in child["classifiers"].values():
                detector["trees"] = detector["trees"][:1]
        with tempfile.TemporaryDirectory() as directory:
            destination = export_tree_images(model, directory)
            rows = read_json(destination / "index.json")["trees"]
            self.assertEqual(len({row["png"] for row in rows}), 4)
            for row in rows:
                self.assertTrue((destination / row["png"]).resolve().is_relative_to(destination.resolve()))
                self.assertTrue((destination / row["png"]).is_file())
                self.assertTrue((destination / row["svg"]).is_file())

    def test_cancel_and_render_failure_leave_no_partial_destination_and_never_mutate_model(self):
        original = deepcopy(self.model)
        event = threading.Event()
        with tempfile.TemporaryDirectory() as directory:
            with patch("har.tree_export.render_tree") as render:
                def progress(done, _total):
                    if done == 3:
                        event.set()
                with self.assertRaises(TreeExportCancelled):
                    export_tree_images(self.model, directory, cancelled=event, progress=progress)
                self.assertEqual(render.call_count, 3)
            self.assertEqual(list(Path(directory).iterdir()), [])
            with patch("har.tree_export.render_tree", side_effect=OSError("disk full")), self.assertRaises(OSError):
                export_tree_images(self.model, directory)
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertEqual(self.model, original)


if __name__ == "__main__":
    unittest.main()
