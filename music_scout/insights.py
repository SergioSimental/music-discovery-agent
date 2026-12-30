"""What your past playlists say: which of your artists lead to hits, and what to change. No Qt here.

    gather(paths, feedback, today)    everything the Insights page shows, worked out from the learning log (what
                                      you did with each artist) and the reports (which artist led to it)

A takeaway is only given when the numbers are clear enough. Otherwise it says so, rather than guess.
"""
from __future__ import annotations

import datetime as dt
import math
from collections import defaultdict
from dataclasses import dataclass, field
from statistics import median

from . import genres, safeio
from .deezer import Deezer
from .appdata import NeverList, Opinions, StopSimilar, _stamp, list_reports, parse_report, read_report
from .util import norm

JUDGE_AFTER = 8        # reactions before a starting artist is called good or bad
BEST_SHOWN = 5
MIN_GROUP = 20         # artists needed on each side of a comparison
GENRE_GROUP = 12       # ...and in one genre, which is compared with everything else
CLEAR_GENRE = 2.5      # with many genres, one of them stands out by luck more easily
CLEAR = 2.0            # how many standard errors apart two hit rates must be
FAN_EDGES = (1_000, 5_000, 25_000, 100_000, 250_000)
FAN_NAMES = ("Under 1k", "1k–5k", "5k–25k", "25k–100k", "100k–250k", "Over 250k")
FAN_SPLITS = (1_000, 5_000, 25_000)


@dataclass
class Tally:
    """How many artists became what."""
    hits: int = 0
    some: int = 0
    heard: int = 0          # played, nothing since
    unheard: int = 0        # no play recorded
    removed: int = 0
    nope: int = 0           # of the removed: the ones you said weren't for you

    def add(self, state: str) -> None:
        if state == "nope":
            self.removed += 1
        setattr(self, state, getattr(self, state) + 1)

    @property
    def n(self) -> int:
        return self.hits + self.some + self.heard + self.unheard + self.removed

    @property
    def reactions(self) -> int:
        """A removal is only a reaction once you've said it was "Not for me": without that, it says nothing."""
        return self.hits + self.some + self.nope

    @property
    def share(self) -> float:
        """Hits among all of them: what the page shows."""
        return self.hits / self.n if self.n else 0.0

    @property
    def rate(self) -> float:
        """Hits among the ones that can tell us something: what conclusions are drawn from."""
        n = self.n - (self.removed - self.nope)
        return self.hits / n if n else 0.0


@dataclass
class Start(Tally):
    """An artist Music Scout started from, and what became of the artists it led to."""
    key: str = ""
    name: str = ""
    past_hit: bool = False
    stopped: bool = False   # you turned off finding artists like this one


@dataclass
class Genre(Tally):
    """The artists of one genre, what became of them, and who led to them. An artist can be in several."""
    name: str = ""
    names: dict[str, list[str]] = field(default_factory=dict)     # state -> artists, best known first
    led: list[Start] = field(default_factory=list)                # most artists first

    @property
    def judged(self) -> bool:
        return self.reactions >= JUDGE_AFTER


@dataclass
class Takeaway:
    title: str
    text: str
    clear: bool = True      # False: not enough to go on, or nothing stands out


@dataclass
class Insights:
    total: Tally = field(default_factory=Tally)
    best: list[Start] = field(default_factory=list)
    worst: list[Start] = field(default_factory=list)     # more "Not for me" than hits, then the ones you turned off
    unanswered: int = 0                                  # removals you haven't given a reason for
    top: Start | None = None
    own: Tally = field(default_factory=Tally)
    past: Tally = field(default_factory=Tally)
    fans: list[Tally] = field(default_factory=list)      # one per FAN_NAMES
    typical_fans: int | None = None
    cutoff: int | None = None                            # None: no limit
    genres: list[Genre] = field(default_factory=list)    # most hits for its size first; too early to judge last
    broad: list[Genre] = field(default_factory=list)     # artists with only a broad label, such as "Electronic"
    no_genre: int = 0                                    # looked up, and nothing usable found
    genre_left: int = 0                                  # still to look up
    genre_note: Takeaway | None = None
    starts: Takeaway | None = None
    balance: Takeaway | None = None
    cutoff_note: Takeaway | None = None


