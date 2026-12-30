"""Phase 2: the shared runner, the app's data helpers, themes and preferences, and the window itself.

The window tests need PySide6 and run without a screen (QT_QPA_PLATFORM=offscreen); they're skipped if PySide6
isn't installed."""
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

import pytest

from music_scout import appdata
from music_scout.auth import SignInError, receive_code
from music_scout.feedback import FeedbackStore
from music_scout.paths import Paths
from music_scout.pipeline import Settings, run
from music_scout.report import write_report
from music_scout.runner import RunBusy, RunOptions, Services, STALE_LOCK_SECONDS, run_lock
from music_scout.spotify import Spotify
from music_scout.vault import MemoryVault

from test_scout import TODAY, FakeMB, FakeSource, FakeSpotify, QUIET

CID = "0123456789abcdef0123456789abcdef"


# ---- a Spotify that answers at the request level, so the real Spotify and Library code runs ----------------

class ApiSpotify(Spotify):
    """The real Spotify class with its requests answered by a small fake API."""

    def __init__(self, signed_in=True, **kw):
        self._load_search_cache(None)
        self.calls = 0
        self.log = lambda *_: None
        self._signed = signed_in
        self.playlists = {}
        self.liked = [("Mazzy Star", "id-mazzy")]
        self.top = [("Slowdive", "id-slowdive"), ("Beach House", "id-beach")]

    def signed_in(self):
        return self._signed

    def sign_in(self, force=False, should_stop=None):
        self._signed = True

    def save_search_cache(self):
        pass

    def _req(self, method, path, **kw):
        from urllib.parse import parse_qs, urlparse
        self.calls += 1
        u = urlparse(path)
        p = u.path.replace("/v1", "")
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        q.update(kw.get("params") or {})
        art = lambda n, i: {"name": n, "id": i, "external_urls": {"spotify": f"https://open.spotify.com/artist/{i}"}}
        if p == "/me":
            return {"id": "me"}
        if p == "/me/top/artists":
            return {"items": [art(n, i) for n, i in self.top]}
        if p in ("/me/tracks", "/me/albums"):
            key = "track" if p == "/me/tracks" else "album"
            items = [{key: {"id": f"{key}{i}", "artists": [art(n, a)]}} for i, (n, a) in enumerate(self.liked)] \
                if key == "track" else []
            return {"items": items, "total": len(items)}
        if p == "/me/playlists" and method == "GET":
            return {"items": [{"id": k, "name": v["name"], "snapshot_id": v["snap"], "owner": {"id": "me"}}
                              for k, v in self.playlists.items()], "next": None}
        if p == "/me/playlists" and method == "POST":
            pid = f"pl{len(self.playlists) + 1}"
            self.playlists[pid] = {"name": kw["json"]["name"], "snap": "s0", "uris": []}
            return {"id": pid, "external_urls": {"spotify": f"https://open.spotify.com/playlist/{pid}"}}
        if p.startswith("/playlists/") and p.endswith("/items"):
            pid = p.split("/")[2]
            pl = self.playlists[pid]
            if method == "POST":
                pl["uris"] += kw["json"]["uris"]
                pl["snap"] = f"s{len(pl['uris'])}"
                return {"snapshot_id": pl["snap"]}
            return {"items": [{"item": {"uri": u, "artists": []}} for u in pl["uris"]], "next": None}
        if p == "/me/following":
            return {"artists": {"items": [], "next": None}}
        if p == "/me/player/recently-played":
            return {"items": []}
        if p == "/search":
            qq = q["q"]
            if qq.startswith("isrc:"):
                return {"tracks": {"items": []}}
            name = qq.split('"')[1]
            if name == "Ghost Act":
                return {"tracks": {"items": []}}
            aid = "id-" + "".join(c for c in name.lower() if c.isalnum())
            return {"tracks": {"items": [
                {"uri": f"spotify:track:{aid}-{t}", "name": f"Song {t}", "artists": [art(name, aid)],
                 "external_urls": {"spotify": f"https://open.spotify.com/track/{aid}{t}"}}
                for t in "ABC"]}}
        raise KeyError(p)


class NoExtra:
    wikidata = wikipedia = discogs = None
    notice = None


def services(*_a, **_k):
    return Services(FakeSource(), FakeSource(), FakeMB(), NoExtra())


