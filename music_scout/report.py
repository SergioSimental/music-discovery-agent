"""Write a readable Markdown report explaining every pick, every rejection and what was learned."""
from __future__ import annotations

import datetime as dt
from pathlib import Path

from . import safeio
from .pipeline import Result, balance_note

# Line breaks (including Unicode ones) and other control characters all become spaces.
_CONTROL = {c: " " for c in [*range(32), 0x7F, 0x85, 0x2028, 0x2029]}


ASKED = "- You asked for more "


def md(text) -> str:
    """Make outside text (artist and track names from Deezer, MusicBrainz, Spotify...) safe in a Markdown report:
    one line only, so it can't start a fake heading, and no [ ] < > that could form a link or HTML."""
    s = str(text if text is not None else "").translate(_CONTROL)
    s = s.replace("\\", "\\\\")
    for ch in "[]<>":
        s = s.replace(ch, "\\" + ch)
    return " ".join(s.split())


def mds(items) -> str:
    return ", ".join(md(x) for x in items)



def write_report(result: Result, path: Path, today: dt.date, playlist_url: str | None, feedback=None) -> Path:
    lines = [f"# Music Scout: {today:%B %d, %Y}", ""]
    if playlist_url:
        lines += [f"Playlist: {playlist_url}", ""]
    lines += [f"Seeded from your Spotify favorites: {mds(result.seeds)}", ""]
    if result.hit_seeds:
        lines += [f"Also seeded from past Scout discoveries you liked: {mds(result.hit_seeds)}", ""]
    if result.cutoff_line:
        lines += [result.cutoff_line, ""]
    if result.stopped_early:
        lines += [f"**Stopped early:** {result.stopped_early}.", ""]
    if getattr(result, "fill_line", None):
        lines += [f"**{md(result.fill_line)}**", ""]
    for notice in result.notices:
        lines += [f"**Note:** {notice}.", ""]
    odd = sum(1 for _, why in result.skipped if why.startswith("skipped: unexpected data"))
    if odd:
        lines += [f"**Note:** {odd} artist{'s were' if odd != 1 else ' was'} skipped because a source returned data "
                  f"Scout couldn't read (see Skipped). If this keeps happening on every run, it may be a bug in "
                  f"Scout rather than in the data.", ""]
    if result.picks:
        own = sum(1 for p in result.picks if p.candidate.own_taste)
        lines += [f"Balance: {own} found through your own top artists, {len(result.picks) - own} through past "
                  f"Scout hits (at least {round(result.balance * 100)}% reserved for your own taste)"
                  + (f". {note}" if (note := balance_note(result)) else ""), ""]

    if feedback is not None:
        stats = feedback.playlist_stats(today)
        if stats:
            lines += ["## How your recent Scout playlists did", "",
                      "| Playlist | Age | Artists | Hits | Some interest | Removed or not for me | Heard, no reaction | Not heard yet |",
                      "|---|---|---|---|---|---|---|---|"]
            for s in stats:
                age = "today" if s["age"] == 0 else f"{s['age']} day{'s' if s['age'] != 1 else ''}"
                removed = (f"{s['removed']} ({s['removed_tracks']} track{'s' if s['removed_tracks'] != 1 else ''})"
                           if s["removed_tracks"] else str(s["removed"]))
                lines.append(f"| {s['created']} | {age} | {s['artists']} | {len(s['hits'])} | {s['some_interest']} "
                             f"| {removed} | {s['heard']} | {s['unheard']} |")
            lines += ["",
                      "Hits: liked, saved, followed or kept playing. Some interest: a reaction, not yet a hit. "
                      "Removed or not for me: you removed a song and like none of theirs, or marked them Not for me. "
                      "Heard, no reaction: you played a song and nothing since. Not heard yet: no play recorded.", ""]
            hits = feedback.hits(today)
            if hits:
                lines.append("Hits so far (affinity): " + ", ".join(
                    f"{md(name)} ({aff:.1f}: {', '.join(feedback.reasons(k))})" for k, (name, aff) in list(hits.items())[:12]))
                lines.append("")

    lines += [f"## New artists ({len(result.picks)})", ""]
    if not result.picks:
        lines += ["No new artists this time" + (": see why above." if result.stopped_early else
                                                 ". Everything found was filtered out or skipped (below)."), ""]
    for p in result.picks:
        c = p.candidate
        because = mds(dict.fromkeys(c.because))
        head = f"### [{md(c.name)}]({p.spotify_url})" if p.spotify_url else f"### {md(c.name)}"
        lines.append(head)
        if p.vetting.verdict != "verified":
            lines.append("**Unverified: could not confirm this is a human act.**")
        if getattr(p, "second_chance", None):
            lines.append(f"- Second chance: {md(p.second_chance)}")
        if c.because:
            lines.append(f"- Because you like: {because}" + ("" if c.own_taste else " (learned from past hits)"))
        if getattr(p, "asked", None):
            lines.append(ASKED + mds(p.asked))
        if getattr(c, "rescued", False):
            lines.append("- Back after a recheck: turned away before because its name couldn't be matched; "
                         "the improved check found it")
        if c.near_hits or c.near_misses:
            parts = []
            if c.near_hits:
                parts.append(f"near past hits {mds(c.near_hits)}")
            if c.near_misses:
                parts.append(f"near past misses {mds(c.near_misses)}")
            lines.append(f"- Learned adjustment ×{c.adjust:.2f}: {'; '.join(parts)}")
        if p.tags:
            lines.append(f"- Tags: {mds(p.tags)}")
        if p.listeners is not None:
            lines.append(f"- {p.audience_label}: {p.listeners:,}")
        lines.append("- Tracks: " + "; ".join(
            (f"[{md(t['name'])}]({t['url']})" if t.get("url") else md(t["name"])) + (" (feature)" if t.get("role") == "feature" else "")
            for t in p.tracks))
        if p.link_note:
            lines.append(f"- Spotify: {p.link_note}")
        lines.append(f"- Human-made check (score {p.vetting.score}): " + "; ".join(md(r) for r in p.vetting.reasons))
        lines.append("")

    back, wanted = getattr(result, "returning", []), getattr(result, "returning_wanted", 0)
    if wanted:
        lines += [f"## Returning artists ({len(back)})", ""]
        if len(back) < wanted:
            n = wanted - len(back)
            lines += [("Nobody" if not back else f"Only {len(back)}") + " could come back this time, so there's room for "
                      f"{n} more new artist{'s' if n != 1 else ''}.", ""]
        for r in back:
            lines.append(f"### [{md(r.name)}]({r.spotify_url})" if r.spotify_url else f"### {md(r.name)}")
            lines.append(f"- {'Split' if r.kind == 'split' else 'Past hit'}: {md(r.why)}")
            lines.append("- Tracks: " + "; ".join(
                f"[{md(t['name'])}]({t['url']})" if t.get("url") else md(t["name"]) for t in r.tracks))
            lines.append("")

    if result.dropped:
        lines += ["## Filtered out", ""]
        for c, v in result.dropped:
            lines.append(f"- **{md(c.name)}**: {v.verdict} (score {v.score}). {'; '.join(md(r) for r in v.reasons)}")
        lines.append("")
    if result.skipped:
        lines += ["## Skipped", ""]
        lines += [f"- {md(name)}: {md(why)}" for name, why in result.skipped]
        lines.append("")

    if getattr(result, "aliases", None):
        lines += ["## Remembered as the same artist", "",
                  "These names link to a Spotify artist you already have or were already recommended, so they're "
                  "dropped before any lookups. Each is checked again 90 days after it was first noticed.", ""]
        for name, same_as, since in result.aliases:
            d = dt.date.fromisoformat(since)
            again = d + dt.timedelta(days=90)
            target = f" = {md(same_as)}" if same_as else ""
            lines.append(f"- {md(name)}{target} (since {d:%b} {d.day}, checked again after {again:%b} {again.day})")
        lines.append("")

    safeio.write_text(path, "\n".join(lines))
    return path
