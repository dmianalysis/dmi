#!/usr/bin/env python3
"""Run the repository's own tests against published states it has not reached.

    python -m scripts.verify_forward_compatibility

Three consecutive repairs were needed because tests had quietly become
dependent on the published state of one particular month:

====  ===========================================================
#44   frozen schema fixtures, after the manifests advanced past
      3.0.0 and backward-compatibility assertions became
      tautologies
#46   calendar-gap presentation, after October 2026 became an
      approved unavailable period
#47   the January 2026 restoration, which broke ten tests pinned
      to the published observation count — and whose own new
      tests then broke under a simulated December release, a
      simulated second registry entry, and a simulated reviewed
      entry for the month that happened to come next
====  ===========================================================

Each was found by advancing the published state and watching the suite.
Each could have been found before merge the same way. This runner does
that on every pull request: it copies the checkout, publishes synthetic
future releases into the copy, and runs **the repository's own tests**
against the result. Running only a validator, or only assertions written
alongside the simulation, would prove nothing about the tests that
actually break.

What it is not
--------------
It is not a publication path. It computes no DMI, reads no official
source data, needs no credential and reaches no network. It writes only
inside a temporary directory that carries
``scripts.synthetic_release.MARKER_NAME``; the guard in
``require_synthetic`` is what makes that a fact rather than an intention.
Every scenario is checked before and after against a hash of the
checkout, including when it fails.

Scenarios
---------
``--list`` prints them. B is the current published state; A and G cover
reviewed unavailability pending and published across; C, D, E and H
advance the calendar; F grows the registry; I exercises the supported
schema versions against frozen fixtures.

Coverage
--------
Each scenario runs the **whole** suite inside its tree. A curated list of
"tests that depend on the published state" would drift the moment
somebody wrote a new one, so there is no such list:
``tests/test_forward_compatibility.py::TestForwardCoverageIsComplete``
holds this module to running everything, and requires any exclusion to be
declared here with a reason. ``SUITE_EXCLUSIONS`` is empty, and the aim
is to keep it so. Where a test genuinely needs real historical raw
inputs — ``tests/test_published_values_reproduce.py`` recomputes only
releases whose staging inputs are committed — it narrows itself against
the data in front of it and needs no exclusion.

Each scenario also names ``required_tests``: node ids that must come back
**passed**. A scenario cannot be satisfied by a suite that collected
nothing, and no scenario's evidence can be a skip.

Negative controls
-----------------
``--negative-controls`` (included in a full run) proves the framework
detects what it claims to. Each control mutates an isolated tree — or
injects a deliberately brittle test into it — and the run fails unless
that scenario then fails for the stated reason.

See ``docs/engineering/FORWARD_COMPATIBILITY.md``.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
import xml.etree.ElementTree as ElementTree
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from scripts import synthetic_release as sr
from scripts.reconcile_timeseries import reconcile_repository
from scripts.synthetic_release import (
    NotASyntheticTree,
    approve_unavailable,
    latest_release_id,
    materialise,
    next_period,
    observation_count,
    period_label,
    publish_release,
    published_ids,
    rebuild_deploy,
    require_synthetic,
    reviewed_ids,
    tree_fingerprint,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

#: pytest's exit statuses. Only 0 and 1 are verdicts about the code
#: under test; 2 (interrupted), 3 (internal error), 4 (usage error) and
#: 5 (nothing collected) mean the run itself did not happen properly and
#: must never be read as either a pass or a caught failure.
PYTEST_ALL_PASSED = 0
PYTEST_TESTS_FAILED = 1
PYTEST_EXIT_MEANING = {
    0: "all tests passed", 1: "tests failed", 2: "interrupted",
    3: "internal error", 4: "usage error", 5: "no tests collected",
}

#: Set in every child process this runner starts. A second invocation
#: inside one of its own trees would fork for ever; it refuses instead.
RECURSION_GUARD_VARIABLE = "DMI_FORWARD_COMPATIBILITY"

#: The name of the mandatory step in .github/workflows/pr_ci.yml. The
#: workflow test matches on it, so the two cannot drift apart.
CI_STEP_NAME = "Forward compatibility — simulated future releases"

#: What the whole suite is selected as, inside every scenario tree.
SUITE_SELECTION = ("tests",)

#: Test modules deliberately NOT run inside a synthetic tree, each with
#: the reason. Empty, and meant to stay empty: an exclusion is a hole in
#: the control. ``TestForwardCoverageIsComplete`` requires a substantive
#: reason for any entry added here.
SUITE_EXCLUSIONS: dict[str, str] = {}

#: Substrings that mark a test module as reading published state that
#: moves. Used by the coverage test to work out what must be covered.
MUTABLE_STATE_MARKERS = (
    "data/outputs/releases.json",
    "data/outputs/latest.json",
    "published/dmi_timeseries.json",
    "web/health.json",
    "unavailable_periods.json",
    "dmi_release_",
    "data/outputs",
    "deploy/",
)

QUINTILES = ("Q1", "Q2", "Q3", "Q4", "Q5")

# Every scenario that walks the calendar derives its own bound from the
# tree — the months it could need, plus the reviewed entries that might
# be in the way. A single MAX_STEPS lived here and was too small for a
# pending run that has to cross a year from February, and far too large
# for anything else; a bound that does not come from the state it bounds
# is one more thing to be wrong about the state.


# -- results -----------------------------------------------------------


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class SuiteResult:
    collected: int = 0
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    duration: float = 0.0
    failures: list[str] = field(default_factory=list)
    outcomes: dict[str, str] = field(default_factory=dict)
    #: How many times each node id appeared in the report. `outcomes` is
    #: a dict, so two runs of the same test collapse into one entry
    #: there; multiplicity has to be kept separately or a report that
    #: ran a test twice looks exactly like one that ran it once.
    occurrences: dict[str, int] = field(default_factory=dict)
    #: How many of those appearances were skips, counted as the report
    #: is parsed rather than inferred from the outcome kept for the id.
    #: A node id that ran twice, once skipped and once passed, keeps
    #: "passed" — so inferring would report no skip at all, and a skip
    #: that moved from one such id to another would be invisible.
    skip_occurrences: dict[str, int] = field(default_factory=dict)
    #: pytest's exit status. ``None`` means the process never ran.
    returncode: Optional[int] = None

    @property
    def ok(self) -> bool:
        """A pass means pytest said so, not merely that the XML looked fine.

        The report records the tests pytest got to, so reading it alone
        cannot distinguish "everything passed" from "pytest died after
        writing what it had". An internal error (exit 3) or an
        interruption (exit 2) can leave a report whose every testcase
        element is green, and the earlier version of this property
        returned True for exactly that. The exit status is the
        authority; the report says which tests the verdict covered.
        """
        return (self.returncode == PYTEST_ALL_PASSED
                and self.failed == 0 and self.errors == 0
                and self.collected > 0)

    @property
    def status_text(self) -> str:
        if self.returncode is None:
            return "pytest never ran"
        return (f"exit {self.returncode} "
                f"({PYTEST_EXIT_MEANING.get(self.returncode, 'unknown')})")


@dataclass
class ScenarioResult:
    key: str
    title: str
    built: dict = field(default_factory=dict)
    checks: list[Check] = field(default_factory=list)
    suite: SuiteResult = field(default_factory=SuiteResult)
    duration: float = 0.0
    error: Optional[str] = None
    #: True for a negative control, where a failing suite is the point.
    #: Its checks then carry the judgement: the mutation must be
    #: reported, the report must name it, and nothing may have been
    #: skipped in place of failing.
    expects_failure: bool = False

    @property
    def ok(self) -> bool:
        if self.error is not None or not all(c.ok for c in self.checks):
            return False
        return True if self.expects_failure else self.suite.ok

    @property
    def status_label(self) -> str:
        """How the run reports this. CAUGHT only when the checks held."""
        if not self.ok:
            return "FAIL"
        return "CAUGHT" if self.expects_failure else "PASS"


# -- running the repository's own tests inside a tree -------------------


def run_suite(root: Path, selection: tuple[str, ...] = SUITE_SELECTION,
              *, python: Optional[str] = None) -> SuiteResult:
    """Run pytest inside a synthetic tree and read its JUnit report.

    The report, not the console text: an outcome per test is what the
    required-test check needs, and parsing prose would be one more thing
    to get wrong. The exit status decides pass or fail; the report says
    which tests that verdict covered.

    The report goes to a fresh directory outside the tree, created for
    this invocation and removed afterwards. A fixed path inside the tree
    could be read back from an earlier invocation if pytest died before
    rewriting it, reporting that run's outcomes as this one's.
    """
    import shutil
    import subprocess
    import tempfile

    root = require_synthetic(root)
    report_dir = Path(tempfile.mkdtemp(prefix="dmi-fc-junit-"))
    report = report_dir / "report.xml"
    environment = sr._child_env(root)
    environment[RECURSION_GUARD_VARIABLE] = "1"
    started = time.perf_counter()
    try:
        process = subprocess.run(
            [python or sys.executable, "-m", "pytest", "-q", "-rs",
             "-p", "no:cacheprovider", f"--junitxml={report}", *selection],
            cwd=root, capture_output=True, text=True, env=environment,
        )
        result = SuiteResult(duration=time.perf_counter() - started,
                             returncode=process.returncode)
        if not report.is_file():
            result.failures.append(
                f"pytest produced no report ({result.status_text}):\n"
                + (process.stdout or "")[-4000:] + "\n"
                + (process.stderr or "")[-4000:])
            return result
        return read_report(ElementTree.parse(report).getroot(), result,
                           process.stdout, process.stderr)
    finally:
        shutil.rmtree(report_dir, ignore_errors=True)


def read_report(tree, result: SuiteResult, stdout: str = "",
                stderr: str = "") -> SuiteResult:
    """Fold a parsed JUnit report into `result`, then cross-check it.

    Separate from `run_suite` so the disagreement rules below can be
    tested without starting a process.
    """
    for case in tree.iter("testcase"):
        node = f"{case.get('classname')}::{case.get('name')}"
        outcome = "passed"
        for child in case:
            if child.tag in ("failure", "error"):
                outcome = child.tag
                result.failures.append(
                    f"{node}\n{(child.get('message') or '')}\n"
                    f"{(child.text or '')}"[:2000])
            elif child.tag == "skipped":
                outcome = "skipped"
        result.outcomes[node] = outcome
        result.occurrences[node] = result.occurrences.get(node, 0) + 1
        if outcome == "skipped":
            result.skip_occurrences[node] = (
                result.skip_occurrences.get(node, 0) + 1)
        result.collected += 1
        if outcome == "passed":
            result.passed += 1
        elif outcome == "failure":
            result.failed += 1
        elif outcome == "error":
            result.errors += 1
        else:
            result.skipped += 1
    if result.collected == 0:
        result.failures.append(
            f"pytest collected nothing ({result.status_text})")
    if result.returncode not in (PYTEST_ALL_PASSED, PYTEST_TESTS_FAILED):
        result.failures.append(
            f"pytest did not run to completion: {result.status_text}\n"
            + (stdout or "")[-2000:] + "\n" + (stderr or "")[-2000:])
    elif result.returncode == PYTEST_TESTS_FAILED and not result.failures:
        result.failures.append(
            f"pytest reported failures ({result.status_text}) but the report "
            f"records none; the run and the report disagree")
    elif result.returncode == PYTEST_ALL_PASSED and result.failures:
        result.failures.append(
            f"pytest reported success ({result.status_text}) but the report "
            f"records failures; the run and the report disagree")
    return result


def parse_node_id(node_id: str) -> tuple[str, bool]:
    """A ``tests/...py::Class::test`` id as (JUnit scope, is a whole scope).

    pytest's JUnit report keys a case by ``classname`` (the dotted module
    and class) and ``name``. An exact id becomes ``module.Class::test``; an
    id ending in ``*`` becomes the dotted scope every case under it shares.
    """
    path, _, selector = node_id.partition("::")
    module = path.replace("/", ".").removesuffix(".py")
    parts = [p for p in selector.split("::") if p]
    if parts and parts[-1] == "*":
        return ".".join([module, *parts[:-1]]), True
    if parts:
        return f"{'.'.join([module, *parts[:-1]])}::{parts[-1]}", False
    return module, True


def required_test_checks(result: SuiteResult,
                         required: tuple[str, ...]) -> list[Check]:
    """Each required test must have run, and have passed.

    This is what stops a scenario passing because its evidence was never
    collected, or was skipped for want of Node or a fixture. A skip is
    not a pass here; neither is an empty collection.
    """
    checks = []
    for node_id in required:
        scope, whole = parse_node_id(node_id)
        if whole:
            matching = {node: outcome for node, outcome in result.outcomes.items()
                        if node.split("::")[0] == scope
                        or node.split("::")[0].startswith(scope + ".")}
            ok = bool(matching) and all(o == "passed" for o in matching.values())
            detail = (f"{len(matching)} case(s), "
                      f"{sorted(set(matching.values()))}" if matching
                      else "none collected")
        else:
            outcome = result.outcomes.get(scope)
            ok = outcome == "passed"
            detail = outcome or "not collected"
        checks.append(Check(f"required: {node_id}", ok, detail))
    return checks


# -- scenario construction ---------------------------------------------


Recorder = Callable[[str, bool, str], None]


@dataclass(frozen=True)
class Scenario:
    key: str
    title: str
    rationale: str
    build: Callable[[Path, Recorder], dict]
    required_tests: tuple[str, ...]


def _snapshot(root: Path) -> dict:
    reviewed = sorted(reviewed_ids(root))
    return {
        "latest_release_id": latest_release_id(root),
        "observations": observation_count(root),
        "reviewed": reviewed,
        "reviewed_count": len(reviewed),
        "published": published_ids(root),
        "pending_run": pending_run(root),
    }


def pending_run(root: Path) -> list:
    """The consecutive reviewed months immediately after the latest release.

    Derived by calendar arithmetic from the tree, so it includes months
    a scenario found as well as months it added. A scenario that assumed
    the run held only its own additions is what made G wrong on a base
    with a pre-existing pending month.
    """
    from scripts.unavailable_periods import month_index, release_id_for

    reviewed = reviewed_ids(root)
    index = month_index(latest_release_id(root)) + 1
    run = []
    while release_id_for(index) in reviewed:
        run.append(release_id_for(index))
        index += 1
    return run


def calendar_months_between(first: str, second: str) -> list:
    """Every month strictly between two periods, in order.

    Plain date arithmetic, deliberately not reusing
    ``unavailable_periods.intervening_months``: where a scenario checks
    the production helper's answer, the expectation it is checked
    against must come from somewhere else.
    """
    from datetime import date

    def parse(period: str) -> date:
        year, month = period.split("-")
        return date(int(year), int(month), 1)

    start, stop = parse(first), parse(second)
    months = []
    year, month = start.year, start.month
    while True:
        month += 1
        if month == 13:
            year, month = year + 1, 1
        if date(year, month, 1) >= stop:
            return months
        months.append(f"{year:04d}-{month:02d}")


def _record_marker(root: Path, **fields) -> None:
    """Extend the tree's marker with what this scenario did to it."""
    path = require_synthetic(root) / sr.MARKER_NAME
    document = json.loads(path.read_text())
    document.update(fields)
    path.write_text(json.dumps(document, indent=2) + "\n")


