"""Phase 4: scheduled runs, start at login, the tray, notifications, closing to the tray and one copy at a time.

Window tests run without a screen (QT_QPA_PLATFORM=offscreen) and use a stand-in tray and clock."""
import datetime as dt
import json
import os
import plistlib
import time
from types import SimpleNamespace

import pytest

from music_scout.app import autostart
from music_scout.app import schedule as S
from music_scout.app.prefs import AppPrefs
from music_scout.runner import RunOptions, RunOutcome
from music_scout.vault import MemoryVault
from music_scout.vetting import VERSION as CHECK_VERSION

from test_app import CID, ApiSpotify, ctx_for, home, services
from test_scout import TODAY

NOW = dt.datetime(2026, 12, 15, 16, 12)   # a Tuesday afternoon


def prefs(days=3, hour=9, **kw):
    p = AppPrefs()
    p.schedule_days, p.schedule_hour = days, hour
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def write_log(paths, created=(), picks=()):
    data = {"playlists": [{"id": f"p{i}", "created": c, "tracks": []} for i, c in enumerate(created)],
            "artists": {f"a{i}": {"name": f"A{i}", "recommended": list(d)} for i, d in enumerate(picks)}}
    (paths.data / "scout_log.json").write_text(json.dumps(data))


# ---- when it's due ----------------------------------------------------------------------------------------

def test_due_n_days_after_the_last_playlist_at_the_chosen_hour():
    st = S.ScheduleState()
    last = dt.date(2026, 12, 14)
    assert S.next_due(prefs(3, 9), last, st, NOW) == dt.datetime(2026, 12, 17, 9)
    assert S.next_due(prefs(7, 18), last, st, NOW) == dt.datetime(2026, 12, 21, 18)
    assert S.next_due(prefs(0), last, st, NOW) is None                         # off
    assert S.next_due(prefs(3, schedule_paused=True), last, st, NOW) is None  # paused
    assert not S.is_due(prefs(3), last, st, NOW)
    assert S.is_due(prefs(3), last, st, dt.datetime(2026, 12, 17, 9, 0))
    assert not S.is_due(prefs(3), last, st, dt.datetime(2026, 12, 17, 8, 59))


def test_a_missed_run_happens_once_on_waking_never_twice():
    p, st, last = prefs(1, 9), S.ScheduleState(), dt.date(2026, 12, 10)
    woke = dt.datetime(2026, 12, 15, 7, 30)        # asleep for days; before today's 9:00, so yesterday's is due
    assert S.is_due(p, last, st, woke)
    S.after_run(st, "", woke)                      # the catch-up run made a playlist
    assert not S.is_due(p, dt.date(2026, 12, 15), st, woke + dt.timedelta(hours=3))   # not again today
    assert S.next_due(p, dt.date(2026, 12, 15), st, woke) == dt.datetime(2026, 12, 16, 9)


def test_never_on_a_day_that_already_has_a_playlist():
    p, st = prefs(1, 9), S.ScheduleState()
    assert not S.is_due(p, NOW.date(), st, NOW)            # you made one yourself today
    st.last_run_day = NOW.date().isoformat()
    assert not S.is_due(p, dt.date(2026, 12, 1), st, NOW)  # a scheduled run finished today (nothing found, say)


def test_first_scheduled_playlist_waits_for_the_chosen_time():
    p, st = prefs(3, 9), S.ScheduleState()
    assert S.next_due(p, None, st, NOW) == dt.datetime(2026, 12, 16, 9)      # 4:12 PM: tomorrow, not straight away
    assert S.next_due(p, None, st, NOW.replace(hour=7)) == dt.datetime(2026, 12, 15, 9)
    assert S.keep_first_day(p, None, st, NOW) and st.first_day == "2026-12-16"
    later = dt.datetime(2026, 12, 16, 9, 1)
    assert not S.keep_first_day(p, None, st, later)                        # stays put as time passes
    assert S.is_due(p, None, st, later)
    assert S.keep_first_day(p, dt.date(2026, 12, 16), st, later) and st.first_day == ""   # forgotten once made


