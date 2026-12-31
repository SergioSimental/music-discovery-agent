"""Returning artists: who's next in line, which songs they bring, and what's saved."""
import datetime as dt

from music_scout.feedback import FeedbackStore
from music_scout.library import Library
from music_scout.pipeline import Settings, in_order, run
from music_scout.report import write_report
from music_scout.spotify import Spotify, SpotifyRateLimited
from music_scout.util import norm
from scout import make_playlist
from test_scout import QUIET, TODAY, FakeMB, FakeSource, FakeSpotify, view

DAY = dt.timedelta(days=1)


def song(n, album=None):
    return {"uri": f"spotify:track:{n}", "name": n, "on": album or f"album {n}"}


class Shop(FakeSpotify):
    """Every artist has six songs, two on each album: "Lush 1", "Lush 2" (album A), "Lush 3", "Lush 4" (B)..."""
    def __init__(self):
        super().__init__()
        self.made, self.broken = {}, set()

    def search_artist_raw(self, name, offset=0):
        self.searches += 1
        if name in self.broken:
            raise SpotifyRateLimited(99_999)
        if offset:
            return []
        return [{**song(f"{name} {i}", f"{name} {'AABBCC'[i - 1]}"), "url": None,
                 "artists": [{"id": norm(name), "name": name, "url": f"https://open.spotify.com/artist/{norm(name)}"}]}
                for i in range(1, 7)]

    def create_playlist(self, name, description, public=False):
        self.made[name] = description
        return {"id": f"new{len(self.made)}", "external_urls": {"spotify": "https://open.spotify.com/playlist/x"}}

    def add_items(self, pid, uris):
        self.added = list(uris)
        return "snap"


class Songs(FakeSource):
    def top_tracks_detail(self, name, limit=25):
        return [{"title": f"{name} {i}", "rank": 700 - i, "isrc": None, "own": True, "id": None} for i in range(1, 7)]


def store(tmp_path, **artists):
    """artists: name=(days ago, what you did: "liked", "split", "out" or "heard")."""
    fb = FeedbackStore(tmp_path / "log.json")
    for name, (ago, did) in sorted(artists.items(), key=lambda kv: -kv[1][0]):
        k = norm(name)
        a, b = (song(f"{name} 1", f"{name} A"), song(f"{name} 3", f"{name} B"))
        fb.record_playlist(f"pl-{k}", "s", TODAY - ago * DAY, [(k, name, 100, [a, b], k)])
        if did == "liked":
            fb.data["artists"][k]["signals"]["like"] = (TODAY - (ago - 1) * DAY).isoformat()
        elif did in ("split", "out"):
            gone = [a] if did == "split" else [a, b]
            fb.data["artists"][k]["removed"] = {t["uri"]: (TODAY - (ago - 1) * DAY).isoformat() for t in gone}
    fb.record_playlist("last", "s", TODAY - DAY, [("newest", "Newest", 100, [song("Newest 1")], "newest")])
    return fb


def names(line):
    return [k for k, _ in line]


# ---- the line ---------------------------------------------------------------------------------------------

def test_split_first_then_the_ones_longest_ago(tmp_path):
    fb = store(tmp_path, Old=(40, "liked"), Young=(9, "liked"), SplitB=(12, "split"), SplitA=(30, "split"),
               Gone=(20, "out"), Quiet=(25, "heard"))
    assert fb.line(TODAY) == [("splita", "split"), ("splitb", "split"), ("old", "hit"), ("young", "hit")]
    assert names(fb.line(TODAY, known={"old"})) == ["splita", "splitb", "young"]


