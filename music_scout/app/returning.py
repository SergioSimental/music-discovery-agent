"""Returning artists in the window: the tables on Today and Past playlists, and the question in Likes and dislikes
about an artist you marked "Not for me" and have since followed, saved or liked."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics
from PySide6.QtWidgets import (QAbstractItemView, QBoxLayout, QButtonGroup, QHBoxLayout, QHeaderView, QSizePolicy, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from .. import appdata
from .qtbits import ResponsiveGrid, button, card, clear_layout, frame, label

CHIPS = {"Split": "chipSplit", "Past hit": "chipHit"}
ASK_AT_ONCE = 3
CELL_SIDES = 24         # the theme's padding left and right of a cell's text, and Qt's own margin
WRAP = Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignLeft


class _Table(QTableWidget):
    """Rows are as tall as their wrapped text and chip need, also after the columns change width."""

    def fit_rows(self) -> None:
        for r in range(self.rowCount()):
            # Worked out here: Qt forgets the theme's padding when it wraps text, and doesn't count the chip.
            chip = self.cellWidget(r, 0)
            pad = max(self.sizeHintForIndex(self.model().index(r, 0)).height() - self.fontMetrics().height(), 0)
            tall = chip.sizeHint().height() if chip is not None else 0
            for c in range(1, self.columnCount()):
                it = self.item(r, c)
                if it is not None:
                    fm = QFontMetrics(self._bold() if it.font().bold() else self.font())
                    room = max(self.columnWidth(c) - CELL_SIDES, 20)
                    tall = max(tall, fm.boundingRect(0, 0, room, 10_000, WRAP, it.text()).height())
            self.setRowHeight(r, tall + pad)

    def _bold(self) -> QFont:
        f = QFont(self.font())
        f.setBold(True)
        return f

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.fit_rows()

    def showEvent(self, e):
        super().showEvent(e)
        self.fit_rows()


class Tabs(QWidget):
    """New artists / Returning artists: buttons side by side, or under each other when they don't fit."""
    changed = Signal(str)

    def __init__(self, page, options: list[tuple[str, str]]):
        super().__init__()
        self.setObjectName("plain")
        lay = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        self.group, self.buttons = QButtonGroup(self), {}
        for value, text in options:
            b = self.buttons[value] = button(text, "segment", lambda _=False, v=value: self.changed.emit(v))
            b.setCheckable(True)
            self.group.addButton(b)
            lay.addWidget(b)
        lay.addStretch(1)
        self.set(options[0][0])
        page.reflow(lay, 0, need=lambda: sum(b.minimumSizeHint().width() + lay.spacing() for b in self.buttons.values()))

    def set(self, value: str) -> None:
        self.buttons[value].setChecked(True)


def returning_table(headings: list[str], stretch=()) -> QTableWidget:
    """A table to read, whose first column is Split or Past hit."""
    t = _Table(0, len(headings))
    t.setHorizontalHeaderLabels(headings)
    t.verticalHeader().setVisible(False)
    t.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
    t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    t.setWordWrap(True)
    t.setShowGrid(False)
    h = t.horizontalHeader()
    h.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    for i in stretch:
        h.setSectionResizeMode(i, QHeaderView.ResizeMode.Stretch)
    h.setMinimumSectionSize(t.fontMetrics().averageCharWidth() * 14)
    t.setMinimumHeight(360)
    return t


def _chip(kind: str) -> QWidget:
    w = QWidget()
    w.setObjectName("plain")
    lay = QHBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.addWidget(label(kind, CHIPS.get(kind, "chip"), wrap=False), 0, Qt.AlignmentFlag.AlignVCenter)
    lay.addStretch(1)
    return w


def fill_returning(t: QTableWidget, rows: list[tuple[str, list]]) -> None:
    """rows: [(kind, [text, or (text, color), for each other column])]"""
    for r in range(t.rowCount()):
        old = t.cellWidget(r, 0)
        if old is not None:
            old.hide()
    t.setRowCount(0)
    t.setRowCount(len(rows))
    for r, (kind, cells) in enumerate(rows):
        chip = _chip(kind)
        t.setCellWidget(r, 0, chip)
        chip.ensurePolished()
        t.setItem(r, 0, QTableWidgetItem(" "))
        t.item(r, 0).setData(Qt.ItemDataRole.AccessibleTextRole, kind)
        for c, cell in enumerate(cells, 1):
            text, color = cell if isinstance(cell, tuple) else (cell, None)
            it = QTableWidgetItem(text)
            if color:
                it.setForeground(QColor(color))
                font = it.font()
                font.setBold(True)
                it.setFont(font)
            t.setItem(r, c, it)
    t.fit_rows()


def _day(d) -> str:
    return f"{d:%b} {d.day}"


