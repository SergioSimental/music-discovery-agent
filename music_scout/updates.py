"""Is there a newer Music Scout? Once a day the app asks GitHub for the latest release of Music Scout's own
repository and compares its version number with this one. Nothing about you is sent: it's one plain request
for public information, like opening the releases page in a browser.

Nothing is downloaded or installed here. When there's a newer version, the app says so (a banner on Today,
and a notification when it's in the tray), and Download opens the release page so you can run its installer.

The answer is remembered in updates.json in the Music Scout folder, so a restart doesn't ask again.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from . import safeio
from .version import REPO, RELEASES_PAGE, VERSION

STATE_FILE = "updates.json"
CHECK_EVERY = dt.timedelta(hours=24)
RETRY_AFTER = dt.timedelta(hours=3)        # GitHub couldn't be reached: try again a bit later
API = f"https://api.github.com/repos/{REPO}/releases/latest"
MAX_NOTES = 4000                           # what's new is shown as plain text, at most this many characters
VERSION_RE = re.compile(r"^[vV]?(\d+)\.(\d+)(?:\.(\d+))?$")


class CheckFailed(RuntimeError):
    """GitHub couldn't be reached, or answered with something other than a release."""


@dataclass(frozen=True)
class Release:
    version: str        # "1.1.0"
    url: str            # its page on GitHub, where the installer is
    notes: str          # what's new, as the release describes it (plain text)


def parse_version(text) -> tuple[int, int, int] | None:
    """'v1.2.0' or '1.2' -> (1, 2, 0). Anything else (a pre-release like 1.2.0-beta, a word) -> None."""
    m = VERSION_RE.match(str(text or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)


def is_newer(latest: str, current: str = VERSION) -> bool:
    a, b = parse_version(latest), parse_version(current)
    return bool(a and b and a > b)


def safe_url(url) -> str:
    """Only a page under this repository's releases is ever opened; anything else becomes the releases page."""
    url = str(url or "")
    return url if url.startswith(RELEASES_PAGE + "/") and url.isprintable() and " " not in url else RELEASES_PAGE


def plain_notes(body) -> str:
    """Release notes as plain text: Markdown headings and bullets tidied, links reduced to their words."""
    text = str(body or "").replace("\r\n", "\n")[:MAX_NOTES]
    out = []
    for line in text.split("\n"):
        line = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", line)            # pictures
        line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)        # [words](link) -> words
        line = re.sub(r"^\s{0,3}#{1,6}\s*", "", line)                # headings
        line = re.sub(r"^(\s*)[-*+]\s+", r"\1• ", line)              # bullets
        line = line.replace("**", "").replace("__", "").replace("`", "")
        out.append(line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def fetch_latest(get=None, timeout: float = 10) -> Release | None:
    """The latest published release, or None if there's none yet (or it isn't a plain version number).
    Raises CheckFailed when GitHub can't be reached or answers oddly."""
    if get is None:
        import requests
        get = requests.get
    from .http import user_agent
    try:
        r = get(API, headers={"Accept": "application/vnd.github+json", "User-Agent": user_agent()}, timeout=timeout)
    except Exception as e:  # noqa: BLE001 - no connection, DNS, timeout...
        raise CheckFailed(f"GitHub couldn't be reached ({type(e).__name__})") from None
    status = getattr(r, "status_code", 0)
    if status == 404:
        return None   # nothing published yet (or the repository isn't public)
    if status != 200:
        raise CheckFailed(f"GitHub answered {status}")
    try:
        data = r.json()
    except ValueError:
        raise CheckFailed("GitHub's answer couldn't be read") from None
    if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
        return None
    v = parse_version(data.get("tag_name"))
    if v is None:
        return None
    return Release(version=".".join(map(str, v)), url=safe_url(data.get("html_url")),
                   notes=plain_notes(data.get("body")))


@dataclass
class UpdateState:
    checked: str = ""       # when GitHub last answered (ISO time)
    failed: str = ""        # when it last couldn't be reached
    latest: str = ""        # the newest version it knows of
    url: str = ""
    notes: str = ""
    dismissed: str = ""     # "Not now" on this version: no banner until a newer one
    notified: str = ""      # the tray notification was shown for this version

    @classmethod
    def load(cls, home: Path) -> "UpdateState":
        raw = safeio.read_json(Path(home) / STATE_FILE, default={})
        if not isinstance(raw, dict):
            return cls()
        return cls(**{f.name: str(raw[f.name])[:MAX_NOTES] for f in fields(cls) if isinstance(raw.get(f.name), str)})

    def save(self, home: Path) -> None:
        safeio.write_json(Path(home) / STATE_FILE, asdict(self), indent=1, sort_keys=True)

    # ---- what the app shows ----------------------------------------------------------------------------
    def available(self, current: str = VERSION) -> Release | None:
        if self.latest and is_newer(self.latest, current):
            return Release(self.latest, safe_url(self.url), self.notes)
        return None

    def show_banner(self, current: str = VERSION) -> bool:
        rel = self.available(current)
        return bool(rel and rel.version != self.dismissed)

    def should_notify(self, current: str = VERSION) -> bool:
        rel = self.available(current)
        return bool(rel and rel.version not in (self.notified, self.dismissed))


def _time(text: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def due(state: UpdateState, now: dt.datetime) -> bool:
    """Time to ask again: a day after the last answer, and not within a few hours of a failed try."""
    checked, failed = _time(state.checked), _time(state.failed)
    if failed is not None and now - failed < RETRY_AFTER and (checked is None or failed > checked):
        return False
    return checked is None or now - checked >= CHECK_EVERY or checked > now   # a clock set back: ask again


def record(state: UpdateState, out, now: dt.datetime) -> str:
    """Note what a check found. Returns "newer", "latest", "none" (nothing published yet) or "failed"."""
    if isinstance(out, BaseException):
        state.failed = now.isoformat(timespec="seconds")
        return "failed"
    state.checked = now.isoformat(timespec="seconds")
    state.failed = ""
    if out is None:
        state.latest, state.url, state.notes = "", "", ""
        return "none"
    state.latest, state.url, state.notes = out.version, out.url, out.notes
    return "newer" if is_newer(out.version) else "latest"


RESULT_TEXT = {
    "newer": "Version {v} is available.",
    "latest": "You have the latest version.",
    "none": "No versions have been published on GitHub yet.",
    "failed": "Couldn't check: GitHub couldn't be reached. Try again later.",
}
