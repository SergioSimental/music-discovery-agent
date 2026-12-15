"""Test mode: its own folder, sign-in and settings, [TEST] playlists only when asked, and Reset/Copy that never
touch Live. Window tests run without a screen (QT_QPA_PLATFORM=offscreen)."""
import json
import os
import time

import pytest

from music_scout import testmode
from music_scout.paths import TEST_MARKER, Paths
from music_scout.paths import test_home as home_for_test   # (a test_* name would be collected as a test)
from music_scout.runner import RunOptions, RunOutcome
from music_scout.spotify import SCOUT_PREFIXES
from music_scout.vault import MemoryVault, Vault

from test_app import CID, ApiSpotify, services
from test_scout import TODAY


class KeyringByService:
    """A password store that, like the real ones, files each secret under (service, name)."""

    def __init__(self):
        self.store = {}

    def get_password(self, service, name):
        return self.store.get((service, name))

    def set_password(self, service, name, value):
        self.store[(service, name)] = value

    def delete_password(self, service, name):
        self.store.pop((service, name), None)


class RecordingSpotify(ApiSpotify):
    """Also remembers whether each playlist was asked for as public."""

    def _req(self, method, path, **kw):
        out = super()._req(method, path, **kw)
        if path.endswith("/me/playlists") and method == "POST":
            self.playlists[out["id"]]["public"] = kw["json"]["public"]
        return out


def test_home_sits_next_to_live_and_is_marked(tmp_path):
    live = tmp_path / "Music Scout"
    t = Paths(home_for_test(live), test=True).ensure()
    assert t.home == tmp_path / "Music Scout (Test)"
    assert (t.home / TEST_MARKER).is_file()
    assert t.vault_service == "Music Scout (Test)" and Paths(live).vault_service == "Music Scout"
    assert not (Paths(live).ensure().home / TEST_MARKER).exists()


def test_start_ignores_env_settings_and_secrets_but_finds_live(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".env").write_text(f"MUSIC_SCOUT_HOME={tmp_path / 'mine'}\nSPOTIFY_CLIENT_ID={CID}\n")
    env = {"SPOTIFY_CLIENT_ID": CID, "DISCOGS_TOKEN": "x" * 20, "LASTFM_API_KEY": "k", "LASTFM_USERNAME": "me",
           "PATH": "/bin"}
    paths, live = testmode.start(project, env)
    assert live == tmp_path / "mine"                                   # .env's folder, read but not loaded
    assert paths.test and paths.home == tmp_path / "mine (Test)"
    assert env == {"PATH": "/bin"}                                     # nothing from .env-style settings left


def test_test_and_live_sign_ins_are_kept_apart(tmp_path):
    kr = KeyringByService()
    live = Vault(tmp_path / "a.json", backend=kr)
    test = Vault(tmp_path / "b.json", backend=kr, service=Paths(tmp_path / "T", test=True).vault_service)
    live.set("spotify-sign-in:x", "LIVE")
    test.set("spotify-sign-in:x", "TEST")
    test.delete("spotify-sign-in:x")
    assert live.get("spotify-sign-in:x") == "LIVE" and test.get("spotify-sign-in:x") is None


def _test_pair(tmp_path):
    kr = KeyringByService()
    live = Paths(tmp_path / "Music Scout").ensure()
    test = Paths(home_for_test(live.home), test=True).ensure()
    return kr, live, test, Vault(live.vault_fallback, backend=kr), \
        Vault(test.vault_fallback, backend=kr, service=test.vault_service)


def test_reset_deletes_only_test(tmp_path):
    from music_scout.auth import TokenStore
    from music_scout.runner import DISCOGS_KEY
    kr, live, test, lv, tv = _test_pair(tmp_path)
    for v in (lv, tv):
        v.set(TokenStore(v, CID).key, "sign-in")
        v.set(DISCOGS_KEY, "token")
    (live.data / "scout_log.json").write_text("{}")
    (test.data / "scout_log.json").write_text("{}")
    assert testmode.reset(test, tv, {CID}) == []
    assert not test.home.exists()
    assert tv.get(TokenStore(tv, CID).key) is None and tv.get(DISCOGS_KEY) is None
    assert lv.get(TokenStore(lv, CID).key) == "sign-in" and lv.get(DISCOGS_KEY) == "token"
    assert (live.data / "scout_log.json").exists()


def test_reset_refuses_anything_that_isnt_the_test_folder(tmp_path):
    kr, live, test, lv, tv = _test_pair(tmp_path)
    with pytest.raises(testmode.TestModeError):
        testmode.reset(live, lv)                                       # Live
    with pytest.raises(testmode.TestModeError):
        testmode.reset(test, lv)                                       # Test folder, Live's password store
    (test.home / TEST_MARKER).unlink()
    with pytest.raises(testmode.TestModeError):
        testmode.reset(test, tv)                                       # no marker
    assert live.home.exists() and test.home.exists()


