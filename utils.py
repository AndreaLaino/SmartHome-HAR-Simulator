import math
from typing import Optional
from PIL import Image, ImageDraw, ImageTk

from consumption_profiles import consumption_profiles, get_device_consumption
from lighting import LIGHT_TYPES
from label_layout import create_map_label, layout_map_labels
from canvas_zoom import to_canvas, to_canvas_length
from models import is_fixture

PIR_MAX_DISTANCE = 230
PIR_FOV_ANGLE = 60
PIR_FOV_TAG = "fov"
PIR_FOV_FILL = (255, 231, 163)
PIR_FOV_OUTLINE = (210, 139, 0)


def _temperature_color(sensor_name: str, changing: bool = False) -> str:
    """Color rules for Temperature sensors.

    - Red by default
    - Green only while changing
    """
    return "green" if changing else "red"


def _ray_segment_hit_fraction(
    origin_x: float,
    origin_y: float,
    ray_x: float,
    ray_y: float,
    segment,
) -> Optional[float]:
    """Return the nearest 0..1 position where a finite ray hits a segment."""
    try:
        segment_x1 = float(segment.x1)
        segment_y1 = float(segment.y1)
        segment_x2 = float(segment.x2)
        segment_y2 = float(segment.y2)
    except (AttributeError, TypeError, ValueError):
        return None

    ray_dx = ray_x - origin_x
    ray_dy = ray_y - origin_y
    segment_dx = segment_x2 - segment_x1
    segment_dy = segment_y2 - segment_y1
    offset_x = segment_x1 - origin_x
    offset_y = segment_y1 - origin_y
    denominator = ray_dx * segment_dy - ray_dy * segment_dx
    epsilon = 1e-9

    if abs(denominator) <= epsilon:
        # Parallel segments only intersect when they are collinear.
        if abs(offset_x * ray_dy - offset_y * ray_dx) > epsilon:
            return None
        ray_length_squared = ray_dx * ray_dx + ray_dy * ray_dy
        if ray_length_squared <= epsilon:
            return None
        fractions = sorted(
            (
                (offset_x * ray_dx + offset_y * ray_dy) / ray_length_squared,
                (
                    (segment_x2 - origin_x) * ray_dx
                    + (segment_y2 - origin_y) * ray_dy
                )
                / ray_length_squared,
            )
        )
        for fraction in fractions:
            if epsilon < fraction <= 1.0 + epsilon:
                return min(1.0, fraction)
        return None

    ray_fraction = (
        offset_x * segment_dy - offset_y * segment_dx
    ) / denominator
    segment_fraction = (
        offset_x * ray_dy - offset_y * ray_dx
    ) / denominator
    if epsilon < ray_fraction <= 1.0 + epsilon and -epsilon <= segment_fraction <= 1.0 + epsilon:
        return min(1.0, ray_fraction)
    return None


def _clipped_pir_ray(sensor, angle_degrees: float, walls, doors) -> tuple[float, float]:
    direction = math.radians(angle_degrees)
    ray_x = float(sensor.x) + PIR_MAX_DISTANCE * math.cos(direction)
    ray_y = float(sensor.y) + PIR_MAX_DISTANCE * math.sin(direction)
    nearest_fraction = 1.0

    obstacles = list(walls or [])
    obstacles.extend(
        door
        for door in (doors or [])
        if getattr(door, "is_closed", lambda: False)()
    )
    for obstacle in obstacles:
        hit_fraction = _ray_segment_hit_fraction(
            float(sensor.x),
            float(sensor.y),
            ray_x,
            ray_y,
            obstacle,
        )
        if hit_fraction is not None:
            nearest_fraction = min(nearest_fraction, hit_fraction)

    return (
        float(sensor.x) + (ray_x - float(sensor.x)) * nearest_fraction,
        float(sensor.y) + (ray_y - float(sensor.y)) * nearest_fraction,
    )


