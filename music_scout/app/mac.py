"""What's different about Music Scout on a Mac:

  - the tray is the menu bar at the top of the screen, and a plain click opens the icon's menu
  - Cmd+Q (and logging out) asks the whole app to quit, and a click on its Dock icon asks for its window back
  - it's installed by dragging it to Applications, so nothing tidies up when it goes to the Trash: Settings has a
    button for that

Nothing here does anything on Windows or Linux.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication

MAC = sys.platform == "darwin"   # the test suite switches this to try both

# Longest first: the general one would otherwise change part of the others.
WORDS = (("in the tray, next to the clock,", "in the menu bar at the top of the screen,"),
         ("right-click its icon in the tray", "click its icon in the menu bar"),
         ("the tray", "the menu bar"))

LOGIN_QUIET_S = 5.0   # macOS makes a program active as it starts: that isn't someone clicking its Dock icon

MOVE_FIRST = ("Music Scout isn't in your Applications folder yet. Quit it, drag Music Scout to Applications, and open "
              "it from there. Until then it can't start when you log in.")


def words(text: str) -> str:
    """The app's text, saying "the menu bar" instead of "the tray" on a Mac."""
    if MAC:
        for windows, mac in WORDS:
            text = text.replace(windows, mac)
    return text


# ---- where the app is ----------------------------------------------------------------------------------------
def bundle(executable: str = sys.executable, frozen: bool = getattr(sys, "frozen", False)) -> Path | None:
    """The Music Scout.app this is running from; None when it runs from the source code (or not on a Mac)."""
    if not (MAC and frozen):
        return None
    return next((p for p in Path(executable).parents if p.suffix == ".app"), None)


def temporary_place(path) -> bool:
    """Running from the downloaded disk image, or from the hidden copy macOS makes of an app that hasn't been moved
    since it was downloaded. Neither is there after a restart, so nothing may be set up to start from it."""
    text = Path(path).as_posix()
    return text.startswith("/Volumes/") or "/AppTranslocation/" in text


def trash(app: Path) -> bool:
    """Move the app to the Trash. False if macOS wouldn't."""
    from PySide6.QtCore import QFile
    result = QFile.moveToTrash(str(app))
    return bool(result[0] if isinstance(result, tuple) else result)


# ---- quitting and coming back -----------------------------------------------------------------------------------
class ScoutApp(QApplication):
    """On a Mac, Cmd+Q, the Dock's Quit and logging out all arrive as a Quit event. Qt answers it by closing the
    windows, which for Music Scout can mean "keep running in the menu bar": Cmd+Q would never quit, and a Mac
    couldn't be shut down. on_quit() decides instead: True to go ahead, False to stay (it asks first, or stops a
    run and quits after it)."""
    on_quit = None

    def event(self, e) -> bool:
        if e.type() == QEvent.Type.Quit and self.on_quit is not None and not self.on_quit():
            e.ignore()
            return True
        return super().event(e)


def may_quit(win) -> bool:
    """on_quit() while the main window exists (shown or not)."""
    if getattr(win, "_restarting", False):
        return True
    if not win._quitting:
        win.quit_app()   # asks if a run is going; may be refused
    return win._quitting and not win.running


class DockClicks:
    """Opens the window when Music Scout becomes active without one: its Dock icon was clicked."""

    def __init__(self, get_window, started_hidden: bool = False, clock=time.monotonic):
        self.get_window, self.clock = get_window, clock
        self.quiet_until = clock() + LOGIN_QUIET_S if started_hidden else 0.0

    def __call__(self, state) -> None:
        if state != Qt.ApplicationState.ApplicationActive or self.clock() < self.quiet_until:
            return
        win = self.get_window()
        if win is not None and not win.isVisible() and not win._quitting and not getattr(win, "_restarting", False):
            win.open_window()
