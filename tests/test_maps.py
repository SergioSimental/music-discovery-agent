"""Maps: the genre map, genres to try, and discovery paths."""
import datetime as dt
import json
from types import SimpleNamespace

import pytest
from test_genres import DAY, ByGenre, app, facts, pump  # noqa: F401

from music_scout import appdata, genres, maps, safeio
from music_scout.http import ServiceUnavailable
from music_scout.util import norm


class Similar:
    """Deezer's lists of similar artists. by: {artist: [names]}"""

    def __init__(self, by, down=False):
        self.by, self.down, self.asked = by, down, []

    def similar_artists(self, name, limit=40):
        self.asked.append(name)
        if self.down:
            raise ServiceUnavailable("https://api.deezer.com", "HTTP 503")
        return [{"name": n, "match": 1.0} for n in self.by.get(name, [])][:limit]


@pytest.fixture
def past(tmp_path):
    p = ByGenre(tmp_path)
    p.of("jazz", "Seed A", 6, "hits").of("jazz", "Seed B", 1, "nope").of("house", "Seed A", 5, "hits") \
        .of("folk", "Seed B", 5, "heard").look()
    return p


def know(past, **who):
    """What's known about other artists' genres: {name: [genres]}"""
    f = json.loads((past.paths.cache / genres.FILE).read_text("utf-8"))
    f |= {norm(n.replace("_", " ")): facts(words=[(g, 9 - i) for i, g in enumerate(gs)]) for n, gs in who.items()}
    safeio.write_json(past.paths.cache / genres.FILE, f)


def look(past):
    return maps.gather(past.paths, past.fb, DAY)


# ---- links -----------------------------------------------------------------------------------------------------

def test_links_go_to_the_artist_or_a_search():
    assert maps.link("X", "1USj21nwWPxhGoXmQ3BkrF") == "https://open.spotify.com/artist/1USj21nwWPxhGoXmQ3BkrF"
    assert maps.link("AC/DC & Co?", "../evil") == "https://open.spotify.com/search/AC%2FDC%20%26%20Co%3F/artists"
    assert maps.link("緑").endswith("/search/%E7%B7%91/artists")


# ---- the map ---------------------------------------------------------------------------------------------------

def test_the_circles_and_what_joins_them(past):
    past.of("jazz", "Seed A", 3, "hits")
    new = list(past.facts)[-3:]
    for k in new:
        past.facts[k] = facts(words=[("jazz", 2), ("latin jazz", 1)])
    past.look()
    m = look(past)
    by = {c.name: c for c in m.circles}
    assert (by["Jazz"].n, by["Jazz"].hits, by["Jazz"].judged) == (10, 9, True) and not by["House"].judged
    assert [a.state for a in by["Jazz"].artists][-1] == "nope"            # hits first
    names = [c.name for c in m.circles]
    assert [{names[i], names[j]} for i, j in m.links] == [{"Jazz", "Latin jazz"}]       # house and folk share nobody
    assert m.total == 20 and m.hits == 14


def test_small_genres_are_left_out_only_when_there_are_enough(past):
    assert {c.name for c in look(past).circles} == {"Jazz", "House", "Folk"}
    for i in range(12):
        past.of(f"style {i}", "Seed A", 5, "hits")
    past.of("rare", "Seed A", 1, "hits").of("rarer", "Seed A", 4, "hits").look()
    m = look(past)
    assert len(m.circles) == 15 and m.smaller == 2


def test_circles_that_share_artists_sit_close_and_none_overlap():
    pairs = {(0, 1): 1.0, (2, 3): 1.0, (0, 4): .1}
    at = maps.arrange(12, pairs)
    far = lambda a, b: ((at[a][0] - at[b][0]) ** 2 + (at[a][1] - at[b][1]) ** 2) ** .5       # noqa: E731
    others = [far(i, j) for i in range(12) for j in range(i) if (j, i) not in pairs]
    assert far(0, 1) < min(others) and far(2, 3) < min(others)
    assert at == maps.arrange(12, pairs)                                 # the same map every time
    sizes = [(90, 40)] * 12
    pts = maps.spread(at, sizes, 700, 500)
    assert all(abs(a[0] - b[0]) >= 88 or abs(a[1] - b[1]) >= 38 for i, a in enumerate(pts) for b in pts[:i])
    assert all(45 <= x <= 655 and 20 <= y <= 480 for x, y in pts)
    assert maps.arrange(0, {}) == [] and maps.arrange(1, {}) == [(.5, .5)] and maps.spread([], [], 9, 9) == []


