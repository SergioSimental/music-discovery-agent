"""Offline tests: the vetting rules, plus the whole pipeline run against fake API clients."""
import datetime as dt

import pytest

from music_scout.musicbrainz import summarize
from music_scout.spotify import SpotifyRateLimited
from music_scout.pipeline import Settings, run
from music_scout.report import write_report
from music_scout.util import norm, parse_release_date
from music_scout.vetting import Evidence, ai_mentions, vet

TODAY = dt.date(2026, 12, 2)


def test_norm():
    assert norm("The Beatles") == norm("beatles") == norm("BEATLES")
    assert norm("Sigur Rós") == norm("Sigur Ros")
    assert norm("Simon & Garfunkel") == norm("Simon and Garfunkel")


def test_release_date_formats():
    assert parse_release_date("2019") == dt.date(2019, 1, 1)
    assert parse_release_date("2019-05") == dt.date(2019, 5, 1)
    assert parse_release_date("bad") is None


def test_ai_keywords():
    assert ai_mentions(["shoegaze", "AI generated"], "")
    assert ai_mentions([], "This project was made with AI using Suno.")
    assert not ai_mentions(["audio", "studio recordings"], "Recorded at Sound City studio.")
    assert not ai_mentions(["dream pop"], "A band from Leeds.")


def test_established_band_is_verified():
    v = vet(Evidence(
        "Real Band", TODAY, tags=["indie"], audience=80_000,
        mb={"begin": "2009", "url_types": ["bandcamp", "wikidata", "discogs", "songkick"], "release_years": [2011, 2015]},
        release_dates=[dt.date(2011, 3, 1), dt.date(2025, 6, 1)],
    ))
    assert v.verdict == "verified" and v.score >= 7


def test_content_farm_is_suspicious():
    dates = [TODAY - dt.timedelta(days=20 * i) for i in range(15)]
    v = vet(Evidence("Lofi Dreams 88", TODAY, audience=20, mb=None, release_dates=dates))
    assert v.verdict == "suspicious"


def test_ai_tag_always_wins():
    v = vet(Evidence("X", TODAY, tags=["ai music"], audience=1_000_000, mb={"begin": "1990"}, source_name="Last.fm"))
    assert v.verdict == "ai_tagged" and not v.keep


def test_small_new_artist_is_unverified_not_rejected():
    v = vet(Evidence("New Kid", TODAY, audience=300, mb={"begin": "2024", "url_types": ["bandcamp"], "release_years": [2025]},
                     release_dates=[dt.date(2025, 2, 1)]))
    assert v.verdict == "unverified"


def test_summarize_extracts_spotify_id():
    s = summarize({
        "id": "x", "name": "A", "life-span": {"begin": "2001"},
        "relations": [{"target-type": "url", "type": "free streaming",
                       "url": {"resource": "https://open.spotify.com/artist/abc123XYZ"}}],
        "release-groups": [{"first-release-date": "2003-04-01"}, {"first-release-date": ""}],
    })
    assert s["spotify_ids"] == ["abc123XYZ"] and s["release_years"] == [2003]


# ---------------------------------------------------------------- fake clients
class FakeSpotify:
    def __init__(self, rate_limit_after=None):
        self.searches = 0
        self.rate_limit_after = rate_limit_after

    def top_artists(self, rng):
        return [{"name": "Slowdive"}, {"name": "Beach House"}] if rng != "long_term" else [{"name": "Cocteau Twins"}]

    def saved_track_artists(self):
        return ["Mazzy Star"]

    def saved_album_artists(self):
        return []

    def followed_artists(self):
        raise RuntimeError("GET /me/following -> 403")   # one source failing must not stop the run

    def playlist_artists(self):
        return ["Hatchie"]

    def recent_artists(self):
        return []

    def artist_tracks(self, name, n, preferred=(), artist_id=None):
        self.searches += 1
        if self.rate_limit_after is not None and self.searches > self.rate_limit_after:
            raise SpotifyRateLimited(85_818)
        if name == "Ghost Act":
            return [], None
        sid = artist_id or norm(name)
        tracks = [{"uri": f"spotify:track:{sid}-{norm(t)}", "name": t, "url": None} for t in list(preferred)[:n]]
        return tracks, f"https://open.spotify.com/artist/{sid}"