def test_a_turn_goes_to_the_back_and_nobody_comes_twice_in_a_row(tmp_path):
    fb = store(tmp_path, A=(40, "liked"), B=(30, "liked"), C=(20, "liked"))
    fb.record_playlist("r1", "s", TODAY, [], [("a", "hit", [song("A 5")])])
    assert names(fb.line(TODAY)) == ["b", "c"]                      # A was in the last playlist
    fb.record_playlist("r2", "s", TODAY + DAY, [], [("b", "hit", [song("B 5")])])
    assert names(fb.line(TODAY + DAY)) == ["c", "a"]
    assert fb.data["artists"]["a"]["recommended"] == [(TODAY - 40 * DAY).isoformat()]     # not recommended as new again


def test_a_split_artist_gets_two_turns(tmp_path):
    fb = store(tmp_path, A=(40, "split"), B=(30, "split"))
    for i, n in ((1, 5), (3, 6)):
        fb.record_playlist(f"r{i}", "s", TODAY + i * DAY, [], [("a", "split", [song(f"A {n}")])])
        fb.record_playlist(f"x{i}", "s", TODAY + i * DAY, [("x", "X", 1, [song(f"X{i}")])])
    assert names(fb.line(TODAY + 9 * DAY)) == ["b"]
    fb.observe_library(view(liked={"a"}), TODAY + 9 * DAY)          # you like a song of theirs later
    assert ("a", "hit") in fb.line(TODAY + 9 * DAY)


def test_an_old_like_still_counts_when_it_no_longer_makes_a_hit(tmp_path):
    fb = store(tmp_path, A=(300, "liked"))
    assert "a" not in fb.hits(TODAY) and fb.line(TODAY) == [("a", "hit")]


# ---- a run ------------------------------------------------------------------------------------------------

def go(fb, sp=None, n=2, returning=2, day=TODAY, **kw):
    sp = sp or Shop()
    sp.liked = ["Mazzy Star"] + [a["name"] for k, a in fb.data["artists"].items() if fb.liked(k)]
    res = run(sp, Songs(), FakeMB(), Settings(n_artists=n, tracks_per_artist=2, returning=returning, **kw),
              fb.last_recommended(), day, feedback=fb, **QUIET)
    return res, sp


def test_they_bring_songs_you_havent_had_from_other_albums(tmp_path):
    fb = store(tmp_path, SplitA=(30, "split"), Hit=(20, "liked"))
    res, _ = go(fb)
    a, b = res.returning
    assert (a.name, a.kind, a.why) == ("SplitA", "split", "You removed SplitA 1 and kept SplitA 3")
    assert [t["name"] for t in a.tracks] == ["SplitA 5", "SplitA 4"]          # a new album, then the one you kept a song of
    assert b.kind == "hit" and b.why.startswith("You liked a song on ")
    assert res.target_artists == 2 and {p.candidate.name for p in res.picks}.isdisjoint({"SplitA", "Hit"})


def test_an_album_you_removed_two_songs_of_is_out(tmp_path):
    """Dec 28: "99 BPM" came back from the same Kurt Vile album as both songs removed, because a search saved
    before albums were kept didn't say so."""
    fb = FeedbackStore(tmp_path / "log.json")
    gone = [song("A 1", "A A"), song("A 2", "A A")]
    fb.record_playlist("p", "s", TODAY - 9 * DAY, [("a", "A", 1, [{**t, "on": None} for t in gone], "a")])   # an older log
    fb.record_playlist("last", "s", TODAY - DAY, [("x", "X", 1, [song("X 1")])])
    fb.data["artists"]["a"]["removed"] = {t["uri"]: TODAY.isoformat() for t in gone}
    sp = Shop()
    sp.track_album = lambda uri: "A A" if uri.startswith("spotify:track:A ") else "other"
    real = sp.search_artist_raw
    sp.search_artist_raw = lambda name, offset=0: [t for t in real(name, offset) if t["on"] != "A C"]
    res, _ = go(fb, sp, returning=1)
    assert [t["name"] for t in res.returning[0].tracks] == ["A 3", "A 4"]
    sp.search_artist_raw = lambda name, offset=0: [t for t in real(name, offset) if t["on"] == "A A"]
    fb.data["playlists"] = fb.data["playlists"][:2]
    res, _ = go(fb, sp, returning=1)
    assert not res.returning                                  # nothing from another album: nobody comes back


