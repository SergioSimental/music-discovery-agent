"""Minimal Spotify Web API client, written against the endpoints that still work after the
November 2024 and February 2026 changes.

Spotify's developer-mode limits are strict (an app can be locked out for ~24 hours), so Spotify is
used only where nothing else will do:
  - reading your library (top artists, liked songs, albums, follows, playlists, recent plays),
    cached between runs by library.py
  - one search per recommended artist to find its tracks
  - creating the playlist
Discovery, release history and fan counts come from Deezer and MusicBrainz instead.
spotipy is used only for the sign-in (PKCE, see auth.py).
"""
from __future__ import annotations

import datetime as dt
import json
import secrets
import threading
import time
import warnings
from pathlib import Path

import requests
from spotipy.oauth2 import SpotifyOauthError

from . import safeio
from .auth import ScoutPKCE, SignInError, SignInNeeded, TokenStore
from .tracks import album_key
from .util import norm

API = "https://api.spotify.com/v1"
SCOUT_PREFIXES = ("Scout: ", "[TEST] Scout: ")   # names of playlists Music Scout made (Live, Test)
SCOPES = (
    "user-top-read user-library-read user-follow-read user-read-recently-played "
    "playlist-read-private playlist-read-collaborative playlist-modify-private"
)
PUBLIC_SCOPE = "playlist-modify-public"   # asked for only when you run with --public


def scopes(public: bool = False) -> str:
    return SCOPES + (" " + PUBLIC_SCOPE if public else "")


class SpotifyError(RuntimeError):
    pass


class SpotifyRateLimited(SpotifyError):
    """Spotify asked us to stop for a long time. Retrying now would only extend the block."""

    def __init__(self, retry_after: int):
        self.retry_after = retry_after
        super().__init__(f"Spotify rate limit: it asks to wait {retry_after:,} seconds")


class SpotifyQuotaExceeded(SpotifyRateLimited):
    """Spotify's request budget for your developer account is used up (shared by all your apps, since
    July 2026). Spotify asks apps not to retry automatically, so the run stops straight away."""

    def __init__(self, retry_after: int | None):
        SpotifyError.__init__(self, "Spotify's request budget (quota) for your developer account is used up")
        self.retry_after = retry_after


def _quota_exceeded(r) -> bool:
    """A 429 whose body says "reason": "QUOTA_EXCEEDED" (Spotify, July 2026), not an ordinary rate limit."""
    try:
        body = r.json() if r.content else {}
    except ValueError:
        return "QUOTA_EXCEEDED" in (getattr(r, "text", "") or "")
    err = body.get("error") if isinstance(body, dict) else None
    reason = (err.get("reason") if isinstance(err, dict) else None) or (body.get("reason") if isinstance(body, dict) else None)
    return reason == "QUOTA_EXCEEDED"


