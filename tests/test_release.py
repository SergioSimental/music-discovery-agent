"""Phase 5: the Windows release. The update check, uninstall cleanup, the installer's --quit, the app's identity,
and checks that the build files (PyInstaller spec, Inno Setup script, icon) agree with the code."""
import datetime as dt
import json
import os
import re
import struct
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from music_scout import updates as U
from music_scout import uninstall
from music_scout.version import APP_USER_MODEL_ID, REPO, RELEASES_PAGE, VERSION

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"
NOW = dt.datetime(2026, 12, 18, 14, 30)
NEXT = "99.0.0"     # a made-up later version, so these tests hold for every release


# ---- version numbers -------------------------------------------------------------------------------------

def test_version_numbers_compare_as_numbers():
    assert U.parse_version("v1.10.0") == (1, 10, 0) and U.parse_version("2.1") == (2, 1, 0)
    assert U.is_newer("1.10.0", "1.9.3") and not U.is_newer("1.0.0", "1.0.0") and not U.is_newer("0.9", "1.0.0")
    for odd in ("1.2.0-beta", "latest", "", None, "v1", "1.2.3.4"):
        assert U.parse_version(odd) is None
    assert U.parse_version(VERSION) is not None   # the app's own version is a plain one


def test_only_this_repositorys_release_pages_are_opened():
    good = f"{RELEASES_PAGE}/tag/v99.0.0"
    assert U.safe_url(good) == good
    for bad in ("https://evil.example/releases", "http://github.com/" + REPO + "/releases/tag/v1",
                RELEASES_PAGE + "/tag/v1 x", "javascript:alert(1)", None, RELEASES_PAGE + "evil/tag/v1"):
        assert U.safe_url(bad) == RELEASES_PAGE


def test_release_notes_are_shown_as_plain_text():
    body = "## What's new\r\n\r\n- **Faster** runs\r\n* See [the docs](https://x.example)\n![pic](a.png)\n\n\n\nDone `now`"
    assert U.plain_notes(body) == "What's new\n\n• Faster runs\n• See the docs\n\nDone now"
    assert len(U.plain_notes("x" * 10_000)) == U.MAX_NOTES


# ---- asking GitHub -----------------------------------------------------------------------------------------

def answer(status=200, data=None, raise_=None):
    calls = []

    def get(url, headers=None, timeout=None):
        calls.append((url, headers, timeout))
        if raise_:
            raise raise_
        return SimpleNamespace(status_code=status, json=lambda: data)
    get.calls = calls
    return get


def release(tag="v99.0.0", **kw):
    return {"tag_name": tag, "html_url": f"{RELEASES_PAGE}/tag/{tag}", "body": "- Better", "draft": False,
            "prerelease": False, **kw}


def test_fetch_reads_the_latest_release():
    get = answer(data=release())
    rel = U.fetch_latest(get)
    assert rel == U.Release("99.0.0", f"{RELEASES_PAGE}/tag/v99.0.0", "• Better")
    url, headers, timeout = get.calls[0]
    assert url == f"https://api.github.com/repos/{REPO}/releases/latest" and timeout == 10
    assert set(headers) == {"Accept", "User-Agent"}   # nothing about you: no account, no history, no ids


def test_fetch_ignores_drafts_pre_releases_and_odd_tags_and_says_when_it_fails():
    assert U.fetch_latest(answer(404)) is None                                  # nothing published yet
    assert U.fetch_latest(answer(data=release(prerelease=True))) is None
    assert U.fetch_latest(answer(data=release(tag="nightly"))) is None
    assert U.fetch_latest(answer(data=["not", "a", "release"])) is None
    assert U.fetch_latest(answer(data=release(html_url="https://evil.example"))).url == RELEASES_PAGE
    for get in (answer(500), answer(raise_=ConnectionError("offline")), answer(403)):
        with pytest.raises(U.CheckFailed):
            U.fetch_latest(get)


