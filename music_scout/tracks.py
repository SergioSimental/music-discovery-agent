"""Choosing an artist's tracks for the playlist.

  track score = popularity x role weight
     popularity  = how played the song is on Deezer, relative to the artist's most played song
     role weight = 1.0 for the artist's own song, 0.6 when they're a featured guest

  One version per song: remasters, live takes, edits, sped-up versions etc. count as the same song,
  and the original is chosen.
  Remixes belong to the remixer: "Starlight - Skrillex Remix" is Skrillex's track, not Danny L Harle's.

  No song twice across Scout playlists: a song counts as already used when an earlier pick had the same
  recording code (ISRC), or the same title (tags like "Remastered" or "feat." ignored) with an artist in common.
  So a collaboration released by each artist, or as a single and again on the album, is only picked once.
"""
from __future__ import annotations

import re

from .util import norm

OWN, FEATURE = 1.0, 0.6
CREDIT_WORDS = r"remix|mix|rework|edit|flip|bootleg|version|vip|refix|re-?edit"
# Words that describe a kind of version rather than a person doing it ("Radio Edit", "Live Version").
GENERIC = {
    "radio", "extended", "original", "single", "album", "club", "dub", "instrumental", "acoustic", "live",
    "demo", "clean", "explicit", "short", "long", "remastered", "remaster", "mono", "stereo", "deluxe",
    "sped up", "slowed", "slowed + reverb", "slowed and reverb", "bonus", "alternate", "alt", "piano",
    "orchestral", "studio", "festival", "vocal", "a cappella", "acapella", "special", "full", "uk", "us",
}
VERSION_WORDS = re.compile(
    r"\b(remaster(ed)?|live|acoustic|demo|instrumental|mono|stereo|sped ?up|slowed|reverb|radio edit|"
    r"extended|version|edit|mix|remix|rework|re-?recorded|deluxe|bonus|a ?cappella|acapella|feat\.?|ft\.?|with)\b",
    re.I,
)
REMIX_CREDIT = re.compile(rf"^(?P<who>.+?)\s+(?:{CREDIT_WORDS})$", re.I)


def split_title(title: str) -> tuple[str, str | None, bool]:
    """'Starlight - Skrillex & ring noord Remix' -> ('starlight', 'Skrillex & ring noord', True)
    Returns (base title key, who remixed/reworked it or None, whether it's a non-original version)."""
    remixer, is_version = None, False
    parts = []
    # suffixes after " - " / " – "
    main, *suffixes = re.split(r"\s[-–—]\s", title)
    # bracketed parts
    for group in re.findall(r"[\(\[]([^\)\]]*)[\)\]]", main):
        suffixes.append(group)
    main = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", main)
    for suffix in suffixes:
        s = suffix.strip()
        if not s:
            continue
        if VERSION_WORDS.search(s):
            if not re.match(r"^(feat\.?|ft\.?|with)\b", s, re.I):
                is_version = True
            m = REMIX_CREDIT.match(s)
            if m and m.group("who").strip().lower() not in GENERIC and not VERSION_WORDS.fullmatch(m.group("who").strip()):
                who = re.sub(r"\b(19|20)\d\d\b", "", m.group("who")).strip()
                if who and who.lower() not in GENERIC:
                    remixer = who
        else:
            parts.append(s)   # part of the real title, e.g. "Song (Part 2)"
    base = norm(" ".join([main] + parts))
    return base, remixer, is_version


EDITION = re.compile(r"\b(deluxe|explicit|clean|edited|edition|version|remaster(ed)?|expanded|bonus|anniversary|reissue|"
                     r"extended|complete|digital)\b", re.I)


def album_key(name) -> str | None:
    """An album's name for telling albums apart. Spotify lists one album several times (explicit, clean, deluxe),
    each with its own id, so names are compared, without the edition: "Purple Haze (Deluxe)" -> "purplehaze"."""
    if not isinstance(name, str) or not name.strip():
        return None
    short = re.sub(r"\s*[\(\[]([^\)\]]*)[\)\]]", lambda m: "" if EDITION.search(m.group(1)) else m.group(0), name)
    main, *rest = re.split(r"\s[-–—]\s", short)
    short = " - ".join([main] + [r for r in rest if not EDITION.search(r)])
    return norm(short) or name.strip().lower()


