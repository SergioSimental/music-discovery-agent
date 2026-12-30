"""The charts: "Hits over time" on Past playlists (one bar per playlist, split into what became of its artists)
and the ones on Insights.

Drawn by hand, so it needs no charting library and follows your theme, text size and color-blind setting."""
from __future__ import annotations

import math

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QAbstractButton, QSizePolicy, QToolTip, QWidget

from .theme import focus_colour, mix

MAX_BARS = 15        # playlists shown at once; Older and Newer move through the rest
PLOT = 170           # px: the height of the tallest bar
GAP = 2              # px between the parts of a bar
PARTS = (("hits", "Hits"), ("some_interest", "Some interest"), ("heard", "Heard, no reaction"),
         ("unheard", "Not heard yet"), ("removed", "Removed or not for me"))     # bottom of the bar first


def counts(row) -> dict[str, int]:
    return {k: len(row.hits) if k == "hits" else getattr(row, k) for k, _ in PARTS}


def scale_top(rows) -> int:
    """The number at the top of the scale: the largest playlist, rounded up to an even number that halves well."""
    most = max((r.artists for r in rows), default=0)
    step = 4 if most <= 20 else 10 if most <= 100 else 50
    return max(4, math.ceil(most / step) * step)


def part_colours(p) -> dict[str, tuple[str, str]]:
    """{part: (color, style)}. A style tells parts apart where the color alone can't: "outline" is an empty box
    (not heard yet: nothing to show), "bold" has dark lines across it (removed, in greyscale)."""
    some = mix(p.liked, p.surface, 0.45)
    return {"hits": (p.liked, ""), "some_interest": (some, ""),
            "heard": (mix(p.surface, p.text, 0.28 if _grey(some) else 0.42), ""),
            "unheard": (mix(p.surface, p.text, 0.55), "outline"),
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
        """(part, name, x, line) for each part of the legend, wrapped to the width."""
        fm, x, line, out = self.fontMetrics(), 0.0, 0, []
        for k, name in PARTS:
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
    def _fill(q: QPainter, shape: QPainterPath, colour: str, style: str, surface: str) -> None:
        if style == "outline":
            r = shape.boundingRect()
            if min(r.width(), r.height()) > 3:       # the line goes inside the shape, so the bars keep their size
                q.save()
                q.setClipPath(shape)
                q.setPen(QPen(QColor(colour), 2.4))
                q.drawPath(shape)
                q.restore()
                return
        q.fillPath(shape, QColor(colour))
        if style == "bold":
            q.fillPath(shape, QBrush(QColor(surface), Qt.BrushStyle.FDiagPattern))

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
                shape = rounded(seg, "top" if k == shown[-1] else "")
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


# ---- Insights -----------------------------------------------------------------------------------------------

def rounded(r: QRectF, side: str = "", c: float = 4.0) -> QPainterPath:
    """A rectangle with one end rounded: "right" (a bar lying down), "top" (one standing up) or neither."""
    shape = QPainterPath()
    if not side:
        shape.addRect(r)
        return shape
    c = min(c, r.width(), r.height())
    shape.setFillRule(Qt.FillRule.WindingFill)
    shape.addRoundedRect(r, c, c)
    shape.addRect(r.adjusted(0, 0, -c, 0) if side == "right" else r.adjusted(0, c, 0, 0))
    return shape.simplified()


class Legend(QWidget):
    """Colored squares with their names, on as many lines as they need."""

    def __init__(self, win, items: list[tuple[str, str]]):
        super().__init__()
        self.win, self.items = win, items       # [(part, name)], parts as in part_colours
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._fit()

    def _places(self) -> list[tuple[str, str, float, int]]:
        fm, x, line, out = self.fontMetrics(), 0.0, 0, []
        for k, name in self.items:
            w = 16 + fm.horizontalAdvance(name)
            if x and x + w > self.width():
                x, line = 0.0, line + 1
            out.append((k, name, x, line))
            x += w + 18
        return out

    def _fit(self) -> None:
        h = (self._places()[-1][3] + 1) * (self.fontMetrics().height() + 4)
        if self.minimumHeight() != h or self.maximumHeight() != h:
            self.setFixedHeight(h)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._fit()

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._fit()
            self.update()

    def paintEvent(self, _):
        p, q, fm = self.win.palette, QPainter(self), self.fontMetrics()
        q.setRenderHint(QPainter.RenderHint.Antialiasing)
        q.setFont(self.font())
        colours, h = part_colours(p), fm.height()
        for k, name, x, line in self._places():
            y = line * (h + 4)
            box = QPainterPath()
            box.addRoundedRect(QRectF(x, y + (h - 10) / 2, 10, 10), 2, 2)
            HitsChart._fill(q, box, *colours[k], p.surface)
            q.setPen(QColor(p.text2))
            q.drawText(QPointF(x + 16, y + fm.ascent()), name)
        q.end()


class SplitBar(QWidget):
    """One bar lying down, split into parts. most: the count that fills the whole width."""

    def __init__(self, win, parts: list[tuple[str, int]], most: int, height: int = 16, text: str = ""):
        super().__init__()
        self.win, self.parts, self.most = win, [(k, n) for k, n in parts if n], max(most, 1)
        self.setFixedHeight(height)
        self.setMinimumWidth(60)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(text)
        self.setToolTip(text)

    def paintEvent(self, _):
        p, q = self.win.palette, QPainter(self)
        q.setRenderHint(QPainter.RenderHint.Antialiasing)
        colours, x = part_colours(p), 0.0
        for i, (k, n) in enumerate(self.parts):
            w, last = self.width() * n / self.most, i == len(self.parts) - 1
            r = QRectF(x, 0, max(w - (0 if last else GAP), 1), self.height())
            HitsChart._fill(q, rounded(r, "right" if last else ""), *colours[k], p.surface)
            x += w
        q.end()


class GenreRow(QAbstractButton):
    """One genre: its name, a bar split into what became of its artists, and the count. Click it for the artists.
    Where there's little room the bar goes under the words."""
    SIDE, BAR = 10, 16

    def __init__(self, win, name: str, parts: list[tuple[str, int]], most: int, count: str, note: str, mark: str = ""):
        super().__init__()
        self.win, self.name, self.count, self.mark = win, name, count, mark      # mark: "More" or "Less", if you asked
        self.parts, self.most = [(k, c) for k, c in parts if c], max(most, 1)
        self.rows = [self]                  # every row of the chart (set by the page), so the bars line up
        self.name_room, self.count_room = self.rooms()
        self._keyboard = False
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(f"{name}. {note}" + (f". You asked for {mark.lower()}" if mark else ""))
        self.setToolTip(note)

    def _mark_room(self) -> int:
        return QFontMetrics(self.font()).horizontalAdvance(self.mark) + 22 if self.mark else 0

    def _bold(self) -> QFont:
        f = QFont(self.font())
        f.setWeight(QFont.Weight.DemiBold)
        return f

    def rooms(self) -> tuple[int, int]:
        fm = QFontMetrics(self._bold())
        return fm.horizontalAdvance(self.name) + 2 + self._mark_room(), fm.horizontalAdvance(self.count) + 2

    def _measure(self) -> None:
        self.name_room, self.count_room = (max(r.rooms()[i] for r in self.rows) for i in (0, 1))

    @property
    def stacked(self) -> bool:
        return self.width() < self.name_room + self.count_room + 2 * self.SIDE + 24 + 120

    def fit(self) -> None:
        self._measure()
        h = self.fontMetrics().height()
        tall = h + self.BAR + 18 if self.stacked else max(h, self.BAR) + 18
        if self.minimumHeight() != tall or self.maximumHeight() != tall:
            self.setFixedHeight(tall)

    def sizeHint(self) -> QSize:
        return QSize(300, self.minimumHeight())

    def minimumSizeHint(self) -> QSize:
        return QSize(120, self.minimumHeight())

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.fit()

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self.fit()
            self.update()

    def focusInEvent(self, e):
        self._keyboard = e.reason() in (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason,
                                        Qt.FocusReason.ShortcutFocusReason)
        super().focusInEvent(e)

    def paintEvent(self, _):
        self._measure()             # another row may have got its font after this one was sized
        p, q = self.win.palette, QPainter(self)
        q.setRenderHint(QPainter.RenderHint.Antialiasing)
        box = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        if self.isChecked() or self.underMouse():
            back = QPainterPath()
            back.addRoundedRect(box, 6, 6)
            q.fillPath(back, QColor(mix(p.surface, p.accent if self.isChecked() else p.text, .22 if self.isChecked() else .06)))
        if self.hasFocus() and self._keyboard:
            q.setPen(QPen(QColor(focus_colour(p)), 2))
            q.drawRoundedRect(box, 6, 6)
        fm, h = QFontMetrics(self._bold()), self.fontMetrics().height()
        left, right = float(self.SIDE), float(self.width() - self.SIDE)
        if self.stacked:
            words = QRectF(left, 6, right - left, h)
            bar = QRectF(left, 6 + h + 6, right - left, self.BAR)
            name_box = QRectF(words.left(), 6, max(words.width() - self.count_room - 10, 40), h)
        else:
            words = QRectF(left, 0, right - left, self.height())
            bar = QRectF(left + self.name_room + 12, (self.height() - self.BAR) / 2,
                         right - left - self.name_room - self.count_room - 24, self.BAR)
            name_box = QRectF(left, 0, self.name_room, self.height())
        q.setFont(self._bold() if self.isChecked() else self.font())
        q.setPen(QColor(p.text))
        q.drawText(name_box, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   fm.elidedText(self.name, Qt.TextElideMode.ElideRight, int(name_box.width()) - self._mark_room()))
        q.setFont(self.font())
        if self.mark:
            x = name_box.left() + min(fm.horizontalAdvance(self.name), name_box.width() - self._mark_room()) + 8
            pill = QRectF(x, name_box.center().y() - h / 2 - 1, self._mark_room() - 8, h + 2)
            q.setPen(QPen(QColor(p.accent if self.mark == "More" else p.muted), 1))
            q.drawRoundedRect(pill, pill.height() / 2, pill.height() / 2)
            q.setPen(QColor(p.text))
            q.drawText(pill, Qt.AlignmentFlag.AlignCenter, self.mark)
        q.setPen(QColor(p.text))
        q.drawText(words, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self.count)
        colours, x = part_colours(p), bar.left()
        for i, (k, n) in enumerate(self.parts):
            w, last = bar.width() * n / self.most, i == len(self.parts) - 1
            r = QRectF(x, bar.top(), max(w - (0 if last else GAP), 1), bar.height())
            HitsChart._fill(q, rounded(r, "right" if last else ""), *colours[k], p.surface)
            x += w
        q.end()


class GenreCard(QAbstractButton):
    """A genre that isn't on the chart yet: its name, and how many of the reactions it needs it has."""
    SIDE, BAR = 10, 6

    def __init__(self, win, name: str, done: int, need: int, note: str, mark: str = ""):
        super().__init__()
        self.win, self.name, self.done, self.need, self.mark = win, name, done, need, mark
        self.count = f"{done} of {need} reactions"
        self._keyboard = False
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(f"{name}. {self.count}. {note}" + (f". You asked for {mark.lower()}" if mark else ""))
        self.setToolTip(f"{name}\n{note}")

    def sizeHint(self) -> QSize:
        fm = self.fontMetrics()
        return QSize(fm.averageCharWidth() * 28, 2 * fm.height() + 18)

    def minimumSizeHint(self) -> QSize:
        fm = self.fontMetrics()
        return QSize(fm.horizontalAdvance(self.count) + 2 * self.SIDE + 50, 2 * fm.height() + 18)

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self.updateGeometry()
            self.update()

    def focusInEvent(self, e):
        self._keyboard = e.reason() in (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason,
                                        Qt.FocusReason.ShortcutFocusReason)
        super().focusInEvent(e)

    def paintEvent(self, _):
        p, q, fm = self.win.palette, QPainter(self), self.fontMetrics()
        q.setRenderHint(QPainter.RenderHint.Antialiasing)
        box, on = QRectF(self.rect()).adjusted(1, 1, -1, -1), self.isChecked()
        back = QPainterPath()
        back.addRoundedRect(box, 6, 6)
        if on or self.underMouse():
            q.fillPath(back, QColor(mix(p.surface, p.accent if on else p.text, .22 if on else .06)))
        keyboard = self.hasFocus() and self._keyboard
        q.setPen(QPen(QColor(focus_colour(p) if keyboard else p.accent if on else p.edge or p.border), 2 if keyboard else 1))
        q.drawPath(back)
        h, left, right = fm.height(), float(self.SIDE), float(self.width() - self.SIDE)
        q.setPen(QColor(p.text))
        room = fm.horizontalAdvance(self.mark) + 10 if self.mark else 0
        q.drawText(QRectF(left, 7, right - left - room, h), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   fm.elidedText(self.name, Qt.TextElideMode.ElideRight, int(right - left - room)))
        if self.mark:
            q.drawText(QRectF(right - room, 7, room, h), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self.mark)
        line = QRectF(left, 7 + h + 4, right - left, h)
        q.setPen(QColor(p.text2))
        q.drawText(line, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self.count)
        bar = QRectF(left, line.center().y() - self.BAR / 2, right - left - fm.horizontalAdvance(self.count) - 10, self.BAR)
        for share, colour in ((1, mix(p.surface, p.text, .22)), (self.done / self.need, p.liked)):
            if share:
                part = QPainterPath()
                part.addRoundedRect(QRectF(bar.left(), bar.top(), bar.width() * share, bar.height()), 3, 3)
                q.fillPath(part, QColor(colour))
        q.end()


class FansChart(QWidget):
    """How well known the artists were: a bar for each range of fans, hits at the bottom, and the cutoff."""
    PLOT = 150

    def __init__(self, win):
        super().__init__()
        self.win = win
        self.names, self.bars, self.edges = [], [], ()       # bars: [(hits, everyone)]
        self.cutoff, self.note = None, ""
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName("How well known your hits are")
        self._fit()

    def set_data(self, names, bars, edges, cutoff: int | None, note: str) -> None:
        self.names, self.bars, self.edges, self.cutoff, self.note = names, bars, edges, cutoff, note
        self.setAccessibleDescription(". ".join([*map(self.describe, range(len(bars))), note]))
        self._fit()
        self.update()

    def describe(self, i: int) -> str:
        hits, n = self.bars[i]
        return f"{self.names[i]} fans: {hits} hit{'s' if hits != 1 else ''} of {n} artist{'s' if n != 1 else ''}"

    def cutoff_at(self) -> float | None:
        """Where the cutoff falls, in columns from the left (4.5: halfway through the fifth)."""
        if not self.cutoff or not self.edges:
            return None
        i = sum(self.cutoff >= e for e in self.edges)
        low = self.edges[i - 1] if i else 100
        high = self.edges[i] if i < len(self.edges) else 1_000_000
        part = (math.log(max(self.cutoff, low)) - math.log(low)) / (math.log(high) - math.log(low))
        return i + min(max(part, 0.0), 0.9)

    def _top(self) -> int:
        h = self.fontMetrics().height()      # the cutoff's line, then a bar's number
        return (h if self.cutoff else 0) + h + 8

    def _fit(self) -> None:
        h = self._top() + self.PLOT + 2 * self.fontMetrics().height() + 10
        if self.minimumHeight() != h or self.maximumHeight() != h:
            self.setFixedHeight(h)

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._fit()
            self.update()

    def event(self, e):
        if e.type() == QEvent.Type.ToolTip:
            i = int(e.pos().x() // (self.width() / max(len(self.bars), 1)))
            if 0 <= i < len(self.bars):
                QToolTip.showText(e.globalPos(), self.describe(i), self)
            return True
        return super().event(e)

    def paintEvent(self, _):
        if not self.bars:
            return
        p, q, fm = self.win.palette, QPainter(self), self.fontMetrics()
        q.setRenderHint(QPainter.RenderHint.Antialiasing)
        colours, h, base = part_colours(p), fm.height(), self._top() + self.PLOT
        col, most = self.width() / len(self.bars), max((n for _, n in self.bars), default=0) or 1
        bold = QFont(self.font())
        bold.setWeight(QFont.Weight.DemiBold)
        centre = Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop
        for i, (hits, n) in enumerate(self.bars):
            width = min(col * 0.5, 40)
            x, y = (i + 0.5) * col - width / 2, float(base)
            shown = [(k, c) for k, c in (("hits", hits), ("heard", n - hits)) if c]
            for j, (k, c) in enumerate(shown):
                tall = self.PLOT * c / most
                seg = QRectF(x, y - tall, width, max(tall - (GAP if j else 0), 1))
                HitsChart._fill(q, rounded(seg, "top" if j == len(shown) - 1 else ""), *colours[k], p.surface)
                y -= tall
            q.setFont(bold if n else self.font())
            q.setPen(QColor(p.text if n else p.muted))
            q.drawText(QRectF(i * col, y - h - 3, col, h), Qt.AlignmentFlag.AlignCenter, str(hits) if n else "none")
            q.setFont(self.font())
            q.setPen(QColor(p.muted))
            # "100k–250k" goes on two lines where a column is too narrow for it.
            name = self.names[i]
            if fm.horizontalAdvance(name) > col - 4:
                name = name.replace("–", "–\n").replace(" ", "\n")
            q.drawText(QRectF(i * col, base + 6, col, 2 * h + 2), centre, name)
        q.setPen(QPen(QColor(p.edge or p.border), 1))
        q.drawLine(QPointF(0, base + .5), QPointF(self.width(), base + .5))
        at = self.cutoff_at()
        if at is not None:
            x = min(at * col, self.width() - 1.0)
            q.setPen(QPen(QColor(p.text), 2, Qt.PenStyle.DashLine))
            empty = not self.bars[min(int(at), len(self.bars) - 1)][1]
            q.drawLine(QPointF(x, 2), QPointF(x, base - (h + 6 if empty else 0)))      # not through the word "none"
            left = x > self.width() / 2
            box = QRectF(0, 0, x - 8, h) if left else QRectF(x + 8, 0, self.width() - x - 8, h)
            side = Qt.AlignmentFlag.AlignRight if left else Qt.AlignmentFlag.AlignLeft
            q.setFont(bold)
            q.setPen(QColor(p.text))
            q.drawText(box, side | Qt.AlignmentFlag.AlignTop, self.note)
        q.end()
