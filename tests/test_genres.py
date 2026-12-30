"""Hits by genre: which genres an artist gets, looking them up in the background, and the chart on Insights."""
import datetime as dt
import json
from types import SimpleNamespace

import pytest

from music_scout import genres, insights, safeio
from music_scout.deezer import Deezer
from music_scout.http import ServiceUnavailable
from music_scout.musicbrainz import MusicBrainz

from test_insights import DAY, Past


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


# ---- the numbers ------------------------------------------------------------------------------------------------

INDIE, ELECTRONIC, JAZZ = "Indie rock", "Techno", "Cool jazz"


class ByGenre(Past):
    """Past, where of() also says which genres the artists have ("Techno, House")."""

    def __init__(self, home):
        super().__init__(home)
        self.facts = {}

    def of(self, genre, because, n, state, **kw):
        before = set(self.fb.data["artists"])
        self.add(because, n, state, **kw)
        for k in set(self.fb.data["artists"]) - before:
            self.facts[k] = facts(words=[(g.lower(), 1) for g in genre.split(", ")]) if genre else facts()
        return self

    def look(self, **kw):
        safeio.write_json(self.paths.cache / genres.FILE, self.facts)
        return super().look(**kw)


@pytest.fixture
def past(tmp_path):
    return ByGenre(tmp_path)


def test_genres_are_counted_and_early_ones_come_last(past):
    past.of(INDIE, "Seed A", 6, "hits").of(INDIE, "Seed B", 14, "nope").of(ELECTRONIC, "Seed A, Seed C", 18, "hits")
    x = past.of(ELECTRONIC, "Seed C", 1, "heard").of(JAZZ, "Seed A", 7, "hits").of(JAZZ, "Seed A", 5, "unheard") \
        .of(None, "Seed A", 2, "heard").look()
    assert [(g.name, g.hits, g.n, g.judged) for g in x.genres] == [
        (ELECTRONIC, 18, 19, True), (INDIE, 6, 20, True), (JAZZ, 7, 12, False)]       # 7 reactions: one short
    assert (x.no_genre, x.genre_left) == (2, 0)
    electronic, indie, _ = x.genres
    assert [(s.name, s.hits, s.n) for s in electronic.led] == [("Seed C", 18, 19), ("Seed A", 18, 18)]
    assert len(indie.names["removed"]) == 14 and "nope" not in indie.names
    assert x.genre_note.title == "Techno is your surest genre: 18 of 19 were hits"


def test_an_artist_counts_in_each_of_their_genres(past):
    past.of("Jungle, Breakcore", "A", 9, "hits").of("Jungle", "A", 1, "heard").of("electronic", "A", 4, "hits")
    x = past.look()
    assert [(g.name, g.hits, g.n) for g in x.genres] == [("Breakcore", 9, 9), ("Jungle", 9, 10)]
    assert [(g.name, g.hits, g.n) for g in x.broad] == [("Electronic", 4, 4)] and x.no_genre == 0
    assert [(s.name, s.n) for s in x.genres[1].led] == [("A", 10)] and [s.n for s in x.broad[0].led] == [4]


def test_all_of_them_hits_is_said_that_way(past):
    x = past.of(ELECTRONIC, "A", 25, "hits").of(INDIE, "B", 8, "hits").of(INDIE, "B", 30, "heard").look()
    assert x.genre_note.title == "Techno is your surest genre: all 25 were hits"
    assert "Indie rock is your weakest: 8 of 38." in x.genre_note.text


def test_a_weak_genre_is_blamed_on_the_artist_behind_it(past):
    past.of(ELECTRONIC, "Good", 30, "hits").of(INDIE, "Good", 6, "hits").of(INDIE, "Good", 2, "nope")
    x = past.of(INDIE, "Bad", 12, "nope").look()
    assert "came through Bad" in x.genre_note.text and "off under Artists helps more than avoiding the genre" in x.genre_note.text
    for i in range(8):                                                   # now it's the genre: nobody in particular
        past.of(INDIE, f"Someone {i}", 5, "nope")
    assert "Indie rock is your weakest: 6 of 60." in past.look().genre_note.text