def test_checks_once_a_day_and_retries_a_failure_after_a_few_hours():
    st = U.UpdateState()
    assert U.due(st, NOW)
    assert U.record(st, U.Release(NEXT, RELEASES_PAGE + "/tag/v99.0.0", ""), NOW) == "newer"
    assert not U.due(st, NOW + dt.timedelta(hours=23)) and U.due(st, NOW + dt.timedelta(hours=24))
    assert U.record(st, U.CheckFailed("x"), NOW + dt.timedelta(hours=24)) == "failed"
    assert st.latest == NEXT                                   # a failure forgets nothing
    assert not U.due(st, NOW + dt.timedelta(hours=26)) and U.due(st, NOW + dt.timedelta(hours=27))
    back = U.UpdateState(checked=(NOW + dt.timedelta(days=5)).isoformat())
    assert U.due(back, NOW)                                    # a clock set back never blocks the check
    assert U.record(st, None, NOW) == "none" and st.latest == "" and st.available() is None
    assert U.record(st, U.Release(VERSION, RELEASES_PAGE, ""), NOW) == "latest"


def test_banner_and_notification_follow_not_now(tmp_path):
    st = U.UpdateState(latest=NEXT, url=RELEASES_PAGE + "/tag/v99.0.0", notes="n")
    assert st.show_banner("1.0.0") and st.should_notify("1.0.0")
    assert not st.show_banner(NEXT) and not st.show_banner("99.1.0")     # already that version or newer
    st.notified = NEXT
    assert st.show_banner("1.0.0") and not st.should_notify("1.0.0")     # one notification per version
    st.dismissed = NEXT
    assert not st.show_banner("1.0.0") and st.available("1.0.0").version == NEXT
    st.latest = "1.2.0"
    assert st.show_banner("1.0.0") and st.should_notify("1.0.0")         # a newer one shows again
    st.save(tmp_path)
    assert U.UpdateState.load(tmp_path) == st
    (tmp_path / U.STATE_FILE).write_text("[garbled")
    assert U.UpdateState.load(tmp_path) == U.UpdateState()


# ---- in the window ----------------------------------------------------------------------------------------

pytest.importorskip("PySide6")


