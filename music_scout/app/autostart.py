"""Start Music Scout when you log in, straight into the tray (--tray). Only for your own account; no admin rights.

  Windows: a value named "Music Scout" under HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Run
  macOS:   ~/Library/LaunchAgents/com.musicscout.app.plist
  Linux:   ~/.config/autostart/music-scout.desktop

Test mode never registers itself. sync() is called at start and whenever the setting is saved, so the entry always
points at the copy of Music Scout you're running (it may have moved, or been updated). Only our own entry is ever
written or removed.
"""
from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

NAME = "Music Scout"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
MAC_LABEL = "com.musicscout.app"


def command(frozen: bool = getattr(sys, "frozen", False), executable: str = sys.executable,
            script: Path | None = None) -> list[str]:
    """What to start at login. A packaged app starts itself; from a checkout, Python (without a console window on
    Windows) runs scout_app.py."""
    if frozen:
        return [executable, "--tray"]
    exe = Path(executable)
    windowless = exe.with_name("pythonw.exe")
    if exe.name.lower() == "python.exe" and windowless.exists():
        exe = windowless
    if script is None:
        script = Path(__file__).resolve().parents[2] / "scout_app.py"
    return [str(exe), str(script), "--tray"]


class WinRegistry:
    """The few registry calls needed, so tests can use a stand-in."""

    def __init__(self):
        import winreg
        self.w = winreg

    def get(self) -> str | None:
        try:
            with self.w.OpenKey(self.w.HKEY_CURRENT_USER, RUN_KEY) as k:
                return self.w.QueryValueEx(k, NAME)[0]
        except OSError:
            return None

    def set(self, value: str) -> None:
        with self.w.CreateKey(self.w.HKEY_CURRENT_USER, RUN_KEY) as k:
            self.w.SetValueEx(k, NAME, 0, self.w.REG_SZ, value)

    def delete(self) -> None:
        try:
            with self.w.OpenKey(self.w.HKEY_CURRENT_USER, RUN_KEY, 0, self.w.KEY_SET_VALUE) as k:
                self.w.DeleteValue(k, NAME)
        except OSError:
            pass


def _paths(home: Path) -> dict:
    return {"darwin": home / "Library" / "LaunchAgents" / f"{MAC_LABEL}.plist",
            "linux": Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "autostart" / "music-scout.desktop"}


def _desktop_entry(cmd: list[str]) -> str:
    exec_line = " ".join('"' + c.replace('\\', '\\\\').replace('"', '\\"') + '"' for c in cmd)
    return ("[Desktop Entry]\nType=Application\nName=Music Scout\nComment=Makes your Music Scout playlists on "
            f"schedule\nExec={exec_line}\nX-GNOME-Autostart-enabled=true\nNoDisplay=false\n")


def current(platform: str = sys.platform, home: Path | None = None, registry=None) -> str | None:
    """The entry as it is now (text), or None when Music Scout doesn't start at login."""
    if platform.startswith("win"):
        return (registry or WinRegistry()).get()
    path = _paths(home or Path.home()).get("darwin" if platform == "darwin" else "linux")
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def wanted_text(cmd: list[str], platform: str = sys.platform) -> str:
    if platform.startswith("win"):
        return subprocess.list2cmdline(cmd)
    if platform == "darwin":
        return plistlib.dumps({"Label": MAC_LABEL, "ProgramArguments": cmd, "RunAtLoad": True,
                               "ProcessType": "Interactive"}).decode("utf-8")
    return _desktop_entry(cmd)


def enable(cmd: list[str], platform: str = sys.platform, home: Path | None = None, registry=None) -> None:
    text = wanted_text(cmd, platform)
    if platform.startswith("win"):
        (registry or WinRegistry()).set(text)
        return
    path = _paths(home or Path.home())["darwin" if platform == "darwin" else "linux"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def disable(platform: str = sys.platform, home: Path | None = None, registry=None) -> None:
    if platform.startswith("win"):
        (registry or WinRegistry()).delete()
        return
    _paths(home or Path.home())["darwin" if platform == "darwin" else "linux"].unlink(missing_ok=True)


def sync(want: bool, *, test: bool = False, cmd: list[str] | None = None, platform: str = sys.platform,
         home: Path | None = None, registry=None) -> str | None:
    """Make the login entry match the setting. Test mode never touches it. Returns a problem in plain words, or
    None when it worked (or there was nothing to do)."""
    if test:
        return None
    if home is None and registry is None and os.environ.get("MUSIC_SCOUT_NO_AUTOSTART"):
        return None   # the test suite: never change this computer's login items
    try:
        if want:
            if platform == "darwin":
                from .mac import MOVE_FIRST, temporary_place
                if temporary_place((cmd or command())[0]):
                    return MOVE_FIRST   # it won't be there after a restart
            wanted = wanted_text(cmd or command(), platform)
            if current(platform, home, registry) != wanted:
                enable(cmd or command(), platform, home, registry)
        elif current(platform, home, registry) is not None:
            disable(platform, home, registry)
    except (OSError, ImportError) as e:
        return f"Couldn't change whether Music Scout starts when you log in ({getattr(e, 'strerror', None) or e})."
    return None