def home(tmp_path, name):
    p = Paths(tmp_path / name)
    p.ensure()
    return p


def ctx_for(paths):
    from music_scout.app.job import AppContext
    ctx = AppContext.load(paths, environ={"SPOTIFY_CLIENT_ID": CID})
    ctx.vault = MemoryVault()
    return ctx


# ---- the command line and the window give the same picks and report ---------------------------------------

def _cli_run(monkeypatch, paths, *argv):
    import scout
    monkeypatch.setenv("MUSIC_SCOUT_HOME", str(paths.home))
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", CID)
    monkeypatch.delenv("LASTFM_API_KEY", raising=False)
    monkeypatch.delenv("DISCOGS_TOKEN", raising=False)
    monkeypatch.setattr(sys, "argv", ["scout.py", *argv])
    api = ApiSpotify()
    monkeypatch.setattr(scout, "Spotify", lambda *a, **k: api)
    monkeypatch.setattr(scout, "build_services", services)
    monkeypatch.setattr(scout, "Vault", lambda *a, **k: MemoryVault())
    monkeypatch.setattr(scout, "tracked_private_files", lambda *a, **k: [])
    monkeypatch.setattr(scout, "migrate_from_project", lambda *a, **k: "nothing")
    return scout._main(paths), api


def _app_run(paths, dry_run, **kw):
    from music_scout.app.job import run_job
    api = ApiSpotify()
    lines = []
    out = run_job(ctx_for(paths), RunOptions(dry_run=dry_run), log=lines.append,
                  make_spotify=lambda public, log: api, make_services=services, **kw)
    return out, api, lines


@pytest.mark.parametrize("dry_run", [True, False])
def test_window_run_gives_the_same_picks_and_report_as_the_command_line(tmp_path, monkeypatch, dry_run):
    a, b = home(tmp_path, "cli"), home(tmp_path, "app")
    code, cli_api = _cli_run(monkeypatch, a, *(["--dry-run"] if dry_run else []))
    out, app_api, _ = _app_run(b, dry_run)
    assert code == out.code == 0 and out.picks > 0
    ra, rb = sorted(a.reports.glob("*.md")), sorted(b.reports.glob("*.md"))
    assert [r.name for r in ra] == [r.name for r in rb] == [out.report.name]
    assert ra[0].read_text(encoding="utf-8") == rb[0].read_text(encoding="utf-8")
    la = json.loads((a.data / "scout_log.json").read_text())
    lb = json.loads((b.data / "scout_log.json").read_text())
    assert la == lb
    assert cli_api.playlists == app_api.playlists
    assert bool(app_api.playlists) is (not dry_run)


def test_the_window_reports_what_it_made(tmp_path):
    out, api, lines = _app_run(home(tmp_path, "h"), dry_run=False)
    assert out.code == 0 and out.playlist_url.endswith("/pl1") and out.tracks >= 2 * out.picks
    assert out.message.startswith(f"{out.picks} new artists")
    # Only 4 of the 20 artists asked for exist in this stand-in world: the report says how it was filled.
    assert "Short on artists: 4 of 20." in out.report.read_text(encoding="utf-8")
    assert any(line.startswith("Report: ") for line in lines)


def test_progress_goes_through_each_step_in_order(tmp_path):
    seen = []
    out, *_ = _app_run(home(tmp_path, "h"), True, progress=lambda s, d=0, t=0: seen.append((s, d, t)))
    stages = list(dict.fromkeys(s for s, _, _ in seen))
    assert stages == ["library", "learning", "candidates", "checking", "saving"]
    checking = [d for s, d, t in seen if s == "checking"]
    assert checking == sorted(checking) and checking[-1] == out.picks


# ---- stopping a run ---------------------------------------------------------------------------------------

def _no_temp_files(root: Path) -> bool:
    return not [p for p in root.rglob("*") if p.name.endswith((".tmp", ".partial")) or ".tmp" in p.suffixes]


