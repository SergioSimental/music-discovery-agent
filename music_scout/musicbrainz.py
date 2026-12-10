"""MusicBrainz: an independent, human-curated record of whether an artist really exists.

MusicBrainz asks for at most 1 request per second and a descriptive User-Agent; CachedClient handles both.
"""
from __future__ import annotations

import re

from .http import CachedClient
from .util import norm, year_of

BASE = "https://musicbrainz.org/ws/2/"
SPOTIFY_ARTIST_RE = re.compile(r"open\.spotify\.com/artist/([A-Za-z0-9]+)")
WIKIDATA_RE = re.compile(r"wikidata\.org/wiki/(Q\d+)")
DISCOGS_RE = re.compile(r"discogs\.com/artist/(\d+)")


class MusicBrainz:
    def __init__(self, http: CachedClient):
        self.http = http

    def _lookup(self, mbid: str) -> dict | None:
        return self.http.get_json(f"{BASE}artist/{mbid}", params={"inc": "url-rels+release-groups", "fmt": "json"})

    def artist(self, name: str, mbid: str | None = None) -> dict | None:
        """Return a summary of the artist, or None if MusicBrainz has no confident match."""
        data = self._lookup(mbid) if mbid else None
        if data and norm(data.get("name", "")) != norm(name):
            data = None  # stale or wrong MBID from Last.fm; fall back to search
        if not data:
            escaped = name.replace("\\", "\\\\").replace('"', '\\"')
            res = self.http.get_json(
                f"{BASE}artist/", params={"query": f'artist:"{escaped}"', "fmt": "json", "limit": 5}
            )
            match = next(
                (a for a in (res or {}).get("artists", [])
                 if int(a.get("score", 0)) >= 90 and norm(a.get("name", "")) == norm(name)),
                None,
            )
            if not match:
                return None
            data = self._lookup(match["id"])
            if not data:
                return None
        return summarize(data)


def summarize(a: dict) -> dict:
    urls = [r for r in a.get("relations", []) if r.get("target-type") == "url"]
    spotify_ids, wikidata, discogs = [], None, None
    for r in urls:
        resource = (r.get("url") or {}).get("resource", "")
        if m := SPOTIFY_ARTIST_RE.search(resource):
            spotify_ids.append(m.group(1))
        if (m := WIKIDATA_RE.search(resource)) and not wikidata:
            wikidata = m.group(1)
        if (m := DISCOGS_RE.search(resource)) and not discogs:
            discogs = m.group(1)
    years = [year_of(rg.get("first-release-date")) for rg in a.get("release-groups", [])]
    return {
        "id": a.get("id"),
        "name": a.get("name"),
        "type": a.get("type"),
        "country": a.get("country"),
        "begin": (a.get("life-span") or {}).get("begin"),
        "url_types": sorted({r.get("type") for r in urls if r.get("type")}),
        "release_years": sorted(y for y in years if y),
        "spotify_ids": spotify_ids,
        "wikidata": wikidata,
        "discogs": discogs,
    }
