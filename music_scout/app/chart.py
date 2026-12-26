"""The "Hits over time" chart on Past playlists: one bar per playlist, split into what became of its artists.

Drawn by hand, so it needs no charting library and follows your theme, text size and color-blind setting."""
from __future__ import annotations

import math

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QSizePolicy, QToolTip, QWidget

from .theme import focus_colour, mix

MAX_BARS = 15        # playlists shown at once; Older and Newer move through the rest
PLOT = 170           # px: the height of the tallest bar
GAP = 2              # px between the parts of a bar
PARTS = (("hits", "Hits"), ("some_interest", "Some interest"), ("waiting", "Waiting"),
         ("no_interest", "No interest"), ("removed", "Removed"))     # bottom of the bar first


def counts(row) -> dict[str, int]:
    return {k: len(row.hits) if k == "hits" else getattr(row, k) for k, _ in PARTS}


def scale_top(rows) -> int:
    """The number at the top of the scale: the largest playlist, rounded up to an even number that halves well."""
    most = max((r.artists for r in rows), default=0)
    step = 4 if most <= 20 else 10 if most <= 100 else 50
    return max(4, math.ceil(most / step) * step)


def part_colours(p) -> dict[str, tuple[str, str]]:
    """{part: (color, stripes)}. Stripes tell parts apart where the color alone can't: "thin" is a dim part with
    light lines (no interest), "bold" a bright one with dark lines the other way (removed, in greyscale)."""
    some = mix(p.liked, p.surface, 0.45)
    return {"hits": (p.liked, ""), "some_interest": (some, ""),
            "waiting": (mix(p.surface, p.text, 0.28), ""), "no_interest": (mix(p.surface, p.text, 0.45), "thin"),
            "removed": (p.disliked, "bold" if _grey(some) and _grey(p.disliked) else "")}


def _grey(h: str) -> bool:
    v = [int(h[i:i + 2], 16) for i in (1, 3, 5)]
    return max(v) - min(v) < 24


