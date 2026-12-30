"""The Maps page's numbers: how your genres connect, how one artist led to the next, and genres to try. No Qt here.

    gather(paths, feedback, today)     everything the page shows, from the learning log, the reports, what's known about
                                       genres (genres.py) and the list below
    find(...)                          makes that list: artists similar to your hits that you don't know yet. Their genres
                                       are looked up in the background; the ones you've had no artists in can be suggested

A suggested artist hasn't been through the human-made check. One a run has already turned away isn't suggested.
"""
from __future__ import annotations

import datetime as dt
import math
import random
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from . import genres, insights, safeio
from .appdata import GenreChoices, NeverList, Opinions, _stamp
from .http import ServiceUnavailable
from .insights import Tally, Takeaway
from .util import norm

FILE = "to_try.json"
MAX_GENRES = 40        # circles on the map
FEWEST = (5, 4, 3, 2)  # artists a genre needs to be on it: the first of these that gives...
ENOUGH = 12            # ...this many genres
LINKED = 0.3           # two genres are joined when they share this much of the smaller one, and 2 artists or more
STARTS = 24            # hits whose similar artists are read
SIMILAR = 25           # ...and how many of each
LOOKED_UP = 120        # of those, the closest ones whose genres are looked up
FRESH_DAYS = 7         # the list is made again after this
FEW_HITS = 3           # hits needed before anything is suggested
TRY_ARTISTS = 2        # similar artists a genre needs to be suggested
TRY_SHOWN = 5
BARELY = 2             # a genre you've had this many artists in, or fewer, still counts as one to try
SAME = {"punkrock": "punk", "breaks": "breakbeat"}      # not worth suggesting to someone who has the other one
LIST = 2               # the way the list is made: a list made another way is made again
TRY_NAMES = 6          # artists shown in a suggested genre
LEADS_ON = 0.8         # a hit whose own artists were hits this often is worth a word

_ID = re.compile(r"[A-Za-z0-9]{22}")


@dataclass
class Artist:
    key: str
    name: str
    state: str                                          # as in insights._state; "own": yours, "new": not had yet
    genres: list[str] = field(default_factory=list)
    via: list[str] = field(default_factory=list)        # keys of the artists that led to them
    link: str = ""


@dataclass
class Circle(Tally):
    """A genre on the map."""
    name: str = ""
    artists: list[Artist] = field(default_factory=list)     # hits first

    @property
    def judged(self) -> bool:
        return self.reactions >= insights.JUDGE_AFTER


@dataclass
class Try:
    """A genre you haven't had, or barely, and artists in it."""
    name: str
    had: int                        # artists you've had in it
    near: list[str]                 # your genres it's close to
    artists: list[Artist]


@dataclass
class Maps:
    artists: dict[str, Artist] = field(default_factory=dict)        # the ones you've had, and the ones they came from
    circles: list[Circle] = field(default_factory=list)             # biggest first
    links: list[tuple[int, int]] = field(default_factory=list)      # joined circles
    likeness: dict[tuple[int, int], float] = field(default_factory=dict)       # (i, j), i < j; the tries come after
    smaller: int = 0                # genres with too few artists to be on the map
    tries: list[Try] = field(default_factory=list)
    looking: bool = False           # suggestions may still come: genres are being looked up
    similar: tuple[int, int] = (0, 0)       # similar artists whose genres are known, of how many
    hits: int = 0
    left: int = 0                   # of your own artists, still to look up
    total: int = 0
    children: dict[str, list[str]] = field(default_factory=dict)    # the paths: each artist once, under one other
    roots: list[tuple[str, int, int]] = field(default_factory=list)            # (key, artists below, hits below)
    note: Takeaway | None = None


def link(name: str, spotify_id=None) -> str:
    """Their page on Spotify, or a search for the name when the page isn't known."""
    if isinstance(spotify_id, str) and _ID.fullmatch(spotify_id):
        return f"https://open.spotify.com/artist/{spotify_id}"
    return f"https://open.spotify.com/search/{quote(name, safe='')}/artists"


_LIBRARY: dict = {}      # library.json -> (stamp, {key: Spotify id or None})