class ReturnedView(QWidget):
    """Past playlists › Returning artists."""

    def __init__(self, win):
        super().__init__()
        self.win = win
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(16)
        c1, self.c1v, self.c1s = card("Came back", "–")
        c2, self.c2v, self.c2s = card("Settled", "–")
        c3, self.c3v, self.c3s = card("Songs you liked", "–", "Or added to a playlist")
        self.cards = ResponsiveGrid([c1, c2, c3], 22, max_cols=3, spacing=6)
        lay.addWidget(self.cards)
        self.table = returning_table(["Was", "Artist", "Playlist", "New songs", "What happened"],
                                     stretch=(1, 3, 4))
        lay.addWidget(self.table, 1)
        self.note = label("Returning artists aren't counted as hits of their playlists, so those numbers stay about "
                          "new artists.", "small")
        lay.addWidget(self.note)
        self.empty = label("Nobody has come back yet. Artists you removed one song of, and past hits, return in your next "
                           "playlist with other songs. A preview doesn't count.", "muted")
        lay.addWidget(self.empty)
        lay.addStretch(0)

    def show_rows(self, x) -> None:
        """x: appdata.Returned"""
        has = bool(x.rows)
        self.cards.setVisible(has and self.win.appearance.show_cards)
        self.table.setVisible(has)
        self.note.setVisible(has)
        self.empty.setVisible(not has)
        if not has:
            fill_returning(self.table, [])
            return
        self.c1v.setText(f"{x.artists} artist{'s' if x.artists != 1 else ''}")
        self.c1s.setText(f"In {x.playlists} playlist{'s' if x.playlists != 1 else ''}")
        self.c2v.setText(f"{x.now_hits + x.now_out} of {x.split} split artist{'s' if x.split != 1 else ''}"
                         if x.split else "–")
        self.c2s.setText(f"{x.now_hits} became {'a hit' if x.now_hits == 1 else 'hits'} · {x.now_out} out" if x.split else "No split artists came back")
        self.c3v.setText(f"{x.kept} of {x.songs}")
        p = self.win.palette
        ink = {"good": p.liked, "bad": p.disliked}
        fill_returning(self.table, [(r.kind, [r.name, _day(r.day), ", ".join(r.songs),
                                              (r.happened, ink.get(r.tone))]) for r in x.rows])


class AskAgain(QWidget):
    """"You marked Woods "Not for me", but have since followed them. Keep it that way?" Until you answer they stay
    out. Answers can be undone while the window is open."""

    def __init__(self, page):
        super().__init__()
        self.page, self.win = page, page.win
        self.setObjectName("plain")
        self.lay = QVBoxLayout(self)
        self.lay.setContentsMargins(0, 0, 0, 0)
        self.lay.setSpacing(8)
        self.answered: dict[str, str] = {}      # name -> "allow" or "keep", newest last
        self.items, self._mine = [], []
        self.setVisible(False)

    def set_items(self, items: list[tuple[str, str]]) -> None:
        self.items = items
        self.page._reflows = [e for e in self.page._reflows if e not in self._mine]
        self._mine = []
        clear_layout(self.lay)
        asked = {name for name, _ in items}
        for name, did in items[:ASK_AT_ONCE]:
            self._row(f"You marked {name} “Not for me”, but have since {did}. Keep it that way?",
                      f"Until you answer, {name} stays out. If you choose Keep, you won't be asked about them again.",
                      [button("Allow again", slot=lambda _=False, n=name: self.answer(n, "allow")),
                       button("Keep", "primary", lambda _=False, n=name: self.answer(n, "keep"))], name)
        if len(items) > ASK_AT_ONCE:
            self.lay.addWidget(label(f"{len(items) - ASK_AT_ONCE} more after these.", "small"))
        for name, said in self.answered.items():
            if name not in asked:
                self._row(f"{name} is allowed again, and counts as a hit from the next run." if said == "allow" else
                          f"{name} stays Not for me. You won't be asked again.", "",
                          [button("Undo", slot=lambda _=False, n=name: self.undo(n))], name)
        self.setVisible(self.lay.count() > 0)
        self.page.apply_reflow()

    def _row(self, text: str, note: str, buttons: list, name: str) -> None:
        box, inner = frame("panel", margins=(16, 10, 16, 10))
        row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        row.setSpacing(16)
        words = QWidget()
        words.setObjectName("plain")
        words.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        words.setMinimumWidth(160)
        wl = QVBoxLayout(words)
        wl.setContentsMargins(0, 0, 0, 0)
        wl.setSpacing(2)
        said = label(text)
        if note:
            said.setObjectName("rowName")
        wl.addWidget(said)
        if note:
            wl.addWidget(label(note, "small"))
        row.addWidget(words, 1)
        side = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        side.setSpacing(8)
        for b in buttons:
            b.setAccessibleName(f"{b.text()}: {name}")
            side.addWidget(b)
        row.addLayout(side)
        inner.addLayout(row)
        self.lay.addWidget(box)
        before = len(self.page._reflows)

        def side_width() -> int:
            return sum(b.minimumSizeHint().width() for b in buttons) + side.spacing() * (len(buttons) - 1)
        self.page.reflow(side, 0, need=lambda: side_width() + 40)
        self.page.reflow(row, 90, need=lambda: words.minimumWidth() + row.spacing() + side_width() + 40)
        self._mine += self.page._reflows[before:]

    # ---- answering ------------------------------------------------------------------------------------------
    def answer(self, name: str, said: str) -> None:
        data = self.win.ctx.paths.data
        self.answered.pop(name, None)
        self.answered[name] = said
        ok = self.win.change_files(*(("feedback.txt", lambda: appdata.Opinions(data).set(name, None)) if said == "allow" else
                                     (appdata.KeepOut.FILE, lambda: appdata.KeepOut(data).add(name))))
        if not ok:
            self.answered.pop(name, None)

    def undo(self, name: str) -> None:
        data, said = self.win.ctx.paths.data, self.answered.pop(name)
        ok = self.win.change_files(*(("feedback.txt", lambda: appdata.Opinions(data).set(name, "-")) if said == "allow" else
                                     (appdata.KeepOut.FILE, lambda: appdata.KeepOut(data).remove(name))))
        if not ok:
            self.answered[name] = said