def _pir_fov_image(points):
    """Rasterize the clipped polygon with a transparent background."""
    coordinates = list(zip(points[::2], points[1::2]))
    left = math.floor(min(x for x, _ in coordinates)) - 1
    top = math.floor(min(y for _, y in coordinates)) - 1
    right = math.ceil(max(x for x, _ in coordinates)) + 1
    bottom = math.ceil(max(y for _, y in coordinates)) + 1
    image = Image.new("RGBA", (right - left + 1, bottom - top + 1))
    ImageDraw.Draw(image).polygon(
        [(x - left, y - top) for x, y in coordinates],
        fill=(*PIR_FOV_FILL, 255), outline=(*PIR_FOV_OUTLINE, 255),
    )
    return (left, top), image


def _pir_fov_with_transparency(image, transparency):
    opacity = 1.0 - max(0, min(100, int(transparency))) / 100.0
    rendered = image.copy()
    rendered.putalpha(image.getchannel("A").point(lambda alpha: round(alpha * opacity)))
    return rendered


def draw_pir_fov(canvas, sensor, walls=(), doors=()) -> None:
    """Draw one PIR field of view, clipped by walls and closed doors."""
    if str(getattr(sensor, "type", "")).upper() != "PIR":
        return
    if getattr(sensor, "direction", None) is None:
        return

    center_x, center_y = to_canvas(canvas, sensor.x, sensor.y)
    start_angle = float(sensor.direction) - PIR_FOV_ANGLE / 2
    points = [center_x, center_y]
    for step in range(PIR_FOV_ANGLE + 1):
        ray_x, ray_y = _clipped_pir_ray(
            sensor,
            start_angle + step,
            walls,
            doors,
        )
        points.extend(to_canvas(canvas, ray_x, ray_y))

    transparency = getattr(canvas, "_pir_fov_transparency", 50)
    position, image = _pir_fov_image(points)
    photo = ImageTk.PhotoImage(_pir_fov_with_transparency(image, transparency), master=canvas)
    item = canvas.create_image(
        *position, anchor="nw", image=photo,
        tags=(PIR_FOV_TAG, f"{sensor.name}_fov"),
    )
    if not hasattr(canvas, "_pir_fov_images"):
        canvas._pir_fov_images = {}
    # Keep Tk images alive and reuse the clipped geometry while the slider moves.
    canvas._pir_fov_images[item] = (image, photo)
    # Keep the field visible above the grid, but behind walls and map markers.
    canvas.tag_raise(PIR_FOV_TAG, "background_grid")


def set_pir_fov_sources(canvas, sensors, walls=(), doors=()) -> None:
    """Store the live scenario collections used by the PIR overlay."""
    canvas._pir_fov_sensors = sensors
    canvas._pir_fov_walls = walls
    canvas._pir_fov_doors = doors


def refresh_pir_fov(canvas) -> None:
    """Redraw PIR overlays after sensors, walls, or doors change."""
    canvas.delete(PIR_FOV_TAG)
    canvas._pir_fov_images = {}
    if getattr(canvas, "_show_pir_fov", False):
        sensors = getattr(canvas, "_pir_fov_sensors", ())
        walls = getattr(canvas, "_pir_fov_walls", ())
        doors = getattr(canvas, "_pir_fov_doors", ())
        for sensor in sensors:
            draw_pir_fov(canvas, sensor, walls, doors)
    raise_overlay_labels(canvas)


def set_pir_fov_transparency(canvas, transparency: int) -> int:
    """Set an exact 0..100 transparency percentage on existing overlays."""
    try:
        requested = int(transparency)
    except (TypeError, ValueError):
        requested = 50
    selected = max(0, min(100, requested))
    canvas._pir_fov_transparency = selected
    images = getattr(canvas, "_pir_fov_images", {})
    for item, (image, _previous_photo) in images.items():
        # Replace the displayed Tk image so native renderers invalidate their
        # cached alpha, including transitions to and from complete transparency.
        photo = ImageTk.PhotoImage(_pir_fov_with_transparency(image, selected), master=canvas)
        canvas.itemconfig(item, image=photo)
        images[item] = (image, photo)
    # Alpha zero is fully invisible while preserving bounds for stable zoom/scroll.
    return selected


