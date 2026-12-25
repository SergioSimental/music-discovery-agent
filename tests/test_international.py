"""Phase 4.5: a fairer human-made check for artists known under other names (in other languages and scripts),
filling short playlists, second chances, and the background re-check of turned-away artists."""
import datetime as dt
import json

import pytest

from music_scout import recheck
from music_scout.feedback import FeedbackStore
from music_scout.musicbrainz import MusicBrainz, _names
from music_scout.pipeline import (Candidate, ExtraSourceGuard, Result, Settings, fill_explanation, fill_songs,
                                  gather_evidence, run)
from music_scout.sources import Wikidata
from music_scout.tracks import SongMemory
from music_scout.util import norm
from music_scout.vetting import VERSION, vet

from test_scout import QUIET, TODAY, FakeMB, FakeSource, FakeSpotify, mb

YUMI_ID = "1b1b1b1b-0000-4000-8000-000000000001"
OTHER_ID = "2c2c2c2c-0000-4000-8000-000000000002"


def mb_artist(mbid, name, aliases=(), sort_name=None, groups=(), links=()):
    return {"id": mbid, "name": name, "sort-name": sort_name or name, "type": "Person", "country": "JP",
            "life-span": {"begin": "1954"},
            "aliases": [{"name": a, "sort-name": a} for a in aliases],
            "release-groups": [{"title": t, "first-release-date": "1973-11-20"} for t in groups],
            "relations": [{"type": "free streaming", "target-type": "url", "url": {"resource": u}} for u in links]}


class FakeHttp:
    """Answers MusicBrainz's lookups, its search and its link lookup from small tables, and counts the calls."""

    def __init__(self, artists=(), search=(), links=None):
        self.artists = {a["id"]: a for a in artists}
        self.search = list(search)
        self.links = links or {}
        self.calls = []

    def get_json(self, url, params=None, **kw):
        self.calls.append((url, dict(params or {})))
        if url.endswith("/url"):
            ids = self.links.get(params["resource"])
            if ids is None:
                return None   # 404: no MusicBrainz page links there
            return {"id": "u", "resource": params["resource"],
                    "relations": [{"type": "free streaming", "target-type": "artist", "artist": {"id": i, "name": "x"}}
                                  for i in ids]}
        if url.endswith("/artist/"):
            return {"artists": self.search}
        return self.artists.get(url.rsplit("/", 1)[-1])


YUMI = mb_artist(YUMI_ID, "松任谷由実", aliases=["Yumi Matsutoya", "Yuming"], sort_name="Matsutoya, Yumi",
                 groups=["ひこうき雲", "MISSLIM"], links=["https://www.deezer.com/artist/12345"])
YUMI_HIT = {"id": YUMI_ID, "name": "松任谷由実", "score": 100, "sort-name": "Matsutoya, Yumi",
            "aliases": [{"name": "Yumi Matsutoya", "sort-name": "Matsutoya, Yumi"}]}


# ---- finding the artist in MusicBrainz ---------------------------------------------------------------------

def test_found_through_its_deezer_page_whatever_the_name():
    m = MusicBrainz(FakeHttp(artists=[YUMI], links={"https://www.deezer.com/artist/12345": [YUMI_ID]}))
    found = m.artist("Yumi Matsutoya", deezer_id=12345)
    assert found["id"] == YUMI_ID and found["found_by"] == "its Deezer page"
    assert set(found["release_years"]) == {1973} and found["country"] == "JP"


def test_found_by_another_spelling_when_a_release_matches():
    m = MusicBrainz(FakeHttp(artists=[YUMI], search=[YUMI_HIT]))
    found = m.artist("Yumi Matsutoya", titles=["MISSLIM", "Cobalt Hour"])
    assert found["id"] == YUMI_ID and found["found_by"].startswith("another spelling of its name")
    assert "MISSLIM" in found["found_by"]


def test_another_spelling_alone_is_not_enough():
    # Two artists can share a spelling; with no release in common it isn't trusted.
    m = MusicBrainz(FakeHttp(artists=[YUMI], search=[YUMI_HIT]))
    assert m.artist("Yumi Matsutoya", titles=["A Totally Different Album"]) is None
    assert m.artist("Yumi Matsutoya", titles=None) is None


def test_the_search_covers_other_spellings_and_exact_names_still_win():
    http = FakeHttp(artists=[YUMI, mb_artist(OTHER_ID, "Yumi Matsutoya")],
                    search=[YUMI_HIT, {"id": OTHER_ID, "name": "Yumi Matsutoya", "score": 95}])
    found = MusicBrainz(http).artist("Yumi Matsutoya", titles=["MISSLIM"])
    assert found["id"] == OTHER_ID and found["found_by"] == "its name"   # same exact name beats a spelling
    query = next(p["query"] for u, p in http.calls if u.endswith("/artist/"))
    assert query == '"Yumi Matsutoya"'                                     # not limited to the main name field


