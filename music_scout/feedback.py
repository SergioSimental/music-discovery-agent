"""Learning from what you do with Scout playlists.

Every recommended artist is tracked in data/scout_log.json. Each run looks at your library and scores
what you did with them:

  follow the artist            +4      like any of their tracks           +3
  save one of their albums     +4      add them to one of your playlists  +3
  "+ Artist" in feedback.txt   +4      they're in your 4-week top artists +3
  played them from anywhere other than a Scout playlist     +1 per day (up to 5 days)
  played them from a Scout playlist: first play of a track +0.25, each replay of it +0.5 (up to +2 in all)
  remove a track from a Scout playlist          -3 (and the artist is never recommended again)
  "- Artist" in feedback.txt                    -3 (same)
  unlike a track you had liked                  -1
  no reaction at all 4 weeks after recommending -0.5

Points fade with age (half-life 90 days), so recent reactions count most. The total is the
artist's affinity: affinity >= 2 is a hit, affinity <= -0.5 is a miss.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

from . import safeio
from .util import norm, spotify_artist_id

# A real run's report ("scout-2026-12-07.md", "scout-2026-12-07-2.md"), not a preview,
# and each pick's heading in it: "### [Ariel Pink](https://open.spotify.com/artist/5H0Y...)".
REPORT_NAME = re.compile(r"^scout-(\d{4}-\d{2}-\d{2})(?:-\d+)?\.md$")
REPORT_PICK = re.compile(r"^### \[(.+?)\]\((https://open\.spotify\.com/artist/[^)\s]+)\)", re.M)

POINTS = {
    "follow": 4, "album": 4, "manual_plus": 4,
    "like": 3, "playlist": 3, "top": 3,
    "recent": 1,
    "removed": -3, "manual_minus": -3,
    "unliked": -1,
    "no_reaction": -0.5,
}
ALIAS_DAYS = 90   # how long another name for a Spotify artist is remembered before being re-checked
SCOUT_FIRST_PLAY, SCOUT_REPLAY, SCOUT_PLAY_CAP = 0.25, 0.5, 2.0
HALF_LIFE_DAYS = 90
RECENT_CAP = 5
NO_REACTION_DAYS = 28
HIT = 2.0
MISS = -0.5
TRACK_PLAYLISTS_DAYS = 120   # stop checking Scout playlists for removals after this long

# Learning the mainstream cutoff
CUTOFF_MIN_HITS = 10
CUTOFF_MIN_PLAYLISTS = 2
CUTOFF_MAX_DROP = 0.5        # never fall below half of the previous cutoff in one step
CUTOFF_STEP_DAYS = 7         # at most one step per week, however often the script runs

# signal name -> which part of your library shows it
STATE_SIGNALS = {"follow": "followed", "album": "albums", "like": "liked", "playlist": "playlists", "top": "top_short"}
POSITIVE = {"follow", "album", "like", "playlist", "top", "manual_plus"}
REAL_REACTIONS = {"follow", "album", "like", "playlist", "manual_plus"}   # deliberate actions, not plays


def _d(s: str) -> dt.date:
    return dt.date.fromisoformat(s[:10])


def _fade(since: str, today: dt.date) -> float:
    return 0.5 ** (max((today - _d(since)).days, 0) / HALF_LIFE_DAYS)


class LogUnreadable(RuntimeError):
    """The learning log and its backup both can't be read. Nothing is overwritten."""


