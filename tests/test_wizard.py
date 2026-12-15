"""Phase 3: the setup wizard, making a preview into the playlist, and the wizard's sign-in.

Window tests run without a screen (QT_QPA_PLATFORM=offscreen)."""
import datetime as dt
import json
import os
import time
from pathlib import Path

import pytest

from music_scout.auth import SignInError
from music_scout.runner import RunOptions, RunOutcome
from music_scout.spotify import SpotifyError
from music_scout.vault import MemoryVault

from test_app import CID, ApiSpotify, ctx_for, home, services
from test_scout import TODAY

GOOD_ID = "3f9a1c2e7b4d4e8f9a0b1c2d3e4f5a6b"


# ---- making a preview into the playlist ------------------------------------------------------------------

def _preview(paths, api):
    from music_scout.app.job import run_job
    return run_job(ctx_for(paths), RunOptions(dry_run=True), log=lambda *_: None, today=TODAY,
                   make_spotify=lambda public, log: api, make_services=services)


def test_a_published_preview_is_exactly_what_a_run_would_have_made(tmp_path):
    from music_scout.app.job import publish_job, run_job
    a, b = home(tmp_path, "run"), home(tmp_path, "preview")
    api_a = ApiSpotify()
    run = run_job(ctx_for(a), RunOptions(), log=lambda *_: None, today=TODAY,
                  make_spotify=lambda public, log: api_a, make_services=services)
    api_b = ApiSpotify()
    prev = _preview(b, api_b)
    assert prev.code == 0 and prev.picks > 0 and not api_b.playlists         # a preview makes no playlist
    out = publish_job(ctx_for(b), RunOptions(), prev.result, log=lambda *_: None, today=TODAY,
                      make_spotify=lambda public, log: api_b)
    assert out.code == 0 and out.playlist_url and out.picks == run.picks
    assert [p["uris"] for p in api_b.playlists.values()] == [p["uris"] for p in api_a.playlists.values()]
    assert out.report.read_text(encoding="utf-8") == run.report.read_text(encoding="utf-8")
    assert json.loads((b.data / "scout_log.json").read_text()) == json.loads((a.data / "scout_log.json").read_text())
    assert sorted(r.name for r in b.reports.glob("*.md")) == [f"scout-{TODAY}-preview.md", f"scout-{TODAY}.md"]


def test_a_preview_is_made_into_a_playlist_only_once(tmp_path):
    from music_scout.app.job import publish_job
    p = home(tmp_path, "h")
    api = ApiSpotify()
    prev = _preview(p, api)
    first = publish_job(ctx_for(p), RunOptions(), prev.result, log=lambda *_: None, today=TODAY,
                        make_spotify=lambda public, log: api)
    again = publish_job(ctx_for(p), RunOptions(), prev.result, log=lambda *_: None, today=TODAY,
                        make_spotify=lambda public, log: api)
    assert first.code == 0 and again.code == 1 and "already has" in again.message
    assert len(api.playlists) == 1


def test_publish_with_nothing_to_publish_explains(tmp_path):
    from music_scout.app.job import publish_job
    from music_scout.pipeline import Result
    p = home(tmp_path, "h")
    for result in (None, Result()):
        out = publish_job(ctx_for(p), RunOptions(), result, log=lambda *_: None, today=TODAY,
                          make_spotify=lambda public, log: ApiSpotify())
        assert out.code == 1 and "no preview" in out.message


def test_publish_never_raises(tmp_path):
    from music_scout.app.job import publish_job
    p = home(tmp_path, "h")
    prev = _preview(p, ApiSpotify())

    class Broken(ApiSpotify):
        def _req(self, method, path, **kw):
            if method == "POST":
                raise RuntimeError("token=abcdefghijklmnop broke")
            return super()._req(method, path, **kw)
    out = publish_job(ctx_for(p), RunOptions(), prev.result, log=lambda *_: None, today=TODAY,
                      make_spotify=lambda public, log: Broken())
    assert out.code == 2 and "abcdefghijklmnop" not in out.message


# ---- the wizard's sign-in --------------------------------------------------------------------------------

