"""One Music Scout run, shared by the command line (scout.py) and the app window, so both give the same picks
and the same report.

    services = build_services(paths, vault, log)       # discovery source, MusicBrainz, Wikidata/Discogs...
    with run_lock(paths):
        outcome = execute(paths, options, spotify, services, today=..., log=..., progress=..., should_stop=...)

execute() never raises for the usual problems (Spotify limits, an unreadable learning log): it says what
happened in RunOutcome. It does raise SignInError when the Spotify sign-in is lost, as before.
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import safeio
from .deezer import Deezer
from .feedback import FeedbackStore, LogUnreadable, parse_feedback_file
from .http import CachedClient
from .lastfm import LastFM
from .library import Library
from .musicbrainz import MusicBrainz
from .paths import Paths
from .pipeline import Settings, in_order, run
from .report import write_report
from .sources import Discogs, Wikidata, Wikipedia
from .spotify import SpotifyError, SpotifyQuotaExceeded, SpotifyRateLimited
from .recheck import load_rescued, save_rescued
from .testmode import playlist_name
from .util import norm

DISCOGS_KEY = "discogs-token"
LOCK_NAME = "run.lock"
STALE_LOCK_SECONDS = 3 * 3600   # a lock older than this was left by a run that crashed

KNOWN_TEMPLATE = (
    "# Artists Music Scout should never recommend, one per line.\n"
    "# Use it for artists you already know but haven't saved on Spotify.\n"
)
GENRE_FILE = "genres.txt"
GENRE_TEMPLATE = (
    "# Genres you want more or less of among new artists, one per line. The Insights page changes these.\n"
    "#   + Cumbia        one or two more artists each time\n"
    "#   - Indie rock    these artists move down, but a very good match can still get in\n"
    "# Delete a line to go back to normal.\n"
)
STOP_SIMILAR_FILE = "stop_similar.txt"
STOP_SIMILAR_TEMPLATE = (
    "# Artists Music Scout shouldn't start from, one per line: it won't look for artists similar to them.\n"
    "# You can still like and play them. The Insights page adds names here; delete a line to undo it.\n"
)
FEEDBACK_TEMPLATE = (
    "# Tell Music Scout what you think of artists, one per line:\n"
    "#   + Artist Name    you like them: they become a starting point for finding more\n"
    "#   - Artist Name    you don't: never recommended again, similar artists ranked a bit lower\n"
    "# Delete a line to take it back.\n"
)


def _stderr(msg: str) -> None:
    print(msg, file=sys.stderr)


# ---- options and results --------------------------------------------------------------------------------

@dataclass
class RunOptions:
    """The command line's options; the app sets the same ones from its Settings page."""
    artists: int = 15                  # new artists; they also take the places nobody comes back for
    tracks_per_artist: int = 2
    returning: int = 5                 # artists you've had before, back with other songs; 0: none
    returning_tracks: int = 2
    seeds: int = 20
    max_listeners: int | None = None   # None: the default (500,000 Deezer fans); 0: no limit
    include_unverified: bool = False
    repeat_after_days: int = 180
    balance: int = 60                  # percent reserved for your own taste
    lastfm_user: str | None = None
    public: bool = False
    dry_run: bool = False
    refresh_library: bool = False
    test: bool = False                 # Test mode: the playlist is private and named "[TEST] Scout: ..."


@dataclass
class RunOutcome:
    code: int = 0                      # 0 fine, 1 couldn't start, 2 something went wrong on the way
    report: Path | None = None
    playlist_url: str | None = None
    picks: int = 0
    tracks: int = 0
    spotify_calls: int = 0
    cancelled: bool = False
    message: str = ""                  # one plain sentence for the app's status line
    result: object = None              # pipeline.Result, when the run got that far
    kind: str = ""                     # why it failed, for scheduled runs: "signin", "busy", "ratelimit", "network",
                                       # "setup" or "error" ("" when it worked)
    retry_after: int | None = None     # seconds Spotify asked to wait, with kind "ratelimit"