class SongMemory:
    """The songs already used in Scout playlists (and earlier in this run)."""

    def __init__(self):
        self.uris: set[str] = set()
        self.isrcs: set[str] = set()
        self.by_title: dict[str, set[str]] = {}    # base title -> Spotify ids of artists credited on it

    def add(self, uri: str | None, name: str | None = None, artist_ids=(), isrc: str | None = None) -> None:
        if isinstance(uri, str) and uri:
            self.uris.add(uri)
        if isinstance(isrc, str) and isrc:
            self.isrcs.add(isrc.upper())
        if isinstance(name, str) and name:
            base = split_title(name)[0]
            ids = {i for i in artist_ids if isinstance(i, str) and i}
            if base and ids:
                self.by_title.setdefault(base, set()).update(ids)

    def has(self, uri: str | None, name: str | None = None, artist_ids=(), isrc: str | None = None) -> bool:
        if isinstance(uri, str) and uri in self.uris:
            return True
        if isinstance(isrc, str) and isrc and isrc.upper() in self.isrcs:
            return True
        if isinstance(name, str) and name:
            base = split_title(name)[0]
            if base and self.by_title.get(base, set()) & {i for i in artist_ids if isinstance(i, str) and i}:
                return True
        return False

    def __contains__(self, uri) -> bool:   # lets a SongMemory stand in for a plain set of URIs
        return isinstance(uri, str) and uri in self.uris


class KnownSongs:
    """Songs known to be by the artist being linked (their Deezer page's songs and releases), to tell them
    apart from other Spotify artists with the same name."""

    def __init__(self, artist_name: str, popularity=(), titles=()):
        own = norm(artist_name)   # a release named after the artist proves nothing: every namesake may have one
        names = [p.get("title") for p in popularity] + list(titles or ())
        self.titles = {k for t in names if isinstance(t, str) for k in self._keys(t)} - {"", own}
        self.isrcs = {p["isrc"].upper() for p in popularity if isinstance(p.get("isrc"), str) and p["isrc"]}

    @staticmethod
    def _keys(title: str) -> set[str]:
        """The title as compared elsewhere, and without anything after a dash or in brackets: the two sites
        don't always write those the same way ("Tequila" / "Tequila - A & B Present C")."""
        main = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", re.split(r"\s[-–—]\s", title)[0])
        return {split_title(title)[0], norm(main)}

    def __bool__(self) -> bool:
        return bool(self.titles or self.isrcs)

    def has(self, track: dict) -> bool:
        isrc = track.get("isrc")
        return (isinstance(isrc, str) and isrc.upper() in self.isrcs) \
            or bool(self._keys(track.get("name") or "") & self.titles)


def spread(picks: list[tuple], n: int, avoid=()) -> list[dict]:
    """The best n of [(score, track)], best first, from different albums while the artist has songs of their own on
    others: two songs from one album say little about the rest of an artist's music. avoid: albums they've had songs
    from already, {album: True if you removed one of those}: those come last."""
    left, out, had = [t for _, t in picks], [], dict(avoid)

    def tier(t) -> int:
        if t["role"] == "own" and t.get("on") and t["on"] not in had:
            return 0
        return 3 if had.get(t.get("on")) else 2 if t.get("on") else 1       # 1: which album isn't known
    while left and len(out) < n:
        t = min(left, key=tier) if had else left[0]       # the best of the best tier: left is in order
        left.remove(t)
        out.append(t)
        if t.get("on"):
            had.setdefault(t["on"], False)
    return out


