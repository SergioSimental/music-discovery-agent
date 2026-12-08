"""Minimal Spotify Web API client, written against the endpoints that still work after the
November 2024 and February 2026 changes.

Spotify's developer-mode limits are strict (an app can be locked out for ~24 hours), so Spotify is
used only where nothing else will do:
  - reading your library (top artists, liked songs, albums, follows, playlists, recent plays),
    cached between runs by library.py
  - one search per recommended artist to find its tracks
  - creating the playlist
Discovery, release history and fan counts come from Deezer and MusicBrainz instead.
spotipy is used only for the OAuth login flow.
"""
from __future__ import annotations

import datetime as dt
import json
import threading
import time
import warnings
from pathlib import Path

import requests
from spotipy.cache_handler import CacheFileHandler
from spotipy.oauth2 import SpotifyOAuth

from .util import norm

API = "https://api.spotify.com/v1"
SCOPES = (
    "user-top-read user-library-read user-follow-read user-read-recently-played "
    "playlist-read-private playlist-read-collaborative playlist-modify-private playlist-modify-public"
)


class SpotifyError(RuntimeError):
    pass


class SpotifyRateLimited(SpotifyError):
    """Spotify asked us to stop for a long time. Retrying now would only extend the block."""

    def __init__(self, retry_after: int):
        self.retry_after = retry_after
        super().__init__(f"Spotify rate limit: it asks to wait {retry_after:,} seconds")