class FakeSource:
    name = "Deezer"
    audience_label = "Deezer fans"
    audience_tiers = (20_000, 1_000, 50)
    default_max_audience = 1_000_000
    SIM = {
        "Slowdive": [("Whirr", 0.9), ("Mazzy Star", 0.8), ("Ambient AI Moods", 0.7), ("Ghost Act", 0.6), ("Huge Band", 0.5)],
        "Beach House": [("Whirr", 0.5), ("Hatchie", 0.8), ("Sufjan Stevens", 0.7), ("Alvvays", 0.6)],
        "Cocteau Twins": [("Lush", 0.9)],
    }

    def similar_artists(self, name, limit=40):
        return [{"name": n, "match": m, "mbid": None} for n, m in self.SIM.get(name, [])]

    def artist_info(self, name):
        listeners = {"Huge Band": 5_000_000, "Ambient AI Moods": 15}.get(name, 60_000)
        tags = ["ai generated"] if name == "Hatchie-AI" else ["dream pop"]
        return {"listeners": listeners, "tags": tags, "bio": "", "mbid": None}

    def top_tracks(self, name, limit=8):
        return ["Song A", "Song B", "Song C"]

    def release_dates(self, name):
        if name == "Ambient AI Moods":
            return [TODAY - dt.timedelta(days=10 * i) for i in range(20)]
        return [dt.date(2012, 1, 1)]

    def user_top_artists(self, user):
        return []


class FakeMB:
    def artist(self, name, mbid=None):
        if name in ("Ambient AI Moods", "Ghost Act"):
            return None
        ids = ["whirr123"] if name == "Whirr" else []
        return {"begin": "2010", "url_types": ["bandcamp", "discogs", "wikidata"], "release_years": [2012], "spotify_ids": ids}


def test_pipeline_end_to_end(tmp_path):
    history = {norm("Lush"): (TODAY - dt.timedelta(days=30)).isoformat()}
    sp = FakeSpotify()
    res = run(sp, FakeSource(), FakeMB(), Settings(n_artists=10, extra_known=("sufjan stevens",)), history, TODAY, log=lambda *_: None)
    picked = [p.candidate.name for p in res.picks]

    assert picked[0] == "Whirr"                      # near two of your favourites, ranked first
    assert "Mazzy Star" not in picked                # already in your saved tracks
    assert "Lush" not in picked                      # recommended 30 days ago
    assert "Hatchie" not in picked                   # in one of your playlists
    assert "Sufjan Stevens" not in picked            # listed in known_artists.txt
    assert [c.name for c, _ in res.dropped] == ["Ambient AI Moods"]
    skipped = dict(res.skipped)
    assert "too mainstream" in skipped["Huge Band"] and "not found" in skipped["Ghost Act"]
    assert res.picks[0].spotify_url.endswith("whirr123")   # Spotify ID taken from MusicBrainz link
    assert all(len(p.tracks) == 2 for p in res.picks)
    assert sp.searches == len(res.picks) + 1        # Spotify only searched for kept artists (+ Ghost Act)

    out = write_report(res, tmp_path / "r.md", TODAY, "https://open.spotify.com/playlist/x")
    text = out.read_text()
    assert "Whirr" in text and "Filtered out" in text and "content-farm pace" in text


def test_audience_tiers_follow_the_source():
    deezer = vet(Evidence("A", TODAY, audience=25_000))
    lastfm = vet(Evidence("A", TODAY, audience=25_000, audience_label="Last.fm listeners",
                          audience_tiers=(50_000, 5_000, 300), source_name="Last.fm"))
    assert "+2 25,000 Deezer fans" in deezer.reasons
    assert "+1 25,000 Last.fm listeners" in lastfm.reasons


# ---------------------------------------------------------------- Deezer client
from music_scout.deezer import Deezer, _quota_error
from music_scout.http import CachedClient


class FakeHttp:
    """Answers like api.deezer.com does."""
    def __init__(self):
        self.calls = []

    def get_json(self, url, params=None, cache=True, retry_if=None):
        path = url.replace("https://api.deezer.com", "")
        self.calls.append(path)
        if path == "/search/artist":
            if params["q"] == "Slowdive":
                return {"data": [{"id": 9, "name": "Slowdive Tribute Band"}, {"id": 1, "name": "Slowdive"}]}
            return {"data": []}
        if path == "/artist/1/related":
            return {"data": [{"id": 2, "name": "Whirr", "nb_fan": 30_000}, {"id": 3, "name": "Lush"}], "total": 2}
        if path == "/artist/2":
            return {"id": 2, "name": "Whirr", "nb_fan": 30_000, "link": "https://www.deezer.com/artist/2"}
        if path == "/artist/2/albums":
            if params["index"] == 0:
                return {"data": [{"release_date": "2012-05-01"}, {"release_date": "2015-01-01"}], "next": "more"}
            return {"data": [{"release_date": "2024-10-11"}, {"release_date": "0000-00-00"}]}
        if path == "/artist/2/top":
            return {"data": [{"title": "Mumble"}, {"title": "Ease"}]}
        return {"error": {"type": "DataException", "message": "no data", "code": 800}}


