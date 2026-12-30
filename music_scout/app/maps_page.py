"""Maps: how your genres connect (a map to zoom into) and how one artist led to the next (a tree). The numbers come from
maps.py."""
from __future__ import annotations

import datetime as dt
import html
import math

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QBoxLayout, QFrame, QHBoxLayout, QScrollArea, QSizePolicy, QToolTip, QVBoxLayout, QWidget

from .. import appdata, insights, maps
from .chart import part_colours
from .insights_page import TakeawayBox
from .pages import Page
from .qtbits import FlowBox, button, clear_layout, frame, label, open_link
from .returning import Tabs
from .theme import mix, readable

STATES = {"hits": "Hit", "some": "Some interest", "heard": "Heard, no reaction", "unheard": "Not heard yet",
          "removed": "Removed or not for me", "nope": "Removed or not for me", "own": "Your own artist", "new": "New to you"}
SHARES = (("s0", "Under 40% hits"), ("s1", "40 to 59%"), ("s2", "60 to 79%"), ("s3", "80% or more"))
FAR = [*SHARES, ("early", "Too early to judge"), ("new", "To try")]
NEAR = [(k, STATES[k]) for k in ("hits", "some", "heard", "unheard", "removed", "new")]
PATH = [(k, STATES[k]) for k in ("hits", "some", "heard", "unheard", "removed", "own")]
CLOSE = 2.4             # from this zoom on, the artists show instead of the genres' colors
MOST = 14.0
STEP = 1.25             # one notch of the wheel
ROOTS = 8               # starting artists shown before Show more
FOLD = 3                # more artists than this who led to nobody are folded into one line
HOW = "Scroll or use + and − to zoom, and drag to move. Click a genre to see its artists, and an artist to open them in Spotify."


def dot_look(p, key: str) -> tuple[str | None, str, Qt.PenStyle]:
    """(fill or None, outline, line style) of a dot or a circle."""
    solid = Qt.PenStyle.SolidLine
    if key in ("new", "own"):
        return None, readable("#6FA8FF", p.surface) if key == "new" else p.text, solid
    if key == "early":
        return None, p.text2, Qt.PenStyle.DashLine
    if key[0] == "s" and key[1:].isdigit():
        c = [mix(p.surface, p.text, .3), mix(p.surface, p.liked, .42), mix(p.surface, p.liked, .68), p.liked][int(key[1])]
        return c, c, solid
    colour, style = part_colours(p)[{"some": "some_interest", "nope": "removed"}.get(key, key)]
    return None if style == "outline" else colour, colour, solid


def share_key(c) -> str:
    return "s" + str(sum(c.share >= edge for edge in (.4, .6, .8)))


def draw_dot(q: QPainter, p, key: str, at: QPointF, r: float, width: float = 2, ring: str | None = None) -> None:
    fill, line, style = dot_look(p, key)
    q.setPen(QPen(QColor(ring or line), width, style))
    q.setBrush(QColor(fill) if fill else Qt.BrushStyle.NoBrush)
    q.drawEllipse(at, r, r)
    if key in ("removed", "nope") and part_colours(p)["removed"][1]:       # greyscale: the color can't tell
        q.drawLine(at + QPointF(-r * .6, -r * .6), at + QPointF(r * .6, r * .6))
    q.setBrush(Qt.BrushStyle.NoBrush)


