"""Learning from what you do with Scout playlists.

Every recommended artist is tracked in data/scout_log.json. Each run looks at your library and scores
what you did with them:

  follow the artist            +4      like any of their tracks           +3
  save one of their albums     +4      add them to one of your playlists  +3
  "+ Artist" in feedback.txt   +4      they're in your 4-week top artists +3
  seen in your recent plays    +1 per day (counts up to 5 days)
  remove a track from a Scout playlist          -3 (and the artist is never recommended again)
  "- Artist" in feedback.txt                    -3 (same)
  unlike a track you had liked                  -1
  no reaction at all 4 weeks after recommending -0.5

Points fade with age (half-life 90 days), so recent reactions count most. The total is the
artist's affinity:  affinity >= 2 is a hit, affinity <= -0.5 is a miss.
Hits become extra seeds; candidates near hits get a boost, candidates near misses a small penalty.
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from .util import norm

POINTS = {
    "follow": 4, "album": 4, "manual_plus": 4,
    "like": 3, "playlist": 3, "top": 3,
    "recent": 1,
    "removed": -3, "manual_minus": -3,
    "unliked": -1,
    "no_reaction": -0.5,
}
HALF_LIFE_DAYS = 90
RECENT_CAP = 5
NO_REACTION_DAYS = 28
HIT = 2.0
MISS = -0.5
TRACK_PLAYLISTS_DAYS = 120   # stop checking Scout playlists for removals after this long

# signal name -> which part of your library shows it
STATE_SIGNALS = {"follow": "followed", "album": "albums", "like": "liked", "playlist": "playlists", "top": "top_short"}
POSITIVE = {"follow", "album", "like", "playlist", "top", "manual_plus"}


def _d(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def _fade(since: str, today: dt.date) -> float:
    return 0.5 ** (max((today - _d(since)).days, 0) / HALF_LIFE_DAYS)


class FeedbackStore:
    def __init__(self, path: Path, legacy_history: dict[str, str] | None = None):
        self.path = Path(path)
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        else:
            self.data = {"version": 1, "playlists": [], "artists": {}}
            for key, date in (legacy_history or {}).items():   # carry over data/history.json
                self.artist(key)["recommended"].append(date)

    # ---- bookkeeping -------------------------------------------------------
    def artist(self, key: str, name: str | None = None) -> dict:
        a = self.data["artists"].setdefault(key, {
            "name": name or key, "recommended": [], "signals": {}, "recent_days": [],
            "removed": {}, "ever_positive": False, "audience": None,
        })
        if name:
            a["name"] = name
        return a

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=1, sort_keys=True), encoding="utf-8")

    def last_recommended(self) -> dict[str, str]:
        return {k: max(a["recommended"]) for k, a in self.data["artists"].items() if a["recommended"]}

    def record_playlist(self, playlist_id: str, snapshot: str | None, created: dt.date, picks) -> None:
        """picks: [(artist key, artist name, audience, [track uris])]"""
        tracks = []
        for key, name, audience, uris in picks:
            a = self.artist(key, name)
            a["recommended"].append(created.isoformat())
            if audience is not None:
                a["audience"] = audience
            tracks += [{"uri": u, "artist": key} for u in uris]
        self.data["playlists"].append(
            {"id": playlist_id, "snapshot": snapshot, "created": created.isoformat(), "tracks": tracks}
        )

    # ---- observing what you did -------------------------------------------------
    def observe_library(self, view: dict[str, set[str]], today: dt.date) -> None:
        """view: artist keys per library part: liked, albums, followed, playlists, top_short, recent."""
        t = today.isoformat()
        for key, a in self.data["artists"].items():
            sig = a["signals"]
            for name, part in STATE_SIGNALS.items():
                if key in view.get(part, ()):
                    sig.setdefault(name, t)
                    a["ever_positive"] = True
                    if name == "like":
                        sig.pop("unliked", None)
                elif name in sig:
                    del sig[name]
                    if name == "like":
                        sig.setdefault("unliked", t)
        self.observe_recent(view.get("recent", set()), today)

    def observe_recent(self, recent_keys: set[str], today: dt.date) -> None:
        t = today.isoformat()
        for key in recent_keys:
            a = self.data["artists"].get(key)
            if a is not None and t not in a["recent_days"]:
                a["recent_days"] = sorted(a["recent_days"] + [t])[-10:]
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
    def affinity(self, key: str, today: dt.date) -> float:
        a = self.data["artists"].get(key)
        if not a:
            return 0.0
        total = sum(POINTS[s] * _fade(d, today) for s, d in a["signals"].items())
        total += sum(POINTS["recent"] * _fade(d, today) for d in a["recent_days"][-RECENT_CAP:])
        total += sum(POINTS["removed"] * _fade(d, today) for d in a["removed"].values())
        if a["recommended"] and not a["ever_positive"] and not a["removed"] and not a["signals"]:
            first = _d(min(a["recommended"]))
            due = first + dt.timedelta(days=NO_REACTION_DAYS)
            if today >= due:
                total += POINTS["no_reaction"] * _fade(due.isoformat(), today)
        return round(total, 3)

    def reasons(self, key: str) -> list[str]:
        a = self.data["artists"].get(key) or {}
        out = [s.replace("_", " ") for s in a.get("signals", {})]
        if a.get("recent_days"):
            out.append(f"played on {len(a['recent_days'])} day(s)")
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

    def suggested_max_audience(self, today: dt.date, default: int, floor: int = 50_000) -> int | None:
        """Once you have 5+ hits with known fan counts, aim the mainstream cutoff at where they sit."""
        fans = sorted(self.data["artists"][k]["audience"] for k in self.hits(today)
                      if self.data["artists"][k].get("audience"))
        if len(fans) < 5:
            return None
        p90 = fans[min(int(len(fans) * 0.9), len(fans) - 1)]
        return max(floor, min(default, p90 * 3))

    def playlist_stats(self, today: dt.date, last: int = 4) -> list[dict]:
        out = []
        for p in [p for p in self.data["playlists"] if not p.get("gone")][-last:]:
            artists = list(dict.fromkeys(t["artist"] for t in p["tracks"]))
            removed = sum(1 for t in p["tracks"] if t["uri"] in self.data["artists"].get(t["artist"], {}).get("removed", {}))
            hits = [self.data["artists"][k]["name"] for k in artists if self.affinity(k, today) >= HIT]
            reacted = [k for k in artists if self.data["artists"].get(k, {}).get("ever_positive")
                       or self.data["artists"].get(k, {}).get("removed")]
            out.append({
                "created": p["created"], "artists": len(artists), "tracks": len(p["tracks"]),
                "hits": hits, "removed": removed, "no_reaction": len(artists) - len(reacted),
            })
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