# ---- which artist led to which ------------------------------------------------------------------------------

_REPORTS: dict = {}      # path -> (stamp, [(artist key, "because" text, learned)])
_COMMAS: dict = {}       # library.json -> (stamp, keys of names with a comma)


def _led_to(paths) -> list[tuple[str, str, bool]]:
    """(artist key, "Because you like" text, found through past hits) for every pick in a real run's report."""
    out, seen = [], set()
    for e in list_reports(paths.reports):
        if e.preview:
            continue
        seen.add(e.path)
        stamp, hit = _stamp(e.path), _REPORTS.get(e.path)
        if hit is None or hit[0] != stamp:
            picks = parse_report(read_report(e.path)).picks
            hit = _REPORTS[e.path] = (stamp, [(norm(p.name), p.because, p.learned) for p in picks if p.because])
        out += hit[1]
    for p in [p for p in _REPORTS if p not in seen]:
        del _REPORTS[p]
    return out


def genre_wanted(fb) -> dict[str, str]:
    """{key: name} of everyone whose genres are needed: the artists you've had, newest first."""
    mine = [(k, a) for k, a in fb.data["artists"].items() if a.get("recommended")]
    return {k: a["name"] for k, a in sorted(mine, key=lambda x: max(x[1]["recommended"]), reverse=True)}


def _comma_names(paths) -> set[str]:
    """Artists in your library whose own name has a comma ("Tyler, The Creator"): reports separate artists with
    commas too, so these have to be put back together."""
    path = paths.cache / "library.json"
    stamp, hit = _stamp(path), _COMMAS.get(path)
    if hit is None or hit[0] != stamp:
        names: set[str] = set()

        def walk(x):
            if isinstance(x, str):
                if ", " in x and len(x) < 100:
                    names.add(norm(x))
            elif isinstance(x, dict):
                for v in x.values():
                    walk(v)
            elif isinstance(x, list):
                for v in x:
                    walk(v)
        try:
            walk(safeio.read_json(path, default={}) if stamp else {})
        except Exception:  # noqa: BLE001 - only a nicety: without it such a name counts as two
            pass
        _COMMAS.clear()
        hit = _COMMAS[path] = (stamp, names)
    return hit[1]


def split_names(because: str, commas: set[str]) -> list[str]:
    parts, out, i = [p.strip() for p in because.split(", ") if p.strip()], [], 0
    while i < len(parts):
        for j in range(min(len(parts), i + 4), i + 1, -1):
            if norm(", ".join(parts[i:j])) in commas:
                break
        else:
            j = i + 1
        out.append(", ".join(parts[i:j]))
        i = j
    return out


# ---- the numbers --------------------------------------------------------------------------------------------

def _state(fb, key: str, a: dict, hits, not_for_me: dict) -> str:
    """What became of an artist, in the same groups as Past playlists. "nope" is a removal you explained."""
    if key in not_for_me:
        return "nope"
    if key in hits:
        return "hits"
    if a.get("removed") and not fb.liked(key):
        return "removed"
    if a.get("ever_positive"):
        return "some"
    return "heard" if any(a.get("scout_plays", {}).values()) else "unheard"


@dataclass
class Removal:
    """An artist you removed without saying why."""
    key: str
    name: str
    via: list[str]          # the artists that led to them
    picked: str             # the day of the playlist (ISO), '' if unknown


