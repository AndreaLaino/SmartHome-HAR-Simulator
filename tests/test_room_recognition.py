import unittest

from har.features import _room_type
from models import Device, Door, Fixture, Point, Sensor, Wall
from room_recognition import find_room_polygons, point_in_polygon, recognize_rooms


class RoomGeometryTests(unittest.TestCase):
    def test_two_adjacent_rooms_are_detected(self):
        walls = [
            Wall(0, 0, 20, 0),
            Wall(20, 0, 20, 10),
            Wall(20, 10, 0, 10),
            Wall(0, 10, 0, 0),
            Wall(10, 0, 10, 10),
        ]

        polygons = find_room_polygons(walls, [])

        self.assertEqual(len(polygons), 2)
        self.assertTrue(any(point_in_polygon(5, 5, polygon) for polygon in polygons))
        self.assertTrue(any(point_in_polygon(15, 5, polygon) for polygon in polygons))

    def test_door_closes_boundary_with_one_pixel_tolerance(self):
        walls = [
            Wall(0, 0, 10, 0),
            Wall(10, 0, 10, 4),
            Wall(10, 6, 10, 10),
            Wall(10, 10, 0, 10),
            Wall(0, 10, 0, 0),
        ]
        doors = [Door(11, 4, 11, 6)]

        self.assertEqual(len(find_room_polygons(walls, doors)), 1)


