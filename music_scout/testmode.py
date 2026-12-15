"""Test mode: a second, separate Music Scout for trying things out without touching your real (Live) one.

    python -m music_scout.app --test        the app in Test mode
    python scout.py --test                  the command line in Test mode

What Test mode keeps apart from Live:
  - its own folder, next to Live's: "Music Scout (Test)", with its own settings, learning log, history and reports
  - its own Spotify sign-in and Discogs token, under "Music Scout (Test)" in the password store
  - .env and the SPOTIFY_*/LASTFM_*/DISCOGS_* environment variables are ignored, so setup really starts from nothing
  - playlists it makes are private and named "[TEST] Scout: ...", and are only made when you say so

The one thing it can't keep apart is your Spotify account itself: listening to a [TEST] playlist is still
listening, and Live notices it like any other play.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from .paths import TEST_MARKER, TEST_SUFFIX, Paths, default_home, test_home
from .settings import ENV_KEYS

PLAYLIST_PREFIX = "[TEST] "
# Settings and secrets Live may take from .env or the environment; Test mode drops them all.
IGNORED_ENV = (*ENV_KEYS.values(), "DISCOGS_TOKEN", "LASTFM_API_KEY", "SPOTIFY_CLIENT_SECRET", "MUSIC_SCOUT_HOME")
# What "Copy my Live data into Test" copies. Never the sign-in or the Discogs token (those are in the
# password store, not the folder), and not cache/ (downloaded lookups that refill by themselves).
COPIED = ("data", "reports", "settings.json", "app.json")


class TestModeError(RuntimeError):
    pass


def wants_test(argv) -> bool:
    return "--test" in list(argv or [])


def live_home(project_root: Path | None, environ=os.environ) -> Path:
    """Where Live keeps its data, including a MUSIC_SCOUT_HOME that .env sets (read, not loaded)."""
    env = dict(environ)
    if not env.get("MUSIC_SCOUT_HOME") and project_root is not None and (Path(project_root) / ".env").exists():
        try:
            from dotenv import dotenv_values
            override = dotenv_values(Path(project_root) / ".env").get("MUSIC_SCOUT_HOME")
        except Exception:  # noqa: BLE001 - an unreadable .env just means the default folder
            override = None
        if override:
            env["MUSIC_SCOUT_HOME"] = override
    return default_home(env)


def start(project_root: Path | None, environ=os.environ) -> tuple[Paths, Path]:
    """Switch this process to Test mode: drop .env-style settings from the environment and return
    (Test paths, Live's folder). Call before anything reads settings; .env must not be loaded."""
    live = live_home(project_root, environ)
    for key in IGNORED_ENV:
        environ.pop(key, None)
    return Paths(test_home(live), test=True), live


def is_test_folder(paths: Paths) -> bool:
    """Only a Test folder may be wiped: Test mode, the "(Test)" name, and the marker file inside."""
    return bool(paths.test and paths.home.name.endswith(TEST_SUFFIX) and (paths.home / TEST_MARKER).is_file())


def _check(paths: Paths, vault) -> None:
    if not is_test_folder(paths):
        raise TestModeError(f"{paths.home} isn't Music Scout's Test folder, so nothing was changed.")
    if vault is not None and getattr(vault, "service", "") != paths.vault_service:
        raise TestModeError("The password store isn't Test mode's, so nothing was changed.")


def reset(paths: Paths, vault, client_ids=()) -> list[str]:
    """Forget Test mode's sign-in and Discogs token, and delete the Test folder, so the next start is a true
    first run. Live's folder and sign-in are never touched. Returns what couldn't be deleted (usually nothing)."""
    from .auth import TokenStore
    from .runner import DISCOGS_KEY
    _check(paths, vault)
    for cid in {c for c in client_ids if c}:
        TokenStore(vault, cid).clear()
    vault.delete(DISCOGS_KEY)
    left: list[str] = []
    if sys.version_info >= (3, 12):
        shutil.rmtree(paths.home, onexc=lambda _f, p, _e: left.append(str(p)))
    else:
        shutil.rmtree(paths.home, onerror=lambda _f, p, _e: left.append(str(p)))
    return left


def copy_live(live: Path, paths: Paths) -> list[str]:
    """Replace Test's history, learning log, reports and settings with a copy of Live's. Live is only read.
    Returns the names copied."""
    _check(paths, None)
    live = Path(live)
    if live.resolve() == paths.home.resolve():
        raise TestModeError("Live and Test are the same folder, so nothing was copied.")
    if not live.is_dir():
        raise TestModeError(f"There's no Live data yet ({live} doesn't exist), so nothing was copied.")
    copied = []
    for name in COPIED:
        src, dst = live / name, paths.home / name
        if not src.exists():
            continue
        if dst.is_dir():
            shutil.rmtree(dst)
        elif dst.exists():
            dst.unlink()
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("*.tmp"))
        else:
            shutil.copy2(src, dst)
        copied.append(name)
    return copied


def playlist_name(base: str, test: bool) -> str:
    return PLAYLIST_PREFIX + base if test else base


def relaunch_command(frozen: bool = getattr(sys, "frozen", False), executable: str = sys.executable) -> list[str]:
    """How to start the app again in Test mode (after Reset test or Copy)."""
    return [executable, "--test"] if frozen else [executable, "-m", "music_scout.app", "--test"]
