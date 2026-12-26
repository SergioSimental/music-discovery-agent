"""What your past playlists say: which of your artists lead to hits, and what to change. No Qt here.

    gather(paths, feedback, today)    everything the Insights page shows, worked out from the learning log (what
                                      you did with each artist) and the reports (which artist led to it)

A takeaway is only given when the numbers are clear enough. Otherwise it says so, rather than guess.
"""
from __future__ import annotations

import datetime as dt
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from statistics import median

from . import safeio
from .appdata import StopSimilar, _stamp, list_reports, parse_report, read_report
from .util import norm

JUDGE_AFTER = 8        # reactions before a starting artist is called good or bad
BEST_SHOWN = 5
MIN_GROUP = 20         # artists needed on each side of a comparison
CLEAR = 2.0            # how many standard errors apart two hit rates must be
STATES = ("hits", "some", "waiting", "removed")
FAN_EDGES = (1_000, 5_000, 25_000, 100_000, 250_000)
FAN_NAMES = ("Under 1k", "1k–5k", "5k–25k", "25k–100k", "100k–250k", "Over 250k")
FAN_SPLITS = (1_000, 5_000, 25_000)


@dataclass
class Tally:
    """How many artists became what."""
    hits: int = 0
    some: int = 0
    waiting: int = 0        # no reaction yet
    removed: int = 0

    def add(self, state: str) -> None:
        setattr(self, state, getattr(self, state) + 1)

    @property
    def n(self) -> int:
        return self.hits + self.some + self.waiting + self.removed

    @property
    def reactions(self) -> int:
        return self.hits + self.some + self.removed

    @property
    def rate(self) -> float:
        return self.hits / self.n if self.n else 0.0


@dataclass
class Start(Tally):
    """An artist Music Scout started from, and what became of the artists it led to."""
    key: str = ""
    name: str = ""
    past_hit: bool = False
    stopped: bool = False   # you turned off finding artists like this one


@dataclass
class Takeaway:
    title: str
    text: str
    clear: bool = True      # False: not enough to go on, or nothing stands out


@dataclass
class Insights:
    total: Tally = field(default_factory=Tally)
    best: list[Start] = field(default_factory=list)
    worst: list[Start] = field(default_factory=list)     # more removals than hits, then the ones you turned off
    top: Start | None = None
    own: Tally = field(default_factory=Tally)
    past: Tally = field(default_factory=Tally)
    fans: list[Tally] = field(default_factory=list)      # one per FAN_NAMES
    typical_fans: int | None = None
    cutoff: int | None = None                            # None: no limit
    cutoff_was: tuple[int, str] | None = None            # (the one before, the day it changed)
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

def _state(fb, key: str, a: dict, hits, today: dt.date) -> str:
    if key in hits:
        return "hits"
    if a.get("removed") or "manual_minus" in a.get("signals", {}):
        return "removed"
    return "some" if a.get("ever_positive") or fb.affinity(key, today) > 0 else "waiting"