def _reconciles(root: Path, note: Recorder, label: str) -> None:
    problems = reconcile_repository(root)
    note(f"{label}: reconciles", not problems, "; ".join(problems[:3]))


def _finish(root: Path, note: Recorder, base: dict, *, approved: list,
            published: list, pending_run: Optional[list] = None) -> dict:
    """Rebuild deploy/, reconcile, and record what the scenario did."""
    rebuild_deploy(root)
    _reconciles(root, note, "after")
    built = {"baseline": base, "approved": approved, "published": published,
             "pending_run": pending_run if pending_run is not None else [],
             "latest_release_id": latest_release_id(root),
             "observations": observation_count(root),
             "reviewed": sorted(reviewed_ids(root))}
    _record_marker(root, **built)
    note("every approved month publishes nothing",
         all(month not in published_ids(root) for month in approved),
         ", ".join(approved) or "none approved")
    note("every published month carries five observations",
         _five_each(root, published), ", ".join(published) or "none published")
    return built


def _five_each(root: Path, periods: list) -> bool:
    series = sr.load(Path(root) / sr.TIMESERIES)["observations"]
    for period in periods:
        groups = sorted(o["group_id"] for o in series if o["period"] == period)
        if groups != sorted(QUINTILES):
            return False
    return True


def eligible_december(root: Path, *, after: Optional[str] = None) -> str:
    """The first December after `after` that is not reviewed unavailable.

    Derived, not walked to. A bound expressed in months is wrong the
    moment a December is reviewed, because stepping over one costs an
    entire additional year: with December 2027 reviewed, the next
    publishable December is a further twelve months out, and a bound of
    eighteen stalls in the September before it. So the target is
    computed from the calendar and the registry, and `publish_to` is
    told where to stop.
    """
    from scripts.unavailable_periods import month_index, release_id_for

    reviewed = reviewed_ids(root)
    index = month_index(after or latest_release_id(root)) + 1
    # One year per reviewed entry is the worst case — every one of them
    # a December — plus a year to land in.
    for _ in range(12 * (len(reviewed) + 2)):
        candidate = release_id_for(index)
        if candidate.endswith("-12") and candidate not in reviewed:
            return candidate
        index += 1
    raise RuntimeError(                      # pragma: no cover - bound
        f"no publishable December after {after or latest_release_id(root)}")


def eligible_year_boundary(root: Path) -> tuple[str, str]:
    """The first December-and-January pair where both are publishable.

    The same correction as `eligible_december`, for the rollover: a
    reviewed December *or* a reviewed January pushes the pair a whole
    year out, so the pair is derived rather than reached by publishing
    blindly for three years and hoping.
    """
    from scripts.unavailable_periods import month_index, release_id_for

    reviewed = reviewed_ids(root)
    index = month_index(latest_release_id(root)) + 1
    for _ in range(12 * (len(reviewed) + 3)):
        december = release_id_for(index)
        january = release_id_for(index + 1)
        if (december.endswith("-12") and december not in reviewed
                and january not in reviewed):
            return december, january
        index += 1
    raise RuntimeError(                      # pragma: no cover - bound
        "no publishable December-January pair")


