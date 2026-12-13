"""Phase 1 of the desktop app: Spotify sign-in with PKCE (no client secret) and the system password store."""
import json
import os
import socket
import stat
import threading
import time
from urllib.parse import parse_qs, urlparse

import pytest
import requests
from spotipy.oauth2 import SpotifyOauthError

from music_scout import auth as auth_mod
from music_scout.auth import SignInError, SignInNeeded, TokenStore, receive_code
from music_scout.spotify import Spotify, SpotifyError
from music_scout.vault import MemoryVault, Vault
from test_scout import QUIET, TODAY, FakeMB, FakeSource, FakeSpotify  # noqa: E402

CID = "0123456789abcdef0123456789abcdef"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def redirect(port=None, path="/callback"):
    return f"http://127.0.0.1:{port or free_port()}{path}"


def browser_hits(uri, *queries, delay=0.05):
    """Like a browser coming back from Spotify: GET the redirect address with each query, in the background."""
    def go():
        time.sleep(delay)
        for q in queries:
            path = q if q.startswith("/") else urlparse(uri).path + "?" + q
            try:
                requests.get(f"http://127.0.0.1:{urlparse(uri).port}{path}", timeout=5)
            except requests.RequestException:
                pass
    return lambda: threading.Thread(target=go, daemon=True).start()


# ---- the loopback listener ------------------------------------------------------------------------
def test_listener_returns_the_code():
    uri = redirect()
    assert receive_code(uri, "s1", browser_hits(uri, "code=abc&state=s1"), timeout=5) == "abc"


def test_listener_ignores_other_paths_like_favicon():
    uri = redirect()
    assert receive_code(uri, "s1", browser_hits(uri, "/favicon.ico", "/other?code=x&state=s1",
                                                "code=real&state=s1"), timeout=5) == "real"


def test_listener_rejects_a_wrong_state():
    uri = redirect()
    with pytest.raises(SignInError, match="didn't match"):
        receive_code(uri, "s1", browser_hits(uri, "code=abc&state=forged"), timeout=5)


def test_listener_reports_a_declined_sign_in():
    uri = redirect()
    with pytest.raises(SignInError, match="declined"):
        receive_code(uri, "s1", browser_hits(uri, "error=access_denied&state=s1"), timeout=5)


def test_listener_reports_other_spotify_errors_with_a_hint():
    uri = redirect()
    with pytest.raises(SignInError, match="redirect address is exactly"):
        receive_code(uri, "s1", browser_hits(uri, "error=invalid_scope&state=s1"), timeout=5)


def test_listener_gives_up_after_the_timeout():
    t0 = time.monotonic()
    with pytest.raises(SignInError, match="No reply from Spotify"):
        receive_code(redirect(), "s1", lambda: None, timeout=1)
    assert time.monotonic() - t0 < 4


def test_listener_says_when_the_port_is_taken():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        with pytest.raises(SignInError, match="another program may be using that port"):
            receive_code(redirect(port), "s1", lambda: None, timeout=1)


def test_listener_closes_its_port_afterwards():
    port = free_port()
    uri = redirect(port)
    receive_code(uri, "s1", browser_hits(uri, "code=abc&state=s1"), timeout=5)
    # A second sign-in straight away can listen on the same port again.
    assert receive_code(uri, "s2", browser_hits(uri, "code=def&state=s2"), timeout=5) == "def"


def test_listener_only_listens_on_loopback(monkeypatch):
    bound = []
    real = auth_mod._Server.__init__

    def spy(self, addr, handler):
        bound.append(addr)
        real(self, addr, handler)
    monkeypatch.setattr(auth_mod._Server, "__init__", spy)
    uri = redirect()
    receive_code(uri, "s1", browser_hits(uri, "code=abc&state=s1"), timeout=5)
    assert bound[0][0] == "127.0.0.1"


def test_listener_page_never_shows_the_code():
    uri = redirect()
    pages = []

    def opener():
        def go():
            time.sleep(0.05)
            pages.append(requests.get(uri + "?code=secretcode&state=s1", timeout=5).text)
        threading.Thread(target=go, daemon=True).start()
    receive_code(uri, "s1", opener, timeout=5)
    time.sleep(0.1)
    assert "Signed in to Spotify" in pages[0] and "secretcode" not in pages[0]


# ---- where the sign-in is kept ----------------------------------------------------------------------
def test_store_keeps_only_the_refresh_token():
    v = MemoryVault()
    t = TokenStore(v, CID)
    t.save_token_to_cache({"access_token": "AAA", "refresh_token": "RRR", "scope": "a b", "expires_at": 9e9})
    saved = json.loads(v.get(f"spotify-sign-in:{CID}"))
    assert saved == {"refresh_token": "RRR", "scope": "a b"}
    assert t.get_cached_token()["access_token"] == "AAA"          # in memory for this run
    fresh = TokenStore(v, CID).get_cached_token()                 # the next run
    assert fresh["refresh_token"] == "RRR" and fresh["access_token"] == "" and fresh["expires_at"] == 0