def test_deezer_client():
    http = FakeHttp()
    d = Deezer(http)
    sims = d.similar_artists("Slowdive")
    assert [s["name"] for s in sims] == ["Whirr", "Lush"]      # exact-name match skipped the tribute band
    assert sims[0]["match"] == 1.0 and sims[1]["match"] < 1.0
    info = d.artist_info("Whirr")                              # id remembered from the related list
    assert info["listeners"] == 30_000 and info["tags"] == []
    assert http.calls.count("/search/artist") == 1
    assert d.top_tracks("Whirr") == ["Mumble", "Ease"]
    assert d.similar_artists("Nobody") == [] and d.artist_info("Nobody") is None
    assert d.release_dates("Whirr") == [dt.date(2012, 5, 1), dt.date(2015, 1, 1), dt.date(2024, 10, 11)]


def test_quota_error_is_retried_not_cached(tmp_path, monkeypatch):
    class Resp:
        status_code = 200
        headers = {}
        def __init__(self, data): self._d = data
        def raise_for_status(self): pass
        def json(self): return self._d

    answers = [Resp({"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}}),
               Resp({"data": [{"id": 1, "name": "Slowdive"}]})]
    client = CachedClient(tmp_path)
    monkeypatch.setattr(client.session, "get", lambda *a, **k: answers.pop(0))
    monkeypatch.setattr("music_scout.http.time.sleep", lambda s: None)
    data = client.get_json("https://api.deezer.com/search/artist", {"q": "Slowdive"}, retry_if=_quota_error)
    assert data["data"][0]["name"] == "Slowdive" and not answers
    assert all("Quota" not in f.read_text() for f in tmp_path.glob("*.json"))


# ---------------------------------------------------------------- Spotify client
from music_scout.spotify import Spotify, SpotifyError


def make_spotify(responses):
    sp = Spotify.__new__(Spotify)            # skip the OAuth setup
    sp._load_search_cache(None)
    sp.requests_made = []
    def req(method, path, **kw):
        sp.requests_made.append(path)
        return responses[path.replace("https://api.spotify.com/v1", "").split("?")[0]]
    sp._req = req
    return sp


def test_my_playlists_marks_scout_playlists():
    sp = make_spotify({
        "/me": {"id": "sergi"},
        "/me/playlists": {"items": [
            {"id": "p1", "name": "Late night", "owner": {"id": "sergi"}, "snapshot_id": "s1"},
            {"id": "p2", "name": "Today's Top Hits", "owner": {"id": "spotify"}, "snapshot_id": "x"},
            {"id": "p3", "name": "Scout: Dec 07, 2026", "owner": {"id": "sergi"}, "snapshot_id": "y"},
        ], "next": None},
    })
    assert sp.my_playlists() == [
        {"id": "p1", "name": "Late night", "snapshot": "s1", "scout": False},
        {"id": "p3", "name": "Scout: Dec 07, 2026", "snapshot": "y", "scout": True},
    ]


def test_playlist_item_artists_handles_both_field_names():
    sp = make_spotify({"/playlists/p1/items": {"items": [
        {"item": {"artists": [{"name": "Smerz"}]}},
        {"track": {"artists": [{"name": "Yves Tumor"}]}},
        {"item": None},
    ], "next": None}})
    assert sp.playlist_item_artists("p1") == ["Smerz", "Yves Tumor"]


def test_followed_artists_unwraps_cursor_paging():
    sp = make_spotify({"/me/following": {"artists": {"items": [{"name": "Mk.gee"}], "next": None}}})
    assert sp.followed_artists() == ["Mk.gee"]


def test_artist_tracks_one_search_prefers_top_tracks():
    def t(name, artist, aid):
        return {"uri": f"spotify:track:{name}", "name": name, "external_urls": {"spotify": "u"},
                "artists": [{"name": artist, "id": aid, "external_urls": {"spotify": f"https://a/{aid}"}}]}
    sp = make_spotify({"/search": {"tracks": {"items": [
        t("Intro", "Whirr", "w1"), t("Other Song", "Whirr Tribute", "zz"),
        t("Mumble", "Whirr", "w1"), t("Mumble", "Whirr", "w1"), t("Ease", "Whirr", "w1"),
    ]}}})
    tracks, url = sp.artist_tracks("Whirr", 2, preferred=["Ease", "Mumble"])
    assert [x["name"] for x in tracks] == ["Ease", "Mumble"] and url == "https://a/w1"
    # second time: answered from the search cache, no Spotify request
    tracks2, _ = sp.artist_tracks("Whirr", 1, preferred=["Intro"])
    assert [x["name"] for x in tracks2] == ["Intro"] and sp.requests_made.count("/search") == 1


class Resp:
    def __init__(self, code, data=None, headers=None):
        self.status_code, self._d, self.headers = code, data, headers or {}
        self.content = b"{}" if data is not None else b""
        self.text = ""
    def json(self): return self._d


def make_live_spotify(monkeypatch, answers):
    import threading
    sp = Spotify.__new__(Spotify)
    sp._load_search_cache(None)
    sp._token_lock, sp.calls = threading.Lock(), 0
    sp._token = lambda: "t"
    sp.session = type("S", (), {"request": lambda self, *a, **k: answers.pop(0)})()
    monkeypatch.setattr("music_scout.spotify.time.sleep", lambda s: None)
    return sp


def test_spotify_retries_server_errors(monkeypatch):
    sp = make_live_spotify(monkeypatch, [Resp(502), Resp(503), Resp(200, {"ok": 1})])
    assert sp._req("GET", "/me/tracks") == {"ok": 1} and sp.calls == 3


def test_spotify_long_rate_limit_stops_immediately(monkeypatch):
    sp = make_live_spotify(monkeypatch, [Resp(429, headers={"Retry-After": "85818"})])
    try:
        sp._req("GET", "/me/tracks")
        raise AssertionError("should have raised")
    except SpotifyRateLimited as e:
        assert e.retry_after == 85818 and sp.calls == 1


def test_pipeline_keeps_partial_results_when_rate_limited():
    res = run(FakeSpotify(rate_limit_after=1), FakeSource(), FakeMB(), Settings(n_artists=10), {}, TODAY, log=lambda *_: None)
    assert len(res.picks) == 1 and "rate limit" in res.stopped_early


# ---------------------------------------------------------------- library cache
from music_scout.library import Library


class FakeLibrarySpotify:
    """A Spotify library that can change between runs, counting requests."""
    def __init__(self, liked, playlists):
        self.liked = liked            # newest first: [(id, [artists])]
        self.playlists = playlists    # {id: (snapshot, [artists])}
        self.requests = 0

    def saved_page(self, kind, offset):
        self.requests += 1
        rows = self.liked if kind == "tracks" else []
        return len(rows), rows[offset:offset + 50]

    def my_playlists(self):
        self.requests += 1
        return [{"id": k, "name": k, "snapshot": v[0]} for k, v in self.playlists.items()]

    def playlist_item_artists(self, pid):
        self.requests += 1
        return self.playlists[pid][1]


def test_library_reads_only_changes_but_stays_complete(tmp_path):
    liked = [(f"t{i}", [f"Artist {i}"]) for i in range(500, 0, -1)]   # 500 songs, newest first
    sp = FakeLibrarySpotify(liked, {"p1": ("a", ["Smerz"]), "p2": ("b", ["Mk.gee"])})
    cache = tmp_path / "library.json"

    lib = Library(sp, cache, TODAY, log=lambda *_: None)
    assert len(set(lib.saved_track_artists())) == 500 and sp.requests == 10
    assert sorted(lib.playlist_artists()) == ["Mk.gee", "Smerz"]
    lib.save()

    # next run: 2 new liked songs, one playlist edited
    sp.liked = [("t502", ["New Artist B"]), ("t501", ["New Artist A"])] + liked
    sp.playlists["p2"] = ("c", ["Mk.gee", "Dijon"])
    sp.requests = 0
    lib = Library(sp, cache, TODAY, log=lambda *_: None)
    artists = set(lib.saved_track_artists())
    assert len(artists) == 502 and "New Artist A" in artists
    assert sorted(lib.playlist_artists()) == ["Dijon", "Mk.gee", "Smerz"]
    assert sp.requests == 1 + 1 + 1     # one liked-songs page, the playlist list, the one edited playlist

    # a song was unliked: counts don't add up, so liked songs are re-read in full
    sp.liked = sp.liked[:-1]
    lib = Library(sp, cache, TODAY, log=lambda *_: None)
    assert "Artist 1" not in set(lib.saved_track_artists())


def test_library_full_refresh_after_30_days(tmp_path):
    sp = FakeLibrarySpotify([("t1", ["A"])], {})
    cache = tmp_path / "library.json"
    lib = Library(sp, cache, TODAY, log=lambda *_: None); lib.saved_track_artists(); lib.save()
    later = Library(sp, cache, TODAY + dt.timedelta(days=31), log=lambda *_: None)
    assert "tracks" not in later.data


def test_search_cache_survives_restart(tmp_path):
    path = tmp_path / "searches.json"
    sp = Spotify.__new__(Spotify); sp._load_search_cache(str(path))
    sp._search_artist_tracks = lambda name, aid: ([{"uri": "u1", "name": "Song", "url": None}], "https://a")
    sp.artist_tracks("Smerz", 1); sp.save_search_cache()
    again = Spotify.__new__(Spotify); again._load_search_cache(str(path))
    again._search_artist_tracks = lambda *a: (_ for _ in ()).throw(AssertionError("should use cache"))
    assert again.artist_tracks("Smerz", 1)[0][0]["uri"] == "u1"


# ---------------------------------------------------------------- learning from feedback
from music_scout.feedback import FeedbackStore, parse_feedback_file, HIT


def view(**parts):
    base = {"liked": set(), "albums": set(), "followed": set(), "playlists": set(), "top_short": set(), "recent": set()}
    base.update({k: set(v) for k, v in parts.items()})
    return base


def scout_store(tmp_path, day=TODAY):
    fb = FeedbackStore(tmp_path / "log.json")
    fb.record_playlist("pl1", "snap1", day, [
        ("whirr", "Whirr", 30_000, ["u:w1", "u:w2"]),
        ("hatchie", "Hatchie", 40_000, ["u:h1", "u:h2"]),
        ("lush", "Lush", 90_000, ["u:l1", "u:l2"]),
    ])
    return fb


def test_each_signal_scores_as_documented(tmp_path):
    fb = scout_store(tmp_path)
    fb.observe_library(view(followed={"whirr"}, albums={"whirr"}, liked={"hatchie"}, recent={"hatchie"}), TODAY)
    assert fb.affinity("whirr", TODAY) == 8.0          # follow 4 + album 4
    assert fb.affinity("hatchie", TODAY) == 4.0        # like 3 + one day of plays 1
    assert fb.affinity("lush", TODAY) == 0.0           # nothing yet, too early to call a miss
    assert set(fb.hits(TODAY)) == {"whirr", "hatchie"}


def test_removing_a_track_is_a_thumbs_down_and_blocks(tmp_path):
    fb = scout_store(tmp_path)
    assert fb.observe_playlist("pl1", "snap2", ["u:w1", "u:w2", "u:h1", "u:h2", "u:l2"], TODAY) == 1
    assert fb.affinity("lush", TODAY) == -3.0 and "lush" in fb.blocked()
    assert fb.observe_playlist("pl1", "snap2", [], TODAY) == 0       # same snapshot: nothing re-counted
    assert fb.observe_playlist("pl1", "snap3", ["u:w1", "u:w2", "u:h1", "u:h2"], TODAY) == 1
    assert fb.affinity("lush", TODAY) == -6.0


def test_unlike_and_no_reaction(tmp_path):
    fb = scout_store(tmp_path)
    fb.observe_library(view(liked={"hatchie"}), TODAY)
    later = TODAY + dt.timedelta(days=30)
    fb.observe_library(view(), later)                   # Hatchie unliked; nobody else touched
    assert fb.affinity("hatchie", later) < 0            # changed your mind: -1, the like is gone
    assert fb.affinity("lush", later) == pytest.approx(-0.5 * 0.5 ** (2 / 90), rel=1e-3)   # no reaction after 4 weeks
    assert "hatchie" not in fb.misses(later) or fb.affinity("hatchie", later) <= -0.5


def test_points_fade_with_a_90_day_half_life(tmp_path):
    fb = scout_store(tmp_path)
    fb.observe_library(view(followed={"whirr"}), TODAY)
    assert fb.affinity("whirr", TODAY + dt.timedelta(days=90)) == pytest.approx(2.0)


def test_manual_feedback_file():
    plus, minus = parse_feedback_file("# comment\n+ Smerz\n-  Lush \n+ Lush\n- \nrandom line")
    assert plus == {"smerz": "Smerz", "lush": "Lush"} and minus == {}      # last mention wins


def test_manual_plus_and_minus(tmp_path):
    fb = scout_store(tmp_path)
    fb.observe_manual({"smerz": "Smerz"}, {"whirr": "Whirr"}, TODAY)
    assert fb.affinity("smerz", TODAY) == 4.0 and "smerz" in fb.hits(TODAY)
    assert "whirr" in fb.blocked()
    fb.observe_manual({}, {}, TODAY)                    # lines deleted: taken back
    assert fb.affinity("smerz", TODAY) == 0.0 and "whirr" not in fb.blocked()


def test_learned_mainstream_cutoff(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    fb.record_playlist("p", "s", TODAY, [(f"a{i}", f"A{i}", 10_000 * (i + 1), [f"u{i}"]) for i in range(6)])
    fb.observe_library(view(followed={f"a{i}" for i in range(6)}), TODAY)
    assert fb.suggested_max_audience(TODAY, 1_000_000) == 180_000    # 90th percentile 60k x 3
    fb2 = FeedbackStore(tmp_path / "log2.json")
    assert fb2.suggested_max_audience(TODAY, 1_000_000) is None       # fewer than 5 hits: leave it alone


def test_legacy_history_is_carried_over(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json", legacy_history={"whirr": "2026-11-01"})
    assert fb.last_recommended() == {"whirr": "2026-11-01"}


def test_playlist_stats(tmp_path):
    fb = scout_store(tmp_path)
    fb.observe_library(view(followed={"whirr"}), TODAY)
    fb.observe_playlist("pl1", "s2", ["u:w1", "u:w2", "u:h1", "u:h2", "u:l1"], TODAY)
    [s] = fb.playlist_stats(TODAY)
    assert s["hits"] == ["Whirr"] and s["removed"] == 1 and s["no_reaction"] == 1


# ---------------------------------------------------------------- the whole loop, over two weeks
class LearningSpotify(FakeSpotify):
    """Fake Spotify whose library the 'user' changes between runs."""
    def __init__(self):
        super().__init__()
        self.liked, self.followed, self.scout_uris = ["Mazzy Star"], [], {}

    def saved_track_artists(self): return self.liked
    def playlist_artists(self): return []
    def followed_artists(self): return self.followed
    def playlist_uris(self, pid): return self.scout_uris[pid]


class LearningLibrary:
    def __init__(self, sp): self.sp, self.scout_snapshots = sp, {}
    def __getattr__(self, name): return getattr(self.sp, name)


class LearningSource(FakeSource):
    SIM = {
        "Slowdive": [("Whirr", 0.9), ("Nothing", 0.85), ("Lush", 0.6)],
        "Beach House": [("Hatchie", 0.9), ("Alvvays", 0.5), ("Lush", 0.6)],
        "Cocteau Twins": [("Lush", 0.9)],
        "Whirr": [("Nothing", 0.9), ("Fleshwater", 0.8)],        # artists near a future hit
        "Hatchie": [("Alvvays", 0.9), ("Lush", 0.3)],
    }


def test_learning_loop_end_to_end(tmp_path):
    sp, src = LearningSpotify(), LearningSource()
    lib, fb = LearningLibrary(sp), FeedbackStore(tmp_path / "log.json")
    settings = Settings(n_artists=4, tracks_per_artist=1)

    week1 = run(sp, src, FakeMB(), settings, fb.last_recommended(), TODAY, log=lambda *_: None, library=lib, feedback=fb)
    picked1 = [p.candidate.name for p in week1.picks]
    assert "Whirr" in picked1 and "Fleshwater" not in picked1
    fb.record_playlist("pl1", "s1", TODAY, [(p.candidate.key, p.candidate.name, p.listeners, [t["uri"] for t in p.tracks])
                                             for p in week1.picks])

    # during the week: you follow Whirr and remove the track by Hatchie
    sp.followed = ["Whirr"]
    hatchie_uri = next(t["uri"] for p in week1.picks if p.candidate.name == "Hatchie" for t in p.tracks)
    sp.scout_uris["pl1"] = [t["uri"] for p in week1.picks for t in p.tracks if t["uri"] != hatchie_uri]
    lib.scout_snapshots = {"pl1": "s2"}

    week2_day = TODAY + dt.timedelta(days=7)
    week2 = run(sp, src, FakeMB(), Settings(n_artists=5, tracks_per_artist=1, repeat_after_days=0),
                fb.last_recommended(), week2_day, log=lambda *_: None, library=lib, feedback=fb)
    picked2 = [p.candidate.name for p in week2.picks]
    assert week2.new_removals == 1
    assert "Whirr" in week2.hit_seeds                     # your new favourite is now a starting point
    assert "Fleshwater" in picked2                         # found only through Whirr
    assert "Hatchie" not in picked2                        # removed: never again
    nothing = next(p.candidate for p in week2.picks if p.candidate.name == "Nothing")
    assert nothing.near_hits == ["Whirr"] and nothing.adjust == pytest.approx(1.15)
    alvvays = next((p.candidate for p in week2.picks if p.candidate.name == "Alvvays"), None)
    assert alvvays is None or alvvays.near_misses == ["Hatchie"]

    out = write_report(week2, tmp_path / "r.md", week2_day, None, fb)
    text = out.read_text(encoding="utf-8")
    assert "How your recent Scout playlists did" in text and "past Scout discoveries you liked: Whirr" in text


# ---------------------------------------------------------------- outages
from music_scout.http import ServiceUnavailable
import requests


def test_dropped_connection_is_retried_on_a_fresh_connection(tmp_path, monkeypatch):
    client = CachedClient(tmp_path)
    calls = {"n": 0}
    class Ok:
        status_code, headers = 200, {}
        def raise_for_status(self): pass
        def json(self): return {"artists": []}
    def get(*a, **k):
        calls["n"] += 1
        if calls["n"] < 3:
            raise requests.ConnectionError("Connection aborted: WinError 10054")
        return Ok()
    monkeypatch.setattr("music_scout.http.time.sleep", lambda s: None)
    monkeypatch.setattr(CachedClient, "_new_session", staticmethod(lambda: type("S", (), {"get": staticmethod(get)})()))
    client.session = client._new_session()
    assert client.get_json("https://musicbrainz.org/ws/2/artist/") == {"artists": []} and calls["n"] == 3


def test_service_down_raises_clear_error(tmp_path, monkeypatch):
    client = CachedClient(tmp_path)
    def get(*a, **k): raise requests.ConnectionError("reset")
    monkeypatch.setattr("music_scout.http.time.sleep", lambda s: None)
    monkeypatch.setattr(CachedClient, "_new_session", staticmethod(lambda: type("S", (), {"get": staticmethod(get)})()))
    client.session = client._new_session()
    with pytest.raises(ServiceUnavailable, match="musicbrainz.org unreachable"):
        client.get_json("https://musicbrainz.org/ws/2/artist/")


class FlakyMB(FakeMB):
    def __init__(self, down_for=()):
        self.down_for = set(down_for)
    def artist(self, name, mbid=None):
        if name in self.down_for or "*" in self.down_for:
            raise ServiceUnavailable("https://musicbrainz.org/ws/2/artist/", "ConnectionError after 6 tries")
        return super().artist(name, mbid)


def test_one_unreachable_artist_is_skipped_not_fatal():
    res = run(FakeSpotify(), FakeSource(), FlakyMB({"Whirr"}), Settings(n_artists=10), {}, TODAY, log=lambda *_: None)
    assert "Whirr" not in [p.candidate.name for p in res.picks] and res.picks
    assert "couldn't be checked" in dict(res.skipped)["Whirr"] and not res.stopped_early


def test_long_outage_stops_but_keeps_picks_and_allows_playlist():
    class DownAfterFirst(FlakyMB):
        def artist(self, name, mbid=None):
            self.down_for = {"*"} if getattr(self, "served", False) else set()
            self.served = True
            return super().artist(name, mbid)
    many = FakeSource()
    many.SIM = {"Slowdive": [(f"Band {i}", 1 - i / 100) for i in range(20)]}
    res = run(FakeSpotify(), many, DownAfterFirst(), Settings(n_artists=10), {}, TODAY, log=lambda *_: None)
    assert len(res.picks) == 1 and "musicbrainz.org stopped responding" in res.stopped_early
    assert not res.spotify_blocked                       # Spotify is fine: the playlist can still be made
