"""The app's own preferences, in app.json in the Music Scout folder: run options, appearance, saved themes and
the window size. No secrets. The command line doesn't read this file; it keeps its own options.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path

from .. import safeio
from ..runner import RunOptions
from .theme import Appearance

MAX_THEMES = 50
SCHEDULE_DAYS = (0, 1, 3, 7)   # the choices the setup wizard and Settings offer
SCHEDULE_HOURS = range(5, 24)  # "At": 5:00 AM to 11:00 PM
CLOSE_ACTIONS = ("ask", "tray", "quit")   # what closing the window does

# Run options the app lets you change, with their allowed range.
RUN_LIMITS = {"artists": (5, 50), "tracks_per_artist": (1, 5), "returning": (0, 20), "returning_tracks": (1, 3), "seeds": (5, 50), "repeat_after_days": (30, 720),
              "balance": (0, 100)}


@dataclass
class AppPrefs:
    run: RunOptions = field(default_factory=RunOptions)
    appearance: Appearance = field(default_factory=Appearance)
    themes: list[tuple[str, Appearance]] = field(default_factory=list)
    window: tuple[int, int] = (1280, 820)
    schedule_days: int = 0          # 0: only when you press Run; else a new playlist every N days (phase 4 runs it)
    start_at_login: bool = False
    setup_done: bool = False        # the setup wizard was finished (or the app was set up before it existed)
    schedule_hour: int = 9          # scheduled playlists are made at (or after) this hour
    schedule_paused: bool = False   # paused from the tray or Settings
    close_action: str = "ask"       # "ask", "tray" (keep running in the tray) or "quit"
    play_check: bool = True         # note recent plays once a day while running in the tray
    tray_tip_shown: bool = False    # "still running in the tray" was shown once
    check_updates: bool = True      # once a day, ask GitHub whether there's a newer version (updates.py)

    @classmethod
    def load(cls, path: Path) -> "AppPrefs":
        raw = safeio.read_json(Path(path), default={})
        if not isinstance(raw, dict):
            return cls()
        p = cls()
        r = raw.get("run")
        if isinstance(r, dict):
            vals = {}
            for k, (lo, hi) in RUN_LIMITS.items():
                v = r.get(k)
                if isinstance(v, int) and not isinstance(v, bool):
                    vals[k] = min(hi, max(lo, v))
            if "artists" in vals and "returning" not in r:       # saved before artists came back: same length overall
                vals["artists"] = max(5, vals["artists"] - p.run.returning)
            v = r.get("max_listeners")
            if v is None or (isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 1_000_000_000):
                vals["max_listeners"] = v
            for k in ("include_unverified", "public"):
                if isinstance(r.get(k), bool):
                    vals[k] = r[k]
            p.run = replace(p.run, **vals)
        p.appearance = Appearance.from_dict(raw.get("appearance"))
        themes = raw.get("themes")
        if isinstance(themes, list):
            for t in themes[:MAX_THEMES]:
                if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"].strip():
                    p.themes.append((t["name"].strip()[:60], Appearance.from_dict(t.get("appearance"))))
        d = raw.get("schedule_days")
        if isinstance(d, int) and not isinstance(d, bool) and d in SCHEDULE_DAYS:
            p.schedule_days = d
        h = raw.get("schedule_hour")
        if isinstance(h, int) and not isinstance(h, bool) and h in SCHEDULE_HOURS:
            p.schedule_hour = h
        if raw.get("close_action") in CLOSE_ACTIONS:
            p.close_action = raw["close_action"]
        for k in ("start_at_login", "setup_done", "schedule_paused", "play_check", "tray_tip_shown", "check_updates"):
            if isinstance(raw.get(k), bool):
                setattr(p, k, raw[k])
        w = raw.get("window")
        if (isinstance(w, list) and len(w) == 2 and all(isinstance(x, int) and not isinstance(x, bool) for x in w)):
            p.window = (min(5000, max(800, w[0])), min(4000, max(560, w[1])))
        return p

    def save(self, path: Path) -> None:
        r = self.run
        data = {
            "run": {"artists": r.artists, "tracks_per_artist": r.tracks_per_artist, "returning": r.returning,
                    "returning_tracks": r.returning_tracks, "seeds": r.seeds,
                    "repeat_after_days": r.repeat_after_days, "balance": r.balance, "max_listeners": r.max_listeners,
                    "include_unverified": r.include_unverified, "public": r.public},
            "appearance": self.appearance.to_dict(),
            "themes": [{"name": n, "appearance": a.to_dict()} for n, a in self.themes[:MAX_THEMES]],
            "window": list(self.window),
            "schedule_days": self.schedule_days,
            "start_at_login": self.start_at_login,
            "setup_done": self.setup_done,
            "schedule_hour": self.schedule_hour,
            "schedule_paused": self.schedule_paused,
            "close_action": self.close_action,
            "play_check": self.play_check,
            "tray_tip_shown": self.tray_tip_shown,
            "check_updates": self.check_updates,
        }
        safeio.write_json(Path(path), data, indent=1, sort_keys=True)