def test_store_is_per_client_id():
    v = MemoryVault()
    TokenStore(v, CID).save_token_to_cache({"access_token": "A", "refresh_token": "R", "scope": "s"})
    assert TokenStore(v, "f" * 32).get_cached_token() is None


def test_store_treats_damaged_entries_as_signed_out():
    v = MemoryVault()
    for bad in ("not json", "[1]", '{"refresh_token": 5, "scope": "s"}', '{"scope": "s"}'):
        v.set(f"spotify-sign-in:{CID}", bad)
        assert TokenStore(v, CID).get_cached_token() is None


def test_store_clear_signs_out():
    v = MemoryVault()
    t = TokenStore(v, CID)
    t.save_token_to_cache({"access_token": "A", "refresh_token": "R", "scope": "s"})
    t.clear()
    assert t.get_cached_token() is None and v.get(f"spotify-sign-in:{CID}") is None


class FakeKeyring:
    def __init__(self, fail=False):
        self.data, self.fail = {}, fail

    def get_password(self, service, name):
        if self.fail:
            raise RuntimeError("locked")
        return self.data.get((service, name))

    def set_password(self, service, name, value):
        if self.fail:
            raise RuntimeError("locked")
        self.data[(service, name)] = value

    def delete_password(self, service, name):
        self.data.pop((service, name), None)


def test_vault_uses_the_password_store(tmp_path):
    kr = FakeKeyring()
    v = Vault(tmp_path / "secrets.json", backend=kr)
    v.set("k", "secret")
    assert kr.data[("Music Scout", "k")] == "secret" and v.get("k") == "secret"
    assert not (tmp_path / "secrets.json").exists() and not v.fallback
    v.delete("k")
    assert v.get("k") is None


def test_vault_falls_back_to_an_owner_only_file(tmp_path):
    v = Vault(tmp_path / "secrets.json", backend=FakeKeyring(fail=True))
    v.set("k", "secret")
    assert v.fallback and v.get("k") == "secret"
    if os.name != "nt":
        assert stat.S_IMODE((tmp_path / "secrets.json").stat().st_mode) == 0o600
    v.delete("k")
    assert v.get("k") is None


def test_vault_with_no_password_store(tmp_path):
    v = Vault(tmp_path / "s.json", backend=None)
    assert v.fallback
    v.set("a", "1")
    assert Vault(tmp_path / "s.json", backend=None).get("a") == "1"


# ---- the whole sign-in, with Spotify's token server faked ---------------------------------------------
class TokenServer:
    """Stands in for accounts.spotify.com/api/token."""
    def __init__(self, refresh_error=None, exchange_error=None):
        self.posts, self.refresh_error, self.exchange_error, self.n = [], refresh_error, exchange_error, 0

    def post(self, url, data=None, headers=None, **kw):
        self.posts.append(dict(data))
        r = requests.Response()
        r.url = url
        err = self.refresh_error if data["grant_type"] == "refresh_token" else self.exchange_error
        if isinstance(err, Exception):
            raise err
        if err:
            r.status_code, r._content = 400, json.dumps({"error": err}).encode()
            return r
        self.n += 1
        r.status_code = 200
        r._content = json.dumps({"access_token": f"access{self.n}", "token_type": "Bearer", "expires_in": 3600,
                                 "refresh_token": f"refresh{self.n}", "scope": data.get("scope_echo", SCOPE)}).encode()
        return r


from music_scout.spotify import SCOPES as SCOPE  # noqa: E402


def make_spotify(server, vault=None, approve=True, state_override=None):
    uri = redirect()
    seen = {}

    def opener(url):
        q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        seen.update(q)
        reply = "error=access_denied" if not approve else "code=thecode"
        browser_hits(uri, f"{reply}&state={state_override or q['state']}")()
        return True
    sp = Spotify(CID, uri, TokenStore(vault or MemoryVault(), CID), opener=opener, **QUIET)
    sp.auth._session = server
    sp.auth._timeout = 5
    return sp, seen


def test_first_sign_in_uses_pkce_and_no_secret():
    server, vault = TokenServer(), MemoryVault()
    sp, seen = make_spotify(server, vault)
    assert not sp.signed_in()
    sp.sign_in()
    assert seen["client_id"] == CID and seen["code_challenge_method"] == "S256" and len(seen["state"]) >= 24
    assert seen["redirect_uri"] == sp.auth.redirect_uri
    exchange = server.posts[0]
    assert exchange["grant_type"] == "authorization_code" and exchange["code"] == "thecode"
    assert exchange["code_verifier"] and "client_secret" not in exchange
    assert sp._token() == "access1"
    assert json.loads(vault.get(f"spotify-sign-in:{CID}"))["refresh_token"] == "refresh1"


def test_next_run_refreshes_without_the_browser():
    server, vault = TokenServer(), MemoryVault()
    sp, _ = make_spotify(server, vault)
    sp.sign_in()
    sp2, seen = make_spotify(server, vault)
    assert sp2.signed_in() and seen == {}                         # no browser
    refresh = server.posts[-1]
    assert refresh == {"refresh_token": "refresh1", "grant_type": "refresh_token", "client_id": CID}
    assert sp2._token() == "access2"