def choose_tracks(raw: list[dict], artist_name: str, n: int, popularity: list[dict] = (),
                  artist_id: str | None = None, exclude=frozenset(), known: KnownSongs | None = None,
                  avoid_albums=()) -> dict | None:
    """raw: Spotify tracks [{uri, name, url, artists: [{id, name, url}]}].
    popularity: Deezer top tracks [{title, rank, own}].
    Returns {artist_id, artist_url, tracks: [{uri, name, url, role}], how, warning} or None if the artist
    isn't in these results. `exclude` is a SongMemory (or a plain set of URIs): songs already used in an earlier
    Scout playlist are skipped, and the next-best song is taken instead. When the artist matches but every song
    found was already used, returns {..., tracks: [], all_used: True}.
    known: songs known to be theirs. For a match by name, the namesake with the most of them is chosen, and
    "confirmed" says whether it has any (None: matched by id, or nothing to compare with)."""
    key = norm(artist_name)
    how, warning, confirmed = None, None, None
    if artist_id and any(a.get("id") == artist_id for t in raw for a in t.get("artists", [])):
        how = "id"
    else:
        counts: dict[str, int] = {}
        for t in raw:
            for a in t.get("artists", []):
                if norm(a.get("name", "")) == key and a.get("id"):
                    counts[a["id"]] = counts.get(a["id"], 0) + 1
        if not counts:
            return None
        shared = {i: sum(1 for t in raw if known.has(t) and any(a.get("id") == i for a in t.get("artists", [])))
                  for i in counts} if known else {}
        artist_id = max(counts, key=lambda i: (shared.get(i, 0), counts[i]))
        how = "name"
        if known:
            confirmed = shared[artist_id] > 0
        if len(counts) > 1 and not confirmed:
            warning = f"{len(counts)} different Spotify artists are called {artist_name}; picked the one with most tracks"

    top_rank = max((p.get("rank") or 0 for p in popularity), default=0) or 1
    pop_by_base: dict[str, float] = {}
    for p in popularity:
        base = split_title(p.get("title", ""))[0]
        pop_by_base[base] = max(pop_by_base.get(base, 0), (p.get("rank") or 0) / top_rank)

    artist_url, groups, used = None, {}, 0
    for i, t in enumerate(raw):
        credits = t.get("artists", [])
        ids = [a.get("id") for a in credits]
        if artist_id not in ids:
            continue
        if (exclude.has(t.get("uri"), t.get("name"), ids, t.get("isrc")) if isinstance(exclude, SongMemory)
                else t.get("uri") in exclude):
            artist_url = artist_url or credits[ids.index(artist_id)].get("url")
            used += 1
            continue
        me = credits[ids.index(artist_id)]
        artist_url = artist_url or me.get("url")
        base, remixer, is_version = split_title(t.get("name", ""))
        if remixer and key not in norm(remixer):
            continue   # someone else's remix of this artist's song: it belongs to the remixer
        own = ids[0] == artist_id or bool(remixer and key in norm(remixer))
        popularity_score = pop_by_base.get(base, 0.2 * (1 - i / max(len(raw), 1)))
        score = popularity_score * (OWN if own else FEATURE)
        entry = {"uri": t["uri"], "name": t["name"], "url": t.get("url"), "role": "own" if own else "feature",
                 "artist_ids": [i for i in ids if i], "score": score, "original": not is_version}
        if t.get("isrc"):
            entry["isrc"] = t["isrc"]
        if t.get("on"):
            entry["on"] = t["on"]
        g = groups.setdefault(base, [])
        g.append(entry)

    if not groups:
        if used:
            return {"artist_id": artist_id, "artist_url": artist_url, "tracks": [], "how": how, "warning": warning,
                    "confirmed": confirmed, "all_used": True}
        return None
    picks = []
    for base, entries in groups.items():
        best = max(e["score"] for e in entries)
        originals = [e for e in entries if e["original"]]
        rep = max(originals or entries, key=lambda e: e["score"])
        picks.append((best, rep))
    picks.sort(key=lambda x: -x[0])
    tracks = [{k: v for k, v in rep.items() if k not in ("score", "original")} for rep in spread(picks, n, avoid_albums)]
    return {"artist_id": artist_id, "artist_url": artist_url, "tracks": tracks, "how": how, "warning": warning,
            "confirmed": confirmed}
