"""Orchestrates one research cycle for an assignment.

Ties together scouting, scoring, storage and reporting, and -- when the
assignment is scheduled through `wake` -- re-arms its own next wakeup before
returning, since wake tasks are one-shot (see scheduler.py). A
`systemd-timer`-backed assignment already recurs on its own.

Two ordering rules that the correctness of the scores depends on:

* The market a finding is scored against is snapshotted once, before any
  finding is scored, and not extended during the run. Scoring against a
  snapshot that grows as the run proceeds would make a finding's score depend
  on which scout happened to return first, so two identical runs could
  disagree. The snapshot spans the assignment's history *and* the whole of
  this run's haul, because comparables often arrive together.
* Findings are only ever appended. A run scores its own findings against the
  history that existed when it started and never touches an earlier row, so
  history means "what this looked like at the time", permanently. The reaper
  that runs afterwards obeys the same rule -- it marks listings retired in a
  separate table and deletes nothing.
"""

from __future__ import annotations

import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import reaper, scheduler, scouts, verify
from .errors import TrackError
from .models import Assignment, Finding, SourceStat
from .report import build_summary, post_summary
from .scoring import (
    Comparable,
    Market,
    dedup_key,
    index_url_bases,
    mispricing_score,
    source_stats,
    underpriced_score,
    url_basis,
)
from .store import Store

DEFAULT_SOURCE_LIMIT = 5

# The longest one research cycle can take before its own timeouts stop it.
# Derived from those timeouts rather than measured, because a measurement is
# a sample and this is the ceiling -- and because the number is used to tell
# an external scheduler when to give up, where guessing low kills a run that
# was still working. Twelve real runs on this database took 37s to 224s, so
# the ceiling is roughly 2.5x the worst one actually seen.
#
# wake's own default is 300s, which is under a single assignment's ceiling
# and well under a slot running several. A morning run being killed at the
# five-minute mark is how you get a report that never arrives and no error
# that says why.
# Reading every fresh finding's own page (verify.py) is bounded by this many
# seconds for the whole batch, whatever the sites do.
FRESH_VERIFY_DEADLINE = 60

WORST_CASE_RUN_SECONDS = (
    scouts.DEFAULT_TIMEOUT  # source discovery, when it is due
    + scouts.DEFAULT_TIMEOUT
    * -(-DEFAULT_SOURCE_LIMIT // scouts.DEFAULT_MAX_WORKERS)  # scout waves
    + FRESH_VERIFY_DEADLINE  # reading this run's own finds
    + reaper.REAP_VERIFY_DEADLINE  # reading older listings' pages
    + scouts.CHECK_TIMEOUT  # the reaper's model re-check batch
)


def run_command(store: Store, assignment_id: str) -> list[str]:
    """How a scheduler should spell "run this assignment".

    A fired task inherits nothing from the process that scheduled it -- not
    PATH, not the working directory, not which database was in use. So both
    are resolved here and written into the task itself: a bare `track` is not
    on a systemd or wake unit's PATH, and an assignment created in a
    non-default database would otherwise schedule a run that looks for itself
    in the default one and reports no such assignment.

    It lives in one function because the re-arm path rewrites the task string
    every run; the two spellings drifting apart means the first scheduled run
    works and every one after it does not.
    """
    return _track_cmd(store) + ["run", assignment_id]


def slot_run_command(store: Store, check_at: str) -> list[str]:
    """How a scheduler should spell "run everything due at HH:MM"."""
    return _track_cmd(store) + ["run", "--slot", check_at]


# Interpreters that make a script's behaviour depend on PATH again. `env` is
# on this list for the same reason as the shells: `#!/usr/bin/env python`
# looks python up at run time, so an absolute path to the script says nothing
# about whether the script can start.
_PATH_DEPENDENT_INTERPRETERS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "env"})


def _survives_a_bare_path(candidate: Path) -> bool:
    """Whether this file can still start with nothing useful on PATH.

    An absolute path to an executable is not the same as an executable that
    does not need PATH, which is what actually bit: `shutil.which("track")`
    found `~/.local/bin/track`, an absolute path to a two-line ownbox shim
    whose body is `exec ownbox "$@"`. `ownbox` is not on the PATH a wake task
    fires with, so the scheduled command exited 127 -- and, because the task
    also carried `--then poweroff`, would have powered the machine off having
    done no research at all.

    A `#!` line is read rather than the script executed: a probe that runs
    the candidate costs a subprocess on a path that also runs inside tests,
    and the shebang answers the question directly. A file with no shebang is
    a real binary and needs nothing.
    """
    try:
        with candidate.open("rb") as handle:
            first_line = handle.readline(256)
    except OSError:
        return False
    if not first_line.startswith(b"#!"):
        return True
    shebang = first_line[2:].decode("utf-8", "replace").split()
    if not shebang:
        return False
    interpreter = Path(shebang[0])
    if not interpreter.is_absolute():
        return False
    return interpreter.name not in _PATH_DEPENDENT_INTERPRETERS


