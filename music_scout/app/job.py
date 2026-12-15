"""What the app does when you press Run now or Preview, and the app's shared state. No Qt here: the window
runs run_job() on a background thread, and tests call it directly.

It goes through the same steps as the command line (scout.py): the same checks, the same sign-in, the same
run lock and runner.execute(), so a run from the window gives the same picks and report.
"""
from __future__ import annotations

import datetime as dt
import os
import re
import traceback
from dataclasses import dataclass, replace
from pathlib import Path

from ..auth import SignInError, TokenStore
from ..paths import Paths
from ..runner import (DISCOGS_KEY, RunBusy, RunOptions, RunOutcome, build_services, ensure_signed_in, execute,
                      run_lock)
from ..settings import AppSettings, ENV_KEYS, client_id_problem, redirect_problem
from ..spotify import Spotify, SpotifyError
from ..vault import Vault
from .prefs import AppPrefs


_SECRETS = [
    # "Authorization: Bearer abc..." / "Bearer abc..."
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9\-._~+/]+=*"), r"\1 [hidden]"),
    # "Discogs token=abc..."
    (re.compile(r"(?i)\b(discogs\s+token\s*=\s*)[^\s,'\"}]+"), r"\1[hidden]"),
    # access_token=..., "refresh_token": "...", client_secret=..., code=..., token: ...
    (re.compile(r"(?i)\b((?:access|refresh|id)_token|client_secret|code_verifier|api_key|token|code|key)"
                r"(\"?\s*[:=]\s*\"?)[A-Za-z0-9\-._~+/]{8,}=*"), r"\1\2[hidden]"),
]


def redact(text: str) -> str:
    """Hide anything that looks like a sign-in token or key before it's shown in the window: the run log, the
    error box and status messages. Unexpected errors from other libraries are shown, so this is a safety net."""
    out = str(text)
    for pattern, repl in _SECRETS:
        out = pattern.sub(repl, out)
    return out


@dataclass
class AppContext:
    paths: Paths
    settings: AppSettings          # with .env values applied, as runs use them
    saved_settings: AppSettings    # just what's in settings.json, for the Settings page
    vault: Vault
    prefs: AppPrefs
    env_overrides: tuple[str, ...] = ()   # settings fields that .env / the environment set

    @classmethod
    def load(cls, paths: Paths, environ=os.environ) -> "AppContext":
        saved = AppSettings.load(paths.settings)
        overrides = tuple(k for k, v in ENV_KEYS.items() if environ.get(v, "").strip())
        return cls(paths, saved.with_env(environ), saved, Vault(paths.vault_fallback),
                   AppPrefs.load(paths.app_prefs), overrides)

    def reload_settings(self, environ=os.environ) -> None:
        self.saved_settings = AppSettings.load(self.paths.settings)
        self.settings = self.saved_settings.with_env(environ)

    def tokens(self) -> TokenStore:
        return TokenStore(self.vault, self.settings.spotify_client_id)

    def signed_in(self) -> bool:
        """From the password store only: no network. True means a sign-in is saved, not that it still works."""
        if not self.settings.spotify_client_id:
            return False
        try:
            return self.tokens().signed_in()
        except Exception:  # noqa: BLE001 - a password store error shows as "not signed in"
            return False

    def discogs_connected(self) -> bool:
        if os.getenv("DISCOGS_TOKEN"):
            return True
        try:
            return bool(self.vault.get(DISCOGS_KEY))
        except Exception:  # noqa: BLE001
            return False

    def make_spotify(self, public: bool, log) -> Spotify:
        s = self.settings
        return Spotify(s.spotify_client_id, s.redirect_uri, self.tokens(),
                       search_cache=str(self.paths.cache / "spotify_searches.json"), public=public, log=log)


def setup_problem(settings: AppSettings) -> str | None:
    """Why a run can't start yet, in words for the window; None if it can."""
    if not settings.spotify_client_id:
        return "Add your Spotify Client ID in Settings first."
    p = redirect_problem(settings.redirect_uri)
    if p:
        return p
    return None


