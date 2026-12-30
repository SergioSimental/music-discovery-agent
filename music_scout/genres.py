"""Which genres each artist belongs to, for Hits by genre on Insights. No Qt here.

The names are the ones people use on MusicBrainz ("cumbia", "drum and bass"), and an artist can have several: nothing is
merged into bigger groups, because what belongs together isn't Music Scout's to decide. Deezer only has broad labels
("Electro", "Brazilian Music"). A label that is a genre of its own ("Jazz") counts as one when MusicBrainz has nothing.
For whoever is left with a broad label, Discogs is asked for the styles of their releases, if there's a token for it.

What the sources said is kept in cache/genres.json, and the genres are worked out from that each time. Looking someone
up takes a few seconds (MusicBrainz allows one request a second), so it's done a batch at a time in the background. It
writes nothing a run needs, so it doesn't take the run lock: it stops when a run starts (job.py) and carries on
afterwards.
"""
from __future__ import annotations

import datetime as dt
from collections import Counter
from pathlib import Path

from . import safeio
from .http import ServiceUnavailable
from .safeio import stamp as _stamp

FILE = "genres.json"
BATCH = 10
MAX_TRIES = 3           # a source that keeps failing for an artist: what the other one said is used
EMPTY_DAYS = 30         # nothing found: look again after this long
ALBUMS = 100            # releases read per artist
MOST = 4                # genres counted per artist: a long list of rare ones says little about them

# Too broad to say what someone sounds like: only used when there's nothing better.
BROAD = {"electronic": "Electronic", "dance": "Electronic", "club": "Electronic", "leftfield": "Electronic",
         "rock": "Rock", "alternative": "Alternative", "psychedelic": "Alternative", "pop": "Pop", "latin": "Latin",
         "experimental": "Experimental", "avant-garde": "Experimental", "instrumental": "Instrumental"}
# Deezer's labels go by number: their names come in the language of wherever you are.
DEEZER_GENRE = {116: "hip hop", 129: "jazz", 71: "cumbia", 67: "salsa", 122: "reggaeton", 144: "reggae", 466: "folk",
                84: "country", 153: "blues", 464: "metal", 98: "classical"}
DEEZER_BROAD = {106: "Electronic", 113: "Electronic", 85: "Alternative", 152: "Rock", 132: "Pop", 75: "Brazilian",
                197: "Latin", 65: "Latin", 2: "African", 16: "Asian", 81: "Indian", 165: "R&B", 169: "Soul and funk",
                173: "Film and games"}
# MusicBrainz sometimes knows only a rock band with the same name. Its words are left out when Deezer disagrees.
_ROCKY = {"rock", "hard rock", "punk", "metal", "heavy metal", "black metal", "symphonic black metal", "folk rock",
          "progressive rock", "celtic rock", "punk rock", "indie rock", "alternative rock"}
_ROCKY_DEEZER = {85, 152, 464, 466, 84, 132}
# Discogs' names for what MusicBrainz calls something else, and those that aren't a genre ("").
STYLE_NAMES = {"drum n bass": "drum and bass", "rnb/swing": "r&b", "breaks": "breakbeat", "psy-trance": "psytrance",
               "conscious": "conscious hip hop", "gangsta": "gangsta rap", "post bop": "post-bop", "jazz-rock": "jazz fusion",
               "hardcore hip-hop": "hardcore hip hop", "fusion": "jazz fusion", "forro": "forró", "baiao": "baião", "vocal": "", "ballad": "", "theme": "", "novelty": "",
               "acoustic": "", "abstract": "", "spoken word": "", "interview": "", "field recording": "", "score": "",
               "easy listening": "", "contemporary": "", "tribal": "", "dj battle tool": "", "monolog": "", "dialogue": "",
               "education": "", "religious": "", "holiday": "", "bass music": ""}
_CAPITALS = {"mpb", "idm", "edm", "ebm", "aor", "uk", "us", "nwobhm"}


# ---- from what the sources said to genres -------------------------------------------------------------------