class Spotify:
    SEARCH_TTL_DAYS = 14

    def __init__(self, client_id: str, client_secret: str, redirect_uri: str, token_cache: str,
                 search_cache: str | None = None):
        self.auth = SpotifyOAuth(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            scope=SCOPES,
            cache_handler=CacheFileHandler(cache_path=token_cache),
            open_browser=True,
        )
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
                self._searches = json.loads(self._search_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._searches = {}

    def save_search_cache(self) -> None:
        if self._search_path:
            self._search_path.parent.mkdir(parents=True, exist_ok=True)
            self._search_path.write_text(json.dumps(self._searches), encoding="utf-8")

    def _token(self) -> str:
        with self._token_lock:
            info = self.auth.validate_token(self.auth.cache_handler.get_cached_token())
            if not info:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", DeprecationWarning)
                    info = self.auth.get_access_token(as_dict=True)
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
                retry = int(r.headers.get("Retry-After", 2))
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

    # ---- your library (cached by library.py) ---------------------------------
    def top_artists(self, time_range: str) -> list[dict]:
        return self._req("GET", "/me/top/artists", params={"limit": 50, "time_range": time_range}).get("items", [])

    def saved_page(self, kind: str, offset: int) -> tuple[int, list[tuple[str, list[str]]]]:
        """One page of liked songs (kind='tracks') or saved albums (kind='albums'), newest first.
        Returns (total in library, [(id, [artist names])])."""
        key = "track" if kind == "tracks" else "album"
        page = self._req("GET", f"/me/{kind}", params={"limit": 50, "offset": offset})
        rows = []
        for it in page.get("items", []):
            obj = it.get(key) or {}
            if obj.get("id"):
                rows.append((obj["id"], self._artist_names(obj)))
        return page.get("total", 0), rows

    def my_playlists(self) -> list[dict]:
        """Playlists you own, with their snapshot ids. 'scout' marks the ones this tool made."""
        me = self._req("GET", "/me").get("id")
        out = []
        for pl in self._pages(f"{API}/me/playlists?limit=50", 1_000):
            if (pl.get("owner") or {}).get("id") != me:
                continue
            out.append({"id": pl["id"], "name": pl.get("name", ""), "snapshot": pl.get("snapshot_id"),
                        "scout": (pl.get("name") or "").startswith("Scout: ")})
        return out

    def playlist_uris(self, playlist_id: str) -> list[str]:
        """Track URIs currently in a playlist (used to spot tracks you removed from Scout playlists)."""
        url = f"{API}/playlists/{playlist_id}/items?limit=50&fields=next,items(item(uri),track(uri))"
        return [(e.get("item") or e.get("track") or {}).get("uri") for e in self._pages(url, 5_000)
                if (e.get("item") or e.get("track") or {}).get("uri")]

    PLAYLIST_FIELDS = "next,items(item(artists(name)),track(artists(name)))"

    def playlist_item_artists(self, playlist_id: str, max_items: int = 5_000) -> list[str]:
        """Artist names in one playlist. Asks for artist names only, which keeps responses small.
        Since Feb 2026 Spotify only returns the contents of playlists you own."""
        base = f"{API}/playlists/{playlist_id}/items?limit=50"
        try:
            entries = list(self._pages(f"{base}&fields={self.PLAYLIST_FIELDS}", max_items))
        except SpotifyRateLimited:
            raise
        except SpotifyError:
            entries = list(self._pages(base, max_items))   # in case the fields filter is refused
        names = []
        for entry in entries:
            names += self._artist_names(entry.get("item") or entry.get("track"))
        return names

    def followed_artists(self, max_artists: int = 5_000) -> list[str]:
        url = f"{API}/me/following?type=artist&limit=50"
        return [a["name"] for a in self._pages(url, max_artists, unwrap=lambda p: p.get("artists", {}))]

    def recent_artists(self) -> list[str]:
        names = []
        for item in self._req("GET", "/me/player/recently-played", params={"limit": 50}).get("items", []):
            names += self._artist_names(item.get("track"))
        return names

    # ---- finding tracks: one search per artist --------------------------------
    def artist_tracks(self, name: str, n: int, preferred: list[str] = (), artist_id: str | None = None):
        """Find up to n of an artist's tracks with a single search.
        Tracks named in `preferred` (e.g. Deezer's top tracks) come first.
        Returns ([{uri, name, url}], artist page url or None).
        Results are cached for 14 days, so an artist that comes up again costs no Spotify request."""
        key = f"{norm(name)}|{artist_id or ''}"
        hit = self._searches.get(key)
        if hit and (dt.date.today() - dt.date.fromisoformat(hit["date"])).days < self.SEARCH_TTL_DAYS:
            matches, artist_url = hit["matches"], hit["artist_url"]
        else:
            matches, artist_url = self._search_artist_tracks(name, artist_id)
            self._searches[key] = {"date": dt.date.today().isoformat(), "matches": matches, "artist_url": artist_url}
        rank = {norm(p): i for i, p in enumerate(preferred)}
        matches.sort(key=lambda t: rank.get(norm(t.get("name", "")), len(rank)))   # stable: keeps Spotify's order otherwise
        out, seen = [], set()
        for t in matches:
            k = norm(t.get("name", ""))
            if k in seen:
                continue
            seen.add(k)
            out.append(dict(t))
            if len(out) >= n:
                break
        return out, artist_url

    def _search_artist_tracks(self, name: str, artist_id: str | None):
        res = self._req("GET", "/search", params={"q": f'artist:"{name.replace(chr(34), "")}"', "type": "track", "limit": 10})
        matches, artist_url = [], None
        for t in res.get("tracks", {}).get("items", []):
            for a in t.get("artists", []):
                if (artist_id and a.get("id") == artist_id) or (not artist_id and norm(a.get("name", "")) == norm(name)):
                    artist_id = artist_id or a.get("id")   # lock onto the first exact match
                    artist_url = artist_url or (a.get("external_urls") or {}).get("spotify")
                    matches.append({"uri": t["uri"], "name": t["name"],
                                    "url": (t.get("external_urls") or {}).get("spotify")})
                    break
        return matches, artist_url

    # ---- output -----------------------------------------------------------
    def create_playlist(self, name: str, description: str, public: bool = False) -> dict:
        return self._req("POST", "/me/playlists", json={"name": name, "description": description, "public": public})

    def add_items(self, playlist_id: str, uris: list[str]) -> str | None:
        """Returns the playlist's new snapshot id, so later edits (your removals) can be spotted."""
        snapshot = None
        for i in range(0, len(uris), 100):
            snapshot = self._req("POST", f"/playlists/{playlist_id}/items", json={"uris": uris[i:i + 100]}).get("snapshot_id")
        return snapshot