def unanswered(paths, fb) -> list[Removal]:
    """Artists who are out that you haven't given a reason for, newest first. One removed song isn't asked about: it
    says something about the song, not the artist. Marking one in feedback.txt (either way) or
    known_artists.txt is an answer."""
    plus, minus = Opinions(paths.data).read()
    known, out = {norm(n) for n in NeverList(paths.data).read()}, fb.out(minus)
    rows = [(max(a["removed"].values()), k, a) for k, a in fb.data["artists"].items()
            if k in out and a.get("recommended") and k not in plus and k not in minus and k not in known]
    if not rows:
        return []
    commas, via = _comma_names(paths), defaultdict(list)
    for key, because, _ in _led_to(paths):
        via[key] += [n for n in split_names(because, commas) if n not in via[key]]
    rows.sort(key=lambda r: (r[0], r[1]), reverse=True)
    return [Removal(k, a["name"], via.get(k, []), max(a["recommended"])) for _, k, a in rows]


def gather(paths, fb, today: dt.date, max_listeners: int | None = None, balance: int = 60) -> Insights:
    """max_listeners and balance: as in Settings (None: the default cutoff; 0: no limit)."""
    out = Insights(fans=[Tally() for _ in FAN_NAMES])
    hits = fb.hits(today)
    artists = {k: a for k, a in fb.data["artists"].items() if a.get("recommended")}
    _, minus = Opinions(paths.data).read()
    state = {k: _state(fb, k, a, hits, minus) for k, a in artists.items()}
    out.unanswered = len(unanswered(paths, fb))
    commas = _comma_names(paths)
    via: dict[str, set[str]] = defaultdict(set)
    names: dict[str, str] = {}
    learned: set[str] = set()
    from_hits: set[str] = set()
    for key, because, was_learned in _led_to(paths):
        if key not in artists:
            continue
        if was_learned:
            learned.add(key)
        for name in split_names(because, commas):
            k = norm(name)
            if not k:
                continue
            via[key].add(k)
            if names.get(k, k) == k:      # some early reports only have the plain key, "animalcollective"
                names[k] = name
            if k in artists:
                from_hits.add(k)
    stopped = {norm(n): n for n in StopSimilar(paths.data).read()}
    starts: dict[str, Start] = {}
    for key, s in state.items():
        out.total.add(s)
        (out.past if key in learned else out.own).add(s)
        n = artists[key].get("audience")
        if isinstance(n, int):
            out.fans[sum(n >= edge for edge in FAN_EDGES)].add(s)
        for k in via.get(key, ()):
            if k not in starts:
                shown = artists[k]["name"] if k in artists else names[k]
                starts[k] = Start(key=k, name=shown, past_hit=k in from_hits, stopped=k in stopped)
            starts[k].add(s)
    for k, n in stopped.items():
        starts.setdefault(k, Start(key=k, name=n, stopped=True))

    _genres(out, paths, fb, state, artists, via, names, today)

    judged = [s for s in starts.values() if s.reactions >= JUDGE_AFTER and not s.stopped]
    out.best = sorted((s for s in judged if s.hits > s.nope), key=lambda s: (-s.hits, -s.rate, s.name))[:BEST_SHOWN]
    out.top = out.best[0] if out.best else None
    bad = sorted((s for s in judged if s.nope > s.hits), key=lambda s: (s.hits - s.nope, s.name))
    # Artists found through these would skew any other comparison, also after you've turned them off.
    skew = bad + [s for s in starts.values() if s.stopped and s.reactions >= JUDGE_AFTER and s.nope > s.hits]
    out.worst = bad + sorted((s for s in starts.values() if s.stopped), key=lambda s: s.name.lower())
    fans = [a["audience"] for k, a in artists.items() if state[k] == "hits" and isinstance(a.get("audience"), int)]
    out.typical_fans = int(median(fans)) if fans else None

    out.cutoff = Deezer.default_max_audience if max_listeners is None else max_listeners or None

    keys, skewed = {s.key for s in bad}, {s.key for s in skew}
    theirs, own_rest, own_fair, past_fair = Tally(), Tally(), Tally(), Tally()
    for key, s in state.items():
        led = via.get(key, set())
        if led & keys:
            theirs.add(s)
        elif key not in learned:
            own_rest.add(s)
        if not led & skewed:
            (past_fair if key in learned else own_fair).add(s)
    left_out = f"This leaves out artists found through {_names(skew)}." if skew else ""
    out.starts = _starts(out, bad, theirs)
    out.genre_note = _genre_note(out, bad)
    out.balance = _balance(out, bad, own_rest, own_fair, past_fair, balance, left_out)
    out.cutoff_note = _fans(out, artists, state, {k for k in artists if via.get(k, set()) & skewed}, left_out)
    return out