def publish_to(root: Path, target: str) -> list[str]:
    """Publish eligible months until `target` is the latest release.

    The bound is the distance to the target, so it cannot be wrong about
    how many reviewed months lie in the way: those are stepped over by
    `next_eligible_period`, which only ever makes the walk shorter.
    """
    published = []
    bound = len(calendar_months_between(latest_release_id(root), target)) + 2
    for _ in range(bound):
        published.append(publish_release(root))
        if published[-1] == target:
            return published
        if published[-1] > target:
            raise RuntimeError(                  # pragma: no cover - guard
                f"published {published[-1]}, past the target {target}")
    raise RuntimeError(                          # pragma: no cover - bound
        f"{target} not reached within {bound} releases")


def _extend_pending_run(root: Path, note: Recorder, *,
                        minimum: int = 2) -> tuple[list[str], list[str]]:
    """Grow the pending run until it is long enough and turns the year.

    Returns ``(whole run, months this added)``. The run is the
    consecutive reviewed months immediately after the latest release,
    pre-existing ones included; this approves further consecutive months
    until it holds at least `minimum` of them **and** spans a calendar
    year boundary, so the rollover is a property of the run itself
    rather than of where the base happened to sit.

    The earlier version stopped as soon as the next eligible period was
    in a later year than the latest release, which on a base whose
    latest release is a December — or whose next month is already
    reviewed — was true before it approved anything. It then reported a
    rollover it had not caused and a run of zero months, and the check
    that was meant to catch that compared ``len(approved) >= 1``.

    Bound: at worst the run starts in February and must reach the
    following January, so twelve months, plus whatever is already
    reviewed beyond the run.
    """
    added: list[str] = []
    limit = 12 + len(reviewed_ids(root)) + 2
    for _ in range(limit):
        run = pending_run(root)
        if len(run) >= minimum and int(run[-1][:4]) > int(run[0][:4]):
            break
        added.append(approve_unavailable(root, next_period(root))["release_id"])
    else:                                   # pragma: no cover - bound
        raise RuntimeError(
            f"the pending run did not reach {minimum} months and a year "
            f"boundary within {limit} steps")
    run = pending_run(root)
    note(f"the pending run holds at least {minimum} consecutive "
         f"reviewed months", len(run) >= minimum,
         f"{len(run)}: {', '.join(run)}")
    note("the pending run crosses a calendar year boundary",
         int(run[-1][:4]) > int(run[0][:4]),
         f"{run[0]} .. {run[-1]}")
    note("the run begins in the month after the latest release",
         bool(run) and calendar_months_between(
             latest_release_id(root), run[0]) == [],
         f"latest {latest_release_id(root)}, run starts {run[0] if run else '-'}")
    note("no month was approved twice",
         len(set(run)) == len(run) and len(set(added)) == len(added),
         f"added {', '.join(added) or 'none'}")
    return run, added


def _check_eligibility_agrees(root: Path, note: Recorder) -> str:
    """Derive the first eligible period independently, then cross-check it.

    Three answers must agree: plain calendar arithmetic over the
    registry's membership, the production helper
    ``unavailable_periods.next_eligible_period``, and the publication
    gate ``gap_problems`` — which must accept that month and reject
    every reviewed month before it.
    """
    from scripts.unavailable_periods import gap_problems

    latest = latest_release_id(root)
    reviewed = reviewed_ids(root)
    registry = sr.registry_path(root)
    published = set(published_ids(root))

    independent = None
    for candidate in calendar_months_between(
            latest, f"{int(latest[:4]) + 4:04d}-01"):
        if candidate not in reviewed:
            independent = candidate
            break
    if independent is None:                  # pragma: no cover - defensive
        raise RuntimeError(f"no eligible month within four years of {latest}")

    helper = next_period(root)
    note("calendar arithmetic and the production helper agree on the "
         "first eligible period", independent == helper,
         f"derived {independent}, helper {helper}")

    note("the publication gate accepts it",
         not gap_problems(independent, published, registry),
         f"{independent}: "
         + (gap_problems(independent, published, registry) or ["no problems"])[0][:80])
    for month in pending_run(root):
        note(f"the publication gate refuses the reviewed month {month}",
             bool(gap_problems(month, published, registry)),
             (gap_problems(month, published, registry) or ["accepted!"])[0][:70])
    return independent


def _q1_window_complete(root: Path, reference: str) -> bool:
    from scripts.unavailable_periods import month_index, release_id_for

    have = {o["period"] for o in sr.load(Path(root) / sr.TIMESERIES)["observations"]
            if o["group_id"] == "Q1"}
    index = month_index(reference)
    return all(release_id_for(index - offset) in have for offset in range(4))


# -- the scenarios ------------------------------------------------------


def build_current(root: Path, note: Recorder) -> dict:
    """B — the state as published, untouched."""
    base = _snapshot(root)
    _reconciles(root, note, "before")
    note("the published set is non-empty", bool(base["published"]),
         f"{len(base['published'])} release(s), "
         f"{base['observations']} observation(s)")
    return _finish(root, note, base, approved=[], published=[])


def build_pending_unavailability(root: Path, note: Recorder) -> dict:
    """A — a real pending run, then the first month eligible after it."""
    base = _snapshot(root)
    _reconciles(root, note, "before")
    run, added = _extend_pending_run(root, note, minimum=2)

    # The pending state itself, before anything is published.
    eligible = _check_eligibility_agrees(root, note)
    _reconciles(root, note, "pending")
    note("the latest release did not move while months were pending",
         latest_release_id(root) == base["latest_release_id"],
         f"{base['latest_release_id']}")
    note("the published set did not move",
         published_ids(root) == base["published"],
         f"{len(base['published'])} release(s)")
    note("no observation exists for any month of the run",
         _no_observations(root, run), ", ".join(run))
    note("the observation count did not move",
         observation_count(root) == base["observations"],
         str(base["observations"]))
    note("the first eligible period is after the whole run",
         eligible not in run
         and calendar_months_between(run[-1], eligible) == [],
         f"run ends {run[-1]}, eligible {eligible}")

    # Then publish it, and check the comparison it must carry in full.
    published = [publish_release(root)]
    note("the month published is the one derived as eligible",
         published[0] == eligible, f"{published[0]} vs {eligible}")
    _check_comparison(root, note, published[0], base["latest_release_id"])
    return _finish(root, note, base, approved=added, published=published,
                   pending_run=run)


def _check_comparison(root: Path, note: Recorder, released: str,
                      previous: str) -> None:
    """Every comparison field a release across a gap must carry.

    The expected gap is the complete ordered calendar range between the
    two releases, derived here rather than taken from whatever the
    scenario itself approved — which is what made G wrong on a base with
    a month already pending.
    """
    expected = calendar_months_between(previous, released)
    facts = _facts(root, released)
    if not expected:
        # releases.schema.json selects summary_facts_monthly here, which
        # has no comparison fields: the comparison is the month before,
        # implicitly. Requiring comparison_release_id of a consecutive
        # release asks for a field the contract forbids.
        note("a consecutive release is not reported as nonconsecutive",
             facts.get("overall_direction") != "nonconsecutive",
             str(facts.get("overall_direction")))
        note("a consecutive release carries no comparison fields",
             not any(key in facts for key in
                     ("comparison_release_id", "comparison_months_elapsed",
                      "unavailable_release_ids")),
             ", ".join(k for k in facts if k.startswith("comparison")
                       or k == "unavailable_release_ids") or "none")
        return
    note("its comparison names the most recent earlier published release",
         facts.get("comparison_release_id") == previous,
         f"{facts.get('comparison_release_id')} (expected {previous})")
    note("it is reported as nonconsecutive, not month over month",
         facts.get("overall_direction") == "nonconsecutive",
         str(facts.get("overall_direction")))
    note("its comparison names every intervening calendar month",
         facts.get("unavailable_release_ids") == expected,
         f"{facts.get('unavailable_release_ids')} (expected {expected})")
    note("its elapsed-month count matches the calendar",
         facts.get("comparison_months_elapsed") == len(expected) + 1,
         f"{facts.get('comparison_months_elapsed')} "
         f"(expected {len(expected) + 1})")
    reviewed = reviewed_ids(root)
    note("every intervening month is a reviewed entry",
         all(month in reviewed for month in expected),
         ", ".join(m for m in expected if m not in reviewed) or "all reviewed")
    note("no intervening month carries an observation or a release",
         _no_observations(root, expected)
         and all(m not in published_ids(root) for m in expected),
         ", ".join(expected))


def build_next_release(root: Path, note: Recorder) -> dict:
    """C — one legitimate publication, and a consecutive pair.

    Publishing once is not necessarily a consecutive release: if the
    month after the latest is already reviewed, the next eligible period
    is further out and the result is a release across a gap. So this
    publishes until the two most recent releases are calendar-
    consecutive, which is the case the monthly contract is written for.
    """
    base = _snapshot(root)
    _reconciles(root, note, "before")
    before_count = base["observations"]
    published = [publish_release(root)]
    note("exactly five observations were added",
         observation_count(root) == before_count + len(QUINTILES),
         f"{before_count} -> {observation_count(root)}")
    note("the manifest advanced", latest_release_id(root) == published[0],
         f"{base['latest_release_id']} -> {published[0]}")
    _check_comparison(root, note, published[0], base["latest_release_id"])

    limit = len(reviewed_ids(root)) + 4
    for _ in range(limit):
        ids = sorted(published_ids(root))
        if calendar_months_between(ids[-2], ids[-1]) == []:
            break
        published.append(publish_release(root))
    else:                                   # pragma: no cover - bound
        raise RuntimeError("no consecutive pair within the bound")
    ids = sorted(published_ids(root))
    note("the two most recent releases are calendar-consecutive",
         calendar_months_between(ids[-2], ids[-1]) == [],
         f"{ids[-2]} then {ids[-1]}")
    _check_comparison(root, note, ids[-1], ids[-2])

    health = sr.load(Path(root) / sr.HEALTH)
    note("health metadata followed the release",
         health["latest_period"] == ids[-1]
         and health["observations_count"] == observation_count(root),
         f"latest_period {health['latest_period']}, "
         f"observations_count {health['observations_count']}")
    return _finish(root, note, base, approved=[], published=published)


