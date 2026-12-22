"""Where Music Scout keeps its files: one app-data folder per user, the same for the command line and the app.

    Windows   %APPDATA%\\Music Scout
    macOS     ~/Library/Application Support/Music Scout
    Linux     $XDG_DATA_HOME/music-scout (usually ~/.local/share/music-scout)

Inside it:
    data/            learning log, feedback.txt, known_artists.txt
    reports/         one markdown report per run
    cache/           Spotify sign-in, library copy, cached searches and lookups, AI-check verdicts
    settings.json    Spotify Client ID, redirect address and other settings (no secrets)
    app.json         the app window's options, appearance and saved themes (no secrets)

Secrets (the Spotify sign-in and the Discogs token) are not kept here: they go to the system's password
store (see vault.py). Older versions kept the Spotify sign-in in cache/spotify_token.json; it's removed once
you've signed in with this version.

MUSIC_SCOUT_HOME overrides the folder, for tests or to keep everything somewhere else.

Older versions kept data/, reports/ and .cache/ next to scout.py. migrate_from_project() copies them here
once, checks the copy, and leaves the old folders untouched with a MOVED.txt note inside each.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from . import safeio

APP_NAME = "Music Scout"
MOVED_NOTE = "MOVED.txt"
TEST_SUFFIX = " (Test)"          # Test mode's folder sits next to the Live one: "Music Scout (Test)"
TEST_MARKER = "TEST-MODE.txt"    # written into the Test folder; Reset test only ever deletes a folder that has it


def default_home(environ=os.environ, platform: str = sys.platform, home: Path | None = None) -> Path:
    override = environ.get("MUSIC_SCOUT_HOME")
    if override:
        return Path(override).expanduser()
    home = home or Path.home()
    if platform.startswith("win"):
        base = Path(environ["APPDATA"]) if environ.get("APPDATA") else home / "AppData" / "Roaming"
        return base / APP_NAME
    if platform == "darwin":
        return home / "Library" / "Application Support" / APP_NAME
    base = Path(environ["XDG_DATA_HOME"]) if environ.get("XDG_DATA_HOME") else home / ".local" / "share"
    return base / "music-scout"


def test_home(live: Path) -> Path:
    """Test mode's folder, next to the Live one."""
    return live.with_name(live.name + TEST_SUFFIX)


@dataclass(frozen=True)
class Paths:
    home: Path
    test: bool = False   # Test mode: its own folder and its own sign-in, never Live's

    @property
    def vault_service(self) -> str:
        """The password-store name secrets are kept under, so Test's sign-in never touches Live's."""
        return APP_NAME + TEST_SUFFIX if self.test else APP_NAME

    @property
    def data(self) -> Path:
        return self.home / "data"

    @property
    def reports(self) -> Path:
        return self.home / "reports"

    @property
    def cache(self) -> Path:
        return self.home / "cache"

    @property
    def settings(self) -> Path:
        return self.home / "settings.json"

    @property
    def app_prefs(self) -> Path:
        """The app window's own preferences: run options, appearance, saved themes (no secrets)."""
        return self.home / "app.json"

    @property
    def vault_fallback(self) -> Path:
        """Only used when the system has no password store (some Linux setups): owner-only file."""
        return self.home / "secrets.json"

    def ensure(self) -> "Paths":
        for d in (self.home, self.data, self.reports, self.cache):
            d.mkdir(parents=True, exist_ok=True)
        if self.test and not (self.home / TEST_MARKER).exists():
            safeio.write_text(self.home / TEST_MARKER, "Music Scout's Test mode keeps its data here, apart from your "
                                                       "real (Live) data. Settings > Reset test deletes this folder.\n")
        self.protect()
        return self

    def protect(self) -> None:
        """macOS/Linux: owner-only access to everything here (no effect on Windows, where the user's
        AppData folder is already private to them)."""
        if not self.home.exists():
            return
        safeio.make_private(self.home)
        for f in self.home.rglob("*"):
            safeio.make_private(f)


