"""Project resources must not depend on the directory the simulator is launched from."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import sensor
import sim
from app.io import scenario
from app.save_paths import BASE_DIR
from app.ui import bindings

PROJECT_DIR = Path(__file__).resolve().parents[1]


class LaunchDirectoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        previous = os.getcwd()
        os.chdir(temporary.name)
        self.addCleanup(os.chdir, previous)
        self.launch_dir = Path(temporary.name)

    def test_manual_avatar_image_loads_from_another_launch_directory(self):
        self.assertFalse((self.launch_dir / "images" / "omino.png").exists())
        with patch.object(sim.ImageTk, "PhotoImage", side_effect=lambda image: image) as photo:
            image = sim.initialize_avatar_image()
        photo.assert_called_once()
        self.assertEqual(image.size, (20, 27))
        self.assertEqual(sim.AVATAR_IMAGE_PATH, PROJECT_DIR / "images" / "omino.png")

    def test_binding_ui_reads_and_writes_the_sensor_map_used_by_sensors(self):
        self.assertEqual(Path(sensor.SENSOR_MAP_PATH), PROJECT_DIR / "sensor_map.json")
        stored = self.launch_dir / "project" / "sensor_map.json"
        stored.parent.mkdir()
        mapping = {"sm_oven": {"ip": "device.local"}}
        # Patch the shared default instead of touching the user's real sensor_map.json.
        with patch.object(bindings._save_sensor_map_json, "__defaults__", (str(stored),)), \
                patch.object(bindings._load_sensor_map_json, "__defaults__", (str(stored),)), \
                patch.object(bindings.messagebox, "showinfo"):
            bindings._save_sensor_map_json(mapping)
            self.assertEqual(bindings._load_sensor_map_json(), mapping)
        self.assertEqual(json.loads(stored.read_text(encoding="utf-8")), mapping)
        self.assertFalse((self.launch_dir / "sensor_map.json").exists())
        for function in (bindings._load_sensor_map_json, bindings._save_sensor_map_json):
            self.assertEqual(function.__defaults__, (sensor.SENSOR_MAP_PATH,))

    def test_load_default_scenario_uses_the_project_saved_csv(self):
        (self.launch_dir / "saved.csv").write_text("Positions\n", encoding="utf-8")
        with patch.object(scenario, "load_scenario_from_path", return_value=True) as load:
            scenario.load_scenario_from_file(Mock(), Mock())
        path = load.call_args.args[2]
        self.assertEqual(Path(path), BASE_DIR / "saved.csv")
        self.assertEqual(Path(path), PROJECT_DIR / "saved.csv")


if __name__ == "__main__":
    unittest.main()