def build_four_consecutive(root: Path, note: Recorder) -> dict:
    """D — the trend becomes unavailable, then available again.

    Both halves, from any base. The earlier version asserted that the
    window was *already* incomplete, which is a statement about the base
    rather than about the behaviour, and it failed outright on a base
    whose latest four months were consecutive. Here the break is made
    deliberately when the base does not supply one, so the scenario
    exercises the same two transitions either way:

    1. a release across a reviewed gap leaves the trend unavailable,
       because four consecutive calendar months no longer end the
       series;
    2. publishing until four consecutive observations do end it makes
       the trend available again.

    Whether the base arrived with a complete window is recorded, not
    asserted.
    """
    base = _snapshot(root)
    _reconciles(root, note, "before")
    started_complete = _q1_window_complete(root, base["latest_release_id"])
    note("the starting condition is recorded, not assumed", True,
         f"window ending {base['latest_release_id']} was "
         + ("complete" if started_complete else "incomplete"))

    # 1. A controlled break, so the unavailable case is always exercised.
    approved = [approve_unavailable(root, next_period(root))["release_id"]]
    across = publish_release(root)
    note("a release across a reviewed gap breaks the trend window",
         not _q1_window_complete(root, across),
         f"window ending {across}, gap {approved}")
    note("the gap month carries no observation",
         _no_observations(root, approved), ", ".join(approved))
    published = [across]

    # 2. Recovery: publish until four consecutive observations end it.
    limit = 4 + len(reviewed_ids(root)) + 2
    for _ in range(limit):
        if _q1_window_complete(root, latest_release_id(root)):
            break
        published.append(publish_release(root))
    else:                                   # pragma: no cover - bound
        raise RuntimeError("the trend window did not recover within the bound")
    note("four consecutive observations now end the series",
         _q1_window_complete(root, latest_release_id(root)),
         f"published {published}")
    tail = _consecutive_tail(root)
    note("at least four consecutive months follow the latest gap",
         len(tail) >= 4, f"tail {tail}")
    note("the recovery took exactly the months the calendar requires",
         len(published) >= 4, f"{len(published)} release(s): {published}")
    return _finish(root, note, base, approved=approved, published=published)


def build_year_rollover(root: Path, note: Recorder) -> dict:
    """E — a genuinely eligible December and the January after it.

    The pair has to be *publishable*: if the next December or January is
    already reviewed, publishing stops at a January with no December
    before it, and asserting a month-over-month comparison there is
    simply wrong — such a January is legitimately nonconsecutive. The
    earlier version did exactly that and failed on a base with December
    reviewed.

    So this keeps publishing until some published December is
    immediately followed by a published January, stepping over reviewed
    years entirely. Bound: at most three Decembers' worth of months plus
    the reviewed entries that might be in the way.
    """
    base = _snapshot(root)
    _reconciles(root, note, "before")

    # Derived, not walked to: see eligible_year_boundary. A reviewed
    # December or January moves the pair a whole year, which a bound
    # counted in months cannot express.
    december, january = eligible_year_boundary(root)
    note("the derived pair is publishable, with neither month reviewed",
         not ({december, january} & set(reviewed_ids(root))),
         f"{december} then {january}")
    published = publish_to(root, january)
    note("this scenario published its way to the pair",
         {december, january} <= set(published),
         ", ".join(published[-4:]))
    note("a December and the January after it are both published",
         december in published_ids(root) and january in published_ids(root),
         f"{december} then {january}")
    note("they are calendar-consecutive across the year boundary",
         calendar_months_between(december, january) == []
         and int(january[:4]) == int(december[:4]) + 1,
         f"{december} -> {january}")
    note("this scenario published at least one of them",
         december in published or january in published,
         f"published {published}")
    note("January's comparison is month over month, not nonconsecutive",
         _facts(root, january).get("overall_direction") != "nonconsecutive",
         _facts(root, january).get("overall_direction", "<absent>"))
    _check_comparison(root, note, january, december)
    note("no reviewed month sits between them",
         not (set(reviewed_ids(root))
              & set(calendar_months_between(december, january))),
         "none")
    return _finish(root, note, base, approved=[], published=published)


def build_registry_growth(root: Path, note: Recorder) -> dict:
    """F — several reviewed entries, written out of order on purpose."""
    from scripts.unavailable_periods import load_registry

    base = _snapshot(root)
    _reconciles(root, note, "before")
    approved = []
    for _ in range(3):
        approved.append(approve_unavailable(root, next_period(root))["release_id"])
    note("the registry now holds several entries",
         len(reviewed_ids(root)) == len(base["reviewed"]) + len(approved),
         f"{len(base['reviewed'])} -> {len(reviewed_ids(root))}")

    # Order is not part of the contract, so prove it is not depended on.
    document = sr.registry_document(root)
    sorted_ids = sorted(e["release_id"] for e in document["periods"])
    document["periods"].reverse()
    sr.write_registry(root, document)
    reversed_entries, problems = load_registry(sr.registry_path(root))
    note("a reversed registry validates and holds the same entries",
         not problems and sorted(reversed_entries) == sorted_ids,
         f"{problems[:2] if problems else 'valid'}")
    _reconciles(root, note, "reversed")
    note("no approved month gained an observation",
         _no_observations(root, approved), ", ".join(approved))
    return _finish(root, note, base, approved=approved, published=[])


def build_nonconsecutive(root: Path, note: Recorder) -> dict:
    """G — publish across documented unavailable months."""
    from scripts.unavailable_periods import (
        intervening_months, month_index, release_id_for)

    base = _snapshot(root)
    _reconciles(root, note, "before")
    existing = pending_run(root)
    note("months already pending on this base are part of the gap",
         True, ", ".join(existing) or "none")

    added = [approve_unavailable(root, next_period(root))["release_id"]]
    added.append(approve_unavailable(root, next_period(root))["release_id"])
    run = pending_run(root)

    # The run is not `existing + added`. Where the base reviewed a month
    # that an *eligible* month separated from the latest release, the
    # run started empty, and approving the eligible month joined that
    # entry on: November latest with January reviewed gives a run of
    # December, January, February once December and February are added.
    # So the claim is about coverage and contiguity, derived from the
    # whole registry restricted to the gap, not about which months this
    # scenario happened to write.
    reviewed_now = set(reviewed_ids(root))
    note("every month this scenario approved is in the pending run",
         set(added) <= set(run), f"{added} vs {run}")
    note("every month already pending is still in the run",
         set(existing) <= set(run), f"{existing} vs {run}")
    note("the run is reviewed throughout, and nothing else",
         set(run) <= reviewed_now and bool(run),
         ", ".join(sorted(set(run) - reviewed_now)) or "reviewed")
    note("the run is contiguous from the month after the latest release",
         run == calendar_months_between(
             base["latest_release_id"],
             release_id_for(month_index(run[-1]) + 1)) if run else False,
         f"{run} after {base['latest_release_id']}")

    released = publish_release(root)

    # The expectation comes from the calendar, not from what this
    # scenario approved. Taking it from `added` was wrong on any base
    # that already had a month pending: the release legitimately spans
    # those too, and the scenario called the correct answer a failure.
    expected_gap = calendar_months_between(base["latest_release_id"], released)
    note("the gap is the complete ordered calendar range",
         expected_gap == run, f"calendar {expected_gap}, pending run {run}")
    note("the production helper agrees with the calendar",
         intervening_months(base["latest_release_id"], released)
         == expected_gap,
         str(intervening_months(base["latest_release_id"], released)))
    note("every month of the gap is reviewed, and only those",
         set(expected_gap) <= set(reviewed_ids(root)),
         ", ".join(expected_gap))

    _check_comparison(root, note, released, base["latest_release_id"])
    note("the trend is unavailable across the gap",
         not _q1_window_complete(root, released),
         f"window ending {released}")
    return _finish(root, note, base, approved=added, published=[released],
                   pending_run=run)