def test_copy_live_copies_history_and_settings_and_leaves_live_alone(tmp_path):
    kr, live, test, lv, tv = _test_pair(tmp_path)
    (live.data / "scout_log.json").write_text('{"live": 1}')
    (live.reports / f"scout-{TODAY}.md").write_text("report")
    live.settings.write_text(json.dumps({"spotify_client_id": CID}))
    (live.cache / "big.json").write_text("cache")
    (test.data / "scout_log.json").write_text('{"test": 1}')
    (test.data / "old-test-only.txt").write_text("gone after the copy")
    before = sorted((p.relative_to(live.home), p.read_bytes()) for p in live.home.rglob("*") if p.is_file())
    copied = testmode.copy_live(live.home, test)
    assert set(copied) == {"data", "reports", "settings.json"}
    assert json.loads((test.data / "scout_log.json").read_text()) == {"live": 1}
    assert not (test.data / "old-test-only.txt").exists()
    assert (test.reports / f"scout-{TODAY}.md").exists() and not (test.cache / "big.json").exists()
    assert (test.home / TEST_MARKER).exists()
    assert sorted((p.relative_to(live.home), p.read_bytes()) for p in live.home.rglob("*") if p.is_file()) == before
    with pytest.raises(testmode.TestModeError):
        testmode.copy_live(tmp_path / "nowhere", test)


def test_test_playlists_are_named_and_counted_as_scout_playlists():
    assert testmode.playlist_name("Scout: Dec 15, 2026", True) == "[TEST] Scout: Dec 15, 2026"
    assert testmode.playlist_name("Scout: Dec 15, 2026", False) == "Scout: Dec 15, 2026"
    assert "[TEST] Scout: Dec 15, 2026".startswith(SCOUT_PREFIXES)   # never read as your own library
    api = ApiSpotify()
    api.playlists = {"p1": {"name": "[TEST] Scout: Dec 15, 2026", "snap": "s", "uris": []},
                     "p2": {"name": "Road trip", "snap": "s", "uris": []}}
    assert {p["id"]: p["scout"] for p in api.my_playlists()} == {"p1": True, "p2": False}


def test_a_test_run_makes_a_private_test_playlist_even_if_public_is_set(tmp_path):
    from music_scout.app.job import AppContext, run_job
    p = Paths(tmp_path / "S (Test)", test=True).ensure()
    ctx = AppContext.load(p, environ={"SPOTIFY_CLIENT_ID": CID})
    ctx.vault = MemoryVault()
    api = RecordingSpotify()
    out = run_job(ctx, RunOptions(public=True), log=lambda *_: None, today=TODAY,
                  make_spotify=lambda public, log: api, make_services=services)
    assert out.code == 0 and out.playlist_url
    (pl,) = api.playlists.values()
    assert pl["name"].startswith("[TEST] Scout: ") and pl["public"] is False


@pytest.mark.parametrize("given, interactive, answer, want", [
    (True, False, "", True), (False, False, "y", False), (False, True, "y", True), (False, True, "yes", True),
    (False, True, "", False), (False, True, "n", False), (False, True, EOFError, False)])
def test_command_line_asks_before_a_test_playlist(given, interactive, answer, want, capsys):
    import scout

    def ask(_prompt):
        if answer is EOFError:
            raise EOFError
        return answer
    assert scout.want_test_playlist(given, ask=ask, interactive=interactive) is want


def _cli(monkeypatch, tmp_path, *argv):
    import scout
    live = tmp_path / "Live"
    t = Paths(home_for_test(live), test=True).ensure()
    t.settings.write_text(json.dumps({"spotify_client_id": CID}))
    monkeypatch.setenv("MUSIC_SCOUT_HOME", str(live))
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "f" * 32)                   # Live's: Test mode must ignore it
    monkeypatch.setenv("DISCOGS_TOKEN", "live-token-1234")
    api = RecordingSpotify()
    made = {}

    def spotify(cid, *a, **k):
        made["cid"] = cid
        return api
    monkeypatch.setattr(scout, "Spotify", spotify)
    monkeypatch.setattr(scout, "build_services", services)
    def vault(*a, **k):
        made["vault"] = (a, k)
        return MemoryVault()
    monkeypatch.setattr(scout, "Vault", vault)
    monkeypatch.setattr(scout, "tracked_private_files", lambda *a, **k: [])
    monkeypatch.setattr(scout, "protect_private_files", lambda *a, **k: None)
    moved = []
    monkeypatch.setattr(scout, "migrate_from_project", lambda *a, **k: moved.append(1))
    code = scout.main(list(argv))
    return code, api, t, live, made, moved


def test_command_line_test_mode_with_playlist(monkeypatch, tmp_path):
    code, api, t, live, made, moved = _cli(monkeypatch, tmp_path, "--test", "--playlist")
    assert code == 0 and made["cid"] == CID                             # Test's own Client ID, not .env's
    assert made["vault"][1]["service"] == "Music Scout (Test)"
    (pl,) = api.playlists.values()
    assert pl["name"].startswith("[TEST] Scout: ") and pl["public"] is False
    assert list(t.reports.glob("scout-*.md")) and not live.exists() and not moved
    assert "DISCOGS_TOKEN" not in os.environ


