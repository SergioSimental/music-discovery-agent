"""The main window: the side menu, the pages, and starting or stopping a run on a background thread."""
from __future__ import annotations

import sys
import tempfile
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QTimer, Qt
from PySide6.QtGui import QColor, QGuiApplication, QKeySequence, QPalette, QShortcut
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QLabel, QMainWindow, QMessageBox, QPushButton,
                               QStackedWidget, QVBoxLayout, QWidget)

from .. import testmode
from ..runner import RunOutcome
from .appearance_page import AppearancePage
from .insights_page import InsightsPage
from .maps_page import MapsPage
from .job import AppContext, run_job, setup_problem, sign_in_job
from .pages import LikesPage, PlaylistsPage, ReportsPage, RunPage, SettingsPage, TodayPage
from .background import Background
from .schedule import in_sentence
from .tray import Tray, available as tray_available
from .qtbits import ICON_SIZE, Worker, body_for_mode, font_installed, font_ok, icon, label
from . import mac, titlebar
from .theme import Appearance, arrow_svg, is_dark, palette, stylesheet

_ARROW_DIR: Path | None = None


def arrow_files(on: str, off: str, tick: str | None = None, tick_off: str | None = None) -> dict[str, str]:
    """Spin-box arrow images in the theme's colours, in a private folder made once per run (only this
    account can read or write it). Each colour is written once."""
    global _ARROW_DIR
    if _ARROW_DIR is None or not _ARROW_DIR.is_dir():
        _ARROW_DIR = Path(tempfile.mkdtemp(prefix="music-scout-ui-"))
    out = {}
    for key, direction, colour in (("up", "up", on), ("down", "down", on), ("up_off", "up", off),
                                   ("down_off", "down", off), ("tick", "tick", tick or on),
                                   ("tick_off", "tick", tick_off or off)):
        f = _ARROW_DIR / f"{direction}-{colour.lstrip('#').upper()}.svg"
        if not f.exists():
            f.write_text(arrow_svg(direction, colour), encoding="utf-8")
        out[key] = str(f)
    return out

def system_dark() -> bool | None:
    """Whether the system is set to dark (None if it doesn't say)."""
    app = QGuiApplication.instance()
    scheme = app.styleHints().colorScheme() if app else Qt.ColorScheme.Unknown
    return {Qt.ColorScheme.Dark: True, Qt.ColorScheme.Light: False}.get(scheme)


def system_accent() -> str | None:
    """The system's accent color, read once before our own palette replaces it."""
    app = QGuiApplication.instance()
    if app is None:
        return None
    if app.property("ms_system_accent") is None:
        app.setProperty("ms_system_accent", app.palette().color(QPalette.ColorRole.Accent).name())
    return app.property("ms_system_accent")


def look_for(a: Appearance):
    """The palette for this appearance on this system: fonts that can't scale swapped out, system dark mode and
    accent applied. Used by the main window and the setup wizard alike."""
    return palette(safe_fonts(a), system_dark(), system_accent())


def style_app(a: Appearance, p) -> None:
    """Apply a look to every window of the app: the Fusion style, the stylesheet and Qt's own palette."""
    use_fusion_style()
    app = QApplication.instance()
    if app is None:
        return
    try:
        arrows = arrow_files(p.text2, p.muted, p.button_text, p.muted)
    except OSError:
        arrows = None   # no temp folder: Qt's own arrows are used instead
    app.setStyleSheet(stylesheet(safe_fonts(a), p, arrows))
    app.setPalette(qt_palette(p, app.palette()))


def safe_fonts(a: Appearance) -> Appearance:
    """A font that's installed but can't be sized properly (Roman, a bitmap font...) is swapped for the
    default, whether it came from an older setting or an imported theme. A font that isn't installed here is
    kept: the system draws a similar one, and it comes back if the font is installed later."""
    d = Appearance()
    changes = {k: getattr(d, k) for k, mono in (("font", False), ("heading_font", False), ("mono_font", True))
               if font_installed(getattr(a, k)) and not font_ok(getattr(a, k), mono)}
    return replace(a, **changes) if changes else a


