"""Reads your whole Spotify library fast, by remembering it between runs.

  liked songs / saved albums  Spotify lists them newest first, so we read from the top until we reach
                              something we already have. If the counts then don't add up (you removed
                              something, or re-saved an old item), that list is re-read in full.
  your playlists              each has a snapshot id that changes on every edit; unchanged ones are skipped.
  first run / full refresh    pages are fetched several at a time instead of one by one.

A full re-read happens automatically every 30 days, or on demand with --refresh-library.
Nothing is sampled or skipped: the result always covers the whole library.

Alongside names, the Spotify artist id of every artist is kept (known_artist_ids), so an artist that
other sites spell differently ("Ariel Pink's Haunted Graffiti" vs "Ariel Pink") is still recognised.
Caches from before ids were kept fill in as items are re-read: new or changed items straight away,
everything else at the next full re-read (or now, with --refresh-library).
"""
from __future__ import annotations

import datetime as dt
import json
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import safeio
from .util import norm

FULL_REFRESH_DAYS = 30
WORKERS = 2          # parallel requests during a full read: faster, while staying gentle with Spotify's limits
PAGE_PAUSE = 0.2     # seconds each worker waits before every page of a full read, to avoid bursts
MAX_SAVED = 20_000   # safety cap per list


def _paced(fn, *args):
    """A short pause before each page of a full read, so parallel workers don't burst."""
    if PAGE_PAUSE:
        time.sleep(PAGE_PAUSE)
    return fn(*args)


