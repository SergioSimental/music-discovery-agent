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
        data = self.http.get_json(url, params={"inc": "url-rels+release-groups+aliases", "fmt": "json"},
                                  valid=artist_fully_readable)
        if data is not None and not whole_answer_ok(data):
            raise ServiceUnavailable(url, "unreadable answer")
        return data

    def by_id(self, mbid: str, found_by: str = "its MusicBrainz id") -> dict | None:
        """The artist with this MusicBrainz id (from Wikidata, say), summarised; None if there's no such artist."""
        data = self._lookup(mbid) if isinstance(mbid, str) and MBID_RE.fullmatch(mbid) else None
        return summarize(data, found_by) if data else None

    def by_link(self, page_url: str, name: str) -> dict | None:
        """The artist whose MusicBrainz page links to this page (their Deezer page, say). Names and languages
        don't matter: it's the same page. When several artists link to it (a duo's shared page), only the one
        called `name` (or with it as another spelling) counts."""
        url = f"{BASE}url"
        res = self.http.get_json(url, params={"resource": page_url, "inc": "artist-rels", "fmt": "json"})
        if res is None:
            return None   # no MusicBrainz page links there
        if not isinstance(res, dict):
            raise ServiceUnavailable(url, "unreadable answer")
        ids = []
        for r in res.get("relations") or []:
            a = r.get("artist") if isinstance(r, dict) else None
            if isinstance(a, dict) and isinstance(a.get("id"), str) and a["id"] not in ids:
                ids.append(a["id"])
        if len(ids) != 1:
            for mbid in ids:
                data = self._lookup(mbid)
                if data and _names(data) & {norm(name)}:
                    return summarize(data, "its Deezer page")
            return None
        data = self._lookup(ids[0])
        return summarize(data, "its Deezer page") if data else None

    def artist(self, name: str, mbid: str | None = None, deezer_id=None, titles=None) -> dict | None:
        """Return a summary of the artist, or None if MusicBrainz has no confident match. Tried in order:
          1. an id from Last.fm (when its name, or another spelling of it, matches)
          2. a search for the exact name (the usual case: two requests, as always)
          3. only when that finds nothing: the MusicBrainz page that links to the artist's Deezer page (exact,
             whatever language the name is in), then other spellings MusicBrainz knows from the same search
             ("Yumi Matsutoya" for 松任谷由実). A match on another spelling only counts when one of its releases
             has the same title as one on Deezer (`titles`): two artists can share a spelling, rarely a release too.
        Raises ServiceUnavailable when MusicBrainz can't be reached or its answer can't be read at all."""
        data = self._lookup(mbid) if isinstance(mbid, str) and mbid else None
        if data and norm(name) not in _names(data):
            data = None  # stale or wrong MBID from Last.fm; fall back to the other ways
        if data:
            return summarize(data, "its MusicBrainz id")
        escaped = name.replace("\\", "\\\\").replace('"', '\\"')
        url = f"{BASE}artist/"
        # No field named: MusicBrainz searches the name, its sort name and every other spelling it knows.
        res = self.http.get_json(url, params={"query": f'"{escaped}"', "fmt": "json", "limit": 10},
                                 valid=search_fully_readable)
        if res is not None and not search_answer_ok(res):
            raise ServiceUnavailable(url, "unreadable answer")
        entries = [a for a in (res or {}).get("artists", [])
                   if isinstance(a, dict) and isinstance(a.get("id"), str) and isinstance(a.get("name"), str)
                   and (_score(a.get("score")) or 0) >= 90]
        search_bad = not search_fully_readable(res) if res is not None else False
        key = norm(name)
        match = next((a for a in entries if norm(a["name"]) == key), None)
        if match:
            data = self._lookup(match["id"])
            return summarize(data, "its name") if data else None
        if deezer_id is not None and str(deezer_id).isdigit():
            found = self.by_link(f"https://www.deezer.com/artist/{deezer_id}", name)
            if found:
                return found
        wanted = {norm(t) for t in titles or [] if isinstance(t, str) and norm(t)}
        for a in entries:
            if key not in _names(a) or not wanted:
                continue
            data = self._lookup(a["id"])
            if not data:
                continue
            shared = [g.get("title") for g in data.get("release-groups") or []
                      if isinstance(g, dict) and isinstance(g.get("title"), str) and norm(g["title"]) in wanted]
            if shared:
                return summarize(data, f"another spelling of its name, with a release in common ({shared[0]})")
        if search_bad:   # a match may have been among the unreadable entries: say so, don't conclude
            raise ServiceUnavailable(url, "unreadable answer to its search")
        return None


MBID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _flip(sort_name: str) -> str:
    """'Matsutoya, Yumi' -> 'Yumi Matsutoya'."""
    if sort_name.count(",") == 1:
        last, first = (p.strip() for p in sort_name.split(","))
        return f"{first} {last}"
    return sort_name


def _names(a: dict) -> set[str]:
    """Every spelling MusicBrainz has for this artist: name, sort name (both ways round) and other spellings."""
    out = set()
    for v in [a.get("name"), a.get("sort-name")] + [x.get(k) for x in a.get("aliases") or [] if isinstance(x, dict)
                                                    for k in ("name", "sort-name")]:
        if isinstance(v, str) and v.strip():
            out.update({norm(v), norm(_flip(v))})
    out.discard("")
    return out


def summarize(a: dict, found_by: str = "its name") -> dict:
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
        "found_by": found_by,   # how Scout found it: its name, its Deezer page, another spelling...
    }
