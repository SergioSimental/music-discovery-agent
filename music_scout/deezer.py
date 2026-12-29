"""Deezer as the discovery source: related artists, fan counts and top tracks.

Deezer's catalogue API is public: no account, no key. Its limit is about 50 requests per 5 seconds;
when exceeded it answers with an error inside a normal response (code 4), which we wait out and retry.
Exposes the same methods as LastFM, so the pipeline works with either.

Answers are read carefully (see musicbrainz.py for the idea): an answer that isn't an object at all counts
as Deezer unavailable; a track or album entry holding the wrong kind of value is left out, and the release
dates of an artist note which parts were unreadable, so the AI check says so and doesn't remember a rejection.
Answers with unreadable parts are never cached.
"""
from __future__ import annotations

from collections import Counter

from .http import CachedClient, ServiceUnavailable
from .util import norm, parse_release_date

BASE = "https://api.deezer.com"


def _quota_error(data) -> bool:
    return isinstance(data, dict) and isinstance(data.get("error"), dict) and data["error"].get("code") == 4


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _items(data):
    """The 'data' list of a Deezer answer, and whether it was readable. A missing list means no items."""
    if not isinstance(data, dict) or "error" in data:
        return [], True
    items = data.get("data", [])
    return (items, True) if isinstance(items, list) else ([], False)


def _bad_track(t) -> bool:
    return (not isinstance(t, dict) or not isinstance(t.get("title"), str)
            or not (t.get("rank") is None or _number(t.get("rank")))
            or not (t.get("isrc") is None or isinstance(t.get("isrc"), str))
            or not (t.get("contributors") is None or isinstance(t.get("contributors"), list))
            or any(not isinstance(c, dict) for c in t.get("contributors") or [])
            or not (t.get("artist") is None or isinstance(t.get("artist"), dict)))


def _bad_album(a) -> bool:
    return not isinstance(a, dict) or not (a.get("release_date") is None or isinstance(a.get("release_date"), str))


def artists_readable(data) -> bool:
    items, ok = _items(data)
    return ok and all(isinstance(a, dict) and isinstance(a.get("name"), str) for a in items)


def tracks_readable(data) -> bool:
    items, ok = _items(data)
    return ok and not any(_bad_track(t) for t in items)


def albums_readable(data) -> bool:
    items, ok = _items(data)
    return ok and not any(_bad_album(a) for a in items)


