"""Phase 2: the app window, without a screen (QT_QPA_PLATFORM=offscreen). Skipped if PySide6 isn't installed."""
import datetime as dt
import json
import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets", reason="the app window needs PySide6")

from music_scout import appdata  # noqa: E402
from music_scout.report import write_report  # noqa: E402
from music_scout.runner import report_path  # noqa: E402
from music_scout.vault import MemoryVault  # noqa: E402

from test_app import CID, ctx_for, home  # noqa: E402




@pytest.fixture(autouse=True)
def no_modal_dialogs(monkeypatch):
    """A message box waits for a click nobody makes here: record it instead, so a test can't hang."""
    from PySide6.QtWidgets import QMessageBox
    shown = []
    for name in ("warning", "information", "critical"):
        monkeypatch.setattr(QMessageBox, name, staticmethod(lambda *a, n=name, **k: shown.append((n, a[1:3])) or 0))
    monkeypatch.setattr(QMessageBox, "exec", lambda self: shown.append(("exec", self.text())) or 0)
    return shown


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(tmp_path, qapp):
    from music_scout.app.window import MainWindow
    from test_scout import _picks
    paths = home(tmp_path, "h")
    write_report(_picks(n=3), report_path(paths.reports, dt.date.today(), False), dt.date.today(),
                 "https://open.spotify.com/playlist/p1")
    w = MainWindow(ctx_for(paths))
    w.show()
    yield w
    if w.worker:
        w.worker.stop()
        w.worker.thread.wait(5000)
    w.worker = None
    w._restyle_timer.stop()
    w.close()
    w.deleteLater()
    from PySide6.QtCore import QCoreApplication, QEvent
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)   # really gone, or later tests slow down
    qapp.processEvents()


def _pump(qapp, seconds=0.0):
    end = time.monotonic() + seconds
    while True:
        qapp.processEvents()
        if time.monotonic() >= end:
            break
        time.sleep(0.01)


def test_every_page_opens(window, qapp):
    for key in ["today", "playlists", "insights", "maps", "reports", "likes", "appearance", "settings"]:
        window.go(key)
        _pump(qapp)
        assert window.stack.currentWidget() is window.pages[key]
    assert window.pages["today"].table.rowCount() == 3
    assert window.pages["reports"].list.count() == 1


def test_verdict_buttons_write_feedback_txt(window, qapp):
    page = window.pages["today"]
    name = page._picks[0].name
    cell = page.table.cellWidget(0, 4)
    from PySide6.QtWidgets import QPushButton
    like = [b for b in cell.findChildren(QPushButton) if b.text() == "✓"][0]
    like.click()
    _pump(qapp)
    plus, _ = appdata.Opinions(window.ctx.paths.data).read()
    assert name in plus.values()
    liked = [b for b in page.table.cellWidget(0, 4).findChildren(QPushButton) if "Liked" in b.text()]
    assert liked


def test_appearance_applies_live_and_saves_only_on_save(window, qapp):
    from music_scout.app.prefs import AppPrefs
    from music_scout.app.theme import PRESETS
    page = window.pages["appearance"]
    window.go("appearance")
    page._set(colours=PRESETS["Midnight"], side="icons")
    _pump(qapp, 0.3)                     # quick changes are applied together a moment later
    assert PRESETS["Midnight"].bg in qapp.styleSheet()
    assert window.sidebar.width() == 64
    assert not window.ctx.paths.app_prefs.exists() or \
        AppPrefs.load(window.ctx.paths.app_prefs).appearance.colours != PRESETS["Midnight"]
    page.save()
    assert AppPrefs.load(window.ctx.paths.app_prefs).appearance.colours == PRESETS["Midnight"]
    page._set(colours=PRESETS["Light"])
    page.undo()
    assert window.appearance.colours == PRESETS["Midnight"]


def test_window_never_freezes_during_a_run_and_stop_works(window, qapp, monkeypatch):
    import music_scout.app.window as win_mod
    from music_scout.runner import RunOutcome

    def slow_job(ctx, opts, *, log, progress=None, should_stop=None, **_):
        progress("library", 0, 0)
        for i in range(300):            # up to 3 s of "work" on the background thread
            if should_stop():
                return RunOutcome(cancelled=True, message="Stopped.")
            time.sleep(0.01)
            if i % 20 == 0:
                log(f"  + Artist {i} (verified, score 5)")
        return RunOutcome(message="done")
    monkeypatch.setattr(win_mod, "run_job", slow_job)
    from PySide6.QtCore import QTimer
    ticks = []
    timer = QTimer()
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start(20)
    window.start_run(dry_run=True)
    assert window.running and window.stack.currentWidget() is window.pages["running"]
    _pump(qapp, 0.6)
    assert len(ticks) >= 8             # the window kept handling events (30 at best; a frozen window: 0 or 1)
    assert "Artist 0" in window.pages["running"].picked.text()
    window.stop_run()
    deadline = time.monotonic() + 5
    while window.running and time.monotonic() < deadline:
        _pump(qapp, 0.05)
    timer.stop()
    assert not window.running and window.stack.currentWidget() is window.pages["today"]
    assert window.statusBar().currentMessage() == "Stopped."


