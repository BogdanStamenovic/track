"""Retires listings that are gone, sold, or made redundant by a better find.

Runs after every research cycle. Two rules govern it and neither is
negotiable:

**Retirement is a marking, never a deletion.** A retired listing keeps every
sighting row it ever had, so "what did that cost in July" stays answerable
after the advert is gone, and a listing that turns up alive again is simply
un-retired.

**A failed fetch is not proof a listing is dead.** Timeouts, rate limits and
anti-bot walls are the normal weather of scraping third-party marketplaces,
and treating one as a death certificate would quietly empty the database of
exactly the sources that block hardest. So a listing is retired on a positive
removal signal -- the page itself saying sold, expired or 404 -- or on
`FAILURES_BEFORE_RETIRING` separate inconclusive checks, and the row records
which of the two it was. A site-level block is recorded and counts toward
neither: a 403 is evidence about the site and none whatsoever about the
listing behind it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from . import scouts, verify
from .errors import ScoutError
from .models import Finding
from .scoring import Market, tokenize
from .store import Store

# How many listings one run re-checks, and how long that scout may take.
#
# Both are measured rather than picked. A batch of six real listing URLs took
# **20s and $0.216** and came back with all six correctly resolved off the
# pages themselves ("Odmah dostupno", "posted 9 days ago, no sold marking").
# That is $0.036 a URL, so twelve would cost about $0.43 against a
# SCOUT_MAX_BUDGET_USD ceiling of $0.50 -- and twelve is exactly what timed
# out at 120s on the first live run, retiring nothing, correctly, and wasting
# the scout.
#
# So six, which leaves 72% headroom on the clock and runs at half the budget
# ceiling. The scout's own wall-clock allowance is CHECK_TIMEOUT in scouts.py,
# set well above the measurement so one slow site cannot cost the batch.
# The cost of a run stays flat as the back catalogue grows; what grows is how
# long a full sweep takes. At six a run and a 6h interval, a 137-listing
# assignment is swept in under four days -- and listings the run itself saw
# are alive without being checked at all, so in practice it is faster.
MAX_CHECKS_PER_RUN = 6

# Listings re-checked per run by reading their pages directly (verify.py).
# That costs no model usage, so the limit is wall clock: eight fetches in
# parallel against a 20s timeout each, under REAP_VERIFY_DEADLINE. Thirty
# sweeps a 500-listing back catalogue in under three weeks of daily runs
# where six took three months. Only what the page check cannot settle goes
# on to the model scout above, still capped at MAX_CHECKS_PER_RUN.
MAX_PAGE_CHECKS_PER_RUN = 30
REAP_VERIFY_DEADLINE = 45

# Inconclusive checks before a listing is retired as gone. Three, because a
# single unreachable fetch is routine and two consecutive ones are still
# plausibly one bad afternoon; a listing has to be unreachable across three
# separate runs, having also failed to turn up in any of their scouting.
FAILURES_BEFORE_RETIRING = 3

# Superseding is held to a much higher bar than price comparison, and the two
# use different similarity measures on purpose.
#
# The reference price wants recall, so it uses the overlap coefficient --
# shared weight over the *shorter* title. That measure ignores whatever the
# longer title says beyond the overlap, which is fine for a median and fatal
# for a claim that one listing replaces another: a listing called simply
# "Thinkpad" overlaps perfectly into every ThinkPad on the site and would
# "supersede" a P52 workstation. So supersession uses the symmetric measure
# instead, which charges for the unshared half.
#
# Measured on 162 live listings, retiring on "a cheaper comparable exists":
#
#   rule                                       retired    example replacement
#   overlap >= 0.45, 15% cheaper                   48%    ProBook 650 G2 for a 450 G7
#   overlap >= 0.90, 20% cheaper                   18%    "Thinkpad" for a P52 workstation
#   symmetric >= 0.75, 10% cheaper                  0%    --
#
# The broad rules retire half the market on replacements a person would
# reject at a glance. The strict rule almost never fires, and that is the
# honest finding rather than a failure to tune: what high title similarity
# actually turns up in this data is duplicates at the *same* price, which is
# bookkeeping, not a better deal.
SUPERSEDE_SIMILARITY = 0.75
SUPERSEDE_MARGIN = 0.10

# A "comparable" priced under a quarter of the listing it would replace is a
# data error, not a bargain -- an RTX 3090 was posted at 1 EUR, and without
# this it would retire every real 3090 on the board.
SUPERSEDE_FLOOR = 0.25


@dataclass(frozen=True, slots=True)
class ReapOutcome:
    """What the reaper did, in the terms the run summary needs."""

    checked: int = 0
    retired_gone: list[str] = field(default_factory=list)
    retired_superseded: list[str] = field(default_factory=list)
    retired_unavailable: list[str] = field(default_factory=list)  # out of stock, sold, order-only
    retired_not_listing: list[str] = field(default_factory=list)  # category/search pages
    blocked: int = 0  # checks a site refused; evidence about the site, not the listing
    inconclusive: int = 0  # checks that established nothing and did not count as a block
    cost_usd: float = 0.0

    @property
    def retired(self) -> int:
        return (
            len(self.retired_gone)
            + len(self.retired_superseded)
            + len(self.retired_unavailable)
            + len(self.retired_not_listing)
        )


def _symmetric_similarity(market: Market, a: str, b: str) -> float:
    """Shared distinctive weight over the *union* of the two titles.

    The measure `Market` uses for pricing divides by the shorter title, which
    is what lets a three-word title match a specification-laden one. Here that
    is exactly the wrong behaviour, so this charges for both halves.
    """
    tokens_a, tokens_b = frozenset(tokenize(a)), frozenset(tokenize(b))
    union = market.weight_of(tokens_a | tokens_b)
    return market.weight_of(tokens_a & tokens_b) / union if union else 0.0


def find_superseded(
    market: Market, live: list[Finding]
) -> list[tuple[Finding, Finding]]:
    """Pairs of (listing to retire, the near-identical listing that beat it).

    Only near-identical listings, and only a materially better price. Anything
    looser retires listings a person would still want to see -- an EliteBook
    855 G8 in Grade A is not superseded by the same model in Grade C being
    7% cheaper, and the titles say so.
    """
    by_key = {f.dedup_key: f for f in live}
    pairs: list[tuple[Finding, Finding]] = []
    for finding in live:
        if finding.price is None:
            continue
        reference = market.reference(finding.dedup_key, finding.title, finding.currency)
        if reference is None:
            continue
        better = [
            peer
            for key, _ in reference.peers
            if (peer := by_key.get(key)) is not None
            and peer.price is not None
            and peer.price <= finding.price * (1 - SUPERSEDE_MARGIN)
            and peer.price >= finding.price * SUPERSEDE_FLOOR
            and _symmetric_similarity(market, finding.title, peer.title)
            >= SUPERSEDE_SIMILARITY
        ]
        if better:
            pairs.append((finding, min(better, key=lambda f: f.price or 0.0)))
    return pairs


def apply_verdict(
    store: Store, assignment_id: str, finding: Finding, state: str, note: str | None
) -> str:
    """Record what a listing's page said, retiring it when it is dead.

    Returns how it landed: "live", one of verify.DEAD_STATES when it was
    retired for that reason, "gone" when repeated inconclusive checks retired
    it, "blocked", or "inconclusive". Shared by the run's own findings and the
    reaper's re-checks, so a verdict means the same thing whoever asked.
    """
    if state == "live":
        store.record_check(
            assignment_id, finding.dedup_key, conclusive=True, note=note, page_state="live"
        )
        return "live"
    if state in verify.DEAD_STATES:
        store.retire(
            assignment_id,
            finding.dedup_key,
            reason=state,
            note=note or "the listing page says it is no longer on offer",
        )
        return state
    if state == "blocked":
        store.record_block(
            assignment_id,
            finding.dedup_key,
            f"could not check: {note or 'the site refused the request'}",
        )
        return "blocked"
    failures = store.record_check(
        assignment_id, finding.dedup_key, conclusive=False, note=note, page_state="unknown"
    )
    if failures >= FAILURES_BEFORE_RETIRING:
        store.retire(
            assignment_id,
            finding.dedup_key,
            reason="gone",
            note=f"unreachable on {failures} separate checks, never confirmed sold",
        )
        return "gone"
    return "inconclusive"


def reap(
    store: Store,
    assignment_id: str,
    market: Market,
    *,
    seen_keys: set[str],
    check: Callable[[list[str]], tuple[list[scouts.ListingCheck], float]] | None = None,
    page_check: Callable[[list[str]], dict[str, verify.Verdict]] | None = None,
    warn: Callable[[str], None] = lambda _m: None,
) -> ReapOutcome:
    """Re-check what this run did not see, and retire what has gone or been beaten.

    Pages are read directly first (`page_check`, free). Only listings whose
    page did not settle the question go on to the model scout (`check`),
    which costs usage and is capped accordingly.

    Both resolve at call time rather than as default argument values, so
    that replacing `scouts.check_listings` actually replaces it. Binding it in
    the signature gave the test suite a real `claude -p` per engine test while
    appearing to be stubbed.
    """
    check = check or scouts.check_listings
    page_check = page_check or (
        lambda urls: verify.verify_many(urls, deadline=REAP_VERIFY_DEADLINE)
    )
    due = store.listings_due_for_check(
        assignment_id, exclude=seen_keys, limit=MAX_PAGE_CHECKS_PER_RUN
    )
    # One listing per URL. The store already refuses to hand over listings
    # that only have a search-page URL, so anything left sharing one would be
    # a listing whose check result belongs to something else.
    by_url: dict[str, Finding] = {}
    for finding in due:
        if finding.url and finding.url not in by_url:
            by_url[finding.url] = finding

    outcome: dict[str, list[str]] = {
        "gone": [], "unavailable": [], "not_listing": [],
    }
    blocked = 0
    inconclusive = 0
    cost = 0.0
    if by_url:
        verdicts = page_check(list(by_url))
        settled: dict[str, tuple[str, str | None]] = {}  # url -> (state, note)
        undecided: list[str] = []
        for url in by_url:
            v = verdicts.get(url)
            if v is None or v.state == "unknown":
                undecided.append(url)
            else:
                settled[url] = (v.state, v.note)
        # The model scout is the fallback for pages that loaded but did not
        # say. Never for a block: a 403 to us is a real stop, and asking a
        # different fetcher to get past it is the thing BLOCK_POLICY forbids.
        asked = undecided[:MAX_CHECKS_PER_RUN]
        if asked:
            try:
                results, cost = check(asked)
            except ScoutError as exc:
                # The whole batch failing says nothing about any listing in it.
                warn(f"listing re-check failed: {exc}")
                results = []
            for result in results:
                if result.url in asked and result.state in verify.STATES:
                    settled[result.url] = (result.state, result.note)
        # A URL nothing came back for is unknown, never gone. Silence is the
        # commonest way a batch check goes wrong -- a scout that ran out of
        # budget halfway, or answered about four of twelve -- and it must not
        # read as evidence that eight listings sold. Filled in here rather
        # than in the scout so the guarantee holds whoever does the checking.
        for url in by_url:
            if url not in settled:
                fallback = verdicts[url].note if url in verdicts else None
                settled[url] = ("unknown", fallback or "no answer came back for this URL")
        for url, (state, note) in settled.items():
            finding = by_url[url]
            landed = apply_verdict(store, assignment_id, finding, state, note)
            if landed in outcome:
                outcome[landed].append(finding.title)
            elif landed == "blocked":
                blocked += 1
            elif landed == "inconclusive":
                inconclusive += 1

    superseded: list[str] = []
    for loser, winner in find_superseded(market, store.live_listings(assignment_id)):
        store.retire(
            assignment_id,
            loser.dedup_key,
            reason="superseded",
            note=f"same listing found at {winner.price:,.2f} {winner.currency or ''}".strip(),
            superseded_by=winner.dedup_key,
        )
        superseded.append(loser.title)

    return ReapOutcome(
        checked=len(by_url),
        retired_gone=outcome["gone"],
        retired_superseded=superseded,
        retired_unavailable=outcome["unavailable"],
        retired_not_listing=outcome["not_listing"],
        blocked=blocked,
        inconclusive=inconclusive,
        cost_usd=cost,
    )