def test_sort_names_count_both_ways_round():
    # MusicBrainz writes sort names surname first: "Matsutoya, Yumi" also counts as "Yumi Matsutoya".
    assert norm("Yumi Matsutoya") in _names({"name": "松任谷由実", "sort-name": "Matsutoya, Yumi"})
    assert norm("Yuming") in _names(YUMI)


def test_a_shared_deezer_page_picks_the_artist_with_that_name():
    duo = mb_artist(OTHER_ID, "Some Duo")
    http = FakeHttp(artists=[YUMI, duo], links={"https://www.deezer.com/artist/7": [OTHER_ID, YUMI_ID]})
    assert MusicBrainz(http).artist("Yumi Matsutoya", deezer_id=7)["id"] == YUMI_ID
    assert MusicBrainz(http).artist("Nobody", deezer_id=7) is None


def test_an_id_from_lastfm_is_kept_when_it_matches_another_spelling():
    m = MusicBrainz(FakeHttp(artists=[YUMI]))
    assert m.artist("Yumi Matsutoya", mbid=YUMI_ID)["found_by"] == "its MusicBrainz id"


# ---- Wikidata by Deezer id ---------------------------------------------------------------------------------

class WikidataHttp:
    def __init__(self, hits, entity=None):
        self.hits, self.entity = hits, entity

    def get_json(self, url, params=None, **kw):
        if "api.php" in url:
            assert params["srsearch"].startswith("haswbstatement:P2722=")
            return {"query": {"search": [{"title": q} for q in self.hits]}}
        return {"entities": {"Q1": self.entity}}


def test_wikidata_finds_the_item_by_deezer_id_and_reads_its_links():
    entity = {"id": "Q1", "claims": {
        "P31": [{"mainsnak": {"datavalue": {"value": {"id": "Q5"}}}}],
        "P434": [{"mainsnak": {"datavalue": {"value": YUMI_ID}}}],
        "P1953": [{"mainsnak": {"datavalue": {"value": "123"}}}]},
        "sitelinks": {"jawiki": {"title": "松任谷由実"}, "enwiki": {"title": "Yumi Matsutoya"}}}
    wd = Wikidata(WikidataHttp(["Q1"], entity))
    assert wd.by_deezer(12345) == "Q1"
    info = wd.artist("Q1")
    assert info["mbid"] == YUMI_ID and info["discogs"] == "123" and info["wikipedias"] == ["enwiki", "jawiki"]
    assert Wikidata(WikidataHttp(["Q1", "Q2"])).by_deezer(12345) is None   # two items: not sure which
    assert Wikidata(WikidataHttp([])).by_deezer("not-a-number") is None


# ---- the whole check, before and after ---------------------------------------------------------------------

class DeezerLike(FakeSource):
    def artist_id(self, name):
        return 12345 if name == "Yumi Matsutoya" else None

    def release_titles(self, name):
        return ["MISSLIM"] if name == "Yumi Matsutoya" else []

    def release_dates(self, name):
        return [dt.date(1973, 11, 20)] if name == "Yumi Matsutoya" else super().release_dates(name)

    def artist_info(self, name):
        return {"listeners": 4066, "tags": [], "bio": ""}


class OldMB:
    """How MusicBrainz was asked before: the exact main name only."""
    def __init__(self, inner):
        self.inner = inner

    def artist(self, name, mbid=None):
        return None   # "Yumi Matsutoya" isn't the main name of anyone


def test_before_and_after_for_an_artist_named_in_another_script():
    c = Candidate("Yumi Matsutoya", "yumimatsutoya", source_id=12345)
    m = MusicBrainz(FakeHttp(artists=[YUMI], links={"https://www.deezer.com/artist/12345": [YUMI_ID]}))
    _, before, *_ = gather_evidence(c, DeezerLike(), DeezerLike(), OldMB(m), None, TODAY)
    _, after, *_ = gather_evidence(c, DeezerLike(), DeezerLike(), m, None, TODAY)
    assert vet(before).verdict == "unverified"
    v = vet(after)
    assert v.verdict == "verified"
    assert any("listed in MusicBrainz (found through its Deezer page)" in r for r in v.reasons)


class WikiOnly:
    class W:
        def by_deezer(self, deezer_id):
            return "Q1" if deezer_id == 12345 else None

        def artist(self, qid):
            return {"qid": qid, "is_human": True, "work_start": 1972, "formed": None, "spotify_ids": [],
                    "wikipedias": ["enwiki", "jawiki"], "enwiki_title": None, "mbid": YUMI_ID, "discogs": None}
    wikidata, wikipedia, discogs = W(), None, None


def test_wikidata_route_when_musicbrainz_has_no_link():
    c = Candidate("Yumi Matsutoya", "yumimatsutoya", source_id=12345)
    m = MusicBrainz(FakeHttp(artists=[YUMI]))               # no link, no search hit
    _, ev, mb_found, wd = gather_evidence(c, DeezerLike(), DeezerLike(), m, WikiOnly(), TODAY)
    assert mb_found["found_by"] == "Wikidata, through its Deezer page" and ev.wikidata_found_by == "its Deezer page"
    v = vet(ev)
    assert v.verdict == "verified" and any("Wikipedia article (2 languages)" in r for r in v.reasons)


