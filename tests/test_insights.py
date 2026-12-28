"""Insights (v1.1.0): the numbers and takeaways, and turning off a starting artist."""
import datetime as dt
from types import SimpleNamespace

import pytest

from music_scout import insights
from music_scout.appdata import KNOWN, NOT_FOR_ME, Opinions, StopSimilar, answer_removal
from music_scout.feedback import FeedbackStore
from music_scout.util import norm

DAY = dt.date(2026, 12, 24)


class Past:
    """A made-up history: add(starting artists, how many, state) and it writes the log and the report."""

    def __init__(self, home):
        self.paths = SimpleNamespace(data=home / "data", reports=home / "reports", cache=home / "cache")
        for p in (self.paths.data, self.paths.reports, self.paths.cache):
            p.mkdir(parents=True)
        self.fb, self.lines, self.i = FeedbackStore(self.paths.data / "scout_log.json"), [], 0

    def add(self, because, n, state, fans=500, learned=False, name=None):
        for _ in range(n):
            self.i += 1
            who = name or f"Found {self.i}"
            a = self.fb.artist(norm(who), who)
            a["recommended"].append("2026-12-20")
            a["audience"] = fans
            if state == "hits":
                a["signals"], a["ever_positive"] = {"like": "2026-12-22", "follow": "2026-12-22"}, True
            elif state == "some":
                a["ever_positive"] = True
            elif state == "heard":
                a["scout_plays"] = {"spotify:track:x": ["2026-12-21T10:00:00Z"]}
            elif state in ("removed", "nope"):      # nope: removed, and you said it's not for you
                a["removed"] = {"spotify:track:x": "2026-12-22"}
                if state == "nope":
                    Opinions(self.paths.data).set(who, "-")
            self.lines += [f"### {who}", f"- Because you like: {because}"
                           + (" (learned from past hits)" if learned else ""), ""]
        return self

    def look(self, **kw):
        (self.paths.reports / "scout-2026-12-20.md").write_text(
            "# Music Scout: December 20, 2026\n\n## New artists\n\n" + "\n".join(self.lines), encoding="utf-8")
        return insights.gather(self.paths, self.fb, DAY, **kw)


@pytest.fixture
def past(tmp_path):
    return Past(tmp_path)


def test_a_bad_starting_artist_is_named_with_what_turning_it_off_would_cost(past):
    x = past.add("Good", 17, "hits").add("Good", 3, "unheard").add("Bad", 8, "nope").add("Bad", 4, "hits") \
        .add("Other", 30, "hits").add("Other", 2, "nope").look()
    assert (x.total.hits, x.total.removed, x.total.unheard) == (51, 10, 3)
    assert [s.name for s in x.best] == ["Other", "Good"] and [s.name for s in x.worst] == ["Bad"]
    assert x.starts.title == "8 of the 10 artists you marked “Not for me” came through Bad" and x.starts.clear
    assert "It led to only 12 of your 64 artists" in x.starts.text and "cost you up to 4 of 51 hits" in x.starts.text
    assert "turn it off" in x.starts.text


def test_too_few_reactions_judge_nobody(past):
    x = past.add("New", 7, "nope").add("New", 20, "unheard").add("Lucky", 6, "hits").look()
    assert not x.best and not x.worst and x.top is None
    assert [t.title for t in (x.starts, x.balance)] == ["Not enough reactions yet"] * 2
    assert not any(t.clear for t in (x.starts, x.balance, x.cutoff_note))
    past.add("New", 1, "nope")
    assert [s.name for s in past.look().worst] == ["New"]        # the 8th reaction


def test_a_removal_without_a_reason_is_never_blamed_on_anyone(past):
    past.add("Bad", 12, "removed").add("Good", 12, "hits").add("Good", 1, "some")
    x = past.look()
    assert x.total.removed == 12 and x.unanswered == 12 and not x.worst      # still counted, but nothing is concluded
    assert "Bad" not in x.starts.title + x.balance.title + x.cutoff_note.text
    todo = insights.unanswered(past.paths, past.fb)
    assert todo[0].via == ["Bad"] and todo[0].picked == "2026-12-20"
    for r in todo:
        answer_removal(past.paths.data, r.name, KNOWN)
    x = past.look()
    assert not x.unanswered and not x.worst                # knowing them already isn't held against Bad either
    for r in todo[:8]:
        answer_removal(past.paths.data, r.name, NOT_FOR_ME)
    x = past.look()
    assert [(s.name, s.nope, s.removed) for s in x.worst] == [("Bad", 8, 12)]


