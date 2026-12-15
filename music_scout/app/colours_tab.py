"""Appearance › Colors: every color, grouped by where it shows, next to a live preview of the app.

Click a row and its part of the preview is outlined; click a part of the preview and its row is chosen.
A color worked out from another says which ("Auto · from Panels") and can go back to automatic; a color that
high contrast or the system accent replaces says so and can't be changed until that's turned off."""
from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (QBoxLayout, QColorDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy,
                               QVBoxLayout, QWidget)

from .qtbits import ResponsiveGrid, button, frame, label
from .theme import ADVANCED, PRESETS, contrast

GROUPS = [
    ("Window", [("bg", "Background", "Behind everything, around the panels"),
                ("sidebar", "Side menu", "The menu on the left")]),
    ("Panels", [("surface", "Panels", "Cards and boxes, like “Last playlist”"),
                ("panel2", "Inner panels", "Lists, tables and text fields inside a panel"),
                ("border", "Borders", "Outlines around panels, fields and buttons")]),
    ("Text", [("text", "Text", "Headings and normal text"),
              ("muted", "Secondary text", "Notes, labels and hints"),
              ("link", "Links", "Web links, like “Open this report”")]),
    ("Buttons", [("accent", "Buttons", "Main buttons, like Run now and Save"),
                 ("button_text", "Button text", "The words on those buttons")]),
    ("Lists and verdicts", [("highlight", "Selected row", "The row you clicked, and the current page in the menu"),
                            ("liked", "Liked", "The ✓ button and liked artists"),
                            ("disliked", "Not for me", "The ✕ button and removed artists")]),
]
NAMES = {k: n for _, rows in GROUPS for k, n, _ in rows}
ORDER = [k for _, rows in GROUPS for k, _, _ in rows]
NUMBER = {k: i + 1 for i, k in enumerate(ORDER)}
MAIN_KEYS = ("bg", "surface", "text", "accent", "button_text")
AUTO_FROM = {"sidebar": "Background", "panel2": "Panels", "border": "Panels", "muted": "Text", "link": "Buttons",
             "highlight": "Buttons", "liked": "the theme", "disliked": "the theme"}
AGAINST = {"text": "surface", "muted": "surface", "link": "surface", "button_text": "accent"}   # text: its background
LOCKED_TIP = {
    "High contrast · change in Readability": "High contrast replaces this while it's on. Turn it off in "
                                              "Readability to choose your own.",
    "System accent · change in Readability": "Your system accent color is used. Turn it off in Readability to "
                                              "choose your own.",
}
MARK = "#FFD24A"        # the outline and number badges in the preview
MARK_EDGE = "#1A1A1A"   # drawn under the yellow, so the outline shows on light themes too