def test_ai_farm_still_fails():
    """No page anywhere, a brand-new catalog released at content-farm pace: the improved lookups find nothing,
    so nothing changes for it."""
    class Farm(FakeSource):
        def artist_id(self, name): return 999
        def release_titles(self, name): return ["Lofi Beats 1"]
        def release_dates(self, name): return [TODAY - dt.timedelta(days=7 * i) for i in range(30)]
        def artist_info(self, name): return {"listeners": 40, "tags": [], "bio": ""}
    c = Candidate("Chill Moods Collective", "chillmoodscollective", source_id=999)
    _, ev, *_ = gather_evidence(c, Farm(), Farm(), MusicBrainz(FakeHttp()), WikiOnly(), TODAY)
    assert vet(ev).verdict == "suspicious"


def test_rule_version_changed_so_old_rejections_are_checked_again():
    assert VERSION >= 4


# ---- filling a short playlist ------------------------------------------------------------------------------

def _picks(res):
    return {p.candidate.name: [t["name"] for t in p.tracks] for p in res.picks}


def test_at_60_percent_or_more_it_adds_songs_one_artist_at_a_time():
    # This world has 5 artists; 6 asked for: 5 is over 60%, so no wider search, just one more song.
    res = run(FakeSpotify(), FakeSource(), FakeMB(), Settings(n_artists=6, tracks_per_artist=1), {}, TODAY, **QUIET)
    assert len(res.picks) == 5 and res.widened == 0
    assert res.song_count == 6 and res.extra_songs == 1
    counts = sorted(len(t) for t in _picks(res).values())
    assert counts == [1, 1, 1, 1, 2]                                  # one each in turn, not all from one
    assert res.fill_line == "Short on artists: 5 of 6. Added 1 more song from these artists: 6 of 6 songs."


def test_songs_go_round_the_artists_before_anyone_gets_a_third():
    res = run(FakeSpotify(), FakeSource(), FakeMB(), Settings(n_artists=7, tracks_per_artist=1), {}, TODAY, **QUIET)
    assert res.song_count == 7 and sorted(len(t) for t in _picks(res).values()) == [1, 1, 1, 2, 2]


class Wider(FakeSource):
    """Today's picks have neighbours of their own: a wider search finds them."""
    SIM = dict(FakeSource.SIM, **{"Whirr": [("Nothing", 0.9), ("Duster", 0.8)], "Hatchie": [("Wisp", 0.7)]})


def test_under_60_percent_it_searches_wider_first():
    res = run(FakeSpotify(), Wider(), FakeMB(), Settings(n_artists=12, tracks_per_artist=1), {}, TODAY, **QUIET)
    names = set(_picks(res))
    assert {"Nothing", "Duster", "Wisp"} <= names and res.widened == 3
    assert res.fill_line.startswith("Short on artists: 8 of 12. Searched wider (3 more).")


