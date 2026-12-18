"""Shared test setup.

- The suite never changes this computer's login items (start at login).
- After each test, its windows are deleted. A window left behind would be restyled every time a later test opens
  one (the style applies to every window), so each test would get slower than the one before.
"""
import os

import pytest

os.environ["MUSIC_SCOUT_NO_AUTOSTART"] = "1"


@pytest.fixture(autouse=True)
def _delete_windows():
    yield
    try:
        from PySide6.QtCore import QCoreApplication, QEvent
        from PySide6.QtWidgets import QApplication
    except ImportError:
        return
    app = QApplication.instance()
    if app is None:
        return
    for w in app.topLevelWidgets():
        w.hide()
        w.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