def test_a_suggestion_sits_by_its_genres_and_moves_none_of_yours(page, app):  # noqa: F811
    m, n = page.map, len(page._maps.circles)
    m._fit()
    own, gqom = m._unit[:n], page._maps.tries[0]
    near = [c.name for c in page._maps.circles].index(gqom.near[0])
    far = lambda i: (m._circle(n)[0] - m._circle(i)[0]).manhattanLength()       # noqa: E731
    assert min(range(n), key=far) == near
    page._maps.tries.clear()
    m.set_maps(page._maps)
    assert m._unit == own
    assert maps.beside([(0, 0), (1, 1)], [0]) == (0, 0) and maps.beside([(.5, .5)], [0]) == (.5, .5)


# ---- genres to try ---------------------------------------------------------------------------------------------

def hits(past):
    return maps.starts(past.paths, past.fb, DAY)


def test_the_list_starts_from_every_genre_in_turn(past):
    first = hits(past)[:4]
    f = genres.load(past.paths.cache)
    assert [genres.of(f[norm(n)])[0][0] for n in first] == ["Jazz", "House", "Jazz", "House"]


def test_finding_similar_artists_you_dont_know(past):
    a, b = hits(past)[:2]
    mine = next(iter(past.fb.data["artists"].values()))["name"]
    safeio.write_json(past.paths.cache / "library.json", {"tracks": {"t": ["In Library"]}, "tracks_credits":
                      {"t": [["Featured", "x" * 22]]}, "playlists": {"p": {"artists": ["In Playlist"]}}, "albums": 3})
    appdata.Opinions(past.paths.data).set("Marked", "-")
    appdata.NeverList(past.paths.data).add("Never")
    web = Similar({a: ["New One", "In Library", "Featured", "In Playlist", "Marked", "Never", mine], b: ["Other", "New One"]})
    assert maps.due(past.paths, past.fb, DAY)
    assert maps.find(past.paths, past.fb, web, DAY) == {"looked": 1, "left": 2, "failed": False}
    got = maps.similar(past.paths)
    assert list(got) == ["newone", "other"] and got["newone"]["via"] == [a, b]            # found twice: closest
    assert not maps.due(past.paths, past.fb, DAY) and maps.due(past.paths, past.fb, DAY + dt.timedelta(days=7))
    assert maps.wanted(past.paths, past.fb) == {"newone": "New One", "other": "Other"}
    appdata.NeverList(past.paths.data).add("Other")                      # known since: not looked up or suggested
    assert list(maps.wanted(past.paths, past.fb)) == ["newone"]
    assert maps.library(past.paths)["featured"] == "x" * 22


def test_a_failed_or_stopped_search_keeps_the_old_list(past):
    maps.find(past.paths, past.fb, Similar({hits(past)[0]: ["New"]}), DAY)
    assert maps.find(past.paths, past.fb, Similar({}, down=True), DAY)["failed"]
    assert maps.find(past.paths, past.fb, Similar({}), DAY, should_stop=lambda: True)["looked"] == 0
    assert list(maps.similar(past.paths)) == ["new"]
    for odd in ("", "[]", '{"date": "x"}', '{"date": "2026-12-29", "artists": {"a": 3}}'):
        (past.paths.cache / maps.FILE).write_text(odd, "utf-8")
        assert not maps.similar(past.paths) and look(past).tries == []


def suggest(past, **who):
    first = hits(past)[0]
    maps.find(past.paths, past.fb, Similar({first: [n.replace("_", " ") for n in who]}), DAY)
    know(past, **who)
    return look(past)


def test_a_genre_needs_two_artists_and_must_be_new(past):
    m = suggest(past, A1=["ethio-jazz", "jazz"], A2=["ethio-jazz", "jazz"], A3=["ethio-jazz"], B1=["gqom"],
                C1=["house"], C2=["house"], C3=["house"])
    assert [(t.name, t.near) for t in m.tries] == [("Ethio-jazz", ["Jazz"])] and not m.looking
    assert [a.name for a in m.tries[0].artists] == ["A1", "A2", "A3"]
    assert m.tries[0].artists[0].link == "https://open.spotify.com/search/A1/artists" and m.tries[0].artists[0].state == "new"
    i, n = [c.name for c in m.circles].index("Jazz"), len(m.circles)
    assert (i, n) in m.links                                             # on the map, next to jazz


