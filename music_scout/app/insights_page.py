"""Insights: what your past playlists say, and the two things you can change here: which of your artists Music
Scout starts from, and which genres you want more or less of."""
from __future__ import annotations

import datetime as dt
import html

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QBoxLayout, QHBoxLayout, QMessageBox, QSizePolicy, QVBoxLayout, QWidget

from .. import appdata, genres, insights
from ..util import norm
from .chart import FansChart, GenreCard, GenreRow, Legend, SplitBar
from .pages import Page
from .qtbits import Elided, FitButton, FlowBox, ResponsiveGrid, button, card, clear_layout, frame, label
from .returning import Tabs

PARTS = (("hits", "hits"), ("some_interest", "some"), ("heard", "heard"), ("unheard", "unheard"),
         ("removed", "removed"))
LEGEND = [("hits", "Hits"), ("some_interest", "Some interest"), ("heard", "Heard, no reaction"),
          ("unheard", "Not heard yet"), ("removed", "Removed or not for me")]
HINTS = {"More": "These artists move up when Music Scout picks.", "": "Picked as usual.",
         "Less": "These artists move down. A very good match can still get in."}
LED_SHOWN = 4           # artists that led to a genre
NAMES_SHOWN = 12
GENRES_SHOWN = 13       # rows before "Show more"
EARLY_SHOWN = 12
EARLY = "Too early to judge"
ANY_WIDTH = 16777215


def _parts(t: insights.Tally) -> list[tuple[str, int]]:
    return [(part, getattr(t, name)) for part, name in PARTS]


def _words(t: insights.Tally) -> str:
    said = [f"{t.hits} hit{'s' if t.hits != 1 else ''}"]
    said += [f"{n} {word}" for n, word in ((t.some, "some interest"), (t.heard, "heard with no reaction"),
                                           (t.unheard, "not heard yet"), (t.removed, "removed or not for me")) if n]
    return f"{t.n} artist{'s' if t.n != 1 else ''}: " + ", ".join(said)


def _needs(g: insights.Genre) -> str:
    """What a genre that's too early to judge is waiting for."""
    left, no_reason = insights.JUDGE_AFTER - g.reactions, g.removed - g.nope
    yes = [f"{n} {word}" for n, word in ((g.hits, "hit" if g.hits == 1 else "hits"), (g.some, "some interest"),
                                         (g.nope, "not for me")) if n]
    no = [f"{n} {word}" for n, word in ((g.heard, "heard, no reaction"), (g.unheard, "not heard yet"),
                                        (no_reason, "removed, no reason given")) if n]
    said = [f"<b>Needs {left} more reaction{'s' if left != 1 else ''} to join the chart.</b>",
            f"Counts so far: {'; '.join(yes) or 'nothing'}."]
    if no:
        said.append(f"Doesn't count: {'; '.join(no)}.")
    if no_reason:
        said.append("Say why you removed them in Likes and dislikes, and they may count too.")
    return " ".join(said)


class TakeawayBox(QWidget):
    """The conclusion above a chart: one bold line, then what to do about it."""

    def __init__(self):
        super().__init__()
        self.setObjectName("plain")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.box, inner = frame("okBox", spacing=2, margins=(12, 8, 12, 8))
        self.title, self.text = label("", "rowName"), label("", rich=True)
        inner.addWidget(self.title)
        inner.addWidget(self.text)
        lay.addWidget(self.box)

    def show_takeaway(self, t: insights.Takeaway) -> None:
        self.title.setText(t.title)
        said = html.escape(t.text)
        for lead in ("Try:", "Leave the cutoff off:", "Leave the cutoff:"):
            said = said.replace(lead, f"<b>{lead}</b>")
        self.text.setText(said)
        name = "okBox" if t.clear else "inner"       # only a real finding gets the green box
        if self.box.objectName() != name:
            self.box.setObjectName(name)
            self.box.style().unpolish(self.box)
            self.box.style().polish(self.box)


