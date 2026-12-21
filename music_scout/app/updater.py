"""The update check in the app: once a day while Music Scout runs (from Background's tick), or when you press
Settings › About › Check now. What it found shows as a banner on Today, in Settings › About, and as one tray
notification per new version when the window is closed. The checking itself is in updates.py.
"""
from __future__ import annotations

import datetime as dt
import os

from PySide6.QtCore import QObject

from ..updates import RESULT_TEXT, UpdateState, due, fetch_latest, record
from ..version import RELEASES_PAGE, VERSION
from .qtbits import Worker, open_link

NO_CHECK_ENV = "MUSIC_SCOUT_NO_UPDATE_CHECK"   # the test suite: never ask GitHub on its own


class Updater(QObject):
    def __init__(self, win, fetch=fetch_latest, clock=dt.datetime.now, current: str = VERSION):
        super().__init__(win)
        self.win, self.ctx, self.clock, self.current = win, win.ctx, clock, current
        self._fetch = fetch
        self.state = UpdateState.load(self.ctx.paths.home)
        self.worker: Worker | None = None
        self._manual = False
        self.result = ""          # what the last Check now found ("newer", "latest", "none", "failed")

    # ---- when to check -----------------------------------------------------------------------------------
    def auto_due(self, now: dt.datetime | None = None) -> bool:
        return (self.ctx.prefs.check_updates and not os.environ.get(NO_CHECK_ENV) and self.worker is None
                and due(self.state, now or self.clock()))

    def tick(self) -> None:
        if self.auto_due():
            self.start(manual=False)

    def check_now(self) -> None:
        self.start(manual=True)

    def start(self, manual: bool) -> None:
        if self.worker is not None:
            self._manual = self._manual or manual   # already asking: Check now just waits for that answer
            return
        self._manual = manual
        w = Worker(lambda **kw: self._fetch())
        w.done.connect(self._done)   # a bound method: handled on the window's thread
        self.worker = w
        w.start()
        self.win.refresh_updates()

    def stop(self) -> None:
        if self.worker is not None:
            self.worker.thread.wait(12000)   # a single request, with its own 10-second timeout

    def _done(self, out) -> None:
        w, self.worker = self.worker, None
        if w is not None:
            w.thread.wait(5000)
        result = record(self.state, out, self.clock())
        if self._manual:
            self.result = result
        rel = self.state.available(self.current)
        tray = getattr(self.win, "tray", None)
        if (rel and not self._manual and tray is not None and not self.win.isVisible()
                and self.state.should_notify(self.current)):
            tray.notify(f"Music Scout {rel.version} is available", "Click to see what's new and download it.",
                        on_click=self.win.open_today)
            self.state.notified = rel.version
        self._manual = False
        self.save()
        self.win.refresh_updates()

    def save(self) -> None:
        try:
            self.state.save(self.ctx.paths.home)
        except OSError:
            pass   # it asks again after a restart, that's all

    # ---- what the window shows ----------------------------------------------------------------------------
    @property
    def checking(self) -> bool:
        return self.worker is not None

    def banner(self):
        """The newer release to show on Today, or None."""
        return self.state.available(self.current) if self.state.show_banner(self.current) else None

    def status_text(self, now: dt.datetime | None = None) -> str:
        """Settings › About's line under Check now."""
        from .schedule import when_text
        if self.checking:
            return "Checking…"
        rel = self.state.available(self.current)
        if self.result:
            return RESULT_TEXT[self.result].format(v=rel.version if rel else self.state.latest)
        if rel:
            return RESULT_TEXT["newer"].format(v=rel.version)
        checked = self.state.checked
        if checked:
            try:
                t = when_text(dt.datetime.fromisoformat(checked), now or self.clock())
            except ValueError:
                return ""
            first = t.split(" ", 1)[0]
            return f"Last checked {first.lower() + t[len(first):] if first in ('Today', 'Yesterday') else 'on ' + t}."
        return ""

    def dismiss(self) -> None:
        """Not now: no banner (or notification) for this version; a newer one shows again."""
        if self.state.latest:
            self.state.dismissed = self.state.latest
            self.save()
        self.win.refresh_updates()

    def open_download(self) -> None:
        rel = self.state.available(self.current)
        open_link(rel.url if rel else RELEASES_PAGE)
