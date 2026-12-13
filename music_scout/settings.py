"""Settings that aren't secrets, kept in settings.json in the app-data folder.

The command line also reads them from .env (SPOTIFY_CLIENT_ID, SPOTIFY_REDIRECT_URI, MUSIC_SCOUT_USER_AGENT,
LASTFM_USERNAME); a value in .env wins over settings.json, so an existing setup keeps working unchanged.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from urllib.parse import urlparse

from . import safeio

DEFAULT_REDIRECT = "http://127.0.0.1:8888/callback"
ENV_KEYS = {
    "spotify_client_id": "SPOTIFY_CLIENT_ID",
    "redirect_uri": "SPOTIFY_REDIRECT_URI",
    "user_agent": "MUSIC_SCOUT_USER_AGENT",
    "lastfm_username": "LASTFM_USERNAME",
}
CLIENT_ID_RE = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class AppSettings:
    spotify_client_id: str = ""
    redirect_uri: str = DEFAULT_REDIRECT
    user_agent: str = ""
    lastfm_username: str = ""

    @classmethod
    def load(cls, path: Path) -> "AppSettings":
        """Missing, unreadable or wrong-shaped file -> defaults for whatever can't be read."""
        raw = safeio.read_json(Path(path), default={})
        if not isinstance(raw, dict):
            return cls()
        known = {f.name for f in fields(cls)}
        return cls(**{k: v.strip() for k, v in raw.items() if k in known and isinstance(v, str)})

    def save(self, path: Path) -> None:
        safeio.write_json(Path(path), asdict(self), indent=1, sort_keys=True)

    def with_env(self, environ) -> "AppSettings":
        """Values set in the environment (or .env) win."""
        return replace(self, **{k: environ[v].strip() for k, v in ENV_KEYS.items() if environ.get(v, "").strip()})


def client_id_problem(client_id: str) -> str | None:
    """None if it looks like a Spotify Client ID (32 lowercase hex characters), else what's wrong."""
    s = (client_id or "").strip()
    if not s:
        return "No Spotify Client ID yet."
    if not CLIENT_ID_RE.fullmatch(s.lower()):
        return ("That doesn't look like a Spotify Client ID: it should be 32 letters and numbers, from your app's "
                "page on developer.spotify.com (Settings -> Basic Information).")
    return None


def redirect_problem(uri: str) -> str | None:
    """None if Scout can receive the Spotify sign-in at this address, else what's wrong.
    It must be http://127.0.0.1:<port>/<path>: Spotify no longer accepts "localhost", and Scout listens only
    on this computer's loopback address."""
    try:
        u = urlparse(uri or "")
        port = u.port
    except ValueError:
        return f"The redirect address {uri!r} isn't a valid address."
    if u.scheme != "http" or u.hostname != "127.0.0.1" or not port:
        return (f"The redirect address must look like {DEFAULT_REDIRECT} (http, 127.0.0.1 and a port); "
                f"it is {uri!r}. Use the same address in your Spotify app's settings.")
    return None
