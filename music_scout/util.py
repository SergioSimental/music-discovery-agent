"""Small helpers shared across modules."""
from __future__ import annotations

import datetime as dt
import re
import unicodedata


# Letters that Unicode doesn't split into a base letter plus an accent, so they'd otherwise vanish
# ("MØ" would become "m", the same as "M").
_LETTERS = str.maketrans({"ø": "o", "æ": "ae", "œ": "oe", "ł": "l", "ß": "ss", "đ": "d", "ð": "d",
                          "þ": "th", "ı": "i", "ħ": "h", "ŧ": "t", "ŋ": "ng", "ĸ": "k"})


def norm(name: str) -> str:
    """Normalise an artist/track name so 'The Beatles', 'beatles' and 'Béatles' compare equal."""
    if not name:
        return ""
    s = unicodedata.normalize("NFKD", name)
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower().strip()
    s = s.translate(_LETTERS)
    s = s.replace("&", "and")
    rest = re.sub(r"^the\s+", "", s)
    if norm_core(rest) not in ("", "the"):   # "The The" stays "thethe", not "the"
        s = rest
    return norm_core(s) or name.lower().strip()


def norm_core(s: str) -> str:
    return re.sub(r"[^0-9a-z]+", "", s)


def as_list(value) -> list:
    """Last.fm returns a dict instead of a list when there is exactly one item."""
    if value is None or value == "":
        return []
    return value if isinstance(value, list) else [value]


def year_of(value) -> int | None:
    if not value:
        return None
    m = re.match(r"(\d{4})", str(value))
    return int(m.group(1)) if m else None


def parse_release_date(value: str) -> dt.date | None:
    """Spotify release dates can be '2019', '2019-05' or '2019-05-03'."""
    if not value:
        return None
    parts = str(value).split("-")
    try:
        y = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 1
        d = int(parts[2]) if len(parts) > 2 else 1
        return dt.date(y, m, d)
    except (ValueError, IndexError):
        return None


def strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", " ", text or "").strip()


def spotify_artist_id(url: str | None) -> str | None:
    """'https://open.spotify.com/artist/5H0YoDsPDi9fObFmJtTjfN?si=x' -> '5H0YoDsPDi9fObFmJtTjfN'."""
    if not url or "/artist/" not in url:
        return None
    return url.split("/artist/", 1)[1].split("?")[0].split("/")[0].strip() or None