def test_second_chances_when_still_short(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    old = TODAY - dt.timedelta(days=9)
    fb.record_playlist("p1", "s", old, [
        ("quiet one", "Quiet One", 100, [{"uri": "spotify:track:q1", "name": "Never Heard", "artist_ids": ["qid"]}],
         "qid"),
        ("played one", "Played One", 100, [{"uri": "spotify:track:p1", "name": "Heard Once", "artist_ids": ["pid"]}],
         "pid"),
        ("liked one", "Liked One", 100, [{"uri": "spotify:track:l1", "name": "Loved", "artist_ids": ["lid"]}])])
    fb.data["artists"]["played one"]["scout_plays"] = {"spotify:track:p1": [old.isoformat()]}
    fb.data["artists"]["liked one"]["signals"] = {"like": old.isoformat()}
    chances = {c["key"]: c for c in fb.second_chances(TODAY, 7)}
    assert set(chances) == {"quiet one", "played one"}                        # a like is a reaction
    assert chances["quiet one"]["played"] is False and chances["played one"]["played"] is True
    assert fb.second_chances(old + dt.timedelta(days=6), 7) == []             # not within a week

    class Src(FakeSource):
        SIM = {"Slowdive": [("Whirr", 0.9)]}
    sp = FakeSpotify()
    res = run(sp, Src(), FakeMB(), Settings(n_artists=10, tracks_per_artist=1), fb.last_recommended(), TODAY,
              feedback=fb, **QUIET)
    picks = _picks(res)
    assert picks["Quiet One"][0] == "Never Heard"                              # never played: same song
    assert picks["Played One"][0] != "Heard Once"                               # played: a different one
    assert all(p.second_chance for p in res.picks if p.candidate.name in ("Quiet One", "Played One"))
    assert "Liked One" not in picks
    assert "brought back 2 earlier picks you hadn't reacted to" in res.fill_line


def test_a_second_chance_comes_back_at_most_twice(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    for days in (30, 20, 10):
        fb.record_playlist(f"p{days}", "s", TODAY - dt.timedelta(days=days),
                           [("again", "Again", 1, [{"uri": f"spotify:track:a{days}", "name": "Song"}])])
    assert fb.second_chances(TODAY, 7) == []


def test_fill_songs_skips_a_song_already_in_the_playlist():
    from music_scout.pipeline import Pick
    from music_scout.vetting import Vetting
    a = Pick(Candidate("A", "a"), Vetting("verified", 3, []), [{"uri": "u1", "name": "One"}], None, [], None)
    b = Pick(Candidate("B", "b"), Vetting("verified", 3, []), [{"uri": "u2", "name": "Two"}], None, [], None)
    a.spare = [{"uri": "u2", "name": "Two"}, {"uri": "u3", "name": "Three"}]   # a collaboration B already has
    used = SongMemory()
    for t in ("u1", "u2"):
        used.add(t)
    r = Result(picks=[a, b], target_artists=4, target_songs=4)
    fill_songs(r, used)
    assert [t["uri"] for t in a.tracks] == ["u1", "u3"] and r.extra_songs == 1 and r.song_count == 3
    assert fill_explanation(r, 2) == ("Short on artists: 2 of 4. Searched wider (none more). Added 1 more song "
                                      "from these artists: 3 of 4 songs. No more of their songs were found to "
                                      "reach the full length.")


# ---- the background re-check -------------------------------------------------------------------------------

def _verdicts(days_ago=2, version=VERSION - 1, verdict="unverified", vkey="yumimatsutoya#12345"):
    return {vkey: {"date": (TODAY - dt.timedelta(days=days_ago)).isoformat(), "version": version,
                   "sources": "wikidata,wikipedia", "verdict": verdict, "score": 2, "reasons": []}}


def test_pending_takes_only_old_unverified_rejections_with_a_deezer_page():
    v = {}
    v.update(_verdicts())
    v.update(_verdicts(vkey="sus#2", verdict="suspicious"))
    v.update(_verdicts(vkey="fresh#3", version=VERSION))
    v.update(_verdicts(vkey="expired#4", days_ago=20))
    v.update(_verdicts(vkey="nameonly"))
    assert recheck.pending(v, TODAY) == [("yumimatsutoya#12345", "12345")]


class Services:
    def __init__(self, mbz, extra=None):
        self.dates, self.mb, self.extra = DatesById(), mbz, extra


class DatesById(DeezerLike):
    def name_for_id(self, artist_id):
        return {"12345": "Yumi Matsutoya", "77": "Gone Again"}.get(str(artist_id))


def test_a_batch_rescues_artists_who_pass_now_and_updates_the_rest(tmp_path):
    v = _verdicts()
    v.update(_verdicts(vkey="goneagain#77"))
    (tmp_path / "verdicts.json").write_text(json.dumps(v))
    m = MusicBrainz(FakeHttp(artists=[YUMI], links={"https://www.deezer.com/artist/12345": [YUMI_ID]}))
    out = recheck.recheck_batch(tmp_path, Services(m), TODAY)
    assert out["checked"] == 2 and out["rescued"] == ["Yumi Matsutoya"] and out["left"] == 0
    saved = json.loads((tmp_path / "verdicts.json").read_text())
    assert "yumimatsutoya#12345" not in saved and saved["goneagain#77"]["version"] == VERSION
    rescued = recheck.load_rescued(tmp_path, TODAY)
    assert rescued["yumimatsutoya"]["deezer_id"] == 12345
    assert recheck.load_rescued(tmp_path, TODAY + dt.timedelta(days=31)) == {}   # kept 30 days


def test_a_batch_gives_up_on_one_that_keeps_failing(tmp_path):
    (tmp_path / "verdicts.json").write_text(json.dumps(_verdicts()))

    class Down:
        def artist(self, *a, **k):
            from music_scout.http import ServiceUnavailable
            raise ServiceUnavailable("https://musicbrainz.org/ws/2/artist", "HTTP 503")
    for _ in range(recheck.MAX_TRIES):
        out = recheck.recheck_batch(tmp_path, Services(Down()), TODAY)
    assert out["left"] == 0 and out["checked"] == 0


def test_a_run_that_passes_an_artist_forgets_their_old_rejection():
    """Hildegard on Dec 18: a run picked her with the new check, but her old rejection stayed behind, so the
    background re-check later "rescued" an artist who was already in the playlist."""
    verdicts = {"kikagakumoyo#5": {"date": (TODAY - dt.timedelta(days=3)).isoformat(), "version": VERSION - 1,
                                   "sources": "", "verdict": "unverified", "score": 1, "reasons": []},
                "kikagakumoyo": {"date": (TODAY - dt.timedelta(days=9)).isoformat(), "version": VERSION - 2,
                                 "sources": "", "verdict": "unverified", "score": 0, "reasons": []}}
    res = run(FakeSpotify(), FakeSource(), FakeMB(), Settings(n_artists=2, tracks_per_artist=1), {}, TODAY,
              verdicts=verdicts, first=[{"name": "Kikagaku Moyo", "deezer_id": 5}], **QUIET)
    assert res.picks[0].candidate.name == "Kikagaku Moyo"
    assert "kikagakumoyo#5" not in verdicts and "kikagakumoyo" not in verdicts
    assert recheck.pending(verdicts, TODAY) == []


def test_the_recheck_skips_artists_already_recommended(tmp_path):
    v = _verdicts()
    v.update(_verdicts(vkey="hildegard#4475673"))
    (tmp_path / "verdicts.json").write_text(json.dumps(v))
    recheck.save_rescued(tmp_path, {"montoya": {"name": "Montoya", "deezer_id": 411042, "date": TODAY.isoformat(),
                                                "reasons": []}})
    log = tmp_path / "scout_log.json"
    store = FeedbackStore(log)
    store.artist("hildegard", "Hildegard")["recommended"].append(TODAY.isoformat())
    store.artist("montoya", "Montoya")["recommended"].append(TODAY.isoformat())
    store.artist("yumimatsutoya", "Yumi Matsutoya")   # known to the log, never recommended
    store.save()
    already = recheck.already_recommended(log)
    assert already == {"hildegard", "montoya"}
    m = MusicBrainz(FakeHttp(artists=[YUMI], links={"https://www.deezer.com/artist/12345": [YUMI_ID]}))
    out = recheck.recheck_batch(tmp_path, Services(m), TODAY, already=already)
    assert out["checked"] == 1 and out["rescued"] == ["Yumi Matsutoya"] and out["left"] == 0
    assert "hildegard#4475673" not in json.loads((tmp_path / "verdicts.json").read_text())
    assert set(recheck.load_rescued(tmp_path, TODAY)) == {"yumimatsutoya"}   # Montoya taken off


def test_already_recommended_copes_with_a_missing_or_broken_log(tmp_path):
    assert recheck.already_recommended(tmp_path / "none.json") == set()
    (tmp_path / "bad.json").write_text("{not json")
    assert recheck.already_recommended(tmp_path / "bad.json") == set()


def test_rescued_artists_go_first_in_the_next_playlist(tmp_path):
    res = run(FakeSpotify(), FakeSource(), FakeMB(), Settings(n_artists=2, tracks_per_artist=1), {}, TODAY,
              first=[{"name": "Kikagaku Moyo", "deezer_id": 5}], **QUIET)
    assert res.picks[0].candidate.name == "Kikagaku Moyo" and res.picks[0].candidate.rescued
    from music_scout.report import write_report
    text = write_report(res, tmp_path / "r.md", TODAY, None).read_text(encoding="utf-8")
    assert "Back after a recheck" in text


def test_report_reader_knows_a_rescued_pick():
    from music_scout.appdata import parse_report
    res = run(FakeSpotify(), FakeSource(), FakeMB(), Settings(n_artists=2, tracks_per_artist=1), {}, TODAY,
              first=[{"name": "Kikagaku Moyo", "deezer_id": 5}], **QUIET)
    from music_scout.report import write_report
    import tempfile, pathlib
    with tempfile.TemporaryDirectory() as d:
        text = write_report(res, pathlib.Path(d) / "r.md", TODAY, None).read_text(encoding="utf-8")
    picks = parse_report(text).picks
    assert picks[0].name == "Kikagaku Moyo" and picks[0].rescued and picks[0].because == ""
    assert not any(p.rescued for p in picks[1:])


def test_the_recheck_line_says_who_is_still_waiting():
    """Dec 21: Settings still said "3 pass now and go first in your next playlists" after all three had been in
    playlists already."""
    from music_scout.app.schedule import ScheduleState, recheck_text
    st = ScheduleState(recheck_version=VERSION, recheck_checked=25, recheck_passed=3)
    assert recheck_text(st, 3) == ("Re-checked 25 artists turned away before the human-made check improved: "
                                   "3 pass now and go first in your next playlists.")
    assert recheck_text(st, 0).endswith("3 pass now, and they've all been in your playlists since.")
    assert recheck_text(st, 1).endswith(
        "3 pass now. 1 of them still goes first in your next playlist; the others have been in one already.")
    assert recheck_text(st, None).endswith("and go first in your next playlists.")   # not known: as before
    one = ScheduleState(recheck_version=VERSION, recheck_checked=1, recheck_passed=1)
    assert recheck_text(one, 1) == ("Re-checked 1 artist turned away before the human-made check improved: "
                                    "1 passes now and goes first in your next playlist.")
    assert recheck_text(one, 0).endswith("1 passes now, and it has been in a playlist since.")
    assert recheck_text(ScheduleState(recheck_checked=4)) == (
        "Re-checking 4 artists turned away before the human-made check improved: 0 pass now.")


def test_waiting_counts_rescued_artists_not_yet_recommended(tmp_path):
    from music_scout.app.schedule import recheck_waiting
    from music_scout.paths import Paths
    p = Paths(tmp_path / "home").ensure()
    entry = lambda n: {"name": n, "deezer_id": 1, "date": TODAY.isoformat(), "reasons": []}
    recheck.save_rescued(p.cache, {"hildegard": entry("Hildegard"), "yumimatsutoya": entry("Yumi Matsutoya")})
    assert recheck_waiting(p, TODAY) == 2
    store = FeedbackStore(p.data / "scout_log.json")
    store.artist("hildegard", "Hildegard")["recommended"].append(TODAY.isoformat())
    store.save()
    assert recheck_waiting(p, TODAY) == 1


pyside = pytest.importorskip("PySide6")


def test_the_tray_runs_the_recheck_in_batches_and_settings_says_so(tmp_path, monkeypatch):
    import os
    import time
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from test_app import ctx_for, home
    from test_schedule import NOW, FakeTray
    from music_scout.app.window import MainWindow
    app = QApplication.instance() or QApplication([])
    w = MainWindow(ctx_for(home(tmp_path, "h")), make_tray=FakeTray)
    w.background.clock = lambda: NOW
    w.ctx.prefs.play_check = False
    batches = iter([{"checked": 20, "rescued": ["A", "B"], "left": 5}, {"checked": 5, "rescued": [], "left": 0}])
    w.background._recheck = lambda ctx: next(batches)

    def tick_and_wait():
        w.background.tick()
        end = time.monotonic() + 5
        while time.monotonic() < end and w.background.recheck_worker is not None:
            app.processEvents()
            time.sleep(0.01)
    tick_and_wait()
    assert w.background.state.recheck_checked == 20 and w.background.state.recheck_version != VERSION
    tick_and_wait()                                       # too soon after the last batch: waits
    assert w.background.state.recheck_checked == 20
    w.background.clock = lambda: NOW + dt.timedelta(minutes=3)
    tick_and_wait()
    st = w.background.state
    assert (st.recheck_checked, st.recheck_passed, st.recheck_version) == (25, 2, VERSION)
    line = w.pages["settings"].recheck_line.text()
    assert line.startswith("Re-checked 25 artists") and "2 pass now" in line
    w._quitting = True
    w.close()


def test_a_name_that_matches_costs_no_extra_requests():
    """MusicBrainz allows about one request a second: the new lookups only happen when the name finds nothing."""
    http = FakeHttp(artists=[mb_artist(OTHER_ID, "Whirr")], search=[{"id": OTHER_ID, "name": "Whirr", "score": 100}],
                    links={"https://www.deezer.com/artist/5": [OTHER_ID]})
    assert MusicBrainz(http).artist("Whirr", deezer_id=5, titles=["Pipe Dreams"])["found_by"] == "its name"
    assert len(http.calls) == 2 and not any(u.endswith("/url") for u, _ in http.calls)


# ---- someone else with the same name (Captain Planet, Nu, Tremor: Dec 24) -------------------------------------

PUNK, CUMBIA = "3d3d3d3d-0000-4000-8000-000000000003", "4e4e4e4e-0000-4000-8000-000000000004"
ON_DEEZER = ["Ghost Dance", "Mirage (Remixes)", "Moqueca", "No Visa"]
PUNK_PAGE = mb_artist(PUNK, "Captain Planet", groups=["Captain Planet", "Wasser kommt", "Inselwissen", "Treibeis", "Ein Ende"],
                      links=["https://open.spotify.com/artist/punk"])


def hit(mbid, name="Captain Planet"):
    return {"id": mbid, "name": name, "score": 100}


def test_a_page_of_someone_else_with_the_same_name_doesnt_count():
    m = MusicBrainz(FakeHttp(artists=[PUNK_PAGE], search=[hit(PUNK)]))
    assert m.artist("Captain Planet", deezer_id=8, titles=ON_DEEZER) is None
    assert "captainplanet" in m.namesakes


def test_the_right_one_of_two_with_the_same_name_is_found():
    right = mb_artist(CUMBIA, "Captain Planet", groups=["Mirage"])
    m = MusicBrainz(FakeHttp(artists=[PUNK_PAGE, right], search=[hit(PUNK), hit(CUMBIA)]))
    found = m.artist("Captain Planet", deezer_id=8, titles=ON_DEEZER)
    assert found["id"] == CUMBIA and found["found_by"] == "its name" and not m.namesakes
    # Not in the search at all, but its page links to the Deezer page.
    m = MusicBrainz(FakeHttp(artists=[PUNK_PAGE, mb_artist(CUMBIA, "Captain Planet")], search=[hit(PUNK)],
                             links={"https://www.deezer.com/artist/8": [CUMBIA]}))
    assert m.artist("Captain Planet", deezer_id=8, titles=ON_DEEZER)["id"] == CUMBIA and not m.namesakes


def test_a_deezer_link_on_the_page_settles_it():
    page = mb_artist(PUNK, "Act", groups=["A one", "B two", "C three", "D four"], links=["https://www.deezer.com/en/artist/8"])
    http = FakeHttp(artists=[page], search=[hit(PUNK, "Act")])
    assert MusicBrainz(http).artist("Act", deezer_id=8, titles=["X one", "Y two", "Z three"])["id"] == PUNK
    assert len(http.calls) == 2


@pytest.mark.parametrize("groups, titles", [
    ([], ON_DEEZER), (["Other", "Another"], ON_DEEZER), (["Other", "Another", "Third", "Fourth"], ["Mirage"]),
    (["Other", "Another", "Third", "Fourth"], []), (["Other", "Another", "Third", "Fourth"], None),
    (["Other", "Another", "Third", "Fourth"], ["Mirage", "Mirage EP", "Mirage (Deluxe)"]),
    # Rafael Aragon, Dec 24: his own page, with only three of his releases on it.
    (["Tropikal Masala Remixes", "Curandero EP", "Cumbia Piu-Più EP"], ON_DEEZER)])
def test_too_little_to_compare_trusts_the_name_as_before(groups, titles):
    http = FakeHttp(artists=[mb_artist(PUNK, "Captain Planet", groups=groups)], search=[hit(PUNK)])
    assert MusicBrainz(http).artist("Captain Planet", deezer_id=8, titles=titles)["id"] == PUNK
    assert len(http.calls) == 2   # and costs nothing extra


def test_an_artist_with_many_releases_gets_the_full_list_before_being_ruled_out():
    page = mb_artist(PUNK, "Tom", groups=[f"Early {i}" for i in range(25)])

    class Http(FakeHttp):
        def get_json(self, url, params=None, **kw):
            if url.endswith("/release-group"):
                self.calls.append((url, params))
                return {"release-groups": [{"title": "Moqueca"}]}
            return super().get_json(url, params, **kw)
    http = Http(artists=[page], search=[hit(PUNK, "Tom")])
    assert MusicBrainz(http).artist("Tom", deezer_id=8, titles=ON_DEEZER)["id"] == PUNK and len(http.calls) == 3


def test_titles_are_compared_the_way_people_write_them():
    from music_scout.musicbrainz import title_keys
    assert title_keys(["Mirage (Deluxe Edition)"]) & title_keys(["Mirage"])
    assert title_keys(["No Visa EP"]) & title_keys(["No Visa - Single"])
    assert not title_keys(["Live", "Remixes", "Captain Planet", None, 7], "Captain Planet")


def test_the_check_doesnt_use_someone_elses_evidence():
    from music_scout.vetting import vet

    class Source(FakeSource):
        def artist_id(self, name): return 8
        def release_titles(self, name): return ON_DEEZER
    c = Candidate("Captain Planet", "captainplanet", source_id=8)
    m = MusicBrainz(FakeHttp(artists=[PUNK_PAGE], search=[hit(PUNK)]))
    _, ev, page, _ = gather_evidence(c, Source(), Source(), m, None, TODAY)
    assert page is None and ev.mb is None and ev.mb_namesake and not ev.notes   # so a rejection is remembered
    assert any("someone else" in r for r in vet(ev).reasons)


# ---- Deezer mixes two artists on one page: the Spotify link decides (Nu, Umoja, Tremor: Dec 25) ----------------

METAL, GERMAN = "5f5f5f5f-0000-4000-8000-000000000005", "6a6a6a6a-0000-4000-8000-000000000006"
SPOTIFY = "https://open.spotify.com/artist/"
METAL_PAGE = dict(mb_artist(METAL, "Whirr", groups=["Fuego", "Song Zero", "Himnos", "Cuatro"], links=[SPOTIFY + "metalband"]),
                  **{"life-span": {"begin": "1974"}, "type": "Group"})
GERMAN_PAGE = mb_artist(GERMAN, "Whirr", groups=["No Wake"], links=[SPOTIFY + "whirr", "https://whirr.bandcamp.com/"])


class MixedDeezer(FakeSource):
    """One artist to suggest, whose Deezer page also has a release by a metal band with the same name."""
    SIM = {"Slowdive": [("Whirr", 0.9)]}

    def __init__(self, farm=False):
        self.farm = farm

    def artist_id(self, name): return 8
    def release_titles(self, name): return ["Fuego", "Song A", "Song B", "No Wake"]
    def artist_info(self, name): return {"listeners": 40 if self.farm else 3000, "tags": [], "bio": ""}
    def release_dates(self, name):
        return [TODAY - dt.timedelta(days=7 * i) for i in range(30)] if self.farm else [dt.date(2012, 1, 1)]


def run_mixed(pages, links=None, farm=False, extra=None, verdicts=None):
    http = FakeHttp(artists=pages, search=[hit(METAL, "Whirr")], links=links)
    sp = FakeSpotify()
    res = run(sp, MixedDeezer(farm), MusicBrainz(http), Settings(n_artists=1), {}, TODAY, extra=extra,
              verdicts=verdicts if verdicts is not None else {}, **QUIET)
    return res, http, sp


def test_the_page_that_links_to_the_right_spotify_artist_is_used():
    res, http, sp = run_mixed([METAL_PAGE, GERMAN_PAGE], {SPOTIFY + "whirr": [GERMAN]})
    pick, = res.picks
    assert pick.spotify_id == "whirr" and "used the one that links to this Spotify artist" in pick.link_note
    reasons = " ".join(pick.vetting.reasons)
    assert "found through its Spotify page" in reasons and "1974" not in reasons
    assert pick.candidate.link_solid and sp.searches == 1   # no extra Spotify request


def test_no_page_is_used_when_none_links_to_that_spotify_artist():
    res, _, _ = run_mixed([METAL_PAGE])
    shown = res.picks[0].vetting.reasons if res.picks else res.dropped[0][1].reasons
    assert any("their page links to another Spotify artist" in r for r in shown) and not any("1974" in r for r in shown)


def test_an_ai_act_cant_pass_on_a_real_bands_page():
    famous = dict(METAL_PAGE, relations=METAL_PAGE["relations"] + [
        {"type": t, "target-type": "url", "url": {"resource": f"https://www.{t}.com/whirr"}}
        for t in ("bandcamp", "allmusic", "songkick", "setlistfm")] + [
        {"type": "wikidata", "target-type": "url", "url": {"resource": "https://www.wikidata.org/wiki/Q1"}}])

    class Extra:
        wikipedia = discogs = None

        class wikidata:
            by_deezer = staticmethod(lambda i: "Q1")
            artist = staticmethod(lambda q: {"spotify_ids": ["metalband"], "mbid": METAL,
                                             "wikipedias": ["es", "en", "de"]})
    verdicts = {}
    res, _, _ = run_mixed([famous], farm=True, extra=Extra(), verdicts=verdicts)
    assert not res.picks and [c.name for c, _ in res.dropped] == ["Whirr"]
    assert [v["verdict"] for v in verdicts.values()] == [res.dropped[0][1].verdict]   # remembered: not asked again


def test_a_page_with_the_right_link_or_none_costs_nothing_extra():
    for links in ([SPOTIFY + "whirr"], [SPOTIFY + "old", SPOTIFY + "whirr"], []):
        page = mb_artist(METAL, "Whirr", groups=["Song A"], links=links + ["https://whirr.bandcamp.com/"])
        res, http, _ = run_mixed([page])
        assert res.picks and not res.picks[0].candidate.mb_someone_else, links
        assert not any(url.endswith("/url") for url, _ in http.calls)


def test_musicbrainz_failing_on_the_second_look_skips_the_artist():
    from music_scout.http import ServiceUnavailable

    class Down(FakeHttp):
        def get_json(self, url, params=None, **kw):
            if url.endswith("/url"):
                raise ServiceUnavailable(url, "503")
            return super().get_json(url, params, **kw)
    m = MusicBrainz(Down(artists=[METAL_PAGE], search=[hit(METAL, "Whirr")]))
    verdicts = {}
    res = run(FakeSpotify(), MixedDeezer(), m, Settings(n_artists=1), {}, TODAY, verdicts=verdicts, **QUIET)
    assert not res.picks and not verdicts and "couldn't be checked" in dict(res.skipped)["Whirr"]


def test_wikidatas_page_for_the_other_artist_doesnt_count_either():
    class Extra:
        wikipedia = discogs = None

        class wikidata:
            by_deezer = staticmethod(lambda i: "Q1")
            artist = staticmethod(lambda q: {"spotify_ids": ["metalband"], "wikipedias": ["es", "en"], "mbid": METAL})
    m = MusicBrainz(FakeHttp(artists=[METAL_PAGE]))
    c = Candidate("Whirr", "whirr", source_id=8)
    _, ev, page, wd = gather_evidence(c, MixedDeezer(), MixedDeezer(), m, Extra(), TODAY, spotify_id="whirr")
    assert page is None and wd is None and ev.wikidata is None and ev.mb_other_spotify


def test_today_says_why_a_rescued_artist_is_there(tmp_path):
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from test_app import ctx_for, home
    from test_schedule import FakeTray
    from music_scout.app.window import MainWindow
    from music_scout.report import write_report
    app = QApplication.instance() or QApplication([])  # noqa: F841
    paths = home(tmp_path, "h")
    res = run(FakeSpotify(), FakeSource(), FakeMB(), Settings(n_artists=2, tracks_per_artist=1), {}, TODAY,
              first=[{"name": "Kikagaku Moyo", "deezer_id": 5}], **QUIET)
    write_report(res, paths.reports / f"scout-{dt.date.today():%Y-%m-%d}.md", dt.date.today(), None)
    w = MainWindow(ctx_for(paths), make_tray=FakeTray)
    w.go("today")
    today = w.pages["today"]
    assert today.table.item(0, 1).text() == "Back after a recheck"             # was blank
    assert today.table.item(1, 1).text() != "Back after a recheck"
    today.table.selectRow(0)
    assert "turned away before because its name couldn't be matched" in today.d_because.text()
    w._quitting = True
    w.close()
