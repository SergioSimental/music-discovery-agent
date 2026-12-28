"""Offline tests. Every external service is faked; many cases come straight from real Music Scout reports."""
import datetime as dt

import pytest
import requests

from music_scout.deezer import Deezer, _quota_error
from music_scout.feedback import HIT, FeedbackStore, parse_feedback_file
from music_scout.http import CachedClient, ServiceUnavailable
from music_scout.library import Library
from music_scout.musicbrainz import summarize
from music_scout.pipeline import (Candidate, ExtraSourceGuard, Settings, gather_candidates, gather_evidence,
                                  link_spotify, mark_neighbours, run)
from music_scout.report import write_report
from music_scout.sources import Discogs, Wikidata, Wikipedia
from music_scout.spotify import Spotify, SpotifyRateLimited
from music_scout.tracks import choose_tracks, split_title
from music_scout.util import norm, parse_release_date
from music_scout.vetting import Evidence, ai_mentions, career_start, vet

TODAY = dt.date(2026, 12, 9)
QUIET = dict(log=lambda *_: None)


# ================================================================= basics

@pytest.fixture(autouse=True)
def _no_page_pause(monkeypatch):
    """Full library reads pause between pages to be gentle with Spotify; tests don't need to wait."""
    import music_scout.library as library_mod
    monkeypatch.setattr(library_mod, "PAGE_PAUSE", 0)

def test_norm():
    assert norm("The Beatles") == norm("beatles") == norm("BEATLES")
    assert norm("Sigur Rós") == norm("Sigur Ros")
    assert norm("Simon & Garfunkel") == norm("Simon and Garfunkel")


def test_release_date_formats():
    assert parse_release_date("2019") == dt.date(2019, 1, 1)
    assert parse_release_date("2019-05") == dt.date(2019, 5, 1)
    assert parse_release_date("bad") is None and parse_release_date("0000-00-00") is None


def test_ai_keywords():
    assert ai_mentions(["shoegaze", "AI generated"], "")
    assert ai_mentions([], "The project was made with AI using Suno.")
    assert not ai_mentions(["audio", "studio recordings"], "Recorded at Sound City studio.")
    assert not ai_mentions([], "Her 2019 album explores artificial intelligence and loneliness.")


# ================================================================= the AI check (vetting)
def mb(**kw):
    base = {"type": "Group", "begin": None, "url_types": [], "release_years": [], "spotify_ids": [],
            "wikidata": None, "discogs": None}
    base.update(kw)
    return base


def test_birth_year_is_never_a_career_start():
    # Real case: Pino Palladino "active since 1957" was his birth year
    ev = Evidence("Pino Palladino", TODAY, mb=mb(type="Person", begin="1957"))
    assert career_start(ev) == (None, "")
    assert not any("since 1957" in r for r in vet(ev).reasons)


def test_career_start_uses_real_career_dates():
    ev = Evidence("Flatbush Zombies", TODAY, mb=mb(type="Group", begin="2011", release_years=[2012]),
                  wikidata={"work_start": None, "formed": 2010, "wikipedias": []},
                  discogs={"releases": 5, "first_year": 2012, "physical": True},
                  release_dates=[dt.date(2013, 1, 1)])
    assert career_start(ev) == (2010, "group formed (Wikidata)")
    person = Evidence("Mary Halvorson", TODAY, mb=mb(type="Person", begin="1980", release_years=[2005]),
                      wikidata={"work_start": 2002, "formed": None, "wikipedias": ["enwiki"]})
    assert career_start(person) == (2002, "career start on Wikidata")


def test_well_documented_act_scores_high():
    v = vet(Evidence("Broken Social Scene", TODAY, audience=33_384,
                     mb=mb(begin="1999", url_types=["allmusic", "bandcamp", "discogs", "wikidata"], release_years=[2001]),
                     wikidata={"work_start": 1999, "formed": 1999, "wikipedias": ["enwiki", "frwiki"]},
                     discogs={"releases": 40, "first_year": 2001, "physical": True}))
    assert v.verdict == "verified"
    assert v.score == 1 + 1 + 1 + 1 + 1 + 1 + 2 + 2     # MB, Wikidata, Wikipedia, Discogs, physical, career, links, audience
    assert any(r.startswith("+1 career since 1999") for r in v.reasons)


def test_new_real_artist_passes_without_an_early_start():
    # A 2024 debut with a footprint in several independent places
    v = vet(Evidence("New Band", TODAY, audience=1_500,
                     mb=mb(url_types=["bandcamp", "social network", "soundcloud"], release_years=[2024]),
                     discogs={"releases": 2, "first_year": 2024, "physical": False},
                     release_dates=[dt.date(2024, 5, 1)]))
    assert v.verdict == "verified" and v.score == 1 + 1 + 2 + 1


def test_content_farm_is_suspicious():
    dates = [TODAY - dt.timedelta(days=20 * i) for i in range(15)]
    v = vet(Evidence("Lofi Dreams 88", TODAY, audience=20, release_dates=dates))
    assert v.verdict == "suspicious"


def test_wikipedia_saying_ai_drops_the_artist():
    v = vet(Evidence("Fake Band", TODAY, bio="Fake Band is an AI-generated music project.", audience=900_000,
                     mb=mb(), wikidata={"wikipedias": ["enwiki"]}))
    assert v.verdict == "ai_tagged" and "Wikipedia" in v.reasons[0]


def test_unreachable_extra_source_is_noted_not_fatal():
    v = vet(Evidence("X", TODAY, mb=mb(), notes=["(Discogs not checked: api.discogs.com unreachable)"]))
    assert "(Discogs not checked: api.discogs.com unreachable)" in v.reasons


def test_summarize_extracts_links():
    s = summarize({
        "id": "x", "name": "A", "type": "Person", "life-span": {"begin": "2001"},
        "relations": [
            {"target-type": "url", "type": "free streaming", "url": {"resource": "https://open.spotify.com/artist/abc123XYZ"}},
            {"target-type": "url", "type": "wikidata", "url": {"resource": "https://www.wikidata.org/wiki/Q12345"}},
            {"target-type": "url", "type": "discogs", "url": {"resource": "https://www.discogs.com/artist/987-A"}},
        ],
        "release-groups": [{"first-release-date": "2003-04-01"}, {"first-release-date": ""}],
    })
    assert s["spotify_ids"] == ["abc123XYZ"] and s["wikidata"] == "Q12345" and s["discogs"] == "987"
    assert s["release_years"] == [2003] and s["type"] == "Person"


# ================================================================= Wikidata / Wikipedia / Discogs clients
class CannedHttp:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def get_json(self, url, params=None, cache=True, retry_if=None, valid=None):
        self.calls.append(url)
        for prefix, answer in self.answers.items():
            if url.startswith(prefix):
                if isinstance(answer, Exception):
                    raise answer
                return answer
        return None


def test_wikidata_reads_career_start_not_birth():
    entity = {"id": "Q1", "claims": {
        "P31": [{"mainsnak": {"datavalue": {"value": {"id": "Q5"}}}}],                            # human
        "P569": [{"mainsnak": {"datavalue": {"value": {"time": "+1957-10-17T00:00:00Z"}}}}],       # birth: ignored
        "P2031": [{"mainsnak": {"datavalue": {"value": {"time": "+1978-00-00T00:00:00Z"}}}}],
        "P571": [{"mainsnak": {"datavalue": {"value": {"time": "+1957-00-00T00:00:00Z"}}}}],
        "P1902": [{"mainsnak": {"datavalue": {"value": "5vjTuHApbJQOo9L3Ro2KM8"}}}],
    }, "sitelinks": {"enwiki": {"title": "Pino Palladino"}, "itwiki": {"title": "Pino Palladino"},
                     "commonswiki": {"title": "Category:X"}}}
    wd = Wikidata(CannedHttp({"https://www.wikidata.org": {"entities": {"Q1": entity}}})).artist("Q1")
    assert wd["work_start"] == 1978 and wd["formed"] is None     # a person's "inception" isn't used
    assert wd["spotify_ids"] == ["5vjTuHApbJQOo9L3Ro2KM8"]
    assert wd["wikipedias"] == ["enwiki", "itwiki"] and wd["enwiki_title"] == "Pino Palladino"


def test_discogs_counts_main_releases_and_physical_formats():
    data = {"pagination": {"items": 3}, "releases": [
        {"year": 2019, "role": "Main", "type": "release", "format": "File, MP3, Single"},
        {"year": 2021, "role": "Main", "type": "release", "format": "Vinyl, LP, Album"},
        {"year": 2015, "role": "Appearance", "type": "release", "format": "CD"},
    ]}
    dc = Discogs(CannedHttp({"https://api.discogs.com": data})).artist("1")
    assert dc == {"releases": 2, "other_roles": 1, "page_full": False, "first_year": 2019, "physical": True}
    digital = Discogs(CannedHttp({"https://api.discogs.com": {"releases": [
        {"year": 2023, "role": "Main", "format": "File, FLAC, EP"}]}})).artist("2")
    assert digital["physical"] is False


def test_wikipedia_summary():
    w = Wikipedia(CannedHttp({"https://en.wikipedia.org": {"extract": "A Brazilian singer."}}))
    assert w.summary("Tom Zé") == "A Brazilian singer."


# ================================================================= choosing tracks
def raw_track(name, *artists, uri=None):
    return {"uri": uri or f"spotify:track:{norm(name)}-{norm(artists[0][0])}", "name": name, "url": None,
            "artists": [{"id": i, "name": n, "url": f"https://open.spotify.com/artist/{i}"} for n, i in artists]}


def test_title_parsing_from_real_reports():
    assert split_title("Starlight - Skrillex & ring noord Remix") == ("starlight", "Skrillex & ring noord", True)
    assert split_title("Light Stops Dripping Through The Stars - Sewerslvt Remix")[1] == "Sewerslvt"
    assert split_title("Stupid Bitches - Panda Bear Version")[1] == "Panda Bear"
    assert split_title("Highfield (feat. Panda Bear)") == ("highfield", None, False)
    assert split_title("Song - Remastered 2011") == ("song", None, True)
    assert split_title("Song - Radio Edit") == ("song", None, True)
    assert split_title("Song (Part 2)") == ("songpart2", None, False)


def test_own_songs_beat_features():
    # Real case: Smino got "Louie Bag (feat. Smino)" as his top track
    raw = [raw_track("Louie Bag (feat. Smino)", ("Other Artist", "o1"), ("Smino", "s1")),
           raw_track("Anita", ("Smino", "s1")), raw_track("Netflix & Dusse", ("Smino", "s1"))]
    pop = [{"title": "Louie Bag", "rank": 500_000}, {"title": "Anita", "rank": 600_000},
           {"title": "Netflix & Dusse", "rank": 450_000}]
    r = choose_tracks(raw, "Smino", 2, pop)
    assert [t["name"] for t in r["tracks"]] == ["Anita", "Netflix & Dusse"]


def test_a_much_more_popular_feature_can_still_make_it():
    raw = [raw_track("Big Hit (feat. Guest)", ("Star", "x"), ("Guest", "g1")), raw_track("Deep Cut", ("Guest", "g1"))]
    pop = [{"title": "Big Hit", "rank": 1_000_000}, {"title": "Deep Cut", "rank": 100_000}]
    r = choose_tracks(raw, "Guest", 1, pop)
    assert r["tracks"][0]["name"] == "Big Hit (feat. Guest)" and r["tracks"][0]["role"] == "feature"


def test_remixes_belong_to_the_remixer_and_versions_collapse():
    # Real case: Danny L Harle got "Starlight" and its Skrillex remix
    raw = [raw_track("Starlight - Skrillex & ring noord Remix", ("Danny L Harle", "d1"), ("Skrillex", "k1")),
           raw_track("Starlight", ("Danny L Harle", "d1")), raw_track("Starlight - Extended Mix", ("Danny L Harle", "d1")),
           raw_track("On A Mountain", ("Danny L Harle", "d1"))]
    danny = choose_tracks(raw, "Danny L Harle", 2, [])
    assert [t["name"] for t in danny["tracks"]] == ["Starlight", "On A Mountain"]
    skrillex = choose_tracks(raw, "Skrillex", 2, [])
    assert [t["name"] for t in skrillex["tracks"]] == ["Starlight - Skrillex & ring noord Remix"]
    assert skrillex["tracks"][0]["role"] == "own"


def test_panda_bear_gets_his_own_songs():
    # Real case: Panda Bear got a Grace Ives song (his version) and a feature
    raw = [raw_track("Stupid Bitches - Panda Bear Version", ("Grace Ives", "gi"), ("Panda Bear", "pb")),
           raw_track("Highfield (feat. Panda Bear)", ("Someone", "so"), ("Panda Bear", "pb")),
           raw_track("Comfy in Nautica", ("Panda Bear", "pb")), raw_track("Boys Latin", ("Panda Bear", "pb"))]
    pop = [{"title": "Comfy in Nautica", "rank": 300_000}, {"title": "Boys Latin", "rank": 250_000}]
    r = choose_tracks(raw, "Panda Bear", 2, pop)
    assert [t["name"] for t in r["tracks"]] == ["Comfy in Nautica", "Boys Latin"]


def test_same_name_artists_are_flagged():
    raw = [raw_track("BiBi", ("Billionhappy", "b1")), raw_track("TESLA", ("Billionhappy", "b1")),
           raw_track("鬼火3战无不胜", ("Billionhappy", "b2"))]
    r = choose_tracks(raw, "Billionhappy", 2, [])
    assert r["artist_id"] == "b1" and "2 different Spotify artists" in r["warning"]
    assert "鬼火3战无不胜" not in [t["name"] for t in r["tracks"]]


# ================================================================= linking to Spotify
class LinkSpotify:
    def __init__(self, raw=(), isrc=None):
        self.raw, self.isrc, self.isrc_calls = list(raw), isrc or {}, 0
    def search_artist_raw(self, name, offset=0):
        return self.raw if offset == 0 else []
    def search_isrc(self, code):
        self.isrc_calls += 1
        return self.isrc.get(code)


class LinkDeezer:
    def __init__(self, top=()): self.top = list(top)
    def top_tracks_detail(self, name, limit=25): return self.top
    def track_isrc(self, track_id): return f"ISRC{track_id}"


def test_stale_musicbrainz_link_falls_back_to_name():
    # Real case: Roc Marciano "not found on Spotify"
    sp = LinkSpotify([raw_track("Puffin on Zootes", ("Roc Marciano", "real")), raw_track("Snow", ("Roc Marciano", "real"))])
    tracks, url, note = link_spotify(Candidate("Roc Marciano", "rocmarciano"), sp, LinkDeezer(),
                                     {"spotify_ids": ["outdated"]}, None, 2)
    assert len(tracks) == 2 and url.endswith("/real") and "matched by name" in note


def test_wikidata_link_used_when_name_differs():
    sp = LinkSpotify([raw_track("Song", ("Mayo", "m1"))])
    tracks, _, note = link_spotify(Candidate("Mayo.", "mayo"), sp, LinkDeezer(), None, {"spotify_ids": ["m1"]}, 1)
    assert tracks and (note is None or "Wikidata" in note or note.startswith("MusicBrainz") is False)


def test_recording_codes_as_last_resort():
    found = raw_track("Real Song", ("B A B I I", "babii1"))
    sp = LinkSpotify([], isrc={"ISRC1": found})
    tracks, url, note = link_spotify(Candidate("BABii", "babii"), sp,
                                     LinkDeezer([{"title": "Real Song", "rank": 1, "isrc": None, "own": True, "id": 1}]),
                                     None, None, 2)
    assert tracks[0]["name"] == "Real Song" and "recording codes" in note


def test_gives_up_with_a_clear_reason():
    tracks, url, reason = link_spotify(Candidate("Nobody", "nobody"), LinkSpotify(), LinkDeezer(), None, None, 2)
    assert tracks is None and "couldn't link to Spotify" in reason


# ================================================================= Spotify client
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
        {"item": {"artists": [{"name": "Smerz"}]}}, {"track": {"artists": [{"name": "Yves Tumor"}]}}, {"item": None},
    ], "next": None}})
    assert sp.playlist_item_artists("p1") == ["Smerz", "Yves Tumor"]


def test_followed_artists_unwraps_cursor_paging():
    sp = make_spotify({"/me/following": {"artists": {"items": [{"name": "Mk.gee"}], "next": None}}})
    assert sp.followed_artists() == ["Mk.gee"]


def test_recent_plays_know_where_they_came_from():
    sp = make_spotify({"/me/player/recently-played": {"items": [
        {"track": {"uri": "u1", "artists": [{"name": "Nedaj"}]}, "played_at": "2026-12-09T10:00:00Z",
         "context": {"type": "playlist", "uri": "spotify:playlist:77enNVYcgx5c5DBjv8jjVd"}},
        {"track": {"uri": "u2", "artists": [{"name": "Céu"}]}, "played_at": "2026-12-09T11:00:00Z",
         "context": {"type": "album", "uri": "spotify:album:abc"}},
    ]}})
    plays = sp.recent_plays()
    assert plays[0]["playlist"] == "77enNVYcgx5c5DBjv8jjVd" and plays[1]["playlist"] is None


def test_searches_are_cached_across_restarts(tmp_path):
    path = tmp_path / "searches.json"
    sp = make_spotify({"/search": {"tracks": {"items": [
        {"uri": "u1", "name": "Song", "external_urls": {}, "artists": [{"id": "a", "name": "Smerz"}]}]}}})
    sp._load_search_cache(str(path))
    assert sp.search_artist_raw("Smerz")[0]["uri"] == "u1"
    sp.save_search_cache()
    again = make_spotify({})
    again._load_search_cache(str(path))
    assert again.search_artist_raw("Smerz")[0]["uri"] == "u1" and again.requests_made == []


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
    with pytest.raises(SpotifyRateLimited) as e:
        sp._req("GET", "/me/tracks")
    assert e.value.retry_after == 85818 and sp.calls == 1


# ================================================================= Deezer client and network
class DeezerHttp:
    def get_json(self, url, params=None, cache=True, retry_if=None, valid=None):
        path = url.replace("https://api.deezer.com", "")
        if path == "/search/artist":
            return {"data": [{"id": 9, "name": "Slowdive Tribute Band"}, {"id": 1, "name": "Slowdive"}]} \
                if params["q"] == "Slowdive" else {"data": []}
        if path == "/artist/1/related":
            return {"data": [{"id": 2, "name": "Whirr"}, {"id": 3, "name": "Lush"}]}
        if path == "/artist/2":
            return {"id": 2, "name": "Whirr", "nb_fan": 30_000}
        if path == "/artist/2/top":
            return {"data": [
                {"id": 11, "title": "Mumble", "rank": 400_000, "isrc": "GB1", "contributors": [{"id": 2, "role": "Main"}]},
                {"id": 12, "title": "Guest Spot", "rank": 900_000, "contributors": [{"id": 7, "role": "Main"}, {"id": 2, "role": "Featured"}]},
            ]}
        if path == "/artist/2/albums":
            if params["index"] == 0:
                return {"data": [{"release_date": "2012-05-01"}, {"release_date": "2015-01-01"}], "next": "more"}
            return {"data": [{"release_date": "2024-10-11"}, {"release_date": "0000-00-00"}]}
        return {"error": {"type": "DataException", "message": "no data", "code": 800}}


def test_deezer_client():
    d = Deezer(DeezerHttp())
    sims = d.similar_artists("Slowdive")
    assert [s["name"] for s in sims] == ["Whirr", "Lush"] and sims[0]["match"] == 1.0
    assert d.artist_info("Whirr")["listeners"] == 30_000
    top = d.top_tracks_detail("Whirr")
    assert top[0] == {"title": "Mumble", "rank": 400_000, "isrc": "GB1", "own": True, "id": 11}
    assert top[1]["own"] is False
    assert d.release_dates("Whirr") == [dt.date(2012, 5, 1), dt.date(2015, 1, 1), dt.date(2024, 10, 11)]


def fake_session(monkeypatch, get):
    monkeypatch.setattr("music_scout.http.time.sleep", lambda s: None)
    monkeypatch.setattr(CachedClient, "_new_session", lambda self: type("S", (), {"get": staticmethod(get)})())


def test_dropped_connection_is_retried(tmp_path, monkeypatch):
    calls = {"n": 0}
    class Ok:
        status_code, headers = 200, {}
        def json(self): return {"artists": []}
    def get(*a, **k):
        calls["n"] += 1
        if calls["n"] < 3:
            raise requests.ConnectionError("WinError 10054")
        return Ok()
    fake_session(monkeypatch, get)
    assert CachedClient(tmp_path).get_json("https://musicbrainz.org/ws/2/artist/") == {"artists": []}


def test_service_down_and_refusals_raise_clear_errors(tmp_path, monkeypatch):
    def down(*a, **k): raise requests.ConnectionError("reset")
    fake_session(monkeypatch, down)
    with pytest.raises(ServiceUnavailable, match="musicbrainz.org unreachable"):
        CachedClient(tmp_path).get_json("https://musicbrainz.org/ws/2/artist/")
    class Forbidden:
        status_code, headers = 403, {}
    fake_session(monkeypatch, lambda *a, **k: Forbidden())
    with pytest.raises(ServiceUnavailable, match="HTTP 403"):
        CachedClient(tmp_path).get_json("https://api.discogs.com/artists/1/releases")


def test_quota_error_is_retried_not_cached(tmp_path, monkeypatch):
    answers = [{"error": {"code": 4, "message": "Quota limit exceeded"}}, {"data": [{"id": 1}]}]
    class R:
        status_code, headers = 200, {}
        def __init__(self, d): self.d = d
        def json(self): return self.d
    fake_session(monkeypatch, lambda *a, **k: R(answers.pop(0)))
    client = CachedClient(tmp_path)
    assert client.get_json("https://api.deezer.com/search/artist", {"q": "x"}, retry_if=_quota_error) == {"data": [{"id": 1}]}
    assert all("Quota" not in f.read_text() for f in tmp_path.glob("*.json"))