class HitsChart(QWidget):
    """rows: PlaylistRow, newest first, like the table under it. picked(i) says which one was chosen."""
    picked = Signal(int)
    paged = Signal()      # other playlists are in view now

    def __init__(self, win, date_text):
        super().__init__()
        self.win, self.date_text = win, date_text
        self.rows, self.selected, self.first = [], -1, 0     # first: index of the newest playlist in view
        self._over, self._followed = -1, False
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)         # like the buttons: the ring follows the keyboard
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName("Hits over time")

    # ---- what's in view -------------------------------------------------------------------------------------
    def set_rows(self, rows) -> None:
        self.rows, self.selected, self.first, self._over, self._followed = list(rows), -1, 0, -1, False
        self._fit()
        self.paged.emit()

    def select(self, i: int) -> None:
        """Chosen in the table: mark it here too, and bring it into view."""
        self.selected = i if 0 <= i < len(self.rows) else -1
        if self.selected >= 0 and not self.first <= i < self.first + self.per_page():
            self._go(i if i < self.first else i - self.per_page() + 1)
        self._followed = self.selected >= 0
        self.setAccessibleDescription(self.describe(self.selected) if self.selected >= 0 else "")
        self.update()

    def per_page(self) -> int:
        """As many playlists as have room for their date."""
        widest = self.fontMetrics().horizontalAdvance("Dec 30") + 12
        return max(1, min(MAX_BARS, int(self._plot_width() // widest)))

    @property
    def can_older(self) -> bool:
        return self.first + self.per_page() < len(self.rows)

    @property
    def can_newer(self) -> bool:
        return self.first > 0

    def older(self) -> None:
        self._followed = False
        self._go(self.first + self.per_page())

    def newer(self) -> None:
        self._followed = False
        self._go(self.first - self.per_page())

    def _go(self, first: int) -> None:
        self.first = max(0, min(first, len(self.rows) - self.per_page()))
        self._over = -1
        self.update()
        self.paged.emit()

    def visible_rows(self) -> list[int]:
        """Indexes into rows, oldest first: left to right in the chart."""
        return list(range(self.first, min(self.first + self.per_page(), len(self.rows))))[::-1]

    def describe(self, i: int) -> str:
        r = self.rows[i]
        n = counts(r)
        lines = [f"{self.date_text(r.created)}: {r.artists} artist{'s' if r.artists != 1 else ''}",
                 f"{n['hits']} hit{'s' if n['hits'] != 1 else ''}"]
        return "\n".join(lines + [f"{n[k]} {name.lower()}" for k, name in PARTS[1:] if n[k]])

    # ---- measuring ------------------------------------------------------------------------------------------
    def _small(self) -> QFont:
        f = QFont(self.font())
        f.setPointSizeF(max(f.pointSizeF() * 0.9, 1))
        return f

    def _left(self) -> int:
        return self.fontMetrics().horizontalAdvance("000") + 6

    def _plot_width(self) -> float:
        return max(self.width() - self._left(), 1)

    def _legend(self) -> list[tuple[str, str, float, int]]:
        """(part, name, x, line) for each part of the legend, wrapped to the width. "No interest" only shows
        once there is some: it takes four weeks without a reaction."""
        fm, x, line, out = self.fontMetrics(), 0.0, 0, []
        for k, name in PARTS:
            if k == "no_interest" and not any(r.no_interest for r in self.rows):
                continue
            w = 16 + fm.horizontalAdvance(name)
            if x and x + w > self.width():
                x, line = 0.0, line + 1
            out.append((k, name, x, line))
            x += w + 18
        return out

    def _top(self) -> int:
        h = self.fontMetrics().height()
        return (self._legend()[-1][3] + 1) * (h + 4) + 8 + h + 4      # the legend, then room for a bar's number

    def _fit(self) -> None:
        h = self._top() + PLOT + self.fontMetrics().height() + 14
        if h != self.height() or self.minimumHeight() != h:
            self.setFixedHeight(h)

    def column(self, place: int) -> QRectF:
        n = max(len(self.visible_rows()), 1)
        # Few playlists: keep the bars together at the left instead of spreading two across the page.
        w = min(self._plot_width() / n, 110)
        y = self._top() - self.fontMetrics().height() - 8
        return QRectF(self._left() + place * w, y, w, self.height() - y)

    def _at(self, pos: QPointF) -> int:
        for place, i in enumerate(self.visible_rows()):
            if self.column(place).contains(pos):
                return i
        return -1

    # ---- events ---------------------------------------------------------------------------------------------
    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._fit()
        if self.rows:
            self._go(self.first)
            if self._followed:     # the chosen playlist was in view: keep it there (not if you'd paged away)
                self.select(self.selected)

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._fit()
            self.update()
            self.paged.emit()

    def mouseMoveEvent(self, e):
        i = self._at(e.position())
        self.setCursor(Qt.CursorShape.PointingHandCursor if i >= 0 else Qt.CursorShape.ArrowCursor)
        if i != self._over:
            self._over = i
            self.update()

    def leaveEvent(self, e):
        self._over = -1
        self.update()
        super().leaveEvent(e)

    def mousePressEvent(self, e):
        i = self._at(e.position())
        if e.button() == Qt.MouseButton.LeftButton and i >= 0:
            self.picked.emit(i)

    def keyPressEvent(self, e):
        last = len(self.rows) - 1
        to = {Qt.Key.Key_Left: min(self.selected + 1, last), Qt.Key.Key_Right: max(self.selected - 1, 0),
              Qt.Key.Key_Home: last, Qt.Key.Key_End: 0}.get(e.key())
        if to is None or last < 0:
            return super().keyPressEvent(e)
        self.picked.emit(to)

    def focusInEvent(self, e):
        super().focusInEvent(e)
        self.update()

    def focusOutEvent(self, e):
        super().focusOutEvent(e)
        self.update()

    def event(self, e):
        if e.type() == QEvent.Type.ToolTip:
            i = self._at(QPointF(e.pos()))
            if i >= 0:
                QToolTip.showText(e.globalPos(), self.describe(i), self)
            else:
                QToolTip.hideText()
            return True
        return super().event(e)

    # ---- drawing --------------------------------------------------------------------------------------------
    @staticmethod
    def _fill(q: QPainter, shape: QPainterPath, colour: str, stripes: str, surface: str) -> None:
        q.fillPath(shape, QColor(mix(surface, colour, 0.35) if stripes == "thin" else colour))
        if stripes:
            q.fillPath(shape, QBrush(QColor(colour if stripes == "thin" else surface),
                                     Qt.BrushStyle.BDiagPattern if stripes == "thin" else Qt.BrushStyle.FDiagPattern))

    def paintEvent(self, _):
        p, q = self.win.palette, QPainter(self)
        q.setRenderHint(QPainter.RenderHint.Antialiasing)
        fm = self.fontMetrics()
        colours, h, top = part_colours(p), fm.height(), self._top()
        q.setFont(self.font())
        for k, name, x, line in self._legend():
            y = line * (h + 4)
            box = QPainterPath()
            box.addRoundedRect(QRectF(x, y + (h - 10) / 2, 10, 10), 2, 2)
            self._fill(q, box, *colours[k], p.surface)
            q.setPen(QColor(p.text2))
            q.drawText(QPointF(x + 16, y + fm.ascent()), name)
        # The scale: lines at the top, the middle and zero.
        most, base = scale_top(self.rows), top + PLOT
        for value in (most, most // 2, 0):
            y = base - PLOT * value / most
            q.setPen(QPen(QColor(p.border if value else (p.edge or p.border)), 1))
            q.drawLine(QPointF(self._left(), y + .5), QPointF(self.width(), y + .5))
            q.setPen(QColor(p.muted))
            q.setFont(self._small())
            q.drawText(QRectF(0, y - h, self._left() - 8, 2 * h),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, str(value))
        bold = QFont(self.font())
        bold.setWeight(QFont.Weight.DemiBold)
        for place, i in enumerate(self.visible_rows()):
            r, col = self.rows[i], self.column(place)
            chosen = i == self.selected
            if chosen or i == self._over:
                back = QPainterPath()
                back.addRoundedRect(col.adjusted(1, 1, -1, -1), 6, 6)
                q.fillPath(back, QColor(p.highlight if chosen else p.panel2))
                if chosen and (self.hasFocus() or p.hc):
                    q.setPen(QPen(QColor(focus_colour(p)), 2))
                    q.drawPath(back)
            n = counts(r)
            width = min(col.width() * 0.45, 34)
            x, y = col.center().x() - width / 2, float(base)
            shown = [k for k, _ in PARTS if n[k]]
            for k in shown:
                tall = PLOT * n[k] / most
                seg = QRectF(x, y - tall, width, max(tall - (GAP if k != shown[0] else 0), 1))
                shape = QPainterPath()
                if k == shown[-1]:      # only the top of the bar is rounded
                    c = min(4.0, seg.height())
                    shape.moveTo(seg.bottomLeft())
                    shape.lineTo(seg.left(), seg.top() + c)
                    shape.quadTo(seg.topLeft(), QPointF(seg.left() + c, seg.top()))
                    shape.lineTo(seg.right() - c, seg.top())
                    shape.quadTo(seg.topRight(), QPointF(seg.right(), seg.top() + c))
                    shape.lineTo(seg.bottomRight())
                    shape.closeSubpath()
                else:
                    shape.addRect(seg)
                self._fill(q, shape, *colours[k], p.surface)
                y -= tall
            q.setFont(bold)
            q.setPen(QColor(p.text))
            q.drawText(QRectF(col.left(), y - h - 3, col.width(), h), Qt.AlignmentFlag.AlignCenter, str(n["hits"]))
            q.setFont(bold if chosen else self.font())
            q.setPen(QColor(p.text if chosen else p.muted))
            q.drawText(QRectF(col.left(), base + 6, col.width(), h), Qt.AlignmentFlag.AlignCenter,
                       self.date_text(r.created))
        q.end()