def _binary_candidates() -> list[Path]:
    """Where a usable `track` might be, best first.

    The console script sitting next to the running interpreter comes first
    because it is the one actually executing this code, and because pip and
    venv write it with an absolute shebang by construction. `which` comes
    second: it answers "what would a login shell run", which is a different
    and weaker question -- it can find a stale install, or a wrapper.

    Ordering is a preference, not the safety. What makes the answer safe is
    that every candidate has to pass `_survives_a_bare_path`; the order only
    decides which of several working answers is chosen.
    """
    candidates = [Path(sys.executable).parent / "track"]
    found = shutil.which("track")
    if found:
        candidates.append(Path(found))
    candidates.append(Path(sys.argv[0]).resolve())
    return candidates


def track_binary(*, warn: Callable[[str], None] = lambda _m: None) -> str:
    """The `track` to write into a scheduled task.

    Resolved once, at schedule time, from the environment of whoever ran the
    command -- the fired task inherits nothing, so a name that only works
    inside a login shell is no use to it.
    """
    fallback: Path | None = None
    for candidate in _binary_candidates():
        if not candidate.exists():
            continue
        if _survives_a_bare_path(candidate):
            return str(candidate)
        if fallback is None:
            fallback = candidate
    if fallback is None:
        # Nothing on disk matched. Scheduling something that cannot work is
        # still better than not scheduling: the task's own failure is louder
        # than a schedule that silently never existed.
        return str(Path(sys.argv[0]).resolve())
    warn(
        f"track: warning: the only `track` found ({fallback}) needs PATH to start, "
        "and a scheduled task has none -- the run may fail with exit 127"
    )
    return str(fallback)


def _track_cmd(store: Store) -> list[str]:
    return [track_binary(), "--db", str(Path(store.db_path).resolve())]

# Re-run source discovery every N runs even when sources are already known.
# Without this the source list is frozen at whatever the very first scout
# thought, and the whole "who sells this cheap" question stops being asked
# the moment it has been answered once.
REDISCOVER_EVERY = 10


def _should_rediscover(assignment: Assignment, known: int) -> bool:
    if known == 0:
        return True
    return assignment.runs_count > 0 and assignment.runs_count % REDISCOVER_EVERY == 0


def ensure_sources(
    store: Store, assignment: Assignment, *, warn: Callable[[str], None] = lambda _m: None
) -> tuple[list[str], float]:
    """Known source names for an assignment, discovering more when it's due.

    Returns the names and what discovery cost (0.0 when it didn't run).
    """
    existing = [s.name for s in store.list_sources(assignment.id)]
    if not _should_rediscover(assignment, len(existing)):
        return existing, 0.0
    try:
        discovered, cost = scouts.discover_sources(assignment.text, market=assignment.market)
    except TrackError as exc:
        warn(f"source discovery failed: {exc}")
        return existing, 0.0
    names = list(existing)
    for item in discovered:
        name = item.get("source")
        if not name:
            continue
        name = str(name).strip()
        if not name:
            continue
        store.upsert_source(assignment.id, name, item.get("url"), item.get("notes"))
        if name not in names:
            names.append(name)
    return names, cost


def _rearm_wake(
    store: Store, assignment: Assignment, *, warn: Callable[[str], None]
) -> str | None:
    """Arm the next wakeup. Returns a message if it could not be armed.

    The caller reports that message rather than only logging it, because a
    failure here is silent and terminal: the assignment simply never runs
    again, and the stderr of a run nobody launched is read by nobody. It very
    nearly happened for real -- `wake add --id X` on an existing id raised an
    IntegrityError until wake e04e149, which would have killed every
    assignment on its second run with no signal but a line on a dead stream.
    """
    if assignment.backend != "wake" or assignment.status != "active":
        return None
    if assignment.check_at:
        # A slot assignment does not own its wakeup: the slot does, and it is
        # re-armed once after the last assignment in it has run. Re-arming
        # here would point the shared task at this assignment alone, which is
        # the failure the slot exists to prevent.
        return None
    try:
        result = scheduler.schedule(
            assignment.id,
            assignment.interval_seconds,
            run_command(store, assignment.id),
            wake_backend=assignment.wake_backend or "shell",
            target=assignment.wake_target,
            run_on=assignment.wake_on,
            wake_available=True,
            task_timeout=WORST_CASE_RUN_SECONDS,
        )
    except TrackError as exc:
        message = f"could not schedule the next check: {exc}"
        warn(message)
        return message
    store.set_schedule(
        assignment.id, result.job_id, result.backend, result.next_run_at, result.resume_job_id
    )
    return None


