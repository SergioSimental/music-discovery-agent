"""The setup wizard (phase 3): from first launch to a first playlist, one step at a time, with a check after each.

Eight steps: welcome, open the Spotify developer dashboard, create the app (copy three values), paste the Client
ID (checked as you type), sign in (each common mistake shows its fix), Discogs (optional), how often to run, and a
first preview that can be made into the playlist as it is. Every word it shows is in wizard_text.json, and
screenshots are optional files in wizard_images/, so both can be updated without touching this code.

Workers run on their own threads; their signals connect only to this window's own methods, so the replies are
handled on the window's thread (connecting them to a plain function ran it on the worker's thread and froze the
window: F1 in the first test round)."""
from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QPixmap
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QProgressBar,
                               QPushButton, QScrollArea, QStackedWidget, QVBoxLayout, QWidget)

from ..settings import DEFAULT_REDIRECT, client_id_problem
from .job import (AppContext, publish_job, run_job, save_discogs_token, save_settings, wizard_sign_in)
from .qtbits import (ResponsiveGrid, Worker, body_for_mode, button, button_row, check_with_note, frame, label,
                     open_link, open_path)
from . import mac, titlebar
from .theme import is_dark
from .window import KeyboardFocusRing, look_for, style_app

HERE = Path(__file__).resolve().parent
TEXT_FILE = HERE / "wizard_text.json"
IMAGES = HERE / "wizard_images"


def load_text(path: Path = TEXT_FILE) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def client_id_message(text: dict, value: str) -> tuple[str, bool | None]:
    """(what to say under the Client ID box, ok?) ok is None while the box is empty."""
    v = value.strip()
    if not v:
        return "", None
    if not v.isalnum():
        return text["bad_chars"], False
    if len(v) != 32:
        return (text["bad_length_one"] if len(v) == 1 else text["bad_length"].format(n=len(v))), False
    if client_id_problem(v):
        return text["bad_hex"], False
    return text["ok"], True


class StepButton(QFrame):
    """One step in the list on the left: its number (or ✓), name and a short note. Click or Space to go there,
    once it has been reached."""

    def __init__(self, n: int, title: str, note: str, on_pick):
        super().__init__()
        self.n, self._on_pick = n, on_pick
        self.setObjectName("wizStep")
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setProperty("kbfocus", False)
        self.setAccessibleName(f"Step {n}: {title}")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(12)
        self.mark = QLabel(str(n))
        self.mark.setObjectName("wizDot")
        self.mark.setFixedSize(QSize(26, 26))
        self.mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.mark, 0, Qt.AlignmentFlag.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(0)
        self.title = label(title, "wizStepTitle")
        self.note = label(note, "small")
        col.addWidget(self.title)
        col.addWidget(self.note)
        lay.addLayout(col, 1)
        for w in (self.mark, self.title, self.note):
            w.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def set_state(self, state: str) -> None:
        """state: current, done, open (reached before) or locked."""
        self.mark.setText("✓" if state == "done" else str(self.n))
        for w in (self, self.mark):
            w.setProperty("state", state)
            w.style().unpolish(w)
            w.style().polish(w)
        self.setCursor(Qt.CursorShape.ArrowCursor if state == "locked" else Qt.CursorShape.PointingHandCursor)

    def mousePressEvent(self, e) -> None:
        self._on_pick(self.n)

    def keyPressEvent(self, e) -> None:
        if e.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._on_pick(self.n)
        else:
            super().keyPressEvent(e)


