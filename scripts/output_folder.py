"""Safe replacement of the output folder of the HAR dataset and experiment scripts.

A destination must be new or empty. --force replaces only an earlier output of
the same script that holds nothing but that script's files (regular files, not
folders or links with their names), so a mistyped folder is never deleted. The
new output is written to a temporary folder and moved into place at the end,
after checking the destination again, since files may have appeared there while
the output was being written. The earlier output waits in a uniquely named
backup folder until then and is put back if the move fails.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile

from har import storage

# macOS Finder adds this file to folders it has shown; it is not user data.
FINDER_FILES = frozenset({".DS_Store"})


def is_earlier_output(folder: Path, marker: str, files, check) -> bool:
    """Whether a folder holds only an earlier output: its own regular files, and a marker JSON accepted by check."""
    allowed = {marker, *files} | FINDER_FILES
    try:
        entries = list(folder.iterdir())
        if any(entry.name not in allowed or entry.is_symlink() or not entry.is_file() for entry in entries):
            return False
        data = storage.read_json(folder / marker)
    except (OSError, ValueError, TypeError):
        return False
    return bool(check(data))


def check_destination(output: Path, replace: bool, *, description: str, is_earlier) -> None:
    """Refuse a destination that is not new or empty, unless --force and is_earlier(output) allow replacing it."""
    if output.is_symlink() or (output.exists() and (not output.is_dir() or any(output.iterdir()))):
        if not replace:
            raise FileExistsError(f"{output} already exists; use --force to replace it.")
        if output.is_symlink() or not is_earlier(output):
            raise FileExistsError(f"{output} is not {description} holding only its own files; --force replaces "
                                  "nothing else. Choose another folder.")


def publish(temporary: Path, output: Path, check) -> None:
    """Move a finished temporary folder to output, keeping any earlier output until the move has succeeded.

    check() runs again just before the earlier output is moved aside and raises if the
    destination may no longer be replaced.
    """
    check()
    backup = None
    if output.exists():
        backup = Path(tempfile.mkdtemp(dir=output.parent, prefix=f".{output.name}.", suffix=".previous"))
        os.replace(output, backup / output.name)
    try:
        os.replace(temporary, output)
    except BaseException:
        if backup is not None:
            os.replace(backup / output.name, output)  # Put the earlier output back.
            backup.rmdir()
        raise
    if backup is not None:
        shutil.rmtree(backup, ignore_errors=True)