def _shares(pairs) -> list[tuple]:
    total = sum(n for _, n in pairs) or 1
    return [(g, n / total) for g, n in pairs]


def shown(genre: str) -> str:
    """'drum and bass' -> 'Drum and bass', 'uk garage' -> 'UK garage'."""
    words = [w.upper() if w in _CAPITALS else "R&B" if w == "r&b" else w for w in genre.split(" ")]
    text = " ".join(words)
    return text[:1].upper() + text[1:]


def inline(genre: str) -> str:
    """'Drum and bass' -> 'drum and bass' inside a sentence; 'UK garage' and 'R&B' stay."""
    first = genre.split(" ")[0]
    return genre if len(first) > 1 and first.isupper() else genre[:1].lower() + genre[1:]


def of(facts: dict) -> tuple[list[str], str | None]:
    """(an artist's genres, best first; the broad label when there are none). ([], None): nothing is known."""
    deezer = _shares(facts.get("deezer") or [])
    votes: Counter = Counter()
    for k in ("genres", "releases"):
        for g, n in _shares(facts.get(k) or []):
            votes[g.lower()] += n
    if votes and deezer:
        rocky = sum(n for g, n in votes.items() if g in _ROCKY) / sum(votes.values())
        if rocky > .5 and sum(n for g, n in deezer if g in _ROCKY_DEEZER) < .5:
            votes.clear()
    found = [g for g, _ in votes.most_common() if g not in BROAD][:MOST]
    if found:
        return [shown(g) for g in found], None
    styles: Counter = Counter()
    for g, n in facts.get("styles") or []:
        g = STYLE_NAMES.get(g.lower().strip(), g.lower().strip())
        if g and g not in BROAD:
            styles[g] += n
    if styles:              # one record in another style doesn't make it theirs
        most = max(styles.values())
        return [shown(g) for g, n in styles.most_common(MOST) if n * 4 >= most], None
    main = deezer[0][0] if deezer else None
    if main in DEEZER_GENRE:
        return [shown(DEEZER_GENRE[main])], None
    said = [DEEZER_BROAD[g] for g, _ in deezer if g in DEEZER_BROAD] + [BROAD[g] for g, _ in votes.most_common()]
    return [], said[0] if said else None


# ---- what the sources said, kept in the cache folder ---------------------------------------------------------

_LOADED: dict = {}       # path -> (stamp, facts)


def _pairs(v, kind) -> bool:
    return isinstance(v, list) and all(isinstance(x, list) and len(x) == 2 and isinstance(x[0], kind)
                                       and isinstance(x[1], int) and x[1] > 0 for x in v)


def _readable(f) -> bool:
    return (isinstance(f, dict) and _pairs(f.get("deezer"), int) and _pairs(f.get("genres"), str)
            and _pairs(f.get("releases"), str) and (f.get("country") is None or isinstance(f["country"], str))
            and ("styles" not in f or _pairs(f["styles"], str)) and isinstance(f.get("tries"), int)
            and _day(f.get("date")) is not None)


def _day(text) -> dt.date | None:
    try:
        return dt.date.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def load(cache: Path) -> dict[str, dict]:
    """{artist key: {name, date, deezer, country, genres, releases, tries}}. Entries that can't be read are left out,
    so they're simply looked up again."""
    path = Path(cache) / FILE
    stamp, hit = _stamp(path), _LOADED.get(path)
    if hit is None or hit[0] != stamp:
        try:
            raw = safeio.read_json(path, default={}) if stamp else {}
        except Exception:  # noqa: BLE001 - only a cache: start over
            raw = {}
        found = {k: f for k, f in raw.items() if _readable(f)} if isinstance(raw, dict) else {}
        _LOADED.clear()
        hit = _LOADED[path] = (stamp, found)
    return hit[1]


def needs_styles(f: dict) -> bool:
    """Only a broad label is known, and Discogs hasn't been asked."""
    return "styles" not in f and not f["tries"] and not of(f)[0]


