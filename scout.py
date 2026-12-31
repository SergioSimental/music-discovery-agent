#!/usr/bin/env python3
"""Music Scout: finds new-to-you artists near your Spotify taste, filters out AI-generated acts,
learns from what you do with its playlists, and drops the results into a fresh Spotify playlist
plus a report explaining each pick.

    python scout.py --dry-run         # see what it would pick, no playlist created
    python scout.py                   # create the playlist
    python scout.py --log-plays       # 1 Spotify request: note which Scout artists you played (run daily)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv

from music_scout.deezer import Deezer
from music_scout import safeio
from music_scout.feedback import FeedbackStore, LogUnreadable, parse_feedback_file
from music_scout.http import CachedClient
from music_scout.lastfm import LastFM
from music_scout.library import Library
from music_scout.musicbrainz import MusicBrainz
from music_scout.sources import Discogs, Wikidata, Wikipedia
from music_scout.pipeline import Settings, in_order, run
from music_scout.report import write_report
from music_scout.spotify import Spotify, SpotifyError, SpotifyQuotaExceeded, SpotifyRateLimited
from music_scout.util import norm


class ExtraSources:
    """Wikidata, Wikipedia and Discogs: extra evidence for the AI check."""
    def __init__(self, cache: Path):
        week2 = 24 * 14
        self.wikidata = Wikidata(CachedClient(cache / "wikidata", min_interval=0.2, ttl_hours=week2))
        self.wikipedia = Wikipedia(CachedClient(cache / "wikipedia", min_interval=0.2, ttl_hours=week2))
        token = os.getenv("DISCOGS_TOKEN")
        # Discogs only shares release lists with a (free) account token; without one it refuses every
        # request, so it isn't asked at all. With a token it allows 60 requests a minute.
        self.discogs = Discogs(CachedClient(cache / "discogs", min_interval=1.1, ttl_hours=week2,
                                            headers={"Authorization": f"Discogs token={token}"})) if token else None
        self.notice = None if token else ("Discogs wasn't checked: it needs a free token "
                                          "(DISCOGS_TOKEN in .env, see README)")

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"

KNOWN_TEMPLATE = (
    "# Artists Music Scout should never recommend, one per line.\n"
    "# Use it for artists you already know but haven't saved on Spotify.\n"
)
FEEDBACK_TEMPLATE = (
    "# Tell Music Scout what you think of artists, one per line:\n"
    "#   + Artist Name    you like them: they become a starting point for finding more\n"
    "#   - Artist Name    you don't: never recommended again, similar artists ranked a bit lower\n"
    "# Delete a line to take it back.\n"
)
GENRE_TEMPLATE = (
    "# Genres you want more or less of among new artists, one per line:\n"
    "#   + Cumbia        one or two more artists each time\n"
    "#   - Indie rock    these artists move down, but a very good match can still get in\n"
    "# Delete a line to go back to normal. While there are any, a run takes a few minutes longer.\n"
)
STOP_SIMILAR_TEMPLATE = (
    "# Artists Music Scout shouldn't start from, one per line: it won't look for artists similar to them.\n"
    "# You can still like and play them. Delete a line to undo it.\n"
)


def read_text_file(path: Path, template: str) -> str:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(template, encoding="utf-8")
    return path.read_text(encoding="utf-8-sig")   # Notepad may add a byte-order mark


def read_names(path: Path, template: str) -> tuple[str, ...]:
    """One artist per line; lines starting with # are comments."""
    lines = (line.strip() for line in read_text_file(path, template).splitlines())
    return tuple(line for line in lines if line and not line.startswith("#"))


# Files that hold secrets (your Spotify sign-in, app secret, Discogs token) or your listening history.
PRIVATE_PATHS = (".env", ".cache", "data", "reports")


