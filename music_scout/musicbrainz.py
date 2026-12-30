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
from collections import Counter

from .http import CachedClient, ServiceUnavailable
from .util import norm, year_of

BASE = "https://musicbrainz.org/ws/2/"
SPOTIFY_ARTIST_RE = re.compile(r"open\.spotify\.com/artist/([A-Za-z0-9]+)")
WIKIDATA_RE = re.compile(r"wikidata\.org/wiki/(Q\d+)")
DISCOGS_RE = re.compile(r"discogs\.com/artist/(\d+)")
DEEZER_RE = re.compile(r"deezer\.com/(?:[a-z]{2}/)?artist/(\d+)")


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


# Titles many artists use: sharing one says nothing about who made it.
COMMON_TITLES = {"demo", "demos", "live", "remix", "remixes", "ep", "single", "singles", "untitled", "greatesthits",
                 "bestof", "thebestof", "album", "instrumentals", "covers", "bsides"}
ENOUGH_TITLES = 3       # fewer releases than this on Deezer is too little to say "someone else"...
ENOUGH_ON_PAGE = 4      # ...or fewer than this on the MusicBrainz page: a short list there is often incomplete
LOOKUP_GROUPS = 25      # an artist lookup lists at most this many releases
SAME_NAME_LOOKUPS = 4   # how many other artists with the same name are looked at


def _short_title(t: str) -> str:
    short = re.sub(r"\s*[(\[].*?[)\]]", " ", t)
    short = re.sub(r"\s+-\s+.*$", "", short)
    return norm(re.sub(r"\s+(?:ep|lp|single)\s*$", "", short.strip(), flags=re.IGNORECASE))


def count_titles(titles, artist: str = "") -> int:
    """How many different releases that is ("Curandero" and "Curandero EP" are one), without the ones title_keys
    leaves out."""
    return len({_short_title(t) for t in titles or [] if isinstance(t, str)} - {"", norm(artist)} - COMMON_TITLES)


def title_keys(titles, artist: str = "") -> set[str]:
    """Release titles made comparable: with and without '(Deluxe)', ' - EP' and the like. A release named after
    the artist, or with a title everyone uses, is left out: two artists with one name share those too."""
    out = set()
    for t in titles or []:
        if not isinstance(t, str):
            continue
        out.update({norm(t), _short_title(t)})
    return {k for k in out if k} - COMMON_TITLES - {norm(artist)}