def test_each_sign_in_gets_a_new_state_and_verifier():
    server = TokenServer()
    sp, seen = make_spotify(server)
    sp.sign_in()
    first = (seen["state"], server.posts[-1]["code_verifier"])
    sp.sign_in(force=True)
    assert (seen["state"], server.posts[-1]["code_verifier"]) != first
    assert seen["state"] != first[0] and server.posts[-1]["code_verifier"] != first[1]


def test_a_forged_reply_stops_the_sign_in():
    sp, _ = make_spotify(TokenServer(), state_override="forged")
    with pytest.raises(SignInError, match="didn't match"):
        sp.sign_in()


def test_declining_on_spotify_stops_the_sign_in():
    sp, _ = make_spotify(TokenServer(), approve=False)
    with pytest.raises(SignInError, match="declined"):
        sp.sign_in()


def test_wrong_client_id_gets_a_plain_hint():
    sp, _ = make_spotify(TokenServer(exchange_error="invalid_client"))
    with pytest.raises(SignInError, match="Client ID"):
        sp.sign_in()


def test_no_internet_during_sign_in():
    sp, _ = make_spotify(TokenServer(exchange_error=requests.ConnectionError("down")))
    with pytest.raises(SignInError, match="internet connection"):
        sp.sign_in()


def test_a_revoked_sign_in_is_forgotten_and_asked_for_again():
    vault = MemoryVault()
    sp, _ = make_spotify(TokenServer(), vault)
    sp.sign_in()
    sp2, _ = make_spotify(TokenServer(refresh_error="invalid_grant"), vault)
    assert not sp2.signed_in()
    assert vault.get(f"spotify-sign-in:{CID}") is None
    with pytest.raises(SignInNeeded):
        sp2._token()


def test_no_internet_while_refreshing_is_not_a_sign_out():
    vault = MemoryVault()
    sp, _ = make_spotify(TokenServer(), vault)
    sp.sign_in()
    sp2, _ = make_spotify(TokenServer(refresh_error=requests.ConnectionError("down")), vault)
    with pytest.raises(SpotifyError, match="couldn't reach Spotify"):
        sp2.signed_in()
    assert vault.get(f"spotify-sign-in:{CID}") is not None       # kept for next time


def test_sign_out_forgets_the_sign_in():
    vault = MemoryVault()
    sp, _ = make_spotify(TokenServer(), vault)
    sp.sign_in()
    sp.sign_out()
    assert not sp.signed_in() and vault.get(f"spotify-sign-in:{CID}") is None


def test_asking_for_public_after_a_private_sign_in_signs_in_again():
    vault, server = MemoryVault(), TokenServer()
    sp, _ = make_spotify(server, vault)
    sp.sign_in()
    uri = redirect()
    public = Spotify(CID, uri, TokenStore(vault, CID), public=True, opener=lambda u: True, **QUIET)
    public.auth._session = server
    assert not public.signed_in()                                   # needs the extra permission


def test_no_browser_shows_the_address_to_open():
    logs = []
    uri = redirect()
    sp = Spotify(CID, uri, TokenStore(MemoryVault(), CID), opener=lambda u: False, log=logs.append)
    sp.auth._timeout = 1
    with pytest.raises(SignInError):
        sp.sign_in()
    assert any("accounts.spotify.com/authorize" in m for m in logs)


# ---- a sign-in that stops working mid-run stops the run ----------------------------------------------
class SignedOutSpotify(FakeSpotify):
    def search_artist_raw(self, name, offset=0):
        raise SignInNeeded("Your Spotify sign-in is no longer valid")


def test_a_lost_sign_in_stops_the_run_instead_of_skipping_artists():
    from music_scout.pipeline import Settings, run
    with pytest.raises(SignInNeeded):
        run(SignedOutSpotify(), FakeSource(), FakeMB(), Settings(n_artists=5), {}, TODAY, **QUIET)


def test_a_lost_sign_in_is_not_retried_while_reading_the_library():
    from music_scout.pipeline import _read_with_retry
    calls = []

    def read():
        calls.append(1)
        raise SignInNeeded("gone")
    with pytest.raises(SignInNeeded):
        _read_with_retry(read, "liked songs", lambda *_: None, wait=0)
    assert len(calls) == 1


# ---- the Discogs token ---------------------------------------------------------------------------------
def test_discogs_token_saved_and_removed(capsys):
    import scout
    v = MemoryVault()
    assert scout.set_discogs_token(v, ask=lambda _: "  AbCdEf123  ") == 0
    assert v.get(scout.DISCOGS_KEY) == "AbCdEf123"
    assert scout.set_discogs_token(v, ask=lambda _: "") == 0
    assert v.get(scout.DISCOGS_KEY) is None


def test_discogs_token_rejects_junk_and_cancel():
    import scout
    v = MemoryVault()
    assert scout.set_discogs_token(v, ask=lambda _: "two words") == 1
    assert scout.set_discogs_token(v, ask=lambda _: "bad\ntoken") == 1

    def cancel(_):
        raise KeyboardInterrupt
    assert scout.set_discogs_token(v, ask=cancel) == 1
    assert v.get(scout.DISCOGS_KEY) is None