def set_pir_fov_visibility(
    canvas,
    sensors,
    visible: bool,
    walls=(),
    doors=(),
) -> None:
    """Show or hide all wall-clipped PIR overlays on a canvas."""
    set_pir_fov_sources(canvas, sensors, walls, doors)
    canvas._show_pir_fov = bool(visible)
    refresh_pir_fov(canvas)


def sensor_visibility(canvas, sensor_type):
    key = "_pir_visibility" if str(sensor_type).upper() == "PIR" else "_sensor_visibility"
    return getattr(canvas, key, "full")


def set_sensor_visibility(canvas, mode, *, pir=False):
    """Change map graphics only; sensor models and measurements remain active."""
    if mode not in ("full", "markers", "hidden"):
        raise ValueError("Unknown sensor visibility mode.")
    setattr(canvas, "_pir_visibility" if pir else "_sensor_visibility", mode)
    group = "pir_sensor" if pir else "other_sensor"
    canvas.itemconfig(group, state="hidden" if mode == "hidden" else "normal")
    canvas.itemconfig(f"{group}_label", state="normal" if mode == "full" else "hidden")
    refresh_pir_fov(canvas)


def draw_sensor(canvas, sensor):
    name, x, y, type_s, min_val, state = sensor.name, sensor.x, sensor.y, sensor.type, sensor.min_val, sensor.state

    # Default coloring:
    #   - Temperature sensors: red by default; green only when changing
    #   - Other sensors: keep legacy behavior (green if above min)
    if type_s == "Temperature":
        # At draw time we don't know if it's "changing" yet -> show red (or cyan if real)
        color = _temperature_color(name, changing=False)
    else:
        color = "green" if float(state) > float(min_val) else "red"
    rect_tag = f'{name}_rect_sensor'
    text_tag = f'{name}_text_sensor'
    group = "pir_sensor" if str(type_s).upper() == "PIR" else "other_sensor"
    mode = sensor_visibility(canvas, type_s)
    canvas_x, canvas_y = to_canvas(canvas, x, y)
    radius = to_canvas_length(canvas, 5)
    marker_id = canvas.create_rectangle(
        canvas_x - radius,
        canvas_y - radius,
        canvas_x + radius,
        canvas_y + radius,
        fill=color,
        tags=('sensor', group, rect_tag),
        state="hidden" if mode == "hidden" else "normal",
    )
    create_map_label(
        canvas,
        x,
        y,
        text=name,
        fill=color,
        tags=('sensor', 'sensor_label', group, f'{group}_label', text_tag),
        kind="sensor",
        font=("Helvetica", 9),
        hover_target=marker_id,
    )
    canvas.itemconfig(text_tag, state="normal" if mode == "full" else "hidden")
    raise_overlay_labels(canvas)


def raise_overlay_labels(canvas):
    if canvas is None:
        return
    canvas.tag_raise('sensor_label')
    canvas.tag_raise('device_label')
    layout_map_labels(canvas)

def calculate_distance(x1, y1, x2, y2):
    return math.sqrt((x2 - x1) ** 2 + (y2 - y1) ** 2)


def get_nearby_device_states(sensor, devices, walls, doors, max_distance=100):
    x1, y1 = sensor.x, sensor.y
    
    nearby_device_states = []
    for device in devices:
        dx, dy, state = device.x, device.y, device.state
        
        if calculate_distance(x1, y1, dx, dy) <= max_distance:
            if not is_path_blocked_by_walls(x1, y1, dx, dy, walls, doors):
                nearby_device_states.append(state)
    return nearby_device_states

