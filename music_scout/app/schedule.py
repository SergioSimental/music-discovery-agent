"""When the next scheduled playlist is due, and what happens after a scheduled run. No Qt here, so it's tested on
its own; background.py asks it every minute while Music Scout runs in the tray.

The rules:
  - A playlist is due `schedule_days` after the last one, at `schedule_hour` (or as soon as the computer is on
    after that). The last one is read from the learning log, so a run you start yourself counts too.
  - Never twice: once a day is "done" (a playlist, or a run that found nothing new), the next one is days away;
    a run holds the run lock, so a run you start and a scheduled one can't overlap.
  - A failed run doesn't count as done: it's tried again an hour later (or when Spotify says), at most MAX_TRIES
    times a day, then the next day at the chosen time. A missing sign-in waits until you sign in again.
State that isn't in the learning log (tries, the last play check) is kept in schedule.json in the app folder.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from .. import safeio

STATE_FILE = "schedule.json"
RETRY_MINUTES = 60
BUSY_MINUTES = 5       # another run was going: look again soon, without counting a try
MAX_TRIES = 4          # failed tries a day before waiting for the next day's time
PLAY_CHECK_HOURS = 20  # the play check runs about once a day: not again within this many hours


@dataclass
class ScheduleState:
    last_run_day: str = ""      # a scheduled run finished this day (with a playlist, or nothing new to add)
    tries_day: str = ""         # the day the failed tries below happened
    tries: int = 0
    retry_at: str = ""          # after a failure: not before this time (ISO)
    needs_sign_in: bool = False  # a scheduled run found no usable sign-in; waits until there is one
    plays_checked: str = ""     # the last daily play check (ISO time)
    plays_tried: str = ""       # the last try at one, worked or not (ISO time)
    last_problem: str = ""      # what went wrong last, for Settings and the tray (plain words)
    first_day: str = ""         # no playlist yet: the first scheduled one is on this day (the next chosen time)
    recheck_version: int = 0    # the human-made check version the background re-check has finished for
    recheck_checked: int = 0    # how many turned-away artists it has re-checked
    recheck_passed: int = 0     # ...and how many of them pass now
    recheck_tried: str = ""     # the last batch (ISO time): one batch every RECHECK_MINUTES at most

    @classmethod
    def load(cls, home: Path) -> "ScheduleState":
        raw = safeio.read_json(Path(home) / STATE_FILE, default={})
        st = cls()
        if isinstance(raw, dict):
            for f in fields(cls):
                v = raw.get(f.name)
                if isinstance(v, type(getattr(st, f.name))) and not (f.type == "int" and isinstance(v, bool)):
                    setattr(st, f.name, v)
        st.last_problem = st.last_problem[:300]
        return st

    def save(self, home: Path) -> None:
        safeio.write_json(Path(home) / STATE_FILE, asdict(self), indent=1, sort_keys=True)


def _day(text) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(text)[:10])
    except ValueError:
        return None


def _time(text) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(str(text)) if text else None
    except ValueError:
        return None


def last_playlist_day(data_dir: Path) -> dt.date | None:
    """The newest day a playlist was made, from the learning log: its playlists, and every pick's dates (so a
    playlist you deleted in Spotify still counts). None if there's none, or the log can't be read."""
    data = safeio.read_json(Path(data_dir) / "scout_log.json", default={})
    if not isinstance(data, dict):
        return None
    days = []
    for p in data.get("playlists") or []:
        if isinstance(p, dict):
            days.append(_day(p.get("created")))
    artists = data.get("artists")
    if isinstance(artists, dict):
        for a in artists.values():
            if isinstance(a, dict) and isinstance(a.get("recommended"), list):
                days.extend(_day(d) for d in a["recommended"])
    days = [d for d in days if d is not None]
    return max(days) if days else None


def next_due(prefs, last_day: dt.date | None, state: ScheduleState, now: dt.datetime) -> dt.datetime | None:
    """When the next scheduled run should start; None when there's no schedule or it's paused."""
    if not prefs.schedule_days or prefs.schedule_paused:
        return None
    at = dt.time(prefs.schedule_hour)
    days = [d for d in (last_day, _day(state.last_run_day)) if d is not None]
    if days:
        base = max(days) + dt.timedelta(days=prefs.schedule_days)
    else:   # no playlist yet: the next time the clock reaches the chosen hour, not straight away
        base = _day(state.first_day) or first_day(prefs, now)
    due = dt.datetime.combine(base, at)
    retry = _time(state.retry_at)
    if retry is not None and retry > due:
        due = retry
    if state.tries_day == now.date().isoformat() and state.tries >= MAX_TRIES:
        due = max(due, dt.datetime.combine(now.date() + dt.timedelta(days=1), at))
    return due


def first_day(prefs, now: dt.datetime) -> dt.date:
    return now.date() if now.time() < dt.time(prefs.schedule_hour) else now.date() + dt.timedelta(days=1)


def keep_first_day(prefs, last_day, state: ScheduleState, now: dt.datetime) -> bool:
    """With no playlist yet, remember when the first scheduled one is due, so it stays put as time passes.
    Forgotten once there's a playlist or the schedule is off. True if the state changed."""
    want = first_day(prefs, now).isoformat() if prefs.schedule_days and last_day is None and \
        not state.last_run_day else ""
    if want and state.first_day:
        return False
    if want != state.first_day:
        state.first_day = want
        return True
    return False


