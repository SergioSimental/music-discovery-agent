#!/usr/bin/env python3
"""Music Scout: finds new-to-you artists near your Spotify taste, filters out AI-generated acts,
learns from what you do with its playlists, and drops the results into a fresh Spotify playlist
plus a report explaining each pick.

    python scout.py --dry-run         # see what it would pick, no playlist created
    python scout.py                   # create the playlist
    python scout.py --log-plays       # 1 Spotify request: note which Scout artists you played (run daily)
    python scout.py --test            # Test mode: separate data and sign-in; asks before making a playlist
"""
from __future__ import annotations

import argparse
import datetime as dt
import getpass
import os
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv

from music_scout.auth import SignInError, TokenStore
from music_scout import safeio, testmode
from music_scout.feedback import LogUnreadable
from music_scout.paths import MoveFailed, Paths, default_home, migrate_from_project
from music_scout.runner import (DISCOGS_KEY, FEEDBACK_TEMPLATE, KNOWN_TEMPLATE, ExtraSources, RunBusy,  # noqa: F401
                                RunOptions, build_services, ensure_signed_in, execute, explain_no_picks,
                                load_feedback, log_recent_plays, make_playlist, rate_limit_message, read_text_file,
                                report_path, run_lock)
from music_scout.settings import AppSettings, client_id_problem, redirect_problem
from music_scout.spotify import Spotify, SpotifyError, SpotifyQuotaExceeded, SpotifyRateLimited
from music_scout.vault import Vault

ROOT = Path(__file__).resolve().parent   # the project folder: .env and the git checks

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


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    protect_private_files()
    if testmode.wants_test(argv):
        paths, _live = testmode.start(ROOT)   # .env isn't loaded: Test mode starts from nothing
        print(f"TEST MODE: using {paths.home}. Your real (Live) data and sign-in aren't touched.", file=sys.stderr)
    else:
        load_dotenv(ROOT / ".env")   # first: it may set MUSIC_SCOUT_HOME
        paths = Paths(default_home())
    try:
        return _main(paths, argv)
    except SignInError as e:
        print(f"\nStopped: {e}", file=sys.stderr)
        return 1
    finally:
        protect_private_files()   # .env, and any old folders left in the project
        paths.protect()           # the Spotify sign-in file is created during the run


def _main(paths: Paths, argv=None) -> int:
    settings_file_existed = paths.settings.exists()
    app = AppSettings.load(paths.settings).with_env(os.environ)
    git_warning = private_files_warning(tracked_private_files())
    if git_warning:
        print(git_warning, file=sys.stderr)
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--artists", type=int, default=15, help="how many new artists to find (default 15)")
    p.add_argument("--tracks-per-artist", type=int, default=2)
    p.add_argument("--returning", type=int, default=5,
                   help="how many artists you've had before come back with other songs (default 5, 0 = none); "
                        "new artists take the places nobody comes back for")
    p.add_argument("--returning-tracks", type=int, default=2)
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
    p.add_argument("--test", action="store_true",
                   help="Test mode: a separate folder and Spotify sign-in, .env ignored, nothing shared with your "
                        "real setup. Asks before making a playlist, which is private and named [TEST]")
    p.add_argument("--playlist", action="store_true",
                   help="with --test: make the [TEST] playlist without asking")
    args = p.parse_args(argv)

    if args.where:
        print(paths.home)
        return 0
    if args.playlist and not paths.test:
        print("Note: --playlist only matters with --test; a normal run always makes the playlist.", file=sys.stderr)
    try:
        if not paths.test:   # Test mode never takes over the project folder's old data
            migrate_from_project(ROOT, paths)
    except MoveFailed as e:
        print(f"Stopped: couldn't move your data to {paths.home} ({e}). Nothing was changed; your data is still "
              f"in {ROOT}. Check there's free space and that the folder can be written, then run again.",
              file=sys.stderr)
        return 1
    paths.ensure()

    vault = Vault(paths.vault_fallback, service=paths.vault_service)
    if vault.fallback:
        print(f"Note: no system password store was found, so your sign-in is kept in {paths.vault_fallback} "
              "(readable by your account only).", file=sys.stderr)
    if args.set_discogs_token:
        return set_discogs_token(vault)

    if not app.spotify_client_id and paths.test:
        print("Test mode has no Spotify Client ID yet. Set it up in the app with  python -m music_scout.app --test\n"
              "(the setup wizard opens), or use Settings > Copy my Live data into Test there.", file=sys.stderr)
        return 1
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

    cache = paths.cache
    tokens = TokenStore(vault, app.spotify_client_id)
    if args.sign_out:
        tokens.clear()
        (cache / "spotify_token.json").unlink(missing_ok=True)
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
        ensure_signed_in(spotify, cache)
    except SpotifyError as e:
        print(f"Stopped: couldn't check your Spotify sign-in ({e}). Check your internet connection and try again.",
              file=sys.stderr)
        return 2
    dry_run = args.dry_run
    if paths.test and not dry_run and not args.log_plays:
        dry_run = not want_test_playlist(args.playlist)
    today = dt.date.today()
    try:
        with run_lock(paths):
            if args.log_plays:
                return log_plays(paths, spotify, today)
            services = build_services(paths, vault)
            opts = RunOptions(
                artists=args.artists, tracks_per_artist=args.tracks_per_artist,
                returning=args.returning, returning_tracks=args.returning_tracks, seeds=args.seeds,
                max_listeners=args.max_listeners, include_unverified=args.include_unverified,
                repeat_after_days=args.repeat_after_days, balance=args.balance, lastfm_user=args.lastfm_user,
                public=args.public, dry_run=dry_run, refresh_library=args.refresh_library, test=paths.test,
            )
            outcome = execute(paths, opts, spotify, services, today=today,
                              notices=(git_warning,) if git_warning else ())
    except RunBusy as e:
        print(f"Stopped: {e}.", file=sys.stderr)
        return 1
    return outcome.code


def want_test_playlist(given: bool, ask=input, interactive=None) -> bool:
    """Test mode asks every time before making a real playlist on your account. Without a terminal to ask
    in (a scheduled run, say), it doesn't make one unless --playlist says so."""
    if given:
        return True
    if interactive is None:
        interactive = sys.stdin is not None and sys.stdin.isatty()
    if not interactive:
        print("Test mode: no playlist this time, just the report (add --playlist to make one).", file=sys.stderr)
        return False
    try:
        answer = ask("Test mode: make a real playlist on your Spotify account? It'll be private and named "
                     "\"[TEST] Scout: ...\". [y/N] ")
    except (EOFError, KeyboardInterrupt):
        answer = ""
    yes = answer.strip().lower() in ("y", "yes")
    if not yes:
        print("No playlist this time, just the report.", file=sys.stderr)
    return yes


def log_plays(paths: Paths, spotify, today: dt.date) -> int:
    """--log-plays: 1 Spotify request, notes which past Scout artists you played recently."""
    try:
        scouted = log_recent_plays(paths, spotify, today)
    except LogUnreadable as e:
        print(f"Stopped: {e}", file=sys.stderr)
        return 1
    except SpotifyRateLimited as e:
        print(rate_limit_message(e.retry_after, isinstance(e, SpotifyQuotaExceeded)), file=sys.stderr)
        return 2
    print(f"Logged recent plays. Scout artists you played: {', '.join(scouted) or 'none'}.")
    return 0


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


if __name__ == "__main__":
    sys.exit(main())
