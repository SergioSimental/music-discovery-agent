"""Phase 0 of the desktop app: one app-data folder, settings.json, and the one-time move from the project."""
import json
import os
import shutil
import stat
from pathlib import Path

import pytest

from music_scout import paths as paths_mod
from music_scout.paths import MOVED_NOTE, MoveFailed, Paths, default_home, migrate_from_project, needs_move
from music_scout.settings import DEFAULT_REDIRECT, AppSettings, client_id_problem, redirect_problem

HOME = Path("/home/sergio")
QUIET = dict(log=lambda *a: None)


# ---- where the folder is ------------------------------------------------------------------------
def test_windows_uses_appdata():
    env = {"APPDATA": r"C:\Users\sergi\AppData\Roaming"}
    assert default_home(env, "win32", HOME) == Path(r"C:\Users\sergi\AppData\Roaming") / "Music Scout"


def test_windows_without_appdata_falls_back_to_roaming():
    assert default_home({}, "win32", HOME) == HOME / "AppData" / "Roaming" / "Music Scout"


def test_mac_uses_application_support():
    assert default_home({}, "darwin", HOME) == HOME / "Library" / "Application Support" / "Music Scout"


def test_linux_uses_xdg_data_home_or_local_share():
    assert default_home({}, "linux", HOME) == HOME / ".local" / "share" / "music-scout"
    assert default_home({"XDG_DATA_HOME": "/data"}, "linux", HOME) == Path("/data") / "music-scout"


def test_music_scout_home_overrides_everywhere(tmp_path):
    for platform in ("win32", "darwin", "linux"):
        assert default_home({"MUSIC_SCOUT_HOME": str(tmp_path), "APPDATA": "x"}, platform, HOME) == tmp_path


def test_ensure_makes_the_folders(tmp_path):
    p = Paths(tmp_path / "home").ensure()
    assert p.data.is_dir() and p.reports.is_dir() and p.cache.is_dir()
    assert p.settings == tmp_path / "home" / "settings.json"


@pytest.mark.skipif(os.name == "nt", reason="Windows user folders are private already")
def test_app_folder_is_owner_only(tmp_path):
    p = Paths(tmp_path / "home").ensure()
    (p.cache / "spotify_token.json").write_text("{}")
    os.chmod(p.cache / "spotify_token.json", 0o644)
    p.protect()
    assert stat.S_IMODE(p.home.stat().st_mode) == 0o700
    assert stat.S_IMODE((p.cache / "spotify_token.json").stat().st_mode) == 0o600


# ---- the one-time move ---------------------------------------------------------------------------
def old_project(root: Path) -> Path:
    (root / "data").mkdir(parents=True)
    (root / "data" / "scout_log.json").write_text(json.dumps({"version": 4, "artists": {"whirr": {}}}))
    (root / "data" / "feedback.txt").write_text("+ Whirr\n")
    (root / "reports").mkdir()
    (root / "reports" / "scout-2026-12-11.md").write_text("# report")
    (root / ".cache" / "deezer").mkdir(parents=True)
    (root / ".cache" / "deezer" / "abc.json").write_text("{}")
    (root / ".cache" / "spotify_token.json").write_text('{"refresh_token": "r"}')
    (root / ".env").write_text("SPOTIFY_CLIENT_SECRET=x")
    return root


def test_move_copies_everything_and_keeps_the_originals(tmp_path):
    project, p = old_project(tmp_path / "project"), Paths(tmp_path / "home")
    msgs = []
    assert migrate_from_project(project, p, log=msgs.append) == "moved"
    assert json.loads((p.data / "scout_log.json").read_text())["artists"] == {"whirr": {}}
    assert (p.data / "feedback.txt").read_text() == "+ Whirr\n"
    assert (p.reports / "scout-2026-12-11.md").read_text() == "# report"
    assert (p.cache / "deezer" / "abc.json").exists()
    assert (p.cache / "spotify_token.json").exists()          # no new sign-in needed in phase 0
    # originals untouched, with a note
    assert (project / "data" / "scout_log.json").exists() and (project / ".cache" / "spotify_token.json").exists()
    for old in ("data", "reports", ".cache"):
        assert str(p.home) in (project / old / MOVED_NOTE).read_text()
    assert not (p.home / ".moving").exists()
    assert "5 files" in msgs[0]
    assert not (p.home / ".env").exists()                    # .env stays in the project folder


def test_move_happens_only_once(tmp_path):
    project, p = old_project(tmp_path / "project"), Paths(tmp_path / "home")
    migrate_from_project(project, p, **QUIET)
    (p.data / "feedback.txt").write_text("+ Whirr\n- Someone\n")    # you keep using the new folder
    assert not needs_move(project)
    assert migrate_from_project(project, p, **QUIET) == "nothing"
    assert "Someone" in (p.data / "feedback.txt").read_text()


def test_move_into_folders_already_made_empty(tmp_path):
    project, p = old_project(tmp_path / "project"), Paths(tmp_path / "home")
    p.ensure()                                                       # an earlier start made empty folders
    assert migrate_from_project(project, p, **QUIET) == "moved"
    assert (p.data / "scout_log.json").exists() and (p.cache / "deezer" / "abc.json").exists()


def test_nothing_to_move(tmp_path):
    (tmp_path / "project").mkdir()
    assert migrate_from_project(tmp_path / "project", Paths(tmp_path / "home"), **QUIET) == "nothing"
    (tmp_path / "project" / "data").mkdir()                          # only empty folders
    assert migrate_from_project(tmp_path / "project", Paths(tmp_path / "home"), **QUIET) == "nothing"
    assert not (tmp_path / "home").exists()


