"""Decide whether an artist looks like a real, human act or an AI content farm.

No single signal is reliable, so this adds up evidence and explains every point.
  ai_tagged  -> Last.fm tags/bio explicitly say AI (Suno, Udio, "AI-generated"...). Always dropped.
                (Only with the Last.fm source; Deezer provides no tags.)
  suspicious -> score <= -2 (e.g. a dozen+ releases a year with no outside footprint). Dropped.
  unverified -> not enough evidence either way. Dropped unless --include-unverified.
  verified   -> score >= 3. Kept.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

from .util import year_of

# Generative music tools went mainstream in 2023-24, so a footprint from before 2023 is strong evidence.
PRE_AI_YEAR = 2022

AI_PATTERNS = [
    r"\bai[- ]generated\b",
    r"\bgenerated (?:by|with|using) (?:an? )?ai\b",
    r"\bmade (?:with|using|by) (?:an? )?ai\b",
    r"\bai[- ](?:music|artist|band|singer|vocalist|project|song|songs|track|tracks)\b",
    r"\bsuno(?: ai)?\b",
    r"\budio\b",
    r"\bartificial intelligence\b",
    r"\bvirtual ai\b",
]
AI_RE = re.compile("|".join(AI_PATTERNS), re.IGNORECASE)

TRUSTED_LINK_TYPES = {
    "official homepage", "bandcamp", "wikidata", "wikipedia", "discogs", "songkick", "setlistfm",
    "allmusic", "social network", "youtube", "soundcloud", "bandsintown", "myspace", "IMDb",
}


@dataclass
class Evidence:
    name: str
    today: dt.date
    tags: list[str] = field(default_factory=list)          # Last.fm only; Deezer has none
    bio: str = ""                                          # Last.fm only
    audience: int | None = None                            # Deezer fans or Last.fm listeners
    audience_label: str = "Deezer fans"
    audience_tiers: tuple[int, int, int] = (20_000, 1_000, 50)
    source_name: str = "Deezer"
    mb: dict | None = None
    release_dates: list[dt.date] = field(default_factory=list)   # from Deezer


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


def vet(ev: Evidence) -> Vetting:
    hits = ai_mentions(ev.tags, ev.bio)
    if hits:
        return Vetting("ai_tagged", -99, [f"{ev.source_name} describes it as AI ({', '.join(hits[:3])})"])

    score, reasons = 0, []

    def add(points: int, why: str):
        nonlocal score
        score += points
        reasons.append(f"{points:+d} {why}")

    mb = ev.mb
    if mb:
        add(1, "listed in MusicBrainz")
        begin = year_of(mb.get("begin"))
        if begin and begin <= PRE_AI_YEAR:
            add(2, f"active since {begin}")
        links = TRUSTED_LINK_TYPES.intersection(mb.get("url_types", []))
        if len(links) >= 3:
            add(2, f"{len(links)} independent links ({', '.join(sorted(links)[:3])}...)")
        elif links:
            add(1, f"linked from {', '.join(sorted(links))}")
        old = [y for y in mb.get("release_years", []) if y <= PRE_AI_YEAR]
        if old:
            add(2, f"releases going back to {min(old)}")
    else:
        reasons.append("+0 not found in MusicBrainz")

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
    if len(last_year) >= 12:
        add(-3, f"{len(last_year)} releases in the past year (content-farm pace)")
    if dates:
        first = min(dates).year
        if first <= PRE_AI_YEAR and not (mb and mb.get("release_years")):
            add(1, f"releasing music since {first}")
        if first >= 2024 and not mb:
            add(-1, f"catalog only starts in {first}, with no outside footprint")

    if score >= 3:
        verdict = "verified"
    elif score <= -2:
        verdict = "suspicious"
    else:
        verdict = "unverified"
    return Vetting(verdict, score, reasons)
