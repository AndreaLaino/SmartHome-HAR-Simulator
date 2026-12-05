"""Isolated virtual temperature using the simulator's existing heat dynamics."""

from copy import deepcopy
import math

from models import Device, is_fixture
from har.catalogue import categories_for, default_catalogue


THERMAL_SCHEMA_VERSION = 2


class ThermalSimulation:
    """Advance configured ambient temperatures with current device On states.

    Call before updating devices at a scheduled transition. Interactive switches
    change devices after advancing to their switch instant. Sensor copies and
    thermal state belong only to this experiment; live temperature caches and
    real CSV sources are never read or changed.
    """

    def __init__(self, sensors, devices, *, catalogue=None):
        self.sensors = deepcopy([sensor for sensor in sensors if sensor.type == "Temperature"])
        catalogue = catalogue or default_catalogue()
        self.devices = devices
        self.state = {}
        self.time_seconds = 0.0
        self.baselines = {}
        for sensor in self.sensors:
            for category in categories_for(sensor, "sensor", catalogue):
                definition = catalogue["sensor_categories"][category]
                if (definition["measurement"] == "temperature"
                        and definition["unit"].strip().casefold() not in {"°c", "c", "celsius", "degc"}):
                    raise ValueError("Simulated temperatures use Celsius. Configure temperature sensor categories in °C.")
            try:
                baseline = float(sensor.state)
                if not math.isfinite(baseline):
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                baseline = 20.0
            bounds = []
            for attribute, fallback in (("min_val", 0.0), ("max_val", 50.0)):
                try:
                    value = float(getattr(sensor, attribute, None))
                    if not math.isfinite(value):
                        raise ValueError
                except (TypeError, ValueError, OverflowError):
                    value = fallback
                bounds.append(value)
            lower, upper = sorted(bounds)
            sensor.min_val, sensor.max_val = lower, upper
            sensor.state = max(lower, min(upper, baseline))
            self.baselines[sensor.name] = sensor.state

    def _active_devices(self):
        result = []
        for device in self.devices:
            if is_fixture(device):
                continue
            if isinstance(device, Device):
                result.append(device)
            else:
                result.append(Device(device["name"], device.get("x", 0), device.get("y", 0),
                    device["type"], device.get("power") or 0, device.get("state", 0),
                    device.get("min_consumption") or 0, device.get("max_consumption") or 0))
        return result

    def advance(self, seconds):
        if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                or not math.isfinite(seconds) or seconds < self.time_seconds):
            raise ValueError("Temperature simulation time must be finite, nonnegative and chronological.")
        if not self.sensors:
            self.time_seconds = float(seconds)
            return {}
        from sensor import compute_temperature

        elapsed_seconds = float(seconds) - self.time_seconds
        if elapsed_seconds > 0:
            devices = self._active_devices()
            for sensor in self.sensors:
                sensor.state = compute_temperature(sensor, 0, elapsed_seconds / 60.0, active_devices=devices,
                                                   runtime_state=self.state, allow_replay=False)
        self.time_seconds = float(seconds)
        return {sensor.name: sensor.state for sensor in self.sensors}