@pytest.fixture
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _pump(qapp, until, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not until():
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()


@pytest.fixture
def win(tmp_path, qapp):
    from music_scout.app.window import MainWindow
    from test_app import ctx_for, home
    from test_schedule import FakeTray
    w = MainWindow(ctx_for(home(tmp_path, "h")), make_tray=FakeTray)
    w.updater.clock = lambda: NOW
    w.updater.current = "1.0.0"
    yield w
    w._quitting = True
    w.close()


def check(w, qapp, out):
    w.updater._fetch = lambda: out if not isinstance(out, Exception) else (_ for _ in ()).throw(out)
    w.pages["settings"].check_now_btn.click()
    _pump(qapp, lambda: not w.updater.checking)


def test_check_now_shows_a_newer_version_everywhere(win, qapp):
    s, today = win.pages["settings"], win.pages["today"]
    win.go("settings")
    check(win, qapp, U.Release(NEXT, RELEASES_PAGE + "/tag/v99.0.0", "• <b>Faster</b> runs"))
    assert s.update_status.text() == "Version 99.0.0 is available." and not s.about_download.isHidden()
    win.go("today")
    assert not today.update_box.isHidden()
    assert today.update_text.text() == "Music Scout 99.0.0 is available. You have 1.0.0."
    today.update_notes_btn.click()
    assert not today.update_notes.isHidden() and today.update_notes.text() == "• <b>Faster</b> runs"
    from PySide6.QtCore import Qt
    assert today.update_notes.textFormat() == Qt.TextFormat.PlainText      # never shown as markup or links
    opened = []
    import music_scout.app.updater as UP
    UP.open_link, old = (lambda url: opened.append(url) or True), UP.open_link
    try:
        today.update_download.click()
    finally:
        UP.open_link = old
    assert opened == [RELEASES_PAGE + "/tag/v99.0.0"]
    today.update_later.click()                                              # Not now
    assert today.update_box.isHidden() and win.updater.state.dismissed == NEXT
    assert U.UpdateState.load(win.ctx.paths.home).dismissed == NEXT          # remembered after a restart
    assert s.update_status.text() == "Version 99.0.0 is available."           # Settings still says so


def test_check_now_says_when_you_are_up_to_date_or_it_failed(win, qapp):
    s = win.pages["settings"]
    check(win, qapp, U.Release("1.0.0", RELEASES_PAGE, ""))
    assert s.update_status.text() == "You have the latest version." and s.about_download.isHidden()
    assert win.pages["today"].update_box.isHidden()
    check(win, qapp, U.CheckFailed("offline"))
    assert s.update_status.text() == "Couldn't check: GitHub couldn't be reached. Try again later."
    check(win, qapp, None)
    assert s.update_status.text() == "No versions have been published on GitHub yet."


def test_daily_check_in_the_tray_notifies_once_per_version(win, qapp, monkeypatch):
    monkeypatch.delenv("MUSIC_SCOUT_NO_UPDATE_CHECK")
    asked = []
    win.updater._fetch = lambda: asked.append(1) or U.Release(NEXT, RELEASES_PAGE + "/tag/v99.0.0", "")
    win.hide()                                    # in the tray
    win.background.tick()
    _pump(qapp, lambda: not win.updater.checking)
    notes = win.tray.notes
    assert len(asked) == 1 and notes[-1][0] == "Music Scout 99.0.0 is available"
    assert notes[-1][1] == "Click to see what's new and download it." and notes[-1][2] == win.open_today
    win.background.tick()                         # not due again today
    win.updater.clock = lambda: NOW + dt.timedelta(days=1, minutes=1)
    win.background.tick()
    _pump(qapp, lambda: not win.updater.checking)
    assert len(asked) == 2 and len([n for n in notes if "available" in n[0]]) == 1   # one notification per version
    win.ctx.prefs.check_updates = False           # Settings › About › switched off
    win.updater.clock = lambda: NOW + dt.timedelta(days=3)
    win.background.tick()
    assert len(asked) == 2 and not win.updater.checking


def test_the_switch_is_saved_and_the_version_is_shown(win, qapp):
    from music_scout.app.prefs import AppPrefs
    s = win.pages["settings"]
    s.refresh()
    assert s.version_label.text() == f"Music Scout {VERSION}" and s.check_updates.isChecked()
    s.check_updates.setChecked(False)
    s._save()
    assert AppPrefs.load(win.ctx.paths.app_prefs).check_updates is False
    assert AppPrefs().check_updates is True       # on unless you turn it off


# ---- quitting for the installer ---------------------------------------------------------------------------

def test_quit_now_never_asks_anything(win, qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    def no_dialogs(*a, **k):
        raise AssertionError("the installer's quit must not show a dialog")
    monkeypatch.setattr(QMessageBox, "exec", no_dialogs)
    monkeypatch.setattr(QMessageBox, "question", no_dialogs)
    win.ctx.prefs.close_action = "ask"            # would normally ask "Keep Music Scout running?"
    win.show()
    win.quit_now()
    assert not win.isVisible() and win._quitting


def test_installer_quit_reaches_a_running_copy(tmp_path, qapp):
    """Music Scout.exe --quit, as the installer runs it, closes a Music Scout running as its own program."""
    from music_scout.app.__main__ import quit_running
    home = tmp_path / "home"
    home.mkdir()
    (home / "app.json").write_text(json.dumps({"setup_done": True}))
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "MUSIC_SCOUT_HOME": str(home)}
    app = subprocess.Popen([sys.executable, "-m", "music_scout.app"], cwd=ROOT, env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        from music_scout.app.instance import tell_running, server_name
        end = time.monotonic() + 30
        while time.monotonic() < end and not tell_running(server_name(False), b"tray", 300):
            time.sleep(0.2)
        assert quit_running(wait_s=20) == 0
        assert app.wait(15) == 0
    finally:
        if app.poll() is None:
            app.kill()


def test_quit_with_nothing_running_returns_at_once(qapp):
    from music_scout.app.__main__ import quit_running
    t = time.monotonic()
    assert quit_running(wait_s=5) == 0 and time.monotonic() - t < 3


# ---- the command line the installer uses -------------------------------------------------------------------

def test_version_and_cleanup_commands(capsys, monkeypatch):
    from music_scout.app import __main__ as M
    assert M.main(["x", "--version"]) == 0 and capsys.readouterr().out.strip() == VERSION
    got = []
    monkeypatch.setattr(uninstall, "cleanup", lambda delete_data: got.append(delete_data) or [])
    assert M.main(["x", "--uninstall-cleanup"]) == 0 and M.main(["x", "--uninstall-cleanup", "--delete-data"]) == 0
    assert got == [False, True]


def test_app_id_only_for_the_installed_windows_app():
    from music_scout.app.__main__ import set_app_id
    assert set_app_id(False, frozen=False, platform="win32") is None      # from source: Windows calls it Python
    assert set_app_id(False, frozen=True, platform="linux") is None
    if sys.platform == "win32":
        assert set_app_id(False, frozen=True, platform="win32") == APP_USER_MODEL_ID


# ---- uninstalling --------------------------------------------------------------------------------------------

class FakeRegistry:
    def __init__(self, value="x"):
        self.value = value

    def get(self):
        return self.value

    def set(self, v):
        self.value = v

    def delete(self):
        self.value = None


class Vaults:
    def __init__(self):
        from music_scout.vault import MemoryVault
        self.by_service = {}
        self.make = lambda paths: self.by_service.setdefault(paths.vault_service, MemoryVault())


def _setup_homes(tmp_path):
    from music_scout.auth import TokenStore
    from music_scout.runner import DISCOGS_KEY
    live = tmp_path / "Music Scout"
    test = tmp_path / "Music Scout (Test)"
    for h, cid in ((live, "a" * 32), (test, "b" * 32)):
        for d in ("data", "reports", "cache"):
            (h / d).mkdir(parents=True)
            (h / d / "f.json").write_text("{}")
        (h / "settings.json").write_text(json.dumps({"spotify_client_id": cid}))
        for f in ("app.json", "schedule.json", "updates.json", "app.json.bak"):
            (h / f).write_text("{}")
    (test / "TEST-MODE.txt").write_text("x")
    (live / "my notes.txt").write_text("mine")       # something you put there yourself
    vaults = Vaults()
    from music_scout.paths import Paths
    for p, cid in ((Paths(live), "a" * 32), (Paths(test, test=True), "b" * 32)):
        v = vaults.make(p)
        v.set(TokenStore(v, cid).key, "{}")
        v.set(DISCOGS_KEY, "tok")
    return live, test, vaults


def test_uninstall_keeps_your_data_unless_asked_and_always_forgets_sign_ins(tmp_path):
    live, test, vaults = _setup_homes(tmp_path)
    reg = FakeRegistry()
    env = {"MUSIC_SCOUT_HOME": str(live)}
    assert uninstall.cleanup(False, environ=env, platform="win32", registry=reg, make_vault=vaults.make) == []
    assert reg.value is None                                               # no longer starts at login
    assert all(not v._data for v in vaults.by_service.values())            # Live's and Test's sign-ins gone
    assert (live / "data" / "f.json").exists() and (test / "settings.json").exists()   # data kept

    assert uninstall.cleanup(True, environ=env, platform="win32", registry=reg, make_vault=vaults.make) == []
    assert not test.exists()                                               # nothing else was in it
    assert sorted(p.name for p in live.iterdir()) == ["my notes.txt"]       # only what Music Scout made is deleted


def test_uninstall_removes_the_login_entry_on_mac_and_linux_too(tmp_path):
    for platform, rel in (("darwin", "Library/LaunchAgents/com.musicscout.app.plist"),
                          ("linux", ".config/autostart/music-scout.desktop")):
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x")
        uninstall.cleanup(False, environ={"MUSIC_SCOUT_HOME": str(tmp_path / "ms")}, platform=platform,
                          home=tmp_path, make_vault=Vaults().make)
        assert not f.exists()


def test_uninstall_goes_on_when_a_step_fails(tmp_path):
    class Broken:
        def delete(self):
            raise OSError("registry locked")

    def no_vault(paths):
        raise RuntimeError("no password store")
    problems = uninstall.cleanup(False, environ={"MUSIC_SCOUT_HOME": str(tmp_path / "x")}, platform="win32",
                                 registry=Broken(), make_vault=no_vault)
    assert len(problems) == 3 and "registry locked" in problems[0]


def test_every_file_the_app_writes_in_its_folder_is_known_to_the_uninstaller():
    """A new file in the Music Scout folder must be added to uninstall.OWN_FILES, or Delete my data leaves it."""
    names = set()
    for f in (ROOT / "music_scout").rglob("*.py"):
        text = f.read_text(encoding="utf-8")
        names |= set(re.findall(r'(?:home|paths\.home|Path\(home\)|self\.home)\s*/\s*"([\w.-]+)"', text))
        names |= set(re.findall(r'^(?:STATE_FILE|TEST_MARKER)\s*=\s*"([\w.-]+)"', text, re.M))
    names |= {"settings.json", "app.json", "secrets.json"}
    names -= {"AppData", "Library", ".local", ".config"}   # under your user folder (paths.default_home), not ours
    assert names - set(uninstall.OWN_FILES) - set(uninstall.OWN_DIRS) == set()


# ---- the build files agree with the code ------------------------------------------------------------------

def test_installer_script_matches_the_app():
    iss = (PACKAGING / "installer.iss").read_text(encoding="utf-8")
    assert '#define AppGuid "10B36AB7-93C1-4AFB-A5AA-8339E370195B"' in iss     # never change: updates rely on it
    assert f'#define AppUserModelID "{APP_USER_MODEL_ID}"' in iss               # notifications say Music Scout
    assert '#define AppExe "Music Scout.exe"' in iss
    assert "PrivilegesRequired=lowest" in iss                                   # no administrator rights
    assert "--uninstall-cleanup" in iss and "--delete-data" in iss and "'--quit'" in iss
    assert "MB_DEFBUTTON2" in iss and "IDNO) = IDYES" in iss                    # keep my data unless you say so
    assert "ConfirmUninstall=Uninstall %1 from this computer?%n%n" in iss and "UninstallAppFullTitle=Uninstall %1" in iss   # the boxes' title bar
    for message in ("ConfirmUninstall=", "UninstalledAll="):                    # both saved sign-ins are removed: say so
        line = next(l for l in iss.splitlines() if l.startswith(message))
        assert "Spotify sign-in" in line and "Discogs token (if you added one)" in line
    assert "SelectTasksLabel2=Choose whether to also add a shortcut to the desktop, then click Install." in iss
    assert "(CurPageID = wpSelectTasks) then\n    WizardForm.NextButton.Caption := SetupMessage(msgButtonInstall)" in iss
    assert "AppPublisherURL={#Repo}" in iss and f'"https://github.com/{REPO}"' in iss


def test_pyinstaller_spec_bundles_what_the_app_reads():
    spec = (PACKAGING / "music_scout.spec").read_text(encoding="utf-8")
    assert 'name="Music Scout"' in spec and "console=False" in spec
    assert '"wizard_text.json"' in spec and '"wizard_images"' in spec
    from music_scout.app.wizard import TEXT_FILE
    assert TEXT_FILE.name == "wizard_text.json" and TEXT_FILE.parent.name == "app"


def test_icon_file_holds_every_size(tmp_path):
    sys.path.insert(0, str(PACKAGING))
    try:
        import make_icon
    finally:
        sys.path.remove(str(PACKAGING))
    data = make_icon.ico_bytes(make_icon.render((16, 256)))
    reserved, kind, count = struct.unpack("<HHH", data[:6])
    assert (reserved, kind, count) == (0, 1, 2)
    w0, h0, *_rest, size0, off0 = struct.unpack("<BBBBHHII", data[6:22])
    assert (w0, h0) == (16, 16) and data[off0:off0 + 8] == b"\x89PNG\r\n\x1a\n"
    w1 = data[22]
    assert w1 == 0                                  # 256 is written as 0
    committed = PACKAGING / "music-scout.ico"
    assert committed.exists() and committed.read_bytes()[:4] == b"\x00\x00\x01\x00"


def test_the_build_installs_what_it_runs():
    """GitHub's computers start with nothing: the build must install pytest itself (it runs the tests first)."""
    build_reqs = (PACKAGING / "requirements-build.txt").read_text(encoding="utf-8")
    assert re.search(r"^pytest==", build_reqs, re.M) and re.search(r"^pyinstaller==", build_reqs, re.M)
    assert "packaging\\requirements-build.txt" in (PACKAGING / "build.ps1").read_text(encoding="utf-8")


def test_build_files_read_the_version_from_one_place():
    ps1 = (PACKAGING / "build.ps1").read_text(encoding="utf-8")
    assert "music_scout.version" in ps1 and "/DAppVersion=" in ps1
    wf = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "build.ps1" in wf and "tags:" in wf and "v*" in wf