def _verify_fresh(
    findings: list[scouts.ScoutFinding], index_bases: set[str]
) -> dict[str, verify.Verdict]:
    """Page verdicts for this run's finds, keyed by URL.

    A URL already known to have served several listings in one run is a
    search page by observation, and is not fetched: the page would render
    whether or not the item the scout meant is still on it.
    """
    verdicts: dict[str, verify.Verdict] = {}
    to_fetch: list[str] = []
    for raw in findings:
        if not raw.url or raw.url in verdicts:
            continue
        if url_basis(raw.url) in index_bases:
            verdicts[raw.url] = verify.Verdict(
                raw.url, "not_listing", "this URL served several listings in one run"
            )
        else:
            to_fetch.append(raw.url)
    verdicts.update(verify.verify_many(to_fetch, deadline=FRESH_VERIFY_DEADLINE))
    return verdicts


def _with_page_price(
    raw: scouts.ScoutFinding, verdict: verify.Verdict | None
) -> scouts.ScoutFinding:
    """The page's own price over the scout's, when the page is live and says.

    A scout's price is often a snippet from a search result or a category
    card, days old; the item page is the fact.
    """
    if (
        verdict is None
        or verdict.state != "live"
        or verdict.price is None
        or not verdict.currency
    ):
        return raw
    return replace(raw, price=verdict.price, currency=verdict.currency.upper())


@dataclass(frozen=True, slots=True)
class RunOutcome:
    """What a single research pass did, in the terms an unattended caller needs.

    A scheduled run has nobody watching stderr, so the caller's exit code is
    the only signal that reaches anyone. It has to distinguish three things a
    log line would otherwise blur: the research worked and found something,
    the research honestly found nothing, and the report never got out at all.
    """

    findings: list[Finding]
    summary: str
    posted: bool
    usable: int  # new findings that survived the price ceiling
    scout_failures: int
    reaped: reaper.ReapOutcome = field(default_factory=reaper.ReapOutcome)