class GenreDetails(QWidget):
    """The genre you clicked: more or less of it, its artists, and who led to them."""

    def __init__(self, page):
        super().__init__()
        self.page, self.key = page, ("", False)          # key: (name, broad label or not)
        self.setObjectName("plain")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        box, lay = frame("inner", spacing=8, margins=(14, 12, 14, 12))
        outer.addWidget(box)
        ask = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        ask.setSpacing(12)
        self.title = label("", "rowName")
        ask.addWidget(self.title)
        self.want = Tabs(page, [("-", "Less"), ("", "Same"), ("+", "More")])
        self.want.setAccessibleName("How much of this genre")
        self.want.changed.connect(lambda v: page.want(self.key[0], v))
        ask.addWidget(self.want)
        self.hint = label("", "small")
        ask.addWidget(self.hint, 1)
        lay.addLayout(ask)
        page.reflow(ask, 80)
        self.need = label("", rich=True)
        lay.addWidget(self.need)
        halves = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        halves.setSpacing(28)
        self.names = label("", rich=True)
        self.names.setAlignment(Qt.AlignmentFlag.AlignTop)
        halves.addWidget(self.names, 1)
        led = QWidget()
        led.setObjectName("plain")
        ll = QVBoxLayout(led)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(6)
        ll.addWidget(label("Who led to them", "rowName"))
        self.led = QVBoxLayout()
        self.led.setSpacing(6)
        ll.addLayout(self.led)
        self.more = label("", "small")
        ll.addWidget(self.more)
        ll.addStretch(1)
        halves.addWidget(led, 1)
        lay.addLayout(halves)
        page.reflow(halves, 90)

    def show_genre(self, key: tuple[str, bool], g: insights.Genre, mark: str) -> None:
        self.key, name = key, key[0]
        self.title.setText(name)
        self.want.setVisible(not key[1])
        self.want.set({"More": "+", "Less": "-"}.get(mark, ""))
        self.hint.setText("This label is too broad to ask for more or less of." if key[1] else HINTS[mark])
        self.need.setText("" if key[1] or g.judged else _needs(g))
        self.need.setVisible(bool(self.need.text()))

        def line(state: str, one: str, many: str) -> str:
            who = g.names.get(state, [])
            if not who:
                return ""
            said = html.escape(", ".join(who[:NAMES_SHOWN]))
            more = f" and {len(who) - NAMES_SHOWN} more" if len(who) > NAMES_SHOWN else ""
            return f"<p style='margin: 0 0 6px 0'><b>{len(who)} {one if len(who) == 1 else many}:</b> {said}{more}</p>"
        self.names.setText("".join(line(*s) for s in (
            ("hits", "hit", "hits"), ("some", "some interest", "some interest"),
            ("removed", "removed or not for me", "removed or not for me")))
            or "No reactions yet.")
        clear_layout(self.led)
        shown, wide = g.led[:LED_SHOWN], self.fontMetrics().averageCharWidth() * 20
        most, counts = max((s.n for s in shown), default=1), []
        for s in shown:
            w = QWidget()
            w.setObjectName("plain")
            row = QHBoxLayout(w)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(10)
            who = Elided(s.name)
            who.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            who.setMinimumWidth(40)
            who.setMaximumWidth(wide)
            row.addWidget(who, 3)
            row.addWidget(SplitBar(self.page.win, _parts(s), most, height=12, text=_words(s)), 4)
            count = label(f"{s.hits} of {s.n} hits", "small", wrap=False)
            count.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            counts.append(count)
            row.addWidget(count)
            self.led.addWidget(w)
        for c in counts:
            c.setMinimumWidth(max(o.sizeHint().width() for o in counts))
        more = len(g.led) - len(shown)
        self.more.setText((f"And {more} more. " if more > 0 else "") + "Someone found through two artists counts for both."
                                if shown else "Not in your reports.")


