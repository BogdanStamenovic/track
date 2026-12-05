"""Engine tests: one research cycle, end to end, with the scouts faked out."""

from __future__ import annotations

from pathlib import Path

import pytest

from track import engine
from track.engine import (
    DEFAULT_SOURCE_LIMIT,
    REDISCOVER_EVERY,
    ensure_sources,
    run_assignment,
    run_command,
)
from track.errors import ScoutError
from track.scouts import ListingCheck, ScoutFinding, ScoutResult
from track.store import Store
from track.verify import Verdict


@pytest.fixture(autouse=True)
def no_posting(monkeypatch):
    """Nothing in this module may reach Discord or a scheduler."""
    monkeypatch.setattr("track.engine.post_summary", lambda *a, **k: None)
    monkeypatch.setattr("track.engine.scheduler.schedule", _unexpected("schedule"))
    # The reaper spends a scout of its own on every run. Tests that care
    # about it hand `reap` a fake checker; the rest get one that answers
    # nothing, which is the honest default -- an unanswered check is unknown.
    monkeypatch.setattr("track.reaper.scouts.check_listings", lambda urls, **k: ([], 0.0))
    # Every page reads as an in-stock item unless a test says otherwise, so
    # the tests about scoring and scheduling keep testing that.
    monkeypatch.setattr("track.engine.verify.verify_many", _all_live)
    monkeypatch.setattr("track.reaper.verify.verify_many", _all_live)


def _all_live(urls, **_kwargs):
    return {u: Verdict(u, "live", "in stock") for u in urls}


def _unexpected(what: str):
    def boom(*a, **k):
        raise AssertionError(f"{what} should not have been called")

    return boom


def _fake_scouts(monkeypatch, findings, *, cost=0.0, blocked=0):
    monkeypatch.setattr(
        "track.engine.scouts.run_scouts",
        lambda *a, **k: ScoutResult(findings=list(findings), cost_usd=cost, blocked=blocked),
    )


def _fake_discovery(monkeypatch, sources, *, cost=0.0):
    monkeypatch.setattr(
        "track.engine.scouts.discover_sources", lambda *a, **k: (list(sources), cost)
    )


def _sf(title: str, price: float | None, source: str = "eBay", url: str | None = None):
    return ScoutFinding(source, title, price, "USD", url or f"https://x/{title}")


# -- source discovery ----------------------------------------------------


