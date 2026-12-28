"""In Likes and dislikes: asks why you removed an artist. Without an answer Music Scout learns nothing from the removal; the artist just
isn't suggested again. The answers go in feedback.txt and known_artists.txt (appdata.answer_removal)."""
from __future__ import annotations

import datetime as dt
import html
import math

from PySide6.QtWidgets import QBoxLayout, QFrame, QSizePolicy, QVBoxLayout, QWidget

from .. import appdata
from .qtbits import button, clear_layout, frame, label

PER_PAGE = 5
NAMED = 2           # starting artists named in a row


def _through(via: list[str]) -> str:
    names = via[:NAMED]
    more = f" and {len(via) - NAMED} more" if len(via) > NAMED else ""
    return (", ".join(names) + more) if more else " and ".join(names)


def _note(r, choice: str | None) -> str:
    who = _through(r.via)
    if choice == appdata.NOT_FOR_ME:
        return "Fewer artists like this one" + (f", and it counts against {who} as a starting point." if who else ".")
    if choice == appdata.KNOWN:
        return "Added to Never recommend. It doesn't count against " + (f"{who} or " if who else "") + "similar artists."
    return "No answer yet, so nothing is learned from this."


class WhyRemoved(QFrame):
    """Every removal without a reason, a page at a time. Hidden when there are none."""

    def __init__(self, page):
        super().__init__()
        self.page, self.win = page, page.win
        self.setObjectName("panel")
        self.choices: dict[str, str] = {}
        self.items, self.rows, self.at = [], {}, 0
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)
        self.head = label("", "h2")
        lay.addWidget(self.head)
        lay.addWidget(label("Music Scout won't suggest them again either way. It only learns why if you tell it.", "small"))
        self.list = QVBoxLayout()
        self.list.setSpacing(6)
        lay.addLayout(self.list)
        self.pager = QWidget()
        self.pager.setObjectName("plain")
        pages = QBoxLayout(QBoxLayout.Direction.LeftToRight, self.pager)
        pages.setContentsMargins(0, 0, 0, 0)
        pages.setSpacing(8)
        self.back = button("‹ Previous", slot=lambda: self.turn(-1))
        self.next = button("Next ›", slot=lambda: self.turn(1))
        self.where = label("", "small", wrap=False)
        for w in (self.back, self.where, self.next):
            pages.addWidget(w)
        pages.addStretch(1)
        lay.addWidget(self.pager)
        page.reflow(pages, 0)
        foot = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        foot.setSpacing(8)
        self.all_btn = button("", slot=self._all, tip="Marks every one, on all pages. Nothing is saved until you press Save.")
        self.save_btn = button("Save", "primary", self.save)
        foot.addWidget(self.all_btn)
        foot.addStretch(1)
        self.picked = label("", "small", wrap=False)
        foot.addWidget(self.picked)
        foot.addWidget(self.save_btn)
        lay.addLayout(foot)
        page.reflow(foot, 60)
        lay.addWidget(label("No answer? Then Music Scout learns nothing from it.", "small"))
        self.setVisible(False)
        self._mine: list = []       # the reflow entries of the rows, replaced with them

    # ---- showing --------------------------------------------------------------------------------------------
    def set_items(self, items: list) -> None:
        """items: insights.unanswered(...). Answers you've picked but not saved are kept."""
        here = {r.key for r in items}
        self.choices = {k: v for k, v in self.choices.items() if k in here}
        changed = [(r.key, r.via) for r in items] != [(r.key, r.via) for r in self.items]
        self.items = items
        if changed:
            self._fill()
        self.setVisible(bool(items))
        self._count()

    def _fill(self) -> None:
        self.page._reflows = [e for e in self.page._reflows if e not in self._mine]
        self._mine, self.rows = [], {}
        clear_layout(self.list)
        n, days = len(self.items), {r.picked for r in self.items}
        self.head.setText(
            f"You removed {n} artist{'s' if n != 1 else ''} from your "
            + (f"{_day(next(iter(days)))} playlist" if len(days) == 1 and _day(next(iter(days))) else "playlists")
            + ". Why?")
        pages = max(1, math.ceil(n / PER_PAGE))
        self.at = min(self.at, pages - 1)          # saving can empty the last page
        for r in self.items[self.at * PER_PAGE:(self.at + 1) * PER_PAGE]:
            self._row(r)
        self.where.setText(f"Page {self.at + 1} of {pages}")
        self.back.setEnabled(self.at > 0)
        self.next.setEnabled(self.at < pages - 1)
        self.pager.setVisible(pages > 1)
        self.all_btn.setText(f"Not for me: all {n}")
        self.all_btn.setVisible(n > 1)
        self.page.apply_reflow()

    def _row(self, r) -> None:
        box, inner = frame("inner", spacing=2, margins=(12, 8, 12, 8))
        row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        row.setSpacing(12)
        words = QWidget()
        words.setObjectName("plain")
        words.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        words.setMinimumWidth(120)
        wl = QVBoxLayout(words)
        wl.setContentsMargins(0, 0, 0, 0)
        wl.setSpacing(1)
        through = f" <span>· found through {html.escape(_through(r.via))}</span>" if r.via else ""
        wl.addWidget(label(f"<b>{html.escape(r.name)}</b>{through}", rich=True))
        note = label("", "small")
        wl.addWidget(note)
        row.addWidget(words, 1)
        pair = QWidget()
        pair.setObjectName("plain")
        pl = QBoxLayout(QBoxLayout.Direction.LeftToRight, pair)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.setSpacing(6)
        buttons = {}
        for why, text in ((appdata.NOT_FOR_ME, "Not for me"), (appdata.KNOWN, "Already know them")):
            b = buttons[why] = button(text, "segment", lambda _=False, w=why: self.choose(r.key, w))
            b.setCheckable(True)
            b.setAccessibleName(f"{text}: {r.name}")
            pl.addWidget(b)
        pl.addStretch(1)
        row.addWidget(pair)
        inner.addLayout(row)
        self.list.addWidget(box)
        self.rows[r.key] = (r, note, buttons)
        before = len(self.page._reflows)
        both = list(buttons.values())

        def pair_width() -> int:
            return sum(b.minimumSizeHint().width() for b in both) + pl.spacing()
        # 60: this card's margins and the row's. The two buttons go under each other when they don't fit either.
        self.page.reflow(pl, 0, need=lambda: pair_width() + 60)
        self.page.reflow(row, 90, need=lambda: words.minimumWidth() + row.spacing() + pair_width() + 60)
        self._mine += self.page._reflows[before:]
        self._mark(r.key)

    def _mark(self, key: str) -> None:
        if key in self.rows:
            r, note, buttons = self.rows[key]
            note.setText(_note(r, self.choices.get(key)))
            for why, b in buttons.items():
                b.setChecked(self.choices.get(key) == why)

    def _count(self) -> None:
        n = len(self.choices)
        self.picked.setText(f"{n} of {len(self.items)} answered" if n else "")
        self.save_btn.setEnabled(n > 0)

    def turn(self, by: int) -> None:
        """Another page. What you've picked on the others is kept."""
        self.at = max(0, self.at + by)
        self._fill()

    # ---- answering ------------------------------------------------------------------------------------------
    def choose(self, key: str, why: str) -> None:
        """Pick an answer; the same button again takes it back."""
        if self.choices.get(key) == why:
            del self.choices[key]
        else:
            self.choices[key] = why
        self._mark(key)
        self._count()

    def _all(self) -> None:
        for r in self.items:
            self.choices[r.key] = appdata.NOT_FOR_ME
            self._mark(r.key)
        self._count()

    def save(self) -> None:
        """Save the answers from every page; the ones you left open stay listed."""
        picked = [(r.name, self.choices[r.key]) for r in self.items if r.key in self.choices]
        data = self.win.ctx.paths.data
        if picked:
            self.win.change_files("feedback.txt or known_artists.txt",
                                  lambda: [appdata.answer_removal(data, name, why) for name, why in picked])


def _day(iso: str) -> str:
    try:
        d = dt.date.fromisoformat(iso)
    except ValueError:
        return ""
    return f"{d:%b} {d.day}"
