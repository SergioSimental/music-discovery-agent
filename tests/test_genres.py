"""Which genres an artist gets, looking them up, and asking for more or less of one (data/genres.txt)."""
import datetime as dt
from types import SimpleNamespace

import pytest

from music_scout import genres, safeio
from music_scout.deezer import Deezer
from music_scout.http import ServiceUnavailable
from music_scout.musicbrainz import MusicBrainz
from music_scout.pipeline import MORE_PER_GENRE, Settings, run
from music_scout.report import write_report
from music_scout.sources import Discogs
from music_scout.util import norm
from test_scout import QUIET, FakeMB, FakeSource, FakeSpotify

DAY = dt.date(2026, 12, 24)


def facts(deezer=(), words=(), releases=(), country=None, tries=0, date=DAY):
    return {"name": "X", "date": date.isoformat(), "deezer": [list(x) for x in deezer], "country": country,
            "genres": [list(x) for x in words], "releases": [list(x) for x in releases], "tries": tries}


@pytest.mark.parametrize("want, f", [
    (["Drum and bass", "Jungle"], facts([(106, 12)], [("electronic", 9), ("drum and bass", 4), ("jungle", 2)])),
    (["Cumbia", "Digital cumbia"], facts([(106, 3)], [("latin", 5), ("cumbia", 3)], [("electronic", 2), ("digital cumbia", 1)])),
    (["MPB", "UK garage", "IDM", "Contemporary R&B"], facts(words=[("mpb", 9), ("uk garage", 7), ("idm", 5),
                                                                  ("contemporary r&b", 4), ("soul", 1)])),       # four at most
    (["Jazz"], facts([(129, 5), (75, 1)])),                          # a Deezer label that is a genre of its own
    (["Punta"], facts([(129, 5)], [("punta", 1)])),                   # MusicBrainz knows better
])
def test_an_artist_keeps_the_names_people_use(want, f):
    assert genres.of(f) == (want, None)


@pytest.mark.parametrize("want, f", [
    ("Electronic", facts([(106, 9), (129, 2)])), ("Brazilian", facts([(75, 4)], [("latin", 2)])),
    ("Latin", facts(words=[("latin", 2)])), ("Alternative", facts([(85, 3), (152, 2)])),
    ("Electronic", facts([(106, 9)], [("black metal", 4), ("metal", 2)])),       # a metal band with the same name
    (None, facts()), (None, facts([(95, 3)])),
])
def test_without_a_genre_only_the_broad_label_is_given(want, f):
    assert genres.of(f) == ([], want)


# ---- the lookups ------------------------------------------------------------------------------------------------

class Answers:
    """Stands in for the web: {part of the address: answer}; an exception is raised."""

    def __init__(self, **by):
        self.by, self.asked = by, []

    def get_json(self, url, params=None, **kw):
        self.asked.append((url, params or {}))
        for part, answer in self.by.items():
            if url.endswith(part):
                if isinstance(answer, Exception):
                    raise answer
                return answer
        return None


def test_deezer_genres_come_from_the_releases():
    albums = [{"id": 1, "title": "A", "genre_id": 106}, {"id": 2, "title": "B", "genre_id": 106},
              {"id": 3, "title": "C", "genre_id": 116}, {"id": 4, "title": "D", "genre_id": -1}]
    web = Answers(**{"/search/artist": {"data": [{"id": 7, "name": "X"}]}, "/artist/7/albums": {"data": albums}})
    assert Deezer(web).genre_ids("X") == [(106, 2), (116, 1)]
    web.by["/artist/7/albums"] = {"data": [{"id": 9, "title": "A", "genre_id": -1}]}
    web.by["/album/9"] = {"genres": {"data": [{"id": 129, "name": "Jazz"}, {"name": "odd"}, None]}}
    assert Deezer(web).genre_ids("X") == [(129, 1)]                      # the list didn't say: the release does
    web.by["/album/9"] = {"genres": "odd"}
    assert Deezer(web).genre_ids("X") == [] and Deezer(web).genre_ids("Nobody") == []