def test_artists_you_havent_heard_dont_make_a_genre_look_weak(past):
    x = past.of(ELECTRONIC, "A", 25, "hits").of(ELECTRONIC, "A", 5, "heard").of(INDIE, "A", 12, "hits") \
        .of(INDIE, "A", 3, "heard").of(INDIE, "A", 30, "unheard").look()
    assert x.genre_note.title == "No clear pattern yet" and not x.genre_note.clear


def test_nothing_is_concluded_before_everyone_is_looked_up(past):
    past.of(ELECTRONIC, "A", 30, "hits").of(INDIE, "A", 30, "nope")
    past.facts.popitem()
    x = past.look()
    assert x.genre_left == 1 and x.genre_note.title == "Still looking up genres" and not x.genre_note.clear
    past.facts.clear()
    x = past.look()
    assert x.genre_left == 60 and x.genres == []


def test_who_to_look_up_newest_first(past):
    past.of(INDIE, "Seed A, Seed B", 1, "hits", name="Old").of(INDIE, "Old", 1, "hits", name="New").look()
    past.fb.artist("known", "Only known")
    past.fb.data["artists"]["new"]["recommended"] = ["2026-12-28"]
    assert list(insights.genre_wanted(past.fb).items()) == [("new", "New"), ("old", "Old")]


# ---- in the window ----------------------------------------------------------------------------------------------

@pytest.fixture
def app():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@pytest.fixture
def win(app, tmp_path):
    from test_app import ctx_for, home
    from test_schedule import NOW, FakeTray
    from music_scout.app.window import MainWindow
    ctx = ctx_for(home(tmp_path, "h"))
    past = ByGenre(tmp_path / "past")
    past.paths = ctx.paths
    for p in (ctx.paths.data, ctx.paths.reports, ctx.paths.cache):
        p.mkdir(parents=True, exist_ok=True)
    from music_scout.feedback import FeedbackStore
    past.fb = FeedbackStore(ctx.paths.data / "scout_log.json")
    past.of(ELECTRONIC, "Seed A", 18, "hits").of(INDIE, "Seed B", 6, "hits").of(INDIE, "Seed B", 14, "nope") \
        .of(JAZZ, "Seed A", 3, "hits").of(None, "Seed A", 1, "heard").of("electronic", "Seed A", 1, "heard").look()
    past.fb.save()
    w = MainWindow(ctx, make_tray=FakeTray)
    w.background.clock = lambda: NOW
    w.ctx.prefs.play_check = False
    w.past = past
    w.resize(1280, 900)
    w.show()
    yield w
    w._quitting = True
    w.close()


def pump(app, until=lambda: False, seconds=5.0):
    import time
    end = time.monotonic() + seconds
    for i in range(100_000):
        app.processEvents()
        if (until() or seconds == 0) and i > 5 or time.monotonic() > end:
            return
        time.sleep(0.002)


def test_the_chart_opens_a_genre_when_you_click_it(win, app):
    win.go("insights")
    pump(app, seconds=0)
    page = win.pages["insights"]
    page.which.buttons["genres"].click()
    assert list(page._genres) == [(ELECTRONIC, False), (INDIE, False), (JAZZ, False), ("Electronic", True)]
    assert page.on_chart.detail.title.text() == ELECTRONIC and not page.on_chart.msg.isVisible() and not page.genre_all.isVisible()
    assert page.genre_unknown.text().endswith("Nothing was found for 1 artist.")
    row, chart, early = page._genres[(INDIE, False)][1], page.on_chart.detail, page.early.detail
    row.click()
    assert chart.title.text() == INDIE and row.isChecked() and not page._genres[(ELECTRONIC, False)][1].isChecked()
    assert "<b>14 removed or not for me:</b>" in chart.names.text() and " and 2 more" in chart.names.text()
    card = page._genres[(JAZZ, False)][1]
    assert not card.isVisible()                                          # on the tab next to it
    page.which.buttons["early"].click()
    assert card.count == "3 of 8 reactions" and card.isVisible() and not row.isVisible() and early.title.text() == JAZZ
    page._genres[("Electronic", True)][1].click()
    assert early.title.text() == "Electronic" and early.names.text() == "No reactions yet." and not card.isChecked()
    page.refresh()
    assert (chart.title.text(), early.title.text()) == (INDIE, "Electronic")       # both still open after a refresh
    from music_scout.app.theme import PRESETS, Appearance
    for size, look in (((760, 600), Appearance(colours=PRESETS["Light"], size=150)), ((1280, 900), Appearance())):
        win.preview_appearance(look, now=True)
        win.resize(*size)
        page.refresh()
        pump(app, seconds=0)
        assert page.widget().minimumSizeHint().width() <= page.viewport().width()
        page.which.buttons["genres"].click()
        page.refresh()
        pump(app, seconds=0)
        assert page.widget().minimumSizeHint().width() <= page.viewport().width()
        for r in page._judged:
            assert r.name_room >= r.rooms()[0] and r.height() >= r.fontMetrics().height()       # names in full
            assert not r.grab().isNull()