@dataclass
class Services:
    source: object
    dates: object
    mb: object
    extra: object
    notes: list[str] = field(default_factory=list)


class ExtraSources:
    """Wikidata, Wikipedia and Discogs: extra evidence for the AI check."""
    def __init__(self, cache: Path, token: str | None = None):
        week2 = 24 * 14
        self.wikidata = Wikidata(CachedClient(cache / "wikidata", min_interval=0.2, ttl_hours=week2))
        self.wikipedia = Wikipedia(CachedClient(cache / "wikipedia", min_interval=0.2, ttl_hours=week2))
        # Discogs only shares release lists with a (free) account token; without one it refuses every
        # request, so it isn't asked at all. With a token it allows 60 requests a minute.
        self.discogs = Discogs(CachedClient(cache / "discogs", min_interval=1.1, ttl_hours=week2,
                                            headers={"Authorization": f"Discogs token={token}"})) if token else None
        self.notice = None if token else ("Discogs wasn't checked: it needs a free token "
                                          "(add it in Settings, or with --set-discogs-token, see README)")


def build_services(paths: Paths, vault, log=print) -> Services:
    cache = paths.cache
    if os.getenv("LASTFM_API_KEY"):
        source = LastFM(os.environ["LASTFM_API_KEY"], CachedClient(cache / "lastfm", min_interval=0.25))
    else:
        source = Deezer(CachedClient(cache / "deezer", min_interval=0.12))
    log(f"Discovery source: {source.name}")
    # Release dates for the AI check always come from Deezer: free, and it spares Spotify's limits.
    dates = source if isinstance(source, Deezer) else Deezer(CachedClient(cache / "deezer", min_interval=0.12))
    mb = MusicBrainz(CachedClient(cache / "musicbrainz", min_interval=1.1, ttl_hours=24 * 14))
    extra = ExtraSources(cache, os.getenv("DISCOGS_TOKEN") or vault.get(DISCOGS_KEY))
    return Services(source, dates, mb, extra)


# ---- one run at a time ----------------------------------------------------------------------------------

class RunBusy(RuntimeError):
    """Another run (the app or the command line) is using the same files right now."""


@contextmanager
def run_lock(paths: Paths, clock=time.time):
    """Only one run at a time touches the learning log and caches. The lock is a file in the app-data folder,
    created atomically; one left behind by a crash is ignored after a few hours."""
    lock = paths.home / LOCK_NAME
    paths.home.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except FileExistsError:
            try:
                age = clock() - lock.stat().st_mtime
            except OSError:
                continue   # it was just removed: try again
            if age < STALE_LOCK_SECONDS:
                since = dt.datetime.fromtimestamp(lock.stat().st_mtime)
                raise RunBusy(f"another Music Scout run has been going since {since:%I:%M %p} (in the app or the "
                              f"command line). Wait for it to finish, then try again") from None
            lock.unlink(missing_ok=True)
    else:
        raise RunBusy("couldn't take the run lock; try again in a moment")
    try:
        os.write(fd, f"{os.getpid()} {dt.datetime.now().isoformat(timespec='seconds')}\n".encode())
        os.close(fd)
        yield
    finally:
        lock.unlink(missing_ok=True)


def run_going(paths: Paths, clock=time.time) -> bool:
    """A run (the app or the command line) holds the lock right now. One left by a crash doesn't count."""
    try:
        return clock() - (paths.home / LOCK_NAME).stat().st_mtime < STALE_LOCK_SECONDS
    except OSError:
        return False


# ---- the steps ------------------------------------------------------------------------------------------

def read_text_file(path: Path, template: str) -> str:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(template, encoding="utf-8")
    return path.read_text(encoding="utf-8")