class Swatch(QPushButton):
    """A color to click; opens the full color picker (any color, wheel, RGB or hex). Drawn on a checkerboard
    edge, so a color that matches the panel behind it still shows."""

    def __init__(self, title: str, on_pick):
        super().__init__()
        self.title, self.on_pick = title, on_pick
        self.setFixedSize(52, 36)
        self.setAccessibleName(f"Choose {title.lower()} color")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clicked.connect(self._pick)
        self._colour = "#000000"

    def set_colour(self, hex_: str, note: str = "") -> None:
        self._colour = hex_
        self.setToolTip(f"{hex_}. {note}" if note else hex_)
        self.update()

    def _pick(self) -> None:
        c = QColorDialog.getColor(QColor(self._colour), self, f"{self.title} color")
        if c.isValid():
            self.on_pick(c.name().upper())

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        if not self.isEnabled():
            p.setOpacity(0.5)
        edge = QPainterPath()
        edge.addRoundedRect(r, 7, 7)
        p.setClipPath(edge)
        for y in range(0, self.height(), 6):                 # checkerboard edge
            for x in range(0, self.width(), 6):
                p.fillRect(x, y, 6, 6, QColor("#8A8A8A" if (x // 6 + y // 6) % 2 else "#D0D0D0"))
        p.setClipping(False)
        inner = QPainterPath()
        inner.addRoundedRect(r.adjusted(3, 3, -3, -3), 5, 5)
        p.fillPath(inner, QColor(self._colour))
        if self.hasFocus():
            p.setOpacity(1)
            p.setPen(QPen(self.palette().color(self.palette().ColorRole.Highlight).lighter(160), 2))
            p.drawRoundedRect(r, 7, 7)


class Chip(QLabel):
    """A small rounded label that asks for its whole text on one line, and wraps only when the row really is
    too narrow (a word-wrapping QLabel otherwise asks for a narrow, two-line shape)."""

    def __init__(self):
        super().__init__()
        self.setObjectName("chip")
        self.setWordWrap(True)

    def sizeHint(self):
        h = super().sizeHint()
        return QSize(self.fontMetrics().horizontalAdvance(self.text()) + 22, h.height())

    def minimumSizeHint(self):
        return QSize(min(self.sizeHint().width(), 120), super().minimumSizeHint().height())


class ColourRow(QFrame):
    """One color: its swatch, what it's for, and its state. Click (or Space) to see it in the preview."""

    def __init__(self, key: str, name: str, use: str, on_select, on_pick, on_reset):
        super().__init__()
        self.key, self._on_select = key, on_select
        self.setObjectName("colourRow")
        self.setProperty("selected", False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName(f"{name}: {use}")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(12)
        self.swatch = Swatch(name, on_pick)
        left = QVBoxLayout()
        left.setSpacing(3)
        left.addWidget(self.swatch, 0, Qt.AlignmentFlag.AlignHCenter)
        self.hex = label("", "mono", wrap=False)
        left.addWidget(self.hex, 0, Qt.AlignmentFlag.AlignHCenter)
        left.addStretch(1)
        lay.addLayout(left)
        col = QVBoxLayout()
        col.setSpacing(2)
        top = QHBoxLayout()
        top.setSpacing(8)
        self.number = label(str(NUMBER[key]), "badge", wrap=False)
        self.number.hide()
        top.addWidget(self.number)
        self.name = label(name, "rowName", wrap=False)
        top.addWidget(self.name)
        top.addStretch(1)
        self.ratio = label("", "ok", wrap=False)
        self.status = Chip()
        self.reset = button("Back to auto", "link", on_reset)
        for w in (self.ratio, self.status, self.reset):
            top.addWidget(w, 0, Qt.AlignmentFlag.AlignVCenter)
        col.addLayout(top)
        self.use = label(use, "small")
        col.addWidget(self.use)
        col.addStretch(1)
        lay.addLayout(col, 1)
        for lb in (self.number, self.name, self.use, self.hex, self.ratio, self.status):
            lb.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)   # a click anywhere picks the row

    def set_selected(self, on: bool) -> None:
        if self.property("selected") != on:
            self.setProperty("selected", on)
            self.style().unpolish(self)
            self.style().polish(self)

    def mousePressEvent(self, e) -> None:
        self._on_select(self.key)
        super().mousePressEvent(e)

    def keyPressEvent(self, e) -> None:
        if e.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._on_select(self.key)
        else:
            super().keyPressEvent(e)


class ColourPreview(QWidget):
    """A small drawing of the app in the current colors. Knows where each color shows, so it can outline one
    and tell which one was clicked."""
    picked = Signal(str)

    def __init__(self):
        super().__init__()
        self.p = None
        self.selected = ""
        self.numbers = False
        self._regions: list[tuple[str, QRectF]] = []   # in click order: the most specific part first
        self.setMinimumWidth(340)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName("Preview of the app in these colors")
        self.setAccessibleDescription("Click a part of the preview to find its color in the list.")

    def sizeHint(self):
        """Tall enough for its contents at the current text size."""
        f = QFont(self.font())
        f.setPointSizeF(max(f.pointSizeF() * 0.85, 7))
        lh = QFontMetricsF(f).height()
        big = QFont(f)
        big.setBold(True)
        big.setPointSizeF(f.pointSizeF() * 1.3)
        head = max(QFontMetricsF(big).height(), lh + 10)
        need = 12 + head + 12 + (lh * 3 + 30) + 12 + 3 * (lh * 2 + 14) + 16
        return QSize(460, int(max(need, 300)))

    def changeEvent(self, e) -> None:
        from PySide6.QtCore import QEvent
        if e.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self.updateGeometry()
        super().changeEvent(e)

    def set_palette(self, p) -> None:
        self.p = p
        self.update()

    def set_selected(self, key: str) -> None:
        self.selected = key
        self.update()

    def set_numbers(self, on: bool) -> None:
        self.numbers = on
        self.update()

    def key_at(self, pos: QPointF) -> str | None:
        for k, r in self._regions:
            if k == "border":   # only the outline itself: the outer few pixels of a card or list
                if r.adjusted(-2, -2, 2, 2).contains(pos) and not r.adjusted(4, 4, -4, -4).contains(pos):
                    return k
            elif r.contains(pos):
                return k
        return None

    def mousePressEvent(self, e) -> None:
        k = self.key_at(e.position())
        if k:
            self.picked.emit(k)

    def mouseMoveEvent(self, e) -> None:
        k = self.key_at(e.position())
        self.setToolTip(NAMES[k] if k else "")

    # ---- drawing --------------------------------------------------------------------------------------
    def paintEvent(self, _e) -> None:
        if self.p is None:
            return
        P = self.p
        g = QPainter(self)
        g.setRenderHint(QPainter.RenderHint.Antialiasing)
        base = QFont(self.font())
        base.setPointSizeF(max(base.pointSizeF() * 0.85, 7))
        bold = QFont(base)
        bold.setBold(True)
        big = QFont(bold)
        big.setPointSizeF(base.pointSizeF() * 1.3)
        lh = QFontMetricsF(base).height()
        areas: dict[str, list[QRectF]] = {k: [] for k in ORDER}

        def box(r: QRectF, fill: str, edge: str | None = None, radius: float = 6) -> None:
            path = QPainterPath()
            path.addRoundedRect(r, radius, radius)
            g.fillPath(path, QColor(fill))
            if edge:
                g.setPen(QPen(QColor(edge), 1))
                g.drawPath(path)

        def text(x: float, y: float, s: str, colour: str, font: QFont, key: str | None = None,
                 underline: bool = False) -> QRectF:
            f = QFont(font)
            f.setUnderline(underline)
            g.setFont(f)
            g.setPen(QColor(colour))
            w = QFontMetricsF(f).horizontalAdvance(s)
            r = QRectF(x, y, w, QFontMetricsF(f).height())
            g.drawText(r, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, s)
            if key:
                areas[key].append(r)
            return r

        W, H = self.width(), self.height()
        outer = QRectF(1, 1, W - 2, H - 2)
        box(outer, P.bg, P.border, 10)
        side_w = max(110.0, W * 0.27)
        side = QRectF(outer.left() + 1, outer.top() + 1, side_w, outer.height() - 2)
        g.save()
        clip = QPainterPath()
        clip.addRoundedRect(outer.adjusted(1, 1, -1, -1), 9, 9)
        g.setClipPath(clip)
        g.fillRect(side, QColor(P.sidebar))
        g.restore()
        areas["sidebar"].append(side)
        y = side.top() + 12
        text(side.left() + 12, y, "Music Scout", P.text, bold, "text")
        y += lh + 12
        nav = QRectF(side.left() + 8, y, side.width() - 16, lh + 10)
        box(nav, P.highlight, None, 6)
        areas["highlight"].append(nav)
        text(nav.left() + 8, nav.top() + 5, "Today", P.text, base)
        y += lh + 16
        for item in ("Past playlists", "Reports", "Settings"):
            text(side.left() + 16, y, item, P.muted, base, "muted")
            y += lh + 12

        main = QRectF(side.right() + 14, outer.top() + 12, outer.right() - side.right() - 28, outer.height() - 24)
        areas["bg"].append(QRectF(side.right(), outer.top(), outer.right() - side.right(), outer.height()))
        head = text(main.left(), main.top(), "Today", P.text, big, "text")
        bf = QFontMetricsF(bold)
        btn = QRectF(main.right() - bf.horizontalAdvance("Run now") - 24, main.top() - 2,
                     bf.horizontalAdvance("Run now") + 24, bf.height() + 10)
        box(btn, P.accent, None, 6)
        areas["accent"].append(btn)
        bt = text(btn.left() + 12, btn.top() + 5, "Run now", P.button_text, bold)
        areas["button_text"].append(bt)

        cy = max(head.bottom(), btn.bottom()) + 12
        card = QRectF(main.left(), cy, main.width(), lh * 3 + 30)
        box(card, P.surface, P.border, 8)
        areas["surface"].append(card)
        areas["border"].append(card)
        text(card.left() + 12, card.top() + 9, "Last playlist", P.muted, base, "muted")
        text(card.left() + 12, card.top() + 9 + lh + 3, "Dec 13 · 17 of 20 hits", P.text, bold, "text")
        text(card.left() + 12, card.top() + 9 + 2 * (lh + 3), "Open this report", P.link, base, "link", True)

        ly = card.bottom() + 12
        rows = [("Ora Cogan", "Because you like Fine"), ("Greg Mendez", "Because you like @"),
                ("villagerrr", "From past hits")]
        row_h = lh * 2 + 14
        lst = QRectF(main.left(), ly, main.width(), min(row_h * len(rows), main.bottom() - ly))
        box(lst, P.panel2, P.border, 8)
        areas["panel2"].append(lst)
        areas["border"].append(lst)
        g.save()
        clip = QPainterPath()
        clip.addRoundedRect(lst.adjusted(1, 1, -1, -1), 7, 7)
        g.setClipPath(clip)
        for i, (name, why) in enumerate(rows):
            r = QRectF(lst.left(), lst.top() + i * row_h, lst.width(), row_h)
            if r.top() >= lst.bottom():
                break
            if i == 0:
                g.fillRect(r, QColor(P.highlight))
                areas["highlight"].append(r)
            else:
                g.setPen(QPen(QColor(P.border), 1))
                g.drawLine(r.topLeft(), r.topRight())
            text(r.left() + 10, r.top() + 6, name, P.text, base)
            text(r.left() + 10, r.top() + 6 + lh, why, P.muted, base)
            for j, (mark, colour, key) in enumerate((("✕", P.disliked, "disliked"), ("✓", P.liked, "liked"))):
                chip = QRectF(r.right() - 10 - (j + 1) * 30 - j * 4, r.center().y() - 11, 30, 22)
                g.setPen(QPen(QColor(colour), 1.4))
                g.setBrush(Qt.BrushStyle.NoBrush)
                g.drawRoundedRect(chip, 5, 5)
                g.setFont(bold)
                g.drawText(chip, Qt.AlignmentFlag.AlignCenter, mark)
                areas[key].append(chip)
        g.restore()

        # click order: small, specific parts before the areas they sit in
        order = ["button_text", "liked", "disliked", "link", "accent", "muted", "text", "border", "highlight",
                 "panel2", "surface", "sidebar", "bg"]
        self._regions = [(k, r) for k in order for r in areas[k]]
        self._areas = areas

        if self.selected and areas.get(self.selected):
            # Yellow dashes over a solid dark line: the yellow shows on dark colors, the dark line on light
            # ones, so the outline is clear whatever the theme (R2-A1).
            g.setBrush(Qt.BrushStyle.NoBrush)
            for pen in (QPen(QColor(MARK_EDGE), 4), QPen(QColor(MARK), 2, Qt.PenStyle.DashLine)):
                g.setPen(pen)
                for r in areas[self.selected]:
                    g.drawRoundedRect(r.adjusted(-3, -3, 3, 3), 5, 5)
            if not self.numbers:   # with numbers on, the outline is enough: a name tag would cover one
                self._tag(g, areas[self.selected][0], NAMES[self.selected], bold)
        if self.numbers:
            f = QFont(bold)
            f.setPointSizeF(bold.pointSizeF() * 0.85)
            d = QFontMetricsF(f).height() + 4
            for k, (x, y) in self._badge_spots(areas, d).items():
                self._badge(g, QPointF(x, y), d, str(NUMBER[k]), f)
        g.end()

    @staticmethod
    def _badge_spots(areas: dict, d: float) -> dict[str, tuple[float, float]]:
        """Where each number goes: a spot of its own, so no two cover each other."""
        A = {k: v[0] for k, v in areas.items() if v}
        btn, card, lst = A["accent"], A["surface"], A["panel2"]
        return {
            "bg": (A["bg"].right() - d, A["bg"].bottom() - d),                  # empty corner of the page
            "sidebar": (A["sidebar"].left() + d, A["sidebar"].bottom() - d),
            "surface": (card.right() - d, card.top() + d),
            "border": (card.left() + card.width() * 0.5, card.bottom()),        # on the card's edge
            "panel2": (lst.left() + d * 0.8, lst.bottom()),
            "text": (A["text"].right() + d * 0.8, A["text"].center().y()),     # after "Music Scout"
            "muted": (A["muted"].right() + d * 0.8, A["muted"].center().y()),
            "link": (A["link"].right() + d * 0.8, A["link"].center().y()),
            "accent": (btn.left() - d * 0.8, btn.center().y()),
            "button_text": (btn.center().x(), btn.bottom() + d * 0.7),
            "highlight": (A["highlight"].right() - d * 0.7, A["highlight"].center().y()),
            "liked": (A["liked"].center().x(), A["liked"].top() - d * 0.55),
            "disliked": (A["disliked"].center().x(), A["disliked"].top() - d * 0.55),
        }

    def _tag(self, g: QPainter, r: QRectF, s: str, font: QFont) -> None:
        f = QFont(font)
        f.setPointSizeF(font.pointSizeF() * 0.9)
        fm = QFontMetricsF(f)
        t = QRectF(r.left(), r.top() - fm.height() - 8, fm.horizontalAdvance(s) + 12, fm.height() + 4)
        if t.top() < 2:   # no room above: below it, or inside at the top if that's off the bottom
            t.moveTop(r.bottom() + 6 if r.bottom() + 6 + t.height() < self.height() - 2 else r.top() + 3)
        t.moveLeft(min(t.left(), self.width() - t.width() - 2))
        path = QPainterPath()
        path.addRoundedRect(t, 4, 4)
        g.fillPath(path, QColor(MARK))
        g.setPen(QColor("#111111"))
        g.setFont(f)
        g.drawText(t, Qt.AlignmentFlag.AlignCenter, s)

    def _badge(self, g: QPainter, centre: QPointF, d: float, s: str, font: QFont) -> None:
        x = min(max(centre.x(), d / 2 + 1), self.width() - d / 2 - 1)      # never cut off at an edge
        y = min(max(centre.y(), d / 2 + 1), self.height() - d / 2 - 1)
        c = QRectF(x - d / 2, y - d / 2, d, d)
        g.setBrush(QColor(MARK))
        g.setPen(QPen(QColor("#111111"), 1))
        g.drawEllipse(c)
        g.setFont(font)
        g.drawText(c, Qt.AlignmentFlag.AlignCenter, s)


def preset_icon(c) -> QIcon:
    """Background, panels and buttons side by side, so a preset shows what it looks like."""
    pm = QPixmap(42, 22)
    pm.fill(Qt.GlobalColor.transparent)
    g = QPainter(pm)
    for i, colour in enumerate((c.bg, c.surface, c.accent)):
        g.fillRect(i * 14, 0, 14, 22, QColor(colour))
    g.setPen(QPen(QColor(128, 128, 128, 160), 1))
    g.drawRect(0, 0, 41, 21)
    g.end()
    return QIcon(pm)


class ColoursTab(QWidget):
    """The Colors tab. `page` is the Appearance page: it applies changes (_set) and scrolls (ensureWidgetVisible)."""

    def __init__(self, page):
        super().__init__()
        self.page = page
        self.sel = "accent"
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 14, 0, 0)
        lay.setSpacing(14)

        pre, pl = frame("panel")
        pl.addWidget(label("Start from a preset", "h2"))
        pl.addWidget(label("Each shows its background, panels and buttons. Picking one replaces your own changes.",
                           "small"))
        self.presets = {}
        for name, c in PRESETS.items():
            b = button(name, "segment", lambda _=False, c=c: self.page._set(colours=c, overrides={},
                                                                            high_contrast=False))
            b.setIcon(preset_icon(c))
            b.setIconSize(QSize(42, 22))
            b.setCheckable(True)
            b.setToolTip(f"{name}: background {c.bg}, panels {c.surface}, buttons {c.accent}")
            self.presets[name] = b
        pl.addWidget(ResponsiveGrid(list(self.presets.values()), 14))
        lay.addWidget(pre)

        self.row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.row.setSpacing(14)
        lst, ll = frame("panel", spacing=2)
        ll.addWidget(label("Colors, by where they show", "h2"))
        ll.addWidget(label("Click a row to see it in the preview. Click a swatch to change it.", "small"))
        self.rows: dict[str, ColourRow] = {}
        for title, rows in GROUPS:
            ll.addSpacing(10)
            ll.addWidget(label(title.upper(), "groupTitle", wrap=False))
            for key, name, use in rows:
                r = ColourRow(key, name, use, self.select, lambda hx, k=key: self._pick(k, hx),
                              lambda _=False, k=key: self._reset(k))
                self.rows[key] = r
                ll.addWidget(r)
        self.row.addWidget(lst, 3)

        prev, pv = frame("panel")
        head = QHBoxLayout()
        head.addWidget(label("Live preview", "h2", wrap=False), 1)
        self.labels_btn = button("Show every number", slot=self._toggle_numbers,
                                 tip="Numbers every part of the preview, matching the numbers in the list")
        self.labels_btn.setCheckable(True)
        head.addWidget(self.labels_btn)
        pv.addLayout(head)
        self.preview = ColourPreview()
        self.preview.picked.connect(self.select)
        pv.addWidget(self.preview)
        self.hint = label("", "small")
        pv.addWidget(self.hint)
        pv.addStretch(1)
        # The preview stays in view while the list scrolls past it (side by side only)
        self.prev_holder = QWidget()
        hl = QVBoxLayout(self.prev_holder)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(0)
        self._float = QWidget()
        self._float.setFixedHeight(0)
        hl.addWidget(self._float)
        hl.addWidget(prev)
        hl.addStretch(1)
        self.prev_panel = prev
        self.row.addWidget(self.prev_holder, 2)
        lay.addLayout(self.row)
        page.verticalScrollBar().valueChanged.connect(self._follow)
        lay.addStretch(1)
        self.list_panel = lst
        page.reflow(self.row, 100, self._stacked)
        # what the rest of the page (and older tests) call the swatches
        self.main_sw = {k: r.swatch for k, r in self.rows.items()}

    def _stacked(self, narrow: bool) -> None:
        """One above the other in a narrow window: the preview goes first, so it isn't below all 13 rows."""
        first = self.prev_holder if narrow else self.list_panel
        if self.row.indexOf(first) != 0:
            self.row.removeWidget(first)
            self.row.insertWidget(0, first, 2 if first is self.prev_holder else 3)
        self._follow()

    def _follow(self, *_):
        """Keep the preview beside the rows being looked at: it moves down as the page scrolls, never past the
        end of the list. Stacked (narrow window), it stays where it is."""
        if self.row.direction() != QBoxLayout.Direction.LeftToRight or not self.isVisible():
            self._float.setFixedHeight(0)
            return
        top = self.prev_holder.mapTo(self.page.widget(), self.prev_holder.rect().topLeft()).y()
        room = self.prev_holder.height() - self._float.height() - self.prev_panel.sizeHint().height()
        want = max(0, min(self.page.verticalScrollBar().value() - top + 12, room))
        if want != self._float.height():
            self._float.setFixedHeight(int(want))

    # ---- actions --------------------------------------------------------------------------------------
    def select(self, key: str, scroll: bool = True) -> None:
        self.sel = key
        for k, r in self.rows.items():
            r.set_selected(k == key)
        self.preview.set_selected(key)
        self._hint()
        if scroll and self.isVisible():   # bring its row into view (a click in the preview may pick one far down)
            self.page.ensureWidgetVisible(self.rows[key], 0, 40)

    def _pick(self, key: str, hx: str) -> None:
        a = self.page.a
        self.sel = key
        if key in MAIN_KEYS:
            self.page._set(colours=replace(a.colours, **{key: hx}))
        else:
            self.page._set(overrides={**a.overrides, key: hx})

    def _reset(self, key: str) -> None:
        o = dict(self.page.a.overrides)
        o.pop(key, None)
        self.page._set(overrides=o)

    def _toggle_numbers(self) -> None:
        on = self.labels_btn.isChecked()
        self.labels_btn.setText("Hide numbers" if on else "Show every number")
        self.preview.set_numbers(on)
        for r in self.rows.values():
            r.number.setVisible(on)
        self._hint()

    def locked(self, key: str) -> str:
        """Why this color can't be changed right now ('' if it can)."""
        a, p = self.page.a, self.page.win.palette
        if a.high_contrast:
            return "High contrast · change in Readability"
        if key in ("accent", "button_text") and a.windows_accent and p.accent != a.colours.accent.upper():
            return "System accent · change in Readability"
        return ""

    def _hint(self) -> None:
        if self.preview.numbers:
            self.hint.setText("Each part of the preview has the number of its color in the list.")
            return
        why = self.locked(self.sel)
        self.hint.setText(f"The yellow outline shows where “{NAMES[self.sel]}” is used. "
                          + ("It can't be changed right now: " + why.split(' · ')[0].lower() + " replaces it. "
                             "Turn that off in Readability to choose your own." if why
                             else "Click its swatch to change it."))

    # ---- showing the current colors ---------------------------------------------------------------------
    def sync(self) -> None:
        a, p = self.page.a, self.page.win.palette
        preset = next((n for n, c in PRESETS.items() if c == a.colours), None)
        for n, b in self.presets.items():
            b.setChecked(n == preset and not a.overrides)
        for key, r in self.rows.items():
            colour = getattr(p, key)
            why = self.locked(key)
            r.swatch.set_colour(colour, LOCKED_TIP.get(why, ""))
            r.swatch.setEnabled(not why)
            r.hex.setText(colour)
            if key in AGAINST:
                ratio = contrast(colour, getattr(p, AGAINST[key]))
                ok = ratio >= 4.5
                r.ratio.setText(f"{ratio:.1f}:1 " + ("✓" if ok else "too low"))
                if r.ratio.objectName() != ("ok" if ok else "bad"):   # restyle only when it changes
                    r.ratio.setObjectName("ok" if ok else "bad")
                    r.ratio.style().unpolish(r.ratio)
                    r.ratio.style().polish(r.ratio)
                r.ratio.setToolTip("Contrast with what's behind it. Text needs at least 4.5:1 to be easy to read.")
                r.ratio.show()
            else:
                r.ratio.hide()
            if why:
                status = why
            elif key in MAIN_KEYS:
                status = f"From the {preset} preset" if preset else "Your color"
            elif key in a.overrides:
                status = "Your color"
            else:
                status = f"Auto · from {AUTO_FROM[key]}"
            r.status.setText(status)
            r.reset.setVisible(key in ADVANCED and key in a.overrides and not a.high_contrast)
        self.preview.set_palette(p)
        self.select(self.sel, scroll=False)