def test_a_barely_tried_genre_counts_unless_you_only_removed_it_or_want_less(past):
    past.of("dub", "Seed A", 2, "hits").of("emo", "Seed A", 1, "nope").of("ska", "Seed A", 1, "hits") \
        .of("trap", "Seed A", 3, "hits").of("punk", "Seed A", 3, "hits").look()
    appdata.GenreChoices(past.paths.data).set("Ska", "-")
    who = {f"{g} {i}".replace(" ", "_"): [g] for g in ("dub", "emo", "ska", "trap", "punk rock") for i in (1, 2)}
    for g in range(12):                      # enough bigger genres that the small ones aren't circles themselves
        past.of(f"style {g}", "Seed A", 5, "hits")
    past.look()
    m = suggest(past, **who)
    assert [(t.name, t.had) for t in m.tries] == [("Dub", 2)]            # trap has had 3; punk rock is punk


def test_one_scene_doesnt_fill_the_list_or_the_suggestions(past):
    a, b = [n for n in hits(past)[:2]]                                   # a jazz hit and a house hit
    jazz = [f"J{i}" for i in range(20)]
    web = Similar({a: jazz, b: ["H1", "H2"], hits(past)[2]: jazz})       # the jazz ones are found twice: more points
    maps.find(past.paths, past.fb, web, DAY)
    assert set(list(maps.similar(past.paths))[:4]) == {"j0", "h1", "j1", "h2"}
    know(past, J0=["bebop", "jazz"], J1=["bebop", "jazz"], J2=["swing", "jazz"], J3=["swing", "jazz"], H1=["gqom", "house"],
         H2=["gqom", "house"])
    m = look(past)
    assert "Gqom" in {t.name for t in m.tries[:2]}
    assert [t.near[0] for t in m.tries[:2]] != ["Jazz", "Jazz"] and len(m.tries) == 3


def test_a_list_made_the_old_way_is_made_again(past):
    safeio.write_json(past.paths.cache / maps.FILE, {"date": DAY.isoformat(), "artists": {}})
    assert maps.similar(past.paths) is None and maps.due(past.paths, past.fb, DAY)


def test_two_names_for_the_same_artists_are_one_suggestion_and_doubtful_artists_are_left_out(past):
    who = {f"A{i}": ["ethio-jazz", "ethiopian music"] for i in range(3)} | {f"B{i}": ["gqom"] for i in range(3)}
    assert len(suggest(past, **who).tries) == 2
    safeio.write_json(past.paths.cache / "verdicts.json", {"b0#77": {"verdict": "unverified"}, "b1": {}})     # a run turned them away
    assert "b0" not in maps.wanted(past.paths, past.fb)                  # so their genres aren't looked up either
    maps.find(past.paths, past.fb, Similar({hits(past)[0]: list(who)}), DAY)
    assert "b0" not in maps.similar(past.paths) and "b2" in maps.similar(past.paths)
    m = look(past)
    assert len(m.tries) == 1 and m.tries[0].name in ("Ethio-jazz", "Ethiopian music")


def test_no_suggestions_before_there_are_hits(tmp_path):
    p = ByGenre(tmp_path)
    p.of("jazz", "Seed A", 2, "hits").of("jazz", "Seed A", 4, "heard").look()
    assert not maps.due(p.paths, p.fb, DAY) and look(p).tries == [] and not look(p).looking


# ---- discovery paths -------------------------------------------------------------------------------------------

def test_paths_put_each_artist_in_one_place(tmp_path):
    p = ByGenre(tmp_path)
    p.of("jazz", "Seed A", 1, "hits").look()
    first = next(iter(p.fb.data["artists"].values()))["name"]
    p.of("jazz", first, 9, "hits").of("jazz", "Seed B", 2, "nope").look()
    m = look(p)
    assert [(m.artists[k].name, n, h) for k, n, h in m.roots] == [("Seed A", 10, 10), ("Seed B", 2, 0)]
    assert m.children["seeda"] == [norm(first)] and len(m.children[norm(first)]) == 9
    assert m.artists["seeda"].state == "own" and m.note.title == f"{first} is a hit that keeps leading to more"
    assert m.note.text == "All 9 artists they led to were hits too."


