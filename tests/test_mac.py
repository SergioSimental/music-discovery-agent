"""The Mac app: its wording, quitting, its Dock icon, start at login from the right place, removing it, and checks
that its build files agree with the code. Everything here also runs on Windows and Linux, with mac.MAC switched on."""
import os
import struct
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon  # noqa: E402

from music_scout.app import autostart, mac  # noqa: E402
from test_app import ctx_for, home  # noqa: E402
from test_schedule import FakeTray  # noqa: E402

APP = "/Applications/Music Scout.app"
EXE = APP + "/Contents/MacOS/Music Scout"
ACTIVE = Qt.ApplicationState.ApplicationActive


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def on_mac(monkeypatch):
    monkeypatch.setattr(mac, "MAC", True)


@pytest.fixture
def win(tmp_path, qapp, on_mac):
    from music_scout.app.window import MainWindow
    w = MainWindow(ctx_for(home(tmp_path, "h")), make_tray=FakeTray)
    yield w
    w._quitting = w._no_questions = True
    w.worker = None
    w.close()


# ---- words ----------------------------------------------------------------------------------------------------

def test_the_tray_is_the_menu_bar_only_on_a_mac(monkeypatch):
    text = "To close it completely, right-click its icon in the tray and choose Quit Music Scout."
    assert mac.words(text) == text
    monkeypatch.setattr(mac, "MAC", True)
    assert mac.words(text) == "To close it completely, click its icon in the menu bar and choose Quit Music Scout."
    assert mac.words("Music Scout can keep running in the tray, next to the clock, so it can") == \
        "Music Scout can keep running in the menu bar at the top of the screen, so it can"


def test_every_page_uses_the_macs_words(win, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QAbstractButton, QComboBox, QLabel
    from music_scout.app.wizard import SetupWizard
    wiz = SetupWizard(ctx_for(home(tmp_path, "w")), on_close=lambda _f: None)
    asked = []
    monkeypatch.setattr(QMessageBox, "exec", lambda box: asked.append(
        box.informativeText() + " ".join(b.text() for b in box.buttons())) or 0)
    win._ask_close()
    shown = list(asked)
    for w in (win, wiz):
        shown += [x.text() for x in w.findChildren(QLabel)] + [x.text() for x in w.findChildren(QAbstractButton)]
        shown += [c.itemText(i) for c in w.findChildren(QComboBox) for i in range(c.count())]
    assert asked and not [t for t in shown if "tray" in t.lower() or "next to the clock" in t or "Windows" in t]
    assert any("menu bar" in t for t in shown)
    wiz.close()


def test_text_is_the_same_height_on_both():
    from music_scout.app.theme import normal_pt
    windows, on_a_mac = normal_pt("win32") * 96 / 72, normal_pt("darwin")   # in pixels
    assert abs(windows - on_a_mac) < 0.5


# ---- quitting, the Dock icon, the menu bar ------------------------------------------------------------------------

def test_cmd_q_quits_even_when_closing_keeps_it_running(win):
    win.ctx.prefs.close_action = "tray"
    win.show()
    win.close()
    assert not win.isVisible() and not win._quitting          # the red button: still in the menu bar
    assert mac.may_quit(win) and win._quitting                # Cmd+Q, or logging out: gone
    assert mac.may_quit(win)                                  # asked twice: still fine


def test_cmd_q_during_a_run_asks_and_can_be_refused(win, monkeypatch):
    monkeypatch.setattr(type(win), "running", property(lambda self: True))
    stopped = []
    monkeypatch.setattr(win, "stop_run", lambda: stopped.append(1))
    answer = [QMessageBox.StandardButton.No]
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: answer[0]))
    win.show()
    assert not mac.may_quit(win) and not win._quitting and win.isVisible() and not stopped
    answer[0] = QMessageBox.StandardButton.Yes
    assert not mac.may_quit(win) and win._quitting and stopped == [1]    # it quits once the run has stopped...
    assert not mac.may_quit(win) and stopped == [1]                     # ...and a second Cmd+Q doesn't cut it short


def test_the_quit_event_goes_through_on_quit():
    e = QEvent(QEvent.Type.Quit)
    asked = []
    app = SimpleNamespace(on_quit=lambda: asked.append(1) or False)
    assert mac.ScoutApp.event(app, e) is True and asked == [1] and not e.isAccepted()


def test_a_dock_click_brings_the_window_back(win):
    now = [100.0]
    clicks = mac.DockClicks(lambda: win, clock=lambda: now[0])
    clicks(ACTIVE)
    assert win.isVisible()
    win.hide()
    clicks(Qt.ApplicationState.ApplicationInactive)
    assert not win.isVisible()
    win._quitting = True
    clicks(ACTIVE)
    assert not win.isVisible()                                # on its way out: don't reopen
    mac.DockClicks(lambda: None)(ACTIVE)                      # the setup wizard is open instead: nothing to do


def test_starting_at_login_stays_in_the_menu_bar(win):
    now = [100.0]
    clicks = mac.DockClicks(lambda: win, started_hidden=True, clock=lambda: now[0])
    clicks(ACTIVE)                                            # macOS, as the app starts
    assert not win.isVisible()
    now[0] += mac.LOGIN_QUIET_S + 1
    clicks(ACTIVE)                                            # you
    assert win.isVisible()