class Library:
    def __init__(self, spotify, cache_path: Path, today: dt.date, refresh: bool = False, log=print):
        self.sp = spotify
        self.today = today
        self.path = Path(cache_path)
        self.log = log
        self.data = {}
        self.scout_snapshots = None   # filled in when playlists are read: {Scout playlist id: snapshot}
        self.recent_events = None     # filled in when recent plays are read
        self.ids: dict[str, str] = {}  # Spotify artist id -> name, for artists read fresh this run
        loaded = {}
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                loaded = {}
        self.previous = loaded   # kept even for a full re-read: the fallback if Spotify fails on a part
        self.data = {} if refresh else dict(loaded)
        last_full = self.data.get("full_at")
        if last_full and (today - dt.date.fromisoformat(last_full)).days >= FULL_REFRESH_DAYS:
            self.data = {}
        if not self.data:
            self.data = {"full_at": today.isoformat()}

    # ---- the methods build_taste() calls -----------------------------------
    def top_artists(self, time_range: str):
        artists = self.sp.top_artists(time_range)
        for a in artists:
            if a.get("id"):
                self.ids.setdefault(a["id"], a.get("name", ""))
        return artists

    def saved_track_artists(self) -> list[str]:
        return self._saved("tracks")

    def saved_album_artists(self) -> list[str]:
        return self._saved("albums")

    def followed_artists(self) -> list[str]:
        # usually one or two requests; always read fresh, but saved as a fallback copy
        if hasattr(self.sp, "followed_credits"):
            credits = self.sp.followed_credits()
            self._remember(credits)
            names = [name for name, _ in credits]
        else:
            names = self.sp.followed_artists()
        self.data["followed"] = sorted(set(names))
        self._mark_read("followed")
        return names

    # ---- last run's copy, for when Spotify fails ---------------------------------
    def cached_artists(self, part: str):
        """(artist names, date saved) for a library part from the saved copy, or None if there's none.
        part: liked, albums, followed or playlists (recent plays aren't kept)."""
        keys = {"liked": ["tracks", "tracks_credits"], "albums": ["albums", "albums_credits"],
                "followed": ["followed"], "playlists": ["playlists"]}.get(part)
        if not keys:
            return None
        for d in (self.data, self.previous):
            if not d.get(keys[0]):
                continue
            if d is not self.data:   # a full re-read had set the copy aside: keep it for next time too
                for k in keys:
                    if k in d:
                        self.data[k] = d[k]
                if part in d.get("read_at", {}):
                    self.data.setdefault("read_at", {})[part] = d["read_at"][part]
            if part == "followed":
                names = list(d["followed"])
            elif part == "playlists":
                names = [a for pl in d["playlists"].values() for a in pl.get("artists", [])]
            else:
                names = [a for ns in d[keys[0]].values() for a in ns]
            return names, d.get("read_at", {}).get(part) or d.get("full_at")
        return None

    def _mark_read(self, part: str) -> None:
        self.data.setdefault("read_at", {})[part] = self.today.isoformat()

    def recent_artists(self) -> list[str]:
        self.recent_events = self.sp.recent_plays()   # one request; kept for learning (where each play came from)
        for play in self.recent_events:
            self._remember(play.get("credits", []))
        return [a for play in self.recent_events for a in play["artists"]]

    def known_artist_ids(self) -> dict[str, str]:
        """Spotify artist id -> name for everything in your library whose id is known."""
        ids = dict(self.ids)
        for kind in ("tracks", "albums"):
            for credits in self.data.get(f"{kind}_credits", {}).values():
                for name, i in credits:
                    if i:
                        ids.setdefault(i, name)
        for pl in self.data.get("playlists", {}).values():
            for name, i in pl.get("credits", []):
                ids.setdefault(i, name)
        return ids

    def songs(self) -> set[str]:
        """Track uris you already have, as far as Spotify shows: liked, in your own playlists, or played lately."""
        return self.saved_songs() | {e["uri"] for e in getattr(self, "recent_events", None) or () if e.get("uri")}

    def saved_songs(self) -> set[str]:
        """Track uris you liked or put in your own playlists."""
        out = {f"spotify:track:{i}" for i in self.data.get("tracks", {})}
        for pl in self.data.get("playlists", {}).values():
            out.update(pl.get("songs", ()))
        return out

    def liked_counts(self) -> dict[str, int]:
        """{artist key: how many songs of theirs you liked}."""
        return dict(Counter(k for names in self.data.get("tracks", {}).values() for k in {norm(n) for n in names}))

    def _remember(self, credits) -> None:
        for name, i in credits:
            if i:
                self.ids.setdefault(i, name)

    def playlist_artists(self) -> list[str]:
        cached = self.data.get("playlists", {})
        everything = self.sp.my_playlists()
        # This tool's own playlists are watched for your removals, not counted as "known".
        self.scout_snapshots = {pl["id"]: pl["snapshot"] for pl in everything if pl.get("scout")}
        current = [pl for pl in everything if not pl.get("scout")]
        with_songs = hasattr(self.sp, "playlist_contents")
        # A copy saved before songs were kept is read once more, so returning artists never bring a song you have.
        stale = [pl for pl in current if cached.get(pl["id"], {}).get("snapshot") != pl["snapshot"]
                 or (with_songs and "songs" not in cached[pl["id"]])]
        read = (lambda pl: self.sp.playlist_contents(pl["id"])) if with_songs else \
               (lambda pl: (self.sp.playlist_item_credits(pl["id"]), None)) if hasattr(self.sp, "playlist_item_credits") else \
               (lambda pl: ([[n, None] for n in self.sp.playlist_item_artists(pl["id"])], None))
        with ThreadPoolExecutor(WORKERS) as pool:
            fetched = dict(zip([pl["id"] for pl in stale], pool.map(lambda pl: _paced(read, pl), stale)))
        new_cache = {}
        for pl in current:   # playlists you deleted simply drop out
            if pl["id"] in fetched:
                credits, songs = fetched[pl["id"]]
                entry = {"snapshot": pl["snapshot"], "artists": sorted({n for n, _ in credits}),
                         "credits": [list(c) for c in sorted({(n, i) for n, i in credits if i})]}
                if songs is not None:
                    entry["songs"] = sorted(set(songs))
            else:
                entry = cached[pl["id"]]
            new_cache[pl["id"]] = entry
        self.data["playlists"] = new_cache
        self._mark_read("playlists")
        self.log(f"        ({len(current)} playlists, {len(stale)} new or changed since last run)")
        return [a for pl in new_cache.values() for a in pl["artists"]]

    def save(self) -> None:
        safeio.write_json(self.path, self.data)

    # ---- incremental sync for liked songs / saved albums ----------------------
    def _saved(self, kind: str) -> list[str]:
        items: dict[str, list[str]] = dict(self.data.get(kind, {}))
        credits: dict[str, list] = dict(self.data.get(f"{kind}_credits", {}))
        if items:
            total, added, added_credits = self._read_new(kind, items)
            if len(items) + len(added) == total:
                items = {**added, **items}             # newest first, like Spotify
                credits.update(added_credits)
                self.log(f"        ({len(added)} new {kind} since last run)")
            elif total > MAX_SAVED and len(items) >= MAX_SAVED and added is not None:
                # Above the cap the saved copy holds only the newest MAX_SAVED items, so the counts can't
                # match. Add what's new and keep the newest MAX_SAVED; the monthly full re-read catches
                # anything removed. (Without this, every run re-read the whole list.)
                items = dict(list({**added, **items}.items())[:MAX_SAVED])
                credits.update(added_credits)
                self.log(f"        ({len(added)} new {kind} since last run; keeping the newest {MAX_SAVED:,})")
            else:
                self.log(f"        (re-reading all {kind}: the saved copy no longer matches Spotify's count, "
                         f"{len(items) + len(added):,} vs {total:,})")
                items, credits = self._read_all(kind)   # something was removed or reordered: start over
        else:
            items, credits = self._read_all(kind)
        self.data[kind] = items
        self.data[f"{kind}_credits"] = {k: v for k, v in credits.items() if k in items}
        self._mark_read("liked" if kind == "tracks" else "albums")
        return [a for names in items.values() for a in names]

    @staticmethod
    def _split(row) -> tuple[str, list[str], list]:
        item_id, names, *rest = row     # rows carry [[name, id]] credits too (older test fakes may not)
        return item_id, names, (rest[0] if rest else [])

    def _read_new(self, kind: str, known: dict) -> tuple[int, dict, dict]:
        added, added_credits, offset, total = {}, {}, 0, 0
        while offset < MAX_SAVED:
            total, rows = self.sp.saved_page(kind, offset)
            for row in rows:
                item_id, names, credits = self._split(row)
                if item_id in known:
                    return total, added, added_credits
                added[item_id] = names
                if any(i for _, i in credits):
                    added_credits[item_id] = [c for c in credits if c[1]]
            if not rows:
                break
            offset += len(rows)
        return total, added, added_credits

    def _read_all(self, kind: str) -> tuple[dict, dict]:
        start = time.time()
        total, first = self.sp.saved_page(kind, 0)
        offsets = range(len(first), min(total, MAX_SAVED), 50) if first else []
        with ThreadPoolExecutor(WORKERS) as pool:
            pages = list(pool.map(lambda off: _paced(self.sp.saved_page, kind, off)[1], offsets))
        items, credits = {}, {}
        for rows in [first] + pages:
            for row in rows:
                item_id, names, cr = self._split(row)
                items[item_id] = names
                if any(i for _, i in cr):
                    credits[item_id] = [c for c in cr if c[1]]
        self.log(f"        (read all {len(items)} {kind} in {time.time() - start:.0f}s)")
        return items, credits
