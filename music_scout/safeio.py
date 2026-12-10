"""Saving files so an interruption can't leave them half-written.

Every file is written to a temporary file next to it first, flushed to disk, then swapped in with
os.replace, which is a single step on Windows, macOS and Linux. If the run stops at any moment
(Ctrl+C, a crash, sleep, a power cut), the file is either the old version or the new one, never half.

The learning log also keeps one backup (scout_log.json.bak): the last version that could be read.
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path

REPLACE_TRIES = 5   # Windows: antivirus or a sync tool can hold a file for a moment


def write_text(path: Path, text: str, backup: bool = False) -> None:
    """Write text to path safely. backup=True first keeps the current file as <name>.bak,
    but only if it can still be read as JSON, so a broken file never replaces a good backup."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if backup and path.exists() and read_json(path) is not None:
            bak_tmp = path.with_name(path.name + ".bak.tmp")
            shutil.copyfile(path, bak_tmp)
            _replace(bak_tmp, backup_path(path))
        _replace(tmp, path)
    finally:
        if tmp.exists():   # only if something above failed: don't leave it lying around
            try:
                tmp.unlink()
            except OSError:
                pass


def write_json(path: Path, data, backup: bool = False, **dump_args) -> None:
    write_text(path, json.dumps(data, **dump_args), backup=backup)


def read_json(path: Path, default=None):
    """The file's JSON, or default if it's missing or can't be read (half-written, empty, garbled)."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def backup_path(path: Path) -> Path:
    path = Path(path)
    return path.with_name(path.name + ".bak")


def _replace(src: Path, dst: Path) -> None:
    for attempt in range(REPLACE_TRIES):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == REPLACE_TRIES - 1:
                raise
            time.sleep(0.2 * (attempt + 1))
