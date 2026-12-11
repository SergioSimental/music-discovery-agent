"""A polite JSON HTTP client: disk cache, rate limiting, and retries for both "slow down" replies
and dropped connections."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from urllib.parse import urlparse

import requests

from . import safeio

import os

# Some services (Discogs especially) refuse requests whose User-Agent looks generic. Set
# MUSIC_SCOUT_USER_AGENT in .env to identify yourself, e.g. "MusicScout/0.2 (you@example.com)".
DEFAULT_USER_AGENT = "MusicScout/0.2 (personal music discovery tool; python-requests)"


def user_agent() -> str:
    return os.getenv("MUSIC_SCOUT_USER_AGENT") or DEFAULT_USER_AGENT   # read late, after .env is loaded
ATTEMPTS = 6
_BROKEN = object()   # a cache file that exists but can't be read (a cached "null" is a real answer)


class ServiceUnavailable(RuntimeError):
    """A service (Deezer, MusicBrainz, Last.fm) couldn't be reached even after several retries."""

    def __init__(self, url: str, reason: str):
        self.host = urlparse(url).netloc
        self.reason = reason
        # It answered, but with something that can't be read (see musicbrainz.py): handled like an outage.
        self.unreadable = reason.startswith("unreadable")
        super().__init__(f"{self.host} sent an {reason}" if self.unreadable else f"{self.host} unreachable: {reason}")


class CachedClient:
    def __init__(self, cache_dir: Path, min_interval: float = 0.0, ttl_hours: float = 72,
                 headers: dict | None = None):
        self.extra_headers = headers or {}
        self.session = self._new_session()
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.min_interval = min_interval
        self.ttl = ttl_hours * 3600
        self._last = 0.0

    def _new_session(self) -> requests.Session:
        s = requests.Session()
        s.headers["User-Agent"] = user_agent()
        s.headers.update(getattr(self, "extra_headers", {}))
        return s

    def get_json(self, url: str, params: dict | None = None, cache: bool = True, retry_if=None, valid=None):
        """retry_if: optional function(data) -> True when the response is a 'slow down' error
        reported inside a normal 200 response (Deezer does this). Such responses are retried, never cached.
        valid: optional function(data) -> True when the answer has the shape the caller can read. An answer
        that fails it is still returned (the caller uses what it can and notes the rest) but never cached,
        and a cached copy that fails it is fetched again: one bad answer mustn't repeat for weeks.
        Raises ServiceUnavailable if the service can't be reached after several tries."""
        key = hashlib.sha256((url + json.dumps(params or {}, sort_keys=True)).encode()).hexdigest()
        path = self.cache_dir / f"{key}.json"
        if cache and path.exists() and time.time() - path.stat().st_mtime < self.ttl:
            cached = safeio.read_json(path, default=_BROKEN)
            if cached is not _BROKEN and (cached is None or valid is None or _safe_valid(valid, cached)):
                return cached
            # half-written or garbled: ask again and replace it

        reason = "unknown error"
        for attempt in range(ATTEMPTS):
            wait = self.min_interval - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()
            backoff = min(2 ** (attempt + 1), 30)    # 2, 4, 8, 16, 30 seconds
            try:
                resp = self.session.get(url, params=params, timeout=30)
            except (requests.ConnectionError, requests.Timeout) as e:
                # Dropped or reset connection: start a fresh connection and try again.
                reason = type(e).__name__
                self.session = self._new_session()
                time.sleep(backoff)
                continue
            if resp.status_code in (429, 503):
                reason = f"HTTP {resp.status_code}"
                time.sleep(min(float(resp.headers.get("Retry-After", backoff)), 60))
                continue
            if resp.status_code in (500, 502, 504):
                reason = f"HTTP {resp.status_code}"
                time.sleep(backoff)
                continue
            if resp.status_code == 404:
                data = None
                break
            if resp.status_code >= 400:
                # Refused (bad request, forbidden...): retrying won't help, and it must not crash the run.
                raise ServiceUnavailable(url, f"HTTP {resp.status_code}")
            try:
                data = resp.json()
            except ValueError:
                reason = "garbled response"
                time.sleep(backoff)
                continue
            if retry_if and retry_if(data):
                reason = "rate limited"
                time.sleep(backoff)
                continue
            break
        else:
            raise ServiceUnavailable(url, f"{reason} after {ATTEMPTS} tries")

        if cache and (data is None or valid is None or _safe_valid(valid, data)):
            safeio.write_json(path, data)
        return data


def _safe_valid(valid, data) -> bool:
    try:
        return bool(valid(data))
    except Exception:  # noqa: BLE001 - a checker that trips over the data means the data isn't readable
        return False