def ensure_signed_in(spotify, cache: Path, log=print, should_stop=None) -> None:
    """Sign in if needed (opens the browser), then remove the sign-in file older versions left behind.
    Raises SignInError, or SpotifyError when Spotify can't be reached to check."""
    old_sign_in = cache / "spotify_token.json"   # made by older versions; can't be used without the secret
    if not spotify.signed_in():
        if old_sign_in.exists():
            log("Music Scout now signs in without the client secret, so you need to sign in to Spotify once more.")
        spotify.sign_in(should_stop=should_stop)
        log("Signed in to Spotify.")
    old_sign_in.unlink(missing_ok=True)


def load_feedback(paths: Paths, spotify, log=print) -> FeedbackStore:
    """The learning log, with past picks' missing Spotify ids and track titles filled in. Raises LogUnreadable."""
    legacy = paths.data / "history.json"   # older versions kept only this; carried over once
    feedback = FeedbackStore(paths.data / "scout_log.json", safeio.read_json(legacy) if legacy.exists() else None)
    if feedback.recovered:
        log(f"Note: {feedback.recovered}")
    # Past picks recorded before Spotify ids were saved: fill them in from reports and cached searches.
    filled = feedback.backfill_spotify_ids(paths.reports, spotify._searches)
    if filled:
        log(f"Filled in the Spotify id of {filled} past picks (from your reports and cached searches).")
    # Past Scout tracks recorded before titles were saved: fill them in, so the same song isn't picked twice.
    titled = feedback.backfill_track_details(paths.reports, spotify._searches)
    if titled:
        log(f"Filled in the title of {titled} past Scout tracks (from your cached searches and reports).")
    # A playlist whose picks are in the log but which itself isn't (an early run): put it back from its report.
    adopted = feedback.adopt_missing_playlists(paths.reports)
    for day in adopted:
        log(f"Added your {day:%b} {day.day} playlist to the learning log from its report: it was missing, so "
            "its likes and removed tracks were never checked. From now on they are.")
    if filled or titled or adopted:
        feedback.save()
    return feedback