class SignSpotify(ApiSpotify):
    def __init__(self, sign_error=None, me=None, me_error=None):
        super().__init__(signed_in=False)
        self.sign_error, self.me_answer, self.me_error = sign_error, me, me_error

    def sign_in(self, force=False, should_stop=None):
        if self.sign_error:
            raise self.sign_error
        self._signed = True

    def me(self):
        if self.me_error:
            raise self.me_error
        return self.me_answer or {"id": "me"}


@pytest.mark.parametrize("spotify, kind, name", [
    (SignSpotify(me={"id": "x", "display_name": "Sergio"}), "ok", "Sergio"),
    (SignSpotify(me={"id": "sergio99"}), "ok", "sergio99"),
    (SignSpotify(me_error=SpotifyError("GET /me -> 403: Check settings on developer.spotify.com/dashboard, the "
                                       "user may not be registered.")), "not_allowed", ""),
    (SignSpotify(sign_error=SignInError("The Spotify sign-in was declined, so Music Scout can't read your library.")),
     "declined", ""),
    (SignSpotify(sign_error=SignInError("The Spotify sign-in was stopped before it finished.")), "declined", ""),
    (SignSpotify(sign_error=SignInError("No reply from Spotify within 5 minutes, so the sign-in was stopped.")),
     "no_reply", ""),
    (SignSpotify(sign_error=SignInError("Couldn't listen on 127.0.0.1:8888 for the Spotify sign-in")), "error", ""),
    (SignSpotify(me_error=SpotifyError("GET /me -> 500: oops")), "ok", ""),     # signed in; the name can wait
])
def test_wizard_sign_in_names_each_outcome(tmp_path, spotify, kind, name):
    from music_scout.app.job import wizard_sign_in
    res = wizard_sign_in(ctx_for(home(tmp_path, "h")), log=lambda *_: None, make_spotify=lambda public, log: spotify)
    assert res.kind == kind and res.name == name


def test_discogs_token_is_checked_and_kept_in_the_password_store(tmp_path):
    from music_scout.app.job import save_discogs_token
    from music_scout.runner import DISCOGS_KEY
    ctx = ctx_for(home(tmp_path, "h"))
    assert save_discogs_token(ctx, "has spaces in it") and ctx.vault.get(DISCOGS_KEY) is None
    assert save_discogs_token(ctx, "") and save_discogs_token(ctx, "x" * 201)
    assert save_discogs_token(ctx, "  AbCdEf1234567890abcdef1234567890abcdEF12 ") is None
    assert ctx.vault.get(DISCOGS_KEY) == "AbCdEf1234567890abcdef1234567890abcdEF12"


def test_schedule_and_setup_choices_are_kept(tmp_path):
    from music_scout.app.prefs import AppPrefs
    f = tmp_path / "app.json"
    p = AppPrefs()
    assert (p.schedule_days, p.start_at_login, p.setup_done) == (0, False, False)
    p.schedule_days, p.start_at_login, p.setup_done = 3, True, True
    p.save(f)
    q = AppPrefs.load(f)
    assert (q.schedule_days, q.start_at_login, q.setup_done) == (3, True, True)
    f.write_text(json.dumps({"schedule_days": 5, "start_at_login": "yes", "setup_done": 1}))
    q = AppPrefs.load(f)
    assert (q.schedule_days, q.start_at_login, q.setup_done) == (0, False, False)   # unknown values ignored


def test_who_sees_the_wizard(tmp_path):
    from music_scout.app.job import AppContext
    from music_scout.app.wizard import needs_setup
    p = home(tmp_path, "h")
    fresh = AppContext.load(p, environ={})
    fresh.vault = MemoryVault()
    assert needs_setup(fresh)                          # nothing set up
    ctx = ctx_for(p)
    assert needs_setup(ctx)                            # a Client ID, but not signed in
    ctx.tokens().save_token_to_cache({"access_token": "a", "refresh_token": "r", "expires_at": 0,
                                      "scope": "user-top-read", "token_type": "Bearer", "expires_in": 3600})
    assert not needs_setup(ctx)                        # set up before the wizard existed
    fresh.prefs.setup_done = True
    assert not needs_setup(fresh)                      # finished it once: Settings › Run setup again


