"""MusicBrainz: an independent, human-curated record of whether an artist really exists.

MusicBrainz asks for at most 1 request per second and a descriptive User-Agent; CachedClient handles both.

Answers are read carefully. Missing or empty fields are normal (MusicBrainz sends null for an unknown
country or start date, and empty lists for artists without links or releases): they just mean no evidence.
A field that is there but holds the wrong kind of value is "unreadable":
  - the whole answer wrong (not an object, or no artist id or name) -> treated as MusicBrainz unavailable
  - some parts wrong -> the rest is used, and the summary lists the unreadable parts, so the AI check
    notes it and a rejection isn't remembered.
Either way the answer isn't cached, so the next run asks again.
"""
from __future__ import annotations

import re

from .http import CachedClient, ServiceUnavailable
from .util import norm, year_of

BASE = "https://musicbrainz.org/ws/2/"
SPOTIFY_ARTIST_RE = re.compile(r"open\.spotify\.com/artist/([A-Za-z0-9]+)")
WIKIDATA_RE = re.compile(r"wikidata\.org/wiki/(Q\d+)")
DISCOGS_RE = re.compile(r"discogs\.com/artist/(\d+)")


def _text_or_none(v) -> bool:
    return v is None or isinstance(v, str)


def _score(v) -> int | None:
    """A search score: a whole number 0-100 (MusicBrainz sends a number; older versions sent text)."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        n = v
    elif isinstance(v, str) and v.strip().isdigit():
        n = int(v)
    else:
        return None
    return n if 0 <= n <= 100 else None


def whole_answer_ok(a) -> bool:
    return isinstance(a, dict) and isinstance(a.get("id"), str) and isinstance(a.get("name"), str)


def unreadable_parts(a: dict) -> list[str]:
    """The parts of an artist answer that hold the wrong kind of value. Empty when all is fine."""
    bad = []
    rels = a.get("relations")
    if rels is not None and not isinstance(rels, list):
        bad.append("links")
    elif any(not isinstance(r, dict)
             or (r.get("target-type") == "url" and not (isinstance(r.get("url"), dict)
                                                        and isinstance(r["url"].get("resource"), str)))
             or not _text_or_none(r.get("type")) or not _text_or_none(r.get("target-type"))
             for r in rels or []):
        bad.append("links")
    groups = a.get("release-groups")
    if groups is not None and not isinstance(groups, list):
        bad.append("releases")
    elif any(not isinstance(g, dict) or not _text_or_none(g.get("first-release-date")) for g in groups or []):
        bad.append("releases")
    span = a.get("life-span")
    if span is not None and not (isinstance(span, dict) and _text_or_none(span.get("begin"))):
        bad.append("start date")
    for field, label in (("type", "type"), ("country", "country")):
        if not _text_or_none(a.get(field)):
            bad.append(label)
    return bad


def search_answer_ok(res) -> bool:
    return isinstance(res, dict) and isinstance(res.get("artists", []), list)


def search_fully_readable(res) -> bool:
    return search_answer_ok(res) and all(
        isinstance(x, dict) and isinstance(x.get("id"), str) and isinstance(x.get("name"), str)
        and _score(x.get("score")) is not None for x in res.get("artists", []))


def artist_fully_readable(a) -> bool:
    return whole_answer_ok(a) and not unreadable_parts(a)


class MusicBrainz:
    def __init__(self, http: CachedClient):
        self.http = http

    def _lookup(self, mbid: str) -> dict | None:
        url = f"{BASE}artist/{mbid}"
        data = self.http.get_json(url, params={"inc": "url-rels+release-groups", "fmt": "json"},
                                  valid=artist_fully_readable)
        if data is not None and not whole_answer_ok(data):
            raise ServiceUnavailable(url, "unreadable answer")
        return data

    def artist(self, name: str, mbid: str | None = None) -> dict | None:
        """Return a summary of the artist, or None if MusicBrainz has no confident match.
        Raises ServiceUnavailable when MusicBrainz can't be reached or its answer can't be read at all."""
        data = self._lookup(mbid) if isinstance(mbid, str) and mbid else None
        if data and norm(data["name"]) != norm(name):
            data = None  # stale or wrong MBID from Last.fm; fall back to search
        search_bad = False
        if not data:
            escaped = name.replace("\\", "\\\\").replace('"', '\\"')
            url = f"{BASE}artist/"
            res = self.http.get_json(url, params={"query": f'artist:"{escaped}"', "fmt": "json", "limit": 5},
                                     valid=search_fully_readable)
            if res is not None and not search_answer_ok(res):
                raise ServiceUnavailable(url, "unreadable answer")
            entries = (res or {}).get("artists", [])
            search_bad = not search_fully_readable(res) if res is not None else False
            match = next(
                (a for a in entries
                 if isinstance(a, dict) and isinstance(a.get("id"), str) and isinstance(a.get("name"), str)
                 and (_score(a.get("score")) or 0) >= 90 and norm(a["name"]) == norm(name)),
                None,
            )
            if not match:
                if search_bad:   # a match may have been among the unreadable entries: say so, don't conclude
                    raise ServiceUnavailable(url, "unreadable answer to its search")
                return None
            data = self._lookup(match["id"])
            if not data:
                return None
        return summarize(data)


def summarize(a: dict) -> dict:
    """The facts the AI check uses. Parts holding the wrong kind of value are left out and listed
    under "unreadable"."""
    bad = unreadable_parts(a)
    rels = a.get("relations") if isinstance(a.get("relations"), list) else []
    urls = [r for r in rels if isinstance(r, dict) and r.get("target-type") == "url"]
    spotify_ids, wikidata, discogs = [], None, None
    for r in urls:
        resource = (r.get("url") or {}).get("resource") if isinstance(r.get("url"), dict) else None
        if not isinstance(resource, str):
            continue
        if m := SPOTIFY_ARTIST_RE.search(resource):
            spotify_ids.append(m.group(1))
        if (m := WIKIDATA_RE.search(resource)) and not wikidata:
            wikidata = m.group(1)
        if (m := DISCOGS_RE.search(resource)) and not discogs:
            discogs = m.group(1)
    groups = a.get("release-groups") if isinstance(a.get("release-groups"), list) else []
    years = [year_of(g.get("first-release-date")) for g in groups
             if isinstance(g, dict) and isinstance(g.get("first-release-date"), str)]
    span = a.get("life-span") if isinstance(a.get("life-span"), dict) else {}
    text = lambda v: v if isinstance(v, str) else None   # noqa: E731
    return {
        "id": text(a.get("id")),
        "name": text(a.get("name")),
        "type": text(a.get("type")),
        "country": text(a.get("country")),
        "begin": text(span.get("begin")),
        "url_types": sorted({r["type"] for r in urls if isinstance(r.get("type"), str) and r["type"]}),
        "release_years": sorted(y for y in years if y),
        "spotify_ids": spotify_ids,
        "wikidata": wikidata,
        "discogs": discogs,
        "unreadable": bad,
    }