def execute(paths: Paths, opts: RunOptions, spotify, services: Services, *, today: dt.date, log=print,
            err=_stderr, progress=None, should_stop=None, notices: tuple[str, ...] = ()) -> RunOutcome:
    """Everything after sign-in: learn, find, check and pick artists, make the playlist, write the report."""
    progress = progress or (lambda *_: None)
    stop = should_stop or (lambda: False)
    DATA, cache = paths.data, paths.cache
    try:
        feedback = load_feedback(paths, spotify, log)
    except LogUnreadable as e:
        err(f"Stopped: {e}")
        return RunOutcome(code=1, message=f"Stopped: {e}")
    source, dates, mb, extra = services.source, services.dates, services.mb, services.extra

    extra_known = tuple(
        line.strip() for line in read_text_file(DATA / "known_artists.txt", KNOWN_TEMPLATE).splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )
    stop_file = DATA / STOP_SIMILAR_FILE      # only there once you've turned an artist off
    stop_similar = tuple(
        line.strip() for line in (stop_file.read_text(encoding="utf-8").splitlines() if stop_file.exists() else ())
        if line.strip() and not line.lstrip().startswith("#")
    )
    plus, minus = parse_feedback_file(read_text_file(DATA / "feedback.txt", FEEDBACK_TEMPLATE))
    genre_file = DATA / GENRE_FILE            # only there once you've asked for more or less of a genre
    more, less = parse_feedback_file(genre_file.read_text(encoding="utf-8") if genre_file.exists() else "")
    settings = Settings(
        n_seeds=opts.seeds,
        n_artists=opts.artists,
        tracks_per_artist=opts.tracks_per_artist,
        returning=max(0, opts.returning),
        returning_tracks=max(1, opts.returning_tracks),
        max_listeners=source.default_max_audience if opts.max_listeners is None else (opts.max_listeners or None),
        include_unverified=opts.include_unverified,
        repeat_after_days=opts.repeat_after_days,
        lastfm_user=opts.lastfm_user if source.name == "Last.fm" else None,
        extra_known=extra_known,
        stop_similar=stop_similar,
        more_genres=more,
        less_genres=less,
        genre_cache=cache,
        preview=opts.dry_run,
        manual_plus=plus,
        manual_minus=minus,
        balance=min(max(opts.balance, 0), 100) / 100,
    )
    verdicts_path = cache / "verdicts.json"
    verdicts = safeio.read_json(verdicts_path, default={})   # unreadable: start over, it's only a cache
    if not isinstance(verdicts, dict):
        verdicts = {}
    library = Library(spotify, cache / "library.json", today, refresh=opts.refresh_library, log=log)
    if extra.notice:
        log(f"Note: {extra.notice}.")
    try:
        rescued = load_rescued(cache, today)
        result = run(spotify, source, mb, settings, feedback.last_recommended(), today,
                     log=log, library=library, dates=dates, feedback=feedback, extra=extra, verdicts=verdicts,
                     progress=progress, should_stop=stop,
                     first=sorted(rescued.values(), key=lambda r: r.get("date", ""), reverse=True))
    except SpotifyRateLimited as e:
        msg = rate_limit_message(e.retry_after, isinstance(e, SpotifyQuotaExceeded))
        err(msg)
        return RunOutcome(code=2, message=msg.strip().splitlines()[0], spotify_calls=spotify.calls,
                          kind="ratelimit", retry_after=e.retry_after)
    finally:
        spotify.save_search_cache()
        feedback.save()   # what was learned from your library is kept even if the run stops
        safeio.write_json(verdicts_path, verdicts)

    if result.cancelled:
        log("Stopped. No playlist was made and no report was written.")
        return RunOutcome(code=0, cancelled=True, result=result, spotify_calls=spotify.calls,
                          message="Stopped. No playlist was made and no report was written.")

    if extra.notice:
        result.notices.insert(0, extra.notice)
    if feedback.recovered:
        result.notices.insert(0, feedback.recovered)
    for n in reversed(notices):
        result.notices.insert(0, n)

    if rescued and not opts.dry_run:   # a rechecked artist that's been picked (now or before) has had its turn
        picked = {p.candidate.key for p in result.picks} | set(feedback.last_recommended())
        if picked & set(rescued):
            save_rescued(cache, {k: v for k, v in rescued.items() if k not in picked})

    progress("saving", 0, 0)
    code, playlist_url, message = 0, None, ""
    quota = "request budget" in (result.stopped_early or "")
    if not result.picks:
        # Say why, and keep the report: it holds every artist that was filtered or skipped.
        message, code = explain_no_picks(result)
        log(message)
    elif result.spotify_blocked and not opts.dry_run:
        log("\nSpotify blocked further requests, so no playlist was created this time.")
        log(rate_limit_message(None, quota))
        message, code = "Spotify blocked further requests, so no playlist was created this time.", 2
    elif not opts.dry_run:
        playlist_url, code = make_playlist(spotify, feedback, result, today, opts.public, err=err, test=opts.test)

    report = write_report(result, report_path(paths.reports, today, opts.dry_run), today, playlist_url, feedback)
    n_tracks = sum(len(p.tracks) for p in [*result.picks, *result.returning])
    log(f"\n{len(result.picks)} artists{_and_back(result)}, {n_tracks} tracks ({spotify.calls} Spotify requests).")
    log(f"Report: {report}")
    if playlist_url:
        log(f"Playlist: {playlist_url}")
    if not message:
        message = (f"{len(result.picks)} new artists{_and_back(result)}, {n_tracks} tracks"
                   + (" (preview: no playlist made)" if opts.dry_run else "")
                   + (". Some problems: see the report's notes." if code else "."))
    kind = ""
    if result.spotify_blocked:
        kind = "ratelimit"
    elif not result.picks:
        kind = "error" if result.stopped_early else "nopicks"
    elif code and not opts.dry_run and not playlist_url:
        kind = "error"   # no playlist was made; one made with some tracks refused counts as made
    return RunOutcome(code=code, report=report, playlist_url=playlist_url, picks=len(result.picks), tracks=n_tracks,
                      spotify_calls=spotify.calls, message=message.strip(), result=result, kind=kind)