@pytest.mark.parametrize("after_picks", [0, 1, 3])
def test_stopping_mid_run_makes_nothing_and_leaves_no_half_written_files(tmp_path, after_picks):
    paths = home(tmp_path, "h")
    picks = []
    stop = lambda: len(picks) > after_picks - 1 if after_picks else True

    def log(line):
        if line.startswith("  + "):
            picks.append(line)
    from music_scout.app.job import run_job
    api = ApiSpotify()
    out = run_job(ctx_for(paths), RunOptions(), log=log, should_stop=stop,
                  make_spotify=lambda public, lg: api, make_services=services)
    assert out.cancelled and out.code == 0 and out.report is None
    assert list(paths.reports.glob("*.md")) == []
    assert api.playlists == {}
    if (paths.data / "scout_log.json").exists():
        FeedbackStore(paths.data / "scout_log.json")   # still a valid learning log
    assert _no_temp_files(paths.home)
    assert not (paths.home / "run.lock").exists()


def test_a_stopped_run_can_be_followed_by_a_normal_one(tmp_path):
    paths = home(tmp_path, "h")
    out1, *_ = _app_run(paths, False, should_stop=lambda: True)
    out2, api, _ = _app_run(paths, False)
    assert out1.cancelled and out2.code == 0 and out2.picks > 0 and len(api.playlists) == 1


def test_stop_ends_a_waiting_sign_in(tmp_path):
    t0 = time.monotonic()
    with pytest.raises(SignInError, match="stopped before it finished"):
        receive_code("http://127.0.0.1:8891/callback", "st", lambda: None, timeout=30, should_stop=lambda: True)
    assert time.monotonic() - t0 < 5


def test_sign_in_never_looks_up_the_computers_name(monkeypatch):
    """On a Mac this lookup took 35 seconds, and the browser only opened after it."""
    import socket
    monkeypatch.setattr(socket, "getfqdn", lambda *a: pytest.fail("a slow lookup nothing needs"))
    opened = []
    with pytest.raises(SignInError, match="stopped before it finished"):
        receive_code("http://127.0.0.1:8892/callback", "st", lambda: opened.append(1), timeout=30, should_stop=lambda: True)
    assert opened == [1]


def test_pipeline_stop_sets_cancelled():
    res = run(FakeSpotify(), FakeSource(), FakeMB(), Settings(n_artists=5), {}, TODAY, should_stop=lambda: True,
              **QUIET)
    assert res.cancelled and res.picks == [] and res.stopped_early == "you stopped the run"


# ---- one run at a time --------------------------------------------------------------------------------------

def test_only_one_run_at_a_time(tmp_path):
    paths = home(tmp_path, "h")
    with run_lock(paths):
        with pytest.raises(RunBusy, match="another Music Scout run"):
            with run_lock(paths):
                pass
        out, *_ = _app_run(paths, True)
        assert out.code == 1 and "another Music Scout run" in out.message
    assert not (paths.home / "run.lock").exists()
    with run_lock(paths):   # free again
        pass


def test_a_lock_left_by_a_crash_is_ignored_after_a_while(tmp_path):
    paths = home(tmp_path, "h")
    lock = paths.home / "run.lock"
    lock.write_text("123 old")
    old = time.time() - STALE_LOCK_SECONDS - 60
    os.utime(lock, (old, old))
    with run_lock(paths):
        assert lock.exists()
    assert not lock.exists()


def test_the_lock_is_released_when_a_run_fails(tmp_path):
    paths = home(tmp_path, "h")
    with pytest.raises(ZeroDivisionError):
        with run_lock(paths):
            1 / 0
    assert not (paths.home / "run.lock").exists()


def test_cli_says_when_another_run_is_going(tmp_path, monkeypatch, capsys):
    paths = home(tmp_path, "h")
    with run_lock(paths):
        code, _ = _cli_run(monkeypatch, paths, "--dry-run")
    assert code == 1 and "another Music Scout run" in capsys.readouterr().err


# ---- what the window can't start with ---------------------------------------------------------------------

def test_no_client_id_is_explained_not_crashed(tmp_path):
    from music_scout.app.job import AppContext, run_job
    ctx = AppContext.load(home(tmp_path, "h"), environ={})
    out = run_job(ctx, RunOptions(), log=lambda *_: None)
    assert out.code == 1 and "Client ID" in out.message