def qt_palette(p, base: QPalette) -> QPalette:
    """The theme's colours as a Qt palette, for what Fusion draws itself (arrows, popups, dialogs)."""
    pal = QPalette(base)
    R = QPalette.ColorRole
    for role, colour in ((R.Window, p.bg), (R.WindowText, p.text), (R.Base, p.bg), (R.AlternateBase, p.panel2),
                         (R.Text, p.text), (R.Button, p.surface), (R.ButtonText, p.text), (R.BrightText, p.text),
                         (R.Highlight, p.highlight), (R.HighlightedText, p.text), (R.ToolTipBase, p.surface),
                         (R.ToolTipText, p.text), (R.PlaceholderText, p.muted), (R.Link, p.link),
                         (R.LinkVisited, p.link), (R.Accent, p.accent), (R.Light, p.border), (R.Midlight, p.border),
                         (R.Mid, p.border), (R.Dark, p.sidebar), (R.Shadow, p.sidebar)):
        pal.setColor(role, QColor(colour))
    pal.setColor(QPalette.ColorGroup.Disabled, R.Text, QColor(p.muted))
    pal.setColor(QPalette.ColorGroup.Disabled, R.ButtonText, QColor(p.muted))
    pal.setColor(QPalette.ColorGroup.Disabled, R.WindowText, QColor(p.muted))
    return pal


def keys(seq: str) -> str:
    """A shortcut as this system writes it ("Ctrl+R" on Windows, "⌘R" on a Mac)."""
    if seq == "Esc":
        return seq   # a Mac's own sign for it (⎋) isn't on its keyboards
    return QKeySequence(seq).toString(QKeySequence.SequenceFormat.NativeText)


NAV = [("today", "Today"), ("playlists", "Past playlists"), ("insights", "Insights"), ("maps", "Maps"),
       ("reports", "Reports"), ("likes", "Likes and dislikes"), ("appearance", "Appearance"), ("settings", "Settings")]


KEYBOARD_REASONS = (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason,
                    Qt.FocusReason.ShortcutFocusReason)


def use_fusion_style() -> None:
    """The same drawing style on Windows, Mac and Linux. Windows 11's own style paints accent bars on table
    cells, its own spin-box arrows and a dark strip behind tab bars underneath our stylesheet; Fusion follows
    the stylesheet and the palette, so the app looks the way it was designed and tested everywhere."""
    app = QApplication.instance()
    if app is not None and not app.property("ms_fusion"):
        QApplication.setStyle("Fusion")
        app.setProperty("ms_fusion", True)


class KeyboardFocusRing(QObject):
    """Marks a side-menu button with kbfocus=true only while it has focus from the keyboard (Tab), so the
    focus ring never makes a second page look selected after you click around with the mouse."""

    def eventFilter(self, obj, ev) -> bool:
        t = ev.type()
        if t in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            on = t == QEvent.Type.FocusIn and ev.reason() in KEYBOARD_REASONS
            if bool(obj.property("kbfocus")) != on:
                obj.setProperty("kbfocus", on)
                obj.style().unpolish(obj)
                obj.style().polish(obj)
        return False