def test_a_circle_of_artists_doesnt_hang(tmp_path):
    p = ByGenre(tmp_path)
    p.of("jazz", "Seed A", 1, "hits").look()
    k, a = next(iter(p.fb.data["artists"].items()))
    p.of("jazz", a["name"], 1, "hits").look()
    m = maps.Maps(artists={x: maps.Artist(x, x, "hits", via=[y]) for x, y in (("a", "b"), ("b", "a"), ("c", "d"))}
                  | {"d": maps.Artist("d", "d", "hits")})
    maps._paths(m, {x: {"recommended": ["2026-12-01"]} for x in "abcd"})
    assert m.children == {"d": ["c"]}                                    # d's own start isn't known: it begins a path


# ---- looking things up in the background -----------------------------------------------------------------------

@pytest.fixture
def win(app, tmp_path):  # noqa: F811
    from test_app import ctx_for, home
    from test_schedule import NOW, FakeTray

    from music_scout.app.window import MainWindow
    from music_scout.feedback import FeedbackStore
    ctx = ctx_for(home(tmp_path, "h"))
    p = ByGenre(tmp_path / "past")
    p.paths = ctx.paths
    for d in (ctx.paths.data, ctx.paths.reports, ctx.paths.cache):
        d.mkdir(parents=True, exist_ok=True)
    p.fb = FeedbackStore(ctx.paths.data / "scout_log.json")
    p.of("drum and bass", "Seed A", 18, "hits").of("indie rock", "Seed B", 14, "nope").of("jazz", "Seed A", 5, "hits").look()
    p.fb.save()
    w = MainWindow(ctx, make_tray=FakeTray)
    w.background.clock = lambda: NOW
    w.ctx.prefs.play_check = False
    w.past = p
    w.resize(1280, 900)
    w.show()
    yield w
    w._quitting = True
    w.close()


def test_the_background_finds_similar_artists_after_your_own_genres(win, app):  # noqa: F811
    from test_schedule import NOW
    order, bg = [], win.background
    path = win.ctx.paths.cache / genres.FILE
    all_ = json.loads(path.read_text("utf-8"))
    last = list(all_)[-1]
    safeio.write_json(path, {k: f for k, f in all_.items() if k != last})

    def look_up(ctx, wanted, should_stop, **kw):
        order.append(sorted(wanted.values())[:2] if len(wanted) == 2 else "mine")
        know(win.past, **{n: ["gqom"] for n in wanted.values() if n.startswith("New")})
        f = json.loads(path.read_text("utf-8"))
        safeio.write_json(path, f | {last: all_[last]})
        return {"looked": 1, "left": 0, "failed": False}

    def find(ctx, should_stop, **kw):
        order.append("find")
        fb = appdata.open_feedback(ctx.paths)[0]
        return maps.find(ctx.paths, fb, Similar({maps.starts(ctx.paths, fb, NOW.date())[0]: ["New1", "New2"]}), NOW.date())

    bg._look_up, bg._find_similar = look_up, find
    assert bg.start_genres()
    pump(app, lambda: len(order) >= 3 and bg.genre_worker is None)
    assert order == ["mine", "find", ["New1", "New2"]]
    pump(app, seconds=1)
    assert len(order) == 3 and not bg.start_genres()                     # done: nothing more today


def test_the_search_waits_after_a_failure_and_never_raises(win, app, monkeypatch):  # noqa: F811
    from music_scout.app import job
    bg = win.background
    bg._find_similar = lambda ctx, should_stop, **kw: {"looked": 0, "left": 0, "failed": True}
    assert bg.start_genres()
    pump(app, lambda: bg.genre_worker is None)
    assert not bg.start_genres() and bg.genres_after is not None
    services = lambda *a, **kw: SimpleNamespace(dates=Similar({}))       # noqa: E731
    assert job.try_list_job(win.ctx, today=DAY, make_services=services)["looked"] == 1
    assert "error" in job.try_list_job(win.ctx, make_services=lambda *a, **kw: 1 / 0)
    monkeypatch.setattr(job, "run_going", lambda paths: True)
    assert job.try_list_job(win.ctx, make_services=services) == {"busy": True}


