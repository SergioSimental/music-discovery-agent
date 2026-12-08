"""A polite JSON HTTP client: disk cache, rate limiting, and retries for both "slow down" replies
and dropped connections."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from urllib.parse import urlparse

import requests

USER_AGENT = "MusicScout/0.1 (personal music discovery script)"
ATTEMPTS = 6


class ServiceUnavailable(RuntimeError):
    """A service (Deezer, MusicBrainz, Last.fm) couldn't be reached even after several retries."""

    def __init__(self, url: str, reason: str):
        self.host = urlparse(url).netloc
        super().__init__(f"{self.host} unreachable: {reason}")


class CachedClient:
    def __init__(self, cache_dir: Path, min_interval: float = 0.0, ttl_hours: float = 72):
        self.session = self._new_session()
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.min_interval = min_interval
        self.ttl = ttl_hours * 3600
        self._last = 0.0

    @staticmethod
    def _new_session() -> requests.Session:
        s = requests.Session()
        s.headers["User-Agent"] = USER_AGENT
        return s

    def get_json(self, url: str, params: dict | None = None, cache: bool = True, retry_if=None):
        """retry_if: optional function(data) -> True when the response is a 'slow down' error
        reported inside a normal 200 response (Deezer does this). Such responses are retried, never cached.
        Raises ServiceUnavailable if the service can't be reached after several tries."""
        key = hashlib.sha256((url + json.dumps(params or {}, sort_keys=True)).encode()).hexdigest()
        path = self.cache_dir / f"{key}.json"
        if cache and path.exists() and time.time() - path.stat().st_mtime < self.ttl:
            return json.loads(path.read_text(encoding="utf-8"))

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
            resp.raise_for_status()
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

        if cache:
            path.write_text(json.dumps(data), encoding="utf-8")
        return data
