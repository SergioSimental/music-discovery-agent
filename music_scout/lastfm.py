"""Last.fm: similar artists, artist info/tags, top tracks, and (optionally) your scrobble history."""
from __future__ import annotations

from .http import CachedClient
from .util import as_list, strip_html

BASE = "https://ws.audioscrobbler.com/2.0/"


class LastFM:
    """Optional upgrade over Deezer. Since 1 December 2026 Last.fm API keys need a Last.fm Pro subscription."""

    name = "Last.fm"
    audience_label = "Last.fm listeners"
    audience_tiers = (50_000, 5_000, 300)   # strong, decent, near-zero
    default_max_audience = 2_000_000

    def __init__(self, api_key: str, http: CachedClient):
        self.api_key = api_key
        self.http = http

    def _call(self, method: str, **params):
        data = self.http.get_json(
            BASE, params={"method": method, "api_key": self.api_key, "format": "json", **params}
        )
        if not data or "error" in data:
            return None
        return data

    def similar_artists(self, name: str, limit: int = 40) -> list[dict]:
        d = self._call("artist.getsimilar", artist=name, limit=limit, autocorrect=1)
        if not d:
            return []
        out = []
        for a in as_list(d.get("similarartists", {}).get("artist")):
            try:
                match = float(a.get("match", 0))
            except (TypeError, ValueError):
                match = 0.0
            out.append({"name": a.get("name", ""), "match": match, "mbid": a.get("mbid") or None})
        return out

    def artist_info(self, name: str) -> dict | None:
        d = self._call("artist.getinfo", artist=name, autocorrect=1)
        if not d or "artist" not in d:
            return None
        a = d["artist"]
        tags_obj = a.get("tags")
        tags = [t.get("name", "") for t in as_list(tags_obj.get("tag"))] if isinstance(tags_obj, dict) else []
        stats = a.get("stats") or {}
        try:
            listeners = int(stats.get("listeners", 0))
        except (TypeError, ValueError):
            listeners = None
        return {
            "name": a.get("name", name),
            "mbid": a.get("mbid") or None,
            "listeners": listeners,
            "tags": tags,
            "bio": strip_html((a.get("bio") or {}).get("summary", "")),
            "url": a.get("url"),
        }

    def top_tracks(self, name: str, limit: int = 8) -> list[str]:
        d = self._call("artist.gettoptracks", artist=name, limit=limit, autocorrect=1)
        if not d:
            return []
        return [t.get("name", "") for t in as_list(d.get("toptracks", {}).get("track")) if t.get("name")]

    def user_top_artists(self, user: str, limit: int = 500) -> list[str]:
        d = self._call("user.gettopartists", user=user, period="overall", limit=limit)
        if not d:
            return []
        return [a.get("name", "") for a in as_list(d.get("topartists", {}).get("artist"))]