def test_lost_sign_in_and_surprises_come_back_as_messages(tmp_path):
    from music_scout.app.job import run_job
    paths = home(tmp_path, "h")

    class Refused(ApiSpotify):
        def sign_in(self, force=False, should_stop=None):
            raise SignInError("The Spotify sign-in was declined")
    out = run_job(ctx_for(paths), RunOptions(), log=lambda *_: None,
                  make_spotify=lambda p, l: Refused(signed_in=False), make_services=services)
    assert out.code == 1 and "declined" in out.message

    def boom(*a, **k):
        raise RuntimeError("surprise")
    out = run_job(ctx_for(paths), RunOptions(), log=lambda *_: None,
                  make_spotify=lambda p, l: ApiSpotify(), make_services=boom)
    assert out.code == 2 and "Something went wrong (RuntimeError)" in out.message
    assert not (paths.home / "run.lock").exists()


def test_save_settings_checks_before_saving(tmp_path):
    from music_scout.app.job import save_settings
    ctx = ctx_for(home(tmp_path, "h"))
    assert "Client ID" in save_settings(ctx, "abc", "http://127.0.0.1:8888/callback", "")
    assert "127.0.0.1" in save_settings(ctx, CID, "http://localhost:8888/callback", "")
    assert "Last.fm" in save_settings(ctx, CID, "http://127.0.0.1:8888/callback", "bad name!")
    assert not ctx.paths.settings.exists()
    assert save_settings(ctx, CID.upper(), "http://127.0.0.1:9000/callback", "sergio") is None
    saved = json.loads(ctx.paths.settings.read_text())
    assert saved["spotify_client_id"] == CID and saved["redirect_uri"].endswith(":9000/callback")


# ---- reading reports back ----------------------------------------------------------------------------------

def test_parse_report_reads_back_what_write_report_wrote(tmp_path):
    from test_scout import _picks
    res = _picks(n=3)
    res.picks[0].candidate.name = "Weird [Band] \\ <x>"
    res.picks[0].tracks[0]["name"] = "Song; with [brackets]"
    res.picks[0].tracks[0]["url"] = "https://open.spotify.com/track/t1"
    res.picks[0].tracks[1]["url"] = "https://open.spotify.com/track/t2"
    res.picks[0].tracks[1]["role"] = "feature"
    res.picks[0].spotify_url = "https://open.spotify.com/artist/abc"
    res.notices.append("Discogs wasn't checked")
    path = write_report(res, tmp_path / "scout-2026-12-09.md", TODAY, "https://open.spotify.com/playlist/p1")
    s = appdata.parse_report(path.read_text(encoding="utf-8"))
    assert s.playlist_url == "https://open.spotify.com/playlist/p1"
    assert s.notes == ["Discogs wasn't checked"]
    assert [p.name for p in s.picks] == [p.candidate.name for p in res.picks]
    first = s.picks[0]
    assert first.url == "https://open.spotify.com/artist/abc" and first.score == res.picks[0].vetting.score
    assert first.tracks == ["Song; with [brackets]", res.picks[0].tracks[1]["name"] + " (feature)"]
    for got, made in zip(s.picks, res.picks):
        assert len(got.tracks) == len(made.tracks) and not any("](" in t for t in got.tracks)
    assert first.audience == res.picks[0].listeners and first.because


def test_parse_report_ignores_what_it_cant_read():
    s = appdata.parse_report("# Hello\n## New artists (1)\n### [Bad](javascript:alert(1))\n- fans: lots\nnonsense\n")
    assert s.title == "Hello" and s.picks[0].name == "Bad" and s.picks[0].url is None and s.picks[0].audience is None
    assert appdata.parse_report("") == appdata.ReportSummary()


def test_list_reports_newest_first_with_readable_labels(tmp_path):
    for i, n in enumerate(["scout-2026-12-12-preview.md", "scout-2026-12-12.md", "scout-2026-12-12-preview-2.md",
                           "scout-2026-12-13.md", "scout-2026-12-11-2.md", "notes.md", "scout-2026-13-40.md"]):
        (tmp_path / n).write_text("x")
        os.utime(tmp_path / n, (1_000_000 + i, 1_000_000 + i))   # written in this order
    labels = [e.label for e in appdata.list_reports(tmp_path)]
    assert labels == ["Dec 13 · Run", "Dec 12 · Preview 2", "Dec 12 · Run", "Dec 12 · Preview", "Dec 11 · Run 2"]
    assert appdata.list_reports(tmp_path / "missing") == []


# ---- feedback.txt and known_artists.txt ---------------------------------------------------------------------