def test_wizard_text_has_every_step_and_message():
    from music_scout.app.wizard import load_text
    t = load_text()
    keys = [s["key"] for s in t["steps"]]
    assert keys == ["welcome", "dashboard", "create", "client_id", "sign_in", "discogs", "schedule", "preview"]
    for s in t["steps"]:
        assert s["heading"] and s["intro"] and s["rail"]
    assert set(t["steps"][4]["errors"]) >= {"redirect", "client", "not_allowed", "declined", "no_reply", "error"}
    assert t["dashboard_url"].startswith("https://")
    assert all(d in (0, 1, 3, 7) for d, *_ in t["steps"][6]["choices"])


@pytest.mark.parametrize("value, ok", [("", None), (GOOD_ID, True), (GOOD_ID.upper(), True), (" " + GOOD_ID + " ", True),
                                       (GOOD_ID[:-2], False), (GOOD_ID + "00", False), ("g" * 32, False),
                                       (GOOD_ID[:-1] + "-", False)])
def test_client_id_is_checked_as_you_type(value, ok):
    from music_scout.app.wizard import client_id_message, load_text
    msg, got = client_id_message(load_text()["steps"][3], value)
    assert got is ok and (msg or ok is None)


# ---- the wizard window -----------------------------------------------------------------------------------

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