# ================================================================= library cache
class FakeLibrarySpotify:
    def __init__(self, liked, playlists):
        self.liked, self.playlists, self.requests = liked, playlists, 0
    def saved_page(self, kind, offset):
        self.requests += 1
        rows = self.liked if kind == "tracks" else []
        return len(rows), rows[offset:offset + 50]
    def my_playlists(self):
        self.requests += 1
        return [{"id": k, "name": k, "snapshot": v[0], "scout": k.startswith("scout")} for k, v in self.playlists.items()]
    def playlist_item_artists(self, pid):
        self.requests += 1
        return self.playlists[pid][1]


def test_library_reads_only_changes_but_stays_complete(tmp_path):
    liked = [(f"t{i}", [f"Artist {i}"]) for i in range(500, 0, -1)]
    sp = FakeLibrarySpotify(liked, {"p1": ("a", ["Smerz"]), "p2": ("b", ["Mk.gee"]), "scout1": ("z", ["Nedaj"])})
    cache = tmp_path / "library.json"
    lib = Library(sp, cache, TODAY, **QUIET)
    assert len(set(lib.saved_track_artists())) == 500
    assert sorted(lib.playlist_artists()) == ["Mk.gee", "Smerz"] and lib.scout_snapshots == {"scout1": "z"}
    lib.save()
    sp.liked = [("t502", ["New B"]), ("t501", ["New A"])] + liked
    sp.playlists["p2"] = ("c", ["Mk.gee", "Dijon"])
    sp.requests = 0
    lib = Library(sp, cache, TODAY, **QUIET)
    assert len(set(lib.saved_track_artists())) == 502
    assert sorted(lib.playlist_artists()) == ["Dijon", "Mk.gee", "Smerz"] and sp.requests == 3
    sp.liked = sp.liked[:-1]                     # unliked one: counts don't add up -> full re-read
    lib = Library(sp, cache, TODAY, **QUIET)
    assert "Artist 1" not in set(lib.saved_track_artists())


# ================================================================= learning from feedback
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


def play(uri, artist, when, playlist=None):
    return {"uri": uri, "artists": [artist], "playlist": playlist, "played_at": when}


def test_each_signal_scores_as_documented(tmp_path):
    fb = scout_store(tmp_path)
    fb.observe_library(view(followed={"whirr"}, albums={"whirr"}, liked={"hatchie"}), TODAY)
    fb.observe_plays([play("x", "Hatchie", "2026-12-09T10:00:00Z")], {"pl1"}, TODAY)   # played from an album
    assert fb.affinity("whirr", TODAY) == 8.0 and fb.affinity("hatchie", TODAY) == 4.0
    assert fb.affinity("lush", TODAY) == 0.0
    assert set(fb.hits(TODAY)) == {"whirr", "hatchie"}


def test_playing_through_a_scout_playlist_is_not_a_hit(tmp_path):
    fb = scout_store(tmp_path)
    # Listened through the whole playlist twice, on two days
    plays = [play(u, n, f"2026-12-0{d}T2{i}:00:00Z", "pl1") for d in (8, 9)
             for i, (u, n) in enumerate([("u:w1", "Whirr"), ("u:h1", "Hatchie"), ("u:l1", "Lush")])]
    fb.observe_plays(plays, {"pl1"}, TODAY)
    assert fb.affinity("lush", TODAY) == pytest.approx(0.75, abs=0.01)     # 0.25 first play + 0.5 replay
    assert fb.hits(TODAY) == {}
    # But replaying one track again and again shows
    more = [play("u:w1", "Whirr", f"2026-12-09T1{i}:00:00Z", "pl1") for i in range(5)]
    fb.observe_plays(more, {"pl1"}, TODAY)
    assert fb.affinity("whirr", TODAY) == 2.0 and "whirr" in fb.hits(TODAY)          # capped at +2
    fb.observe_plays(more, {"pl1"}, TODAY)                                             # same plays seen again
    assert fb.affinity("whirr", TODAY) == 2.0


def test_one_play_through_is_not_a_reaction(tmp_path):
    fb = scout_store(tmp_path)
    fb.observe_plays([play("u:l1", "Lush", "2026-12-09T10:00:00Z", "pl1")], {"pl1"}, TODAY)
    [row] = fb.playlist_stats(TODAY)
    assert row["heard"] == 1 and row["unheard"] == 2 and row["some_interest"] == 0


def test_removing_a_track_is_a_thumbs_down_and_blocks(tmp_path):
    fb = scout_store(tmp_path)
    assert fb.observe_playlist("pl1", "snap2", ["u:w1", "u:w2", "u:h1", "u:h2", "u:l2"], TODAY) == 1
    assert fb.affinity("lush", TODAY) == -3.0 and "lush" in fb.blocked()
    assert fb.observe_playlist("pl1", "snap2", [], TODAY) == 0


def test_unlike_and_no_reaction(tmp_path):
    fb = scout_store(tmp_path)
    fb.observe_library(view(liked={"hatchie"}), TODAY)
    later = TODAY + dt.timedelta(days=30)
    fb.observe_library(view(), later)
    assert fb.affinity("hatchie", later) < 0
    assert fb.affinity("lush", later) == pytest.approx(-0.5 * 0.5 ** (2 / 90), rel=1e-3)


def test_points_fade_with_a_90_day_half_life(tmp_path):
    fb = scout_store(tmp_path)
    fb.observe_library(view(followed={"whirr"}), TODAY)
    assert fb.affinity("whirr", TODAY + dt.timedelta(days=90)) == pytest.approx(2.0)


def test_manual_feedback(tmp_path):
    plus, minus = parse_feedback_file("# comment\n+ Smerz\n-  Lush \n+ Lush\n- \nrandom line")
    assert plus == {"smerz": "Smerz", "lush": "Lush"} and minus == {}
    fb = scout_store(tmp_path)
    fb.observe_manual({"smerz": "Smerz"}, {"whirr": "Whirr"}, TODAY)
    assert "smerz" in fb.hits(TODAY) and "whirr" in fb.blocked()
    fb.observe_manual({}, {}, TODAY)
    assert fb.affinity("smerz", TODAY) == 0.0 and "whirr" not in fb.blocked()


def test_old_logs_are_converted_once(tmp_path):
    # From a real v1 log: Deerhunter was a "hit" from plays alone; 2charm was liked
    import json
    path = tmp_path / "log.json"
    path.write_text(json.dumps({"version": 1, "playlists": [], "artists": {
        "deerhunter": {"name": "deerhunter", "recommended": ["2026-12-07"], "signals": {}, "removed": {},
                       "recent_days": ["2026-12-08", "2026-12-09"], "ever_positive": True, "audience": None},
        "2charm": {"name": "2charm", "recommended": ["2026-12-07"], "signals": {"like": "2026-12-08"}, "removed": {},
                   "recent_days": ["2026-12-08", "2026-12-09"], "ever_positive": True, "audience": None},
    }}))
    fb = FeedbackStore(path)
    assert "deerhunter" not in fb.hits(TODAY) and "2charm" in fb.hits(TODAY)
    fb.repair_names({"deerhunter": "Deerhunter", "2charm": "2charm"})
    assert fb.data["artists"]["deerhunter"]["name"] == "Deerhunter"


