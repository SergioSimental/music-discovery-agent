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
import sys
from pathlib import Path

from dotenv import load_dotenv

from music_scout.deezer import Deezer
from music_scout.feedback import FeedbackStore, parse_feedback_file
from music_scout.http import CachedClient
from music_scout.lastfm import LastFM
from music_scout.library import Library
from music_scout.musicbrainz import MusicBrainz
from music_scout.pipeline import Settings, run
from music_scout.report import write_report
from music_scout.spotify import Spotify, SpotifyRateLimited
from music_scout.util import norm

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


def read_text_file(path: Path, template: str) -> str:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(template, encoding="utf-8")
    return path.read_text(encoding="utf-8")


def main() -> int:
    load_dotenv(ROOT / ".env")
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
    )
    today = dt.date.today()

    legacy = DATA / "history.json"   # older versions kept only this; carried over once
    feedback = FeedbackStore(
        DATA / "scout_log.json",
        json.loads(legacy.read_text(encoding="utf-8")) if legacy.exists() else None,
    )

    if args.log_plays:
        try:
            played = {norm(n) for n in spotify.recent_artists()}
        except SpotifyRateLimited as e:
            print(rate_limit_message(e.retry_after), file=sys.stderr)
            return 2
        feedback.observe_recent(played, today)
        feedback.save()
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
        manual_plus=plus,
        manual_minus=minus,
    )
    library = Library(spotify, cache / "library.json", today, refresh=args.refresh_library)
    try:
        result = run(spotify, source, mb, settings, feedback.last_recommended(), today,
                     library=library, dates=dates, feedback=feedback)
    except SpotifyRateLimited as e:
        print(rate_limit_message(e.retry_after), file=sys.stderr)
        return 2
    finally:
        spotify.save_search_cache()
        feedback.save()   # what was learned from your library is kept even if the run stops

    if not result.picks:
        print("No artists made it through the filters. Try --include-unverified or a higher --max-listeners.")
        return 0

    playlist_url = None
    if result.spotify_blocked and not args.dry_run:
        print("\nSpotify blocked further requests, so no playlist was created this time.")
        print(rate_limit_message(None))
    elif not args.dry_run:
        uris = [t["uri"] for pick in result.picks for t in pick.tracks]
        names = ", ".join(pk.candidate.name for pk in result.picks[:4])
        try:
            playlist = spotify.create_playlist(
                f"Scout: {today:%b %d, %Y}",
                f"{len(result.picks)} new-to-you artists, vetted for AI-generated music. Featuring {names} and more.",
                public=args.public,
            )
            snapshot = spotify.add_items(playlist["id"], uris)
        except SpotifyRateLimited as e:
            print(rate_limit_message(e.retry_after), file=sys.stderr)
            return 2
        playlist_url = (playlist.get("external_urls") or {}).get("spotify")
        feedback.record_playlist(playlist["id"], snapshot, today, [
            (pk.candidate.key, pk.candidate.name, pk.listeners, [t["uri"] for t in pk.tracks]) for pk in result.picks
        ])
        feedback.save()

    report = write_report(result, ROOT / "reports" / f"scout-{today}.md", today, playlist_url, feedback)
    print(f"\n{len(result.picks)} artists, {sum(len(p.tracks) for p in result.picks)} tracks "
          f"({spotify.calls} Spotify requests).")
    print(f"Report: {report}")
    if playlist_url:
        print(f"Playlist: {playlist_url}")
    return 0


def rate_limit_message(retry_after: int | None) -> str:
    msg = ("\nSpotify has temporarily blocked this app for making too many requests.\n"
           "Don't run the script again until the block ends: more requests can extend it.\n")
    if retry_after:
        until = dt.datetime.now() + dt.timedelta(seconds=retry_after)
        msg += f"Spotify asks to wait {retry_after / 3600:.1f} hours, until about {until:%A %I:%M %p}.\n"
    return msg


if __name__ == "__main__":
    sys.exit(main())
