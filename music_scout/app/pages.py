"""The window's pages: Today, the run in progress, Past playlists, Reports, Likes and dislikes, Settings.
(Appearance is in appearance_page.py.)"""
from __future__ import annotations

import datetime as dt
import re
import sys

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QBoxLayout, QComboBox, QFrame, QGridLayout,
                               QHBoxLayout, QHeaderView, QInputDialog, QLineEdit, QListWidget, QListWidgetItem,
                               QMessageBox, QPlainTextEdit, QProgressBar, QScrollArea, QSlider, QSpinBox,
                               QTableWidget, QTableWidgetItem, QTextBrowser, QVBoxLayout, QWidget)

from .. import appdata, insights
from ..deezer import Deezer
from ..runner import DISCOGS_KEY, RunOptions
from ..settings import client_id_problem, redirect_problem
from . import mac
from .chart import HitsChart
from .qtbits import Elided, ResponsiveGrid, Segmented, button, button_row, card, check_with_note, frame, label, open_link, open_path
from .returning import AskAgain, ReturnedView, Tabs, fill_returning, returning_table
from .why_removed import WhyRemoved


class Page(QScrollArea):
    """A scrolling page with a heading. Subclasses fill self.body and implement refresh()."""

    def __init__(self, win, title: str, subtitle: str = ""):
        super().__init__()
        self.win = win
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        inner = QWidget()
        inner.setObjectName("page")
        self.setWidget(inner)
        self.body = QVBoxLayout(inner)
        self.body.setContentsMargins(28, 22, 28, 20)
        self.body.setSpacing(16)
        self.head = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.head.setSpacing(12)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        self.title = label(title, "h1")
        self.subtitle = label(subtitle, "muted")
        titles.addWidget(self.title)
        titles.addWidget(self.subtitle)
        self.head.addLayout(titles, 1)
        # The page's buttons: beside the title, under it when narrow, and one under another when even a
        # row of them doesn't fit (a large text size, or a wide font).
        self.actions = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.actions.setSpacing(8)
        self.actions.addStretch(1)
        self.head.addLayout(self.actions)
        self.head.setAlignment(self.actions, Qt.AlignmentFlag.AlignBottom)
        self.body.addLayout(self.head)
        self._reflows = []
        self.reflow(self.head, 75)
        self.reflow(self.actions, 0)

    # ---- fitting the window -----------------------------------------------------------------------------
    def add_action(self, w) -> None:
        self.actions.addWidget(w)

    def reflow(self, layout: QBoxLayout, chars: int, on_change=None, need=None) -> None:
        """Lay this row out side by side when the page is at least `chars` average characters wide, else one
        under the other. Counting in characters means a bigger text size switches earlier.
        need() -> px: the room it takes side by side, for a row whose parts change size when it switches (asking
        the parts themselves would then give the other layout's answer, and it would switch back and forth)."""
        self._reflows.append((layout, chars, on_change, need))

    def apply_reflow(self) -> None:
        width = self.viewport().width() - 56
        cw = max(self.fontMetrics().averageCharWidth(), 1)
        for layout, chars, on_change, need in self._reflows:
            # Side by side needs the room each part asks for; fonts differ between computers, so this is
            # checked as well as the width in characters.
            side_by_side = need() if need else sum(layout.itemAt(i).minimumSize().width() for i in range(layout.count())) \
                + layout.spacing() * max(layout.count() - 1, 0)
            narrow = width < max(chars * cw, side_by_side)
            want = QBoxLayout.Direction.TopToBottom if narrow else QBoxLayout.Direction.LeftToRight
            if layout.direction() != want:
                layout.setDirection(want)
                if on_change:
                    on_change(narrow)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.apply_reflow()

    def showEvent(self, e):
        super().showEvent(e)
        self.apply_reflow()

    @property
    def ctx(self):
        return self.win.ctx

    def refresh(self) -> None:
        pass


def _date(d: dt.date) -> str:
    return f"{d:%b} {d.day}"


def _fans(n) -> str:
    return f"{n:,}" if isinstance(n, int) else "–"


# ======================================================================================================
class _VerdictCell(QWidget):
    """The buttons in Today's verdict column. The table sizes the column from this widget's size hint but then
    pads the cell 8 px a side (QTableWidget::item in theme.py), so the hint includes that padding: otherwise the
    chip ("✕ Disliked") gets squeezed and its text is cut off."""
    PAD = 16

    def sizeHint(self):
        self.ensurePolished()
        size = super().sizeHint()
        size.setWidth(size.width() + self.PAD)
        return size


RESCUED_SHORT = "Back after a recheck"
RESCUED_DETAIL = ("Back after a recheck: turned away before because its name couldn't be matched; "
                  "the improved human-made check found it.")


def _because_text(p) -> str:
    """Today's "Because you like" cell. An artist the background re-check brought back has no seed artist of its
    own, so the cell says that instead of staying blank."""
    asked = f"You asked for more {p.asked}" if p.asked else ""
    if p.because:
        return p.because + (" (past hits)" if p.learned else "") + (f"\n{asked}" if asked else "")
    return asked or (RESCUED_SHORT if p.rescued else "")


PICKS_FROM = "Where today's picks came from"


