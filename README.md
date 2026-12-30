# Music Scout

A discovery agent for Spotify listeners. It reads your listening taste, branches out to artists
you haven't heard, checks that each one is a real human act rather than an AI content farm, and
drops the results into a new private Spotify playlist. It learns from what you do with each
playlist (follows, likes, saves, removals, plays) and writes a report explaining every pick. Artists you
liked, or only removed one song of, can come back later with other songs, and the app shows which genres
and starting points work best for you.

It comes as a Windows app with an installer, and it also runs from source with a window or from the
command line. Only want the command line? The smaller
[`cli` branch](https://github.com/SergioSimental/music-discovery-agent/tree/cli) has just that.

```
Spotify (your top artists + saved tracks)
   -> learn from earlier Scout playlists: what you followed, liked, saved, played or removed
   -> Deezer "related artists" from your top 20 + past discoveries you liked
      (discovery: Spotify's own API no longer allows this)
   -> rank: closeness to your taste, nudged up near past hits and down near past misses
   -> drop anything you already know: liked songs, saved albums, followed artists,
      your own playlists, recently played, plus data/known_artists.txt
   -> drop anything recommended in the last 180 days
   -> vet each candidate against MusicBrainz, Wikidata, Wikipedia, Discogs and Deezer
   -> link it to Spotify and pick its 2 best tracks (own songs first, one version per song)
   -> check the Spotify artist id too: the same artist under another name is dropped
   -> keep the playlist balanced: 60% found through your own top artists, the rest open
   -> bring back up to 5 artists you've had before, with other songs
   -> new Spotify playlist + reports/scout-DATE.md
```

Deezer is used by default because its catalog API is free and needs no account or key.
Last.fm is an optional upgrade (see "Using Last.fm instead" below).

## What you need

- **Spotify Premium** on the account that owns the developer app. Spotify has required this for
  developer-mode apps since February 2026. Each app can have up to 5 users.
- **Python 3.10+**
- Nothing else is required. Deezer, MusicBrainz, Wikidata and Wikipedia need no account.
  A free Discogs token is recommended: it helps the human-made check (see "How the AI filter works") and
  gives artists more specific genres (see "Genres").

## Windows: install the app

On Windows you don't need Python or a terminal. Download **MusicScout-Setup** from the
[releases page](https://github.com/SergioSimental/music-discovery-agent/releases) and run it. It installs
for your Windows account only, so it doesn't need administrator rights, and puts Music Scout in the Start menu.
The setup wizard then walks you through creating the Spotify app (step 1 below) and signing in.

Music Scout isn't code-signed yet, so the first time Windows may say **Windows protected your PC**.
Click **More info**, then **Run anyway**.

- **Updates:** Music Scout checks once a day whether there's a newer version (Settings › About; nothing
  about you is sent). When there is, it says so on Today. Download and run the new installer: it updates
  in place, and your settings, history and Spotify sign-in are kept.
- **Uninstalling:** Windows Settings › Apps › Installed apps › Music Scout › Uninstall. It asks whether to
  also delete your data (No unless you choose Yes). Either way your playlists on Spotify stay, and the saved
  Spotify sign-in, your Discogs token (if you added one) and start at login are removed.

The rest of this page is for running Music Scout from the source code (any system, and the command line).

## Setup (about 10 minutes)

### 1. Create a Spotify app

1. Go to https://developer.spotify.com/dashboard, log in with your Premium account, and click **Create app**.
2. Fill in any name and description. For **Redirect URI**, type exactly `http://127.0.0.1:8888/callback`
   and click **Add**. Spotify requires `127.0.0.1`, not `localhost`, and `http`, not `https`.
3. Tick **Web API**, accept the terms, and save.
4. Open the app's **Settings** and copy the **Client ID**. Music Scout doesn't need the client secret.
5. If you later get 403 errors, add your Spotify account under the app's **User Management** tab.

### 2. Install

Pick your system. If your folder path contains spaces, put it in quotes
(`cd "/path/with spaces/music-scout"`), or type `cd ` and drag the folder into the terminal window.

**Windows (PowerShell)**
```powershell
cd $HOME\Desktop\music-scout
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
notepad .env
```
If activation says running scripts is disabled, run this once, then activate again:
```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```
Make sure the file is named `.env`, not `.env.txt` (check with `dir -Force`).

**macOS (Terminal)**
```bash
cd ~/music-scout
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
open -e .env
```
If `python3` isn't found, install Python from https://www.python.org or with `brew install python`.

**Linux**
```bash
cd ~/music-scout
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
nano .env
```
If creating the venv fails on Debian or Ubuntu, run `sudo apt install python3-venv` first.
In nano, save with Ctrl+O, Enter, and exit with Ctrl+X.

### 3. Fill in `.env`

Paste your Spotify Client ID, with no quotes or spaces:
```
SPOTIFY_CLIENT_ID=your client id
SPOTIFY_REDIRECT_URI=http://127.0.0.1:8888/callback
```
Leave the Last.fm lines blank to use Deezer. A free Discogs token is recommended: save it with
`python scout.py --set-discogs-token` (see "How the AI filter works"). Don't share or commit `.env`.

## Every session

Open a terminal, go to the folder, and turn on the environment. Your prompt then starts with `(.venv)`.

| | Windows (PowerShell) | macOS / Linux |
|---|---|---|
| Go to the folder | `cd $HOME\Desktop\music-scout` | `cd ~/music-scout` |
| Turn on the environment | `.venv\Scripts\Activate.ps1` | `source .venv/bin/activate` |

## The app window

Everything below also works from a window instead of the terminal. Start it (in the activated environment):

| Windows | macOS / Linux |
|---|---|
| `python scout_app.py` | `python3 scout_app.py` |

- **Today**: the latest playlist or preview with each artist's tracks, why it was picked and its
  human-made check. **Preview** makes a report without a playlist; **Run now** makes the playlist.
  ✓ and ✕ next to an artist write `+` / `-` lines to `data/feedback.txt`. Returning artists have their
  own tab.
- While a run goes, the window shows each step, the artists picked so far and the details. **Stop run**
  ends it after the current artist: nothing is created and no report is written, and every file stays whole.
- **Past playlists**: how each playlist did, as a chart and a table, and what happened with the artists who came back.
- **Insights**: which of your artists lead to the most hits, how your genres do, and how well-known your
  hits are. You can stop Scout from looking for artists like one of yours, and ask for more or less of a genre.
- **Maps**: a map of your genres to zoom into, genres to try, and paths that show how one artist led to
  the next. See "Genres" and "Maps" below.
- **Reports**: every report, readable in the window.
- **Likes and dislikes**: artists you like, artists who are split or out (see "When you remove a song"),
  and your never-recommend list (`data/known_artists.txt`). It also asks why you removed an artist.
  Changes apply from the next run.
- **Appearance**: colors (any color, or a preset), fonts, text size, row spacing, side menu position,
  table columns, high contrast and color-blind modes. Themes can be saved, exported and imported as
  `.mstheme` files, which hold only the look, never keys or listening data.
- **Settings**: Client ID, redirect address, Discogs token, sign in or out, the schedule, how many new and
  returning artists each playlist has, and the picking options.

The window and `scout.py` share the same files and give the same picks. Only one run happens at a time:
a second one (from the window or the terminal) is told to wait. The window's own options and look are
kept in `app.json` in your Music Scout folder; `scout.py` keeps using its command-line options.

### Genres

**Insights › Genres** shows how the artists in each genre did. The genres are the ones listed for each artist
on MusicBrainz, and an artist can count in up to 4. When MusicBrainz has none, Scout uses Deezer's label, and if
that's too broad ("Electronic", "Alternative"), it asks Discogs, which needs a token. If Discogs doesn't know
either, the artist stays under the broad label.

- A genre joins the chart after **8 reactions**. A reaction is a hit, some interest, or an artist you marked
  "Not for me". Until then it's under **Too early to judge**, with its progress.
- **Less / Same / More**: click a genre to ask for more or less of it. Every genre starts at Same, and Scout
  never changes it for you. **More** gets a genre up to two extra new artists per playlist, and all your More
  genres together get at most a third of the places for new artists. **Less** moves its artists down, but a
  very good match can still get in. The report and Today say "You asked for more cumbia" when it made the difference.
- Your choices are in `data/genres.txt` (`+ Cumbia`, `- Indie rock`), so `scout.py` follows them too. A run
  takes a few minutes longer while any are set, because it looks up the genres of up to 60 candidates first.

Genres are looked up in the background while the app is open, one artist at a time.

### Maps

- **Genre map**: a circle for each genre, bigger with more artists and brighter with more hits. Genres that share
  artists are joined and sit closer together. Zoom in to see the artists; click one to open them in Spotify.
- **Genres to try**: up to 5 genres close to ones you like that you've had at most 2 artists in, with a few
  artists for each. They come from artists similar to your hits. Scout looks them up in the background: the first
  time takes 10 minutes or more, and the list is made again every week. **These artists haven't been through the
  human-made check**, though ones Scout has recently turned away are left out.
- **Discovery paths**: pick one of your artists to see who they led to, and who those led to next. The
  paths are read from your reports, so deleting old reports makes them shorter.

### Schedule and tray

The app can make playlists for you. In **Settings › Schedule**, choose every day, every 3 days or every
week, and a time of day.

- **It has to be running.** Closing the window can keep it in the tray, next to the clock; it asks the first
  time. It can also start when you log in, straight into the tray.
- **Missed times:** if your computer was off or asleep, the playlist is made as soon as it's back on. A
  playlist you make yourself counts too, so the next one is counted from that day.
- **If a run fails,** it tries again an hour later, or later still if Spotify asks it to wait: up to 4 times
  a day, then the next day.
- **Notifications** appear when a scheduled playlist is ready and when something needs you. A run or
  preview you start yourself doesn't show one.
- **Right-click the tray icon** to make a playlist, preview, pause the schedule or quit. After quitting,
  nothing is scheduled until you open Music Scout again.

While it's running, it also does two quiet jobs:

- **Notes what you played, once a day** (one Spotify request), because Spotify only shows your last 50
  plays. You can turn this off in Settings › Schedule.
- **Re-checks artists it turned away**, when an update improves the human-made check. Those who pass now go
  first in your next playlists, and the report marks them "Back after a recheck".

## Run it

| What | Windows | macOS / Linux |
|---|---|---|
| Preview, no playlist (start here) | `python scout.py --dry-run` | `python3 scout.py --dry-run` |
| Create the playlist | `python scout.py` | `python3 scout.py` |
| Log recent plays only | `python scout.py --log-plays` | `python3 scout.py --log-plays` |
| Re-read your whole library | `python scout.py --refresh-library` | `python3 scout.py --refresh-library` |
| All options | `python scout.py --help` | `python3 scout.py --help` |

Inside an activated environment, plain `python` also works on macOS and Linux.

Reports go in the `reports` folder inside your Music Scout folder (see "Where your data lives"):
`scout-DATE.md` for a real run, `scout-DATE-preview.md` for a dry run. A second run on the same day gets `-2`, `-3`..., so a report is never overwritten.

The first run opens a browser to sign in to Spotify, once per computer. The sign-in uses only your
Client ID (PKCE, no client secret) and is kept in your system's password store: Windows Credential
Manager or the macOS Keychain. Runs after that refresh it without the browser. It's also slow (several
minutes): it reads your whole Spotify library, MusicBrainz allows 1 request per second, and Discogs
60 a minute. After that,
the script remembers your library in `cache/library.json` and only reads what changed: new liked songs
and saved albums, and playlists you edited. If you unliked something, that list is re-read in full, so
the picture stays complete. Every 30 days, or with `--refresh-library`, it re-reads everything.