def test_existing_app_data_is_never_overwritten(tmp_path):
    project, p = old_project(tmp_path / "project"), Paths(tmp_path / "home")
    p.ensure()
    (p.data / "scout_log.json").write_text('{"version": 4, "artists": {"newer": {}}}')
    msgs = []
    assert migrate_from_project(project, p, log=msgs.append) == "kept-both"
    assert "newer" in (p.data / "scout_log.json").read_text()
    assert not (p.reports / "scout-2026-12-11.md").exists()
    assert (project / "data" / MOVED_NOTE).exists() and "already has a learning log" in msgs[0]
    assert migrate_from_project(project, p, **QUIET) == "nothing"   # and it isn't asked again


def test_a_bad_copy_changes_nothing(tmp_path, monkeypatch):
    project, p = old_project(tmp_path / "project"), Paths(tmp_path / "home")
    real = shutil.copy2

    def short_copy(src, dst):
        real(src, dst)
        if Path(src).name == "feedback.txt":
            Path(dst).write_text("+ Wh")                             # arrives cut short
    monkeypatch.setattr(paths_mod.shutil, "copy2", short_copy)
    with pytest.raises(MoveFailed, match="feedback.txt"):
        migrate_from_project(project, p, **QUIET)
    assert not (p.data / "scout_log.json").exists() and not (p.home / ".moving").exists()
    assert not (project / "data" / MOVED_NOTE).exists()            # will be tried again next time
    assert needs_move(project)


def test_a_disk_error_changes_nothing(tmp_path, monkeypatch):
    project, p = old_project(tmp_path / "project"), Paths(tmp_path / "home")

    def full_disk(src, dst):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(paths_mod.shutil, "copy2", full_disk)
    with pytest.raises(MoveFailed, match="No space"):
        migrate_from_project(project, p, **QUIET)
    assert not (p.home / ".moving").exists() and needs_move(project)


def test_an_unreadable_learning_log_is_not_moved(tmp_path):
    project, p = old_project(tmp_path / "project"), Paths(tmp_path / "home")
    (project / "data" / "scout_log.json").write_text('{"version": 4, "artis')
    with pytest.raises(MoveFailed, match="learning log"):
        migrate_from_project(project, p, **QUIET)
    assert not (p.data / "scout_log.json").exists()


# ---- settings -------------------------------------------------------------------------------------
CID = "0123456789abcdef0123456789abcdef"


def test_settings_round_trip(tmp_path):
    AppSettings(spotify_client_id=CID, lastfm_username="sergio").save(tmp_path / "settings.json")
    s = AppSettings.load(tmp_path / "settings.json")
    assert s.spotify_client_id == CID and s.lastfm_username == "sergio" and s.redirect_uri == DEFAULT_REDIRECT


def test_settings_missing_or_broken_file_gives_defaults(tmp_path):
    assert AppSettings.load(tmp_path / "none.json") == AppSettings()
    (tmp_path / "bad.json").write_text("{not json")
    assert AppSettings.load(tmp_path / "bad.json") == AppSettings()
    (tmp_path / "list.json").write_text("[1, 2]")
    assert AppSettings.load(tmp_path / "list.json") == AppSettings()


def test_settings_ignore_unknown_keys_and_wrong_types(tmp_path):
    (tmp_path / "s.json").write_text(json.dumps({"spotify_client_id": 5, "redirect_uri": " http://127.0.0.1:9000/cb ",
                                                "client_secret": "never-read"}))
    s = AppSettings.load(tmp_path / "s.json")
    assert s.spotify_client_id == "" and s.redirect_uri == "http://127.0.0.1:9000/cb"


def test_env_wins_over_settings_file():
    s = AppSettings(spotify_client_id="from-file", lastfm_username="file-user")
    s = s.with_env({"SPOTIFY_CLIENT_ID": CID, "LASTFM_USERNAME": "  ", "SPOTIFY_CLIENT_SECRET": "x"})
    assert s.spotify_client_id == CID and s.lastfm_username == "file-user"     # blank env value doesn't win


def test_settings_file_never_holds_secrets(tmp_path):
    AppSettings().with_env({"SPOTIFY_CLIENT_SECRET": "s3cret", "DISCOGS_TOKEN": "t0ken",
                            "SPOTIFY_CLIENT_ID": CID}).save(tmp_path / "settings.json")
    text = (tmp_path / "settings.json").read_text()
    assert "s3cret" not in text and "t0ken" not in text and CID in text


def test_client_id_check():
    assert client_id_problem(CID) is None
    assert "No Spotify Client ID" in client_id_problem("")
    assert "32 letters" in client_id_problem("my-client-id")


def test_redirect_check():
    assert redirect_problem(DEFAULT_REDIRECT) is None
    assert redirect_problem("http://127.0.0.1:43123/callback") is None
    for bad in ("http://localhost:8888/callback", "https://127.0.0.1:8888/callback", "http://127.0.0.1/callback",
                "http://127.0.0.1:99999/callback", "not a url"):
        assert redirect_problem(bad), bad


def test_settings_saved_by_notepad_or_powershell_still_load(tmp_path):
    """Dec 21: an app.json saved by Windows PowerShell (Set-Content -Encoding utf8) starts with an invisible
    byte-order mark. Music Scout couldn't read it and quietly used every default instead."""
    import json
    from music_scout import safeio
    f = tmp_path / "app.json"
    f.write_bytes(b"\xef\xbb\xbf" + json.dumps({"close_action": "tray", "setup_done": True}).encode("utf-8"))
    assert safeio.read_json(f) == {"close_action": "tray", "setup_done": True}
    from music_scout.app.prefs import AppPrefs
    p = AppPrefs.load(f)
    assert p.close_action == "tray" and p.setup_done is True
    p.save(f)
    assert not f.read_bytes().startswith(b"\xef\xbb\xbf")      # and it's written back without the mark
