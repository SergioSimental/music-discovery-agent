"""More or less of a genre, and the Discogs styles for artists with only a broad label."""
import datetime as dt
from types import SimpleNamespace

import pytest
from test_genres import DAY, INDIE, JAZZ, Answers, ELECTRONIC, Sources, app, facts, pump, win  # noqa: F401
from test_scout import QUIET, FakeMB, FakeSource, FakeSpotify

from music_scout import appdata, genres, safeio
from music_scout.http import ServiceUnavailable
from music_scout.pipeline import MORE_PER_GENRE, Settings, run
from music_scout.report import write_report
from music_scout.sources import Discogs
from music_scout.util import norm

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

def test_the_choices_file(tmp_path):
    c = appdata.GenreChoices(tmp_path)
    assert c.read() == ({}, {}) and not c.path.exists()
    c.set("R&B", "+")
    c.set("Indie rock", "+")
    c.set("Indie rock", "-")
    assert c.read() == ({norm("R&B"): "R&B"}, {"indierock": "Indie rock"})
    assert "# Genres you want more or less of" in c.path.read_text("utf-8")
    c.set("R&B", None)
    assert c.read()[0] == {}
    c.reset()
    c.reset()
    assert c.read() == ({}, {})
    assert [genres.inline(g) for g in ("Cumbia", "UK garage", "R&B", "MPB", "Drum and bass")] == \
        ["cumbia", "UK garage", "R&B", "MPB", "drum and bass"]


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


def test_the_report_and_today_say_so(tmp_path):
    from music_scout.appdata import parse_report
    res = picks(tmp_path, {i: "cumbia" for i in range(50, 60)}, more=["Cumbia"])
    path = write_report(res, tmp_path / "r.md", dt.date(2026, 12, 9), None)
    assert path.read_text("utf-8").count("- You asked for more cumbia") == 2
    rows = parse_report(path.read_text("utf-8")).picks
    assert [r.asked for r in rows].count("cumbia") == 2 and all(r.because for r in rows)
    pytest.importorskip("PySide6")
    from music_scout.app.pages import _because_text
    assert _because_text(next(r for r in rows if r.asked)).endswith("\nYou asked for more cumbia")


# ---- in the window ---------------------------------------------------------------------------------------------

def test_less_same_more_in_the_window(win, app):  # noqa: F811
    win.go("insights")
    page = win.pages["insights"]
    page.which.buttons["genres"].click()
    pump(app, seconds=0)
    choices = appdata.GenreChoices(win.ctx.paths.data)
    chart, early, row = page.on_chart, page.early, lambda n: page._genres[(n, False)][1]
    want = chart.detail.want.buttons
    assert want[""].isChecked() and not chart.asked_box.isVisible() and chart.detail.hint.text() == "Picked as usual."
    want["+"].click()
    assert choices.read()[0] == {norm(ELECTRONIC): ELECTRONIC} and row(ELECTRONIC).mark == "More"
    assert "move up" in chart.detail.hint.text() and chart.detail.title.text() == ELECTRONIC
    row(INDIE).click()
    assert want[""].isChecked()                                          # each genre has its own
    want["-"].click()
    pump(app, seconds=0)
    assert row(INDIE).mark == "Less" and row(INDIE).name_room >= row(INDIE).rooms()[0]
    page.which.buttons["early"].click()
    early.detail.want.buttons["+"].click()
    assert row(JAZZ).mark == "More" and want["-"].isChecked()            # the other tab keeps its own
    pump(app, seconds=0)
    assert early.asked_box.isVisible() and early.asked.text() == chart.asked.text() == \
        f"More: {ELECTRONIC}, {JAZZ}. Less: {INDIE}. Used from your next run."
    page._genres[("Electronic", True)][1].click()
    assert not early.detail.want.isVisible() and "too broad" in early.detail.hint.text()
    page.reset_genres()
    assert choices.read() == ({}, {}) and not early.asked_box.isVisible() and row(INDIE).mark == ""


def test_the_client_id_and_token_are_hidden(win, app, monkeypatch):  # noqa: F811
    from PySide6.QtWidgets import QLineEdit

    from music_scout.app.job import DISCOGS_KEY
    win.go("settings")
    page = win.pages["settings"]
    hidden = lambda: page.client_id.echoMode() == QLineEdit.EchoMode.Password       # noqa: E731
    assert hidden() and page.show_id.text() == "Show" and not page.dc_token.isVisible()
    page.show_id.click()
    assert not hidden() and page.show_id.text() == "Hide"
    page.refresh()
    assert hidden()                                                      # hidden again next time you come here
    from PySide6.QtWidgets import QInputDialog
    monkeypatch.setattr(QInputDialog, "getText", lambda *a: ("secret-token", True))
    bg, win.background.styles_after = win.background, DAY
    page._set_discogs()
    assert win.ctx.vault.get(DISCOGS_KEY) == "secret-token" and bg.styles_after is None    # genres are asked for right away
    win.background = None                                                # a window without the background checks
    page._set_discogs()
    win.background = bg
    assert page.dc_token.isVisible() and set(page.dc_token.text()) == {"•"} and page.dc_token.isReadOnly()