def test_opinions_replace_earlier_lines_and_keep_comments(tmp_path):
    ops = appdata.Opinions(tmp_path)
    ops.set("Friko", "+")
    ops.set("Swapmeet", "-")
    ops.set("friko", "-")       # same artist, other case: replaces the + line
    plus, minus = ops.read()
    assert plus == {} and set(minus) == {"friko", "swapmeet"}
    ops.set("Swapmeet", None)
    text = (tmp_path / "feedback.txt").read_text()
    assert text.startswith("# Tell Music Scout") and "Swapmeet" not in text and "- friko" in text
    ops.set("+44", "+")         # a name starting with + survives
    assert "+44" in ops.read()[0].values()
    with pytest.raises(ValueError):
        ops.set("Friko", "?")


def test_never_list_adds_once_and_removes(tmp_path):
    nl = appdata.NeverList(tmp_path)
    assert nl.add("Radiohead") and not nl.add(" radiohead ")
    assert nl.add("Line\nbreak") and nl.read() == ["Radiohead", "Line break"]
    nl.remove("RADIOHEAD")
    assert nl.read() == ["Line break"]
    assert (tmp_path / "known_artists.txt").read_text().startswith("# Artists Music Scout should never")
    with pytest.raises(ValueError):
        nl.add("   ")


def test_clean_name():
    assert appdata.clean_name("  a\tb c  ") == "a b c"
    assert appdata.clean_name("# x") == "x" and appdata.clean_name("x" * 300) == "x" * 200


def test_likes_reflect_the_log_and_your_marks(tmp_path):
    paths = home(tmp_path, "h")
    fb = FeedbackStore(paths.data / "scout_log.json")
    a = fb.artist("friko", "Friko")
    a["recommended"].append("2026-12-10")
    a["signals"].update({"like": "2026-12-11", "follow": "2026-12-11"})
    b = fb.artist("barro", "Barro")
    b["recommended"].append("2026-12-10")
    b["removed"].update({"spotify:track:1": "2026-12-11", "spotify:track:2": "2026-12-11"})
    c = fb.artist("pinback", "Pinback")
    c["recommended"].append("2026-12-10")
    c["removed"]["spotify:track:3"] = "2026-12-11"
    appdata.Opinions(paths.data).set("New Dislike", "-")
    got = appdata.likes(paths, fb, dt.date(2026, 12, 13))
    assert [r.name for r in got.liked] == ["Friko"] and "liked a track" in got.liked[0].detail
    assert {r.name: r.detail for r in got.not_for_me} == {"Barro": "2 songs removed · no reason given",
                                                          "New Dislike": "marked Not for me (from the next run)"}
    assert [(r.name, r.detail) for r in got.split] == [("Pinback", "1 song removed")]
    appdata.Opinions(paths.data).set("Barro", "-")
    detail = {r.name: r.detail for r in appdata.likes(paths, fb, dt.date(2026, 12, 13)).not_for_me}
    assert detail["Barro"] == "2 songs removed · marked Not for me"
    appdata.Opinions(paths.data).set("Barro", "+")           # Allow again
    assert {r.name for r in appdata.likes(paths, fb, dt.date(2026, 12, 13)).not_for_me} == {"New Dislike"}
    appdata.Opinions(paths.data).set("Friko", "-")           # Not for me on a liked artist
    assert appdata.likes(paths, fb, dt.date(2026, 12, 13)).liked == []


