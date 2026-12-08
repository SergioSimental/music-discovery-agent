"""Write a readable Markdown report explaining every pick, every rejection and what was learned."""
from __future__ import annotations

import datetime as dt
from pathlib import Path

from .pipeline import Result


def write_report(result: Result, path: Path, today: dt.date, playlist_url: str | None, feedback=None) -> Path:
    lines = [f"# Music Scout: {today:%B %d, %Y}", ""]
    if playlist_url:
        lines += [f"Playlist: {playlist_url}", ""]
    lines += [f"Seeded from your Spotify favourites: {', '.join(result.seeds)}", ""]
    if result.hit_seeds:
        lines += [f"Also seeded from past Scout discoveries you liked: {', '.join(result.hit_seeds)}", ""]
    if result.max_listeners_learned:
        lines += [f"Mainstream cutoff learned from your hits: {result.max_listeners:,} fans", ""]
    if result.stopped_early:
        lines += [f"**Stopped early:** {result.stopped_early}.", ""]

    if feedback is not None:
        stats = feedback.playlist_stats(today)
        if stats:
            lines += ["## How your recent Scout playlists did", "",
                      "| Playlist | Artists | Hits | Tracks removed | No reaction yet |", "|---|---|---|---|---|"]
            for s in stats:
                lines.append(f"| {s['created']} | {s['artists']} | {len(s['hits'])} | {s['removed']} | {s['no_reaction']} |")
            lines.append("")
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
        lines.append(f"- Because you like: {because}")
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
        lines.append("- Tracks: " + "; ".join(f"[{t['name']}]({t['url']})" if t.get("url") else t["name"] for t in p.tracks))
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

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
