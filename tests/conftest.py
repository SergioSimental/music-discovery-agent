"""Shared test setup.

- The suite never changes this computer's login items (start at login), never asks GitHub for updates,
  and never talks to a Music Scout you have open.
- After each test, its windows are deleted. A window left behind would be restyled every time a later test opens
  one (the style applies to every window), so each test would get slower than the one before.
"""
import os

import pytest

os.environ["MUSIC_SCOUT_NO_AUTOSTART"] = "1"
os.environ["MUSIC_SCOUT_NO_UPDATE_CHECK"] = "1"
os.environ["MUSIC_SCOUT_INSTANCE_SUFFIX"] = f"pytest{os.getpid()}"   # never your running Music Scout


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


@pytest.fixture(autouse=True)
def _not_a_mac(monkeypatch):
    """The same words and behavior everywhere, so the suite gives the same answers on a Mac. The Mac's own
    (test_mac.py) switches this on where it needs it."""
    try:
        from music_scout.app import mac
    except ImportError:   # no PySide6: the window's tests are skipped
        return
    monkeypatch.setattr(mac, "MAC", False)


@pytest.fixture(autouse=True)
def _no_genre_lookups(monkeypatch):
    """The background check would ask Deezer and MusicBrainz about a test's made-up artists. test_genres.py gives
    it answers of its own."""
    try:
        from music_scout.app import background
    except ImportError:
        return
    monkeypatch.setattr(background.Background.__init__, "__defaults__", tuple(
        (lambda *a, **kw: {"looked": 0, "left": 0, "failed": False}) if d in (background.genre_job, background.try_list_job) else d
        for d in background.Background.__init__.__defaults__))