def _genres(out: Insights, paths, fb, state: dict, artists: dict, via: dict, names: dict, today: dt.date) -> None:
    facts = genres.load(paths.cache)
    out.genre_left = sum(1 for k in genres.pending(facts, genre_wanted(fb), today) if k not in facts)
    found: tuple[dict[str, Genre], dict[str, Genre]] = {}, {}        # genres, broad labels
    starts: dict[int, dict[str, Start]] = defaultdict(dict)
    for k in sorted(state, key=lambda k: (-(artists[k].get("audience") or 0), artists[k]["name"].lower())):
        if k not in facts:
            continue
        mine, broad = genres.of(facts[k])
        out.no_genre += not mine and broad is None
        for name, into in [(g, found[0]) for g in mine] + ([(broad, found[1])] if broad else []):
            g = into.setdefault(name, Genre(name=name))
            g.add(state[k])
            g.names.setdefault("removed" if state[k] == "nope" else state[k], []).append(artists[k]["name"])
            for v in via.get(k, ()):
                led = starts[id(g)].setdefault(v, Start(key=v, name=artists[v]["name"] if v in artists else names[v]))
                led.add(state[k])
    for g in [*found[0].values(), *found[1].values()]:
        g.led = sorted(starts[id(g)].values(), key=lambda s: (-s.n, -s.hits, s.name.lower()))
    judged = [g for g in found[0].values() if g.judged]
    early = [g for g in found[0].values() if not g.judged]               # the ones closest to the chart first
    out.genres = sorted(judged, key=lambda g: (-g.share, -g.n, -g.hits, g.name)) \
        + sorted(early, key=lambda g: (-g.reactions, -g.n, g.name))
    out.broad = sorted(found[1].values(), key=lambda g: (-g.n, g.name))


# ---- takeaways ----------------------------------------------------------------------------------------------

def pct(x: float) -> str:
    return f"{x * 100:.0f}%"


def _names(starts: list[Start]) -> str:
    n = [s.name for s in starts]
    return n[0] if len(n) == 1 else ", ".join(n[:-1]) + " and " + n[-1]


def _count(n: int, one: str) -> str:
    return f"{n:,} {one}{'' if n == 1 else 's'}"


def _differ(a: Tally, b: Tally, least: int = MIN_GROUP) -> float:
    """How far apart two hit rates are, in standard errors (0 when either group is too small to say)."""
    if min(a.n, b.n) < least:
        return 0.0
    p = (a.hits + b.hits) / (a.n + b.n)
    se = math.sqrt(p * (1 - p) * (1 / a.n + 1 / b.n))
    return (a.rate - b.rate) / se if se else 0.0


def _starts(x: Insights, bad: list[Start], theirs: Tally) -> Takeaway:
    if bad:
        share = theirs.nope / x.total.nope if x.total.nope else 0
        part = theirs.n / x.total.n if x.total.n else 0
        them = _names(bad)
        turn = "turn it off" if len(bad) == 1 else "turn both off" if len(bad) == 2 else "turn them off"
        cost = (f"that would have cost you up to {theirs.hits} of {_count(x.total.hits, 'hit')}" if theirs.hits
                else "that wouldn't have cost you a single hit")
        if x.total.nope >= JUDGE_AFTER and share >= 0.4 and share >= 1.5 * part:
            title = f"{theirs.nope} of the {x.total.nope} artists you marked “Not for me” came through {them}"
            led = f"{'It' if len(bad) == 1 else 'They'} led to only {theirs.n} of your {x.total.n} artists."
        else:
            title = f"{them} {'leads' if len(bad) == 1 else 'lead'} to more “Not for me” than hits"
            led = f"{theirs.nope} “Not for me” against {_count(theirs.hits, 'hit')} so far."
        return Takeaway(title, f"{led} Try: {turn} below. In your playlists so far, {cost}.")
    if x.top is None:
        return Takeaway("Not enough reactions yet",
                        f"A starting artist is judged after {JUDGE_AFTER} reactions to the artists it led to.", False)
    if x.top.rate >= x.total.rate + 0.15:
        return Takeaway(f"{x.top.name} is your best starting point: {x.top.hits} of {x.top.n} were hits",
                        f"Across all your artists it's {pct(x.total.share)}. Nothing to change: Music Scout already "
                        "starts from your top artists and past hits.")
    return Takeaway("No clear pattern yet", "None of your starting artists stands out, good or bad.", False)


