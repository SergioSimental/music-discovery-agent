"""Insights: what your past playlists say, and the one thing you can change here: which of your artists Music
Scout starts from."""
from __future__ import annotations

import datetime as dt
import html

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QBoxLayout, QMessageBox, QSizePolicy, QVBoxLayout, QWidget

from .. import appdata, insights
from .chart import FansChart, Legend, SplitBar
from .pages import Page
from .qtbits import Elided, FitButton, ResponsiveGrid, button, card, clear_layout, frame, label

PARTS = (("hits", "hits"), ("some_interest", "some"), ("heard", "heard"), ("unheard", "unheard"),
         ("removed", "removed"))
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
        fl.addWidget(Legend(win, [("hits", "Hits"), ("some_interest", "Some interest"),
                                  ("heard", "Heard, no reaction"), ("unheard", "Not heard yet"),
                                  ("removed", "Removed")]))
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
        self.body.addWidget(self.charts)
        self.body.addStretch(1)
        self._always = len(self._reflows)       # the rows added by each refresh come after these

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

    # ---- showing --------------------------------------------------------------------------------------------
    def refresh(self) -> None:
        fb, why = appdata.open_feedback(self.ctx.paths)
        run = self.ctx.prefs.run
        x = insights.gather(self.ctx.paths, fb, dt.date.today(), run.max_listeners, run.balance) if fb else None
        if x is not None and not x.total.n:
            x, why = None, "No recommended artists yet: insights show here after your first playlist."
        self.msg.setText(why or "")
        self.msg.setVisible(bool(why))
        self.charts.setVisible(x is not None)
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
        was = f"was {x.cutoff_was[0]:,} until {insights.day(x.cutoff_was[1])}" if x.cutoff_was else ""
        self.fans.set_data(list(insights.FAN_NAMES), [(b.hits, b.n) for b in x.fans], insights.FAN_EDGES, x.cutoff,
                           (f"Your cutoff: {x.cutoff:,}" if x.cutoff else "", was))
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