def run_job(ctx: AppContext, opts: RunOptions, *, log, progress=None, should_stop=None, today: dt.date | None = None,
            make_spotify=None, make_services=None) -> RunOutcome:
    """One run from the window. Never raises: every problem comes back as RunOutcome.message.
    Everything it says (log lines and the message) passes through redact()."""
    shown_log = log
    log = lambda line: shown_log(redact(line))   # noqa: E731
    outcome = _run_job(ctx, opts, log=log, progress=progress, should_stop=should_stop, today=today,
                       make_spotify=make_spotify, make_services=make_services)
    outcome.message = redact(outcome.message)
    return outcome


def _run_job(ctx: AppContext, opts: RunOptions, *, log, progress, should_stop, today, make_spotify,
             make_services) -> RunOutcome:
    stop = should_stop or (lambda: False)
    problem = setup_problem(ctx.settings)
    if problem:
        return RunOutcome(code=1, message=problem)
    if client_id_problem(ctx.settings.spotify_client_id):
        log(f"Note: {client_id_problem(ctx.settings.spotify_client_id)}")
    if ctx.settings.user_agent:
        os.environ.setdefault("MUSIC_SCOUT_USER_AGENT", ctx.settings.user_agent)
    opts = replace(opts, lastfm_user=opts.lastfm_user or ctx.settings.lastfm_username or None)
    ctx.paths.ensure()
    try:
        spotify = (make_spotify or ctx.make_spotify)(opts.public, log)
        try:
            ensure_signed_in(spotify, ctx.paths.cache, log, should_stop=stop)
        except SpotifyError as e:
            return RunOutcome(code=2, message=f"Couldn't check your Spotify sign-in ({e}). Check your internet "
                                              "connection and try again.")
        if stop():
            return RunOutcome(cancelled=True, message="Stopped before the run started.")
        with run_lock(ctx.paths):
            services = (make_services or build_services)(ctx.paths, ctx.vault, log)
            outcome = execute(ctx.paths, opts, spotify, services, today=today or dt.date.today(), log=log,
                              err=log, progress=progress, should_stop=stop)
        return outcome
    except SignInError as e:
        return RunOutcome(code=1, message=f"Stopped: {e}")
    except RunBusy as e:
        return RunOutcome(code=1, message=f"Stopped: {e}.")
    except Exception as e:  # noqa: BLE001 - the window must always get an answer
        log("".join(traceback.format_exception_only(type(e), e)).strip())
        return RunOutcome(code=2, message=f"Something went wrong ({type(e).__name__}). The details are in the run's "
                                          "log; your learning log and earlier reports are unchanged.")


def sign_in_job(ctx: AppContext, *, log, should_stop=None, force: bool = True, make_spotify=None) -> str | None:
    """Sign in (again) from Settings. Returns None when signed in, else what went wrong."""
    problem = setup_problem(ctx.settings)
    if problem:
        return problem
    shown_log = log
    log = lambda line: shown_log(redact(line))   # noqa: E731
    try:
        spotify = (make_spotify or ctx.make_spotify)(False, log)
        spotify.sign_in(force=force, should_stop=should_stop)
        (ctx.paths.cache / "spotify_token.json").unlink(missing_ok=True)
        return None
    except SignInError as e:
        return redact(str(e))
    except Exception as e:  # noqa: BLE001
        return redact(f"Couldn't sign in ({type(e).__name__}: {str(e)[:120]}).")


def save_settings(ctx: AppContext, client_id: str, redirect_uri: str, lastfm_username: str) -> str | None:
    """Save the Settings page's Spotify and Last.fm fields to settings.json. Returns a problem, or None."""
    client_id, redirect_uri = client_id.strip(), redirect_uri.strip()
    p = (client_id_problem(client_id) if client_id else None) or redirect_problem(redirect_uri)
    if p:
        return p
    lastfm = lastfm_username.strip()
    if lastfm and (len(lastfm) > 64 or not all(c.isalnum() or c in "_-." for c in lastfm)):
        return "That doesn't look like a Last.fm username (letters, numbers, - _ and . only)."
    new = replace(ctx.saved_settings, spotify_client_id=client_id.lower(), redirect_uri=redirect_uri,
                  lastfm_username=lastfm)
    ctx.paths.home.mkdir(parents=True, exist_ok=True)
    new.save(ctx.paths.settings)
    ctx.reload_settings()
    return None


def project_root() -> Path:
    """The folder holding scout.py when run from a checkout, for .env and the one-time data move."""
    return Path(__file__).resolve().parents[2]