def _genre_note(x: Insights, bad: list[Start]) -> Takeaway:
    """The surest genre, and the weakest unless a bad starting artist explains it."""
    if x.genre_left:
        return Takeaway("Still looking up genres", "What stands out shows here once everyone has been looked up.", False)
    judged = [g for g in x.genres if g.judged]
    if len(judged) < 2:
        return Takeaway("Not enough reactions yet", f"A genre is judged after {JUDGE_AFTER} reactions to its artists, and "
                        "it takes two of them to compare.", False)

    def against_the_rest(g: Genre) -> float:
        """How far apart. Artists you haven't heard yet say little about a genre: calling it weak has to hold without
        them too, and calling it your surest mustn't come from them alone."""
        parts = ("hits", "some", "heard", "unheard", "removed", "nope")
        mine, rest = [getattr(g, f) for f in parts], [getattr(x.total, f) - getattr(g, f) for f in parts]
        z = _differ(Tally(*mine), Tally(*rest), GENRE_GROUP)
        mine[3] = rest[3] = 0
        heard = _differ(Tally(*mine), Tally(*rest), GENRE_GROUP)
        return max(z, heard) if z < 0 else z if heard >= 1 else 0.0
    apart = {g.name: against_the_rest(g) for g in judged}
    best = max((g for g in judged if apart[g.name] >= CLEAR_GENRE), key=lambda g: (g.share, g.n), default=None)
    worst = min((g for g in judged if apart[g.name] <= -CLEAR_GENRE), key=lambda g: (g.share, -g.n), default=None)
    weak = ""
    if worst:
        them = {s.key for s in bad}
        blamed = [s for s in worst.led if s.key in them and s.nope]
        if blamed and worst.nope and sum(s.nope for s in blamed) >= .6 * worst.nope:
            weak = (f"{worst.name} looks weakest at {pct(worst.share)}, but most of the artists there you marked “Not for "
                    f"me” came through {_names(blamed)}. Turning {'that artist' if len(blamed) == 1 else 'those'} off "
                    "under Artists helps more than avoiding the genre.")
        else:
            weak = f"{worst.name} is your weakest: {worst.hits} of {worst.n}."
    if best:
        did = f"all {best.n}" if best.hits == best.n else f"{best.hits} of {best.n}"
        return Takeaway(f"{best.name} is your surest genre: {did} were hits",
                        f"Across all your artists it's {pct(x.total.share)}. {weak}".strip())
    if worst:
        return Takeaway(f"{worst.name} is your weakest genre: {worst.hits} of {worst.n} were hits",
                        f"Across all your artists it's {pct(x.total.share)}." if weak.startswith(f"{worst.name} is")
                        else weak)
    return Takeaway("No clear pattern yet", "None of your genres stands out, good or bad.", False)