def test_musicbrainz_genres_from_the_artist_and_their_releases():
    page = {"genres": [{"name": "house", "count": 1}, {"name": "jungle", "count": 4}, {"name": "x", "count": 0}, "odd"],
            "release-groups": [{"genres": [{"name": "jungle", "count": 9}]}, {"genres": [{"name": "jungle", "count": 1}]}, {}]}
    mb = MusicBrainz(Answers(**{"artist/m1": page}))
    assert mb.genres("m1") == {"genres": [["jungle", 4], ["house", 1]], "releases": [["jungle", 2]]}
    for odd in (None, [], {"genres": 3, "release-groups": "x"}):
        assert MusicBrainz(Answers(**{"artist/m1": odd})).genres("m1") == {"genres": [], "releases": []}


def test_an_artists_page_and_genres_come_in_one_request():
    page = {"id": "m1", "name": "X", "release-groups": [{"title": "Alpha", "genres": [{"name": "jungle", "count": 1}]}],
            "relations": [], "aliases": [], "genres": [{"name": "house", "count": 2}]}
    web = Answers(**{"/artist/": {"artists": [{"id": "m1", "name": "X", "score": 100}]}, "artist/m1": page})
    mb = MusicBrainz(web)
    want = {"genres": [["house", 2]], "releases": [["jungle", 1]]}
    assert mb.artist("X", genres=True)["id"] == "m1" and mb.genres("m1") == want
    assert len(web.asked) == 2 and web.asked[1][1]["inc"].endswith("+genres")        # the search, and the page
    web.asked.clear()
    assert mb.artist("X")["id"] == "m1" and mb.genres("m1") == want                  # a run's check asks as it always did
    assert [p.get("inc") for _, p in web.asked] == [None, "url-rels+release-groups+aliases", "genres+release-groups"]


class Sources:
    """Both services at once. down: names that make one fail."""

    def __init__(self, known, down=()):
        self.known, self.down, self.asked = known, set(down), []

    def genre_ids(self, name, n):
        self.asked.append(name)
        if name in self.down:
            raise ServiceUnavailable("https://api.deezer.com", "HTTP 503")
        return self.known.get(name, [])

    def artist_id(self, name): return 1
    def release_titles(self, name, n): return []
    def artist(self, name, **kw): return {"id": name, "country": "GB"} if name in self.known else None
    def genres(self, mbid): return {"genres": [["jungle", 1]], "releases": []}


def test_a_batch_carries_on_where_the_last_one_stopped(tmp_path):
    wanted, s = {c: c.upper() for c in "abcde"}, Sources({c: [(106, 2)] for c in "ABCD"})
    assert genres.batch(tmp_path, wanted, s, s, DAY, limit=3) == {"looked": 3, "left": 2, "failed": False}
    assert genres.batch(tmp_path, wanted, s, s, DAY, limit=3) == {"looked": 2, "left": 0, "failed": False}
    assert s.asked == list("ABCDE") and genres.batch(tmp_path, wanted, s, s, DAY)["looked"] == 0
    got = genres.load(tmp_path)
    assert got["a"] == {"name": "A", "date": DAY.isoformat(), "deezer": [[106, 2]], "country": "GB",
                        "genres": [["jungle", 1]], "releases": [], "tries": 0}
    later = DAY + dt.timedelta(days=genres.EMPTY_DAYS)
    assert genres.pending(got, wanted, later) == ["e"]                   # nothing was found: asked again after a month