def build_combined(root: Path, note: Recorder) -> dict:
    """H — a release, registry growth and a calendar transition together."""
    base = _snapshot(root)
    _reconciles(root, note, "before")

    # A publication, then a documented absence, then a publication across
    # it, then a pending run that turns the year, then a publication
    # after that. Each step's comparison is checked against the calendar
    # at the point it happens.
    published = [publish_release(root)]
    _check_comparison(root, note, published[0], base["latest_release_id"])

    approved = [approve_unavailable(root, next_period(root))["release_id"]]
    previous = latest_release_id(root)
    published.append(publish_release(root))
    _check_comparison(root, note, published[-1], previous)

    run, added = _extend_pending_run(root, note, minimum=2)
    approved += added
    previous = latest_release_id(root)
    eligible = _check_eligibility_agrees(root, note)
    published.append(publish_release(root))
    note("the release after the pending run is the derived eligible month",
         published[-1] == eligible, f"{published[-1]} vs {eligible}")
    _check_comparison(root, note, published[-1], previous)

    note("the final release is in a later calendar year than the first",
         int(published[-1][:4]) > int(base["latest_release_id"][:4]),
         f"{base['latest_release_id']} -> {published[-1]}")
    note("releases and reviewed absences never overlap",
         not (set(published_ids(root)) & set(reviewed_ids(root))),
         f"published {published}, approved {approved}")
    note("registry growth, a publication and a year transition all happened",
         len(approved) >= 2 and len(published) >= 3
         and int(published[-1][:4]) > int(published[0][:4]),
         f"{len(approved)} reviewed, {len(published)} published")
    return _finish(root, note, base, approved=approved, published=published,
                   pending_run=run)


def build_schema_compatibility(root: Path, note: Recorder) -> dict:
    """I — the supported versions, after a fresh manifest is written."""
    from scripts.schema_versions import (
        RELEASES_SCHEMA_VERSION,
        RELEASES_SCHEMA_VERSIONS_ACCEPTED,
    )

    base = _snapshot(root)
    _reconciles(root, note, "before")
    published = [publish_release(root)]
    manifest = sr.load(Path(root) / sr.MANIFEST)
    note("a newly written manifest declares the current writer version",
         manifest["schema_version"] == RELEASES_SCHEMA_VERSION,
         manifest["schema_version"])
    note("the frozen historical manifests are untouched by publication",
         _frozen_fixtures_unchanged(root),
         "tests/fixtures/releases_v3_0_0_through_2026-09.json and its latest")
    note("more than one version is still accepted",
         len(RELEASES_SCHEMA_VERSIONS_ACCEPTED) > 1,
         ", ".join(RELEASES_SCHEMA_VERSIONS_ACCEPTED))
    return _finish(root, note, base, approved=[], published=published)


def _facts(root: Path, release_id: str) -> dict:
    manifest = sr.load(Path(root) / sr.MANIFEST)
    entry = next(r for r in manifest["releases"]
                 if r["release_id"] == release_id)
    return entry.get("summary_facts", {})


def _no_observations(root: Path, periods: list) -> bool:
    present = {o["period"] for o in
               sr.load(Path(root) / sr.TIMESERIES)["observations"]}
    return all(period not in present for period in periods)


def _consecutive_tail(root: Path) -> list[str]:
    """The run of consecutive observed months ending the series."""
    from scripts.unavailable_periods import month_index, release_id_for

    observed = {o["period"] for o in
                sr.load(Path(root) / sr.TIMESERIES)["observations"]}
    index = month_index(latest_release_id(root))
    tail = []
    while release_id_for(index) in observed:
        tail.insert(0, release_id_for(index))
        index -= 1
    return tail


def _frozen_fixtures_unchanged(root: Path) -> bool:
    import hashlib

    for name in ("releases_v3_0_0_through_2026-09.json",
                 "latest_v3_0_0_through_2026-09.json"):
        here = Path(root) / "tests" / "fixtures" / name
        there = REPO_ROOT / "tests" / "fixtures" / name
        if hashlib.sha256(here.read_bytes()).hexdigest() != \
                hashlib.sha256(there.read_bytes()).hexdigest():
            return False
    return True


_DASHBOARD = "tests/test_dashboard_calendar.py"
_RECONCILE = "tests/test_timeseries_reconciliation.py"
_FORWARD = "tests/test_forward_compatibility.py"

#: The same modules as JUnit names them: a dotted module path, which is
#: what ``classname`` holds and therefore what a node id must use. A
#: control that named a test with the file path silently matched
#: nothing, and "not collected" is not evidence of anything.
_M_FORWARD = "tests.test_forward_compatibility"
_M_RECONCILE = "tests.test_timeseries_reconciliation"

SCENARIOS: dict[str, Scenario] = {
    "A": Scenario(
        "A", "Pending reviewed unavailability",
        "Consecutive reviewed months immediately after the latest release, "
        "with nothing published after them, then the next eligible release.",
        build_pending_unavailability,
        (f"{_FORWARD}::TestTheTreeAgreesWithItself::*",
         f"{_FORWARD}::TestReviewedUnavailabilityIsNotADelay::*",
         f"{_FORWARD}::TestComparisonReferencesAreCorrect::*",
         f"{_DASHBOARD}::TestFreshness::*",
         f"{_RECONCILE}::TestRepositoryReconciles::*"),
    ),
    "B": Scenario(
        "B", "Current published state",
        "The starting point must be valid and reconciled before anything "
        "is simulated; it is also the baseline for skip counts.",
        build_current,
        (f"{_FORWARD}::TestTheTreeAgreesWithItself::*",
         f"{_FORWARD}::TestPublishedHistoryIsImmutable::*",
         f"{_FORWARD}::TestSupportedSchemaVersions::*",
         f"{_RECONCILE}::TestRepositoryReconciles::*"),
    ),
    "C": Scenario(
        "C", "Next consecutive monthly release",
        "One legitimate monthly publication: observations, manifest, health "
        "metadata, deployment tree and dashboard behaviour.",
        build_next_release,
        (f"{_FORWARD}::TestPublishedHistoryIsImmutable::*",
         f"{_FORWARD}::TestTheTreeAgreesWithItself::*",
         f"{_FORWARD}::TestTheChartFollowsTheCalendar::*",
         f"{_DASHBOARD}::TestIsolatedPointRadii::*",
         "tests/test_health_endpoints.py::*",
         "tests/test_prepare_deployment.py::*"),
    ),
    "D": Scenario(
        "D", "Multiple consecutive releases",
        "Advance until four consecutive observations end the series, so a "
        "trend that was refused for want of a window becomes available.",
        build_four_consecutive,
        (f"{_FORWARD}::TestTheTrendFollowsCalendarContinuity::*",
         f"{_FORWARD}::TestTheChartFollowsTheCalendar::*",
         f"{_DASHBOARD}::TestThreeMonthTrend::*",
         f"{_DASHBOARD}::TestHistoricalContextIsAboutQ1::*"),
    ),
    "E": Scenario(
        "E", "Calendar-year rollover",
        "December to January, published consecutively, with January "
        "compared month over month and not across the year boundary.",
        build_year_rollover,
        (f"{_FORWARD}::TestTheTreeAgreesWithItself::*",
         f"{_FORWARD}::TestComparisonReferencesAreCorrect::*",
         f"{_DASHBOARD}::TestCalendarHelpers::*",
         f"{_DASHBOARD}::TestCalendarAxis::*"),
    ),
    "F": Scenario(
        "F", "Registry expansion",
        "Several valid reviewed entries, written out of order, to prove "
        "nothing depends on the registry's size or the order of its array.",
        build_registry_growth,
        (f"{_FORWARD}::TestReviewedUnavailabilityIsNotADelay::*",
         f"{_DASHBOARD}::TestRegistryContractMatchesPython::*",
         "tests/test_unavailable_periods_gate.py::*",
         "tests/test_monthly_release_watchdog.py::*"),
    ),
    "G": Scenario(
        "G", "Nonconsecutive publication",
        "Publish the next eligible release across documented unavailable "
        "months: calendar positions, no bridging, comparison reference.",
        build_nonconsecutive,
        (f"{_FORWARD}::TestTheChartFollowsTheCalendar::*",
         f"{_FORWARD}::TestComparisonReferencesAreCorrect::*",
         f"{_FORWARD}::TestTheTrendFollowsCalendarContinuity::*",
         f"{_DASHBOARD}::TestRenderedGapNotes::*",
         "tests/test_nonconsecutive_comparison.py::*"),
    ),
    "H": Scenario(
        "H", "Combined evolution",
        "A release, registry growth and a calendar transition together, "
        "because the three interact and are never exercised in isolation.",
        build_combined,
        (f"{_FORWARD}::TestTheTreeAgreesWithItself::*",
         f"{_FORWARD}::TestComparisonReferencesAreCorrect::*",
         f"{_FORWARD}::TestTheChartFollowsTheCalendar::*",
         f"{_RECONCILE}::TestRepositoryReconciles::*"),
    ),
    "I": Scenario(
        "I", "Supported schema compatibility",
        "The accepted releases-schema versions, against the frozen 3.0.0 "
        "fixtures. No future version is invented.",
        build_schema_compatibility,
        (f"{_FORWARD}::TestSupportedSchemaVersions::*",
         "tests/test_schema_validation.py::*"),
    ),
}


# -- negative controls ---------------------------------------------------


@dataclass(frozen=True)
class NegativeControl:
    """A deliberate break, with a demonstration that it was not there before.

    A control that only shows a red suite proves nothing: the suite might
    have been red already, or red for some unrelated reason. So every
    control runs its selection **twice** — once on a state where the
    assertion under test must pass, and once after the break, where that
    exact test must fail and nothing else may.

    Which step establishes the "before" state depends on the kind:

    ``brittle``
        The break is a release-dependent test. `prepare` injects it into
        the tree at its *base* state, where it passes; building the
        scenario then advances the published state and it must fail.
        This is the real failure mode — a test written against today.

    ``mutation``
        The break is corrupt data. Building the scenario establishes a
        valid state where the assertion passes; `mutate` then corrupts
        it and the same assertion must fail.
    """

    key: str
    title: str
    kind: str
    scenario: str
    selection: tuple[str, ...]
    #: JUnit ``classname::name`` ids. Every one must pass before the
    #: break and fail after it, and no other test may fail after it.
    expect_failing: tuple[str, ...]
    #: Substrings required somewhere in the failure text, so a control
    #: cannot be satisfied by the right test failing the wrong way.
    expect_message: tuple[str, ...] = ()
    prepare: Optional[Callable[[Path], None]] = None
    mutate: Optional[Callable[[Path, dict], None]] = None


