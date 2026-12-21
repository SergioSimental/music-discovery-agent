"""What the uninstaller asks Music Scout to tidy up before its files are removed:

    Music Scout.exe --uninstall-cleanup                 start at login and the saved sign-ins are removed
    Music Scout.exe --uninstall-cleanup --delete-data   ...and the Music Scout data folders too

Both Live and Test mode are covered. Your playlists on Spotify are never touched.

Deleting data only ever removes what Music Scout itself makes (the files and folders in OWN), then the folder if
nothing else is left in it. A folder set with MUSIC_SCOUT_HOME may hold other files: those stay, as does
anything you put in the Music Scout folder yourself.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from .paths import TEST_MARKER, Paths, default_home, test_home

# Everything Music Scout writes in its folder. Nothing else is ever deleted.
OWN_DIRS = ("data", "reports", "cache", ".moving")
OWN_FILES = ("settings.json", "app.json", "schedule.json", "updates.json", "secrets.json", TEST_MARKER)


def _homes(environ=os.environ, platform: str = sys.platform, home: Path | None = None) -> list[Paths]:
    live = default_home(environ, platform, home)
    return [Paths(live), Paths(test_home(live), test=True)]


def _client_ids(paths: Paths) -> set[str]:
    from .settings import AppSettings
    ids = set()
    try:
        cid = AppSettings.load(paths.settings).spotify_client_id
    except Exception:  # noqa: BLE001 - an unreadable settings file: nothing to look up
        cid = ""
    if cid:
        ids.add(cid)
    return ids


def forget_sign_ins(paths: Paths, make_vault=None, environ=os.environ) -> None:
    """The Spotify sign-in and the Discogs token, from the system's password store (or the fallback file)."""
    from .auth import TokenStore
    from .runner import DISCOGS_KEY
    from .vault import Vault
    vault = (make_vault or (lambda p: Vault(p.vault_fallback, service=p.vault_service)))(paths)
    ids = _client_ids(paths)
    if environ.get("SPOTIFY_CLIENT_ID"):
        ids.add(environ["SPOTIFY_CLIENT_ID"].strip())
    for cid in ids:
        TokenStore(vault, cid).clear()
    vault.delete(DISCOGS_KEY)


def delete_own_files(folder: Path) -> list[str]:
    """Remove what Music Scout made in this folder, then the folder if it's empty. Returns what couldn't be removed."""
    folder = Path(folder)
    left: list[str] = []
    if not folder.is_dir():
        return left

    def note(_f, p, _e):
        left.append(str(p))
    for name in OWN_DIRS:
        d = folder / name
        if d.is_dir() and not d.is_symlink():
            if sys.version_info >= (3, 12):
                shutil.rmtree(d, onexc=note)
            else:
                shutil.rmtree(d, onerror=note)
    for name in OWN_FILES:
        f = folder / name
        for p in (f, f.with_name(f.name + ".bak")):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                left.append(str(p))
    try:
        folder.rmdir()   # only if empty: anything else you keep there stays
    except OSError:
        pass
    return left


def cleanup(delete_data: bool, *, environ=os.environ, platform: str = sys.platform, home: Path | None = None,
            registry=None, make_vault=None) -> list[str]:
    """Run by the uninstaller. Never raises: each step is tried on its own. Returns what went wrong (for a log)."""
    from .app import autostart
    problems: list[str] = []
    try:
        autostart.disable(platform, home, registry)
    except Exception as e:  # noqa: BLE001
        problems.append(f"start at login: {e}")
    for paths in _homes(environ, platform, home):
        try:
            forget_sign_ins(paths, make_vault, environ)
        except Exception as e:  # noqa: BLE001
            problems.append(f"sign-in ({paths.home.name}): {e}")
        if delete_data:
            problems += [f"couldn't delete {p}" for p in delete_own_files(paths.home)]
    return problems


def main(args: list[str]) -> int:
    problems = cleanup("--delete-data" in args)
    for p in problems:
        print(p, file=sys.stderr)
    return 0   # the uninstall goes on either way: these are only leftovers