def pending(facts: dict, wanted: dict[str, str], today: dt.date, discogs: bool = False) -> list[str]:
    """Keys still to look up, in the order given; the ones a source failed for come last. discogs: it can be asked."""
    new, again = [], []
    for k in wanted:
        f = facts.get(k)
        if f is None:
            new.append(k)
        elif f["tries"] and f["tries"] < MAX_TRIES:
            again.append(k)
        elif (f["tries"] or of(f) == ([], None)) and (today - _day(f["date"])).days >= EMPTY_DAYS:
            again.append(k)
        elif discogs and needs_styles(f):
            again.append(k)
    return new + again


def styles_of(name: str, deezer, mb, extra) -> list[list]:
    """What Discogs says about the releases on the artist's page there, which MusicBrainz or Wikidata links to: a name
    alone isn't enough. [] when there's no page."""
    found = mb.artist(name, deezer_id=deezer.artist_id(name), titles=deezer.release_titles(name, ALBUMS), genres=True)
    page = (found or {}).get("discogs")
    if found and not page and found.get("wikidata") and extra.wikidata:
        page = (extra.wikidata.artist(found["wikidata"]) or {}).get("discogs")
    return [[g, n] for g, n in extra.discogs.styles(page, name)] if page else []


def look_up(name: str, deezer, mb, before: dict | None, today: dt.date, stop=lambda: False) -> dict | None:
    """What Deezer and MusicBrainz say about one artist. None: told to stop halfway."""
    before = before if before and _readable(before) else {}
    out = {"name": name, "date": today.isoformat(), "deezer": before.get("deezer", []), "country": before.get("country"),
           "genres": before.get("genres", []), "releases": before.get("releases", []), "tries": 0}
    failed = False
    try:
        out["deezer"] = [[g, n] for g, n in deezer.genre_ids(name, ALBUMS)]
    except ServiceUnavailable:
        failed = True
    if stop():
        return None
    try:
        found = None if failed else mb.artist(name, deezer_id=deezer.artist_id(name),
                                              titles=deezer.release_titles(name, ALBUMS), genres=True)
        if stop():
            return None
        if found:
            out |= {"country": found.get("country")} | mb.genres(found["id"])
    except ServiceUnavailable:
        failed = True
    if failed:
        tries = before.get("tries", 0)
        out["tries"] = tries % MAX_TRIES + 1
    return out


def batch(cache: Path, wanted: dict[str, str], deezer, mb, today: dt.date, limit: int = BATCH,
          should_stop=lambda: False, extra=None) -> dict:
    """Look up to `limit` artists. Stops at the first one a source fails for: it's usually the source, not the
    artist, and trying the rest straight away would only take long. Discogs failing only
    means its styles are left for later.
    Returns {"looked", "left", "failed", and "no_styles" when Discogs was asked and didn't answer}."""
    facts, looked, failed = dict(load(cache)), 0, False
    ask = extra is not None and getattr(extra, "discogs", None) is not None
    no_styles = False
    for key in pending(facts, wanted, today, ask)[:limit]:
        if should_stop():
            break
        f = facts.get(key)
        try:
            if not (ask and f and needs_styles(f)):
                f = look_up(wanted[key], deezer, mb, f, today, should_stop)
            if f and ask and needs_styles(f):
                if should_stop():
                    break
                try:
                    f = {**f, "styles": styles_of(wanted[key], deezer, mb, extra)}
                except ServiceUnavailable:
                    ask, no_styles = False, True
                    if key in facts:
                        break               # nothing new about this one; the rest want the same
        except Exception:  # noqa: BLE001 - odd data about one artist mustn't stop the others for good
            f = {"name": wanted[key], "date": today.isoformat(), "deezer": [], "country": None, "genres": [],
                 "releases": [], "tries": MAX_TRIES}
        if f is None:
            break
        facts[key], looked, failed = f, looked + 1, 0 < f["tries"] < MAX_TRIES
        if failed:
            break
    if looked:
        safeio.write_json(Path(cache) / FILE, facts)
    return {"looked": looked, "left": len(pending(facts, wanted, today, ask)), "failed": failed,
            **({"no_styles": True} if no_styles else {})}
