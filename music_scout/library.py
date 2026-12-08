"""Reads your whole Spotify library fast, by remembering it between runs.

  liked songs / saved albums  Spotify lists them newest first, so we read from the top until we reach
                              something we already have. If the counts then don't add up (you removed
                              something, or re-saved an old item), that list is re-read in full.
  your playlists              each has a snapshot id that changes on every edit; unchanged ones are skipped.
  first run / full refresh    pages are fetched several at a time instead of one by one.

A full re-read happens automatically every 30 days, or on demand with --refresh-library.
Nothing is sampled or skipped: the result always covers the whole library.
"""
from __future__ import annotations

import datetime as dt
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

FULL_REFRESH_DAYS = 30
WORKERS = 3          # parallel requests: faster, while staying gentle with Spotify's limits
MAX_SAVED = 20_000   # safety cap per list


class Library:
    def __init__(self, spotify, cache_path: Path, today: dt.date, refresh: bool = False, log=print):
        self.sp = spotify
        self.path = Path(cache_path)
        self.log = log
        self.data = {}
        self.scout_snapshots = None   # filled in when playlists are read: {Scout playlist id: snapshot}
        if self.path.exists() and not refresh:
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self.data = {}
        last_full = self.data.get("full_at")
        if last_full and (today - dt.date.fromisoformat(last_full)).days >= FULL_REFRESH_DAYS:
            self.data = {}
        if not self.data:
            self.data = {"full_at": today.isoformat()}

    # ---- the methods build_taste() calls -----------------------------------
    def top_artists(self, time_range: str):
        return self.sp.top_artists(time_range)

    def saved_track_artists(self) -> list[str]:
        return self._saved("tracks")

    def saved_album_artists(self) -> list[str]:
        return self._saved("albums")

    def followed_artists(self) -> list[str]:
        return self.sp.followed_artists()    # usually one or two requests; always read fresh

    def recent_artists(self) -> list[str]:
        return self.sp.recent_artists()      # one request

    def playlist_artists(self) -> list[str]:
        cached = self.data.get("playlists", {})
        everything = self.sp.my_playlists()
        # This tool's own playlists are watched for your removals, not counted as "known".
        self.scout_snapshots = {pl["id"]: pl["snapshot"] for pl in everything if pl.get("scout")}
        current = [pl for pl in everything if not pl.get("scout")]
        stale = [pl for pl in current if cached.get(pl["id"], {}).get("snapshot") != pl["snapshot"]]
        with ThreadPoolExecutor(WORKERS) as pool:
            fetched = dict(zip([pl["id"] for pl in stale], pool.map(lambda pl: self.sp.playlist_item_artists(pl["id"]), stale)))
        new_cache = {}
        for pl in current:   # playlists you deleted simply drop out
            artists = fetched[pl["id"]] if pl["id"] in fetched else cached[pl["id"]]["artists"]
            new_cache[pl["id"]] = {"snapshot": pl["snapshot"], "artists": sorted(set(artists))}
        self.data["playlists"] = new_cache
        self.log(f"        ({len(current)} playlists, {len(stale)} new or changed since last run)")
        return [a for pl in new_cache.values() for a in pl["artists"]]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data), encoding="utf-8")

    # ---- incremental sync for liked songs / saved albums ----------------------
    def _saved(self, kind: str) -> list[str]:
        items: dict[str, list[str]] = dict(self.data.get(kind, {}))
        if items:
            total, added = self._read_new(kind, items)
            if len(items) + len(added) == total:
                items.update(added)
                self.log(f"        ({len(added)} new {kind} since last run)")
            else:
                items = self._read_all(kind)   # something was removed or reordered: start over
        else:
            items = self._read_all(kind)
        self.data[kind] = items
        return [a for names in items.values() for a in names]

    def _read_new(self, kind: str, known: dict) -> tuple[int, dict]:
        added, offset, total = {}, 0, 0
        while offset < MAX_SAVED:
            total, rows = self.sp.saved_page(kind, offset)
            for item_id, names in rows:
                if item_id in known:
                    return total, added
                added[item_id] = names
            if not rows:
                break
            offset += len(rows)
        return total, added

    def _read_all(self, kind: str) -> dict:
        start = time.time()
        total, first = self.sp.saved_page(kind, 0)
        offsets = range(len(first), min(total, MAX_SAVED), 50) if first else []
        with ThreadPoolExecutor(WORKERS) as pool:
            pages = list(pool.map(lambda off: self.sp.saved_page(kind, off)[1], offsets))
        items = dict(first)
        for rows in pages:
            items.update(rows)
        self.log(f"        (read all {len(items)} {kind} in {time.time() - start:.0f}s)")
        return items