def test_a_failed_run_tries_again_hourly_then_tomorrow():
    p, st, last = prefs(1, 9), S.ScheduleState(), dt.date(2026, 12, 14)
    t = dt.datetime(2026, 12, 15, 9, 0)
    for n in range(S.MAX_TRIES):
        assert S.is_due(p, last, st, t), n
        S.after_run(st, "network", t, message="no internet")
        assert not S.is_due(p, last, st, t + dt.timedelta(minutes=59))
        t = t + dt.timedelta(minutes=60)
    assert st.tries == S.MAX_TRIES and st.last_problem == "no internet"
    assert not S.is_due(p, last, st, t)                                     # enough for today
    assert S.next_due(p, last, st, t) == dt.datetime(2026, 12, 16, 9)
    tomorrow = dt.datetime(2026, 12, 16, 9, 0)
    assert S.is_due(p, last, st, tomorrow)
    S.after_run(st, "", tomorrow)
    assert st.tries == 0 and st.retry_at == "" and st.last_problem == ""


def test_spotify_asking_to_wait_is_respected():
    st = S.ScheduleState()
    S.after_run(st, "ratelimit", NOW, retry_after=3 * 3600)
    assert dt.datetime.fromisoformat(st.retry_at) == NOW + dt.timedelta(seconds=3 * 3600 + 60)


def test_a_missing_sign_in_waits_until_you_sign_in():
    p, st, last = prefs(1, 9), S.ScheduleState(), dt.date(2026, 12, 14)
    S.after_run(st, "signin", NOW, message="sign in")
    assert st.needs_sign_in and not S.is_due(p, last, st, NOW + dt.timedelta(days=2))
    assert S.next_text(p, last, st, NOW) == "Waiting for you to sign in"
    S.signed_in_again(st)
    assert S.is_due(p, last, st, NOW)


def test_busy_and_stopped_runs():
    st = S.ScheduleState()
    S.after_run(st, "busy", NOW)                                            # your own run was going
    assert st.tries == 0 and dt.datetime.fromisoformat(st.retry_at) == NOW + dt.timedelta(minutes=5)
    S.after_run(st, "", NOW, cancelled=True, hour=9)                        # you pressed Stop
    assert st.retry_at == "2026-12-16T09:00:00" and st.last_run_day == ""


def test_last_playlist_day_reads_the_learning_log(tmp_path):
    p = home(tmp_path, "h")
    assert S.last_playlist_day(p.data) is None
    write_log(p, created=["2026-12-01"], picks=[["2026-11-20", "2026-12-05"]])   # playlist deleted in Spotify
    assert S.last_playlist_day(p.data) == dt.date(2026, 12, 5)
    (p.data / "scout_log.json").write_text("{broken")
    assert S.last_playlist_day(p.data) is None


def test_state_file_is_checked_when_read(tmp_path):
    (tmp_path / S.STATE_FILE).write_text(json.dumps({"tries": True, "retry_at": 5, "last_problem": "x" * 999,
                                                     "needs_sign_in": "yes", "plays_checked": "2026-12-15T09:00"}))
    st = S.ScheduleState.load(tmp_path)
    assert st.tries == 0 and st.retry_at == "" and len(st.last_problem) == 300 and st.needs_sign_in is False
    assert st.plays_checked == "2026-12-15T09:00"
    st.save(tmp_path)
    assert S.ScheduleState.load(tmp_path) == st


def test_daily_play_check_timing():
    st = S.ScheduleState()
    assert S.plays_due(prefs(), st, NOW) and not S.plays_due(prefs(play_check=False), st, NOW)
    st.plays_tried = NOW.isoformat()
    assert not S.plays_due(prefs(), st, NOW + dt.timedelta(minutes=30))        # a failed try waits an hour
    assert S.plays_due(prefs(), st, NOW + dt.timedelta(minutes=61))
    st.plays_checked = NOW.isoformat()
    assert not S.plays_due(prefs(), st, NOW + dt.timedelta(hours=19))
    assert S.plays_due(prefs(), st, NOW + dt.timedelta(hours=20, minutes=1))


