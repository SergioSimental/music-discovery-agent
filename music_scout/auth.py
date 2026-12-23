"""Spotify sign-in with PKCE: only a Client ID is needed, never a Client Secret.

How a sign-in goes:
  1. Scout makes a one-time code verifier and a random `state` value, and opens Spotify's sign-in page in
     the browser.
  2. Spotify sends the browser back to http://127.0.0.1:<port>/<path>. Scout listens there, on this
     computer's loopback address only, for that one reply, then stops listening.
  3. The reply must carry the same `state`; then Scout trades the code (plus the verifier) for tokens.

Only the refresh token and its permissions are stored, in the system's password store (vault.py). The
short-lived access token stays in memory.
"""
from __future__ import annotations

import json
import secrets
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import TCPServer
from urllib.parse import parse_qs, urlparse

from spotipy.cache_handler import CacheHandler
from spotipy.oauth2 import SpotifyPKCE

SIGN_IN_TIMEOUT = 300   # seconds to wait for the browser to come back

PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Music Scout</title></head>
<body style="font-family: system-ui, sans-serif; max-width: 32rem; margin: 4rem auto; line-height: 1.5">
<h1 style="font-size: 1.4rem">{title}</h1><p>{body}</p></body></html>"""


class SignInError(RuntimeError):
    """The sign-in didn't complete. The message says what happened and what to do, in plain words."""


class SignInNeeded(SignInError):
    """No usable sign-in and asking now isn't possible (for example in a background run)."""


def _redirect_hint(redirect_uri: str) -> str:
    return (f"If Spotify showed an error page instead, check two things in your app on developer.spotify.com: "
            f"the Client ID matches, and the redirect address is exactly {redirect_uri}")


class _Server(HTTPServer):
    # On Windows, address reuse would let another program bind the same port at the same time.
    allow_reuse_address = not sys.platform.startswith("win")

    def server_bind(self):
        """HTTPServer also looks up this computer's network name here, which nothing uses. On some Macs that takes
        over half a minute, and the browser only opens after it."""
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def receive_code(redirect_uri: str, state: str, open_url, timeout: float = SIGN_IN_TIMEOUT,
                 clock=time.monotonic, should_stop=None) -> str:
    """Listen on 127.0.0.1:<port> for Spotify's reply to one sign-in and return the authorization code.

    Requests to any other path (a browser asking for /favicon.ico, say) get a 404 and don't count. The first
    request to the redirect path ends the wait either way; its `state` must match. should_stop(): optional;
    checked twice a second, it ends the wait (the app's Stop button)."""
    u = urlparse(redirect_uri)
    port, path = u.port, u.path or "/"
    result: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - the http.server name
            parsed = urlparse(self.path)
            if parsed.path != path or result:
                self.send_response(404)
                self.end_headers()
                return
            q = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}
            if q.get("state") != state:
                result["error"] = "state"
            elif "error" in q:
                result["error"] = q["error"]
            elif q.get("code"):
                result["code"] = q["code"]
            else:
                result["error"] = "no code"
            ok = "code" in result
            body = PAGE.format(
                title="Signed in to Spotify" if ok else "Sign-in didn't complete",
                body="You can close this tab and go back to Music Scout." if ok
                else "Go back to Music Scout for what to do next.")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))

        def log_message(self, *args):   # nothing to the console: the URL holds the one-time code
            return

    try:
        server = _Server(("127.0.0.1", port), Handler)
    except OSError as e:
        raise SignInError(f"Couldn't listen on 127.0.0.1:{port} for the Spotify sign-in; another program may be "
                          f"using that port ({e.strerror or e}). Close it and try again, or use another port in "
                          "both your Spotify app's redirect address and Music Scout's settings.") from None
    server.timeout = 0.5
    try:
        open_url()
        deadline = clock() + timeout
        while not result and clock() < deadline:
            if should_stop is not None and should_stop():
                result["error"] = "stopped"
                break
            server.handle_request()
    finally:
        server.server_close()

    if "code" in result:
        return result["code"]
    err = result.get("error")
    if err is None:
        raise SignInError(f"No reply from Spotify within {int(timeout // 60)} minutes, so the sign-in was "
                          f"stopped. {_redirect_hint(redirect_uri)}.")
    if err == "access_denied":
        raise SignInError("The Spotify sign-in was declined, so Music Scout can't read your library. Run it "
                          "again and choose Agree to continue.")
    if err == "stopped":
        raise SignInError("The Spotify sign-in was stopped before it finished. Sign in again when you're ready.")
    if err == "state":
        raise SignInError("The sign-in reply didn't match this sign-in, so it was ignored for safety. Try again.")
    raise SignInError(f"Spotify didn't complete the sign-in ({err}). {_redirect_hint(redirect_uri)}.")


class TokenStore(CacheHandler):
    """spotipy's token cache, kept in the password store. Only the refresh token and its permissions are
    stored; the access token lives in memory and is refreshed when needed."""

    def __init__(self, vault, client_id: str):
        self.vault = vault
        self.key = f"spotify-sign-in:{client_id}"   # a different Client ID never reuses this sign-in
        self._mem: dict | None = None

    def get_cached_token(self):
        if self._mem:
            return self._mem
        try:
            saved = json.loads(self.vault.get(self.key) or "null")
        except ValueError:
            saved = None
        if not (isinstance(saved, dict) and isinstance(saved.get("refresh_token"), str)
                and isinstance(saved.get("scope"), str)):
            return None
        # expires_at 0: spotipy sees it as expired and refreshes it before the first request.
        return {"access_token": "", "token_type": "Bearer", "expires_in": 0, "expires_at": 0,
                "refresh_token": saved["refresh_token"], "scope": saved["scope"]}

    def save_token_to_cache(self, token_info):
        self._mem = dict(token_info)
        if isinstance(token_info.get("refresh_token"), str):
            self.vault.set(self.key, json.dumps({"refresh_token": token_info["refresh_token"],
                                                 "scope": token_info.get("scope", "")}))

    def signed_in(self) -> bool:
        return self.get_cached_token() is not None

    def clear(self) -> None:
        self._mem = None
        self.vault.delete(self.key)


class ScoutPKCE(SpotifyPKCE):
    """spotipy's PKCE flow, with Scout's own listener (receive_code) for the browser's reply."""

    def __init__(self, client_id: str, redirect_uri: str, scope: str, token_store: TokenStore,
                 opener=None, timeout: float = SIGN_IN_TIMEOUT, log=print):
        super().__init__(client_id=client_id, redirect_uri=redirect_uri, scope=scope,
                         state=secrets.token_urlsafe(24), cache_handler=token_store, open_browser=True)
        self._opener = opener or webbrowser.open
        self._timeout = timeout
        self._log = log
        self.should_stop = None   # set by Spotify.sign_in: the app's Stop button

    def _open(self) -> None:
        url = self.get_authorize_url(self.state)
        self._log("Opening your browser to sign in to Spotify...")
        try:
            opened = self._opener(url)
        except webbrowser.Error:
            opened = False
        if opened is False:
            self._log(f"Couldn't open a browser. Open this address to sign in:\n  {url}")

    def _get_auth_response(self, open_browser=None):
        return receive_code(self.redirect_uri, self.state, self._open, self._timeout, should_stop=self.should_stop)
