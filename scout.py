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
import getpass
import json
import os
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv

from music_scout.auth import SignInError, TokenStore
from music_scout.deezer import Deezer
from music_scout import safeio
from music_scout.feedback import FeedbackStore, LogUnreadable, parse_feedback_file
from music_scout.http import CachedClient
from music_scout.lastfm import LastFM
from music_scout.library import Library
from music_scout.musicbrainz import MusicBrainz
from music_scout.paths import MoveFailed, Paths, default_home, migrate_from_project
from music_scout.settings import AppSettings, client_id_problem, redirect_problem
from music_scout.sources import Discogs, Wikidata, Wikipedia
from music_scout.pipeline import Settings, run
from music_scout.report import write_report
from music_scout.spotify import Spotify, SpotifyError, SpotifyQuotaExceeded, SpotifyRateLimited
from music_scout.util import norm
from music_scout.vault import Vault

DISCOGS_KEY = "discogs-token"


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
                                          "(add it with --set-discogs-token, see README)")

ROOT = Path(__file__).resolve().parent   # the project folder: .env and the git checks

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


def read_text_file(path: Path, template: str) -> str:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(template, encoding="utf-8")
    return path.read_text(encoding="utf-8")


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
    load_dotenv(ROOT / ".env")   # first: it may set MUSIC_SCOUT_HOME
    paths = Paths(default_home())
    try:
        return _main(paths)
    except SignInError as e:
        print(f"\nStopped: {e}", file=sys.stderr)
        return 1
    finally:
        protect_private_files()   # .env, and any old folders left in the project
        paths.protect()           # the Spotify sign-in file is created during the run