class GenreTab:
    """What the two genre tabs share: a panel with a message, what you've asked for, and the details."""

    def __init__(self, page, title: str, sub: str):
        self.panel, lay = page._panel(title, sub)
        self.msg = label("", "muted")
        lay.addWidget(self.msg)
        self.part = QWidget()
        self.part.setObjectName("plain")
        lay.addWidget(self.part)
        self.inner = QVBoxLayout(self.part)
        self.inner.setContentsMargins(0, 0, 0, 0)
        self.inner.setSpacing(8)
        self.asked_box, al = frame("inner", spacing=12, margins=(12, 6, 12, 6), vertical=False)
        self.asked = label("")
        al.addWidget(self.asked, 1)
        reset = button("Reset", slot=page.reset_genres, tip="Pick every genre as usual again")
        reset.setAccessibleName("Reset: pick every genre as usual again")
        al.addWidget(reset)
        self.inner.addWidget(self.asked_box)
        self.detail = GenreDetails(page)          # each tab says where it goes

    def show_state(self, msg: str, anything: bool, asked: str) -> None:
        self.msg.setText(msg)
        self.msg.setVisible(bool(msg))
        self.part.setVisible(anything)
        self.asked.setText(asked)
        self.asked_box.setVisible(bool(asked))


class InsightsPage(Page):
    def __init__(self, win):
        super().__init__(win, "Insights", "What your playlists say about your taste, and what works best as a starting point.")
        c1, self.c1v, self.c1s = card("Hits so far", "–")
        c2, self.c2v, self.c2s = card("Best starting point", "–")
        c3, self.c3v, self.c3s = card("Your typical hit", "–")
        self.cards = ResponsiveGrid([c1, c2, c3], 22, max_cols=3, spacing=6)
        self.body.addWidget(self.cards)
        self.which = Tabs(self, [("artists", "Artists"), ("genres", "Genres"), ("early", EARLY), ("playlists", "Playlists")])
        self.which.changed.connect(self._switch)
        self.body.addWidget(self.which)
        self.msg = label("", "muted")
        self.body.addWidget(self.msg)

        self.charts = QWidget()
        self.charts.setObjectName("plain")
        col = QVBoxLayout(self.charts)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(16)

        first, fl = self._panel("Which of your artists lead to hits",
                                "The artists each one led to. Someone found through two artists counts for both.")
        self.t_starts = TakeawayBox()
        fl.addWidget(self.t_starts)
        fl.addWidget(Legend(win, LEGEND))
        self.best_head = label("Most hits", "rowName")
        fl.addWidget(self.best_head)
        self.best = QVBoxLayout()
        self.best.setSpacing(8)
        fl.addLayout(self.best)
        self.worst_head = label("More “Not for me” than hits", "rowName")
        fl.addWidget(self.worst_head)
        self.worst_note = label("Music Scout finds new artists by looking for ones similar to artists you play. You can "
                                "turn that off for any of these. Nothing changes in Spotify.", "small")
        fl.addWidget(self.worst_note)
        self.worst = QVBoxLayout()
        self.worst.setSpacing(8)
        fl.addLayout(self.worst)
        fl.addWidget(label(f"Only artists with at least {insights.JUDGE_AFTER} reactions are listed. A reaction is a hit, "
                           "some interest, or an artist you marked “Not for me”.", "small"))
        self.open_note = label("", "small")
        fl.addWidget(self.open_note)
        col.addWidget(first)
        for panel in self._genre_panels(win):
            col.addWidget(panel)

        second, sl = self._panel("Your own taste or past hits", "Which half of the balance works better for you.")
        self.t_balance = TakeawayBox()
        sl.addWidget(self.t_balance)
        self.halves = QVBoxLayout()
        self.halves.setSpacing(6)
        sl.addLayout(self.halves)
        sl.addStretch(1)
        third, tl = self._panel("How well known your hits are",
                                "Artists by number of fans. The number on top is how many were hits.")
        self.t_fans = TakeawayBox()
        tl.addWidget(self.t_fans)
        self.fans = FansChart(win)
        tl.addWidget(self.fans)
        tl.addWidget(Legend(win, [("hits", "Hits"), ("heard", "All others")]))
        tl.addStretch(1)
        row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        row.setSpacing(16)
        row.addWidget(second, 1)
        row.addWidget(third, 1)
        col.addLayout(row)
        self.reflow(row, 110)
        self._on = {"artists": [first], "genres": [self.on_chart.panel], "early": [self.early.panel],
                    "playlists": [second, third]}                  # tab -> its panels
        self._switch("artists")
        self.body.addWidget(self.charts)
        self.body.addStretch(1)
        self._always = len(self._reflows)       # the rows added by each refresh come after these

    def _switch(self, tab: str) -> None:
        self.which.set(tab)
        for name, panels in self._on.items():
            for w in panels:
                w.setVisible(name == tab)

    def _genre_panels(self, win) -> tuple[QWidget, QWidget]:
        """The chart, and on a tab of its own what isn't on it (yet)."""
        a = self.on_chart = GenreTab(self, "Hits by genre", "From MusicBrainz, or Discogs when it has none. Click a genre to "
                                     "see its artists and to ask for more or less of it.")
        self.t_genres = TakeawayBox()
        a.inner.insertWidget(0, self.t_genres)
        self.genre_legend = Legend(win, LEGEND)
        a.inner.addWidget(self.genre_legend)
        self.genre_rows = QVBoxLayout()
        self.genre_rows.setSpacing(2)
        a.inner.addLayout(self.genre_rows)
        self.genre_all = button("", slot=self._show_all)
        a.inner.addWidget(self.genre_all, 0, Qt.AlignmentFlag.AlignLeft)
        a.inner.addWidget(a.detail)
        self.genre_unknown = label("", "small")
        a.inner.addWidget(self.genre_unknown)

        b = self.early = GenreTab(self, EARLY, f"A genre joins the chart after {insights.JUDGE_AFTER} reactions. A "
                                  "reaction is a hit, some interest, or an artist you marked “Not for me”.")
        self.early_cards = QVBoxLayout()
        self.early_cards.setSpacing(6)
        b.inner.addLayout(self.early_cards)
        self.genre_broad = FlowBox()
        b.inner.addWidget(self.genre_broad)
        b.inner.addWidget(b.detail)              # last: it changes height, and what you click must stay where it is
        self._genres = {}                        # (name, broad label or not) -> (insights.Genre, its button, its tab)
        self._every_genre = False                # Show more was pressed
        return a.panel, b.panel

    @staticmethod
    def _panel(title: str, sub: str):
        f, lay = frame("panel", spacing=8)
        f.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        lay.addWidget(label(title, "h2"))
        lay.addWidget(label(sub, "small"))
        return f, lay

    # ---- rows -----------------------------------------------------------------------------------------------
    def _rows(self, into: QVBoxLayout, starts: list[insights.Start], most: int, buttons: bool = False) -> None:
        made = [self._row(into, s, most, buttons) for s in starts]
        # The same room for the words and buttons in every row, so the bars can be compared by eye.
        for column in zip(*made):
            widest = max((w.sizeHint().width() for w in column if w is not None), default=0)
            for w in column:
                if w is not None:
                    w.setProperty("wide", widest)       # only side by side: stacked, it takes what there is
                    w.setMinimumWidth(widest)

    def _row(self, into: QVBoxLayout, s: insights.Start, most: int, buttons: bool) -> tuple:
        """One starting artist. Returns its (count, button), either may be None."""
        w = QWidget()
        w.setObjectName("plain")
        row = QBoxLayout(QBoxLayout.Direction.LeftToRight, w)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        name = Elided(s.name + (" · past hit" if s.past_hit else ""))
        wide = self.fontMetrics().averageCharWidth() * 24
        row.addWidget(name)
        count, act = None, None
        if s.stopped:
            row.addWidget(label("Turned off. Music Scout doesn't look for artists similar to this one.", "muted"), 1)
            act = button("Undo", slot=lambda: self._undo(s),
                         tip=f"Look for artists similar to {s.name} again, from the next playlist")
            act.setAccessibleName(f"Undo: find artists like {s.name} again")
        else:
            row.addWidget(SplitBar(self.win, _parts(s), most, text=_words(s)), 1)
            count = label(f"<b>{s.hits}</b> hits, <b>{s.nope}</b> not for me" if buttons else
                          f"<b>{s.hits}</b> of {s.n} hits", wrap=False, rich=True)
            row.addWidget(count)
            if buttons:
                shown = s.name if len(s.name) <= 28 else "this one"
                act = FitButton([f"Stop finding artists like {shown}…", "Stop finding similar artists…", "Stop…"],
                                slot=lambda: self._stop(s))
        if act is not None:
            row.addWidget(act)
        into.addWidget(w)

        def narrow(on: bool) -> None:
            name.setSizePolicy(QSizePolicy.Policy.Ignored if on else QSizePolicy.Policy.Fixed,
                               QSizePolicy.Policy.Preferred)
            name.setMaximumWidth(ANY_WIDTH)
            name.setMinimumWidth(40)
            if not on:
                name.setFixedWidth(wide)
            if count is not None:
                count.setAlignment((Qt.AlignmentFlag.AlignLeft if on else Qt.AlignmentFlag.AlignRight)
                                   | Qt.AlignmentFlag.AlignVCenter)
            if act is not None:
                act.setMinimumWidth(0 if on else act.property("wide") or 0)
            row.setSpacing(4 if on else 12)
        narrow(False)

        def need() -> int:      # all of it side by side, and the panel's own margins
            others = [row.itemAt(i).widget() for i in range(1, row.count())]
            return wide + 40 + sum(12 + max(o.property("wide") or o.minimumWidth(), o.minimumSizeHint().width())
                                   for o in others)
        self.reflow(row, 90 if buttons else 60, narrow, need)
        return count, act

    def _half(self, title: str, t: insights.Tally) -> None:
        w = QWidget()
        w.setObjectName("plain")
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 6, 0, 0)
        lay.setSpacing(5)
        lay.addWidget(label(f"{html.escape(title)}: <b>{insights.pct(t.share)}</b> hits so far" if t.n else
                            f"{html.escape(title)}: no artists yet", rich=True))
        if t.n:
            lay.addWidget(SplitBar(self.win, _parts(t), t.n, height=20, text=_words(t)))
            lay.addWidget(label(_words(t), "small"))
        self.halves.addWidget(w)

    # ---- genres ---------------------------------------------------------------------------------------------
    def _show_genres(self, x: insights.Insights) -> None:
        held = next((k for k, (_, b, _) in self._genres.items() if b.hasFocus()), None)
        for lay in (self.genre_rows, self.early_cards, self.genre_broad.layout()):
            clear_layout(lay)
        self._genres = {}
        self._wants = more, less = appdata.GenreChoices(self.ctx.paths.data).read()
        said = [f"{word}: {', '.join(d.values())}." for word, d in (("More", more), ("Less", less)) if d]
        asked = " ".join(said + ["Used from your next run."]) if said else ""
        judged, early = [g for g in x.genres if g.judged], [g for g in x.genres if not g.judged]
        looking = ""
        if x.genre_left:
            looking = (f"Looking up genres: {x.total.n - x.genre_left} of {x.total.n} artists so far. This happens in the "
                       "background while Music Scout is open, and you can keep using it.")
        elif not x.genres and not x.broad:
            looking = "No genres were found for your artists yet."
        none = f"No genre has {insights.JUDGE_AFTER} reactions yet. “{EARLY}” shows how close they are."
        self.on_chart.show_state(looking or ("" if judged else none), bool(judged), asked)
        self.early.show_state(looking or ("" if early or x.broad else "Every genre is on the chart."),
                              bool(early or x.broad), asked)
        self.t_genres.show_takeaway(x.genre_note)
        self.t_genres.setVisible(not x.genre_left)       # the line above already says it's still looking
        most, rows = max((g.n for g in judged), default=1), []
        for g in judged:
            row = GenreRow(self.win, g.name, _parts(g), most, f"{g.hits} of {g.n} hits", _words(g), self._mark(g.name))
            self._add(self.genre_rows, self.on_chart, g, row)
            rows.append(row)
        for r in rows:
            r.rows = rows
            r.ensurePolished()
        for r in rows:
            r.fit()
        self._judged = rows
        self._limit_rows()
        note = f"An artist counts in up to {genres.MOST} genres, so these add up to more than your {x.total.n} artists."
        if x.no_genre:
            note += f" Nothing was found for {x.no_genre} artist{'s' if x.no_genre != 1 else ''}."
        self.genre_unknown.setText(note)
        self._show_early(early)
        self._show_broad(x.broad)
        for tab in (self.on_chart, self.early):
            mine = [k for k, (_, _, its) in self._genres.items() if its is tab]
            if mine:
                self._open_genre(tab.detail.key if tab.detail.key in mine else mine[0])
        if held in self._genres:
            self._genres[held][1].setFocus(Qt.FocusReason.TabFocusReason)

    def _add(self, into, tab: GenreTab, g: insights.Genre, b, broad: bool = False) -> None:
        key = (g.name, broad)
        b.clicked.connect(lambda _=False: self._open_genre(key))
        if into is not None:
            into.addWidget(b)
        self._genres[key] = (g, b, tab)

    def _show_early(self, early: list) -> None:
        """The genres that aren't on the chart yet, closest first."""
        if not early:
            return
        cards = []
        for g in early[:EARLY_SHOWN]:
            cards.append(GenreCard(self.win, g.name, g.reactions, insights.JUDGE_AFTER, _words(g), self._mark(g.name)))
            self._add(None, self.early, g, cards[-1])
        self.early_cards.addWidget(ResponsiveGrid(cards, 28, max_cols=4, spacing=4))
        rest = early[EARLY_SHOWN:]
        if rest:
            most = rest[0].reactions
            self.early_cards.addWidget(label(f"{len(rest)} more genre{'s have' if len(rest) != 1 else ' has'} " + (
                f"{most} reaction{'s' if most != 1 else ''}" + (" or fewer" if len(rest) > 1 else "") if most
                else "no reactions yet") + ".", "small"))

    def _show_broad(self, broad: list) -> None:
        """The labels too broad to be a genre, as small buttons after a heading."""
        self.genre_broad.setVisible(bool(broad))
        self.genre_broad.layout().addWidget(label("Only a broad label known", "rowName", wrap=False))
        for g in broad:
            b = button(f"{g.name} · {g.hits} of {g.n}".replace("&", "&&"), "genre", tip=_words(g))
            b.setAccessibleName(f"{g.name}. {_words(g)}")
            b.setCheckable(True)
            self._add(self.genre_broad.layout(), self.early, g, b, True)

    # ---- more or less of a genre
    def _mark(self, genre: str) -> str:
        more, less = self._wants
        return "More" if norm(genre) in more else "Less" if norm(genre) in less else ""

    def want(self, genre: str, value: str) -> None:
        choices = appdata.GenreChoices(self.ctx.paths.data)
        self.win.change_files("genres.txt", lambda: choices.set(genre, value or None))

    def reset_genres(self) -> None:
        self.win.change_files("genres.txt", appdata.GenreChoices(self.ctx.paths.data).reset)

    def _limit_rows(self) -> None:
        more = len(self._judged) - GENRES_SHOWN
        if more < 3:
            more = 0            # not worth a button: show them all
        for i, r in enumerate(self._judged):
            r.setVisible(self._every_genre or not more or i < GENRES_SHOWN)
        self.genre_all.setText("Show fewer" if self._every_genre else f"Show {more} more")
        self.genre_all.setVisible(more > 0)

    def _show_all(self) -> None:
        self._every_genre = not self._every_genre
        self._limit_rows()

    def _open_genre(self, key: tuple[str, bool]) -> None:
        g, _, tab = self._genres[key]
        for k, (_, b, its) in self._genres.items():
            if its is tab:
                b.setChecked(k == key)
        tab.detail.show_genre(key, g, "" if key[1] else self._mark(key[0]))

    # ---- showing --------------------------------------------------------------------------------------------
    def refresh(self) -> None:
        fb, why = appdata.open_feedback(self.ctx.paths)
        run = self.ctx.prefs.run
        x = insights.gather(self.ctx.paths, fb, dt.date.today(), run.max_listeners, run.balance) if fb else None
        if x is not None and not x.total.n:
            x, why = None, "No recommended artists yet: insights show here after your first playlist."
        self.msg.setText(why or "")
        self.msg.setVisible(bool(why))
        for w in (self.charts, self.which):
            w.setVisible(x is not None)
        self.cards.setVisible(self.win.appearance.show_cards and x is not None)
        del self._reflows[self._always:]
        for lay in (self.best, self.worst, self.halves):
            clear_layout(lay)
        if x is None:
            return
        t = x.total
        self.c1v.setText(f"{t.hits} of {t.n}")
        self.c1s.setText(", ".join(_words(t).split(": ", 1)[1].split(", ")[1:]) or "Every one a hit")
        self.c2v.setText(x.top.name if x.top else "–")
        self.c2s.setText(f"{x.top.hits} of the {x.top.n} artists it led to were hits" if x.top else "Not enough reactions yet")
        self.c3v.setText(f"{x.typical_fans:,} fans" if x.typical_fans is not None else "–")
        self.c3s.setText("Half of your hits have fewer" if x.typical_fans is not None else "")
        self.open_note.setText(
            f"{x.unanswered} removed artist{'s have' if x.unanswered != 1 else ' has'} no reason yet, so the conclusions "
            "here leave them out. You can say why in Likes and dislikes.")
        self.open_note.setVisible(bool(x.unanswered))
        self.t_starts.show_takeaway(x.starts)
        self._show_genres(x)
        self.t_balance.show_takeaway(x.balance)
        self.t_fans.show_takeaway(x.cutoff_note)
        most = max((s.n for s in x.best + x.worst), default=1)
        self._rows(self.best, x.best, most)
        self._rows(self.worst, x.worst, most, buttons=True)
        self.best_head.setVisible(bool(x.best))
        self.worst_head.setText("More “Not for me” than hits" if any(not s.stopped for s in x.worst) else "Turned off")
        for w in (self.worst_head, self.worst_note):
            w.setVisible(bool(x.worst))
        self._half("Through your own top artists", x.own)
        self._half("Through past hits", x.past)
        self.fans.set_data(list(insights.FAN_NAMES), [(b.hits, b.n) for b in x.fans], insights.FAN_EDGES, x.cutoff,
                           f"Your cutoff: {x.cutoff:,}" if x.cutoff else "")
        self.apply_reflow()

    # ---- turning an artist off and on -----------------------------------------------------------------------
    def _stop(self, s: insights.Start) -> None:
        box = QMessageBox(self)
        box.setWindowTitle("Music Scout")
        box.setTextFormat(Qt.TextFormat.RichText)
        name = html.escape(s.name)
        box.setText(f"<b style='font-size: 115%'>Stop finding artists like {name}?</b>")
        box.setInformativeText(
            f"<b>What changes:</b> Music Scout stops looking for artists similar to {name}, starting with your next "
            "playlist. Your next top artist is used instead."
            f"<br><br><b>What stays the same:</b> your Spotify library and past playlists. You can keep liking and "
            f"playing {name}.<br><br>You can undo this here at any time.")
        yes = box.addButton("Stop finding them", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        if box.clickedButton() is yes:
            self.turn_off(s.name)

    def turn_off(self, name: str) -> None:
        self.win.change_files("stop_similar.txt", lambda: appdata.StopSimilar(self.ctx.paths.data).add(name))

    def _undo(self, s: insights.Start) -> None:
        self.win.change_files("stop_similar.txt", lambda: appdata.StopSimilar(self.ctx.paths.data).remove(s.name))