def is_due(prefs, last_day, state: ScheduleState, now: dt.datetime) -> bool:
    if state.needs_sign_in:
        return False
    due = next_due(prefs, last_day, state, now)
    if due is None or now < due:
        return False
    # Never a second scheduled run on a day that already has a playlist or a finished scheduled run.
    return now.date() not in (last_day, _day(state.last_run_day))


def after_run(state: ScheduleState, kind: str, now: dt.datetime, *, cancelled: bool = False,
              retry_after: int | None = None, message: str = "", hour: int = 9) -> ScheduleState:
    """Update the state after a scheduled run. kind is RunOutcome.kind ("" when it worked)."""
    today = now.date().isoformat()
    if state.tries_day != today:
        state.tries_day, state.tries = today, 0
    if cancelled:   # you pressed Stop: not again today
        state.retry_at = dt.datetime.combine(now.date() + dt.timedelta(days=1), dt.time(hour)).isoformat()
        state.last_problem = ""
    elif kind in ("", "nopicks"):
        state.last_run_day, state.tries, state.retry_at, state.needs_sign_in, state.last_problem = today, 0, "", False, ""
    elif kind in ("signin", "setup"):
        state.needs_sign_in, state.last_problem = True, message[:300]
    elif kind == "busy":
        state.retry_at = (now + dt.timedelta(minutes=BUSY_MINUTES)).isoformat()
    else:   # "network", "ratelimit", "error"
        state.tries += 1
        wait = max(RETRY_MINUTES * 60, (retry_after or 0) + 60)
        state.retry_at = (now + dt.timedelta(seconds=wait)).isoformat()
        state.last_problem = message[:300]
    return state


def signed_in_again(state: ScheduleState) -> ScheduleState:
    """You signed in: a run waiting for that can go ahead (and gets fresh tries)."""
    state.needs_sign_in, state.tries, state.retry_at, state.last_problem = False, 0, "", ""
    return state


RECHECK_MINUTES = 2


def recheck_due(state: ScheduleState, version: int, now: dt.datetime) -> bool:
    """The background re-check still has work for this version of the check, and isn't run back to back."""
    if state.recheck_version == version:
        return False
    tried = _time(state.recheck_tried)
    return tried is None or not (dt.timedelta(0) <= now - tried < dt.timedelta(minutes=RECHECK_MINUTES))


def recheck_text(state: ScheduleState, waiting: int | None = None) -> str:
    """Settings › Schedule's line about the background re-check. `waiting`: how many of the artists that pass now
    haven't been in a playlist yet (they go first in the next one); None when that isn't known."""
    if not state.recheck_checked:
        return ""
    done = "Re-checked" if state.recheck_version else "Re-checking"
    head = (f"{done} {state.recheck_checked} artist{'s' if state.recheck_checked != 1 else ''} turned away before "
            f"the human-made check improved: {state.recheck_passed} pass{'es' if state.recheck_passed == 1 else ''} now")
    passed = state.recheck_passed
    if not passed:
        return head + "."
    if waiting is None or waiting >= passed:
        return head + (" and goes first in your next playlist." if passed == 1
                       else " and go first in your next playlists.")
    if waiting <= 0:
        return head + (", and it has been in a playlist since." if passed == 1
                       else ", and they've all been in your playlists since.")
    return head + (f". {waiting} of them still go{'es' if waiting == 1 else ''} first in your next playlist; "
                   "the others have been in one already.")