Useful options (add them to the run command):

| Option | What it does |
|---|---|
| `--where` | Show the folder where your data, reports and settings are kept, then stop |
| `--sign-out` | Forget your Spotify sign-in on this computer, then stop (the next run signs in again) |
| `--set-discogs-token` | Save your Discogs token in the password store (it asks; nothing typed shows), then stop |
| `--artists 30` | how many new artists (default 15) |
| `--tracks-per-artist 1` | tracks per new artist (default 2) |
| `--returning 3` | how many artists you've had before come back with other songs (default 5, `0` = none) |
| `--returning-tracks 1` | tracks per returning artist (default 2) |
| `--max-listeners 100000` | lower = more underground. `0` = no limit (default 500,000 Deezer fans) |
| `--include-unverified` | keep artists it couldn't confirm either way (flagged in the report) |
| `--public` | make the playlist public |
| `--balance 70` | percent of the playlist reserved for artists found through your own top artists (default 60) |
| `--lastfm-user NAME` | Last.fm source only: also skip artists from your Last.fm history |
| `--repeat-after-days 90` | when an artist can come back (default 180) |
| `--refresh-library` | re-read your whole Spotify library instead of only what changed |
| `--log-plays` | only note which past Scout artists you played (1 Spotify request). See below. |

### Spotify's request limits

