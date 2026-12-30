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
                      log_recent_plays, publish_preview, run_going, run_lock)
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
    live_home: Path | None = None         # Test mode only: Live's folder, for "Copy my Live data into Test"

    @classmethod
    def load(cls, paths: Paths, environ=os.environ, live_home: Path | None = None) -> "AppContext":
        saved = AppSettings.load(paths.settings)
        overrides = tuple(k for k, v in ENV_KEYS.items() if environ.get(v, "").strip())
        return cls(paths, saved.with_env(environ), saved, Vault(paths.vault_fallback, service=paths.vault_service),
                   AppPrefs.load(paths.app_prefs), overrides, live_home)

    @property
    def test(self) -> bool:
        return self.paths.test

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
            make_spotify=None, make_services=None, interactive: bool = True) -> RunOutcome:
    """One run from the window. Never raises: every problem comes back as RunOutcome.message (and .kind).
    Everything it says (log lines and the message) passes through redact().
    interactive=False (a scheduled run): never opens the browser to sign in; a missing sign-in is kind "signin"."""
    shown_log = log
    log = lambda line: shown_log(redact(line))   # noqa: E731
    opts = replace(opts, test=ctx.test)   # Test mode's playlists are always private and named [TEST]
    outcome = _run_job(ctx, opts, log=log, progress=progress, should_stop=should_stop, today=today,
                       make_spotify=make_spotify, make_services=make_services, interactive=interactive)
    outcome.message = redact(outcome.message)
    return outcome


def _run_job(ctx: AppContext, opts: RunOptions, *, log, progress, should_stop, today, make_spotify,
             make_services, interactive=True) -> RunOutcome:
    stop = should_stop or (lambda: False)
    problem = setup_problem(ctx.settings)
    if problem:
        return RunOutcome(code=1, message=problem, kind="setup")
    if client_id_problem(ctx.settings.spotify_client_id):
        log(f"Note: {client_id_problem(ctx.settings.spotify_client_id)}")
    if ctx.settings.user_agent:
        os.environ.setdefault("MUSIC_SCOUT_USER_AGENT", ctx.settings.user_agent)
    opts = replace(opts, lastfm_user=opts.lastfm_user or ctx.settings.lastfm_username or None)
    ctx.paths.ensure()
    try:
        spotify = (make_spotify or ctx.make_spotify)(opts.public, log)
        try:
            if not interactive and not spotify.signed_in():
                return RunOutcome(code=1, kind="signin", message=SIGN_IN_NEEDED)
            ensure_signed_in(spotify, ctx.paths.cache, log, should_stop=stop)
        except SpotifyError as e:
            return RunOutcome(code=2, kind="network", message=f"Couldn't check your Spotify sign-in ({e}). Check "
                                                              "your internet connection and try again.")
        if stop():
            return RunOutcome(cancelled=True, message="Stopped before the run started.")
        with run_lock(ctx.paths):
            services = (make_services or build_services)(ctx.paths, ctx.vault, log)
            outcome = execute(ctx.paths, opts, spotify, services, today=today or dt.date.today(), log=log,
                              err=log, progress=progress, should_stop=stop)
        return outcome
    except SignInError as e:
        return RunOutcome(code=1, kind="signin", message=f"Stopped: {e}")
    except RunBusy as e:
        return RunOutcome(code=1, kind="busy", message=f"Stopped: {e}.")
    except Exception as e:  # noqa: BLE001 - the window must always get an answer
        log("".join(traceback.format_exception_only(type(e), e)).strip())
        return RunOutcome(code=2, kind="error", message=f"Something went wrong ({type(e).__name__}). The details are in the run's "
                                          "log; your learning log and earlier reports are unchanged.")


SIGN_IN_NEEDED = "Your Spotify sign-in has expired. Sign in again, and it'll try once more."


def play_check_job(ctx: AppContext, *, log=lambda *_: None, today: dt.date | None = None,
                   make_spotify=None) -> tuple[bool, str]:
    """The daily play check: one Spotify request noting which Scout artists you played recently. Silent and never
    raises; never opens the browser. Returns (done, what happened) and skips when a run holds the lock."""
    if setup_problem(ctx.settings):
        return False, "not set up"
    try:
        spotify = (make_spotify or ctx.make_spotify)(False, log)
        if not spotify.signed_in():
            return False, "not signed in"
        with run_lock(ctx.paths):
            played = log_recent_plays(ctx.paths, spotify, today or dt.date.today(), log)
        return True, redact(f"Scout artists you played: {', '.join(played) or 'none'}.")
    except RunBusy:
        return False, "a run is going"
    except Exception as e:  # noqa: BLE001 - a background check must never take the app down
        return False, redact(f"{type(e).__name__}: {str(e)[:120]}")


def recheck_job(ctx: AppContext, *, log=lambda *_: None, today: dt.date | None = None, make_services=None,
                limit: int | None = None) -> dict:
    """One batch of the background re-check of turned-away artists (recheck.py). Never raises; skips when a
    run holds the lock. Returns recheck_batch's counts, or {"busy": True} / {"error": "..."}."""
    from ..recheck import BATCH, already_recommended, recheck_batch
    try:
        with run_lock(ctx.paths):
            services = (make_services or build_services)(ctx.paths, ctx.vault, log=lambda *_: None)
            return recheck_batch(ctx.paths.cache, services, today or dt.date.today(), limit or BATCH, log,
                                 already=already_recommended(ctx.paths.data / "scout_log.json"))
    except RunBusy:
        return {"busy": True}
    except Exception as e:  # noqa: BLE001 - a background check must never take the app down
        return {"error": redact(f"{type(e).__name__}: {str(e)[:120]}")}


