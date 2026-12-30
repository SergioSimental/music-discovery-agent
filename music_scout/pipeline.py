"""The agent loop: learn your taste -> learn from past picks -> fan out to similar artists
-> vet each one -> pick tracks -> balance the playlist.

`source`   discovery service: Deezer (default, free) or Last.fm (optional, needs Pro)
`dates`    Deezer, for release dates and track popularity
`extra`    Wikidata / Wikipedia / Discogs clients (optional) for the AI check
`feedback` FeedbackStore that learns from what you did with earlier Scout playlists (optional)
Spotify is only touched to read your library and, for artists that pass vetting, to find tracks.
"""
from __future__ import annotations

import datetime as dt
import inspect
import math
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from . import genres
from .auth import SignInError
from .http import ServiceUnavailable
from .spotify import SpotifyError, SpotifyQuotaExceeded, SpotifyRateLimited
from .tracks import KnownSongs, SongMemory, choose_tracks, split_title
from .util import norm, spotify_artist_id
from .vetting import VERSION as VETTING_VERSION, Evidence, Vetting, vet

RANGE_WEIGHTS = {"short_term": 1.2, "medium_term": 1.0, "long_term": 0.8}

# (label, Library method, key in the library view used by feedback)
KNOWN_SOURCES = [
    ("liked songs", "saved_track_artists", "liked"),
    ("saved albums", "saved_album_artists", "albums"),
    ("followed artists", "followed_artists", "followed"),
    ("your playlists", "playlist_artists", "playlists"),
    ("recently played", "recent_artists", "recent"),
]

OVERLAP_BONUS = 0.35      # per extra seed a candidate is related to
HIT_NEAR_BONUS = 0.15     # per past hit a candidate is related to (that isn't already one of its seeds)
MISS_NEAR_PENALTY = 0.10  # per past miss a candidate is related to
MAX_LEARNED_BOOST = 1.30
LESS_GENRE = 0.5          # artists in a genre you asked for less of count for this much
MORE_PER_GENRE = 2        # places a genre you asked for more of gets, on top of the artists it gets anyway
MORE_SHARE = 1 / 3        # all those genres together get at most this share of the playlist
MORE_CHECKS = 4           # artists checked per such place before giving up on it
GENRE_LOOKUPS = 60        # candidates whose genres are looked up per run (only when you've asked for something)
MAX_HIT_SEEDS = 10
MAX_PER_SEED = 3          # picks found mainly through any one seed
MAX_OUTAGE_STREAK = 5     # stop after this many artists in a row couldn't be checked
MAX_UNEXPECTED_STREAK = 5    # stop after this many artists in a row hit unexpected data
MAX_SPOTIFY_ERROR_STREAK = 3  # stop after this many Spotify search failures in a row (each already retried 5 times)
EXTRA_SOURCE_STRIKES = 3  # stop asking an extra source (Wikidata, Discogs...) after this many failures in a row
VERDICT_DAYS = 14         # remember rejected artists this long
FILL_SHARE = 0.6          # fewer new artists than this share of the playlist: search wider (then second chances)
SPARE_TRACKS = 4          # extra songs kept aside per artist, to fill a playlist that's short on artists
WIDEN_SEEDS = 40          # how many more of your top artists a wider search starts from
WIDEN_CHECKS = 5          # a wider search may check this many more artists per playlist slot
SECOND_CHANCE_DAYS = 7    # a pick you didn't react to can come back after this long


@dataclass
class Settings:
    n_seeds: int = 20
    n_artists: int = 20
    tracks_per_artist: int = 2
    returning: int = 0                  # places for artists you've had before; new artists take the empty ones
    returning_tracks: int = 2
    max_listeners: int | None = 1_000_000
    include_unverified: bool = False
    repeat_after_days: int = 180
    balance: float = 0.6                # share of the playlist reserved for your own taste
    lastfm_user: str | None = None
    preview: bool = False               # dry run: don't save long-term changes
    extra_known: tuple[str, ...] = ()   # names from data/known_artists.txt
    stop_similar: tuple[str, ...] = ()  # names from data/stop_similar.txt: never a starting point
    more_genres: dict = field(default_factory=dict)    # from data/genres.txt: {key: name}
    less_genres: dict = field(default_factory=dict)
    genre_cache: Path | None = None     # the folder with genres.json: what's known about artists' genres
    manual_plus: dict = field(default_factory=dict)    # from data/feedback.txt: {key: name}
    manual_minus: dict = field(default_factory=dict)


@dataclass
class Candidate:
    name: str
    key: str
    mbid: str | None = None
    score: float = 0.0
    source_id: str | int | None = None   # the exact artist page the source suggested (Deezer id)
    because: list[str] = field(default_factory=list)
    contrib: dict = field(default_factory=dict)        # seed -> points it contributed
    own_taste: bool = False                            # found through one of your top artists
    near_hits: list[str] = field(default_factory=list)
    near_misses: list[str] = field(default_factory=list)
    link_solid: bool = False   # linked to Spotify through an id or recording codes, not just a name
    mb_someone_else: bool = False   # MusicBrainz's page links to another Spotify artist than the one with their songs
    rescued: bool = False      # turned away before, passes the improved check now (see recheck.py)

    more: list[str] = field(default_factory=list)      # their genres you asked for more of
    less: bool = False         # in a genre you asked for less of (and none you asked for more of)

    @property
    def adjust(self) -> float:
        raw = 1 + HIT_NEAR_BONUS * len(self.near_hits) - MISS_NEAR_PENALTY * len(self.near_misses)
        return min(MAX_LEARNED_BOOST, max(0.2, raw))

    @property
    def rank_score(self) -> float:
        # Artists near several of your favourites beat one-off matches; past hits and misses nudge it.
        return self.score * (1 + OVERLAP_BONUS * (len(set(self.because)) - 1)) * self.adjust \
            * (LESS_GENRE if self.less else 1)

    @property
    def main_seed(self) -> str:
        return max(self.contrib, key=self.contrib.get) if self.contrib else ""


@dataclass
class Pick:
    candidate: Candidate
    vetting: Vetting
    tracks: list[dict]
    listeners: int | None
    tags: list[str]
    spotify_url: str | None
    audience_label: str = "fans"
    link_note: str | None = None
    spotify_id: str | None = None
    spare: list[dict] = field(default_factory=list)   # more of their songs, for filling a short playlist
    asked: list[str] = field(default_factory=list)    # in this playlist because you asked for more of these genres
    second_chance: str | None = None                  # why they're back ("picked Dec 9, no reaction yet...")


@dataclass
class Returning:
    """An artist you've had before, back with other songs."""
    key: str
    name: str
    kind: str               # "split": you removed a song and like none so far; "hit": you like them
    why: str
    tracks: list[dict]
    spotify_url: str | None = None


@dataclass
class Result:
    seeds: list[str] = field(default_factory=list)
    hit_seeds: list[str] = field(default_factory=list)
    picks: list[Pick] = field(default_factory=list)
    returning: list[Returning] = field(default_factory=list)
    returning_wanted: int = 0
    dropped: list[tuple[Candidate, Vetting]] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    stopped_early: str | None = None
    notices: list[str] = field(default_factory=list)   # run-level messages, e.g. a source that was skipped
    aliases: list[tuple[str, str, str]] = field(default_factory=list)   # (other name, Spotify artist name, since)
    spotify_blocked: bool = False
    cancelled: bool = False             # you pressed Stop: nothing is created or written for this run
    new_removals: int = 0
    max_listeners: int | None = None
    cutoff_line: str | None = None      # plain explanation of the mainstream cutoff for the report
    balance: float = 0.6
    target_artists: int = 0             # what the settings ask for
    target_songs: int = 0
    widened: int = 0                    # new artists found by searching wider (0: not needed)
    own_target: int = 0                 # places meant for your own taste
    own_searched: int = 0               # how many more of your top artists were searched to fill them
    hit_limited: bool = False           # some past-hit finds were left out: MAX_PER_SEED through one past hit
    extra_songs: int = 0                # songs added from picked artists to reach the song count
    fill_line: str | None = None        # plain explanation when the playlist had to be filled

    @property
    def song_count(self) -> int:
        return sum(len(p.tracks) for p in self.picks)