class MainWindow(QMainWindow):
    def __init__(self, ctx: AppContext, startup_notes: list[str] | None = None, *, background: bool = False,
                 make_tray=None):
        """background=True (the real app): scheduled runs, the daily play check and the tray icon. Tests leave it
        off, or pass make_tray(window) to use a stand-in tray."""
        super().__init__()
        app = QGuiApplication.instance()
        self._system_accent = system_accent()   # read once, before the style or our own palette replace it
        use_fusion_style()
        self.ctx = ctx
        self.setWindowTitle("Music Scout (Test)" if ctx.test else "Music Scout")
        self.resize(*ctx.prefs.window)
        self.setMinimumSize(900, 600)
        self.worker: Worker | None = None
        self._sign_worker: Worker | None = None
        self._sign_box: QMessageBox | None = None
        self._run_dry = False
        self._run_scheduled = False
        self._quitting = False
        self.ends_app = False   # set by the app's start-up: quitting from the tray ends Music Scout
        self.tray = None
        self.background = None
        self.appearance = ctx.prefs.appearance
        self.palette = palette(self.appearance)

        central = QWidget()
        self.setCentralWidget(central)
        self.root = QHBoxLayout(body_for_mode(central, ctx.test))
        self.root.setContentsMargins(0, 0, 0, 0)
        self.root.setSpacing(0)

        self.sidebar = QWidget()
        self.sidebar.setObjectName("sidebar")
        side = QVBoxLayout(self.sidebar)
        side.setContentsMargins(12, 18, 12, 14)
        side.setSpacing(4)
        self.app_name = QLabel("Music Scout")
        self.app_name.setObjectName("appName")
        self.app_name.setContentsMargins(10, 0, 0, 14)
        side.addWidget(self.app_name)
        self.nav: dict[str, QPushButton] = {}
        self._kb_ring = KeyboardFocusRing(self)
        for key, text in NAV:
            b = QPushButton(text)
            b.setObjectName("nav")
            b.setCheckable(True)
            b.setAutoExclusive(True)
            b.setIconSize(ICON_SIZE)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setAccessibleName(text)
            b.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            b.setProperty("kbfocus", False)
            b.installEventFilter(self._kb_ring)
            b.clicked.connect(lambda _=False, k=key: self._nav_clicked(k))
            self.nav[key] = b
            side.addWidget(b)
        side.addStretch(1)
        self.signed_box = QFrame()
        self.signed_box.setObjectName("signedIn")
        sb = QVBoxLayout(self.signed_box)
        sb.setContentsMargins(10, 8, 10, 8)
        self.signed_label = label("", "small")
        sb.addWidget(self.signed_label)
        self.next_label = label("", "small")
        self.next_label.setAccessibleName("Next playlist")
        sb.addWidget(self.next_label)
        side.addWidget(self.signed_box)

        self.stack = QStackedWidget()
        self.pages = {"today": TodayPage(self), "running": RunPage(self), "playlists": PlaylistsPage(self),
                      "insights": InsightsPage(self), "maps": MapsPage(self),
                      "reports": ReportsPage(self), "likes": LikesPage(self), "appearance": AppearancePage(self),
                      "settings": SettingsPage(self)}
        for p in self.pages.values():
            self.stack.addWidget(p)

        self._add_shortcuts()

        self._restyle_timer = QTimer(self)
        self._restyle_timer.setSingleShot(True)
        self._restyle_timer.setInterval(120)
        self._restyle_timer.timeout.connect(self._restyle)
        hints = app.styleHints() if app else None
        if hints is not None and hasattr(hints, "colorSchemeChanged"):
            hints.colorSchemeChanged.connect(lambda *_: self.preview_appearance(self.appearance))
        self.preview_appearance(self.appearance, now=True)
        if make_tray is not None or (background and tray_available()):
            self.tray = (make_tray or (lambda w: Tray(w, ctx.test)))(self)
        if background or make_tray is not None:
            self.background = Background(self)
        from .updater import Updater
        self.updater = Updater(self)
        self.go("today")
        self.refresh_status()
        if startup_notes:
            QTimer.singleShot(0, self, lambda: QMessageBox.information(self, "Music Scout", "\n\n".join(startup_notes)))

    # ---- look --------------------------------------------------------------------------------------------
    def _system_dark(self) -> bool | None:
        return system_dark()

    def preview_appearance(self, a: Appearance, now: bool = False) -> None:
        """Apply a look to the whole window (Appearance's Save keeps it). Restyling every widget takes a moment,
        so quick changes in a row (dragging a slider) are applied once, a moment after the last one."""
        a = safe_fonts(a)
        self.appearance = a
        self.palette = palette(a, self._system_dark(), self._system_accent)
        if now:
            self._restyle_timer.stop()
            self._restyle()
        else:
            self._restyle_timer.start()

    def _restyle(self) -> None:
        a = self.appearance
        style_app(a, self.palette)
        current = self.stack.currentWidget()
        if hasattr(current, "apply_reflow"):
            QTimer.singleShot(0, current, current.apply_reflow)   # a new text size can change what fits
        self.pages["reports"].view.document().setDefaultStyleSheet(
            f"a {{ color: {self.palette.link}; }} table {{ border-color: {self.palette.border}; }}")
        # Other pages pick up column and card choices when you next open them (go() refreshes each page).
        # side menu: left, right or icons only
        self.root.removeWidget(self.sidebar)
        self.root.removeWidget(self.stack)
        if a.side == "right":
            self.root.addWidget(self.stack, 1)
            self.root.addWidget(self.sidebar)
        else:
            self.root.addWidget(self.sidebar)
            self.root.addWidget(self.stack, 1)
        self._theme_title_bar()
        icons_only = a.side == "icons"
        self.app_name.setVisible(not icons_only)
        self.signed_box.setVisible(not icons_only)
        for key, text in NAV:
            b = self.nav[key]
            b.setText("" if icons_only else text)
            b.setToolTip(f"{text} ({keys(f'Ctrl+{NAV.index((key, text)) + 1}')})")
            b.setIcon(icon(key, self.palette.accent if b.isChecked() else self.palette.muted))
        self._fit_menu()
        QTimer.singleShot(0, self, self._fit_menu)   # again once the new text size has reached the buttons

    MENU_WIDTH, MENU_SMALL_MAX, MENU_MAX, WIDE_WINDOW = 220, 240, 300, 1100

    def _fit_menu(self) -> None:
        """The side menu fits its longest label (R2-U1). In a wide window it grows up to MENU_MAX; in a smaller
        one it only grows a little (MENU_SMALL_MAX: enough for "Likes and dislikes" at 150% text) so the page
        keeps its room, and a label that still doesn't fit ends in "…"
        (the full name is in its tooltip and is what a screen reader says)."""
        if self.appearance.side == "icons":
            self.sidebar.setFixedWidth(64)
            return
        margins = self.sidebar.layout().contentsMargins()
        side_pad = margins.left() + margins.right()
        need, chrome = 0, {}
        for key, text in NAV:
            b = self.nav[key]
            b.ensurePolished()
            fm = b.fontMetrics()
            chrome[key] = b.sizeHint().width() - fm.horizontalAdvance(b.text())   # icon, padding, border
            need = max(need, chrome[key] + fm.horizontalAdvance(text) + side_pad + 4)   # + rounding slack
        most = self.MENU_MAX if self.width() >= self.WIDE_WINDOW else self.MENU_SMALL_MAX
        width = min(max(need, self.MENU_WIDTH), most)
        self.sidebar.setFixedWidth(width)
        for key, text in NAV:
            b = self.nav[key]
            room = width - side_pad - chrome[key] - 2
            b.setText(b.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, max(room, 10)))

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._fit_menu()

    # ---- the Windows title bar (C2) -----------------------------------------------------------------------
    def _theme_title_bar(self) -> None:
        if sys.platform == "win32" and self.isVisible():
            p = self.palette
            # the side menu's color, so the bar and the menu read as one strip down the window's edge
            titlebar.apply(int(self.winId()), is_dark(p.sidebar), caption=p.sidebar, text=p.text)

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self._theme_title_bar()   # the window's native handle exists from here on

    # ---- keyboard shortcuts (A6) ---------------------------------------------------------------------------
    SHORTCUTS = {"run": "Ctrl+R", "preview": "Ctrl+P", "stop": "Esc"}

    def _add_shortcuts(self) -> None:
        """Ctrl+R Run now, Ctrl+P Preview, Esc stops a run, Ctrl+1 to Ctrl+7 open the pages in menu order.
        On a Mac, Qt turns Ctrl into Cmd. Each shows in its button's tooltip."""
        self.shortcuts: dict[str, QShortcut] = {}

        def add(name: str, seq: str, slot) -> None:
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.ShortcutContext.WindowShortcut)
            sc.activated.connect(slot)
            self.shortcuts[name] = sc

        add("run", self.SHORTCUTS["run"], lambda: self.start_run(dry_run=False))
        add("preview", self.SHORTCUTS["preview"], lambda: self.start_run(dry_run=True))
        add("stop", self.SHORTCUTS["stop"], self._esc)
        for i, (key, _) in enumerate(NAV, 1):
            add(key, f"Ctrl+{i}", lambda k=key: self.go(k))
        if mac.MAC:
            add("close", "Ctrl+W", self.close)   # Cmd+W, as in every Mac app
        today, running = self.pages["today"], self.pages["running"]
        today.run_btn.setToolTip(f"Make today's playlist ({keys('Ctrl+R')})")
        today.preview_btn.setToolTip("Find and check artists and write a report, without making a playlist "
                                     f"({keys('Ctrl+P')})")
        running.stop_btn.setToolTip(f"Stop after the current artist ({keys('Esc')})")

    def _esc(self) -> None:
        """Esc stops a run; at any other time it does nothing (so it never closes or clears anything)."""
        if self.running:
            self.stop_run()

    # ---- navigation ------------------------------------------------------------------------------------
    def _nav_clicked(self, key: str) -> None:
        if not self.nav[key].hasFocus():   # a mouse click (the keyboard activates the focused button)
            for b in self.nav.values():
                if b.property("kbfocus"):
                    b.setProperty("kbfocus", False)
                    b.style().unpolish(b)
                    b.style().polish(b)
        self.go(key)

    def go(self, key: str) -> None:
        page = self.pages[key]
        self.stack.setCurrentWidget(page)
        nav_key = "today" if key == "running" else key
        for k, b in self.nav.items():
            b.setChecked(k == nav_key)
            b.setIcon(icon(k, self.palette.accent if k == nav_key else self.palette.muted))
        if key == "today" and self.running:
            self.stack.setCurrentWidget(self.pages["running"])
        elif key != "running":
            page.refresh()
        self.stack.currentWidget().apply_reflow()

    def show_report(self, path) -> None:
        self.go("reports")
        self.pages["reports"].select(path)

    def refresh_all(self) -> None:
        """After a change: refresh the page you're on. Other pages refresh when you open them."""
        current = self.stack.currentWidget()
        if current is not self.pages["running"]:
            current.refresh()

    def genres_changed(self) -> None:
        """More artists' genres are known: show it if Insights or Maps is open (both are worked out again when you go
        there)."""
        for page in (self.pages["insights"], self.pages["maps"]):
            if page.isVisible():
                page.refresh()

    def change_files(self, what: str, fn) -> bool:
        """Run a change to one of your files, then refresh. If the file can't be written (on Windows,
        antivirus or a sync tool may hold it for a moment), say so instead of failing silently."""
        try:
            fn()
        except OSError:
            self.change_failed(what)
            self.refresh_all()
            return False
        self.refresh_all()
        return True

    def change_failed(self, what: str) -> None:
        QMessageBox.warning(self, "Not changed",
                            f"Couldn't change {what}. Another program may have it open for a moment, such as "
                            f"antivirus or a sync tool like OneDrive. Nothing else was changed. Try again in a "
                            f"moment.")

    def refresh_updates(self) -> None:
        """Today's new-version banner and Settings › About, after a check or a choice."""
        if not hasattr(self, "pages"):
            return
        self.pages["today"].refresh_update_banner()
        self.pages["settings"].refresh_about()

    def refresh_schedule(self) -> None:
        """The sidebar's next-playlist line, the tray's tooltip and menu, and Settings' schedule status."""
        bg = self.background
        prefs = self.ctx.prefs
        if bg is None:
            nxt = "Only when you press Run" if not prefs.schedule_days else ""
        else:
            nxt = bg.texts()["next"]
        text = "Making a playlist now…" if self.running and self._run_scheduled else \
            (f"Next playlist: {nxt}" if nxt else "")
        self.next_label.setText(text)
        self.next_label.setVisible(bool(text))
        settings = self.pages.get("settings") if hasattr(self, "pages") else None
        if settings is not None and hasattr(settings, "refresh_schedule"):
            settings.refresh_schedule()
        if self.tray is not None and bg is not None:
            self.tray.update(line=bg.tray_line(self.running, getattr(self, "_tray_progress", "")),
                             schedule_on=bool(prefs.schedule_days), paused=prefs.schedule_paused,
                             running=self.running, badge=bg.badge or bg.state.needs_sign_in)

    def refresh_status(self) -> None:
        self.refresh_schedule()
        if self.ctx.signed_in():
            self.signed_label.setText("✓ Signed in to Spotify")
            self.signed_label.setObjectName("ok")
        else:
            self.signed_label.setText("Not signed in to Spotify")
            self.signed_label.setObjectName("muted")
        self.signed_label.style().unpolish(self.signed_label)
        self.signed_label.style().polish(self.signed_label)

    def save_prefs(self) -> None:
        self.ctx.prefs.window = (self.width(), self.height())
        try:
            self.ctx.paths.home.mkdir(parents=True, exist_ok=True)
            self.ctx.prefs.save(self.ctx.paths.app_prefs)
        except OSError as e:
            QMessageBox.warning(self, "Not saved", f"Couldn't save your preferences ({e.strerror or e}).")

    # ---- runs ----------------------------------------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self.worker is not None

    def start_run(self, dry_run: bool, scheduled: bool = False) -> None:
        if self.running:
            if not scheduled:
                self.go("running")
            return
        problem = setup_problem(self.ctx.settings)
        if problem:
            if scheduled:
                return
            self.open_window()
            if QMessageBox.question(self, "Music Scout", f"{problem}\n\nOpen Settings now?") == QMessageBox.StandardButton.Yes:
                self.go("settings")
            return
        from dataclasses import replace
        ask = self.pages["today"].test_playlist
        if ask is not None and not dry_run and not scheduled:   # Test mode: a real playlist only when ticked, once
            dry_run = not ask.isChecked()
            ask.setChecked(False)
        if self.background is not None:
            self.background.pause_genres()
        opts = replace(self.ctx.prefs.run, dry_run=dry_run)
        self._run_dry = dry_run
        self._run_scheduled = scheduled
        self._tray_progress = ""
        w = Worker(lambda **kw: run_job(self.ctx, opts, interactive=not scheduled, **kw))
        page: RunPage = self.pages["running"]
        page.start(dry_run)
        w.log.connect(page.on_log)
        w.progress.connect(page.on_progress)
        w.progress.connect(self._on_run_progress)
        w.done.connect(self._run_done)
        self.worker = w
        if not scheduled:   # a scheduled run works in the background; the Running page is there if you look
            self.go("running")
        self.refresh_all()
        w.start()
        self.refresh_schedule()

    def start_scheduled_run(self) -> bool:
        """The schedule says a playlist is due. Test mode makes the report only. True if a run started."""
        if self.running:
            return False
        self.start_run(dry_run=self.ctx.test, scheduled=True)
        return self.running

    def _on_run_progress(self, stage: str, done: int, total: int) -> None:
        self._tray_progress = f"{round(100 * done / total)}%" if total else ""
        if self.tray is not None and self.background is not None:
            self.tray.update(line=self.background.tray_line(True, self._tray_progress),
                             schedule_on=bool(self.ctx.prefs.schedule_days), paused=self.ctx.prefs.schedule_paused,
                             running=True, badge=self.background.badge)

    def stop_run(self) -> None:
        if self.worker:
            self.worker.stop()
            self.pages["running"].stopping()

    def _run_done(self, outcome) -> None:
        w, self.worker = self.worker, None
        if w is not None:
            w.thread.wait(5000)
        if not isinstance(outcome, RunOutcome):
            outcome = RunOutcome(code=2, kind="error", message=f"Something went wrong ({type(outcome).__name__}).")
        scheduled, self._run_scheduled = self._run_scheduled, False
        if scheduled and self.background is not None:
            self.background.run_finished(outcome)
        self.refresh_status()
        self.pages["reports"].refresh()
        if not scheduled or self.stack.currentWidget() is self.pages["running"]:
            self.go("today")
        self.statusBar().showMessage(outcome.message, 15000)
        if (outcome.code and not outcome.cancelled and not scheduled   # a scheduled run says so in a notification
                and not getattr(self, "_no_questions", False)):
            box = QMessageBox(self)
            box.setWindowTitle("Music Scout")
            box.setText(outcome.message)
            box.setDetailedText(self.pages["running"].log.toPlainText()[-6000:])
            box.exec()
        if getattr(self, "_quit_after_run", False):
            self.close()

    def open_setup(self) -> None:
        """Settings › Run setup again: the setup wizard over this window; when it closes, everything refreshes."""
        if self.running:
            QMessageBox.information(self, "Music Scout", "Wait for the run to finish, then run setup again.")
            return
        if getattr(self, "_wizard", None) is not None:
            self._wizard.raise_()
            self._wizard.activateWindow()
            return
        from .wizard import SetupWizard
        self._wizard = SetupWizard(self.ctx, on_close=self._setup_closed)
        self._wizard.show()

    def _setup_closed(self, _finished: bool) -> None:
        self._wizard = None
        self.preview_appearance(self.appearance, now=True)   # the wizard styled the app with the saved look
        self.refresh_status()
        self.refresh_all()

    def sign_in_again(self) -> None:
        if self.running:
            return
        problem = setup_problem(self.ctx.settings)
        if problem:
            QMessageBox.warning(self, "Music Scout", problem)
            return
        box = QMessageBox(self)
        box.setWindowTitle("Signing in")
        box.setText("Your browser is opening to sign in to Spotify. Come back here when you've agreed.")
        box.setStandardButtons(QMessageBox.StandardButton.Cancel)
        w = Worker(lambda log, progress, should_stop: sign_in_job(self.ctx, log=log, should_stop=should_stop))
        self._sign_worker, self._sign_box = w, box
        # Bound methods of this window, so they run on the window's thread (a plain function connected to a
        # worker's signal would run on the worker's thread).
        w.done.connect(self._sign_in_done)
        box.rejected.connect(self._cancel_sign_in)
        w.start()
        box.open()

    def _cancel_sign_in(self) -> None:
        if self._sign_worker is not None:
            self._sign_worker.stop()

    def _sign_in_done(self, err) -> None:
        w, box = self._sign_worker, self._sign_box
        self._sign_worker = self._sign_box = None
        if box is not None:
            box.rejected.disconnect(self._cancel_sign_in)
            box.done(0)
        if w is not None:
            w.thread.wait(3000)
        self.refresh_status()
        self.pages["settings"].refresh()
        if isinstance(err, Exception):
            err = str(err)
        if err and w is not None and w.stopping:
            self.statusBar().showMessage("Sign-in canceled.", 8000)   # you pressed Cancel: no warning needed
        elif err:
            QMessageBox.warning(self, "Not signed in", err)
        else:
            self.statusBar().showMessage("Signed in to Spotify.", 8000)

    # ---- the tray ---------------------------------------------------------------------------------------------
    def open_window(self) -> None:
        """From the tray, a notification or a second start: show the window and bring it to the front."""
        if self.background is not None and self.background.badge:
            self.background.badge = False
            self.refresh_schedule()
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    def open_today(self) -> None:
        self.open_window()
        if not self.running:
            self.go("today")

    def open_settings(self) -> None:
        self.open_window()
        if not self.running:
            self.go("settings")

    def run_from_tray(self) -> None:
        self.start_run(dry_run=False)

    def preview_from_tray(self) -> None:
        self.start_run(dry_run=True)

    def toggle_pause(self) -> None:
        prefs = self.ctx.prefs
        prefs.schedule_paused = not prefs.schedule_paused
        try:
            prefs.save(self.ctx.paths.app_prefs)
        except OSError:
            pass
        self.refresh_schedule()
        self.statusBar().showMessage("Schedule paused." if prefs.schedule_paused else "Schedule resumed.", 8000)

    def quit_app(self) -> None:
        """Quit for real (the tray menu's Quit): no scheduled runs until Music Scout starts again."""
        self._quitting = True
        self.close()

    def quit_now(self) -> None:
        """The installer is updating or removing Music Scout: quit without asking anything. A run in progress
        stops after the artist it's on, as Stop does, so nothing half-written is left behind."""
        self._quitting = True
        self._no_questions = True
        for box in self.findChildren(QMessageBox):
            box.reject()
        self.close()

    def _ask_close(self) -> str | None:
        """Closing the window the first time: keep running in the tray, or quit? None: you pressed Cancel."""
        from PySide6.QtWidgets import QCheckBox
        box = QMessageBox(self)
        box.setWindowTitle("Music Scout")
        box.setTextFormat(Qt.TextFormat.RichText)
        box.setText("<b style='font-size: 115%'>Keep Music Scout running?</b>")
        nxt = self.background.texts()["next"] if self.background is not None else ""
        text = mac.words("Music Scout can keep running in the tray, next to the clock, so it can make your playlists "
                         "on schedule. If you quit, scheduled playlists wait until you open it again.")
        box.setInformativeText(text + (f"<br><br>Next playlist: {nxt}" if nxt else ""))
        keep = QPushButton(mac.words("Keep running in the tray"))
        keep.setObjectName("primary")   # named before it's shown, so the style picks it up
        box.addButton(keep, QMessageBox.ButtonRole.AcceptRole)
        leave = box.addButton("Quit Music Scout", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(keep)
        remember = QCheckBox("Don't ask again (you can change this in Settings › Schedule)")
        remember.setChecked(True)
        box.setCheckBox(remember)
        box.exec()
        clicked = box.clickedButton()
        choice = "tray" if clicked is keep else "quit" if clicked is leave else None
        if choice and remember.isChecked():
            self.ctx.prefs.close_action = choice
        return choice

    def _hide_to_tray(self) -> None:
        self.ctx.prefs.window = (self.width(), self.height())
        if not self.ctx.prefs.tray_tip_shown:
            self.ctx.prefs.tray_tip_shown = True
            when = in_sentence(self.background.texts()["next"]) if self.background is not None else ""
            self.tray.notify("Music Scout is still running",
                             (f"It'll make your next playlist {when}. " if when else "")
                             + mac.words("To close it completely, right-click its icon in the tray and choose Quit "
                                         "Music Scout."))
        try:
            self.ctx.prefs.save(self.ctx.paths.app_prefs)
        except OSError:
            pass
        self.hide()

    # ---- closing ----------------------------------------------------------------------------------------------
    def closeEvent(self, event) -> None:
        if self.tray is not None and not self._quitting and not getattr(self, "_restarting", False):
            choice = self.ctx.prefs.close_action
            if choice == "ask":
                choice = self._ask_close()
            if choice is None:
                event.ignore()
                return
            if choice == "tray":
                event.ignore()
                self._hide_to_tray()
                return
            self._quitting = True
        sw = getattr(self, "_sign_worker", None)
        if sw is not None:              # a sign-in waiting for the browser: end it before the window goes
            sw.stop()
            sw.thread.wait(3000)
        if self.running:
            if not getattr(self, "_no_questions", False) and QMessageBox.question(
                    self, "Music Scout", "A run is still going. Stop it and close Music Scout?\n\n"
                    "It stops after the current artist; nothing half-written is left behind.") \
                    != QMessageBox.StandardButton.Yes:
                self._quitting = False
                event.ignore()
                return
            self._quit_after_run = True
            self.stop_run()
            self.hide()
            event.ignore()
            return
        if not getattr(self, "_restarting", False):   # after Reset test there's no folder to save into
            self.ctx.prefs.window = (self.width(), self.height())
            try:
                self.ctx.prefs.save(self.ctx.paths.app_prefs)
            except OSError:
                pass
        if self.background is not None:
            if self.background.genre_worker is not None and self._quitting:
                self.hide()             # it may take a few seconds to finish the artist it's on
            self.background.stop()
        self.updater.stop()
        if self.tray is not None:
            self.tray.hide()
            app = QApplication.instance()
            if app is not None and self._quitting and self.ends_app:
                QTimer.singleShot(0, app.quit)   # with a tray, closing the last window doesn't end the app by itself
        event.accept()

    # ---- removing it from a Mac -----------------------------------------------------------------------------
    def remove_from_mac(self) -> None:
        """Settings › Remove Music Scout: what the Windows uninstaller does, for an app that was simply dragged into
        Applications. The sign-ins and start at login go, the data only if you say so, then the app itself."""
        from ..uninstall import cleanup
        app_path = mac.bundle()
        if app_path is None or self.ctx.test or self._test_busy():
            return
        delete_data = self._ask_remove()
        if delete_data is None:
            return
        if self.background is not None:
            self.background.stop()   # nothing may write to the folder while it's being removed
        self.updater.stop()
        problems = cleanup(delete_data)
        text = "Music Scout's sign-ins and start at login were removed."
        if delete_data and not any(p.startswith("couldn't delete") for p in problems):
            text += " Your data was deleted."
        elif delete_data:
            text += f"\n\nSome of your data couldn't be deleted. It's in {self.ctx.paths.home}."
        else:
            text += f"\n\nYour data is still in {self.ctx.paths.home}."
        text += ("\n\nMusic Scout is now in the Trash." if mac.trash(app_path)
                 else f"\n\nTo finish, drag Music Scout to the Trash. It's in {app_path.parent}.")
        QMessageBox.information(self, "Remove Music Scout", text)
        self._restarting = self._quitting = True   # save nothing on the way out: the folder may be gone
        self.close()

    def _ask_remove(self) -> bool | None:
        """True: delete my data too. False: keep it. None: Cancel."""
        box = QMessageBox(self)
        box.setWindowTitle("Remove Music Scout")
        box.setText("Remove Music Scout from this Mac?")
        box.setInformativeText(
            "This removes the app, its place in your startup apps, its saved Spotify sign-in and your Discogs token "
            "(if you added one).\n\nYou can keep your data: your listening history, what Music Scout has learned about "
            "your taste, your reports and your settings. Your playlists on Spotify stay either way.")
        keep = box.addButton("Remove, keep my data", QMessageBox.ButtonRole.AcceptRole)
        everything = box.addButton("Remove everything", QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        return {keep: False, everything: True}.get(box.clickedButton())

    # ---- Test mode -----------------------------------------------------------------------------------------
    def _test_busy(self) -> bool:
        if self.running or self._sign_worker is not None:
            QMessageBox.information(self, "Music Scout", "Wait for the run or sign-in to finish first.")
            return True
        if getattr(self, "_wizard", None) is not None:
            QMessageBox.information(self, "Music Scout", "Close the setup wizard first.")
            return True
        return False

    def reset_test(self) -> None:
        """Settings › Reset test: forget everything Test mode saved, then start Test mode again from setup."""
        if not self.ctx.test or self._test_busy():
            return
        if QMessageBox.question(
                self, "Reset test",
                "Delete everything Test mode has saved (its settings, history, learning log, reports, Spotify sign-in "
                "and Discogs token) and start Test mode again from the setup wizard?\n\n"
                "Your real (Live) Music Scout isn't touched. [TEST] playlists already in Spotify stay there; you can "
                "delete them in Spotify.") != QMessageBox.StandardButton.Yes:
            return
        ids = {self.ctx.saved_settings.spotify_client_id, self.ctx.settings.spotify_client_id}
        try:
            left = testmode.reset(self.ctx.paths, self.ctx.vault, ids)
        except (testmode.TestModeError, OSError) as e:
            QMessageBox.warning(self, "Reset test", str(e))
            return
        if left:
            QMessageBox.warning(self, "Reset test", "Some files couldn't be deleted, probably because another program "
                                f"has them open:\n{chr(10).join(left[:5])}\n\nTest mode will start again anyway.")
        self.restart_test()

    def copy_live_into_test(self) -> None:
        """Settings › Copy my Live data into Test: Test gets a copy of Live's history, reports and settings."""
        if not self.ctx.test or self._test_busy():
            return
        if self.ctx.live_home is None:
            QMessageBox.warning(self, "Copy Live data", "Couldn't tell where your Live data is.")
            return
        if QMessageBox.question(
                self, "Copy Live data",
                f"Replace Test mode's history, learning log, reports and settings with a copy of your Live ones "
                f"(from {self.ctx.live_home})?\n\nLive is only read, never changed. Your Spotify sign-in isn't "
                "copied, so you'll sign in once in Test mode. Music Scout (Test) restarts afterwards.") \
                != QMessageBox.StandardButton.Yes:
            return
        try:
            testmode.copy_live(self.ctx.live_home, self.ctx.paths)
        except (testmode.TestModeError, OSError) as e:
            QMessageBox.warning(self, "Copy Live data", f"Couldn't finish copying: {e}")
            return
        self.restart_test()

    def restart_test(self, launch=None) -> None:
        """Start a new Music Scout (Test) and close this one, without saving anything on the way out."""
        from PySide6.QtCore import QProcess
        from .job import project_root
        cmd = testmode.relaunch_command()
        (launch or QProcess.startDetached)(cmd[0], cmd[1:], str(project_root()))
        self._restarting = True
        self.close()
        QApplication.quit()


__all__ = ["MainWindow"]