class TodayPage(Page):
    def __init__(self, win):
        super().__init__(win, "Today")
        self.open_playlist = button("Open playlist in Spotify", slot=lambda: open_link(self._playlist or ""))
        self.preview_btn = button("Preview (no playlist)", slot=lambda: win.start_run(dry_run=True),
                                  tip="Find and check artists and write a report, without making a playlist")
        self.run_btn = button("Run now", "primary", slot=lambda: win.start_run(dry_run=False))
        for b in (self.open_playlist, self.preview_btn, self.run_btn):
            self.add_action(b)
        self._update_banner()
        self.test_playlist = None   # Test mode: asked on every run, unticked again after each one
        if win.ctx.test:
            box, self.test_playlist = check_with_note(
                "Make a real Spotify playlist when I press Run now",
                "Test mode: the playlist will be private and named \u201c[TEST] Scout: \u2026\u201d. When this is "
                "unticked, Run now writes only the report. The box clears after every run.")
            self.body.addWidget(box)

        c1, self.c1v, self.c1s = card("Last playlist", "–")
        c2, self.c2v, self.c2s = card(PICKS_FROM, "–")
        self.c2t = c2.layout().itemAt(0).widget()
        c3, self.c3v, self.c3s = card("Mainstream cutoff", "–")
        self.cards = ResponsiveGrid([c1, c2, c3], 22, max_cols=3, spacing=6)   # stacks when narrow
        self.body.addWidget(self.cards)

        self.which = Tabs(self, [("new", "New artists"), ("back", "Returning artists")])
        self.which.changed.connect(self._switch)
        self.body.addWidget(self.which)
        self.back = returning_table(["Why", "Artist", "New songs for you"], stretch=(1, 2))
        self.body.addWidget(self.back, 1)
        self.back_note = label("You haven't liked these songs, added them to a playlist or had them from Music Scout "
                               "before. They're in the same playlist as the new artists.", "small")
        self.body.addWidget(self.back_note)
        row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        row.setSpacing(16)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Artist and tracks", "Because you like", "Fans", "Human-made", "Your verdict"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setWordWrap(True)
        self.table.setShowGrid(False)
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        h.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for i in (2, 3, 4):
            h.setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)
        # Names never shrink to "n…": below this width per column the table scrolls sideways instead.
        h.setMinimumSectionSize(self.fontMetrics().averageCharWidth() * 14)
        self.table.itemSelectionChanged.connect(self._show_detail)
        self.table.setMinimumHeight(360)
        row.addWidget(self.table, 3)

        self.detail, dl = frame("panel")
        self.detail.setMinimumWidth(260)
        self.detail.setMaximumWidth(360)
        self.d_name = label("", "h2")
        self.d_because = label("", "muted")
        self.d_checks = label("")
        self.d_tracks = label("", "small")
        self.d_open = button("Open artist in Spotify", slot=lambda: open_link(self._artist_url or ""))
        for w in (self.d_name, self.d_because, label("Why it looks human-made", "small"), self.d_checks,
                  self.d_tracks):
            dl.addWidget(w)
        dl.addStretch(1)
        dl.addWidget(self.d_open)
        row.addWidget(self.detail, 1)
        self.body.addLayout(row, 1)
        self._row = row
        self.reflow(row, 115, lambda narrow: self.detail.setMaximumWidth(16777215 if narrow else 360))

        self.empty = label("No runs yet. Press Preview to see what Music Scout would pick, or Run now to make your "
                           "first playlist.", "muted")
        self.body.addWidget(self.empty)

        foot = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.where = Elided("", "small")   # a long folder path ends in … rather than widening the page
        foot.addWidget(self.where, 1)
        foot.addWidget(button("Open reports folder", slot=lambda: open_path(self.ctx.paths.reports)))
        self.open_report = button("Open this report", slot=self._open_report)
        foot.addWidget(self.open_report)
        self.body.addLayout(foot)
        self.reflow(foot, 90)
        self._picks, self._playlist, self._artist_url, self._report = [], None, None, None
        self._summary, self._tab = appdata.ReportSummary(), "new"

    # ---- a newer version (updates.py) ---------------------------------------------------------------------
    def _update_banner(self) -> None:
        self.update_box, ul = frame("okBox", spacing=8)
        self.update_box.setAccessibleName("New version")
        row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        row.setSpacing(8)
        self.update_text = label("")
        self.update_text.setObjectName("rowName")
        row.addWidget(self.update_text, 1)
        self.update_notes_btn = button("What's new", slot=self._toggle_update_notes)
        self.update_download = button("Download", "primary", slot=lambda: self.win.updater.open_download(),
                                      tip="Opens the download page in your browser")
        self.update_later = button("Not now", slot=lambda: self.win.updater.dismiss(),
                                   tip="Hide this until there's a newer version")
        for b in (self.update_notes_btn, self.update_download, self.update_later):
            row.addWidget(b)
        ul.addLayout(row)
        self.reflow(row, 80)
        self.update_notes = label("")   # plain text: release notes are shown, never run as links or markup
        self.update_notes.setVisible(False)
        ul.addWidget(self.update_notes)
        ul.addWidget(label("Download opens the download page in your browser. Run the file you get to update; "
                           "your settings, history and Spotify sign-in are kept.", "small"))
        self.update_box.setVisible(False)
        self.body.addWidget(self.update_box)

    def _toggle_update_notes(self) -> None:
        show = not self.update_notes.isVisible()
        self.update_notes.setVisible(show)
        self.update_notes_btn.setText("Hide what's new" if show else "What's new")

    def refresh_update_banner(self) -> None:
        updater = getattr(self.win, "updater", None)
        rel = updater.banner() if updater is not None else None
        self.update_box.setVisible(rel is not None)
        if rel is None:
            return
        self.update_text.setText(f"Music Scout {rel.version} is available. You have {updater.current}.")
        self.update_notes.setText(rel.notes or "This release doesn't say what changed.")
        self.update_notes_btn.setVisible(True)

    def refresh(self) -> None:
        ctx = self.ctx
        today = dt.date.today()
        self.refresh_update_banner()
        self.title.setText(f"Today · {today:%A}, {_date(today)}")
        self.where.set_full(f"Your data: {ctx.paths.home}")
        reports = appdata.list_reports(ctx.paths.reports)
        latest = reports[0] if reports else None
        if self._report != (latest.path if latest else None):
            self._tab = "new"
        self._report = latest.path if latest else None
        summary = appdata.parse_report(appdata.read_report(latest.path)) if latest else appdata.ReportSummary()
        self._playlist = summary.playlist_url
        self.open_playlist.setEnabled(bool(self._playlist))
        self.open_report.setEnabled(bool(latest))
        self._picks = summary.picks
        n_tracks = sum(len(p.tracks) for p in summary.picks + summary.returning)
        back = f" · {len(summary.returning)} returning" if summary.returning else ""
        if latest:
            kind = "Preview" if latest.preview else "Playlist"
            when = "today" if latest.date == today else _date(latest.date)
            self.subtitle.setText(f"{kind} from {when} · {len(summary.picks)} new artists{back} · {n_tracks} tracks"
                                  + (f" · stopped early: {summary.stopped_early}" if summary.stopped_early else ""))
        else:
            self.subtitle.setText("Nothing yet")
        self.cards.setVisible(self.win.appearance.show_cards)

        fb, _ = appdata.open_feedback(ctx.paths)
        rows = appdata.playlist_rows(fb, today) if fb else []
        last = next((r for r in rows if r.created < today), rows[0] if rows else None)
        if last:
            self.c1v.setText(f"{_date(last.created)} · {len(last.hits)} of {last.artists} hits")
            self.c1s.setText(f"{last.removed} removed · {last.heard} heard, no reaction · "
                             f"{last.unheard} not heard yet")
        else:
            self.c1v.setText("–")
            self.c1s.setText("Shows here once you've made a playlist")
        text = appdata.read_report(latest.path) if latest else ""
        m = re.search(r"^Mainstream cutoff[^\n]*?([\d,]{3,}) ", text, re.M)
        self.c3v.setText(f"{m.group(1)} fans" if m else ("No limit" if "cutoff: none" in text else "–"))
        self.c3s.setText("Artists with more fans are skipped" if m else "")

        plus, minus = appdata.Opinions(ctx.paths.data).read()
        self._summary = summary
        self._fill_table(summary.picks, plus, minus)
        fill_returning(self.back, [(r.kind, [r.name + (f"\n{r.because}" if r.because else ""), "\n".join(r.tracks)])
                                   for r in summary.returning])
        self.which.buttons["new"].setText(f"New artists ({len(summary.picks)})")
        self.which.buttons["back"].setText(f"Returning artists ({len(summary.returning)})")
        self.which.setVisible(bool(summary.returning))
        if latest and not summary.picks:
            self.empty.setText("The latest run found no new artists. Its report says why.")
        if summary.picks:
            self.table.selectRow(0)
        self._switch(self._tab if summary.returning else "new")
        busy = self.win.running
        self.run_btn.setEnabled(not busy)
        self.preview_btn.setEnabled(not busy)

    def _switch(self, tab: str) -> None:
        """New artists or Returning artists: the table below, and the card about it."""
        self._tab, s = tab, self._summary
        self.which.set(tab)
        back = tab == "back"
        for w in (self.back, self.back_note):
            w.setVisible(back)
        for w in (self.table, self.detail):
            w.setVisible(bool(s.picks) and not back)
        self.empty.setVisible(not s.picks and not back)
        self.body.setStretchFactor(self._row, 0 if back else 1)      # the table you see gets the room
        self.c2t.setText("Returning artists" if back else PICKS_FROM)
        if back:
            songs, split = sum(len(r.tracks) for r in s.returning), sum(r.kind == "Split" for r in s.returning)
            n, hits = len(s.returning), len(s.returning) - split
            self.c2v.setText(f"{n} artist{'s' if n != 1 else ''}, {songs} song{'s' if songs != 1 else ''}")
            self.c2s.setText(f"{split} split · {hits} past hit{'s' if hits != 1 else ''}")
        else:
            own = sum(1 for p in s.picks if not p.learned)
            self.c2v.setText(f"{own} + {len(s.picks) - own}" if s.picks else "–")
            self.c2s.setText(f"{own} from your top artists · {len(s.picks) - own} from past hits" if s.picks else "")

    def _fill_table(self, picks, plus, minus) -> None:
        from ..util import norm
        cols = set(self.win.appearance.columns)
        for r in range(self.table.rowCount()):
            old = self.table.cellWidget(r, 4)
            if old is not None:
                old.hide()
        self.table.setRowCount(0)
        self.table.setRowCount(len(picks))
        for r, p in enumerate(picks):
            name = QTableWidgetItem(p.name + ("\n" + " · ".join(p.tracks) if p.tracks else ""))
            name.setToolTip(p.name)
            self.table.setItem(r, 0, name)
            self.table.setItem(r, 1, QTableWidgetItem(_because_text(p)))
            fans = QTableWidgetItem(_fans(p.audience))
            fans.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(r, 2, fans)
            score = "unverified" if not p.verified else (f"score {p.score}" if p.score is not None else "–")
            self.table.setItem(r, 3, QTableWidgetItem(score))
            cell = self._verdict_cell(p.name, norm(p.name), plus, minus)
            cell.ensurePolished()   # styled (bold) chip text is measured before the column sizes itself
            self.table.setCellWidget(r, 4, cell)
        for i, key in ((1, "because"), (2, "fans"), (3, "check"), (4, "verdict")):
            self.table.setColumnHidden(i, key not in cols)
        self.table.resizeRowsToContents()

    def _verdict_cell(self, name, key, plus, minus) -> QWidget:
        w = _VerdictCell()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 2, 0, 2)   # the table already pads each cell
        lay.setSpacing(6)
        ops = appdata.Opinions(self.ctx.paths.data)

        def set_(op):
            self.win.change_files("feedback.txt", lambda: ops.set(name, op))
            self.win.refresh_all()
        if key in plus:
            lay.addWidget(button("✓ Liked", "chipLiked", lambda: set_(None), "Click to take it back"))
        elif key in minus:
            lay.addWidget(button("✕ Disliked", "chipNot", lambda: set_(None), "Click to take it back"))
        else:
            like = button("✓", "mini", lambda: set_("+"), f"Like {name}: more like them in future")
            nope = button("✕", "mini", lambda: set_("-"), f"Not for me: {name} is never recommended again")
            like.setAccessibleName(f"Like {name}")
            nope.setAccessibleName(f"Not for me: {name}")
            lay.addWidget(like)
            lay.addWidget(nope)
        lay.addStretch(1)
        return w

    def _show_detail(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if not rows or rows[0].row() >= len(self._picks):
            return
        p = self._picks[rows[0].row()]
        self.d_name.setText(p.name)
        self.d_because.setText(("Found through " + p.because if p.because else "")
                               + (" (past hits you liked)" if p.learned else "")
                               + (f"\nYou asked for more {p.asked}." if p.asked else "")
                               + (("\n" if p.because else "") + RESCUED_DETAIL if p.rescued else ""))
        checks = [c.strip() for c in p.checks.split(";") if c.strip()]
        self.d_checks.setText("\n".join(checks) if checks else "No details in the report.")
        self.d_tracks.setText("Tracks: " + "; ".join(p.tracks) if p.tracks else "")
        self._artist_url = p.url
        self.d_open.setEnabled(bool(p.url))

    def _open_report(self) -> None:
        if self._report:
            self.win.show_report(self._report)


# ======================================================================================================
STEPS = [("library", "Read your listening"), ("learning", "Learn from your reactions"),
         ("candidates", "Find new artists"), ("checking", "Check and pick artists"), ("saving", "Save playlist and report")]
WEIGHT = {"library": (0, 15), "learning": (15, 22), "candidates": (22, 30), "checking": (30, 95), "saving": (95, 100)}


class RunPage(Page):
    def __init__(self, win):
        super().__init__(win, "Making today's playlist",
                         "You can switch to other pages while it runs. It keeps going until it's done.")
        self.stop_btn = button("Stop run", slot=win.stop_run)
        self.add_action(self.stop_btn)
        box, lay = frame("panel", spacing=12, margins=(20, 18, 20, 18))
        top = QHBoxLayout()
        self.stage = label("Starting…", "h2")
        self.step_of = label("", "muted", wrap=False)
        top.addWidget(self.stage, 1)
        top.addWidget(self.step_of)
        lay.addLayout(top)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(8)
        self.bar.setAccessibleName("Run progress")
        lay.addWidget(self.bar)
        steps = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        steps.setSpacing(10)
        self.step_labels = {}
        for key, text in STEPS:
            f, fl = frame("inner", spacing=2, margins=(10, 8, 10, 8))
            t = label(text)
            fl.addWidget(t)
            steps.addWidget(f, 1)
            self.step_labels[key] = (f, t)
        lay.addLayout(steps)
        self.reflow(steps, 110)
        self.body.addWidget(box)

        row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        row.setSpacing(16)
        picked, pl = frame("panel")
        pl.addWidget(label("Picked so far", "h2"))
        self.picked = label("", wrap=True)
        pl.addWidget(self.picked)
        pl.addStretch(1)
        picked.setMinimumWidth(280)
        row.addWidget(picked, 1)
        logbox, ll = frame("panel")
        ll.addWidget(label("Details", "h2"))
        self.log = QPlainTextEdit()
        self.log.setObjectName("log")
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(3000)
        self.log.setMinimumHeight(260)
        ll.addWidget(self.log)
        row.addWidget(logbox, 2)
        self.body.addLayout(row, 1)
        self.reflow(row, 100)
        self._names = []

    def start(self, dry_run: bool) -> None:
        self.title.setText("Making a preview" if dry_run else "Making today's playlist")
        self.stage.setText("Starting…")
        self.step_of.setText("")
        self.bar.setValue(0)
        self.log.clear()
        self._names = []
        self.picked.setText("None yet")
        self.stop_btn.setEnabled(True)
        self.stop_btn.setText("Stop run")
        self._mark(None)

    def on_log(self, line: str) -> None:
        self.log.appendPlainText(line.rstrip("\n"))
        m = re.match(r"\s+\+ (.+?) \((?:verified|unverified)", line)
        if m:
            self._names.append(m.group(1))
            self.picked.setText(" · ".join(self._names))
        if "Opening your browser to sign in" in line:
            self.stage.setText("Waiting for you to sign in to Spotify in your browser…")

    def on_progress(self, stage: str, done: int, total: int) -> None:
        lo, hi = WEIGHT.get(stage, (0, 0))
        frac = (done / total) if total else 0
        self.bar.setValue(int(lo + (hi - lo) * frac))
        text = dict(STEPS).get(stage, stage)
        if stage == "checking" and total:
            text += f" · {done} of {total}"
        self.stage.setText(text)
        keys = [k for k, _ in STEPS]
        if stage in keys:
            self.step_of.setText(f"Step {keys.index(stage) + 1} of {len(keys)}")
        self._mark(stage)

    def stopping(self) -> None:
        self.stop_btn.setEnabled(False)
        self.stop_btn.setText("Stopping…")
        self.stage.setText("Stopping after the current artist…")

    def _mark(self, current: str | None) -> None:
        keys = [k for k, _ in STEPS]
        idx = keys.index(current) if current in keys else -1
        for i, k in enumerate(keys):
            f, t = self.step_labels[k]
            state = "done" if i < idx else ("now" if i == idx else "todo")
            t.setText(("✓ " if state == "done" else "") + dict(STEPS)[k])
            t.setObjectName("ok" if state == "done" else ("h2" if state == "now" else "muted"))
            t.style().unpolish(t)
            t.style().polish(t)


# ======================================================================================================
class PlaylistsPage(Page):
    def __init__(self, win):
        super().__init__(win, "Past playlists",
                         "How each playlist did. A hit is an artist you liked, saved, followed or kept playing; "
                         "removed or not for me means you took a song out and like none of theirs, or marked them.")
        self.which = Tabs(self, [("new", "New artists"), ("back", "Returning artists")])
        self.which.changed.connect(self._switch)
        self.body.addWidget(self.which)
        self.back = ReturnedView(win)
        self.body.addWidget(self.back, 1)
        c1, self.c1v, self.c1s = card("Playlists made", "–")
        c2, self.c2v, self.c2s = card("Artists recommended", "–", "Each artist counted once")
        c3, self.c3v, self.c3s = card("Best recent playlist", "–")
        self.cards = ResponsiveGrid([c1, c2, c3], 22, max_cols=3, spacing=6)   # stacks when narrow
        self.body.addWidget(self.cards)
        self.chart_panel, cl = frame("panel")
        head = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        head.setSpacing(8)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        titles.addWidget(label("Hits over time", "h2"))
        titles.addWidget(label("Artists in each playlist. The number on top is how many were hits. "
                               "Click a playlist to select it.", "small"))
        head.addLayout(titles, 1)
        self.older = button("‹ Older", slot=lambda: self.chart.older())
        self.newer = button("Newer ›", slot=lambda: self.chart.newer())
        pager = QHBoxLayout()
        pager.setSpacing(8)
        for b in (self.older, self.newer):
            pager.addWidget(b)
        pager.addStretch(1)
        head.addLayout(pager)
        head.setAlignment(pager, Qt.AlignmentFlag.AlignTop)
        cl.addLayout(head)
        self.reflow(head, 60)
        self.chart = HitsChart(win, _date)
        self.chart.picked.connect(lambda i: self.table.selectRow(i))
        self.chart.paged.connect(self._paged)
        cl.addWidget(self.chart)
        self.body.addWidget(self.chart_panel)
        row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        row.setSpacing(16)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["Playlist", "Artists", "Hits", "Removed or\nnot for me", "Heard,\nno reaction",
                                              "Not heard\nyet"])
        self.table.horizontalHeaderItem(4).setToolTip("You played a song from the playlist, and nothing since")
        self.table.horizontalHeaderItem(5).setToolTip("No play recorded. Spotify may not report a song you skip quickly.")
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        # Headings are never cut off: below this width per column the table scrolls sideways instead.
        self.table.horizontalHeader().setMinimumSectionSize(self.fontMetrics().averageCharWidth() * 12)
        self.table.itemSelectionChanged.connect(self._show)
        self.table.setMinimumHeight(300)
        row.addWidget(self.table, 3)
        side, sl = frame("panel")
        self.side = side
        side.setMinimumWidth(260)
        side.setMaximumWidth(360)
        self.s_title = label("", "h2")
        self.s_nums = label("", "muted")
        self.s_hits = label("", "small")
        self.s_open = button("Open in Spotify", slot=lambda: open_link(self._sel.url if self._sel else ""))
        self.s_report = button("Open its report", slot=self._open_report)
        for w in (self.s_title, self.s_nums, self.s_hits):
            sl.addWidget(w)
        sl.addStretch(1)
        sl.addWidget(self.s_open)
        sl.addWidget(self.s_report)
        row.addWidget(side, 1)
        self.body.addLayout(row, 1)
        self._row = row
        self.reflow(row, 112, lambda narrow: self.side.setMaximumWidth(16777215 if narrow else 360))
        self.msg = label("", "muted")
        self.body.addWidget(self.msg)
        self._rows, self._sel, self._tab = [], None, "new"

    def _switch(self, tab: str) -> None:
        self._tab, back = tab, tab == "back"
        self.back.setVisible(back)
        self.cards.setVisible(not back and self.win.appearance.show_cards)
        self.chart_panel.setVisible(not back and bool(self._rows))
        for w in (self.table, self.side):
            w.setVisible(not back)
        self.body.setStretchFactor(self._row, 0 if back else 1)

    def _paged(self) -> None:
        """Older and Newer only show when the chart can't hold every playlist."""
        more = self.chart.can_older or self.chart.can_newer
        for b, on in ((self.older, self.chart.can_older), (self.newer, self.chart.can_newer)):
            b.setVisible(more)
            b.setEnabled(on)

    def refresh(self) -> None:
        fb, why = appdata.open_feedback(self.ctx.paths)
        today = dt.date.today()
        self._rows = appdata.playlist_rows(fb, today) if fb else []
        self.back.show_rows(appdata.returned(fb) if fb else appdata.Returned())
        self._switch(self._tab)
        self.chart.set_rows(self._rows)
        self.msg.setText(why or "")
        self.msg.setVisible(bool(why))
        if fb:
            self.c1v.setText(str(len(fb.data["playlists"])))
            self.c1s.setText("Since you started")
            self.c2v.setText(str(sum(1 for a in fb.data["artists"].values() if a["recommended"])))
        recent = [r for r in self._rows[:6] if r.created < today]
        best = max(recent, key=lambda r: (len(r.hits), r.created), default=None)
        self.c3v.setText(f"{_date(best.created)} · {len(best.hits)} hits" if best else "–")
        self.c3s.setText(f"{best.removed} removed or not for me" if best else "")
        self.table.setRowCount(len(self._rows))
        for i, r in enumerate(self._rows):
            vals = [f"Scout · {_date(r.created)}" + (" (new today)" if r.created == today else ""), str(r.artists),
                    str(len(r.hits)), str(r.removed), str(r.heard), str(r.unheard)]
            for j, v in enumerate(vals):
                it = QTableWidgetItem(v)
                if j:
                    it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(i, j, it)
        if self._rows:
            self.table.selectRow(0)
            self._show()   # the first row may be chosen already, and then the table doesn't say so
        else:
            self._sel = None
            self.s_title.setText("No playlists yet")
            self.s_nums.setText("")
            self.s_hits.setText("")
            self.s_open.setEnabled(False)
            self.s_report.setEnabled(False)

    def _show(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if not rows or rows[0].row() >= len(self._rows):
            return
        self.chart.select(rows[0].row())
        r = self._sel = self._rows[rows[0].row()]
        self.s_title.setText(f"Scout · {_date(r.created)}")
        self.s_nums.setText(f"{len(r.hits)} hits · {r.some_interest} some interest · {r.removed} removed or not for me · "
                            f"{r.heard} heard, no reaction · {r.unheard} not heard yet"
                            + (f"\n{r.removed_liked} song{'s' if r.removed_liked != 1 else ''} removed from artists you like"
                               if r.removed_liked else ""))
        self.s_hits.setText("Hits: " + ", ".join(r.hits) if r.hits else "No hits yet.")
        self.s_open.setEnabled(True)
        self.s_report.setEnabled(self._report_for(r) is not None)

    def _report_for(self, r):
        for e in appdata.list_reports(self.ctx.paths.reports):
            if e.date == r.created and not e.preview:
                return e.path
        return None

    def _open_report(self) -> None:
        if self._sel and self._report_for(self._sel):
            self.win.show_report(self._report_for(self._sel))


# ======================================================================================================
class ReportsPage(Page):
    def __init__(self, win):
        super().__init__(win, "Reports", "One report per run, plus previews. Kept in your reports folder.")
        self.add_action(button("Open reports folder", slot=lambda: open_path(self.ctx.paths.reports)))
        self.add_action(button("Delete old previews…", slot=self._delete_previews))
        row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        row.setSpacing(16)
        left, ll = frame("panel")
        self.list_panel = left
        left.setMinimumWidth(250)
        left.setMaximumWidth(330)
        self.filter = Segmented([("all", "All"), ("runs", "Runs"), ("previews", "Previews")], "all")
        self.filter.changed.connect(lambda _: self._fill())
        ll.addWidget(self.filter)
        self.list = QListWidget()
        self.list.currentRowChanged.connect(self._show)
        ll.addWidget(self.list, 1)
        row.addWidget(left, 1)
        right, rl = frame("panel")
        self.file = Elided("", "mono")
        rl.addWidget(self.file)
        rl.addWidget(button_row(button("Open in editor", slot=lambda: self._cur and open_path(self._cur)),
                                button("Show in folder", slot=lambda: open_path(self.ctx.paths.reports))))
        self.view = QTextBrowser()
        self.view.setOpenLinks(False)
        self.view.anchorClicked.connect(lambda u: open_link(u.toString()))
        self.view.setMinimumHeight(420)
        rl.addWidget(self.view, 1)
        row.addWidget(right, 3)
        self.body.addLayout(row, 1)
        self.reflow(row, 100, lambda narrow: self.list_panel.setMaximumWidth(16777215 if narrow else 330))
        self._entries, self._shown, self._cur, self._want = [], [], None, None

    def refresh(self) -> None:
        self._entries = appdata.list_reports(self.ctx.paths.reports)
        self._fill()

    def select(self, path) -> None:
        self._want = path
        self.filter.set("all")
        self.refresh()

    def _fill(self) -> None:
        mode = next((k for k, b in self.filter.buttons.items() if b.isChecked()), "all")
        self._shown = [e for e in self._entries
                       if mode == "all" or (mode == "previews") == e.preview]
        self.list.blockSignals(True)
        self.list.clear()
        for e in self._shown:
            QListWidgetItem(e.label, self.list)
        self.list.blockSignals(False)
        idx = 0
        if self._want is not None:
            idx = next((i for i, e in enumerate(self._shown) if e.path == self._want), 0)
            self._want = None
        if self._shown:
            self.list.setCurrentRow(idx)
            self._show(idx)
        else:
            self._cur = None
            self.file.set_full("")
            self.view.setMarkdown("No reports yet. They appear here after each run or preview.")

    def _show(self, i: int) -> None:
        if not 0 <= i < len(self._shown):
            return
        e = self._shown[i]
        self._cur = e.path
        self.file.set_full(e.path.name)
        self.view.setMarkdown(appdata.read_report(e.path) or "This report couldn't be read.")

    def _delete_previews(self) -> None:
        previews = [e for e in self._entries if e.preview]
        old = previews[1:]   # keep the newest preview
        if not old:
            QMessageBox.information(self, "Music Scout", "There are no old previews to delete. The newest preview "
                                                        "is always kept.")
            return
        if QMessageBox.question(self, "Delete old previews",
                                f"Delete {len(old)} preview report{'s' if len(old) != 1 else ''}? Reports from real "
                                f"runs and the newest preview are kept.") != QMessageBox.StandardButton.Yes:
            return
        failed = []
        for e in old:
            try:
                e.path.unlink(missing_ok=True)
            except OSError:
                failed.append(e.path.name)
        self.refresh()
        if failed:
            self.win.change_failed(f"{len(failed)} preview report{'s' if len(failed) != 1 else ''} "
                                   f"({', '.join(failed[:3])}{'…' if len(failed) > 3 else ''})")


def and_list(items: list[str]) -> str:
    """'a', 'a and b', 'a, b and c'."""
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def env_note(names: list[str]) -> str:
    """The note shown when .env sets something that Settings also holds."""
    if not names:
        return ""
    one = len(names) == 1
    return (f"Your .env file sets the {and_list(names)}, which {'wins' if one else 'win'} over what's saved here. "
            f"Delete {'that line' if one else 'those lines'} from .env to use {'this' if one else 'these'}.")


# ======================================================================================================
MAX_LIST_ROWS = 300


class ArtistList(QFrame):
    """A titled, searchable list of artists with one action for the ones you select. A plain list widget, so
    it stays quick with thousands of artists."""
    def __init__(self, title: str, note: str, action_text: str, on_action, searchable: bool = False,
                 empty_text: str = "No artists here yet."):
        super().__init__()
        self.setObjectName("panel")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(8)
        head = QHBoxLayout()
        if title:
            head.addWidget(label(title, "h2"), 1)
        else:
            head.addStretch(1)
        self.count = label("", "small", wrap=False)
        head.addWidget(self.count)
        lay.addLayout(head)
        if note:
            lay.addWidget(label(note, "small"))
        self.search = None
        if searchable:
            self.search = QLineEdit()
            self.search.setPlaceholderText("Search")
            self.search.setAccessibleName(f"Search {title.lower()}")
            self.search.textChanged.connect(lambda _: self._fill())
            lay.addWidget(self.search)
        self.list = QListWidget()
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list.setAccessibleName(title or note or "Artists")
        self.list.setMinimumHeight(260)
        self.list.setWordWrap(True)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.itemSelectionChanged.connect(self._selection)
        self.list.itemDoubleClicked.connect(lambda _: self._act())
        lay.addWidget(self.list, 1)
        # An empty list shows a plain note in its place, so "nothing here" never looks like an artist row
        self.empty = label("", "muted")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.empty.setContentsMargins(8, 24, 8, 8)
        self.empty.setMinimumHeight(260)
        self.empty.hide()
        lay.addWidget(self.empty, 1)
        self.empty_text = empty_text
        self.action = button(action_text, slot=self._act)
        self.action.setEnabled(False)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(self.action)
        lay.addLayout(row)
        self.action_text, self.on_action = action_text, on_action
        self._items = []

    def set_items(self, items: list[tuple[str, str]]) -> None:
        self._items = items
        self.count.setText(f"{len(items)} artist{'s' if len(items) != 1 else ''}")
        self._fill()

    def _fill(self) -> None:
        q = (self.search.text().strip().lower() if self.search else "")
        self.list.clear()
        matches = [it for it in self._items if q in it[0].lower()]
        shown = matches[:MAX_LIST_ROWS]   # thousands of rows are slow to lay out; search finds the rest
        self.list.setUpdatesEnabled(False)
        for name, detail in shown:
            it = QListWidgetItem(name + (f"\n{detail}" if detail else ""))
            it.setData(Qt.ItemDataRole.UserRole, name)
            it.setToolTip(detail or name)
            self.list.addItem(it)
        self.empty.setText(self.empty_text if not q else f"No artist matches “{self.search.text().strip()}”.")
        self.list.setVisible(bool(shown))
        self.empty.setVisible(not shown)
        if len(matches) > len(shown):
            it = QListWidgetItem(f"…and {len(matches) - len(shown):,} more: search to find one")
            it.setFlags(Qt.ItemFlag.NoItemFlags)
            self.list.addItem(it)
        self.list.setUpdatesEnabled(True)
        self._selection()

    def _selected(self) -> list[str]:
        return [it.data(Qt.ItemDataRole.UserRole) for it in self.list.selectedItems()
                if it.data(Qt.ItemDataRole.UserRole)]

    def _selection(self) -> None:
        n = len(self._selected())
        self.action.setEnabled(n > 0)
        self.action.setText(self.action_text + (f" ({n})" if n > 1 else ""))

    def _act(self) -> None:
        names = self._selected()
        if names:
            self.on_action(names)


class LikesPage(Page):
    def __init__(self, win):
        super().__init__(win, "Likes and dislikes",
                         "What Music Scout has learned from your playlists. Changes here apply from the next run.")
        c1, self.c1v, _ = card("Hits learned", "–", "Similar artists get a boost")
        c2, self.c2v, _ = card("Split", "–", "One song removed, none liked")
        c3, self.c3v, _ = card("Out", "–", "Won't be suggested again")
        c4, self.c4v, _ = card("Never recommend", "–", "Artists you already know")
        self.cards = ResponsiveGrid([c1, c2, c3, c4], 22, max_cols=4, spacing=6)   # stacks when narrow
        self.body.addWidget(self.cards)
        self.msg = label("", "muted")
        self.body.addWidget(self.msg)
        self.ask = AskAgain(self)
        self.body.insertWidget(1, self.ask)
        self.why = WhyRemoved(self)
        self.body.insertWidget(self.body.count() - 1, self.why)
        self.liked = ArtistList("Liked", "Artists from your playlists that you liked, saved, followed or kept "
                                "playing. Select one or more to change your mind.", "Not for me", self._not_for_me,
                                searchable=True, empty_text="No liked artists yet. They appear after you react "
                                                            "to a Scout playlist.")
        self.split = ArtistList("Split", "You removed a song, and like none of theirs so far. They get another "
                                "try with other songs, up to 2 times.", "Not for me", self._not_for_me, searchable=True,
                                empty_text="Nobody. Artists show here when you remove one of their songs.")
        self.nope = ArtistList("Out", "You removed songs from two of their albums, or marked them Not for me. They "
                               "won't be suggested again.", "Allow again", self._allow, searchable=True,
                               empty_text="Nobody is out.")
        never = QFrame()
        never.setObjectName("panel")
        nl = QVBoxLayout(never)
        nl.setContentsMargins(16, 14, 16, 14)
        nl.setSpacing(8)
        nl.addWidget(label("Never recommend", "h2"))
        nl.addWidget(label("Artists you already know but haven't saved on Spotify.", "small"))
        add = QHBoxLayout()
        self.new_name = QLineEdit()
        self.new_name.setPlaceholderText("Artist name")
        self.new_name.setAccessibleName("Artist name to never recommend")
        self.new_name.returnPressed.connect(self._add_never)
        add.addWidget(self.new_name, 1)
        add.addWidget(button("Add", "primary", self._add_never))
        nl.addLayout(add)
        self.never = ArtistList("", "", "Remove", self._remove_never,
                                empty_text="No artists yet. Add one above to keep them out of your playlists.")
        self.never.setObjectName("plain")
        self.never.layout().setContentsMargins(0, 0, 0, 0)
        self.never.list.setMinimumHeight(200)
        nl.addWidget(self.never, 1)
        self.body.addWidget(ResponsiveGrid([self.liked, self.split, self.nope, never], 27, max_cols=4), 1)

    def refresh(self) -> None:
        data, why = appdata.likes_cached(self.ctx.paths, dt.date.today())
        fb, _ = appdata.open_feedback(self.ctx.paths)
        self.ask.set_items(appdata.ask_again(self.ctx.paths, fb))
        self.why.set_items(insights.unanswered(self.ctx.paths, fb) if fb else [])
        self.msg.setText(why or "")
        self.msg.setVisible(bool(why))
        self.cards.setVisible(self.win.appearance.show_cards)
        self.c1v.setText(str(len(data.liked)))
        self.c2v.setText(str(len(data.split)))
        self.c3v.setText(str(len(data.not_for_me)))
        self.c4v.setText(str(len(data.never)))
        def picked(iso: str) -> str:
            try:
                return " · picked " + _date(dt.date.fromisoformat(iso))
            except ValueError:
                return ""
        self.liked.set_items([(r.name, r.detail + picked(r.when)) for r in data.liked])
        self.split.set_items([(r.name, r.detail) for r in data.split])
        self.nope.set_items([(r.name, r.detail) for r in data.not_for_me])
        self.never.set_items([(n, "") for n in data.never])

    def _not_for_me(self, names: list[str]) -> None:
        ops = appdata.Opinions(self.ctx.paths.data)
        self.win.change_files("feedback.txt", lambda: [ops.set(name, "-") for name in names])

    def _allow(self, names: list[str]) -> None:
        from ..util import norm
        ops = appdata.Opinions(self.ctx.paths.data)
        _, minus = ops.read()
        removed = [n for n in names if norm(n) not in minus]
        if removed and QMessageBox.question(
                self, "Allow again",
                f"Allow {', '.join(removed[:5])}{' and more' if len(removed) > 5 else ''} again? Music Scout will "
                f"count {'them' if len(removed) > 1 else 'this artist'} as liked, so similar artists can come up "
                f"again.") != QMessageBox.StandardButton.Yes:
            return
        # only your '-' mark: just take it back
        self.win.change_files("feedback.txt",
                              lambda: [ops.set(name, None if norm(name) in minus else "+") for name in names])

    def _add_never(self) -> None:
        name = appdata.clean_name(self.new_name.text())
        if not name:
            return
        if self.win.change_files("known_artists.txt", lambda: appdata.NeverList(self.ctx.paths.data).add(name)):
            self.new_name.clear()

    def _remove_never(self, names: list[str]) -> None:
        nl = appdata.NeverList(self.ctx.paths.data)
        self.win.change_files("known_artists.txt", lambda: [nl.remove(name) for name in names])


# ======================================================================================================
class SettingsPage(Page):
    signed_changed = Signal()

    def __init__(self, win):
        super().__init__(win, "Settings", "Sign-ins and keys are kept in your system's password store, never in a file.")
        cols = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        cols.setSpacing(16)
        left, right = QVBoxLayout(), QVBoxLayout()
        left.setSpacing(16)
        right.setSpacing(16)

        sp, sl = frame("panel", spacing=8)
        top = QHBoxLayout()
        top.addWidget(label("Spotify", "h2"), 1)
        self.sp_state = label("", "ok", wrap=False)
        top.addWidget(self.sp_state)
        sl.addLayout(top)
        sl.addWidget(label("Client ID", "small"))
        self.client_id = QLineEdit()
        self.client_id.setAccessibleName("Spotify Client ID")
        self.client_id.setPlaceholderText("32 letters and numbers from developer.spotify.com")
        self.client_id.textChanged.connect(self._check)
        self.client_id.setEchoMode(QLineEdit.EchoMode.Password)
        self.show_id = button("Show", slot=lambda: self._show_id())
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self.client_id, 1)
        row.addWidget(self.show_id)
        sl.addLayout(row)
        sl.addWidget(label("Hidden so it isn't seen in a screenshot or over your shoulder.", "small"))
        sl.addWidget(label("Redirect address", "small"))
        self.redirect = QLineEdit()
        self.redirect.setAccessibleName("Redirect address")
        self.redirect.textChanged.connect(self._check)
        sl.addWidget(self.redirect)
        self.problem = label("", "bad")
        sl.addWidget(self.problem)
        self.env_note = label("", "small")
        sl.addWidget(self.env_note)
        self.setup_btn = button("Run setup again", slot=win.open_setup,
                                tip="The step-by-step setup: Spotify app, Client ID, sign-in, Discogs and schedule")
        self.sign_in_btn = button("Sign in again", slot=win.sign_in_again)
        self.sign_out_btn = button("Sign out", "danger", self._sign_out)
        sl.addWidget(button_row(self.sign_in_btn, self.sign_out_btn))
        sl.addWidget(self.setup_btn, 0, Qt.AlignmentFlag.AlignLeft)
        left.addWidget(sp)

        dc, dl = frame("panel", spacing=8)
        top = QHBoxLayout()
        top.addWidget(label("Discogs", "h2"), 1)
        self.dc_state = label("", "ok", wrap=False)
        top.addWidget(self.dc_state)
        dl.addLayout(top)
        self.dc_label = label("Token", "small")
        dl.addWidget(self.dc_label)
        self.dc_token = QLineEdit("•" * 16)        # only a sign that there is one: the token itself isn't read here
        self.dc_token.setReadOnly(True)
        self.dc_token.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.dc_token.setAccessibleName("Discogs token, saved and hidden")
        dl.addWidget(self.dc_token)
        dl.addWidget(label("A free token gives artists more specific genres, such as house instead of “Electronic”, "
                           "and helps spot AI-made music."))
        dl.addWidget(label("Discogs doesn't know every artist, and its genres can be wrong.", "small"))
        dl.addWidget(label("Get a token at discogs.com › Settings › Developers.", "small"))
        self.dc_remove = button("Remove token", "danger", self._remove_discogs)
        dl.addWidget(button_row(button("Add or replace token…", slot=self._set_discogs), self.dc_remove))
        left.addWidget(dc)

        lf, ll = frame("panel", spacing=8)
        ll.addWidget(label("Last.fm (optional)", "h2"))
        ll.addWidget(label("Username", "small"))
        self.lastfm = QLineEdit()
        self.lastfm.setAccessibleName("Last.fm username")
        self.lastfm.setPlaceholderText("Leave empty to skip")
        ll.addWidget(self.lastfm)
        left.addWidget(lf)
        left.addWidget(self._schedule_panel(win))       # here so both columns are about as long
        left.addStretch(1)

        pk, pl = frame("panel", spacing=8)
        pl.addWidget(label("Picking", "h2"))
        pl.addWidget(label("Mainstream cutoff", "small"))
        cut = QVBoxLayout()   # the choice above the number, so the row fits a narrow window
        self.cut_mode = QComboBox()
        self.cut_mode.addItems(["Set a limit", "No limit"])
        self.cut_mode.setAccessibleName("Mainstream cutoff")
        self.cut_mode.currentIndexChanged.connect(self._cutoff_text)
        self.cut_value = QSpinBox()
        self.cut_value.setRange(1_000, 100_000_000)
        self.cut_value.setSingleStep(50_000)
        self.cut_value.setGroupSeparatorShown(True)
        self.cut_value.setSuffix(" fans")
        self.cut_value.setAccessibleName("Cutoff in fans")
        for box in (self.cut_mode, self.cut_value):
            box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon) \
                if isinstance(box, QComboBox) else None
        cut.addWidget(self.cut_mode)
        cut.addWidget(self.cut_value)
        pl.addLayout(cut)
        self.cut_note = label("", "small")
        pl.addWidget(self.cut_note)
        self.balance_label = label("", "small")
        pl.addWidget(self.balance_label)
        self.balance = QSlider(Qt.Orientation.Horizontal)
        self.balance.setRange(0, 100)
        self.balance.setSingleStep(5)
        self.balance.setPageStep(10)
        self.balance.setAccessibleName("Share from your own top artists")
        self.balance.valueChanged.connect(self._balance_text)
        pl.addWidget(self.balance)
        private_box, self.private = check_with_note("Make the playlist private")
        unverified_box, self.unverified = check_with_note(
            "Include unconfirmed artists", "Also keep artists that couldn't be confirmed as human; they're marked "
                                           "in the report.")
        pl.addWidget(private_box)
        pl.addWidget(unverified_box)
        right.addWidget(self._playlist_panel())
        right.addWidget(pk)

        dt_, dtl = frame("panel", spacing=8)
        dtl.addWidget(label("Your data", "h2"))
        self.data_path = label("", "mono")
        self.data_path.setWordWrap(True)
        self.data_path.setMinimumWidth(10)
        dtl.addWidget(self.data_path)
        dtl.addWidget(label("Learning log, reports, caches and settings. Only on this computer.", "small"))
        b = QHBoxLayout()
        b.addWidget(button("Open folder", slot=lambda: open_path(self.ctx.paths.home)))
        b.addStretch(1)
        dtl.addLayout(b)
        right.addWidget(dt_)
        right.addWidget(self._about_panel(win))
        self.remove_btn = None
        if mac.bundle() is not None and not win.ctx.test:
            rm, rml = frame("panel", spacing=8)
            rml.addWidget(label("Remove Music Scout", "h2"))
            rml.addWidget(label("Dragging the app to the Trash leaves your saved sign-ins behind. This removes them "
                                "too, and asks whether to keep your data.", "small"))
            self.remove_btn = button("Remove from this Mac\u2026", "danger", win.remove_from_mac)
            rml.addWidget(button_row(self.remove_btn))
            right.addWidget(rm)
        self.test_reset_btn = self.test_copy_btn = None
        if win.ctx.test:
            tm, tml = frame("panel", spacing=8)
            tml.addWidget(label("Test mode", "h2"))
            tml.addWidget(label("Test mode has its own data and Spotify sign-in. Nothing here changes your real "
                                "(Live) Music Scout. Both buttons restart Music Scout (Test).", "small"))
            self.test_copy_btn = button("Copy my Live data into Test\u2026", slot=win.copy_live_into_test,
                                        tip="Test with your real history: Live is only read, never changed")
            self.test_reset_btn = button("Reset test\u2026", "danger", win.reset_test,
                                         tip="Delete Test mode's data and sign-in and start again from setup")
            tml.addWidget(button_row(self.test_copy_btn, self.test_reset_btn))
            right.addWidget(tm)
        right.addStretch(1)

        cols.addLayout(left, 1)
        cols.addLayout(right, 1)
        self.body.addLayout(cols)
        self.reflow(cols, 120)
        self.body.addStretch(1)
        # Beside the heading, as on Appearance: you see them as soon as you open Settings. What Save did goes
        # on its own line under the heading, so a longer message never squeezes the buttons.
        self.saved = label("", "small")
        self.saved.setAccessibleName("Save status")
        self.saved.setVisible(False)
        self.body.insertWidget(1, self.saved)
        self.add_action(button("Undo changes", slot=self.refresh))
        self.save_btn = button("Save", "primary", self._save)
        self.add_action(self.save_btn)

    def _say(self, text: str) -> None:
        self.saved.setText(text)
        self.saved.setVisible(bool(text))

    def _about_panel(self, win) -> QFrame:
        from ..version import VERSION
        ab, abl = frame("panel", spacing=8)
        abl.addWidget(label("About", "h2"))
        self.version_label = label(f"Music Scout {VERSION}" + (" (Test mode)" if win.ctx.test else ""))
        abl.addWidget(self.version_label)
        box, self.check_updates = check_with_note(
            "Tell me when a new version is out",
            "Once a day, Music Scout asks GitHub for the latest version number. Nothing about you is sent.")
        abl.addWidget(box)
        row = QHBoxLayout()
        self.check_now_btn = button("Check now", slot=lambda: win.updater.check_now())
        row.addWidget(self.check_now_btn)
        self.about_download = button("Download", "primary", slot=lambda: win.updater.open_download(),
                                     tip="Opens the download page in your browser")
        row.addWidget(self.about_download)
        row.addStretch(1)
        abl.addLayout(row)
        self.update_status = label("", "small")
        self.update_status.setAccessibleName("Update check")
        abl.addWidget(self.update_status)
        return ab

    def refresh_about(self) -> None:
        """The update check's status line and buttons (they change on their own)."""
        updater = getattr(self.win, "updater", None)
        if updater is None:
            return
        self.update_status.setText(updater.status_text())
        self.update_status.setVisible(bool(self.update_status.text()))
        self.check_now_btn.setEnabled(not updater.checking)
        self.about_download.setVisible(updater.state.available(updater.current) is not None)

    def _playlist_panel(self) -> QFrame:
        """How many artists and songs each playlist has: new ones, and ones you've had before."""
        f, lay = frame("panel", spacing=8)
        head = QHBoxLayout()
        head.addWidget(label("Each playlist", "h2"), 1)
        self.total = label("", "rowName", wrap=False)
        head.addWidget(self.total)
        lay.addLayout(head)
        self.mix = label("", "small")
        lay.addWidget(self.mix)

        def spin(lo: int, hi: int, name: str) -> QSpinBox:
            s = QSpinBox()
            s.setRange(lo, hi)
            s.setAccessibleName(name)
            s.valueChanged.connect(self._playlist_text)
            return s
        self.n_artists, self.n_tracks = spin(5, 50, "New artists"), spin(1, 5, "Songs per new artist")
        self.n_back, self.n_back_tracks = spin(1, 20, "Returning artists"), spin(1, 3, "Songs per returning artist")
        back_box, self.back_on = check_with_note(
            "Bring artists back", "In the same playlist, with songs you haven't had. Artists you removed one song of come "
                                  "first, then past hits. New artists take any empty places.")
        self.back_on.toggled.connect(self._playlist_text)
        rows = (("New artists", self.n_artists), ("Songs each", self.n_tracks), None,
                ("Returning artists", self.n_back), ("Songs each", self.n_back_tracks))
        grid = QGridLayout()
        for i, r in enumerate(rows):
            if r is None:
                grid.addWidget(back_box, i, 0, 1, 2)
            else:
                grid.addWidget(label(r[0], "small"), i, 0)
                grid.addWidget(r[1], i, 1)
        lay.addLayout(grid)
        lay.addWidget(label("What removing a song does", "rowName"))
        lay.addWidget(label("<b>One song:</b> that song won't come back. The artist can, up to 2 times.<br>"
                            "<b>Two songs from different albums:</b> the artist is out, unless you like one of their songs."
                            "<br><b>Liking, saving or following them later:</b> they count as a hit again.", "small", rich=True))
        return f

    def _cutoff_text(self, *_) -> None:
        limit = self.cut_mode.currentIndex() == 0
        self.cut_value.setEnabled(limit)
        self.cut_note.setText("Artists with more fans on Deezer are skipped. This only changes when you change it." if limit
                              else "Artists of any size can come up, very well-known ones too.")

    def _playlist_text(self, *_) -> None:
        on = self.back_on.isChecked()
        for w in (self.n_back, self.n_back_tracks):
            w.setEnabled(on)
        new = self.n_artists.value() * self.n_tracks.value()
        back = self.n_back.value() * self.n_back_tracks.value() if on else 0
        self.total.setText(f"{new + back} songs")
        self.mix.setText(f"{new} from new artists, {back} from returning artists" if back else "All from new artists")

    def _schedule_panel(self, win) -> QFrame:
        from .prefs import SCHEDULE_HOURS
        from .schedule import hour_text
        sc, scl = frame("panel", spacing=8)
        scl.addWidget(label("Schedule", "h2"))
        scl.addWidget(label("Make a new playlist", "small"))
        self.often = Segmented([("0", "Off"), ("1", "Every day"), ("3", "Every 3 days"), ("7", "Every week")], "0")
        self.often.setAccessibleName("How often to make a new playlist")
        self.often.changed.connect(lambda v: self.hour.setEnabled(v != "0"))
        scl.addWidget(self.often)
        at = QHBoxLayout()
        at.addWidget(label("At", "small"))
        self.hour = QComboBox()
        self.hour.setAccessibleName("Time of day for scheduled playlists")
        for h in SCHEDULE_HOURS:
            self.hour.addItem(hour_text(h), h)
        at.addWidget(self.hour)
        at.addStretch(1)
        scl.addLayout(at)
        scl.addWidget(label("If your computer is off or asleep at that time, it runs as soon as it's back on.", "small"))
        login_box, self.login = check_with_note(
            "Start Music Scout when I log in to this computer",
            "Not in Test mode: only your real (Live) Music Scout starts when you log in." if win.ctx.test
            else mac.words("It opens straight into the tray, without a window."))
        self.login.setEnabled(not win.ctx.test)
        scl.addWidget(login_box)
        scl.addWidget(label("When I close the window", "small"))
        self.close_action = QComboBox()
        self.close_action.setAccessibleName("When I close the window")
        for value, text in (("ask", "Ask me"), ("tray", "Keep running in the tray"), ("quit", "Quit Music Scout")):
            self.close_action.addItem(mac.words(text), value)
        scl.addWidget(self.close_action)
        scl.addWidget(label("Scheduled playlists are only made while Music Scout is running.", "small"))
        plays_box, self.play_check = check_with_note(
            "Note what I play once a day",
            "Spotify only remembers your last 50 plays. One quick check a day makes sure the artists you listened "
            "to get credit. It doesn't make a playlist or show a notification.")
        scl.addWidget(plays_box)
        self.last_run = label("", "rowName")
        self.next_run = label("", "rowName")
        self.plays_at = label("", "rowName")
        cells = []
        for title, value in (("Last playlist", self.last_run), ("Next playlist", self.next_run),
                             ("Plays last noted", self.plays_at)):
            cell = QWidget()
            cl = QVBoxLayout(cell)
            cl.setContentsMargins(0, 0, 0, 0)
            cl.setSpacing(2)
            cl.addWidget(label(title, "small"))
            value.setWordWrap(True)
            cl.addWidget(value)
            cells.append(cell)
        status = ResponsiveGrid(cells, 14, max_cols=3, spacing=10)
        scl.addWidget(status)
        self.paused_box, pbl = frame("panel", vertical=False)
        pbl.addWidget(label("The schedule is paused. No playlists are made until you resume it."), 1)
        pbl.addWidget(button("Resume", slot=win.toggle_pause))
        scl.addWidget(self.paused_box)
        self.schedule_problem = label("", "bad")
        scl.addWidget(self.schedule_problem)
        self.recheck_line = label("", "small")
        self.recheck_line.setWordWrap(True)
        scl.addWidget(self.recheck_line)
        where = "System Settings" if mac.MAC else "Windows Settings" if sys.platform == "win32" else ""
        scl.addWidget(label("Notifications appear when a playlist is ready and when something needs your attention."
                            + (f" You can turn them off in {where} › Notifications." if where else ""), "small"))
        return sc

    def refresh_schedule(self) -> None:
        """Only the status lines (they change on their own); the choices change only on refresh()."""
        from .schedule import ScheduleState, texts
        bg = self.win.background
        prefs = self.ctx.prefs
        t = bg.texts() if bg is not None else texts(prefs, self.ctx.paths, ScheduleState.load(self.ctx.paths.home))
        self.last_run.setText(t["last"])
        self.next_run.setText(t["next"])
        self.plays_at.setText(t["plays"])
        self.paused_box.setVisible(bool(prefs.schedule_days and prefs.schedule_paused))
        self.schedule_problem.setText(f"Last scheduled run: {t['problem']}" if t["problem"] else "")
        self.recheck_line.setText(t.get("recheck", ""))
        self.recheck_line.setVisible(bool(t.get("recheck")))
        self.schedule_problem.setVisible(bool(self.schedule_problem.text()))

    def refresh(self) -> None:
        ctx = self.ctx
        s = ctx.saved_settings
        self.client_id.setText(s.spotify_client_id)
        self._show_id(False)
        self.redirect.setText(s.redirect_uri)
        self.lastfm.setText(s.lastfm_username)
        env = [n for n in ctx.env_overrides if n in ("spotify_client_id", "redirect_uri", "lastfm_username")]
        names = {"spotify_client_id": "Client ID", "redirect_uri": "redirect address", "lastfm_username": "Last.fm username"}
        self.env_note.setText(env_note([names[n] for n in env]))
        self.env_note.setVisible(bool(env))
        signed = ctx.signed_in()
        self.sp_state.setText("Signed in" if signed else "Not signed in")
        self.sp_state.setObjectName("ok" if signed else "bad")
        self.sp_state.style().unpolish(self.sp_state)
        self.sp_state.style().polish(self.sp_state)
        self.sign_out_btn.setEnabled(signed and not self.win.running)
        self.sign_in_btn.setEnabled(not self.win.running)
        for b in (self.test_copy_btn, self.test_reset_btn):
            if b is not None:
                b.setEnabled(not self.win.running)
        if self.remove_btn is not None:
            self.remove_btn.setEnabled(not self.win.running)
        dc = ctx.discogs_connected()
        self.dc_state.setText("Connected" if dc else "Not connected")
        self.dc_state.setObjectName("ok" if dc else "muted")
        self.dc_state.style().unpolish(self.dc_state)
        self.dc_state.style().polish(self.dc_state)
        self.dc_remove.setEnabled(dc)
        for w in (self.dc_label, self.dc_token):
            w.setVisible(dc)
        r = ctx.prefs.run
        self.cut_mode.setCurrentIndex(1 if r.max_listeners == 0 else 0)
        self.cut_value.setValue(r.max_listeners or Deezer.default_max_audience)
        self._cutoff_text()
        self.balance.setValue(r.balance)
        self._balance_text(r.balance)
        self.n_artists.setValue(r.artists)
        self.n_tracks.setValue(r.tracks_per_artist)
        self.back_on.setChecked(r.returning > 0)
        self.n_back.setValue(r.returning or RunOptions.returning)
        self.n_back_tracks.setValue(r.returning_tracks)
        self._playlist_text()
        self.private.setChecked(not r.public)
        p = ctx.prefs
        self.often.set(str(p.schedule_days))
        self.hour.setCurrentIndex(max(0, self.hour.findData(p.schedule_hour)))
        self.hour.setEnabled(bool(p.schedule_days))
        self.login.setChecked(p.start_at_login and not ctx.test)
        self.close_action.setCurrentIndex(max(0, self.close_action.findData(p.close_action)))
        self.play_check.setChecked(p.play_check)
        self.check_updates.setChecked(p.check_updates)
        self.refresh_schedule()
        self.refresh_about()
        self.unverified.setChecked(r.include_unverified)
        # zero-width spaces after each separator let a long path wrap at a folder boundary
        self.data_path.setText(str(ctx.paths.home).replace("\\", "\\\u200b").replace("/", "/\u200b"))
        self._say("")
        self._check()

    def _balance_text(self, v: int) -> None:
        self.balance_label.setText(f"At least {v}% from your own top artists; the rest from past hits")

    def _check(self) -> None:
        cid = self.client_id.text().strip()
        from_env = "spotify_client_id" in self.ctx.env_overrides   # runs use .env's Client ID (R2-F1)
        missing = None if from_env else "No Spotify Client ID yet: runs can't start without one."
        p = (client_id_problem(cid) if cid else missing) or redirect_problem(self.redirect.text().strip())
        self.problem.setText(p or "")
        self.problem.setVisible(bool(p))

    def _save(self) -> None:
        from dataclasses import replace
        from .job import save_settings
        cid = self.client_id.text().strip()
        old_cid = self.ctx.saved_settings.spotify_client_id
        try:
            problem = save_settings(self.ctx, cid, self.redirect.text(), self.lastfm.text())
        except OSError:
            self.win.change_failed("settings.json")
            return
        if problem:
            self._say("")
            QMessageBox.warning(self, "Not saved", problem)
            return
        cutoff = self.cut_value.value() if self.cut_mode.currentIndex() == 0 else 0
        self.ctx.prefs.run = replace(self.ctx.prefs.run, max_listeners=cutoff, balance=self.balance.value(),
                                     artists=self.n_artists.value(), tracks_per_artist=self.n_tracks.value(),
                                     returning=self.n_back.value() if self.back_on.isChecked() else 0,
                                     returning_tracks=self.n_back_tracks.value(),
                                     public=not self.private.isChecked(),
                                     include_unverified=self.unverified.isChecked())
        p = self.ctx.prefs
        p.schedule_days = next((int(v) for v, b in self.often.buttons.items() if b.isChecked()), 0)
        p.schedule_hour = self.hour.currentData() or 9
        p.close_action = self.close_action.currentData() or "ask"
        p.play_check = self.play_check.isChecked()
        p.check_updates = self.check_updates.isChecked()
        if not self.ctx.test:
            p.start_at_login = self.login.isChecked()
        self.win.save_prefs()
        from . import autostart
        login_problem = autostart.sync(p.start_at_login, test=self.ctx.test)
        if login_problem:
            QMessageBox.warning(self, "Start at login", login_problem)
        self.refresh()
        self._say("Saved." + (" Sign in again to use the new Client ID." if cid and cid.lower() != old_cid else ""))
        self.win.refresh_status()

    def _sign_out(self) -> None:
        if QMessageBox.question(self, "Sign out", "Sign out of Spotify on this computer? The next run opens your "
                                "browser to sign in again.") != QMessageBox.StandardButton.Yes:
            return
        try:
            self.ctx.tokens().clear()
            (self.ctx.paths.cache / "spotify_token.json").unlink(missing_ok=True)
        except Exception:  # noqa: BLE001 - the password store or a locked file
            self.win.change_failed("your Spotify sign-in")
        self.refresh()
        self.win.refresh_status()

    def _show_id(self, on: bool | None = None) -> None:
        """Show or hide the Client ID. on None: the other way around (the button)."""
        hidden = self.client_id.echoMode() == QLineEdit.EchoMode.Password
        on = hidden if on is None else on
        self.client_id.setEchoMode(QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password)
        self.show_id.setText("Hide" if on else "Show")
        self.show_id.setAccessibleName(("Hide" if on else "Show") + " the Client ID")

    def _set_discogs(self) -> None:
        token, ok = QInputDialog.getText(self, "Discogs token", "Paste your Discogs personal token:",
                                         QLineEdit.EchoMode.Password)
        token = token.strip()
        if not ok or not token:
            return
        if not token.isascii() or not token.isprintable() or " " in token or len(token) > 200:
            QMessageBox.warning(self, "Not saved", "That doesn't look like a Discogs token (it's one word of letters "
                                                   "and numbers). Nothing changed.")
            return
        try:
            self.ctx.vault.set(DISCOGS_KEY, token)
            if self.win.background is not None:
                self.win.background.styles_after = None      # a new token: ask for genres straight away
        except Exception:  # noqa: BLE001 - the password store refused
            self.win.change_failed("the Discogs token")
        self.refresh()

    def _remove_discogs(self) -> None:
        try:
            self.ctx.vault.delete(DISCOGS_KEY)
        except Exception:  # noqa: BLE001
            self.win.change_failed("the Discogs token")
        self.refresh()


__all__ = ["TodayPage", "RunPage", "PlaylistsPage", "ReportsPage", "LikesPage", "SettingsPage"]