class MusicBrainz:
    def __init__(self, http: CachedClient):
        self.http = http
        self.namesakes: set[str] = set()   # names whose only MusicBrainz page belongs to someone else (this run)
        self._with_genres = False          # ask for an artist's genres along with their page
        self._pages: dict[str, dict] = {}  # the pages read that way

    def _lookup(self, mbid: str) -> dict | None:
        url = f"{BASE}artist/{mbid}"
        inc = "url-rels+release-groups+aliases" + ("+genres" if self._with_genres else "")
        data = self.http.get_json(url, params={"inc": inc, "fmt": "json"}, valid=artist_fully_readable)
        if data is not None and not whole_answer_ok(data):
            raise ServiceUnavailable(url, "unreadable answer")
        if data and self._with_genres:
            self._pages[mbid] = data
        return data

    def by_id(self, mbid: str, found_by: str = "its MusicBrainz id") -> dict | None:
        """The artist with this MusicBrainz id (from Wikidata, say), summarised; None if there's no such artist."""
        data = self._lookup(mbid) if isinstance(mbid, str) and MBID_RE.fullmatch(mbid) else None
        return summarize(data, found_by) if data else None

    def by_link(self, page_url: str, name: str, found_by: str = "its Deezer page") -> dict | None:
        """The artist whose MusicBrainz page links to this page (their Deezer or Spotify page). Names and languages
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
                    return summarize(data, found_by)
            return None
        data = self._lookup(ids[0])
        return summarize(data, found_by) if data else None

    def _same_artist(self, data: dict, name: str, deezer_id, on_deezer) -> bool | None:
        """Is this page, found by name, the artist on that Deezer page? True: it links there, or they share a
        release. False: both list several releases and share none. None: too little to compare."""
        wanted = title_keys(on_deezer, name)
        rels = data.get("relations") if isinstance(data.get("relations"), list) else []
        for r in rels:
            page = r.get("url") if isinstance(r, dict) else None
            m = DEEZER_RE.search(page["resource"]) if isinstance(page, dict) and isinstance(page.get("resource"), str) \
                else None
            if m and deezer_id is not None and m.group(1) == str(deezer_id):
                return True

        def titles(groups) -> list:
            return [g.get("title") for g in groups if isinstance(g, dict)] if isinstance(groups, list) else []
        groups = data.get("release-groups")
        listed = titles(groups)
        if title_keys(listed, name) & wanted:
            return True
        if len(listed) >= LOOKUP_GROUPS and wanted:   # there may be more than the lookup lists
            url = f"{BASE}release-group"
            more = self.http.get_json(url, params={"artist": data["id"], "limit": 100, "fmt": "json"})
            listed += titles(more.get("release-groups")) if isinstance(more, dict) else []
            if title_keys(listed, name) & wanted:
                return True
        enough = count_titles(listed, name) >= ENOUGH_ON_PAGE and count_titles(on_deezer, name) >= ENOUGH_TITLES
        return False if enough else None

    def artist(self, name: str, mbid: str | None = None, deezer_id=None, titles=None, genres: bool = False) -> dict | None:
        """See _artist. genres: you'll ask for their genres next, so they come in the same request."""
        self._with_genres = genres
        try:
            return self._artist(name, mbid, deezer_id, titles)
        finally:
            self._with_genres = False

    def _artist(self, name: str, mbid: str | None, deezer_id, titles) -> dict | None:
        """Return a summary of the artist, or None if MusicBrainz has no confident match. Tried in order:
          1. an id from Last.fm (when its name, or another spelling of it, matches)
          2. a search for the exact name (the usual case: two requests, as always). The page must fit the artist's
             Deezer page: when both list releases and share none, it's someone else with the same name, so others
             called that are looked at too. If none fits, the name goes in self.namesakes and doesn't count.
          3. only when that finds nobody: the MusicBrainz page that links to the artist's Deezer page (exact,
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
        same_name = [a for a in entries if norm(a["name"]) == key]
        known = title_keys(titles, name)
        unsure = None        # the best-ranked page there's too little to judge by: trusted, as before
        someone_else = False
        for i, a in enumerate(same_name[:1 + SAME_NAME_LOOKUPS] if known else same_name[:1]):
            data = self._lookup(a["id"])
            if not data:
                if i == 0 and len(same_name) == 1:
                    return None
                continue
            fits = self._same_artist(data, name, deezer_id, titles)
            if fits:
                return summarize(data, "its name")
            if fits is None:
                unsure = unsure or data
            else:
                someone_else = True
        if unsure and not someone_else:
            return summarize(unsure, "its name")
        if deezer_id is not None and str(deezer_id).isdigit():
            found = self.by_link(f"https://www.deezer.com/artist/{deezer_id}", name)
            if found:
                return found
        if unsure:
            return summarize(unsure, "its name")
        if someone_else:
            self.namesakes.add(key)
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

    def genres(self, mbid: str) -> dict:
        """{"genres": what people voted for on the artist's page, "releases": how many releases have each genre}"""
        a = self._pages.pop(mbid, None)
        if a is None:
            a = self.http.get_json(f"{BASE}artist/{mbid}", params={"inc": "genres+release-groups", "fmt": "json"})
        a = a if isinstance(a, dict) else {}
        groups = a.get("release-groups") if isinstance(a.get("release-groups"), list) else []
        on = Counter(g for rg in groups if isinstance(rg, dict) for g, _ in _voted(rg.get("genres")))
        return {"genres": _voted(a.get("genres")), "releases": [[g, n] for g, n in on.most_common(6)]}


def _voted(items) -> list[list]:
    """[[genre, votes]] from a MusicBrainz genre list, most votes first."""
    got = [[g["name"], g["count"]] for g in items if isinstance(g, dict) and isinstance(g.get("name"), str)
           and isinstance(g.get("count"), int) and g["count"] > 0] if isinstance(items, list) else []
    return sorted(got, key=lambda x: -x[1])[:8]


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
