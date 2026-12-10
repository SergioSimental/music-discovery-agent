"""Choosing an artist's tracks for the playlist.

  track score = popularity x role weight
     popularity  = how played the song is on Deezer, relative to the artist's most played song
     role weight = 1.0 for the artist's own song, 0.6 when they're a featured guest

  One version per song: remasters, live takes, edits, sped-up versions etc. count as the same song,
  and the original is chosen.
  Remixes belong to the remixer: "Starlight - Skrillex Remix" is Skrillex's track, not Danny L Harle's.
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


def choose_tracks(raw: list[dict], artist_name: str, n: int, popularity: list[dict] = (),
                  artist_id: str | None = None, exclude=frozenset()) -> dict | None:
    """raw: Spotify tracks [{uri, name, url, artists: [{id, name, url}]}].
    popularity: Deezer top tracks [{title, rank, own}].
    Returns {artist_id, artist_url, tracks: [{uri, name, url, role}], how, warning} or None if the artist
    isn't in these results. Tracks whose URI is in `exclude` (already used in an earlier playlist) are skipped."""
    key = norm(artist_name)
    how, warning = None, None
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
        artist_id = max(counts, key=counts.get)
        how = "name"
        if len(counts) > 1:
            warning = f"{len(counts)} different Spotify artists are called {artist_name}; picked the one with most tracks"

    top_rank = max((p.get("rank") or 0 for p in popularity), default=0) or 1
    pop_by_base: dict[str, float] = {}
    for p in popularity:
        base = split_title(p.get("title", ""))[0]
        pop_by_base[base] = max(pop_by_base.get(base, 0), (p.get("rank") or 0) / top_rank)

    artist_url, groups = None, {}
    for i, t in enumerate(raw):
        credits = t.get("artists", [])
        ids = [a.get("id") for a in credits]
        if artist_id not in ids or t.get("uri") in exclude:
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
                 "score": score, "original": not is_version}
        g = groups.setdefault(base, [])
        g.append(entry)

    if not groups:
        return None
    picks = []
    for base, entries in groups.items():
        best = max(e["score"] for e in entries)
        originals = [e for e in entries if e["original"]]
        rep = max(originals or entries, key=lambda e: e["score"])
        picks.append((best, rep))
    picks.sort(key=lambda x: -x[0])
    tracks = [{k: v for k, v in rep.items() if k not in ("score", "original")} for _, rep in picks[:n]]
    return {"artist_id": artist_id, "artist_url": artist_url, "tracks": tracks, "how": how, "warning": warning}