def gather(paths, fb, today: dt.date, max_listeners: int | None = None, balance: int = 60) -> Insights:
    """max_listeners and balance: as in Settings (None: the cutoff is learned; 0: no limit)."""
    out = Insights(fans=[Tally() for _ in FAN_NAMES])
    hits = fb.hits(today)
    artists = {k: a for k, a in fb.data["artists"].items() if a.get("recommended")}
    state = {k: _state(fb, k, a, hits, today) for k, a in artists.items()}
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

    judged = [s for s in starts.values() if s.reactions >= JUDGE_AFTER and not s.stopped]
    out.best = sorted((s for s in judged if s.hits > s.removed), key=lambda s: (-s.hits, -s.rate, s.name))[:BEST_SHOWN]
    out.top = out.best[0] if out.best else None
    bad = sorted((s for s in judged if s.removed > s.hits), key=lambda s: (s.hits - s.removed, s.name))
    out.worst = bad + sorted((s for s in starts.values() if s.stopped), key=lambda s: s.name.lower())
    fans = [a["audience"] for k, a in artists.items() if state[k] == "hits" and isinstance(a.get("audience"), int)]
    out.typical_fans = int(median(fans)) if fans else None

    if max_listeners is None:
        out.cutoff = fb.data.get("learned_max") or 500_000
        history = [h for h in fb.data.get("learned_max_history") or [] if isinstance(h, dict)]
        if history and history[-1].get("to") == out.cutoff and history[-1].get("from"):
            out.cutoff_was = (history[-1]["from"], history[-1]["date"])
    else:
        out.cutoff = max_listeners or None

    keys = {s.key for s in bad}
    theirs, own_rest = Tally(), Tally()
    for key, s in state.items():
        if via.get(key, set()) & keys:
            theirs.add(s)
        elif key not in learned:
            own_rest.add(s)
    out.starts = _starts(out, bad, theirs)
    out.balance = _balance(out, bad, own_rest, balance)
    out.cutoff_note = _fans(out, artists, state)
    return out


# ---- takeaways ----------------------------------------------------------------------------------------------

def pct(x: float) -> str:
    return f"{x * 100:.0f}%"


def _names(starts: list[Start]) -> str:
    n = [s.name for s in starts]
    return n[0] if len(n) == 1 else ", ".join(n[:-1]) + " and " + n[-1]


def _count(n: int, one: str) -> str:
    return f"{n:,} {one}{'' if n == 1 else 's'}"


def _differ(a: Tally, b: Tally) -> float:
    """How far apart two hit rates are, in standard errors (0 when either group is too small to say)."""
    if min(a.n, b.n) < MIN_GROUP:
        return 0.0
    p = (a.hits + b.hits) / (a.n + b.n)
    se = math.sqrt(p * (1 - p) * (1 / a.n + 1 / b.n))
    return (a.rate - b.rate) / se if se else 0.0


def _starts(x: Insights, bad: list[Start], theirs: Tally) -> Takeaway:
    if bad:
        share = theirs.removed / x.total.removed if x.total.removed else 0
        part = theirs.n / x.total.n if x.total.n else 0
        them = _names(bad)
        turn = "turn it off" if len(bad) == 1 else "turn both off" if len(bad) == 2 else "turn them off"
        cost = (f"that would have cost you up to {theirs.hits} of {_count(x.total.hits, 'hit')}" if theirs.hits
                else "that wouldn't have cost you a single hit")
        if x.total.removed >= JUDGE_AFTER and share >= 0.4 and share >= 1.5 * part:
            title = f"{theirs.removed} of your {x.total.removed} removals came through {them}"
            led = f"{'It' if len(bad) == 1 else 'They'} led to only {theirs.n} of your {x.total.n} artists."
        else:
            title = f"{them} {'leads' if len(bad) == 1 else 'lead'} to more removals than hits"
            led = f"{_count(theirs.removed, 'removal')} against {_count(theirs.hits, 'hit')} so far."
        return Takeaway(title, f"{led} Try: {turn} below. In your playlists so far, {cost}.")
    if x.top is None:
        return Takeaway("Not enough reactions yet",
                        f"A starting artist is judged after {JUDGE_AFTER} reactions to the artists it led to.", False)
    if x.top.rate >= x.total.rate + 0.15:
        return Takeaway(f"{x.top.name} is your best starting point: {x.top.hits} of {x.top.n} were hits",
                        f"Across all your artists it's {pct(x.total.rate)}. Nothing to change: Music Scout already "
                        "starts from your top artists and past hits.")
    return Takeaway("No clear pattern yet", "None of your starting artists stands out, good or bad.", False)


