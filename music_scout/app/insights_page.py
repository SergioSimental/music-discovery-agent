"""Insights: what your past playlists say, and the two things you can change here: which of your artists Music
Scout starts from, and which genres you want more or less of."""
from __future__ import annotations

import datetime as dt
import html

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QBoxLayout, QHBoxLayout, QMessageBox, QSizePolicy, QVBoxLayout, QWidget

from .. import appdata, genres, insights
from ..util import norm
from .chart import FansChart, GenreRow, Legend, SplitBar
from .pages import Page
from .qtbits import Elided, FitButton, FlowBox, ResponsiveGrid, button, card, clear_layout, frame, label
from .returning import Tabs

PARTS = (("hits", "hits"), ("some_interest", "some"), ("heard", "heard"), ("unheard", "unheard"),
         ("removed", "removed"))
LEGEND = [("hits", "Hits"), ("some_interest", "Some interest"), ("heard", "Heard, no reaction"),
          ("unheard", "Not heard yet"), ("removed", "Removed")]
HINTS = {"More": "These artists move up when Music Scout picks.", "": "Picked as usual.",
         "Less": "These artists move down. A very good match can still get in."}
LED_SHOWN = 4           # artists that led to a genre
NAMES_SHOWN = 12
GENRES_SHOWN = 13       # rows before "Show more"
EARLY_SHOWN = 12
ANY_WIDTH = 16777215


def _parts(t: insights.Tally) -> list[tuple[str, int]]:
    return [(part, getattr(t, name)) for part, name in PARTS]


def _words(t: insights.Tally) -> str:
    said = [f"{t.hits} hit{'s' if t.hits != 1 else ''}"]
    said += [f"{n} {word}" for n, word in ((t.some, "some interest"), (t.heard, "heard with no reaction"),
                                           (t.unheard, "not heard yet"), (t.removed, "removed")) if n]
    return f"{t.n} artist{'s' if t.n != 1 else ''}: " + ", ".join(said)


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