def log_recent_plays(paths: Paths, spotify, today: dt.date, log=print) -> list[str]:
    """One Spotify request: note which past Scout artists you played recently, so they get credit even when a run
    is days away (Spotify only keeps your last 50 plays). Returns the Scout artists found among them.
    Raises LogUnreadable or SpotifyError; call it under run_lock."""
    feedback = load_feedback(paths, spotify, log)
    plays = spotify.recent_plays()
    feedback.observe_plays(plays, feedback.scout_playlist_ids(), today)
    feedback.save()
    played = {norm(a) for p in plays for a in p["artists"]}
    return [a["name"] for k, a in feedback.data["artists"].items() if k in played and a["recommended"]]


def publish_preview(paths: Paths, opts: RunOptions, spotify, result, *, today: dt.date, log=print,
                    err=_stderr) -> RunOutcome:
    """Turn a preview's picks into the real thing: the playlist, a run report and the learning log, as if the run
    hadn't been a preview. Nothing is picked again, so you get exactly what the preview showed.

    Refused when the preview found nothing, or when a playlist made today already has any of these artists (so
    nobody is recorded twice)."""
    if result is None or not getattr(result, "picks", None):
        return RunOutcome(code=1, message="There's no preview with artists to turn into a playlist.")
    try:
        feedback = load_feedback(paths, spotify, log)
    except LogUnreadable as e:
        err(f"Stopped: {e}")
        return RunOutcome(code=1, message=f"Stopped: {e}")
    day = today.isoformat()
    again = [pk.candidate.name for pk in result.picks
             if day in (feedback.data["artists"].get(pk.candidate.key) or {}).get("recommended", [])]
    if again:
        return RunOutcome(code=1, message=f"A playlist made today already has {', '.join(again[:3])}"
                                          f"{' and others' if len(again) > 3 else ''}, so this preview wasn't "
                                          "made into a playlist. Run a new preview to get fresh artists.")
    playlist_url, code = make_playlist(spotify, feedback, result, today, opts.public, err=err, test=opts.test)
    report = write_report(result, report_path(paths.reports, today, False), today, playlist_url, feedback)
    n_tracks = sum(len(pk.tracks) for pk in [*result.picks, *result.returning])
    log(f"Report: {report}")
    if playlist_url:
        log(f"Playlist: {playlist_url}")
    message = (f"Made your playlist: {len(result.picks)} new artists{_and_back(result)}, {n_tracks} tracks." if playlist_url and not code
               else "The playlist couldn't be made in full. The report says what happened.")
    return RunOutcome(code=code, report=report, playlist_url=playlist_url, picks=len(result.picks), tracks=n_tracks,
                      spotify_calls=spotify.calls, message=message, result=result)


# ---- helpers kept from scout.py (the command line imports them from here) --------------------------------

def _and_back(result) -> str:
    return f" and {len(result.returning)} returning" if result.returning else ""


def explain_no_picks(result) -> tuple[str, int]:
    """What to tell you when a run found no artists, and the exit code (2 = something went wrong)."""
    if result.spotify_blocked:
        quota = "request budget" in (result.stopped_early or "")
        return ("\nSpotify blocked further requests before any artist was found." + rate_limit_message(None, quota), 2)
    if result.stopped_early:
        return f"\nNo artists this time: {result.stopped_early}.", 2
    return ("\nNo artists made it through the filters. Try --include-unverified or a higher --max-listeners.", 0)