def test_cutoff_learning_is_slow(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    fb.record_playlist("p1", "s", TODAY, [(f"a{i}", f"A{i}", 10_000, [f"u{i}"]) for i in range(12)])
    fb.observe_library(view(liked={f"a{i}" for i in range(12)}), TODAY)
    assert fb.learned_max_audience(TODAY, 1_000_000) is None          # one playlist isn't enough
    fb.record_playlist("p2", "s", TODAY, [(f"b{i}", f"B{i}", 10_000, [f"v{i}"]) for i in range(3)])
    fb.observe_library(view(liked={f"a{i}" for i in range(12)} | {f"b{i}" for i in range(3)}), TODAY)
    assert fb.learned_max_audience(TODAY, 1_000_000, commit=False) == 500_000   # a preview shows it...
    assert "learned_max" not in fb.data                                         # ...without saving it
    assert fb.learned_max_audience(TODAY, 1_000_000) == 500_000       # at most halves per step
    assert fb.learned_max_audience(TODAY, 1_000_000) == 500_000       # same day: no second step
    assert fb.learned_max_audience(TODAY + dt.timedelta(days=3), 1_000_000) == 500_000
    week = [TODAY + dt.timedelta(days=7 * i) for i in range(1, 5)]
    assert [fb.learned_max_audience(d, 1_000_000) for d in week] == [250_000, 125_000, 62_500, 50_000]   # floor


def test_cutoff_learned_too_fast_by_an_older_version_is_reset(tmp_path):
    import json
    path = tmp_path / "log.json"
    path.write_text(json.dumps({"version": 2, "playlists": [], "artists": {}, "learned_max": 250_000}))
    assert "learned_max" not in FeedbackStore(path).data


def test_cutoff_ignores_play_only_hits(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    for p in ("p1", "p2"):
        fb.record_playlist(p, "s", TODAY, [(f"{p}a{i}", f"A{i}", 5_000, [f"{p}u{i}"]) for i in range(6)])
    fb.observe_plays([play("x", f"A{i}", f"2026-12-0{d}T10:00:00Z") for i in range(6) for d in (1, 2, 3)], set(), TODAY)
    assert fb.learned_max_audience(TODAY, 1_000_000) is None


def test_playlist_stats_add_up(tmp_path):
    fb = scout_store(tmp_path, TODAY - dt.timedelta(days=30))
    fb.record_playlist("pl2", "s", TODAY, [("x1", "X1", 1, ["u:x1"])])
    fb.observe_library(view(followed={"whirr"}), TODAY)
    fb.observe_playlist("pl1", "s2", ["u:w1", "u:w2", "u:h1", "u:h2", "u:l1"], TODAY)
    old, new = fb.playlist_stats(TODAY)
    assert old["hits"] == ["Whirr"] and old["removed"] == 1 and old["removed_tracks"] == 1 and old["unheard"] == 1
    assert old["hits"].__len__() + old["some_interest"] + old["removed"] + old["heard"] + old["unheard"] == old["artists"]
    assert new["age"] == 0 and new["unheard"] == 1


# ================================================================= the agent loop
class FakeSpotify:
    def __init__(self, rate_limit_after=None):
        self.searches, self.rate_limit_after = 0, rate_limit_after
        self.liked, self.followed, self.scout_uris = ["Mazzy Star"], [], {}
    def top_artists(self, rng):
        return [{"name": "Slowdive"}, {"name": "Beach House"}] if rng != "long_term" else [{"name": "Cocteau Twins"}]
    def saved_track_artists(self): return self.liked
    def saved_album_artists(self): return []
    def followed_artists(self): return self.followed
    def playlist_artists(self): return []
    def recent_artists(self): return []
    def playlist_uris(self, pid): return self.scout_uris[pid]
    def search_artist_raw(self, name, offset=0):
        if offset:
            return []
        self.searches += 1
        if self.rate_limit_after is not None and self.searches > self.rate_limit_after:
            raise SpotifyRateLimited(85_818)
        if name == "Ghost Act":
            return []
        k = norm(name)
        return [raw_track(t, (name, k), uri=f"spotify:track:{k}-{norm(t)}") for t in ("Song A", "Song B", "Song C")]
    def search_isrc(self, code): return None


class FakeSource:
    name, audience_label, audience_tiers, default_max_audience = "Deezer", "Deezer fans", (20_000, 1_000, 50), 1_000_000
    SIM = {
        "Slowdive": [("Whirr", 0.9), ("Mazzy Star", 0.8), ("Ambient AI Moods", 0.7), ("Ghost Act", 0.6), ("Huge Band", 0.5)],
        "Beach House": [("Whirr", 0.5), ("Hatchie", 0.8), ("Sufjan Stevens", 0.7), ("Alvvays", 0.6)],
        "Cocteau Twins": [("Lush", 0.9)],
    }
    def similar_artists(self, name, limit=40):
        return [{"name": n, "match": m, "mbid": None} for n, m in self.SIM.get(name, [])]
    def artist_info(self, name):
        return {"listeners": {"Huge Band": 5_000_000, "Ambient AI Moods": 15}.get(name, 60_000), "tags": [], "bio": ""}
    def top_tracks_detail(self, name, limit=25):
        return [{"title": t, "rank": r, "isrc": None, "own": True, "id": None}
                for t, r in (("Song A", 300), ("Song B", 200), ("Song C", 100))]
    def release_dates(self, name):
        if name == "Ambient AI Moods":
            return [TODAY - dt.timedelta(days=10 * i) for i in range(20)]
        return [dt.date(2012, 1, 1)]
    def user_top_artists(self, user): return []


class FakeMB:
    def artist(self, name, mbid=None):
        if name in ("Ambient AI Moods", "Ghost Act"):
            return None
        return mb(begin="2010", url_types=["bandcamp", "discogs", "wikidata"], release_years=[2012],
                  spotify_ids=["whirr"] if name == "Whirr" else [])


def test_pipeline_end_to_end(tmp_path):
    history = {norm("Lush"): (TODAY - dt.timedelta(days=30)).isoformat()}
    sp = FakeSpotify()
    res = run(sp, FakeSource(), FakeMB(), Settings(n_artists=10, extra_known=("sufjan stevens",)), history, TODAY, **QUIET)
    picked = [p.candidate.name for p in res.picks]
    assert picked[0] == "Whirr"
    assert not {"Mazzy Star", "Lush", "Sufjan Stevens"} & set(picked)
    assert [c.name for c, _ in res.dropped] == ["Ambient AI Moods"]
    skipped = dict(res.skipped)
    assert "too mainstream" in skipped["Huge Band"] and "couldn't link" in skipped["Ghost Act"]
    # Fewer artists than the 10 asked for: each gets its 2 songs, then more of their songs fill toward 20.
    assert all(len(p.tracks) >= 2 for p in res.picks) and res.picks[0].tracks[0]["name"] == "Song A"
    assert res.song_count <= 20 and (res.extra_songs == 0 or res.fill_line)
    text = write_report(res, tmp_path / "r.md", TODAY, "https://open.spotify.com/playlist/x").read_text(encoding="utf-8")
    assert "Whirr" in text and "Filtered out" in text and "Balance:" in text


def test_rejected_artists_are_remembered():
    verdicts = {}
    run(FakeSpotify(), FakeSource(), FakeMB(), Settings(n_artists=10), {}, TODAY, verdicts=verdicts, **QUIET)
    assert verdicts["ambientaimoods"]["verdict"] == "suspicious"
    class CountingMB(FakeMB):
        calls = []
        def artist(self, name, mbid=None):
            self.calls.append(name)
            return super().artist(name, mbid)
    m = CountingMB()
    res = run(FakeSpotify(), FakeSource(), m, Settings(n_artists=10), {}, TODAY, verdicts=verdicts, **QUIET)
    assert "Ambient AI Moods" not in m.calls and "(checked 2026-12-09)" in res.dropped[0][1].reasons


def test_rate_limit_keeps_partial_results():
    res = run(FakeSpotify(rate_limit_after=1), FakeSource(), FakeMB(), Settings(n_artists=10), {}, TODAY, **QUIET)
    assert len(res.picks) == 1 and res.spotify_blocked and "rate limit" in res.stopped_early


class FlakyMB(FakeMB):
    def __init__(self, down=()): self.down = set(down)
    def artist(self, name, mbid=None):
        if name in self.down or "*" in self.down:
            raise ServiceUnavailable("https://musicbrainz.org/ws/2/artist/", "ConnectionError after 6 tries")
        return super().artist(name, mbid)


def test_unreachable_artist_is_skipped_and_long_outage_stops_gracefully():
    res = run(FakeSpotify(), FakeSource(), FlakyMB({"Whirr"}), Settings(n_artists=10), {}, TODAY, **QUIET)
    assert "couldn't be checked" in dict(res.skipped)["Whirr"] and res.picks and not res.stopped_early
    class DownAfterFirst(FlakyMB):
        def artist(self, name, mbid=None):
            self.down = {"*"} if getattr(self, "served", False) else set()
            self.served = True
            return super().artist(name, mbid)
    many = FakeSource()
    many.SIM = {"Slowdive": [(f"Band {i}", 1 - i / 100) for i in range(20)]}
    res = run(FakeSpotify(), many, DownAfterFirst(), Settings(n_artists=10), {}, TODAY, **QUIET)
    assert len(res.picks) == 1 and "musicbrainz.org stopped responding" in res.stopped_early and not res.spotify_blocked


# ---- balance, caps and double counting
class TwoWorlds(FakeSource):
    """Your top artists lead to one set of artists; your past hits to another."""
    SIM = {
        "Slowdive": [(f"Own {i}", 0.5 - i / 100) for i in range(12)],
        "Beach House": [(f"Own B{i}", 0.5 - i / 100) for i in range(12)],
        "Cocteau Twins": [],
        "Nedaj": [(f"Learned {i}", 1.0 - i / 100) for i in range(12)],
        "Blksmiith": [(f"Learned {i}", 1.0 - i / 100) for i in range(12)],
        "DJ KURONEKO": [(f"Learned {i}", 1.0 - i / 100) for i in range(12)],
    }


def store_with_hits(tmp_path, names):
    """Past Scout picks that you then liked: returns (feedback store, a Spotify whose library has those likes)."""
    fb = FeedbackStore(tmp_path / "log.json")
    fb.record_playlist("old", "s", TODAY - dt.timedelta(days=7),
                       [(norm(n), n, 1000, [f"u:{norm(n)}"]) for n in names])
    sp = FakeSpotify()
    sp.liked = list(names)
    return fb, sp


def test_sixty_forty_balance(tmp_path):
    fb, sp = store_with_hits(tmp_path, ["Nedaj", "Blksmiith", "DJ KURONEKO"])
    src = TwoWorlds()   # each past hit leads to artists of its own: at most 3 come through any one of them
    src.SIM = {**TwoWorlds.SIM, **{h: [(f"Learned {h} {i}", 1.0 - i / 100) for i in range(12)]
                                   for h in ("Nedaj", "Blksmiith", "DJ KURONEKO")}}
    res = run(sp, src, FakeMB(), Settings(n_artists=20, tracks_per_artist=1, balance=0.6),
              {}, TODAY, feedback=fb, **QUIET)
    own = [p for p in res.picks if p.candidate.own_taste]
    learned = [p for p in res.picks if not p.candidate.own_taste]
    assert len(res.picks) == 20 and len(own) == 12 and len(learned) == 8


def test_balance_is_a_minimum_and_gaps_are_filled(tmp_path):
    fb, sp = store_with_hits(tmp_path, ["Nedaj", "Blksmiith"])
    src = TwoWorlds()
    src.SIM = {**TwoWorlds.SIM, "Blksmiith": [(f"Other {i}", 0.9) for i in range(4)],
               "Slowdive": [("Own 0", 0.5)], "Beach House": []}   # your taste finds only 1 artist
    res = run(sp, src, FakeMB(), Settings(n_artists=6, tracks_per_artist=1, balance=0.6),
              {}, TODAY, feedback=fb, **QUIET)
    assert len(res.picks) == 6 and sum(p.candidate.own_taste for p in res.picks) == 1


HITS7 = [f"Hit {i}" for i in range(7)]


def dec21(own_wide=(), wide_from="Lush Life"):
    """Dec 21's playlist: your 20 top artists lead to only 3 new names, seven past hits to six each.
    own_wide: what your next top artists (searched only when needed) lead to."""
    src = TwoWorlds()
    src.SIM = {"Slowdive": [("Own 0", 0.5), ("Own 1", 0.4), ("Own 2", 0.3)], "Beach House": [], "Cocteau Twins": [],
               **{h: [(f"Via {h} {i}", 1.0 - n / 10 - i / 100) for i in range(6)]   # the first hits lead strongest
                  for n, h in enumerate(HITS7)}}
    for i, n in enumerate(own_wide):
        src.SIM.setdefault(f"{wide_from} {i // 3}", []).append((n, 0.5 - i / 1000))
    return src


def run_dec21(tmp_path, monkeypatch, own_wide=(), **settings):
    from music_scout import pipeline
    fb, sp = store_with_hits(tmp_path, HITS7)
    src = dec21(own_wide)
    real = pipeline.build_taste

    def taste(*a, **k):   # three top artists in use; the next ones wait for a wider search
        known, seeds, view = real(*a, **k)
        first = [(n, 1.0) for n in ("Slowdive", "Beach House", "Cocteau Twins")]
        return known, first + [(f"Lush Life {i}", 0.5) for i in range(5)], view
    monkeypatch.setattr(pipeline, "build_taste", taste)
    asked = []
    similar = src.similar_artists
    src.similar_artists = lambda name, *a, **k: asked.append(name) or similar(name, *a, **k)
    res = run(sp, src, FakeMB(), Settings(n_seeds=3, n_artists=20, tracks_per_artist=2, **settings), {}, TODAY,
              feedback=fb, **QUIET)
    own = sum(p.candidate.own_taste for p in res.picks)
    return res, own, len(res.picks) - own, asked


def per_hit(res):
    from collections import Counter
    return Counter(p.candidate.main_seed for p in res.picks if not p.candidate.own_taste)


def test_your_own_artists_are_searched_wider_before_past_hits_take_their_places(tmp_path, monkeypatch):
    res, own, learned, asked = run_dec21(tmp_path, monkeypatch, [f"Wide {i}" for i in range(12)])
    assert (own, learned) == (12, 8) and res.own_searched == 5
    assert max(per_hit(res).values()) <= 3 and res.fill_line is None
    text = write_report(res, tmp_path / "r.md", TODAY, None).read_text(encoding="utf-8")
    assert "Balance: 12 found" in text and "could be filled" not in text


def test_a_wider_search_that_finds_some_leaves_the_rest_to_past_hits(tmp_path, monkeypatch):
    res, own, learned, _ = run_dec21(tmp_path, monkeypatch, [f"Wide {i}" for i in range(5)])
    assert (own, learned) == (8, 12) and max(per_hit(res).values()) <= 3
    text = write_report(res, tmp_path / "r.md", TODAY, None).read_text(encoding="utf-8")
    assert ("(at least 60% reserved for your own taste). Only 8 of the 12 places for your own taste could be filled, "
            "even after searching 5 more of your top artists.") in text


def test_past_hits_stay_spread_out_when_your_own_artists_have_nothing_new(tmp_path, monkeypatch):
    res, own, learned, _ = run_dec21(tmp_path, monkeypatch)
    assert (own, learned) == (3, 17) and max(per_hit(res).values()) == 3   # was up to 6 through one past hit


def test_the_limit_wins_over_the_artist_count_and_songs_fill_the_gap(tmp_path, monkeypatch):
    monkeypatch.setitem(globals(), "HITS7", HITS7[:4])          # 3 own + 4 past hits x 3 = 15
    res, own, learned, _ = run_dec21(tmp_path, monkeypatch)
    assert (own, learned) == (3, 12) and set(per_hit(res).values()) == {3} and res.hit_limited
    assert res.fill_line.startswith("Short on artists: 15 of 20. Searched wider (none more). At most 3 artists come "
                                    "through any one past hit, to keep the playlist varied.")
    assert res.song_count > 30                                             # more songs each instead


def test_no_wider_search_when_your_own_taste_fills_its_places(tmp_path, monkeypatch):
    res, own, learned, asked = run_dec21(tmp_path, monkeypatch, [f"Wide {i}" for i in range(12)], balance=0.15)
    assert own >= 3 and res.own_searched == 0 and not any(a.startswith("Lush Life") for a in asked)


def test_a_past_hit_find_your_own_artists_also_lead_to_counts_as_your_taste(tmp_path, monkeypatch):
    shared = [f"Via Hit {h} {i}" for h in range(7) for i in range(2, 6)]
    res, own, learned, _ = run_dec21(tmp_path, monkeypatch, shared[:15])
    assert own == 12 and len({p.candidate.key for p in res.picks}) == len(res.picks) == 20


def test_one_favourite_artist_doesnt_take_over_while_others_have_new_names(tmp_path, monkeypatch):
    """Dec 22's preview: 7 of the 12 own-taste picks came through one artist, and nothing wider was searched."""
    from collections import Counter

    def counts(own_wide, sub):
        with monkeypatch.context() as m:
            src = dec21(own_wide)
            src.SIM["Slowdive"] = [(f"Close {i}", 0.9 - i / 100) for i in range(15)]
            src.SIM["Beach House"] = [(f"Near {i}", 0.5) for i in range(3)]
            m.setitem(globals(), "dec21", lambda *_: src)
            (tmp_path / sub).mkdir()
            res, own, learned, _ = run_dec21(tmp_path / sub, m)
        return Counter(p.candidate.main_seed for p in res.picks if p.candidate.own_taste), own, learned

    c, own, learned = counts([f"Wide {i}" for i in range(15)], "a")
    assert (own, learned) == (12, 8) and max(c.values()) == 3
    c, own, learned = counts([], "b")            # nothing new anywhere else: then it may go past 3
    assert (own, learned) == (12, 8) and c == {"Slowdive": 9, "Beach House": 3}


def test_going_past_three_is_shared_out_evenly(tmp_path, monkeypatch):
    src = dec21()
    src.SIM["Slowdive"] = [(f"Close {i}", 0.9) for i in range(9)]
    src.SIM["Beach House"] = [(f"Near {i}", 0.3) for i in range(9)]
    monkeypatch.setitem(globals(), "dec21", lambda *_: src)
    res, own, _, _ = run_dec21(tmp_path, monkeypatch)
    through = [p.candidate.main_seed for p in res.picks if p.candidate.own_taste]
    assert own == 12 and through.count("Slowdive") == through.count("Beach House") == 6   # not 9 and 3


# ---- another Spotify artist with the same name (Dec 22: Europa)
def _named(i, title, *arts, isrc=None):
    return {"uri": f"u:{i}", "name": title, "url": None, "isrc": isrc,
            "artists": [{"id": a, "name": n, "url": f"https://open.spotify.com/artist/{a}"} for a, n in arts]}


BIG_EUROPA = [_named(1, "All Day And Night", ("jj", "Jax Jones"), ("big", "Europa")),
              _named(2, "Tequila - Jax Jones & Martin Solveig Present Europa", ("jj", "Jax Jones"), ("big", "Europa"))]
SMALL_EUROPA = _named(9, "Small Song", ("small", "Europa"), isrc="XX1")


def link_europa(results, by_isrc=None, deezer=(("Small Song", "XX1"),), releases=(), mb_ids=()):
    from types import SimpleNamespace
    from music_scout.pipeline import link_spotify
    sp = SimpleNamespace(search_artist_raw=lambda name, offset=0: [] if offset else list(results),
                         search_isrc=lambda i: by_isrc)
    dz = SimpleNamespace(top_tracks_detail=lambda name: [{"title": t, "rank": 5, "isrc": i, "own": True, "id": 1}
                                                         for t, i in deezer],
                         release_titles=lambda name: list(releases), track_isrc=lambda i: None)
    tracks, url, note = link_spotify(Candidate("Europa", "europa"), sp, dz, {"spotify_ids": list(mb_ids)}, None, 2)
    return [t["name"] for t in tracks or []], url and url.rsplit("/", 1)[-1], note


def test_a_famous_namesake_isnt_mistaken_for_the_artist():
    assert link_europa(BIG_EUROPA, by_isrc=SMALL_EUROPA)[:2] == (["Small Song"], "small")    # by recording code
    assert link_europa(BIG_EUROPA + [SMALL_EUROPA]) == (["Small Song"], "small", None)        # not "most tracks"
    songs, page, why = link_europa(BIG_EUROPA)                                               # not on Spotify: left out
    assert songs == [] and page is None and "seems to be someone else" in why


def test_genuine_artists_still_link_by_name():
    assert link_europa(BIG_EUROPA, deezer=[("Tequila", None)])[1] == "big"                   # a song in common
    assert link_europa(BIG_EUROPA, deezer=[("Other", None)], releases=["All Day and Night"])[1] == "big"   # a release
    assert link_europa([_named(3, "Renamed", ("big", "Europa"), isrc="xx1")])[1] == "big"     # a recording code
    assert link_europa(BIG_EUROPA, deezer=())[1] == "big"                                    # nothing to compare with
    assert link_europa(BIG_EUROPA, mb_ids=["big"])[1] == "big"                               # MusicBrainz says so
    same = _named(4, "Written Differently", ("big", "Europa"))
    songs, page, _ = link_europa(BIG_EUROPA, by_isrc=same)      # the code leads back to them: right after all
    assert page == "big" and len(songs) == 2


def test_a_release_named_after_the_artist_proves_nothing():
    assert link_europa([_named(5, "Europa", ("big", "Europa"))], deezer=[("Small Song", None)], releases=["Europa"])[0] == []


def test_no_more_than_three_picks_per_seed():
    src = FakeSource()
    src.SIM = {"Slowdive": [(f"Band {i}", 1 - i / 100) for i in range(10)], "Beach House": [("Other", 0.1)]}
    res = run(FakeSpotify(), src, FakeMB(), Settings(n_artists=4, tracks_per_artist=1), {}, TODAY, **QUIET)
    names = [p.candidate.name for p in res.picks]
    assert names[:3] == ["Band 0", "Band 1", "Band 2"] and names[3] == "Other"


def test_past_hits_count_once_and_boost_is_capped():
    hits = {"nedaj": "Nedaj", "blksmiith": "Blksmiith", "djkuroneko": "DJ KURONEKO", "x": "X", "y": "Y"}
    src = FakeSource()
    src.SIM = {n: [("Ftlframe", 0.9), ("Wado", 0.8)] for n in hits.values()}
    seeded = Candidate("Ftlframe", "ftlframe", because=["Nedaj", "Blksmiith", "DJ KURONEKO"])
    mark_neighbours([seeded], src, hits, {})
    assert sorted(seeded.near_hits) == ["X", "Y"]                 # the three seeds aren't counted again
    many = Candidate("Wado", "wado")
    mark_neighbours([many], src, hits, {})
    assert len(many.near_hits) == 5 and many.adjust == 1.30         # 1 + 5 x 0.15 = 1.75, capped


# ---- the whole learning loop, over two weeks
def test_learning_loop_end_to_end(tmp_path):
    sp, src = FakeSpotify(), FakeSource()
    src.SIM = {**FakeSource.SIM, "Whirr": [("Nothing", 0.9), ("Fleshwater", 0.8)], "Hatchie": [("Alvvays", 0.9)]}
    class Lib:
        def __init__(self): self.scout_snapshots, self.recent_events = {}, []
        def __getattr__(self, name): return getattr(sp, name)
    lib, fb = Lib(), FeedbackStore(tmp_path / "log.json")

    week1 = run(sp, src, FakeMB(), Settings(n_artists=4, tracks_per_artist=1), fb.last_recommended(), TODAY,
                library=lib, feedback=fb, **QUIET)
    picked1 = [p.candidate.name for p in week1.picks]
    assert {"Whirr", "Hatchie"} <= set(picked1)
    fb.record_playlist("pl1", "s1", TODAY, [(p.candidate.key, p.candidate.name, p.listeners, [t["uri"] for t in p.tracks])
                                             for p in week1.picks])

    # during the week: follow Whirr, remove Hatchie's track, listen through the playlist twice
    sp.followed = ["Whirr"]
    hatchie_uri = next(t["uri"] for p in week1.picks if p.candidate.name == "Hatchie" for t in p.tracks)
    sp.scout_uris["pl1"] = [t["uri"] for p in week1.picks for t in p.tracks if t["uri"] != hatchie_uri]
    lib.scout_snapshots = {"pl1": "s2"}
    lib.recent_events = [play(t["uri"], p.candidate.name, f"2026-12-1{d}T10:0{i}:00Z", "pl1")
                         for d in (0, 1) for i, p in enumerate(week1.picks) for t in p.tracks]

    day = TODAY + dt.timedelta(days=7)
    week2 = run(sp, src, FakeMB(), Settings(n_artists=5, tracks_per_artist=1, repeat_after_days=0),
                fb.last_recommended(), day, library=lib, feedback=fb, **QUIET)
    picked2 = [p.candidate.name for p in week2.picks]
    assert week2.new_removals == 1 and week2.hit_seeds == ["Whirr"]      # only the follow made a hit
    assert "Fleshwater" in picked2 and "Hatchie" not in picked2
    alvvays = next(p.candidate for p in week2.picks if p.candidate.name == "Alvvays")
    assert alvvays.near_misses == []                 # no reason given for the removal: nothing is learned from it
    assert fb.misses(day) == {} and "hatchie" in fb.blocked()
    fb.data["artists"]["hatchie"]["signals"]["manual_minus"] = day.isoformat()       # "Not for me"
    assert fb.misses(day) == {"hatchie": "Hatchie"} and fb.misses(day, known={"hatchie"}) == {}
    text = write_report(week2, tmp_path / "r.md", day, None, fb).read_text(encoding="utf-8")
    assert "| Playlist | Age | Artists | Hits | Some interest | Removed | Heard, no reaction | Not heard yet |" in text
    assert "past Scout discoveries you liked: Whirr" in text


# ================================================================= fixes from the first real v6 run
def test_a_refusing_source_is_skipped_after_three_failures():
    class Refusing:
        calls = 0
        def artist(self, _):
            Refusing.calls += 1
            raise ServiceUnavailable("https://api.discogs.com/artists/1/releases", "HTTP 403")
    class Extra:
        wikidata = wikipedia = None
        discogs = Refusing()
    class MBWithDiscogs(FakeMB):
        def artist(self, name, mbid=None):
            return {**super().artist(name, mbid), "discogs": "1"}
    notices = []
    guard = ExtraSourceGuard(lambda *_: None, notices)
    evs = [gather_evidence(Candidate(f"Band {i}", f"band{i}"), FakeSource(), FakeSource(), MBWithDiscogs(), Extra(), TODAY, guard)[1]
           for i in range(6)]
    assert Refusing.calls == 3                                         # stopped asking after 3 refusals
    assert "(Discogs not checked: HTTP 403)" in evs[0].notes           # the reason is shown
    assert evs[5].notes == [] and "Discogs was skipped for the rest of this run" in notices[0]


def test_tracks_from_earlier_playlists_are_not_repeated():
    # Real case: Fino Coletivo got "Boa Hora", already used for Wado in an earlier playlist
    raw = [raw_track("Boa Hora", ("Fino Coletivo", "fc"), uri="spotify:track:3BoNj5MdyO1wsBcLH34ynH"),
           raw_track("Floreando", ("Fino Coletivo", "fc")), raw_track("Inverno", ("Fino Coletivo", "fc"))]
    r = choose_tracks(raw, "Fino Coletivo", 2, [], exclude={"spotify:track:3BoNj5MdyO1wsBcLH34ynH"})
    assert [t["name"] for t in r["tracks"]] == ["Floreando", "Inverno"]


def test_previews_never_overwrite_reports(tmp_path):
    import scout
    reports = tmp_path / "reports"
    reports.mkdir()
    real = scout.report_path(reports, TODAY, dry_run=False)
    real.write_text("real run")
    assert scout.report_path(reports, TODAY, dry_run=True).name == "scout-2026-12-09-preview.md"
    assert scout.report_path(reports, TODAY, dry_run=False).name == "scout-2026-12-09-2.md"


class WeakBandWorld:
    """One candidate, 'Weak Band': MusicBrainz knows it and links to Discogs, but has little else."""
    class Source(FakeSource):
        SIM = {"Slowdive": [("Weak Band", 0.9)]}
        def artist_info(self, name): return {"listeners": 10, "tags": [], "bio": ""}
        def release_dates(self, name): return []
    class MB:
        def __init__(self): self.calls = 0
        def artist(self, name, mbid=None):
            self.calls += 1
            return mb(type="Person", discogs="1")
    class Extra:
        def __init__(self, discogs): self.wikidata, self.wikipedia, self.discogs = None, None, discogs


def test_rejections_made_with_missing_sources_are_checked_again():
    # Real case: Rainsdeaf rejected while Discogs was unavailable, then remembered as if fully checked
    w = WeakBandWorld
    verdicts, m = {}, w.MB()
    run(FakeSpotify(), w.Source(), m, Settings(n_artists=5), {}, TODAY, extra=w.Extra(None), verdicts=verdicts, **QUIET)
    assert verdicts["weakband"]["sources"] == "" and m.calls == 1          # no token: rejected and remembered
    run(FakeSpotify(), w.Source(), m, Settings(n_artists=5), {}, TODAY, extra=w.Extra(None), verdicts=verdicts, **QUIET)
    assert m.calls == 1                                                     # same sources: not re-checked
    class DiscogsOK:
        def artist(self, _): return {"releases": 60, "first_year": 2020, "physical": True}
    res = run(FakeSpotify(), w.Source(), m, Settings(n_artists=5), {}, TODAY, extra=w.Extra(DiscogsOK()),
              verdicts=verdicts, **QUIET)
    assert m.calls == 2 and [p.candidate.name for p in res.picks] == ["Weak Band"]   # token added: re-checked, passes


def test_rejections_are_not_remembered_when_a_source_failed():
    w = WeakBandWorld
    class Failing:
        def artist(self, _): raise ServiceUnavailable("https://api.discogs.com/x", "HTTP 500")
    verdicts = {}
    res = run(FakeSpotify(), w.Source(), w.MB(), Settings(n_artists=5), {}, TODAY, extra=w.Extra(Failing()),
              verdicts=verdicts, **QUIET)
    assert res.dropped and "weakband" not in verdicts



# ================================================================= issue 1: the release-pace penalty
# Rule: 12+ releases in the past 365 days costs -3 when the artist has fewer than 4 points of other
# evidence (a content-farm profile), and only -1 when it has 4 or more (a prolific, documented artist).
import itertools
from music_scout.vetting import DOCUMENTED_POINTS, FARM_PENALTY, FAST_RELEASES, PROLIFIC_PENALTY


def releases(n, since_days=0, spacing=7):
    """n release dates, the newest `since_days` ago, `spacing` days apart."""
    return [TODAY - dt.timedelta(days=since_days + spacing * i) for i in range(n)]


def pace_reason(v):
    return next((r for r in v.reasons if "releases in the past year" in r), None)


# ---- your three real artists (evidence copied from the Dec 9 preview report)
def rainsdeaf():
    return Evidence("Rainsdeaf", TODAY, audience=500,
                    mb=mb(type="Person", url_types=["bandcamp", "discogs", "official homepage", "social network", "soundcloud"]),
                    discogs={"releases": 35, "other_roles": 2, "first_year": 2020, "physical": False},
                    release_dates=releases(30, spacing=12) + [dt.date(2020, 6, 1)])


def akiba():
    return Evidence("Akiba", TODAY, audience=400,
                    mb=mb(type="Person", url_types=["bandcamp", "social network", "soundcloud", "youtube"]),
                    release_dates=releases(21, spacing=15) + [dt.date(2019, 3, 1)])


def aak3():
    return Evidence("aak3", TODAY, audience=300,
                    mb=mb(type="Person", url_types=["bandcamp", "discogs", "social network", "soundcloud", "youtube"]),
                    discogs={"releases": 0, "other_roles": 0, "first_year": None, "physical": False},
                    discogs_linked=True, release_dates=releases(20, spacing=15) + [dt.date(2022, 4, 1)])


@pytest.mark.parametrize("make, other, final", [(rainsdeaf, 5, 4), (akiba, 4, 3), (aak3, 4, 3)])
def test_real_prolific_artists_now_pass(make, other, final):
    v = vet(make())
    assert v.verdict == "verified" and v.score == final
    assert pace_reason(v).startswith(f"{PROLIFIC_PENALTY:+d}") and f"{other} points of other evidence" in pace_reason(v)


def test_real_prolific_artists_failed_under_the_old_rule():
    # The same three under the old rule (-3 unless Wikipedia or physical releases): all unverified.
    for make in (rainsdeaf, akiba, aak3):
        ev = make()
        assert not (ev.wikidata or {}).get("wikipedias") and not (ev.discogs or {}).get("physical")
        assert vet(ev).score - PROLIFIC_PENALTY + FARM_PENALTY < 3      # old score = new score - 2


# ---- content-farm profiles stay out
@pytest.mark.parametrize("label, ev, verdict", [
    ("no footprint at all, tiny audience",
     Evidence("Lofi Dreams 88", TODAY, audience=20, release_dates=releases(30)), "suspicious"),
    ("no footprint, decent audience bought with fake streams",
     Evidence("Chill Beats Co", TODAY, audience=1_500, release_dates=releases(40)), "suspicious"),
    ("only a MusicBrainz entry",
     Evidence("Ambient Farm", TODAY, mb=mb(type="Person"), release_dates=releases(25)), "suspicious"),
    ("MusicBrainz entry plus a SoundCloud link",
     Evidence("Sleep Waves", TODAY, mb=mb(type="Person", url_types=["soundcloud"]), release_dates=releases(25)), "unverified"),
    ("MusicBrainz plus 3 links, nothing else (3 points: just under the bar)",
     Evidence("Focus Flow", TODAY, mb=mb(type="Person", url_types=["soundcloud", "youtube", "social network"]),
              release_dates=releases(25)), "unverified"),
    ("2025 catalog, no outside footprint",
     Evidence("New Farm", TODAY, audience=10, release_dates=releases(20, spacing=10)), "suspicious"),
])
def test_content_farm_profiles_stay_out(label, ev, verdict):
    v = vet(ev)
    assert v.verdict == verdict, label
    assert pace_reason(v).startswith(f"{FARM_PENALTY:+d}") and "content-farm pace" in pace_reason(v)


# ---- exact edges of the rule
def profile(other_points, n_releases, **kw):
    """An artist with exactly `other_points` of evidence before the pace check and n releases this year."""
    links = {0: [], 1: ["bandcamp"], 2: ["bandcamp", "discogs", "soundcloud"]}
    if other_points == 0:
        return Evidence("P", TODAY, release_dates=releases(n_releases), **kw)
    mb_part = mb(type="Person", url_types=links[min(other_points - 1, 2)])
    extra = max(other_points - 3, 0)   # MusicBrainz (1) + links (up to 2) + audience for the rest
    audience = {0: None, 1: 1_000, 2: 20_000}[min(extra, 2)]
    ev = Evidence("P", TODAY, mb=mb_part, audience=audience, release_dates=releases(n_releases), **kw)
    return ev


@pytest.mark.parametrize("points", range(0, 6))
def test_profile_helper_builds_exact_points(points):
    v = vet(profile(points, 0))
    assert v.score == points


@pytest.mark.parametrize("points, expected_penalty", [(0, -3), (1, -3), (2, -3), (3, -3), (4, -1), (5, -1)])
def test_threshold_is_exactly_four_points(points, expected_penalty):
    v = vet(profile(points, 15))
    catalog_rule = -1 if points == 0 else 0     # no footprint + a catalog that only starts in 2026
    assert v.score == points + expected_penalty + catalog_rule
    assert pace_reason(v).startswith(f"{expected_penalty:+d}")


def test_wikipedia_or_physical_releases_still_qualify_below_four_points():
    # Found by the exhaustive check: a documented act with almost no Deezer audience has only 3 other
    # points. The earlier rule gave it -1; the new rule must not be harsher.
    base = dict(audience=10, release_dates=releases(15))
    wiki = Evidence("W", TODAY, mb=mb(type="Person", url_types=["wikidata"]), wikidata={"wikipedias": ["enwiki"]}, **base)
    vinyl = Evidence("V", TODAY, mb=mb(type="Person", url_types=["discogs"]),
                     discogs={"releases": 3, "physical": True}, discogs_linked=True, **base)
    for ev, why in ((wiki, "has a Wikipedia article"), (vinyl, "has physical releases")):
        v = vet(ev)
        assert pace_reason(v) == f"-1 15 releases in the past year (prolific, but {why})"


@pytest.mark.parametrize("n, penalised", [(0, False), (11, False), (12, True), (13, True), (60, True)])
def test_twelve_releases_is_the_line(n, penalised):
    v = vet(profile(5, n))
    assert (pace_reason(v) is not None) == penalised


def test_only_the_past_365_days_count():
    inside = [TODAY - dt.timedelta(days=365)] * 12          # exactly a year ago still counts
    outside = [TODAY - dt.timedelta(days=366)] * 12         # a day older doesn't
    assert pace_reason(vet(Evidence("A", TODAY, release_dates=inside))) is not None
    assert pace_reason(vet(Evidence("B", TODAY, release_dates=outside))) is None


def test_future_dated_releases_are_ignored():
    upcoming = [TODAY + dt.timedelta(days=d) for d in range(1, 30)]
    assert pace_reason(vet(Evidence("A", TODAY, release_dates=releases(11) + upcoming))) is None


def test_a_tiny_audience_counts_against_the_other_evidence():
    # MusicBrainz + 3 links + 4 points... minus 1 for almost no audience = 3 -> the strict penalty applies
    ev = Evidence("A", TODAY, audience=10, mb=mb(type="Person", url_types=["bandcamp", "discogs", "soundcloud"]),
                  wikidata={"wikipedias": []}, release_dates=releases(15))
    v = vet(ev)
    assert "only 3 points" in pace_reason(v) and v.score == 0


def test_the_milder_penalty_never_turns_a_pass_into_a_fail():
    # With 4+ other points, -1 always leaves 3+: a documented prolific artist always passes.
    for points in range(DOCUMENTED_POINTS, 10):
        ev = profile(min(points, 5), 20)
        assert vet(ev).verdict == "verified"


def test_heavily_documented_prolific_artist_is_barely_affected():
    v = vet(Evidence("Big Prolific", TODAY, audience=50_000,
                     mb=mb(begin="2005", url_types=["allmusic", "bandcamp", "discogs", "wikidata"], release_years=[2006]),
                     wikidata={"work_start": 2005, "wikipedias": ["enwiki", "dewiki"]},
                     discogs={"releases": 120, "physical": True, "first_year": 2006},
                     release_dates=releases(25)))
    assert v.verdict == "verified" and v.score == 10 - 1


def test_described_as_ai_still_wins_over_everything():
    ev = profile(5, 20, bio="This is an AI-generated music project.")
    assert vet(ev).verdict == "ai_tagged"


def test_reason_text_is_clear_for_both_outcomes():
    assert pace_reason(vet(profile(1, 20))) == "-3 20 releases in the past year (content-farm pace, only 1 point of other evidence)"
    assert pace_reason(vet(profile(0, 20))) == "-3 20 releases in the past year (content-farm pace, only 0 points of other evidence)"
    assert pace_reason(vet(profile(5, 20))) == "-1 20 releases in the past year (prolific, but 5 points of other evidence)"


# ---- exhaustive checks over every realistic combination of evidence
def old_pace_penalty(ev):
    documented = bool((ev.wikidata or {}).get("wikipedias")) or bool((ev.discogs or {}).get("physical"))
    return -1 if documented else -3


def all_profiles():
    """Every combination of evidence the sources can actually produce. Wikidata and Discogs are only
    reached through MusicBrainz links, so they always come with MusicBrainz and the matching link."""
    link_sets = [[], ["soundcloud"], ["bandcamp", "social network"], ["bandcamp", "social network", "youtube"]]
    for has_mb, links, wd, dc, audience, early, n_rel in itertools.product(
            [False, True], link_sets,
            [None, "wikidata", "wikipedia"], [None, "digital", "physical", "other_roles", "empty"],
            [None, 10, 500, 1_000, 20_000], [False, True], [0, 11, 12, 30]):
        if not has_mb and (links or wd or dc):
            continue
        url_types = list(links) + (["wikidata"] if wd else []) + (["discogs"] if dc else [])
        yield Evidence(
            "X", TODAY, audience=audience,
            mb=mb(type="Person", url_types=url_types, release_years=[2015] if early else []) if has_mb else None,
            wikidata={"wikipedias": ["enwiki"] if wd == "wikipedia" else []} if wd else None,
            discogs={None: None, "digital": {"releases": 5}, "physical": {"releases": 5, "physical": True},
                     "other_roles": {"releases": 0, "other_roles": 4}, "empty": {"releases": 0, "other_roles": 0}}[dc],
            discogs_linked=bool(dc),
            release_dates=releases(n_rel, since_days=1) + ([dt.date(2015, 1, 1)] if early else []),
        )


PROFILES = list(all_profiles())


def test_exhaustive_profile_count_is_meaningful():
    assert len(PROFILES) > 2_000


def test_exhaustive_new_rule_is_never_harsher_than_the_old_one():
    for ev in PROFILES:
        v = vet(ev)
        reason = pace_reason(v)
        if reason is None:
            continue
        new = int(reason.split()[0])
        assert new >= old_pace_penalty(ev), (ev, v.reasons)


def test_exhaustive_no_footprint_and_fast_releases_never_passes():
    for ev in PROFILES:
        if ev.mb is None and len([d for d in ev.release_dates if (TODAY - d).days <= 365]) >= FAST_RELEASES:
            assert vet(ev).verdict != "verified", ev


def test_exhaustive_more_evidence_never_lowers_the_score():
    # Adding a Wikipedia article to any profile that has Wikidata never reduces its final score.
    for ev in PROFILES:
        if ev.wikidata is not None and not ev.wikidata["wikipedias"]:
            richer = Evidence(**{**ev.__dict__, "wikidata": {"wikipedias": ["enwiki"]}})
            assert vet(richer).score >= vet(ev).score


def test_exhaustive_penalty_matches_the_rule():
    for ev in PROFILES:
        v = vet(ev)
        reason = pace_reason(v)
        if reason is None:
            continue
        documented = ("Wikipedia article" in reason or "physical releases" in reason
                      or int(reason.split("(")[1].split(" point")[0].split()[-1]) >= DOCUMENTED_POINTS)
        expected = PROLIFIC_PENALTY if documented else FARM_PENALTY
        assert int(reason.split()[0]) == expected


# ---- end to end: through the whole agent loop
class ProlificWorld:
    class Source(FakeSource):
        SIM = {"Slowdive": [("Rainsdeaf", 0.95), ("Lofi Dreams 88", 0.9), ("Akiba", 0.85)]}
        def artist_info(self, name):
            return {"listeners": {"Lofi Dreams 88": 20}.get(name, 500), "tags": [], "bio": ""}
        def release_dates(self, name):
            return {"Rainsdeaf": rainsdeaf().release_dates, "Akiba": akiba().release_dates}.get(name, releases(30))
    class MB:
        def artist(self, name, mbid=None):
            return {"Rainsdeaf": rainsdeaf().mb, "Akiba": akiba().mb}.get(name)
    class Extra:
        wikidata = wikipedia = None
        class discogs:
            @staticmethod
            def artist(_): return rainsdeaf().discogs


def test_end_to_end_prolific_artists_in_and_farm_out():
    w = ProlificWorld
    res = run(FakeSpotify(), w.Source(), w.MB(), Settings(n_artists=5, tracks_per_artist=1), {}, TODAY,
              extra=w.Extra(), **QUIET)
    assert [p.candidate.name for p in res.picks] == ["Rainsdeaf", "Akiba"]
    [(farm, v)] = res.dropped
    assert farm.name == "Lofi Dreams 88" and v.verdict == "suspicious"


def test_verdicts_from_the_old_rule_are_checked_again():
    w = ProlificWorld
    old = {"rainsdeaf": {"date": TODAY.isoformat(), "version": 2, "sources": "", "verdict": "unverified",
                         "score": 2, "reasons": ["-3 30 releases in the past year (content-farm pace)"]}}
    res = run(FakeSpotify(), w.Source(), w.MB(), Settings(n_artists=5, tracks_per_artist=1), {}, TODAY,
              extra=w.Extra(), verdicts=old, **QUIET)
    assert "Rainsdeaf" in [p.candidate.name for p in res.picks]



# ================================================================= issue 2: explaining the mainstream cutoff
def store_with_strong_hits(tmp_path, playlists=2, per_playlist=6, fans=10_000):
    fb = FeedbackStore(tmp_path / "log.json")
    names = []
    for p in range(playlists):
        batch = [(f"p{p}a{i}", f"P{p}A{i}", fans, [f"u{p}{i}"]) for i in range(per_playlist)]
        fb.record_playlist(f"pl{p}", "s", TODAY - dt.timedelta(days=7), batch)
        names += [k for k, *_ in batch]
    fb.observe_library(view(liked=set(names)), TODAY)
    return fb


def test_cutoff_waiting_explains_what_is_missing(tmp_path):
    fb = store_with_strong_hits(tmp_path, playlists=1)
    assert fb.learned_max_audience(TODAY, 1_000_000) is None
    assert fb.cutoff_explanation() == ("Mainstream cutoff: 1,000,000 fans (the default). It adjusts once there are 10+ hits "
                                       "you acted on (likes, saves, follows, playlist adds) from 2+ playlists; so far 6 from 1.")


def test_cutoff_change_is_recorded_and_explained(tmp_path):
    fb = store_with_strong_hits(tmp_path)
    assert fb.learned_max_audience(TODAY, 1_000_000) == 500_000
    assert fb.cutoff_explanation() == ("Mainstream cutoff: lowered from 1,000,000 to 500,000 fans today, based on 12 hits "
                                       "across 2 playlists (your bigger hits have up to about 10,000 fans). "
                                       "Next change possible Dec 16.")
    [entry] = fb.data["learned_max_history"]
    assert entry == {"date": "2026-12-09", "from": 1_000_000, "to": 500_000, "hits": 12, "playlists": 2,
                     "top_fans": 10_000, "run": "real run"}


def test_cutoff_holding_says_when_and_why(tmp_path):
    fb = store_with_strong_hits(tmp_path)
    fb.learned_max_audience(TODAY, 1_000_000)
    assert fb.learned_max_audience(TODAY + dt.timedelta(days=2), 1_000_000) == 500_000
    assert fb.cutoff_explanation() == ("Mainstream cutoff: 500,000 fans. Lowered from 1,000,000 on Dec 9 (real run), "
                                       "based on 12 hits across 2 playlists (your bigger hits have up to about 10,000 fans). "
                                       "Next change possible Dec 16.")


def test_cutoff_preview_says_it_is_not_saved(tmp_path):
    fb = store_with_strong_hits(tmp_path)
    assert fb.learned_max_audience(TODAY, 1_000_000, commit=False) == 500_000
    assert "learned_max" not in fb.data and "learned_max_history" not in fb.data
    assert fb.cutoff_explanation().startswith("Mainstream cutoff: 500,000 fans (preview only, not saved). "
                                              "A real run would lower it from 1,000,000")


def test_cutoff_steady_when_already_at_target(tmp_path):
    fb = store_with_strong_hits(tmp_path, fans=400_000)       # target = min(1M, 3 x 400k) = 1M = the default
    assert fb.learned_max_audience(TODAY, 1_000_000) == 1_000_000
    assert fb.cutoff_explanation().startswith("Mainstream cutoff: 1,000,000 fans, unchanged: it already matches your hits")
    assert "learned_max_history" not in fb.data


def test_cutoff_set_before_history_existed_is_still_explained(tmp_path):
    # Real case: the log saved 500,000 on Dec 9 by a version that didn't keep a history yet
    import json
    path = tmp_path / "log.json"
    fb = store_with_strong_hits(tmp_path)
    fb.data.update(learned_max=500_000, learned_max_date="2026-12-09")
    fb.save()
    again = FeedbackStore(path)
    again.learned_max_audience(TODAY + dt.timedelta(days=1), 1_000_000)
    assert again.cutoff_explanation() == "Mainstream cutoff: 500,000 fans. Last changed on Dec 9. Next change possible Dec 16."


def test_cutoff_line_reaches_the_report(tmp_path):
    fb = store_with_strong_hits(tmp_path)
    sp = FakeSpotify()
    sp.liked = [a["name"] for a in fb.data["artists"].values()]      # the library still has those likes
    res = run(sp, FakeSource(), FakeMB(), Settings(n_artists=3, tracks_per_artist=1, adapt_max_listeners=True),
              {}, TODAY, feedback=fb, **QUIET)
    text = write_report(res, tmp_path / "r.md", TODAY, None, fb).read_text(encoding="utf-8")
    assert "Mainstream cutoff: lowered from 1,000,000 to 500,000 fans today" in text
    manual = run(sp, FakeSource(), FakeMB(), Settings(n_artists=3, tracks_per_artist=1, max_listeners=300_000),
                 {}, TODAY, feedback=fb, **QUIET)
    assert manual.cutoff_line == "Mainstream cutoff: 300,000 fans (set with --max-listeners)."


# ================================================================= issue 3: explaining Discogs results
def discogs_reasons(dc, linked=True, notes=()):
    v = vet(Evidence("X", TODAY, mb=mb(type="Person", url_types=["discogs"]), discogs=dc,
                     discogs_linked=linked, notes=list(notes)))
    return [r for r in v.reasons if "Discogs" in r]


def test_discogs_main_releases():
    assert discogs_reasons({"releases": 5, "other_roles": 2}) == ["+1 5 releases on Discogs as main artist"]
    assert discogs_reasons({"releases": 100, "page_full": True}) == ["+1 100+ releases on Discogs as main artist"]


def test_discogs_zero_main_releases_is_explained_not_silent():
    # Real case: aak3 had a Discogs link but no Discogs line at all
    assert discogs_reasons({"releases": 0, "other_roles": 2}) == ["+0 Discogs: 0 releases as main artist (2 in other roles)"]


def test_discogs_appearances_on_others_releases_count_when_there_are_several():
    assert discogs_reasons({"releases": 0, "other_roles": 3}) == [
        "+1 on 3 releases by others on Discogs (features, remixes, compilations)"]
    v = vet(Evidence("X", TODAY, mb=mb(type="Person", url_types=["discogs"]),
                     discogs={"releases": 0, "other_roles": 5, "physical": True}))
    assert not any("physical" in r for r in v.reasons)       # physical only counts for their own releases


def test_discogs_missing_page_is_explained():
    assert discogs_reasons(None, linked=True) == ["+0 Discogs link leads to a missing or empty page"]
    assert discogs_reasons(None, linked=False) == []                       # no link: nothing to say
    assert discogs_reasons(None, linked=True, notes=["(Discogs not checked: HTTP 500)"]) == ["(Discogs not checked: HTTP 500)"]


def test_discogs_client_splits_roles_and_spots_long_lists():
    many = {"pagination": {"pages": 3, "items": 250},
            "releases": [{"year": 2020, "role": "Main", "format": "File"}] * 60 + [{"year": 2021, "role": "Remix"}] * 40}
    dc = Discogs(CannedHttp({"https://api.discogs.com": many})).artist("1")
    assert dc["releases"] == 60 and dc["other_roles"] == 40 and dc["page_full"] is True and dc["physical"] is False
    assert Discogs(CannedHttp({})).artist("404") is None


def test_pipeline_marks_linked_discogs_pages():
    class MBWithDiscogs(FakeMB):
        def artist(self, name, mbid=None):
            base = super().artist(name, mbid)
            return {**base, "discogs": "1"} if base else None
    class Extra:
        wikidata = wikipedia = None
        class discogs:
            @staticmethod
            def artist(_): return None          # page gone
    _, ev, _, _ = gather_evidence(Candidate("Whirr", "whirr"), FakeSource(), FakeSource(), MBWithDiscogs(), Extra(), TODAY)
    assert ev.discogs_linked and "+0 Discogs link leads to a missing or empty page" in vet(ev).reasons
    class NoToken:
        wikidata = wikipedia = discogs = None
    _, ev2, _, _ = gather_evidence(Candidate("Whirr", "whirr"), FakeSource(), FakeSource(), MBWithDiscogs(), NoToken(), TODAY)
    assert not ev2.discogs_linked                 # Discogs not in use (no token): nothing claimed about it


# ================================================================= one artist, two names (Spotify id dedupe)
# Real case (Dec 2026): Deezer suggested "Ariel Pink's Haunted Graffiti" on Dec 9 although "Ariel Pink" had been
# recommended on Dec 7. Both reports link to the same Spotify artist.
PINK = "5H0YoDsPDi9fObFmJtTjfN"
from music_scout.pipeline import spotify_id_exclusions  # noqa: E402
from music_scout.util import spotify_artist_id  # noqa: E402


def test_spotify_artist_id_from_links():
    assert spotify_artist_id(f"https://open.spotify.com/artist/{PINK}") == PINK
    assert spotify_artist_id(f"https://open.spotify.com/artist/{PINK}?si=abc") == PINK
    assert spotify_artist_id("https://open.spotify.com/track/xyz") is None
    assert spotify_artist_id(None) is None


class AliasSpotify(FakeSpotify):
    """Spotify credits some names to another artist page: name -> (Spotify name, Spotify id)."""
    def __init__(self, same=None, **kw):
        super().__init__(**kw)
        self.same = same or {}
    def search_artist_raw(self, name, offset=0):
        if name not in self.same:
            return super().search_artist_raw(name, offset)
        if offset:
            return []
        self.searches += 1
        credit = self.same[name]
        return [raw_track(t, credit, uri=f"spotify:track:{credit[1]}-{norm(t)}") for t in ("Song A", "Song B")]


class PinkSource(FakeSource):
    SIM = {**FakeSource.SIM, "Slowdive": [("Ariel Pink's Haunted Graffiti", 0.95)] + FakeSource.SIM["Slowdive"]}


class PinkMB(FakeMB):
    """As on MusicBrainz: the band's page links to the Spotify page, which Spotify names "Ariel Pink"."""
    LINKS = {"Ariel Pink's Haunted Graffiti": PINK, "Ariel Pink": PINK}
    def __init__(self, links=None): self.calls, self.links = [], self.LINKS if links is None else links
    def artist(self, name, mbid=None):
        self.calls.append(name)
        found = super().artist(name, mbid)
        if found and name in self.links:
            found = mb(begin="2010", url_types=["bandcamp", "discogs", "wikidata"], release_years=[2012],
                       spotify_ids=[self.links[name]])
        return found


CountingMB = PinkMB


def pink_log(tmp_path, **extra):
    fb = FeedbackStore(tmp_path / "log.json")
    a = fb.artist("arielpink", "Ariel Pink")
    a["recommended"].append("2026-12-07")
    a.update(extra)
    return fb


def test_same_spotify_artist_under_another_name_is_not_recommended_again(tmp_path):
    fb = pink_log(tmp_path, spotify_id=PINK)
    sp = AliasSpotify({"Ariel Pink's Haunted Graffiti": ("Ariel Pink", PINK)})
    m = CountingMB()
    res = run(sp, PinkSource(), m, Settings(n_artists=10), fb.last_recommended(), TODAY, feedback=fb, **QUIET)
    picked = [p.candidate.name for p in res.picks]
    assert "Ariel Pink's Haunted Graffiti" not in picked and "Whirr" in picked
    assert dict(res.skipped)["Ariel Pink's Haunted Graffiti"] == "same Spotify artist as Ariel Pink, recommended Dec 7"
    assert fb.aliases()["arielpinkshauntedgraffiti"] == {"id": PINK, "name": "Ariel Pink's Haunted Graffiti",
                                                         "as": "Ariel Pink", "date": "2026-12-09"}
    text = write_report(res, tmp_path / "r.md", TODAY, None, fb).read_text(encoding="utf-8")
    assert "same Spotify artist as Ariel Pink, recommended Dec 7" in text

    # Next run: recognised by its other name before any lookups, so no MusicBrainz or Spotify calls for it.
    fb.save()
    fb = FeedbackStore(tmp_path / "log.json")
    m2, sp2 = CountingMB(), AliasSpotify({"Ariel Pink's Haunted Graffiti": ("Ariel Pink", PINK)})
    res2 = run(sp2, PinkSource(), m2, Settings(n_artists=10), fb.last_recommended(), TODAY, feedback=fb, **QUIET)
    assert "Ariel Pink's Haunted Graffiti" not in m2.calls
    assert "Ariel Pink's Haunted Graffiti" not in dict(res2.skipped)


def test_alias_only_holds_while_the_reason_does(tmp_path):
    # 180 days later Ariel Pink may be recommended again, under either name.
    fb = pink_log(tmp_path, spotify_id=PINK)
    fb.add_alias("arielpinkshauntedgraffiti", "Ariel Pink's Haunted Graffiti", PINK, "Ariel Pink", TODAY)
    later = TODAY + dt.timedelta(days=200)
    sp = AliasSpotify({"Ariel Pink's Haunted Graffiti": ("Ariel Pink", PINK)})
    res = run(sp, PinkSource(), PinkMB(), Settings(n_artists=10), fb.last_recommended(), later, feedback=fb, **QUIET)
    assert "Ariel Pink's Haunted Graffiti" in [p.candidate.name for p in res.picks]


def test_different_artists_with_similar_names_are_not_confused(tmp_path):
    fb = pink_log(tmp_path, spotify_id=PINK)
    sp = AliasSpotify({"Ariel Pink's Haunted Graffiti": ("Ariel Pink's Haunted Graffiti", "someoneElse123")})
    res = run(sp, PinkSource(), PinkMB({}), Settings(n_artists=10), fb.last_recommended(), TODAY, feedback=fb, **QUIET)
    pick = next(p for p in res.picks if p.candidate.name == "Ariel Pink's Haunted Graffiti")
    assert pick.spotify_id == "someoneElse123"


def test_old_picks_without_an_id_still_work_by_name(tmp_path):
    fb = pink_log(tmp_path)            # recorded before ids were saved, no report to fill it in from
    assert fb.spotify_index() == {}
    src = PinkSource()
    src.SIM = {**PinkSource.SIM, "Beach House": [("Ariel Pink", 0.99)] + FakeSource.SIM["Beach House"]}
    sp = AliasSpotify({"Ariel Pink's Haunted Graffiti": ("Ariel Pink", PINK), "Ariel Pink": ("Ariel Pink", PINK)})
    res = run(sp, src, PinkMB(), Settings(n_artists=10), fb.last_recommended(), TODAY, feedback=fb, **QUIET)
    picked = [p.candidate.name for p in res.picks]
    assert "Ariel Pink" not in picked                         # the name check still applies
    assert "Ariel Pink's Haunted Graffiti" in picked          # without an id, the other name can't be linked (as before)


def test_same_artist_twice_in_one_run_is_picked_once(tmp_path):
    src = PinkSource()
    src.SIM = {**PinkSource.SIM, "Beach House": [("Ariel Pink", 0.99)] + FakeSource.SIM["Beach House"]}
    sp = AliasSpotify({"Ariel Pink's Haunted Graffiti": ("Ariel Pink", PINK), "Ariel Pink": ("Ariel Pink", PINK)})
    res = run(sp, src, PinkMB(), Settings(n_artists=10), {}, TODAY, **QUIET)
    ids = [p.spotify_id for p in res.picks]
    assert ids.count(PINK) == 1 and len(ids) == len(set(ids))
    assert any("already in this playlist" in why for _, why in res.skipped)


def test_spotify_library_is_checked_by_id(tmp_path):
    # You follow "Ariel Pink" on Spotify; Deezer suggests "Ariel Pink's Haunted Graffiti".
    sp = AliasSpotify({"Ariel Pink's Haunted Graffiti": ("Ariel Pink", PINK)})
    class Lib:
        scout_snapshots, recent_events = {}, []
        def __getattr__(self, name): return getattr(sp, name)
        def known_artist_ids(self): return {PINK: "Ariel Pink"}
    res = run(sp, PinkSource(), PinkMB(), Settings(n_artists=10), {}, TODAY, library=Lib(), **QUIET)
    assert dict(res.skipped)["Ariel Pink's Haunted Graffiti"] == "already in your Spotify library as Ariel Pink"


def test_exclusion_reasons_by_id(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    for key, name, sid in (("gone", "Gone", "id1"), ("loved", "Loved", "id2"), ("recent", "Recent", "id3"),
                           ("old", "Old", "id4")):
        a = fb.artist(key, name)
        a["recommended"].append("2026-12-07" if key != "old" else "2025-01-01")
        a["spotify_id"] = sid
    out = spotify_id_exclusions(fb, {"_ids": {"id3": "Recent", "id9": "Liked Band"}},
                                recent={"gone", "loved", "recent"}, blocked={"gone"}, hits={"loved": "Loved"})
    assert out == {"id1": "same Spotify artist as Gone, which you removed or marked '-'",
                   "id2": "same Spotify artist as Loved, already one of your Scout hits",
                   "id3": "same Spotify artist as Recent, recommended Dec 7",       # the log's reason wins
                   "id9": "already in your Spotify library as Liked Band"}          # id4: over 180 days ago


def test_pick_ids_are_saved_and_old_style_records_still_work(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    fb.record_playlist("p1", "s", TODAY, [("arielpink", "Ariel Pink", 1, ["u1"], PINK), ("whirr", "Whirr", 1, ["u2"])])
    assert fb.spotify_index() == {PINK: "arielpink"}
    fb.save()
    assert FeedbackStore(tmp_path / "log.json").data["artists"]["arielpink"]["spotify_id"] == PINK


def test_backfill_from_real_reports_only(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    for key, name, day in (("arielpink", "Ariel Pink", "2026-12-07"), ("ceu", "Céu", "2026-12-07"),
                           ("wado", "Wado", "2026-12-09")):
        fb.artist(key, name)["recommended"].append(day)
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "scout-2026-12-07.md").write_text(
        f"# Music Scout\n\n### [Ariel Pink](https://open.spotify.com/artist/{PINK})\n- Because you like: X\n\n"
        "### [Céu](https://open.spotify.com/artist/2eFVsaX3yHLPeWpiqvmeFn)\n\n### Unlinked Act\n", encoding="utf-8")
    # A preview, and a real report where Wado appears on a date he wasn't recommended: neither counts.
    (reports / "scout-2026-12-09-preview.md").write_text("### [Wado](https://open.spotify.com/artist/wrong1)\n", encoding="utf-8")
    (reports / "scout-2026-12-08.md").write_text("### [Wado](https://open.spotify.com/artist/wrong2)\n", encoding="utf-8")
    assert fb.backfill_spotify_ids(reports) == 2
    assert fb.spotify_index() == {PINK: "arielpink", "2eFVsaX3yHLPeWpiqvmeFn": "ceu"}
    assert fb.backfill_spotify_ids(reports) == 0          # nothing left to fill: running it every time is harmless


def test_backfill_from_cached_searches(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    fb.record_playlist("p1", "s", TODAY, [("aak3", "aak3", 1, ["u1", "u2"]), ("mayo", "Mayo.", 1, ["u3"]),
                                          ("nocache", "No Cache", 1, ["u9"])])
    searches = {
        "v2|artist|aak3|0": {"date": "2026-12-09", "value": [
            raw_track("One", ("aak3", "idA"), ("Guest", "idG"), uri="u1"), raw_track("Two", ("Other", "idO"), ("aak3", "idA"), uri="u2")]},
        "v2|isrc|X": {"date": "2026-12-09", "value": raw_track("Solo", ("Mayo.", "idM"), ("Feat", "idF"), uri="u3")},
        "v2|isrc|Y": {"date": "2026-12-09", "value": None},
    }
    assert fb.backfill_spotify_ids(None, searches) == 2
    assert fb.spotify_index() == {"idA": "aak3", "idM": "mayo"}   # common to all its tracks / the one whose name matches


# ---- reading ids from Spotify and keeping them in the library cache
def test_spotify_readers_keep_artist_ids():
    sp = make_spotify({
        "/playlists/p1/items": {"items": [
            {"item": {"artists": [{"name": "Smerz", "id": "s1"}]}},
            {"track": {"artists": [{"name": "Local File Band", "id": None}]}}], "next": None},
        "/me/tracks": {"total": 1, "items": [{"track": {"id": "t1", "artists": [{"name": "Mk.gee", "id": "m1"}]}}]},
        "/me/following": {"artists": {"items": [{"name": "Whirr", "id": "w1"}], "next": None}},
    })
    assert sp.playlist_item_artists("p1") == ["Smerz", "Local File Band"]       # local files still count by name
    assert sp.playlist_item_credits("p1") == [["Smerz", "s1"], ["Local File Band", None]]
    assert sp.saved_page("tracks", 0) == (1, [("t1", ["Mk.gee"], [["Mk.gee", "m1"]])])
    assert sp.followed_credits() == [["Whirr", "w1"]] and sp.followed_artists() == ["Whirr"]


class IdLibrarySpotify(FakeLibrarySpotify):
    def saved_page(self, kind, offset):
        total, rows = super().saved_page(kind, offset)
        return total, [(i, names, [[n, f"id-{norm(n)}"] for n in names]) for i, names in rows]
    def playlist_item_credits(self, pid):
        self.requests += 1
        return [[n, f"id-{norm(n)}"] for n in self.playlists[pid][1]]
    def followed_credits(self): return [["Followed One", "id-f1"]]
    def recent_plays(self): return [{"uri": "u", "artists": ["Played"], "credits": [["Played", "id-p"]], "playlist": None}]
    def top_artists(self, rng): return [{"name": "Top", "id": "id-top"}]


def test_library_keeps_ids_and_old_caches_fill_in_gradually(tmp_path):
    cache = tmp_path / "library.json"
    liked = [(f"t{i}", [f"Artist {i}"]) for i in range(5, 0, -1)]
    # A cache written before ids were kept: names only.
    old = FakeLibrarySpotify(liked, {"p1": ("a", ["Smerz"]), "p2": ("b", ["Mk.gee"])})
    lib = Library(old, cache, TODAY, **QUIET)
    lib.saved_track_artists(); lib.playlist_artists(); lib.save()
    assert Library(old, cache, TODAY, **QUIET).known_artist_ids() == {}

    # Now with ids: only new/changed items are read, and they bring their ids; nothing is re-read just for ids.
    sp = IdLibrarySpotify([("t6", ["New Artist"])] + liked, {"p1": ("a", ["Smerz"]), "p2": ("c", ["Mk.gee", "Dijon"])})
    lib = Library(sp, cache, TODAY, **QUIET)
    assert len(set(lib.saved_track_artists())) == 6
    assert sorted(lib.playlist_artists()) == ["Dijon", "Mk.gee", "Smerz"]
    lib.top_artists("short_term"); lib.followed_artists(); lib.recent_artists()
    assert lib.known_artist_ids() == {"id-newartist": "New Artist", "id-mkgee": "Mk.gee", "id-dijon": "Dijon",
                                      "id-top": "Top", "id-f1": "Followed One", "id-p": "Played"}
    lib.save()
    # A full re-read (every 30 days, or --refresh-library) fills in the rest.
    lib = Library(sp, cache, TODAY, refresh=True, **QUIET)
    lib.saved_track_artists(); lib.playlist_artists()
    assert {"id-artist1", "id-smerz"} <= set(lib.known_artist_ids())


def test_build_taste_passes_library_ids_on(tmp_path):
    from music_scout.pipeline import build_taste
    sp = IdLibrarySpotify([("t1", ["Liked Band"])], {})
    lib = Library(sp, tmp_path / "library.json", TODAY, **QUIET)
    _, _, view = build_taste(lib, FakeSource(), **QUIET)
    assert view["_ids"]["id-likedband"] == "Liked Band" and view["_ids"]["id-top"] == "Top"


# ================================================================= bug A: a failed library read
# Real case: Spotify answered 502 to every liked-songs request during one of your runs.
from music_scout.pipeline import build_taste  # noqa: E402
from music_scout.spotify import SpotifyError  # noqa: E402


class FlakySpotify(FakeLibrarySpotify):
    """A library Spotify where parts can fail: fail[kind] = how many reads of it fail before one works."""
    def __init__(self, liked, playlists, followed=(), fail=None):
        super().__init__(liked, playlists)
        self.followed, self.fail, self.reads = list(followed), dict(fail or {}), {}
    def _maybe_fail(self, kind):
        self.reads[kind] = self.reads.get(kind, 0) + 1
        if self.fail.get(kind, 0) > 0:
            self.fail[kind] -= 1
            if kind == "ratelimit":
                raise SpotifyRateLimited(85_818)
            raise SpotifyError(f"GET /me/{kind}: Spotify kept failing after 5 tries")
    def saved_page(self, kind, offset):
        self._maybe_fail("tracks" if kind == "tracks" else "albums")
        if kind == "tracks" and self.fail.get("ratelimit"):
            self._maybe_fail("ratelimit")
        return super().saved_page(kind, offset)
    def followed_artists(self):
        self._maybe_fail("following")
        return self.followed
    def recent_plays(self): return []
    def top_artists(self, rng):
        self._maybe_fail("top")
        return [{"name": "Slowdive"}]


class NoLastfm:
    def user_top_artists(self, user): return []


@pytest.fixture
def sleeps(monkeypatch):
    waits = []
    monkeypatch.setattr("music_scout.pipeline.time.sleep", waits.append)
    return waits


def whirr_log(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    fb.record_playlist("p", "s", TODAY - dt.timedelta(days=3), [("whirr", "Whirr", 1, ["u1"]), ("nedaj", "Nedaj", 1, ["u2"])])
    return fb


def taste(sp, tmp_path, day=TODAY, **kw):
    lib = Library(sp, tmp_path / "library.json", day, **QUIET)
    known, _, view = build_taste(lib, NoLastfm(), **QUIET, **kw)
    lib.save()
    return lib, known, view


def test_failed_liked_songs_read_uses_saved_copy_and_keeps_reactions(tmp_path, sleeps):
    fb = whirr_log(tmp_path)
    sp = FlakySpotify([("t1", ["Whirr"])], {}, followed=["Nedaj"])
    _, known, view = taste(sp, tmp_path)                       # a normal run first
    fb.observe_library(view, TODAY)
    assert "whirr" in fb.hits(TODAY)

    sp.fail = {"tracks": 2}                                    # next run: liked songs fail, even the second try
    _, known, view = taste(sp, tmp_path, TODAY + dt.timedelta(days=1))
    fb.observe_library(view, TODAY + dt.timedelta(days=1))
    assert fb.data["artists"]["whirr"]["signals"] == {"like": "2026-12-09"}   # untouched: no "unliked"
    assert "whirr" in fb.hits(TODAY + dt.timedelta(days=1))
    assert "whirr" in known                                    # still known, so never recommended
    assert sleeps == [60]                                      # exactly one 60-second wait, then the copy
    assert view["_notices"] == ["Spotify wouldn't give your liked songs, even on a second try: used the saved "
                                "copy from Dec 9 instead. Reactions there weren't updated this run."]
    assert "liked" not in view["_fresh"] and "followed" in view["_fresh"]


def test_second_try_after_60_seconds_can_succeed(tmp_path, sleeps):
    sp = FlakySpotify([("t1", ["Whirr"])], {}, fail={"following": 1}, followed=["Nedaj"])
    _, known, view = taste(sp, tmp_path)
    assert sleeps == [60] and sp.reads["following"] == 2
    assert "followed" in view["_fresh"] and "nedaj" in known and view["_notices"] == []


def test_never_more_than_one_extra_try(tmp_path, sleeps):
    sp = FlakySpotify([], {}, fail={"following": 99})
    taste(sp, tmp_path)
    assert sp.reads["following"] == 2 and sleeps == [60]


def test_failed_part_without_saved_copy_changes_nothing_there(tmp_path, sleeps):
    fb = whirr_log(tmp_path)
    for k in ("whirr", "nedaj"):
        fb.data["artists"][k]["signals"] = {"like": "2026-12-05", "follow": "2026-12-05"}
    # First run ever, liked songs fail twice; follows are read and Nedaj was really unfollowed.
    sp = FlakySpotify([("t1", ["Whirr"])], {}, followed=["Whirr"], fail={"tracks": 2})
    _, known, view = taste(sp, tmp_path)
    fb.observe_library(view, TODAY)
    assert "liked" not in view and "no saved copy" in view["_notices"][0]
    assert fb.data["artists"]["whirr"]["signals"] == {"like": "2026-12-05", "follow": "2026-12-05"}
    assert fb.data["artists"]["nedaj"]["signals"] == {"like": "2026-12-05"}   # the real unfollow still counts


def test_real_unlike_still_counts(tmp_path, sleeps):
    fb = whirr_log(tmp_path)
    sp = FlakySpotify([("t1", ["Whirr"])], {})
    _, _, view = taste(sp, tmp_path)
    fb.observe_library(view, TODAY)
    sp.liked = []                                              # you really removed it
    _, _, view = taste(sp, tmp_path, TODAY + dt.timedelta(days=1))
    fb.observe_library(view, TODAY + dt.timedelta(days=1))
    assert fb.data["artists"]["whirr"]["signals"] == {"unliked": "2026-12-10"}
    assert sleeps == []


def test_rate_limit_block_is_not_retried(tmp_path, sleeps):
    sp = FlakySpotify([("t1", ["Whirr"])], {}, fail={"ratelimit": 1})
    with pytest.raises(SpotifyRateLimited):
        taste(sp, tmp_path)
    assert sleeps == []


def test_top_artists_failing_twice_stops_the_run(tmp_path, sleeps):
    sp = FlakySpotify([], {}, fail={"top": 2})
    with pytest.raises(SpotifyError, match="second try"):
        taste(sp, tmp_path)
    assert sleeps == [60]


def test_monthly_full_reread_keeps_last_copy_as_fallback(tmp_path, sleeps):
    sp = FlakySpotify([("t1", ["Whirr"])], {})
    taste(sp, tmp_path)
    sp.fail = {"tracks": 2}
    later = TODAY + dt.timedelta(days=31)                      # due for a full re-read, which fails
    lib, known, view = taste(sp, tmp_path, later)
    assert "whirr" in known and "saved copy from Dec 9" in view["_notices"][0]
    assert Library(sp, tmp_path / "library.json", later, **QUIET).cached_artists("liked")[0] == ["Whirr"]


def test_failed_read_notice_reaches_the_report(tmp_path, sleeps):
    sp = FakeSpotify()
    class Lib:
        scout_snapshots, recent_events = {}, []
        def __getattr__(self, name): return getattr(sp, name)
        def saved_track_artists(self): raise SpotifyError("GET /me/tracks -> 502")
        def cached_artists(self, part): return (["Whirr"], "2026-12-08") if part == "liked" else None
    res = run(sp, FakeSource(), FakeMB(), Settings(n_artists=5), {}, TODAY, library=Lib(), retry_wait=0, **QUIET)
    assert "Whirr" not in [p.candidate.name for p in res.picks]
    text = write_report(res, tmp_path / "r.md", TODAY, None).read_text(encoding="utf-8")
    assert "used the saved copy from Dec 8" in text


# ================================================================= bug B: interrupted saves
from music_scout import safeio  # noqa: E402
from music_scout.feedback import LogUnreadable  # noqa: E402


def test_half_written_log_is_restored_from_backup(tmp_path):
    fb = whirr_log(tmp_path)
    path = fb.path
    fb.save()                                         # first save: no backup yet
    fb.artist("nedaj")["signals"]["like"] = "2026-12-09"
    fb.save()                                         # second save backs up the first
    assert safeio.backup_path(path).exists()
    full = path.read_text(encoding="utf-8")
    path.write_text(full[: len(full) // 2], encoding="utf-8")   # a save cut off halfway
    back = FeedbackStore(path)
    assert "restored from its backup" in back.recovered
    assert "whirr" in back.data["artists"]           # the earlier version, not an empty log


def test_both_log_and_backup_broken_stops_and_touches_nothing(tmp_path):
    path = tmp_path / "scout_log.json"
    path.write_text('{"artists": {"wh', encoding="utf-8")
    safeio.backup_path(path).write_text("", encoding="utf-8")
    with pytest.raises(LogUnreadable, match="Nothing was changed"):
        FeedbackStore(path)
    assert path.read_text(encoding="utf-8") == '{"artists": {"wh'
    assert safeio.backup_path(path).read_text(encoding="utf-8") == ""


def test_broken_file_never_replaces_a_good_backup(tmp_path):
    path = tmp_path / "scout_log.json"
    safeio.write_json(path, {"artists": {"a": 1}})
    safeio.write_json(path, {"artists": {"a": 2}}, backup=True)
    assert safeio.read_json(safeio.backup_path(path)) == {"artists": {"a": 1}}
    path.write_text("{broken", encoding="utf-8")
    safeio.write_json(path, {"artists": {"a": 3}}, backup=True)
    assert safeio.read_json(safeio.backup_path(path)) == {"artists": {"a": 1}}   # kept, not the broken one
    assert safeio.read_json(path) == {"artists": {"a": 3}}


def test_interrupted_save_leaves_the_old_file(tmp_path, monkeypatch):
    path = tmp_path / "scout_log.json"
    safeio.write_json(path, {"artists": {"old": 1}})
    def power_cut(src, dst):
        raise KeyboardInterrupt   # stopped between writing the new version and swapping it in
    monkeypatch.setattr(safeio, "_replace", power_cut)
    with pytest.raises(KeyboardInterrupt):
        safeio.write_json(path, {"artists": {"new": 1}})
    assert safeio.read_json(path) == {"artists": {"old": 1}}
    assert [f.name for f in tmp_path.iterdir()] == ["scout_log.json"]   # no leftover temporary file


def test_windows_file_briefly_locked_is_retried(tmp_path, monkeypatch):
    real, calls = safeio.os.replace, []
    def locked_twice(src, dst):
        calls.append(1)
        if len(calls) <= 2:
            raise PermissionError("in use by another process")
        real(src, dst)
    monkeypatch.setattr(safeio.os, "replace", locked_twice)
    monkeypatch.setattr(safeio.time, "sleep", lambda s: None)
    safeio.write_json(tmp_path / "f.json", {"ok": True})
    assert safeio.read_json(tmp_path / "f.json") == {"ok": True} and len(calls) == 3


def test_broken_cache_file_is_fetched_again(tmp_path, monkeypatch):
    class R:
        status_code, headers = 200, {}
        def json(self): return {"data": [1]}
    fake_session(monkeypatch, lambda *a, **k: R())
    client = CachedClient(tmp_path)
    assert client.get_json("https://api.deezer.com/x") == {"data": [1]}
    cached = next(tmp_path.glob("*.json"))
    cached.write_text('{"da', encoding="utf-8")           # half-written
    assert client.get_json("https://api.deezer.com/x") == {"data": [1]}
    assert safeio.read_json(cached) == {"data": [1]}       # replaced with a good copy


def test_cached_null_answer_is_still_a_cache_hit(tmp_path, monkeypatch):
    calls = []
    class R:
        status_code, headers = 404, {}
    fake_session(monkeypatch, lambda *a, **k: calls.append(1) or R())
    client = CachedClient(tmp_path)
    assert client.get_json("https://musicbrainz.org/ws/2/artist/x") is None
    assert client.get_json("https://musicbrainz.org/ws/2/artist/x") is None
    assert len(calls) == 1


# ================================================================= R1: aliases only from solid links, 90 days
def pink_run(tmp_path, fb, mb_links, day=TODAY):
    sp = AliasSpotify({"Ariel Pink's Haunted Graffiti": ("Ariel Pink", PINK)})
    return run(sp, PinkSource(), PinkMB(mb_links), Settings(n_artists=10), fb.last_recommended(), day,
               feedback=fb, **QUIET)


def test_alias_not_remembered_from_a_name_only_match(tmp_path):
    fb = pink_log(tmp_path, spotify_id=PINK)
    # No MusicBrainz or Wikidata link, and Spotify credits the band under its full name: a name-only match.
    sp = AliasSpotify({"Ariel Pink's Haunted Graffiti": ("Ariel Pink's Haunted Graffiti", PINK)})
    res = run(sp, PinkSource(), PinkMB({}), Settings(n_artists=10), fb.last_recommended(), TODAY, feedback=fb, **QUIET)
    assert "same Spotify artist as Ariel Pink" in dict(res.skipped)["Ariel Pink's Haunted Graffiti"]   # still skipped now
    assert fb.aliases() == {} and res.aliases == []                                                    # but not remembered


def test_alias_remembered_from_solid_link_and_listed_in_report(tmp_path):
    fb = pink_log(tmp_path, spotify_id=PINK)
    res = pink_run(tmp_path, fb, PinkMB.LINKS)
    assert res.aliases == [("Ariel Pink's Haunted Graffiti", "Ariel Pink", "2026-12-09")]
    text = write_report(res, tmp_path / "r.md", TODAY, None, fb).read_text(encoding="utf-8")
    assert "## Remembered as the same artist" in text
    assert "- Ariel Pink's Haunted Graffiti = Ariel Pink (since Dec 9, checked again after Mar 9)" in text
    # Next run: dropped before lookups, and still listed so it stays visible.
    res2 = pink_run(tmp_path, fb, PinkMB.LINKS, TODAY + dt.timedelta(days=1))
    assert res2.aliases == [("Ariel Pink's Haunted Graffiti", "Ariel Pink", "2026-12-09")]
    assert "Ariel Pink's Haunted Graffiti" not in dict(res2.skipped)


def test_alias_expires_after_90_days_and_is_checked_again(tmp_path):
    fb = pink_log(tmp_path, spotify_id=PINK)
    fb.data["artists"]["arielpink"]["recommended"] = ["2026-12-07"]
    fb.add_alias("arielpinkshauntedgraffiti", "Ariel Pink's Haunted Graffiti", PINK, "Ariel Pink", TODAY)
    m = PinkMB()
    day = TODAY + dt.timedelta(days=91)            # past 90 days, still inside the 180-day no-repeat window
    sp = AliasSpotify({"Ariel Pink's Haunted Graffiti": ("Ariel Pink", PINK)})
    res = run(sp, PinkSource(), m, Settings(n_artists=10), fb.last_recommended(), day, feedback=fb, **QUIET)
    assert "Ariel Pink's Haunted Graffiti" in m.calls                       # looked up again
    assert "recommended Dec 7" in dict(res.skipped)["Ariel Pink's Haunted Graffiti"]
    assert fb.aliases()["arielpinkshauntedgraffiti"]["date"] == day.isoformat()   # remembered afresh


def test_alias_saved_without_a_date_is_checked_again(tmp_path):
    fb = pink_log(tmp_path, spotify_id=PINK)
    fb.aliases()["arielpinkshauntedgraffiti"] = {"id": PINK, "name": "Ariel Pink's Haunted Graffiti"}   # Dec 9 version
    assert fb.current_aliases(TODAY) == {}


# ================================================================= S1: private files tracked by git
import importlib.util  # noqa: E402
import subprocess  # noqa: E402
_spec = importlib.util.spec_from_file_location("scout_cli", __import__("pathlib").Path(__file__).parent.parent / "scout.py")
scout_cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scout_cli)


def test_no_warning_outside_git_or_without_git(tmp_path):
    assert scout_cli.tracked_private_files(tmp_path) == []
    (tmp_path / ".git").mkdir()
    def no_git(*a, **k): raise FileNotFoundError("git")
    assert scout_cli.tracked_private_files(tmp_path, run=no_git) == []


def test_warning_names_tracked_secret_files(tmp_path):
    (tmp_path / ".git").mkdir()
    def git(cmd, **k):
        assert cmd[:3] == ["git", "ls-files", "--"]
        return subprocess.CompletedProcess(cmd, 0, stdout=".env\n.cache/spotify_token.json\n", stderr="")
    files = scout_cli.tracked_private_files(tmp_path, run=git)
    assert files == [".env", ".cache/spotify_token.json"]
    msg = scout_cli.private_files_warning(files)
    assert ".env, .cache/spotify_token.json" in msg and "git rm -r --cached .env .cache data reports" in msg
    assert scout_cli.private_files_warning([]) is None


def test_with_a_real_git_repository(tmp_path):
    if subprocess.run(["git", "--version"], capture_output=True).returncode != 0:
        pytest.skip("git not installed")
    run = lambda *a, **k: subprocess.run(*a, cwd=tmp_path, capture_output=True, check=True)
    run(["git", "init", "-q"])
    (tmp_path / ".env").write_text("SPOTIFY_CLIENT_SECRET=x")
    (tmp_path / "scout.py").write_text("")
    (tmp_path / ".gitignore").write_text(".env\n")
    run(["git", "add", "."])
    assert scout_cli.tracked_private_files(tmp_path) == []          # ignored: fine
    run(["git", "add", "-f", ".env"])                                # committed by mistake
    assert scout_cli.tracked_private_files(tmp_path) == [".env"]


# ================================================================= plays credited to the artist a track was picked for
# Real cases (Dec 2026): Dungeon Family's track features Goodie Mob; Panda Bear's track credits Grace Ives.
DF_TRACK, PB_TRACK = "spotify:track:6hZHjRrmQ3UoulSZUzn5nu", "spotify:track:0lrBCZmdM04OKgpp7xY84b"


def credit_log(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    fb.record_playlist("pl8", "s", TODAY - dt.timedelta(days=2),
                       [("goodiemob", "Goodie Mob", 1, ["gm1"]), ("dungeonfamily", "Dungeon Family", 1, [DF_TRACK]),
                        ("graceives", "Grace Ives", 1, ["gi1"])])
    fb.record_playlist("pl9", "s", TODAY - dt.timedelta(days=1), [("pandabear", "Panda Bear", 1, [PB_TRACK])])
    return fb


def test_scout_playlist_play_counts_only_for_the_picked_artist(tmp_path):
    fb = credit_log(tmp_path)
    fb.observe_plays([{"uri": DF_TRACK, "artists": ["Dungeon Family", "Goodie Mob"], "playlist": "pl8",
                           "played_at": "2026-12-09T18:10:36Z"},
                          {"uri": PB_TRACK, "artists": ["Panda Bear", "Grace Ives"], "playlist": "pl9",
                           "played_at": "2026-12-10T00:31:49Z"}], {"pl8", "pl9"}, TODAY)
    arts = fb.data["artists"]
    assert DF_TRACK in arts["dungeonfamily"]["scout_plays"] and PB_TRACK in arts["pandabear"]["scout_plays"]
    assert arts["goodiemob"]["scout_plays"] == {} and arts["graceives"]["scout_plays"] == {}


def test_track_you_added_to_a_scout_playlist_still_credits_everyone(tmp_path):
    fb = credit_log(tmp_path)
    fb.observe_plays([{"uri": "spotify:track:mine", "artists": ["Goodie Mob", "Grace Ives"], "playlist": "pl8",
                       "played_at": "2026-12-09T10:00:00Z"}], {"pl8"}, TODAY)
    assert "spotify:track:mine" in fb.data["artists"]["goodiemob"]["scout_plays"]
    assert "spotify:track:mine" in fb.data["artists"]["graceives"]["scout_plays"]


def test_plays_elsewhere_still_count_for_every_credited_artist(tmp_path):
    fb = credit_log(tmp_path)
    fb.observe_plays([{"uri": DF_TRACK, "artists": ["Dungeon Family", "Goodie Mob"], "playlist": "my-own",
                       "played_at": "2026-12-09T10:00:00Z"}], {"pl8", "pl9"}, TODAY)
    assert fb.data["artists"]["goodiemob"]["recent_days"] == ["2026-12-09"]
    assert fb.data["artists"]["dungeonfamily"]["recent_days"] == ["2026-12-09"]


def test_wrong_credits_already_in_the_log_are_removed_once(tmp_path):
    fb = credit_log(tmp_path)
    arts = fb.data["artists"]
    arts["goodiemob"]["scout_plays"] = {DF_TRACK: ["2026-12-09T18:10:36Z"], "gm1": ["2026-12-08T01:12:03Z"],
                                        "earlier plays": ["2026-12-08"]}
    arts["graceives"]["scout_plays"] = {PB_TRACK: ["2026-12-10T00:31:49Z"]}
    arts["dungeonfamily"]["scout_plays"] = {DF_TRACK: ["2026-12-09T18:10:36Z"]}
    fb.data["version"] = 2
    fb.save()
    fb = FeedbackStore(tmp_path / "log.json")                 # loading a version-2 log cleans it up
    arts = fb.data["artists"]
    assert arts["goodiemob"]["scout_plays"] == {"gm1": ["2026-12-08T01:12:03Z"], "earlier plays": ["2026-12-08"]}
    assert arts["graceives"]["scout_plays"] == {}
    assert arts["dungeonfamily"]["scout_plays"] == {DF_TRACK: ["2026-12-09T18:10:36Z"]}   # the right owner keeps it
    assert fb.data["version"] == 4 and fb.remove_wrong_play_credits() == 0             # nothing left the second time


# ================================================================= stress-test fixes (Dec 10)
import json  # noqa: E402
from music_scout import spotify as spotify_mod  # noqa: E402
from music_scout.spotify import SpotifyQuotaExceeded  # noqa: E402
from music_scout.library import MAX_SAVED  # noqa: E402


class HTTP429:
    status_code = 429
    def __init__(self, body, retry_after="30"):
        self.headers = {"Retry-After": retry_after} if retry_after else {}
        self._body = body
        self.text = json.dumps(body)
        self.content = self.text.encode()
    def json(self): return self._body


def raw_spotify(responses, monkeypatch):
    waits = []
    monkeypatch.setattr(spotify_mod.time, "sleep", waits.append)
    sp = Spotify.__new__(Spotify)
    sp.calls, sp._token = 0, (lambda: "t")
    it = iter(responses)
    class Session:
        sent = 0
        def request(self, *a, **k):
            Session.sent += 1
            return next(it)
    sp.session = Session()
    return sp, waits, Session


# ---- S-2: "quota exceeded" stops at once, never retried
def test_quota_exceeded_is_not_retried(monkeypatch):
    sp, waits, sess = raw_spotify([HTTP429({"error": {"status": 429, "reason": "QUOTA_EXCEEDED"}})] * 5, monkeypatch)
    with pytest.raises(SpotifyQuotaExceeded):
        sp._req("GET", "/me/tracks")
    assert sess.sent == 1 and waits == []


def test_ordinary_short_rate_limit_is_still_retried(monkeypatch):
    class OK:
        status_code, headers, content = 200, {}, b"{}"
        def json(self): return {"ok": True}
    sp, waits, sess = raw_spotify([HTTP429({"error": {"status": 429}}, "3"), OK()], monkeypatch)
    assert sp._req("GET", "/me/tracks") == {"ok": True} and waits == [4]


def test_quota_exceeded_is_a_rate_limit_so_library_reads_dont_retry(tmp_path, sleeps):
    class QuotaLib(FlakySpotify):
        def saved_page(self, kind, offset): raise SpotifyQuotaExceeded(3600)
    with pytest.raises(SpotifyQuotaExceeded):
        taste(QuotaLib([("t1", ["Whirr"])], {}), tmp_path)
    assert sleeps == []                                       # no 60-second second try either


def test_quota_message_names_the_shared_budget():
    msg = scout_cli.rate_limit_message(3600, quota=True)
    assert "request budget" in msg and "all apps on one developer account" in msg
    assert "request budget" not in scout_cli.rate_limit_message(3600)


# ---- S-1: a failed Spotify search skips one artist; only a run of failures stops, keeping picks
class FailingSearch(FakeSpotify):
    def __init__(self, fail_names=(), fail_after=None, **kw):
        super().__init__(**kw)
        self.fail_names, self.fail_after = set(fail_names), fail_after
    def search_artist_raw(self, name, offset=0):
        if name in self.fail_names or (self.fail_after is not None and self.searches >= self.fail_after):
            self.searches += 1
            raise SpotifyError("GET /search -> 500: Spotify kept failing after 5 tries")
        return super().search_artist_raw(name, offset)


def test_one_failed_search_skips_only_that_artist():
    res = run(FailingSearch(fail_names={"Whirr"}), FakeSource(), FakeMB(), Settings(n_artists=5), {}, TODAY, **QUIET)
    assert "Whirr" not in [p.candidate.name for p in res.picks] and len(res.picks) >= 3
    assert dict(res.skipped)["Whirr"].startswith("Spotify search failed")
    assert res.stopped_early is None


def test_three_failed_searches_in_a_row_stop_early_and_keep_picks():
    res = run(FailingSearch(fail_after=2), FakeSource(), FakeMB(), Settings(n_artists=10), {}, TODAY, **QUIET)
    assert res.picks and "Spotify kept failing (3 searches in a row)" in res.stopped_early
    assert sum(why.startswith("Spotify search failed") for _, why in res.skipped) == 3
    assert not res.spotify_blocked                               # Spotify still works: the playlist can be made


def test_quota_during_search_stops_and_blocks_the_playlist():
    class QuotaSearch(FakeSpotify):
        def search_artist_raw(self, name, offset=0):
            if self.searches >= 2:
                raise SpotifyQuotaExceeded(None)
            return super().search_artist_raw(name, offset)
    res = run(QuotaSearch(), FakeSource(), FakeMB(), Settings(n_artists=10), {}, TODAY, **QUIET)
    assert res.picks and res.spotify_blocked and "request budget" in res.stopped_early


# ---- S-5: unexpected data skips one artist / one seed, not the run
def test_unexpected_data_for_one_artist_skips_it():
    class OddSource(FakeSource):
        def artist_info(self, name):
            if name == "Whirr":
                raise KeyError("nb_fan")
            return super().artist_info(name)
    res = run(FakeSpotify(), OddSource(), FakeMB(), Settings(n_artists=5), {}, TODAY, **QUIET)
    assert "Whirr" not in [p.candidate.name for p in res.picks] and len(res.picks) >= 3
    assert "unexpected data (KeyError" in dict(res.skipped)["Whirr"]


def test_unexpected_data_everywhere_stops_early():
    class Broken(FakeMB):
        def artist(self, name, mbid=None): raise TypeError("'NoneType' object is not iterable")
    res = run(FakeSpotify(), FakeSource(), Broken(), Settings(n_artists=5), {}, TODAY, **QUIET)
    assert res.picks == [] and "returned data Scout couldn't read" in res.stopped_early


def test_bad_related_lists_lose_a_seed_not_the_run():
    class OddRelated(FakeSource):
        def similar_artists(self, name, limit=40):
            if name == "Slowdive":
                raise KeyError("id")
            return [{"name": None, "match": 0.9}, {"match": 0.5}, "junk", {"name": "Ok Band", "match": None}] + \
                   super().similar_artists(name, limit)
    cands = gather_candidates(OddRelated(), [("Slowdive", 1.0), ("Beach House", 1.0)], set(), log=lambda *a: None)
    names = {c.name for c in cands}
    assert "Ok Band" in names and None not in names and all(isinstance(n, str) for n in names)


def test_deezer_search_results_without_ids_are_ignored():
    from music_scout.deezer import Deezer
    class H:
        def get_json(self, url, params=None, **k):
            if "search/artist" in url:
                return {"data": [{"name": "Whirr"}, "junk", {"id": 7, "name": "Whirr"}]}
            return {"data": [{"name": "Nothing"}, {"id": 3}, None, {"id": 4, "name": "Real"}]}
    dz = Deezer(H())
    assert dz._id_for("Whirr") == 7
    assert [a["name"] for a in dz.similar_artists("Whirr")] == ["Nothing", "Real"]


# ---- S-4: items Spotify returns without an id still count
def test_saved_items_without_id_get_a_stable_placeholder():
    sp = make_spotify({"/me/tracks": {"total": 3, "items": [
        {"added_at": "2026-01-01T00:00:00Z", "track": {"id": "t1", "name": "A", "artists": [{"name": "X", "id": "x"}]}},
        {"added_at": "2025-05-05T10:00:00Z", "track": {"id": None, "name": "Gone song", "artists": [{"name": "Y"}]}},
        {"added_at": "2024-02-02T00:00:00Z", "track": None}]}})
    total, rows = sp.saved_page("tracks", 0)
    assert total == len(rows) == 3
    assert rows[1][0] == "noid:2025-05-05T10:00:00Z:Gone song" and rows[1][1] == ["Y"]
    assert sp.saved_page("tracks", 0)[1][1][0] == rows[1][0]      # same key every run


def test_library_with_an_id_less_item_isnt_reread_every_run(tmp_path):
    liked = [(f"t{i}", [f"Artist {i}"]) for i in range(120, 0, -1)]
    liked[60] = ("noid:2025-05-05:Gone song", ["Old Artist"])
    sp = FakeLibrarySpotify(liked, {})
    lib = Library(sp, tmp_path / "l.json", TODAY, **QUIET); lib.saved_track_artists(); lib.save()
    sp.requests = 0
    lib = Library(sp, tmp_path / "l.json", TODAY + dt.timedelta(days=1), **QUIET); lib.saved_track_artists()
    assert sp.requests == 1                                    # one page to see nothing changed, no full re-read


# ---- S-3: above the 20,000 cap, new likes are added without re-reading everything
class BigLibrarySpotify:
    def __init__(self, n): self.ids, self.requests = [f"t{i}" for i in range(n)], 0
    def saved_page(self, kind, offset):
        self.requests += 1
        page = self.ids[offset:offset + 50]
        return len(self.ids), [(i, [f"Artist {i}"]) for i in page]


def test_library_over_the_cap_is_read_incrementally(tmp_path):
    sp = BigLibrarySpotify(MAX_SAVED + 5_000)
    lib = Library(sp, tmp_path / "l.json", TODAY, **QUIET); lib.saved_track_artists(); lib.save()
    assert len(lib.data["tracks"]) == MAX_SAVED
    sp.requests = 0
    lib = Library(sp, tmp_path / "l.json", TODAY + dt.timedelta(days=1), **QUIET); lib.saved_track_artists(); lib.save()
    assert sp.requests == 1                                    # was 400 before the fix
    sp.ids.insert(0, "tnew")
    sp.requests = 0
    lib = Library(sp, tmp_path / "l.json", TODAY + dt.timedelta(days=2), **QUIET)
    names = lib.saved_track_artists(); lib.save()
    assert sp.requests == 1 and "Artist tnew" in names
    assert len(lib.data["tracks"]) == MAX_SAVED and next(iter(lib.data["tracks"])) == "tnew"   # newest kept first


# ================================================================= remaining issues (Dec 10, evening)
from music_scout.pipeline import Result  # noqa: E402
from music_scout.report import md  # noqa: E402
from music_scout.feedback import valid_log  # noqa: E402
from music_scout.util import norm as _norm  # noqa: E402
import os, stat  # noqa: E402,E401
from pathlib import Path  # noqa: E402


def _picks(n=3, tracks=2):
    res = run(FakeSpotify(), FakeSource(), FakeMB(), Settings(n_artists=n, tracks_per_artist=tracks), {}, TODAY, **QUIET)
    assert len(res.picks) == n
    return res


class PlaylistSpotify:
    def __init__(self, create_error=None, add_error_at=None, add_error=None):
        self.create_error, self.add_error_at, self.add_error = create_error, add_error_at, add_error
        self.added = []
    def create_playlist(self, name, description, public=False):
        if self.create_error:
            raise self.create_error
        return {"id": "pl1", "external_urls": {"spotify": "https://open.spotify.com/playlist/pl1"}}
    def add_items(self, pid, uris):
        for i in range(0, len(uris), 2):           # batches of 2 to exercise partial adds
            if self.add_error_at is not None and i >= self.add_error_at:
                e = self.add_error
                e.added = i
                raise e
            self.added += uris[i:i + 2]
        return "snap"


# ---- Bug C: playlist creation and filling
def test_playlist_created_and_filled_normally(tmp_path):
    res, fb = _picks(), FeedbackStore(tmp_path / "log.json")
    url, code = scout_cli.make_playlist(PlaylistSpotify(), fb, res, TODAY, False)
    assert code == 0 and url.endswith("pl1") and len(fb.data["playlists"][0]["tracks"]) == 6
    assert res.notices == []


def test_playlist_creation_refused_records_nothing_and_notes_it(tmp_path):
    res, fb = _picks(), FeedbackStore(tmp_path / "log.json")
    url, code = scout_cli.make_playlist(PlaylistSpotify(create_error=SpotifyError("POST /me/playlists -> 403")), fb, res, TODAY, False)
    assert (url, code) == (None, 2) and fb.data["playlists"] == []
    assert "Spotify wouldn't create the playlist (POST /me/playlists -> 403)" in res.notices[0]
    text = write_report(res, tmp_path / "r.md", TODAY, url, fb).read_text(encoding="utf-8")
    assert "wouldn't create the playlist" in text and "## New artists (3)" in text   # picks kept in the report


def test_tracks_refused_entirely_leaves_empty_playlist_noted(tmp_path):
    res, fb = _picks(), FeedbackStore(tmp_path / "log.json")
    url, code = scout_cli.make_playlist(PlaylistSpotify(add_error_at=0, add_error=SpotifyError("POST items -> 400")), fb, res, TODAY, False)
    assert code == 2 and url.endswith("pl1") and fb.data["playlists"] == []
    assert "The playlist is empty: you can delete it" in res.notices[0]


def test_tracks_partly_added_records_only_complete_picks(tmp_path):
    res, fb = _picks(n=3, tracks=2), FeedbackStore(tmp_path / "log.json")
    url, code = scout_cli.make_playlist(PlaylistSpotify(add_error_at=4, add_error=SpotifyError("POST items -> 500")), fb, res, TODAY, False)
    recorded = {t["artist"] for t in fb.data["playlists"][0]["tracks"]}
    assert code == 2 and recorded == {res.picks[0].candidate.key, res.picks[1].candidate.key}
    assert "has the first 4 of 6 tracks" in res.notices[0]


def test_rate_limit_while_adding_is_handled_too(tmp_path, capsys):
    res, fb = _picks(), FeedbackStore(tmp_path / "log.json")
    _, code = scout_cli.make_playlist(PlaylistSpotify(add_error_at=0, add_error=SpotifyQuotaExceeded(None)), fb, res, TODAY, False)
    assert code == 2 and "request budget used up" in res.notices[0]
    assert "request budget (quota)" in capsys.readouterr().err


# ---- S-6: zero picks explain why, and the report is still written
def test_zero_picks_after_an_early_stop_says_why():
    r = Result(seeds=[]); r.stopped_early = "Spotify kept failing (3 searches in a row) after 0 artists"
    msg, code = scout_cli.explain_no_picks(r)
    assert "No artists this time: Spotify kept failing" in msg and code == 2


def test_zero_picks_because_of_quota_shows_the_quota_message():
    r = Result(seeds=[]); r.stopped_early = "Spotify's request budget for your developer account ran out after 0 artists"
    r.spotify_blocked = True
    msg, code = scout_cli.explain_no_picks(r)
    assert "request budget (quota)" in msg and code == 2


def test_zero_picks_after_filtering_keeps_the_old_hint():
    msg, code = scout_cli.explain_no_picks(Result(seeds=[]))
    assert "Try --include-unverified" in msg and code == 0


def test_zero_pick_report_is_written_with_the_reason(tmp_path):
    class Broken(FakeMB):
        def artist(self, name, mbid=None): raise TypeError("bad data")
    res = run(FakeSpotify(), FakeSource(), Broken(), Settings(n_artists=5), {}, TODAY, **QUIET)
    text = write_report(res, tmp_path / "r.md", TODAY, None).read_text(encoding="utf-8")
    assert "**Stopped early:**" in text and "No new artists this time: see why above." in text


# ---- N-1: unexpected-data skips are called out
def test_unexpected_data_skips_get_a_notice(tmp_path):
    class OddSource(FakeSource):
        def artist_info(self, name):
            if name == "Whirr":
                raise KeyError("nb_fan")
            return super().artist_info(name)
    res = run(FakeSpotify(), OddSource(), FakeMB(), Settings(n_artists=5), {}, TODAY, **QUIET)
    text = write_report(res, tmp_path / "r.md", TODAY, None).read_text(encoding="utf-8")
    assert "1 artist was skipped because a source returned data Scout couldn't read" in text


# ---- S-10: wrong-shaped learning logs fall back to the backup
@pytest.mark.parametrize("bad", ['{"artists": 5}', '{"artists": {}, "playlists": 3}', '{"artists": {"x": 1}}',
                                 '{"artists": {"x": {"recommended": "2026"}}}', '{"artists": {}, "aliases": []}',
                                 '{"artists": {}, "playlists": [{"id": "p", "tracks": [5]}]}', '[]', '"text"'])
def test_wrong_shaped_log_uses_backup_or_stops_safely(tmp_path, bad):
    path = tmp_path / "scout_log.json"
    path.write_text(bad, encoding="utf-8")
    with pytest.raises(LogUnreadable):
        FeedbackStore(path)
    assert path.read_text(encoding="utf-8") == bad                       # never overwritten
    fb = whirr_log(tmp_path.parent / (tmp_path.name + "-ok")); fb.save(); fb.save()
    fb.path.write_text(bad, encoding="utf-8")
    back = FeedbackStore(fb.path)
    assert back.recovered and "whirr" in back.data["artists"]


def test_valid_logs_pass_the_shape_check():
    real = json.loads(Path("/mnt/user-data/uploads/80dd6ed9-scout_log.json").read_text(encoding="utf-8")) \
        if Path("/mnt/user-data/uploads/80dd6ed9-scout_log.json").exists() else None
    assert valid_log({"version": 1, "playlists": [], "artists": {}})
    if real is not None:
        assert valid_log(real)


# ---- S3 / S-7: names can't break the report or fool the ID backfill
@pytest.mark.parametrize("name,expected", [
    ("Line\n### [Act 1](https://open.spotify.com/artist/FAKE)", "Line ### \\[Act 1\\](https://open.spotify.com/artist/FAKE)"),
    ("Evil](https://evil.example) [x", "Evil\\](https://evil.example) \\[x"),
    ("<img src=x onerror=alert(1)>", "\\<img src=x onerror=alert(1)\\>"),
    ("a ### b", "a ### b"), ("Sigur Rós (Live)", "Sigur Rós (Live)"), ("Ke$ha", "Ke$ha"), (None, ""),
])
def test_md_cleans_names(name, expected):
    assert md(name) == expected


def test_hostile_name_cannot_plant_a_spotify_id(tmp_path):
    class EvilSource(FakeSource):
        SIM = {**FakeSource.SIM, "Slowdive": [("Line\n### [Lush](https://open.spotify.com/artist/FAKEID)", 0.99)]
               + FakeSource.SIM["Slowdive"]}
    class EvilMB(FakeMB):
        def artist(self, name, mbid=None):
            return mb(begin="2010", url_types=["bandcamp", "discogs", "wikidata"], release_years=[2012]) if "Line" in name \
                else super().artist(name, mbid)
    class EvilSpotify(FakeSpotify):
        def search_artist_raw(self, name, offset=0):
            if "Line" in name and not offset:
                self.searches += 1
                return [raw_track(t, ("Line ### [Lush]", "evil1")) for t in ("A", "B")]
            return super().search_artist_raw(name, offset)
    res = run(EvilSpotify(), EvilSource(), EvilMB(), Settings(n_artists=10), {}, TODAY, **QUIET)
    reports = tmp_path / "reports"; reports.mkdir()
    write_report(res, reports / f"scout-{TODAY}.md", TODAY, None)
    text = (reports / f"scout-{TODAY}.md").read_text(encoding="utf-8")
    assert "\n### [Lush](https://open.spotify.com/artist/FAKEID)" not in text
    fb = FeedbackStore(tmp_path / "log.json"); fb.artist("lush", "Lush")["recommended"].append(TODAY.isoformat())
    fb.backfill_spotify_ids(reports)
    assert fb.data["artists"]["lush"].get("spotify_id") != "FAKEID"


# ---- S-12: no stray backup temp file
def test_interrupted_backup_copy_leaves_no_temp_file(tmp_path, monkeypatch):
    path = tmp_path / "scout_log.json"
    safeio.write_json(path, {"artists": {}})
    def fail(*a, **k): raise OSError("disk full")
    monkeypatch.setattr(safeio.shutil, "copyfile", lambda src, dst: (Path(dst).write_text("partial"), fail()))
    with pytest.raises(OSError):
        safeio.write_json(path, {"artists": {"a": {}}}, backup=True)
    assert sorted(f.name for f in tmp_path.iterdir()) == ["scout_log.json"]


# ---- S2: owner-only files on macOS/Linux
@pytest.mark.skipif(os.name == "nt", reason="Windows user folders are private already")
def test_files_scout_writes_are_owner_only(tmp_path):
    safeio.write_json(tmp_path / "data" / "scout_log.json", {"artists": {}}, backup=True)
    safeio.write_json(tmp_path / "data" / "scout_log.json", {"artists": {}}, backup=True)
    mode = lambda p: stat.S_IMODE(p.stat().st_mode)
    assert mode(tmp_path / "data") == 0o700
    assert mode(tmp_path / "data" / "scout_log.json") == 0o600 and mode(tmp_path / "data" / "scout_log.json.bak") == 0o600


@pytest.mark.skipif(os.name == "nt", reason="Windows user folders are private already")
def test_existing_secret_files_are_made_owner_only(tmp_path):
    (tmp_path / ".env").write_text("SPOTIFY_CLIENT_SECRET=x"); os.chmod(tmp_path / ".env", 0o644)
    (tmp_path / ".cache").mkdir(); (tmp_path / ".cache" / "spotify_token.json").write_text("{}")
    os.chmod(tmp_path / ".cache" / "spotify_token.json", 0o644)
    scout_cli.protect_private_files(tmp_path)
    assert stat.S_IMODE((tmp_path / ".env").stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / ".cache" / "spotify_token.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / ".cache").stat().st_mode) == 0o700


# ---- R2: rejections remembered per Deezer artist page
def test_rejection_is_kept_per_deezer_artist(tmp_path):
    verdicts = {}
    class Src(FakeSource):
        page = 101
        def similar_artists(self, name, limit=40):
            return [{**s, "source_id": self.page if s["name"] == "Ambient AI Moods" else None}
                    for s in super().similar_artists(name, limit)]
    run(FakeSpotify(), Src(), FakeMB(), Settings(n_artists=3), {}, TODAY, verdicts=verdicts, **QUIET)
    assert "ambientaimoods#101" in verdicts and "ambientaimoods" not in verdicts
    m = PinkMB({})
    other = Src(); other.page = 202                         # a different act that's also called "Ambient AI Moods"
    run(FakeSpotify(), other, m, Settings(n_artists=3), {}, TODAY, verdicts=verdicts, **QUIET)
    assert "Ambient AI Moods" in m.calls                    # checked on its own, not skipped by the other's verdict
    m2 = PinkMB({})
    run(FakeSpotify(), Src(), m2, Settings(n_artists=3), {}, TODAY, verdicts=verdicts, **QUIET)
    assert "Ambient AI Moods" not in m2.calls               # the same page is still remembered


def test_old_name_only_verdicts_still_apply_until_they_expire():
    verdicts = {}
    run(FakeSpotify(), FakeSource(), FakeMB(), Settings(n_artists=3), {}, TODAY, verdicts=verdicts, **QUIET)
    assert "ambientaimoods" in verdicts                     # FakeSource gives no Deezer page id: saved by name, as before
    old = dict(verdicts)
    class Src(FakeSource):
        def similar_artists(self, name, limit=40):
            return [{**s, "source_id": 7} for s in super().similar_artists(name, limit)]
    m = PinkMB({})
    run(FakeSpotify(), Src(), m, Settings(n_artists=3), {}, TODAY, verdicts=dict(old), **QUIET)
    assert "Ambient AI Moods" not in m.calls                # the old name-only entry is still honoured


# ---- S-9: no tiny cutoff moves
def test_cutoff_ignores_moves_under_ten_percent(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    fb.data["learned_max"], fb.data["learned_max_date"] = 810_936, "2026-11-01"
    for i in range(12):
        a = fb.artist(f"a{i}", f"A{i}"); a["recommended"].append("2026-11-20"); a["signals"]["like"] = "2026-11-21"
        a["audience"] = 270_000
    fb.data["playlists"] = [{"id": f"p{i % 3}", "created": "2026-11-20", "tracks": [{"artist": f"a{i}", "uri": f"u{i}"}]}
                            for i in range(12)]
    assert fb.learned_max_audience(TODAY, 1_000_000) == 810_936          # target 810,000: under 10% away
    assert fb.cutoff_info["state"] == "steady"
    for i in range(12):
        fb.data["artists"][f"a{i}"]["audience"] = 200_000              # target 600,000: a real shift
    assert fb.learned_max_audience(TODAY, 1_000_000) == 600_000


# ---- S-11: names that used to merge
@pytest.mark.parametrize("a,b", [("MØ", "M"), ("The The", "The"), ("Łona", "Ona"), ("Røyksopp", "Ryksopp"),
                                 ("Æthelred", "Thelred"), ("Straßenjungs", "Straenjungs")])
def test_distinct_names_stay_distinct(a, b):
    assert _norm(a) != _norm(b)


@pytest.mark.parametrize("a,b", [("The Beatles", "Beatles"), ("Sigur Rós", "sigur ros"), ("Simon & Garfunkel", "Simon and Garfunkel"),
                                 ("B.T.S.", "BTS"), ("MØ", "MO"), ("Røyksopp", "Royksopp"), ("Céu", "ceu")])
def test_spellings_of_one_name_still_match(a, b):
    assert _norm(a) == _norm(b)


def test_existing_logs_are_rekeyed_once(tmp_path):
    path = tmp_path / "log.json"
    fb = FeedbackStore(path)
    fb.artist("m", "MØ")["recommended"].append("2026-12-01")        # stored under the old key
    fb.artist("the", "The The")["recommended"].append("2026-12-01")
    fb.artist("mo", "Mo")["recommended"].append("2026-12-01")       # different artist, already at "mo"? keep both
    fb.data["playlists"] = [{"id": "p", "created": "2026-12-01", "tracks": [{"artist": "m", "uri": "u1"}, {"artist": "the", "uri": "u2"}]}]
    fb.data["aliases"] = {"themø": {"id": "x", "name": "The MØ"}}
    fb.data["version"] = 3
    fb.save()
    fb = FeedbackStore(path)
    arts = fb.data["artists"]
    assert "thethe" in arts and "the" not in arts
    assert arts["mo"]["name"] == "Mo" and arts["m"]["name"] == "MØ"   # "mo" was taken: MØ is left alone, not merged
    assert [t["artist"] for t in fb.data["playlists"][0]["tracks"]] == ["m", "thethe"]
    assert fb.data["version"] == 4 and fb.rekey_names() == {}


# ---- S-8, R3 fix 3, N-3, S4
def test_big_playlists_are_read_in_full():
    import inspect
    assert inspect.signature(Spotify.playlist_item_credits).parameters["max_items"].default == 20_000


def test_full_reads_are_paced(tmp_path, monkeypatch):
    import music_scout.library as library_mod
    waits = []
    monkeypatch.setattr(library_mod, "PAGE_PAUSE", 0.2)
    monkeypatch.setattr(library_mod.time, "sleep", waits.append)
    sp = BigLibrarySpotify(500)
    Library(sp, tmp_path / "l.json", TODAY, **QUIET).saved_track_artists()
    assert library_mod.WORKERS == 2 and len(waits) == 9 and set(waits) == {0.2}   # every page after the first


def test_full_reread_says_why(tmp_path):
    msgs = []
    sp = FakeLibrarySpotify([(f"t{i}", [f"A{i}"]) for i in range(60)], {})
    lib = Library(sp, tmp_path / "l.json", TODAY, **QUIET); lib.saved_track_artists(); lib.save()
    sp.liked = sp.liked[:30] + sp.liked[31:]                               # one removed: counts no longer match
    Library(sp, tmp_path / "l.json", TODAY + dt.timedelta(days=1), log=msgs.append).saved_track_artists()
    assert any("re-reading all tracks: the saved copy no longer matches Spotify's count" in m for m in msgs)


def test_public_permission_only_requested_with_public():
    from music_scout.auth import TokenStore
    from music_scout.spotify import SCOPES, PUBLIC_SCOPE
    from music_scout.vault import MemoryVault
    assert PUBLIC_SCOPE not in SCOPES
    sp = Spotify("id", "http://127.0.0.1:8888/callback", TokenStore(MemoryVault(), "id"))
    assert PUBLIC_SCOPE not in sp.auth.scope
    sp = Spotify("id", "http://127.0.0.1:8888/callback", TokenStore(MemoryVault(), "id"), public=True)
    assert PUBLIC_SCOPE in sp.auth.scope


def test_existing_sign_in_still_works_without_public():
    """A sign-in made with --public includes the public permission. Asking for less is a subset,
    so spotipy keeps using the saved sign-in: no extra login."""
    from music_scout.auth import TokenStore
    from music_scout.spotify import SCOPES, PUBLIC_SCOPE
    from music_scout.vault import MemoryVault
    sp = Spotify("id", "http://127.0.0.1:8888/callback", TokenStore(MemoryVault(), "id"))
    assert sp.auth._is_scope_subset(sp.auth.scope, SCOPES + " " + PUBLIC_SCOPE)


def test_a_wrong_shaped_log_never_replaces_the_good_backup(tmp_path):
    fb = whirr_log(tmp_path); fb.save(); fb.save()                       # good log + good backup
    good_backup = safeio.backup_path(fb.path).read_text(encoding="utf-8")
    fb.path.write_text('{"artists": 5}', encoding="utf-8")              # a hand edit gone wrong
    back = FeedbackStore(fb.path)
    assert back.recovered
    back.save()                                                          # must not copy the broken file into .bak
    assert safeio.backup_path(fb.path).read_text(encoding="utf-8") == good_backup
    assert "whirr" in FeedbackStore(fb.path).data["artists"]


# ================================================================= same song twice (Level Select)
from music_scout.tracks import SongMemory

TRASH, PIZZA, OTHER = "trashiii-id", "pizza-id", "other-id"


def test_song_memory_matches_title_and_shared_artist():
    m = SongMemory()
    m.add("spotify:track:t1", "Level Select", [TRASH, PIZZA])
    assert m.has("spotify:track:p1", "Level Select", [PIZZA, TRASH])                  # re-release, other track id
    assert m.has("spotify:track:p2", "Level Select (feat. Trashiii)", [PIZZA, TRASH])  # tags ignored
    assert m.has("spotify:track:p3", "Level Select - Remastered 2024", [PIZZA])
    assert m.has("spotify:track:p4", "LEVEL SELECT", [TRASH])
    assert not m.has("spotify:track:p5", "Level Select", [OTHER])                       # same title, no shared artist
    assert not m.has("spotify:track:p6", "Level Select Part 2", [PIZZA])                # a different song
    assert m.has("spotify:track:t1")                                                    # the exact track
    assert "spotify:track:t1" in m and "spotify:track:p1" not in m


def test_song_memory_matches_recording_code_without_shared_artist():
    m = SongMemory()
    m.add("u1", "Intro", [TRASH], isrc="usabc2400001")
    assert m.has("u2", "Something Else", [OTHER], isrc="USABC2400001")
    assert not m.has("u3", "Intro", [OTHER])                                            # two unrelated "Intro"s


def test_song_memory_ignores_bad_values():
    m = SongMemory()
    m.add("u1", None, [None, 5], isrc=7)
    m.add(None, 12, "abc")
    assert not m.has("u2", "x", [None]) and not m.has("u2", None, [], None) and m.has("u1")


def _pizza_raw():
    return [raw_track("Level Select", ("Pizza Hotline", PIZZA), ("Trashiii", TRASH), uri="spotify:track:3ophx"),
            raw_track("DUALSHOCK", ("Pizza Hotline", PIZZA), uri="spotify:track:dual"),
            raw_track("Hyper Room", ("Pizza Hotline", PIZZA), uri="spotify:track:hyper")]


def test_used_song_is_skipped_and_next_best_taken():
    m = SongMemory()
    m.add("spotify:track:05AGJ", "Level Select", [TRASH, PIZZA])
    top = [{"title": "Level Select", "rank": 900}, {"title": "DUALSHOCK", "rank": 500}, {"title": "Hyper Room", "rank": 100}]
    r = choose_tracks(_pizza_raw(), "Pizza Hotline", 2, top, PIZZA, exclude=m)
    assert [t["name"] for t in r["tracks"]] == ["DUALSHOCK", "Hyper Room"]
    # Without the memory, Level Select would have been first
    assert choose_tracks(_pizza_raw(), "Pizza Hotline", 2, top, PIZZA)["tracks"][0]["name"] == "Level Select"


def test_plain_uri_set_still_works_as_exclude():
    r = choose_tracks(_pizza_raw(), "Pizza Hotline", 3, (), PIZZA, exclude={"spotify:track:dual"})
    assert "DUALSHOCK" not in [t["name"] for t in r["tracks"]]


def test_tracks_carry_artist_ids_and_recording_code():
    raw = _pizza_raw()
    raw[1]["isrc"] = "QZ1234"
    r = choose_tracks(raw, "Pizza Hotline", 3, (), PIZZA)
    by = {t["name"]: t for t in r["tracks"]}
    assert by["Level Select"]["artist_ids"] == [PIZZA, TRASH] and by["DUALSHOCK"]["isrc"] == "QZ1234"


def test_every_song_already_used_gives_a_clear_reason():
    m = SongMemory()
    for t in _pizza_raw():
        m.add(t["uri"], t["name"], [PIZZA])
    r = choose_tracks(_pizza_raw(), "Pizza Hotline", 2, (), PIZZA, exclude=m)
    assert r["tracks"] == [] and r["all_used"]
    tracks, url, note = link_spotify(Candidate("Pizza Hotline", "pizzahotline"), LinkSpotify(_pizza_raw()), LinkDeezer(),
                                     {"spotify_ids": [PIZZA]}, None, 2, m)
    assert tracks is None and url.endswith(PIZZA) and "already in a Scout playlist" in note


def test_raw_track_keeps_the_recording_code():
    t = Spotify._raw_track({"uri": "u", "name": "n", "artists": [], "external_ids": {"isrc": "GBAYE0601498"}})
    assert t["isrc"] == "GBAYE0601498"
    assert "isrc" not in Spotify._raw_track({"uri": "u", "name": "n", "artists": [], "external_ids": {"isrc": None}})


class CollabSpotify(FakeSpotify):
    """Trashiii and Pizza Hotline share 'Level Select', released by each under a different track id."""
    def search_artist_raw(self, name, offset=0):
        if offset or name not in ("Whirr", "Hatchie"):
            return super().search_artist_raw(name, offset)
        self.searches += 1
        me = (name, norm(name))
        other = ("Hatchie", "hatchie") if name == "Whirr" else ("Whirr", "whirr")
        return [raw_track("Level Select", me, other, uri=f"spotify:track:ls-{norm(name)}"),
                raw_track("Own Song", me, uri=f"spotify:track:own-{norm(name)}"),
                raw_track("Second Song", me, uri=f"spotify:track:sec-{norm(name)}")]


class CollabMB(FakeMB):
    def artist(self, name, mbid=None):
        r = super().artist(name, mbid)
        if r is not None and name in ("Whirr", "Hatchie"):
            r["spotify_ids"] = [norm(name)]
        return r


def _names(res, who):
    return [t["name"] for p in res.picks if p.candidate.name == who for t in p.tracks]


def test_same_song_not_picked_twice_in_one_playlist():
    # Settings ask for the five artists this world has, so nothing is filled (see test_fill_*).
    res = run(CollabSpotify(), FakeSource(), CollabMB(), Settings(n_artists=5), {}, TODAY, **QUIET)
    titles = [split_title(t["name"])[0] for p in res.picks for t in p.tracks]
    assert titles.count("levelselect") == 1
    assert len(_names(res, "Whirr")) == 2 and len(_names(res, "Hatchie")) == 2   # the other got its next-best song


def test_same_song_from_an_earlier_playlist_is_not_picked_again(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    fb.record_playlist("old", "s", TODAY - dt.timedelta(days=7), [
        ("someone", "Someone", 1, [{"uri": "spotify:track:ls-original", "name": "Level Select",
                                    "artist_ids": ["someone", "whirr"]}])])
    res = run(CollabSpotify(), FakeSource(), CollabMB(), Settings(n_artists=5), {}, TODAY, feedback=fb, **QUIET)
    # Both new copies credit Whirr, who is on the old one: neither is picked, both artists get other songs
    titles = [split_title(t["name"])[0] for p in res.picks for t in p.tracks]
    assert titles.count("levelselect") == 0
    assert _names(res, "Whirr") == ["Own Song", "Second Song"] and len(_names(res, "Hatchie")) == 2


def test_same_title_by_unrelated_artists_is_still_allowed(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    fb.record_playlist("old", "s", TODAY - dt.timedelta(days=7), [
        ("someone", "Someone", 1, [{"uri": "spotify:track:ls-original", "name": "Level Select",
                                    "artist_ids": ["someone"]}])])
    res = run(CollabSpotify(), FakeSource(), CollabMB(), Settings(n_artists=5), {}, TODAY, feedback=fb, **QUIET)
    titles = [split_title(t["name"])[0] for p in res.picks for t in p.tracks]
    assert titles.count("levelselect") == 1


def test_track_details_are_recorded_and_survive_a_reload(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    fb.record_playlist("p1", "s", TODAY, [("pizzahotline", "Pizza Hotline", 1,
                                           [{"uri": "spotify:track:3ophx", "name": "Level Select", "url": None,
                                             "role": "own", "artist_ids": [PIZZA, TRASH], "isrc": "QZ1"}], PIZZA),
                                          ("old", "Old", 1, ["spotify:track:plain"])])
    fb.save()
    back = FeedbackStore(fb.path)
    assert not back.recovered
    t = back.data["playlists"][0]["tracks"]
    assert t[0] == {"uri": "spotify:track:3ophx", "artist": "pizzahotline", "name": "Level Select",
                    "artist_ids": [PIZZA, TRASH], "isrc": "QZ1"}
    assert t[1] == {"uri": "spotify:track:plain", "artist": "old"}
    assert back.song_memory().has("spotify:track:05AGJ", "Level Select", [TRASH])


def test_track_details_with_wrong_types_make_the_log_unreadable(tmp_path):
    from music_scout.feedback import valid_log
    fb = FeedbackStore(tmp_path / "log.json")
    fb.record_playlist("p1", "s", TODAY, [("a", "A", 1, [{"uri": "u", "name": "N", "artist_ids": ["x"]}])])
    assert valid_log(fb.data)
    for field, bad in (("name", 5), ("artist_ids", "x"), ("artist_ids", [1]), ("isrc", 3)):
        broken = json_copy(fb.data)
        broken["playlists"][0]["tracks"][0][field] = bad
        assert not valid_log(broken), field


def json_copy(d):
    import json
    return json.loads(json.dumps(d))


def test_song_memory_uses_the_picks_artist_id_for_older_tracks(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    fb.record_playlist("p1", "s", TODAY, [("trashiii", "Trashiii", 1, ["spotify:track:05AGJ"], TRASH)])
    fb.data["playlists"][0]["tracks"][0]["name"] = "Level Select"      # title filled in from a report
    assert fb.song_memory().has("spotify:track:other", "Level Select", [PIZZA, TRASH])
    assert not fb.song_memory().has("spotify:track:other", "Level Select", [PIZZA])


def test_backfill_track_details_from_cached_searches(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    fb.record_playlist("p1", "s", TODAY, [("trashiii", "Trashiii", 1, ["spotify:track:05AGJ", "spotify:track:nope"])])
    searches = {"v2|artist|trashiii|0": {"date": "2026-12-10", "value": [
        {"uri": "spotify:track:05AGJ", "name": "Level Select", "isrc": "QZ9",
         "artists": [{"id": TRASH, "name": "Trashiii"}, {"id": PIZZA, "name": "Pizza Hotline"}]}]},
        "broken": "x", "v2|isrc|X": {"date": "2026-12-10", "value": None}}
    assert fb.backfill_track_details(None, searches) == 1
    t = fb.data["playlists"][0]["tracks"]
    assert t[0]["name"] == "Level Select" and t[0]["artist_ids"] == [TRASH, PIZZA] and t[0]["isrc"] == "QZ9"
    assert "name" not in t[1]
    assert fb.backfill_track_details(None, searches) == 0                 # nothing left to fill
    from music_scout.feedback import valid_log
    assert valid_log(fb.data)


def test_backfill_track_details_from_real_reports_only(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "scout-2026-12-10.md").write_text(
        "### [Trashiii](https://open.spotify.com/artist/trashiii-id)\n"
        "- Tracks: [Level Select](https://open.spotify.com/track/05AGJ); [Odd \\[Name\\]](https://open.spotify.com/track/odd)\n",
        encoding="utf-8")
    (reports / "scout-2026-12-10-preview.md").write_text(
        "- Tracks: [Preview Only](https://open.spotify.com/track/prev)\n", encoding="utf-8")
    fb = FeedbackStore(tmp_path / "log.json")
    fb.record_playlist("p1", "s", TODAY, [("trashiii", "Trashiii", 1,
                                           ["spotify:track:05AGJ", "spotify:track:odd", "spotify:track:prev"], TRASH)])
    assert fb.backfill_track_details(reports, None) == 2
    t = fb.data["playlists"][0]["tracks"]
    assert t[0]["name"] == "Level Select" and t[1]["name"] == "Odd [Name]" and "name" not in t[2]
    assert fb.song_memory().has("spotify:track:3ophx", "Level Select", [PIZZA, TRASH])


def test_make_playlist_records_track_titles(tmp_path):
    res, fb = _picks(), FeedbackStore(tmp_path / "log.json")
    scout_cli.make_playlist(PlaylistSpotify(), fb, res, TODAY, False)
    tracks = fb.data["playlists"][0]["tracks"]
    assert all(t.get("name") and t.get("artist_ids") for t in tracks)
    assert set(tracks[0]) <= {"uri", "artist", "name", "artist_ids", "isrc"}     # no url/role clutter
    fb.save()
    assert not FeedbackStore(fb.path).recovered


# ================================================================= unreadable answers (MusicBrainz, Deezer)
from music_scout.musicbrainz import MusicBrainz


class Answers:
    """A fake web: answers per URL fragment, counting requests."""
    def __init__(self, monkeypatch, routes):
        self.routes, self.calls = routes, []
        outer = self
        class R:
            status_code, headers = 200, {}
            def __init__(self, d): self.d = d
            def json(self): return self.d
        def get(url, params=None, timeout=None):
            outer.calls.append(url)
            for frag, value in outer.routes.items():
                if frag in url + ("?q" if params and (params.get("query") or params.get("q")) else ""):
                    return R(value() if callable(value) else value)
            raise AssertionError(url)
        fake_session(monkeypatch, get)


MB_GOOD = {"id": "m1", "name": "Act", "type": None, "country": None, "life-span": {"begin": None, "ended": False},
           "relations": [{"type": "bandcamp", "target-type": "url", "direction": "forward",
                          "url": {"id": "u", "resource": "https://act.bandcamp.com/"}},
                         {"type": "free streaming", "target-type": "url",
                          "url": {"id": "u2", "resource": "https://open.spotify.com/artist/sp1"}}],
           "release-groups": [{"first-release-date": "2015-03-01"}, {"first-release-date": ""}]}
MB_SEARCH = {"artists": [{"id": "m1", "name": "Act", "score": 100}, {"id": "m2", "name": "Act Two", "score": 60}]}


def mb_client(tmp_path, monkeypatch, search=MB_SEARCH, lookup=MB_GOOD):
    web = Answers(monkeypatch, {"artist/?q": search, "artist/m1": lookup})
    return MusicBrainz(CachedClient(tmp_path)), web


def test_normal_musicbrainz_answer_with_nulls_and_empties_is_read_fine_and_cached(tmp_path, monkeypatch):
    mb_client_, web = mb_client(tmp_path, monkeypatch)
    s = mb_client_.artist("Act")
    assert s["unreadable"] == [] and s["spotify_ids"] == ["sp1"] and s["url_types"] == ["bandcamp", "free streaming"]
    assert s["release_years"] == [2015] and s["begin"] is None
    mb_client_.artist("Act")
    assert len(web.calls) == 2                                    # second time from the cache


def test_search_score_sent_as_text_is_accepted(tmp_path, monkeypatch):
    # MusicBrainz's own documentation shows "score": "100"
    m, _ = mb_client(tmp_path, monkeypatch, search={"artists": [{"id": "m1", "name": "Act", "score": "100"}]})
    assert m.artist("Act")["id"] == "m1"


def test_unreadable_parts_are_left_out_noted_and_not_cached(tmp_path, monkeypatch):
    bad = {**MB_GOOD, "relations": "oops", "life-span": ["x"], "release-groups": [{"first-release-date": 2015}, "x"]}
    m, web = mb_client(tmp_path, monkeypatch, lookup=bad)
    s = m.artist("Act")
    assert s["unreadable"] == ["links", "releases", "start date"]
    assert s["spotify_ids"] == [] and s["release_years"] == [] and s["id"] == "m1"
    m.artist("Act")
    assert web.calls.count("https://musicbrainz.org/ws/2/artist/m1") == 2        # asked again, not cached


def test_one_bad_link_spoils_only_that_link(tmp_path, monkeypatch):
    bad = {**MB_GOOD, "relations": MB_GOOD["relations"] + ["x", {"target-type": "url", "url": {"resource": 5}}]}
    m, _ = mb_client(tmp_path, monkeypatch, lookup=bad)
    s = m.artist("Act")
    assert s["unreadable"] == ["links"] and s["spotify_ids"] == ["sp1"]


@pytest.mark.parametrize("whole", [["x"], "text", 5, {"name": "Act"}, {"id": "m1", "name": 7}])
def test_wholly_unreadable_answer_counts_as_unavailable_and_is_not_cached(tmp_path, monkeypatch, whole):
    m, web = mb_client(tmp_path, monkeypatch, lookup=whole)
    with pytest.raises(ServiceUnavailable, match="sent an unreadable answer") as e:
        m.artist("Act")
    assert e.value.unreadable
    assert not [f for f in tmp_path.glob("*.json") if "m1" in f.read_text() and "relations" not in f.read_text()
                and "artists" not in f.read_text()]
    with pytest.raises(ServiceUnavailable):
        m.artist("Act")
    assert web.calls.count("https://musicbrainz.org/ws/2/artist/m1") == 2


@pytest.mark.parametrize("search", [["x"], "x", {"artists": "x"}])
def test_unreadable_search_counts_as_unavailable(tmp_path, monkeypatch, search):
    m, _ = mb_client(tmp_path, monkeypatch, search=search)
    with pytest.raises(ServiceUnavailable):
        m.artist("Act")


def test_damaged_search_entry_only_matters_when_no_clean_match(tmp_path, monkeypatch):
    # The match itself is fine; a damaged other entry doesn't block it (but the search isn't cached)
    m, web = mb_client(tmp_path, monkeypatch, search={"artists": [{"id": "m1", "name": "Act", "score": 100}, "junk"]})
    assert m.artist("Act")["id"] == "m1"
    m.artist("Act")
    assert web.calls.count("https://musicbrainz.org/ws/2/artist/") == 2
    # The would-be match lost its score: don't conclude "not on MusicBrainz", say it couldn't be read
    m2, _ = mb_client(tmp_path / "b", monkeypatch, search={"artists": [{"id": "m1", "name": "Act", "score": None}]})
    with pytest.raises(ServiceUnavailable, match="unreadable answer to its search"):
        m2.artist("Act")
    # A clean "no such artist" is still a plain no
    m3, _ = mb_client(tmp_path / "c", monkeypatch, search={"artists": [{"id": "m9", "name": "Other", "score": 100}]})
    assert m3.artist("Act") is None


def test_bad_answer_already_in_the_cache_is_fetched_again(tmp_path, monkeypatch):
    import hashlib, json as _json
    url, params = "https://musicbrainz.org/ws/2/artist/m1", {"inc": "url-rels+release-groups", "fmt": "json"}
    key = hashlib.sha256((url + _json.dumps(params, sort_keys=True)).encode()).hexdigest()
    (tmp_path / f"{key}.json").write_text(_json.dumps({**MB_GOOD, "relations": None, "release-groups": 3}))
    m, web = mb_client(tmp_path, monkeypatch)
    assert m.artist("Act", mbid="m1")["unreadable"] == []
    assert web.calls == [url]                                       # refetched once, now cached
    m.artist("Act", mbid="m1")
    assert web.calls == [url]


def test_summarize_never_crashes_on_wrong_types():
    for a in ({}, {"relations": None}, {"relations": [None, 1, "x", {"url": "x", "target-type": "url"}]},
              {"release-groups": {"a": 1}}, {"life-span": 5, "type": 3, "country": []}, {"id": 1, "name": []}):
        s = summarize(a)
        assert isinstance(s["unreadable"], list) and (s["id"] is None or isinstance(s["id"], str))


# ---- Deezer
def dz_client(tmp_path, monkeypatch, **over):
    routes = {"search/artist": {"data": [{"id": 1, "name": "Act"}]},
              "artist/1/top": {"data": [{"id": 9, "title": "Song", "rank": 500, "isrc": "QZ1",
                                         "contributors": [{"id": 1, "role": "Main"}]}]},
              "artist/1/albums": {"data": [{"release_date": "2015-02-01"}, {"release_date": "2019-02"}]},
              "artist/1/related": {"data": [{"id": 2, "name": "Other"}]},
              "artist/1": {"id": 1, "name": "Act", "nb_fan": 1200},
              "track/9": {"id": 9, "isrc": "QZ1"}}
    routes.update(over)
    web = Answers(monkeypatch, dict(sorted(routes.items(), key=lambda kv: -len(kv[0]))))
    return Deezer(CachedClient(tmp_path)), web


def test_normal_deezer_answers_read_fine_and_cached(tmp_path, monkeypatch):
    dz, web = dz_client(tmp_path, monkeypatch)
    assert dz.artist_info("Act")["listeners"] == 1200
    assert dz.top_tracks_detail("Act")[0]["title"] == "Song" and len(dz.release_dates("Act")) == 2
    assert dz.unreadable_parts("Act") == []
    n = len(web.calls)
    dz2 = Deezer(CachedClient(tmp_path))
    dz2.artist_info("Act"); dz2.top_tracks_detail("Act"); dz2.release_dates("Act")
    assert len(web.calls) == n


def test_deezer_unreadable_entries_are_skipped_flagged_and_not_cached(tmp_path, monkeypatch):
    dz, web = dz_client(tmp_path, monkeypatch,
                        **{"artist/1/top": {"data": [{"title": 5}, "x", {"title": "Good", "rank": 3}]},
                           "artist/1/albums": {"data": [{"release_date": 2015}, {"release_date": "2016-01-01"}]},
                           "artist/1": {"id": 1, "name": "Act", "nb_fan": "lots"}})
    assert [t["title"] for t in dz.top_tracks_detail("Act")] == ["Good"]
    assert [d.year for d in dz.release_dates("Act")] == [2016]
    assert dz.artist_info("Act")["listeners"] is None
    assert dz.unreadable_parts("Act") == ["top tracks", "release dates", "fan count"]
    before = len(web.calls)
    dz2 = Deezer(CachedClient(tmp_path))
    dz2.top_tracks_detail("Act"); dz2.release_dates("Act"); dz2.artist_info("Act")
    assert len(web.calls) - before == 3                          # all three asked again (search was cached)


def test_deezer_list_that_isnt_a_list_and_wholly_wrong_answers(tmp_path, monkeypatch):
    dz, _ = dz_client(tmp_path, monkeypatch, **{"artist/1/albums": {"data": "x"}})
    assert dz.release_dates("Act") == [] and dz.unreadable_parts("Act") == ["release dates"]
    dz, _ = dz_client(tmp_path / "b", monkeypatch, **{"artist/1/top": ["x"]})
    with pytest.raises(ServiceUnavailable, match="sent an unreadable answer"):
        dz.top_tracks_detail("Act")
    dz, _ = dz_client(tmp_path / "c", monkeypatch, **{"search/artist": {"data": [{"id": 1, "name": 5}, 7, {"id": 1, "name": "Act"}]}})
    assert dz.artist_info("Act")["listeners"] == 1200
    dz, _ = dz_client(tmp_path / "d", monkeypatch, **{"track/9": {"isrc": 5}})
    assert dz.track_isrc(9) is None


def test_deezer_errors_are_still_plain_nothing(tmp_path, monkeypatch):
    dz, _ = dz_client(tmp_path, monkeypatch, **{"artist/1/albums": {"error": {"code": 800, "message": "no data"}}})
    assert dz.release_dates("Act") == [] and dz.unreadable_parts("Act") == []


# ---- in a run
class PartlyUnreadableMB(FakeMB):
    def artist(self, name, mbid=None):
        r = super().artist(name, mbid)
        if r is not None and name == "Ambient AI Moods":
            r = {**r, "unreadable": ["links"]}
        if name == "Ambient AI Moods":
            r = mb(begin=None, url_types=[], release_years=[]) | {"unreadable": ["links"]}
        return r


def test_partly_unreadable_answer_is_noted_and_rejection_not_remembered():
    verdicts = {}
    res = run(FakeSpotify(), FakeSource(), PartlyUnreadableMB(), Settings(n_artists=10), {}, TODAY,
              verdicts=verdicts, **QUIET)
    dropped = {c.name: v for c, v in res.dropped}
    assert "(MusicBrainz: links unreadable)" in dropped["Ambient AI Moods"].reasons
    assert "ambientaimoods" not in verdicts                           # checked again next run
    assert not any("unexpected data" in why for _, why in res.skipped)


class UnreadableMB(FakeMB):
    def __init__(self, names): self.names = names
    def artist(self, name, mbid=None):
        if name in self.names or "*" in self.names:
            raise ServiceUnavailable("https://musicbrainz.org/ws/2/artist/m", "unreadable answer")
        return super().artist(name, mbid)


def test_wholly_unreadable_answer_skips_like_an_outage_with_honest_wording():
    res = run(FakeSpotify(), FakeSource(), UnreadableMB({"Whirr"}), Settings(n_artists=10), {}, TODAY, **QUIET)
    assert dict(res.skipped)["Whirr"] == "couldn't be checked (musicbrainz.org sent an unreadable answer)"
    assert res.picks and not res.stopped_early
    many = FakeSource()
    many.SIM = {"Slowdive": [(f"Band {i}", 1 - i / 100) for i in range(20)]}
    res = run(FakeSpotify(), many, UnreadableMB({"*"}), Settings(n_artists=10), {}, TODAY, **QUIET)
    assert "kept sending answers Scout couldn't read" in res.stopped_early and "report it" in res.stopped_early


def test_deezer_unreadable_parts_reach_the_evidence_notes():
    class Src(FakeSource):
        def unreadable_parts(self, name):
            return ["release dates"] if name == "Whirr" else []
    res = run(FakeSpotify(), Src(), FakeMB(), Settings(n_artists=10), {}, TODAY, **QUIET)
    whirr = next(p for p in res.picks if p.candidate.name == "Whirr")
    assert "(Deezer: release dates unreadable)" in whirr.vetting.reasons


# ---- a playlist whose picks were logged but which itself wasn't (Dec 7 in the real log) ----------------------

def _report(day_line_pl: str | None, picks) -> str:
    out = "# Music Scout: December 07, 2026\n\n"
    if day_line_pl:
        out += f"Playlist: https://open.spotify.com/playlist/{day_line_pl}\n\n## New artists ({len(picks)})\n\n"
    for name, aid, tracks in picks:
        out += f"### [{name}](https://open.spotify.com/artist/{aid})\n- Because you like: X\n"
        out += "- Tracks: " + "; ".join(f"[{t}](https://open.spotify.com/track/{tid})" for t, tid in tracks) + "\n\n"
    return out


def test_a_missing_playlist_is_put_back_from_its_report(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    for key, name, day in (("leomiddea", "Leo Middea", "2026-12-07"), ("ceu", "Céu", "2026-12-07"),
                           ("wado", "Wado", "2026-12-08")):
        fb.artist(key, name)["recommended"].append(day)
    fb.record_playlist("PL8", "s8", dt.date(2026, 12, 8), [("wado", "Wado", 100, ["spotify:track:w1"])])
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "scout-2026-12-07.md").write_text(_report("PL7", [
        ("Leo Middea", "a1", [("Carnaval", "t1"), ("Borboleta \\[Efeito\\]", "t2")]),
        ("Céu", "a2", [("Malemolencia", "t3")]),
        ("Someone Else", "a3", [("Not logged", "t9")])]), encoding="utf-8")       # not recommended that day: skipped
    (reports / "scout-2026-12-08.md").write_text(_report("PL8", [("Wado", "a4", [("x", "w1")])]), encoding="utf-8")
    (reports / "scout-2026-12-09-preview.md").write_text(_report("PLP", [("Wado", "a4", [("x", "w2")])]),
                                                       encoding="utf-8")         # previews make no playlist
    (reports / "scout-2026-12-10.md").write_text(_report(None, [("Wado", "a4", [("x", "w3")])]),
                                                 encoding="utf-8")               # a run stopped before its playlist
    assert fb.adopt_missing_playlists(reports) == [dt.date(2026, 12, 7)]
    assert [p["id"] for p in fb.data["playlists"]] == ["PL7", "PL8"]           # in date order
    pl7 = fb.data["playlists"][0]
    assert pl7["created"] == "2026-12-07" and pl7["snapshot"] is None and pl7["from_report"]
    assert [(t["uri"], t["artist"], t["name"]) for t in pl7["tracks"]] == [
        ("spotify:track:t1", "leomiddea", "Carnaval"), ("spotify:track:t2", "leomiddea", "Borboleta [Efeito]"),
        ("spotify:track:t3", "ceu", "Malemolencia")]
    assert fb.data["artists"]["leomiddea"]["recommended"] == ["2026-12-07"]    # not counted a second time
    assert fb.adopt_missing_playlists(reports) == []                          # once only
    fb.save()
    again = FeedbackStore(tmp_path / "log.json")                              # the log still loads as valid
    assert again.recovered is None and len(again.data["playlists"]) == 2
    # the next run checks it like any other: a removed track is noticed
    assert again.observe_playlist("PL7", "new-snap", ["spotify:track:t1", "spotify:track:t3"], dt.date(2026, 12, 15)) == 1
    assert again.data["artists"]["leomiddea"]["removed"]


def test_unrelated_reports_add_nothing(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "scout-2026-12-07.md").write_text(_report("PL7", [("Nobody", "a1", [("t", "t1")])]), encoding="utf-8")
    assert fb.adopt_missing_playlists(reports) == [] and fb.data["playlists"] == []
    assert fb.adopt_missing_playlists(None) == [] and fb.adopt_missing_playlists(tmp_path / "missing") == []