class InsightsPage(Page):
    def __init__(self, win):
        super().__init__(win, "Insights", "What your playlists say about your taste, and what works best as a starting point.")
        c1, self.c1v, self.c1s = card("Hits so far", "–")
        c2, self.c2v, self.c2s = card("Best starting point", "–")
        c3, self.c3v, self.c3s = card("Your typical hit", "–")
        self.cards = ResponsiveGrid([c1, c2, c3], 22, max_cols=3, spacing=6)
        self.body.addWidget(self.cards)
        self.which = Tabs(self, [("artists", "Artists"), ("genres", "Genres"), ("playlists", "Playlists")])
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
                           "some interest, or an artist you removed and marked “Not for me”.", "small"))
        self.open_note = label("", "small")
        fl.addWidget(self.open_note)
        col.addWidget(first)
        genre = self._genre_panel(win)
        col.addWidget(genre)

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
        self._on = {"artists": [first], "genres": [genre], "playlists": [second, third]}     # tab -> its panels
        self._switch("artists")
        self.body.addWidget(self.charts)
        self.body.addStretch(1)
        self._always = len(self._reflows)       # the rows added by each refresh come after these

    def _switch(self, tab: str) -> None:
        self.which.set(tab)
        for name, panels in self._on.items():
            for w in panels:
                w.setVisible(name == tab)

    def _genre_panel(self, win) -> QWidget:
        panel, lay = self._panel("Hits by genre", "From MusicBrainz, or Discogs when it has none. Click a genre to see its artists and to "
                                 "ask for more or less of it.")
        self.genre_msg = label("", "muted")
        lay.addWidget(self.genre_msg)
        self.genre_part = QWidget()
        self.genre_part.setObjectName("plain")
        inner = QVBoxLayout(self.genre_part)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.setSpacing(8)
        self.t_genres = TakeawayBox()
        inner.addWidget(self.t_genres)
        self.asked_box, al = frame("inner", spacing=12, margins=(12, 6, 12, 6), vertical=False)
        self.asked = label("")
        al.addWidget(self.asked, 1)
        reset = button("Reset", slot=self._reset_genres, tip="Pick every genre as usual again")
        reset.setAccessibleName("Reset: pick every genre as usual again")
        al.addWidget(reset)
        inner.addWidget(self.asked_box)
        self.genre_legend = Legend(win, LEGEND)
        inner.addWidget(self.genre_legend)
        self.genre_rows = QVBoxLayout()
        self.genre_rows.setSpacing(2)
        inner.addLayout(self.genre_rows)
        self.genre_all = button("", slot=self._show_all)
        inner.addWidget(self.genre_all, 0, Qt.AlignmentFlag.AlignLeft)

        box, detail = frame("inner", spacing=8, margins=(14, 12, 14, 12))
        self.genre_title = label("", "rowName")
        ask = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        ask.setSpacing(12)
        ask.addWidget(self.genre_title)
        self.genre_want = Tabs(self, [("-", "Less"), ("", "Same"), ("+", "More")])
        self.genre_want.setAccessibleName("How much of this genre")
        self.genre_want.changed.connect(self._want)
        ask.addWidget(self.genre_want)
        self.genre_hint = label("", "small")
        ask.addWidget(self.genre_hint, 1)
        detail.addLayout(ask)
        self.reflow(ask, 80)
        halves = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        halves.setSpacing(28)
        self.genre_names = label("", rich=True)
        self.genre_names.setAlignment(Qt.AlignmentFlag.AlignTop)
        halves.addWidget(self.genre_names, 1)
        led = QWidget()
        led.setObjectName("plain")
        ll = QVBoxLayout(led)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(6)
        ll.addWidget(label("Who led to them", "rowName"))
        self.genre_led = QVBoxLayout()
        self.genre_led.setSpacing(6)
        ll.addLayout(self.genre_led)
        self.genre_more = label("", "small")
        ll.addWidget(self.genre_more)
        ll.addStretch(1)
        halves.addWidget(led, 1)
        detail.addLayout(halves)
        self.reflow(halves, 90)
        inner.addWidget(box)
        self.genre_early, self.genre_broad = FlowBox(), FlowBox()
        for w in (self.genre_early, self.genre_broad):
            inner.addWidget(w)
        self.genre_unknown = label("", "small")
        inner.addWidget(self.genre_unknown)
        lay.addWidget(self.genre_part)
        self._genres, self._genre = {}, ""       # (name, broad label or not) -> (insights.Genre, its button); the open one
        self._every_genre = False                # Show more was pressed
        return panel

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
        held = next((k for k, (_, r) in self._genres.items() if r.hasFocus()), None)
        clear_layout(self.genre_rows)
        for w in (self.genre_early, self.genre_broad):
            clear_layout(w.layout())
        self._genres = {}
        msg = ""
        if x.genre_left:
            msg = (f"Looking up genres: {x.total.n - x.genre_left} of {x.total.n} artists so far. This happens in the "
                   "background while Music Scout is open, and you can keep using it.")
        elif not x.genres and not x.broad:
            msg = "No genres were found for your artists yet."
        self.genre_msg.setText(msg)
        self.genre_msg.setVisible(bool(msg))
        self.genre_part.setVisible(bool(x.genres or x.broad))
        if not x.genres and not x.broad:
            return
        self.t_genres.show_takeaway(x.genre_note)
        self.t_genres.setVisible(not x.genre_left)       # the line above already says it's still looking
        self._wants = appdata.GenreChoices(self.ctx.paths.data).read()
        more, less = self._wants
        said = [f"{word}: {', '.join(d.values())}." for word, d in (("More", more), ("Less", less)) if d]
        self.asked.setText(" ".join(said + ["Used from your next run."]))
        self.asked_box.setVisible(bool(said))
        judged, early = [g for g in x.genres if g.judged], [g for g in x.genres if not g.judged]
        most, rows = max((g.n for g in judged), default=1), []
        for g in judged:
            row = GenreRow(self.win, g.name, _parts(g), most, f"{g.hits} of {g.n} hits", _words(g),
                           self._mark(g.name))
            row.clicked.connect(lambda _=False, n=g.name: self._open_genre((n, False)))
            self.genre_rows.addWidget(row)
            self._genres[(g.name, False)] = (g, row)
            rows.append(row)
        for r in rows:
            r.rows = rows
            r.ensurePolished()
        for r in rows:
            r.fit()
        self._judged = rows
        self._limit_rows()
        self.genre_legend.setVisible(bool(rows))
        self._small(self.genre_early, "Too early to judge", early[:EARLY_SHOWN], False)
        rest = len(early) - EARLY_SHOWN
        if rest > 0:
            self.genre_early.layout().addWidget(label(f"and {rest} smaller genre{'s' if rest != 1 else ''}", "small",
                                                      wrap=False))
        self._small(self.genre_broad, "Only a broad label known", x.broad, True)
        note = (f"An artist counts in up to {genres.MOST} genres, so these add up to more than your {x.total.n} artists. "
                f"A genre is judged after {insights.JUDGE_AFTER} reactions.")
        if x.no_genre:
            note += f" Nothing was found for {x.no_genre} artist{'s' if x.no_genre != 1 else ''}."
        self.genre_unknown.setText(note)
        self._open_genre(self._genre if self._genre in self._genres else next(iter(self._genres)))
        if held in self._genres:
            self._genres[held][1].setFocus(Qt.FocusReason.TabFocusReason)

    def _small(self, into: QWidget, title: str, found: list, broad: bool) -> None:
        """Genres as small buttons after a heading."""
        into.setVisible(bool(found))
        into.layout().addWidget(label(title, "rowName", wrap=False))
        for g in found:
            mark = "" if broad else self._mark(g.name)
            b = button((f"{g.name} · {g.hits} of {g.n}" + (f" · {mark}" if mark else "")).replace("&", "&&"), "genre",
                       lambda _=False, n=g.name: self._open_genre((n, broad)), tip=_words(g))
            b.setAccessibleName(f"{g.name}. {_words(g)}{f'. You asked for {mark.lower()}' if mark else ''}")
            b.setCheckable(True)
            into.layout().addWidget(b)
            self._genres[(g.name, broad)] = (g, b)

    # ---- more or less of a genre
    def _mark(self, genre: str) -> str:
        more, less = self._wants
        return "More" if norm(genre) in more else "Less" if norm(genre) in less else ""

    def _want(self, value: str) -> None:
        name, broad = self._genre
        if not broad:
            choices = appdata.GenreChoices(self.ctx.paths.data)
            self.win.change_files("genres.txt", lambda: choices.set(name, value or None))

    def _reset_genres(self) -> None:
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
        self._genre, name = key, key[0]
        for n, (_, row) in self._genres.items():
            row.setChecked(n == key)
        g = self._genres[key][0]
        self.genre_title.setText(name)
        mark = "" if key[1] else self._mark(name)
        self.genre_want.setVisible(not key[1])
        self.genre_want.set({"More": "+", "Less": "-"}.get(mark, ""))
        self.genre_hint.setText("This label is too broad to ask for more or less of." if key[1] else HINTS[mark])

        def line(state: str, one: str, many: str) -> str:
            who = g.names.get(state, [])
            if not who:
                return ""
            said = html.escape(", ".join(who[:NAMES_SHOWN]))
            more = f" and {len(who) - NAMES_SHOWN} more" if len(who) > NAMES_SHOWN else ""
            return f"<p style='margin: 0 0 6px 0'><b>{len(who)} {one if len(who) == 1 else many}:</b> {said}{more}</p>"
        self.genre_names.setText("".join(line(*s) for s in (
            ("hits", "hit", "hits"), ("some", "some interest", "some interest"), ("removed", "removed", "removed")))
            or "No reactions yet.")
        clear_layout(self.genre_led)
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
            row.addWidget(SplitBar(self.win, _parts(s), most, height=12, text=_words(s)), 4)
            count = label(f"{s.hits} of {s.n} hits", "small", wrap=False)
            count.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            counts.append(count)
            row.addWidget(count)
            self.genre_led.addWidget(w)
        for c in counts:
            c.setMinimumWidth(max(o.sizeHint().width() for o in counts))
        more = len(g.led) - len(shown)
        self.genre_more.setText((f"And {more} more. " if more > 0 else "") + "Someone found through two artists counts for both."
                                if shown else "Not in your reports.")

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