class Deezer:
    name = "Deezer"
    audience_label = "Deezer fans"
    audience_tiers = (20_000, 1_000, 50)   # strong, decent, near-zero
    default_max_audience = 500_000

    def __init__(self, http: CachedClient):
        self.http = http
        self._ids: dict[str, int | None] = {}
        self._unreadable: dict[str, list[str]] = {}

    def _get(self, path: str, valid=None, **params):
        data = self.http.get_json(BASE + path, params=params or None, retry_if=_quota_error,
                                  **({"valid": valid} if valid else {}))
        if data is not None and not isinstance(data, dict):
            raise ServiceUnavailable(BASE + path, "unreadable answer")
        if not data or "error" in data:
            return None
        return data

    def unreadable_parts(self, name: str) -> list[str]:
        """Parts of Deezer's answers about this artist that held the wrong kind of value (this run)."""
        return list(self._unreadable.get(norm(name), []))

    def _flag(self, name: str, part: str) -> None:
        parts = self._unreadable.setdefault(norm(name), [])
        if part not in parts:
            parts.append(part)

    def _id_for(self, name: str) -> int | None:
        key = norm(name)
        if key not in self._ids:
            self._ids[key] = None
            res = self._get("/search/artist", valid=artists_readable, q=name, limit=10)
            for a in _items(res)[0]:
                if (isinstance(a, dict) and a.get("id") and isinstance(a.get("name"), str)
                        and norm(a["name"]) == key):
                    self._ids[key] = a["id"]
                    break
        return self._ids[key]

    def similar_artists(self, name: str, limit: int = 40) -> list[dict]:
        artist_id = self._id_for(name)
        if not artist_id:
            return []
        res = self._get(f"/artist/{artist_id}/related", valid=artists_readable, limit=limit)
        items = [a for a in _items(res)[0] if isinstance(a, dict) and isinstance(a.get("name"), str) and a["name"]]
        out = []
        for i, a in enumerate(items):
            self._ids.setdefault(norm(a["name"]), a.get("id"))
            # Deezer gives an ordered list, not a score: closest = 1.0, fading to 0.3 at the end.
            out.append({"name": a.get("name", ""), "match": 1 - 0.7 * i / max(len(items), 1), "mbid": None,
                        "source_id": a.get("id")})
        return out

    def artist_info(self, name: str) -> dict | None:
        artist_id = self._id_for(name)
        if not artist_id:
            return None
        a = self._get(f"/artist/{artist_id}",
                      valid=lambda d: not isinstance(d, dict) or "error" in d
                      or d.get("nb_fan") is None or _number(d.get("nb_fan")))
        if not a:
            return None
        fans = a.get("nb_fan")
        if fans is not None and not _number(fans):
            self._flag(name, "fan count")
            fans = None
        return {
            "name": a.get("name") if isinstance(a.get("name"), str) else name,
            "mbid": None,
            "listeners": int(fans) if fans is not None else None,
            "tags": [],
            "bio": "",
            "url": a.get("link"),
        }

    def top_tracks(self, name: str, limit: int = 8) -> list[str]:
        artist_id = self._id_for(name)
        if not artist_id:
            return []
        res = self._get(f"/artist/{artist_id}/top", valid=tracks_readable, limit=limit)
        items, _ = _items(res)
        return [t["title"] for t in items if not _bad_track(t) and t["title"]]

    def top_tracks_detail(self, name: str, limit: int = 25) -> list[dict]:
        """The artist's most played tracks on Deezer, most popular first:
        [{title, rank (play-based popularity), isrc (recording code, may be missing), own (True if a main artist), id}]"""
        artist_id = self._id_for(name)
        if not artist_id:
            return []
        res = self._get(f"/artist/{artist_id}/top", valid=tracks_readable, limit=limit)
        items, ok = _items(res)
        if not ok or any(_bad_track(t) for t in items):
            self._flag(name, "top tracks")
        out = []
        for t in items:
            if _bad_track(t):
                continue
            contributors = t.get("contributors") or []
            role = next((c.get("role") for c in contributors if c.get("id") == artist_id), None)
            own = role == "Main" if role else (t.get("artist") or {}).get("id") == artist_id
            out.append({"title": t.get("title", ""), "rank": t.get("rank") or 0, "isrc": t.get("isrc"),
                        "own": own, "id": t.get("id")})
        return out

    def track_isrc(self, track_id) -> str | None:
        t = self._get(f"/track/{track_id}")
        isrc = (t or {}).get("isrc")
        return isrc if isinstance(isrc, str) and isrc else None

    def name_for_id(self, artist_id) -> str | None:
        """The name on this Deezer artist page (and remember the page for that name, so the checks use it)."""
        if artist_id is None or not str(artist_id).isdigit():
            return None
        a = self._get(f"/artist/{artist_id}")
        name = (a or {}).get("name")
        if not isinstance(name, str) or not name.strip():
            return None
        self._ids[norm(name)] = int(artist_id)
        return name

    def artist_id(self, name: str) -> int | None:
        """The Deezer artist id for this exact name (None if Deezer has no artist called that)."""
        return self._id_for(name)

    def _albums(self, name: str, max_items: int = 300) -> list[dict]:
        artist_id = self._id_for(name)
        if not artist_id:
            return []
        albums, index = [], 0
        while index < max_items:
            res = self._get(f"/artist/{artist_id}/albums", valid=albums_readable, limit=100, index=index)
            items, ok = _items(res)
            if not ok or any(_bad_album(a) for a in items):
                self._flag(name, "release dates")
            albums += [a for a in items if not _bad_album(a)]
            if not items or not (res or {}).get("next"):
                break
            index += len(items)
        return albums

    def release_dates(self, name: str, max_items: int = 300) -> list:
        """Release dates of the artist's albums, EPs and singles, for the release-pace check."""
        return [d for d in (parse_release_date(a.get("release_date")) for a in self._albums(name, max_items)) if d]

    def release_titles(self, name: str, max_items: int = 300) -> list[str]:
        """Titles of the artist's releases (the same answers as release_dates, so no extra requests). Used to
        confirm a MusicBrainz match made on another spelling of the name."""
        return [a["title"] for a in self._albums(name, max_items) if isinstance(a.get("title"), str) and a["title"]]

    def genre_ids(self, name: str, max_items: int = 100) -> list[tuple[int, int]]:
        """[(Deezer's genre number, how many of the artist's releases have it)], most common first."""
        count: Counter = Counter()
        albums = self._albums(name, max_items)
        real = lambda g: isinstance(g, int) and not isinstance(g, bool) and g > 0     # noqa: E731
        for a in albums:
            if real(a.get("genre_id")):
                count[a["genre_id"]] += 1
        if not count:                   # not in the list: see what up to three of the releases say themselves
            for a in [a for a in albums if a.get("id")][:3]:
                found = (self._get(f"/album/{a['id']}") or {}).get("genres")
                items = found.get("data") if isinstance(found, dict) else None
                for g in items if isinstance(items, list) else []:
                    if isinstance(g, dict) and real(g.get("id")):
                        count[g["id"]] += 1
        return count.most_common(8)

    def user_top_artists(self, user: str, limit: int = 500) -> list[str]:
        return []  # only supported with Last.fm