def test_changing_the_answer_leaves_one_answer(past):
    data = past.paths.data
    for why, known, minus in ((KNOWN, True, False), (NOT_FOR_ME, False, True), (None, False, False)):
        answer_removal(data, "Someone", why)
        assert ("Someone" in insights.NeverList(data).read()) is known
        assert ("someone" in Opinions(data).read()[1]) is minus


def test_heard_and_not_heard_are_told_apart(past):
    x = past.add("A", 5, "heard").add("A", 4, "unheard").add("A", 3, "some").look()
    assert (x.total.heard, x.total.unheard, x.total.some) == (5, 4, 3)


def test_bad_starting_artists_dont_decide_what_fans_say(past):
    """Everything by Bad has many fans, so its removals looked like "artists with fewer fans suit you"."""
    past.add("Good", 40, "hits", fans=500).add("Good", 20, "heard", fans=500)
    past.add("Good", 20, "hits", fans=8_000).add("Good", 10, "heard", fans=8_000).add("Bad", 25, "nope", fans=8_000)
    x = past.look()
    assert x.cutoff_note.title == "No clear pattern yet"
    assert "leaves out artists found through Bad" in x.cutoff_note.text
    StopSimilar(past.paths.data).add("Bad")                # turned off: what it led to still says nothing about fans
    assert past.look().cutoff_note.title == "No clear pattern yet"


def test_nothing_stands_out_says_so(past):
    x = past.add("A", 10, "hits").add("A", 4, "unheard").add("B", 10, "hits").add("B", 4, "unheard").look()
    assert x.starts.title == "No clear pattern yet" and not x.starts.clear


def test_turned_off_artists_stay_listed_and_leave_the_takeaway(past):
    past.add("Bad", 8, "nope").add("Good", 12, "hits").add("Good", 1, "some")
    stop = StopSimilar(past.paths.data)
    assert stop.add("Bad") and not stop.add("bad")
    stop.add("Never Seen")
    x = past.look()
    assert [(s.name, s.stopped) for s in x.worst] == [("Bad", True), ("Never Seen", True)]
    assert "Bad" not in x.starts.title
    stop.remove("Bad")
    assert past.look().worst[0].stopped is False
    assert stop.path.read_text(encoding="utf-8").startswith("# Artists Music Scout shouldn't start from")


def test_balance_takeaways(past, tmp_path):
    x = past.add("A", 30, "hits").add("A", 10, "some").add("B", 8, "hits", learned=True) \
        .add("B", 22, "some", learned=True).look(balance=60)
    assert x.balance.title == "Your own top artists work better: 75% hits against 27%"
    assert "toward your own taste" in x.balance.text and "60%" in x.balance.text
    assert "as far as it can" in past.look(balance=100).balance.text
    same = Past(tmp_path / "2").add("A", 30, "hits").add("A", 20, "some").add("B", 18, "hits", learned=True) \
        .add("B", 12, "some", learned=True).look()
    assert same.balance.title == "Both work about as well"
    blame = Past(tmp_path / "3").add("Bad", 14, "nope").add("Bad", 6, "some").add("A", 30, "hits") \
        .add("B", 20, "hits", learned=True).look()
    assert blame.balance.title == "The balance isn't what's causing removals"
    assert "100% hits instead of 60%" in blame.balance.text