def run_assignment(
    store: Store,
    assignment: Assignment,
    *,
    warn: Callable[[str], None] = lambda _m: None,
    post: bool = True,
) -> RunOutcome:
    source_names, discovery_cost = ensure_sources(store, assignment, warn=warn)
    run_id = store.start_run(assignment.id)

    scout_failures = 0

    def scout_warn(message: str) -> None:
        nonlocal scout_failures
        if "failed" in message:
            scout_failures += 1
        warn(message)

    scouted = scouts.run_scouts(
        assignment.text,
        source_names[:DEFAULT_SOURCE_LIMIT],
        market=assignment.market,
        warn=scout_warn,
    )
    if scouted.blocked:
        warn(
            f"{scouted.blocked} listing(s) came back without a price -- "
            "the site would not serve one"
        )

    # A scout that answers with the search-results URL for every hit gives
    # ten listings one URL; keyed on it they become one listing and nine stop
    # existing. Bases seen serving several titles *in this run* are index
    # pages, and the registry is consulted as well so a base identified in an
    # earlier run keeps its classification when this run happens to return a
    # single result from it.
    fresh_index = index_url_bases((f.url, f.title) for f in scouted.findings)
    known_index = store.index_url_bases(assignment.id)
    if fresh_index - known_index:
        store.register_index_urls(assignment.id, fresh_index - known_index)
        warn(
            f"{len(fresh_index - known_index)} search/category URL(s) will be identified "
            "by listing title from now on"
        )
    index_bases = known_index | fresh_index

    keys = [dedup_key(raw.source, raw.title, raw.url, index_bases) for raw in scouted.findings]

    # Every find is checked against its own page before anything else
    # happens to it. A scout reads search results, and a search result is a
    # claim about the past: on the corpus this was measured on, 21% of what
    # scouts returned was a live item page that could be bought (verify.py).
    verdicts = _verify_fresh(scouted.findings, index_bases)
    checked = [_with_page_price(raw, verdicts.get(raw.url or "")) for raw in scouted.findings]
    dead = {
        key
        for key, raw in zip(keys, checked, strict=True)
        if (v := verdicts.get(raw.url or "")) is not None and v.state in verify.DEAD_STATES
    }

    # Both snapshots are taken before anything is scored and not extended
    # while the run proceeds, so two identical runs cannot disagree because
    # their scouts returned in a different order.
    #
    # The market deliberately includes this run's own haul as well as the
    # history. Five RTX 3060s priced 230 to 440 EUR arrived together in the
    # first run of a brand-new assignment: against history alone there was
    # nothing to compare them with and all five scored the no-history 0.50,
    # which is the failure this whole scoring change exists to fix.
    market = Market(
        [
            # Live listings only. A reference price is what you could pay
            # today, so a listing the reaper has already retired should not
            # go on setting the going rate for the ones still on offer.
            Comparable(f.dedup_key, f.title, f.price, f.currency)
            for f in store.live_listings(assignment.id)
            if f.price is not None
        ]
        + [
            # Not the finds whose own page says they cannot be bought: a
            # category page's snippet price or a sold-out shop listing is not
            # a going rate anyone can pay.
            Comparable(key, raw.title, raw.price, raw.currency)
            for key, raw in zip(keys, checked, strict=True)
            if raw.price is not None and key not in dead
        ]
    )
    # Kept for the fallback: a listing with no comparable still ranks, on the
    # weaker "cheaper than most of what we have seen" question, rather than
    # dropping out of the report entirely.
    history = store.price_history(assignment.id)

    stored: list[Finding] = []
    for key, raw in zip(keys, checked, strict=True):
        verdict = verdicts.get(raw.url or "")
        is_new = not store.has_seen(assignment.id, key)
        score: float | None = None
        reference = None
        basis: str | None = None
        if raw.price is not None:
            reference = market.reference(key, raw.title, raw.currency)
            if reference is not None:
                score = mispricing_score(raw.price, reference)
                basis = "mispricing"
            else:
                score = underpriced_score(raw.price, history.get(raw.currency, []))
                basis = "cheapness"
        stored.append(
            store.add_finding(
                assignment.id,
                run_id,
                raw.source,
                raw.title,
                raw.price,
                raw.currency,
                raw.url,
                key,
                score,
                is_new,
                reference_price=reference.price if reference else None,
                reference_n=reference.n if reference else None,
                score_basis=basis,
                peers=reference.peers if reference else (),
                rationale=raw.rationale,
                condition=raw.condition,
                listing_posted_at=raw.posted_at,
                listing_age_days=raw.age_days,
                product_year=raw.product_year,
                page_state=verdict.state if verdict else "unknown",
                page_note=verdict.note if verdict else "no URL to check",
            )
        )
        if verdict is not None:
            reaper.apply_verdict(store, assignment.id, stored[-1], verdict.state, verdict.note)
        else:
            store.record_check(
                assignment.id, key, conclusive=False, note="no URL to check",
                page_state="unknown",
            )
        store.upsert_source(assignment.id, raw.source, raw.url)

    # After the run's own findings are in, not before: a listing this run saw
    # is alive by definition and re-fetching it to confirm that is the most
    # expensive way to learn nothing.
    reaped = reaper.reap(
        store, assignment.id, market, seen_keys=set(keys), warn=warn
    )
    if reaped.retired:
        warn(f"retired {reaped.retired} listing(s) that are gone or superseded")

    cost = discovery_cost + scouted.cost_usd + reaped.cost_usd
    store.finish_run(run_id, len(source_names), len(stored), cost)
    store.mark_ran(assignment.id)

    # Re-arm before the summary is built, not after posting it: a run that
    # cannot schedule its successor is the last one that will ever happen,
    # and that belongs in the message rather than in a log nobody opens.
    # Re-read first -- mark_ran bumped runs_count and the row we were handed
    # is frozen.
    refreshed = store.get_assignment(assignment.id) or assignment
    schedule_error = _rearm_wake(store, refreshed, warn=warn)

    stats: list[SourceStat] = source_stats(store.verified_listings(assignment.id))
    summary = build_summary(
        assignment,
        stored,
        len(source_names),
        stats=stats,
        cost_usd=cost,
        schedule_error=schedule_error,
        scout_failures=scout_failures,
        reaped=reaped,
    )
    posted = False
    if post:
        try:
            post_summary(summary, agent=assignment.notify_agent)
            posted = True
        except TrackError as exc:
            warn(f"could not post summary: {exc}")

    usable = [
        f
        for f in stored
        if f.is_new
        and f.page_state == "live"
        and not (
            assignment.max_price is not None
            and f.price is not None
            and f.price > assignment.max_price
        )
    ]
    return RunOutcome(
        findings=stored,
        summary=summary,
        posted=posted,
        usable=len(usable),
        scout_failures=scout_failures,
        reaped=reaped,
    )
