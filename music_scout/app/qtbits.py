"""Small Qt pieces shared by the pages: icons, cards, headings, segmented buttons and the background worker."""
from __future__ import annotations

import threading

from PySide6.QtCore import QByteArray, QEvent, QObject, QRect, QSize, Qt, QThread, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (QButtonGroup, QFrame, QGridLayout, QHBoxLayout, QLabel, QLayout, QPushButton, QSizePolicy,
                               QVBoxLayout, QWidget)

ICONS = {
    "today": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "playlists": '<path d="M4 6h16M4 12h16M4 18h10"/>',
    "insights": '<path d="M5 20v-8M12 20V4M19 20v-11"/>',
    "maps": '<circle cx="6" cy="6" r="2.5"/><circle cx="18" cy="11" r="2.5"/><circle cx="8" cy="18.5" r="2.5"/>'
            '<path d="M8.3 7l7.4 3M15.8 12.4l-5.6 4.5"/>',
    "reports": '<path d="M6 3h9l4 4v14H6z"/><path d="M14 3v5h5"/>',
    "likes": '<path d="M7 11v9H4v-9zM7 11l4-8a2 2 0 0 1 2 2v4h6l-2 11H7"/>',
    "appearance": '<path d="M12 3a9 9 0 1 0 0 18c1.1 0 1.6-.9 1.2-1.8-.5-1-.1-2.2 1.2-2.2H17a4 4 0 0 0 4-4c0-5.5-4-10-9-10z"/>'
                  '<circle cx="7.5" cy="11" r="1.2"/><circle cx="10.5" cy="7" r="1.2"/><circle cx="15.5" cy="7.5" r="1.2"/>',
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M5 19l2-2M17 7l2-2"/>',
    "play": '<path d="M7 4l13 8-13 8z" fill="currentColor"/>',
    "check": '<path d="M5 12l5 5L20 7"/>',
}


def icon(name: str, colour: str, size: int = 18) -> QIcon:
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="{size}" height="{size}" fill="none" '
           f'stroke="{colour}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" color="{colour}">'
           f'{ICONS[name]}</svg>')
    renderer = QSvgRenderer(QByteArray(svg.encode()))
    pm = QPixmap(size * 2, size * 2)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    renderer.render(p)
    p.end()
    pm.setDevicePixelRatio(2)
    return QIcon(pm)


def label(text: str = "", name: str | None = None, wrap: bool = True, rich: bool = False) -> QLabel:
    lb = QLabel(text)
    if name:
        lb.setObjectName(name)
    lb.setWordWrap(wrap)
    lb.setTextFormat(Qt.TextFormat.RichText if rich else Qt.TextFormat.PlainText)
    if rich:
        lb.setOpenExternalLinks(False)
        lb.linkActivated.connect(open_link)
    lb.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                               | (Qt.TextInteractionFlag.LinksAccessibleByMouse if rich else Qt.TextInteractionFlag.NoTextInteraction))
    return lb


class Elided(QLabel):
    """One line that ends in … when it doesn't fit; the whole text shows as a tooltip."""

    def __init__(self, text: str = "", name: str | None = None):
        super().__init__()
        if name:
            self.setObjectName(name)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(40)
        self.set_full(text)

    def set_full(self, text: str) -> None:
        self._full = text
        self.setToolTip(text)
        self._elide()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._elide()

    def minimumSizeHint(self):
        # Never ask for the full text's width: the text is shortened to fit instead. (Without this, some
        # platforms let the label's text decide the page's minimum width.)
        return QSize(40, super().minimumSizeHint().height())

    def sizeHint(self):
        return QSize(min(self.fontMetrics().horizontalAdvance(self._full) + 4, 400), super().sizeHint().height())

    def _elide(self) -> None:
        super().setText(self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideRight, max(self.width(), 40)))


