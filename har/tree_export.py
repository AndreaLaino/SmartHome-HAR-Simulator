"""Render every saved HAR tree without refitting or requiring Graphviz."""

import hashlib
import math
import os
from pathlib import Path
import re
import tempfile
import textwrap
from xml.sax.saxutils import escape

from har.inspection import fingerprint
from har.learning import validate_model
from har.storage import atomic_json, safe_identifier


class TreeExportCancelled(Exception):
    pass


def _slug(value):
    return re.sub(r"[^A-Za-z0-9_-]+", "_", value).strip("_")[:28] or "model"


def _layout(tree, feature_names, *, output, boosting):
    positions, captions = {}, {}
    leaves, maximum_depth = 0, 0

    def visit(node, depth):
        nonlocal leaves, maximum_depth
        maximum_depth = max(maximum_depth, depth)
        leaf = tree["left"][node] == -1
        if leaf:
            x = leaves
            leaves += 1
        else:
            left = visit(tree["left"][node], depth + 1)
            right = visit(tree["right"][node], depth + 1)
            x = (left + right) / 2
        positions[node] = (x, depth)
        value = (tree["values"][node] if boosting else tree["positive"][node][output])
        caption = [f"Node {node}"]
        if not leaf:
            caption += textwrap.wrap(feature_names[tree["feature"][node]], 30)
            caption += [f"<= {tree['threshold'][node]:.7g}"]
        caption += [f"{'Raw contribution' if boosting else 'P(activity)'}: {value:.7g}"]
        captions[node] = caption
        return x

    visit(0, 0)
    box_height = max(len(lines) for lines in captions.values()) * 18 + 20
    row_height = box_height + 62
    return ({node: (140 + x * 260, 120 + depth * row_height) for node, (x, depth) in positions.items()},
            captions, max(600, leaves * 260 + 20), 160 + maximum_depth * row_height + box_height, box_height)