def test_a_click_on_the_menu_bar_icon_only_opens_its_menu(win, monkeypatch):
    from music_scout.app.tray import Tray
    opened = []
    monkeypatch.setattr(win, "open_window", lambda: opened.append(1))
    t = Tray(win)
    t._activated(QSystemTrayIcon.ActivationReason.Trigger)
    assert not opened
    monkeypatch.setattr(mac, "MAC", False)
    t._activated(QSystemTrayIcon.ActivationReason.Trigger)
    assert opened == [1]


def test_cmd_w_closes_the_window(win):
    assert win.shortcuts["close"].key().toString() == "Ctrl+W"   # Qt's name for Cmd+W


# ---- where the app is ------------------------------------------------------------------------------------------------

def test_which_app_is_running(on_mac):
    assert mac.bundle(EXE, True).as_posix() == APP
    assert mac.bundle(EXE, False) is None and mac.bundle("/usr/local/bin/python3", True) is None


def test_start_at_login_waits_until_the_app_is_in_applications(tmp_path):
    plist = tmp_path / "Library" / "LaunchAgents" / "com.musicscout.app.plist"
    for place in ("/Volumes/Music Scout", "/private/var/folders/x/T/AppTranslocation/1-2/d"):
        cmd = [f"{place}/Music Scout.app/Contents/MacOS/Music Scout", "--tray"]
        assert autostart.sync(True, cmd=cmd, platform="darwin", home=tmp_path) == mac.MOVE_FIRST
        assert not plist.exists()
    assert autostart.sync(True, cmd=[EXE, "--tray"], platform="darwin", home=tmp_path) is None and plist.exists()


# ---- removing it -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("choice, trashed", [(False, True), (True, True), (True, False)])
def test_removing_it_from_settings(win, monkeypatch, choice, trashed):
    from music_scout import uninstall
    did, said = [], []
    monkeypatch.setattr(mac, "bundle", lambda *a: Path(APP))
    monkeypatch.setattr(mac, "trash", lambda p: did.append(("trash", p.as_posix())) or trashed)
    monkeypatch.setattr(uninstall, "cleanup", lambda delete: did.append(("cleanup", delete)) or [])
    monkeypatch.setattr(type(win), "_ask_remove", lambda self: choice)
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a: said.append(a[2])))
    monkeypatch.setattr(win.ctx.prefs, "save", lambda *_: did.append("saved"))
    win.show()
    win.remove_from_mac()
    assert did == [("cleanup", choice), ("trash", APP)]       # and nothing is written afterwards
    assert not win.isVisible()
    assert ("Your data was deleted." in said[0]) is choice and ("Your data is still in" in said[0]) is not choice
    assert ("now in the Trash" in said[0]) is trashed and ("drag Music Scout to the Trash" in said[0]) is not trashed


def test_removing_can_be_canceled(win, monkeypatch):
    from music_scout import uninstall
    monkeypatch.setattr(mac, "bundle", lambda *a: Path(APP))
    monkeypatch.setattr(uninstall, "cleanup", lambda *_: pytest.fail("nothing may be removed"))

    def press_cancel(box):
        next(b for b in box.buttons() if box.buttonRole(b) == QMessageBox.ButtonRole.RejectRole).click()
        return 0
    monkeypatch.setattr(QMessageBox, "exec", press_cancel)
    win.show()
    win.remove_from_mac()
    assert win.isVisible() and not win._quitting


def test_the_remove_button_is_only_in_the_installed_mac_app(tmp_path, qapp, monkeypatch):
    from music_scout.app.window import MainWindow
    for name, where in (("a", None), ("b", Path(APP))):
        monkeypatch.setattr(mac, "bundle", lambda *a, w=where: w)
        w = MainWindow(ctx_for(home(tmp_path, name)), make_tray=FakeTray)
        assert (w.pages["settings"].remove_btn is not None) is (where is not None)
        w._quitting = True
        w.close()


# ---- the build files --------------------------------------------------------------------------------------------------

def test_the_mac_icon_file():
    sys.path.insert(0, str(PACKAGING))
    try:
        import make_icon
    finally:
        sys.path.pop(0)
    sizes = sorted({s for _, s in make_icon.ICNS})
    data = make_icon.icns_bytes(dict(make_icon.render(sizes)))
    assert data[:4] == b"icns" and struct.unpack(">I", data[4:8])[0] == len(data)
    at, seen = 8, {}
    while at < len(data):
        kind, length = data[at:at + 4], struct.unpack(">I", data[at + 4:at + 8])[0]
        png = data[at + 8:at + length]
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        seen[kind] = struct.unpack(">I", png[16:20])[0]
        at += length
    assert seen == dict(make_icon.ICNS)


def test_the_mac_build_agrees_with_the_code():
    spec = (PACKAGING / "music_scout.spec").read_text(encoding="utf-8")
    assert f'bundle_identifier="{autostart.MAC_LABEL}"' in spec and 'name="Music Scout.app"' in spec
    raw = (PACKAGING / "build-mac.sh").read_bytes()
    assert b"\r" not in raw and raw.startswith(b"#!/bin/bash\n")   # .gitattributes keeps it so on Windows
    script = raw.decode("utf-8")
    assert "--self-check" in script and "codesign --verify" in script and "ln -s /Applications" in script
    flow = (ROOT / ".github" / "workflows" / "mac.yml").read_text(encoding="utf-8")
    assert "packaging/build-mac.sh" in flow and "contents: read" in flow and "workflow_dispatch" in flow