def test_a_service_that_is_down_is_tried_again_but_not_forever(tmp_path):
    wanted, s = {c: c.upper() for c in "abc"}, Sources({c: [(106, 2)] for c in "ABC"}, down="A")
    first = genres.batch(tmp_path, wanted, s, s, DAY)
    assert first == {"looked": 1, "left": 3, "failed": True}             # stops there: the others would fail too
    assert genres.pending(genres.load(tmp_path), wanted, DAY) == ["b", "c", "a"]       # the others go first
    assert genres.batch(tmp_path, wanted, s, s, DAY) == {"looked": 3, "left": 1, "failed": True}
    assert genres.batch(tmp_path, wanted, s, s, DAY) == {"looked": 1, "left": 0, "failed": False}      # third time: enough
    s.down.clear()
    later = DAY + dt.timedelta(days=genres.EMPTY_DAYS)
    assert genres.batch(tmp_path, wanted, s, s, later)["left"] == 0 and genres.load(tmp_path)["a"]["deezer"] == [[106, 2]]


def test_stopping_keeps_what_is_done_and_leaves_no_half_answer(tmp_path):
    wanted, s = {c: c.upper() for c in "abc"}, Sources({c: [(106, 2)] for c in "ABC"})
    out = genres.batch(tmp_path, wanted, s, s, DAY, should_stop=lambda: len(s.asked) >= 2)
    assert out["looked"] == 1 and set(genres.load(tmp_path)) == {"a"}


@pytest.mark.parametrize("text", ["", "[]", "not json", '{"a": {"deezer": "x"}, "b": 3}'])
def test_a_damaged_file_is_simply_filled_again(tmp_path, text):
    (tmp_path / genres.FILE).write_text(text, encoding="utf-8")
    assert genres.load(tmp_path) == {}
    s = Sources({"A": [(106, 1)]})
    assert genres.batch(tmp_path, {"a": "A"}, s, s, DAY)["left"] == 0 and set(genres.load(tmp_path)) == {"a"}


def test_one_artist_with_odd_data_doesnt_block_the_rest(tmp_path):
    class Odd(Sources):
        def artist(self, name, **kw):
            if name == "A":
                raise KeyError("odd")
            return super().artist(name, **kw)
    s = Odd({c: [(106, 2)] for c in "AB"})
    assert genres.batch(tmp_path, {"a": "A", "b": "B"}, s, s, DAY) == {"looked": 2, "left": 0, "failed": False}


# ---- Discogs styles --------------------------------------------------------------------------------------------


def discogs(**more):
    own = [{"id": 1, "type": "master", "main_release": 11, "role": "Main"}, {"id": 2, "type": "release", "role": "Main"},
           {"id": 3, "type": "release", "role": "Remix"}]
    found = [{"id": 11, "master_id": 1, "style": ["House", "Deep House"]}, {"id": 12, "master_id": 1, "style": ["House"]},
             {"id": 2, "master_id": 0, "style": ["House"]}, {"id": 3, "style": ["Techno"]},
             {"id": 99, "master_id": 98, "style": ["Black Metal"]}, "odd", {"id": 2, "style": "odd"}]
    return Answers(**{"/artists/7/releases": {"releases": own}, "/database/search": {"results": found}, **more})


def test_styles_count_only_for_releases_on_the_artists_own_page():
    # not a remix of someone else's, not another act with the name, and a record once however often it was pressed
    assert Discogs(discogs()).styles("7", "X") == [("House", 2), ("Deep House", 1)]


def test_styles_when_the_search_knows_them_by_another_name():
    web = discogs(**{"/database/search": {"results": []}, "/masters/1": {"styles": ["Dub"]}, "/releases/2": None})
    assert Discogs(web).styles("7", "X") == [("Dub", 1)]
    assert Discogs(Answers(**{"/artists/7/releases": {"releases": "odd"}})).styles("7", "X") == []


@pytest.mark.parametrize("styles,want", [
    ([["House", 8], ["Drum n Bass", 3], ["Ballad", 5], ["Techno", 1]], (["House", "Drum and bass"], None)),   # 1 of 8: once
    ([["Experimental", 5], ["Vocal", 3]], ([], "Electronic")),           # no more specific than what there was
    ([], ([], "Electronic"))])