_BRITTLE_HEADER = '''"""Injected by scripts.verify_forward_compatibility.

A deliberately release-dependent test, written into a throwaway tree to
prove that the forward-compatibility run fails when one exists. It is
never committed and never runs in the repository.
"""
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(relative):
    return json.loads((ROOT / relative).read_text())


#: The published state as it stood when this file was injected, captured
#: then rather than read from the marker, so the test says what a person
#: writing it today would have written and nothing later can move it.
BASE = json.loads(r"""%s""")

'''


def _inject(root: Path, body: str, base: Optional[dict] = None) -> None:
    """Write a deliberately release-dependent test into a throwaway tree.

    `base` is frozen into the file as a literal: the point of a brittle
    test is that it names the state its author saw, so reading the state
    back at run time would defeat the control.
    """
    root = require_synthetic(root)
    if base is None:
        base = _snapshot(root)
    (root / "tests" / "test_zz_brittle.py").write_text(
        (_BRITTLE_HEADER % json.dumps(base, indent=0)) + body)


_BRITTLE = "tests.test_zz_brittle"


def _prepare_assumes_latest(root: Path) -> None:
    _inject(root, '''
class TestAssumesTheOriginalLatestRelease(unittest.TestCase):
    def test_the_latest_release_is_the_one_i_remember(self):
        self.assertEqual(
            load("data/outputs/latest.json")["current_release_id"],
            BASE["latest_release_id"])
''')


def _prepare_assumes_count(root: Path) -> None:
    _inject(root, '''
class TestAssumesTheOriginalObservationCount(unittest.TestCase):
    def test_the_series_holds_the_count_i_remember(self):
        series = load("data/outputs/published/dmi_timeseries.json")
        self.assertEqual(len(series["observations"]), BASE["observations"])
''')


def _prepare_requires_the_baseline_registry_size(root: Path) -> None:
    """A test pinned to however many entries the registry held that day.

    Pinned to the *baseline* count, not to one. Hardcoding ``1`` made
    the control depend on the live registry holding a single entry: on a
    base with two it failed before the scenario added anything, so it
    proved nothing about registry growth. Against the baseline it passes
    on any base and fails only because the registry grew.
    """
    _inject(root, '''
class TestRequiresTheRegistrySizeIRemember(unittest.TestCase):
    def test_the_registry_holds_the_number_of_entries_i_remember(self):
        registry = load("registry/unavailable_periods.json")
        self.assertEqual(len(registry["periods"]), BASE["reviewed_count"])
''')


def _prepare_requires_still_isolated(root: Path) -> None:
    """Create an isolated observation on purpose, then pin it.

    Earlier this relied on the base happening to have an isolated latest
    release — true of the live checkout because October 2026 is
    reviewed, but false of most advanced bases, where the test failed
    because there was no isolated point to begin with rather than
    because one had been connected.

    So the isolation is established here: a month is marked reviewed,
    the next eligible month is published after that gap, and it is
    therefore isolated — one observation with no neighbour on either
    side. The scenario then publishes its successor and connects it,
    which is the PR #47 failure exactly.
    """
    require_synthetic(root)
    from scripts.unavailable_periods import month_index, release_id_for

    # The scenario connects the point by publishing the next eligible
    # month, so the isolation is only a demonstration if that month is
    # the immediate successor. Where the base reviewed a month just
    # beyond the gap, the scenario's release lands past it instead and
    # the point stays isolated, so the control would report a failure to
    # break something rather than a brittle test. Keep going until the
    # successor is publishable.
    bound = len(reviewed_ids(root)) + 6
    for _ in range(bound):
        approve_unavailable(root, next_period(root))
        isolated = publish_release(root)
        successor = release_id_for(month_index(isolated) + 1)
        if successor not in reviewed_ids(root):
            break
    else:
        raise RuntimeError(
            "no isolated observation with a publishable successor within "
            f"{bound} attempts")

    if next_period(root) != successor:
        raise RuntimeError(
            f"the scenario would publish {next_period(root)}, not {successor}, "
            f"so {isolated} would stay isolated")

    base = _snapshot(root)
    base["isolated_period"] = isolated
    base["successor_period"] = successor
    _inject(root, '''
import shutil


@unittest.skipIf(shutil.which("node") is None, "node is required")
class TestRequiresAFormerlyIsolatedPointToStayIsolated(unittest.TestCase):
    """The PR #47 failure, reproduced on purpose."""

    def test_the_isolated_month_is_still_an_isolated_point(self):
        from tests.test_dashboard_calendar import _Runtime

        js = _Runtime()
        try:
            series = load("data/outputs/published/dmi_timeseries.json")
            chart = js.call("dmiBuildChartSeries", series, ["Q1"])
            radii = js.call("dmiIsolatedPointRadii",
                            chart["datasets"][0]["data"], 7)
            marked = [p for p, r in zip(chart["labels"], radii) if r]
            self.assertIn(BASE["isolated_period"], marked)
        finally:
            js.close()
''', base=base)


def _mutate_missing_month(root: Path, built: dict) -> None:
    require_synthetic(root)
    path = Path(root) / sr.TIMESERIES
    series = sr.load(path)
    victim = latest_release_id(root)
    series["observations"] = [o for o in series["observations"]
                              if o["period"] != victim]
    series["observations_count"] = len(series["observations"])
    sr.write_json(path, series)
    health_path = Path(root) / sr.HEALTH
    health = sr.load(health_path)
    health["observations_count"] = len(series["observations"])
    sr.write_json(health_path, health)


def _mutate_altered_history(root: Path, built: dict) -> None:
    require_synthetic(root)
    path = Path(root) / sr.TIMESERIES
    series = sr.load(path)
    oldest = min(o["period"] for o in series["observations"])
    for observation in series["observations"]:
        if observation["period"] == oldest and observation["group_id"] == "Q3":
            observation["dmi"] += 0.5
            return sr.write_json(path, series)
    raise RuntimeError(f"no Q3 observation for {oldest} to alter")


def _mutate_wrong_comparison(root: Path, built: dict) -> None:
    """Change only the comparison reference of a valid nonconsecutive release.

    The scenario this runs on (G) publishes a genuine nonconsecutive
    release whose comparison fields are all correct, and the before-run
    proves the assertion passes on it. Exactly one field moves here, to
    a published release that is real but is *not* the most recent
    earlier one, so the only thing that can fail is the comparison
    assertion itself.

    The earlier version also set ``overall_direction`` and the other
    comparison fields on whichever release happened to be newest, which
    could make a prose test fail instead — and the control accepted
    that, because it only required the failure to name the test class.
    """
    require_synthetic(root)
    path = Path(root) / sr.MANIFEST
    manifest = sr.load(path)
    newest = max(manifest["releases"], key=lambda r: r["release_id"])
    facts = newest.get("summary_facts") or {}
    if facts.get("overall_direction") != "nonconsecutive":
        raise RuntimeError(
            f"{newest['release_id']} is not a nonconsecutive release; this "
            f"control must start from one")
    correct = facts["comparison_release_id"]
    others = sorted(r["release_id"] for r in manifest["releases"]
                    if r["release_id"] < correct)
    if not others:
        raise RuntimeError("no earlier release to name wrongly")
    facts["comparison_release_id"] = others[-1]
    sr.write_json(path, manifest)


def _mutate_undocumented_gap(root: Path, built: dict) -> None:
    """Publish a month after an absence nobody reviewed."""
    from scripts.unavailable_periods import month_index, release_id_for

    require_synthetic(root)
    skipped = next_period(root)
    publish_release(root, release_id_for(month_index(skipped) + 1))


_FORWARD_TREE = f"{_FORWARD}::TestTheTreeAgreesWithItself"