def library(paths) -> dict[str, str | None]:
    """Every artist in your Spotify library, as last read by a run."""
    path = Path(paths.cache) / "library.json"
    stamp, hit = _stamp(path), _LIBRARY.get(path)
    if hit is None or hit[0] != stamp:
        found: dict[str, str | None] = {}
        try:
            raw = safeio.read_json(path, default={}) if stamp else {}
        except Exception:  # noqa: BLE001 - only a cache
            raw = {}
        raw = raw if isinstance(raw, dict) else {}

        def names(v, ids=None):
            for i, n in enumerate(v if isinstance(v, list) else []):
                if isinstance(n, list) and n and isinstance(n[0], str):      # [name, id]
                    if len(n) > 1 and isinstance(n[1], str):
                        found[norm(n[0])] = found.get(norm(n[0])) or n[1]
                    n = n[0]
                if isinstance(n, dict):
                    n = n.get("name")
                if isinstance(n, str) and norm(n):
                    found.setdefault(norm(n))

        for part in ("tracks", "albums", "tracks_credits", "albums_credits", "playlists"):
            for v in (raw.get(part) or {}).values() if isinstance(raw.get(part), dict) else ():
                names(v.get("artists") if isinstance(v, dict) else v)
        names(raw.get("followed"))
        _LIBRARY.clear()
        hit = _LIBRARY[path] = (stamp, found)
    return hit[1]


def known(paths, fb) -> set[str]:
    """Artists that aren't new to you, or that you've said no to."""
    plus, minus = Opinions(paths.data).read()
    return (library(paths).keys() | plus.keys() | minus.keys() | {norm(n) for n in NeverList(paths.data).read()}
            | fb.data["artists"].keys())