class ResponsiveGrid(QWidget):
    """Items in as many columns as fit (each at least `min_chars` average characters wide), re-laid out when
    the width or text size changes. Keeps settings pages usable in a small window at a large text size."""

    def __init__(self, items: list, min_chars: int, max_cols: int = 4, spacing: int = 8):
        super().__init__()
        self.items, self.min_chars, self.max_cols = items, min_chars, max_cols
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(spacing * 2)
        self.grid.setVerticalSpacing(spacing)
        # The grid's own column count must not set this widget's minimum width: minimumSizeHint below does,
        # so a grid laid out wide (in a tab you're not looking at) never keeps the page wide.
        self.grid.setSizeConstraint(QGridLayout.SizeConstraint.SetNoConstraint)
        self._cols = 0
        self._place(1)

    def _place(self, cols: int) -> None:
        if cols == self._cols:
            return
        self._cols = cols
        for w in self.items:
            self.grid.removeWidget(w)
        for c in range(self.max_cols):
            self.grid.setColumnStretch(c, 1 if c < cols else 0)
        for i, w in enumerate(self.items):
            self.grid.addWidget(w, i // cols, i % cols)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        cw = max(self.fontMetrics().averageCharWidth(), 1)
        self._place(max(1, min(self.max_cols, self.width() // (self.min_chars * cw))))

    def showEvent(self, e):
        super().showEvent(e)
        cw = max(self.fontMetrics().averageCharWidth(), 1)
        self._place(max(1, min(self.max_cols, self.width() // (self.min_chars * cw))))

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        widest = max((w.minimumSizeHint().width() for w in self.items), default=0)
        return QSize(widest, hint.height())


class Flow(QLayout):
    """Widgets side by side, each as wide as it needs, going on to the next line where they don't fit."""

    def __init__(self, parent=None, spacing: int = 6):
        super().__init__(parent)
        self._items = []
        self.setSpacing(spacing)
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, i):
        return self._items[i] if 0 <= i < len(self._items) else None

    def takeAt(self, i):
        return self._items.pop(i) if 0 <= i < len(self._items) else None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._place(QRect(0, 0, width, 0), False)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._place(rect, True)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize(0, 0)
        for it in self._items:
            size = size.expandedTo(QSize(min(it.minimumSize().width(), 160), it.sizeHint().height()))
        return size

    @staticmethod
    def _hint(item) -> QSize:
        """Asked of the widget itself: a layout item says 0 for one that was only just added and isn't drawn yet."""
        w = item.widget()
        return w.sizeHint().expandedTo(w.minimumSize()) if w is not None else item.sizeHint()

    def _place(self, rect, really: bool) -> int:
        lines, line, x = [], [], 0
        for it in self._items:
            w = min(self._hint(it).width(), max(rect.width(), 1))
            if line and x + w > rect.width():
                lines.append(line)
                line, x = [], 0
            line.append((it, x, w))
            x += w + self.spacing()
        if line:
            lines.append(line)
        y = 0
        for line in lines:
            tall = max(self._hint(it).height() for it, _, _ in line)
            if really:
                for it, x, w in line:
                    h = self._hint(it).height()
                    it.setGeometry(QRect(rect.x() + x, rect.y() + y + (tall - h) // 2, w, h))
            y += tall + self.spacing()
        return max(y - self.spacing(), 0)


class FlowBox(QWidget):
    """A widget laid out by Flow, always as tall as its lines need: left to the page's layout it could be squeezed."""

    def __init__(self):
        super().__init__()
        self.setObjectName("plain")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.flow = Flow(self)

    def fit(self) -> None:
        h = self.flow.heightForWidth(max(self.width(), 1))
        if self.minimumHeight() != h or self.maximumHeight() != h:
            self.setFixedHeight(h)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.fit()

    def event(self, e):
        done = super().event(e)
        if e.type() == QEvent.Type.LayoutRequest:       # something was added, removed or got another font
            self.fit()
        return done


def button_row(*buttons) -> QWidget:
    """Buttons side by side, wrapping onto more rows when they don't fit (large text, a wide font)."""
    widest = max((len(b.text()) for b in buttons), default=8)
    return ResponsiveGrid(list(buttons), widest + 6, max_cols=len(buttons), spacing=4)


def pair(*widgets, stretch_first: bool = True) -> QWidget:
    """A row holding a label and its control(s), as one item for ResponsiveGrid."""
    w = QWidget()
    lay = QHBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(8)
    for i, x in enumerate(widgets):
        lay.addWidget(x, 1 if (i == 0 and stretch_first) else 0)
    return w


class _ClickLabel(QLabel):
    """A wrapping label that ticks its checkbox when clicked, like a checkbox's own text does."""

    def __init__(self, text: str, box, name: str | None = None):
        super().__init__(text)
        self.box = box
        if name:
            self.setObjectName(name)
        self.setWordWrap(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mousePressEvent(self, e):
        if self.box.isEnabled():
            self.box.toggle()
        super().mousePressEvent(e)


def check_with_note(text: str, note: str = ""):
    """A checkbox whose wording wraps (a plain checkbox's text can't, and a long one would make the page wider
    than the window), with an optional note underneath. Returns (container, checkbox)."""
    from PySide6.QtWidgets import QCheckBox
    w = QWidget()
    row = QHBoxLayout(w)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(8)
    cb = QCheckBox()
    cb.setAccessibleName(text)
    if note:
        cb.setAccessibleDescription(note)
    row.addWidget(cb, 0, Qt.AlignmentFlag.AlignTop)
    col = QVBoxLayout()
    col.setSpacing(2)
    col.addWidget(_ClickLabel(text, cb))
    if note:
        col.addWidget(_ClickLabel(note, cb, "small"))
    row.addLayout(col, 1)
    return w, cb


def open_link(url: str) -> bool:
    """Open a web link from a report or a pick: https only. A file:, http:, javascript: or other link is
    ignored, so a report edited by someone else can't start a program on this computer.
    Local folders and files the app itself opens go through open_path instead."""
    u = QUrl(url)
    if u.scheme() == "https" and u.host():
        return QDesktopServices.openUrl(u)
    return False


def open_path(path) -> None:
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def frame(name: str = "panel", vertical: bool = True, spacing: int = 10, margins=(16, 14, 16, 14)) -> tuple[QFrame, QVBoxLayout | QHBoxLayout]:
    f = QFrame()
    f.setObjectName(name)
    lay = QVBoxLayout(f) if vertical else QHBoxLayout(f)
    lay.setSpacing(spacing)
    lay.setContentsMargins(*margins)
    return f, lay


def card(title: str, value: str, sub: str = "") -> tuple[QFrame, QLabel, QLabel]:
    f, lay = frame("card", spacing=2, margins=(14, 10, 14, 10))
    lay.addWidget(label(title, "small"))
    v = label(value, "big")
    s = label(sub, "small")
    lay.addWidget(v)
    lay.addWidget(s)
    lay.addStretch(1)     # next to a taller card, the spare room goes below: the headings stay in line
    return f, v, s


def button(text: str, kind: str | None = None, slot=None, tip: str | None = None) -> QPushButton:
    b = QPushButton(text)
    if kind:
        b.setObjectName(kind)
    if slot:
        b.clicked.connect(slot)
    if tip:
        b.setToolTip(tip)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    b.setFocusPolicy(Qt.FocusPolicy.TabFocus)   # the focus ring follows the keyboard, not the mouse
    return b


class FitButton(QPushButton):
    """A button with shorter wordings for when there's no room: it shows the longest one that fits. A plain
    button never gets narrower than its text, and a long name in it would push the page wider than the window."""

    def __init__(self, texts: list[str], slot=None):
        super().__init__(texts[0])
        self.texts = texts
        if slot:
            self.clicked.connect(slot)
        # A button's usual policy (Minimum) makes a layout use the full text's width, not minimumSizeHint.
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(texts[0])
        self.setToolTip(texts[0])
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)

    def _around(self) -> int:
        """The padding and border the theme puts around the text."""
        return super().sizeHint().width() - self.fontMetrics().horizontalAdvance(self.text())

    def sizeHint(self):
        hint = super().sizeHint()
        return QSize(self._around() + self.fontMetrics().horizontalAdvance(self.texts[0]), hint.height())

    def minimumSizeHint(self):
        return QSize(80, super().minimumSizeHint().height())

    def resizeEvent(self, e):
        super().resizeEvent(e)
        fm, room = self.fontMetrics(), self.width() - self._around()
        fits = next((t for t in self.texts if fm.horizontalAdvance(t) <= room), None)
        text = fits or fm.elidedText(self.texts[-1], Qt.TextElideMode.ElideRight, max(room, 20))
        if text != self.text():
            self.setText(text)


class Segmented(QWidget):
    """A row of buttons where one is chosen (Compact / Comfortable / Spacious...)."""
    changed = Signal(str)

    def __init__(self, options: list[tuple[str, str]], current: str):
        super().__init__()
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.group = QButtonGroup(self)
        self.buttons = {}
        for value, text in options:
            b = button(text, "segment")
            b.setCheckable(True)
            b.setChecked(value == current)
            self.group.addButton(b)
            self.buttons[value] = b
            b.clicked.connect(lambda _=False, v=value: self.changed.emit(v))
        # As many buttons a row as fit, so a large text size wraps them instead of widening the page.
        widest = max((len(t) for _, t in options), default=8)
        lay.addWidget(ResponsiveGrid(list(self.buttons.values()), widest + 6, max_cols=len(options), spacing=3))

    def set(self, value: str) -> None:
        if value in self.buttons:
            self.buttons[value].setChecked(True)


def hline() -> QFrame:
    f = QFrame()
    f.setFrameShape(QFrame.Shape.HLine)
    f.setObjectName("rule")
    f.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    return f


def clear_layout(lay) -> None:
    while lay.count():
        item = lay.takeAt(0)
        w = item.widget()
        if w is not None:
            w.hide()             # gone now, not only when Qt gets round to deleting it
            w.setParent(None)
            w.deleteLater()
        elif item.layout() is not None:
            clear_layout(item.layout())


# ---- background work --------------------------------------------------------------------------------------

class Worker(QObject):
    """Runs fn(log=..., progress=..., should_stop=...) on its own thread, so the window never freezes.
    Signals arrive on the window's thread."""
    log = Signal(str)
    progress = Signal(str, int, int)
    done = Signal(object)

    def __init__(self, fn):
        super().__init__()
        self._fn = fn
        self._stop = threading.Event()
        self.thread = QThread()
        self.moveToThread(self.thread)
        self.thread.started.connect(self._run)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self._stop.set()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    @Slot()
    def _run(self) -> None:
        try:
            out = self._fn(log=lambda m: self.log.emit(str(m)),
                           progress=lambda stage, done=0, total=0: self.progress.emit(stage, int(done), int(total)),
                           should_stop=self._stop.is_set)
        except Exception as e:  # noqa: BLE001 - the window always gets an answer
            out = e
        self.done.emit(out)
        self.thread.quit()


ICON_SIZE = QSize(18, 18)


# ---- fonts that are safe to offer -------------------------------------------------------------------------
# Old Windows vector fonts (made for plotters): Qt can't size them properly, so they draw far bigger than the
# text size asks for and break the layout. Bitmap fonts (System, Terminal, Fixedsys, MS Sans Serif...) are
# caught by the "smoothly scalable" check instead.
LEGACY_FONTS = {"roman", "modern", "script"}
MAX_HEIGHT_RATIO = 1.6     # drawn height, compared with the normal UI font at the same point size
MAX_WIDTH_RATIO = 1.9      # average letter width, likewise (monospace fonts are about 1.3 to 1.5)
_font_ok_cache: dict[tuple[str, bool], bool] = {}


def _reference_metrics():
    from PySide6.QtGui import QFont, QFontMetricsF
    from PySide6.QtWidgets import QApplication
    ref = QFont(QApplication.font())
    ref.setPointSizeF(10)
    m = QFontMetricsF(ref)
    return max(m.height(), 1.0), max(m.averageCharWidth(), 1.0)


def font_problem(family: str, mono: bool = False) -> str | None:
    """Why this installed font isn't offered, or None if it scales and sizes properly."""
    from PySide6.QtGui import QFont, QFontDatabase, QFontMetricsF
    if not family or family.startswith("@"):            # Windows' sideways copies of Asian fonts
        return "not a normal font"
    if family.strip().lower() in LEGACY_FONTS:
        return "an old vector font that can't be sized properly"
    if QFontDatabase.isPrivateFamily(family):
        return "a system-only font"
    if not QFontDatabase.isSmoothlyScalable(family):
        return "a bitmap font that can't be sized smoothly"
    if QFontDatabase.WritingSystem.Latin not in QFontDatabase.writingSystems(family):
        return "a symbol or icon font"
    if mono and not QFontDatabase.isFixedPitch(family):
        return "not monospace"
    f = QFont(family)
    f.setPointSizeF(10)
    m = QFontMetricsF(f)
    ref_h, ref_w = _reference_metrics()
    if m.height() > ref_h * MAX_HEIGHT_RATIO or m.averageCharWidth() > ref_w * MAX_WIDTH_RATIO:
        return "draws much larger than its size"
    return None


def font_ok(family: str, mono: bool = False) -> bool:
    key = (family, mono)
    if key not in _font_ok_cache:
        _font_ok_cache[key] = font_problem(family, mono) is None
    return _font_ok_cache[key]


def usable_font_families(mono: bool = False) -> list[str]:
    """Installed fonts that scale properly, sorted by name."""
    from PySide6.QtGui import QFontDatabase
    return sorted({f for f in QFontDatabase.families() if font_ok(f, mono)}, key=str.lower)


_installed: set[str] | None = None


def font_installed(family: str) -> bool:
    global _installed
    if _installed is None:
        from PySide6.QtGui import QFontDatabase
        _installed = set(QFontDatabase.families())
    return family in _installed


# ---- Test mode ------------------------------------------------------------------------------------------
TEST_STRIP_TEXT = "TEST MODE  ·  separate data and sign-in  ·  your real Music Scout isn't touched"


def test_strip() -> QLabel:
    """The yellow strip across the top of every Test-mode window (the same colors in every theme)."""
    lab = QLabel(TEST_STRIP_TEXT)
    lab.setObjectName("testStrip")
    lab.setWordWrap(True)
    lab.setAlignment(Qt.AlignmentFlag.AlignCenter)
    lab.setAccessibleName("Test mode")
    return lab


def body_for_mode(central: QWidget, test: bool) -> QWidget:
    """Where a window's main row goes: the central widget itself, or below the TEST strip in Test mode."""
    if not test:
        return central
    outer = QVBoxLayout(central)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.setSpacing(0)
    outer.addWidget(test_strip())
    body = QWidget()
    outer.addWidget(body, 1)
    return body
