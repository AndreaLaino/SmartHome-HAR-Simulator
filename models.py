"""Models for the Home Simulator."""

from typing import Optional, List
from dataclasses import dataclass, field


FIXTURE_TYPES = ("Bed", "Sofa", "Chair", "Shower", "Sink", "Toilet", "Front Door")


def is_fixture(obj) -> bool:
    """Also recognize passive objects saved by older versions as devices."""
    if isinstance(obj, dict):
        return obj.get("object_kind") == "fixture" or obj.get("type") in FIXTURE_TYPES
    return isinstance(obj, Fixture) or getattr(obj, "type", None) in FIXTURE_TYPES


@dataclass
class Fixture:
    """Furniture, sanitary fixture or entrance door, with no electrical measurements."""
    name: str
    x: int
    y: int
    type: str
    state: int = 0  # Occupied/in use according to an associated load sensor.
    categories: Optional[List[str]] = None


@dataclass
class Point:
    """Represents a reference point on the map."""
    name: str
    x: int
    y: int


@dataclass
class Sensor:
    """Represents a sensor in the simulation."""
    name: str
    x: int
    y: int
    type: str  # "PIR", "Temperature", "Switch", "Smart Meter", "Weight"
    min_val: float
    max_val: float
    step: float
    state: float
    direction: Optional[int] = None  # for PIR/directional sensors
    consumption: Optional[float] = None  # for Smart Meter
    associated_device: Optional[str] = None  # object linked to this sensor (a linked Switch ignores map doors)
    integrated: bool = False  # Runtime meter owned by a smart light
    categories: Optional[List[str]] = None  # None: shared type defaults; []: deliberately unclassified


@dataclass
class LightSwitch:
    """A separately positioned switch belonging to a light."""
    name: str
    x: int
    y: int
    associated_device: str


@dataclass
class Device:
    """Represents a device in the simulation."""
    name: str
    x: int
    y: int
    type: str  # Appliance type, "Normal Light", or "Smart Light"; legacy "Lighting" supported
    power: float  # Watt
    state: int  # 0 = OFF, 1 = ON
    min_consumption: float
    max_consumption: float
    current_consumption: float = 0.0
    consumption_direction: int = 1  # 1 = increasing, -1 = decreasing
    light_control: str = "manual"  # "manual" or "automatic", independent of metering
    light_switches: Optional[List[LightSwitch]] = None  # None initializes a legacy/default switch
    categories: Optional[List[str]] = None  # Categories describe the object, never its activity
    _integrated_smartmeter: Optional[Sensor] = field(default=None, init=False, repr=False, compare=False)

    def is_on(self) -> bool:
        """Check if device is ON."""
        return self.state == 1

    def toggle(self):
        """Toggle device state."""
        self.state = 1 - self.state


@dataclass
class Door:
    """Represents a door between two points."""
    x1: int
    y1: int
    x2: int
    y2: int
    state: str = "open"  # "open" or "close"

    def is_closed(self) -> bool:
        """Check if door is closed."""
        return self.state == "close"

    def is_open(self) -> bool:
        """Check if door is open."""
        return self.state == "open"


@dataclass
class Wall:
    """Represents a wall between two points."""
    x1: int
    y1: int
    x2: int
    y2: int
    doors: List[Door] = field(default_factory=list)

    def add_door(self, door: Door):
        """Add a door to this wall."""
        self.doors.append(door)


@dataclass
class Room:
    """A closed area inferred from walls and doors."""
    room_id: str
    polygon: List[tuple[float, float]]
    inferred_type: str = "Unknown"
    manual_type: Optional[str] = None
    confidence: float = 0.0
    sensor_names: List[str] = field(default_factory=list)
    device_names: List[str] = field(default_factory=list)
    point_names: List[str] = field(default_factory=list)
    smartmeter_names: List[str] = field(default_factory=list)
    total_power_w: float = 0.0

    @property
    def room_type(self) -> str:
        return self.manual_type or self.inferred_type

    @property
    def centroid(self) -> tuple[float, float]:
        if not self.polygon:
            return (0.0, 0.0)
        return (
            sum(x for x, _ in self.polygon) / len(self.polygon),
            sum(y for _, y in self.polygon) / len(self.polygon),
        )
