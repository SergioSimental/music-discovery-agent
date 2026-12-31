"""Decide whether an artist looks like a real, human act or an AI content farm.

No single signal is reliable, so this adds up evidence from independent sources and explains every point.

  Evidence                                                        Points
  Listed in MusicBrainz                                            +1
  On Wikidata                                                      +1
  Has a Wikipedia article (any language)                           +1
  On Discogs with releases as main artist                          +1
    (or, with none as main artist, on 3+ releases by others: features, remixes...)
  Has physical releases (vinyl, CD, cassette...)                   +1
  Career started 2022 or earlier                                   +1
      earliest of: Wikidata career start, when a group formed, first release on
      MusicBrainz / Discogs / Deezer. Never a birth date.
  Links to independent sites (1-2 / 3+)                            +1 / +2
  Audience (decent / strong / almost none)                         +1 / +2 / -1
  12+ releases in the past year                                    -1 if documented: 4+ points of other
                                                                   evidence, a Wikipedia article, or physical
                                                                   releases. Otherwise -3.
  Catalog only starts 2024+ and no outside footprint at all        -1
  Wikipedia or Last.fm describes it as AI-generated                dropped

  ai_tagged  -> described as AI somewhere. Always dropped.
  suspicious -> score <= -2. Dropped.
  unverified -> not enough evidence either way. Dropped unless --include-unverified.
  verified   -> score >= 3. Kept.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

from .util import year_of

# Generative music tools went mainstream in 2023-24, so a career that started before 2023 is evidence.
PRE_AI_YEAR = 2022
VERSION = 5   # bump when the rules change, so cached verdicts are re-checked (4: artists found by Deezer page and other
              # spellings; 5: a MusicBrainz page of someone else with the same name no longer counts)

# Release-pace check: content farms upload dozens of releases a year under one name, but so do many
# real artists in fast-moving scenes. What separates them is everything else: a farm has almost no
# footprint, a real artist has one. So the penalty depends on the rest of the evidence.
FAST_RELEASES = 12           # releases in the past 365 days that count as "fast"
FARM_PENALTY = -3            # fast, with little other evidence
PROLIFIC_PENALTY = -1        # fast, but clearly documented elsewhere
DOCUMENTED_POINTS = 4        # other evidence needed for the milder penalty
OTHER_ROLE_RELEASES = 3      # Discogs appearances on others' releases that count, with no main releases

AI_PATTERNS = [
    r"\bai[- ]generated\b",
    r"\bgenerated (?:by|with|using) (?:an? )?(?:ai|artificial intelligence)\b",
    r"\bmade (?:with|using|by) (?:an? )?ai\b",
    r"\bai[- ](?:music|artist|band|singer|vocalist|project|song|songs|track|tracks)\b",
    r"\bsuno(?: ai)?\b",
    r"\budio\b",
    r"\bvirtual ai\b",
    r"\bsynthetic (?:artist|band|singer)\b",
]
AI_RE = re.compile("|".join(AI_PATTERNS), re.IGNORECASE)

TRUSTED_LINK_TYPES = {
    "official homepage", "bandcamp", "wikidata", "wikipedia", "discogs", "songkick", "setlistfm",
    "allmusic", "social network", "youtube", "soundcloud", "bandsintown", "myspace", "IMDb",
}
GROUP_TYPES = {"Group", "Orchestra", "Choir"}


@dataclass
class Evidence:
    name: str
    today: dt.date
    tags: list[str] = field(default_factory=list)          # Last.fm only; Deezer has none
    bio: str = ""                                          # Last.fm bio and/or English Wikipedia summary
    audience: int | None = None                            # Deezer fans or Last.fm listeners
    audience_label: str = "Deezer fans"
    audience_tiers: tuple[int, int, int] = (20_000, 1_000, 50)
    source_name: str = "Deezer"
    mb: dict | None = None                                 # MusicBrainz summary
    wikidata: dict | None = None
    discogs: dict | None = None
    release_dates: list[dt.date] = field(default_factory=list)   # from Deezer
    discogs_linked: bool = False                           # MusicBrainz or Wikidata links to a Discogs page
    mb_namesake: bool = False   # MusicBrainz only has someone else with this name
    mb_other_spotify: bool = False   # the MusicBrainz page with this name links to another Spotify artist
    wikidata_found_by: str | None = None                   # Wikidata found directly (no MusicBrainz page): how
    notes: list[str] = field(default_factory=list)         # e.g. a source that couldn't be reached


@dataclass
class Vetting:
    verdict: str
    score: int
    reasons: list[str]

    @property
    def keep(self) -> bool:
        return self.verdict == "verified"


def ai_mentions(tags: list[str], bio: str) -> list[str]:
    hits = [t for t in tags if AI_RE.search(t)]
    hits += [m.group(0) for m in AI_RE.finditer(bio or "")]
    seen, out = set(), []
    for h in hits:
        if h.lower() not in seen:
            seen.add(h.lower())
            out.append(h)
    return out


def career_start(ev: Evidence) -> tuple[int | None, str]:
    """Earliest real sign of a career, and where it came from. Birth dates are never used."""
    options = []
    wd = ev.wikidata or {}
    if wd.get("work_start"):
        options.append((wd["work_start"], "career start on Wikidata"))
    if wd.get("formed"):
        options.append((wd["formed"], "group formed (Wikidata)"))
    mb = ev.mb or {}
    if mb.get("type") in GROUP_TYPES and year_of(mb.get("begin")):
        options.append((year_of(mb.get("begin")), "group formed (MusicBrainz)"))
    if mb.get("release_years"):
        options.append((min(mb["release_years"]), "first release on MusicBrainz"))
    if (ev.discogs or {}).get("first_year"):
        options.append((ev.discogs["first_year"], "first release on Discogs"))
    if ev.release_dates:
        options.append((min(ev.release_dates).year, "first release on Deezer"))
    return min(options) if options else (None, "")


def vet(ev: Evidence) -> Vetting:
    hits = ai_mentions(ev.tags, ev.bio)
    if hits:
        where = "Wikipedia" if ev.bio and not ev.tags else ev.source_name
        return Vetting("ai_tagged", -99, [f"{where} describes it as AI ({', '.join(hits[:3])})"])

    score, reasons = 0, []

    def add(points: int, why: str):
        nonlocal score
        score += points
        reasons.append(f"{points:+d} {why}")

    mb, wd, dc = ev.mb, ev.wikidata, ev.discogs
    how = (mb or {}).get("found_by")
    if mb:
        add(1, "listed in MusicBrainz" + (f" (found through {how})" if how and how != "its name" else ""))
    else:
        reasons.append("+0 not found in MusicBrainz" + (
            " (the artist listed there with this name is someone else: no release in common with this one's Deezer page)"
            if ev.mb_namesake else
            " (the artist listed there with this name is someone else: their page links to another Spotify artist)"
            if ev.mb_other_spotify else ""))
    if wd:
        add(1, "on Wikidata" + (f" (found through {ev.wikidata_found_by})" if ev.wikidata_found_by else ""))
        if wd.get("wikipedias"):
            n = len(wd["wikipedias"])
            add(1, f"Wikipedia article ({n} language{'s' if n > 1 else ''})")
    if dc is not None:
        main, others = dc.get("releases", 0), dc.get("other_roles", 0)
        more = "+" if dc.get("page_full") else ""
        if main:
            add(1, f"{main}{more} release{'s' if main != 1 else ''} on Discogs as main artist")
            if dc.get("physical"):
                add(1, "physical releases (vinyl/CD/cassette)")
        elif others >= OTHER_ROLE_RELEASES:
            add(1, f"on {others}{more} releases by others on Discogs (features, remixes, compilations)")
        else:
            reasons.append(f"+0 Discogs: 0 releases as main artist ({others} in other roles)")
    elif ev.discogs_linked and not any("Discogs" in n for n in ev.notes):
        reasons.append("+0 Discogs link leads to a missing or empty page")

    start, where = career_start(ev)
    if start and start <= PRE_AI_YEAR:
        add(1, f"career since {start} ({where})")

    if mb:
        links = TRUSTED_LINK_TYPES.intersection(mb.get("url_types", []))
        if len(links) >= 3:
            add(2, f"{len(links)} independent links ({', '.join(sorted(links)[:3])}...)")
        elif links:
            add(1, f"linked from {', '.join(sorted(links))}")

    n = ev.audience
    strong, decent, tiny = ev.audience_tiers
    if n is not None:
        if n >= strong:
            add(2, f"{n:,} {ev.audience_label}")
        elif n >= decent:
            add(1, f"{n:,} {ev.audience_label}")
        elif n < tiny:
            add(-1, f"only {n:,} {ev.audience_label}")

    dates = [d for d in ev.release_dates if d <= ev.today]
    last_year = [d for d in dates if (ev.today - d).days <= 365]
    if len(last_year) >= FAST_RELEASES:
        other = score   # everything counted so far: sources, career, links, audience
        wikipedia = bool((wd or {}).get("wikipedias"))
        physical = bool((dc or {}).get("physical"))
        if other >= DOCUMENTED_POINTS:
            add(PROLIFIC_PENALTY, f"{len(last_year)} releases in the past year "
                                  f"(prolific, but {other} points of other evidence)")
        elif wikipedia or physical:
            # Kept from the earlier rule, so the new one is never harsher than it was.
            add(PROLIFIC_PENALTY, f"{len(last_year)} releases in the past year "
                                  f"(prolific, but has {'a Wikipedia article' if wikipedia else 'physical releases'})")
        else:
            add(FARM_PENALTY, f"{len(last_year)} releases in the past year "
                              f"(content-farm pace, only {other} point{'s' if other != 1 else ''} of other evidence)")
    if dates and min(dates).year >= 2024 and not (mb or wd or dc):
        add(-1, f"catalog only starts in {min(dates).year}, with no outside footprint")

    reasons += ev.notes
    if score >= 3:
        verdict = "verified"
    elif score <= -2:
        verdict = "suspicious"
    else:
        verdict = "unverified"
    return Vetting(verdict, score, reasons)