class FeedbackStore:
    def __init__(self, path: Path, legacy_history: dict[str, str] | None = None):
        self.path = Path(path)
        self.recovered = None   # a message if the log had to be restored from its backup
        if self.path.exists():
            self.data = safeio.read_json(self.path)
            if not isinstance(self.data, dict) or "artists" not in self.data:
                bak = safeio.backup_path(self.path)
                self.data = safeio.read_json(bak)
                if not isinstance(self.data, dict) or "artists" not in self.data:
                    # Never start fresh here: saving would write an empty log over both files.
                    raise LogUnreadable(
                        f"The learning log {self.path} can't be read (probably a save that was interrupted), "
                        f"and neither can its backup {bak.name}. Nothing was changed. Restore one of them "
                        f"from another copy, or move both aside to start learning from scratch.")
                self.recovered = (f"The learning log couldn't be read (probably a save that was interrupted), "
                                  f"so it was restored from its backup. Reactions noted in the last run may be missing.")
        else:
            self.data = {"version": 1, "playlists": [], "artists": {}}
            for key, date in (legacy_history or {}).items():   # carry over data/history.json
                self.artist(key)["recommended"].append(date)
        for a in self.data["artists"].values():   # older logs lack the newer fields
            a.setdefault("scout_plays", {})
        if "learned_max" in self.data and "learned_max_date" not in self.data:
            # Learned before steps were limited to one a week (it could halve several times in a day):
            # start over from the default, so it comes down at the intended pace.
            del self.data["learned_max"]
        if self.data.get("version", 1) < 2:
            # Version 1 couldn't tell where a play came from, and most were Scout playlists being played
            # through. Treat those plays as Scout-playlist plays, so a listen-through doesn't make a hit.
            for a in self.data["artists"].values():
                if a["recent_days"]:
                    a["scout_plays"]["earlier plays"] = sorted(a["recent_days"])
                    a["recent_days"] = []
                    a["ever_positive"] = bool(set(a["signals"]) & POSITIVE) or len(a["scout_plays"]["earlier plays"]) >= 2
            self.data["version"] = 2
        if self.data["version"] < 3:
            # Version 2 credited a Scout-playlist play to every logged artist on the track, so a feature
            # (Goodie Mob on a Dungeon Family track) got plays meant for the artist the track was picked for.
            self.remove_wrong_play_credits()
            self.data["version"] = 3

    # ---- bookkeeping -------------------------------------------------------
    def artist(self, key: str, name: str | None = None) -> dict:
        a = self.data["artists"].setdefault(key, {
            "name": name or key, "recommended": [], "signals": {}, "recent_days": [],
            "scout_plays": {}, "removed": {}, "ever_positive": False, "audience": None,
        })
        if name:
            a["name"] = name
        return a

    def save(self) -> None:
        safeio.write_json(self.path, self.data, backup=True, indent=1, sort_keys=True)

    def last_recommended(self) -> dict[str, str]:
        return {k: max(a["recommended"]) for k, a in self.data["artists"].items() if a["recommended"]}

    def scout_playlist_ids(self) -> set[str]:
        return {p["id"] for p in self.data["playlists"]}

    # ---- Spotify artist ids: one artist, however other sites spell the name ----------
    def spotify_index(self) -> dict[str, str]:
        """Spotify artist id -> artist key, for every past pick whose id is known."""
        return {a["spotify_id"]: k for k, a in self.data["artists"].items() if a.get("spotify_id")}

    def aliases(self) -> dict[str, dict]:
        """Other names seen for a Spotify artist: {name key: {"id", "name"}}."""
        return self.data.setdefault("aliases", {})

    def add_alias(self, key: str, name: str, spotify_id: str, same_as: str = "",
                  today: dt.date | None = None) -> None:
        self.aliases()[key] = {"id": spotify_id, "name": name, "as": same_as,
                               "date": (today or dt.date.today()).isoformat()}

    def current_aliases(self, today: dt.date) -> dict[str, dict]:
        """Aliases made in the last ALIAS_DAYS days. Older ones (and ones saved without a date) are
        checked again from scratch; if the link is still solid they're remembered again."""
        return {k: a for k, a in self.aliases().items()
                if a.get("date") and 0 <= (today - _d(a["date"])).days <= ALIAS_DAYS}

    def backfill_spotify_ids(self, reports_dir: Path | None = None, searches: dict | None = None) -> int:
        """Fill in the Spotify id of past picks recorded before ids were saved. Costs no requests:
        1. your reports: each pick's heading links to its Spotify artist page. Only reports of real runs
           are read (not -preview ones), and a name only counts on a date it was really recommended.
        2. the Spotify search cache: the artists credited on the tracks each pick got.
        Returns how many ids were filled in."""
        artists, filled = self.data["artists"], 0
        if reports_dir is not None and Path(reports_dir).is_dir():
            for path in sorted(Path(reports_dir).glob("scout-*.md")):
                m = REPORT_NAME.match(path.name)
                if not m:
                    continue   # previews and other files
                try:
                    text = path.read_text(encoding="utf-8")
                except OSError:
                    continue
                for name, url in REPORT_PICK.findall(text):
                    a = artists.get(norm(name))
                    sid = spotify_artist_id(url)
                    if a is not None and sid and not a.get("spotify_id") and m.group(1) in a["recommended"]:
                        a["spotify_id"] = sid
                        filled += 1
        if searches:
            credits: dict[str, list] = {}
            for entry in searches.values():
                value = entry.get("value") if isinstance(entry, dict) else None
                for t in value if isinstance(value, list) else [value] if isinstance(value, dict) else []:
                    if isinstance(t, dict) and t.get("uri"):
                        credits[t["uri"]] = t.get("artists", [])
            uris_of: dict[str, list[str]] = {}
            for p in self.data["playlists"]:
                for t in p["tracks"]:
                    uris_of.setdefault(t["artist"], []).append(t["uri"])
            for key, uris in uris_of.items():
                a = artists.get(key)
                if a is None or a.get("spotify_id"):
                    continue
                found = [credits[u] for u in uris if u in credits]
                if not found:
                    continue
                common = set.intersection(*({c.get("id") for c in cr if c.get("id")} for cr in found))
                if len(common) > 1:   # several artists on every track: take the one whose name matches
                    named = {c["id"] for cr in found for c in cr
                             if c.get("id") in common and norm(c.get("name", "")) == key}
                    common = named
                if len(common) == 1:
                    a["spotify_id"] = common.pop()
                    filled += 1
        return filled

    def record_playlist(self, playlist_id: str, snapshot: str | None, created: dt.date, picks) -> None:
        """picks: [(artist key, artist name, audience, [track uris], Spotify artist id (optional))]"""
        tracks = []
        for key, name, audience, uris, *rest in picks:
            a = self.artist(key, name)
            a["recommended"].append(created.isoformat())
            if audience is not None:
                a["audience"] = audience
            if rest and rest[0]:
                a["spotify_id"] = rest[0]
            tracks += [{"uri": u, "artist": key} for u in uris]
        self.data["playlists"].append(
            {"id": playlist_id, "snapshot": snapshot, "created": created.isoformat(), "tracks": tracks}
        )

    def repair_names(self, names: dict[str, str]) -> None:
        """Artists carried over from history.json were stored as 'animalcollective': restore real names."""
        for key, a in self.data["artists"].items():
            if a["name"] == key and key in names:
                a["name"] = names[key]

    # ---- observing what you did -------------------------------------------------
    def observe_library(self, view: dict[str, set[str]], today: dt.date) -> None:
        """view: artist keys per library part: liked, albums, followed, playlists, top_short.
        Only parts listed in view["_fresh"] (read from Spotify this run) can add or remove a reaction.
        A part that failed, or came from last run's saved copy, leaves those reactions exactly as they were:
        a failed read must never look like you un-liking or un-following everything."""
        t = today.isoformat()
        fresh = view.get("_fresh")
        if fresh is None:   # views built without the marker: every part present counts as read
            fresh = {p for p in STATE_SIGNALS.values() if p in view}
        for key, a in self.data["artists"].items():
            sig = a["signals"]
            for name, part in STATE_SIGNALS.items():
                if part not in fresh:
                    continue
                if key in view.get(part, ()):
                    sig.setdefault(name, t)
                    a["ever_positive"] = True
                    if name == "like":
                        sig.pop("unliked", None)
                elif name in sig:
                    del sig[name]
                    if name == "like":
                        sig.setdefault("unliked", t)

    def track_owners(self) -> dict[str, str]:
        """Scout track uri -> key of the artist it was picked for."""
        return {t["uri"]: t["artist"] for p in self.data["playlists"] for t in p["tracks"]}

    def remove_wrong_play_credits(self) -> int:
        """Drop Scout-playlist plays stored under an artist other than the one the track was picked for.
        Returns how many were removed. Safe to run again: the second time finds nothing."""
        owners, removed = self.track_owners(), 0
        for key, a in self.data["artists"].items():
            for uri in [u for u in a["scout_plays"] if u in owners and owners[u] != key]:
                del a["scout_plays"][uri]
                removed += 1
        return removed

    def observe_plays(self, plays: list[dict], scout_ids: set[str], today: dt.date) -> None:
        """plays: [{uri, artists: [names], playlist: id or None, played_at}] from Spotify's recent plays.
        Plays from a Scout playlist count a little (and more when you replay a track), and only for the
        artist that track was picked for: featured artists didn't bring you to it. Plays from anywhere
        else count fully, for everyone credited, because you chose to listen."""
        owners = self.track_owners()
        for play in plays:
            from_scout = play.get("playlist") in scout_ids
            owner = owners.get(play.get("uri")) if from_scout else None
            keys = [owner] if owner else [norm(n) for n in play.get("artists", [])]
            for key in keys:
                a = self.data["artists"].get(key)
                if a is None:
                    continue
                when = (play.get("played_at") or today.isoformat())
                if from_scout:
                    seen = a["scout_plays"].setdefault(play["uri"], [])
                    if when not in seen:
                        seen.append(when)
                        seen.sort()
                        if len(seen) >= 2:
                            a["ever_positive"] = True   # came back to it: that's interest
                else:
                    self._mark_day(a, when[:10])

    def observe_recent(self, recent_keys: set[str], today: dt.date) -> None:
        """Fallback when only artist names are known (no play context): counts as plays elsewhere."""
        for key in recent_keys:
            a = self.data["artists"].get(key)
            if a is not None:
                self._mark_day(a, today.isoformat())

    @staticmethod
    def _mark_day(a: dict, day: str) -> None:
        if day not in a["recent_days"]:
            a["recent_days"] = sorted(a["recent_days"] + [day])[-10:]
            a["ever_positive"] = True

    def tracked_playlists(self, today: dt.date) -> list[dict]:
        return [p for p in self.data["playlists"]
                if not p.get("gone") and (today - _d(p["created"])).days <= TRACK_PLAYLISTS_DAYS]

    def observe_playlist(self, playlist_id: str, snapshot: str, current_uris, today: dt.date) -> int:
        """Compare a Scout playlist with what was put in it; returns how many removals are new."""
        pl = next((p for p in self.data["playlists"] if p["id"] == playlist_id), None)
        if pl is None or pl.get("snapshot") == snapshot:
            return 0
        current, new = set(current_uris), 0
        for track in pl["tracks"]:
            if track["uri"] not in current:
                removed = self.artist(track["artist"])["removed"]
                if track["uri"] not in removed:
                    removed[track["uri"]] = today.isoformat()
                    new += 1
        pl["snapshot"] = snapshot
        return new

    def forget_playlist(self, playlist_id: str) -> None:
        """You deleted a whole Scout playlist: that isn't a verdict on each track, so just stop checking it."""
        for p in self.data["playlists"]:
            if p["id"] == playlist_id:
                p["gone"] = True

    def observe_manual(self, plus: dict[str, str], minus: dict[str, str], today: dt.date) -> None:
        """From data/feedback.txt: {artist key: name} for '+' and '-' lines."""
        t = today.isoformat()
        for key, name in {**plus, **minus}.items():
            self.artist(key, name)
        for key, a in self.data["artists"].items():
            for sig, chosen in (("manual_plus", plus), ("manual_minus", minus)):
                if key in chosen:
                    a["signals"].setdefault(sig, t)
                else:
                    a["signals"].pop(sig, None)

    # ---- scoring -----------------------------------------------------------
    @staticmethod
    def scout_play_points(a: dict, today: dt.date) -> float:
        pts = 0.0
        for times in a.get("scout_plays", {}).values():
            for i, when in enumerate(times):
                pts += (SCOUT_FIRST_PLAY if i == 0 else SCOUT_REPLAY) * _fade(when, today)
        return min(pts, SCOUT_PLAY_CAP)

    def affinity(self, key: str, today: dt.date) -> float:
        a = self.data["artists"].get(key)
        if not a:
            return 0.0
        total = sum(POINTS[s] * _fade(d, today) for s, d in a["signals"].items())
        total += sum(POINTS["recent"] * _fade(d, today) for d in a["recent_days"][-RECENT_CAP:])
        total += self.scout_play_points(a, today)
        total += sum(POINTS["removed"] * _fade(d, today) for d in a["removed"].values())
        if a["recommended"] and not a["ever_positive"] and not a["removed"] and not a["signals"]:
            due = _d(min(a["recommended"])) + dt.timedelta(days=NO_REACTION_DAYS)
            if today >= due:
                total += POINTS["no_reaction"] * _fade(due.isoformat(), today)
        return round(total, 3)

    def reasons(self, key: str) -> list[str]:
        a = self.data["artists"].get(key) or {}
        out = [s.replace("_", " ") for s in a.get("signals", {})]
        if a.get("recent_days"):
            out.append(f"played on {len(a['recent_days'])} day(s)")
        plays = sum(len(v) for v in a.get("scout_plays", {}).values())
        if plays:
            out.append(f"{plays} play(s) in Scout playlists")
        if a.get("removed"):
            out.append(f"{len(a['removed'])} track(s) removed")
        return out

    def hits(self, today: dt.date) -> dict[str, tuple[str, float]]:
        out = {}
        for key, a in self.data["artists"].items():
            aff = self.affinity(key, today)
            if aff >= HIT:
                out[key] = (a["name"], aff)
        return dict(sorted(out.items(), key=lambda kv: -kv[1][1]))

    def misses(self, today: dt.date, limit: int = 30) -> dict[str, str]:
        rows = [(max(a["recommended"] or [""]), key, a["name"]) for key, a in self.data["artists"].items()
                if self.affinity(key, today) <= MISS]
        return {key: name for _, key, name in sorted(rows, reverse=True)[:limit]}

    def blocked(self) -> set[str]:
        """Artists you removed tracks of, or marked '-': never recommended again (unless marked '+')."""
        return {k for k, a in self.data["artists"].items()
                if (a["removed"] or "manual_minus" in a["signals"]) and "manual_plus" not in a["signals"]}

    def learned_max_audience(self, today: dt.date, default: int, floor: int = 50_000,
                             commit: bool = True) -> int | None:
        """Aim the mainstream cutoff at where your real hits sit, slowly.
        Needs 10+ hits you actually acted on (likes, saves, follows, playlist adds, '+'),
        from 2+ different playlists. Moves at most one step a week, and never drops by more than half
        in a step. commit=False (previews) shows what it would be without saving the step.
        Every change is recorded in learned_max_history, and self.cutoff_info explains this run's value."""
        playlists_of: dict[str, set[str]] = {}
        for p in self.data["playlists"]:
            for t in p["tracks"]:
                playlists_of.setdefault(t["artist"], set()).add(p["id"])
        strong = [k for k in self.hits(today)
                  if REAL_REACTIONS & set(self.data["artists"][k]["signals"]) and self.data["artists"][k].get("audience")]
        spanned = set().union(*(playlists_of.get(k, set()) for k in strong)) if strong else set()
        stored = self.data.get("learned_max")
        history = self.data.get("learned_max_history", [])
        info = {"default": default, "value": stored or default, "hits": len(strong), "playlists": len(spanned),
                "last_change": history[-1] if history else None, "last_date": self.data.get("learned_max_date")}
        self.cutoff_info = info

        if len(strong) < CUTOFF_MIN_HITS or len(spanned) < CUTOFF_MIN_PLAYLISTS:
            info["state"] = "waiting"
            return stored
        last_step = self.data.get("learned_max_date")
        if last_step and (today - _d(last_step)).days < CUTOFF_STEP_DAYS:
            info.update(state="holding", next_change=(_d(last_step) + dt.timedelta(days=CUTOFF_STEP_DAYS)).isoformat())
            return stored
        fans = sorted(self.data["artists"][k]["audience"] for k in strong)
        p90 = fans[min(int(len(fans) * 0.9), len(fans) - 1)]
        target = max(floor, min(default, p90 * 3))
        previous = stored or default
        learned = max(target, int(previous * CUTOFF_MAX_DROP))
        change = {"date": today.isoformat(), "from": previous, "to": learned, "hits": len(strong),
                  "playlists": len(spanned), "top_fans": p90}
        info.update(value=learned, change=change)
        if learned == previous:
            info["state"] = "steady"
        elif commit:
            self.data["learned_max"], self.data["learned_max_date"] = learned, today.isoformat()
            self.data.setdefault("learned_max_history", []).append({**change, "run": "real run"})
            info.update(state="changed", next_change=(today + dt.timedelta(days=CUTOFF_STEP_DAYS)).isoformat())
        else:
            info["state"] = "preview"
        return learned

    def cutoff_explanation(self) -> str | None:
        """One line for the report: the cutoff's value, how it got there, and when it can change next."""
        info = getattr(self, "cutoff_info", None)
        if not info:
            return None
        return explain_cutoff(info)

    def playlist_stats(self, today: dt.date, last: int = 4) -> list[dict]:
        """Each artist in a playlist lands in exactly one group, so the groups add up to the artist count."""
        out = []
        for p in [p for p in self.data["playlists"] if not p.get("gone")][-last:]:
            age = (today - _d(p["created"])).days
            artists = list(dict.fromkeys(t["artist"] for t in p["tracks"]))
            uris = {t["uri"] for t in p["tracks"]}
            row = {"created": p["created"], "age": age, "artists": len(artists), "hits": [], "some_interest": 0,
                   "removed": 0, "removed_tracks": 0, "waiting": 0, "no_interest": 0}
            for k in artists:
                a = self.data["artists"].get(k, {})
                removed_here = [u for u in a.get("removed", {}) if u in uris]
                if removed_here:
                    row["removed"] += 1
                    row["removed_tracks"] += len(removed_here)
                elif self.affinity(k, today) >= HIT:
                    row["hits"].append(a.get("name", k))
                elif a.get("ever_positive"):
                    row["some_interest"] += 1
                elif age < NO_REACTION_DAYS:
                    row["waiting"] += 1
                else:
                    row["no_interest"] += 1
            out.append(row)
        return out