# When Spotify keeps failing on one part of your library (after its 5 quick retries), wait this long
# and try that part once more. Then fall back to last run's saved copy. Never more than one extra try.
RETRY_WAIT_SECONDS = 60


def _read_with_retry(read, label: str, log, wait: float):
    """read() once; if it fails (not a rate-limit block), wait and try exactly once more.
    Returns (result, None) or (None, the last error)."""
    for attempt in (1, 2):
        try:
            return read(), None
        except (SpotifyRateLimited, SignInError):
            raise   # no point continuing: every further request would fail too
        except Exception as e:  # noqa: BLE001
            if attempt == 2:
                return None, e
            log(f"  (couldn't read {label}: {str(e)[:120]}; trying once more in {wait:.0f}s)")
            time.sleep(wait)
    return None, None


def build_taste(library, source, lastfm_user: str | None = None, extra_known=(), log=print,
                retry_wait: float = RETRY_WAIT_SECONDS):
    """Returns (artists you already know, [(seed, weight)] strongest first, view of your library).
    The view maps each part of your library (liked, albums, followed, playlists, recent, top_short)
    to the artist keys in it, plus "_names": {key: display name}."""
    known: set[str] = set()
    weights: dict[str, float] = defaultdict(float)
    names: dict[str, str] = {}
    view: dict = {"_fresh": set(), "_notices": []}
    for time_range, w in RANGE_WEIGHTS.items():
        artists, err = _read_with_retry(lambda: library.top_artists(time_range), f"top artists ({time_range})",
                                        log, retry_wait)
        if err is not None:
            raise SpotifyError(f"couldn't read your top artists after a second try: {str(err)[:200]}")
        n = max(len(artists), 1)
        keys = set()
        for rank, a in enumerate(artists):
            k = norm(a["name"])
            names.setdefault(k, a["name"])
            keys.add(k)
            weights[k] += w * (1 - rank / n)
        known |= keys
        if time_range == "short_term":
            view["top_short"] = keys
            view["_fresh"].add("top_short")
    # Everything else in your library counts as "already known". Each part is optional:
    # if Spotify refuses one (endpoint changed, permission missing, an outage), the rest still work.
    # A part that fails twice is taken from last run's saved copy when there is one. Either way it's
    # left out of "_fresh", so learning never mistakes a failed read for you removing things.
    for label, method, part in KNOWN_SOURCES:
        found, err = _read_with_retry(lambda: list(getattr(library, method)()), label, log, retry_wait)
        fresh = err is None
        if not fresh:
            cached = library.cached_artists(part) if hasattr(library, "cached_artists") else None
            reason = str(err)[:120]
            if cached is None:
                log(f"  (couldn't read {label}: {reason}; no saved copy, so it's left out this run)")
                view["_notices"].append(f"Spotify wouldn't give your {label}, even on a second try, and there "
                                        f"was no saved copy. Artists from it may be recommended, and reactions "
                                        f"there weren't updated this run.")
                continue
            found, saved_on = cached
            when = f" from {_day(saved_on)}" if saved_on else ""
            log(f"  (couldn't read {label}: {reason}; using the saved copy{when})")
            view["_notices"].append(f"Spotify wouldn't give your {label}, even on a second try: used the saved "
                                    f"copy{when} instead. Reactions there weren't updated this run.")
        for n_ in found:
            names.setdefault(norm(n_), n_)
        keys = {norm(n_) for n_ in found}
        view[part] = keys
        known |= keys
        if fresh:
            view["_fresh"].add(part)
            log(f"  {len(keys):>5} artists from {label}")
        else:
            log(f"  {len(keys):>5} artists from {label} (saved copy)")
    if lastfm_user:
        known.update(norm(n_) for n_ in source.user_top_artists(lastfm_user))
    known.update(norm(n_) for n_ in extra_known if n_.strip())
    view["_names"] = names
    if hasattr(library, "known_artist_ids"):
        view["_ids"] = library.known_artist_ids()   # Spotify artist id -> name
    ranked = sorted(weights, key=weights.get, reverse=True)
    return known, [(names[k], weights[k]) for k in ranked], view


def learn_from_feedback(feedback, spotify, library, view, settings: Settings, today: dt.date, log) -> int:
    """Update the feedback memory with what you did since last run. Returns new removals found."""
    feedback.repair_names(view.get("_names", {}))
    feedback.observe_library(view, today)
    feedback.observe_manual(settings.manual_plus, settings.manual_minus, today)
    fresh = view.get("_fresh") or set()
    if hasattr(library, "saved_songs") and {"liked", "albums", "followed", "playlists"} <= fresh:
        feedback.observe_songs(library.saved_songs(), library.liked_counts(), today)
    snapshots = getattr(library, "scout_snapshots", None)
    events = getattr(library, "recent_events", None)
    if events is not None:
        feedback.observe_plays(events, feedback.scout_playlist_ids() | set(snapshots or {}), today)
    else:
        feedback.observe_recent(view.get("recent", set()), today)
    if snapshots is None:   # playlists couldn't be read this run: don't mistake that for deletions
        return 0
    new = 0
    for pl in feedback.tracked_playlists(today):
        snap = snapshots.get(pl["id"])
        if snap is None:
            feedback.forget_playlist(pl["id"])
        elif snap != pl.get("snapshot"):
            try:
                new += feedback.observe_playlist(pl["id"], snap, spotify.playlist_uris(pl["id"]), today)
            except SpotifyRateLimited:
                raise
            except SpotifyError as e:
                log(f"  (couldn't check a Scout playlist: {str(e)[:100]})")
    return new


def gather_candidates(source, seeds, exclude: set[str], log=print, own_seeds: set[str] = None) -> list[Candidate]:
    """seeds: [(name, weight)]. own_seeds: names of seeds that are your own top artists
    (the rest come from past Scout hits). Defaults to all seeds being your own."""
    if not seeds:
        return []
    own_seeds = {s for s, _ in seeds} if own_seeds is None else own_seeds
    max_w = max(w for _, w in seeds) or 1.0
    cands: dict[str, Candidate] = {}
    for seed_name, w in seeds:
        try:
            similar = source.similar_artists(seed_name, limit=40)
        except ServiceUnavailable as e:
            log(f"  (skipped seed {seed_name}: {e})")
            continue
        except Exception as e:  # noqa: BLE001 - unexpected data from the source: lose one seed, not the run
            log(f"  (skipped seed {seed_name}: unexpected data, {type(e).__name__}: {str(e)[:80]})")
            continue
        for sim in similar or []:
            name = sim.get("name") if isinstance(sim, dict) else None
            if not isinstance(name, str) or not name.strip():
                continue
            k = norm(name)
            if not k or k in exclude:
                continue
            c = cands.get(k)
            if c is None:
                c = cands[k] = Candidate(name, k, sim.get("mbid"))
            if c.source_id is None and sim.get("source_id") is not None:
                c.source_id = sim["source_id"]
            match = sim.get("match")
            pts = (match if isinstance(match, (int, float)) else 0.0) * (w / max_w)
            c.score += pts
            c.contrib[seed_name] = c.contrib.get(seed_name, 0) + pts
            c.because.append(seed_name)
            c.own_taste = c.own_taste or seed_name in own_seeds
    return list(cands.values())