def test_words_for_the_schedule():
    assert [S.hour_text(h) for h in (5, 9, 12, 13, 23)] == ["5:00 AM", "9:00 AM", "12:00 PM", "1:00 PM", "11:00 PM"]
    assert S.when_text(dt.datetime(2026, 12, 17, 9), NOW) == "Thu, Dec 17 at 9:00 AM"
    assert S.when_text(dt.datetime(2026, 12, 16, 9), NOW) == "Tomorrow at 9:00 AM"
    assert S.in_sentence("Thu, Dec 17 at 9:00 AM") == "on Thu, Dec 17 at 9:00 AM"
    assert S.in_sentence("Today at 6:00 PM") == "today at 6:00 PM" and S.in_sentence("Paused") == ""
    assert S.retry_text(dt.datetime(2026, 12, 15, 17, 12), NOW) == " It'll try again at 5:12 PM."
    assert S.retry_text(dt.datetime(2026, 12, 16, 9), NOW) == " It'll try again tomorrow at 9:00 AM."
    st, last = S.ScheduleState(), dt.date(2026, 12, 14)
    assert S.next_text(prefs(0), last, st, NOW) == "Only when you press Run"
    assert S.next_text(prefs(3, schedule_paused=True), last, st, NOW) == "Paused"
    assert S.next_text(prefs(3), last, st, NOW) == "Thu, Dec 17 at 9:00 AM"
    assert S.last_text(last, NOW) == "Yesterday" and S.last_text(None, NOW) == "None yet"
    assert S.plays_text(prefs(play_check=False), st, NOW) == "Off" and S.plays_text(prefs(), st, NOW) == "Not yet"


def test_schedule_prefs_are_kept_and_checked(tmp_path):
    f = tmp_path / "app.json"
    p = AppPrefs()
    p.schedule_days, p.schedule_hour, p.schedule_paused, p.close_action, p.play_check = 7, 18, True, "tray", False
    p.save(f)
    q = AppPrefs.load(f)
    assert (q.schedule_days, q.schedule_hour, q.schedule_paused, q.close_action, q.play_check) == (7, 18, True, "tray", False)
    f.write_text(json.dumps({"schedule_hour": 3, "close_action": "explode", "schedule_paused": "yes"}))
    q = AppPrefs.load(f)
    assert (q.schedule_hour, q.close_action, q.schedule_paused) == (9, "ask", False)


# ---- start at login ----------------------------------------------------------------------------------------

class FakeRegistry:
    def __init__(self):
        self.value = None

    def get(self):
        return self.value

    def set(self, v):
        self.value = v

    def delete(self):
        self.value = None


def test_login_command_for_a_checkout_and_a_packaged_app(tmp_path):
    assert autostart.command(frozen=True, executable=r"C:\Apps\Music Scout\MusicScout.exe") == \
        [r"C:\Apps\Music Scout\MusicScout.exe", "--tray"]
    py = tmp_path / "python.exe"
    py.write_text("")
    (tmp_path / "pythonw.exe").write_text("")                     # no console window at login
    cmd = autostart.command(frozen=False, executable=str(py), script=tmp_path / "scout_app.py")
    assert cmd == [str(tmp_path / "pythonw.exe"), str(tmp_path / "scout_app.py"), "--tray"]


def test_windows_login_entry_is_added_kept_current_and_removed():
    reg = FakeRegistry()
    cmd = [r"C:\Program Files\Music Scout\MusicScout.exe", "--tray"]
    assert autostart.sync(True, cmd=cmd, platform="win32", registry=reg) is None
    assert reg.value == r'"C:\Program Files\Music Scout\MusicScout.exe" --tray'
    moved = [r"D:\MusicScout.exe", "--tray"]
    autostart.sync(True, cmd=moved, platform="win32", registry=reg)
    assert reg.value == r"D:\MusicScout.exe --tray"                 # follows the app if it moved
    autostart.sync(False, platform="win32", registry=reg)
    assert reg.value is None
    autostart.sync(True, test=True, cmd=cmd, platform="win32", registry=reg)
    assert reg.value is None                                         # Test mode never starts at login


