"""The agent loop: learn your taste -> learn from past picks -> fan out to similar artists
-> vet each one -> pick tracks.

`source` is the discovery service: Deezer (default, free) or Last.fm (optional, needs Pro).
`dates` supplies release dates for the release-pace check (Deezer).
`feedback` (optional) is the FeedbackStore that learns from what you did with earlier Scout playlists.
Spotify is only touched to read your library and, for artists that pass vetting, to find tracks.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field

from .http import ServiceUnavailable
from .spotify import SpotifyError, SpotifyRateLimited
from .util import norm
from .vetting import Evidence, Vetting, vet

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
HIT_NEAR_BONUS = 0.15     # per past hit a candidate is related to
MISS_NEAR_PENALTY = 0.10  # per past miss a candidate is related to
MAX_HIT_SEEDS = 10
MAX_OUTAGE_STREAK = 5   # stop after this many artists in a row couldn't be checked


@dataclass
class Settings:
    n_seeds: int = 20
    n_artists: int = 20
    tracks_per_artist: int = 2
    max_listeners: int | None = 1_000_000
    adapt_max_listeners: bool = False   # let past hits move the mainstream cutoff
    include_unverified: bool = False
    repeat_after_days: int = 180
    lastfm_user: str | None = None
    extra_known: tuple[str, ...] = ()   # names from data/known_artists.txt
    manual_plus: dict = field(default_factory=dict)    # from data/feedback.txt: {key: name}
    manual_minus: dict = field(default_factory=dict)


@dataclass
class Candidate:
    name: str
    key: str
    mbid: str | None = None
    score: float = 0.0
    because: list[str] = field(default_factory=list)
    near_hits: list[str] = field(default_factory=list)
    near_misses: list[str] = field(default_factory=list)

    @property
    def adjust(self) -> float:
        return max(0.2, 1 + HIT_NEAR_BONUS * len(self.near_hits) - MISS_NEAR_PENALTY * len(self.near_misses))

    @property
    def rank_score(self) -> float:
        # Artists near several of your favourites beat one-off matches; past hits and misses nudge it.
        return self.score * (1 + OVERLAP_BONUS * (len(set(self.because)) - 1)) * self.adjust


@dataclass
class Pick:
    candidate: Candidate
    vetting: Vetting
    tracks: list[dict]
    listeners: int | None
    tags: list[str]
    spotify_url: str | None
    audience_label: str = "fans"


@dataclass
class Result:
    seeds: list[str] = field(default_factory=list)
    hit_seeds: list[str] = field(default_factory=list)
    picks: list[Pick] = field(default_factory=list)
    dropped: list[tuple[Candidate, Vetting]] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    stopped_early: str | None = None
    spotify_blocked: bool = False
    new_removals: int = 0
    max_listeners: int | None = None
    max_listeners_learned: bool = False


def build_taste(library, source, lastfm_user: str | None = None, extra_known=(), log=print):
    """Returns (artists you already know, [(seed, weight)] strongest first, view of your library).
    The view maps each part of your library (liked, albums, followed, playlists, recent, top_short)
    to the artist keys in it; feedback uses it to see what you did with past recommendations."""
    known: set[str] = set()
    weights: dict[str, float] = defaultdict(float)
    display: dict[str, str] = {}
    view: dict[str, set[str]] = {}
    for time_range, w in RANGE_WEIGHTS.items():
        artists = library.top_artists(time_range)
        n = max(len(artists), 1)
        keys = set()
        for rank, a in enumerate(artists):
            k = norm(a["name"])
            display.setdefault(k, a["name"])
            keys.add(k)
            weights[k] += w * (1 - rank / n)
        known |= keys
        if time_range == "short_term":
            view["top_short"] = keys
    # Everything else in your library counts as "already known". Each part is optional:
    # if Spotify refuses one (endpoint changed, permission missing), the rest still work.
    for label, method, part in KNOWN_SOURCES:
        try:
            names = {norm(n) for n in getattr(library, method)()}
            view[part] = names
            known.update(names)
            log(f"  {len(names):>5} artists from {label}")
        except SpotifyRateLimited:
            raise   # no point continuing: every further request would fail too
        except Exception as e:  # noqa: BLE001
            log(f"  (couldn't read {label}: {str(e)[:120]})")
    if lastfm_user:
        known.update(norm(n) for n in source.user_top_artists(lastfm_user))
    known.update(norm(n) for n in extra_known if n.strip())
    ranked = sorted(weights, key=weights.get, reverse=True)
    return known, [(display[k], weights[k]) for k in ranked], view


def learn_from_feedback(feedback, spotify, library, view, settings: Settings, today: dt.date, log) -> int:
    """Update the feedback memory with what you did since last run. Returns new removals found."""
    feedback.observe_library(view, today)
    feedback.observe_manual(settings.manual_plus, settings.manual_minus, today)
    snapshots = getattr(library, "scout_snapshots", None)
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


def gather_candidates(source, seeds, exclude: set[str], log=print) -> list[Candidate]:
    if not seeds:
        return []
    max_w = max(w for _, w in seeds) or 1.0
    cands: dict[str, Candidate] = {}
    for seed_name, w in seeds:
        try:
            similar = source.similar_artists(seed_name, limit=40)
        except ServiceUnavailable as e:
            log(f"  (skipped seed {seed_name}: {e})")
            continue
        for sim in similar:
            k = norm(sim["name"])
            if not k or k in exclude:
                continue
            c = cands.get(k)
            if c is None:
                c = cands[k] = Candidate(sim["name"], k, sim.get("mbid"))
            c.score += sim["match"] * (w / max_w)
            c.because.append(seed_name)
    return list(cands.values())


def mark_neighbours(cands: list[Candidate], source, hits: dict, misses: dict) -> None:
    """Note which past hits / misses each candidate is related to (Deezer lists are cached)."""
    by_key = {c.key: c for c in cands}
    for names, attr in ((hits, "near_hits"), (misses, "near_misses")):
        for name in names.values():
            try:
                similar = source.similar_artists(name, limit=40)
            except ServiceUnavailable:
                continue   # just no adjustment from this one
            for sim in similar:
                c = by_key.get(norm(sim["name"]))
                if c is not None and name not in getattr(c, attr):
                    getattr(c, attr).append(name)


def run(spotify, source, mb, settings: Settings, history: dict[str, str], today: dt.date,
        log=print, library=None, dates=None, feedback=None) -> Result:
    library = library or spotify
    dates = dates or source
    log("Reading your Spotify library...")
    known, seeds, view = build_taste(library, source, settings.lastfm_user, settings.extra_known, log)
    if hasattr(library, "save"):
        library.save()
    seeds = seeds[: settings.n_seeds]
    result = Result(seeds=[s for s, _ in seeds])

    # ---- learn from earlier Scout playlists ----------------------------------
    hits, misses, blocked = {}, {}, set()
    result.max_listeners = settings.max_listeners
    if feedback is not None:
        result.new_removals = learn_from_feedback(feedback, spotify, library, view, settings, today, log)
        hits = {k: v[0] for k, v in feedback.hits(today).items()}
        misses = feedback.misses(today)
        blocked = feedback.blocked()
        seed_keys = {norm(s) for s, _ in seeds}
        for key, (name, aff) in list(feedback.hits(today).items())[:MAX_HIT_SEEDS]:
            if key not in seed_keys:
                seeds.append((name, min(aff / 4, 2.0)))   # a liked discovery becomes a starting point
                result.hit_seeds.append(name)
        if settings.adapt_max_listeners and settings.max_listeners:
            learned = feedback.suggested_max_audience(today, settings.max_listeners)
            if learned:
                result.max_listeners, result.max_listeners_learned = learned, True
        log(f"  learning from {len(hits)} past hits and {len(misses)} misses"
            + (f"; {result.new_removals} newly removed tracks" if result.new_removals else ""))

    recent = {
        k for k, d in history.items()
        if (today - dt.date.fromisoformat(d)).days < settings.repeat_after_days
    }
    log(f"  {len(known)} artists you already know; seeding from: {', '.join(s for s, _ in seeds[:8])}...")

    log(f"Looking for nearby artists on {source.name}...")
    cands = gather_candidates(source, seeds, known | recent | blocked | set(hits), log)
    if hits or misses:
        mark_neighbours(cands, source, hits, misses)
    cands.sort(key=lambda c: c.rank_score, reverse=True)
    log(f"  {len(cands)} new-to-you candidates")

    max_checks = settings.n_artists * 10
    outage_streak = 0
    for i, c in enumerate(cands):
        if len(result.picks) >= settings.n_artists or i >= max_checks:
            break

        # 1. Vet with Deezer/Last.fm + MusicBrainz only: no Spotify requests for rejected artists.
        try:
            info = source.artist_info(c.name) or {}
            listeners = info.get("listeners")
            if result.max_listeners and listeners and listeners > result.max_listeners:
                result.skipped.append((c.name, f"too mainstream ({listeners:,} {source.audience_label})"))
                continue
            mb_artist = mb.artist(c.name, c.mbid or info.get("mbid"))
            release_dates = dates.release_dates(c.name)
            preferred = source.top_tracks(c.name, limit=8)
        except ServiceUnavailable as e:
            # Never vet on partial evidence: skip this artist rather than guess.
            outage_streak += 1
            result.skipped.append((c.name, f"couldn't be checked ({e})"))
            log(f"  ? {c.name}: skipped, {e}")
            if outage_streak >= MAX_OUTAGE_STREAK:
                result.stopped_early = f"{e.host} stopped responding after {len(result.picks)} artists"
                log(f"  ! {result.stopped_early}; keeping what was found so far")
                break
            continue
        outage_streak = 0
        v = vet(Evidence(
            name=c.name,
            today=today,
            tags=info.get("tags", []),
            bio=info.get("bio", ""),
            audience=listeners,
            audience_label=source.audience_label,
            audience_tiers=source.audience_tiers,
            source_name=source.name,
            mb=mb_artist,
            release_dates=release_dates,
        ))
        if not (v.keep or (settings.include_unverified and v.verdict == "unverified")):
            result.dropped.append((c, v))
            log(f"  x {c.name}: {v.verdict}")
            continue

        # 2. Only now ask Spotify: one (cached) search for this artist's tracks.
        spotify_id = next(iter((mb_artist or {}).get("spotify_ids", [])), None)
        try:
            tracks, url = spotify.artist_tracks(c.name, settings.tracks_per_artist, preferred, spotify_id)
        except SpotifyRateLimited as e:
            result.stopped_early = f"Spotify rate limit after {len(result.picks)} artists (asked to wait {e.retry_after:,}s)"
            result.spotify_blocked = True
            log(f"  ! {result.stopped_early}; keeping what was found so far")
            break
        if not tracks:
            result.skipped.append((c.name, "not found on Spotify"))
            continue
        result.picks.append(Pick(c, v, tracks, listeners, info.get("tags", [])[:4], url, source.audience_label))
        log(f"  + {c.name} ({v.verdict}, score {v.score})")
    return result