def test_editions_of_an_album_are_one_album():
    from music_scout.tracks import album_key, spread
    assert album_key("Purple Haze (Deluxe Edition)") == album_key("Purple Haze - Explicit") == album_key("purple haze")
    assert album_key("Weezer (Blue Album)") != album_key("Weezer (Green Album)")
    assert album_key("緑") and album_key("") is None and album_key(None) is None
    t = lambda n, on=None: (0, {"name": n, "role": "own", **({"on": on} if on else {})})
    names = lambda *a, **k: [x["name"] for x in spread(*a, **k)]
    assert names([t("unknown"), t("same", "a"), t("new", "b")], 3, {"a": False}) == ["new", "unknown", "same"]
    assert names([t("removed", "a"), t("kept", "b")], 2, {"a": True, "b": False}) == ["kept", "removed"]


def test_new_artists_take_the_empty_places(tmp_path):
    fb = store(tmp_path, A=(30, "split"))
    res, _ = go(fb, n=1, returning=3)
    assert len(res.returning) == 1 and res.target_artists == len(res.picks) == 3
    text = write_report(res, tmp_path / "r.md", TODAY, None, fb).read_text(encoding="utf-8")
    assert "Only 1 could come back this time, so there's room for 2 more new artists." in text
    res, _ = go(FeedbackStore(tmp_path / "empty.json"), n=1, returning=3)     # the first run ever
    assert not res.returning and len(res.picks) == 4
    res, _ = go(fb, n=2, returning=0)
    assert not res.returning and len(res.picks) == 2


def test_songs_you_already_have_are_skipped(tmp_path):
    fb = store(tmp_path, A=(30, "split"), B=(20, "split"))

    class Lib(Library):
        def __init__(self):
            self.data = {"tracks": {"A 5": ["A"], "A 6": ["A"]},
                         "playlists": {"p": {"songs": [f"spotify:track:B {i}" for i in range(1, 7)]}}}
            self.recent_events, self.sp, self.ids = [{"uri": "spotify:track:A 4"}], Shop(), {}
        def __getattribute__(self, name):
            return super().__getattribute__(name) if name in ("songs", "saved_songs", "liked_counts", "data", "recent_events", "sp", "__class__") \
                else getattr(super().__getattribute__("sp"), name)
    sp = Shop()
    res = run(sp, Songs(), FakeMB(), Settings(n_artists=1, returning=1), {}, TODAY, feedback=fb, library=Lib(), **QUIET)
    assert [[t["name"] for t in r.tracks] for r in res.returning] == [["A 2"]]
    fb.data["artists"].pop("a")
    res = run(sp, Songs(), FakeMB(), Settings(n_artists=1, returning=1), {}, TODAY, feedback=fb, library=Lib(), **QUIET)
    assert not res.returning and len(res.picks) == 2                          # B has nothing left


def test_a_rate_limit_while_bringing_back_stops_the_run_cleanly(tmp_path):
    fb, sp = store(tmp_path, A=(30, "split")), Shop()
    sp.broken = {"A"}
    res, _ = go(fb, sp)
    assert res.spotify_blocked and res.stopped_early and not res.picks