def test_one_failure_waits_a_minute_and_only_a_row_of_them_waits_longer(page, win, app):  # noqa: F811
    from test_schedule import NOW
    from PySide6.QtWidgets import QLabel
    bg, now, answers = win.background, [NOW], []
    bg.clock = lambda: now[0]
    path = win.ctx.paths.cache / genres.FILE
    safeio.write_json(path, {k: f for k, f in json.loads(path.read_text("utf-8")).items() if k not in ("new1", "new2")})
    bg._look_up = lambda ctx, wanted, should_stop, **kw: answers.pop(0)

    def wait(**out):
        answers.append({"looked": 1, "left": 2, "failed": True, **out})
        assert bg.start_genres()
        pump(app, lambda: bg.genre_worker is None)
        minutes = (bg.genres_after - now[0]).seconds / 60
        assert not bg.start_genres()
        now[0] = bg.genres_after
        return minutes
    assert wait() == 1
    now[0] -= dt.timedelta(seconds=30)
    page.refresh()
    assert any("A service didn't answer. Trying again around" in w.text() for w in page.side.findChildren(QLabel))
    now[0] += dt.timedelta(seconds=30)
    assert [wait(), wait(), wait()] == [5, 15, 15]
    assert wait(looked=6) == 1                                           # five worked first: it's that artist, not the service


# ---- in the window ---------------------------------------------------------------------------------------------

@pytest.fixture
def page(win, app):  # noqa: F811
    from test_schedule import NOW
    fb = appdata.open_feedback(win.ctx.paths)[0]
    first = maps.starts(win.ctx.paths, fb, NOW.date())[0]
    safeio.write_json(win.ctx.paths.cache / maps.FILE, {"date": NOW.date().isoformat(), "list": maps.LIST, "artists": {
        f"new{i}": {"name": f"New & {i}", "score": 1 - i / 9, "via": [first]} for i in range(3)}})
    know(win.past, New0=["gqom"], New1=["gqom"], New2=["gqom"])
    win.go("maps")
    pump(app, seconds=0.3)                                               # laid out
    return win.pages["maps"]


@pytest.fixture
def opened(monkeypatch):
    from music_scout.app import maps_page
    urls = []
    monkeypatch.setattr(maps_page, "open_link", urls.append)
    return urls


def click(widget, at):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    QTest.mouseMove(widget, at.toPoint())
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton, pos=at.toPoint())


def test_zoom_in_for_the_artists_and_out_for_the_genres(page, app, opened):  # noqa: F811
    from PySide6.QtCore import QPointF
    m = page.map
    names = m._names()
    assert m.zoom == 1 and not m.close and names[-1] == "Gqom" and page.legend.on == 0 and not m.out.isEnabled()
    i = names.index("Drum and bass")
    click(m, m._circle(i)[0])                                            # a genre: go there
    assert m.close and page.legend.on == 1 and page.info.text() == "Drum and bass: 18 of 18 artists were hits."
    assert (m._circle(i)[0] - QPointF(m.width() / 2, m.height() / 2)).manhattanLength() < 4 and not opened
    a, at = m._dots(i)[3]
    click(m, at)                                                         # an artist: open them
    assert opened == [a.link] and page.info.text().startswith(f"{a.name}: hit. Drum and bass. Because you like Seed A.")
    m.repaint()
    box, what = next((b, w) for b, w in m._written if w[0] == "artist" and w[1].key != a.key)
    click(m, box.center())                                               # the name works as well as the dot
    assert opened[1:] == [what[1].link]
    m.show_all()
    m.repaint()
    click(m, next(b for b, w in m._written if w == ("genre", i)).center())
    assert m.close and len(opened) == 2                                  # so does a genre's name
    m.show_all()
    assert m.zoom == 1 and page.legend.on == 0 and "to zoom" in page.info.text()
    spot = QPointF(m.width() * .3, m.height() * .3)
    m.zoom_by(1.5, spot)
    before = m._xy(100, 100)
    m.zoom_by(2, spot)
    after = m._xy(100, 100)
    assert abs((after - spot).x() - 2 * (before - spot).x()) < 1         # what's under the pointer stays there
    m.zoom_by(1000)
    assert not m.into.isEnabled() and not m.grab().isNull()
    m.zoom_by(1e-6)
    assert m.zoom == 1 and (m.cx, m.cy) == (.5, .5)


def test_pointing_at_things_never_changes_the_size_of_the_map(page, win, app):  # noqa: F811
    for width in (1280, 800):
        win.resize(width, 800)
        pump(app, seconds=0.2)
        sizes = set()
        for words in ("", "x", page.info.text(), "many words " * 40):
            page.map.said.emit(words)
            pump(app, seconds=0.05)
            sizes.add(page.map.size().toTuple())
        assert len(sizes) == 1