NEGATIVE_CONTROLS: tuple[NegativeControl, ...] = (
    NegativeControl(
        "assumes-latest-release",
        "A test assuming the original latest release", "brittle", "C",
        ("tests/test_zz_brittle.py",),
        (f"{_BRITTLE}.TestAssumesTheOriginalLatestRelease"
         "::test_the_latest_release_is_the_one_i_remember",),
        prepare=_prepare_assumes_latest),
    NegativeControl(
        "assumes-observation-count",
        "A test assuming the original observation count", "brittle", "C",
        ("tests/test_zz_brittle.py",),
        (f"{_BRITTLE}.TestAssumesTheOriginalObservationCount"
         "::test_the_series_holds_the_count_i_remember",),
        prepare=_prepare_assumes_count),
    NegativeControl(
        "requires-the-baseline-registry-size",
        "A test requiring the registry to keep the size it had",
        "brittle", "F",
        ("tests/test_zz_brittle.py",),
        (f"{_BRITTLE}.TestRequiresTheRegistrySizeIRemember"
         "::test_the_registry_holds_the_number_of_entries_i_remember",),
        prepare=_prepare_requires_the_baseline_registry_size),
    NegativeControl(
        "requires-still-isolated",
        "A chart assertion requiring a deliberately isolated observation "
        "to stay isolated after its successor is published", "brittle", "C",
        ("tests/test_zz_brittle.py",),
        (f"{_BRITTLE}.TestRequiresAFormerlyIsolatedPointToStayIsolated"
         "::test_the_isolated_month_is_still_an_isolated_point",),
        prepare=_prepare_requires_still_isolated),
    NegativeControl(
        "missing-published-month",
        "A published month absent from the series", "mutation", "C",
        (f"{_FORWARD_TREE}", f"{_RECONCILE}::TestRepositoryReconciles"),
        # Removing a published month's observations is a corruption with
        # several correct consequences, so the control names all of them:
        # exactly these fail, and nothing else does. Listing the full
        # blast radius is a stronger statement than "something failed".
        (f"{_M_FORWARD}.TestTheTreeAgreesWithItself"
         "::test_every_published_release_carries_exactly_five_observations",
         f"{_M_FORWARD}.TestTheTreeAgreesWithItself::test_the_tree_reconciles",
         f"{_M_RECONCILE}.TestRepositoryReconciles"
         "::test_every_published_release_is_in_the_series",
         f"{_M_RECONCILE}.TestRepositoryReconciles"
         "::test_the_repository_reconciles_cleanly"),
        expect_message=("holds no observation for it",),
        mutate=_mutate_missing_month),
    NegativeControl(
        "altered-historical-observation",
        "A historical observation altered after publication", "mutation", "C",
        (f"{_FORWARD}::TestPublishedHistoryIsImmutable",
         f"{_RECONCILE}::TestRepositoryReconciles", _FORWARD_TREE),
        (f"{_M_FORWARD}.TestPublishedHistoryIsImmutable"
         "::test_every_frozen_observation_is_still_published_unchanged",),
        expect_message=("published observation(s) changed",),
        mutate=_mutate_altered_history),
    NegativeControl(
        "incorrect-comparison-reference",
        "A release naming the wrong comparison reference", "mutation", "G",
        (f"{_FORWARD}::TestComparisonReferencesAreCorrect",),
        (f"{_M_FORWARD}.TestComparisonReferencesAreCorrect"
         "::test_each_entry_uses_the_comparison_its_calendar_requires",),
        mutate=_mutate_wrong_comparison),
    NegativeControl(
        "undocumented-intervening-gap",
        "A release published over an absence nobody reviewed",
        "mutation", "C",
        (_FORWARD_TREE,),
        (f"{_M_FORWARD}.TestTheTreeAgreesWithItself"
         "::test_every_published_release_was_eligible_when_it_was_published",),
        expect_message=("no reviewed entry",),
        mutate=_mutate_undocumented_gap),
)


# -- execution ----------------------------------------------------------


def _discard(root: Path) -> None:
    """Remove a finished tree — only one this invocation created.

    The marker makes a directory writable; ``created_by`` makes it
    *this run's*. Together they mean cleanup can never remove a
    directory the run merely found, including one left by an earlier
    run in a workspace someone pointed at a real location.
    """
    import shutil

    try:
        root = require_synthetic(root)
    except NotASyntheticTree:                # pragma: no cover - defensive
        return
    if not sr.created_by_this_run(root):     # pragma: no cover - defensive
        return
    shutil.rmtree(root, ignore_errors=True)


def run_scenario(key: str, workspace: Path, *, source_root: Path = REPO_ROOT,
                 python: Optional[str] = None, keep: bool = False,
                 selection: tuple[str, ...] = SUITE_SELECTION) -> ScenarioResult:
    scenario = SCENARIOS[key]
    result = ScenarioResult(key=key, title=scenario.title)
    started = time.perf_counter()
    root = workspace / f"scenario-{key}"
    try:
        materialise(root, source_root)
        _record_marker(root, scenario=key, scenario_title=scenario.title)
        result.built = scenario.build(
            root, lambda name, ok, detail="":
            result.checks.append(Check(name, bool(ok), detail)))
        result.suite = run_suite(root, selection, python=python)
        result.checks.extend(
            required_test_checks(result.suite, scenario.required_tests))
    except Exception as exc:                 # noqa: BLE001 - reported, not raised
        result.error = f"{type(exc).__name__}: {exc}"
    finally:
        result.duration = time.perf_counter() - started
        if keep is False:
            _discard(root)
    return result


def run_negative_control(control: NegativeControl, workspace: Path, *,
                         source_root: Path = REPO_ROOT, keep: bool = False,
                         python: Optional[str] = None) -> ScenarioResult:
    """Prove the named assertion passes, break it, prove it fails.

    Two runs of the same selection. The first establishes that the
    assertion under test holds — without it a red suite is no evidence,
    since it might have been red already or red for some other reason.
    The second requires *that* test to fail, by node id, and requires
    nothing else to fail or error alongside it.
    """
    result = ScenarioResult(key=control.key, title=control.title,
                            expects_failure=True)
    started = time.perf_counter()
    root = workspace / f"control-{control.key}"
    try:
        materialise(root, source_root)
        _record_marker(root, scenario=control.scenario,
                       scenario_title=f"negative control: {control.title}")
        silent = lambda *a, **k: None        # noqa: E731

        if control.kind == "brittle":
            # The break is a test written against the state as it stands;
            # advancing the state is what must expose it.
            control.prepare(root)
            before = run_suite(root, control.selection, python=python)
            built = SCENARIOS[control.scenario].build(root, silent)
        elif control.kind == "mutation":
            # The break is corrupt data; the valid state comes first.
            built = SCENARIOS[control.scenario].build(root, silent)
            before = run_suite(root, control.selection, python=python)
            control.mutate(root, built)
        else:                                # pragma: no cover - defensive
            raise ValueError(f"unknown control kind {control.kind!r}")

        after = run_suite(root, control.selection, python=python)
        result.suite = after
        result.checks.extend(control_checks(control, before, after))
    except Exception as exc:                 # noqa: BLE001
        result.error = f"{type(exc).__name__}: {exc}"
    finally:
        result.duration = time.perf_counter() - started
        if keep is False:
            _discard(root)
    return result


def control_checks(control: NegativeControl, before: SuiteResult,
                   after: SuiteResult) -> list:
    """What a negative control's two runs must show, as checks.

    A pure function of the two results, so the judgement can be tested
    without starting a process — including the case that matters most, a
    break that changes nothing, which must be rejected rather than
    reported as caught.
    """
    checks = [Check(
        "before the break, the assertion under test passes",
        before.ok and all(before.outcomes.get(node) == "passed"
                          for node in control.expect_failing),
        f"{before.status_text}; "
        + ", ".join(f"{node.rsplit('::', 1)[-1]}="
                    f"{before.outcomes.get(node, 'not collected')}"
                    for node in control.expect_failing))]

    checks.append(Check(
        "pytest reports failing tests, not an error",
        after.returncode == PYTEST_TESTS_FAILED, after.status_text))

    for node in control.expect_failing:
        outcome = after.outcomes.get(node, "not collected")
        checks.append(Check(f"{node.rsplit('::', 1)[-1]} fails",
                            outcome == "failure", outcome))

    unexpected = sorted(node for node, outcome in after.outcomes.items()
                        if outcome in ("failure", "error")
                        and node not in control.expect_failing)
    checks.append(Check("nothing else failed or errored", not unexpected,
                        ", ".join(unexpected[:3]) or "none"))

    text = "\n".join(after.failures)
    for needle in control.expect_message:
        checks.append(Check(
            f"the failure says {needle!r}", needle in text,
            (text[:160] + "...") if text else "no failure text"))

    # By name, not by count, and in both phases: a break that silenced
    # one test while another started skipping would otherwise balance
    # out and read as a clean demonstration.
    identity = suite_identity_problems(before, after)
    checks.append(Check(
        "the same tests ran, and the same ones skipped, before and after",
        not identity and before.collected > 0,
        "; ".join(identity) or f"{before.collected} tests, "
        f"{before.skipped} skipped, unchanged"))
    return checks


def skip_baseline_problems(results: list) -> list:
    """Every scenario must skip exactly what the untouched state skips.

    Scenario B is the calibration: whatever the real checkout skips for
    a documented reason — the BLS-network tests — a synthetic tree must
    skip too, and nothing more. A scenario that quietly stopped
    collecting something, or started skipping it, is not evidence, so the
    run fails rather than reporting a pass built on absence.
    """
    baseline = next((r for r in results if r.key == "B"), None)
    if baseline is None or not baseline.suite.collected:
        return []
    problems = []
    for result in results:
        if result.key == "B" or not result.suite.collected:
            continue
        problems.extend(f"{result.key}: {problem}" for problem
                        in suite_identity_problems(baseline.suite,
                                                   result.suite))
    return problems