Spotify's developer-mode limits are strict. An app that makes too many requests can be blocked for
about 24 hours. The script is built to stay well under them: it vets artists using Deezer and
MusicBrainz only, and contacts Spotify just to read your library (cached), to run one search per
recommended artist (also cached), and to create the playlist. A typical later run uses around 30–60
Spotify requests; the count is printed at the end.

If Spotify blocks the app anyway, the script stops and tells you how long to wait. Don't run it again
before then, because further requests can extend the block. If MusicBrainz or Deezer drops out, the
script retries, skips any artist it can't check, and still makes the playlist from what it found.

Since July 2026, Spotify counts its request budget per developer account, not per app: every app on
your developer account shares one budget. Heavy use of another app of yours can use up Music Scout's
share too.

If that budget runs out, Spotify answers "quota exceeded". Scout stops at once (Spotify asks apps not to
retry), keeps the artists found so far in the report, and makes no playlist that run.

### When something fails during a run

- **A Spotify search fails** (after Spotify's own 5 retries): that one artist is skipped and listed under
  "Skipped". Three failures in a row stop the run early; the artists found so far still become the
  playlist and report.
- **MusicBrainz or Deezer sends an answer Scout can't fully read.** Missing or empty fields are normal
  and just mean "no evidence". A field holding the wrong kind of value (text where a list should be,
  say) is "unreadable":
  - **Part of the answer is unreadable:** the rest is used, and the artist's line in the report says
    so, e.g. "(MusicBrainz: links unreadable)". If the AI check rejects the artist, the rejection isn't
    remembered, so they're checked again next run.
  - **The whole answer is unreadable** (no artist ID or name, or not an answer at all): handled like
    the source being down. The artist is listed as "couldn't be checked (musicbrainz.org sent an
    unreadable answer)", and five in a row stop the run with a note that the source's format may have
    changed.
  - Either way the answer isn't cached, so the next run asks again instead of repeating the failure for
    14 days. Unreadable answers saved by an older version are fetched again too.
- **Anything else unexpected** from a source: that artist, or that seed, is skipped and noted. Five
  artists in a row stop the run early, keeping what was found.
- **Very large libraries:** Scout keeps the newest 20,000 liked songs and 20,000 saved albums. Above that,
  each run reads only what's new; the monthly full re-read catches anything you removed (so un-liking a
  Scout pick in a library that big can take up to 30 days to register). Playlists are read up to 20,000
  tracks each.
- **Full re-reads are paced:** two requests at a time with a short pause between pages, so Spotify sees
  no bursts. A very large library takes about a minute longer to read in full (first run, monthly
  re-read, `--refresh-library`); everyday runs only read what changed.