def _turned_away(paths) -> set[str]:
    """Artists a run looked at and didn't trust to be human-made."""
    try:
        raw = safeio.read_json(Path(paths.cache) / "verdicts.json", default={})
    except Exception:  # noqa: BLE001 - only a cache
        raw = {}
    return {k.split("#")[0] for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else set()


# ---- the list of similar artists ------------------------------------------------------------------------------

def starts(paths, fb, today: dt.date) -> list[str]:
    """The hits to look around: the strongest of each genre in turn, so one genre doesn't fill the list."""
    facts, by = genres.load(paths.cache), defaultdict(list)
    for key, (name, _) in fb.hits(today).items():
        mine = genres.of(facts[key])[0] if key in facts else []
        by[mine[0] if mine else ""].append(name)
    out, rows = [], sorted(by.values(), key=len, reverse=True)
    for i in range(max(map(len, rows), default=0)):
        out += [r[i] for r in rows if i < len(r)]
    return out[:STARTS]


def similar(paths) -> dict | None:
    """{key: {"name", "score", "via"}} from the last find(), or None when there's no list yet."""
    got = _read(paths)
    return got["artists"] if got else None


def _read(paths) -> dict | None:
    try:
        raw = safeio.read_json(Path(paths.cache) / FILE, default=None)
        dt.date.fromisoformat(raw["date"])
        if raw.get("list") != LIST:
            return None
    except Exception:  # noqa: BLE001 - missing or unreadable: it's made again
        return None
    rows = raw.get("artists")
    raw["artists"] = {k: a for k, a in rows.items() if isinstance(a, dict) and isinstance(a.get("name"), str)
                      and isinstance(a.get("score"), (int, float)) and isinstance(a.get("via"), list)
                      and all(isinstance(v, str) for v in a["via"])} if isinstance(rows, dict) else {}
    return raw


def due(paths, fb, today: dt.date) -> bool:
    """Whether the list should be made (again)."""
    if len(fb.hits(today)) < FEW_HITS:
        return False
    got = _read(paths)
    return got is None or not 0 <= (today - dt.date.fromisoformat(got["date"])).days < FRESH_DAYS


def find(paths, fb, deezer, today: dt.date, should_stop=lambda: False) -> dict:
    """Make the list. Returns counts as genres.batch does, so the background check can treat both the same."""
    found: dict[str, dict] = {}
    skip = known(paths, fb) | _turned_away(paths)
    for name in starts(paths, fb, today):
        if should_stop():
            return {"looked": 0, "left": 0, "failed": False}
        try:
            rows = deezer.similar_artists(name, limit=SIMILAR)
        except ServiceUnavailable:
            return {"looked": 0, "left": 0, "failed": True}
        for r in rows:
            k = norm(r["name"])
            if k and k not in skip:
                a = found.setdefault(k, {"name": r["name"], "score": 0.0, "via": []})
                a["score"] = round(a["score"] + float(r.get("match") or 0), 3)
                a["via"].append(name)
    # Every hit gives its closest ones in turn. By score alone, one scene whose artists are all similar to each other
    # (jazz) would fill the list.
    turns: dict[str, list[str]] = defaultdict(list)
    for k in sorted(found, key=lambda k: (-found[k]["score"], k)):
        for name in found[k]["via"]:
            turns[name].append(k)
    best: dict[str, dict] = {}
    for i in range(max(map(len, turns.values()), default=0)):
        for name in turns:
            if i < len(turns[name]) and len(best) < LOOKED_UP:
                best.setdefault(turns[name][i], found[turns[name][i]])
    safeio.write_json(Path(paths.cache) / FILE, {"date": today.isoformat(), "list": LIST, "artists": best})
    return {"looked": 1, "left": len(best), "failed": False}


def wanted(paths, fb) -> dict[str, str]:
    """{key: name} of the similar artists whose genres are needed, closest first."""
    skip = known(paths, fb) | _turned_away(paths)
    return {k: a["name"] for k, a in (similar(paths) or {}).items() if k not in skip}


# ---- everything the page shows --------------------------------------------------------------------------------

def gather(paths, fb, today: dt.date) -> Maps:
    out, hits, facts = Maps(), fb.hits(today), genres.load(paths.cache)
    had = {k: a for k, a in fb.data["artists"].items() if a.get("recommended")}
    _, minus = Opinions(paths.data).read()
    ids, commas = library(paths), insights._comma_names(paths)
    for k, a in had.items():
        mine = genres.of(facts[k])[0] if k in facts else []
        out.artists[k] = Artist(k, a["name"], insights._state(fb, k, a, hits, minus), mine,
                                link=link(a["name"], a.get("spotify_id")))
    for k, because, _ in insights._led_to(paths):
        for name in insights.split_names(because, commas) if k in had else ():
            v = norm(name)
            if not v or v == k:
                continue
            if v not in out.artists:
                out.artists[v] = Artist(v, name, "own", link=link(name, ids.get(v)))
            elif out.artists[v].state == "own" and out.artists[v].name == v:       # early reports have the plain key
                out.artists[v].name, out.artists[v].link = name, link(name, ids.get(v))
            if v not in out.artists[k].via:
                out.artists[k].via.append(v)
    out.total, out.hits = len(had), sum(out.artists[k].state == "hits" for k in had)
    out.left = sum(1 for k in genres.pending(facts, insights.genre_wanted(fb), today) if k not in facts)
    _paths(out, had)
    circles = _circles(out, had)
    _suggest(out, paths, fb, facts, circles, today)
    _likeness(out)
    return out


ORDER = ("hits", "some", "heard", "unheard", "removed", "nope")


def _circles(out: Maps, had: dict) -> dict[str, Circle]:
    every: dict[str, Circle] = {}
    for k in sorted(had, key=lambda k: (ORDER.index(out.artists[k].state), out.artists[k].name.lower())):
        a = out.artists[k]
        for g in a.genres:
            c = every.setdefault(g, Circle(name=g))
            c.add(a.state)
            c.artists.append(a)
    rows = sorted(every.values(), key=lambda c: (-c.n, -c.hits, c.name))
    for least in FEWEST:
        shown = [c for c in rows if c.n >= least]
        if len(shown) >= ENOUGH:
            break
    out.circles, out.smaller = shown[:MAX_GENRES], len(rows) - len(shown[:MAX_GENRES])
    return every


def _suggest(out: Maps, paths, fb, facts: dict, mine: dict[str, Circle], today: dt.date) -> None:
    rows = similar(paths)
    if out.hits < FEW_HITS:
        return
    out.looking = rows is None or out.left > 0
    skip, shown = known(paths, fb) | _turned_away(paths), {c.name for c in out.circles}
    _, less = GenreChoices(paths.data).read()
    have = {norm(g) for g, c in mine.items() if c.n > BARELY or c.removed == c.n or g in shown} | less.keys()
    count = {norm(g): c.n for g, c in mine.items()}
    found: dict[str, list] = defaultdict(list)
    todo = [k for k in rows or {} if k not in skip]
    new = set(genres.pending(facts, dict.fromkeys(todo, ""), today)) - facts.keys()
    out.looking, out.similar = out.looking or bool(new), (len(todo) - len(new), len(todo))
    for k in todo:
        theirs = genres.of(facts[k])[0] if k in facts else []
        for g in theirs:
            if norm(g) not in have and SAME.get(norm(g)) not in have:
                found[g].append((k, rows[k], theirs))
    ranked = []
    for g, them in found.items():
        if len(them) < TRY_ARTISTS:
            continue
        near: dict[str, float] = defaultdict(float)
        for _, a, theirs in them:
            for other in theirs:                               # what the same artists also play says most
                near[other] += 1 if other in shown else 0
            for v in a["via"]:
                led = out.artists.get(norm(v))
                for other in led.genres if led else ():
                    near[other] += 0.25 if other in shown else 0
        top = max(near.values(), default=0)
        close = [n for n, x in sorted(near.items(), key=lambda t: (-t[1], t[0])) if x >= top / 2 > 0 and mine[n].hits][:3]
        if close:
            liked = sum(mine[n].share for n in close) / len(close)
            ranked.append((sum(a["score"] for _, a, _ in them) * liked, g, close, them))
    taken: list[set[str]] = []
    ranked.sort(key=lambda r: (-r[0], r[1]))
    first: dict[str, tuple] = {}
    for r in ranked:
        first.setdefault(r[2][0], r)            # one for each of your genres before a second for any
    for r in [*first.values(), *(r for r in ranked if r not in first.values())]:
        _, g, close, them = r
        who = {k for k, _, _ in them}
        if any(len(who & t) * 2 > min(len(who), len(t)) for t in taken):
            continue                                           # another name for much the same artists
        taken.append(who)
        them.sort(key=lambda t: (-t[1]["score"], t[0]))
        out.tries.append(Try(g, count.get(norm(g), 0), close, [Artist(k, a["name"], "new", theirs, [norm(v) for v in a["via"]], link(a["name"]))
                                        for k, a, theirs in them[:TRY_NAMES]]))
        if len(out.tries) == TRY_SHOWN:
            break


def _likeness(out: Maps) -> None:
    """How much each two circles have in common, from 0 to 1. A suggested genre sits by the ones it's close to."""
    sets, n = [{a.key for a in c.artists} for c in out.circles], len(out.circles)
    for i in range(n):
        for j in range(i + 1, n):
            both = len(sets[i] & sets[j])
            if both:
                s = out.likeness[i, j] = both / min(len(sets[i]), len(sets[j]))
                if both > 1 and s >= LINKED:
                    out.links.append((i, j))
    at = {c.name: i for i, c in enumerate(out.circles)}
    for t, x in enumerate(out.tries):
        for name in x.near:
            out.likeness[at[name], n + t] = 0.55
            out.links.append((at[name], n + t))


def _paths(out: Maps, had: dict) -> None:
    """Put every artist under one of those that led to them. Oldest first: a path only goes forward in time."""
    placed, kids = {k for k, a in out.artists.items() if a.state == "own"}, defaultdict(list)
    waiting = sorted((k for k in had if out.artists[k].via), key=lambda k: (min(had[k]["recommended"]), k))
    while waiting:
        later = []
        for k in waiting:
            above = next((v for v in out.artists[k].via if v in placed), None)
            if above is None:
                later.append(k)
            else:
                kids[above].append(k)
                placed.add(k)
        if len(later) == len(waiting):
            # Started from an artist whose own start isn't known any more (a deleted report): they begin a path.
            top = next((v for k in later for v in out.artists[k].via if not out.artists[v].via), None)
            if top is None:
                break
            placed.add(top)
        waiting = later

    def size(k) -> list[str]:
        below, todo = [], list(kids.get(k, ()))
        while todo:
            c = todo.pop()
            below.append(c)
            todo += kids.get(c, ())
        return below

    under = {k: size(k) for k in kids}
    order = {s: i for i, s in enumerate(ORDER)}
    for k, rows in kids.items():
        out.children[k] = sorted(rows, key=lambda c: (-len(under.get(c, ())), order[out.artists[c].state],
                                                      out.artists[c].name.lower()))
    below = {c for rows in kids.values() for c in rows}
    tops = [(k, len(under[k]), sum(out.artists[c].state == "hits" for c in under[k])) for k in kids if k not in below]
    out.roots = sorted(tops, key=lambda r: (-r[1], -r[2], out.artists[r[0]].name.lower()))

    led: dict[str, Tally] = defaultdict(Tally)       # here an artist counts for everyone who led to them, as on Insights
    for k in had:
        for v in out.artists[k].via:
            if out.artists[v].state == "hits":
                led[v].add(out.artists[k].state)
    good = [(t, k) for k, t in led.items() if t.reactions >= insights.JUDGE_AFTER and t.share >= LEADS_ON]
    if good:
        t, k = max(good, key=lambda g: (g[0].share, g[0].hits, g[1]))
        out.note = Takeaway(f"{out.artists[k].name} is a hit that keeps leading to more",
                            f"All {t.n} artists they led to were hits too." if t.hits == t.n
                            else f"{t.hits} of the {t.n} artists they led to were hits too.")


# ---- where the circles go --------------------------------------------------------------------------------------

def arrange(n: int, likeness: dict[tuple[int, int], float], rounds: int = 80, tries: int = 3) -> list[tuple[float, float]]:
    """A place for each of n circles, from (0, 0) to (1, 1): the more two have in common, the closer they are. The same
    numbers always give the same map (stress majorization, from a few fixed starting points)."""
    if n < 2:
        return [(0.5, 0.5)] * n
    want = [[1.85] * n for _ in range(n)]
    for (i, j), s in likeness.items():
        want[i][j] = want[j][i] = 0.25 + 1.6 * (1 - min(s, 1.0) ** 0.6)
    best, least = None, math.inf
    for t in range(tries):
        r = random.Random(t)
        at = [(r.random(), r.random()) for _ in range(n)]
        for _ in range(rounds):
            new, stress = [], 0.0
            for i, (x, y) in enumerate(at):
                sx = sy = 0.0
                row = want[i]
                for j, (u, v) in enumerate(at):
                    if i != j:
                        dx, dy = x - u, y - v
                        far = math.hypot(dx, dy) or 1e-9
                        stress += (far - row[j]) ** 2
                        f = row[j] / far
                        sx += dx * f
                        sy += dy * f
                new.append((sx / n, sy / n))
            at = new
        if stress < least:
            best, least = at, stress
    xs, ys = [p[0] for p in best], [p[1] for p in best]
    w, h = max(xs) - min(xs) or 1, max(ys) - min(ys) or 1
    return [((x - min(xs)) / w, (y - min(ys)) / h) for x, y in best]


def beside(at: list[tuple[float, float]], near: list[int]) -> tuple[float, float]:
    """A place for a suggested genre by the circles it's close to, above all the first. It's found after the others have
    theirs, so your own genres stay where they are when the suggestions change."""
    weights = [4, *[1] * (len(near) - 1)]
    x, y = (sum(w * at[i][axis] for w, i in zip(weights, near)) / sum(weights) for axis in (0, 1))
    # A little away from the middle of the map, where there's more room.
    far = math.hypot(x - .5, y - .5) or 1
    return min(max(x + .08 * (x - .5) / far, 0), 1), min(max(y + .08 * (y - .5) / far, 0), 1)


def spread(at: list[tuple[float, float]], sizes: list[tuple[float, float]], width: float, height: float,
           rounds: int = 400) -> list[tuple[float, float]]:
    """Fit the places into width x height and push boxes of these sizes (a circle with its name) apart."""
    pts = [[w / 2 + x * max(width - w, 0), h / 2 + y * max(height - h, 0)] for (x, y), (w, h) in zip(at, sizes)]
    for _ in range(rounds):
        moved = False
        for i, (p, (wi, hi)) in enumerate(zip(pts, sizes)):
            for q, (wj, hj) in zip(pts[:i], sizes):
                dx, dy = p[0] - q[0], p[1] - q[1]
                ox, oy = (wi + wj) / 2 - abs(dx), (hi + hj) / 2 - abs(dy)
                if ox > 0.5 and oy > 0.5:
                    moved, axis, by = True, int(ox >= oy), min(ox, oy) / 2 + 0.2
                    by = -by if (dx, dy)[axis] < 0 else by
                    p[axis] += by
                    q[axis] -= by
        for p, (w, h) in zip(pts, sizes):
            p[0] = min(max(p[0], w / 2), max(width - w / 2, w / 2))
            p[1] = min(max(p[1], h / 2), max(height - h / 2, h / 2))
        if not moved:
            break
    return [(x, y) for x, y in pts]


def inside(n: int) -> list[tuple[float, float]]:
    """Places for n dots in a circle with radius 1, evenly, from the middle out."""
    turn = math.pi * (3 - math.sqrt(5))
    return [(0.84 * math.sqrt((i + .5) / n) * math.cos(i * turn), 0.84 * math.sqrt((i + .5) / n) * math.sin(i * turn))
            for i in range(n)]