def parse_feedback_file(text: str) -> tuple[dict[str, str], dict[str, str]]:
    """'+ Artist' / '- Artist' lines -> ({key: name} liked, {key: name} disliked). Last mention wins."""
    plus, minus = {}, {}
    for line in text.splitlines():
        line = line.strip()
        if len(line) < 2 or line[0] not in "+-":
            continue
        name = line[1:].strip()
        if not name:
            continue
        key = norm(name)
        (plus if line[0] == "+" else minus)[key] = name
        (minus if line[0] == "+" else plus).pop(key, None)
    return plus, minus


def _day(iso: str) -> str:
    d = _d(iso)
    return f"{d:%b} {d.day}"


def explain_cutoff(info: dict) -> str:
    value, state = info["value"], info.get("state")
    change, last = info.get("change"), info.get("last_change")
    need = (f"It adjusts once there are {CUTOFF_MIN_HITS}+ hits you acted on (likes, saves, follows, playlist adds) "
            f"from {CUTOFF_MIN_PLAYLISTS}+ playlists; so far {info['hits']} from {info['playlists']}.")

    def basis(c):
        return (f"based on {c['hits']} hits across {c['playlists']} playlists "
                f"(your bigger hits have up to about {c['top_fans']:,} fans)")

    def moved(c):
        return "lowered" if c["to"] < c["from"] else "raised"

    if state == "waiting":
        if value == info["default"]:
            return f"Mainstream cutoff: {value:,} fans (the default). {need}"
        when = f" on {_day(info['last_date'])}" if info.get("last_date") else ""
        return f"Mainstream cutoff: {value:,} fans, last changed{when}. Not adjusting right now. {need}"
    if state == "holding":
        if last:
            how = f"{moved(last).capitalize()} from {last['from']:,} on {_day(last['date'])} ({last.get('run', 'real run')}), {basis(last)}."
        else:
            how = f"Last changed on {_day(info['last_date'])}."
        return f"Mainstream cutoff: {value:,} fans. {how} Next change possible {_day(info['next_change'])}."
    if state == "changed":
        return (f"Mainstream cutoff: {moved(change)} from {change['from']:,} to {change['to']:,} fans today, "
                f"{basis(change)}. Next change possible {_day(info['next_change'])}.")
    if state == "preview":
        return (f"Mainstream cutoff: {change['to']:,} fans (preview only, not saved). A real run would "
                f"{'lower' if change['to'] < change['from'] else 'raise'} it from {change['from']:,}, {basis(change)}.")
    if state == "steady":
        return f"Mainstream cutoff: {value:,} fans, unchanged: it already matches your hits ({basis(change)})."
    return f"Mainstream cutoff: {value:,} fans."
