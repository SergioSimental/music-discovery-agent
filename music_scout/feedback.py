"""Learning from what you do with Scout playlists.

Every recommended artist is tracked in data/scout_log.json. Each run looks at your library and scores
what you did with them:

  follow the artist            +4      like any of their tracks           +3
  save one of their albums     +4      add them to one of your playlists  +3
  "+ Artist" in feedback.txt   +4      they're in your 4-week top artists +3
  played them from anywhere other than a Scout playlist     +1 per day (up to 5 days)
  played them from a Scout playlist: first play of a track +0.25, each replay of it +0.5 (up to +2 in all)
  remove a track from a Scout playlist          -3 (unless you like, save or follow them)
  "- Artist" in feedback.txt                    -3 (and the artist is never recommended again)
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
from .tracks import SongMemory
from .util import norm, spotify_artist_id

# A real run's report ("scout-2026-12-07.md", "scout-2026-12-07-2.md"), not a preview,
# and each pick's heading in it: "### [Ariel Pink](https://open.spotify.com/artist/5H0Y...)".
REPORT_NAME = re.compile(r"^scout-(\d{4}-\d{2}-\d{2})(?:-\d+)?\.md$")
# The name may contain escaped characters (\\[ \\] \\\\, see report.md), never a bare ] that would end it early.
REPORT_PICK = re.compile(r"^### \[((?:[^\]\\\n]|\\.)+)\]\((https://open\.spotify\.com/artist/[^)\s]+)\)", re.M)
# A track link in a report: [Level Select](https://open.spotify.com/track/<id>). Names are escaped by report.md().
REPORT_PLAYLIST = re.compile(r"^Playlist: https://open\.spotify\.com/playlist/([A-Za-z0-9]+)", re.M)
REPORT_TRACK = re.compile(r"\[((?:[^\]\\\n]|\\.)+)\]\(https://open\.spotify\.com/track/([A-Za-z0-9]+)\)")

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
SECOND_CHANCE_MAX = 3   # an artist you never reacted to is picked at most this many times in all
HIT = 2.0
MISS = -0.5
TRACK_PLAYLISTS_DAYS = 120   # stop checking Scout playlists for removals after this long

# signal name -> which part of your library shows it
STATE_SIGNALS = {"follow": "followed", "album": "albums", "like": "liked", "playlist": "playlists", "top": "top_short"}
POSITIVE = {"follow", "album", "like", "playlist", "top", "manual_plus"}
LIKED = POSITIVE - {"top"}      # clear actions, which count for more than removing a song; plays don't
SPLIT_TURNS = 2                 # how often a split artist comes back before Music Scout stops trying
LIKES_TO_ASK = 2                # liked songs of an artist marked "Not for me" before asking about them again
OUT_AFTER = 2                   # songs you remove, each from a different album, before the artist is out



def _d(s: str) -> dt.date:
    return dt.date.fromisoformat(s[:10])


def _fade(since: str, today: dt.date) -> float:
    return 0.5 ** (max((today - _d(since)).days, 0) / HALF_LIFE_DAYS)


def _is_date(v) -> bool:
    if not isinstance(v, str):
        return False
    try:
        dt.date.fromisoformat(v[:10])
        return True
    except ValueError:
        return False


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _dates(v) -> bool:
    return isinstance(v, list) and all(_is_date(d) for d in v)


def _date_map(v) -> bool:
    return isinstance(v, dict) and all(isinstance(k, str) and _is_date(d) for k, d in v.items())


def _valid_mark(m) -> bool:
    return m is None or (isinstance(m, dict) and _is_int(m.get("songs")) and _is_int(m.get("now"))
                         and isinstance(m.get("had"), list) and all(isinstance(s, str) for s in m["had"]))


def _valid_artist(a) -> bool:
    return (isinstance(a, dict)
            and all(k in a for k in ("name", "recommended", "signals", "removed"))   # every entry ever written has these
            and isinstance(a.get("name", ""), str)
            and _dates(a.get("recommended", []))
            and _date_map(a.get("signals", {}))
            and _date_map(a.get("removed", {}))
            and _dates(a.get("recent_days", []))
            and isinstance(a.get("scout_plays", {}), dict)
            and all(isinstance(k, str) and _dates(v) for k, v in a.get("scout_plays", {}).items())
            and (a.get("audience") is None or _is_int(a.get("audience")))
            and isinstance(a.get("ever_positive", False), bool)
            and _valid_mark(a.get("mark"))
            and (a.get("spotify_id") is None or isinstance(a.get("spotify_id"), str)))


def _valid_playlist(p) -> bool:
    return (isinstance(p, dict) and isinstance(p.get("id"), str) and _is_date(p.get("created"))
            and (p.get("snapshot") is None or isinstance(p.get("snapshot"), str))
            and isinstance(p.get("gone", False), bool)
            and isinstance(p.get("tracks", []), list)
            and all(_valid_track(t) for t in p.get("tracks", [])))


def _valid_track(t) -> bool:
    return (isinstance(t, dict) and isinstance(t.get("uri"), str) and isinstance(t.get("artist"), str)
            and isinstance(t.get("name", ""), str)
            and isinstance(t.get("artist_ids", []), list) and all(isinstance(i, str) for i in t.get("artist_ids", []))
            and all(t.get(k) is None or isinstance(t.get(k), str) for k in ("isrc", "on", "back"))
            and (t.get("kept") is None or _is_date(t["kept"])))


def _valid_alias(a) -> bool:
    return (isinstance(a, dict) and isinstance(a.get("id"), str) and isinstance(a.get("name", ""), str)
            and isinstance(a.get("as", ""), str) and (a.get("date") is None or _is_date(a.get("date"))))


def valid_log(data) -> bool:
    """The learning log has the shape Scout relies on, down to each field's type and date format. A half-written
    save isn't JSON at all, but a hand edit can be valid JSON with the wrong shape (\"artists\": 5, a date
    written as \"x\"): treat both as unreadable, so the backup is used instead of crashing mid-run."""
    if not isinstance(data, dict) or not isinstance(data.get("artists"), dict):
        return False
    if not _is_int(data.get("version", 1)):
        return False
    if not all(isinstance(k, str) and _valid_artist(a) for k, a in data["artists"].items()):
        return False
    if not isinstance(data.get("playlists", []), list) or not all(_valid_playlist(p) for p in data.get("playlists", [])):
        return False
    aliases = data.get("aliases", {})
    if not isinstance(aliases, dict) or not all(isinstance(k, str) and _valid_alias(a) for k, a in aliases.items()):
        return False
    return True