def recheck_waiting(paths, today: dt.date) -> int:
    """Rescued artists that haven't been recommended since they were rescued."""
    from ..recheck import already_recommended, load_rescued
    rescued = load_rescued(paths.cache, today)
    if not rescued:
        return 0
    picked = already_recommended(paths.data / "scout_log.json")
    return sum(1 for k in rescued if k not in picked)


def plays_due(prefs, state: ScheduleState, now: dt.datetime) -> bool:
    if not prefs.play_check:
        return False
    tried = _time(state.plays_tried)
    if tried is not None and dt.timedelta(0) <= now - tried < dt.timedelta(minutes=RETRY_MINUTES):
        return False
    last = _time(state.plays_checked)
    return last is None or now - last >= dt.timedelta(hours=PLAY_CHECK_HOURS)


# ---- words for the window and the tray ----------------------------------------------------------------------
def hour_text(h: int) -> str:
    return f"{(h % 12) or 12}:00 {'AM' if h < 12 else 'PM'}"


def time_text(t: dt.datetime) -> str:
    return f"{(t.hour % 12) or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def day_text(d: dt.date, today: dt.date) -> str:
    diff = (d - today).days
    if diff == 0:
        return "Today"
    if diff == 1:
        return "Tomorrow"
    if diff == -1:
        return "Yesterday"
    return f"{d:%a}, {d:%b} {d.day}"


def when_text(t: dt.datetime, now: dt.datetime) -> str:
    return f"{day_text(t.date(), now.date())} at {time_text(t)}"


def next_text(prefs, last_day, state: ScheduleState, now: dt.datetime) -> str:
    """'Thu, Dec 17 at 9:00 AM', 'Paused', 'Only when you press Run', ..."""
    if not prefs.schedule_days:
        return "Only when you press Run"
    if prefs.schedule_paused:
        return "Paused"
    if state.needs_sign_in:
        return "Waiting for you to sign in"
    due = next_due(prefs, last_day, state, now)
    if due is None:
        return "Only when you press Run"
    if due <= now:
        return "Now" if now.date() not in (last_day, _day(state.last_run_day)) else "Tomorrow"
    return when_text(due, now)


NOT_A_TIME = ("Paused", "Only when you press Run", "Now", "Waiting for you to sign in")


def in_sentence(text: str) -> str:
    """next_text() as part of a sentence: 'on Thu, Dec 17 at 9:00 AM', 'today at 9:00 AM'; '' if it isn't a time."""
    if not text or text in NOT_A_TIME:
        return ""
    if text.startswith(("Today", "Tomorrow")):
        return text[0].lower() + text[1:]
    return "on " + text


def retry_text(again: dt.datetime | None, now: dt.datetime) -> str:
    """' It'll try again at 6:12 PM.' (later today) or ' It'll try again tomorrow at 9:00 AM.'"""
    if again is None:
        return ""
    if again.date() == now.date():
        return f" It'll try again at {time_text(again)}."
    return f" It'll try again {in_sentence(when_text(again, now))}."


def last_text(last_day: dt.date | None, now: dt.datetime) -> str:
    return day_text(last_day, now.date()) if last_day else "None yet"


def texts(prefs, paths, state: ScheduleState, now: dt.datetime | None = None) -> dict:
    """Everything the window and the tray say about the schedule."""
    now = now or dt.datetime.now()
    last = last_playlist_day(paths.data)
    waiting = recheck_waiting(paths, now.date()) if state.recheck_passed else None
    return {"last": last_text(last, now), "next": next_text(prefs, last, state, now),
            "plays": plays_text(prefs, state, now), "problem": state.last_problem,
            "recheck": recheck_text(state, waiting)}


def plays_text(prefs, state: ScheduleState, now: dt.datetime) -> str:
    if not prefs.play_check:
        return "Off"
    t = _time(state.plays_checked)
    return when_text(t, now) if t else "Not yet"