def render_tree(tree, feature_names, png_path, svg_path, *, title, output=0, boosting=False):
    """PNG overview plus an untruncated SVG, readable even for very large trees."""
    from PIL import Image, ImageDraw, ImageFont
    from matplotlib import get_data_path

    positions, captions, width, height, box_height = _layout(tree, feature_names, output=output, boosting=boosting)
    title_lines = textwrap.wrap(title, max(55, min(120, width // 9)))
    header_extra = max(0, 32 + len(title_lines) * 18 - 120)
    if header_extra:
        positions = {node: (x, y + header_extra) for node, (x, y) in positions.items()}
        height += header_extra
    scale = min(1.0, 16000 / width, 12000 / height, math.sqrt(24_000_000 / (width * height)))
    canvas = Image.new("RGB", (math.ceil(width * scale), math.ceil(height * scale)), "white")
    draw = ImageDraw.Draw(canvas)
    font_path = str(Path(get_data_path()) / "fonts" / "ttf" / "DejaVuSansMono.ttf")
    font = ImageFont.truetype(font_path, max(1, round(12 * scale)))
    svg = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
           f'viewBox="0 0 {width} {height}">', '<rect width="100%" height="100%" fill="white"/>']

    def line(x1, y1, x2, y2):
        svg.append(f'<path d="M{x1},{y1} L{x2},{y2}" stroke="#667085" fill="none"/>')
        draw.line((x1 * scale, y1 * scale, x2 * scale, y2 * scale), fill="#667085", width=max(1, round(scale)))

    def text(x, y, value, center=False):
        anchor = "middle" if center else "start"
        svg.append(f'<text x="{x}" y="{y}" text-anchor="{anchor}" font-family="DejaVu Sans Mono,monospace" '
                   f'font-size="12" fill="#101828">{escape(value)}</text>')
        draw.text((x * scale, y * scale), value, fill="#101828", font=font, anchor="ms" if center else "ls")

    for i, title_line in enumerate(title_lines):
        text(20, 24 + i * 18, title_line)
    for node, (x, y) in positions.items():
        if tree["left"][node] == -1:
            continue
        for child, branch in ((tree["left"][node], "True"), (tree["right"][node], "False")):
            child_x, child_y = positions[child]
            line(x, y + box_height, child_x, child_y)
            text((x + child_x) / 2, (y + box_height + child_y) / 2 - 4, branch, True)
    for node, (x, y) in positions.items():
        color = "#e8f4ef" if tree["left"][node] == -1 else "#edf2fa"
        svg.append(f'<rect x="{x-120}" y="{y}" width="240" height="{box_height}" '
                   f'rx="6" fill="{color}" stroke="#667085"/>')
        draw.rectangle(((x - 120) * scale, y * scale, (x + 120) * scale, (y + box_height) * scale),
                       fill=color, outline="#667085")
        for i, caption in enumerate(captions[node]):
            text(x, y + 22 + i * 18, caption, True)
    svg.append("</svg>")
    Path(svg_path).write_text("\n".join(svg) + "\n", encoding="utf-8")
    canvas.save(png_path, "PNG")
    canvas.close()


def export_tree_images(model, parent, *, progress=None, cancelled=None):
    """Publish a complete new folder; cancellation/failure leaves no partial export."""
    validate_model(model)
    parent = Path(parent)
    parent.mkdir(parents=True, exist_ok=True)
    destination = parent / f"{_slug(model.get('display_name', 'model'))}_{safe_identifier(model['model_id'])}"
    if destination.exists():
        raise FileExistsError("Tree images already exist for this model; existing files were preserved.")
    models = model.get("models", {model.get("algorithm", "random_forest"): model})
    jobs = []
    for algorithm, child in models.items():
        for output, label in enumerate(child["labels"]):
            detector = child if child["schema_version"] == 1 else child["classifiers"][label]
            label_folder = _slug(label) + "_" + hashlib.sha256(label.encode()).hexdigest()[:8]
            folder = Path(algorithm) / label_folder
            for number, tree in enumerate(detector["trees"], 1):
                jobs.append((algorithm, label, folder, number, tree, output if child["schema_version"] == 1 else 0))
    metadata = []
    with tempfile.TemporaryDirectory(prefix=".har-trees-", dir=parent) as temporary:
        staging = Path(temporary) / destination.name
        staging.mkdir()
        for completed, (algorithm, label, folder, number, tree, output) in enumerate(jobs, 1):
            if cancelled is not None and cancelled.is_set():
                raise TreeExportCancelled("Tree export cancelled; the saved model is available.")
            directory = staging / "trees" / folder
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "svg").mkdir(exist_ok=True)
            filename = f"tree_{number:03d}"
            render_tree(tree, model["feature_names"], directory / (filename + ".png"),
                        directory / "svg" / (filename + ".svg"),
                        title=f"{algorithm} | {label} | tree {number} | model {model['model_id']}",
                        output=output, boosting=algorithm == "gradient_boosting")
            metadata.append({"algorithm": algorithm, "activity": label, "tree": number,
                             "png": str(Path("trees") / folder / (filename + ".png")),
                             "svg": str(Path("trees") / folder / "svg" / (filename + ".svg"))})
            if progress is not None:
                progress(completed, len(jobs))
        if cancelled is not None and cancelled.is_set():
            raise TreeExportCancelled("Tree export cancelled; the saved model is available.")
        atomic_json(staging / "index.json", {
            "schema_version": 1, "model_id": model["model_id"], "model_sha256": fingerprint(model),
            "tree_count": len(jobs), "png_count": len(jobs), "svg_count": len(jobs), "trees": metadata,
            "note": "PNG overviews and complete scalable SVGs of the saved trees; no refitting. "
                    "Random Forest nodes show P(activity); Gradient Boosting trees contribute raw scores "
                    "combined with the initial log-odds and learning rate in the model. "
                    "Training sample counts and impurity were not stored and are not invented."})
        if destination.exists():
            raise FileExistsError("The export destination already exists; existing files were preserved.")
        os.rename(staging, destination)
    return destination