def suite_identity_problems(baseline: SuiteResult,
                            other: SuiteResult) -> list:
    """Which tests ran and which skipped — by count *and* by name.

    Counts alone accept a substitution: one test starts skipping while
    another stops, and the total is unchanged. Names alone accept the
    opposite: two reports can hold the same node ids while one of them
    ran twelve tests and the other ten, because a dict of outcomes
    collapses a node id that appears more than once. Both are checked,
    and multiplicity with them, so a test that silently started running
    twice — or stopped — is a difference rather than a coincidence.

    There is no legitimate variation to allow for. Every scenario runs
    the same selection over the same tree layout with no parametrised
    identifiers, so the counts must be equal and the multisets must be
    equal. The suite's one guard-conditional skip is the advanced-base
    sweep, which every scenario skips alike.
    """
    problems = []
    for label, count in (("collected", lambda r: r.collected),
                         ("skipped", lambda r: r.skipped)):
        if count(baseline) != count(other):
            problems.append(
                f"{count(other)} {label} against the untouched state's "
                f"{count(baseline)}")

    for label, multiset in (
            ("collected", lambda r: dict(r.occurrences)),
            # Counted while parsing, never derived from `outcomes`: a
            # node id that ran twice keeps only its last outcome, so a
            # skip that moved from one such id to another leaves every
            # total and every outcome unchanged.
            ("skipped", lambda r: dict(r.skip_occurrences))):
        expected, actual = multiset(baseline), multiset(other)
        if expected == actual:
            continue
        gained = sorted(set(actual) - set(expected))
        lost = sorted(set(expected) - set(actual))
        repeated = sorted(node for node in set(actual) & set(expected)
                          if actual[node] != expected[node])
        detail = []
        if gained:
            detail.append(f"newly {label}: {', '.join(gained[:3])}"
                          + (f" (+{len(gained) - 3} more)"
                             if len(gained) > 3 else ""))
        if lost:
            detail.append(f"no longer {label}: {', '.join(lost[:3])}"
                          + (f" (+{len(lost) - 3} more)"
                             if len(lost) > 3 else ""))
        for node in repeated[:3]:
            detail.append(f"{node} ran {actual[node]} times, "
                          f"not {expected[node]}")
        problems.append(f"the {label} tests are not the same — "
                        + "; ".join(detail))
    return problems


def modules_run_in_scenarios(root: Path = REPO_ROOT) -> set:
    """Every test module a scenario run collects, by file name."""
    names = set()
    for target in SUITE_SELECTION:
        base = Path(root) / target
        for path in sorted(base.glob("test_*.py")):
            names.add(path.name)
    return names - set(SUITE_EXCLUSIONS)


def _summarise(results: list[ScenarioResult], stream=sys.stdout) -> bool:
    ok = True
    for result in results:
        status = result.status_label
        ok = ok and result.ok
        print(f"\n[{status}] {result.key} — {result.title} "
              f"({result.duration:.1f}s)", file=stream)
        if result.error:
            print(f"       error: {result.error}", file=stream)
        for check in result.checks:
            mark = "ok  " if check.ok else "FAIL"
            print(f"       {mark} {check.name}"
                  + (f" — {check.detail}" if check.detail else ""),
                  file=stream)
        suite = result.suite
        if suite.collected:
            print(f"       suite: {suite.collected} collected, "
                  f"{suite.passed} passed, {suite.failed} failed, "
                  f"{suite.errors} errored, {suite.skipped} skipped "
                  f"({suite.duration:.1f}s)", file=stream)
        shown = 1 if result.expects_failure else 5
        for failure in suite.failures[:shown]:
            text = failure if not result.expects_failure else failure[:400]
            print("       | " + text.replace("\n", "\n       | "),
                  file=stream)
    return ok


def main(argv: Optional[list] = None) -> int:
    import os

    parser = argparse.ArgumentParser(
        prog="python -m scripts.verify_forward_compatibility",
        description=__doc__.splitlines()[0])
    parser.add_argument("--scenario", action="append", metavar="KEY",
                        help="run only this scenario; repeatable")
    parser.add_argument("--list", action="store_true",
                        help="print the scenarios and exit")
    parser.add_argument("--negative-controls", dest="controls",
                        action="store_true",
                        help="run the negative controls as well (default in "
                             "a full run)")
    parser.add_argument("--no-negative-controls", dest="controls",
                        action="store_false")
    parser.add_argument("--jobs", type=int, default=0,
                        help="scenarios to build and test at once "
                             "(default: min(4, CPUs))")
    parser.add_argument("--summary", action="store_true",
                        help="print the scenario-by-scenario summary")
    parser.add_argument("--json", metavar="PATH",
                        help="also write the results as JSON")
    parser.add_argument("--workspace", metavar="DIR",
                        help="build in DIR instead of a temporary directory "
                             "(kept, for inspecting a failure)")
    parser.set_defaults(controls=None, summary=True)
    args = parser.parse_args(argv)

    if args.list:
        # Declarations only: nothing is built, so this is safe to call
        # from inside a scenario's own suite, and the coverage tests do.
        print(CI_STEP_NAME)
        print(f"    python -m {__spec__.name if __spec__ else __name__}\n")
        print("scenarios:")
        for key, scenario in SCENARIOS.items():
            print(f"    {key}  {scenario.title}")
            print(f"        {scenario.rationale}")
        print("\nnegative controls:")
        for control in NEGATIVE_CONTROLS:
            print(f"    {control.key}  {control.title} (on scenario "
                  f"{control.scenario})")
        return 0

    if os.environ.get(RECURSION_GUARD_VARIABLE):
        print("refusing to run: already inside a forward-compatibility run "
              f"({RECURSION_GUARD_VARIABLE} is set). A scenario runs the "
              "suite; the suite must not run scenarios.", file=sys.stderr)
        return 2

    keys = args.scenario or list(SCENARIOS)
    unknown = [k for k in keys if k not in SCENARIOS]
    if unknown:
        parser.error(f"unknown scenario(s): {', '.join(unknown)}")
    controls = NEGATIVE_CONTROLS if (
        args.controls if args.controls is not None
        else args.scenario is None) else ()

    jobs = args.jobs or min(4, os.cpu_count() or 1)
    started = time.perf_counter()
    before = tree_fingerprint(REPO_ROOT)

    context = (tempfile.TemporaryDirectory() if not args.workspace
               else None)
    root_workspace = Path(args.workspace) if args.workspace \
        else Path(context.name)
    # A fresh subdirectory per invocation. materialise refuses a path
    # that already exists rather than deleting it, so without this a
    # second run against the same --workspace would refuse every tree;
    # and nothing this run creates can collide with anything already
    # there.
    workspace = root_workspace / f"run-{sr.RUN_ID[:12]}"
    workspace.mkdir(parents=True, exist_ok=False)
    try:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            keep = bool(args.workspace)
            scenario_futures = {
                key: pool.submit(run_scenario, key, workspace, keep=keep)
                for key in keys}
            control_futures = {
                control.key: pool.submit(run_negative_control, control,
                                         workspace, keep=keep)
                for control in controls}
            results = [scenario_futures[key].result() for key in keys]
            control_results = [control_futures[c.key].result()
                               for c in controls]
    finally:
        if context is not None:
            context.cleanup()

    after = tree_fingerprint(REPO_ROOT)
    integrity = Check(
        "the checkout is byte-identical after the run", before == after,
        _diff_summary(before, after))

    elapsed = time.perf_counter() - started
    ok = True
    if args.summary:
        print("Forward compatibility — simulated future releases")
        print(f"source: {REPO_ROOT}")
        print(f"jobs: {jobs}    scenarios: {len(results)}    "
              f"negative controls: {len(control_results)}")
    ok &= _summarise(results)
    if control_results:
        if args.summary:
            print("\n--- negative controls "
                  "(each must fail for its stated reason) ---")
        ok &= _summarise(control_results)

    for problem in skip_baseline_problems(results):
        ok = False
        if args.summary:
            print(f"[FAIL] {problem}", file=sys.stderr)

    ok &= integrity.ok
    if args.summary:
        print(f"\n{'ok  ' if integrity.ok else 'FAIL'} {integrity.name}"
              + (f" — {integrity.detail}" if integrity.detail else ""))
        print(f"\ntotal: {elapsed:.1f}s wall, "
              f"{sum(r.duration for r in results + control_results):.1f}s "
              f"of scenario work across {jobs} job(s)")
        print("RESULT: " + ("PASS" if ok else "FAIL"))

    if args.json:
        Path(args.json).write_text(json.dumps({
            "ok": ok,
            "wall_seconds": round(elapsed, 2),
            "jobs": jobs,
            "scenarios": [_as_dict(r) for r in results],
            "negative_controls": [_as_dict(r) for r in control_results],
            "integrity": {"name": integrity.name, "ok": integrity.ok},
        }, indent=2) + "\n")
    return 0 if ok else 1


def _as_dict(result: ScenarioResult) -> dict:
    return {
        "key": result.key,
        "title": result.title,
        "ok": result.ok,
        "error": result.error,
        "seconds": round(result.duration, 2),
        "built": result.built,
        "checks": [{"name": c.name, "ok": c.ok, "detail": c.detail}
                   for c in result.checks],
        "suite": {
            "collected": result.suite.collected,
            "passed": result.suite.passed,
            "failed": result.suite.failed,
            "errors": result.suite.errors,
            "skipped": result.suite.skipped,
            "seconds": round(result.suite.duration, 2),
        },
    }


def _diff_summary(before: dict, after: dict) -> str:
    if before == after:
        return f"{len(before)} file(s) hashed"
    changed = sorted(set(before) ^ set(after)) + sorted(
        key for key in set(before) & set(after) if before[key] != after[key])
    return f"{len(changed)} file(s) differ: {', '.join(changed[:5])}"


if __name__ == "__main__":
    sys.exit(main())