class RoomClassificationTests(unittest.TestCase):
    def setUp(self):
        self.walls = [
            Wall(0, 0, 20, 0),
            Wall(20, 0, 20, 10),
            Wall(20, 10, 0, 10),
            Wall(0, 10, 0, 0),
            Wall(10, 0, 10, 10),
        ]

    def test_devices_and_context_classify_rooms(self):
        sensors = [
            Sensor("pir_office", 5, 5, "PIR", 0, 1, 1, 0),
            Sensor("pir_kitchen", 15, 5, "PIR", 0, 1, 1, 0),
        ]
        devices = [
            Device("pc", 5, 5, "Computer", 200, 0, 100, 200),
            Device("oven", 15, 5, "Oven", 1000, 0, 500, 1000),
        ]
        rooms = recognize_rooms(self.walls, [], sensors, devices, [])

        self.assertEqual({room.room_type for room in rooms}, {"Office", "Kitchen"})

    def test_manual_override_replaces_automatic_label(self):
        devices = [Device("pc", 5, 5, "Computer", 200, 0, 100, 200)]
        rooms = recognize_rooms(self.walls, [], [], devices, [])
        office = next(room for room in rooms if room.inferred_type == "Office")

        overridden = recognize_rooms(
            self.walls,
            [],
            [],
            devices,
            [],
            overrides={office.room_id: "Bedroom"},
        )
        changed = next(room for room in overridden if room.room_id == office.room_id)

        self.assertEqual(changed.inferred_type, "Office")
        self.assertEqual(changed.room_type, "Bedroom")
        self.assertEqual(changed.manual_type, "Bedroom")

    def test_multiple_workstations_outweigh_single_bedroom_clue(self):
        devices = [
            Device("pc1", 2, 2, "Computer", 200, 0, 100, 200),
            Device("pc2", 4, 2, "Computer", 200, 0, 100, 200),
            Device("pc3", 6, 2, "Computer", 200, 0, 100, 200),
        ]
        points = [
            Point("bed1", 2, 5),
            Point("desk", 4, 5),
            Point("chair", 6, 5),
            Point("wardrobe", 8, 5),
        ]

        rooms = recognize_rooms(self.walls, [], [], devices, points)
        mixed_room = next(room for room in rooms if room.device_names)

        self.assertEqual(mixed_room.inferred_type, "Office")
        self.assertGreater(mixed_room.confidence, 0.7)

    def test_two_computers_with_desk_outweigh_single_bed(self):
        devices = [
            Device("pc2", 2, 2, "Computer", 200, 0, 100, 200),
            Device("pc3", 4, 2, "Computer", 200, 0, 100, 200),
        ]
        points = [
            Point("bed1", 2, 5),
            Point("desk", 4, 5),
            Point("chair", 6, 5),
            Point("wardrobe", 8, 5),
        ]

        rooms = recognize_rooms(self.walls, [], [], devices, points)
        mixed_room = next(room for room in rooms if room.device_names)

        self.assertEqual(mixed_room.inferred_type, "Office")

    def test_device_type_normalization_is_not_name_format_dependent(self):
        devices = [Device("workstation", 5, 5, "computer", 200, 0, 100, 200)]

        rooms = recognize_rooms(self.walls, [], [], devices, [])

        self.assertIn("Office", {room.inferred_type for room in rooms})

    def room_types(self, sensors, objects, points=()):
        rooms = recognize_rooms(self.walls, [], sensors, objects, list(points))
        left = next(room for room in rooms if point_in_polygon(5, 5, room.polygon))
        right = next(room for room in rooms if point_in_polygon(15, 5, room.polygon))
        return left.inferred_type, right.inferred_type

    def test_bed_fixture_outweighs_a_computer_desk_and_its_weight_sensor(self):
        objects = [
            Fixture("letto", 3, 5, "Bed"),
            Device("pc", 5, 5, "Computer", 200, 0, 100, 200),
            Device("pc2", 6, 5, "Computer", 200, 0, 100, 200),
            Fixture("desk", 7, 5, "Chair"),
        ]
        sensors = [Sensor("weight_bed", 3, 5, "Weight", 0, 1, 1, 0), Sensor("pir", 4, 5, "PIR", 0, 1, 1, 0)]
        self.assertEqual(self.room_types(sensors, objects)[0], "Bedroom")
        # Three computers at a labelled desk still make an office despite a bed.
        objects.append(Device("pc3", 8, 5, "Computer", 200, 0, 100, 200))
        self.assertEqual(self.room_types(sensors, objects, [Point("desk", 8, 6)])[0], "Office")

    def test_laptop_is_workstation_evidence_like_a_desktop_computer(self):
        desk = [Point("desk", 5, 6)]
        desktop = [Device("pc", 5, 5, "Computer", 250, 0, 100, 250)]
        laptop = [Device("laptop", 5, 5, "Laptop", 65, 0, 15, 65)]
        self.assertEqual(self.room_types([], desktop, desk)[0], "Office")
        self.assertEqual(self.room_types([], laptop, desk)[0], "Office")
        # Swapping the desktop for a laptop keeps a bedroom a bedroom.
        bed = [Fixture("letto", 3, 5, "Bed")]
        self.assertEqual(self.room_types([], bed + desktop, desk)[0], "Bedroom")
        self.assertEqual(self.room_types([], bed + laptop, desk)[0], "Bedroom")

    def test_toilet_and_shower_outweigh_a_washing_machine(self):
        objects = [
            Device("washing_machine", 3, 5, "Washing_Machine", 500, 0, 100, 500),
            Fixture("water", 5, 5, "Toilet"),
            Fixture("shower", 7, 5, "Shower"),
            Device("laundry_only", 15, 5, "Washing Machine", 500, 0, 100, 500),
        ]
        # A Weight sensor on the toilet is not bedroom evidence.
        sensors = [Sensor("weight_water", 5, 5, "Weight", 0, 1, 1, 0)]
        self.assertEqual(self.room_types(sensors, objects), ("Bathroom", "Laundry"))

    def test_sofa_microwave_and_passive_fixtures_are_room_evidence(self):
        objects = [
            Fixture("divano", 3, 5, "Sofa"),
            Device("console", 5, 5, "PlayStation", 200, 0, 100, 200),
            Device("microwave", 15, 5, "Microwave", 1000, 0, 500, 1000),
        ]
        self.assertEqual(self.room_types([], objects), ("Living room", "Kitchen"))
        # Kitchen appliances keep an open-plan kitchen a kitchen with a sofa and TV.
        objects = [Device("microwave", 3, 5, "Microwave", 1000, 0, 500, 1000),
                   Device("dishwasher", 4, 5, "Dishwasher", 1800, 0, 100, 1800),
                   Device("tv", 5, 5, "TV", 100, 0, 50, 100), Fixture("sofa", 6, 5, "Sofa"),
                   Fixture("table", 7, 5, "Chair")]
        self.assertEqual(self.room_types([], objects)[0], "Kitchen")

    def test_room_with_only_presence_sensors_is_a_hall(self):
        sensors = [Sensor("main_door", 5, 5, "PIR", 0, 1, 1, 0), Sensor("pir_kitchen", 15, 5, "PIR", 0, 1, 1, 0)]
        objects = [Device("oven", 15, 5, "Oven", 1000, 0, 500, 1000)]
        rooms = recognize_rooms(self.walls, [], sensors, objects, [])
        hall = next(room for room in rooms if point_in_polygon(5, 5, room.polygon))
        self.assertEqual((hall.inferred_type, hall.confidence), ("Hall", 0.67))
        self.assertEqual(self.room_types(sensors, objects)[1], "Kitchen")
        self.assertEqual(self.room_types([], objects)[0], "Unknown")
        self.assertEqual(_room_type("Hall"), "hallway")
        self.assertEqual(_room_type("Living room"), "livingroom")


if __name__ == "__main__":
    unittest.main()