def genre_job(ctx: AppContext, wanted: dict[str, str], *, styles: bool = True, should_stop=lambda: False,
              today: dt.date | None = None, make_services=None) -> dict:
    """One batch of genre lookups for Insights (genres.py). wanted: insights.genre_wanted's names; styles: Discogs may
    be asked. Never raises. It doesn't take the run lock, so it never holds up a run: it stops as soon as one starts. Returns genres.batch's counts, {"busy": True} or {"error": "..."}."""
    from .. import genres
    try:
        if run_going(ctx.paths):
            return {"busy": True}
        services = (make_services or build_services)(ctx.paths, ctx.vault, log=lambda *_: None)
        return genres.batch(ctx.paths.cache, wanted, services.dates, services.mb, today or dt.date.today(),
                            should_stop=lambda: should_stop() or run_going(ctx.paths),
                            extra=services.extra if styles else None)
    except Exception as e:  # noqa: BLE001 - a background check must never take the app down
        return {"error": redact(f"{type(e).__name__}: {str(e)[:120]}")}


def try_list_job(ctx: AppContext, *, should_stop=lambda: False, today: dt.date | None = None, make_services=None) -> dict:
    """Find the similar artists that Maps suggests genres from (maps.py). The same rules and answers as genre_job."""
    from .. import appdata, maps
    try:
        if run_going(ctx.paths):
            return {"busy": True}
        fb, _why = appdata.open_feedback(ctx.paths)
        if fb is None:
            return {"looked": 0, "left": 0, "failed": False}
        services = (make_services or build_services)(ctx.paths, ctx.vault, log=lambda *_: None)
        return maps.find(ctx.paths, fb, services.dates, today or dt.date.today(),
                         should_stop=lambda: should_stop() or run_going(ctx.paths))
    except Exception as e:  # noqa: BLE001 - a background check must never take the app down
        return {"error": redact(f"{type(e).__name__}: {str(e)[:120]}")}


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


def publish_job(ctx: AppContext, opts: RunOptions, result, *, log, today: dt.date | None = None,
                make_spotify=None) -> RunOutcome:
    """Make a preview's picks into the playlist ("Make it a playlist"). Never raises; everything it says passes
    through redact(). Same sign-in check and run lock as a run."""
    shown_log = log
    log = lambda line: shown_log(redact(line))   # noqa: E731
    problem = setup_problem(ctx.settings)
    if problem:
        return RunOutcome(code=1, message=problem)
    try:
        spotify = (make_spotify or ctx.make_spotify)(opts.public, log)
        try:
            ensure_signed_in(spotify, ctx.paths.cache, log)
        except SpotifyError as e:
            return RunOutcome(code=2, message=redact(f"Couldn't check your Spotify sign-in ({e}). Check your "
                                                     "internet connection and try again."))
        with run_lock(ctx.paths):
            outcome = publish_preview(ctx.paths, replace(opts, dry_run=False, test=ctx.test), spotify, result,
                                      today=today or dt.date.today(), log=log, err=log)
    except SignInError as e:
        return RunOutcome(code=1, message=redact(f"Stopped: {e}"))
    except RunBusy as e:
        return RunOutcome(code=1, message=f"Stopped: {e}.")
    except Exception as e:  # noqa: BLE001 - the window must always get an answer
        log("".join(traceback.format_exception_only(type(e), e)).strip())
        return RunOutcome(code=2, message=f"Something went wrong ({type(e).__name__}). Your learning log and "
                                          "reports are unchanged.")
    outcome.message = redact(outcome.message)
    return outcome


@dataclass
class SignInResult:
    """What the setup wizard's sign-in step shows. kind: ok, not_allowed, declined, no_reply, error."""
    kind: str
    detail: str = ""        # ok: the account's name; otherwise the message
    name: str = ""


def wizard_sign_in(ctx: AppContext, *, log, should_stop=None, make_spotify=None) -> SignInResult:
    """Sign in, then ask Spotify who's signed in. That second step is where an account that isn't allowed to use
    this developer app shows up (Spotify answers 403), so the wizard can say how to fix it right away."""
    shown_log = log
    log = lambda line: shown_log(redact(line))   # noqa: E731
    problem = setup_problem(ctx.settings)
    if problem:
        return SignInResult("error", problem)
    try:
        spotify = (make_spotify or ctx.make_spotify)(False, log)
        spotify.sign_in(force=True, should_stop=should_stop)
        (ctx.paths.cache / "spotify_token.json").unlink(missing_ok=True)
    except SignInError as e:
        msg = redact(str(e))
        kind = ("declined" if "declined" in msg or "stopped before it finished" in msg
                else "no_reply" if msg.startswith("No reply from Spotify") else "error")
        return SignInResult(kind, msg)
    except Exception as e:  # noqa: BLE001
        return SignInResult("error", redact(f"Couldn't sign in ({type(e).__name__}: {str(e)[:120]})."))
    try:
        me = spotify.me()
    except SpotifyError as e:
        if "-> 403" in str(e):
            return SignInResult("not_allowed", "Spotify says this account can't use your app yet.")
        return SignInResult("ok", "")   # signed in; who it is can wait
    name = (me.get("display_name") or me.get("id") or "") if isinstance(me, dict) else ""
    return SignInResult("ok", name, name)


def save_discogs_token(ctx: AppContext, token: str) -> str | None:
    """Keep a Discogs personal token in the password store. Returns a problem, or None."""
    token = token.strip()
    if not token or not token.isascii() or not token.isprintable() or " " in token or len(token) > 200:
        return "That doesn't look like a Discogs token (it's one word of letters and numbers, from discogs.com › " \
               "Settings › Developers)."
    try:
        ctx.vault.set(DISCOGS_KEY, token)
    except Exception as e:  # noqa: BLE001
        return f"Couldn't save the token in the password store ({type(e).__name__})."
    return None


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