def test_a_long_list_shows_the_first_rows_and_small_ones_wrap(win, app):
    from music_scout.app.insights_page import EARLY_SHOWN, GENRES_SHOWN
    for i in range(GENRES_SHOWN + 2):
        win.past.of(f"Big {i:02}", "Seed A", 8, "hits")
    for i in range(EARLY_SHOWN + 5):
        win.past.of(f"A rather long small genre {i:02}", "Seed A", 1, "heard")
    win.past.look()
    win.past.fb.save()
    win.go("insights")
    page = win.pages["insights"]
    page.which.buttons["genres"].click()
    pump(app, seconds=0)
    seen = lambda: sum(r.isVisible() for r in page._judged)              # noqa: E731
    assert len(page._judged) == GENRES_SHOWN + 4 and seen() == GENRES_SHOWN and page.genre_all.text() == "Show 4 more"
    page.genre_all.click()
    assert seen() == GENRES_SHOWN + 4 and page.genre_all.text() == "Show fewer"
    page.refresh()
    assert seen() == GENRES_SHOWN + 4                                    # a refresh doesn't fold it again
    page.genre_all.click()
    page._judged.pop()
    page._judged.pop()
    page._limit_rows()                                                   # only 2 over: all shown, no button
    assert seen() == GENRES_SHOWN + 2 and not page.genre_all.isVisible()
    from music_scout.app.chart import GenreCard
    page.which.buttons["early"].click()
    for width in (1280, 760):
        win.resize(width, 900)
        w = page.early.panel
        cards = w.findChildren(GenreCard)
        pump(app, lambda: all(c.height() == c.sizeHint().height() for c in cards))      # laid out again
        assert len(cards) == EARLY_SHOWN and len({c.y() for c in cards}) > 1       # on several lines
        assert all(c.width() >= c.minimumSizeHint().width() and c.height() == c.sizeHint().height() for c in cards)
        assert all(c.parentWidget().rect().contains(c.geometry()) and not c.grab().isNull() for c in cards)
        assert page.early_cards.itemAt(page.early_cards.count() - 1).widget().text() == "6 more genres have no reactions yet."


def test_a_genre_too_early_to_judge_says_what_it_waits_for(win, app):
    past = win.past
    past.of("Near", "Seed A", 6, "hits").of("Near", "Seed A", 1, "nope").of("Near", "Seed A", 9, "heard")
    past.of("Many", "Seed A", 1, "hits").of("Many", "Seed A", 30, "unheard").of("Many", "Seed A", 2, "removed").look()
    past.fb.save()
    win.go("insights")
    page = win.pages["insights"]
    page.which.buttons["early"].click()
    pump(app, seconds=0)
    need, card = page.early.detail.need, lambda n: page._genres[(n, False)][1]
    assert [k[0] for k in page._genres if not k[1]][2:] == ["Near", JAZZ, "Many"]      # closest to the chart first
    assert "Needs 1 more reaction to join" in need.text() and "6 hits; 1 not for me." in need.text()
    assert page.on_chart.detail.need.isHidden()                          # says nothing about one on the chart
    pump(app, seconds=0.3)                                               # everything is laid out
    where = card("Many").mapTo(page.widget(), card("Many").rect().topLeft())
    card("Many").click()
    assert need.text() == ("<b>Needs 7 more reactions to join the chart.</b> Counts so far: 1 hit. Doesn't count: "
                           "30 not heard yet; 2 removed, no reason given. Say why you removed them in Likes and "
                           "dislikes, and they may count too.")
    pump(app, seconds=0.2)
    assert card("Many").mapTo(page.widget(), card("Many").rect().topLeft()) == where   # nothing moves under the mouse