def is_within_fov(sensor, x, y, max_distance, fov_angle):
    sx, sy, direction = sensor.x, sensor.y, sensor.direction
    
    dx, dy = x - sx, y - sy
    distance = math.hypot(dx, dy)
    if distance > max_distance:
        return False
    angle = math.degrees(math.atan2(dy, dx)) % 360
    if direction is not None:
        direction %= 360
        relative_angle = (angle - direction) % 360
        if relative_angle > 180:
            relative_angle -= 360
        return abs(relative_angle) <= fov_angle / 2
    return False

def find_closest_sensor_without_intersection(point, sensors, walls_coordinates):
    x1, y1 = point
    
    def sensor_distance(s):
        return calculate_distance(x1, y1, s.x, s.y)
    
    sensors_sorted = sorted(sensors, key=sensor_distance)
    for sensor in sensors_sorted:
        x2, y2 = sensor.x, sensor.y
        
        intersects = False
        for wall in walls_coordinates:
            if intersect(x1, y1, x2, y2, wall.x1, wall.y1, wall.x2, wall.y2):
                intersects = True
                break
        if not intersects:
            return sensor
    return None

def find_closest_sensor_within_fov(point, sensors, walls_coordinates, doors, max_distance, fov_angle):
    x, y = point
    visible_sensors = [s for s in sensors if is_within_fov(s, x, y, max_distance, fov_angle)]
    
    def sensor_distance(s):
        return calculate_distance(x, y, s.x, s.y)
    
    visible_sensors.sort(key=sensor_distance)
    for sensor in visible_sensors:
        sx, sy = sensor.x, sensor.y
        
        if not is_path_blocked_by_walls(sx, sy, x, y, walls_coordinates, doors):
            return sensor
    return None

def is_path_blocked_by_walls(x1, y1, x2, y2, walls_coordinates, doors):
    for wall in walls_coordinates:
        if intersect(x1, y1, x2, y2, wall.x1, wall.y1, wall.x2, wall.y2):
            return True
    for door in doors:
        if door.is_closed() and intersect(x1, y1, x2, y2, door.x1, door.y1, door.x2, door.y2):
            return True
    return False

def on_segment(x1, y1, x2, y2, x, y):
    return min(x1, x2) <= x <= max(x1, x2) and min(y1, y2) <= y <= max(y1, y2)

def orientation(x1, y1, x2, y2, x3, y3):
    val = (y2 - y1) * (x3 - x2) - (x2 - x1) * (y3 - y2)
    if val == 0:
        return 0
    return 1 if val > 0 else 2

def intersect(x1, y1, x2, y2, x3, y3, x4, y4):
    o1 = orientation(x1, y1, x2, y2, x3, y3)
    o2 = orientation(x1, y1, x2, y2, x4, y4)
    o3 = orientation(x3, y3, x4, y4, x1, y1)
    o4 = orientation(x3, y3, x4, y4, x2, y2)
    if o1 != o2 and o3 != o4:
        return True
    if o1 == 0 and on_segment(x1, y1, x2, y2, x3, y3):
        return True
    if o2 == 0 and on_segment(x1, y1, x2, y2, x4, y4):
        return True
    if o3 == 0 and on_segment(x3, y3, x4, y4, x1, y1):
        return True
    if o4 == 0 and on_segment(x3, y3, x4, y4, x2, y2):
        return True
    return False

def find_switch_sensors_by_doors(doors, sensors):
    """Unlinked Switches near a map door follow it; a Switch linked to an object never does."""
    results = []
    for door in doors:
        x1, y1, x2, y2, state_p = door.x1, door.y1, door.x2, door.y2, door.state
        
        center_x = (x1 + x2) / 2
        center_y = (y1 + y2) / 2
        associated_sensors = []
        for sensor in sensors:
            is_switch = sensor.type == "Switch" and not getattr(sensor, "associated_device", None)
            x, y = sensor.x, sensor.y
            
            if is_switch and calculate_distance(center_x, center_y, x, y) < 50:
                associated_sensors.append(sensor)
        
        if associated_sensors:
            results.append((door, associated_sensors, state_p))
    return results

