"""Scheduled runs and the daily play check, while Music Scout runs (in the tray or with its window open).

Every minute (and shortly after start) it asks schedule.py whether a playlist is due. A computer that was asleep
or off simply finds it due at the next check, so a missed run happens once on waking. Runs go through the main
window's start_run(), with the same run lock as a run you start, so two can never overlap. What happened is
shown as a notification: a playlist ready, or a problem that needs you (with when it tries again).
"""
from __future__ import annotations

import datetime as dt

from PySide6.QtCore import QObject, QTimer

from . import schedule as S
from ..vetting import VERSION as CHECK_VERSION
from .job import SIGN_IN_NEEDED, play_check_job, recheck_job, setup_problem
from .qtbits import Worker

TICK_MS = 60_000
FIRST_CHECK_MS = 20_000   # after start: give the window (or login) a moment first


class Background(QObject):
    def __init__(self, win, clock=dt.datetime.now, play_check=play_check_job, recheck=recheck_job):
        super().__init__(win)
        self.win, self.ctx, self.clock = win, win.ctx, clock
        self._play_check = play_check
        self._recheck = recheck
        self.recheck_worker: Worker | None = None
        self.state = S.ScheduleState.load(self.ctx.paths.home)
        self.timer = QTimer(self)
        self.timer.setInterval(TICK_MS)
        self.timer.timeout.connect(self.tick)
        self.plays_worker: Worker | None = None
        self.badge = False      # a problem notification you haven't looked at yet

    def start(self) -> None:
        self.timer.start()
        QTimer.singleShot(FIRST_CHECK_MS, self, self.tick)

    def stop(self) -> None:
        self.timer.stop()
        for w in (self.plays_worker, self.recheck_worker):
            if w is not None:
                w.stop()
                w.thread.wait(30000)

    # ---- what the window and tray show ---------------------------------------------------------------------
    def last_day(self) -> dt.date | None:
        return S.last_playlist_day(self.ctx.paths.data)

    def texts(self, now: dt.datetime | None = None) -> dict:
        return S.texts(self.ctx.prefs, self.ctx.paths, self.state, now or self.clock())

    def tray_line(self, running: bool, progress: str = "") -> str:
        if running:
            return f"Making your playlist… {progress}".rstrip()
        if self.badge or self.state.needs_sign_in:
            return "Needs your attention. Click for details."
        prefs = self.ctx.prefs
        if not prefs.schedule_days:
            return "No schedule"
        if prefs.schedule_paused:
            return "Schedule paused"
        return "Next playlist: " + self.texts()["next"]

    def save(self) -> None:
        try:
            self.ctx.paths.home.mkdir(parents=True, exist_ok=True)
            self.state.save(self.ctx.paths.home)
        except OSError:
            pass   # only the retry timing is lost; the learning log still says what's due

    # ---- the check ------------------------------------------------------------------------------------------
    def tick(self) -> None:
        now = self.clock()
        ctx = self.ctx
        updater = getattr(self.win, "updater", None)
        if updater is not None:
            updater.tick()   # one small request a day; never waits for (or holds up) a run
        if self.state.needs_sign_in and ctx.signed_in():
            S.signed_in_again(self.state)
            self.save()
        if S.keep_first_day(ctx.prefs, self.last_day(), self.state, now):
            self.save()
        if (self.win.running or self.plays_worker is not None or self.recheck_worker is not None
                or setup_problem(ctx.settings)):
            self.win.refresh_schedule()
            return
        if S.is_due(ctx.prefs, self.last_day(), self.state, now):
            if self.win.start_scheduled_run():
                return
        elif S.plays_due(ctx.prefs, self.state, now) and ctx.signed_in():
            self.start_play_check()
        elif S.recheck_due(self.state, CHECK_VERSION, now):
            self.start_recheck()
        self.win.refresh_schedule()

    def run_finished(self, outcome) -> None:
        """A scheduled run ended: remember what happened and say so."""
        now = self.clock()
        kind = getattr(outcome, "kind", "error")
        if getattr(outcome, "code", 2) and not kind:
            kind = "error"   # something failed that has no name of its own
        S.after_run(self.state, kind, now, cancelled=getattr(outcome, "cancelled", False),
                    retry_after=getattr(outcome, "retry_after", None), message=getattr(outcome, "message", ""),
                    hour=self.ctx.prefs.schedule_hour)
        if kind in ("", "nopicks"):
            self.state.plays_checked = now.isoformat()   # a run notes recent plays too
        self.save()
        self._tell(outcome, kind, now)
        self.win.refresh_schedule()

    def _tell(self, outcome, kind: str, now: dt.datetime) -> None:
        tray = self.win.tray
        if tray is None or getattr(outcome, "cancelled", False) or kind == "busy":
            return
        test = self.ctx.test
        if kind == "" and getattr(outcome, "playlist_url", None):
            name = ("[TEST] " if test else "") + f"Scout: {now:%b} {now.day}, {now.year}"
            tray.notify("Your new playlist is ready",
                        f"{name} · {outcome.picks} artists, {outcome.tracks} songs", self.win.open_today)
            return
        if kind == "":
            tray.notify("Your test report is ready" if test else "Your report is ready",
                        f"{outcome.picks} artists. Test mode made no playlist; the report has the picks."
                        if test else f"{outcome.picks} artists in the report.", self.win.open_today)
            return
        if kind == "nopicks":
            tray.notify("No new artists this time", "Music Scout found no new artists that passed its checks. "
                        "The report says why.", self.win.open_today)
            return
        self.badge = True
        if kind in ("signin", "setup"):
            tray.notify("Music Scout couldn't make your playlist",
                        outcome.message if kind == "setup" else SIGN_IN_NEEDED, self.win.open_settings)
            return
        later = S.retry_text(S.next_due(self.ctx.prefs, self.last_day(), self.state, now), now)
        if kind == "ratelimit":
            tray.notify("Music Scout will try again later", "Spotify asked Music Scout to slow down." + later,
                        self.win.open_today)
        elif kind == "network":
            tray.notify("Music Scout couldn't make your playlist",
                        "There's no internet connection, or Spotify couldn't be reached." + later, self.win.open_today)
        else:
            tray.notify("Music Scout couldn't make your playlist",
                        "Something went wrong; the details are in Music Scout." + later, self.win.open_today)

    # ---- re-checking turned-away artists, a batch at a time (recheck.py) ---------------------------------------
    def start_recheck(self) -> None:
        if self.recheck_worker is not None:
            return
        self.state.recheck_tried = self.clock().isoformat()
        w = Worker(lambda **kw: self._recheck(self.ctx))
        w.done.connect(self._recheck_done)   # a bound method: handled on this (the window's) thread
        self.recheck_worker = w
        w.start()

    def _recheck_done(self, out) -> None:
        w, self.recheck_worker = self.recheck_worker, None
        if w is not None:
            w.thread.wait(5000)
        if isinstance(out, dict) and "checked" in out:
            self.state.recheck_checked += out["checked"]
            self.state.recheck_passed += len(out.get("rescued") or [])
            if out.get("left") == 0:
                self.state.recheck_version = CHECK_VERSION   # finished: nothing more until the check changes
            self.save()
            self.win.refresh_schedule()

    # ---- the daily play check -------------------------------------------------------------------------------
    def start_play_check(self) -> None:
        if self.plays_worker is not None:
            return
        self.state.plays_tried = self.clock().isoformat()   # a failed check waits an hour before the next try
        w = Worker(lambda **kw: self._play_check(self.ctx))
        w.done.connect(self._plays_done)   # a bound method: handled on this (the window's) thread
        self.plays_worker = w
        w.start()

    def _plays_done(self, out) -> None:
        w, self.plays_worker = self.plays_worker, None
        if w is not None:
            w.thread.wait(5000)
        done = isinstance(out, tuple) and out and out[0]
        if done:
            self.state.plays_checked = self.clock().isoformat()
            self.save()
            self.win.refresh_schedule()