def test_playlist_rows_newest_first(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    fb.record_playlist("p1", "s", dt.date(2026, 12, 10), [("a", "A", 10, ["u1"])])
    fb.record_playlist("p2", "s", dt.date(2026, 12, 12), [("b", "B", 10, ["u2"]), ("c", "C", 10, ["u3"])])
    fb.forget_playlist("p1")
    rows = appdata.playlist_rows(fb, dt.date(2026, 12, 13))
    assert [(r.playlist_id, r.artists) for r in rows] == [("p2", 2)]
    assert rows[0].url == "https://open.spotify.com/playlist/p2"


def test_open_feedback_never_crashes_or_writes(tmp_path):
    paths = home(tmp_path, "h")
    assert appdata.open_feedback(paths) == (None, "No playlists yet: they show here after your first run.")
    (paths.data / "scout_log.json").write_text("{broken")
    fb, why = appdata.open_feedback(paths)
    assert fb is None and "can't be read" in why
    assert (paths.data / "scout_log.json").read_text() == "{broken"


# ---- themes and preferences -----------------------------------------------------------------------------------

def test_presets_and_modes_are_readable():
    from music_scout.app.theme import COLOUR_BLIND, PRESETS, Appearance, contrast, contrast_checks, palette
    for name, c in PRESETS.items():
        assert all(r >= 4.5 for _, r in contrast_checks(palette(Appearance(colours=c)))), name
        for mode in COLOUR_BLIND:
            p = palette(Appearance(colours=c, colour_blind=mode))
            assert contrast(p.liked, p.surface) >= 4.5 and contrast(p.disliked, p.surface) >= 4.5, (name, mode)
    hc = palette(Appearance(high_contrast=True, overrides={"border": "#123456"}))
    assert hc.text == "#FFFFFF" and hc.border == "#FFFFFF" and all(r >= 7 for _, r in contrast_checks(hc))


def test_default_look_is_dark_and_follow_windows_only_when_asked():
    from music_scout.app.theme import Appearance, is_dark, palette
    a = Appearance()
    assert is_dark(palette(a).surface) and is_dark(palette(a, system_dark=False).surface)
    assert not is_dark(palette(Appearance(follow_windows=True), system_dark=False).surface)
    p = palette(Appearance(windows_accent=True), system_accent="#0067c0")
    assert p.accent == "#0067C0"


def test_appearance_from_dict_keeps_only_safe_values():
    from music_scout.app.theme import Appearance
    a = Appearance.from_dict({"colours": {"bg": "red", "text": "#ABCDEF"}, "font": 'x"; } * { color: red',
                              "size": 999, "radius": -4, "density": "huge", "side": "right",
                              "columns": ["fans", "evil"], "overrides": {"border": "#111111", "bg": "#222222"},
                              "high_contrast": "yes"})
    assert a.colours.bg == Appearance().colours.bg and a.colours.text == "#ABCDEF"
    assert a.font == "Segoe UI" and a.size == 150 and a.radius == 0 and a.density == "comfortable"
    assert a.side == "right" and a.columns == ("fans",) and a.overrides == {"border": "#111111"}
    assert a.high_contrast is False
    assert Appearance.from_dict(None) == Appearance.from_dict([1, 2]) == Appearance()


def test_theme_files_round_trip_and_refuse_anything_else():
    from music_scout.app.theme import PRESETS, Appearance, ThemeFileError, export_theme, import_theme
    a = Appearance(colours=PRESETS["Plum"], font="Georgia", size=120, side="icons", colour_blind="red-green")
    name, b = import_theme(export_theme("Late night", a).encode())
    assert name == "Late night" and b == a
    for bad in [b"not json", b"[]", json.dumps({"name": "x"}).encode(), b"\xff\xfe", b" " * 70_000]:
        with pytest.raises(ThemeFileError):
            import_theme(bad)
    name, c = import_theme(json.dumps({"music_scout_theme": 1, "name": "\x00Evil\nName", "spotify_token": "x",
                                       "colours": {"bg": "#000000"}}).encode())
    assert name == "EvilName" and c.colours.bg == "#000000" and "spotify_token" not in c.to_dict()


def test_stylesheet_has_every_value_filled_in():
    from music_scout.app.theme import PRESETS, Appearance, palette, stylesheet
    for c in PRESETS.values():
        for a in (Appearance(colours=c), Appearance(colours=c, high_contrast=True, density="compact", radius=0)):
            css = stylesheet(a, palette(a))
            assert css.count("{") == css.count("}") and "None" not in css and "{p." not in css


def test_prefs_round_trip_and_clamp(tmp_path):
    from music_scout.app.prefs import AppPrefs
    from music_scout.app.theme import PRESETS, Appearance
    p = AppPrefs()
    p.run = RunOptions(artists=30, balance=70, max_listeners=0, public=True)
    p.appearance = Appearance(colours=PRESETS["Forest"])
    p.themes = [("Mine", Appearance(size=110))]
    p.save(tmp_path / "app.json")
    q = AppPrefs.load(tmp_path / "app.json")
    assert q.run.artists == 30 and q.run.balance == 70 and q.run.max_listeners == 0 and q.run.public
    assert q.appearance == p.appearance and q.themes == p.themes
    (tmp_path / "bad.json").write_text(json.dumps({"run": {"artists": 10_000, "balance": "x", "max_listeners": -5},
                                                   "themes": "nope", "window": [10, 10]}))
    r = AppPrefs.load(tmp_path / "bad.json")
    assert r.run.artists == 45 and r.run.returning == 5 and r.run.balance == 60 and r.run.max_listeners is None and r.window == (800, 560)
    (tmp_path / "junk.json").write_text("{{{")
    assert AppPrefs.load(tmp_path / "junk.json").run == RunOptions()


def test_theme_values_of_the_wrong_type_never_crash():
    from music_scout.app.theme import Appearance, import_theme
    for bad in ([1], {"a": 1}, 3.5, None, True):
        a = Appearance.from_dict({"density": bad, "side": bad, "colour_blind": bad, "columns": bad, "font": bad})
        assert a == Appearance()
    name, a = import_theme(json.dumps({"music_scout_theme": 1, "density": ["x"], "side": {"a": 1}}).encode())
    assert a == Appearance()


# ---- fixes from the phase 2 test report -------------------------------------------------------------------

def test_the_learning_log_is_read_once_until_it_changes(tmp_path):        # P1
    paths = home(tmp_path, "h")
    fb = FeedbackStore(paths.data / "scout_log.json")
    fb.record_playlist("p1", "s", dt.date(2026, 12, 10), [("a", "A", 10, ["u1"])])
    fb.save()
    first, _ = appdata.open_feedback(paths)
    assert appdata.open_feedback(paths)[0] is first            # unchanged file: the same copy
    fb.record_playlist("p2", "s", dt.date(2026, 12, 11), [("b", "B", 10, ["u2"])])
    fb.save()
    os.utime(paths.data / "scout_log.json", ns=(1, time.time_ns() + 10_000_000))
    second, _ = appdata.open_feedback(paths)
    assert second is not first and len(second.data["playlists"]) == 2


def test_likes_are_worked_out_again_only_after_a_change(tmp_path):        # P1
    paths = home(tmp_path, "h")
    a, _ = appdata.likes_cached(paths, TODAY)
    assert appdata.likes_cached(paths, TODAY)[0] is a
    appdata.Opinions(paths.data).set("Friko", "-")
    b, _ = appdata.likes_cached(paths, TODAY)
    assert b is not a and "friko" in b.marked_not
    assert appdata.likes_cached(paths, TODAY + dt.timedelta(days=1))[0] is not b   # a new day: worked out again


def test_redact_hides_tokens_and_keeps_ordinary_text():                    # S4
    from music_scout.app.job import redact
    assert redact("Authorization: Bearer SUPERSECRET123") == "Authorization: Bearer [hidden]"
    assert redact('{"Authorization": "Discogs token=AbCd123456"}') == '{"Authorization": "Discogs token=[hidden]"}'
    assert redact('{"refresh_token": "AQBxyz12345678"}') == '{"refresh_token": "[hidden]"}'
    assert redact("https://x/cb?code=AQD12345678xyz&state=abc") == "https://x/cb?code=[hidden]&state=abc"
    for plain in ["Discogs wasn't checked: it needs a free token (add it in Settings)", "  + Friko (verified, score 9)",
                  "Note: SPOTIFY_CLIENT_SECRET in .env is no longer used", "code_challenge=abcdefgh123&state=x"]:
        assert redact(plain) == plain


def test_a_run_from_the_window_never_shows_a_token(tmp_path):              # S4
    from music_scout.app.job import run_job

    class Leaky(ApiSpotify):
        def _req(self, m, path, **kw):
            if "search" in path:
                raise RuntimeError("boom Authorization: Bearer SUPERSECRETACCESS")
            return super()._req(m, path, **kw)

    def boom(*a, **k):
        raise RuntimeError("refresh_token=SUPERSECRETREFRESH")
    lines = []
    run_job(ctx_for(home(tmp_path, "a")), RunOptions(), log=lines.append,
            make_spotify=lambda p, l: Leaky(), make_services=services)
    out = run_job(ctx_for(home(tmp_path, "b")), RunOptions(), log=lines.append,
                  make_spotify=lambda p, l: ApiSpotify(), make_services=boom)
    assert lines and not any("SUPERSECRET" in line for line in lines) and "SUPERSECRET" not in out.message