- **Spotify refuses to create or fill the playlist:** the report is still written with every pick and a
  note at the top saying what failed. Only artists whose tracks actually landed are recorded, so the rest
  can come up again. The run ends with an error code, so a scheduled task shows it as failed.
- **No artists at all:** Scout says why (Spotify blocked, a source kept failing, or everything was
  filtered out) and still writes the report.

### When Spotify fails on part of your library

Each Spotify request is tried 5 times (waiting 1, 2, 4, 8, 16 seconds). If one part of your library
still can't be read (liked songs, saved albums, follows or your playlists), Scout waits 60 seconds and
tries that part **once** more. If that fails too, it uses the copy saved on the last run and says so in
the report: "Spotify wouldn't give your liked songs, even on a second try: used the saved copy from
Dec 9 instead."

A part read from the saved copy still counts as "already known", so nothing you have is recommended.
But reactions in it aren't updated that run: a failed read is never taken as you un-liking or
un-following things. The next good run picks them up. A rate-limit block is never retried; the run
stops as described above.

## Maintenance

| What | Windows | macOS / Linux |
|---|---|---|
| Reinstall libraries (after `requirements.txt` changes) | `pip install -r requirements.txt` | `pip install -r requirements.txt` |
| Run the tests (offline, no Spotify requests) | `pip install pytest` once, then `python -m pytest -q` | `pip install pytest` once, then `python3 -m pytest -q` |
| Show your Music Scout folder | `python scout.py --where` | `python3 scout.py --where` |
| Clear the cache | `Remove-Item -Recurse -Force "$env:APPDATA\Music Scout\cache"` | macOS: `rm -rf ~/Library/Application\ Support/Music\ Scout/cache` |
| Sign in to Spotify again / switch account | `python scout.py --sign-out` | `python3 scout.py --sign-out` |
| Open the reports folder | `explorer "$env:APPDATA\Music Scout\reports"` | macOS: `open ~/Library/Application\ Support/Music\ Scout/reports` |

On Linux the folder is `~/.local/share/music-scout`. Never delete the `data` folder: it holds the learning memory (see "What's saved where").

### Making a Windows release

1. Change `VERSION` in `music_scout/version.py` (say to `1.1.0`) and commit.
2. To build on your own PC: install [Inno Setup](https://jrsoftware.org/isdl.php) (7, or 6) once, then run
   `powershell -ExecutionPolicy Bypass -File packaging\build.ps1`. It runs the tests, builds the app and
   checks that it starts, then makes `dist\MusicScout-Setup-1.1.0.exe`.
3. To release it: push a tag with the same version, `git tag v1.1.0` then `git push origin v1.1.0`.
   GitHub builds the installer the same way and attaches it to a **draft** release. Write what's new in it,
   then press **Publish**. The app's update check only sees published releases.

`dist/` and `build/` are never committed.

### After changing the code

1. Run the tests. When you change a behavior on purpose (a points value, say), update the test
   that checks the old value.
2. Preview with a dry run and read the newest report in your `reports` folder.
3. Then do a real run.

Each dry run still makes some Spotify requests, so use the tests for quick checks rather than
running the script over and over.

### Using more than one computer

Each computer has its own login, cache and learning memory, in its own Music Scout folder, and `.env`
isn't in Git on purpose. On a new computer, create `.env` again. To carry over what it has learned, copy
the `data` folder from one Music Scout folder to the other by hand (`python scout.py --where` shows
where it is on each computer). The first run on a new computer re-reads your whole library, so don't
run two computers back to back.

### Sharing it with someone else

Each person gets their own Music Scout folder on their own computer, so their logins, likes, removals and learning
stay separate from yours. Best: they create their own Spotify developer app (since July 2026 each
account can have up to 25), so they get their own request budget; the app owner needs Premium. Or they
use yours: add their Spotify account under your app's **User Management** tab (up to 5 people besides
you), and they log in as themselves on their first run. Their requests then count against your budget.

Never hand over your own `.env` or anything from your Music Scout folder: see "Keeping your keys safe".

### Keeping your keys safe