def mark_neighbours(cands: list[Candidate], source, hits: dict, misses: dict) -> None:
    """Note which past hits / misses each candidate is related to (Deezer lists are cached).
    A hit that's already one of the candidate's seeds isn't counted again."""
    by_key = {c.key: c for c in cands}
    for names, attr in ((hits, "near_hits"), (misses, "near_misses")):
        for name in names.values():
            try:
                similar = source.similar_artists(name, limit=40)
            except Exception:  # noqa: BLE001 - outage or unexpected data: just no adjustment from this one
                continue
            for sim in similar or []:
                if not isinstance(sim, dict) or not isinstance(sim.get("name"), str):
                    continue
                c = by_key.get(norm(sim["name"]))
                if c is None or name in getattr(c, attr):
                    continue
                if attr == "near_hits" and name in c.because:
                    continue   # already counted once, as a seed
                getattr(c, attr).append(name)


def mark_genres(cands: list[Candidate], settings: Settings) -> dict:
    """Note which candidates are in the genres you want more or less of, from what's known. Returns the facts."""
    facts = genres.load(settings.genre_cache)
    for c in cands:
        mine = {norm(g): g for g in genres.of(facts[c.key])[0]} if c.key in facts else {}
        more, less = [g for k, g in mine.items() if k in settings.more_genres], mine.keys() & settings.less_genres.keys()
        c.more, c.less = ([], False) if more and less else (more, bool(less))        # both: they cancel out
    return facts