def _balance(x: Insights, bad: list[Start], own_rest: Tally, own: Tally, past: Tally, balance: int,
             left_out: str) -> Takeaway:
    if min(x.own.reactions, x.past.reactions) < MIN_GROUP:
        return Takeaway("Not enough reactions yet",
                        f"Comparing the two needs at least {MIN_GROUP} reactions to each.", False)
    blamed = x.own.nope - own_rest.nope
    if bad and own_rest.n >= MIN_GROUP and own_rest.rate - x.own.rate >= 0.05 and blamed * 2 >= x.own.nope:
        them = "it" if len(bad) == 1 else "those two" if len(bad) == 2 else "those"
        return Takeaway("The balance isn't what's causing removals",
                        f"Without {_names(bad)}, your top artists would be at {pct(own_rest.rate)} hits instead of "
                        f"{pct(x.own.rate)}. Try: turn {them} off first and leave the balance alone.")
    z = _differ(own, past)
    if abs(z) >= CLEAR:
        better, worse, to = ((own, past, "your own taste") if z > 0 else (past, own, "past hits"))
        title = "Your own top artists work better" if z > 0 else "Your past hits work better"
        most = balance >= 100 if z > 0 else balance <= 0
        return Takeaway(f"{title}: {pct(better.rate)} hits against {pct(worse.rate)}",
                        (("The balance in Settings already leans that way as far as it can." if most else
                          f"Try: move the balance toward {to} in Settings. It's at {balance}% your own taste now.")
                         + f" {left_out}").strip())
    return Takeaway("Both work about as well", f"Leave the balance at {balance}% your own taste. {left_out}".strip())


def _fans(x: Insights, artists: dict, state: dict, skewed: set[str], left_out: str) -> Takeaway:
    """skewed: artists found through a bad starting artist. Those say more about that artist than about fans, so
    they're left out of the comparison (Dec 28: without them, a 15-point gap shrank to 9)."""
    known = [(a["audience"], state[k], k in skewed) for k, a in artists.items() if isinstance(a.get("audience"), int)]

    def group(test, everyone: bool = False) -> Tally:
        t = Tally()
        for n, s, out in known:
            if test(n) and (everyone or not out):
                t.add(s)
        return t
    advice, warn = _cutoff_advice(x, lambda test: group(test, everyone=True))
    best = max(((_differ(group(lambda n: n < at), group(lambda n: n >= at)), at) for at in FAN_SPLITS),
               key=lambda t: abs(t[0]))
    z, at = best
    if abs(z) >= CLEAR:
        low, high = group(lambda n: n < at), group(lambda n: n >= at)
        if z > 0:
            return Takeaway(f"Artists under {at:,} fans suit you best: {pct(low.rate)} were hits",
                            " ".join(f"Above {at:,} fans it's {pct(high.rate)}. {left_out} {advice}".split()))
        return Takeaway(f"Artists above {at:,} fans suit you best: {pct(high.rate)} were hits",
                        " ".join(f"Under {at:,} fans it's {pct(low.rate)}. {left_out} {advice}".split()))
    if warn:
        return Takeaway("Better-known artists bring more “Not for me” than hits", advice)
    if len(known) < 2 * MIN_GROUP:
        return Takeaway("Not enough artists yet", f"This needs at least {2 * MIN_GROUP}.", False)
    return Takeaway("No clear pattern yet", " ".join("How well known an artist is makes little difference for you. "
                                                     f"{left_out} {advice}".split()), False)


def _cutoff_advice(x: Insights, group) -> tuple[str, bool]:
    """What the next lower cutoff would have done to your playlists so far. (text, whether to lower it)"""
    for lower in (250_000, 100_000, 25_000):
        if x.cutoff is not None and lower >= x.cutoff:
            continue
        above = group(lambda n: n >= lower)
        if above.n < 10:
            continue
        if above.nope > above.hits and above.reactions >= JUDGE_AFTER:
            return (f"Try: set the mainstream cutoff to {lower:,} in Settings. In your playlists so far, that would "
                    f"have avoided {_count(above.nope, 'artist')} you didn't like and cost you {_count(above.hits, 'hit')}."), True
        if above.hits > above.nope:
            what = "cutoff" if x.cutoff else "cutoff off"
            did = "lowering it to" if x.cutoff else "a cutoff of"
            avoid = f" to avoid {_count(above.nope, 'artist')} you didn't like" if above.nope else " and avoided nothing"
            return f"Leave the {what}: {did} {lower:,} would have cost you {_count(above.hits, 'hit')}{avoid}.", False
        return "", False
    return "", False