class SetupWizard(QMainWindow):
    """on_close(finished): called once when the wizard closes, finished=True after Finish."""
    closed = Signal(bool)

    def __init__(self, ctx: AppContext, on_close=None, text: dict | None = None, images: Path = IMAGES):
        super().__init__()
        self.ctx, self.t, self.images = ctx, text or load_text(), images
        self._on_close = on_close
        self._finished = False
        self._worker = None          # the sign-in, preview or publish running now
        self._worker_kind = ""
        self.preview = None          # the preview's RunOutcome
        self.published = None        # the publish RunOutcome
        self.sign_state = "ok" if ctx.signed_in() else "idle"
        self.reached = 1
        self.setWindowTitle(self.t["window_title"] + (" (Test)" if ctx.test else ""))
        self.resize(1100, 720)
        self.setMinimumSize(760, 560)
        style_app(ctx.prefs.appearance, look_for(ctx.prefs.appearance))

        central = QWidget()
        self.setCentralWidget(central)
        root = QHBoxLayout(body_for_mode(central, ctx.test))
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # The step list scrolls when the window is too short for it (big text), instead of squashing the steps.
        rail = QScrollArea()
        rail.setObjectName("sidebar")
        rail.setFixedWidth(260)
        rail.setWidgetResizable(True)
        rail.setFrameShape(QFrame.Shape.NoFrame)
        rail.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        rail.viewport().setAutoFillBackground(False)
        rail_body = QWidget()
        rail_body.setObjectName("sidebar")
        rail.setWidget(rail_body)
        self.rail = rail
        rl = QVBoxLayout(rail_body)
        rl.setContentsMargins(14, 22, 14, 14)
        rl.setSpacing(4)
        rl.addWidget(label(self.t["rail_title"], "h2"))
        rl.addWidget(label(self.t["rail_note"], "small"))
        rl.addSpacing(12)
        self.step_buttons = []
        self._kb_ring = KeyboardFocusRing(self)   # the outline only for keyboard focus, as in the side menu
        for i, st in enumerate(self.t["steps"], 1):
            b = StepButton(i, st["rail"], st["rail_note"], self.go)
            b.installEventFilter(self._kb_ring)
            self.step_buttons.append(b)
            rl.addWidget(b)
        rl.addStretch(1)
        root.addWidget(rail)

        right = QVBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(0)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.stack = QStackedWidget()
        holder = QWidget()
        hl = QVBoxLayout(holder)
        hl.setContentsMargins(40, 30, 40, 24)
        self.counter = label("", "small")
        hl.addWidget(self.counter)
        hl.addWidget(self.stack)
        hl.addStretch(1)
        self.scroll.setWidget(holder)
        right.addWidget(self.scroll, 1)

        foot = QFrame()
        foot.setObjectName("wizFoot")
        fl = QHBoxLayout(foot)
        fl.setContentsMargins(40, 12, 40, 12)
        self.back_btn = button(self.t["buttons"]["back"], slot=self.back)
        self.foot_note = label("", "small")
        self.foot_note.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.skip_btn = button(self.t["buttons"]["skip"], slot=self.skip)
        self.next_btn = button(self.t["buttons"]["next"], "primary", self.next)
        fl.addWidget(self.back_btn)
        fl.addWidget(self.foot_note, 1)
        fl.addWidget(self.skip_btn)
        fl.addWidget(self.next_btn)
        right.addWidget(foot)
        root.addLayout(right, 1)

        self.steps = [self._welcome(), self._dashboard(), self._create(), self._client_id(), self._sign_in(),
                      self._discogs(), self._schedule(), self._preview()]
        for w in self.steps:
            w.layout().addStretch(1)   # a page's parts stay together at the top, whatever its height
            self.stack.addWidget(w)
        self.step = 1
        self.go(1)

    # ---- small helpers ----------------------------------------------------------------------------------
    def _page(self, st: dict):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 6, 0, 0)
        lay.setSpacing(14)
        lay.addWidget(label(st["heading"], "h1"))
        lay.addWidget(label(mac.words(st["intro"])))
        return w, lay

    def _image(self, lay, name: str | None) -> None:
        if not name:
            return
        f = self.images / name
        if f.is_file():
            pm = QPixmap(str(f))
            if not pm.isNull():
                pic = QLabel()
                pic.setPixmap(pm.scaledToWidth(min(pm.width(), 660), Qt.TransformationMode.SmoothTransformation))
                pic.setAccessibleName(f"Screenshot: {name}")
                lay.addWidget(pic)

    def _copy_button(self, value: str, what: str) -> QPushButton:
        b = button(self.t["buttons"]["copy"])
        b.setAccessibleName(f"Copy {what}")
        b.setMinimumWidth(96)
        b.clicked.connect(lambda: self._copy(b, value))
        return b

    def _copy(self, b: QPushButton, value: str) -> None:
        QGuiApplication.clipboard().setText(value)
        b.setText(self.t["buttons"]["copied"])
        QTimer.singleShot(1400, b, lambda: b.setText(self.t["buttons"]["copy"]))

    def _address_row(self) -> QWidget:
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        v = label(self.redirect, "mono")
        v.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(v, 1)
        lay.addWidget(self._copy_button(self.redirect, "the redirect address"))
        return w

    @property
    def redirect(self) -> str:
        return self.ctx.settings.redirect_uri or DEFAULT_REDIRECT

    # ---- 1. welcome -------------------------------------------------------------------------------------
    def _welcome(self):
        st = self.t["steps"][0]
        w, lay = self._page(st)
        cards = []
        for title, body in st["cards"]:
            f, fl = frame("panel")
            fl.addWidget(label(title, "rowName"))
            fl.addWidget(label(body))
            cards.append(f)
        lay.addWidget(ResponsiveGrid(cards, 22, max_cols=3))
        s = self.ctx
        env_id = "spotify_client_id" in s.env_overrides and not s.saved_settings.spotify_client_id
        saved = bool(s.saved_settings.spotify_client_id)
        self.found = None
        if env_id or saved:
            f, fl = frame("okBox", vertical=False)
            fl.addWidget(label(st["found_env"] if env_id else st["found_saved"]), 1)
            fl.addWidget(button(st["use_it"], slot=self._use_existing))
            lay.addWidget(f)
            self.found = f
        return w

    def _use_existing(self) -> None:
        """Keep the Client ID from .env (saved into Settings, so .env is no longer needed) or from Settings, and
        go straight to signing in."""
        cid = self.ctx.settings.spotify_client_id
        problem = save_settings(self.ctx, cid, self.ctx.settings.redirect_uri, self.ctx.saved_settings.lastfm_username)
        if problem:
            self.id_box.setText(cid)
            self.go(4, force=True)
            return
        self.id_box.setText(cid)
        self.reached = max(self.reached, 5)
        self.go(5)

    # ---- 2. dashboard -----------------------------------------------------------------------------------
    def _dashboard(self):
        st = self.t["steps"][1]
        w, lay = self._page(st)
        for i, line in enumerate(st["list"], 1):
            lay.addWidget(label(f"{i}.  {line}"))
        lay.addWidget(button(st["button"], "primary", self._open_dashboard), 0, Qt.AlignmentFlag.AlignLeft)
        self.opened = label("", "small")
        lay.addWidget(self.opened)
        self._image(lay, st.get("image"))
        return w

    def _open_dashboard(self) -> None:
        open_link(self.t["dashboard_url"])
        self.opened.setText(self.t["steps"][1]["opened"])

    # ---- 3. create the app ------------------------------------------------------------------------------
    def _create(self):
        st = self.t["steps"][2]
        w, lay = self._page(st)
        f, fl = frame("panel")
        self.copy_values = {}
        for name, value in st["fields"]:
            value = value.replace("{redirect}", self.redirect)
            self.copy_values[name] = value
            fl.addWidget(label(name, "small"))          # the name above its value, so a narrow window fits
            row = QHBoxLayout()
            v = label(value, "mono")
            v.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            row.addWidget(v, 1)
            row.addWidget(self._copy_button(value, name.lower()))
            fl.addLayout(row)
        fl.addWidget(label("✓  " + st["tick"]))
        lay.addWidget(f)
        lay.addWidget(label(st["note"], "small"))
        self._image(lay, st.get("image"))
        return w

    # ---- 4. Client ID -----------------------------------------------------------------------------------
    def _client_id(self):
        st = self.t["steps"][3]
        w, lay = self._page(st)
        lay.addWidget(label(st["label"], "small"))
        self.id_box = QLineEdit(self.ctx.saved_settings.spotify_client_id)
        self.id_box.setPlaceholderText(st["placeholder"])
        self.id_box.setAccessibleName(st["label"])
        self.id_box.textChanged.connect(self._check_id)
        lay.addWidget(self.id_box)
        self.id_msg = label("", "small")
        lay.addWidget(self.id_msg)
        f, fl = frame("panel", vertical=False)
        fl.addWidget(label("!", "warnMark"), 0, Qt.AlignmentFlag.AlignTop)
        fl.addWidget(label(st["secret_warning"]), 1)
        lay.addWidget(f)
        self._image(lay, st.get("image"))
        return w

    def _check_id(self, *_):
        msg, ok = client_id_message(self.t["steps"][3], self.id_box.text())
        self.id_msg.setText(msg)
        self.id_msg.setObjectName("ok" if ok else "bad" if ok is False else "small")
        self.id_msg.style().unpolish(self.id_msg)
        self.id_msg.style().polish(self.id_msg)
        self._update_buttons()

    # ---- 5. sign in -------------------------------------------------------------------------------------
    def _sign_in(self):
        st = self.t["steps"][4]
        w, lay = self._page(st)
        self.sign_btn = button(st["button"], "primary", self._start_sign_in)
        lay.addWidget(self.sign_btn, 0, Qt.AlignmentFlag.AlignLeft)

        self.wait_box, wl = frame("panel")
        row = QHBoxLayout()
        row.addWidget(label(st["waiting"]), 1)
        row.addWidget(button(st["cancel"], slot=self._cancel_sign_in))
        wl.addLayout(row)
        more = button(st["error_page_link"], "link", self._show_error_page_help)
        wl.addWidget(more, 0, Qt.AlignmentFlag.AlignLeft)
        self.error_page_help = QWidget()
        hl = QVBoxLayout(self.error_page_help)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.addWidget(label(st["error_page_help"]))
        hl.addWidget(button_row(button(st["fix_redirect"], slot=lambda: self._sign_in_failed("redirect")),
                                button(st["fix_client"], slot=lambda: self._sign_in_failed("client"))))
        self.error_page_help.hide()
        wl.addWidget(self.error_page_help)
        lay.addWidget(self.wait_box)

        self.ok_box, ol = frame("okBox")
        self.ok_text = label("")
        ol.addWidget(self.ok_text)
        lay.addWidget(self.ok_box)

        self.err_box, el = frame("errorBox")
        self.err_title = label("", "rowName")
        self.err_fix = label("")
        el.addWidget(self.err_title)
        el.addWidget(self.err_fix)
        self.err_address = self._address_row()
        el.addWidget(self.err_address)
        self.err_dash = button(st["open_dashboard"], slot=lambda: open_link(self.t["dashboard_url"]))
        self.err_back = button(st["fix_client"], slot=lambda: self.go(4))
        el.addWidget(button_row(self.err_dash, self.err_back, button(st["try_again"], "primary", self._start_sign_in)))
        lay.addWidget(self.err_box)
        self._show_sign_state()
        return w

    def _show_sign_state(self, kind: str = "", detail: str = "") -> None:
        st = self.t["steps"][4]
        s = self.sign_state
        self.sign_btn.setVisible(s == "idle")
        self.wait_box.setVisible(s == "waiting")
        self.ok_box.setVisible(s == "ok")
        self.err_box.setVisible(s == "error")
        if s == "ok":
            self.ok_text.setText(st["ok"].format(name=detail) if detail else st["ok_no_name"])
        if s == "error":
            title, fix = st["errors"].get(kind, st["errors"]["error"])
            self.err_title.setText(title)
            self.err_fix.setText(fix.replace("{message}", detail))
            self.err_address.setVisible(kind in ("redirect", "no_reply"))
            self.err_back.setVisible(kind == "client")
            self.err_dash.setVisible(kind in ("redirect", "not_allowed", "no_reply"))
        self._update_buttons()

    def _start_sign_in(self) -> None:
        if self._worker is not None:
            return
        self.sign_state = "waiting"
        self.error_page_help.hide()
        self._run("sign_in", lambda log, progress, should_stop: wizard_sign_in(self.ctx, log=log,
                                                                                should_stop=should_stop))
        self._show_sign_state()   # after the start, so Back and Next know a sign-in is waiting

    def _cancel_sign_in(self) -> None:
        if self._worker is not None and self._worker_kind == "sign_in":
            self._worker.stop()   # the reply comes back as "declined"/"stopped"; shown then

    def _show_error_page_help(self) -> None:
        self.error_page_help.setVisible(not self.error_page_help.isVisible())

    def _sign_in_failed(self, kind: str) -> None:
        """The person says Spotify showed an error page: stop waiting and show that error's fix."""
        self._pending_error = kind
        if self._worker is not None and self._worker_kind == "sign_in":
            self._worker.stop()
        else:
            self.sign_state = "error"
            self._show_sign_state(kind)

    def _sign_in_done(self, res) -> None:
        kind = getattr(res, "kind", "error")
        pending = getattr(self, "_pending_error", None)
        self._pending_error = None
        if pending:
            self.sign_state = "error"
            self._show_sign_state(pending)
        elif kind == "ok":
            self.sign_state = "ok"
            self._show_sign_state("ok", getattr(res, "name", ""))
        else:
            self.sign_state = "error"
            self._show_sign_state(kind, getattr(res, "detail", str(res)))

    # ---- 6. Discogs -------------------------------------------------------------------------------------
    def _discogs(self):
        st = self.t["steps"][5]
        w, lay = self._page(st)
        if self.ctx.discogs_connected():
            lay.addWidget(label(st["connected"], "ok"))
        lay.addWidget(label(st["label"], "small"))
        self.discogs_box = QLineEdit()
        self.discogs_box.setEchoMode(QLineEdit.EchoMode.Password)
        self.discogs_box.setPlaceholderText(st["placeholder"])
        self.discogs_box.setAccessibleName(st["label"])
        self.discogs_box.textChanged.connect(self._update_buttons)
        lay.addWidget(self.discogs_box)
        lay.addWidget(label(st["help"], "small"))
        self.discogs_msg = label("", "bad")
        self.discogs_msg.hide()
        lay.addWidget(self.discogs_msg)
        return w

    # ---- 7. schedule ------------------------------------------------------------------------------------
    def _schedule(self):
        st = self.t["steps"][6]
        w, lay = self._page(st)
        self.often = {}
        items = []
        for days, title, note in st["choices"]:
            b = QPushButton(f"{title}\n{note}")
            b.setObjectName("segment")
            b.setCheckable(True)
            b.setAutoExclusive(True)
            b.setAccessibleName(title)
            b.setChecked(days == (self.ctx.prefs.schedule_days or 3))
            self.often[days] = b
            items.append(b)
        lay.addWidget(ResponsiveGrid(items, 16, max_cols=4))
        box, self.at_login = check_with_note(st["at_login"])   # its words wrap in a narrow window
        self.at_login.setChecked((self.ctx.prefs.start_at_login or not self.ctx.prefs.setup_done) and not self.ctx.test)
        self.at_login.setEnabled(not self.ctx.test)   # Test mode never starts at login
        lay.addWidget(box)
        return w

    # ---- 8. first preview -------------------------------------------------------------------------------
    def _preview(self):
        st = self.t["steps"][7]
        w, lay = self._page(st)
        self.preview_btn = button(st["button"], "primary", self._start_preview)
        lay.addWidget(self.preview_btn, 0, Qt.AlignmentFlag.AlignLeft)
        self.prog_box, pl = frame("panel")
        self.stage = label("")
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setAccessibleName("Preview progress")
        pl.addWidget(self.stage)
        pl.addWidget(self.bar)
        lay.addWidget(self.prog_box)
        self.picks_box, self.picks_lay = frame("panel", spacing=6)
        lay.addWidget(self.picks_box)
        self.open_report_btn = button(st["open_report"], slot=self._open_report)
        self.publish_btn = button(st["make_playlist_test" if self.ctx.test else "make_playlist"], "primary",
                                  self._publish)
        self.result_row = button_row(self.open_report_btn, self.publish_btn)
        lay.addWidget(self.result_row)
        self.made_box, ml = frame("okBox", vertical=False)
        ml.addWidget(label(st["made"]), 1)
        self.open_playlist_btn = button(st["open_playlist"], slot=self._open_playlist)
        ml.addWidget(self.open_playlist_btn)
        lay.addWidget(self.made_box)
        self.preview_msg = label("", "bad")
        lay.addWidget(self.preview_msg)
        self._show_preview_state()
        return w

    def _show_preview_state(self) -> None:
        running = self._worker is not None and self._worker_kind in ("preview", "publish")
        has_picks = bool(self.preview and getattr(self.preview.result, "picks", None))
        made = bool(self.published and self.published.playlist_url)
        self.preview_btn.setVisible(not running and not has_picks)
        self.prog_box.setVisible(running)
        self.picks_box.setVisible(has_picks)
        self.result_row.setVisible(has_picks and not made)
        self.publish_btn.setEnabled(not running)
        self.made_box.setVisible(made)
        self.preview_msg.setVisible(bool(self.preview_msg.text()))
        self._update_buttons()

    def _start_preview(self) -> None:
        if self._worker is not None:
            return
        self.preview_msg.setText("")
        self.stage.setText(self.t["steps"][7]["stages"]["library"] + "…")
        self.bar.setRange(0, 0)
        opts = replace(self.ctx.prefs.run, dry_run=True)
        self._run("preview", lambda log, progress, should_stop: run_job(self.ctx, opts, log=log, progress=progress,
                                                                        should_stop=should_stop))
        self._show_preview_state()

    def _on_progress(self, stage: str, done: int, total: int) -> None:
        name = self.t["steps"][7]["stages"].get(stage)
        if name:
            self.stage.setText(name + "…")
        if total:
            self.bar.setRange(0, total)
            self.bar.setValue(done)
        else:
            self.bar.setRange(0, 0)

    def _preview_done(self, outcome) -> None:
        self.preview = outcome if getattr(outcome, "result", None) is not None else None
        st = self.t["steps"][7]
        picks = getattr(getattr(outcome, "result", None), "picks", None) or []
        while self.picks_lay.count():
            it = self.picks_lay.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        for pk in picks[:5]:
            why = ", ".join(pk.candidate.because[:2])
            reason = st["because"].format(why=why) if why else st["because_none"]
            fans = (st["fans_unknown"] if not pk.listeners else st["fans_one"] if pk.listeners == 1
                    else st["fans"].format(fans=f"{pk.listeners:,}"))
            row = QHBoxLayout()
            row.addWidget(label(f"{pk.candidate.name}  ·  {reason}"), 1)
            row.addWidget(label(fans, "small"))
            holder = QWidget()
            holder.setLayout(row)
            self.picks_lay.addWidget(holder)
        if len(picks) > 5:
            self.picks_lay.addWidget(label(st["more"].format(n=len(picks) - 5), "small"))
        if not picks:
            self.preview_msg.setText(getattr(outcome, "message", "") or str(outcome))
        self._show_preview_state()

    def _publish(self) -> None:
        if self._worker is not None or not self.preview:
            return
        self.stage.setText(self.t["steps"][7]["making"])
        self.bar.setRange(0, 0)
        opts, result = self.ctx.prefs.run, self.preview.result
        self._run("publish", lambda log, progress, should_stop: publish_job(self.ctx, opts, result, log=log))
        self._show_preview_state()

    def _publish_done(self, outcome) -> None:
        self.published = outcome
        if not getattr(outcome, "playlist_url", None):
            self.preview_msg.setText(getattr(outcome, "message", "") or str(outcome))
        self._show_preview_state()

    def _open_report(self) -> None:
        if self.preview and self.preview.report:
            open_path(self.preview.report)

    def _open_playlist(self) -> None:
        if self.published and self.published.playlist_url:
            open_link(self.published.playlist_url)

    # ---- workers -----------------------------------------------------------------------------------------
    def _run(self, kind: str, fn) -> None:
        w = Worker(fn)
        self._worker, self._worker_kind = w, kind
        w.progress.connect(self._on_progress)   # bound methods: handled on this window's thread
        w.done.connect(self._worker_done)
        w.start()

    def _worker_done(self, out) -> None:
        w, kind = self._worker, self._worker_kind
        self._worker, self._worker_kind = None, ""
        if w is not None:
            w.thread.wait(5000)
        {"sign_in": self._sign_in_done, "preview": self._preview_done, "publish": self._publish_done}[kind](out)

    # ---- moving between steps ------------------------------------------------------------------------------
    def valid(self, n: int) -> bool:
        if n == 4:
            return client_id_message(self.t["steps"][3], self.id_box.text())[1] is True
        if n == 5:
            return self.sign_state == "ok"
        return True

    def go(self, n: int, force: bool = False) -> None:
        if not force and n > self.reached:
            return
        if self._worker is not None and self._worker_kind == "sign_in" and n != 5:
            return   # finish or cancel the sign-in first
        self.step = n
        self.reached = max(self.reached, n)
        self.stack.setCurrentIndex(n - 1)
        self.counter.setText(self.t["step_counter"].format(n=n, total=len(self.steps)))
        self.scroll.verticalScrollBar().setValue(0)
        self.rail.ensureWidgetVisible(self.step_buttons[n - 1], 0, 8)   # the current step, when the list scrolls
        if n == 4:
            self._check_id()
        self._update_buttons()

    def back(self) -> None:
        if self.step > 1:
            self.go(self.step - 1)

    def next(self) -> None:
        n = self.step
        if not self.valid(n) or (self._worker is not None and n in (5, 8)):
            return
        if not self._leave(n):
            return
        if n == len(self.steps):
            self.finish()
            return
        self.reached = max(self.reached, n + 1)
        self.go(n + 1)

    def skip(self) -> None:
        """Skip (the schedule step): move on without saving this step's choice."""
        if self.step < len(self.steps):
            self.reached = max(self.reached, self.step + 1)
            self.go(self.step + 1)

    def _leave(self, n: int) -> bool:
        """Save what step n set. False (stay) if it couldn't be saved; the step says why."""
        ctx = self.ctx
        if n == 4:
            cid = self.id_box.text().strip().lower()
            if cid != ctx.saved_settings.spotify_client_id:
                problem = save_settings(ctx, cid, self.redirect, ctx.saved_settings.lastfm_username)
                if problem:
                    self.id_msg.setText(problem)
                    return False
                if self.sign_state == "ok" and not ctx.signed_in():
                    self.sign_state = "idle"   # a new Client ID needs its own sign-in
                    self._show_sign_state()
        if n == 6 and self.discogs_box.text().strip():
            problem = save_discogs_token(ctx, self.discogs_box.text())
            self.discogs_msg.setText(problem or "")
            self.discogs_msg.setVisible(bool(problem))
            if problem:
                return False
            self.discogs_box.clear()
        if n == 7:
            ctx.prefs.schedule_days = next((d for d, b in self.often.items() if b.isChecked()), 0)
            if not ctx.test:
                ctx.prefs.start_at_login = self.at_login.isChecked()
            self._save_prefs()
            from . import autostart
            autostart.sync(ctx.prefs.start_at_login, test=ctx.test)   # a problem shows later, in Settings
        return True

    def _save_prefs(self) -> None:
        try:
            self.ctx.prefs.save(self.ctx.paths.app_prefs)
        except OSError:
            pass   # the choices still apply this session; Settings can save them again

    def _update_buttons(self, *_) -> None:
        if not hasattr(self, "steps"):
            return
        n, b = self.step, self.t["buttons"]
        total = len(self.steps)
        busy = self._worker is not None
        self.back_btn.setEnabled(n > 1 and not (busy and self._worker_kind == "sign_in"))
        ok = self.valid(n) and not (busy and n in (5, 8))
        self.next_btn.setEnabled(ok)
        discogs_empty = n == 6 and not self.discogs_box.text().strip()
        self.skip_btn.setVisible(n == 7)   # Discogs says "Continue without it" on its Next button instead
        self.next_btn.setText(b["start"] if n == 1 else b["finish"] if n == total
                              else b["continue_without"] if discogs_empty else b["next"])
        notes = {4: self.t["steps"][3]["needed"], 5: self.t["steps"][4]["needed"]}
        note = "" if ok else notes.get(n, "")
        if n == total and self.preview and not (self.published and self.published.playlist_url):
            note = self.t["steps"][7]["finish_note"]
        self.foot_note.setText(note)
        for sb in self.step_buttons:
            state = ("current" if sb.n == n else "done" if sb.n < self.reached or (sb.n < n)
                     else "open" if sb.n <= self.reached else "locked")
            sb.set_state(state)

    def showEvent(self, e) -> None:
        super().showEvent(e)
        if sys.platform == "win32":   # the title bar in the side menu's color, as in the main window (C2)
            p = look_for(self.ctx.prefs.appearance)
            titlebar.apply(int(self.winId()), is_dark(p.sidebar), caption=p.sidebar, text=p.text)

    # ---- finishing -------------------------------------------------------------------------------------
    def finish(self) -> None:
        self.ctx.prefs.setup_done = True
        self._save_prefs()
        self._finished = True
        self.close()

    def closeEvent(self, e) -> None:
        if self._worker is not None:
            self._worker.stop()
            self._worker.thread.wait(3000)
        super().closeEvent(e)
        if self._on_close is not None:
            cb, self._on_close = self._on_close, None
            cb(self._finished)
        self.closed.emit(self._finished)


def needs_setup(ctx: AppContext) -> bool:
    """Show the wizard at start: never finished it, and Music Scout can't run yet (no Client ID or no sign-in).
    Someone who set Music Scout up before the wizard existed isn't asked again."""
    if ctx.prefs.setup_done:
        return False
    return not ctx.settings.spotify_client_id or not ctx.signed_in()


__all__ = ["SetupWizard", "needs_setup", "load_text", "client_id_message"]