def test_command_line_test_mode_without_a_terminal_makes_no_playlist(monkeypatch, tmp_path):
    monkeypatch.setattr("sys.stdin", None)
    code, api, t, live, made, moved = _cli(monkeypatch, tmp_path, "--test")
    assert code == 0 and not api.playlists
    assert [r.name for r in t.reports.glob("*.md")][0].endswith("-preview.md")


def test_command_line_test_mode_without_setup_says_how(monkeypatch, tmp_path, capsys):
    import scout
    monkeypatch.setenv("MUSIC_SCOUT_HOME", str(tmp_path / "Live"))
    monkeypatch.setattr(scout, "protect_private_files", lambda *a, **k: None)
    monkeypatch.setattr(scout, "Vault", lambda *a, **k: MemoryVault())
    assert scout.main(["--test"]) == 1
    assert "--test" in capsys.readouterr().err


# ---- the window -------------------------------------------------------------------------------------------
pyside = pytest.importorskip("PySide6")


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def yes_to_dialogs(monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, name, staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))


@pytest.fixture
def test_window(tmp_path, qapp):
    from music_scout.app.job import AppContext
    from music_scout.app.window import MainWindow
    kr, live, test, lv, tv = _test_pair(tmp_path)
    ctx = AppContext.load(test, environ={}, live_home=live.home)
    ctx.vault = tv
    w = MainWindow(ctx)
    w.show()
    w.pair = (kr, live, test, lv, tv)
    yield w
    w._restarting = True
    w.close()
    w.deleteLater()


def _pump(qapp, until, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not until():
        qapp.processEvents()
        time.sleep(0.01)


def test_test_window_is_marked_and_live_is_not(test_window, tmp_path, qapp):
    from PySide6.QtWidgets import QLabel
    from music_scout.app.job import AppContext
    from music_scout.app.window import MainWindow
    strip = test_window.findChild(QLabel, "testStrip")
    assert strip is not None and strip.isVisible() and "TEST MODE" in strip.text()
    assert test_window.windowTitle() == "Music Scout (Test)"
    s = test_window.pages["settings"]
    assert s.test_reset_btn is not None and s.test_copy_btn is not None
    live = MainWindow(AppContext.load(Paths(tmp_path / "L").ensure(), environ={}))
    assert live.findChild(QLabel, "testStrip") is None and live.windowTitle() == "Music Scout"
    assert live.pages["settings"].test_reset_btn is None and live.pages["today"].test_playlist is None
    live._restarting = True
    live.close()


def test_run_now_makes_a_playlist_only_when_ticked_and_asks_again_next_time(test_window, qapp, monkeypatch):
    import music_scout.app.window as win_mod
    test_window.ctx.paths.settings.write_text(json.dumps({"spotify_client_id": CID}))
    test_window.ctx.reload_settings({})
    seen = []

    def job(ctx, opts, **kw):
        seen.append(opts.dry_run)
        return RunOutcome(message="done")
    monkeypatch.setattr(win_mod, "run_job", job)
    box = test_window.pages["today"].test_playlist
    for tick in (False, True, None):
        if tick is not None:
            box.setChecked(tick)
        test_window.start_run(dry_run=False)
        _pump(qapp, lambda: not test_window.running)
        assert not box.isChecked()                                   # asked again on the next run
    assert seen == [True, False, True]                               # report only, playlist, report only


def test_reset_and_copy_from_settings_restart_test_mode(test_window, qapp, monkeypatch):
    kr, live, test, lv, tv = test_window.pair
    (live.data / "scout_log.json").write_text('{"live": 1}')
    restarts = []
    monkeypatch.setattr(test_window, "restart_test", lambda: restarts.append(1))
    test_window.copy_live_into_test()
    assert json.loads((test.data / "scout_log.json").read_text()) == {"live": 1} and restarts == [1]
    test_window.reset_test()
    assert not test.home.exists() and live.home.exists() and restarts == [1, 1]


def test_restart_starts_test_mode_again_without_saving(test_window, qapp, monkeypatch, tmp_path):
    import music_scout.app.window as win_mod
    kr, live, test, lv, tv = test_window.pair
    launched, quits = [], []
    monkeypatch.setattr(win_mod.QApplication, "quit", staticmethod(lambda: quits.append(1)))
    testmode.reset(test, tv)
    test_window.restart_test(launch=lambda prog, args, cwd: launched.append([prog, *args]))
    assert launched and launched[0][-1] == "--test" and quits == [1]
    assert not test.home.exists()                                    # closing didn't recreate the folder


def test_wizard_in_test_mode_says_test(tmp_path, qapp):
    from PySide6.QtWidgets import QLabel
    from music_scout.app.job import AppContext
    from music_scout.app.wizard import SetupWizard
    p = Paths(tmp_path / "W (Test)", test=True).ensure()
    ctx = AppContext.load(p, environ={})
    ctx.vault = MemoryVault()
    w = SetupWizard(ctx, on_close=lambda *_: None)
    assert w.windowTitle().endswith("(Test)") and w.findChild(QLabel, "testStrip") is not None
    assert "[TEST]" in w.publish_btn.text()
    w._on_close = None
    w.close()
