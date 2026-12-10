"""Write a readable Markdown report explaining every pick, every rejection and what was learned."""
from __future__ import annotations

import datetime as dt
from pathlib import Path

from . import safeio

from .pipeline import Result


def write_report(result: Result, path: Path, today: dt.date, playlist_url: str | None, feedback=None) -> Path:
    lines = [f"# Music Scout: {today:%B %d, %Y}", ""]
    if playlist_url:
        lines += [f"Playlist: {playlist_url}", ""]
    lines += [f"Seeded from your Spotify favourites: {', '.join(result.seeds)}", ""]
    if result.hit_seeds:
        lines += [f"Also seeded from past Scout discoveries you liked: {', '.join(result.hit_seeds)}", ""]
    if result.cutoff_line:
        lines += [result.cutoff_line, ""]
    elif result.max_listeners_learned:
        lines += [f"Mainstream cutoff learned from your hits: {result.max_listeners:,} fans", ""]
    if result.stopped_early:
        lines += [f"**Stopped early:** {result.stopped_early}.", ""]
    for notice in result.notices:
        lines += [f"**Note:** {notice}.", ""]
    if result.picks:
        own = sum(1 for p in result.picks if p.candidate.own_taste)
        lines += [f"Balance: {own} found through your own top artists, {len(result.picks) - own} through past "
                  f"Scout hits (at least {round(result.balance * 100)}% reserved for your own taste)", ""]

    if feedback is not None:
        stats = feedback.playlist_stats(today)
        if stats:
            lines += ["## How your recent Scout playlists did", "",
                      "| Playlist | Age | Artists | Hits | Some interest | Removed | Waiting | No interest |",
                      "|---|---|---|---|---|---|---|---|"]
            for s in stats:
                age = "today" if s["age"] == 0 else f"{s['age']} day{'s' if s['age'] != 1 else ''}"
                removed = (f"{s['removed']} ({s['removed_tracks']} track{'s' if s['removed_tracks'] != 1 else ''})"
                           if s["removed"] else "0")
                lines.append(f"| {s['created']} | {age} | {s['artists']} | {len(s['hits'])} | {s['some_interest']} "
                             f"| {removed} | {s['waiting']} | {s['no_interest']} |")
            lines += ["",
                      "Hits: liked, saved, followed or kept playing. Some interest: a reaction, not yet a hit. "
                      "Removed: you removed at least one of their tracks. Waiting: no reaction yet, playlist under "
                      "4 weeks old. No interest: still no reaction after 4 weeks.", ""]
            hits = feedback.hits(today)
            if hits:
                lines.append("Hits so far (affinity): " + ", ".join(
                    f"{name} ({aff:.1f}: {', '.join(feedback.reasons(k))})" for k, (name, aff) in list(hits.items())[:12]))
                lines.append("")

    lines += [f"## New artists ({len(result.picks)})", ""]
    for p in result.picks:
        c = p.candidate
        because = ", ".join(dict.fromkeys(c.because))
        head = f"### [{c.name}]({p.spotify_url})" if p.spotify_url else f"### {c.name}"
        lines.append(head)
        if p.vetting.verdict != "verified":
            lines.append("**Unverified: could not confirm this is a human act.**")
        lines.append(f"- Because you like: {because}" + ("" if c.own_taste else " (learned from past hits)"))
        if c.near_hits or c.near_misses:
            parts = []
            if c.near_hits:
                parts.append(f"near past hits {', '.join(c.near_hits)}")
            if c.near_misses:
                parts.append(f"near past misses {', '.join(c.near_misses)}")
            lines.append(f"- Learned adjustment ×{c.adjust:.2f}: {'; '.join(parts)}")
        if p.tags:
            lines.append(f"- Tags: {', '.join(p.tags)}")
        if p.listeners is not None:
            lines.append(f"- {p.audience_label}: {p.listeners:,}")
        lines.append("- Tracks: " + "; ".join(
            (f"[{t['name']}]({t['url']})" if t.get("url") else t["name"]) + (" (feature)" if t.get("role") == "feature" else "")
            for t in p.tracks))
        if p.link_note:
            lines.append(f"- Spotify: {p.link_note}")
        lines.append(f"- Human-made check (score {p.vetting.score}): " + "; ".join(p.vetting.reasons))
        lines.append("")

    if result.dropped:
        lines += ["## Filtered out", ""]
        for c, v in result.dropped:
            lines.append(f"- **{c.name}**: {v.verdict} (score {v.score}). {'; '.join(v.reasons)}")
        lines.append("")
    if result.skipped:
        lines += ["## Skipped", ""]
        lines += [f"- {name}: {why}" for name, why in result.skipped]
        lines.append("")

    if getattr(result, "aliases", None):
        lines += ["## Remembered as the same artist", "",
                  "These names link to a Spotify artist you already have or were already recommended, so they're "
                  "dropped before any lookups. Each is checked again 90 days after it was first noticed.", ""]
        for name, same_as, since in result.aliases:
            d = dt.date.fromisoformat(since)
            again = d + dt.timedelta(days=90)
            target = f" = {same_as}" if same_as else ""
            lines.append(f"- {name}{target} (since {d:%b} {d.day}, checked again after {again:%b} {again.day})")
        lines.append("")

    safeio.write_text(path, "\n".join(lines))
    return path