class Spotify:
    SEARCH_TTL_DAYS = 14

    def __init__(self, client_id: str, redirect_uri: str, token_store: TokenStore,
                 search_cache: str | None = None, public: bool = False, opener=None, log=print):
        self.auth = ScoutPKCE(client_id, redirect_uri, scopes(public), token_store, opener=opener, log=log)
        self.log = log
        self.session = requests.Session()
        self._token_lock = threading.Lock()   # several threads may ask for a token at once
        self.calls = 0
        self._load_search_cache(search_cache)

    # ---- cached artist searches -------------------------------------------------
    def _load_search_cache(self, path: str | None) -> None:
        self._search_path = Path(path) if path else None
        self._searches: dict = {}
        if self._search_path and self._search_path.exists():
            try:
                self._searches = json.loads(self._search_path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                self._searches = {}

    def save_search_cache(self) -> None:
        if self._search_path:
            safeio.write_json(self._search_path, self._searches)

    def _valid_token(self) -> dict | None:
        """The current sign-in, refreshed if needed; None if there's none usable (never signed in, signed in
        with fewer permissions, or Spotify no longer accepts it)."""
        store = self.auth.cache_handler
        try:
            return self.auth.validate_token(store.get_cached_token())
        except SpotifyOauthError as e:
            if e.error in ("invalid_grant", "invalid_client", "invalid_request"):
                store.clear()   # revoked, expired or for another app: a new sign-in is needed
                return None
            raise SpotifyError(f"Spotify sign-in refresh failed ({e.error})") from None
        except requests.RequestException as e:
            raise SpotifyError(f"couldn't reach Spotify to refresh the sign-in ({type(e).__name__})") from None

    def signed_in(self) -> bool:
        with self._token_lock:
            return self._valid_token() is not None

    def sign_in(self, force: bool = False, should_stop=None) -> None:
        """Make sure there's a usable sign-in, opening the browser if there isn't. force: always sign in anew.
        should_stop(): optional, ends the wait for the browser (the app's Stop button)."""
        self.auth.should_stop = should_stop
        with self._token_lock:
            if not force and self._valid_token() is not None:
                return
            # Each sign-in gets its own state value and PKCE pair.
            self.auth.state = secrets.token_urlsafe(24)
            self.auth.code_verifier = self.auth.code_challenge = None
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", DeprecationWarning)
                    self.auth.get_access_token(check_cache=False)
            except SpotifyOauthError as e:
                hint = ("check the Client ID in your settings matches your app on developer.spotify.com"
                        if e.error == "invalid_client" else
                        f"check the redirect address in your Spotify app is exactly {self.auth.redirect_uri}"
                        if e.error == "invalid_grant" else "try again")
                raise SignInError(f"Spotify didn't accept the sign-in ({e.error}): {hint}.") from None
            except requests.RequestException as e:
                raise SignInError(f"Couldn't reach Spotify to finish signing in ({type(e).__name__}). Check your "
                                  "internet connection and try again.") from None

    def sign_out(self) -> None:
        with self._token_lock:
            self.auth.cache_handler.clear()

    def _token(self) -> str:
        with self._token_lock:
            info = self._valid_token()
            if not info or not info.get("access_token"):
                raise SignInNeeded("Your Spotify sign-in is no longer valid (it may have been removed in your Spotify "
                                   "account settings). Run Music Scout again to sign in.")
            return info["access_token"]

    def _req(self, method: str, path: str, **kw):
        url = path if path.startswith("http") else API + path
        for attempt in range(5):
            self.calls += 1
            try:
                r = self.session.request(
                    method, url, headers={"Authorization": f"Bearer {self._token()}"}, timeout=30, **kw
                )
            except requests.RequestException:
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 429:
                try:
                    retry = int(r.headers.get("Retry-After", 2))
                except (TypeError, ValueError):
                    retry = 2
                if _quota_exceeded(r):
                    raise SpotifyQuotaExceeded(retry if "Retry-After" in r.headers else None)
                if retry > 60:
                    raise SpotifyRateLimited(retry)
                time.sleep(retry + 1)
                continue
            if r.status_code in (500, 502, 503, 504):   # Spotify hiccup: wait and try again
                time.sleep(2 ** attempt)
                continue
            if r.status_code >= 400:
                raise SpotifyError(f"{method} {path} -> {r.status_code}: {r.text[:300]}")
            return r.json() if r.content else {}
        raise SpotifyError(f"{method} {path}: Spotify kept failing after 5 tries")

    def _pages(self, url: str, max_items: int, unwrap=lambda page: page):
        """Yield items across paginated responses. `unwrap` digs out the paging object when nested."""
        seen = 0
        while url and seen < max_items:
            page = unwrap(self._req("GET", url))
            items = page.get("items", [])
            yield from items
            seen += len(items)
            url = page.get("next") if items else None

    @staticmethod
    def _artist_names(obj: dict | None) -> list[str]:
        return [a["name"] for a in (obj or {}).get("artists", []) if a.get("name")]

    @staticmethod
    def _credits(obj: dict | None) -> list[list[str]]:
        """[[name, Spotify artist id]] for every credited artist. The id is None for local files."""
        return [[a["name"], a.get("id")] for a in (obj or {}).get("artists", []) if a.get("name")]

    # ---- your library (cached by library.py) ---------------------------------
    def top_artists(self, time_range: str) -> list[dict]:
        return self._req("GET", "/me/top/artists", params={"limit": 50, "time_range": time_range}).get("items", [])

    def saved_page(self, kind: str, offset: int) -> tuple[int, list[tuple]]:
        """One page of liked songs (kind='tracks') or saved albums (kind='albums'), newest first.
        Returns (total in library, [(id, [artist names], [[artist name, artist id]])])."""
        key = "track" if kind == "tracks" else "album"
        page = self._req("GET", f"/me/{kind}", params={"limit": 50, "offset": offset})
        rows = []
        for it in page.get("items", []):
            obj = it.get(key) or {}
            # Every item gets a row, even one Spotify returns without an id (removed from the catalog, say):
            # the saved copy must count exactly what Spotify counts, or every run re-reads the whole list.
            item_id = obj.get("id") or f"noid:{it.get('added_at', '')}:{obj.get('name', '')}"
            rows.append((item_id, self._artist_names(obj), self._credits(obj)))
        return page.get("total", 0), rows

    def me(self) -> dict:
        """The signed-in account: id and display name. Spotify answers 403 when the account isn't allowed to use
        this developer app (not added under User Management)."""
        return self._req("GET", "/me")

    def my_playlists(self) -> list[dict]:
        """Playlists you own, with their snapshot ids. 'scout' marks the ones this tool made, Test mode's
        "[TEST] Scout: ..." ones too, so neither mode counts a Scout playlist's artists as your own library."""
        me = self._req("GET", "/me").get("id")
        out = []
        for pl in self._pages(f"{API}/me/playlists?limit=50", 1_000):
            if (pl.get("owner") or {}).get("id") != me:
                continue
            out.append({"id": pl["id"], "name": pl.get("name", ""), "snapshot": pl.get("snapshot_id"),
                        "scout": (pl.get("name") or "").startswith(SCOUT_PREFIXES)})
        return out

    def playlist_uris(self, playlist_id: str) -> list[str]:
        """Track URIs currently in a playlist (used to spot tracks you removed from Scout playlists)."""
        url = f"{API}/playlists/{playlist_id}/items?limit=50&fields=next,items(item(uri),track(uri))"
        return [(e.get("item") or e.get("track") or {}).get("uri") for e in self._pages(url, 5_000)
                if (e.get("item") or e.get("track") or {}).get("uri")]

    PLAYLIST_FIELDS = "next,items(item(uri,artists(name,id)),track(uri,artists(name,id)))"

    def playlist_item_artists(self, playlist_id: str, max_items: int = 20_000) -> list[str]:
        return [name for name, _ in self.playlist_item_credits(playlist_id, max_items)]

    def playlist_item_credits(self, playlist_id: str, max_items: int = 20_000) -> list[list[str]]:
        """[[artist name, artist id]] in one playlist."""
        return self.playlist_contents(playlist_id, max_items)[0]

    def playlist_contents(self, playlist_id: str, max_items: int = 20_000) -> tuple[list[list[str]], list[str]]:
        """([[artist name, artist id]], [track uri]) in one playlist. Asks for those only, which keeps
        responses small. Since Feb 2026 Spotify only returns the contents of playlists you own."""
        base = f"{API}/playlists/{playlist_id}/items?limit=50"
        try:
            entries = list(self._pages(f"{base}&fields={self.PLAYLIST_FIELDS}", max_items))
        except SpotifyRateLimited:
            raise
        except SpotifyError:
            entries = list(self._pages(base, max_items))   # in case the fields filter is refused
        credits, uris = [], []
        for entry in entries:
            track = entry.get("item") or entry.get("track") or {}
            credits += self._credits(track)
            if isinstance(track.get("uri"), str):
                uris.append(track["uri"])
        return credits, uris

    def followed_artists(self, max_artists: int = 5_000) -> list[str]:
        return [name for name, _ in self.followed_credits(max_artists)]

    def followed_credits(self, max_artists: int = 5_000) -> list[list[str]]:
        url = f"{API}/me/following?type=artist&limit=50"
        return [[a.get("name", ""), a.get("id")]
                for a in self._pages(url, max_artists, unwrap=lambda p: p.get("artists", {})) if a.get("name")]

    def recent_artists(self) -> list[str]:
        return [a for play in self.recent_plays() for a in play["artists"]]

    # ---- finding an artist's tracks (cached 14 days) ------------------------------
    def _cached(self, key: str, fetch):
        hit = self._searches.get(key)
        if hit and (dt.date.today() - dt.date.fromisoformat(hit["date"])).days < self.SEARCH_TTL_DAYS:
            return hit["value"]
        value = fetch()
        self._searches[key] = {"date": dt.date.today().isoformat(), "value": value}
        return value

    @staticmethod
    def _raw_track(t: dict) -> dict:
        out = {
            "uri": t["uri"], "name": t.get("name", ""), "url": (t.get("external_urls") or {}).get("spotify"),
            "artists": [{"id": a.get("id"), "name": a.get("name", ""),
                         "url": (a.get("external_urls") or {}).get("spotify")} for a in t.get("artists", [])],
        }
        isrc = (t.get("external_ids") or {}).get("isrc")
        if isinstance(isrc, str) and isrc:
            out["isrc"] = isrc   # recording code: the same recording released twice shares it
        album = album_key((t.get("album") or {}).get("name"))
        if album:
            out["on"] = album
        return out

    def track_album(self, uri: str) -> str | None:
        """Which album a track is on, as album_key() writes it."""
        return album_key((self._req("GET", f"/tracks/{uri.rsplit(':', 1)[-1]}").get("album") or {}).get("name"))

    def search_artist_raw(self, name: str, offset: int = 0) -> list[dict]:
        """One search for tracks credited to this artist name (10 results, Spotify's maximum)."""
        def fetch():
            q = f'artist:"{name.replace(chr(34), "")}"'
            res = self._req("GET", "/search", params={"q": q, "type": "track", "limit": 10, "offset": offset})
            return [self._raw_track(t) for t in res.get("tracks", {}).get("items", [])]
        return self._cached(f"v3|artist|{norm(name)}|{offset}", fetch)

    def search_isrc(self, isrc: str) -> dict | None:
        """The exact recording, by its international recording code."""
        def fetch():
            res = self._req("GET", "/search", params={"q": f"isrc:{isrc}", "type": "track", "limit": 1})
            items = res.get("tracks", {}).get("items", [])
            return self._raw_track(items[0]) if items else None
        return self._cached(f"v3|isrc|{isrc}", fetch)

    def recent_plays(self) -> list[dict]:
        """Your last 50 plays: [{uri, artists, playlist (id it was played from, or None), played_at}]."""
        out = []
        for item in self._req("GET", "/me/player/recently-played", params={"limit": 50}).get("items", []):
            ctx = item.get("context") or {}
            playlist = ctx.get("uri", "").split(":")[-1] if ctx.get("type") == "playlist" else None
            track = item.get("track") or {}
            out.append({"uri": track.get("uri"), "artists": self._artist_names(track),
                        "credits": self._credits(track),
                        "playlist": playlist, "played_at": item.get("played_at")})
        return out

    # ---- output -----------------------------------------------------------
    def create_playlist(self, name: str, description: str, public: bool = False) -> dict:
        return self._req("POST", "/me/playlists", json={"name": name, "description": description, "public": public})

    def add_items(self, playlist_id: str, uris: list[str]) -> str | None:
        """Returns the playlist's new snapshot id, so later edits (your removals) can be spotted."""
        snapshot = None
        for i in range(0, len(uris), 100):
            try:
                snapshot = self._req("POST", f"/playlists/{playlist_id}/items",
                                     json={"uris": uris[i:i + 100]}).get("snapshot_id")
            except SpotifyError as e:
                e.added = i          # tracks already in the playlist when this batch was refused
                raise
        return snapshot