def test_dragging_moves_the_map_and_opens_nothing(page, app, opened):  # noqa: F811
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest
    m = page.map
    m.go_to("Drum and bass")
    was, left = m.cx, Qt.MouseButton.LeftButton
    at = m._dots(m._names().index("Drum and bass"))[0][1].toPoint()
    QTest.mousePress(m, left, pos=at)
    for x in (20, 60):
        QTest.mouseMove(m, at + QPoint(x, 0))
    QTest.mouseRelease(m, left, pos=at + QPoint(60, 0))
    assert m.cx < was and not opened and m.close
    cx = m.cx
    QTest.keyClick(m, Qt.Key.Key_Right)
    assert m.cx > cx
    QTest.keyClick(m, "0")
    assert m.zoom == 1


def test_the_wheel_zooms_until_there_is_nothing_left_to_zoom_out_of(page):
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent

    def turn(y):
        e = QWheelEvent(QPointF(50, 50), QPointF(50, 50), QPoint(), QPoint(0, y), Qt.MouseButton.NoButton,
                        Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        page.map.wheelEvent(e)
        return e.isAccepted()
    assert turn(120) and page.map.zoom > 1 and turn(-240) and page.map.zoom == 1
    assert not turn(-120)                                                # the page scrolls instead


def test_genres_to_try_on_the_side(page, app):  # noqa: F811
    from PySide6.QtWidgets import QLabel, QPushButton
    texts = [w.text() for w in page.side.findChildren(QLabel)]
    names = next(t for t in texts if "<a href" in t)
    assert '<a href="https://open.spotify.com/search/New%20%26%200/artists">New &amp; 0</a>' in names
    assert any(t.startswith("Close to ") for t in texts) and any("haven't been through the human-made check" in t for t in texts)
    next(b for b in page.side.findChildren(QPushButton) if b.text() == "Gqom").click()
    assert page.map.close and page.info.text().startswith("Gqom: a genre to try, close to ")


def test_the_side_says_how_far_the_search_is(page, win):
    from PySide6.QtWidgets import QLabel
    path = win.ctx.paths.cache / genres.FILE
    safeio.write_json(path, {k: f for k, f in json.loads(path.read_text("utf-8")).items() if k not in ("new1", "new2")})
    page.refresh()
    assert any(": 1 of 3 similar artists so far" in w.text() for w in page.side.findChildren(QLabel))


def test_the_tree_opens_artists_and_folds_the_rest(page, app, opened):  # noqa: F811
    page.which.buttons["paths"].click()
    pump(app, seconds=0)
    t = page.tree
    assert page.sum.text() == "Seed A led to 23 artists, directly or through others: 23 were hits"
    assert [r[3] for r in t.rows] == ["+ 23 artists: 23 hits", "Seed A"] and not page.g_panel.isVisible()
    high = t.height()
    click(t, t._dot(t.rows[0]))
    assert len(t.rows) == 25 and t.height() > high and t.rows[0][3].startswith("− Hide") and page.scroll.height() >= t.height()
    click(t, t._dot(t.rows[1]))
    click(t, t._dot(t.rows[-1]))
    assert opened == [page._maps.artists[t.rows[1][2]].link, maps.link("Seed A")]
    page.refresh()
    assert len(t.rows) == 25                                             # still open after a refresh
    page._buttons["seedb"].click()
    assert page.sum.text().startswith("Seed B led to 14 artists") and len(t.rows) == 2 and not t.grab().isNull()


def test_maps_fit_any_window(page, win, app):  # noqa: F811
    from music_scout.app.theme import PRESETS, Appearance
    for size, width in ((150, 900), (100, 1280), (100, 760)):
        win.preview_appearance(Appearance(colours=PRESETS["Light"], size=size), now=True)
        win.resize(width, 700)
        for tab in ("genres", "paths"):
            page.which.buttons[tab].click()
            pump(app, seconds=0)
            assert page.widget().minimumSizeHint().width() <= page.viewport().width(), (size, width, tab)
            assert not page.grab().isNull()


def test_maps_before_the_first_playlist(app, tmp_path):  # noqa: F811
    from test_app import ctx_for, home

    from music_scout.app.window import MainWindow
    w = MainWindow(ctx_for(home(tmp_path, "h")))
    w.show()
    w.go("maps")
    page = w.pages["maps"]
    assert page.msg.text().startswith("No playlists yet") and not page.which.isVisible() and not page.g_panel.isVisible()
    w._quitting = True
    w.close()