def tracked_private_files(root: Path = ROOT, run=subprocess.run) -> list[str]:
    """Private files that git is tracking, i.e. that would be pushed to GitHub with the next push.
    Empty if this isn't a git repository or git isn't installed."""
    if not (root / ".git").exists():
        return []
    try:
        out = run(["git", "ls-files", "--", *PRIVATE_PATHS], cwd=root, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    return [line for line in out.stdout.splitlines() if line.strip()] if out.returncode == 0 else []


def private_files_warning(files: list[str]) -> str | None:
    if not files:
        return None
    shown = ", ".join(files[:5]) + (f" and {len(files) - 5} more" if len(files) > 5 else "")
    return ("Warning: git is tracking private files (" + shown + "). They hold secrets or your listening history "
            "and would go to GitHub with your next push. Stop tracking them with: git rm -r --cached "
            + " ".join(PRIVATE_PATHS) + " (your files stay on disk), then commit. If they were ever pushed, "
            "reset the secrets: see \"Keeping your keys safe\" in the README.")


def protect_private_files(root: Path = ROOT) -> None:
    """macOS/Linux: owner-only access to your keys, Spotify sign-in, listening history and reports."""
    for rel in (".env", ".cache", "data", "reports"):
        path = root / rel
        safeio.make_private(path)
        if path.is_dir():
            for f in path.rglob("*"):
                safeio.make_private(f)


def main() -> int:
    protect_private_files()
    try:
        return _main()
    finally:
        protect_private_files()   # the Spotify sign-in file is created during the run


def _main() -> int:
    load_dotenv(ROOT / ".env")
    git_warning = private_files_warning(tracked_private_files())
    if git_warning:
        print(git_warning, file=sys.stderr)
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--artists", type=int, default=15, help="how many new artists to find (default 15)")
    p.add_argument("--tracks-per-artist", type=int, default=2, help="tracks per new artist (default 2)")
    p.add_argument("--returning", type=int, default=5,
                   help="how many artists you've had before come back with other songs (default 5, 0 = none); "
                        "new artists take the places nobody comes back for")
    p.add_argument("--returning-tracks", type=int, default=2, help="tracks per returning artist (default 2)")
    p.add_argument("--seeds", type=int, default=20, help="how many of your top artists to branch out from")
    p.add_argument("--max-listeners", type=int, default=None,
                   help="skip artists with more fans/listeners than this; 0 = no limit "
                        "(default 500,000 Deezer fans)")
    p.add_argument("--include-unverified", action="store_true",
                   help="also keep artists that couldn't be confirmed as human (marked in the report)")
    p.add_argument("--repeat-after-days", type=int, default=180,
                   help="don't recommend the same artist again within this many days")
    p.add_argument("--balance", type=int, default=60,
                   help="percent of the playlist reserved for artists found through your own top artists; "
                        "the rest is open to the best picks, usually learned from past hits (default 60)")
    p.add_argument("--lastfm-user", default=os.getenv("LASTFM_USERNAME") or None,
                   help="optional, Last.fm source only: also treat artists from your Last.fm history as already known")
    p.add_argument("--public", action="store_true", help="make the playlist public")
    p.add_argument("--dry-run", action="store_true", help="don't create a playlist, just write the report")
    p.add_argument("--refresh-library", action="store_true",
                   help="re-read your whole Spotify library instead of only what changed (happens every 30 days anyway)")
    p.add_argument("--log-plays", action="store_true",
                   help="only note which past Scout artists you played recently (1 Spotify request), then exit")
    args = p.parse_args()

    missing = [k for k in ("SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET") if not os.getenv(k)]
    if missing:
        print(f"Missing settings in .env: {', '.join(missing)}. See README.md.", file=sys.stderr)
        return 1

    cache = ROOT / ".cache"
    cache.mkdir(parents=True, exist_ok=True)
    spotify = Spotify(
        os.environ["SPOTIFY_CLIENT_ID"],
        os.environ["SPOTIFY_CLIENT_SECRET"],
        os.getenv("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8888/callback"),
        str(cache / "spotify_token.json"),
        search_cache=str(cache / "spotify_searches.json"),
        public=args.public,
    )
    today = dt.date.today()

    legacy = DATA / "history.json"   # older versions kept only this; carried over once
    try:
        feedback = FeedbackStore(DATA / "scout_log.json", safeio.read_json(legacy) if legacy.exists() else None)
    except LogUnreadable as e:
        print(f"Stopped: {e}", file=sys.stderr)
        return 1
    if feedback.recovered:
        print(f"Note: {feedback.recovered}")
    # Past picks recorded before Spotify ids were saved: fill them in from reports and cached searches.
    filled = feedback.backfill_spotify_ids(ROOT / "reports", spotify._searches)
    if filled:
        print(f"Filled in the Spotify id of {filled} past picks (from your reports and cached searches).")
    # Past Scout tracks recorded before titles were saved: fill them in, so the same song isn't picked twice.
    titled = feedback.backfill_track_details(ROOT / "reports", spotify._searches)
    if titled:
        print(f"Filled in the title of {titled} past Scout tracks (from your cached searches and reports).")
    # A playlist whose picks are in the log but which itself isn't (an early run): put it back from its report.
    adopted = feedback.adopt_missing_playlists(ROOT / "reports")
    for day in adopted:
        print(f"Added your {day:%b} {day.day} playlist to the learning log from its report: it was missing, so "
              "its likes and removed tracks were never checked. From now on they are.")
    if filled or titled or adopted:
        feedback.save()

    if args.log_plays:
        try:
            plays = spotify.recent_plays()
        except SpotifyRateLimited as e:
            print(rate_limit_message(e.retry_after, isinstance(e, SpotifyQuotaExceeded)), file=sys.stderr)
            return 2
        feedback.observe_plays(plays, feedback.scout_playlist_ids(), today)
        feedback.save()
        played = {norm(a) for p in plays for a in p["artists"]}
        scouted = [a["name"] for k, a in feedback.data["artists"].items() if k in played and a["recommended"]]
        print(f"Logged recent plays. Scout artists you played: {', '.join(scouted) or 'none'}.")
        return 0

    if os.getenv("LASTFM_API_KEY"):
        source = LastFM(os.environ["LASTFM_API_KEY"], CachedClient(cache / "lastfm", min_interval=0.25))
    else:
        source = Deezer(CachedClient(cache / "deezer", min_interval=0.12))
    print(f"Discovery source: {source.name}")
    # Release dates for the AI check always come from Deezer: free, and it spares Spotify's limits.
    dates = source if isinstance(source, Deezer) else Deezer(CachedClient(cache / "deezer", min_interval=0.12))
    mb = MusicBrainz(CachedClient(cache / "musicbrainz", min_interval=1.1, ttl_hours=24 * 14))

    extra_known = read_names(DATA / "known_artists.txt", KNOWN_TEMPLATE)
    stop_similar = read_names(DATA / "stop_similar.txt", STOP_SIMILAR_TEMPLATE)
    plus, minus = parse_feedback_file(read_text_file(DATA / "feedback.txt", FEEDBACK_TEMPLATE))
    more, less = parse_feedback_file(read_text_file(DATA / "genres.txt", GENRE_TEMPLATE))

    settings = Settings(
        n_seeds=args.seeds,
        n_artists=args.artists,
        tracks_per_artist=args.tracks_per_artist,
        returning=max(0, args.returning),
        returning_tracks=max(1, args.returning_tracks),
        max_listeners=source.default_max_audience if args.max_listeners is None else (args.max_listeners or None),
        include_unverified=args.include_unverified,
        repeat_after_days=args.repeat_after_days,
        lastfm_user=args.lastfm_user if source.name == "Last.fm" else None,
        extra_known=extra_known,
        stop_similar=stop_similar,
        more_genres=more,
        less_genres=less,
        genre_cache=cache,
        preview=args.dry_run,
        manual_plus=plus,
        manual_minus=minus,
        balance=min(max(args.balance, 0), 100) / 100,
    )
    verdicts_path = cache / "verdicts.json"
    verdicts = safeio.read_json(verdicts_path, default={})   # unreadable: start over, it's only a cache
    if not isinstance(verdicts, dict):
        verdicts = {}
    library = Library(spotify, cache / "library.json", today, refresh=args.refresh_library)
    extra = ExtraSources(cache)
    if extra.notice:
        print(f"Note: {extra.notice}.")
    try:
        result = run(spotify, source, mb, settings, feedback.last_recommended(), today,
                     library=library, dates=dates, feedback=feedback, extra=extra, verdicts=verdicts)
    except SpotifyRateLimited as e:
        print(rate_limit_message(e.retry_after, isinstance(e, SpotifyQuotaExceeded)), file=sys.stderr)
        return 2
    finally:
        spotify.save_search_cache()
        feedback.save()   # what was learned from your library is kept even if the run stops
        safeio.write_json(verdicts_path, verdicts)

    if extra.notice:
        result.notices.insert(0, extra.notice)
    if feedback.recovered:
        result.notices.insert(0, feedback.recovered)
    if git_warning:
        result.notices.insert(0, git_warning)

    exit_code = 0
    playlist_url = None
    quota = "request budget" in (result.stopped_early or "")
    if not result.picks:
        # Say why, and keep the report: it holds every artist that was filtered or skipped.
        message, exit_code = explain_no_picks(result)
        print(message)
    elif result.spotify_blocked and not args.dry_run:
        print("\nSpotify blocked further requests, so no playlist was created this time.")
        print(rate_limit_message(None, quota))
        exit_code = 2
    elif not args.dry_run:
        playlist_url, exit_code = make_playlist(spotify, feedback, result, today, args.public)

    report = write_report(result, report_path(today, args.dry_run), today, playlist_url, feedback)
    n_tracks = sum(len(p.tracks) for p in [*result.picks, *result.returning])
    print(f"\n{len(result.picks)} artists{and_back(result)}, {n_tracks} tracks "
          f"({spotify.calls} Spotify requests).")
    print(f"Report: {report}")
    if playlist_url:
        print(f"Playlist: {playlist_url}")
    return exit_code


def and_back(result) -> str:
    return f" and {len(result.returning)} returning" if result.returning else ""


def explain_no_picks(result) -> tuple[str, int]:
    """What to tell you when a run found no artists, and the exit code (2 = something went wrong)."""
    if result.spotify_blocked:
        quota = "request budget" in (result.stopped_early or "")
        return ("\nSpotify blocked further requests before any artist was found." + rate_limit_message(None, quota), 2)
    if result.stopped_early:
        return f"\nNo artists this time: {result.stopped_early}.", 2
    return ("\nNo artists made it through the filters. Try --include-unverified or a higher --max-listeners.", 0)


def make_playlist(spotify, feedback, result, today: dt.date, public: bool) -> tuple[str | None, int]:
    """Create the playlist and add the tracks. Every Spotify failure is caught: the report is always
    written, with a note saying what went wrong, and only picks whose tracks really landed are recorded.
    Returns (playlist link or None, exit code)."""
    uris = [t["uri"] for artist in in_order(result) for t in artist.tracks]
    names = ", ".join(pk.candidate.name for pk in result.picks[:4])
    try:
        playlist = spotify.create_playlist(
            f"Scout: {today:%b %d, %Y}",
            f"{len(result.picks)} new-to-you artists{and_back(result)}, vetted for AI-generated music. Featuring {names} and more.",
            public=public,
        )
    except SpotifyError as e:
        why = _spotify_failure(e)
        result.notices.insert(0, f"Spotify wouldn't create the playlist ({why}). Nothing was recorded, so these "
                                 f"artists can come up again")
        print(f"\nSpotify wouldn't create the playlist ({why}).", file=sys.stderr)
        if isinstance(e, SpotifyRateLimited):
            print(rate_limit_message(e.retry_after, isinstance(e, SpotifyQuotaExceeded)), file=sys.stderr)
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
        print(f"\nSpotify refused the tracks ({why}); the playlist {state}.", file=sys.stderr)
        if isinstance(e, SpotifyRateLimited):
            print(rate_limit_message(e.retry_after, isinstance(e, SpotifyQuotaExceeded)), file=sys.stderr)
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


def report_path(today: dt.date, dry_run: bool) -> Path:
    """scout-2026-12-09.md for a real run, scout-2026-12-09-preview.md for a dry run.
    A second run on the same day gets -2, -3..., so no report is ever overwritten."""
    base = f"scout-{today}" + ("-preview" if dry_run else "")
    path, n = ROOT / "reports" / f"{base}.md", 2
    while path.exists():
        path, n = ROOT / "reports" / f"{base}-{n}.md", n + 1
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


if __name__ == "__main__":
    sys.exit(main())