def make_playlist(spotify, feedback, result, today: dt.date, public: bool, err=_stderr,
                  test: bool = False) -> tuple[str | None, int]:
    """Create the playlist and add the tracks. Every Spotify failure is caught: the report is always
    written, with a note saying what went wrong, and only picks whose tracks really landed are recorded.
    In Test mode it's always private and named "[TEST] Scout: ...". Returns (playlist link or None, exit code)."""
    uris = [t["uri"] for artist in in_order(result) for t in artist.tracks]
    back = f" and {len(result.returning)} returning" if result.returning else ""
    names = ", ".join(pk.candidate.name for pk in result.picks[:4])
    try:
        playlist = spotify.create_playlist(
            playlist_name(f"Scout: {today:%b %d, %Y}", test),
            f"{len(result.picks)} new-to-you artists{back}, vetted for AI-generated music. Featuring {names} and more.",
            public=public and not test,
        )
    except SpotifyError as e:
        why = _spotify_failure(e)
        result.notices.insert(0, f"Spotify wouldn't create the playlist ({why}). Nothing was recorded, so these "
                                 f"artists can come up again")
        err(f"\nSpotify wouldn't create the playlist ({why}).")
        if isinstance(e, SpotifyRateLimited):
            err(rate_limit_message(e.retry_after, isinstance(e, SpotifyQuotaExceeded)))
        return None, 2
    playlist_url = (playlist.get("external_urls") or {}).get("spotify")
    exit_code, added, snapshot = 0, len(uris), None
    try:
        snapshot = spotify.add_items(playlist["id"], uris)
    except SpotifyError as e:
        added = getattr(e, "added", 0)
        why = _spotify_failure(e)
        state = "is empty: you can delete it" if added == 0 else f"has the first {added} of {len(uris)} tracks"
        result.notices.insert(0, f"Spotify created the playlist but refused the tracks ({why}). The playlist "
                                 f"{state}. Only artists whose tracks were added are recorded; the rest can come up again")
        err(f"\nSpotify refused the tracks ({why}); the playlist {state}.")
        if isinstance(e, SpotifyRateLimited):
            err(rate_limit_message(e.retry_after, isinstance(e, SpotifyQuotaExceeded)))
        exit_code = 2
    landed = set(uris[:added])
    recorded = [(pk.candidate.key, pk.candidate.name, pk.listeners, pk.tracks, pk.spotify_id)
                for pk in result.picks if pk.tracks and all(t["uri"] in landed for t in pk.tracks)]
    returned = [(r.key, r.kind, r.tracks) for r in result.returning if all(t["uri"] in landed for t in r.tracks)]
    if recorded or returned:
        feedback.record_playlist(playlist["id"], snapshot, today, recorded, returned)
        feedback.save()
    return playlist_url, exit_code


def _spotify_failure(e: Exception) -> str:
    if isinstance(e, SpotifyQuotaExceeded):
        return "request budget used up"
    if isinstance(e, SpotifyRateLimited):
        return "rate limit"
    return str(e)[:120]


def report_path(reports: Path, today: dt.date, dry_run: bool) -> Path:
    """scout-2026-12-09.md for a real run, scout-2026-12-09-preview.md for a dry run.
    A second run on the same day gets -2, -3..., so no report is ever overwritten."""
    base = f"scout-{today}" + ("-preview" if dry_run else "")
    path, n = reports / f"{base}.md", 2
    while path.exists():
        path, n = reports / f"{base}-{n}.md", n + 1
    return path


def rate_limit_message(retry_after: int | None, quota: bool = False) -> str:
    if quota:
        msg = ("\nSpotify's request budget (quota) for your developer account is used up.\n"
               "Since July 2026 all apps on one developer account share it, so another app of yours can use it up too.\n"
               "Spotify asks apps not to retry automatically: wait before running again.\n")
    else:
        msg = ("\nSpotify has temporarily blocked this app for making too many requests.\n"
               "Don't run the script again until the block ends: more requests can extend it.\n")
    if retry_after:
        until = dt.datetime.now() + dt.timedelta(seconds=retry_after)
        msg += f"Spotify asks to wait {retry_after / 3600:.1f} hours, until about {until:%A %I:%M %p}.\n"
    return msg