def test_discovery_runs_when_an_assignment_has_no_sources(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a laptop", 3600)
    _fake_discovery(monkeypatch, [{"source": "eBay", "url": "https://ebay.com", "notes": "cheap"}])

    names, cost = ensure_sources(store, a)

    assert names == ["eBay"]
    assert [s.name for s in store.list_sources(a.id)] == ["eBay"]
    assert cost == 0.0


def test_discovery_is_skipped_when_sources_are_already_known(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a laptop", 3600)
    store.upsert_source(a.id, "eBay")
    monkeypatch.setattr("track.engine.scouts.discover_sources", _unexpected("discover_sources"))

    assert ensure_sources(store, a)[0] == ["eBay"]


def test_discovery_repeats_periodically_so_the_source_list_cannot_ossify(
    store: Store, monkeypatch
) -> None:
    a = store.add_assignment("a laptop", 3600)
    store.upsert_source(a.id, "eBay")
    for _ in range(REDISCOVER_EVERY):
        store.mark_ran(a.id)
    refreshed = store.get_assignment(a.id)
    assert refreshed is not None
    _fake_discovery(monkeypatch, [{"source": "Craigslist"}])

    names, _cost = ensure_sources(store, refreshed)

    assert names == ["eBay", "Craigslist"]


def test_failed_discovery_warns_and_keeps_what_is_known(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a laptop", 3600)

    def boom(*args, **kwargs):
        raise ScoutError("claude CLI not found on PATH")

    monkeypatch.setattr("track.engine.scouts.discover_sources", boom)
    warnings: list[str] = []

    names, _cost = ensure_sources(store, a, warn=warnings.append)

    assert names == []
    assert any("source discovery failed" in w for w in warnings)


# -- a run ---------------------------------------------------------------


def test_a_run_stores_scores_and_summarises(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a laptop", 3600)
    store.upsert_source(a.id, "eBay")
    _fake_scouts(monkeypatch, [_sf("ThinkPad", 300.0)], cost=0.12)

    outcome = run_assignment(store, a)
    findings, summary = outcome.findings, outcome.summary

    assert len(findings) == 1
    assert findings[0].is_new is True
    assert findings[0].score == 0.5  # no history yet
    assert "ThinkPad" in summary
    assert store.total_cost(a.id) == pytest.approx(0.12)
    refreshed = store.get_assignment(a.id)
    assert refreshed is not None and refreshed.runs_count == 1


def test_the_second_sighting_of_a_listing_is_not_new(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a laptop", 3600)
    store.upsert_source(a.id, "eBay")
    _fake_scouts(monkeypatch, [_sf("ThinkPad", 300.0)])

    run_assignment(store, a)
    second = run_assignment(store, store.get_assignment(a.id) or a).findings

    assert second[0].is_new is False


def test_scores_do_not_depend_on_which_scout_returned_first(tmp_path, monkeypatch) -> None:
    """History is frozen at run start; extending it mid-run made scores order-dependent."""
    batch = [_sf("a", 100.0), _sf("b", 200.0), _sf("c", 300.0)]

    def scores_for(label, order):
        with Store(tmp_path / f"{label}.db") as s:
            assignment = s.add_assignment("a laptop", 3600)
            s.upsert_source(assignment.id, "eBay")
            # Seed history first, otherwise every score is the neutral 0.5 and
            # the comparison below would hold even for an order-dependent scorer.
            _fake_scouts(monkeypatch, [_sf("seed", 250.0)])
            run_assignment(s, assignment)
            _fake_scouts(monkeypatch, order)
            found = run_assignment(s, s.get_assignment(assignment.id) or assignment).findings
            return {f.title: f.score for f in found}

    forwards = scores_for("fwd", batch)
    backwards = scores_for("rev", list(reversed(batch)))

    assert forwards == backwards
    assert forwards["a"] == 1.0, "cheaper than the seed"
    assert forwards["c"] == 0.0, "dearer than the seed"


def test_a_price_drop_is_scored_against_the_history_that_existed(
    store: Store, monkeypatch
) -> None:
    a = store.add_assignment("a laptop", 3600)
    store.upsert_source(a.id, "eBay")

    _fake_scouts(monkeypatch, [_sf("expensive", 900.0)])
    run_assignment(store, a)

    _fake_scouts(monkeypatch, [_sf("bargain", 100.0)])
    second = run_assignment(store, store.get_assignment(a.id) or a).findings

    assert second[0].score == 1.0


def test_an_earlier_finding_is_never_rescored(store: Store, monkeypatch) -> None:
    """Append-only: a later cheaper listing must not demote yesterday's row."""
    a = store.add_assignment("a laptop", 3600)
    store.upsert_source(a.id, "eBay")

    _fake_scouts(monkeypatch, [_sf("first", 500.0)])
    (first,) = run_assignment(store, a).findings
    original_score = first.score

    _fake_scouts(monkeypatch, [_sf("cheaper", 10.0)])
    run_assignment(store, store.get_assignment(a.id) or a)

    still_there = next(f for f in store.latest_findings(a.id) if f.title == "first")
    assert still_there.score == original_score


def test_an_unpriced_listing_is_stored_unscored_not_dropped(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a laptop", 3600)
    store.upsert_source(a.id, "eBay")
    _fake_scouts(monkeypatch, [_sf("blocked", None)], blocked=1)

    warnings: list[str] = []
    findings = run_assignment(store, a, warn=warnings.append).findings

    assert findings[0].price is None
    assert findings[0].score is None
    assert any("without a price" in w for w in warnings)


def test_scouted_sources_are_learned(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a laptop", 3600)
    store.upsert_source(a.id, "eBay")
    _fake_scouts(monkeypatch, [_sf("t", 10.0, source="Marktplaats")])

    run_assignment(store, a)

    assert "Marktplaats" in {s.name for s in store.list_sources(a.id)}


def test_no_sources_yields_an_honest_empty_run(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a laptop", 3600)
    _fake_discovery(monkeypatch, [])
    _fake_scouts(monkeypatch, [])

    outcome = run_assignment(store, a)
    findings, summary = outcome.findings, outcome.summary

    assert findings == []
    assert "Nothing new this run." in summary


# -- posting and re-arming ------------------------------------------------


def test_the_summary_goes_to_the_assignments_own_agent(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a laptop", 3600, notify_agent="track-dev")
    store.upsert_source(a.id, "eBay")
    _fake_scouts(monkeypatch, [_sf("t", 10.0)])
    seen: dict = {}
    monkeypatch.setattr(
        "track.engine.post_summary", lambda summary, agent=None: seen.update(agent=agent)
    )

    run_assignment(store, a, post=True)

    assert seen["agent"] == "track-dev"


def test_a_failed_post_warns_but_the_findings_are_still_kept(
    store: Store, monkeypatch
) -> None:
    from track.errors import ReportError

    a = store.add_assignment("a laptop", 3600)
    store.upsert_source(a.id, "eBay")
    _fake_scouts(monkeypatch, [_sf("t", 10.0)])
    monkeypatch.setattr(
        "track.engine.post_summary", _raiser(ReportError("hotline-say exited 1"))
    )
    warnings: list[str] = []

    findings = run_assignment(store, a, post=True, warn=warnings.append).findings

    assert len(findings) == 1
    assert any("could not post summary" in w for w in warnings)


def test_a_wake_backed_assignment_rearms_itself(store: Store, monkeypatch) -> None:
    from track.scheduler import ScheduleResult

    a = store.add_assignment("a laptop", 3600, wake_backend="rtcwake")
    store.set_schedule(a.id, "job-1", "wake", "2026-01-01T00:00:00+00:00")
    store.upsert_source(a.id, "eBay")
    _fake_scouts(monkeypatch, [])
    calls: list[dict] = []
    monkeypatch.setattr(
        "track.engine.scheduler.schedule",
        lambda *args, **kw: calls.append(kw)
        or ScheduleResult("job-2", "wake", "2026-01-01T01:00:00+00:00", "job-2-resume"),
    )

    run_assignment(store, store.get_assignment(a.id) or a)

    assert calls[0]["wake_backend"] == "rtcwake"
    refreshed = store.get_assignment(a.id)
    assert refreshed is not None
    assert (refreshed.job_id, refreshed.resume_job_id) == ("job-2", "job-2-resume")


def test_a_systemd_backed_assignment_does_not_rearm(store: Store, monkeypatch) -> None:
    """The timer already recurs; re-arming it would be a second schedule."""
    a = store.add_assignment("a laptop", 3600)
    store.set_schedule(a.id, "track-a1.timer", "systemd-timer", "2026-01-01T00:00:00+00:00")
    store.upsert_source(a.id, "eBay")
    _fake_scouts(monkeypatch, [])

    run_assignment(store, store.get_assignment(a.id) or a)  # scheduler.schedule would raise


def test_a_paused_assignment_does_not_rearm(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a laptop", 3600)
    store.set_schedule(a.id, "job-1", "wake", "2026-01-01T00:00:00+00:00")
    store.set_status(a.id, "paused")
    store.upsert_source(a.id, "eBay")
    _fake_scouts(monkeypatch, [])

    run_assignment(store, store.get_assignment(a.id) or a)


def _raiser(exc: Exception):
    def boom(*a, **k):
        raise exc

    return boom


def test_a_failed_rearm_reaches_discord_not_just_stderr(store: Store, monkeypatch) -> None:
    """The stderr of a run nobody launched is read by nobody."""
    from track.errors import SchedulerError

    a = store.add_assignment("a laptop", 3600, notify_agent="track-dev")
    store.set_schedule(a.id, "job-1", "wake", "2026-01-01T00:00:00+00:00")
    store.upsert_source(a.id, "eBay")
    _fake_scouts(monkeypatch, [_sf("t", 10.0)])
    monkeypatch.setattr(
        "track.engine.scheduler.schedule",
        _raiser(SchedulerError("wake add failed: UNIQUE constraint failed")),
    )
    posted: list[str] = []
    monkeypatch.setattr(
        "track.engine.post_summary", lambda summary, agent=None: posted.append(summary)
    )
    warnings: list[str] = []

    findings = run_assignment(store, a, warn=warnings.append).findings

    assert "UNIQUE constraint failed" in posted[0]
    assert "will not run" in posted[0]
    assert len(findings) == 1, "the run's own findings are still kept"
    assert any("could not schedule" in w for w in warnings)


def test_a_healthy_rearm_leaves_no_warning_in_the_summary(store: Store, monkeypatch) -> None:
    from track.scheduler import ScheduleResult

    a = store.add_assignment("a laptop", 3600)
    store.set_schedule(a.id, "job-1", "wake", "2026-01-01T00:00:00+00:00")
    store.upsert_source(a.id, "eBay")
    _fake_scouts(monkeypatch, [])
    monkeypatch.setattr(
        "track.engine.scheduler.schedule",
        lambda *a, **k: ScheduleResult("job-2", "wake", "2026-01-01T01:00:00+00:00"),
    )

    summary = run_assignment(store, store.get_assignment(a.id) or a).summary
    assert "will not run" not in summary


# -- what a fired task actually runs --------------------------------------


def test_the_scheduled_command_names_the_database_it_was_created_in(
    store: Store, tmp_path
) -> None:
    """A fired task inherits no cwd and no --db; it would find the wrong store."""
    cmd = run_command(store, "abc123")

    assert "--db" in cmd
    assert cmd[cmd.index("--db") + 1] == str(store.db_path.resolve())
    assert cmd[-2:] == ["run", "abc123"]


def test_the_scheduled_command_is_an_absolute_path_not_a_bare_name(store: Store) -> None:
    """systemd and wake units do not share this process's PATH."""
    assert run_command(store, "abc123")[0].startswith("/")


def test_rearming_reproduces_the_same_command_it_was_scheduled_with(
    store: Store, monkeypatch
) -> None:
    """The re-arm rewrites the task string every run; drift means run 2 fails."""
    from track.scheduler import ScheduleResult

    a = store.add_assignment("a laptop", 3600)
    store.set_schedule(a.id, "job-1", "wake", "2026-01-01T00:00:00+00:00")
    store.upsert_source(a.id, "eBay")
    _fake_scouts(monkeypatch, [])
    seen: list[list[str]] = []
    monkeypatch.setattr(
        "track.engine.scheduler.schedule",
        lambda aid, interval, cmd, **kw: seen.append(cmd)
        or ScheduleResult("job-2", "wake", "2026-01-01T01:00:00+00:00"),
    )

    run_assignment(store, store.get_assignment(a.id) or a)

    assert seen[0] == run_command(store, a.id)


# -- the tuning constants, pinned to what they are actually for ------------


def test_a_run_fans_out_to_several_sources() -> None:
    """One scout is not a survey; a silent drop to 1 halves the tool's value."""
    assert DEFAULT_SOURCE_LIMIT >= 3


def test_source_discovery_is_periodic_not_per_run() -> None:
    """Rediscovering every run pays the discovery scout's cost every run."""
    assert REDISCOVER_EVERY >= 5


def test_only_the_source_limit_worth_of_scouts_is_launched(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a laptop", 3600)
    for i in range(DEFAULT_SOURCE_LIMIT + 3):
        store.upsert_source(a.id, f"source-{i}")
    seen: dict = {}
    monkeypatch.setattr(
        "track.engine.scouts.run_scouts",
        lambda text, hints, **k: seen.update(hints=hints) or ScoutResult(),
    )

    run_assignment(store, a)

    assert len(seen["hints"]) == DEFAULT_SOURCE_LIMIT


def test_a_finding_is_scored_only_against_its_own_currency(store: Store, monkeypatch) -> None:
    """Pooled as bare floats, every dinar-priced listing outranks every euro one."""
    a = store.add_assignment("a filter module", 3600, market="Serbia")
    store.upsert_source(a.id, "KupujemProdajem")
    _fake_scouts(monkeypatch, [
        ScoutFinding("KP", "dinar cheap", 3000.0, "RSD", "https://kp/1"),
        ScoutFinding("KP", "dinar dear", 9000.0, "RSD", "https://kp/2"),
    ])
    run_assignment(store, a)

    _fake_scouts(monkeypatch, [
        ScoutFinding("KP", "euro listing", 40.0, "EUR", "https://kp/3"),
    ])
    found = run_assignment(store, store.get_assignment(a.id) or a).findings

    # 40 is a smaller number than every RSD price on record; if the currencies
    # were pooled it would score 1.0 for being "cheapest ever".
    assert found[0].score == 0.5, "no EUR history yet, so it is unjudgeable, not a bargain"


def test_the_market_is_passed_to_the_scouts(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a laptop", 3600, market="Serbia")
    store.upsert_source(a.id, "KupujemProdajem")
    seen: dict = {}
    monkeypatch.setattr(
        "track.engine.scouts.run_scouts",
        lambda text, hints, **k: seen.update(k) or ScoutResult(),
    )

    run_assignment(store, a)

    assert seen["market"] == "Serbia"


def test_the_market_is_passed_to_source_discovery(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a laptop", 3600, market="Serbia")
    seen: dict = {}
    monkeypatch.setattr(
        "track.engine.scouts.discover_sources",
        lambda text, **k: seen.update(k) or ([], 0.0),
    )

    ensure_sources(store, a)

    assert seen["market"] == "Serbia"


# -- index urls ----------------------------------------------------------


def test_a_run_keeps_listings_that_share_a_search_url_apart(store: Store, monkeypatch) -> None:
    """Ten cards behind one `?keywords=` URL must not collapse into one listing."""
    a = store.add_assignment("a gpu", 3600)
    store.upsert_source(a.id, "KP")
    url = "https://kp.com/graficke/pretraga?keywords=RTX+3060"
    _fake_scouts(
        monkeypatch,
        [
            ScoutFinding("KP", "MSI RTX 3060 12GB", 245.0, "EUR", url),
            ScoutFinding("KP", "ASUS RTX 3060 12GB", 399.0, "EUR", url),
        ],
    )

    run_assignment(store, a)

    assert len(store.latest_findings(a.id)) == 2
    assert store.index_url_bases(a.id) == {"kp.com/graficke/pretraga"}


def test_an_index_url_stays_classified_when_a_later_run_returns_one_hit(
    store: Store, monkeypatch
) -> None:
    """Otherwise the same listing gets a different key run to run, splitting it."""
    a = store.add_assignment("a gpu", 3600)
    store.upsert_source(a.id, "KP")
    url = "https://kp.com/graficke/pretraga?keywords=RTX+3060"
    _fake_scouts(
        monkeypatch,
        [
            ScoutFinding("KP", "MSI RTX 3060 12GB", 245.0, "EUR", url),
            ScoutFinding("KP", "ASUS RTX 3060 12GB", 399.0, "EUR", url),
        ],
    )
    run_assignment(store, a)

    _fake_scouts(monkeypatch, [ScoutFinding("KP", "MSI RTX 3060 12GB", 230.0, "EUR", url)])
    second = run_assignment(store, store.get_assignment(a.id))

    assert [f.is_new for f in second.findings] == [False]
    assert len(store.latest_findings(a.id)) == 2


# -- mispricing ----------------------------------------------------------


def test_comparables_arriving_in_the_same_run_still_separate_them(
    store: Store, monkeypatch
) -> None:
    """Five of one card in the first run of a new assignment: the case that
    scored a flat 0.50 for all five before comparables existed."""
    a = store.add_assignment("a gpu", 3600)
    store.upsert_source(a.id, "KP")
    prices = [230.0, 245.0, 300.0, 310.0, 440.0]
    _fake_scouts(
        monkeypatch,
        [
            ScoutFinding("KP", f"MSI GeForce RTX 3060 12GB model {i}", p, "EUR", f"https://x/{i}")
            for i, p in enumerate(prices)
        ],
    )

    outcome = run_assignment(store, a)

    by_price = {f.price: f for f in outcome.findings}
    assert all(f.score_basis == "mispricing" for f in outcome.findings)
    assert by_price[230.0].score > by_price[440.0].score
    assert len({f.score for f in outcome.findings}) == len(prices)


def test_a_finding_records_the_reference_it_was_judged_against(
    store: Store, monkeypatch
) -> None:
    a = store.add_assignment("a gpu", 3600)
    store.upsert_source(a.id, "KP")
    _fake_scouts(
        monkeypatch,
        [
            ScoutFinding("KP", "MSI GeForce RTX 3060 12GB VENTUS", 300.0, "EUR", "https://x/1"),
            ScoutFinding("KP", "ASUS GeForce RTX 3060 12GB VENTUS", 230.0, "EUR", "https://x/2"),
        ],
    )

    outcome = run_assignment(store, a)

    cheap = min(outcome.findings, key=lambda f: f.price or 0)
    assert cheap.reference_price == 300.0
    assert cheap.reference_n == 1
    assert store.comparables(cheap.id) != []


def test_a_listing_with_no_comparable_still_ranks(store: Store, monkeypatch) -> None:
    """Degraded, not dropped -- and it says so."""
    a = store.add_assignment("a gpu", 3600)
    store.upsert_source(a.id, "KP")
    _fake_scouts(
        monkeypatch,
        [
            ScoutFinding("KP", "MSI GeForce RTX 3060 12GB", 300.0, "EUR", "https://x/1"),
            ScoutFinding("KP", "Bosch dishwasher SMS46KI03E", 210.0, "EUR", "https://x/2"),
        ],
    )

    outcome = run_assignment(store, a)

    odd = next(f for f in outcome.findings if "Bosch" in f.title)
    assert odd.score is not None
    assert odd.score_basis == "cheapness"
    assert odd.reference_price is None


def test_an_unpriced_listing_gets_no_basis_at_all(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a gpu", 3600)
    store.upsert_source(a.id, "KP")
    _fake_scouts(monkeypatch, [ScoutFinding("KP", "MSI RTX 3060 12GB", None, None, "https://x/1")])

    outcome = run_assignment(store, a)

    assert outcome.findings[0].score is None
    assert outcome.findings[0].score_basis is None


# -- provenance ----------------------------------------------------------


def test_a_run_keeps_the_scouts_reason_and_both_kinds_of_age(
    store: Store, monkeypatch
) -> None:
    a = store.add_assignment("a laptop", 3600)
    store.upsert_source(a.id, "KP")
    _fake_scouts(
        monkeypatch,
        [
            ScoutFinding(
                "KP", "Lenovo ThinkPad T490 i7 16GB", 230.0, "EUR", "https://kp/1",
                rationale="Cheapest T490 with 512GB; three others sit at 280-300 EUR.",
                condition="used", posted_at="2026-08-30", age_days=5.0, product_year=2019,
            )
        ],
    )

    stored = run_assignment(store, a).findings[0]

    assert stored.rationale.startswith("Cheapest T490")
    assert stored.condition == "used"
    assert stored.listing_posted_at == "2026-08-30"
    assert stored.listing_age_days == 5.0
    assert stored.product_year == 2019


def test_a_listing_seen_again_updates_its_status_without_losing_its_first_sighting(
    store: Store, monkeypatch
) -> None:
    a = store.add_assignment("a laptop", 3600)
    store.upsert_source(a.id, "KP")
    _fake_scouts(monkeypatch, [_sf("ThinkPad T490", 300.0, url="https://kp/1")])
    run_assignment(store, a)
    first = store.listing_status(a.id, store.latest_findings(a.id)[0].dedup_key)

    _fake_scouts(monkeypatch, [_sf("ThinkPad T490", 280.0, url="https://kp/1")])
    run_assignment(store, store.get_assignment(a.id))
    later = store.listing_status(a.id, store.latest_findings(a.id)[0].dedup_key)

    assert later.first_seen_at == first.first_seen_at
    assert later.times_seen == 2


# -- the reaper ----------------------------------------------------------


def test_a_run_re_checks_listings_it_did_not_see(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a laptop", 3600)
    store.upsert_source(a.id, "KP")
    _fake_scouts(monkeypatch, [_sf("ThinkPad T490", 300.0, url="https://kp/1")])
    run_assignment(store, a)
    # The page check cannot tell, so the model scout is asked.
    monkeypatch.setattr(
        "track.reaper.verify.verify_many",
        lambda urls, **k: {u: Verdict(u, "unknown", "page said nothing") for u in urls},
    )

    checked: list[list[str]] = []
    monkeypatch.setattr(
        "track.reaper.scouts.check_listings",
        lambda urls, **k: (checked.append(urls), ([ListingCheck(urls[0], "gone")], 0.0))[1],
    )
    _fake_scouts(monkeypatch, [_sf("ThinkPad X1", 400.0, url="https://kp/2")])
    outcome = run_assignment(store, store.get_assignment(a.id))

    assert checked == [["https://kp/1"]]
    assert outcome.reaped.retired_gone == ["ThinkPad T490"]
    assert [f.title for f in store.live_listings(a.id)] == ["ThinkPad X1"]


def test_the_reapers_scout_is_counted_in_the_runs_usage(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a laptop", 3600)
    store.upsert_source(a.id, "KP")
    _fake_scouts(monkeypatch, [_sf("ThinkPad T490", 300.0, url="https://kp/1")])
    run_assignment(store, a)
    # The page check cannot tell, so the model scout is asked.
    monkeypatch.setattr(
        "track.reaper.verify.verify_many",
        lambda urls, **k: {u: Verdict(u, "unknown", "page said nothing") for u in urls},
    )

    monkeypatch.setattr(
        "track.reaper.scouts.check_listings", lambda urls, **k: ([], 0.07)
    )
    _fake_scouts(monkeypatch, [_sf("ThinkPad X1", 400.0, url="https://kp/2")], cost=0.2)
    run_assignment(store, store.get_assignment(a.id))

    assert store.list_runs(a.id, 1)[0].cost_usd == pytest.approx(0.27)


def test_a_retired_listing_no_longer_sets_the_going_rate(store: Store, monkeypatch) -> None:
    """A reference price is what you could pay today."""
    a = store.add_assignment("a gpu", 3600)
    store.upsert_source(a.id, "KP")
    _fake_scouts(monkeypatch, [_sf("MSI GeForce RTX 3060 12GB VENTUS", 600.0, url="https://kp/1")])
    run_assignment(store, a)
    store.retire(a.id, store.latest_findings(a.id)[0].dedup_key, reason="gone")

    _fake_scouts(monkeypatch, [_sf("ASUS GeForce RTX 3060 12GB VENTUS", 300.0, url="https://kp/2")])
    outcome = run_assignment(store, store.get_assignment(a.id))

    assert outcome.findings[0].reference_price is None
    assert outcome.findings[0].score_basis == "cheapness"


# -- resolving the binary a scheduled task will actually run ---------------
#
# The failure this guards against: `shutil.which("track")` returned an
# absolute path to a two-line `#!/bin/sh` shim whose body was `exec ownbox
# "$@"`. `ownbox` was not on the PATH a wake task fires with, so the armed
# command exited 127 having done nothing -- while still carrying
# `--then poweroff`, which would have powered the box off anyway.


def _script(path: Path, shebang: str | None, body: str = "exit 0\n") -> Path:
    path.write_text(f"#!{shebang}\n{body}" if shebang else body)
    path.chmod(0o755)
    return path


def test_a_shell_wrapper_does_not_survive_a_bare_path(tmp_path: Path) -> None:
    shim = _script(tmp_path / "track", "/bin/sh", "exec ownbox 'track' \"$@\"\n")
    assert not engine._survives_a_bare_path(shim)


def test_an_env_shebang_does_not_either(tmp_path: Path) -> None:
    """`#!/usr/bin/env python` looks python up on PATH at run time.

    An absolute path to the script says nothing about whether it can start.
    """
    assert not engine._survives_a_bare_path(
        _script(tmp_path / "track", "/usr/bin/env python3")
    )


def test_a_console_script_with_an_absolute_interpreter_survives(tmp_path: Path) -> None:
    assert engine._survives_a_bare_path(
        _script(tmp_path / "track", "/some/venv/bin/python")
    )


def test_a_real_binary_needs_nothing(tmp_path: Path) -> None:
    binary = tmp_path / "track"
    binary.write_bytes(b"\x7fELF\x02\x01\x01\x00")
    binary.chmod(0o755)
    assert engine._survives_a_bare_path(binary)


def test_a_relative_shebang_is_refused(tmp_path: Path) -> None:
    assert not engine._survives_a_bare_path(_script(tmp_path / "track", "python3"))


def test_a_missing_file_is_refused(tmp_path: Path) -> None:
    assert not engine._survives_a_bare_path(tmp_path / "nope")


def test_the_venv_console_script_beats_a_wrapper_on_path(
    monkeypatch, tmp_path: Path
) -> None:
    """The whole bug, as a test.

    `which` finds the wrapper; the console script beside the running
    interpreter is the one that actually works, and it wins.
    """
    venv = tmp_path / "venv" / "bin"
    venv.mkdir(parents=True)
    _script(venv / "track", str(venv / "python"))
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    wrapper = _script(shim_dir / "track", "/bin/sh", "exec ownbox\n")

    monkeypatch.setattr(engine.sys, "executable", str(venv / "python"))
    monkeypatch.setattr(engine.shutil, "which", lambda _name: str(wrapper))

    assert engine.track_binary() == str(venv / "track")


def test_a_wrapper_is_used_but_warned_about_when_it_is_all_there_is(
    monkeypatch, tmp_path: Path
) -> None:
    """Scheduling something that may fail loudly beats not scheduling at all."""
    wrapper = _script(tmp_path / "track", "/bin/sh", "exec ownbox\n")
    monkeypatch.setattr(engine.sys, "executable", str(tmp_path / "nothing" / "python"))
    monkeypatch.setattr(engine.shutil, "which", lambda _name: str(wrapper))
    # argv[0] is the last-resort candidate and under pytest it is pytest,
    # which is a perfectly good console script -- so it has to be pinned
    # somewhere absent for the wrapper to be the only thing there is.
    monkeypatch.setattr(engine.sys, "argv", [str(tmp_path / "nothing" / "track")])
    warnings: list[str] = []

    assert engine.track_binary(warn=warnings.append) == str(wrapper)
    assert any("exit 127" in w for w in warnings)


def test_the_scheduled_command_never_depends_on_a_bare_name(store) -> None:
    """The property, asserted directly on what gets written into a task.

    Every element must be an absolute path or a flag -- a fired task inherits
    no PATH, no cwd and no environment from whoever scheduled it.
    """
    for cmd in (
        engine.run_command(store, "a1"),
        engine.slot_run_command(store, "08:00"),
    ):
        assert Path(cmd[0]).is_absolute()
        assert engine._survives_a_bare_path(Path(cmd[0]))
        assert Path(cmd[cmd.index("--db") + 1]).is_absolute()


def test_the_running_interpreter_s_sibling_wins_among_equals(
    monkeypatch, tmp_path: Path
) -> None:
    """Ordering only decides between candidates that both work.

    Certification is what makes the answer safe; this is what stops a stale
    second install on PATH being preferred over the track that is running.
    """
    venv = tmp_path / "venv" / "bin"
    venv.mkdir(parents=True)
    _script(venv / "track", str(venv / "python"))
    stale = tmp_path / "stale"
    stale.mkdir()
    _script(stale / "track", "/usr/bin/python3")

    monkeypatch.setattr(engine.sys, "executable", str(venv / "python"))
    monkeypatch.setattr(engine.shutil, "which", lambda _name: str(stale / "track"))

    assert engine.track_binary() == str(venv / "track")


# -- every find is checked against its own page ----------------------------


def _pages(monkeypatch, verdicts: dict[str, tuple[str, str]], *, price=None, currency=None):
    """Fake page reads for this run's finds; `price` only on live ones."""
    asked: list[list[str]] = []

    def fake(urls, **_k):
        asked.append(list(urls))
        out = {}
        for u in urls:
            state, note = verdicts.get(u, ("live", "in stock"))
            live = state == "live"
            out[u] = Verdict(u, state, note, price if live else None, currency if live else None)
        return out

    monkeypatch.setattr("track.engine.verify.verify_many", fake)
    return asked


def test_finds_whose_page_says_they_cannot_be_bought_are_retired_not_reported(
    store: Store, monkeypatch
) -> None:
    """The six SBC finds of 2026-12-05, none of which could be bought."""
    a = store.add_assignment("a Pi Zero", 3600)
    store.upsert_source(a.id, "shops")
    _fake_scouts(monkeypatch, [
        _sf("Zero 2 W Elektroleum", 4000.0, url="https://elektroleum.rs/?p=8753"),
        _sf("Zero WH MikroPrinc", 3000.0, url="https://mikroprinc.com/sr/proizvod/zero-wh"),
        _sf("Zero 2 W TME", None, url="https://tme.eu/rs/katalog/pi"),
        _sf("Zero 2 W Olimex", 18.0, url="https://olimex.com/RPi-ZERO-2W"),
    ])
    _pages(monkeypatch, {
        "https://elektroleum.rs/?p=8753": ("unavailable", "back-order"),
        "https://mikroprinc.com/sr/proizvod/zero-wh": ("gone", "redirects to the front page"),
        "https://tme.eu/rs/katalog/pi": ("not_listing", "the URL is a katalog page"),
        "https://olimex.com/RPi-ZERO-2W": ("unavailable", "out of stock"),
    })

    outcome = run_assignment(store, a)

    assert outcome.usable == 0
    for title in ("Elektroleum", "MikroPrinc", "TME", "Olimex"):
        assert title not in outcome.summary
    assert "0 new and confirmed on offer" in outcome.summary
    assert store.best_findings(a.id) == []
    assert store.live_listings(a.id) == []
    reasons = sorted(s.retired_reason for s in store.retired_listings(a.id))
    assert reasons == ["gone", "not_listing", "unavailable", "unavailable"]
    # History is kept: the sightings are stored, with what their page said.
    assert sorted(f.page_state for f in store.latest_findings(a.id)) == reasons


def test_a_blocked_find_is_kept_as_unverified(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a Pi Zero", 3600)
    store.upsert_source(a.id, "eBay")
    _fake_scouts(monkeypatch, [_sf("Zero 2 W", 20.0, url="https://ebay.com/itm/1")])
    _pages(monkeypatch, {"https://ebay.com/itm/1": ("blocked", "HTTP 403")})

    outcome = run_assignment(store, a)

    assert outcome.usable == 0
    assert store.best_findings(a.id) == []
    assert [f.title for f in store.unverified_findings(a.id)] == ["Zero 2 W"]
    assert store.retired_listings(a.id) == []
    assert "Unverified" in outcome.summary and "HTTP 403" in outcome.summary


def test_a_live_page_price_replaces_the_scouts_snippet(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a laptop", 3600)
    store.upsert_source(a.id, "KP")
    _fake_scouts(monkeypatch, [_sf("ThinkPad", 300.0, url="https://kp/oglas/1")])
    _pages(monkeypatch, {}, price=32000.0, currency="rsd")

    outcome = run_assignment(store, a)

    [found] = outcome.findings
    assert (found.price, found.currency, found.page_state) == (32000.0, "RSD", "live")
    assert outcome.usable == 1
    assert [f.title for f in store.best_findings(a.id)] == ["ThinkPad"]


def test_a_dead_find_does_not_set_the_going_rate(store: Store, monkeypatch) -> None:
    """A category page's snippet price is not a price anyone can pay."""
    a = store.add_assignment("a laptop", 3600)
    store.upsert_source(a.id, "KP")
    _fake_scouts(monkeypatch, [
        _sf("ThinkPad T490 16GB", 100.0, url="https://kp/category"),
        _sf("ThinkPad T490 16GB 512GB", 300.0, url="https://kp/oglas/2"),
    ])
    _pages(monkeypatch, {"https://kp/category": ("not_listing", "category page")})

    outcome = run_assignment(store, a)

    live = [f for f in outcome.findings if f.page_state == "live"]
    assert len(live) == 1 and live[0].reference_price is None


def test_a_url_known_to_be_a_search_page_is_not_fetched(store: Store, monkeypatch) -> None:
    a = store.add_assignment("a laptop", 3600)
    store.upsert_source(a.id, "KP")
    _fake_scouts(monkeypatch, [
        _sf("ThinkPad A", 300.0, url="https://kp/search?q=x"),
        _sf("ThinkPad B", 310.0, url="https://kp/search?q=x"),
    ])
    asked = _pages(monkeypatch, {})

    outcome = run_assignment(store, a)

    assert all("kp/search" not in u for batch in asked for u in batch)
    assert {f.page_state for f in outcome.findings} == {"not_listing"}