def test_with_nothing_on_the_chart_or_nothing_early_the_tab_says_so(win, app):
    past, page = win.past, win.pages["insights"]
    for k in list(past.facts):
        past.facts[k] = facts(words=[("folk", 1)])
    past.look()
    win.go("insights")
    page.refresh()
    assert page.early.msg.text() == "Every genre is on the chart." and page.early.part.isHidden()
    for i, k in enumerate(past.facts):
        past.facts[k] = facts(words=[(f"genre {i // 5}", 1)])
    past.look()
    page.refresh()
    assert page.on_chart.msg.text().startswith("No genre has 8 reactions yet") and page.on_chart.part.isHidden()
    assert not page.early.part.isHidden() and page.early.msg.isHidden()


def test_genres_are_looked_up_in_the_background_and_the_page_follows(win, app):
    from music_scout.vetting import VERSION
    bg, page = win.background, win.pages["insights"]
    bg.state.recheck_version = VERSION
    (win.ctx.paths.cache / genres.FILE).unlink()
    win.go("insights")
    page.which.buttons["genres"].click()
    assert page.on_chart.msg.text().startswith("Looking up genres: 0 of 43 artists") and not page.on_chart.part.isVisible()
    s = Sources({f"Found {i}": [(106, 1)] for i in range(1, 44)})
    calls = []

    def look_up(ctx, wanted, should_stop, **kw):
        from music_scout.app.job import genre_job
        calls.append(len(wanted))
        return genre_job(ctx, wanted, should_stop=should_stop, make_services=lambda *a, **k: SimpleNamespace(dates=s, mb=s, extra=None))
    bg._look_up = look_up
    bg.tick()                                                            # one tick is enough: the batches follow by themselves
    from music_scout.appdata import _stamp
    pump(app, lambda: bg.genre_worker is None and len(calls) >= 5, 15)
    assert calls == [43] * 5 and len(json.loads((win.ctx.paths.cache / genres.FILE).read_text("utf-8"))) == 43
    assert not page.on_chart.msg.isVisible() and _stamp(win.ctx.paths.cache / genres.FILE)
    assert genres.pending(genres.load(win.ctx.paths.cache), insights.genre_wanted(win.past.fb), DAY) == []       # nothing left


def test_a_run_never_waits_for_genre_lookups(win, app, monkeypatch):
    from music_scout.app import job
    from music_scout.app import window as mod
    from music_scout.runner import run_lock
    bg = win.background
    (win.ctx.paths.cache / genres.FILE).unlink()
    seen = {}

    def slow(ctx, wanted, should_stop, **kw):
        import time
        end = time.monotonic() + 5
        while not should_stop() and time.monotonic() < end:
            time.sleep(0.005)
        seen["stopped"] = should_stop()
        return {"looked": 0, "left": 3, "failed": False}
    bg._look_up = slow
    assert bg.start_genres() and bg.genre_worker is not None
    monkeypatch.setattr(mod, "run_job", lambda *a, **kw: seen.setdefault("ran", True))
    monkeypatch.setattr(win, "_run_done", lambda out: None)
    win.start_run(dry_run=True)
    pump(app, lambda: bg.genre_worker is None and "ran" in seen)
    assert seen == {"stopped": True, "ran": True} and not bg.start_genres()       # and not again while it runs
    win.worker.thread.wait(2000)
    win.worker = None
    with run_lock(win.ctx.paths):                                        # a run from the command line
        assert job.genre_job(win.ctx, {"a": "A"}) == {"busy": True}


def test_after_a_failure_it_waits_before_asking_again(win, app):
    bg = win.background
    (win.ctx.paths.cache / genres.FILE).unlink()
    bg._look_up = lambda *a, **kw: {"looked": 1, "left": 9, "failed": True}
    now = bg.clock()
    assert bg.start_genres()
    pump(app, lambda: bg.genre_worker is None)
    assert not bg.start_genres()
    bg.clock = lambda: now + dt.timedelta(minutes=16)
    assert bg.start_genres()
    pump(app, lambda: bg.genre_worker is None)
