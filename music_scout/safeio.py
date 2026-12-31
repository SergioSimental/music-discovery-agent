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
POSIX = os.name != "nt"


def make_private(path: Path) -> None:
    """Owner-only access on macOS/Linux (600 for files, 700 for folders), so other accounts on the computer
    can't read your Spotify sign-in, keys or listening history. Windows user folders are private already."""
    if not POSIX:
        return
    try:
        path = Path(path)
        if path.is_dir():
            os.chmod(path, 0o700)
        elif path.exists():
            os.chmod(path, 0o600)
    except OSError:
        pass


def write_text(path: Path, text: str, backup: bool = False, backup_if=None) -> None:
    """Write text to path safely. backup=True first keeps the current file as <name>.bak, but only if it can
    still be read as JSON and, when backup_if is given, backup_if(its data) is true: a broken file never
    replaces a good backup."""
    path = Path(path)
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        make_private(path.parent)
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    bak_tmp = path.with_name(path.name + ".bak.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        make_private(tmp)
        current = read_json(path) if backup and path.exists() else None
        if current is not None and (backup_if is None or backup_if(current)):
            shutil.copyfile(path, bak_tmp)
            make_private(bak_tmp)
            _replace(bak_tmp, backup_path(path))
        _replace(tmp, path)
    finally:
        for leftover in (tmp, bak_tmp):   # only if something above failed: don't leave them lying around
            try:
                if leftover.exists():
                    leftover.unlink()
            except OSError:
                pass


def write_json(path: Path, data, backup: bool = False, backup_if=None, **dump_args) -> None:
    write_text(path, json.dumps(data, **dump_args), backup=backup, backup_if=backup_if)


def read_json(path: Path, default=None):
    """The file's JSON, or default if it's missing or can't be read (half-written, empty, garbled).
    utf-8-sig: a file saved by Notepad or Windows PowerShell may start with an invisible byte-order mark,
    which plain utf-8 can't parse; without this, one hand edit would make every setting fall back to its default."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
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


def stamp(path: Path):
    """What identifies a file's current contents cheaply: its size and modification time (None if missing)."""
    try:
        st = Path(path).stat()
        return st.st_size, st.st_mtime_ns
    except OSError:
        return None