def test_the_playlist_the_log_and_the_report(tmp_path):
    fb = store(tmp_path, A=(30, "split"), B=(20, "liked"))
    res, sp = go(fb, n=2, returning=2)
    order = [getattr(x, "name", None) or x.candidate.name for x in in_order(res)]
    assert len(order) == 4 and order[1] == "A" and order[3] == "B"            # spread out, not all at the end
    url, code = make_playlist(sp, fb, res, TODAY, False)
    assert code == 0 and len(sp.added) == 8 and "2 new-to-you artists and 2 returning" in list(sp.made.values())[0]
    [row] = [r for r in fb.playlist_stats(TODAY) if r["age"] == 0]
    assert row["artists"] == 2                                                # only the new ones count
    fb.save()
    fb = FeedbackStore(tmp_path / "log.json")
    assert fb.turns() == {"a": [(TODAY.isoformat(), "split")], "b": [(TODAY.isoformat(), "hit")]}
    assert fb.line(TODAY) == [] and fb.last_recommended()["a"] < TODAY.isoformat()
    mine = [t["uri"] for t in fb.data["playlists"][-1]["tracks"] if t["artist"] != "a"]
    fb.observe_playlist(fb.data["playlists"][-1]["id"], "s2", mine, TODAY + DAY)
    assert "a" in fb.out()                                                    # removed their songs again: out
    text = write_report(res, tmp_path / "r.md", TODAY, url, fb).read_text(encoding="utf-8")
    new, back = text.split("## Returning artists (2)")
    assert new.count("\n### ") == 2 and back.index("[A](") < back.index("[B](")
    assert "Split: You removed A 1 and kept A 3" in back and "Past hit: You liked a song on " in back


# ---- reading songs -----------------------------------------------------------------------------------------

def test_your_playlists_are_read_once_more_for_their_songs(tmp_path):
    reads = []

    class Sp:
        def my_playlists(self): return [{"id": "p", "name": "Mine", "snapshot": "1", "scout": False}]
        def playlist_contents(self, pid):
            reads.append(pid)
            return [["Lush", "l"]], ["spotify:track:x"]
    lib = Library(Sp(), tmp_path / "library.json", TODAY, log=lambda *_: None)
    lib.data["playlists"] = {"p": {"snapshot": "1", "artists": ["Lush"], "credits": [["Lush", "l"]]}}
    assert lib.playlist_artists() == ["Lush"] and lib.songs() == {"spotify:track:x"}
    lib.playlist_artists()
    assert reads == ["p"]
    entry = {"item": {"uri": "u1", "artists": [{"name": "Lush", "id": "l"}]}}
    sp = Spotify.__new__(Spotify)
    sp._pages = lambda url, n: [entry, {"track": None}]
    assert sp.playlist_contents("p") == ([["Lush", "l"]], ["u1"])


# ---- what came of them, and asking again ------------------------------------------------------------------------

def test_it_looks_further_when_songs_are_missing(tmp_path):
    fb, sp = store(tmp_path, A=(30, "split")), Shop()
    credit = [{"id": "a", "name": "A", "url": None}]
    offsets = []

    def search(name, offset=0):
        if name != "A":
            return Shop.search_artist_raw(sp, name, offset)
        offsets.append(offset)
        had = [{**song("A 1", "A A"), "artists": credit}] * 9
        return had + [{**song(f"Deep {offset}", f"D{offset}"), "artists": credit}] if offset in (10, 30) else had + had[:1]
    sp.search_artist_raw = search
    res, _ = go(fb, sp, returning=1)
    assert [t["name"] for t in res.returning[0].tracks] == ["Deep 10", "Deep 30"] and offsets == [0, 10, 20, 30]