def _pump(qapp, until=None, seconds=3.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        qapp.processEvents()
        if until is not None and until():
            return True
        time.sleep(0.01)
    return until is None


@pytest.fixture
def make_wizard(tmp_path, qapp, monkeypatch):
    import music_scout.app.wizard as WZ
    from music_scout.app.job import AppContext
    made = []
    monkeypatch.setattr(WZ, "open_link", lambda url: made.append(("link", url)))

    def make(environ=None, **kw):
        p = home(tmp_path, f"h{len(made)}")
        ctx = AppContext.load(p, environ=environ or {})
        ctx.vault = MemoryVault()
        closed = []
        w = WZ.SetupWizard(ctx, on_close=closed.append, **kw)
        w.show()
        made.append(w)
        w.closed_calls = closed
        return w
    yield make
    for w in made:
        if hasattr(w, "close"):
            w._on_close = None
            w.close()
            w.deleteLater()
    from PySide6.QtCore import QCoreApplication, QEvent
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_steps_open_in_order_and_unlock_as_you_go(make_wizard, qapp):
    w = make_wizard()
    assert w.step == 1 and w.next_btn.text() == "Get started" and not w.back_btn.isEnabled()
    w.go(5)
    assert w.step == 1                                      # can't jump ahead
    w.next(); w.next(); w.next()
    assert w.step == 4 and not w.next_btn.isEnabled() and "valid Client ID" in w.foot_note.text()
    w.id_box.setText(GOOD_ID[:-1])
    assert not w.next_btn.isEnabled() and "31 characters" in w.id_msg.text()
    w.id_box.setText(GOOD_ID.upper())
    assert w.next_btn.isEnabled()
    w.next()
    assert w.step == 5 and w.ctx.saved_settings.spotify_client_id == GOOD_ID   # saved on leaving step 4
    assert not w.next_btn.isEnabled()                       # sign in first
    w.go(2)
    assert w.step == 2 and w.step_buttons[0].property("state") == "done"
    w.go(5)
    assert w.step == 5                                      # steps reached stay open


def test_copy_buttons_and_the_redirect_address(make_wizard, qapp):
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QPushButton
    w = make_wizard()
    assert w.copy_values["Redirect URI"] == "http://127.0.0.1:8888/callback"
    copies = [b for b in w.steps[2].findChildren(QPushButton) if b.text() == "Copy"]
    assert len(copies) == 3
    copies[2].click()
    assert QGuiApplication.clipboard().text() == "http://127.0.0.1:8888/callback" and copies[2].text() == "Copied ✓"


def test_the_dashboard_button_opens_spotifys_page(make_wizard, qapp):
    import music_scout.app.wizard as WZ
    w = make_wizard()
    seen = []
    WZ.open_link = lambda url: seen.append(url)   # restored by the fixture's monkeypatch
    w._open_dashboard()
    assert seen == ["https://developer.spotify.com/dashboard"] and "Opened" in w.opened.text()


def test_a_client_id_from_env_is_offered_and_saved(make_wizard, qapp):
    w = make_wizard(environ={"SPOTIFY_CLIENT_ID": CID})
    assert w.found is not None and ".env" in w.found.findChildren(type(w.counter))[0].text()
    w._use_existing()
    assert w.step == 5 and w.ctx.saved_settings.spotify_client_id == CID   # .env no longer needed


@pytest.mark.parametrize("kind, shows", [("ok", "Signed in as Sergio"), ("not_allowed", "User Management"),
                                         ("declined", "cancelled"), ("no_reply", "Redirect URIs"),
                                         ("error", "port 8888")])
def test_sign_in_shows_each_result_and_its_fix(make_wizard, qapp, monkeypatch, kind, shows):
    import music_scout.app.wizard as WZ
    from music_scout.app.job import SignInResult
    w = make_wizard(environ={"SPOTIFY_CLIENT_ID": CID})
    w._use_existing()
    detail = {"ok": "Sergio", "error": "Couldn't listen on port 8888"}.get(kind, "")
    monkeypatch.setattr(WZ, "wizard_sign_in", lambda ctx, **kw: SignInResult(kind, detail, detail if kind == "ok" else ""))
    w.sign_btn.click()
    assert w.sign_state == "waiting" and not w.back_btn.isEnabled()
    assert _pump(qapp, lambda: w._worker is None)
    text = (w.ok_text.text() if kind == "ok" else w.err_title.text() + " " + w.err_fix.text())
    assert shows in text
    assert w.next_btn.isEnabled() is (kind == "ok")
    assert w.err_address.isVisible() is (kind == "no_reply")


def test_spotify_error_page_help_stops_waiting_and_shows_the_fix(make_wizard, qapp, monkeypatch):
    import music_scout.app.wizard as WZ
    from music_scout.app.job import SignInResult

    def slow(ctx, should_stop=None, **kw):
        while not should_stop():
            time.sleep(0.02)
        return SignInResult("declined", "stopped before it finished")
    w = make_wizard(environ={"SPOTIFY_CLIENT_ID": CID})
    w._use_existing()
    monkeypatch.setattr(WZ, "wizard_sign_in", slow)
    w.sign_btn.click()
    w._show_error_page_help()
    assert w.error_page_help.isVisible()
    w._sign_in_failed("redirect")
    assert _pump(qapp, lambda: w._worker is None)
    assert w.sign_state == "error" and "redirect address" in w.err_title.text() and w.err_address.isVisible()
    w._sign_in_failed("client")
    assert "Client ID" in w.err_title.text() and w.err_back.isVisible()


def test_discogs_and_schedule_steps_save_what_you_choose(make_wizard, qapp):
    from music_scout.runner import DISCOGS_KEY
    w = make_wizard()
    w.reached = 8
    w.sign_state = "ok"
    w.go(6)
    assert w.next_btn.text() == "Continue without it" and not w.skip_btn.isVisible()
    w.discogs_box.setText("not a token")
    w.next()
    assert w.step == 6 and w.discogs_msg.isVisible()          # a bad token keeps you here, saying why
    w.discogs_box.setText("ABCdef0123456789ABCdef0123456789ABCdef01")
    w.next()
    assert w.step == 7 and w.ctx.vault.get(DISCOGS_KEY) == "ABCdef0123456789ABCdef0123456789ABCdef01"
    assert w.often[3].isChecked() and w.skip_btn.isVisible()  # every 3 days, pre-chosen
    w.often[7].click()
    w.skip()                                                  # Skip keeps the old choice
    assert w.step == 8 and w.ctx.prefs.schedule_days == 0
    w.go(7)
    w.often[1].click()
    w.at_login.setChecked(False)
    w.next()
    saved = json.loads(w.ctx.paths.app_prefs.read_text())
    assert saved["schedule_days"] == 1 and saved["start_at_login"] is False


def test_first_preview_then_make_it_a_playlist_then_finish(make_wizard, qapp, monkeypatch):
    import music_scout.app.wizard as WZ
    from music_scout.pipeline import Result
    from test_app import _app_run   # noqa: F401  (fixtures share helpers)
    w = make_wizard(environ={"SPOTIFY_CLIENT_ID": CID})
    api = ApiSpotify()
    real_run, real_publish = WZ.run_job, WZ.publish_job
    monkeypatch.setattr(WZ, "run_job", lambda ctx, opts, **kw: real_run(
        ctx, opts, today=TODAY, make_spotify=lambda public, log: api, make_services=services, **kw))
    monkeypatch.setattr(WZ, "publish_job", lambda ctx, opts, result, **kw: real_publish(
        ctx, opts, result, today=TODAY, make_spotify=lambda public, log: api, **kw))
    w.reached, w.sign_state = 8, "ok"
    w.go(8)
    assert w.next_btn.text() == "Finish" and w.preview_btn.isVisible()
    w.preview_btn.click()
    assert _pump(qapp, lambda: w._worker is None, 20)
    names = [pk.candidate.name for pk in w.preview.result.picks]
    assert names and not api.playlists and w.publish_btn.isVisible()
    shown = " ".join(lb.text() for lb in w.picks_box.findChildren(type(w.counter)))
    assert names[0] in shown and "fans" in shown
    assert "Make the playlist" in w.foot_note.text()
    w.publish_btn.click()
    assert _pump(qapp, lambda: w._worker is None, 20)
    assert w.made_box.isVisible() and len(api.playlists) == 1 and w.published.playlist_url
    w.next()                                                   # Finish
    assert w.ctx.prefs.setup_done and json.loads(w.ctx.paths.app_prefs.read_text())["setup_done"] is True
    assert w.closed_calls == [True]


def test_closing_the_wizard_early_opens_the_app_without_marking_setup_done(make_wizard, qapp):
    w = make_wizard()
    w.close()
    assert w.closed_calls == [False] and not w.ctx.prefs.setup_done


def test_a_screenshot_shows_when_its_file_is_there(make_wizard, qapp, tmp_path):
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QLabel
    pics = tmp_path / "pics"
    pics.mkdir()
    img = QImage(40, 20, QImage.Format.Format_RGB32)
    img.fill(0x336699)
    img.save(str(pics / "dashboard.png"))
    w = make_wizard(images=pics)
    shown = [lb for lb in w.steps[1].findChildren(QLabel) if lb.pixmap() is not None and not lb.pixmap().isNull()]
    assert len(shown) == 1 and "dashboard.png" in shown[0].accessibleName()
    none = [lb for lb in w.steps[2].findChildren(QLabel) if lb.pixmap() is not None and not lb.pixmap().isNull()]
    assert none == []                                          # no file, no picture, no empty box


def test_settings_offers_setup_again_and_no_false_client_id_warning(qapp, tmp_path):
    from music_scout.app.window import MainWindow
    p = home(tmp_path, "h")
    w = MainWindow(ctx_for(p))                                 # Client ID only in .env (ctx_for), none saved
    w.show()
    s = w.pages["settings"]
    s.refresh()
    s._check()
    assert s.problem.isHidden() and s.setup_btn.text() == "Run setup again"   # R2-F1
    s.client_id.setText("nope")
    s._check()
    assert not s.problem.isHidden()                            # a wrong ID typed in is still pointed out
    w.open_setup()
    assert w._wizard is not None and w._wizard.isVisible()
    w._wizard.close()
    assert w._wizard is None
    w.close()


def test_steps_keep_their_size_in_a_short_window_with_big_text(make_wizard, qapp):
    """The step list scrolls instead of squashing each step's two lines together."""
    from dataclasses import replace
    w = make_wizard()
    w.ctx.prefs.appearance = replace(w.ctx.prefs.appearance, size=150)
    from music_scout.app.window import look_for, style_app
    style_app(w.ctx.prefs.appearance, look_for(w.ctx.prefs.appearance))
    w.resize(760, 560)
    _pump(qapp, seconds=0.2)
    for b in w.step_buttons:
        assert b.height() >= b.sizeHint().height()
    w.go(8, force=True)
    _pump(qapp, seconds=0.1)
    last = w.step_buttons[-1]
    top = last.mapTo(w.rail.viewport(), last.rect().topLeft()).y()
    assert 0 <= top and top + last.height() <= w.rail.viewport().height()   # the current step is in view


def test_messages_read_right_for_one_and_for_unknown():
    from music_scout.app.wizard import client_id_message, load_text
    t = load_text()
    assert client_id_message(t["steps"][3], "a")[0] == "That's 1 character; a Client ID has 32."
    assert client_id_message(t["steps"][3], "ab")[0].startswith("That's 2 characters")
    st = t["steps"][7]
    assert st["fans_one"] == "1 fan" and st["because_none"] and st["fans_unknown"]
