"""What the app window shows, read from Music Scout's own files. No Qt here, so it can be tested on its own.

    list_reports(paths.reports)          every report, newest first
    parse_report(text)                   a report's playlist link, notes and picks
    playlist_rows(feedback, today)       how each past playlist did
    likes(paths, feedback, today)        liked, removed and blocked artists
    Opinions(paths.data)                 the "+ Artist" / "- Artist" lines in feedback.txt
    NeverList(paths.data)                known_artists.txt: artists never to recommend
    GenreChoices(paths.data)             genres.txt: genres you want more or less of
    StopSimilar(paths.data)              stop_similar.txt: artists not to look for similar artists to

The app only changes feedback.txt, known_artists.txt, genres.txt and stop_similar.txt, plain files you can edit by hand; the
learning log itself is only ever written by a run.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import safeio
from .feedback import HIT, SPLIT_TURNS, FeedbackStore, parse_feedback_file
from .runner import (FEEDBACK_TEMPLATE, GENRE_FILE, GENRE_TEMPLATE, KNOWN_TEMPLATE, STOP_SIMILAR_FILE,
                     STOP_SIMILAR_TEMPLATE)
from .report import ASKED
from .safeio import stamp as _stamp
from .util import norm

REPORT_RE = re.compile(r"^scout-(\d{4}-\d{2}-\d{2})(-preview)?(?:-(\d+))?\.md$")
MAX_REPORT_BYTES = 5_000_000   # a report is a few dozen KB; anything far bigger isn't one of ours


# ---- reports --------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ReportEntry:
    path: Path
    date: dt.date
    preview: bool
    n: int          # 1 for the first report of that kind on that day, then 2, 3...

    @property
    def label(self) -> str:
        kind = "Preview" if self.preview else "Run"
        return f"{self.date:%b} {self.date.day} · {kind}" + (f" {self.n}" if self.n > 1 else "")


def list_reports(folder: Path) -> list[ReportEntry]:
    out = []
    try:
        names = [p for p in Path(folder).iterdir() if p.is_file()]
    except OSError:
        return []
    for p in names:
        m = REPORT_RE.match(p.name)
        if not m:
            continue
        try:
            day = dt.date.fromisoformat(m.group(1))
        except ValueError:
            continue
        out.append(ReportEntry(p, day, bool(m.group(2)), int(m.group(3) or 1)))
    def mtime(e):
        try:
            return e.path.stat().st_mtime
        except OSError:
            return 0
    # Newest first: by day, then by when the file was written (a preview made after today's run comes first).
    return sorted(out, key=lambda e: (e.date, mtime(e), e.n), reverse=True)


def read_report(path: Path) -> str:
    """The report's text, or '' if it can't be read. Never more than MAX_REPORT_BYTES."""
    try:
        with open(path, "rb") as f:
            return f.read(MAX_REPORT_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return ""


@dataclass
class PickRow:
    name: str
    url: str | None = None
    because: str = ""
    asked: str = ""               # the genres you asked for more of that helped them in ("cumbia")
    learned: bool = False         # found through past hits rather than your own top artists
    rescued: bool = False         # turned away before; the improved human-made check passed it (recheck.py)
    audience: int | None = None
    audience_label: str = "fans"
    tracks: list[str] = field(default_factory=list)
    score: int | None = None
    verified: bool = True
    checks: str = ""
    kind: str = ""                # returning artists: "Split" or "Past hit"
    tags: str = ""


@dataclass
class ReportSummary:
    title: str = ""
    playlist_url: str | None = None
    notes: list[str] = field(default_factory=list)
    stopped_early: str | None = None
    picks: list[PickRow] = field(default_factory=list)
    returning: list[PickRow] = field(default_factory=list)      # because: why they're back


_UNESCAPE = re.compile(r"\\(.)")
_LINK = re.compile(r"\[(?P<text>(?:\\.|[^\]\\])*)\]\((?P<url>[^)\s]*)\)")   # used with .match(text, pos)


def unmd(text: str) -> str:
    """Undo report.md(): \\[ -> [ and so on."""
    return _UNESCAPE.sub(r"\1", text)


def _split_links(text: str) -> list[str]:
    """'[A; x](u); [B](v) (feature); C' -> ['A; x', 'B (feature)', 'C']. A linked name may hold '; '."""
    out, i = [], 0
    while i < len(text):
        m = _LINK.match(text, i)
        if m:
            end = text.find("; ", m.end())
            end = len(text) if end < 0 else end
            out.append(unmd(m.group("text")) + text[m.end():end])
        else:
            end = text.find("; ", i)
            end = len(text) if end < 0 else end
            out.append(unmd(text[i:end]))
        i = end + 2
    return [p.strip() for p in out if p.strip()]


def parse_report(text: str) -> ReportSummary:
    """Read back what report.write_report wrote. Unknown lines are ignored, so an older or hand-edited report
    still shows what can be read."""
    s = ReportSummary()
    section, pick = None, None
    for raw in text.splitlines():
        line = raw.rstrip()
        if line.startswith("# ") and not s.title:
            s.title = line[2:].strip()
        elif line.startswith("Playlist: ") and section is None:
            url = line[len("Playlist: "):].strip()
            s.playlist_url = url if url.startswith("https://") else None
        elif line.startswith("**Stopped early:** ") and section is None:
            s.stopped_early = line[len("**Stopped early:** "):].rstrip(".")
        elif line.startswith("**Note:** ") and section is None:
            s.notes.append(line[len("**Note:** "):].rstrip("."))
        elif line.startswith("## "):
            section = ("picks" if line.startswith("## New artists") else
                       "returning" if line.startswith("## Returning artists") else "other")
            pick = None
        elif section == "returning" and pick is not None and line.startswith(("- Split: ", "- Past hit: ")):
            pick.kind, why = line[2:].split(": ", 1)
            pick.because = unmd(why)
        elif section == "returning" and pick is not None and line.startswith("- Tracks: "):
            pick.tracks = _split_links(line[len("- Tracks: "):])
        elif section in ("picks", "returning") and line.startswith("### "):
            head = line[4:].strip()
            m = _LINK.match(head)
            if m:
                url = m.group("url")
                pick = PickRow(unmd(m.group("text")), url if url.startswith("https://") else None)
            else:
                pick = PickRow(unmd(head))
            (s.picks if section == "picks" else s.returning).append(pick)
        elif section == "picks" and pick is not None:
            if line.startswith("**Unverified"):
                pick.verified = False
            elif line.startswith("- Because you like: "):
                rest = line[len("- Because you like: "):]
                pick.learned = rest.endswith(" (learned from past hits)")
                pick.because = unmd(rest.removesuffix(" (learned from past hits)"))
            elif line.startswith(ASKED):
                pick.asked = unmd(line[len(ASKED):])
            elif line.startswith("- Back after a recheck"):
                pick.rescued = True
            elif line.startswith("- Tags: "):
                pick.tags = unmd(line[len("- Tags: "):])
            elif line.startswith("- Tracks: "):
                pick.tracks = _split_links(line[len("- Tracks: "):])
            elif line.startswith("- Human-made check (score "):
                m = re.match(r"- Human-made check \(score (-?\d+)\): ?(.*)", line)
                if m:
                    pick.score, pick.checks = int(m.group(1)), unmd(m.group(2))
            else:
                m = re.match(r"- ([A-Za-z ]+): ([\d,]+)$", line)
                if m and pick.audience is None and m.group(1) not in ("Tracks",):
                    pick.audience_label, pick.audience = m.group(1), int(m.group(2).replace(",", ""))
    return s


# ---- past playlists -------------------------------------------------------------------------------------

@dataclass
class PlaylistRow:
    playlist_id: str
    created: dt.date
    artists: int
    hits: list[str]
    some_interest: int
    removed: int
    heard: int         # played, nothing since
    unheard: int       # no play recorded
    removed_liked: int = 0      # songs you removed of artists you like (not counted in removed)

    @property
    def url(self) -> str:
        return f"https://open.spotify.com/playlist/{self.playlist_id}"


def playlist_rows(feedback: FeedbackStore, today: dt.date) -> list[PlaylistRow]:
    """Every Scout playlist you haven't deleted, newest first, grouped the same way as the report's table."""
    kept = [p for p in feedback.data["playlists"] if not p.get("gone")]
    stats = feedback.playlist_stats(today, last=len(kept)) if kept else []
    rows = [PlaylistRow(p["id"], dt.date.fromisoformat(s["created"]), s["artists"], list(s["hits"]),
                        s["some_interest"], s["removed"], s["heard"], s["unheard"],
                        s["removed_liked"])
            for p, s in zip(kept, stats)]
    return rows[::-1]


@dataclass
class BackRow:
    """One artist who came back in one playlist."""
    name: str
    day: dt.date
    kind: str               # "Split" or "Past hit": what they were then
    songs: list[str]
    happened: str           # "Liked one: a hit now"
    tone: str               # "good", "bad" or ""


@dataclass
class Returned:
    rows: list[BackRow] = field(default_factory=list)       # newest first
    artists: int = 0
    playlists: int = 0
    songs: int = 0
    kept: int = 0           # songs you liked or put in a playlist
    split: int = 0          # split artists who came back ...
    now_hits: int = 0       # ... and are liked now
    now_out: int = 0        # ... and are out now


def _some(n: int, of: int) -> str:
    return "both" if n == of == 2 else "all" if n == of > 2 else "one" if n == 1 and of > 1 else "it" if of == 1 else str(n)


def _what_happened(r: dict, liked: bool, out: bool, marked: bool) -> tuple[str, str]:
    """In plain words, for one time an artist came back. The end of it is about today, so only their latest time
    has one."""
    n = len(r["songs"])
    did = []
    if r["kept"]:
        did.append("liked " + _some(r["kept"], n))
    if r["removed"]:
        did.append("removed " + _some(r["removed"], n))
    text = ", ".join(did) or ("heard, no reaction" if r["played"] else "not heard yet")
    text, tone = text[0].upper() + text[1:], "good" if r["kept"] else ""
    if not r["last"]:
        return text, tone
    if marked:
        return (text + ": " if did else "") + ("marked Not for me" if did else "Marked Not for me"), "bad"
    if out:
        return text + ": out", "bad"
    if r["kind"] == "split":
        if liked:
            return (text if did else "You like them now") + ": a hit now", "good"
        if r["removed"]:
            return text + ": still split", ""
        return text + (": back of the line" if r["tries"] < SPLIT_TURNS else ": that was their last try"), ""
    if r["removed"]:
        return text + (", still a hit" if liked else ": split now"), tone
    return text, tone


def returned(feedback: FeedbackStore) -> Returned:
    """What came of the returning artists, for Past playlists."""
    turns = feedback.came_back()
    out, artists = feedback.out(), feedback.data["artists"]
    rows = []
    for r in turns:
        marked = "manual_minus" in artists.get(r["key"], {}).get("signals", {})
        text, tone = _what_happened(r, feedback.liked(r["key"]), r["key"] in out, marked)
        rows.append(BackRow(r["name"], dt.date.fromisoformat(r["day"][:10]), "Split" if r["kind"] == "split" else "Past hit",
                            r["songs"], text, tone))
    split = {r["key"] for r in turns if r["kind"] == "split"}
    gone = {k for k in split if k in out or "manual_minus" in artists.get(k, {}).get("signals", {})}
    return Returned(rows, len({r["key"] for r in turns}), len({r["playlist"] for r in turns}), sum(len(r["songs"]) for r in turns),
                    sum(r["kept"] for r in turns), len(split), sum(1 for k in split - gone if feedback.liked(k)), len(gone))


# ---- likes and dislikes ---------------------------------------------------------------------------------

@dataclass
class ArtistRow:
    key: str
    name: str
    detail: str = ""
    when: str = ""     # ISO date of the last recommendation, '' if never recommended
    unanswered: bool = False   # you removed a track, but haven't said why


@dataclass
class Likes:
    liked: list[ArtistRow]
    not_for_me: list[ArtistRow]       # out: you removed two songs, or marked them
    marked_like: dict[str, str]       # feedback.txt '+' lines {key: name}
    marked_not: dict[str, str]        # feedback.txt '-' lines
    never: list[str]                  # known_artists.txt
    split: list[ArtistRow] = field(default_factory=list)     # you removed a song, and like none so far


def likes(paths, feedback: FeedbackStore | None, today: dt.date) -> Likes:
    plus, minus = Opinions(paths.data).read()
    liked, not_for_me, split = [], [], []
    never = NeverList(paths.data).read()
    never_keys = {norm(n) for n in never}
    if feedback is not None:
        for key, (name, aff) in feedback.hits(today).items():
            a = feedback.data["artists"].get(key, {})
            liked.append(ArtistRow(key, name, why_liked(a), max(a.get("recommended") or [""])))
        out = feedback.out(minus)
        for key in feedback.split():
            if key not in plus and key not in minus and key not in never_keys:
                a = feedback.data["artists"][key]
                names = feedback.song_names(a["removed"])
                split.append(ArtistRow(key, a["name"], "removed " + " and ".join(names) if names else "1 song removed",
                                       max(a.get("recommended") or [""])))
        for key, a in feedback.data["artists"].items():
            if (key in out and key not in plus) or ("manual_minus" in a["signals"] and key in minus):
                n = len(a["removed"])
                said = [f"{n} song{'s' if n != 1 else ''} removed"] if n else []
                detail = " · ".join(said + (["marked Not for me"] if key in minus else []))
                not_for_me.append(ArtistRow(key, a["name"], detail, max(a.get("recommended") or [""])))
    not_for_me = [r for r in not_for_me if r.key in minus or r.key not in never_keys]    # you know them: listed there
    for r in not_for_me:
        if r.key not in minus:
            r.unanswered = True
            r.detail += " · no reason given"
    known = {r.key for r in not_for_me}
    for key, name in minus.items():   # marked since the last run: not in the log yet
        if key not in known:
            not_for_me.append(ArtistRow(key, name, "marked Not for me (from the next run)"))
    liked = [r for r in liked if r.key not in minus]
    not_for_me.sort(key=lambda r: (r.when, r.name.lower()), reverse=True)
    return Likes(liked, not_for_me, plus, minus, never, split)


SIGNAL_WORDS = {"follow": "followed", "album": "saved an album", "like": "liked a track", "playlist": "added to a playlist",
                "top": "in your top artists", "manual_plus": "marked as liked"}


def why_liked(a: dict) -> str:
    """'liked a track, in your top artists, 4 plays in Scout playlists' from a learning-log entry."""
    out = [SIGNAL_WORDS[s] for s in SIGNAL_WORDS if s in a.get("signals", {})]
    plays = sum(len(v) for v in a.get("scout_plays", {}).values())
    if plays:
        out.append(f"{plays} play{'s' if plays != 1 else ''} in Scout playlists")
    days = len(a.get("recent_days", []))
    if days:
        out.append(f"played on {days} day{'s' if days != 1 else ''}")
    return ", ".join(out)


class Opinions:
    """data/feedback.txt: '+ Artist' you like, '- Artist' you don't. Comments and other lines are kept."""

    FILE, TEMPLATE = "feedback.txt", FEEDBACK_TEMPLATE

    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / self.FILE

    def _lines(self) -> list[str]:
        try:
            return self.path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return self.TEMPLATE.splitlines()

    def read(self) -> tuple[dict[str, str], dict[str, str]]:
        return parse_feedback_file("\n".join(self._lines()))

    def set(self, name: str, opinion: str | None) -> None:
        """opinion '+', '-' or None (forget it). Any earlier line for the same artist is replaced."""
        name = clean_name(name)
        if not name or opinion not in ("+", "-", None):
            raise ValueError("an artist name and '+', '-' or None")
        key = norm(name)
        lines = [ln for ln in self._lines()
                 if not (ln.strip()[:1] in "+-" and ln.strip()[1:].strip() and norm(ln.strip()[1:].strip()) == key)]
        if opinion:
            lines.append(f"{opinion} {name}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        safeio.write_text(self.path, "\n".join(lines) + "\n")


class GenreChoices(Opinions):
    """data/genres.txt: '+ Cumbia' for more of a genre, '- Indie rock' for less."""

    FILE, TEMPLATE = GENRE_FILE, GENRE_TEMPLATE

    def reset(self) -> None:
        self.path.unlink(missing_ok=True)


class NeverList:
    """data/known_artists.txt: artists never to recommend, one per line."""

    FILE, TEMPLATE = "known_artists.txt", KNOWN_TEMPLATE

    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / self.FILE

    def _lines(self) -> list[str]:
        try:
            return self.path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return self.TEMPLATE.splitlines()

    def read(self) -> list[str]:
        return [ln.strip() for ln in self._lines() if ln.strip() and not ln.lstrip().startswith("#")]

    def add(self, name: str) -> bool:
        name = clean_name(name)
        if not name:
            raise ValueError("an artist name")
        if any(norm(n) == norm(name) for n in self.read()):
            return False
        self._write(self._lines() + [name])
        return True

    def remove(self, name: str) -> None:
        key = norm(name)
        self._write([ln for ln in self._lines()
                     if ln.lstrip().startswith("#") or not ln.strip() or norm(ln.strip()) != key])

    def _write(self, lines: list[str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        safeio.write_text(self.path, "\n".join(lines) + "\n")


NOT_FOR_ME, KNOWN = "not", "known"      # why you removed someone


def answer_removal(data_dir: Path, name: str, why: str | None) -> None:
    """Save why you removed an artist, in the same two files you can edit by hand. None: take the answer back."""
    Opinions(data_dir).set(name, "-" if why == NOT_FOR_ME else None)
    never = NeverList(data_dir)
    if why == KNOWN:
        never.add(name)
    elif never.path.exists():
        never.remove(name)


class StopSimilar(NeverList):
    """data/stop_similar.txt: artists Music Scout doesn't start from (Insights: "Stop finding artists like...")."""

    FILE, TEMPLATE = STOP_SIMILAR_FILE, STOP_SIMILAR_TEMPLATE


class KeepOut(NeverList):
    """data/keep_not_for_me.txt: artists marked "Not for me" you've said to keep that way, so you aren't asked again."""

    FILE, TEMPLATE = "keep_not_for_me.txt", (
        "# Artists you marked Not for me and chose to keep that way, one per line.\n"
        "# Music Scout won't ask about them again. Delete a line to be asked.\n")


def ask_again(paths, feedback: FeedbackStore | None) -> list[tuple[str, str]]:
    """[(artist, "followed them")]: marked "Not for me", and you've clearly changed your mind since."""
    if feedback is None:
        return []
    did = feedback.changed_your_mind()
    if not did:
        return []
    minus = Opinions(paths.data).read()[1]
    done = {norm(n) for n in KeepOut(paths.data).read() + NeverList(paths.data).read()}
    return [(feedback.data["artists"][k]["name"], " and ".join(v)) for k, v in did.items() if k in minus and k not in done]


def clean_name(name: str) -> str:
    """One line, no control characters, at most 200 characters; '' if nothing is left."""
    s = "".join(" " if (ord(c) < 32 or ord(c) in (0x7F, 0x85, 0x2028, 0x2029)) else c for c in str(name or ""))
    s = " ".join(s.split())
    s = s.lstrip("# ").strip()   # a leading # would make it a comment line ("+44" and "-M-" are fine)
    return s[:200]


_LOG_CACHE: dict = {}      # log path -> (stamp, (store, why)); the window reads, only a run writes
_LIKES_CACHE: dict = {}    # data folder -> (stamps, today, Likes)


def open_feedback(paths) -> tuple[FeedbackStore | None, str | None]:
    """The learning log for display, or (None, why) if there isn't one or it can't be read. Never writes.

    Read once and kept until the file changes, so switching pages doesn't re-read a large log each time.
    The store returned is shared: callers only read it."""
    path = paths.data / "scout_log.json"
    stamp = _stamp(path)
    if stamp is None:
        return None, "No playlists yet: they show here after your first run."
    hit = _LOG_CACHE.get(path)
    if hit and hit[0] == stamp:
        return hit[1]
    try:
        out = (FeedbackStore(path), None)
    except Exception as e:  # noqa: BLE001 - an unreadable log is shown as a message, never a crash
        out = (None, str(e))
    _LOG_CACHE.clear()       # one folder at a time; never hold on to an old copy
    _LOG_CACHE[path] = (stamp, out)
    return out


def likes_cached(paths, today: dt.date) -> tuple[Likes, str | None]:
    """likes() for the window, worked out again only when the log, feedback.txt or known_artists.txt
    changed (or the day did, since reactions fade with time)."""
    fb, why = open_feedback(paths)
    stamps = tuple(_stamp(paths.data / n) for n in ("scout_log.json", "feedback.txt", "known_artists.txt"))
    hit = _LIKES_CACHE.get(paths.data)
    if hit and hit[0] == stamps and hit[1] == today:
        return hit[2], why
    result = likes(paths, fb, today)
    _LIKES_CACHE.clear()
    _LIKES_CACHE[paths.data] = (stamps, today, result)
    return result, why


__all__ = ["ReportEntry", "list_reports", "read_report", "parse_report", "ReportSummary", "PickRow",
           "PlaylistRow", "playlist_rows", "ArtistRow", "Likes", "likes", "Opinions", "NeverList",
           "clean_name", "open_feedback", "likes_cached", "HIT"]