Two things would let someone use your accounts: your Spotify sign-in and your Discogs token. Both are
kept in your system's password store (Windows Credential Manager, macOS Keychain), under "Music Scout",
not in any file. On a Linux system without a password store they go to `secrets.json` in your Music
Scout folder, readable by your account only, and Scout says so when it runs. Your Music Scout folder is
outside the project, so git never sees it. `.env` (and the old `data`, `.cache` and
`reports` folders, if they're still in the project) are excluded by `.gitignore`, and Scout warns at
start-up if git is tracking any of them.

- To share the project, send a fresh download from GitHub, or delete `.env` (and any old `data`,
  `.cache` and `reports` folders) from the copy first.
- To check they were never committed: `git log --all --oneline -- .env .cache data` should print nothing.
- If one leaks:
    - **Spotify sign-in:** on your Spotify account page, open Manage apps and remove Music Scout's
      access. The next run asks you to sign in again.
    - **Discogs:** in Discogs settings, under Developers, generate a new token and save it with
      `--set-discogs-token`.
- **Upgrading from a version that used the client secret:** the first run signs you in once more and
  deletes the old `cache/spotify_token.json`. Then delete the `SPOTIFY_CLIENT_SECRET` line from `.env`
  (Scout reminds you while it's there). If that secret was ever shared, reset it in the Spotify developer
  dashboard; nothing in Scout needs it. The old `.cache` folder left in the project by the move still
  holds the old sign-in file: delete that folder once a run works.
- On macOS and Linux, Scout makes `.env` and everything in your Music Scout folder readable by your
  account only (owner-only permissions), each time it runs. Windows user folders are private already.
- Scout asks Spotify for permission to change public playlists only when you run with `--public`.
  A sign-in made with `--public` keeps that permission; to drop it, run `--sign-out` and sign in again.
- `requirements.txt` pins the exact library versions the tests pass with. After updating Scout, run
  `pip install -r requirements.txt` once. To upgrade a library on purpose, change its number, reinstall,
  and run `python -m pytest -q`.
- Names from other sites are cleaned before they go into reports (one line, no links or HTML), so a
  crafted artist name can't add fake headings or links.

## Make it run automatically

**Using the app?** Set this up in Settings › Schedule instead (see "Schedule and tray"). The rest of this
section is for running `scout.py` on its own.

Run it once by hand first, so the Spotify login is saved: scheduled runs can't open a browser.
The weekly run makes the playlist; the optional daily play log makes the learning much better
(see "How it learns from you").

**Windows (Task Scheduler).** In PowerShell, replacing the path with your folder's:
```powershell
schtasks /create /tn "Music Scout" /sc weekly /d MON /st 08:10 /tr "cmd /c cd /d C:\path\to\music-scout && .venv\Scripts\python scout.py >> scout.log 2>&1"
schtasks /create /tn "Music Scout plays" /sc daily /st 21:10 /tr "cmd /c cd /d C:\path\to\music-scout && .venv\Scripts\python scout.py --log-plays >> scout.log 2>&1"
```
Remove them with `schtasks /delete /tn "Music Scout"` and `schtasks /delete /tn "Music Scout plays"`.

**macOS and Linux (cron).** Run `crontab -e` and add these lines, replacing the path with your folder's:
```
10 8 * * 1  cd ~/music-scout && .venv/bin/python scout.py >> scout.log 2>&1
10 21 * * * cd ~/music-scout && .venv/bin/python scout.py --log-plays >> scout.log 2>&1
```
That's Mondays at 8:10 and every day at 21:10. On macOS, cron may be blocked from Desktop, Documents
and Downloads: keep the project in your home folder, or give `cron` Full Disk Access under
System Settings → Privacy & Security.

## How it learns from you

Every artist it recommends is remembered in `data/scout_log.json`. Each run checks what you did:

| What you did | Points |
|---|---|
| Followed the artist, or saved one of their albums | +4 |
| `+ Artist` in `data/feedback.txt` | +4 |
| Liked any of their tracks, or added them to one of your playlists | +3 |
| They're in your top artists of the last 4 weeks | +3 |
| Played them from anywhere *other* than a Scout playlist (album, artist page, your playlists) | +1 per day, up to 5 days |
| Played a track from a Scout playlist | +0.25 the first time, +0.5 each replay, up to +2 in total |
| **Removed one of their tracks from a Scout playlist** | **−3**, unless you like, save or follow them (see "When you remove a song") |
| `- Artist` in `data/feedback.txt` | −3, and never recommended again |
| Unliked a track you'd liked | −1 |
| No reaction at all 4 weeks after the recommendation | −0.5 |

Points fade over time (worth half after 90 days), so your current taste counts most. The total is
the artist's **affinity**: 2 or more is a **hit**, −0.5 or less is a **miss**.

**Why Scout-playlist plays count so little:** playing a Scout playlist through puts every artist in
it into your recent plays, liked or not. So one play-through barely counts, but coming back to the
same track again and again adds up and shows.

A play from a Scout playlist counts only for the artist that track was picked for. If the track also
features another artist from your log (Goodie Mob on a Dungeon Family track, say), that artist gets
nothing from it: you heard it because of the pick, not because of them. Tracks you add to a Scout
playlist yourself, and plays from anywhere else, count for every artist credited on the track.

**What it does with that:**

- **Hits become extra starting points** (up to 10), next to your top artists. A discovery you liked
  leads to more music near it.
- **Candidates near hits rank higher, candidates near misses a little lower:**
  `rank × (1 + 0.15 × hits nearby − 0.10 × misses nearby)`, capped at ×1.30. "Nearby" means on the
  same Deezer related-artist lists. A hit that's already one of a candidate's starting points
  isn't counted a second time.
- **The playlist stays balanced.** At least 60% of each playlist is reserved for artists found through
  your own top artists; the rest is open to the best candidates from anywhere, which in practice
  means picks learned from your past hits. Change it with `--balance` (e.g. `--balance 70`). If your
  own taste can't fill its share, the script first searches up to 40 more of your top artists. Only then
  do other picks take those places, and the report's Balance line says how many were filled.
- **At most 3 picks come mainly through any one starting point**, so one artist can't take over the
  playlist. For a past hit, that limit is firm. One of your own top artists can go past 3, but only when
  a wider search hasn't found enough.
- **The mainstream cutoff is only what you set.** Artists with more Deezer fans than the cutoff are skipped:
  500,000 by default. Change it in Settings, or with `--max-listeners`; `0` means no limit. Scout
  never changes it on its own.
- **You can turn off a starting point.** If one of your artists keeps leading to music you don't want,
  **Insights › Artists** can stop Scout from looking for artists like them. You can still like and play
  that artist. The names are in `data/stop_similar.txt`; press Undo or delete the line to turn them back on.

**Plays:** Spotify only shows the last 50 songs you played, so a weekly run misses most of your
listening, including the replays that show interest. The optional daily `--log-plays` task (one
request) fills that gap.

**`data/feedback.txt`:** for artists you have an opinion about outside Spotify. One per line,
`+ Artist` or `- Artist`. Delete a line to take it back. A `+` artist is never recommended to you
(you already know them) but becomes a starting point.

### When you remove a song

Spotify doesn't tell apps what you skipped, but Scout knows exactly what it put in each playlist, so it
notices when you take a song out. One removed song says something about the song, not yet about the artist:

| What you did | What happens |
|---|---|
| Removed one song, or several from one album | The artist is **split**: that song won't come back, but the artist can, up to 2 times, with other songs |
| Removed songs from two different albums | The artist is **out**, and isn't suggested again |
| Marked them "Not for me" (`- Artist` in `data/feedback.txt`) | Out straight away |
| Liked, saved or followed them, before or after removing songs | They count as liked, whatever you removed, unless you marked them "Not for me" |

A removal doesn't say *why*, so on its own it doesn't push similar artists down. In **Likes and dislikes** you can
answer for each artist who's out: **Not for me** lowers similar artists a little, and **Already know them**
adds them to your never-recommend list and teaches Scout nothing about your taste. No answer is fine too.

Deleting a whole Scout playlist is *not* counted against its artists. It just stops being tracked.

### Returning artists

Each playlist has places for artists you've had before (5 by default, with 2 songs each), spread among the new ones:

1. **Split artists first**, in the order you removed a song of theirs. Each gets up to 2 more tries.
2. **Then past hits**, starting with the ones you haven't had in a playlist for the longest time.

They only bring songs you haven't liked, added to a playlist or had from Scout before. Nobody returns from one
playlist to the next, and new artists take any places left over. Change the numbers, or turn it off,
in **Settings › Each playlist** or with `--returning`. Returning artists have their own section in the report
and their own results in the app; they don't count in the new artists' hits.

### When there aren't enough new artists

- **Under 60% of the artists you asked for** (fewer than 9 of 15): the script searches wider, starting
  from more of your top artists, today's picks and your past hits. If that's still not enough, it brings
  back earlier picks you never reacted to.
- **60% or more, or still not full after that:** it adds more songs from the artists it found, one each
  in turn, until the playlist has its usual number of songs or there are no more to add.

**Second chances:** an earlier pick can come back after a week, even within the 180 days, and is picked at
most 3 times in all. If you never played it, you get the same song again. If you played it but didn't
react, you get a different one.

The report says when any of this happened.

### Reading "How your recent Scout playlists did"

Every artist in a playlist lands in exactly one column, so the columns add up to the artist count:

| Column | Meaning |
|---|---|
| Hits | Liked, saved, followed, or kept playing (affinity 2 or more) |
| Some interest | A reaction, but not a hit yet (e.g. played from elsewhere once) |
| Removed or not for me | You removed one of their tracks and like none of theirs (track count in brackets), or marked them "Not for me" |
| Heard, no reaction | You played one of their tracks from a Scout playlist, and nothing since |
| Not heard yet | No play recorded. Spotify doesn't report songs you skip quickly |

An artist with no reaction at all after 4 weeks counts as a small miss. Returning artists aren't in this table.

## Artists you already know

Before recommending anything, the script reads your liked songs, saved albums, followed artists,
the playlists you own and your last 50 plays, and skips every artist in them. It prints how many
artists it found in each.

Spotify only shows a script the contents of playlists you created yourself, not ones you follow.
For artists you know from anywhere else, add them to `data/known_artists.txt`, one per line.
The file is created on the first run.

### Names that look alike

Scout compares names loosely, so "The Beatles", "beatles" and "Béatles" count as one artist. Letters
such as Ø, Æ, Œ, Ł and ß are spelled out (o, ae, oe, l, ss) rather than dropped, so "MØ" and "M" stay
two different artists, and "The The" stays "The The". Learning logs from older versions are updated
once, automatically.

The AI check's rejections are remembered for 14 days per artist page on Deezer, so a different act
with the same name is checked on its own. (Rejections saved before this used the name only; they're
honored until they expire.)

### The same artist under another name

Sites don't always agree on names: Deezer calls one act "Ariel Pink's Haunted Graffiti", Spotify
calls the same page "Ariel Pink". So, besides names, the script compares **Spotify artist ids**.
After linking a candidate to Spotify, it is skipped if that Spotify artist:

- was recommended in the last 180 days ("same Spotify artist as Ariel Pink, recommended Dec 7"),
- is one of your Scout hits, or one who's split, out or marked `-`,
- is already in your Spotify library ("already in your Spotify library as Ariel Pink"),
- or is already in this playlist under its other name.

The other name is remembered (`aliases` in `data/scout_log.json`), so the next run skips it straight
away, with no lookups. Artists that only share a similar name have different ids and aren't affected.

To keep a wrong match from hiding a real artist, another name is only remembered when the Spotify link
is solid (through MusicBrainz's or Wikidata's Spotify link, or exact recording codes), never from a
match by name alone. Each one is checked again from scratch after 90 days. The report lists the
current ones under "Remembered as the same artist".

Where the ids come from: every pick's id is saved in `data/scout_log.json`. Picks from before this
was added get theirs filled in automatically from your reports (real runs only, not previews) and
from the cached Spotify searches; any left over are still checked by name, as before. Your library's
ids are kept in `cache/library.json` as items are read: new and changed items straight away, the
rest at the next monthly full re-read. To fill them all in now, run once with `--refresh-library`
(this re-reads your whole library, so it takes a few minutes and more Spotify requests).

## Where your data lives

Everything Scout keeps is in one Music Scout folder for your user account, outside the project:

| | Folder |
|---|---|
| Windows | `%APPDATA%\Music Scout` (usually `C:\Users\you\AppData\Roaming\Music Scout`) |
| macOS | `~/Library/Application Support/Music Scout` |
| Linux | `~/.local/share/music-scout` |

`python scout.py --where` prints it. To keep it somewhere else, set `MUSIC_SCOUT_HOME` to a folder
path (in `.env` or your environment). The app and `scout.py` use the same folder, so they share what
Scout has learned.

Inside it: `data` (learning memory and your own lists), `reports`, `cache`, and `settings.json` (your
Spotify Client ID and redirect address, plus your Last.fm username and user agent if set; never a secret).
`settings.json` is filled in from `.env` on the first run. A value in `.env` always wins over it.

**Moving from an older version.** Older versions kept `data`, `reports` and `.cache` in the project
folder. The first run of this version copies them into your Music Scout folder, checks every file
arrived whole, and puts a `MOVED.txt` note in each old folder. The old folders aren't changed or deleted:
once you've checked a run works, you can delete them yourself. If the copy doesn't check out, nothing is
changed and the run stops with a message. If your Music Scout folder already has a learning memory, it's
never overwritten.

## What's saved where

Paths are inside your Music Scout folder.

| File | What it is | Safe to delete? |
|---|---|---|
| `cache/library.json` | Your library, so only changes are read | Yes: the next run re-reads everything |
| `cache/spotify_searches.json` | Spotify track searches, kept 14 days | Yes |
| `cache/deezer/`, `cache/musicbrainz/` | Deezer (3 days) and MusicBrainz (14 days) answers | Yes |
| `cache/wikidata/`, `cache/wikipedia/`, `cache/discogs/` | Answers from the extra sources, kept 14 days | Yes |
| `cache/genres.json` | What's known about your artists' genres | Yes: they're looked up again |
| `cache/to_try.json` | Similar artists for "Genres to try" | Yes: it's made again |
| `cache/verdicts.json` | Artists rejected by the AI check, remembered 14 days | Yes: they'll be checked again |
| `data/scout_log.json` | Every recommendation and your reactions: the learning memory | **No**: it forgets what it learned |
| `data/scout_log.json.bak` | The previous version of the learning memory, used if the main file is damaged | Only together with `scout_log.json` |
| `data/feedback.txt`, `data/known_artists.txt`, `data/genres.txt`, `data/stop_similar.txt` | Your own lists and choices | Only if you want to clear them |
| `cache/rescued.json` | Artists who passed a re-check and go first in the next playlists | Yes |
| `app.json` | The app window's options, look and saved themes | Yes: back to the defaults |
| `schedule.json`, `updates.json` | When scheduled runs, the play check and the update check last happened | Yes |
| `run.lock` | Present only while a run is going | Only if no run is going (one older than 3 hours is ignored) |

Every file is saved safely: written to a temporary file first, then swapped in, so stopping a run
(Ctrl+C, a crash, sleep) never leaves a half-written file. If the learning memory can't be read, Scout
restores it from `scout_log.json.bak` and says so. If neither can be read, it stops without changing
either file. A damaged cache file is simply fetched again.

## How the AI filter works

Each candidate is checked against several independent sources, mostly through the links MusicBrainz
already holds for it, and gets points. Every point appears in the report.

Artists are looked up by name first. If MusicBrainz has no match, the script tries the artist's Deezer
page, then other spellings of the name, then Wikidata. That way, artists known by a name in another
language or script are found too: Yumi Matsutoya is listed as 松任谷由実, for example. Another spelling
only counts if the two also have a release in common.

| Evidence | Points |
|---|---|
| Listed in MusicBrainz | +1 |
| On Wikidata | +1 |
| Has a Wikipedia article (any language) | +1 |
| On Discogs with releases as main artist (or, with none, on 3+ releases by others: features, remixes...) | +1 |
| Has physical releases (vinyl, CD, cassette) | +1 |
| Career started 2022 or earlier | +1 |
| Links to independent sites: 1–2 / 3 or more (Bandcamp, Discogs, official site, Songkick...) | +1 / +2 |
| Audience: decent / strong / almost none | +1 / +2 / −1 |
| 12 or more releases in the past year | −1 if documented (4+ points of other evidence, a Wikipedia article, or physical releases), otherwise −3 |
| Catalog only starts in 2024+, with no footprint on MusicBrainz, Wikidata or Discogs | −1 |
| Wikipedia (or Last.fm, if used) describes it as AI-generated | dropped |

**Fast releasers:** content farms upload dozens of releases a year under one name, but so do many real
artists in fast-moving scenes. What separates them is everything else: a farm has almost no footprint,
a real artist has one. So the release-pace penalty is only the full −3 when there's little other
evidence; a documented artist gets −1 and still passes. The report says which applied and why.

**Discogs results are always explained** when an artist has a Discogs link, including "0 releases as
main artist (N in other roles)" or "link leads to a missing or empty page", so a missing point is
never silent.

**Career start** is the earliest of: the career start recorded on Wikidata, when a group formed, or
the first release on MusicBrainz, Discogs or Deezer. It's never a birth date. MusicBrainz records a
solo artist's birth date in the same field as a band's formation date, so that field is only used
for groups. Generative music tools went mainstream in 2023–24, so a career from before then counts.

Score 3 or more = **verified** (kept). −2 or less = **suspicious** (dropped). In between =
**unverified** (dropped unless you pass `--include-unverified`). Rejected artists are remembered
for 14 days, so they aren't checked again every run. A rejection is only remembered when every
source answered, and only counts while the same sources are in use: if a source failed, or you add
one (like a Discogs token), those artists are checked again.

A new artist can pass without an early career: for example MusicBrainz + Discogs + Bandcamp and
social links + a small audience = 5.

**Wikidata and Wikipedia** are free and need no account. **Discogs** needs a free personal token:
sign in at discogs.com, go to Settings → Developers, click "Generate new token", and save it with
`python scout.py --set-discogs-token` (it goes to your password store). `DISCOGS_TOKEN=` in `.env` still
works and wins if both are set. Without a token, Discogs is skipped (the report says so) and artists simply
can't earn the two Discogs points. If any of these three can't be reached, the artist
is still checked with the rest, and the report notes what was missing and why. After 3 failures in a
row, that source is skipped for the rest of the run, so one unavailable service doesn't slow everything
down; the report says so at the top. If Discogs keeps refusing with "HTTP 403", set
`MUSIC_SCOUT_USER_AGENT=` in `.env` to something unique, such as `MusicScout/0.2 (you@example.com)`.

For a second opinion, paste the finished playlist link into Deezer's free AI music detector, which
supports Spotify playlists.

**Limits to know about:**
- It reliably catches content farms, and much less reliably catches a real-seeming project that's
  partly AI-made. No current tool catches those well.
- Very new artists with almost no footprint anywhere can land in "unverified". Use
  `--include-unverified` if you want them anyway.

## How tracks are chosen

For each artist, two tracks (or `--tracks-per-artist`) are picked by:

```
track score = popularity × role weight
   popularity  = how played the song is on Deezer, relative to the artist's most played song
   role weight = 1.0 for the artist's own song, 0.6 when they're a featured guest
```

So an artist's own songs come first, but a feature that's far more popular than anything else they've
done can still make it. **One version per song:** remasters, live takes, edits and sped-up versions
count as the same song, and the original is chosen. **Remixes belong to the remixer:** a "Skrillex
Remix" of someone's song can be picked for Skrillex, never for the original artist.

**No song twice.** A song already in an earlier Scout playlist, or earlier in the same playlist, isn't
picked again, even when it's released twice under different Spotify tracks (a collaboration each
artist put out, or a single that's also on the album). A song counts as the same when:

- it has the same recording code (ISRC), or
- it has the same title (tags like "Remastered" or "feat." ignored) and at least one artist in common.

The artist's next-best song is taken instead. Two unrelated songs that happen to share a title, like two
different artists' "Intro", are both allowed. If every song found for an artist was already used, the
report says so. Scout saves each track's title and credited artists in `data/scout_log.json`. Tracks from
before this change get their titles filled in once from your cached searches and reports, at no cost.
Recording codes are only known for searches made since this change, so older tracks are matched by
title and artist.

**Finding the artist on Spotify** tries, in order: the Spotify link on MusicBrainz, the artist's name,
the Spotify link on Wikidata, then exact recording codes (ISRC, a code every commercial recording
has) taken from Deezer. If none works, the artist is left out and the report says so.

A match by name only counts if that Spotify artist has a song or release that's also on the artist's
Deezer page. This keeps a famous artist from being mistaken for a smaller one with the same name. If
nobody matches, the artist is left out and the report says why. If Deezer has no songs to compare, the
name is trusted, and the report asks you to check it when several artists share it.

## Using Last.fm instead

Put a Last.fm API key in `.env` (`LASTFM_API_KEY=...`) and the script uses Last.fm automatically.
Delete the key to go back to Deezer. Last.fm gives longer, scored similar-artist lists that tend to
reach further into niche music, plus the AI tag check above. Since 1 December 2026, a Last.fm API key
only works if its owner has Last.fm Pro ($4.99/month). Get a key at https://www.last.fm/api/account/create.

## Tests

The tests run offline against fake versions of Spotify, Deezer and MusicBrainz, covering ranking,
the AI filter, the library cache, learning from your reactions, and dropped connections. The app window's
tests run without a screen and check that a run from the window matches `scout.py`, that Stop leaves no
half-written files, and that the window keeps responding during a run. See "Maintenance" for the command.

## Ideas for later

- Have an LLM write a one-line "why you'd like this" for each artist, or judge borderline AI cases.
- Add Bandcamp tags or a few music blogs as a second discovery source beyond Deezer.
- An `--explain` option that prints the ranking math for each pick.