def update_sensor_color(canvas, name, state, min_val):
    if canvas is None:
        return
    # Legacy rule for most sensors.
    color = "green" if float(state) > float(min_val) else "red"
    rect_tag = f'{name}_rect_sensor'
    text_tag = f'{name}_text_sensor'
    canvas.itemconfig(rect_tag, fill=color)
    canvas.itemconfig(text_tag, fill=color)


def update_temperature_sensor_color(canvas, name: str, *, changing: bool) -> None:
    """Explicit Temperature sensor color update.

    - Red by default
    - Green only while changing
    """
    if canvas is None:
        return
    color = _temperature_color(name, changing=changing)
    rect_tag = f'{name}_rect_sensor'
    text_tag = f'{name}_text_sensor'
    canvas.itemconfig(rect_tag, fill=color)
    canvas.itemconfig(text_tag, fill=color)

def update_devices_consumption(canvas, devices, delta_seconds, timer_app_instance=None, active_cycles_store=None):
    if timer_app_instance is None:
        print("Timer not provided to update_devices_consumption.")
        return

    from datetime import datetime

    if not isinstance(active_cycles_store, dict):
        active_cycles_store = {}

    # Rebuild simulated datetime
    simulated_time_str = timer_app_instance.get_simulated_time()
    current_date_str = timer_app_instance.current_date
    current_datetime = datetime.strptime(f"{current_date_str} {simulated_time_str}", "%Y-%m-%d %H:%M")

    for i in range(len(devices)):
        device = devices[i]
        if is_fixture(device):
            active_cycles_store.pop(device.name, None)
            continue
        name, dx, dy, type, power, state, min_c, max_c, current_cons, cons_dir = (
            device.name,
            device.x,
            device.y,
            device.type,
            device.power,
            device.state,
            device.min_consumption,
            device.max_consumption,
            device.current_consumption,
            device.consumption_direction,
        )

        if type in LIGHT_TYPES:
            device.current_consumption = float(power) if state == 1 else 0.0
            continue

        if state == 1:
            if name in active_cycles_store:
                cycle_entry = active_cycles_store[name]
                if isinstance(cycle_entry, dict):
                    start_time = cycle_entry.get("start_time")
                    cycle_type = cycle_entry.get("cycle_type")
                    llm_meta = cycle_entry.get("llm")
                else:
                    start_time, cycle_type = cycle_entry
                    llm_meta = None
                if start_time is None or cycle_type is None:
                    continue
                elapsed_min = (current_datetime - start_time).total_seconds() / 60.0
                profile_duration = max(consumption_profiles[cycle_type]["profile"].keys())
                if isinstance(llm_meta, dict):
                    try:
                        llm_duration = float(llm_meta.get("duration_minutes"))
                        if llm_duration > 0:
                            profile_duration = llm_duration
                    except Exception:
                        pass

                # At end of profile: for non-continuous devices, turn OFF and close cycle.
                # Manually controlled devices remain on past the profile endpoint.
                if elapsed_min >= profile_duration:
                    if cycle_type not in ["Fridge", "Computer", "Laptop", "Oven", "Microwave", "TV", "PlayStation"]:
                        # Turn off the device and close the cycle
                        device.state = 0
                        device.current_consumption = 0
                        device.consumption_direction = 0
                        try:
                            del active_cycles_store[name]
                        except KeyError:
                            pass
                        if canvas is not None:
                            canvas.itemconfig(name, fill="red")
                        continue
                    else:
                        elapsed_min = elapsed_min % profile_duration  # continuous cycle

                # Calculate consumption
                current_consumption = get_device_consumption(
                    name, cycle_type, current_datetime, active_cycles_store, state
                )
                device.current_consumption = current_consumption
            else:
                # Device turned on but without active cycle: use profile of its type
                current_consumption = get_device_consumption(
                    name, type, current_datetime, active_cycles_store, state
                )
                device.current_consumption = current_consumption
        else:
            # if OFF, consumption is zero
            device.current_consumption = 0