def test_mac_and_linux_login_entries(tmp_path):
    cmd = ["/Applications/Music Scout.app/Contents/MacOS/Music Scout", "--tray"]
    autostart.sync(True, cmd=cmd, platform="darwin", home=tmp_path)
    plist = plistlib.loads((tmp_path / "Library/LaunchAgents/com.musicscout.app.plist").read_bytes())
    assert plist["ProgramArguments"] == cmd and plist["RunAtLoad"] is True
    autostart.sync(False, platform="darwin", home=tmp_path)
    assert not (tmp_path / "Library/LaunchAgents/com.musicscout.app.plist").exists()
    os.environ.pop("XDG_CONFIG_HOME", None)
    autostart.sync(True, cmd=["/opt/ms/run", "--tray"], platform="linux", home=tmp_path)
    text = (tmp_path / ".config/autostart/music-scout.desktop").read_text()
    assert 'Exec="/opt/ms/run" "--tray"' in text


def test_a_login_entry_that_cant_be_written_says_so():
    class Locked(FakeRegistry):
        def set(self, v):
            raise PermissionError(13, "Access is denied")
    msg = autostart.sync(True, cmd=["x"], platform="win32", registry=Locked())
    assert msg and "starts when you log in" in msg and "Access is denied" in msg


# ---- scheduled runs never sign in by themselves, and say why they stopped ---------------------------------

def test_a_scheduled_run_never_opens_the_browser(tmp_path):
    from music_scout.app.job import run_job
    api = ApiSpotify(signed_in=False)
    opened = []
    api.sign_in = lambda *a, **k: opened.append(1)
    out = run_job(ctx_for(home(tmp_path, "h")), RunOptions(), log=lambda *_: None, today=TODAY,
                  make_spotify=lambda public, log: api, make_services=services, interactive=False)
    assert out.code == 1 and out.kind == "signin" and not opened and "Sign in again" in out.message


def test_run_outcomes_say_what_kind_of_problem(tmp_path):
    from music_scout.app.job import run_job
    from music_scout.spotify import SpotifyRateLimited
    ok = run_job(ctx_for(home(tmp_path, "a")), RunOptions(), log=lambda *_: None, today=TODAY,
                 make_spotify=lambda public, log: ApiSpotify(), make_services=services)
    assert ok.code == 0 and ok.kind == "" and ok.playlist_url

    class Blocked(ApiSpotify):
        def _req(self, method, path, **kw):
            if "/me/top/artists" in path:
                raise SpotifyRateLimited(7200)
            return super()._req(method, path, **kw)
    out = run_job(ctx_for(home(tmp_path, "b")), RunOptions(), log=lambda *_: None, today=TODAY,
                  make_spotify=lambda public, log: Blocked(), make_services=services)
    assert out.kind == "ratelimit" and out.code == 2


def test_daily_play_check_notes_plays_and_is_quiet_about_problems(tmp_path):
    from music_scout.app.job import play_check_job
    from music_scout.runner import run_lock
    p = home(tmp_path, "h")
    ctx = ctx_for(p)
    done, what = play_check_job(ctx, today=TODAY, make_spotify=lambda public, log: ApiSpotify())
    assert done and "Scout artists you played" in what and (p.data / "scout_log.json").exists()
    assert play_check_job(ctx, make_spotify=lambda public, log: ApiSpotify(signed_in=False)) == (False, "not signed in")
    with run_lock(p):
        assert play_check_job(ctx, make_spotify=lambda public, log: ApiSpotify()) == (False, "a run is going")

    class Broken(ApiSpotify):
        def recent_plays(self):
            raise ValueError("token=abcdefghijklmnop broke")
    done, what = play_check_job(ctx, make_spotify=lambda public, log: Broken())
    assert not done and "abcdefghijklmnop" not in what                     # never shows a secret


# ---- the window: tray, notifications, closing ---------------------------------------------------------------
pyside = pytest.importorskip("PySide6")


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def no_modal_dialogs(monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    for name in ("information", "warning", "critical", "question"):
        monkeypatch.setattr(QMessageBox, name, staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))


class FakeTray:
    def __init__(self, win):
        self.notes, self.shown, self.state = [], False, {}

    def update(self, **kw):
        self.state = kw

    def notify(self, title, text, on_click=None):
        self.notes.append((title, text, on_click))

    def show(self):
        self.shown = True

    def hide(self):
        self.shown = False