# ---- one-time move from the project folder -------------------------------------------------------
OLD_FOLDERS = (("data", "data"), ("reports", "reports"), (".cache", "cache"))


class MoveFailed(RuntimeError):
    pass


def _old_folders(project: Path) -> list[tuple[Path, str]]:
    return [(project / old, new) for old, new in OLD_FOLDERS if (project / old).is_dir()]


def needs_move(project: Path) -> bool:
    """True when the project folder still holds data from an older version that hasn't been moved yet."""
    olds = _old_folders(project)
    return bool(olds) and not any((old / MOVED_NOTE).exists() for old, _ in olds) \
        and any(f.is_file() for old, _ in olds for f in old.rglob("*"))


def _files(folder: Path) -> dict[str, int]:
    """Relative path -> size, for every file to move."""
    return {f.relative_to(folder).as_posix(): f.stat().st_size for f in folder.rglob("*")
            if f.is_file() and f.name != MOVED_NOTE}


def migrate_from_project(project: Path, paths: Paths, log=print) -> str:
    """Copy data/, reports/ and .cache/ from the project folder into the app-data folder, once.

    Returns "moved", "nothing" (nothing to move or already moved) or "kept-both" (the app-data folder
    already had a learning log, so nothing was copied over it). Raises MoveFailed if the copy didn't
    check out; then nothing in the app-data folder has changed and the old folders are untouched."""
    if not needs_move(project):
        return "nothing"
    olds = _old_folders(project)
    if (paths.data / "scout_log.json").exists():
        note = (f"Not moved: {paths.home} already had a learning log, so this folder was left as it was. "
                f"Music Scout now uses {paths.home}.\n")
        for old, _ in olds:
            safeio.write_text(old / MOVED_NOTE, note)
        log(f"Note: found older data in {project}, but {paths.home} already has a learning log; "
            "the older folders were left as they are.")
        return "kept-both"

    paths.home.mkdir(parents=True, exist_ok=True)
    staging = paths.home / ".moving"
    shutil.rmtree(staging, ignore_errors=True)
    try:
        expected = {}
        for old, new in olds:
            want = _files(old)
            expected[new] = want
            for rel in want:
                dest = staging / new / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(old / rel, dest)
        # Check every file arrived whole, and that the learning log still reads as JSON.
        for new, want in expected.items():
            got = _files(staging / new) if (staging / new).exists() else {}
            if got != want:
                missing = sorted(set(want) - set(got)) or sorted(k for k in want if got.get(k) != want[k])
                raise MoveFailed(f"{new}/{missing[0]} didn't copy correctly")
        log_file = staging / "data" / "scout_log.json"
        if log_file.exists():
            try:
                json.loads(log_file.read_text(encoding="utf-8-sig"))
            except ValueError as e:
                raise MoveFailed(f"the copied learning log doesn't read back ({e})") from None
        # Put each folder in place. The app-data folder had no learning log, so anything already there is
        # at most an empty folder from an earlier start.
        for new in expected:
            target = paths.home / new
            if target.exists():
                if any(target.rglob("*")):
                    for f in (staging / new).rglob("*"):
                        if f.is_file():
                            dest = target / f.relative_to(staging / new)
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            os.replace(f, dest)
                    continue
                target.rmdir()
            os.replace(staging / new, target)
    except (OSError, MoveFailed) as e:
        shutil.rmtree(staging, ignore_errors=True)
        raise e if isinstance(e, MoveFailed) else MoveFailed(str(e)) from e
    shutil.rmtree(staging, ignore_errors=True)
    note = (f"Music Scout now keeps this in {paths.home}.\n"
            "Everything here was copied there and checked. This folder is no longer used and can be deleted.\n")
    for old, _ in olds:
        safeio.write_text(old / MOVED_NOTE, note)
    n = sum(len(w) for w in expected.values())
    log(f"Moved your Music Scout data ({n} files) to {paths.home}. The old folders were left as they were "
        "and can be deleted.")
    return "moved"
