"""Re-checking artists the human-made check turned away, after the check improves.

The check now also finds artists by their Deezer page and by other spellings of their name, so many artists
rejected as "unverified" only because their name is written differently elsewhere (Yumi Matsutoya is 松任谷由実 in
MusicBrainz) pass now. Rejections are remembered for 14 days in cache/verdicts.json; this goes back over the ones
made with an older version of the check, a few at a time, in the background:

  - "unverified" only. "suspicious" and "described as AI" are never re-checked here.
  - Artists who now pass are kept in cache/rescued.json and go first in the next playlists (they were found
    near your taste before). Each is kept 30 days, or until it's picked.
  - Artists who still don't pass get a fresh verdict, so a run doesn't check them a second time.
  - Only remembered rejections with a Deezer page are re-checked here; older ones (saved by name alone) are
    simply checked again whenever they come up in a run.
  - Artists already recommended (a run picked them after the check improved) are skipped: their old
    rejection is dropped, and they're taken off the rescued list.

A batch runs under the run lock, so it never overlaps a run; a run that wants to start waits for one batch
at most (about 20 artists, MusicBrainz allows one request a second).
"""
from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

from . import safeio
from .pipeline import VERDICT_DAYS, Candidate, ExtraSourceGuard, gather_evidence
from .util import norm
from .vetting import VERSION, vet

RESCUED_FILE = "rescued.json"
RESCUED_DAYS = 30
BATCH = 20
VKEY = re.compile(r"^(?P<key>.+)#(?P<id>\d+)$")


def _day(text) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(text)[:10])
    except ValueError:
        return None


MAX_TRIES = 3   # a rejection that can't be re-checked (a source keeps failing) is left to the runs after this


def _gave_up_after_tries(verdicts: dict, vkey: str) -> None:
    v = verdicts.get(vkey)
    if isinstance(v, dict):
        v["recheck_tries"] = int(v.get("recheck_tries") or 0) + 1
        if v["recheck_tries"] >= MAX_TRIES:
            v["version"] = VERSION   # out of the sweep; a run still checks it again once its 14 days are up


def pending(verdicts: dict, today: dt.date) -> list[tuple[str, str]]:
    """Remembered "unverified" rejections made by an older check, still within their 14 days, that have a
    Deezer page: [(verdict key, Deezer id)], oldest first."""
    out = []
    for vkey, v in verdicts.items():
        m = VKEY.match(vkey) if isinstance(vkey, str) else None
        if not m or not isinstance(v, dict) or v.get("verdict") != "unverified" or v.get("version") == VERSION:
            continue
        day = _day(v.get("date"))
        if day is None or (today - day).days >= VERDICT_DAYS:
            continue
        out.append((day, vkey, m.group("id")))
    return [(k, i) for _, k, i in sorted(out)]


def load_rescued(cache: Path, today: dt.date) -> dict:
    """{key: {name, deezer_id, date, reasons}} for artists who passed on a re-check, newest 30 days."""
    raw = safeio.read_json(Path(cache) / RESCUED_FILE, default={})
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        if (isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("name"), str)
                and (_day(v.get("date")) or dt.date.min) > today - dt.timedelta(days=RESCUED_DAYS)):
            out[k] = v
    return out


def save_rescued(cache: Path, rescued: dict) -> None:
    safeio.write_json(Path(cache) / RESCUED_FILE, rescued, indent=1, sort_keys=True)


def already_recommended(log_path: Path) -> set[str]:
    """Name keys of every artist Music Scout has recommended, read from the learning log without changing it.
    An unreadable log gives an empty set: the re-check then works as if nobody had been picked."""
    data = safeio.read_json(Path(log_path), default={})
    artists = data.get("artists") if isinstance(data, dict) else None
    if not isinstance(artists, dict):
        return set()
    return {k for k, a in artists.items() if isinstance(a, dict) and a.get("recommended")}


def recheck_batch(cache: Path, services, today: dt.date, limit: int = BATCH, log=lambda *_: None,
                  should_stop=lambda: False, already: set[str] | frozenset = frozenset()) -> dict:
    """Re-check up to `limit` remembered rejections. Call it under the run lock.
    already: name keys of artists already recommended; they're skipped and dropped from the rescued list.
    Returns {"checked", "rescued": [names], "left", "skipped"}; "left" == 0 means the sweep is finished."""
    cache = Path(cache)
    path = cache / "verdicts.json"
    verdicts = safeio.read_json(path, default={})
    if not isinstance(verdicts, dict):
        verdicts = {}
    for vkey in [k for k, _ in pending(verdicts, today) if VKEY.match(k).group("key") in already]:
        verdicts.pop(vkey, None)   # picked since: the old rejection is out of date, nothing to re-check
    todo = pending(verdicts, today)
    rescued = {k: v for k, v in load_rescued(cache, today).items() if k not in already}
    source = dates = services.dates
    sources_used = ",".join(n for n in ("wikidata", "wikipedia", "discogs")
                            if services.extra is not None and getattr(services.extra, n, None))
    guard = ExtraSourceGuard(log)
    checked, passed, skipped = 0, [], 0
    for vkey, deezer_id in todo[:limit]:
        if should_stop():
            break
        old = verdicts.get(vkey) or {}
        try:
            name = dates.name_for_id(deezer_id)
            if not name:
                verdicts.pop(vkey, None)   # the Deezer page is gone: nothing to re-check
                continue
            c = Candidate(name, VKEY.match(vkey).group("key"), source_id=int(deezer_id))
            _info, ev, _mb, _wd = gather_evidence(c, source, dates, services.mb, services.extra, today, guard)
        except Exception as e:  # noqa: BLE001 - a source down or odd data: try this one again next batch
            log(f"  ? re-check of {vkey}: {type(e).__name__}")
            _gave_up_after_tries(verdicts, vkey)
            skipped += 1
            continue
        checked += 1
        v = vet(ev)
        if v.keep:
            verdicts.pop(vkey, None)
            rescued[norm(name)] = {"name": name, "deezer_id": int(deezer_id), "date": today.isoformat(),
                                   "reasons": v.reasons[:8], "was": old.get("score")}
            passed.append(name)
            log(f"  + {name}: passes now ({v.score})")
        elif not ev.notes and not guard.off:
            verdicts[vkey] = {"date": old.get("date") or today.isoformat(), "version": VERSION,
                              "sources": sources_used, "verdict": v.verdict, "score": v.score, "reasons": v.reasons}
        else:
            _gave_up_after_tries(verdicts, vkey)   # incomplete evidence: leave it for the next batch
            skipped += 1
    safeio.write_json(path, verdicts)
    save_rescued(cache, rescued)
    return {"checked": checked, "rescued": passed, "left": len(pending(verdicts, today)) if not should_stop()
            else max(len(todo) - checked, 0), "skipped": skipped}