def _pump(qapp, until, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not until():
        qapp.processEvents()
        time.sleep(0.01)


@pytest.fixture
def win(tmp_path, qapp, monkeypatch):
    from music_scout.app.window import MainWindow
    p = home(tmp_path, "h")
    ctx = ctx_for(p)
    ctx.tokens = lambda: SimpleNamespace(signed_in=lambda: True, clear=lambda: None)
    ctx.prefs.schedule_days, ctx.prefs.schedule_hour = 1, 9
    write_log(p, created=["2026-12-14"])
    w = MainWindow(ctx, make_tray=FakeTray)
    w.background.clock = lambda: NOW
    w.background.state.recheck_version = CHECK_VERSION   # the background re-check has its own tests
    w.jobs = []
    yield w
    w._quitting = True
    w.close()
    w.deleteLater()


def _fake_run(w, monkeypatch, outcome):
    import music_scout.app.window as win_mod

    def job(ctx, opts, interactive=True, **kw):
        w.jobs.append((opts.dry_run, interactive))
        return outcome
    monkeypatch.setattr(win_mod, "run_job", job)


def test_a_due_playlist_is_made_in_the_background_and_announced(win, qapp, monkeypatch):
    _fake_run(win, monkeypatch, RunOutcome(playlist_url="https://open.spotify.com/playlist/x", picks=25, tracks=50))
    win.background.tick()                                       # due: yesterday's playlist + 1 day, 9:00 AM
    _pump(qapp, lambda: not win.running)
    assert win.jobs == [(False, False)]                         # a real run, never opening the browser
    title, text, click = win.tray.notes[-1]
    assert title == "Your new playlist is ready" and text == "Scout: Dec 15, 2026 · 25 artists, 50 songs"
    assert click == win.open_today
    assert win.background.state.last_run_day == "2026-12-15"
    win.background.tick()                                       # the same day again: nothing
    _pump(qapp, lambda: not win.running, 0.3)
    assert len(win.jobs) == 1
    assert "Tomorrow at 9:00 AM" in win.next_label.text()


def test_a_problem_is_announced_with_when_it_tries_again(win, qapp, monkeypatch):
    _fake_run(win, monkeypatch, RunOutcome(code=2, kind="network", message="offline"))
    win.background.tick()
    _pump(qapp, lambda: not win.running)
    title, text, click = win.tray.notes[-1]
    assert title == "Music Scout couldn't make your playlist"
    assert text.endswith("It'll try again at 5:12 PM.")
    assert win.background.badge and win.tray.state["badge"]
    assert win.tray.state["line"] == "Needs your attention. Click for details."
    win.open_window()                                           # you looked: the dot goes
    assert not win.background.badge and not win.tray.state["badge"]
    assert win.pages["settings"].schedule_problem.text() == "Last scheduled run: offline"


def test_an_expired_sign_in_sends_you_to_settings_and_waits(win, qapp, monkeypatch):
    _fake_run(win, monkeypatch, RunOutcome(code=1, kind="signin", message="sign in"))
    win.background.tick()
    _pump(qapp, lambda: not win.running)
    title, text, click = win.tray.notes[-1]
    assert "Sign in again" in text and click == win.open_settings
    signed = {"now": False}
    win.ctx.tokens = lambda: SimpleNamespace(signed_in=lambda: signed["now"], clear=lambda: None)
    win.background.tick()
    assert len(win.jobs) == 1                                   # still waiting
    signed["now"] = True
    _fake_run(win, monkeypatch, RunOutcome(playlist_url="https://open.spotify.com/playlist/y", picks=1, tracks=2))
    win.background.tick()                                       # signed in again: it goes ahead
    _pump(qapp, lambda: not win.running)
    assert len(win.jobs) == 2 and win.jobs[-1] == (False, False)


def test_test_mode_scheduled_runs_make_only_the_report(tmp_path, qapp, monkeypatch):
    from music_scout.app.job import AppContext
    from music_scout.app.window import MainWindow
    from music_scout.paths import Paths
    p = Paths(tmp_path / "S (Test)", test=True).ensure()
    ctx = AppContext.load(p, environ={"SPOTIFY_CLIENT_ID": CID})
    ctx.vault = MemoryVault()
    ctx.tokens = lambda: SimpleNamespace(signed_in=lambda: True, clear=lambda: None)
    ctx.prefs.schedule_days = 1
    write_log(p, created=["2026-12-14"])
    w = MainWindow(ctx, make_tray=FakeTray)
    w.background.clock = lambda: NOW
    w.background.state.recheck_version = CHECK_VERSION
    w.jobs = []
    _fake_run(w, monkeypatch, RunOutcome(picks=3, tracks=6))
    w.background.tick()
    _pump(qapp, lambda: not w.running)
    assert w.jobs == [(True, False)] and w.tray.notes[-1][0] == "Your test report is ready"
    w._quitting = True
    w.close()


def test_daily_play_check_runs_quietly(win, qapp):
    win.ctx.prefs.schedule_days = 0                             # no schedule: the play check still runs
    calls = []
    win.background._play_check = lambda ctx: calls.append(1) or (True, "ok")
    win.background.tick()
    _pump(qapp, lambda: win.background.plays_worker is None)
    assert calls == [1] and win.background.state.plays_checked == NOW.isoformat() and not win.tray.notes
    win.background.tick()                                       # once a day
    _pump(qapp, lambda: win.background.plays_worker is None, 0.3)
    assert calls == [1]


def test_pause_from_the_tray(win, qapp):
    win.toggle_pause()
    assert win.ctx.prefs.schedule_paused and win.tray.state["paused"]
    assert not win.pages["settings"].paused_box.isHidden()
    assert "Paused" in win.next_label.text()
    win.toggle_pause()
    assert not win.ctx.prefs.schedule_paused and win.pages["settings"].paused_box.isHidden()


def test_closing_asks_once_then_keeps_running_in_the_tray(win, qapp, monkeypatch):
    asked = []
    monkeypatch.setattr(type(win), "_ask_close", lambda self: asked.append(1) or self.ctx.prefs.__setattr__(
        "close_action", "tray") or "tray")
    win.ctx.prefs.schedule_days = 3
    win.show()
    win.close()
    assert asked == [1] and not win.isVisible() and win.ctx.prefs.close_action == "tray"
    assert win.tray.notes[-1][0] == "Music Scout is still running"
    assert win.tray.notes[-1][1].startswith("It'll make your next playlist on Thu, Dec 17 at 9:00 AM. To close it")
    saved = AppPrefs.load(win.ctx.paths.app_prefs)
    assert saved.close_action == "tray" and saved.tray_tip_shown
    win.open_window()
    win.close()
    assert asked == [1] and len([n for n in win.tray.notes if n[0] == "Music Scout is still running"]) == 1


def test_closing_can_quit_and_cancel(win, qapp, monkeypatch):
    from PySide6.QtWidgets import QApplication
    quits = []
    monkeypatch.setattr(QApplication, "quit", staticmethod(lambda: quits.append(1)))
    monkeypatch.setattr(type(win), "_ask_close", lambda self: None)
    win.ends_app = True
    win.show()
    win.close()
    assert win.isVisible()                                      # Cancel: nothing happens
    monkeypatch.setattr(type(win), "_ask_close", lambda self: "quit")
    win.close()
    _pump(qapp, lambda: quits, 1.0)
    assert not win.isVisible() and quits and not win.tray.shown


def test_the_close_question_itself(win, qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    seen = {}

    def run(box):
        seen["text"] = box.text() + " " + box.informativeText()
        seen["remember"] = box.checkBox().isChecked()
        keep = next(b for b in box.buttons() if b.text() == "Keep running in the tray")
        keep.click()
        return 0
    monkeypatch.setattr(QMessageBox, "exec", run)
    assert win._ask_close() == "tray"
    assert "Keep Music Scout running?" in seen["text"] and "Next playlist:" in seen["text"] and seen["remember"]
    assert win.ctx.prefs.close_action == "tray"


def test_the_real_tray_menu(tmp_path, qapp):
    from music_scout.app.tray import Tray, app_icon
    from music_scout.app.window import MainWindow
    w = MainWindow(ctx_for(home(tmp_path, "h")))
    calls = []
    for name in ("open_window", "run_from_tray", "preview_from_tray", "toggle_pause", "quit_app"):
        setattr(w, name, lambda n=name: calls.append(n))
    t = Tray(w)
    t.update(line="Next playlist: Thu, Dec 17 at 9:00 AM", schedule_on=True, paused=False, running=False, badge=True)
    assert t.sub_act.text() == "Next playlist: Thu, Dec 17 at 9:00 AM" and "Music Scout" in t.icon.toolTip()
    for act in (t.open_act, t.run_act, t.preview_act, t.pause_act, t.quit_act):
        act.trigger()
    assert calls == ["open_window", "run_from_tray", "preview_from_tray", "toggle_pause", "quit_app"]
    t.update(line="", schedule_on=True, paused=True, running=True, badge=False)
    assert t.pause_act.text() == "Resume schedule" and not t.run_act.isEnabled()
    clicked = []
    t.notify("Title", "Text", lambda: clicked.append("x"))
    t._message_clicked()
    assert clicked == ["x"]
    assert not app_icon().isNull() and not app_icon(badge=True).isNull()
    w._quitting = True
    w.close()


_KEEP = []


def test_one_copy_at_a_time(qapp, tmp_path):
    """A second start, as its own program (as it really is), brings up the first and gets an answer."""
    import subprocess
    import sys
    from music_scout.app.instance import SingleInstance, server_name, tell_running
    name = server_name(test=True) + f"-pytest-{os.getpid()}"
    assert not tell_running(name, timeout_ms=200)
    first = SingleInstance(name)
    got = []
    first.asked.connect(got.append)
    code = ("import sys; from PySide6.QtCore import QCoreApplication; app = QCoreApplication([]); "
            "from music_scout.app.instance import tell_running; "
            f"sys.exit(0 if tell_running({name!r}) else 3)")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    second = subprocess.Popen([sys.executable, "-c", code], cwd=root,
                              env={**os.environ, "QT_QPA_PLATFORM": "offscreen"})
    end = time.monotonic() + 20
    while time.monotonic() < end and second.poll() is None:
        qapp.processEvents()
        time.sleep(0.01)
    qapp.processEvents()
    assert second.returncode == 0 and got == ["show"]
    first.close()
    _KEEP.append(first)   # the app keeps it until it quits; deleting it mid-suite isn't what the app does
    assert "-live" in server_name(False) and "-test" in server_name(True)
    assert server_name(False).endswith(os.environ["MUSIC_SCOUT_INSTANCE_SUFFIX"])   # never your real Music Scout


def test_settings_schedule_is_saved_and_login_entry_follows(win, qapp, monkeypatch):
    synced = []
    monkeypatch.setattr(autostart, "sync", lambda want, test=False, **k: synced.append((want, test)))
    s = win.pages["settings"]
    s.refresh()
    s.often.buttons["7"].click()
    s.hour.setCurrentIndex(s.hour.findData(18))
    s.login.setChecked(True)
    s.close_action.setCurrentIndex(s.close_action.findData("quit"))
    s.play_check.setChecked(False)
    s._save()
    p = AppPrefs.load(win.ctx.paths.app_prefs)
    assert (p.schedule_days, p.schedule_hour, p.start_at_login, p.close_action, p.play_check) == (7, 18, True, "quit", False)
    assert synced[-1] == (True, False)
    assert s.next_run.text() == "Mon, Dec 21 at 6:00 PM" and s.plays_at.text() == "Off"


def test_a_scheduled_run_doesnt_take_over_the_page_youre_on(win, qapp, monkeypatch):
    import threading
    gate = threading.Event()
    import music_scout.app.window as win_mod

    def job(ctx, opts, interactive=True, **kw):
        gate.wait(5)
        return RunOutcome(playlist_url="https://open.spotify.com/playlist/z", picks=2, tracks=4)
    monkeypatch.setattr(win_mod, "run_job", job)
    win.go("settings")
    win.background.tick()
    assert win.running and win.stack.currentWidget() is win.pages["settings"]
    assert win.next_label.text() == "Making a playlist now…"
    gate.set()
    _pump(qapp, lambda: not win.running)
    assert win.stack.currentWidget() is win.pages["settings"]
    assert win.next_label.text().startswith("Next playlist: ")
