"""The command line's own part: data/genres.txt, data/stop_similar.txt and the options for returning artists."""
import sys

import pytest

import scout
from music_scout.feedback import FeedbackStore
from test_scout import FakeMB, FakeSource, FakeSpotify


# ---- artists not to start from ----------------------------------------------------------------------------

def _run(stop=(), feedback=None, n=1, plus=None):
    from music_scout.pipeline import Settings, run
    from test_scout import FakeMB, FakeSource, FakeSpotify, QUIET, TODAY
    asked = []

    class Source(FakeSource):
        def similar_artists(self, name, limit=40):
            asked.append(name)
            return super().similar_artists(name, limit)
    res = run(FakeSpotify(), Source(), FakeMB(), Settings(n_artists=n, stop_similar=stop, manual_plus=plus or {}), {}, TODAY,
              feedback=feedback, **QUIET)
    return res, asked


def test_a_turned_off_artist_is_never_searched():
    res, asked = _run()
    first = res.seeds[0]
    assert first in asked
    for n in (1, 50):               # 50: comes up short, so it searches wider too
        res, asked = _run((first.upper(),), n=n)
        assert first not in res.seeds and first not in asked and res.seeds
    res, asked = _run(tuple(_run()[0].seeds) + tuple(_run(n=50)[1]))
    assert not res.picks            # everything turned off: no crash, just nothing found


def test_a_turned_off_past_hit_stays_a_hit_but_leads_nowhere(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    a = fb.artist("likedact", "Liked Act")
    a["recommended"].append("2026-07-01")
    from test_scout import TODAY
    plus = {"likedact": "Liked Act"}
    res, asked = _run(feedback=fb, n=50, plus=plus)
    assert "Liked Act" in res.hit_seeds and "Liked Act" in asked
    res, asked = _run(("Liked Act",), feedback=fb, n=50, plus=plus)
    assert not res.hit_seeds and "Liked Act" not in asked and "likedact" in fb.hits(TODAY)


# ---- a whole run from the command line --------------------------------------------------------------------

@pytest.fixture
def cli(tmp_path, monkeypatch):
    """scout.py in an empty folder, with made-up services. Returns go(*options) -> (exit code, the run's settings)."""
    got = []

    class Sp(FakeSpotify):
        calls, _searches, made = 0, {}, []
        def save_search_cache(self): pass
        def create_playlist(self, name, description, public=False):
            self.made.append(description)
            return {"id": f"p{len(self.made)}", "external_urls": {"spotify": "https://open.spotify.com/playlist/p"}}
        def add_items(self, pid, uris): return "snap"

    class Extra:
        notice = wikidata = wikipedia = discogs = None

    class Src(FakeSource):
        default_max_audience = 500_000
    sp, real = Sp(), scout.run
    monkeypatch.setattr(scout, "ROOT", tmp_path)
    monkeypatch.setattr(scout, "DATA", tmp_path / "data")
    monkeypatch.setattr(scout, "load_dotenv", lambda *a: None)
    monkeypatch.delenv("LASTFM_API_KEY", raising=False)
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "id")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "secret")
    monkeypatch.setattr(scout, "Spotify", lambda *a, **k: sp)
    monkeypatch.setattr(scout, "Deezer", type("Deezer", (Src,), {"__init__": lambda self, *a: None}))
    monkeypatch.setattr(scout, "MusicBrainz", lambda *a: FakeMB())
    monkeypatch.setattr(scout, "ExtraSources", lambda *a: Extra())
    monkeypatch.setattr(scout, "Library", lambda *a, **k: None)

    def run(*a, **k):
        got.append(a[3])
        return real(*a, **k)
    monkeypatch.setattr(scout, "run", run)

    def go(*options):
        monkeypatch.setattr(sys, "argv", ["scout.py", *options])
        return scout.main(), got[-1]
    go.sp, go.data = sp, tmp_path / "data"
    return go


def test_the_defaults_and_the_files_it_makes(cli):
    code, s = cli("--dry-run")
    assert code == 0
    assert (s.n_artists, s.tracks_per_artist, s.returning, s.returning_tracks) == (15, 2, 5, 2)
    assert s.max_listeners == 500_000 and s.stop_similar == () and not s.more_genres and not s.less_genres
    assert {p.name for p in cli.data.glob("*.txt")} == {"feedback.txt", "genres.txt", "known_artists.txt",
                                                        "stop_similar.txt"}


def test_options_and_your_lists_reach_the_run(cli):
    cli.data.mkdir()
    (cli.data / "genres.txt").write_text("# mine\n+ Cumbia\n- Indie rock\n", encoding="utf-8-sig")
    (cli.data / "stop_similar.txt").write_text("Outkast\n\n# not this one\n", encoding="utf-8-sig")
    _, s = cli("--dry-run", "--returning", "0", "--returning-tracks", "1", "--max-listeners", "0")
    assert s.more_genres == {"cumbia": "Cumbia"} and list(s.less_genres.values()) == ["Indie rock"]
    assert s.stop_similar == ("Outkast",) and (s.returning, s.returning_tracks) == (0, 1) and s.max_listeners is None
    assert s.genre_cache == cli.data.parent / ".cache"


def test_a_real_run_brings_someone_back_and_remembers_it(cli, capsys):
    import datetime as dt
    cli.data.mkdir()
    fb, old = FeedbackStore(cli.data / "scout_log.json"), dt.date.today() - dt.timedelta(days=20)
    song = lambda n: {"uri": f"spotify:track:{n}", "name": n}
    fb.record_playlist("a", "s", old, [("back", "Back", 9, [song("one"), song("two")], "back")])
    fb.record_playlist("b", "s", old + dt.timedelta(days=5), [("other", "Other", 9, [song("three")], "other")])
    fb.data["artists"]["back"]["removed"] = {"spotify:track:one": old.isoformat()}
    fb.save()
    code, _ = cli("--artists", "2")
    out = capsys.readouterr().out
    assert code == 0 and "and 1 returning" in out and "and 1 returning" in cli.sp.made[-1]
    assert FeedbackStore(cli.data / "scout_log.json").turns() == {"back": [(dt.date.today().isoformat(), "split")]}
    report, = (cli.data.parent / "reports").glob("*.md")
    assert "## Returning artists (1)" in report.read_text("utf-8")