def test_run_without_client_id_offers_settings(tmp_path, qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from music_scout.app.job import AppContext
    from music_scout.app.window import MainWindow
    ctx = AppContext.load(home(tmp_path, "h"), environ={})
    ctx.vault = MemoryVault()
    w = MainWindow(ctx)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    w.start_run(dry_run=False)
    assert not w.running and w.stack.currentWidget() is w.pages["settings"]
    w.close()
    w.deleteLater()


def test_settings_columns_are_about_as_long(window, qapp):
    from PySide6.QtWidgets import QFrame
    page = window.pages["settings"]
    window.resize(2400, 900)            # side by side whatever the fonts
    window.show()
    window.go("settings")
    _pump(qapp)
    ends = {}
    for f in page.widget().findChildren(QFrame, "panel"):
        if f.isVisible() and f.parentWidget() is page.widget():
            ends[f.x()] = max(ends.get(f.x(), 0), f.y() + f.height())
    assert len(ends) == 2 and max(ends.values()) - min(ends.values()) < 0.2 * max(ends.values()), ends


def test_settings_page_saves_run_options(window, qapp):
    from music_scout.app.prefs import AppPrefs
    page = window.pages["settings"]
    window.go("settings")
    page.client_id.setText(CID)
    page.n_artists.setValue(25)
    page.balance.setValue(80)
    assert page.cut_mode.currentIndex() == 0 and page.cut_value.value() == 500_000 and page.cut_value.isEnabled()
    page.cut_value.setValue(80_000)
    page._save()
    assert AppPrefs.load(window.ctx.paths.app_prefs).run.max_listeners == 80_000
    page.cut_mode.setCurrentIndex(1)
    assert not page.cut_value.isEnabled()
    page._save()
    p = AppPrefs.load(window.ctx.paths.app_prefs)
    assert p.run.artists == 25 and p.run.balance == 80 and p.run.max_listeners == 0
    assert (p.run.returning, p.run.returning_tracks) == (5, 2) and page.total.text() == "60 songs"
    page.n_back.setValue(3)
    page._save()
    assert AppPrefs.load(window.ctx.paths.app_prefs).run.returning == 3
    page.back_on.setChecked(False)
    assert page.total.text() == "50 songs" and not page.n_back.isEnabled()
    page._save()
    p = AppPrefs.load(window.ctx.paths.app_prefs)
    assert p.run.returning == 0 and p.run.artists == 25 and not page.back_on.isChecked()       # stays off
    assert json.loads(window.ctx.paths.settings.read_text())["spotify_client_id"] == CID


def test_sign_in_again_finishes_on_the_window_thread_and_cancel_stops_it(window, qapp, monkeypatch):
    import threading
    import music_scout.app.window as win_mod
    seen = {}

    def waits(ctx, log=None, should_stop=None, **_):
        t = time.monotonic()
        while not should_stop() and time.monotonic() - t < 10:
            time.sleep(0.02)
        return "stopped" if should_stop() else None
    monkeypatch.setattr(win_mod, "sign_in_job", waits)
    real_refresh = window.refresh_status

    def refresh():          # called from _sign_in_done: note which thread it runs on
        seen["main"] = threading.current_thread() is threading.main_thread()
        real_refresh()
    monkeypatch.setattr(window, "refresh_status", refresh)
    window.sign_in_again()
    _pump(qapp, 0.1)
    t0 = time.monotonic()
    window._sign_box.reject()                      # the Cancel button
    while window._sign_worker is not None and time.monotonic() - t0 < 5:
        _pump(qapp, 0.02)
    assert window._sign_worker is None and time.monotonic() - t0 < 2
    assert seen.get("main") is True and window.statusBar().currentMessage() == "Sign-in canceled."


# ---- fixes from the phase 2 test report -------------------------------------------------------------------

def test_pages_fit_a_small_window_at_large_text(window, qapp):            # U1
    from music_scout.app.theme import Appearance, PRESETS
    window.preview_appearance(Appearance(colours=PRESETS["Light"], size=150, side="icons"), now=True)
    window.resize(900, 600)
    for key in ["today", "playlists", "insights", "maps", "reports", "likes", "appearance", "settings"]:
        window.go(key)
        _pump(qapp)
        page = window.pages[key]
        assert page.widget().minimumSizeHint().width() <= page.viewport().width(), key

    window.go("today")
    _pump(qapp)
    from PySide6.QtWidgets import QBoxLayout
    today = window.pages["today"]
    assert all(lay.direction() == QBoxLayout.Direction.TopToBottom
               for lay, *_ in today._reflows if lay not in (today.actions, today.which.layout()))   # the buttons stack only if needed
    window.preview_appearance(Appearance(), now=True)
    window.resize(1600, 1000)
    _pump(qapp)
    window.pages["today"].apply_reflow()
    assert window.pages["today"].head.direction() == QBoxLayout.Direction.LeftToRight


def test_keyboard_focus_is_visible_and_readable(window, qapp):             # A1
    from PySide6.QtCore import Qt
    from music_scout.app.theme import PRESETS, Appearance, contrast, focus_colour, palette
    window.go("settings")
    b = window.pages["settings"].sign_in_btn
    before = b.grab().toImage()
    b.setFocus(Qt.FocusReason.TabFocusReason)
    _pump(qapp)
    after = b.grab().toImage()
    changed = sum(before.pixel(x, y) != after.pixel(x, y) for x in range(before.width()) for y in range(before.height()))
    assert changed > 100
    for c in PRESETS.values():
        for hc in (False, True):
            p = palette(Appearance(colours=c, high_contrast=hc))
            assert min(contrast(focus_colour(p), x) for x in (p.bg, p.surface, p.panel2)) >= 3


def test_long_artist_lists_show_a_page_and_search_finds_the_rest(qapp):    # P1
    from music_scout.app.pages import MAX_LIST_ROWS, ArtistList
    al = ArtistList("Liked", "", "Not for me", lambda names: None, searchable=True)
    al.set_items([(f"Artist {i}", "") for i in range(5000)])
    assert al.list.count() == MAX_LIST_ROWS + 1 and "more: search" in al.list.item(MAX_LIST_ROWS).text()
    al.search.setText("Artist 4999")
    assert al.list.count() == 1 and al.list.item(0).text() == "Artist 4999"


def test_report_links_open_only_https(monkeypatch, qapp):                 # S1
    from PySide6.QtGui import QDesktopServices
    from music_scout.app import qtbits
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", staticmethod(lambda u: opened.append(u.toString()) or True))
    for url in ["file:///C:/Windows/System32/calc.exe", "http://x.com", "javascript:alert(1)", "spotify:track:1",
                "https://", "https://open.spotify.com/artist/x"]:
        qtbits.open_link(url)
    assert opened == ["https://open.spotify.com/artist/x"]


def test_a_locked_file_is_reported_not_ignored(window, qapp, monkeypatch, no_modal_dialogs):   # C1
    from music_scout import appdata as ad

    def locked(*a, **k):
        raise PermissionError(13, "The process cannot access the file")
    window.go("today")
    page = window.pages["today"]
    from PySide6.QtWidgets import QPushButton
    monkeypatch.setattr(ad.Opinions, "set", locked)
    [b for b in page.table.cellWidget(0, 4).findChildren(QPushButton) if b.text() == "✓"][0].click()
    assert any(kind == "warning" and "Couldn't change feedback.txt" in str(args) for kind, args in no_modal_dialogs)
    window.go("likes")
    monkeypatch.setattr(ad.NeverList, "add", locked)
    window.pages["likes"].new_name.setText("Radiohead")
    window.pages["likes"]._add_never()
    assert window.pages["likes"].new_name.text() == "Radiohead"      # kept, so you can try again
    assert sum("known_artists.txt" in str(a) for _, a in no_modal_dialogs) == 1


def test_a_long_folder_path_never_widens_a_page(tmp_path, qapp):          # U1, found on Windows
    from music_scout.app.theme import Appearance, PRESETS
    from music_scout.app.window import MainWindow
    # One long folder name with nothing to break on, kept well under Windows' 260-character path limit.
    deep = tmp_path / "Users_sergi_AppData_Roaming_OneDrive_Documents_no_spaces_at_all_here"
    w = MainWindow(ctx_for(home(deep, "h")))
    w.show()
    w.preview_appearance(Appearance(colours=PRESETS["Light"], size=150), now=True)
    w.resize(900, 600)
    for key in ["today", "reports", "settings"]:
        w.go(key)
        _pump(qapp)
        page = w.pages[key]
        assert page.widget().minimumSizeHint().width() <= page.viewport().width(), key
    w._restyle_timer.stop()
    w.close()
    w.deleteLater()


def test_a_shortened_line_never_asks_for_its_full_width(qapp):            # U1, found on Windows
    from music_scout.app.qtbits import Elided
    e = Elided("Your data: C:\\Users\\sergi\\AppData\\Local\\Temp\\" + "x" * 300)
    e.resize(200, 20)
    assert e.minimumSizeHint().width() <= 40 and e.sizeHint().width() <= 400
    assert e.text().endswith("…") and e.toolTip().endswith("x" * 300)


# ---- found running the real window on Windows (Dec 13) ----------------------------------------------------

def test_the_app_draws_with_fusion_on_every_system(window, qapp):
    """Windows 11's own style painted accent bars on table cells, bar-shaped spin-box arrows and a dark strip
    behind the tab bar under our stylesheet."""
    assert qapp.property("ms_fusion")
    assert window.pages["appearance"].tabs.tabBar().drawBase() is False


def test_spin_and_dropdown_arrows_are_images_not_bars(window, qapp):
    from pathlib import Path
    css = qapp.styleSheet()
    assert "border-bottom: 5px solid" not in css and "border-top: 5px solid" not in css
    for rule in ("QSpinBox::up-arrow", "QSpinBox::down-arrow", "QComboBox::down-arrow"):
        start = css.index(rule)
        url = css[start:css.index("}", start)].split('url("')[1].split('")')[0]
        svg = Path(url).read_text(encoding="utf-8")
        assert svg.startswith("<svg") and "polyline" in svg and window.palette.text2 in svg


def test_side_menu_ring_shows_only_for_keyboard_focus(window, qapp):
    from PySide6.QtCore import Qt
    nav = window.nav
    nav["today"].setFocus(Qt.FocusReason.OtherFocusReason)      # where focus lands when the window opens
    qapp.processEvents()
    assert not nav["today"].property("kbfocus")
    nav["playlists"].click()                                     # a mouse click elsewhere: only one looks chosen
    qapp.processEvents()
    assert not any(b.property("kbfocus") for b in nav.values())
    assert [k for k, b in nav.items() if b.isChecked()] == ["playlists"]
    nav["reports"].setFocus(Qt.FocusReason.TabFocusReason)       # Tab: the ring shows
    qapp.processEvents()
    assert nav["reports"].property("kbfocus")
    nav["likes"].click()                                         # then a mouse click: the ring goes
    qapp.processEvents()
    assert not any(b.property("kbfocus") for b in nav.values())
    assert [k for k, b in nav.items() if b.isChecked()] == ["likes"]


def test_fonts_that_cant_scale_are_not_offered(window, qapp):
    from PySide6.QtGui import QFontDatabase
    from music_scout.app.qtbits import font_ok, font_problem
    for name in ("Roman", "Modern", "Script", "@MS Gothic"):
        assert font_problem(name), name
    page = window.pages["appearance"]
    window.go("appearance")
    for key, box in page.fonts.items():
        offered = [box.itemText(i) for i in range(box.count())]
        installed = [f for f in offered if f in QFontDatabase.families()]
        assert all(font_ok(f, key == "mono_font") for f in installed), key
        assert not {"Roman", "Modern", "Script"} & set(offered)
    for f in QFontDatabase.families():   # symbol, bitmap and oversized fonts installed here are left out
        if font_problem(f):
            assert page.fonts["font"].findText(f) < 0, f


def test_a_saved_font_that_cant_scale_is_swapped_for_the_default(window, qapp):
    from dataclasses import replace
    from PySide6.QtGui import QFontDatabase
    from music_scout.app.qtbits import font_problem
    from music_scout.app.theme import Appearance
    bad = next((f for f in QFontDatabase.families() if font_problem(f)), None)
    if bad is None:
        pytest.skip("no unsuitable font installed here to try")
    window.preview_appearance(replace(Appearance(), font=bad, heading_font=bad), now=True)
    assert window.appearance.font == Appearance().font and window.appearance.heading_font == Appearance().font
    window.preview_appearance(replace(Appearance(), font="A Font From Another Computer"), now=True)
    assert window.appearance.font == "A Font From Another Computer"   # not installed: kept, drawn with a similar one


BRITISH = ("colour", "favourite", "cancelled", "grey", "catalogue", "centre", "recognis", "neighbour")


def test_no_visible_text_uses_british_spelling(window, qapp):
    from PySide6.QtWidgets import QAbstractButton, QComboBox, QLabel, QTabWidget, QWidget
    seen = []
    for key in window.pages:
        if key != "running":
            window.go(key)
    for w in window.findChildren(QWidget):
        texts = [w.toolTip(), w.accessibleName()]
        if isinstance(w, (QLabel, QAbstractButton)):
            texts.append(w.text())
        if isinstance(w, QTabWidget):
            texts += [w.tabText(i) for i in range(w.count())]
        if isinstance(w, QComboBox):
            texts += [w.itemText(i) for i in range(w.count())]
        seen += [t for t in texts if any(b in t.lower() for b in BRITISH)]
    assert not seen, seen
    assert window.pages["appearance"].tabs.tabText(0) == "Colors"


def test_buttons_swatch_shows_the_system_accent_when_it_is_used(window, qapp):
    from dataclasses import replace
    from music_scout.app.theme import PRESETS, Appearance
    window._system_accent = "#3A96DD"
    page = window.pages["appearance"]
    window.go("appearance")
    page._set(colours=PRESETS["Plum"], windows_accent=True)
    sw = page.main_sw["accent"]
    assert sw._colour == "#3A96DD" and not sw.isEnabled() and "system accent" in sw.toolTip()
    page._set(windows_accent=False)
    assert sw._colour == PRESETS["Plum"].accent and sw.isEnabled()
    page._set(high_contrast=True)
    assert not sw.isEnabled() and sw._colour == window.palette.accent
    window.preview_appearance(Appearance(), now=True)


def test_an_empty_list_shows_a_note_not_a_fake_artist_row(window, qapp):
    window.go("likes")
    never = window.pages["likes"].never
    never.set_items([])
    assert never.list.isHidden() and not never.empty.isHidden() and never.list.count() == 0
    assert "Add one above" in never.empty.text()
    liked = window.pages["likes"].liked
    liked.set_items([("Trashiii", "liked a track")])
    assert not liked.list.isHidden() and liked.empty.isHidden() and liked.list.count() == 1
    liked.search.setText("zzz")
    assert liked.list.isHidden() and "zzz" in liked.empty.text()


def test_env_note_reads_correctly():
    from music_scout.app.pages import and_list, env_note
    assert and_list(["a"]) == "a" and and_list(["a", "b"]) == "a and b" and and_list(["a", "b", "c"]) == "a, b and c"
    assert env_note([]) == ""
    assert env_note(["Client ID"]) == ("Your .env file sets the Client ID, which wins over what's saved here. "
                                       "Delete that line from .env to use this.")
    assert env_note(["Client ID", "redirect address"]) == (
        "Your .env file sets the Client ID and redirect address, which win over what's saved here. "
        "Delete those lines from .env to use these.")


def test_a_ticked_box_shows_a_tick_not_just_a_fill(window, qapp):
    """Ticked and empty boxes differed only by fill: hard to tell apart in greyscale or with colour blindness."""
    from pathlib import Path
    from music_scout.app.theme import contrast
    css = qapp.styleSheet()
    start = css.index("QCheckBox::indicator:checked { image")
    url = css[start:css.index("}", start)].split('url("')[1].split('")')[0]
    svg = Path(url).read_text(encoding="utf-8")
    assert "polyline" in svg and window.palette.button_text in svg
    p = window.palette
    assert contrast(p.muted, p.surface) >= 3.0           # an empty box's outline stands out from its panel
    assert f"border: 2px solid {p.muted}" in css


# ---- the Colors tab: colors grouped by where they show, beside a live preview ----------------------------

def _colors(window, qapp):
    window.go("appearance")
    page = window.pages["appearance"]
    page.tabs.setCurrentIndex(0)
    _pump(qapp, 0.05)
    page.colours.preview.grab()          # draws it, so it knows where each color is
    return page, page.colours


def test_every_color_has_a_row_that_says_where_it_shows(window, qapp):
    from music_scout.app.colours_tab import GROUPS
    from music_scout.app.theme import ADVANCED
    page, tab = _colors(window, qapp)
    keys = [k for _, rows in GROUPS for k, _, _ in rows]
    assert sorted(keys) == sorted(list(ADVANCED) + ["bg", "surface", "text", "accent", "button_text"])
    for k in keys:
        r = tab.rows[k]
        assert r.use.text() and r.hex.text() == getattr(window.palette, k)


def test_a_row_and_its_part_of_the_preview_point_at_each_other(window, qapp):
    page, tab = _colors(window, qapp)
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest
    QTest.mouseClick(tab.rows["surface"], Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(5, 5))
    assert tab.sel == "surface" and tab.preview.selected == "surface"
    assert [k for k, r in tab.rows.items() if r.property("selected")] == ["surface"]
    from PySide6.QtCore import QPointF
    A = {k: v[0] for k, v in tab.preview._areas.items()}
    spots = {   # a point in each part that belongs to that color alone
        "button_text": A["button_text"].center(), "accent": QPointF(A["accent"].left() + 3, A["accent"].center().y()),
        "link": A["link"].center(), "liked": A["liked"].center(), "disliked": A["disliked"].center(),
        "sidebar": QPointF(A["sidebar"].left() + 5, A["sidebar"].bottom() - 5),
        "panel2": QPointF(A["panel2"].center().x(), A["panel2"].bottom() - 10),
        "highlight": QPointF(A["highlight"].right() - 4, A["highlight"].center().y()),
        "surface": QPointF(A["surface"].right() - 5, A["surface"].top() + 5),
        "bg": QPointF(A["bg"].right() - 5, A["bg"].bottom() - 5),
        "muted": A["muted"].center(), "text": A["text"].center(),
        "border": QPointF(A["surface"].center().x(), A["surface"].bottom() - 1)}
    for key, pt in spots.items():
        assert tab.preview.key_at(pt) == key, key                 # clicking that part finds that color
        QTest.mouseClick(tab.preview, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pt.toPoint())
        assert tab.sel == key and tab.rows[key].property("selected"), key


def test_a_worked_out_color_can_be_your_own_then_auto_again(window, qapp):
    page, tab = _colors(window, qapp)
    row = tab.rows["border"]
    assert row.status.text() == "Auto · from Panels" and row.reset.isHidden()
    tab._pick("border", "#FF00AA")
    assert window.appearance.overrides == {"border": "#FF00AA"} and window.palette.border == "#FF00AA"
    assert row.status.text() == "Your color" and not row.reset.isHidden()
    assert not any(b.isChecked() for b in tab.presets.values())    # no longer exactly a preset
    row.reset.click()
    assert window.appearance.overrides == {} and row.status.text() == "Auto · from Panels"
    tab._pick("bg", "#101010")                                      # a main color changes the colors themselves
    assert window.appearance.colours.bg == "#101010" and tab.rows["bg"].status.text() == "Your color"


def test_presets_show_their_colors_and_which_is_in_use(window, qapp):
    from music_scout.app.theme import PRESETS
    page, tab = _colors(window, qapp)
    assert [n for n, b in tab.presets.items() if b.isChecked()] == ["Charcoal"]
    assert all(not b.icon().isNull() for b in tab.presets.values())
    tab.presets["Light"].click()
    assert window.appearance.colours == PRESETS["Light"]
    assert [n for n, b in tab.presets.items() if b.isChecked()] == ["Light"]
    assert tab.rows["bg"].status.text() == "From the Light preset"


def test_locked_colors_say_why(window, qapp):
    page, tab = _colors(window, qapp)
    page._set(high_contrast=True)
    for k, r in tab.rows.items():
        assert not r.swatch.isEnabled() and r.status.text().startswith("High contrast"), k
    assert "high contrast replaces it" in tab.hint.text()
    page._set(high_contrast=False)
    assert all(r.swatch.isEnabled() for r in tab.rows.values())


def test_numbers_match_the_list(window, qapp):
    page, tab = _colors(window, qapp)
    tab.labels_btn.click()
    assert tab.preview.numbers and all(not r.number.isHidden() for r in tab.rows.values())
    spots = tab.preview._badge_spots(tab.preview._areas, 16)
    assert set(spots) == set(tab.rows)
    pts = list(spots.values())
    assert all(abs(a[0] - b[0]) > 8 or abs(a[1] - b[1]) > 8 for i, a in enumerate(pts) for b in pts[i + 1:])
    tab.labels_btn.click()
    assert not tab.preview.numbers and all(r.number.isHidden() for r in tab.rows.values())


def test_the_preview_grows_with_the_text_size(window, qapp):
    from dataclasses import replace
    page, tab = _colors(window, qapp)
    small = tab.preview.sizeHint().height()
    window.preview_appearance(replace(window.appearance, size=150), now=True)
    _pump(qapp, 0.05)
    assert tab.preview.sizeHint().height() > small


def test_text_size_is_picked_from_buttons(window, qapp):
    from dataclasses import replace
    page = window.pages["appearance"]
    window.go("appearance")
    assert list(page.size.buttons) == ["90", "100", "110", "120", "130", "140", "150"]
    assert page.size.buttons["100"].isChecked()
    page.size.buttons["130"].click()
    assert window.appearance.size == 130 and page.size.buttons["130"].isChecked()
    page.undo()
    assert window.appearance.size == 100 and page.size.buttons["100"].isChecked()
    window.preview_appearance(replace(window.appearance, size=94))     # from a theme file: shows the nearest
    page.refresh()
    assert page.size.buttons["90"].isChecked() and window.appearance.size == 94


# ---- A5, A6, C2, R2-A1, R2-U1 ---------------------------------------------------------------------------

def _all_palettes():
    from music_scout.app.theme import PRESETS, Appearance, palette
    out = []
    for c in PRESETS.values():
        for cb in ("off", "red-green", "blue-yellow", "greyscale"):
            out.append(palette(Appearance(colours=c, colour_blind=cb)))
    out.append(palette(Appearance(high_contrast=True)))
    out.append(palette(Appearance(overrides={"border": "#36383C"})))     # a user's own faint border
    return out


def test_fields_and_buttons_have_outlines_you_can_see(window, qapp):    # A5
    from music_scout.app.theme import contrast
    for p in _all_palettes():
        edge = "#FFFFFF" if p.hc else p.edge
        assert min(contrast(edge, x) for x in (p.surface, p.bg, p.panel2)) >= 3, (p.surface, edge)
    css = qapp.styleSheet()
    p = window.palette
    field_rule = css[css.index("QLineEdit, QSpinBox, QComboBox"):]
    assert f"border: 1px solid {p.edge}" in field_rule[:field_rule.index("}")]
    button_rule = css[css.index("QPushButton {"):]
    assert f"border: 1px solid {p.edge}" in button_rule[:button_rule.index("}")]


def test_keyboard_shortcuts(window, qapp, monkeypatch):                  # A6
    from PySide6.QtGui import QKeySequence
    sc = window.shortcuts
    assert sc["run"].key() == QKeySequence("Ctrl+R") and sc["preview"].key() == QKeySequence("Ctrl+P")
    assert sc["stop"].key() == QKeySequence("Esc")
    calls = []
    monkeypatch.setattr(window, "start_run", lambda dry_run: calls.append(dry_run))
    monkeypatch.setattr(window, "stop_run", lambda: calls.append("stop"))
    sc["run"].activated.emit()
    sc["preview"].activated.emit()
    sc["stop"].activated.emit()                     # nothing running: Esc does nothing
    assert calls == [False, True]
    window.worker = object()                        # a run is going: Esc stops it
    sc["stop"].activated.emit()
    window.worker = None
    assert calls[-1] == "stop"
    for i, key in enumerate(["today", "playlists", "insights", "maps", "reports", "likes", "appearance", "settings"], 1):
        assert sc[key].key() == QKeySequence(f"Ctrl+{i}")
        sc[key].activated.emit()
        assert window.stack.currentWidget() is window.pages[key]
        assert f"{i}" in window.nav[key].toolTip()
    assert "R" in window.pages["today"].run_btn.toolTip() and "Esc" in window.pages["running"].stop_btn.toolTip()


def test_windows_title_bar_follows_the_theme(window, qapp, monkeypatch):    # C2
    from music_scout.app import titlebar
    seen = []
    ok = titlebar.apply(42, True, "#2B2D31", "#ECECEC", set_attr=lambda h, a, v: seen.append((h, a, v)) or 0)
    assert ok and seen == [(42, 20, 1), (42, 35, 0x312D2B), (42, 36, 0xECECEC)]
    seen.clear()                                    # an older Windows 10: falls back to attribute 19
    ok = titlebar.apply(7, False, set_attr=lambda h, a, v: seen.append((a, v)) or (0 if a == 19 else 1))
    assert ok and seen == [(20, 0), (19, 0)]
    assert titlebar.colorref("#112233") == 0x332211
    if __import__("sys").platform != "win32":
        assert titlebar.apply(1, True) is False     # not Windows: nothing happens
    # the window asks for it whenever the theme changes
    import music_scout.app.window as W
    asked = []
    monkeypatch.setattr(W.sys, "platform", "win32")
    monkeypatch.setattr(W.titlebar, "apply", lambda hwnd, dark, caption=None, text=None: asked.append((dark, caption)))
    from music_scout.app.theme import PRESETS, Appearance
    window.preview_appearance(Appearance(colours=PRESETS["Light"]), now=True)
    window.preview_appearance(Appearance(), now=True)
    light, dark = (W.palette(Appearance(colours=PRESETS["Light"])), W.palette(Appearance()))
    assert asked[-2:] == [(False, light.sidebar), (True, dark.sidebar)]     # the side menu's color


def test_preview_outline_shows_on_every_theme():                         # R2-A1
    from music_scout.app.colours_tab import MARK, MARK_EDGE
    from music_scout.app.theme import contrast
    for p in _all_palettes():
        for under in (p.bg, p.surface, p.highlight, p.panel2, p.sidebar, p.accent):
            assert max(contrast(MARK, under), contrast(MARK_EDGE, under)) >= 3, under


def test_side_menu_labels_fit_or_say_they_are_shortened(window, qapp):   # R2-U1
    from dataclasses import replace
    from music_scout.app.window import NAV
    window.preview_appearance(replace(window.appearance, size=150), now=True)
    widths = {}
    for size in (900, 1500):
        window.resize(size, 760)
        _pump(qapp, 0.05)
        widths[size] = window.sidebar.width()
        for key, full in NAV:
            b = window.nav[key]
            assert b.text() == full or (b.text().endswith("…") and full.startswith(b.text()[:-1])), b.text()
            assert full in b.toolTip() and b.accessibleName() == full
    assert window.MENU_WIDTH <= widths[900] <= window.MENU_SMALL_MAX   # a small window keeps its room for the page
    assert window.MENU_WIDTH <= widths[1500] <= window.MENU_MAX # a wide one grows to fit, up to a limit
    fits = all(window.nav[k].text() == t for k, t in NAV)
    assert fits or widths[1500] == window.MENU_MAX              # shortened only when even the limit is too narrow
    window.preview_appearance(replace(window.appearance, side="icons"), now=True)
    _pump(qapp, 0.05)
    assert window.sidebar.width() == 64


def test_wizard_text_and_reports_use_american_spelling(tmp_path):
    import json
    from pathlib import Path
    import music_scout.app as app_pkg
    wizard = json.dumps(json.loads((Path(app_pkg.__file__).parent / "wizard_text.json").read_text(encoding="utf-8")))
    assert not [b for b in BRITISH if b in wizard.lower()]
    from music_scout.report import write_report
    from test_scout import QUIET, TODAY, FakeMB, FakeSource, FakeSpotify
    from music_scout.pipeline import Settings, run
    res = run(FakeSpotify(), FakeSource(), FakeMB(), Settings(n_artists=2, tracks_per_artist=1), {}, TODAY, **QUIET)
    text = write_report(res, tmp_path / "r.md", TODAY, None).read_text(encoding="utf-8").lower()
    assert "spotify favorites" in text and not [b for b in BRITISH if b in text]


# ---- Hits over time (v1.1.0) ------------------------------------------------------------------------------

def _playlist(days_ago, hits=11, some=1, removed=2, heard=2, unheard=4):
    return appdata.PlaylistRow(f"p{days_ago}", dt.date(2026, 12, 22) - dt.timedelta(days=days_ago),
                               hits + some + removed + heard + unheard, [f"A{i}" for i in range(hits)],
                               some, removed, heard, unheard)


@pytest.fixture
def playlists(window, qapp, monkeypatch):
    """The Past playlists page, holding whatever rows the test asks for."""
    class Log:
        data = {"playlists": [], "artists": {}}
    monkeypatch.setattr(appdata, "open_feedback", lambda paths: (Log, None))
    monkeypatch.setattr(appdata, "returned", lambda fb: appdata.Returned())

    def show(rows, size=(1280, 900)):
        monkeypatch.setattr(appdata, "playlist_rows", lambda fb, today: rows)
        window.resize(*size)
        window.go("playlists")
        window.pages["playlists"].refresh()
        _pump(qapp)
        return window.pages["playlists"]
    return show


def _click(chart, i):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    QTest.mouseClick(chart, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     chart.column(chart.visible_rows().index(i)).center().toPoint())


def test_chart_and_table_choose_the_same_playlist(playlists, qapp):
    page = playlists([_playlist(i) for i in range(6)])
    assert page.chart.visible_rows() == [5, 4, 3, 2, 1, 0] and page.chart.selected == 0   # oldest on the left
    _click(page.chart, 4)
    assert page._sel.playlist_id == "p4" and page.chart.selected == 4
    page.table.selectRow(2)
    assert page.chart.selected == 2 and "11 hits" in page.chart.accessibleDescription()
    assert page.older.isHidden() and page.newer.isHidden()   # everything fits


def test_older_and_newer_move_through_a_long_history(playlists, qapp):
    page = playlists([_playlist(3 * i) for i in range(40)])
    c = page.chart
    n = c.per_page()
    assert 5 <= n <= 15 and not page.older.isHidden() and page.older.isEnabled() and not page.newer.isEnabled()
    page.older.click()
    assert c.visible_rows() == list(range(2 * n - 1, n - 1, -1)) and page.newer.isEnabled()
    page.window().resize(1270, 900)
    _pump(qapp)
    assert c.first == n                       # a resize doesn't jump back to the chosen one
    page.table.selectRow(39)                  # chosen in the table: the chart goes there
    assert 39 in c.visible_rows() and not page.older.isEnabled()


def test_the_chart_works_from_the_keyboard(playlists, qapp):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    page = playlists([_playlist(i) for i in range(30)])
    for key, want in ((Qt.Key.Key_Left, 1), (Qt.Key.Key_Left, 2), (Qt.Key.Key_Right, 1), (Qt.Key.Key_Home, 29),
                      (Qt.Key.Key_Left, 29), (Qt.Key.Key_End, 0), (Qt.Key.Key_Right, 0)):
        QTest.keyClick(page.chart, key)
        assert page.chart.selected == want and page._sel is page._rows[want]
        assert want in page.chart.visible_rows()


def test_no_playlists_no_chart_and_odd_ones_draw(playlists, qapp):
    page = playlists([])
    assert page.chart_panel.isHidden()
    page = playlists([_playlist(0, 0, 0, 0, 0), _playlist(1, 0, 0, 0, 1), _playlist(2, 60, 0, 1, 0, 30)])
    assert not page.chart_panel.isHidden() and not page.chart.grab().isNull()


def test_heard_and_not_heard_are_separate_everywhere(playlists, qapp):
    page = playlists([_playlist(0), _playlist(40, heard=6, unheard=0)])
    assert [name for _, name, *_ in page.chart._legend()][2:4] == ["Heard, no reaction", "Not heard yet"]
    assert "6 heard, no reaction" in page.chart.describe(1) and "not heard" not in page.chart.describe(1)
    assert [page.table.item(0, i).text() for i in (4, 5)] == ["2", "4"]
    assert "2 heard, no reaction · 4 not heard yet" in page.s_nums.text()


@pytest.fixture
def removals(window, qapp, monkeypatch):
    """A window whose log has seven removed artists without a reason."""
    from test_insights import Past
    past = Past(window.ctx.paths.home / "past")
    past.add("Bad Act", 5, "removed").add("Good Act", 2, "removed").add("Good Act", 3, "hits").look()
    for name in ("data", "reports", "cache"):
        monkeypatch.setattr(type(window.ctx.paths), name, property(lambda _, p=getattr(past.paths, name): p))
    monkeypatch.setattr(appdata, "open_feedback", lambda paths: (past.fb, None))
    window.show()
    window.go("likes")
    _pump(qapp)
    return window


def test_likes_asks_why_you_removed_someone_a_page_at_a_time(removals, qapp):
    win, box, data = removals, removals.pages["likes"].why, removals.ctx.paths.data
    assert not hasattr(win.pages["today"], "why")                  # only in Likes and dislikes
    assert box.isVisible() and box.head.text() == "You removed 7 artists from your Dec 20 playlist. Why?"
    keys = [r.key for r in box.items]
    assert list(box.rows) == keys[:5] and box.where.text() == "Page 1 of 2"
    assert not box.back.isEnabled() and not box.save_btn.isEnabled()
    a, b, c = keys[:3]
    box.rows[a][2][appdata.NOT_FOR_ME].click()
    box.rows[c][2][appdata.KNOWN].click()
    box.rows[c][2][appdata.KNOWN].click()              # again: takes it back
    assert "counts against" in box.rows[a][1].text() and "No answer yet" in box.rows[c][1].text()
    box.next.click()
    assert list(box.rows) == keys[5:] and not box.next.isEnabled()
    box.rows[keys[6]][2][appdata.KNOWN].click()
    box.back.click()
    win.pages["likes"].refresh()                       # picked but not saved: kept, and nothing written
    assert box.rows[a][2][appdata.NOT_FOR_ME].isChecked() and box.picked.text() == "2 of 7 answered"
    assert not (data / "feedback.txt").exists() and not (data / "known_artists.txt").exists()
    box.next.click()
    box.save_btn.click()                               # both pages are saved, and there's one page left
    _pump(qapp)
    assert list(appdata.Opinions(data).read()[1]) == [a] and len(appdata.NeverList(data).read()) == 1
    assert [r.key for r in box.items] == list(box.rows) == keys[1:6] and not box.pager.isVisible()
    box.all_btn.click()
    box.save_btn.click()
    assert len(appdata.Opinions(data).read()[1]) == 6 and not box.isVisible()


def test_why_removed_fits_a_small_window_at_large_text(removals, window, qapp):
    from music_scout.app.theme import Appearance
    for size, look in (((900, 600), Appearance(size=150)), ((1400, 900), Appearance())):
        window.preview_appearance(look, now=True)
        window.resize(*size)
        _pump(qapp)
        page = window.pages["likes"]
        assert page.widget().minimumSizeHint().width() <= page.viewport().width(), size
        n = len(page._reflows)
        page.why.turn(1)
        page.why.turn(-1)
        assert len(page._reflows) == n                 # turning pages doesn't pile up


def test_every_part_of_a_bar_looks_different_in_every_theme():
    from music_scout.app.chart import part_colours, scale_top
    from music_scout.app.theme import COLOUR_BLIND, PRESETS, Appearance, palette
    for c in PRESETS.values():
        for cb in COLOUR_BLIND:
            for hc in (False, True):
                parts = part_colours(palette(Appearance(colours=c, colour_blind=cb, high_contrast=hc)))
                assert len(set(parts.values())) == 5, (c, cb, hc)
                if cb == "greyscale":
                    assert len({stripes for _, stripes in parts.values()}) == 3
    assert [scale_top([_playlist(0, h, 0, 0, 0, 0)]) for h in (1, 6, 12, 20, 25, 100, 130)] == [4, 8, 12, 20, 30, 100, 150]


# ---- Insights (v1.1.0) --------------------------------------------------------------------------------------

@pytest.fixture
def insights_page(window, qapp, monkeypatch):
    from test_insights import Past
    from music_scout import insights
    from music_scout.app import insights_page as mod
    home = window.ctx.paths.home / "past"
    past = Past(home)
    past.add("Good Act", 20, "hits").add("Bad Act", 9, "nope").add("Bad Act", 2, "hits")
    past.look()
    window.ctx.paths.data.mkdir(parents=True, exist_ok=True)
    (window.ctx.paths.data / "feedback.txt").write_bytes((past.paths.data / "feedback.txt").read_bytes())
    monkeypatch.setattr(appdata, "open_feedback", lambda paths: (past.fb, None))
    real = insights.gather

    def gather(paths, *a, **kw):
        past.paths.data = paths.data        # turning an artist off writes to the window's own folder
        return real(past.paths, *a, **kw)
    monkeypatch.setattr(mod.insights, "gather", gather)
    window.go("insights")
    _pump(qapp)
    return window.pages["insights"]


def _buttons(page):
    from PySide6.QtWidgets import QPushButton
    return {getattr(b, "texts", [b.text()])[0]: b for b in page.charts.findChildren(QPushButton) if b.isVisible()}


def test_insights_shows_the_numbers_and_the_takeaway(insights_page):
    page = insights_page
    assert page.c1v.text() == "22 of 31" and page.c2v.text() == "Good Act"
    assert page.t_starts.title.text() == "9 of the 9 artists you marked “Not for me” came through Bad Act"
    assert "<b>Try:</b>" in page.t_starts.text.text() and page.t_starts.box.objectName() == "okBox"
    assert page.t_balance.box.objectName() == "inner"      # not enough to go on: no green box
    assert list(_buttons(page)) == ["Stop finding artists like Bad Act…"]


def test_insights_shows_one_topic_at_a_time(insights_page, window, qapp):
    page = insights_page
    shown = lambda: [n for n, w in (("artists", page.t_starts), ("genres", page.on_chart.panel),    # noqa: E731
                                    ("early", page.early.panel),
                                    ("balance", page.t_balance), ("fans", page.fans)) if w.isVisible()]
    assert shown() == ["artists"] and page.cards.isVisible()
    for tab, want in (("genres", ["genres"]), ("early", ["early"]), ("playlists", ["balance", "fans"])):
        page.which.buttons[tab].click()
        _pump(qapp)
        assert shown() == want and page.cards.isVisible()
    window.go("today")
    window.go("insights")
    assert shown() == ["balance", "fans"]                  # still on the tab you left it on


def test_stopping_asks_first_and_can_be_undone(insights_page, monkeypatch, qapp):
    from PySide6.QtWidgets import QMessageBox
    page, stop = insights_page, appdata.StopSimilar(insights_page.ctx.paths.data)
    seen = {}

    def press(which):
        def go(box):
            seen["text"] = box.text() + box.informativeText()
            next(b for b in box.buttons() if which in b.text()).click()
            return 0
        monkeypatch.setattr(QMessageBox, "exec", go)
    press("Cancel")
    _buttons(page)["Stop finding artists like Bad Act…"].click()
    assert stop.read() == [] and "What changes:" in seen["text"] and "What stays the same:" in seen["text"]
    press("Stop finding them")
    _buttons(page)["Stop finding artists like Bad Act…"].click()
    _pump(qapp)
    assert stop.read() == ["Bad Act"] and list(_buttons(page)) == ["Undo"]
    _buttons(page)["Undo"].click()
    _pump(qapp)
    assert stop.read() == [] and list(_buttons(page)) == ["Stop finding artists like Bad Act…"]


def test_insights_fits_a_small_window_at_large_text(insights_page, window, qapp):
    from music_scout.app.theme import PRESETS, Appearance
    for size, look in (((900, 600), Appearance(colours=PRESETS["Light"], size=150)), ((1400, 900), Appearance())):
        window.preview_appearance(look, now=True)
        window.resize(*size)
        insights_page.refresh()
        _pump(qapp)
        assert insights_page.widget().minimumSizeHint().width() <= insights_page.viewport().width()
        assert not insights_page.grab().isNull()
    n = len(insights_page._reflows)
    insights_page.refresh()
    assert len(insights_page._reflows) == n                # refreshing doesn't pile up


def test_insights_without_playlists_says_so(window, qapp):
    window.go("insights")
    page = window.pages["insights"]
    assert page.charts.isHidden() and page.cards.isHidden() and "after your first run" in page.msg.text()


def test_the_cutoff_line_sits_where_it_should(window):
    from music_scout.app.chart import FansChart
    from music_scout.insights import FAN_EDGES, FAN_NAMES
    c = FansChart(window)
    where = {}
    for cut in (250_000, 100_000, 500_000, 160_000, 5_000_000, None):
        c.set_data(list(FAN_NAMES), [(1, 2)] * 6, FAN_EDGES, cut, "")
        where[cut] = c.cutoff_at()
    assert where[250_000] == 5 and where[100_000] == 4 and 4 < where[160_000] < 5 < where[500_000] < 6
    assert where[5_000_000] == 5.9 and where[None] is None


def test_insights_rows_dont_flip_back_to_a_layout_that_doesnt_fit(insights_page, window, qapp):
    """Dec 26: a stacked row's name is narrower, so asking the row again said side by side would fit after all.
    Which window widths show it depends on the font, so go through them all."""
    from music_scout.app.theme import Appearance
    page = insights_page
    for size in (100, 150):
        window.preview_appearance(Appearance(size=size), now=True)
        page.refresh()
        # Only the real sizes decide here, not the count of characters, which hides it with some fonts.
        page._reflows[page._always:] = [(lay, 1, *rest) for lay, _, *rest in page._reflows[page._always:]]
        for width in range(900, 1500, 20):
            window.resize(width, 600)
            _pump(qapp)
            ways = []
            for _ in range(3):
                page.apply_reflow()
                ways.append([lay.direction() for lay, *_ in page._reflows])
            assert ways[0] == ways[1] == ways[2], (size, width)
            _pump(qapp)
            assert page.widget().minimumSizeHint().width() <= page.viewport().width(), (size, width)


def test_a_button_with_a_long_name_never_widens_the_page(window, qapp):
    from music_scout.app.qtbits import FitButton
    b = FitButton(["Stop finding artists like The Longest Named Band Ever…", "Stop finding similar artists…", "Stop…"])
    b.setParent(window)
    b.show()
    seen = []
    for width in (b.sizeHint().width(), 0, 90):
        fm = b.fontMetrics()
        width = width or b._around() + fm.horizontalAdvance(b.texts[1]) + 2
        b.resize(width, 40)
        _pump(qapp)
        seen.append(b.text())
        assert fm.horizontalAdvance(b.text()) <= max(width - b._around(), 20) or width == 90
    assert seen[:2] == b.texts[:2] and len(seen[2]) <= len("Stop…")
    assert b.minimumSizeHint().width() == 80 and b.accessibleName() == b.toolTip() == b.texts[0]


def test_card_headings_line_up_when_one_card_is_taller(insights_page, window, qapp):
    from PySide6.QtWidgets import QLabel
    page = insights_page
    window.resize(1000, 700)
    page.c1s.setText("A much longer line under the number, which has to wrap onto several more lines here " * 2)
    page.c2s.setText("Short")
    _pump(qapp)
    row = [v.parentWidget() for v in (page.c1v, page.c2v)]
    tops = [[w.mapTo(page.cards, w.rect().topLeft()).y() for w in c.findChildren(QLabel)[:2]] for c in row]
    assert page.c1s.height() >= 2 * page.c1s.fontMetrics().height()      # it did wrap, so there's room to spare
    assert row[0].height() == row[1].height() and tops[0] == tops[1]


def test_every_page_fits_a_small_window_at_large_text(window, qapp):
    """The side menu may take a little more room at large text: no page may end up wider than what's left."""
    from music_scout.app.theme import Appearance
    window.preview_appearance(Appearance(size=150), now=True)
    window.resize(900, 600)
    fm = window.fontMetrics()
    fonts = fm.horizontalAdvance("i") != fm.horizontalAdvance("W")
    for key in window.pages:
        if key == "appearance" and not fonts:
            continue      # no fonts at all (Windows, in tests): every letter is a wide box, and its long rows too
        window.stack.setCurrentWidget(window.pages[key]) if key == "running" else window.go(key)
        _pump(qapp)
        page = window.pages[key]
        assert page.widget().minimumSizeHint().width() <= page.viewport().width(), key


# ---- Returning artists ---------------------------------------------------------------------------------------

@pytest.fixture
def back(window, qapp):
    """A run with two returning artists, and one you marked "Not for me" but have followed since."""
    from music_scout.feedback import FeedbackStore
    paths, today = window.ctx.paths, dt.date.today()
    [report] = appdata.list_reports(paths.reports)
    report.path.write_text(report.path.read_text(encoding="utf-8") +
                           "\n## Returning artists (2)\n\n### Pinback\n- Split: You removed Fortress and kept Loro\n"
                           "- Tracks: Penelope; Tripoli\n\n### Quantic\n- Past hit: You liked a song on Dec 9\n- Tracks: Mi Swing\n",
                           encoding="utf-8")
    paths.data.mkdir(parents=True, exist_ok=True)
    fb = FeedbackStore(paths.data / "scout_log.json")
    for name in ("Pinback", "Quantic", "Woods"):
        fb.artist(name.lower(), name)
    fb.data["artists"]["woods"].update(signals={"manual_minus": "2026-12-01", "follow": "2026-12-20"},
                                       mark={"songs": 0, "now": 0, "had": []})
    fb.record_playlist("p1", "s", today, [], [("pinback", "split", [{"uri": "u1", "name": "Penelope"}]),
                                             ("quantic", "hit", [{"uri": "u2", "name": "Mi Swing"}])])
    fb.save()
    appdata.Opinions(paths.data).set("Woods", "-")
    window.resize(1280, 900)
    window.go("today")
    window.pages["today"].refresh()
    _pump(qapp)
    return window


def test_today_has_a_tab_for_returning_artists(back, qapp):
    page = back.pages["today"]
    assert [b.text() for b in page.which.buttons.values()] == ["New artists (3)", "Returning artists (2)"]
    assert page.table.isVisible() and not page.back.isVisible() and "came from" in page.c2t.text()
    page.which.buttons["back"].click()
    _pump(qapp)
    assert page.back.isVisible() and not page.table.isVisible() and not page.detail.isVisible()
    assert (page.c2t.text(), page.c2v.text(), page.c2s.text()) == ("Returning artists", "2 artists, 3 songs", "1 split · 1 past hit")
    assert page.back.item(0, 1).text() == "Pinback\nYou removed Fortress and kept Loro"
    assert page.back.item(0, 2).text() == "Penelope\nTripoli"
    page.refresh()
    assert page.back.isVisible()                              # a refresh leaves you on the same tab
    [report] = appdata.list_reports(back.ctx.paths.reports)
    report.path.write_text(report.path.read_text(encoding="utf-8").split("## Returning")[0], encoding="utf-8")
    page.refresh()
    assert not page.which.isVisible() and page.table.isVisible()         # nobody came back: no tabs


def test_past_playlists_has_a_tab_for_returning_artists(back, qapp):
    back.go("playlists")
    page = back.pages["playlists"]
    assert page.table.isVisible() and not page.back.isVisible()
    page.which.buttons["back"].click()
    _pump(qapp)
    assert page.back.table.rowCount() == 2 and not page.table.isVisible() and not page.chart_panel.isVisible()
    assert page.back.table.item(0, 4).text() == "Not heard yet: back of the line"
    for width in (1280, 760):
        back.resize(width, 900)
        _pump(qapp)
        t = page.back.table
        for r in range(2):
            chip = t.cellWidget(r, 0).findChildren(type(page.title))[0]
            assert chip.height() >= chip.sizeHint().height()                 # never cut off by the row
    page.which.buttons["new"].click()
    assert page.table.isVisible() and page.chart_panel.isVisible() and not page.back.isVisible()


def test_keep_it_that_way(back, qapp):
    back.go("likes")
    page, data = back.pages["likes"], back.ctx.paths.data
    from PySide6.QtWidgets import QLabel, QPushButton
    texts = lambda: " ".join(w.text() for w in page.ask.findChildren(QLabel))
    press = lambda t: next(b for b in page.ask.findChildren(QPushButton) if b.text() == t).click()
    assert "You marked Woods “Not for me”, but have since followed them. Keep it that way?" in texts()
    press("Keep")
    assert "stays Not for me" in texts() and appdata.KeepOut(data).read() == ["Woods"]
    press("Undo")
    assert "Keep it that way?" in texts() and appdata.KeepOut(data).read() == []
    press("Allow again")
    assert "allowed again" in texts() and "woods" not in appdata.Opinions(data).read()[1]
    press("Undo")
    assert "woods" in appdata.Opinions(data).read()[1] and "Keep it that way?" in texts()