def outlined(q: QPainter, x: float, baseline: float, text: str, colour: str, behind: str) -> None:
    """Text that stays readable over lines."""
    path = QPainterPath()
    path.addText(QPointF(x, baseline), q.font(), text)
    q.strokePath(path, QPen(QColor(behind), 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    q.setPen(QColor(colour))
    q.drawText(QPointF(x, baseline), text)


class Dots(QWidget):
    """A legend of dots, on as many lines as it needs. With several sets it keeps the height of the tallest one, so
    nothing below it moves when they're switched."""

    def __init__(self, win, *sets):
        super().__init__()
        self.win, self.sets, self.on = win, sets, 0
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._fit()

    def show_set(self, i: int) -> None:
        if i != self.on:
            self.on = i
            self.update()

    def _places(self, items) -> list[tuple[str, str, float, int]]:
        fm, x, line, out = self.fontMetrics(), 0.0, 0, []
        for k, name in items:
            w = 18 + fm.horizontalAdvance(name)
            if x and x + w > self.width():
                x, line = 0.0, line + 1
            out.append((k, name, x, line))
            x += w + 16
        return out

    def _fit(self) -> None:
        h = max(self._places(s)[-1][3] + 1 for s in self.sets) * (self.fontMetrics().height() + 4)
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
        for k, name, x, line in self._places(self.sets[self.on]):
            y = line * (fm.height() + 4)
            draw_dot(q, p, k, QPointF(x + 6, y + fm.height() / 2), 4.5)
            q.setPen(QColor(p.text2))
            q.drawText(QPointF(x + 18, y + fm.ascent()), name)
        q.end()


class GenreMap(QWidget):
    """Your genres as circles; zoom in and the artists in them show. A place on the map is a place in the widget at zoom 1."""
    said = Signal(str)          # what's under the pointer, or how to use it
    closer = Signal(bool)       # whether the artists show
    MARGIN = 6

    def __init__(self, win):
        super().__init__()
        self.win, self.maps = win, maps.Maps()
        self.zoom, self.cx, self.cy = 1.0, 0.5, 0.5        # the middle of the view, as a part of the whole map
        self._own, self._unit, self._sig, self._at, self._r, self._fitted = [], [], None, [], [], None
        self._drag, self._moved, self._over = None, False, None
        self._written: list[tuple[QRectF, tuple]] = []      # the names as last drawn, and what each one is
        self._keyboard = False
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumSize(280, 420)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.out = button("−", slot=lambda: self.zoom_by(1 / 1.5), tip="Zoom out (−)")
        self.into = button("+", slot=lambda: self.zoom_by(1.5), tip="Zoom in (+)")
        self.all = button("Show all", slot=self.show_all, tip="Show all genres (0)")
        for b, name in ((self.out, "Zoom out"), (self.into, "Zoom in"), (self.all, "Show all genres")):
            b.setParent(self)
            b.setAccessibleName(name)

    def sizeHint(self) -> QSize:
        return QSize(680, 540)

    # ---- where things are --------------------------------------------------------------------------------------
    def set_maps(self, m: maps.Maps) -> None:
        n, names = len(m.circles), [c.name for c in m.circles]
        own = {k: s for k, s in m.likeness.items() if k[1] < n}
        sig = (names, sorted(own.items()))
        self.maps, self._over = m, None
        if sig != self._sig:
            self._sig, self._own = sig, maps.arrange(n, own)
        self._unit = self._own + [maps.beside(self._own, [names.index(g) for g in t.near]) for t in m.tries]
        self._fitted = None
        self.setAccessibleName(f"Genre map with {len(m.circles)} genres. " + ". ".join(
            f"{c.name}: {c.hits} of {c.n} hits" for c in m.circles[:10]))
        self.show_all() if self.zoom == 1 else self._changed()

    def _names(self) -> list[str]:
        return [c.name for c in self.maps.circles] + [t.name for t in self.maps.tries]

    def _fit(self) -> None:
        """Places and sizes at zoom 1. They depend on the room and the font."""
        fm = self.fontMetrics()
        now = (self.width(), self.height(), fm.height(), fm.averageCharWidth())
        if self._fitted == now or not self._unit:
            return
        self._fitted = now
        most = max((c.n for c in self.maps.circles), default=1)
        scale = min(5.0 * min(1.3, math.sqrt(self.width() * self.height() / 420_000)), 46 / math.sqrt(most))
        self._r = [max(scale * math.sqrt(c.n), 7) for c in self.maps.circles] + [max(3 * scale, 9)] * len(self.maps.tries)
        sizes = [(max(2 * r, fm.horizontalAdvance(n)) + 8, 2 * r + fm.height() + 8) for r, n in zip(self._r, self._names())]
        m = self.MARGIN
        low = self.out.sizeHint().height()                # the buttons' room, at the bottom
        self._at = [(x + m, y + m - (fm.height() + 4) / 2)
                    for x, y in maps.spread(self._unit, sizes, self.width() - 2 * m, self.height() - 2 * m - low)]

    def _xy(self, x: float, y: float) -> QPointF:
        return QPointF((x - self.cx * self.width()) * self.zoom + self.width() / 2,
                       (y - self.cy * self.height()) * self.zoom + self.height() / 2)

    @property
    def close(self) -> bool:
        return self.zoom >= CLOSE

    def _circle(self, i: int) -> tuple[QPointF, float]:
        return self._xy(*self._at[i]), self._r[i] * self.zoom

    def _dots(self, i: int) -> list[tuple[maps.Artist, QPointF]]:
        n = len(self.maps.circles)
        who = self.maps.circles[i].artists if i < n else self.maps.tries[i - n].artists
        c, r = self._circle(i)
        return [(a, c + QPointF(x * r, y * r)) for a, (x, y) in zip(who, maps.inside(len(who)))]

    def _seen(self, i: int) -> bool:
        c, r = self._circle(i)
        return QRectF(self.rect()).adjusted(-r - 30, -r - 30, r + 30, r + 30).contains(c)

    def _under(self, pos: QPointF):
        """("artist", Artist, genre) or ("genre", number), or None."""
        self._fit()
        named = next((what for box, what in self._written if box.contains(pos)), None)
        if named and named[0] == "artist":          # a name may lie over another artist's dot, never the other way
            return named
        for i in range(len(self._at)):
            c, r = self._circle(i)
            far = math.hypot(pos.x() - c.x(), pos.y() - c.y())
            if self.close and far <= r + 10:
                name, near = self._names()[i], min(self._dots(i), key=lambda d: (d[1] - pos).manhattanLength(), default=None)
                if near and math.hypot(*(near[1] - pos).toTuple()) <= 11:
                    return "artist", near[0], name
            if far <= max(r, 10):
                return "genre", i
        return named

    # ---- moving about ------------------------------------------------------------------------------------------
    def _look_at(self, cx: float, cy: float, zoom: float) -> None:
        was, self.zoom = self.close, min(max(zoom, 1.0), MOST)
        half = .5 / self.zoom
        self.cx, self.cy = min(max(cx, half), 1 - half), min(max(cy, half), 1 - half)
        self._changed()
        if was != self.close:
            self.closer.emit(self.close)

    def _changed(self) -> None:
        self.out.setEnabled(self.zoom > 1)
        self.all.setEnabled(self.zoom > 1)
        self.into.setEnabled(self.zoom < MOST)
        self.update()

    def zoom_by(self, f: float, at: QPointF | None = None) -> None:
        """Zoom, keeping what's at `at` (the middle, if not given) where it is."""
        w, h = max(self.width(), 1), max(self.height(), 1)
        at = at or QPointF(w / 2, h / 2)
        new = min(max(self.zoom * f, 1.0), MOST)
        dx, dy = at.x() / w - .5, at.y() / h - .5
        self._look_at(self.cx + dx / self.zoom - dx / new, self.cy + dy / self.zoom - dy / new, new)

    def show_all(self) -> None:
        self._look_at(.5, .5, 1.0)
        self.said.emit(HOW)

    def go_to(self, name: str) -> None:
        self._fit()
        if name in self._names() and self._at:
            i = self._names().index(name)
            (x, y), r = self._at[i], self._r[i]
            self._look_at(x / self.width(), y / self.height(), max(min(self.width(), self.height()) * .39 / r, CLOSE))
            self.said.emit(self._words(i))

    def _words(self, i: int) -> str:
        n = len(self.maps.circles)
        if i >= n:
            t = self.maps.tries[i - n]
            return f"{t.name}: a genre to try, close to {_and(t.near)}{_had(t) or '.'}"
        c = self.maps.circles[i]
        left = insights.JUDGE_AFTER - c.reactions
        return f"{c.name}: {c.hits} of {c.n} artists were hits." + (
            f" Too early to judge: {left} more reaction{'s' if left != 1 else ''} needed." if left > 0 else "")

    # ---- the mouse and the keyboard ------------------------------------------------------------------------------
    def wheelEvent(self, e):
        turn = e.angleDelta().y() / 120
        if not turn or turn < 0 and self.zoom <= 1:
            e.ignore()              # nothing left to zoom out of: the page scrolls
            return
        self.zoom_by(STEP ** max(min(turn, 4), -4), e.position())
        e.accept()

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._drag, self._moved = (e.position(), self.cx, self.cy), False

    def mouseMoveEvent(self, e):
        if self._drag:
            (_, cx, cy), by = self._drag, e.position() - self._drag[0]
            if self._moved or by.manhattanLength() > 5:
                self._moved = True
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                self._look_at(cx - by.x() / self.width() / self.zoom, cy - by.y() / self.height() / self.zoom, self.zoom)
            return
        self._hover(self._under(e.position()))

    def _hover(self, over) -> None:
        self.setCursor(Qt.CursorShape.PointingHandCursor if over else Qt.CursorShape.OpenHandCursor if self.zoom > 1
                       else Qt.CursorShape.ArrowCursor)
        if over == self._over:
            return
        self._over = over
        self.said.emit(HOW if not over else self._words(over[1]) if over[0] == "genre" else artist_words(self.maps, over[1]))
        self.update()

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton or not self._drag:
            return
        self._drag = None
        over = self._under(e.position())
        if not self._moved and over:
            if over[0] == "artist":
                open_link(over[1].link)
            else:
                self.go_to(self._names()[over[1]])
        self._hover(over)

    def focusInEvent(self, e):
        self._keyboard = e.reason() in (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason,
                                        Qt.FocusReason.ShortcutFocusReason)
        super().focusInEvent(e)

    def leaveEvent(self, e):
        super().leaveEvent(e)
        if not self._drag:
            self._hover(None)

    def keyPressEvent(self, e):
        k, step = e.key(), .15 / self.zoom
        move = {Qt.Key.Key_Left: (-step, 0), Qt.Key.Key_Right: (step, 0), Qt.Key.Key_Up: (0, -step), Qt.Key.Key_Down: (0, step)}
        if e.text() in ("+", "="):
            self.zoom_by(1.5)
        elif e.text() in ("-", "−"):
            self.zoom_by(1 / 1.5)
        elif e.text() == "0":
            self.show_all()
        elif k in move and self.zoom > 1:
            self._look_at(self.cx + move[k][0], self.cy + move[k][1], self.zoom)
        else:
            super().keyPressEvent(e)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._place_buttons()

    def showEvent(self, e):
        super().showEvent(e)
        self._place_buttons()

    def _place_buttons(self) -> None:
        x = self.width() - 10
        for b in (self.all, self.into, self.out):
            b.resize(b.sizeHint())
            x -= b.width()
            b.move(x, self.height() - b.height() - 10)
            x -= 6

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._fitted = None
            self._place_buttons()
            self.update()

    # ---- drawing -----------------------------------------------------------------------------------------------
    def paintEvent(self, _):
        self._fit()
        p, q = self.win.palette, QPainter(self)
        q.setRenderHint(QPainter.RenderHint.Antialiasing)
        frame_ = QPainterPath()
        frame_.addRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 6, 6)
        q.fillPath(frame_, QColor(p.panel2))
        q.setPen(QPen(QColor(p.accent if self.hasFocus() and self._keyboard else p.border), 1))
        q.drawPath(frame_)
        q.setClipPath(frame_)
        if self._at:
            self._paint(q, p)
        q.end()

    def _paint(self, q: QPainter, p) -> None:
        n, names, new = len(self.maps.circles), self._names(), dot_look(p, "new")[1]
        for i, j in self.maps.links:
            sug = j >= n
            q.setPen(QPen(QColor(new if sug else mix(p.panel2, p.text, .2)), 1, Qt.PenStyle.DotLine if sug else Qt.PenStyle.SolidLine))
            q.drawLine(self._circle(i)[0], self._circle(j)[0])
        seen = [i for i in range(len(names)) if self._seen(i)]
        over = self._over[1] if self._over and self._over[0] == "genre" else -1
        for i in seen:
            c, r = self._circle(i)
            key = "new" if i >= n else share_key(self.maps.circles[i])
            fill, line, _ = dot_look(p, key)
            early = i < n and not self.maps.circles[i].judged
            line = p.text if i == over else p.text2 if early and not self.close else line
            q.setPen(QPen(QColor(line), 2, Qt.PenStyle.DashLine if early else Qt.PenStyle.SolidLine))
            q.setBrush(QColor(p.surface if self.close or not fill else fill))
            q.drawEllipse(c, r, r)
        q.setBrush(Qt.BrushStyle.NoBrush)
        self._taken: list[QRectF] = []
        self._written = []
        plain, bold = self.font(), self.font()
        bold.setBold(True)
        if not self.close:
            for i in sorted(seen, key=lambda i: (i < n, -self._r[i])):          # suggestions first, then the biggest
                c, r = self._circle(i)
                q.setFont(bold if i >= n else plain)
                self._name(q, names[i], c.x(), c.y() + r + 2, new if i >= n else p.text, p.panel2, i == over, ("genre", i))
            return
        dots = [(i, a, at) for i in seen for a, at in self._dots(i)]
        for i in seen:                      # a genre's name goes above it, or at the top edge when that's out of view
            c, r = self._circle(i)
            q.setFont(bold)
            h = QFontMetrics(bold).height()
            if c.y() + r > 0:
                self._name(q, names[i], c.x(), max(c.y() - r - h - 2, 4), new if i >= n else p.link, p.panel2, True, ("genre", i))
        q.setFont(plain)
        room = QRectF(self.rect()).adjusted(-10, -10, 10, 10)
        dots = [d for d in dots if room.contains(d[2])]
        self._taken += [QRectF(at.x() - 7, at.y() - 7, 14, 14) for _, _, at in dots]
        chosen = self._over[1].key if self._over and self._over[0] == "artist" else None
        for _, a, at in dots:
            draw_dot(q, p, a.state, at, 6, ring=p.text if a.key == chosen else None)
        for i, a, at in sorted(dots, key=lambda d: d[1].key != chosen):
            self._name(q, a.name, at.x(), at.y() + 7, p.link if a.key == chosen else p.text, p.surface, False,
                       ("artist", a, names[i]))

    def _name(self, q: QPainter, text: str, x: float, top: float, colour: str, behind: str, always: bool,
              what: tuple) -> None:
        """Write a name centred under `top`, unless something is there already. what: as _under gives it."""
        fm = q.fontMetrics()
        w = fm.horizontalAdvance(text)
        box = QRectF(x - w / 2, top, w, fm.height())
        if not always and any(box.adjusted(-2, 1, 2, -1).intersects(t) for t in self._taken):
            return
        self._taken.append(box)
        self._written.append((box, what))
        outlined(q, box.left(), top + fm.ascent(), text, colour, behind)


def _and(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _had(t: maps.Try) -> str:
    return f". You've had {t.had} artist{'s' if t.had != 1 else ''} so far." if t.had else ""


def artist_words(m: maps.Maps, a: maps.Artist) -> str:
    """"Mayo.: hit. Jungle. Because you like Black Balloons. Click to open them in Spotify." """
    via = [m.artists[v].name for v in a.via if v in m.artists]
    return (f"{a.name}: {STATES[a.state][0].lower()}{STATES[a.state][1:]}." + (f" {', '.join(a.genres)}." if a.genres else "")
            + (f" {'Similar to' if a.state == 'new' else 'Because you like'} {', '.join(via)}." if via else "")
            + " Click to open them in Spotify.")


class PathTree(QWidget):
    """Who an artist led to, and who they led to next, from left to right."""
    said = Signal(str)

    def __init__(self, win):
        super().__init__()
        self.win, self.maps, self.root, self.open = win, maps.Maps(), "", set()
        self.rows, self.lines, self._over = [], [], None        # rows: (column, line, key or None, text, parent key)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def show_root(self, m: maps.Maps, root: str) -> None:
        if root != self.root:
            self.open = set()
        self.maps, self.root = m, root
        self._lay_out()

    def _lay_out(self) -> None:
        m, self.rows, self.lines, self._over = self.maps, [], [], None
        self._line = 0

        def put(col, line, key, text, parent) -> int:
            self.rows.append((col, line, key, text, parent))
            return len(self.rows) - 1

        def walk(k, col, parent) -> tuple[int, float]:
            kids = m.children.get(k, [])
            on, rest = [c for c in kids if m.children.get(c)], [c for c in kids if not m.children.get(c)]
            got = [walk(c, col + 1, k) for c in on]
            fold = len(rest) > FOLD
            if fold:
                hits, what = sum(m.artists[c].state == "hits" for c in rest), "others" if on else "artists"
                text = f"{'− Hide' if k in self.open else '+'} {len(rest)} {what}: {hits} hit{'s' if hits != 1 else ''}"
                got.append((put(col + 1, self._line, None, text, k), self._line))
                self._line += 1
            if not fold or k in self.open:
                for c in rest:
                    got.append((put(col + 1, self._line, c, m.artists[c].name, k), self._line))
                    self._line += 1
            line = (got[0][1] + got[-1][1]) / 2 if got else self._line
            if not got:
                self._line += 1
            i = put(col, line, k, m.artists[k].name, parent)
            self.lines += [(i, j) for j, _ in got]
            return i, line

        if self.root in m.artists:
            walk(self.root, 0, None)
        fm = self._bold()
        self._high = fm.height() + 9
        wide: dict[int, int] = {}
        for col, _, _, text, _ in self.rows:
            wide[col] = max(wide.get(col, 0), fm.horizontalAdvance(text))
        self._x, x = {}, 10
        for col in sorted(wide):
            self._x[col] = x
            x += wide[col] + 62
        self.setFixedSize(max(x - 40, 100), int(self._line * self._high + 12))
        n = len(self.rows) - 1
        self.setAccessibleName(f"{m.artists[self.root].name} and the artists it led to" if n > 0 else "")
        self.setAccessibleDescription(", ".join(r[3] for r in self.rows[:40]))
        self.update()

    def _bold(self) -> QFontMetrics:
        f = self.font()
        f.setBold(True)
        return QFontMetrics(f)

    def _dot(self, row) -> QPointF:
        return QPointF(self._x[row[0]], 6 + (row[1] + .5) * self._high)

    def _under(self, pos: QPointF) -> int | None:
        fm = self._bold()
        for i, row in enumerate(self.rows):
            d = self._dot(row)
            if QRectF(d.x() - 9, d.y() - self._high / 2, 28 + fm.horizontalAdvance(row[3]), self._high).contains(pos):
                return i
        return None

    def mouseMoveEvent(self, e):
        over = self._under(e.position())
        self.setCursor(Qt.CursorShape.ArrowCursor if over is None else Qt.CursorShape.PointingHandCursor)
        if over != self._over:
            self._over = over
            key = self.rows[over][2] if over is not None else None
            if key:
                QToolTip.showText(e.globalPosition().toPoint(), artist_words(self.maps, self.maps.artists[key]), self)
            else:
                QToolTip.hideText()
            self.update()

    def leaveEvent(self, e):
        super().leaveEvent(e)
        self._over = None
        self.update()

    def mousePressEvent(self, e):
        e.accept()

    def mouseReleaseEvent(self, e):
        i = self._under(e.position()) if e.button() == Qt.MouseButton.LeftButton else None
        if i is None:
            return
        _, _, key, _, parent = self.rows[i]
        if key:
            open_link(self.maps.artists[key].link)
        else:
            self.open ^= {parent}
            self._lay_out()

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange) and self.rows:
            self._lay_out()

    def paintEvent(self, _):
        p, q = self.win.palette, QPainter(self)
        q.setRenderHint(QPainter.RenderHint.Antialiasing)
        q.setPen(QPen(QColor(mix(p.surface, p.text, .3)), 1.5))
        for a, b in self.lines:
            s, t = self._dot(self.rows[a]) + QPointF(8, 0), self._dot(self.rows[b]) - QPointF(8, 0)
            path = QPainterPath(s)
            path.lineTo(t.x() - 38, s.y())
            path.cubicTo(t.x() - 14, s.y(), t.x() - 28, t.y(), t.x(), t.y())
            q.drawPath(path)
        plain, bold = self.font(), self.font()
        bold.setBold(True)
        for i, row in enumerate(self.rows):
            col, _, key, text, _ = row
            at, on = self._dot(row), i == self._over
            q.setFont(bold if key is None or self.maps.children.get(key) else plain)
            fm = q.fontMetrics()
            if key:
                draw_dot(q, p, self.maps.artists[key].state, at, 5.5)
            y = at.y() + (fm.ascent() - fm.descent()) / 2
            outlined(q, at.x() + 14, y, text, p.link if key is None or on else p.text, p.surface)
        q.end()


class MapsPage(Page):
    def __init__(self, win):
        super().__init__(win, "Maps", "How your genres connect, and how one artist led to the next.")
        self.msg = label("", "muted")
        self.body.addWidget(self.msg)
        self.which = Tabs(self, [("genres", "Genre map"), ("paths", "Discovery paths")])
        self.which.changed.connect(self._switch)
        self.body.addWidget(self.which)

        self.g_panel, col = self._panel("Genre map", "Genres that share artists are joined and sit closer together. Zoom in to "
                                        "see the artists.")
        self.g_msg = label("", "muted")
        col.addWidget(self.g_msg)
        self.g_part = QWidget()
        self.g_part.setObjectName("plain")
        col.addWidget(self.g_part)
        lay = QVBoxLayout(self.g_part)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        self.legend = Dots(win, FAR, NEAR)
        lay.addWidget(self.legend)
        row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        row.setSpacing(14)
        self.map = GenreMap(win)
        self.map.closer.connect(lambda near: self.legend.show_set(int(near)))
        row.addWidget(self.map, 1)
        self.side, side = frame("inner", spacing=4, margins=(14, 12, 14, 12))
        side.addWidget(label("Genres to try", "rowName"))
        side.addWidget(label("Close to the genres you like, and new to your playlists or barely tried.", "small"))
        self.tries = QVBoxLayout()
        self.tries.setSpacing(3)
        side.addLayout(self.tries)
        side.addStretch(1)
        row.addWidget(self.side)
        lay.addLayout(row, 1)
        self.reflow(row, 95, self._side_width, need=lambda: 420 + self._side_wide())
        self.info = label(HOW, "small")
        self.info.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.map.said.connect(self.info.setText)
        self.smaller = label("", "small")
        lay.addWidget(self.smaller)
        lay.addWidget(self.info)
        self.body.addWidget(self.g_panel, 1)

        self.p_panel, col = self._panel("Discovery paths", "Pick an artist to see who they led to, and who those led to next. "
                                        "Click a name to open them in Spotify.")
        self.p_msg = label("", "muted")
        col.addWidget(self.p_msg)
        self.note = TakeawayBox()
        col.addWidget(self.note)
        self.starts = FlowBox()
        col.addWidget(self.starts)
        self.p_legend = Dots(win, PATH)
        col.addWidget(self.p_legend)
        self.sum = label("", "rowName")
        col.addWidget(self.sum)
        self.tree = PathTree(win)
        self.scroll = _Across(self.tree)
        col.addWidget(self.scroll)
        self.body.addWidget(self.p_panel)
        self.body.addStretch(0)
        self._maps, self._root, self._every, self._narrow, self._tab = maps.Maps(), "", False, False, "genres"

    @staticmethod
    def _panel(title: str, sub: str) -> tuple[QFrame, QVBoxLayout]:
        f, lay = frame("panel", spacing=10, margins=(16, 14, 16, 14))
        lay.addWidget(label(title, "h2"))
        lay.addWidget(label(sub, "small"))
        return f, lay

    def _side_wide(self) -> int:
        return self.fontMetrics().averageCharWidth() * 36

    def _side_width(self, narrow: bool) -> None:
        self._narrow = narrow
        self.side.setMinimumWidth(0 if narrow else self._side_wide())
        self.side.setMaximumWidth(16777215 if narrow else self._side_wide())

    def apply_reflow(self) -> None:
        super().apply_reflow()
        if hasattr(self, "_narrow"):
            self._side_width(self._narrow)
            # Always the same height, or the map would change size under the pointer as the words change.
            fm, wide = self.info.fontMetrics(), max(self.viewport().width() - 100, 100)
            lines = max(2, math.ceil(fm.horizontalAdvance(HOW) * 1.1 / wide))
            if self.info.height() != lines * fm.lineSpacing() + 2:
                self.info.setFixedHeight(lines * fm.lineSpacing() + 2)

    def refresh(self) -> None:
        fb, why = appdata.open_feedback(self.ctx.paths)
        m = self._maps = maps.gather(self.ctx.paths, fb, dt.date.today()) if fb else maps.Maps()
        self.msg.setText(why or ("" if m.total else "Nothing to show yet. The maps fill in after your first playlists."))
        self.msg.setVisible(bool(self.msg.text()))
        self._show_genres(m)
        self._show_paths(m)
        self._switch(self._tab)

    def _switch(self, tab: str) -> None:
        self._tab, any_ = tab, bool(self._maps.total)
        self.which.setVisible(any_)
        self.g_panel.setVisible(any_ and tab == "genres")
        self.p_panel.setVisible(any_ and tab == "paths")

    # ---- the genre map ------------------------------------------------------------------------------------------
    def _show_genres(self, m: maps.Maps) -> None:
        said = ""
        if m.left:
            said = (f"Looking up genres: {m.total - m.left} of {m.total} artists so far. This happens in the background while "
                    "Music Scout is open, and you can keep using it.")
        elif not m.circles:
            said = "No genre has 2 artists yet."
        self.g_msg.setText(said)
        self.g_msg.setVisible(bool(said))
        self.g_part.setVisible(bool(m.circles))
        self.map.set_maps(m)
        self.smaller.setText(f"An artist can be in up to 4 genres. {m.smaller} smaller genre{'s are' if m.smaller != 1 else ' is'} "
                             "left out." if m.smaller else "An artist can be in up to 4 genres.")
        clear_layout(self.tries)
        for t in m.tries:
            self.tries.addSpacing(8)
            b = button(t.name.replace("&", "&&"), "genre", slot=lambda _=False, n=t.name: self.map.go_to(n), tip="Show it on the map")
            line = QHBoxLayout()
            line.addWidget(b)
            line.addStretch(1)
            self.tries.addLayout(line)
            self.tries.addWidget(label(f"Close to {_and(t.near)}{_had(t)}", "small"))
            self.tries.addWidget(label(", ".join(f'<a href="{html.escape(a.link)}">{html.escape(a.name)}</a>' for a in t.artists),
                                       rich=True))
        if m.hits < maps.FEW_HITS:
            left = maps.FEW_HITS - m.hits
            text = f"Suggestions start after {maps.FEW_HITS} hits. {left} to go."
        elif not m.tries:
            done, of = m.similar
            text = ("Looking for genres in the background" + (f": {done} of {of} similar artists so far" if of else "")
                    + ". They show up here while Music Scout is open." if m.looking else "Nothing new right now. Music Scout looks again every week.")
        else:
            text = (f"Still looking ({m.similar[0]} of {m.similar[1]} similar artists so far), so these can change. "
                    if m.looking else "") \
                + "These artists haven't been through the human-made check."
        bg = getattr(self.win, "background", None)
        if m.looking and bg is not None and bg.genres_after is not None and bg.clock() < bg.genres_after:
            text += f" A service didn't answer. Trying again around {bg.genres_after:%I:%M %p}.".replace(" 0", " ")
        self.tries.addSpacing(8)
        self.tries.addWidget(label(text, "small"))

    # ---- discovery paths ----------------------------------------------------------------------------------------
    def _show_paths(self, m: maps.Maps) -> None:
        keys = [k for k, _, _ in m.roots]
        self.p_msg.setText("" if keys else "The paths come from your reports, and none of them say who led to whom yet.")
        self.p_msg.setVisible(not keys)
        for w in (self.starts, self.p_legend, self.sum, self.scroll):
            w.setVisible(bool(keys))
        self.note.setVisible(m.note is not None)
        if m.note:
            self.note.show_takeaway(m.note)
        if self._root not in keys:
            self._root = keys[0] if keys else ""
        clear_layout(self.starts.layout())
        self._buttons = {}
        shown = [r for i, r in enumerate(m.roots) if self._every or i < ROOTS or r[0] == self._root]
        for k, n, _ in shown:
            b = self._buttons[k] = button(f"{m.artists[k].name} · {n}".replace("&", "&&"), "genre", slot=lambda _=False, k=k: self._pick(k))
            b.setCheckable(True)
            b.setAccessibleName(f"{m.artists[k].name}, led to {n}")
            self.starts.layout().addWidget(b)
        if len(m.roots) > ROOTS:
            text = "Show fewer" if self._every else f"Show {len(m.roots) - len(shown)} more"
            self.starts.layout().addWidget(button(text, slot=self._show_every))
        if keys:
            self._pick(self._root)

    def _show_every(self) -> None:
        self._every = not self._every
        self._show_paths(self._maps)

    def _pick(self, key: str) -> None:
        self._root = key
        for k, b in self._buttons.items():
            b.setChecked(k == key)
        n, hits = next((n, h) for k, n, h in self._maps.roots if k == key)
        self.sum.setText(f"{self._maps.artists[key].name} led to {n} artist{'s' if n != 1 else ''}, directly or through others: "
                         f"{hits} {'was a hit' if hits == 1 else 'were hits'}")
        self.tree.show_root(self._maps, key)
        self.scroll.fit()


class _Across(QScrollArea):
    """Scrolls sideways when the tree is wider than the page. Up and down is the page's own scrolling."""

    def __init__(self, inside: QWidget):
        super().__init__()
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidget(inside)
        inside.setObjectName("plain")
        self.viewport().setObjectName("plain")
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        inside.installEventFilter(self)

    def eventFilter(self, o, e) -> bool:
        if e.type() == QEvent.Type.Resize:
            self.fit()
        return super().eventFilter(o, e)

    def fit(self) -> None:
        over = self.widget().width() > self.viewport().width()
        h = self.widget().height() + (self.horizontalScrollBar().sizeHint().height() + 2 if over else 0)
        if self.minimumHeight() != h:
            self.setFixedHeight(h)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.fit()

    def wheelEvent(self, e):
        if e.angleDelta().x() and not e.angleDelta().y():
            super().wheelEvent(e)
        else:
            e.ignore()