def _main(paths: Paths) -> int:
    settings_file_existed = paths.settings.exists()
    app = AppSettings.load(paths.settings).with_env(os.environ)
    git_warning = private_files_warning(tracked_private_files())
    if git_warning:
        print(git_warning, file=sys.stderr)
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--artists", type=int, default=20, help="how many new artists to find (default 20)")
    p.add_argument("--tracks-per-artist", type=int, default=2)
    p.add_argument("--seeds", type=int, default=20, help="how many of your top artists to branch out from")
    p.add_argument("--max-listeners", type=int, default=None,
                   help="skip artists with more fans/listeners than this; 0 = no limit. If not set, the default "
                        "(1,000,000 Deezer fans) is gradually tuned to where your past hits sit")
    p.add_argument("--include-unverified", action="store_true",
                   help="also keep artists that couldn't be confirmed as human (marked in the report)")
    p.add_argument("--repeat-after-days", type=int, default=180,
                   help="don't recommend the same artist again within this many days")
    p.add_argument("--balance", type=int, default=60,
                   help="percent of the playlist reserved for artists found through your own top artists; "
                        "the rest is open to the best picks, usually learned from past hits (default 60)")
    p.add_argument("--lastfm-user", default=app.lastfm_username or None,
                   help="optional, Last.fm source only: also treat artists from your Last.fm history as already known")
    p.add_argument("--public", action="store_true", help="make the playlist public")
    p.add_argument("--dry-run", action="store_true", help="don't create a playlist, just write the report")
    p.add_argument("--refresh-library", action="store_true",
                   help="re-read your whole Spotify library instead of only what changed (happens every 30 days anyway)")
    p.add_argument("--log-plays", action="store_true",
                   help="only note which past Scout artists you played recently (1 Spotify request), then exit")
    p.add_argument("--sign-out", action="store_true",
                   help="forget your Spotify sign-in on this computer, then exit (the next run signs in again)")
    p.add_argument("--set-discogs-token", action="store_true",
                   help="save your Discogs token in the system's password store (asks for it), then exit; "
                        "enter nothing to remove it")
    p.add_argument("--where", action="store_true",
                   help="show the folder where Music Scout keeps your data, reports and settings, then exit")
    args = p.parse_args()

    if args.where:
        print(paths.home)
        return 0
    try:
        migrate_from_project(ROOT, paths)
    except MoveFailed as e:
        print(f"Stopped: couldn't move your data to {paths.home} ({e}). Nothing was changed; your data is still "
              f"in {ROOT}. Check there's free space and that the folder can be written, then run again.",
              file=sys.stderr)
        return 1
    paths.ensure()

    vault = Vault(paths.vault_fallback)
    if vault.fallback:
        print(f"Note: no system password store was found, so your sign-in is kept in {paths.vault_fallback} "
              "(readable by your account only).", file=sys.stderr)
    if args.set_discogs_token:
        return set_discogs_token(vault)

    if not app.spotify_client_id:
        print("Missing setting: SPOTIFY_CLIENT_ID (in .env, or settings.json in your Music Scout folder). "
              "See README.md.", file=sys.stderr)
        return 1
    if redirect_problem(app.redirect_uri):
        print(f"Stopped: {redirect_problem(app.redirect_uri)}", file=sys.stderr)
        return 1
    if client_id_problem(app.spotify_client_id):
        print(f"Note: {client_id_problem(app.spotify_client_id)}", file=sys.stderr)
    elif not settings_file_existed:
        app.save(paths.settings)   # no secrets: the Client ID, redirect address and other plain settings
    if os.getenv("SPOTIFY_CLIENT_SECRET"):
        print("Note: SPOTIFY_CLIENT_SECRET in .env is no longer used (sign-in now needs only the Client ID). "
              "You can delete that line.", file=sys.stderr)
    if app.user_agent:
        os.environ.setdefault("MUSIC_SCOUT_USER_AGENT", app.user_agent)

    DATA, cache = paths.data, paths.cache
    old_sign_in = cache / "spotify_token.json"   # made by older versions; can't be used without the secret
    tokens = TokenStore(vault, app.spotify_client_id)
    if args.sign_out:
        tokens.clear()
        old_sign_in.unlink(missing_ok=True)
        print("Signed out of Spotify on this computer. The next run opens your browser to sign in again.")
        return 0
    spotify = Spotify(
        app.spotify_client_id,
        app.redirect_uri,
        tokens,
        search_cache=str(cache / "spotify_searches.json"),
        public=args.public,
    )
    try:
        if not spotify.signed_in():
            if old_sign_in.exists():
                print("Music Scout now signs in without the client secret, so you need to sign in to Spotify once "
                      "more.")
            spotify.sign_in()
            print("Signed in to Spotify.")
    except SpotifyError as e:
        print(f"Stopped: couldn't check your Spotify sign-in ({e}). Check your internet connection and try again.",
              file=sys.stderr)
        return 2
    old_sign_in.unlink(missing_ok=True)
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
    filled = feedback.backfill_spotify_ids(paths.reports, spotify._searches)
    if filled:
        print(f"Filled in the Spotify id of {filled} past picks (from your reports and cached searches).")
    # Past Scout tracks recorded before titles were saved: fill them in, so the same song isn't picked twice.
    titled = feedback.backfill_track_details(paths.reports, spotify._searches)
    if titled:
        print(f"Filled in the title of {titled} past Scout tracks (from your cached searches and reports).")
    if filled or titled:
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

    extra_known = tuple(
        line.strip() for line in read_text_file(DATA / "known_artists.txt", KNOWN_TEMPLATE).splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )
    plus, minus = parse_feedback_file(read_text_file(DATA / "feedback.txt", FEEDBACK_TEMPLATE))

    settings = Settings(
        n_seeds=args.seeds,
        n_artists=args.artists,
        tracks_per_artist=args.tracks_per_artist,
        max_listeners=source.default_max_audience if args.max_listeners is None else (args.max_listeners or None),
        adapt_max_listeners=args.max_listeners is None,
        include_unverified=args.include_unverified,
        repeat_after_days=args.repeat_after_days,
        lastfm_user=args.lastfm_user if source.name == "Last.fm" else None,
        extra_known=extra_known,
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
    extra = ExtraSources(cache, os.getenv("DISCOGS_TOKEN") or vault.get(DISCOGS_KEY))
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

    report = write_report(result, report_path(paths.reports, today, args.dry_run), today, playlist_url, feedback)
    print(f"\n{len(result.picks)} artists, {sum(len(p.tracks) for p in result.picks)} tracks "
          f"({spotify.calls} Spotify requests).")
    print(f"Report: {report}")
    if playlist_url:
        print(f"Playlist: {playlist_url}")
    return exit_code


def set_discogs_token(vault, ask=getpass.getpass) -> int:
    """Ask for the Discogs token without showing it, and keep it in the password store."""
    try:
        token = ask("Discogs token (from discogs.com > Settings > Developers; nothing to remove it): ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\nNothing changed.")
        return 1
    if not token:
        vault.delete(DISCOGS_KEY)
        print("Discogs token removed.")
    elif not token.isascii() or not token.isprintable() or " " in token or len(token) > 200:
        print("That doesn't look like a Discogs token (it's one word of letters and numbers). Nothing changed.",
              file=sys.stderr)
        return 1
    else:
        vault.set(DISCOGS_KEY, token)
        print("Discogs token saved in the system's password store." if not vault.fallback
              else "Discogs token saved (readable by your account only).")
    if os.getenv("DISCOGS_TOKEN"):
        print("Note: DISCOGS_TOKEN in .env still wins over the saved token. Delete that line to use the saved one.")
    return 0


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
    uris = [t["uri"] for pick in result.picks for t in pick.tracks]
    names = ", ".join(pk.candidate.name for pk in result.picks[:4])
    try:
        playlist = spotify.create_playlist(
            f"Scout: {today:%b %d, %Y}",
            f"{len(result.picks)} new-to-you artists, vetted for AI-generated music. Featuring {names} and more.",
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
    if recorded:
        feedback.record_playlist(playlist["id"], snapshot, today, recorded)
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


if __name__ == "__main__":
    sys.exit(main())
