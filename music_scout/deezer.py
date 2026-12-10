"""Deezer as the discovery source: related artists, fan counts and top tracks.

Deezer's catalogue API is public: no account, no key. Its limit is about 50 requests per 5 seconds;
when exceeded it answers with an error inside a normal response (code 4), which we wait out and retry.
Exposes the same methods as LastFM, so the pipeline works with either.
"""
from __future__ import annotations

from .http import CachedClient
from .util import norm, parse_release_date

BASE = "https://api.deezer.com"


def _quota_error(data) -> bool:
    return isinstance(data, dict) and isinstance(data.get("error"), dict) and data["error"].get("code") == 4


class Deezer:
    name = "Deezer"
    audience_label = "Deezer fans"
    audience_tiers = (20_000, 1_000, 50)   # strong, decent, near-zero
    default_max_audience = 1_000_000

    def __init__(self, http: CachedClient):
        self.http = http
        self._ids: dict[str, int | None] = {}

    def _get(self, path: str, **params):
        data = self.http.get_json(BASE + path, params=params or None, retry_if=_quota_error)
        if not data or "error" in data:
            return None
        return data

    def _id_for(self, name: str) -> int | None:
        key = norm(name)
        if key not in self._ids:
            self._ids[key] = None
            res = self._get("/search/artist", q=name, limit=10)
            for a in (res or {}).get("data") or []:
                if isinstance(a, dict) and a.get("id") and norm(a.get("name") or "") == key:
                    self._ids[key] = a["id"]
                    break
        return self._ids[key]

    def similar_artists(self, name: str, limit: int = 40) -> list[dict]:
        artist_id = self._id_for(name)
        if not artist_id:
            return []
        res = self._get(f"/artist/{artist_id}/related", limit=limit)
        items = [a for a in ((res or {}).get("data") or []) if isinstance(a, dict) and a.get("name")]
        out = []
        for i, a in enumerate(items):
            self._ids.setdefault(norm(a["name"]), a.get("id"))
            # Deezer gives an ordered list, not a score: closest = 1.0, fading to 0.3 at the end.
            out.append({"name": a.get("name", ""), "match": 1 - 0.7 * i / max(len(items), 1), "mbid": None})
        return out

    def artist_info(self, name: str) -> dict | None:
        artist_id = self._id_for(name)
        if not artist_id:
            return None
        a = self._get(f"/artist/{artist_id}")
        if not a:
            return None
        return {
            "name": a.get("name", name),
            "mbid": None,
            "listeners": a.get("nb_fan"),
            "tags": [],
            "bio": "",
            "url": a.get("link"),
        }

    def top_tracks(self, name: str, limit: int = 8) -> list[str]:
        artist_id = self._id_for(name)
        if not artist_id:
            return []
        res = self._get(f"/artist/{artist_id}/top", limit=limit)
        return [t["title"] for t in (res or {}).get("data", []) if t.get("title")]

    def top_tracks_detail(self, name: str, limit: int = 25) -> list[dict]:
        """The artist's most played tracks on Deezer, most popular first:
        [{title, rank (play-based popularity), isrc (recording code, may be missing), own (True if a main artist), id}]"""
        artist_id = self._id_for(name)
        if not artist_id:
            return []
        res = self._get(f"/artist/{artist_id}/top", limit=limit)
        out = []
        for t in (res or {}).get("data", []):
            contributors = t.get("contributors") or []
            role = next((c.get("role") for c in contributors if c.get("id") == artist_id), None)
            own = role == "Main" if role else (t.get("artist") or {}).get("id") == artist_id
            out.append({"title": t.get("title", ""), "rank": t.get("rank") or 0, "isrc": t.get("isrc"),
                        "own": own, "id": t.get("id")})
        return out

    def track_isrc(self, track_id) -> str | None:
        t = self._get(f"/track/{track_id}")
        return (t or {}).get("isrc")

    def release_dates(self, name: str, max_items: int = 300) -> list:
        """Release dates of the artist's albums, EPs and singles, for the release-pace check."""
        artist_id = self._id_for(name)
        if not artist_id:
            return []
        dates, index = [], 0
        while index < max_items:
            res = self._get(f"/artist/{artist_id}/albums", limit=100, index=index)
            items = (res or {}).get("data", [])
            dates += [d for d in (parse_release_date(a.get("release_date")) for a in items) if d]
            if not items or not (res or {}).get("next"):
                break
            index += len(items)
        return dates

    def user_top_artists(self, user: str, limit: int = 500) -> list[str]:
        return []  # only supported with Last.fm