def test_songs_come_by_recording_code_when_search_gives_only_a_few(tmp_path):
    """Dec 28, previews 3 and 4: Spotify's search gives 5 songs for Kurt Vile, four of them from the album he was
    removed for, so he came back with one song."""
    NEW, OLD = "philadelphia", "wakin"
    credit = [{"id": "kurtvile", "name": "Kurt Vile", "url": None}]
    t = lambda n, on, who=credit: {**song(n, on), "artists": who}
    fb = FeedbackStore(tmp_path / "log.json")
    gone = [song("Rock o' Stone", NEW), song("Chance to Bleed", NEW)]
    fb.record_playlist("p", "s", TODAY - 9 * DAY, [("kurtvile", "Kurt Vile", 1, gone, "kurtvile")])
    fb.record_playlist("last", "s", TODAY - DAY, [("x", "X", 1, [song("X 1")])])
    fb.data["artists"]["kurtvile"]["removed"] = {g["uri"]: TODAY.isoformat() for g in gone}
    sp, codes = Shop(), []
    real = sp.search_artist_raw
    found = [t(n, NEW) for n in ("Zoom 97", "Chance to Bleed", "99 BPM", "Rock o' Stone")] + [t("Wakin on a Pretty Day", OLD)]
    sp.search_artist_raw = lambda name, offset=0: found if name == "Kurt Vile" else real(name, offset)
    by_code = {"C1": t("Zoom 98", NEW), "C3": t("Someone Else", "z", [{"id": "other", "name": "Kurt Vile"}]),
               "C4": t("Pretty Pimpin", "b'lieve"), "C5": t("Never Asked", "c")}
    sp.search_isrc = lambda c: codes.append(c) or by_code.get(c)

    class Dz(Songs):
        def track_isrc(self, i): return f"C{i}"
        def top_tracks_detail(self, name, limit=25):
            if name != "Kurt Vile":
                return super().top_tracks_detail(name)
            return [{"title": n, "rank": 100 - i, "isrc": None, "own": True, "id": i} for i, n in enumerate(
                ("99 BPM", "Zoom 98", "Chance to Bleed", "Someone Else", "Pretty Pimpin", "Never Asked"))]
    res = run(sp, Dz(), FakeMB(), Settings(n_artists=1, returning=1), fb.last_recommended(), TODAY, feedback=fb, **QUIET)
    assert {x["name"] for x in res.returning[0].tracks} == {"Wakin on a Pretty Day", "Pretty Pimpin"}
    assert codes == ["C1", "C3", "C4"]                     # nothing already known, and no more than needed


def test_asked_again_only_after_a_clear_change_of_mind(tmp_path):
    fb = store(tmp_path, A=(30, "out"), B=(20, "out"))
    minus = {"a": "A", "b": "B"}

    def look(n, day, liked=None, followed=(), marked=minus):
        fb.observe_library(view(liked=set(liked or ()), followed=set(followed)), TODAY + day * DAY)
        fb.observe_manual({}, marked, TODAY + day * DAY)
        fb.observe_songs(set(), liked or {}, TODAY + day * DAY)
        return fb.changed_your_mind()
    assert look(0, 0, {"a": 4}, ["b"]) == {}                        # already so when you marked them
    assert look(1, 1, {"a": 5}, ["b"]) == {}                        # one more song isn't clear
    assert look(2, 2, {"a": 6}, ["b"]) == {"a": ["liked 2 of their songs"]}
    assert look(3, 3, {"a": 6}) and look(4, 4, {"a": 6}, ["b"])["b"] == ["followed them"]      # unfollowed, followed again
    assert "a" not in fb.hits(TODAY + 4 * DAY)                      # until you answer, they stay out
    fb.save()
    # you deleted their "-" line: the likes count again
    fb.observe_manual({}, {}, TODAY + 5 * DAY)
    assert "a" in fb.hits(TODAY + 5 * DAY)


def test_a_library_part_that_failed_changes_nothing(tmp_path):
    from music_scout.pipeline import learn_from_feedback
    fb = store(tmp_path, A=(30, "split"))
    fb.record_playlist("r", "s", TODAY, [], [("a", "split", [song("A 5")])])
    fb.observe_songs({"spotify:track:A 5"}, {}, TODAY)

    class Lib:
        def saved_songs(self): return set()
        def liked_counts(self): return {}
    for fresh, kept in (({"liked", "albums", "followed"}, 1), ({"liked", "albums", "followed", "playlists"}, 0)):
        learn_from_feedback(fb, None, Lib(), {**view(), "_fresh": fresh}, Settings(), TODAY, lambda *_: None)
        assert sum(1 for t in fb.data["playlists"][-1]["tracks"] if t.get("kept")) == kept