class LogUnreadable(RuntimeError):
    """The learning log and its backup both can't be read. Nothing is overwritten."""


class FeedbackStore:
    def __init__(self, path: Path, legacy_history: dict[str, str] | None = None):
        self.path = Path(path)
        self.recovered = None   # a message if the log had to be restored from its backup
        if self.path.exists():
            self.data = safeio.read_json(self.path)
            if not valid_log(self.data):
                bak = safeio.backup_path(self.path)
                self.data = safeio.read_json(bak)
                if not valid_log(self.data):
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
        for k in ("learned_max", "learned_max_date", "learned_max_history"):
            self.data.pop(k, None)       # the mainstream cutoff used to move by itself; now it's only what you set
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
        if self.data["version"] < 4:
            # Name keys changed for letters like Ø, Æ, Ł and for "The The" (they used to merge with other names).
            self.rekey_names()
            self.data["version"] = 4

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
        safeio.write_json(self.path, self.data, backup=True, backup_if=valid_log, indent=1, sort_keys=True)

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

    def song_memory(self) -> SongMemory:
        """Every song in past Scout playlists, for not picking the same song twice. Tracks recorded before titles
        were saved count by their exact track only (unless filled in by backfill_track_details)."""
        memory = SongMemory()
        for p in self.data["playlists"]:
            for t in p["tracks"]:
                ids = t.get("artist_ids") or [i for i in [self.data["artists"].get(t["artist"], {}).get("spotify_id")] if i]
                memory.add(t["uri"], t.get("name"), ids, t.get("isrc"))
        return memory

    def adopt_missing_playlists(self, reports_dir: Path | None) -> list[dt.date]:
        """Put back Scout playlists whose artists are in the log but whose playlist isn't (an early run that
        recorded its picks but not its playlist). Each is rebuilt from that run's report: its link, its date,
        and the tracks listed under each pick. A report only counts if its picks really were recommended on
        that date, so nothing unrelated is ever added. Costs no requests; the next run then checks the playlist
        like any other (removed tracks, or the whole playlist deleted). Returns the dates added."""
        if reports_dir is None or not Path(reports_dir).is_dir():
            return []
        known = {p["id"] for p in self.data["playlists"]}
        artists, added = self.data["artists"], []
        for path in sorted(Path(reports_dir).glob("scout-*.md")):
            m = REPORT_NAME.match(path.name)
            if not m:
                continue   # previews make no playlist
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            pm = REPORT_PLAYLIST.search(text)
            if not pm or pm.group(1) in known:
                continue
            day = m.group(1)
            tracks = []
            heads = list(REPORT_PICK.finditer(text))
            for i, h in enumerate(heads):
                key = norm(re.sub(r"\\(.)", r"\1", h.group(1)))
                a = artists.get(key)
                if a is None or day not in a["recommended"]:
                    continue
                section = text[h.end(): heads[i + 1].start() if i + 1 < len(heads) else len(text)]
                line = next((ln for ln in section.splitlines() if ln.startswith("- Tracks:")), "")
                for name, track_id in REPORT_TRACK.findall(line):
                    tracks.append({"uri": f"spotify:track:{track_id}", "artist": key,
                                   "name": re.sub(r"\\(.)", r"\1", name)})
            if not tracks:
                continue
            entry = {"id": pm.group(1), "snapshot": None, "created": day, "tracks": tracks, "from_report": True}
            at = next((i for i, p in enumerate(self.data["playlists"]) if p["created"] > day),
                      len(self.data["playlists"]))
            self.data["playlists"].insert(at, entry)   # kept in date order, as runs add them
            known.add(entry["id"])
            added.append(dt.date.fromisoformat(day))
        return added

    def backfill_track_details(self, reports_dir: Path | None = None, searches: dict | None = None) -> int:
        """Fill in the title and credited artists of past Scout tracks recorded before these were saved.
        Costs no requests:
        1. the Spotify search cache: each track's title, every artist credited on it, and its recording code.
        2. your reports (real runs only): each track's title; the artist is the pick it was chosen for.
        Returns how many tracks were filled in."""
        tracks = [t for p in self.data["playlists"] for t in p["tracks"] if not t.get("name")]
        if not tracks:
            return 0
        found: dict[str, dict] = {}
        for entry in (searches or {}).values():
            value = entry.get("value") if isinstance(entry, dict) else None
            for t in value if isinstance(value, list) else [value] if isinstance(value, dict) else []:
                if isinstance(t, dict) and isinstance(t.get("uri"), str) and isinstance(t.get("name"), str) and t["name"]:
                    ids = [a.get("id") for a in t.get("artists") or [] if isinstance(a, dict) and isinstance(a.get("id"), str)]
                    found[t["uri"]] = {"name": t["name"], "artist_ids": ids,
                                       **({"isrc": t["isrc"]} if isinstance(t.get("isrc"), str) and t["isrc"] else {})}
        if reports_dir is not None and Path(reports_dir).is_dir():
            for path in sorted(Path(reports_dir).glob("scout-*.md")):
                if not REPORT_NAME.match(path.name):
                    continue   # previews and other files
                try:
                    text = path.read_text(encoding="utf-8")
                except OSError:
                    continue
                for name, track_id in REPORT_TRACK.findall(text):
                    found.setdefault(f"spotify:track:{track_id}", {"name": re.sub(r"\\(.)", r"\1", name)})
        filled = 0
        for t in tracks:
            info = found.get(t["uri"])
            if not info:
                continue
            t["name"] = info["name"]
            if info.get("artist_ids"):
                t["artist_ids"] = info["artist_ids"]
            if info.get("isrc"):
                t["isrc"] = info["isrc"]
            filled += 1
        return filled

    def record_playlist(self, playlist_id: str, snapshot: str | None, created: dt.date, picks,
                        returning=()) -> None:
        """picks: [(artist key, artist name, audience, tracks, Spotify artist id (optional))]
        tracks: track uris, or track dicts {uri, name, artist_ids, isrc, on (the album)} so the song itself is remembered.
        returning: [(artist key, "split" or "hit", tracks)]: artists you've had before. Their tracks are marked, so
        they're watched like the others but don't count as recommended again."""
        tracks = []
        for key, name, audience, uris, *rest in picks:
            a = self.artist(key, name)
            a["recommended"].append(created.isoformat())
            if audience is not None:
                a["audience"] = audience
            if rest and rest[0]:
                a["spotify_id"] = rest[0]
            tracks += self._entries(key, uris)
        for key, kind, uris in returning:
            tracks += [{**t, "back": kind} for t in self._entries(key, uris)]
        self.data["playlists"].append(
            {"id": playlist_id, "snapshot": snapshot, "created": created.isoformat(), "tracks": tracks}
        )

    @staticmethod
    def _entries(key: str, uris) -> list[dict]:
        tracks = []
        for u in uris:
            if isinstance(u, dict):
                t = {"uri": u["uri"], "artist": key}
                if isinstance(u.get("name"), str) and u["name"]:
                    t["name"] = u["name"]
                ids = [i for i in u.get("artist_ids") or [] if isinstance(i, str) and i]
                if ids:
                    t["artist_ids"] = ids
                if isinstance(u.get("isrc"), str) and u["isrc"]:
                    t["isrc"] = u["isrc"]
                if isinstance(u.get("on"), str) and u["on"]:
                    t["on"] = u["on"]
                tracks.append(t)
            else:
                tracks.append({"uri": u, "artist": key})
        return tracks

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

    def rekey_names(self) -> dict[str, str]:
        """Move artists whose name now normalises to a different key (see util.norm). An artist is only moved
        when its new key is free, so nothing is ever merged by accident. Returns {old key: new key}."""
        artists, moved = self.data["artists"], {}
        for key, a in list(artists.items()):
            new = norm(a.get("name") or "")
            if new and new != key and new not in artists and new not in moved.values():
                moved[key] = new
        for old, new in moved.items():
            artists[new] = artists.pop(old)
        for p in self.data["playlists"]:
            for t in p["tracks"]:
                t["artist"] = moved.get(t["artist"], t["artist"])
        aliases = self.data.get("aliases", {})
        for old_key in list(aliases):
            new = norm(aliases[old_key].get("name") or "")
            if new and new != old_key and new not in aliases:
                aliases[new] = aliases.pop(old_key)
        return moved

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

    def observe_songs(self, saved: set[str], liked: dict[str, int], today: dt.date) -> None:
        """After observe_library and observe_manual, when your whole library was read. saved: track uris you liked or
        put in your own playlists; liked: {artist key: liked songs}. Notes which songs of returning artists you kept,
        and what you had of an artist when you marked them "Not for me" (see changed_your_mind)."""
        for p in self.data["playlists"]:
            for t in p["tracks"]:
                if t.get("back"):
                    if t["uri"] in saved:
                        t.setdefault("kept", today.isoformat())
                    else:
                        t.pop("kept", None)
        for key, a in self.data["artists"].items():
            if "manual_minus" not in a["signals"]:
                a.pop("mark", None)
                continue
            n, have = liked.get(key, 0), [s for s in ("follow", "album") if s in a["signals"]]
            was = a.get("mark") or {"songs": n, "had": have}
            # Undoing a like or a follow starts the count again from there.
            a["mark"] = {"songs": min(was["songs"], n), "had": [s for s in was["had"] if s in have], "now": n}

    def changed_your_mind(self) -> dict[str, list[str]]:
        """{artist you marked "Not for me": what you did since that clearly says otherwise}. One liked song doesn't."""
        out = {}
        for key, a in self.data["artists"].items():
            m = a.get("mark")
            if not m or "manual_minus" not in a["signals"]:
                continue
            did = [words for s, words in (("follow", "followed them"), ("album", "saved one of their albums"))
                   if s in a["signals"] and s not in m["had"]]
            if m["now"] - m["songs"] >= LIKES_TO_ASK:
                did.append(f"liked {m['now'] - m['songs']} of their songs")
            if did:
                out[key] = did
        return out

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
        if not self.liked(key):         # removing a song says nothing against an artist you like
            total += sum(POINTS["removed"] * _fade(d, today) for d in a["removed"].values())
        if a["recommended"] and not a["ever_positive"] and not a["removed"] and not a["signals"]:
            due = _d(min(a["recommended"])) + dt.timedelta(days=NO_REACTION_DAYS)
            if today >= due:
                total += POINTS["no_reaction"] * _fade(due.isoformat(), today)
        return round(total, 3)

    # ---- songs you removed ---------------------------------------------------------
    def liked(self, key: str) -> bool:
        """You liked, saved or followed them (or marked them '+'), and didn't mark them "Not for me"."""
        signals = self.data["artists"].get(key, {}).get("signals", {})
        return bool(LIKED & set(signals)) and "manual_minus" not in signals

    def _removed(self) -> dict[str, int]:
        """{artist you removed songs of and like nothing of: how many different albums they were from}. A song
        whose album isn't known counts on its own."""
        albums = {t["uri"]: t["on"] for p in self.data["playlists"] for t in p["tracks"] if t.get("on")}
        return {k: len({albums.get(u) or u for u in a["removed"]}) for k, a in self.data["artists"].items()
                if a.get("removed") and not self.liked(k)}

    def split(self) -> list[str]:
        """Artists you removed something of, but not enough to be out, and like nothing of. The one you removed a
        song of first comes first."""
        artists = self.data["artists"]
        rows = [(min(artists[k]["removed"].values()), k) for k, n in self._removed().items()
                if n < OUT_AFTER and "manual_minus" not in artists[k]["signals"]]
        return [k for _, k in sorted(rows)]

    def out(self, marked=None) -> set[str]:
        """Artists you removed songs of from two albums, and like nothing of. marked: who is "Not for me" in
        feedback.txt right now; someone you've allowed again since the last run and like isn't out."""
        artists = self.data["artists"]
        return {k for k, n in self._removed().items() if n >= OUT_AFTER
                and not (marked is not None and k not in marked and LIKED & set(artists[k]["signals"]))}

    def turns(self) -> dict[str, list[tuple[str, str]]]:
        """{artist: [(day, "split" or "hit")]}: when they came back, oldest first."""
        out: dict[str, list] = {}
        for p in self.data["playlists"]:
            for key, kind in dict.fromkeys((t["artist"], t["back"]) for t in p["tracks"] if t.get("back")):
                out.setdefault(key, []).append((p["created"], kind))
        return {k: sorted(v) for k, v in out.items()}

    def came_back(self) -> list[dict]:
        """Every time an artist came back, newest first, and what you did with those songs:
        [{key, name, day, kind, songs, kept, removed, played, last (their latest turn), tries (split turns so far)}]"""
        out, tries, latest = [], {}, {k: v[-1][0] for k, v in self.turns().items()}
        for p in sorted(self.data["playlists"], key=lambda p: p["created"]):
            mine: dict[str, list] = {}
            for t in p["tracks"]:
                if t.get("back"):
                    mine.setdefault(t["artist"], []).append(t)
            for key, tracks in mine.items():
                a, kind = self.data["artists"].get(key) or {"name": key}, tracks[0]["back"]
                tries[key] = tries.get(key, 0) + (kind == "split")
                if p.get("gone"):
                    continue
                out.append({"key": key, "name": a["name"], "day": p["created"], "playlist": p["id"], "kind": kind,
                            "songs": [t.get("name") or "a song" for t in tracks],
                            "kept": sum(1 for t in tracks if t.get("kept")),
                            "removed": sum(1 for t in tracks if t["uri"] in a.get("removed", {})),
                            "played": any(a.get("scout_plays", {}).get(t["uri"]) for t in tracks),
                            "last": latest[key] == p["created"], "tries": tries[key]})
        return sorted(out, key=lambda r: r["day"], reverse=True)

    def line(self, today: dt.date, known=()) -> list[tuple[str, str]]:
        """Who comes back next: [(artist key, "split" or "hit")]. Split artists first, in the order they became
        split; then the ones you like, longest since they were in a playlist first. A turn puts you at the back of
        the line. Nobody from the last playlist, and nobody you marked as known (keys)."""
        turns, artists = self.turns(), self.data["artists"]
        kept = [p for p in self.data["playlists"] if p["tracks"]]
        skip = {t["artist"] for t in kept[-1]["tracks"]} | set(known) if kept else set(known)
        split = []
        for k in self.split():
            mine = [day for day, kind in turns.get(k, []) if kind == "split"]
            if len(mine) < SPLIT_TURNS:
                split.append((max(mine + [min(artists[k]["removed"].values())]), k))
        liked = []
        hits = self.hits(today)
        for k in dict.fromkeys([*hits, *(k for k in artists if self.liked(k))]):
            days = artists[k]["recommended"] + [day for day, _ in turns.get(k, [])]
            if days:
                liked.append((max(days), -hits.get(k, ("", 0))[1], k))
        return [(k, kind) for kind, rows in (("split", sorted(split)), ("hit", sorted(liked)))
                for *_, k in rows if k not in skip]

    def albums_of(self, key: str) -> dict[str, int]:
        """{album: how many of its songs you removed}, for the songs you've had from an artist."""
        gone, out = self.data["artists"].get(key, {}).get("removed", {}), {}
        songs = {t["uri"]: t["on"] for p in self.data["playlists"] for t in p["tracks"] if t["artist"] == key and t.get("on")}
        for uri, album in songs.items():
            out[album] = out.get(album, 0) + (uri in gone)
        return out

    def why_back(self, key: str, kind: str) -> str:
        """'You removed Fortress and kept Loro' or 'You liked a track on Dec 9'."""
        a = self.data["artists"][key]
        if kind == "split":
            gone = self.song_names(a["removed"])
            kept = self.song_names(dict.fromkeys(t["uri"] for p in self.data["playlists"] for t in p["tracks"]
                                                 if t["artist"] == key and t["uri"] not in a["removed"]))
            return f"You removed {' and '.join(gone) or 'a song'}" + (f" and kept {' and '.join(kept[:2])}" if kept else "")
        said = {"like": "liked a song", "album": "saved an album", "follow": "followed them",
                "playlist": "added a song to a playlist", "manual_plus": "marked them as liked"}
        for s, words in said.items():
            if s in a["signals"]:
                d = _d(a["signals"][s])
                return f"You {words} on {d:%b} {d.day}"
        return "You kept playing them"

    def fill_albums(self, spotify, limit: int = 40, key: str | None = None) -> int:
        """Look up the album of removed songs recorded before albums were saved: one request each, only once.
        key: of every song you've had from this artist instead."""
        artists = self.data["artists"]
        removed = {u for k in self._removed() if "manual_minus" not in artists[k]["signals"] for u in artists[k]["removed"]}
        todo = [t for p in self.data["playlists"] for t in p["tracks"]
                if (t["artist"] == key if key else t["uri"] in removed) and "on" not in t]
        for t in todo[:limit]:
            t.pop("album", None)        # an early version kept Spotify's id here
            t["on"] = spotify.track_album(t["uri"]) or ""
        return len(todo[:limit])

    def song_names(self, uris) -> list[str]:
        names = {t["uri"]: t.get("name") for p in self.data["playlists"] for t in p["tracks"]}
        return [names[u] for u in uris if names.get(u)]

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
            if "manual_minus" in a["signals"] or (a["removed"] and not self.liked(key)):
                continue      # what you said or removed comes before how much you played them
            aff = self.affinity(key, today)
            if aff >= HIT:
                out[key] = (a["name"], aff)
        return dict(sorted(out.items(), key=lambda kv: -kv[1][1]))

    def misses(self, today: dt.date, limit: int = 30, known=()) -> dict[str, str]:
        """Artists that didn't work for you: similar ones rank lower. A removed track alone doesn't say why, so it
        only counts once you've said "Not for me" (a '-' line in feedback.txt). known: keys of artists you already
        know; removing one of those says nothing about your taste."""
        rows = [(max(a["recommended"] or [""]), key, a["name"]) for key, a in self.data["artists"].items()
                if self.affinity(key, today) <= MISS and key not in known
                and (not a["removed"] or "manual_minus" in a["signals"])]
        return {key: name for _, key, name in sorted(rows, reverse=True)[:limit]}

    def second_chances(self, today: dt.date, min_days: int = 7, max_times: int = SECOND_CHANCE_MAX) -> list[dict]:
        """Earlier picks you never reacted to (no like, follow, save, replay, play elsewhere or removal), picked at
        least `min_days` ago: they may come back when a playlist would otherwise be short. Each artist comes back
        at most max_times - 1 times. You played their song (once, from a Scout playlist): a different song next
        time. You never played it: the same song, since you haven't heard it yet.
        Oldest first. [{key, name, played, tracks, spotify_id, why}]"""
        out = []
        for key, a in self.data["artists"].items():
            rec = sorted(a["recommended"])
            if not rec or len(rec) >= max_times:
                continue
            if a["removed"] or a["signals"] or a.get("ever_positive") or a.get("recent_days"):
                continue
            last = _d(rec[-1])
            if (today - last).days < min_days:
                continue
            played = any(a.get("scout_plays", {}).values())
            tracks = []
            for p in self.data["playlists"]:
                mine = [t for t in p["tracks"] if t["artist"] == key]
                if mine and p["created"] == rec[-1]:
                    tracks = mine
            tracks = [{"uri": t["uri"], "name": t.get("name") or "", "role": "own",
                       "url": f"https://open.spotify.com/track/{t['uri'].rsplit(':', 1)[-1]}",
                       **({"artist_ids": t["artist_ids"]} if t.get("artist_ids") else {}),
                       **({"isrc": t["isrc"]} if t.get("isrc") else {})} for t in tracks]
            when = f"{last:%b} {last.day}"
            why = (f"picked {when}; you played it but didn't react, so here's a different song" if played
                   else f"picked {when}; you hadn't played it yet, so it's the same song again")
            out.append({"key": key, "name": a["name"], "played": played, "tracks": [t for t in tracks if t["name"]]
                        or tracks, "spotify_id": a.get("spotify_id"), "why": why, "last": rec[-1]})
        out.sort(key=lambda x: x["last"])
        return out

    def blocked(self) -> set[str]:
        """Artists never picked as someone new: marked '-', out, or split."""
        return {k for k, a in self.data["artists"].items()
                if "manual_minus" in a["signals"] or (a["removed"] and not self.liked(k))}

    def playlist_stats(self, today: dt.date, last: int = 4) -> list[dict]:
        """Each artist in a playlist lands in exactly one group, so the groups add up to the artist count.
        heard: you played a song from the playlist, and nothing since. unheard: no play recorded (Spotify doesn't
        report a song you skip quickly). removed: you removed a song and like none of theirs, or marked them
        "Not for me"."""
        out, hits = [], self.hits(today)
        for p in [p for p in self.data["playlists"] if not p.get("gone")][-last:]:
            age = (today - _d(p["created"])).days
            artists = list(dict.fromkeys(t["artist"] for t in p["tracks"] if not t.get("back")))
            uris = {t["uri"] for t in p["tracks"]}
            row = {"created": p["created"], "age": age, "artists": len(artists), "hits": [], "some_interest": 0,
                   "removed": 0, "removed_tracks": 0, "removed_liked": 0, "heard": 0, "unheard": 0}
            for k in artists:
                a = self.data["artists"].get(k, {})
                removed_here = [u for u in a.get("removed", {}) if u in uris]
                liked = self.liked(k)
                if liked:
                    row["removed_liked"] += len(removed_here)
                if (removed_here and not liked) or "manual_minus" in a.get("signals", {}):
                    row["removed"] += 1
                    row["removed_tracks"] += len(removed_here)
                elif k in hits:
                    row["hits"].append(a.get("name", k))
                elif a.get("ever_positive"):
                    row["some_interest"] += 1
                elif any(a.get("scout_plays", {}).values()):
                    row["heard"] += 1
                else:
                    row["unheard"] += 1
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
