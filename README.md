# Music Scout

A discovery agent for Spotify listeners. It reads your listening taste, branches out to artists
you haven't heard, checks that each one is a real human act rather than an AI content farm, and
drops the results into a new private Spotify playlist. It learns from what you do with each
playlist (follows, likes, saves, removals, plays) and writes a report explaining every pick.

```
Spotify (your top artists + saved tracks)
   -> learn from earlier Scout playlists: what you followed, liked, saved, played or removed
   -> Deezer "related artists" from your top 20 + past discoveries you liked
      (discovery: Spotify's own API no longer allows this)
   -> rank: closeness to your taste, boosted near past hits, lowered near past misses
   -> drop anything you already know: liked songs, saved albums, followed artists,
      your own playlists, recently played, plus data/known_artists.txt
   -> drop anything recommended in the last 180 days
   -> vet each candidate: MusicBrainz history and links, Deezer release pace and fan count
   -> one Spotify search per artist that passes -> 2 tracks each
   -> new Spotify playlist + reports/scout-DATE.md
```

Deezer is used by default because its catalogue API is free and needs no account or key.
Last.fm is an optional upgrade (see "Using Last.fm instead" below).

## What you need

- **Spotify Premium** on the account that owns the developer app. Spotify has required this for
  developer-mode apps since February 2026. You can also have only one developer-mode app, with up
  to 5 users.
- **Python 3.10+**
- Nothing else. Deezer and MusicBrainz need no account.

## Setup (about 10 minutes)

1. **Python 3.10+**, then:
   ```
   python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   ```
2. **Spotify app.** Go to https://developer.spotify.com/dashboard and create an app.
   - Redirect URI: `http://127.0.0.1:8888/callback` (Spotify requires `127.0.0.1`, not `localhost`)
   - API: tick **Web API**
   - Copy the Client ID and Client Secret.
   - New apps run in development mode. If you get 403 errors, add your own Spotify account under
     the app's **User Management** tab.
3. Copy `.env.example` to `.env` and fill in the two Spotify values. On Windows PowerShell:
   `copy .env.example .env` then `notepad .env`. Make sure the file is named `.env`, not `.env.txt`.

## Run it

```
python scout.py --dry-run     # first run: opens a browser to log in to Spotify, writes only a report
python scout.py               # creates the playlist
```

The first run is slow (several minutes): it reads your whole Spotify library, and MusicBrainz allows
1 request per second. After that, the script remembers your library in `.cache/library.json` and only
reads what changed: new liked songs and saved albums, and playlists you edited. If you unliked
something, that list is re-read in full, so the picture stays complete. Every 30 days, or with
`--refresh-library`, it re-reads everything.

### Spotify's request limits

Spotify's developer-mode limits are strict. An app that makes too many requests can be blocked for
about 24 hours. The script is built to stay well under them: it vets artists using Deezer and
MusicBrainz only, and contacts Spotify just to read your library (cached), to run one search per
recommended artist, and to create the playlist. A typical later run uses around 30–60 Spotify requests;
the count is printed at the end.

If Spotify blocks the app anyway, the script stops and tells you how long to wait. Don't run it again
before then, because further requests can extend the block.

Useful options:

| Option | What it does |
|---|---|
| `--artists 30` | how many new artists (default 20) |
| `--tracks-per-artist 1` | tracks per artist (default 2) |
| `--max-listeners 100000` | lower = more underground. `0` = no limit (default 1,000,000 Deezer fans) |
| `--include-unverified` | keep artists it couldn't confirm either way (flagged in the report) |
| `--lastfm-user NAME` | Last.fm source only: also skip artists from your Last.fm history |
| `--repeat-after-days 90` | when an artist can come back (default 180) |
| `--refresh-library` | re-read your whole Spotify library instead of only what changed |
| `--log-plays` | only note which past Scout artists you played (1 Spotify request). See below. |

### Make it weekly

macOS/Linux, `crontab -e`, Mondays at 8:10:
```
10 8 * * 1 cd /path/to/music-scout && .venv/bin/python scout.py >> scout.log 2>&1
```
Run it once by hand first so the Spotify login is saved.

On Windows, open PowerShell and create a weekly task (Mondays 8:10):
```
schtasks /create /tn "Music Scout" /sc weekly /d MON /st 08:10 /tr "cmd /c cd /d C:\path\to\music-scout && .venv\Scripts\python scout.py >> scout.log 2>&1"
```

Optionally, a daily play log makes the learning much better (see "How it learns from you"):
```
schtasks /create /tn "Music Scout plays" /sc daily /st 21:10 /tr "cmd /c cd /d C:\path\to\music-scout && .venv\Scripts\python scout.py --log-plays >> scout.log 2>&1"
```

## How it learns from you

Every artist it recommends is remembered in `data/scout_log.json`. Each run checks what you did:

