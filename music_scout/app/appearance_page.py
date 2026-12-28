"""The Appearance page: colors, fonts, text size, layout, readability and saved themes.
Every change shows across the whole window straight away; Save keeps it."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QHBoxLayout,
                               QInputDialog, QMessageBox, QSlider, QTabWidget, QVBoxLayout, QWidget)

from .. import safeio
from .colours_tab import ColoursTab
from .pages import Page
from .qtbits import (Segmented, button, button_row, check_with_note, clear_layout, frame, label,
                     usable_font_families)
from .theme import (COLUMNS, THEME_SUFFIX, Appearance, ThemeFileError, contrast_checks,
                    export_theme, import_theme)

COLUMN_NAMES = {"because": "Because you like", "fans": "Fans", "check": "Human-made score", "verdict": "Your verdict"}

SIZES = range(90, 151, 10)      # percent


class AppearancePage(Page):
    def __init__(self, win):
        super().__init__(win, "Appearance", "Changes show across the whole window straight away. Nothing is kept "
                                            "until you press Save.")
        self._loading = True
        self.status = label("", "small", wrap=False)
        self.add_action(self.status)
        self.add_action(button("Undo changes", slot=self.undo))
        self.add_action(button("Save", "primary", self.save))
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.setUsesScrollButtons(True)   # tabs that don't fit scroll instead of widening the page
        self.tabs.tabBar().setExpanding(False)
        self.tabs.tabBar().setDrawBase(False)       # no strip in a different shade behind the tabs
        self.tabs.addTab(self._colours_tab(), "Colors")
        self.tabs.addTab(self._text_tab(), "Text")
        self.tabs.addTab(self._layout_tab(), "Layout")
        self.tabs.addTab(self._readability_tab(), "Readability")
        self.tabs.addTab(self._themes_tab(), "Themes")
        self.body.addWidget(self.tabs, 1)
        self.body.addWidget(button("Reset to default", slot=self._reset, tip="Every appearance setting back to the default, Charcoal"), 0, Qt.AlignmentFlag.AlignLeft)
        self._loading = False

    # ---- current state --------------------------------------------------------------------------------
    @property
    def a(self) -> Appearance:
        return self.win.appearance

    def _set(self, **changes) -> None:
        if self._loading:
            return
        self.win.preview_appearance(replace(self.a, **changes))
        self.status.setText("Not saved yet")
        self._sync()

    def refresh(self) -> None:
        self._sync()

    def undo(self) -> None:
        self.win.preview_appearance(self.ctx.prefs.appearance)
        self.status.setText("")
        self._sync()

    def save(self) -> None:
        self.ctx.prefs.appearance = self.a
        self.win.save_prefs()
        self.status.setText("Saved")

    def _reset(self) -> None:
        self.win.preview_appearance(Appearance())
        self.status.setText("Not saved yet")
        self._sync()

    # ---- Colours ----------------------------------------------------------------------------------------
    def _colours_tab(self) -> QWidget:
        self.colours = ColoursTab(self)
        self.main_sw = self.colours.main_sw
        return self.colours

    # ---- Text ---------------------------------------------------------------------------------------------
    def _text_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 14, 0, 0)
        lay.setSpacing(14)
        f, fl = frame("panel")
        fl.addWidget(label("Fonts", "h2"))
        fl.addWidget(label("Lists the fonts on this computer that scale properly. Old bitmap, plotter and "
                           "symbol fonts are left out because they can't be sized to fit.", "small"))
        self.fonts, self._font_mono, self._fonts_filled = {}, {}, False
        for i, (key, title, mono) in enumerate([("font", "Body text", False), ("heading_font", "Headings", False),
                                                ("mono_font", "Monospace (logs, file paths)", True)]):
            box = QComboBox()
            box.setAccessibleName(title)
            box.currentTextChanged.connect(lambda fam, k=key: fam and self._set(**{k: fam}))
            box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            box.setMinimumContentsLength(10)   # a long font name never widens the page
            box.setMaxVisibleItems(18)
            self.fonts[key], self._font_mono[key] = box, mono
            fl.addWidget(label(title, "small"))   # the name above its list, so the row can be narrow
            fl.addWidget(box)
        lay.addWidget(f)
        s, sl = frame("panel")
        sl.addWidget(label("Text size", "h2"))
        # Buttons, not a slider: the new size changes the whole window, so a slider moved under the mouse.
        self.size = Segmented([(str(v), f"{v}%") for v in SIZES], "100")
        for v, b in self.size.buttons.items():
            b.setAccessibleName(f"Text size {v}%")
        self.size.changed.connect(lambda v: self._set(size=int(v)))
        sl.addWidget(self.size)
        sl.addWidget(label("100% is the normal size.", "small"))
        lay.addWidget(s)
        lay.addStretch(1)
        return w

    def _fill_fonts(self) -> None:
        """Measuring every installed font takes a moment, so the lists are filled when first needed."""
        if self._fonts_filled:
            return
        self._fonts_filled = True
        lists = {False: usable_font_families(False), True: usable_font_families(True)}
        for key, box in self.fonts.items():
            box.blockSignals(True)
            box.clear()
            for fam in lists[self._font_mono[key]]:
                box.addItem(fam)
                box.setItemData(box.count() - 1, QFont(fam), Qt.ItemDataRole.FontRole)   # each shown in itself
            box.blockSignals(False)

    def _show_font(self, box: QComboBox, family: str) -> None:
        i = box.findText(family, Qt.MatchFlag.MatchFixedString)
        if i < 0:   # not installed here (a theme from another computer, or the Windows default on a Mac)
            box.insertItem(0, family)
            box.setItemData(0, "Not installed on this computer: a similar font is used", Qt.ItemDataRole.ToolTipRole)
            i = 0
        box.setCurrentIndex(i)

    # ---- Layout -------------------------------------------------------------------------------------------
    def _layout_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 14, 0, 0)
        lay.setSpacing(14)
        f, fl = frame("panel", spacing=10)
        fl.addWidget(label("Row spacing", "h2"))
        self.density = Segmented([("compact", "Compact"), ("comfortable", "Comfortable"), ("spacious", "Spacious")],
                                 self.a.density)
        self.density.changed.connect(lambda v: self._set(density=v))
        fl.addWidget(self.density)
        fl.addWidget(label("Side menu", "h2"))
        self.side = Segmented([("left", "Left"), ("right", "Right"), ("icons", "Icons only")], self.a.side)
        self.side.changed.connect(lambda v: self._set(side=v))
        fl.addWidget(self.side)
        top = QHBoxLayout()
        top.addWidget(label("Corner roundness", "h2"), 1)
        self.radius_label = label("", wrap=False)
        top.addWidget(self.radius_label)
        fl.addLayout(top)
        self.radius = QSlider(Qt.Orientation.Horizontal)
        self.radius.setRange(0, 8)   # x2 px
        self.radius.setAccessibleName("Corner roundness")
        self.radius.valueChanged.connect(lambda v: self._set(radius=v * 2))
        fl.addWidget(self.radius)
        fl.addWidget(label("Columns in Today's artist table", "h2"))
        self.cols = {}
        for key in COLUMNS:
            cb = QCheckBox(COLUMN_NAMES[key])
            cb.toggled.connect(lambda on, k=key: self._set(
                columns=tuple(c for c in COLUMNS if (c == k and on) or (c != k and c in self.a.columns))))
            self.cols[key] = cb
            fl.addWidget(cb)
        cards_box, self.cards = check_with_note("Show summary cards on pages")
        self.cards.toggled.connect(lambda on: self._set(show_cards=on))
        fl.addWidget(cards_box)
        lay.addWidget(f)
        lay.addStretch(1)
        return w

    # ---- Readability --------------------------------------------------------------------------------------
    def _readability_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 14, 0, 0)
        lay.setSpacing(14)
        f, fl = frame("panel", spacing=10)
        hc_box, self.hc = check_with_note("High contrast", "Pure white text on black, bold outlines and yellow "
                                                           "buttons. Replaces your colors while it's on.")
        self.hc.toggled.connect(lambda on: self._set(high_contrast=on))
        fl.addWidget(hc_box)
        fl.addWidget(label("Color-blind mode", "h2"))
        fl.addWidget(label("Changes the colors that tell things apart (liked / not for me) so they differ in "
                           "lightness too. Liked and not-for-me always carry ✓ and ✕ as well.", "small"))
        self.cb = Segmented([("off", "Off"), ("red-green", "Red-green"), ("blue-yellow", "Blue-yellow"),
                             ("greyscale", "Grayscale")], self.a.colour_blind)
        self.cb.changed.connect(lambda v: self._set(colour_blind=v))
        fl.addWidget(self.cb)
        follow_box, self.follow = check_with_note("Follow the system's light or dark setting",
                                                  "Off: Music Scout stays as you set it.")
        self.follow.toggled.connect(lambda on: self._set(follow_windows=on))
        fl.addWidget(follow_box)
        accent_box, self.sys_accent = check_with_note("Use my system accent color for buttons")
        self.sys_accent.toggled.connect(lambda on: self._set(windows_accent=on))
        fl.addWidget(accent_box)
        lay.addWidget(f)
        c, cl = frame("panel", spacing=6)
        cl.addWidget(label("Contrast check", "h2"))
        cl.addWidget(label("Text needs at least 4.5:1 against what's behind it to be easy to read.", "small"))
        self.checks = QVBoxLayout()
        cl.addLayout(self.checks)
        lay.addWidget(c)
        lay.addStretch(1)
        return w

    # ---- Themes -------------------------------------------------------------------------------------------
    def _themes_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 14, 0, 0)
        lay.setSpacing(14)
        f, fl = frame("panel", spacing=10)
        fl.addWidget(label("My themes", "h2"))
        fl.addWidget(label("A theme keeps colors, fonts, text size and layout. It never holds sign-ins, keys or "
                           "your listening data, so it's safe to share.", "small"))
        self.theme_rows = QVBoxLayout()
        self.theme_rows.setSpacing(6)
        fl.addLayout(self.theme_rows)
        fl.addWidget(button_row(button("Save current as theme…", "primary", self._save_theme),
                                button("Import theme…", slot=self._import),
                                button("Export current…", slot=lambda: self._export("My theme", self.a))))
        self.theme_msg = label("", "small")
        fl.addWidget(self.theme_msg)
        lay.addWidget(f)
        lay.addStretch(1)
        return w

    def _fill_themes(self) -> None:
        clear_layout(self.theme_rows)
        if not self.ctx.prefs.themes:
            self.theme_rows.addWidget(label("No saved themes yet.", "muted"))
        for i, (name, a) in enumerate(self.ctx.prefs.themes):
            f, fl = frame("inner", vertical=False, spacing=8, margins=(10, 6, 10, 6))
            for hx in (a.colours.bg, a.colours.surface, a.colours.accent):
                dot = QWidget()
                dot.setFixedSize(16, 16)
                dot.setStyleSheet(f"background: {hx}; border: 1px solid #888; border-radius: 8px;")
                fl.addWidget(dot)
            fl.addWidget(label(name, wrap=False), 1)
            fl.addWidget(button("Use", slot=lambda _=False, a=a: self._use(a)))
            fl.addWidget(button("Export…", slot=lambda _=False, n=name, a=a: self._export(n, a)))
            fl.addWidget(button("Delete", "danger", lambda _=False, i=i: self._delete_theme(i)))
            self.theme_rows.addWidget(f)

    def _use(self, a: Appearance) -> None:
        self.win.preview_appearance(a)
        self.status.setText("Not saved yet")
        self._sync()

    def _save_theme(self) -> None:
        name, ok = QInputDialog.getText(self, "Save theme", "Name for this theme:")
        name = " ".join(name.split())[:60]
        if not ok or not name:
            return
        themes = [(n, a) for n, a in self.ctx.prefs.themes if n != name]
        self.ctx.prefs.themes = themes + [(name, self.a)]
        self.win.save_prefs()
        self.theme_msg.setText(f"Saved as {name}.")
        self._fill_themes()

    def _delete_theme(self, i: int) -> None:
        if 0 <= i < len(self.ctx.prefs.themes):
            name = self.ctx.prefs.themes[i][0]
            del self.ctx.prefs.themes[i]
            self.win.save_prefs()
            self.theme_msg.setText(f"Deleted {name}.")
            self._fill_themes()

    def _export(self, name: str, a: Appearance) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Export theme", str(Path.home() / f"{name}{THEME_SUFFIX}"),
                                              f"Music Scout theme (*{THEME_SUFFIX})")
        if not path:
            return
        if not path.endswith(THEME_SUFFIX):
            path += THEME_SUFFIX
        try:
            safeio.write_text(Path(path), export_theme(name, a))
        except OSError as e:
            QMessageBox.warning(self, "Not exported", f"Couldn't save the theme there ({e.strerror or e}).")
            return
        self.theme_msg.setText(f"Exported {Path(path).name}.")

    def _import(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Import theme", str(Path.home()),
                                              f"Music Scout theme (*{THEME_SUFFIX})")
        if not path:
            return
        try:
            with open(path, "rb") as f:
                raw = f.read(70_000)
            name, a = import_theme(raw)
        except (OSError, ThemeFileError) as e:
            QMessageBox.warning(self, "Not imported", str(e))
            return
        existing = {n for n, _ in self.ctx.prefs.themes}
        base, n = name, 2
        while name in existing:
            name, n = f"{base} {n}", n + 1
        self.ctx.prefs.themes.append((name, a))
        self.win.save_prefs()
        self.theme_msg.setText(f"Imported {name}: colors, fonts and layout only. Press Use to try it.")
        self._fill_themes()

    # ---- keep the controls in step ----------------------------------------------------------------------
    def _sync(self) -> None:
        self._loading = True
        try:
            a, p = self.a, self.win.palette
            self.colours.sync()
            self._fill_fonts()
            for key, box in self.fonts.items():
                self._show_font(box, getattr(a, key))
            self.size.set(str(min(SIZES, key=lambda v: abs(v - a.size))))      # a theme file can hold any size
            self.density.set(a.density)
            self.side.set(a.side)
            self.radius.setValue(a.radius // 2)
            self.radius_label.setText(f"{a.radius} px")
            for key, cb in self.cols.items():
                cb.setChecked(key in a.columns)
            self.cards.setChecked(a.show_cards)
            self.hc.setChecked(a.high_contrast)
            self.cb.set(a.colour_blind)
            self.follow.setChecked(a.follow_windows)
            self.sys_accent.setChecked(a.windows_accent)
            clear_layout(self.checks)
            for name, r in contrast_checks(p):
                row = QHBoxLayout()
                row.addWidget(label(name), 1)              # wraps in a narrow window
                row.addWidget(label(f"{r:.1f}:1 " + ("✓" if r >= 4.5 else "✕ too low"),
                                    "ok" if r >= 4.5 else "bad", wrap=False))
                self.checks.addLayout(row)
            self._fill_themes()
        finally:
            self._loading = False


__all__ = ["AppearancePage"]