def test_styles_replace_a_broad_label(styles, want):
    assert genres.of({**facts(deezer=[(106, 3)]), "styles": styles}) == want


def test_styles_never_replace_a_genre():
    assert genres.of({**facts(words=[("jungle", 1)]), "styles": [["House", 9]]}) == (["Jungle"], None)


class Broad(Sources):
    """Only a broad label for everyone; each has a Discogs page unless their name is in `lost`."""
    lost, fail, seen = (), False, ()

    def artist(self, name, **kw): return {"id": name, "country": None, "discogs": None if name in self.lost else "d" + name}
    def genres(self, mbid): return {"genres": [], "releases": []}

    def styles(self, page, name):
        self.seen = (*self.seen, name)
        if self.fail:
            raise ServiceUnavailable("https://api.discogs.com", "HTTP 503")
        return [("House", 2)]


def test_discogs_is_asked_about_the_broad_ones_once_there_is_a_token(tmp_path):
    wanted, src = {"a": "A", "b": "B"}, Broad({"A": [(106, 2)], "B": [(106, 2)]})
    src.lost = ("B",)
    none = SimpleNamespace(discogs=None, wikidata=None)
    extra = SimpleNamespace(discogs=src, wikidata=None)
    assert genres.batch(tmp_path, wanted, src, src, DAY, extra=none) == {"looked": 2, "left": 0, "failed": False}
    assert genres.of(genres.load(tmp_path)["a"]) == ([], "Electronic")
    src.asked.clear()
    assert genres.batch(tmp_path, wanted, src, src, DAY, extra=extra)["looked"] == 2       # already looked up: asked now
    got = genres.load(tmp_path)
    assert genres.of(got["a"]) == (["House"], None) and genres.of(got["b"]) == ([], "Electronic")
    assert src.seen == ("A",) and src.asked == []                        # no page, no guess; Deezer isn't asked twice
    assert genres.batch(tmp_path, wanted, src, src, DAY, extra=extra)["looked"] == 0


def test_discogs_being_down_doesnt_hold_up_the_rest(tmp_path):
    wanted, src = {"a": "A", "b": "B"}, Broad({"A": [(106, 2)], "B": [(106, 2)]})
    src.fail, extra = True, SimpleNamespace(discogs=src, wikidata=None)
    assert genres.batch(tmp_path, wanted, src, src, DAY, extra=extra) == {"looked": 2, "left": 0, "failed": False,
                                                                          "no_styles": True}
    assert len(src.seen) == 1 and genres.of(genres.load(tmp_path)["b"]) == ([], "Electronic")
    src.fail = False
    assert genres.batch(tmp_path, wanted, src, src, DAY, extra=extra)["looked"] == 2       # later: both


# ---- what you asked for ----------------------------------------------------------------------------------------


class Many(FakeSource):
    """Two hundred candidates from ten of your artists, best first: 'Act 000' ranks highest."""
    SIM = {}
    def similar_artists(self, name, limit=40):
        if not name.startswith("Mine"):
            return []
        i = int(name.split()[1])
        return [{"name": f"Act {i + 10 * j:03}", "match": 1 - (i + 10 * j) / 1000, "mbid": None} for j in range(20)]


class Spotify(FakeSpotify):
    def top_artists(self, rng): return [{"name": f"Mine {i}"} for i in range(10)]


def picks(tmp_path, who, more=(), less=(), total=15, mb=None, known=True, **kw):
    """who: {act number: genre}. Returns the run's result."""
    if known:
        safeio.write_json(tmp_path / genres.FILE, {
            norm(f"Act {i:03}"): facts(words=[(who.get(i, "polka"), 1)]) for i in range(200)})
    st = Settings(n_artists=total, balance=1.0, genre_cache=tmp_path, more_genres={norm(g): g for g in more},
                  less_genres={norm(g): g for g in less})
    return run(Spotify(), Many(), mb or FakeMB(), st, {}, dt.date(2026, 12, 9), **{**QUIET, **kw})