def _balance(x: Insights, bad: list[Start], own_rest: Tally, balance: int) -> Takeaway:
    if min(x.own.reactions, x.past.reactions) < MIN_GROUP:
        return Takeaway("Not enough reactions yet",
                        f"Comparing the two needs at least {MIN_GROUP} reactions to each.", False)
    blamed = x.own.removed - own_rest.removed
    if bad and own_rest.n >= MIN_GROUP and own_rest.rate - x.own.rate >= 0.05 and blamed * 2 >= x.own.removed:
        them = "it" if len(bad) == 1 else "those two" if len(bad) == 2 else "those"
        return Takeaway("The balance isn't what's causing removals",
                        f"Without {_names(bad)}, your top artists would be at {pct(own_rest.rate)} hits instead of "
                        f"{pct(x.own.rate)}. Try: turn {them} off first and leave the balance alone.")
    z = _differ(x.own, x.past)
    if abs(z) >= CLEAR:
        better, worse, to = ((x.own, x.past, "your own taste") if z > 0 else (x.past, x.own, "past hits"))
        title = "Your own top artists work better" if z > 0 else "Your past hits work better"
        most = balance >= 100 if z > 0 else balance <= 0
        return Takeaway(f"{title}: {pct(better.rate)} hits against {pct(worse.rate)}",
                        "The balance in Settings already leans that way as far as it can." if most else
                        f"Try: move the balance toward {to} in Settings. It's at {balance}% your own taste now.")
    return Takeaway("Both work about as well", f"Leave the balance at {balance}% your own taste.")


def _fans(x: Insights, artists: dict, state: dict) -> Takeaway:
    known = [(a["audience"], state[k]) for k, a in artists.items() if isinstance(a.get("audience"), int)]

    def group(test) -> Tally:
        t = Tally()
        for n, s in known:
            if test(n):
                t.add(s)
        return t
    advice, warn = _cutoff_advice(x, group)
    best = max(((_differ(group(lambda n: n < at), group(lambda n: n >= at)), at) for at in FAN_SPLITS),
               key=lambda t: abs(t[0]))
    z, at = best
    if abs(z) >= CLEAR:
        low, high = group(lambda n: n < at), group(lambda n: n >= at)
        if z > 0:
            return Takeaway(f"Artists under {at:,} fans suit you best: {pct(low.rate)} were hits",
                            f"Above {at:,} fans it's {pct(high.rate)}. {advice}".strip())
        return Takeaway(f"Artists above {at:,} fans suit you best: {pct(high.rate)} were hits",
                        f"Under {at:,} fans it's {pct(low.rate)}. {advice}".strip())
    if warn:
        return Takeaway("Better-known artists bring more removals than hits", advice)
    if len(known) < 2 * MIN_GROUP:
        return Takeaway("Not enough artists yet", f"This needs at least {2 * MIN_GROUP}.", False)
    return Takeaway("No clear pattern yet", f"How well known an artist is makes little difference for you. {advice}".strip(),
                    False)


def _cutoff_advice(x: Insights, group) -> tuple[str, bool]:
    """What the next lower cutoff would have done to your playlists so far. (text, whether to lower it)"""
    for lower in (250_000, 100_000, 25_000):
        if x.cutoff is not None and lower >= x.cutoff:
            continue
        above = group(lambda n: n >= lower)
        if above.n < 10:
            continue
        if above.removed > above.hits and above.reactions >= JUDGE_AFTER:
            return (f"Try: set the mainstream cutoff to {lower:,} in Settings. In your playlists so far, that would "
                    f"have avoided {_count(above.removed, 'removal')} and cost you {_count(above.hits, 'hit')}."), True
        if above.hits > above.removed:
            what = "cutoff" if x.cutoff else "cutoff off"
            did = "lowering it to" if x.cutoff else "a cutoff of"
            avoid = f" to avoid {_count(above.removed, 'removal')}" if above.removed else " and avoided nothing"
            return f"Leave the {what}: {did} {lower:,} would have cost you {_count(above.hits, 'hit')}{avoid}.", False
        return "", False
    return "", False


def day(iso: str) -> str:
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", str(iso))
    if not m:
        return ""
    d = dt.date(*map(int, m.groups()))
    return f"{d:%b} {d.day}"