def test_cutoff_takeaways(past, tmp_path):
    x = past.add("A", 40, "hits", fans=500).add("A", 10, "hits", fans=40_000).add("A", 20, "some", fans=9_000) \
        .add("A", 2, "nope", fans=40_000).look()
    assert x.cutoff == 500_000 and x.typical_fans == 500
    assert "Leave the cutoff: lowering it to 25,000 would have cost you 10 hits to avoid 2 artists you didn't like." in x.cutoff_note.text
    y = Past(tmp_path / "2").add("A", 30, "hits", fans=500).add("A", 9, "nope", fans=300_000) \
        .add("A", 3, "hits", fans=300_000).look(max_listeners=0)
    assert y.cutoff is None and "Try: set the mainstream cutoff to 250,000 in Settings" in y.cutoff_note.text
    assert "avoided 9 artists you didn't like and cost you 3 hits" in y.cutoff_note.text
    past.fb.data.update(learned_max=250_000, learned_max_history=[{"date": "2026-12-16", "from": 500_000, "to": 250_000}])
    assert past.look().cutoff_was == (500_000, "2026-12-16") and past.look(max_listeners=90_000).cutoff_was is None


def test_names_are_read_from_reports_as_they_were_meant(past):
    (past.paths.cache / "library.json").write_text('{"tracks": {"x": ["Tyler, The Creator"]}}', encoding="utf-8")
    past.add("Tyler, The Creator, Good, animalcollective", 8, "hits").add("Animal Collective", 1, "hits")
    # A preview's picks were never in a playlist.
    (past.paths.reports / "scout-2026-12-20-preview.md").write_text(
        "## New artists\n\n### Found 1\n- Because you like: Preview Only\n", encoding="utf-8")
    x = past.look()
    assert {s.name: s.n for s in x.best} == {"Tyler, The Creator": 8, "Good": 8, "Animal Collective": 9}


def test_an_empty_log_and_missing_reports_are_fine(past):
    x = insights.gather(past.paths, past.fb, DAY)
    assert x.total.n == 0 and x.typical_fans is None and not x.starts.clear
    past.add("A", 9, "hits")
    x = insights.gather(past.paths, past.fb, DAY)      # reports deleted: the totals still work
    assert x.total.hits == 9 and not x.best


# ---- the run honors it ------------------------------------------------------------------------------------

def _run(stop=(), feedback=None, n=1, plus=None):
    from music_scout.pipeline import Settings, run
    from test_scout import FakeMB, FakeSource, FakeSpotify, QUIET, TODAY
    asked = []

    class Source(FakeSource):
        def similar_artists(self, name, limit=40):
            asked.append(name)
            return super().similar_artists(name, limit)
    res = run(FakeSpotify(), Source(), FakeMB(), Settings(n_artists=n, stop_similar=stop, manual_plus=plus or {}), {}, TODAY,
              feedback=feedback, **QUIET)
    return res, asked


def test_a_turned_off_artist_is_never_searched():
    res, asked = _run()
    first = res.seeds[0]
    assert first in asked
    for n in (1, 50):               # 50: comes up short, so it searches wider too
        res, asked = _run((first.upper(),), n=n)
        assert first not in res.seeds and first not in asked and res.seeds
    res, asked = _run(tuple(_run()[0].seeds) + tuple(_run(n=50)[1]))
    assert not res.picks            # everything turned off: no crash, just nothing found


def test_a_turned_off_past_hit_stays_a_hit_but_leads_nowhere(tmp_path):
    fb = FeedbackStore(tmp_path / "log.json")
    a = fb.artist("likedact", "Liked Act")
    a["recommended"].append("2026-07-01")
    from test_scout import TODAY
    plus = {"likedact": "Liked Act"}
    res, asked = _run(feedback=fb, n=50, plus=plus)
    assert "Liked Act" in res.hit_seeds and "Liked Act" in asked
    res, asked = _run(("Liked Act",), feedback=fb, n=50, plus=plus)
    assert not res.hit_seeds and "Liked Act" not in asked and "likedact" in fb.hits(TODAY)


def test_the_next_run_reads_what_the_button_wrote_and_insights_reads_its_report(tmp_path):
    from test_app import _app_run, home
    paths = home(tmp_path, "h")
    out, _, _ = _app_run(paths, dry_run=False)
    assert not (paths.data / "stop_similar.txt").exists()      # only there once it's used
    x = insights.gather(paths, FeedbackStore(paths.data / "scout_log.json"), dt.date.today())
    assert x.total.n == out.picks and x.total.unheard == out.picks
    off = out.result.seeds[0]
    StopSimilar(paths.data).add(off)
    out, _, lines = _app_run(paths, dry_run=True)
    assert off not in out.result.seeds and any(f"not starting from {off}" in ln for ln in lines)
