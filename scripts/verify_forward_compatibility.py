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

#: Guards against a scenario that walks for ever if the registry or the
#: calendar is not what it expects.
MAX_STEPS = 18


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

    @property
    def ok(self) -> bool:
        return self.failed == 0 and self.errors == 0 and self.collected > 0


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


# -- running the repository's own tests inside a tree -------------------


def run_suite(root: Path, selection: tuple[str, ...] = SUITE_SELECTION,
              *, python: Optional[str] = None) -> SuiteResult:
    """Run pytest inside a synthetic tree and read its JUnit report.

    The report, not the console text: an outcome per test is what the
    required-test check needs, and parsing prose would be one more thing
    to get wrong.
    """
    import subprocess

    root = require_synthetic(root)
    report = root / ".pytest-report.xml"
    environment = sr._child_env(root)
    environment[RECURSION_GUARD_VARIABLE] = "1"
    started = time.perf_counter()
    process = subprocess.run(
        [python or sys.executable, "-m", "pytest", "-q", "-rs",
         "-p", "no:cacheprovider", f"--junitxml={report}", *selection],
        cwd=root, capture_output=True, text=True, env=environment,
    )
    result = SuiteResult(duration=time.perf_counter() - started)
    if not report.is_file():
        result.failures.append(
            "pytest produced no report:\n"
            + process.stdout[-4000:] + "\n" + process.stderr[-4000:])
        return result

    tree = ElementTree.parse(report).getroot()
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
        result.failures.append("pytest collected nothing")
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
    return {
        "latest_release_id": latest_release_id(root),
        "observations": observation_count(root),
        "reviewed": sorted(reviewed_ids(root)),
        "published": published_ids(root),
    }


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
            published: list) -> dict:
    """Rebuild deploy/, reconcile, and record what the scenario did."""
    rebuild_deploy(root)
    _reconciles(root, note, "after")
    built = {"baseline": base, "approved": approved, "published": published,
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


def _approve_until_year_turns(root: Path, note: Recorder) -> list[str]:
    """Approve consecutive months until the next eligible one is next year.

    Derived from the tree: whatever month it starts in, the run stops as
    soon as stepping over the approved months has carried the next
    eligible period into a later calendar year, so the rollover is
    exercised without naming December.
    """
    start_year = int(latest_release_id(root)[:4])
    approved: list[str] = []
    for _ in range(MAX_STEPS):
        pending = next_period(root)
        if int(pending[:4]) > start_year:
            break
        approve_unavailable(root, pending)
        approved.append(pending)
    else:                                   # pragma: no cover - MAX_STEPS
        raise RuntimeError("the calendar did not turn within MAX_STEPS")
    note("the next eligible period crossed into the next year",
         int(next_period(root)[:4]) > start_year,
         f"{latest_release_id(root)} + approved {approved} "
         f"-> {next_period(root)}")
    return approved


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
    """A — reviewed months pending, with nothing published after them."""
    base = _snapshot(root)
    _reconciles(root, note, "before")
    approved = _approve_until_year_turns(root, note)
    note("more than one consecutive month was approved", len(approved) >= 1,
         ", ".join(approved))

    # Nothing has been published since, and nothing should have been.
    _reconciles(root, note, "pending")
    note("the published set did not move",
         published_ids(root) == base["published"], "")
    note("no observation exists for any approved month",
         _no_observations(root, approved), ", ".join(approved))
    note("the next eligible period steps over every approved month",
         next_period(root) not in approved,
         f"next eligible {next_period(root)}")

    # Then the next eligible release is published, and must reconcile.
    published = [publish_release(root)]
    note("the next eligible release published and is not an approved month",
         published[0] not in approved
         and published[0] == sorted(published_ids(root))[-1],
         f"published {published[0]} after {base['latest_release_id']}, "
         f"stepping over {', '.join(approved)}")
    return _finish(root, note, base, approved=approved, published=published)


def build_next_release(root: Path, note: Recorder) -> dict:
    """C — one legitimate monthly publication."""
    base = _snapshot(root)
    _reconciles(root, note, "before")
    released = publish_release(root)
    note("exactly five observations were added",
         observation_count(root) == base["observations"] + len(QUINTILES),
         f"{base['observations']} -> {observation_count(root)}")
    note("the manifest advanced", latest_release_id(root) == released,
         f"{base['latest_release_id']} -> {released}")
    health = sr.load(Path(root) / sr.HEALTH)
    note("health metadata followed the release",
         health["latest_period"] == released
         and health["observations_count"] == observation_count(root),
         f"latest_period {health['latest_period']}, "
         f"observations_count {health['observations_count']}")
    return _finish(root, note, base, approved=[], published=[released])


def build_four_consecutive(root: Path, note: Recorder) -> dict:
    """D — enough consecutive months for the trend to become available."""
    base = _snapshot(root)
    _reconciles(root, note, "before")
    note("the trend window is incomplete to begin with",
         not _q1_window_complete(root, base["latest_release_id"]),
         f"window ending {base['latest_release_id']}")
    published = []
    for _ in range(MAX_STEPS):
        if _q1_window_complete(root, latest_release_id(root)) and \
                len(published) >= 1:
            break
        published.append(publish_release(root))
    note("four consecutive observations now end the series",
         _q1_window_complete(root, latest_release_id(root)),
         f"published {published}")
    note("at least four consecutive months follow the latest gap",
         len(_consecutive_tail(root)) >= 4,
         f"tail {_consecutive_tail(root)}")
    return _finish(root, note, base, approved=[], published=published)


def build_year_rollover(root: Path, note: Recorder) -> dict:
    """E — December to January, by publishing up to and across it."""
    from scripts.unavailable_periods import month_index

    base = _snapshot(root)
    _reconciles(root, note, "before")
    published = []
    for _ in range(MAX_STEPS):
        published.append(publish_release(root))
        if published[-1].endswith("-01"):
            break
    else:                                   # pragma: no cover - MAX_STEPS
        raise RuntimeError("no January within MAX_STEPS")
    january = published[-1]
    december = [p for p in published_ids(root)
                if month_index(p) == month_index(january) - 1]
    note("a December and the January after it are both published",
         bool(december) and december[0].endswith("-12"),
         f"{december} then {january}")
    note("the year advanced by exactly one",
         int(january[:4]) == int(december[0][:4]) + 1 if december else False,
         f"{december} -> {january}")
    note("January's comparison is month over month, not nonconsecutive",
         _facts(root, january).get("overall_direction") != "nonconsecutive",
         _facts(root, january).get("overall_direction", "<absent>"))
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
    from scripts.unavailable_periods import intervening_months

    base = _snapshot(root)
    _reconciles(root, note, "before")
    approved = [approve_unavailable(root, next_period(root))["release_id"]]
    approved.append(approve_unavailable(root, next_period(root))["release_id"])
    released = publish_release(root)
    gap = intervening_months(base["latest_release_id"], released)
    note("the release was published across the approved months",
         gap == approved, f"gap {gap}, approved {approved}")

    facts = _facts(root, released)
    note("its comparison names the most recent earlier published release",
         facts.get("comparison_release_id") == base["latest_release_id"],
         f"{facts.get('comparison_release_id')} "
         f"(expected {base['latest_release_id']})")
    note("its comparison names every intervening month",
         facts.get("unavailable_release_ids") == approved,
         str(facts.get("unavailable_release_ids")))
    note("it is reported as nonconsecutive, not month over month",
         facts.get("overall_direction") == "nonconsecutive",
         str(facts.get("overall_direction")))
    note("the absent months keep their calendar positions",
         _no_observations(root, approved)
         and all(month not in published_ids(root) for month in approved),
         ", ".join(approved))
    note("the trend is unavailable across the gap",
         not _q1_window_complete(root, released),
         f"window ending {released}")
    return _finish(root, note, base, approved=approved, published=[released])


def build_combined(root: Path, note: Recorder) -> dict:
    """H — a release, registry growth and a calendar transition together."""
    base = _snapshot(root)
    _reconciles(root, note, "before")
    published = [publish_release(root)]
    approved = [approve_unavailable(root, next_period(root))["release_id"]]
    published.append(publish_release(root))
    approved += _approve_until_year_turns(root, note)
    published.append(publish_release(root))
    note("the final release is in a later calendar year than the first",
         int(published[-1][:4]) > int(base["latest_release_id"][:4]),
         f"{base['latest_release_id']} -> {published[-1]}")
    note("releases and reviewed absences alternate without overlapping",
         not (set(published) & set(approved)),
         f"published {published}, approved {approved}")
    return _finish(root, note, base, approved=approved, published=published)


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
    key: str
    title: str
    scenario: str
    mutate: Callable[[Path, dict], None]
    expect: tuple[str, ...]
    selection: tuple[str, ...]


_BRITTLE_HEADER = '''"""Injected by scripts.verify_forward_compatibility.

A deliberately release-dependent test, written into a throwaway tree to
prove that the forward-compatibility run fails when one exists. It is
never committed and never runs in the repository.
"""
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MARKER = json.loads((ROOT / ".dmi-synthetic-tree").read_text())
BASE = MARKER["baseline"]


def load(relative):
    return json.loads((ROOT / relative).read_text())

'''


def _inject(root: Path, body: str) -> None:
    (require_synthetic(root) / "tests" / "test_zz_brittle.py").write_text(
        _BRITTLE_HEADER + body)


def _mutate_assumes_latest(root: Path, built: dict) -> None:
    _inject(root, '''
class TestAssumesTheOriginalLatestRelease(unittest.TestCase):
    def test_the_latest_release_is_the_one_i_remember(self):
        self.assertEqual(
            load("data/outputs/latest.json")["current_release_id"],
            BASE["latest_release_id"])
''')


def _mutate_assumes_count(root: Path, built: dict) -> None:
    _inject(root, '''
class TestAssumesTheOriginalObservationCount(unittest.TestCase):
    def test_the_series_holds_the_count_i_remember(self):
        series = load("data/outputs/published/dmi_timeseries.json")
        self.assertEqual(len(series["observations"]), BASE["observations"])
''')


def _mutate_requires_one_entry(root: Path, built: dict) -> None:
    _inject(root, '''
class TestRequiresExactlyOneRegistryEntry(unittest.TestCase):
    def test_the_registry_holds_exactly_one_entry(self):
        registry = load("registry/unavailable_periods.json")
        self.assertEqual(len(registry["periods"]), 1)
''')


def _mutate_requires_still_isolated(root: Path, built: dict) -> None:
    _inject(root, '''
import shutil

@unittest.skipIf(shutil.which("node") is None, "node is required")
class TestRequiresAFormerlyIsolatedPointToStayIsolated(unittest.TestCase):
    """The PR #47 failure, reproduced on purpose."""

    def test_the_old_latest_month_is_still_an_isolated_point(self):
        from tests.test_dashboard_calendar import _Runtime

        js = _Runtime()
        try:
            series = load("data/outputs/published/dmi_timeseries.json")
            built = js.call("dmiBuildChartSeries", series, ["Q1"])
            radii = js.call("dmiIsolatedPointRadii",
                            built["datasets"][0]["data"], 7)
            marked = [p for p, r in zip(built["labels"], radii) if r]
            self.assertEqual(marked, [BASE["latest_release_id"]])
        finally:
            js.close()
''')


def _mutate_missing_month(root: Path, built: dict) -> None:
    require_synthetic(root)
    path = Path(root) / sr.TIMESERIES
    series = sr.load(path)
    victim = built["latest_release_id"]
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
            break
    sr.write_json(path, series)


def _mutate_wrong_comparison(root: Path, built: dict) -> None:
    require_synthetic(root)
    path = Path(root) / sr.MANIFEST
    manifest = sr.load(path)
    newest = max(manifest["releases"], key=lambda r: r["release_id"])
    facts = newest.setdefault("summary_facts", {})
    facts["overall_direction"] = "nonconsecutive"
    facts["comparison_release_id"] = built["baseline"]["published"][0]
    facts.setdefault("comparison_months_elapsed", 2)
    facts.setdefault("unavailable_release_ids",
                     built["baseline"]["reviewed"][:1] or ["1999-01"])
    sr.write_json(path, manifest)


def _mutate_undocumented_gap(root: Path, built: dict) -> None:
    """Publish a month after an absence nobody reviewed."""
    from scripts.unavailable_periods import month_index, release_id_for

    require_synthetic(root)
    skipped = next_period(root)
    publish_release(root, release_id_for(month_index(skipped) + 1))


NEGATIVE_CONTROLS: tuple[NegativeControl, ...] = (
    NegativeControl(
        "assumes-latest-release",
        "A test assuming the original latest release", "C",
        _mutate_assumes_latest,
        ("TestAssumesTheOriginalLatestRelease",),
        ("tests/test_zz_brittle.py",)),
    NegativeControl(
        "assumes-observation-count",
        "A test assuming the original observation count", "C",
        _mutate_assumes_count,
        ("TestAssumesTheOriginalObservationCount",),
        ("tests/test_zz_brittle.py",)),
    NegativeControl(
        "requires-one-registry-entry",
        "A test requiring exactly one registry entry", "F",
        _mutate_requires_one_entry,
        ("TestRequiresExactlyOneRegistryEntry",),
        ("tests/test_zz_brittle.py",)),
    NegativeControl(
        "requires-still-isolated",
        "A chart assertion requiring a formerly isolated observation to "
        "stay isolated after its successor is published", "C",
        _mutate_requires_still_isolated,
        ("TestRequiresAFormerlyIsolatedPointToStayIsolated",),
        ("tests/test_zz_brittle.py",)),
    NegativeControl(
        "missing-published-month",
        "A published month absent from the series", "C",
        _mutate_missing_month,
        ("TestTheTreeAgreesWithItself", "holds no observation for it"),
        (f"{_FORWARD}::TestTheTreeAgreesWithItself",
         f"{_RECONCILE}::TestRepositoryReconciles")),
    NegativeControl(
        "altered-historical-observation",
        "A historical observation altered after publication", "C",
        _mutate_altered_history,
        ("TestPublishedHistoryIsImmutable",
         "published observation(s) changed"),
        (f"{_FORWARD}::TestPublishedHistoryIsImmutable",
         f"{_RECONCILE}::TestRepositoryReconciles",
         f"{_FORWARD}::TestTheTreeAgreesWithItself")),
    NegativeControl(
        "incorrect-comparison-reference",
        "A release naming the wrong comparison reference", "C",
        _mutate_wrong_comparison,
        ("TestComparisonReferencesAreCorrect",),
        (f"{_FORWARD}::TestComparisonReferencesAreCorrect",)),
    NegativeControl(
        "undocumented-intervening-gap",
        "A release published over an absence nobody reviewed", "C",
        _mutate_undocumented_gap,
        ("test_every_published_release_was_eligible_when_it_was_published",),
        (f"{_FORWARD}::TestTheTreeAgreesWithItself",)),
)


# -- execution ----------------------------------------------------------


def _discard(root: Path) -> None:
    """Remove a finished tree. Only ever a tree this module marked."""
    import shutil

    try:
        shutil.rmtree(require_synthetic(root))
    except (NotASyntheticTree, FileNotFoundError):      # pragma: no cover
        pass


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
    """Build a scenario, break it on purpose, and require the break to show."""
    result = ScenarioResult(key=control.key, title=control.title,
                            expects_failure=True)
    started = time.perf_counter()
    root = workspace / f"control-{control.key}"
    try:
        materialise(root, source_root)
        _record_marker(root, scenario=control.scenario,
                       scenario_title=f"negative control: {control.title}")
        built = SCENARIOS[control.scenario].build(root, lambda *a, **k: None)
        control.mutate(root, built)
        suite = run_suite(root, control.selection, python=python)
        result.suite = suite
        failed = suite.failed + suite.errors
        result.checks.append(Check(
            "the mutation is reported", failed > 0,
            f"{failed} failure(s) among {suite.collected} collected"))
        text = "\n".join(suite.failures)
        for needle in control.expect:
            result.checks.append(Check(
                f"the failure names {needle!r}", needle in text,
                (text[:200] + "...") if text else "no failure text"))
        result.checks.append(Check(
            "nothing was skipped instead of failing", suite.skipped == 0,
            f"{suite.skipped} skipped"))
    except Exception as exc:                 # noqa: BLE001
        result.error = f"{type(exc).__name__}: {exc}"
    finally:
        result.duration = time.perf_counter() - started
        if keep is False:
            _discard(root)
    return result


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
        if result.suite.skipped != baseline.suite.skipped:
            problems.append(
                f"{result.key}: {result.suite.skipped} skipped, but the "
                f"untouched state skips {baseline.suite.skipped}")
        if result.suite.collected != baseline.suite.collected:
            problems.append(
                f"{result.key}: {result.suite.collected} collected, but the "
                f"untouched state collects {baseline.suite.collected}")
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
        status = "PASS" if result.ok else "FAIL"
        if result.ok and result.expects_failure:
            status = "CAUGHT"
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
    workspace = Path(args.workspace) if args.workspace \
        else Path(context.name)
    workspace.mkdir(parents=True, exist_ok=True)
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