| What you did | Points |
|---|---|
| Followed the artist, or saved one of their albums | +4 |
| `+ Artist` in `data/feedback.txt` | +4 |
| Liked any of their tracks, or added them to one of your playlists | +3 |
| They're in your top artists of the last 4 weeks | +3 |
| Played them (each day seen in your recent plays, up to 5 days) | +1 |
| **Removed one of their tracks from a Scout playlist** | **−3, and never recommended again** |
| `- Artist` in `data/feedback.txt` | −3, and never recommended again |
| Unliked a track you'd liked | −1 |
| No reaction at all 4 weeks after the recommendation | −0.5 |

Points fade over time (worth half after 90 days), so your current taste counts most. The total is
the artist's **affinity**: 2 or more is a **hit**, −0.5 or less is a **miss**. Then:

- **Hits become extra starting points** (up to 10), next to your top artists. A discovery you liked
  leads to more music near it.
- **Candidates near hits rank higher, candidates near misses a little lower:**
  `rank × (1 + 0.15 × hits nearby − 0.10 × misses nearby)`. "Nearby" means on the same Deezer
  related-artist lists.
- **The mainstream cutoff tunes itself.** Once you have 5 or more hits, it moves to 3× the fan count
  of your bigger hits (between 50,000 and 1,000,000), unless you set `--max-listeners` yourself.
- The report shows how each recent Scout playlist did, which hits it learned from, and the
  adjustment applied to each pick.

**Removing a track is the fastest way to teach it.** Spotify doesn't tell apps what you skipped,
but the script knows exactly what it put in each Scout playlist, so a removal is a clear "no."
Deleting a whole Scout playlist is *not* counted against its artists. It just stops being tracked.

**Plays:** Spotify only shows the last 50 songs you played, so a weekly run misses most of your
listening. The optional daily `--log-plays` task (one request) fills that gap.

**`data/feedback.txt`:** for artists you have an opinion about outside Spotify. One per line,
`+ Artist` or `- Artist`. Delete a line to take it back. A `+` artist is never recommended to you
(you already know them) but becomes a starting point.

It needs a few weeks of real playlists before there's much to learn from, so early runs behave like
before.

## Artists you already know

Before recommending anything, the script reads your liked songs, saved albums, followed artists,
the playlists you own and your last 50 plays, and skips every artist in them. It prints how many
artists it found in each.

Spotify only shows a script the contents of playlists you created yourself, not ones you follow.
For artists you know from anywhere else, add them to `data/known_artists.txt`, one per line.
The file is created on the first run.

## What's saved where

| File | What it is | Safe to delete? |
|---|---|---|
| `.cache/spotify_token.json` | Your Spotify login | Yes: you'll log in again |
| `.cache/library.json` | Your library, so only changes are read | Yes: the next run re-reads everything |
| `.cache/spotify_searches.json` | Spotify track searches, kept 14 days | Yes |
| `.cache/deezer/`, `.cache/musicbrainz/` | Deezer (3 days) and MusicBrainz (14 days) answers | Yes |
| `data/scout_log.json` | Every recommendation and your reactions: the learning memory | **No**: it forgets what it learned |
| `data/feedback.txt`, `data/known_artists.txt` | Your own lists | Only if you want to clear them |

## How the AI filter works

Each candidate gets points, and every point appears in the report:

- **+** in MusicBrainz, active before 2023, release history before 2023, links to independent sites
  (Bandcamp, Discogs, Wikidata, Songkick...), a real audience (Deezer fans).
- With the Last.fm source only: **dropped immediately** if its Last.fm tags or bio say it's AI
  ("AI-generated", Suno, Udio, "AI artist"...).
- **-** 12 or more releases in the past year (content-farm pace), a catalog that only starts in
  2024+ with no outside footprint, almost no listeners.
- Score 3 or more = **verified** (kept). -2 or less = **suspicious** (dropped). In between =
  **unverified** (dropped unless you pass `--include-unverified`).

For a second opinion, paste the finished playlist link into Deezer's free AI music detector, which
supports Spotify playlists.

**Limits to know about:**
- It reliably catches content farms, and much less reliably catches a real-seeming project that's
  partly AI-made. No current tool catches those well.
- The strictness favours established artists. Genuinely new human artists from 2024 onwards can
  land in "unverified". Use `--include-unverified` if you want them anyway.
- An artist whose bio mentions "artificial intelligence" as a theme can be filtered by mistake. It
  shows in the "Filtered out" section of the report.
- When two artists share a name, the Spotify ID from MusicBrainz is used where it exists.
  Otherwise the first exact name match is used, which can occasionally be the wrong act.

## Using Last.fm instead

Put a Last.fm API key in `.env` (`LASTFM_API_KEY=...`) and the script uses Last.fm automatically.
Delete the key to go back to Deezer. Last.fm gives longer, scored similar-artist lists that tend to
reach further into niche music, plus the AI tag check above. Since 1 December 2026, a Last.fm API key
only works if its owner has Last.fm Pro ($4.99/month). Get a key at https://www.last.fm/api/account/create.

## Tests

```
pip install pytest && python -m pytest
```
These run offline against fake API clients, covering the ranking, filtering and report.

## Ideas for later

- Have an LLM write a one-line "why you'd like this" for each artist, or judge borderline AI cases.
- Add Bandcamp tags or a few music blogs as a second discovery source beyond Deezer.
- An `--explain` option that prints the ranking maths for each pick.
