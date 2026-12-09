#!/usr/bin/env python3
"""Convert a CASAS annotated text file into the simulator's activity log CSV.

The output has activity,start,end columns with full dates and can be opened with
Training > Weekly routine consistency > Import real activity log. Only the
activity begin/end annotations are used; raw sensor readings are ignored.
Activity names are translated to the simulator's names (for example
Meal_Preparation -> cooking, Enter_Home -> returning_home); other names become
lowercase with underscores. --keep-names writes the original CASAS names.

Example:
    python scripts/convert_casas_to_activity_log.py real_data_activities/aruba.txt
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import timedelta
import os
from pathlib import Path
import sys
import tempfile

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from har.consistency import read_casas_events  # noqa: E402


def convert(input_path: Path, output_path: Path, *, keep_names: bool = False) -> list[tuple]:
    """Write complete begin/end pairs as dated intervals; keep the previous file on failure."""
    events = sorted(read_casas_events(input_path, keep_names=keep_names), key=lambda event: (event[1], event[0]))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=output_path.parent, suffix=".tmp")
    try:
        with os.fdopen(handle, "w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file)
            writer.writerow(["activity", "start", "end"])
            for activity, start, end in events:
                writer.writerow([activity, start.isoformat(sep=" ", timespec="seconds"),
                                 end.isoformat(sep=" ", timespec="seconds")])
        os.replace(temporary, output_path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return events


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Convert a CASAS annotated .txt file to an activity,start,end CSV.")
    parser.add_argument("input", help="CASAS file, for example real_data_activities/aruba.txt.")
    parser.add_argument("-o", "--output", help="Destination CSV (default: <input>_activities.csv next to the input).")
    parser.add_argument("--force", action="store_true", help="Replace an existing output file.")
    parser.add_argument("--keep-names", action="store_true",
                        help="Keep the original CASAS activity names instead of the simulator's names.")
    args = parser.parse_args(argv)

    input_path = Path(args.input).expanduser()
    if not input_path.is_file():
        parser.error(f"Source file not found: {input_path}")
    output_path = Path(args.output).expanduser() if args.output else input_path.with_name(
        f"{input_path.stem}_activities.csv")
    if output_path.resolve() == input_path.resolve():
        parser.error("The output must be a different file from the input.")
    if output_path.exists() and not args.force:
        parser.error(f"{output_path} already exists; use --force to replace it.")
    try:
        events = convert(input_path, output_path, keep_names=args.keep_names)
    except (OSError, ValueError) as error:
        print(f"Conversion failed: {error}", file=sys.stderr)
        return 1
    # Count every date an activity covers, as the importer splits intervals at midnight.
    days = set()
    for _, start, end in events:
        date = start.date()
        while date <= max(start, end - timedelta(microseconds=1)).date():
            days.add(date)
            date += timedelta(days=1)
    print(f"Created {output_path} with {len(events)} activities over {len(days)} days "
          f"({min(days)} to {max(days)}).")
    for activity, count in Counter(activity for activity, _, _ in events).most_common():
        print(f"  {activity}: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
