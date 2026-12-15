"""Secrets in the system's password store: Windows Credential Manager, macOS Keychain, or the Secret Service
on Linux (via the keyring package).

Where there is no password store (some minimal Linux setups), secrets go to an owner-only file in the
app-data folder instead and `fallback` says so; the command line prints a note.

Kept here: the Spotify sign-in (only the refresh token and its permissions, never the short-lived access
token) and the Discogs token. Nothing here is ever written to logs or reports.
"""
from __future__ import annotations

from pathlib import Path

from . import safeio

SERVICE = "Music Scout"


def _keyring():
    try:
        import keyring
        from keyring.backends import fail
    except ImportError:
        return None
    try:
        backend = keyring.get_keyring()
    except Exception:  # noqa: BLE001 - a broken keyring setup means "no password store"
        return None
    if isinstance(backend, fail.Keyring) or getattr(backend, "priority", 1) <= 0:
        return None
    return keyring


class Vault:
    def __init__(self, fallback_file: Path, backend="auto", service: str = SERVICE):
        self.fallback_file = Path(fallback_file)
        self.service = service
        self._kr = _keyring() if backend == "auto" else backend
        self.fallback = self._kr is None

    # The password store refuses (or a test asks for no store): fall back to the file for good.
    def _use_file(self) -> None:
        self._kr, self.fallback = None, True

    def _file(self) -> dict:
        data = safeio.read_json(self.fallback_file, default={})
        return data if isinstance(data, dict) else {}

    def get(self, name: str) -> str | None:
        if self._kr is not None:
            try:
                return self._kr.get_password(self.service, name)
            except Exception:  # noqa: BLE001
                self._use_file()
        value = self._file().get(name)
        return value if isinstance(value, str) else None

    def set(self, name: str, value: str) -> None:
        if self._kr is not None:
            try:
                self._kr.set_password(self.service, name, value)
                return
            except Exception:  # noqa: BLE001
                self._use_file()
        data = self._file()
        data[name] = value
        safeio.write_json(self.fallback_file, data)
        safeio.make_private(self.fallback_file)

    def delete(self, name: str) -> None:
        if self._kr is not None:
            try:
                self._kr.delete_password(self.service, name)
            except Exception:  # noqa: BLE001 - not there is fine
                pass
        data = self._file()
        if name in data:
            del data[name]
            safeio.write_json(self.fallback_file, data)


class MemoryVault(Vault):
    """For tests and dry checks: secrets kept in memory only."""

    def __init__(self):
        self.fallback_file, self._kr, self.fallback, self._data = Path("."), None, False, {}
        self.service = SERVICE

    def get(self, name):
        return self._data.get(name)

    def set(self, name, value):
        self._data[name] = value

    def delete(self, name):
        self._data.pop(name, None)