def look_up_genres(cands: list[Candidate], settings: Settings, dates, mb, extra, today, log, progress, stop) -> None:
    """Find the genres of the likeliest candidates (cands: best first), then mark them all. Half of the lookups go to
    those found through an artist of a genre you asked about, wherever they rank."""
    facts = mark_genres(cands, settings)
    asked = settings.more_genres.keys() | settings.less_genres.keys()
    inside = {k for k, f in facts.items() if asked & {norm(g) for g in genres.of(f)[0]}}
    new = [c for c in cands if c.key not in facts]
    near = [c for c in new if any(norm(b) in inside for b in c.because)][:GENRE_LOOKUPS // 2]
    wanted = dict(list({c.key: c.name for c in [*near, *new]}.items())[:GENRE_LOOKUPS])
    if not wanted:
        return
    log(f"Looking up the genres of {len(wanted)} candidates, because you asked for more or less of some...")
    done = 0
    while done < len(wanted) and not stop():
        progress("candidates", done, len(wanted))
        out = genres.batch(settings.genre_cache, wanted, dates, mb, today, should_stop=stop, extra=extra)
        done += out["looked"]
        if out["failed"]:
            log("  (a source stopped answering: carrying on with the genres already known)")
            break
        if out.get("no_styles"):
            extra = None
        if not out["looked"] or not out["left"]:
            break
    mark_genres(cands, settings)


class ExtraSourceGuard:
    """Stops asking an extra source for the rest of the run once it has failed several times in a row,
    so one refusing service doesn't slow every artist down with retries."""
    def __init__(self, log=print, notices=None):
        self.strikes: dict[str, int] = {}
        self.off: dict[str, str] = {}
        self.log, self.notices = log, notices if notices is not None else []

    def call(self, label: str, fn, notes: list[str]):
        if label in self.off:
            return None
        try:
            value = fn()
            self.strikes[label] = 0
            return value
        except ServiceUnavailable as e:
            self.strikes[label] = self.strikes.get(label, 0) + 1
            notes.append(f"({label} not checked: {e.reason})")
            if self.strikes[label] >= EXTRA_SOURCE_STRIKES:
                self.off[label] = e.reason
                msg = (f"{label} was skipped for the rest of this run after {EXTRA_SOURCE_STRIKES} failures "
                       f"in a row ({e.host}: {e.reason})")
                self.notices.append(msg)
                self.log(f"  ! {msg}")
            return None


def _supports(fn, *names) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return all(n in params for n in names)


def deezer_id_for(c: Candidate, source, dates):
    """The candidate's exact Deezer artist page: the one Deezer suggested, else the one with exactly its name."""
    if c.source_id is not None and getattr(source, "name", "") == "Deezer":
        return c.source_id
    return dates.artist_id(c.name) if hasattr(dates, "artist_id") else None


def _other_spotify(page: dict | None, spotify_id: str) -> bool:
    """Does this MusicBrainz or Wikidata page link to Spotify, but not to this artist?"""
    ids = (page or {}).get("spotify_ids") or []
    return bool(ids) and spotify_id not in ids


def gather_evidence(c: Candidate, source, dates, mb, extra, today: dt.date, guard: ExtraSourceGuard | None = None,
                    spotify_id: str | None = None):
    """Collect everything the AI check looks at. Core sources (Deezer/Last.fm, MusicBrainz) must answer,
    or ServiceUnavailable is raised. Extra sources (Wikidata, Wikipedia, Discogs) are best effort.
    MusicBrainz is found by name, by the artist's Deezer page or by another spelling of the name; when it has
    no page, Wikidata is asked which item holds the Deezer page, so artists known under a name in another
    language or script are found as reliably as any other.
    spotify_id: the artist's Spotify id, for a second look once the page found by name turned out to be someone
    else's (see try_pick). Only the MusicBrainz page that links to it counts then, not one with the same name."""
    guard = guard or ExtraSourceGuard(log=lambda *_: None)
    info = source.artist_info(c.name) or {}
    release_dates = dates.release_dates(c.name)
    deezer_id = deezer_id_for(c, source, dates)
    if spotify_id:
        mb_artist = (mb.by_link(f"https://open.spotify.com/artist/{spotify_id}", c.name, "its Spotify page")
                     if hasattr(mb, "by_link") else None)
    elif _supports(mb.artist, "deezer_id", "titles"):
        titles = dates.release_titles(c.name) if hasattr(dates, "release_titles") else None
        mb_artist = mb.artist(c.name, c.mbid or info.get("mbid"), deezer_id=deezer_id, titles=titles)
    else:
        mb_artist = mb.artist(c.name, c.mbid or info.get("mbid"))
    wd = dc = None
    wd_found_by = None
    if (not mb_artist and deezer_id is not None and extra is not None and getattr(extra, "wikidata", None)
            and hasattr(extra.wikidata, "by_deezer")):
        early_notes: list[str] = []
        qid = guard.call("Wikidata", lambda: extra.wikidata.by_deezer(deezer_id), early_notes)
        if qid:
            wd = guard.call("Wikidata", lambda: extra.wikidata.artist(qid), early_notes)
            if spotify_id and _other_spotify(wd, spotify_id):
                wd = None   # Deezer mixes two artists on that page, and this is the other one
            if wd:
                wd_found_by = "its Deezer page"
                if wd.get("mbid") and hasattr(mb, "by_id"):
                    mb_artist = mb.by_id(wd["mbid"], "Wikidata, through its Deezer page")
                    if spotify_id and _other_spotify(mb_artist, spotify_id):
                        mb_artist = wd = wd_found_by = None
    else:
        early_notes = []
    bio = info.get("bio", "")
    notes = []
    # Parts of a core source's answer that held the wrong kind of value: the rest is used, and the note
    # means a rejection isn't remembered, so the artist is checked again next run.
    if mb_artist and mb_artist.get("unreadable"):
        notes.append(f"(MusicBrainz: {', '.join(mb_artist['unreadable'])} unreadable)")
    deezer_parts = []
    for s in (source, dates):
        for part in (s.unreadable_parts(c.name) if hasattr(s, "unreadable_parts") else []):
            if part not in deezer_parts:
                deezer_parts.append(part)
    if deezer_parts:
        notes.append(f"(Deezer: {', '.join(deezer_parts)} unreadable)")
    notes += early_notes
    if extra is not None and (mb_artist or wd):
        if wd is None and (mb_artist or {}).get("wikidata") and extra.wikidata:
            wd = guard.call("Wikidata", lambda: extra.wikidata.artist(mb_artist["wikidata"]), notes)
        if wd and wd.get("enwiki_title") and extra.wikipedia:
            summary = guard.call("Wikipedia", lambda: extra.wikipedia.summary(wd["enwiki_title"]), notes)
            bio = (bio + " " + (summary or "")).strip()
        discogs_id = (mb_artist or {}).get("discogs") or (wd or {}).get("discogs")
        if discogs_id and extra.discogs:
            dc = guard.call("Discogs", lambda: extra.discogs.artist(discogs_id), notes)
    ev = Evidence(
        name=c.name, today=today, tags=info.get("tags", []), bio=bio, audience=info.get("listeners"),
        audience_label=source.audience_label, audience_tiers=source.audience_tiers, source_name=source.name,
        mb=mb_artist, wikidata=wd, discogs=dc, release_dates=release_dates, notes=notes,
        discogs_linked=bool((mb_artist or {}).get("discogs") or (wd or {}).get("discogs")) and extra is not None
                       and getattr(extra, "discogs", None) is not None and "Discogs" not in getattr(guard, "off", {}),
        wikidata_found_by=wd_found_by,
        mb_namesake=not mb_artist and norm(c.name) in getattr(mb, "namesakes", ()),
        mb_other_spotify=not mb_artist and bool(spotify_id),
    )
    return info, ev, mb_artist, wd


def link_spotify(c: Candidate, spotify, dates, mb_artist, wd, n: int, used: set[str] = frozenset(), spare: int = 0):
    """Find the artist on Spotify and choose their tracks. Tries, in order: MusicBrainz's Spotify link,
    the name, Wikidata's Spotify link, then exact recording codes (ISRC) from Deezer.
    A match by name alone only counts when that Spotify artist has a song that's also on the artist's Deezer
    page; otherwise it may be someone else with the same name ("Europa"), so the other ways are tried and,
    failing those, the artist is left out. With no Deezer songs to compare, the name is trusted as before.
    Songs already put in an earlier Scout playlist (`used`, a SongMemory) aren't picked again, even when
    released twice under different track ids.
    spare: also return up to this many more songs after the first n (no extra requests), for filling a
    playlist that's short on artists.
    Sets c.mb_someone_else when MusicBrainz links to another Spotify artist than the one found, and that one is
    certain: they have a song from the artist's Deezer page, or its recording codes.
    Returns (tracks, artist url, note) or (None, None, reason)."""
    want = n + max(0, spare)
    try:
        popularity = dates.top_tracks_detail(c.name)
    except ServiceUnavailable:
        popularity = []
    mb_ids = list((mb_artist or {}).get("spotify_ids", []))
    wd_ids = [i for i in (wd or {}).get("spotify_ids", []) if i not in mb_ids]

    titles = []
    if hasattr(dates, "release_titles"):
        try:
            titles = dates.release_titles(c.name)   # already fetched for the human-made check
        except ServiceUnavailable:
            pass
    known = KnownSongs(c.name, popularity, titles)

    raw = spotify.search_artist_raw(c.name)
    used_url = None   # the artist's page when it was found but every song of theirs was already used

    def note_used(r):
        nonlocal used_url
        if r and r.get("all_used"):
            used_url = used_url or r.get("artist_url") or "found"

    def find():
        return choose_tracks(raw, c.name, want, popularity, mb_ids[0] if mb_ids else None, exclude=used, known=known)

    r = find()
    if r and len(raw) >= 10 and (r["confirmed"] is False
                                 or len([t for t in r["tracks"] if t["role"] == "own"]) < n):
        raw = raw + spotify.search_artist_raw(c.name, offset=10)     # not enough of their own songs yet
        r = find() or r
    namesake = None   # found by name, but shares no song with the artist we mean
    if r and r["confirmed"] is False:
        namesake, r = r, None
    note_used(r)
    note = None
    c.link_solid = bool(r and r["how"] == "id" and mb_ids and not r.get("warning"))
    c.mb_someone_else = bool(r and r["tracks"] and mb_ids and r["how"] == "name" and r["confirmed"]
                             and r["artist_id"] not in mb_ids)
    if r and r["how"] == "name" and mb_ids:
        note = "MusicBrainz's Spotify link didn't match; matched by name"
    if r and r.get("warning"):
        note = (note + ". " if note else "") + r["warning"] + " (check it's the right artist)"

    if not r or not r["tracks"]:
        for wid in wd_ids:
            r = choose_tracks(raw, c.name, want, popularity, wid, exclude=used)
            if r and r["how"] == "id":
                note_used(r)
            if r and r["how"] == "id" and r["tracks"]:
                note = "linked through Wikidata's Spotify link"
                c.link_solid = True
                break
            r = None

    if not r or not r["tracks"]:
        found = []
        for p in [p for p in popularity if p.get("own")][:3]:
            isrc = p.get("isrc")
            if not isrc and p.get("id"):
                try:
                    isrc = dates.track_isrc(p["id"])
                except ServiceUnavailable:
                    isrc = None
            if isrc:
                t = spotify.search_isrc(isrc)
                if t:
                    found.append(t)
        if found:
            counts: dict[str, int] = {}
            for t in found:
                for a in t["artists"]:
                    counts[a["id"]] = counts.get(a["id"], 0) + 1
            best = max(counts, key=counts.get)
            if namesake and namesake["artist_id"] in counts:   # it was the right artist after all
                best = namesake["artist_id"]
            r = choose_tracks(found + raw, c.name, want, popularity, best, exclude=used)
            note_used(r)
            if r and r["tracks"]:
                note = "linked by exact recording codes (ISRC)"
                c.link_solid = True
                c.mb_someone_else = bool(mb_ids and r["artist_id"] not in mb_ids)

    if not r or not r["tracks"]:
        if used_url:   # the artist was found, so return its page: it may be another name of an artist already picked
            return (None, used_url if used_url != "found" else None,
                    "every song found for them is already in a Scout playlist")
        if namesake:
            return None, None, ("the only Spotify artist found with this name seems to be someone else: none of their "
                                "songs are on this artist's Deezer page")
        return None, None, "couldn't link to Spotify (tried MusicBrainz link, name, Wikidata link, recording codes)"
    return r["tracks"], r["artist_url"], note


def _target_name(why: str) -> str:
    """'same Spotify artist as Ariel Pink, recommended Dec 7' -> 'Ariel Pink'."""
    for lead in ("same Spotify artist as ", "already in your Spotify library as "):
        if why.startswith(lead):
            return why[len(lead):].split(", ")[0]
    return ""


def _day(iso: str) -> str:
    d = dt.date.fromisoformat(iso)
    return f"{d:%b} {d.day}"


def spotify_id_exclusions(feedback, view: dict, recent: set[str], blocked: set[str], hits: dict) -> dict[str, str]:
    """Spotify artist id -> why an artist with that id shouldn't be picked. Names differ between sites
    ("Ariel Pink's Haunted Graffiti" on Deezer is "Ariel Pink" on Spotify), ids don't."""
    out: dict[str, str] = {}
    if feedback is not None:
        for sid, key in feedback.spotify_index().items():
            a = feedback.data["artists"][key]
            if key in blocked:
                out[sid] = f"same Spotify artist as {a['name']}, which you removed or marked '-'"
            elif key in hits:
                out[sid] = f"same Spotify artist as {a['name']}, already one of your Scout hits"
            elif key in recent:
                out[sid] = f"same Spotify artist as {a['name']}, recommended {_day(max(a['recommended']))}"
    for sid, name in (view.get("_ids") or {}).items():
        out.setdefault(sid, f"already in your Spotify library as {name}")
    return out


def run(spotify, source, mb, settings: Settings, history: dict[str, str], today: dt.date,
        log=print, library=None, dates=None, feedback=None, extra=None, verdicts: dict | None = None,
        retry_wait: float | None = None, progress=None, should_stop=None, first=()) -> Result:
    """progress(stage, done, total): optional, for the app's progress bar. Stages: "library", "learning",
    "candidates", "checking". should_stop(): optional; once it returns True the run ends at the next artist,
    with result.cancelled set, and nothing is saved for it beyond what's already safe to keep."""
    progress = progress or (lambda *_: None)
    stop = should_stop or (lambda: False)
    library = library or spotify
    dates = dates or source
    verdicts = {} if verdicts is None else verdicts
    used_tracks = feedback.song_memory() if feedback is not None else SongMemory()
    progress("library", 0, 0)
    log("Reading your Spotify library...")
    known, seeds, view = build_taste(library, source, settings.lastfm_user, settings.extra_known, log,
                                     **({"retry_wait": retry_wait} if retry_wait is not None else {}))
    if hasattr(library, "save"):
        library.save()
    stop_keys = {norm(s) for s in settings.stop_similar} - {""}
    if stop_keys:
        off = [s for s, _ in seeds if norm(s) in stop_keys]
        seeds = [(s, w) for s, w in seeds if norm(s) not in stop_keys]
        if off:
            log(f"  not starting from {', '.join(off[:8])}: you turned off finding artists like them")
    all_seeds = list(seeds)          # the rest are used only when a playlist comes up short
    seeds = seeds[: settings.n_seeds]
    own_seeds = {s for s, _ in seeds}
    result = Result(seeds=[s for s, _ in seeds], balance=settings.balance, target_artists=settings.n_artists,
                    target_songs=settings.n_artists * settings.tracks_per_artist)

    def stopped() -> bool:
        if stop():
            result.cancelled = True
            result.stopped_early = "you stopped the run"
            log("  ! Stopped: you pressed Stop")
            return True
        return False

    if stopped():
        return result
    result.notices.extend(view.get("_notices", []))
    guard = ExtraSourceGuard(log, result.notices)
    # Which extra sources this run can use. A remembered rejection only counts if it was made with the
    # same sources: when a source is added (e.g. a Discogs token), rejected artists are checked again.
    sources_used = ",".join(n for n in ("wikidata", "wikipedia", "discogs") if extra is not None and getattr(extra, n, None))

    # ---- learn from earlier Scout playlists ----------------------------------
    hits, misses, blocked = {}, {}, set()
    start_hits = {}      # the hits that may lead to others: all but the ones you turned off
    result.max_listeners = settings.max_listeners
    result.cutoff_line = (f"Mainstream cutoff: {settings.max_listeners:,} fans. Artists with more are skipped."
                          if settings.max_listeners else "Mainstream cutoff: none. Artists of any size can come up.")
    log(f"  {result.cutoff_line}")
    progress("learning", 0, 0)
    if feedback is not None:
        result.new_removals = learn_from_feedback(feedback, spotify, library, view, settings, today, log)
        try:
            feedback.fill_albums(spotify)
        except SpotifyRateLimited:
            raise
        except SpotifyError as e:       # they count as different albums until this works
            log(f"  (couldn't look up the albums of songs you removed: {str(e)[:100]})")
        all_hits = feedback.hits(today)
        hits = {k: v[0] for k, v in all_hits.items()}
        all_hits = {k: v for k, v in all_hits.items() if k not in stop_keys}
        start_hits = {k: v[0] for k, v in all_hits.items()}
        misses = feedback.misses(today, known={norm(n) for n in settings.extra_known})
        blocked = feedback.blocked()
        seed_keys = {norm(s) for s, _ in seeds}
        for key, (name, aff) in list(all_hits.items())[:MAX_HIT_SEEDS]:
            if key not in seed_keys:
                seeds.append((name, min(aff / 4, 2.0)))   # a liked discovery becomes a starting point
                result.hit_seeds.append(name)
        log(f"  learning from {len(hits)} past hits and {len(misses)} misses"
            + (f"; {result.new_removals} newly removed tracks" if result.new_removals else ""))

    recent = {
        k for k, d in history.items()
        if (today - dt.date.fromisoformat(d)).days < settings.repeat_after_days
    }
    log(f"  {len(known)} artists you already know; seeding from: {', '.join(s for s, _ in seeds[:8])}...")

    # The same artists, recognised by Spotify id: catches other spellings of a name.
    id_reasons = spotify_id_exclusions(feedback, view, recent, blocked, hits)
    # Other names seen before for the same Spotify artist: dropped straight away while the reason holds,
    # for up to 90 days. After that the name is checked again from scratch.
    aliases = feedback.current_aliases(today) if feedback is not None else {}
    same_as = {k for k, a in aliases.items() if a.get("id") in id_reasons}
    result.aliases = sorted((aliases[k]["name"], aliases[k].get("as", ""), aliases[k]["date"]) for k in same_as)

    if stopped():
        return result
    progress("candidates", 0, 0)
    log(f"Looking for nearby artists on {source.name}...")
    cands = gather_candidates(source, seeds, known | recent | blocked | set(hits) | same_as, log, own_seeds)
    if hits or misses:
        mark_neighbours(cands, source, start_hits, misses)
    cands.sort(key=lambda c: c.rank_score, reverse=True)
    by_genre = bool(settings.genre_cache and (settings.more_genres or settings.less_genres))
    if by_genre:
        for sign, wanted in (("more", settings.more_genres), ("less", settings.less_genres)):
            if wanted:
                log(f"  you asked for {sign} {', '.join(genres.inline(g) for g in wanted.values())}")
        look_up_genres(cands, settings, dates, mb, extra, today, log, progress, stop)
        if stopped():
            return result
        cands.sort(key=lambda c: c.rank_score, reverse=True)
    # Artists the improved check let through on a re-check go first: they were found near your taste before.
    if first:
        excluded = known | recent | blocked | set(hits) | same_as
        by_key = {c.key: c for c in cands}
        front = []
        for r in first:
            key = norm(r.get("name", ""))
            if not key or key in excluded:
                continue
            c = by_key.pop(key, None) or Candidate(r["name"], key, source_id=r.get("deezer_id"), own_taste=True)
            c.rescued = True
            front.append(c)
        if front:
            cands = front + [c for c in cands if c.key in by_key]
            log(f"  {len(front)} rechecked artists go first")
    log(f"  {len(cands)} new-to-you candidates")

    # ---- artists you've had before -------------------------------------------------
    total = settings.n_artists
    if feedback is not None and settings.returning > 0:
        if stopped():
            return result
        result.returning_wanted = settings.returning
        already = {norm(n) for n in settings.extra_known} | set(settings.manual_minus)
        if not bring_back(result, feedback, spotify, dates, settings, used_tracks, library, today, already, log):
            return result
        total += settings.returning - len(result.returning)       # new artists take the empty places
        result.target_artists = total
        result.target_songs = total * settings.tracks_per_artist

    # ---- vet and pick, keeping the playlist balanced ----------------------------
    learned_slots = total - math.ceil(total * settings.balance)
    per_seed: dict[str, int] = defaultdict(int)
    state = {"checks": 0, "outage_streak": 0, "learned": 0, "spotify_errors": 0}
    picked_ids: dict[str, str] = {}   # Spotify id -> name, picks in this run
    max_checks = total * 10
    if stopped():
        return result
    progress("checking", 0, total)

    def try_pick(c: Candidate, again: dict | None = None) -> bool | None:
        """Vet and link one candidate. True = picked, False = not, None = stop the run.
        again: a second chance for an earlier pick you didn't react to (see FeedbackStore.second_chances): it's
        checked again like anyone else, then gets its old song back if you never played it, or a new one if
        you did."""
        if stopped():
            return None
        # Rejections are remembered per artist page (name + Deezer id), so another act with the same name
        # is checked on its own. Entries saved by name only (before this) are used until they expire.
        vkey = f"{c.key}#{c.source_id}" if c.source_id is not None else c.key
        cached = verdicts.get(vkey) or verdicts.get(c.key)
        if (cached and cached.get("version") == VETTING_VERSION
                and cached.get("sources") == sources_used
                and (today - dt.date.fromisoformat(cached["date"])).days < VERDICT_DAYS
                and not (settings.include_unverified and cached["verdict"] == "unverified")):
            result.dropped.append((c, Vetting(cached["verdict"], cached["score"],
                                              cached["reasons"] + [f"(checked {cached['date']})"])))
            return False
        state["checks"] += 1

        def unanswered(e: ServiceUnavailable) -> bool | None:
            """Never vet on partial evidence: skip this artist rather than guess."""
            state["outage_streak"] += 1
            result.skipped.append((c.name, f"couldn't be checked ({e})"))
            log(f"  ? {c.name}: skipped, {e}")
            if state["outage_streak"] >= MAX_OUTAGE_STREAK:
                result.stopped_early = (f"{e.host} kept sending answers Scout couldn't read, after {len(result.picks)} "
                                        f"artists (its format may have changed: please report it)"
                                        if e.unreadable else f"{e.host} stopped responding after {len(result.picks)} artists")
                log(f"  ! {result.stopped_early}; keeping what was found so far")
                return None
            return False

        def rejected(v: Vetting, ev: Evidence) -> bool:
            if v.keep or (settings.include_unverified and v.verdict == "unverified"):
                return False
            result.dropped.append((c, v))
            if not ev.notes and not guard.off:
                # Only remember verdicts made on complete evidence: if a source failed, check again next time.
                verdicts[vkey] = {"date": today.isoformat(), "version": VETTING_VERSION, "sources": sources_used,
                                   "verdict": v.verdict, "score": v.score, "reasons": v.reasons}
            log(f"  x {c.name}: {v.verdict}")
            return True

        try:
            info, ev, mb_artist, wd = gather_evidence(c, source, dates, mb, extra, today, guard)
        except ServiceUnavailable as e:
            return unanswered(e)
        state["outage_streak"] = 0
        listeners = info.get("listeners")
        if result.max_listeners and listeners and listeners > result.max_listeners:
            result.skipped.append((c.name, f"too mainstream ({listeners:,} {source.audience_label})"))
            return False
        v = vet(ev)
        if rejected(v, ev):
            return False
        if v.keep:
            # Passes now: an older rejection of this artist is out of date. Without this the background
            # re-check (recheck.py) would find it, check the artist again and list them as rescued.
            verdicts.pop(vkey, None)
            verdicts.pop(c.key, None)
        n = settings.tracks_per_artist
        try:
            if again and not again["played"] and again["tracks"]:
                # You never played their song: the same one comes back (it's still new to you).
                tracks = [dict(t) for t in again["tracks"][:n]]
                url = f"https://open.spotify.com/artist/{again['spotify_id']}" if again.get("spotify_id") else None
                note = None
            else:
                spare = 0 if again else SPARE_TRACKS
                tracks, url, note = link_spotify(c, spotify, dates, mb_artist, wd, n + spare, used_tracks)
                if tracks and spare:   # the first n are the picks; the rest wait in case the playlist runs short
                    tracks, extra_songs = tracks[:n], tracks[n:]
                else:
                    extra_songs = []
        except SpotifyQuotaExceeded:
            result.stopped_early = (f"Spotify's request budget for your developer account ran out after "
                                    f"{len(result.picks)} artists")
            result.spotify_blocked = True
            log(f"  ! {result.stopped_early}; keeping what was found so far")
            return None
        except SpotifyRateLimited as e:
            result.stopped_early = f"Spotify rate limit after {len(result.picks)} artists (asked to wait {e.retry_after:,}s)"
            result.spotify_blocked = True
            log(f"  ! {result.stopped_early}; keeping what was found so far")
            return None
        except SpotifyError as e:
            # Spotify already retried this 5 times. Skip just this artist; only a run of failures stops the run.
            state["spotify_errors"] += 1
            result.skipped.append((c.name, f"Spotify search failed ({str(e)[:80]})"))
            log(f"  ? {c.name}: Spotify search failed, skipped")
            if state["spotify_errors"] >= MAX_SPOTIFY_ERROR_STREAK:
                result.stopped_early = (f"Spotify kept failing ({MAX_SPOTIFY_ERROR_STREAK} searches in a row) after "
                                        f"{len(result.picks)} artists")
                log(f"  ! {result.stopped_early}; keeping what was found so far")
                return None
            return False
        state["spotify_errors"] = 0
        if not tracks and not url:
            result.skipped.append((c.name, note))
            return False
        sid = spotify_artist_id(url)
        why = id_reasons.get(sid) if sid and not again else None   # a second chance was recommended before, on purpose
        if sid and why is None and sid in picked_ids:
            why = f"same Spotify artist as {picked_ids[sid]}, already in this playlist"
        if why:
            result.skipped.append((c.name, why))
            if feedback is not None and c.link_solid:
                # Remembered only when the link is solid: a wrong same-name match mustn't hide an artist.
                feedback.add_alias(c.key, c.name, sid, _target_name(why), today)
                result.aliases.append((c.name, _target_name(why), today.isoformat()))
            log(f"  = {c.name}: {why}")
            return False
        if not tracks:
            result.skipped.append((c.name, note))
            return False
        if c.mb_someone_else and sid:
            # They passed on the MusicBrainz page of someone else with the same name (Nu, a German producer, on a
            # Spanish metal band's: Deezer has both on one page, so sharing a release proves nothing). Check again
            # with the page that links to this Spotify artist, or without one.
            try:
                info, ev, mb_artist, wd = gather_evidence(c, source, dates, mb, extra, today, guard, spotify_id=sid)
            except ServiceUnavailable as e:
                return unanswered(e)
            v = vet(ev)
            if rejected(v, ev):
                return False
            c.link_solid = c.link_solid or bool(mb_artist)
            note = ("MusicBrainz's page for this name is someone else's; "
                    + ("used the one that links to this Spotify artist" if mb_artist else "checked without it"))
        if sid:
            picked_ids[sid] = c.name
        for t in tracks:   # no song twice in this playlist either
            used_tracks.add(t["uri"], t.get("name"), t.get("artist_ids", ()), t.get("isrc"))
        pick = Pick(c, v, tracks, listeners, info.get("tags", [])[:4], url, source.audience_label, note, sid)
        if again:
            pick.second_chance = again["why"]
        else:
            pick.spare = extra_songs
        result.picks.append(pick)
        per_seed[c.main_seed] += 1
        if not c.own_taste:
            state["learned"] += 1
        log(f"  + {c.name} ({v.verdict}, score {v.score}{', learned' if not c.own_taste else ''})")
        progress("checking", len(result.picks), total)
        return True

    def guarded_pick(c: Candidate, again: dict | None = None) -> bool | None:
        """try_pick, but unexpected data from any source (a missing field, a wrong type) skips this one
        artist instead of crashing the run. Several in a row stop the run early, keeping what was found."""
        try:
            outcome = try_pick(c, again)
        except (SpotifyRateLimited, SignInError, KeyboardInterrupt):
            raise
        except Exception as e:  # noqa: BLE001
            state["unexpected"] = state.get("unexpected", 0) + 1
            result.skipped.append((c.name, f"skipped: unexpected data ({type(e).__name__}: {str(e)[:80]})"))
            log(f"  ? {c.name}: unexpected data, skipped ({type(e).__name__}: {e})")
            if state["unexpected"] >= MAX_UNEXPECTED_STREAK:
                result.stopped_early = (f"{MAX_UNEXPECTED_STREAK} artists in a row returned data Scout couldn't read, "
                                        f"after {len(result.picks)} artists")
                return None
            return False
        state["unexpected"] = 0
        return outcome

    # Genres you asked for more of: a place or two each for artists who rank too low to get one by themselves. The
    # balance and the per-seed cap hold for them too.
    helped: set[str] = set()
    places = max(1, int(total * MORE_SHARE)) if by_genre else 0
    lower = [c for c in cands[total:] if c.more]
    for turn in range(MORE_PER_GENRE):           # a first place for each genre before anyone's second
        for key, genre in settings.more_genres.items():
            if places <= 0:
                break
            tries = 0
            for c in lower:
                if tries >= MORE_CHECKS:
                    break
                if (c.key in helped or key not in {norm(g) for g in c.more} or per_seed[c.main_seed] >= MAX_PER_SEED
                        or not c.own_taste and state["learned"] >= learned_slots):
                    continue
                helped.add(c.key)
                tries += 1
                picked = guarded_pick(c)
                if picked is None:
                    return result
                if picked:
                    result.picks[-1].asked = [genres.inline(g) for g in c.more]
                    places -= 1
                    break

    # Pass 1: respect the balance and the per-seed cap; set aside what doesn't fit yet.
    waiting = []
    for c in cands:
        if c.key in helped:
            continue
        if len(result.picks) >= total or state["checks"] >= max_checks:
            break
        if not c.own_taste and state["learned"] >= learned_slots:
            waiting.append(c)
            continue
        if per_seed[c.main_seed] >= MAX_PER_SEED:
            waiting.append(c)
            continue
        if guarded_pick(c) is None:
            return result
    # Pass 2: if the playlist isn't full, fill your own-taste share first: search wider among your own top
    # artists, and only if that isn't enough go past the per-seed cap, one more per starting artist at a time.
    # Then the best of the rest. Never more than MAX_PER_SEED through any one past hit.
    own_quota = result.own_target = total - learned_slots
    hit_names = set(result.hit_seeds)
    tried = set()

    def own_short() -> int:
        own_now = sum(1 for p in result.picks if p.candidate.own_taste)
        return max(0, min(own_quota - own_now, total - len(result.picks)))

    wide: list[Candidate] = []    # what the search below finds
    wider_own: set[str] = set()   # keys it checked
    short = own_short()
    if short:
        seen = {norm(s) for s, _ in seeds}
        more_own = [(n, w) for n, w in all_seeds[settings.n_seeds: settings.n_seeds + WIDEN_SEEDS]
                    if norm(n) not in seen]
        if more_own:
            if stopped():
                return result
            log(f"{short} places for your own taste are still empty: searching {len(more_own)} more of your "
                "top artists...")
            result.own_searched = len(more_own)
            # Artists set aside above can come up again: through another of your artists, they're within the cap,
            # and a past-hit find counts as your own taste.
            aside = {c.key for c in waiting}
            checked = {c.key for c in cands} - aside
            wide = gather_candidates(source, more_own, known | recent | blocked | set(hits) | same_as | checked, log)
            if hits or misses:
                mark_neighbours(wide, source, start_hits, misses)
            if by_genre:
                mark_genres(wide, settings)
            wide.sort(key=lambda c: c.rank_score, reverse=True)
            log(f"  {len(wide)} more new-to-you candidates")
            before, checks_before = len(result.picks), state["checks"]
            budget = checks_before + short * WIDEN_CHECKS
            for c in wide:
                if not own_short() or state["checks"] >= budget:
                    break
                if per_seed[c.main_seed] >= MAX_PER_SEED:
                    continue
                wider_own.add(c.key)
                if guarded_pick(c) is None:
                    return result
            result.widened = len(result.picks) - before
            max_checks += state["checks"] - checks_before   # the rest keeps its own allowance
            tried |= wider_own
    # Still short: past the cap, but evenly (everyone's 4th before anyone's 5th).
    over = [c for c in waiting if c.own_taste] + wide
    over.sort(key=lambda c: c.rank_score, reverse=True)
    for cap in range(MAX_PER_SEED + 1, total + 1):
        if not own_short() or state["checks"] >= max_checks or all(c.key in tried for c in over):
            break
        for c in over:
            if not own_short() or state["checks"] >= max_checks:
                break
            if c.key in tried or per_seed[c.main_seed] >= cap:
                continue
            tried.add(c.key)
            if guarded_pick(c) is None:
                return result
    for c in waiting:
        if c.key in tried:
            continue
        if len(result.picks) >= total or state["checks"] >= max_checks:
            break
        if c.main_seed in hit_names and per_seed[c.main_seed] >= MAX_PER_SEED:
            result.hit_limited = True
            continue
        if guarded_pick(c) is None:
            return result

    # ---- a short playlist: fewer than FILL_SHARE of the artists you asked for ------------------------------
    need = math.ceil(total * FILL_SHARE)
    found_first = len(result.picks)
    if found_first < need:
        # 1. Search wider for new artists: more of your top artists, and the neighbours of today's picks and of
        #    your past hits. Same checks, same standards.
        considered = {c.key for c in cands} | {p.candidate.key for p in result.picks} | tried
        more_seeds, seen = [], {norm(s) for s, _ in seeds}
        for name, w in (all_seeds[settings.n_seeds: settings.n_seeds + WIDEN_SEEDS]
                        + [(p.candidate.name, 1.0) for p in result.picks]
                        + [(name, 1.0) for name in list(start_hits.values())[:MAX_HIT_SEEDS]]):
            if norm(name) not in seen:
                seen.add(norm(name))
                more_seeds.append((name, w))
        if more_seeds and not stopped():
            log(f"Only {found_first} of {total} so far: searching wider (from {len(more_seeds)} more artists)...")
            wide = gather_candidates(source, more_seeds, known | recent | blocked | set(hits) | same_as | considered,
                                     log, own_seeds | {s for s, _ in all_seeds})
            if hits or misses:
                mark_neighbours(wide, source, start_hits, misses)
            if by_genre:
                mark_genres(wide, settings)
            wide.sort(key=lambda c: c.rank_score, reverse=True)
            log(f"  {len(wide)} more new-to-you candidates")
            budget = state["checks"] + total * WIDEN_CHECKS
            for c in wide:
                if len(result.picks) >= total or state["checks"] >= budget:
                    break
                if per_seed[c.main_seed] >= (MAX_PER_SEED if c.main_seed in hit_names else MAX_PER_SEED * 2):
                    result.hit_limited = result.hit_limited or c.main_seed in hit_names
                    continue
                if guarded_pick(c) is None:
                    return result
            result.widened += len(result.picks) - found_first
        # 2. Still short: bring back earlier picks you didn't react to (at least a week ago).
        if len(result.picks) < need and feedback is not None and hasattr(feedback, "second_chances"):
            picked_keys = {p.candidate.key for p in result.picks}
            for again in feedback.second_chances(today, SECOND_CHANCE_DAYS):
                if len(result.picks) >= need:
                    break
                if again["key"] in picked_keys or again["key"] in known or again["key"] in blocked:
                    continue
                c = Candidate(again["name"], again["key"], because=list(again.get("because") or []))
                if guarded_pick(c, again) is None:
                    return result

    # ---- enough artists, too few songs: more songs from today's artists, one each in turn ------------------
    fill_songs(result, used_tracks)
    result.fill_line = fill_explanation(result, found_first)
    return result


CODE_LOOKUPS = 12           # at most this many songs looked up by recording code per returning artist
RETURNING_SEARCHES = 5      # at most this many searches (of 10 songs) per returning artist


def songs_by_code(spotify, dates, popularity, raw, used, sid):
    """An artist's popular Deezer songs, found on Spotify by recording code, one at a time: Spotify's search
    sometimes gives only a handful of songs for an artist with hundreds. Songs in raw or used aren't looked up."""
    seen = {split_title(t.get("name") or "")[0] for t in raw}
    lookups = 0
    for p in popularity:
        title = p.get("title") or ""
        if lookups >= CODE_LOOKUPS:
            return
        if not p.get("own") or split_title(title)[0] in seen or used.has(None, title, [sid], p.get("isrc")):
            continue
        seen.add(split_title(title)[0])
        isrc = p.get("isrc")
        if not isrc and p.get("id"):
            try:
                isrc = dates.track_isrc(p["id"])
            except ServiceUnavailable:
                return
        if isrc:
            lookups += 1
            t = spotify.search_isrc(isrc)
            if t:
                yield t


def bring_back(result: Result, feedback, spotify, dates, settings: Settings, used: SongMemory, library, today, known,
               log) -> bool:
    """Fill the places for returning artists from the front of the line (FeedbackStore.line), with songs you
    haven't liked, put in a playlist or had from Music Scout. False: Spotify wants us to stop."""
    line = feedback.line(today, known)
    if not line:
        log("  nobody to bring back yet: new artists take their places")
        return True
    have = library.songs() if hasattr(library, "songs") else set()
    for uri in have:
        used.add(uri)
    failed = 0
    for key, kind in line[:settings.returning * 4]:       # someone may have no songs left
        if len(result.returning) >= settings.returning or failed >= MAX_SPOTIFY_ERROR_STREAK:
            break
        a = feedback.data["artists"][key]
        name, sid = a["name"], a.get("spotify_id")
        try:
            popularity = dates.top_tracks_detail(name)
        except ServiceUnavailable:
            popularity = []
        had: dict[str, int] = {}

        def choose(raw):
            raw = [t for t in raw if had.get(t.get("on"), 0) < 2]      # you removed two songs of that album
            r = choose_tracks(raw, name, settings.returning_tracks, popularity, sid, exclude=used,
                              avoid_albums={album: n > 0 for album, n in had.items()})
            return r if r and (r["how"] == "id" or not (sid or r["warning"])) else None     # never a namesake
        try:
            feedback.fill_albums(spotify, key=key)
            had.update(feedback.albums_of(key))
            raw, r = [], None
            for offset in range(0, RETURNING_SEARCHES * 10, 10):     # look further only while songs are missing
                more = spotify.search_artist_raw(name, offset=offset) if offset else spotify.search_artist_raw(name)
                raw = raw + more
                r = choose(raw) or r
                if len(more) < 10 or (r and len(r["tracks"]) >= settings.returning_tracks):
                    break
            if sid and not (r and len(r["tracks"]) >= settings.returning_tracks):
                for t in songs_by_code(spotify, dates, popularity, raw, used, sid):
                    raw = raw + [t]
                    r = choose(raw) or r
                    if r and len(r["tracks"]) >= settings.returning_tracks:
                        break
        except SpotifyRateLimited as e:
            result.stopped_early = f"Spotify rate limit before any new artist (asked to wait {e.retry_after or 0:,}s)"
            result.spotify_blocked = True
            log(f"  ! {result.stopped_early}")
            return False
        except SpotifyError as e:
            failed += 1
            log(f"  ? {name}: Spotify search failed, not brought back this time ({str(e)[:80]})")
            continue
        except Exception as e:  # noqa: BLE001 - unexpected data: lose one artist, not the run
            log(f"  ? {name}: unexpected data, not brought back this time ({type(e).__name__})")
            continue
        if not r or not r["tracks"]:
            log(f"  - {name}: no other songs found, so the next in line comes back instead")
            continue
        for t in r["tracks"]:
            used.add(t["uri"], t.get("name"), t.get("artist_ids", ()), t.get("isrc"))
        result.returning.append(Returning(key, name, kind, feedback.why_back(key, kind), r["tracks"], r["artist_url"]))
        log(f"  < {name} is back ({'split' if kind == 'split' else 'past hit'})")
    return True


def in_order(result: Result) -> list:
    """The playlist's artists in playing order: the returning ones spread among the new, not all at the end."""
    out, back = list(result.picks), result.returning
    if back:
        gap = len(out) / len(back)
        for i in range(len(back) - 1, -1, -1):
            out.insert(round(gap * (i + 1)), back[i])
    return out


def fill_songs(result: Result, used) -> None:
    """When there are fewer artists than asked for, add one more song from each picked artist in turn
    (their next-best songs, already found) until the playlist has as many songs as the settings ask for."""
    if not result.picks or len(result.picks) >= result.target_artists:
        return
    have = result.song_count
    while have < result.target_songs:
        added = False
        for p in result.picks:
            if have >= result.target_songs:
                break
            while p.spare:
                t = p.spare.pop(0)
                if used.has(t.get("uri"), t.get("name"), t.get("artist_ids", ()), t.get("isrc")):
                    continue   # the same song came up for two artists (a collaboration)
                p.tracks.append(t)
                used.add(t.get("uri"), t.get("name"), t.get("artist_ids", ()), t.get("isrc"))
                have += 1
                result.extra_songs += 1
                added = True
                break
        if not added:
            break


def fill_explanation(result: Result, found_first: int) -> str | None:
    """Plain words for the report when the playlist isn't the usual mix, else None. For example:
    'Short on artists: 10 of 20. Searched wider (3 more) and brought back 1 earlier pick you hadn't reacted to.
    Added 9 more songs from these artists: 28 of 40 songs.'"""
    n = len(result.picks)
    if not result.target_artists or n == 0 or (n >= result.target_artists and not result.extra_songs):
        return None   # a full playlist needs no note; an empty run is explained on its own
    again = sum(1 for p in result.picks if p.second_chance)
    out = [f"Short on artists: {n} of {result.target_artists}."]
    did = []
    if result.widened or result.own_searched or found_first < math.ceil(result.target_artists * FILL_SHARE):
        did.append(f"searched wider ({result.widened} more)" if result.widened else "searched wider (none more)")
    if again:
        did.append(f"brought back {again} earlier pick{'s' if again != 1 else ''} you hadn't reacted to")
    if did:
        text = " and ".join(did)
        out.append(text[0].upper() + text[1:] + ".")
    if result.hit_limited:
        out.append(f"At most {MAX_PER_SEED} artists come through any one past hit, to keep the playlist varied.")
    if result.extra_songs:
        out.append(f"Added {result.extra_songs} more song{'s' if result.extra_songs != 1 else ''} from these "
                   f"artists: {result.song_count} of {result.target_songs} songs.")
    if result.song_count < result.target_songs:
        out.append("No more of their songs were found" + (" to reach the full length." if result.extra_songs
                                                           else ", so the playlist is shorter than usual."))
    return " ".join(out)


def balance_note(result: Result) -> str:
    """For the report's Balance line: says so when the places meant for your own taste couldn't all be filled.
    '' when they were, or when the run stopped early (that has its own note)."""
    own = sum(1 for p in result.picks if p.candidate.own_taste)
    if result.stopped_early or not result.picks or own >= result.own_target:
        return ""
    searched = (f", even after searching {result.own_searched} more of your top artists"
                if result.own_searched else "")
    return f"Only {own} of the {result.own_target} places for your own taste could be filled{searched}."
