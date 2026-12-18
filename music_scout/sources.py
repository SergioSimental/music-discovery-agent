"""Extra evidence that an artist is a real, documented act: Wikidata, Wikipedia and Discogs.

All three are free and need no account. They're reached through the links MusicBrainz already holds
for the artist, so there's no guessing by name. When MusicBrainz has no page for the artist, Wikidata is asked
directly which item holds the artist's Deezer id (P2722), again without guessing by name, in any language.
Answers are cached for 14 days.

  Wikidata   career start ("work period (start)", P2031), when a group formed (P571), whether the
             artist is a person or a group, its Spotify artist IDs (P1902), and its Wikipedia articles
  Wikipedia  whether an article exists, and the English summary (scanned for "AI-generated" etc.)
  Discogs    release history, including physical releases (vinyl, CD, cassette). 25 requests a
             minute without an account; set DISCOGS_TOKEN in .env for 60.
"""
from __future__ import annotations

import re
from urllib.parse import quote

from .http import CachedClient
from .util import year_of

HUMAN = "Q5"
NOT_WIKIPEDIAS = {"commonswiki", "specieswiki", "metawiki", "mediawikiwiki", "wikidatawiki",
                  "sourceswiki", "outreachwiki", "wikimaniawiki", "incubatorwiki"}
PHYSICAL = re.compile(r"\b(vinyl|lp|ep\s*vinyl|cd|cdr|cassette|7\"|10\"|12\"|minidisc|flexi|shellac|box set)\b", re.I)


def _claim_values(entity: dict, prop: str) -> list:
    out = []
    for claim in entity.get("claims", {}).get(prop, []):
        value = ((claim.get("mainsnak") or {}).get("datavalue") or {}).get("value")
        if value is not None:
            out.append(value)
    return out


DEEZER_ARTIST = "P2722"
MUSICBRAINZ_ARTIST = "P434"
DISCOGS_ARTIST = "P1953"
QID_RE = re.compile(r"Q\d+")


class Wikidata:
    def __init__(self, http: CachedClient):
        self.http = http

    def by_deezer(self, deezer_id) -> str | None:
        """The Wikidata item (Q-id) that records this Deezer artist id; None if none (or more than one) does."""
        if deezer_id is None or not str(deezer_id).isdigit():
            return None
        data = self.http.get_json("https://www.wikidata.org/w/api.php",
                                  params={"action": "query", "list": "search", "format": "json", "srlimit": 3,
                                          "srsearch": f"haswbstatement:{DEEZER_ARTIST}={deezer_id}"})
        hits = ((data or {}).get("query") or {}).get("search") if isinstance(data, dict) else None
        qids = [h.get("title") for h in hits or [] if isinstance(h, dict) and isinstance(h.get("title"), str)
                and QID_RE.fullmatch(h["title"])]
        return qids[0] if len(qids) == 1 else None

    def artist(self, qid: str) -> dict | None:
        data = self.http.get_json(f"https://www.wikidata.org/wiki/Special:EntityData/{qid}.json")
        entity = ((data or {}).get("entities") or {}).get(qid)
        if not entity:
            # Redirected items come back under their new id
            entity = next(iter(((data or {}).get("entities") or {}).values()), None)
        if not entity:
            return None
        kinds = {v.get("id") for v in _claim_values(entity, "P31") if isinstance(v, dict)}
        is_human = HUMAN in kinds
        work_start = [year_of(v.get("time", "")[1:]) for v in _claim_values(entity, "P2031") if isinstance(v, dict)]
        inception = [year_of(v.get("time", "")[1:]) for v in _claim_values(entity, "P571") if isinstance(v, dict)]
        sitelinks = entity.get("sitelinks", {})
        wikis = {k: v.get("title") for k, v in sitelinks.items() if k.endswith("wiki") and k not in NOT_WIKIPEDIAS}
        return {
            "qid": entity.get("id", qid),
            "is_human": is_human,
            "work_start": min((y for y in work_start if y), default=None),
            # A person's "inception" isn't meaningful; for groups it's when they formed.
            "formed": None if is_human else min((y for y in inception if y), default=None),
            "spotify_ids": [v for v in _claim_values(entity, "P1902") if isinstance(v, str)],
            "mbid": next((v for v in _claim_values(entity, MUSICBRAINZ_ARTIST) if isinstance(v, str)), None),
            "discogs": next((v for v in _claim_values(entity, DISCOGS_ARTIST) if isinstance(v, str) and v.isdigit()),
                            None),
            "wikipedias": sorted(wikis),
            "enwiki_title": wikis.get("enwiki"),
        }


class Wikipedia:
    def __init__(self, http: CachedClient):
        self.http = http

    def summary(self, title: str, lang: str = "en") -> str:
        data = self.http.get_json(
            f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{quote(title.replace(' ', '_'), safe='')}"
        )
        return (data or {}).get("extract", "") or ""


class Discogs:
    def __init__(self, http: CachedClient):
        self.http = http

    def artist(self, discogs_id: str) -> dict | None:
        """Releases on Discogs: how many as main artist and in other roles, the earliest year,
        and whether any main releases are physical. None if the page doesn't exist."""
        data = self.http.get_json(
            f"https://api.discogs.com/artists/{discogs_id}/releases",
            params={"per_page": 100, "sort": "year", "sort_order": "asc"},
        )
        if data is None:
            return None
        everything = data.get("releases", [])
        main = [r for r in everything if (r.get("role") or "Main") == "Main"]
        years = [r["year"] for r in main if isinstance(r.get("year"), int) and r["year"] > 0]
        return {
            "releases": len(main),                       # as main artist (first 100 entries)
            "other_roles": len(everything) - len(main),  # features, remixes, compilations, producer...
            "page_full": len(everything) >= 100 and (data.get("pagination") or {}).get("pages", 1) > 1,
            "first_year": min(years) if years else None,
            "physical": any(PHYSICAL.search(r.get("format") or "") for r in main),
        }