def names(res): return [p.candidate.name for p in res.picks]


def test_more_adds_one_or_two_and_not_more(tmp_path):
    cumbia = {i: "cumbia" for i in (2, *range(50, 120))}
    before = names(picks(tmp_path, cumbia))
    res = picks(tmp_path, cumbia, more=["Cumbia"])
    got = names(res)
    is_cumbia = lambda ns: [n for n in ns if int(n[4:]) in cumbia]       # noqa: E731
    assert len(got) == len(before) == 15 and len(is_cumbia(before)) == 1 and len(is_cumbia(got)) == 1 + MORE_PER_GENRE
    helped = [p for p in res.picks if p.asked]
    assert [p.asked for p in helped] == [["cumbia"]] * 2 and "Act 002" not in [p.candidate.name for p in helped]


def test_many_genres_share_a_third_of_the_playlist(tmp_path):
    who = {i: f"style {i % 10}" for i in range(40, 200)}
    res = picks(tmp_path, who, more=[f"Style {i}" for i in range(10)])
    helped = [p.asked[0] for p in res.picks if p.asked]
    assert len(res.picks) == 15 and len(helped) == len(set(helped)) == 5


def test_less_moves_down_but_doesnt_ban(tmp_path):
    rock = {i: "indie rock" for i in range(0, 200, 2)}
    count = lambda r: sum(int(n[4:]) in rock for n in names(r))          # noqa: E731
    before, after = count(picks(tmp_path, rock)), count(picks(tmp_path, rock, less=["Indie rock"]))
    assert before == 9 and 0 < after <= 6                                # the best matches still get in
    everyone = {i: "indie rock" for i in range(200)}
    assert len(names(picks(tmp_path, everyone, less=["Indie rock"]))) == 15


def test_more_and_less_on_one_artist_cancel_out(tmp_path):
    both = {norm(f"Act {i:03}"): facts(words=[("cumbia", 1), ("indie rock", 1)]) for i in range(200)}
    plain = names(picks(tmp_path, {}))
    safeio.write_json(tmp_path / genres.FILE, both)
    res = picks(tmp_path, {}, more=["Cumbia"], less=["Indie rock"], known=False)
    assert names(res) == plain and not any(p.asked for p in res.picks)


def test_candidates_are_looked_up_only_when_you_asked(tmp_path):
    class MB(FakeMB):
        looked = 0
        def artist(self, name, mbid=None, **kw): return {**super().artist(name, mbid), "id": name}
        def genres(self, mbid):
            self.looked += 1
            return {"genres": [["cumbia" if int(mbid[4:]) >= 40 else "polka", 1]], "releases": []}
    Many.genre_ids = lambda self, name, n=0: []
    Many.artist_id = lambda self, name: None
    Many.release_titles = lambda self, name, n=0: []
    try:
        mb = MB()
        picks(tmp_path, {}, known=False, mb=mb)
        assert mb.looked == 0 and not (tmp_path / genres.FILE).exists()
        res = picks(tmp_path, {}, more=["Cumbia"], known=False, mb=mb)
        assert mb.looked == 60 and sum(1 for p in res.picks if p.asked) == 2
        picks(tmp_path, {}, more=["Cumbia"], known=False, mb=mb)
        assert mb.looked == 120                                          # the next run goes on with the ones after them
        stopped = picks(tmp_path, {}, more=["Cumbia"], known=False, mb=mb, should_stop=lambda: mb.looked >= 125)
        assert stopped.cancelled and mb.looked == 125
    finally:
        for f in ("genre_ids", "artist_id", "release_titles"):
            delattr(Many, f)


def test_the_report_says_so(tmp_path):
    res = picks(tmp_path, {i: "cumbia" for i in range(50, 60)}, more=["Cumbia"])
    path = write_report(res, tmp_path / "r.md", dt.date(2026, 12, 9), None)
    assert path.read_text("utf-8").count("- You asked for more cumbia") == 2
