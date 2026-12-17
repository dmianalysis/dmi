#!/usr/bin/env python3
"""Invariants that must hold of the published state in any month.

Three consecutive repairs were needed because tests had become dependent
on the published state of one particular month — PR #44 on a schema
version, PR #46 on a calendar gap, PR #47 on an observation count. The
permanent control against a fourth is
``scripts.verify_forward_compatibility``, which copies the repository,
publishes synthetic future releases into the copy, and runs the
repository's own tests against it.

This module is the part of that control which lives in the suite. Every
assertion here is **derived from whatever tree it runs in**: the real
checkout under ``pytest``, and each synthetic tree under the runner.
None names a month, a count, a release date or a registry size, so each
one is as true after the next release as before it — which is the whole
point, and is itself checked, because the runner requires these tests to
pass inside every scenario.

It covers, in order:

* the tree agreeing with itself — reconciliation, publication
  eligibility, reviewed absences;
* comparison references pointing at the release they say they do;
* the chart following the calendar — no bridging, no substitution,
  isolated observations marked;
* the three-month trend being available exactly when the calendar
  supports it;
* reviewed unavailability reading as reviewed rather than as a delay;
* the supported schema versions, against frozen fixtures;
* the simulator's isolation, the runner's coverage, and the mandatory
  CI step that makes all of this run on every pull request.

``docs/engineering/FORWARD_COMPATIBILITY.md`` is the standard these
enforce.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from scripts import synthetic_release as sr
from scripts import verify_forward_compatibility as fc
from scripts.reconcile_timeseries import reconcile_repository
from scripts.schema_versions import (
    RELEASES_SCHEMA_VERSION,
    RELEASES_SCHEMA_VERSIONS_ACCEPTED,
)
from scripts.unavailable_periods import (
    REGISTRY_RELATIVE_PATH,
    gap_problems,
    intervening_months,
    load_registry,
    month_index,
    next_eligible_period,
    release_id_for,
)

#: The tree these tests are running in. Under ``pytest`` in a checkout it
#: is the repository; under the runner it is a synthetic copy. Derived
#: from ``__file__`` so the tests never read across the boundary.
ROOT = Path(__file__).resolve().parents[1]

#: The committed checkout, which is ROOT unless this module is running
#: inside a synthetic tree — where ROOT is the copy and its registry,
#: manifest and series have all legitimately moved.
#:
#: Three tests in this module have now been written against ROOT where
#: they meant this, and each time a scenario caught it. Any assertion
#: about what is *committed* reads CHECKOUT; any assertion about the
#: tree in front of it reads ROOT. TestEveryAssertionReadsTheRightTree
#: keeps the two apart.
CHECKOUT = sr.source_checkout(ROOT)
MANIFEST = ROOT / "data" / "outputs" / "releases.json"
LATEST = ROOT / "data" / "outputs" / "latest.json"
TIMESERIES = ROOT / "data" / "outputs" / "published" / "dmi_timeseries.json"
HEALTH = ROOT / "web" / "health.json"
REGISTRY = ROOT / REGISTRY_RELATIVE_PATH
SCHEMAS = ROOT / "schemas"
FIXTURES = ROOT / "tests" / "fixtures"

QUINTILES = ("Q1", "Q2", "Q3", "Q4", "Q5")
_NODE = shutil.which("node")


def load(path: Path):
    return json.loads(Path(path).read_text())


def manifest_ids() -> list[str]:
    return sorted(r["release_id"] for r in load(MANIFEST)["releases"])


def series() -> dict:
    return load(TIMESERIES)


def observed_periods() -> list[str]:
    return sorted({o["period"] for o in series()["observations"]})


def reviewed_ids() -> set[str]:
    entries, problems = load_registry(REGISTRY)
    assert not problems, f"the tree's registry does not validate: {problems}"
    return set(entries)


# -- the tree agrees with itself ---------------------------------------


class TestTheTreeAgreesWithItself(unittest.TestCase):
    """Whatever month it is, the published documents reconcile."""

    def test_the_tree_reconciles(self):
        self.assertEqual(reconcile_repository(ROOT), [])

    def test_every_published_release_was_eligible_when_it_was_published(self):
        """Each release passes the gate against the ones before it.

        A release published over a calendar gap needs a reviewed entry
        for every month in that gap. Replaying the gate release by
        release catches a published month that was slipped in over an
        undocumented absence, whenever it happened.
        """
        ids = manifest_ids()
        for release_id in ids:
            with self.subTest(release=release_id):
                earlier = {i for i in ids if i < release_id}
                self.assertEqual(
                    gap_problems(release_id, earlier, REGISTRY), [],
                    f"{release_id} would not pass the publication gate")

    def test_the_next_eligible_period_is_the_one_the_gate_permits(self):
        """Derived forward, checked against the gate that decides it."""
        latest = manifest_ids()[-1]
        eligible = next_eligible_period(latest, REGISTRY)
        published = set(manifest_ids())
        self.assertEqual(gap_problems(eligible, published, REGISTRY), [],
                         f"the gate refuses {eligible}")
        for month in intervening_months(latest, eligible):
            with self.subTest(stepped_over=month):
                self.assertIn(month, reviewed_ids())
                self.assertNotEqual(
                    gap_problems(month, published, REGISTRY), [],
                    f"{month} was stepped over but the gate permits it")

    def test_no_reviewed_month_carries_an_observation_or_a_release(self):
        """A reviewed absence is an absence, in both documents."""
        observed, published = set(observed_periods()), set(manifest_ids())
        for release_id in sorted(reviewed_ids()):
            with self.subTest(reviewed=release_id):
                self.assertNotIn(release_id, observed)
                self.assertNotIn(release_id, published)

    def test_every_published_release_carries_exactly_five_observations(self):
        counts = {}
        for observation in series()["observations"]:
            counts.setdefault(observation["period"], set()).add(
                observation["group_id"])
        for release_id in manifest_ids():
            with self.subTest(release=release_id):
                self.assertEqual(sorted(counts.get(release_id, ())),
                                 sorted(QUINTILES))

    def test_the_advertised_counts_agree_with_the_series(self):
        document = series()
        count = len(document["observations"])
        self.assertEqual(document["observations_count"], count)
        self.assertEqual(load(HEALTH)["observations_count"], count)

    def test_the_latest_metadata_names_the_newest_release(self):
        newest = manifest_ids()[-1]
        self.assertEqual(load(LATEST)["current_release_id"], newest)
        self.assertEqual(load(HEALTH)["latest_period"], newest)
        self.assertEqual(series()["end_period"], newest)


class TestComparisonReferencesAreCorrect(unittest.TestCase):
    """Every manifest entry compares itself against the right release.

    §G: a release published after one or more unavailable months reports
    its change since the most recent *earlier published* release, names
    that release, and names every month in between. A release whose
    predecessor is the previous calendar month reports month over month
    and carries none of those fields. Which of the two applies follows
    from the manifest alone, so it is derived here rather than listed.
    """

    def entries(self) -> list[dict]:
        return sorted(load(MANIFEST)["releases"],
                      key=lambda r: r["release_id"])

    def test_each_entry_uses_the_comparison_its_calendar_requires(self):
        ids = manifest_ids()
        for entry in self.entries():
            release_id = entry["release_id"]
            facts = entry.get("summary_facts", {})
            earlier = [i for i in ids if i < release_id]
            with self.subTest(release=release_id):
                if not earlier:
                    self.assertEqual(facts.get("overall_direction"), "no_prior")
                    continue
                prior = earlier[-1]
                gap = intervening_months(prior, release_id)
                if gap:
                    self.assertEqual(facts.get("overall_direction"),
                                     "nonconsecutive")
                    self.assertEqual(facts.get("comparison_release_id"), prior)
                    self.assertEqual(facts.get("comparison_months_elapsed"),
                                     month_index(release_id) - month_index(prior))
                    self.assertEqual(facts.get("unavailable_release_ids"), gap)
                else:
                    self.assertNotEqual(facts.get("overall_direction"),
                                        "nonconsecutive")
                    for field in ("comparison_release_id",
                                  "comparison_months_elapsed",
                                  "unavailable_release_ids"):
                        self.assertNotIn(field, facts)

    def test_no_named_intervening_month_is_published(self):
        published = set(manifest_ids())
        for entry in self.entries():
            for month in entry.get("summary_facts", {}).get(
                    "unavailable_release_ids", ()):
                with self.subTest(release=entry["release_id"], month=month):
                    self.assertNotIn(month, published)

    def test_a_nonconsecutive_summary_names_its_comparison_in_words(self):
        for entry in self.entries():
            facts = entry.get("summary_facts", {})
            if facts.get("overall_direction") != "nonconsecutive":
                continue
            with self.subTest(release=entry["release_id"]):
                self.assertIn("not a monthly change", entry["summary"])
                self.assertNotIn("month over month", entry["summary"].lower())


class TestPublishedHistoryIsImmutable(unittest.TestCase):
    """Historical integrity: a published observation never changes.

    ``tests/fixtures/pre_repair_tree`` is the repository's genuine
    published series at commit ``7ccdd07``. Every observation in it must
    still be in the live series, with identical values: the series grows
    and it does not change.

    Reconciliation cannot see this. Most of those months predate the
    release manifest, and treating a pre-manifest month as something the
    manifest must vouch for is exactly what PR #46 had to undo — so the
    validator deliberately permits them, and nothing compared them to
    anything. A frozen fixture can, and the
    ``altered-historical-observation`` negative control exists because
    nothing did.
    """

    @classmethod
    def setUpClass(cls):
        cls.frozen = load(FIXTURES / "pre_repair_tree" / "data" / "outputs"
                          / "published" / "dmi_timeseries.json")

    def live(self) -> dict:
        return {(o["period"], o["group_id"]): o
                for o in series()["observations"]}

    def test_every_frozen_observation_is_still_published_unchanged(self):
        live = self.live()
        self.assertTrue(self.frozen["observations"], "empty fixture")
        absent, altered = [], []
        for observation in self.frozen["observations"]:
            key = (observation["period"], observation["group_id"])
            if key not in live:
                absent.append(key)
            elif live[key] != observation:
                altered.append(
                    f"{key}: {observation} became {live[key]}")
        self.assertEqual(absent, [], "published observations have gone")
        self.assertEqual(altered[:5], [],
                         f"{len(altered)} published observation(s) changed")

    def test_the_series_only_ever_grew(self):
        live = self.live()
        self.assertGreaterEqual(len(live), len(self.frozen["observations"]))
        self.assertLessEqual(self.frozen["start_period"],
                             series()["start_period"])

    def test_the_frozen_tree_itself_is_not_the_live_series(self):
        """A fixture that became a copy of the present proves nothing."""
        self.assertNotEqual(len(self.frozen["observations"]),
                            len(series()["observations"]),
                            "the frozen tree has been regenerated from "
                            "data/outputs; it must be taken verbatim from "
                            "7ccdd07 and left alone")


# -- the chart and the trend follow the calendar -----------------------


@unittest.skipIf(_NODE is None, "node is required to execute the dashboard "
                                "logic; install Node.js (CI pins it with "
                                "actions/setup-node)")
class _DashboardTest(unittest.TestCase):
    """Runs the dashboard's own logic over the tree's own documents.

    The runtime, the extraction and the exports all come from
    ``tests/test_dashboard_calendar.py``: a second harness would be a
    second thing to keep in step with the page.
    """

    @classmethod
    def setUpClass(cls):
        from tests.test_dashboard_calendar import _Runtime

        cls.js = _Runtime()

    @classmethod
    def tearDownClass(cls):
        cls.js.close()


class TestTheChartFollowsTheCalendar(_DashboardTest):

    def chart(self) -> dict:
        return self.js.call("dmiBuildChartSeries", series(), list(QUINTILES))

    def test_the_axis_is_a_complete_calendar_range(self):
        built = self.chart()
        expected = [release_id_for(i) for i in range(
            month_index(built["startPeriod"]),
            month_index(built["endPeriod"]) + 1)]
        self.assertEqual(built["labels"], expected)

    def test_every_absent_month_is_null_in_every_series(self):
        """§G: no interpolation, no zero substitution, no bridging."""
        built = self.chart()
        absent = set(built["missingPeriods"])
        self.assertEqual(absent,
                         set(built["labels"]) - set(observed_periods()))
        for dataset in built["datasets"]:
            self.assertFalse(dataset["spanGaps"])
            for period, value in zip(built["labels"], dataset["data"]):
                if period in absent:
                    with self.subTest(group=dataset["label"], period=period):
                        self.assertIsNone(value)

    def test_the_present_months_carry_their_published_values(self):
        built = self.chart()
        published = {(o["period"], o["group_id"]): o["dmi"]
                     for o in series()["observations"]}
        for dataset in built["datasets"]:
            for period, value in zip(built["labels"], dataset["data"]):
                if value is not None:
                    self.assertEqual(
                        value, published[(period, dataset["label"])])

    def test_a_marker_appears_at_exactly_the_isolated_months(self):
        """An observation with no neighbour either side, and no other.

        The rule is spelled out here from the calendar, independently of
        the implementation, and then applied to whatever the series
        holds — so publishing the month after an isolated one must move
        the marker, and publishing anywhere else must not.
        """
        built = self.chart()
        radius = self.js.call("dmiIsolatedPointRadii",
                              built["datasets"][0]["data"], 7)
        observed = set(observed_periods())
        expected = set()
        for period in observed:
            index = month_index(period)
            if (release_id_for(index - 1) not in observed
                    and release_id_for(index + 1) not in observed):
                expected.add(period)
        marked = {period for period, size in zip(built["labels"], radius)
                  if size}
        self.assertEqual(marked, expected)
        for period, size in zip(built["labels"], radius):
            if period not in observed:
                with self.subTest(period=period):
                    self.assertEqual(size, 0, "an absent month is not a point")


class TestTheTrendFollowsCalendarContinuity(_DashboardTest):
    """§D/§G: the three-month trend is available exactly when the
    calendar supports it, and its arithmetic is unchanged.

    Four consecutive Q1 observations ending at the reference period.
    Whether the published series happens to have them is derived here,
    never assumed: in a month with a recent gap the trend is refused,
    and once four consecutive months exist it must appear, with the same
    +/-0.1 thresholds as before.
    """

    def context(self) -> dict:
        newest = manifest_ids()[-1]
        release = load(ROOT / "data" / "outputs" / f"dmi_release_{newest}.json")
        return self.js.call("dmiHistoricalContext", release, series(), "Q1")

    def q1_by_period(self) -> dict:
        return {o["period"]: o["dmi"] for o in series()["observations"]
                if o["group_id"] == "Q1"}

    def window(self) -> list[str]:
        newest = month_index(manifest_ids()[-1])
        return [release_id_for(newest - 3 + offset) for offset in range(4)]

    def test_availability_matches_the_calendar(self):
        values = self.q1_by_period()
        complete = all(period in values for period in self.window())
        trend = self.context()["trend"]
        self.assertEqual(trend["available"], complete,
                         f"window {self.window()}, available "
                         f"{trend['available']}, complete {complete}")

    def test_the_trend_says_what_the_window_supports(self):
        """Whichever side of the gap this tree is on, one of two things.

        Both branches assert; neither skips. A tree with an incomplete
        window must name the months it lacks and refuse to read the
        refusal as stability. A tree whose window is complete must show
        the same arithmetic and the same thresholds as before.
        """
        values = self.q1_by_period()
        window = self.window()
        missing = [period for period in window if period not in values]
        trend = self.context()["trend"]
        if missing:
            self.assertFalse(trend["available"])
            self.assertEqual(trend["missingPeriods"], missing)
            self.assertEqual(trend["requiredPeriods"], window)
            self.assertIn("not a reading of zero change", trend["reason"])
            return
        self.assertTrue(trend["available"])
        values_in_window = [values[period] for period in window]
        delta = ((values_in_window[2] + values_in_window[3]) / 2
                 - (values_in_window[0] + values_in_window[1]) / 2)
        self.assertAlmostEqual(trend["delta"], delta, places=12)
        self.assertEqual(trend["direction"],
                         "decreasing" if delta < -0.1
                         else "increasing" if delta > 0.1 else "stable")


class TestReviewedUnavailabilityIsNotADelay(_DashboardTest):
    """§A: a reviewed month must not read as a late release.

    Applied to every month the tree's registry covers, by asking the
    page what it would say in the month that one was pending. Nothing
    here depends on which months those are.
    """

    def freshness(self, latest: str, today: str) -> dict:
        return self.js.call("dmiFreshness", {
            "latestPeriod": latest,
            "todayPeriod": today,
            "registry": load(REGISTRY),
            "registryStatus": "ok",
        })

    def test_each_reviewed_month_reads_as_reviewed_while_pending(self):
        reviewed = sorted(reviewed_ids())
        self.assertTrue(reviewed, "the tree's registry covers no month")
        for release_id in reviewed:
            with self.subTest(reviewed=release_id):
                # A month counts as pending once the calendar has moved
                # past it, so the month after it is "today".
                index = month_index(release_id)
                result = self.freshness(release_id_for(index - 1),
                                        release_id_for(index + 1))
                self.assertEqual(result["pendingPeriods"], [release_id])
                self.assertEqual(result["documentedPending"], [release_id])
                self.assertEqual(result["undocumentedPending"], [])
                self.assertEqual(result["status"], "documented_gap")
                self.assertFalse(result["stale"])
                self.assertIn("reviewed exception", result["detail"])

    def test_an_unreviewed_pending_month_is_never_called_approved(self):
        """The other side of the rule, on a month nobody has reviewed."""
        reviewed = reviewed_ids()
        index = month_index(manifest_ids()[-1]) + 1
        while release_id_for(index) in reviewed:
            index += 1
        pending = release_id_for(index)
        result = self.freshness(release_id_for(index - 1),
                                release_id_for(index + 1))
        self.assertEqual(result["undocumentedPending"], [pending])
        self.assertEqual(result["documentedPending"], [])
        self.assertIn("not an approved exception", result["detail"])


# -- schema compatibility ----------------------------------------------


class TestSupportedSchemaVersions(unittest.TestCase):
    """§I: the versions the repository says it accepts, and no others.

    Exercised against the frozen 3.0.0 manifests from PR #44 and against
    whatever the tree publishes now. No future version is invented, and
    no historical manifest is required to equal the current writer
    version — that requirement is exactly what PR #44 had to undo.
    """

    @classmethod
    def setUpClass(cls):
        cls.validator = Draft202012Validator(
            load(SCHEMAS / "releases.schema.json"))

    def test_the_live_manifests_declare_an_accepted_version(self):
        for path in (MANIFEST, LATEST):
            with self.subTest(document=path.name):
                self.assertIn(load(path)["schema_version"],
                              RELEASES_SCHEMA_VERSIONS_ACCEPTED)

    def test_every_accepted_version_still_validates_from_a_fixture(self):
        frozen = {
            "3.0.0": (FIXTURES / "releases_v3_0_0_through_2026-09.json",
                      FIXTURES / "latest_v3_0_0_through_2026-09.json"),
        }
        for version, paths in frozen.items():
            for path in paths:
                with self.subTest(version=version, document=path.name):
                    document = load(path)
                    self.assertEqual(document["schema_version"], version)
                    self.assertEqual(
                        sorted(self.validator.iter_errors(document),
                               key=lambda e: list(e.absolute_path)), [])

    def test_the_accepted_set_contains_the_version_now_written(self):
        self.assertIn(RELEASES_SCHEMA_VERSION,
                      RELEASES_SCHEMA_VERSIONS_ACCEPTED)

    def test_what_the_tree_publishes_validates(self):
        for path in (MANIFEST, LATEST):
            with self.subTest(document=path.name):
                self.assertEqual(
                    sorted(self.validator.iter_errors(load(path)),
                           key=lambda e: list(e.absolute_path)), [])


# -- the framework itself ----------------------------------------------


# -- the scenarios must hold on bases they did not start from ----------
#
# The runner builds every scenario from the same checkout, so passing
# one never makes its result another's starting point. Nothing in a full
# run therefore tests a builder against an already-advanced published
# state — and a review found seven builder failures that way. These
# tests close that: fast, permanent, and run inside pytest without
# starting the runner.

#: Builder-only trees never run the suite inside themselves, so ``.git``
#: can go: the suite's two ``git ls-files`` tests need it, a builder does
#: not, and it is most of the copy. The fixtures stay — scenario I reads
#: the frozen 3.0.0 manifests. A tree that *will* run the suite must
#: keep the default exclusions; see
#: scripts.synthetic_release.materialise.
LIGHT_COPY = tuple(sr.COPY_EXCLUDE) + (".git",)

#: These cases derive their own bases from the tree they run in. Inside
#: a scenario tree that would mean deriving bases on top of an
#: already-advanced base: nine times the work, proving nothing the
#: ordinary run has not already proved, and a simulation nested in a
#: simulation. They run in the ordinary suite — which is a required CI
#: step on both interpreters — and are skipped in a scenario tree.
#:
#: Skipping them there is sound rather than a hole: scenario B is the
#: skip baseline and skips them too, so every scenario's count matches
#: and nothing has quietly stopped running. TestForwardCoverageIsComplete
#: holds that arrangement in place.
INSIDE_A_SCENARIO = bool(os.environ.get(fc.RECURSION_GUARD_VARIABLE))
NOT_INSIDE_A_SCENARIO = unittest.skipIf(
    INSIDE_A_SCENARIO,
    "derives its own bases; runs in the ordinary suite, not inside a "
    "scenario tree (see INSIDE_A_SCENARIO)")


def advance_to_a_december(root: Path) -> str:
    """Publish until the latest release is a December."""
    while not sr.latest_release_id(root).endswith("-12"):
        sr.publish_release(root)
    return f"latest release is {sr.latest_release_id(root)}"


def advance_to_four_consecutive(root: Path) -> str:
    """Publish until four consecutive calendar months end the series."""
    while not fc._q1_window_complete(root, sr.latest_release_id(root)):
        sr.publish_release(root)
    return (f"latest release is {sr.latest_release_id(root)}, with a "
            f"complete trend window")


def review_the_month_after_the_latest(root: Path) -> str:
    """Mark the month immediately after the latest release unavailable."""
    month = sr.next_period(root)
    sr.approve_unavailable(root, month)
    return f"{month} reviewed, nothing published after {sr.latest_release_id(root)}"


def review_the_two_months_after_the_latest(root: Path) -> str:
    first = sr.next_period(root)
    sr.approve_unavailable(root, first)
    second = sr.next_period(root)
    sr.approve_unavailable(root, second)
    return f"{first} and {second} reviewed"


def review_an_unclassified_historical_month(root: Path) -> str:
    """Classify a month the series is missing but the registry does not list.

    Derived, not named: the only such month today is October 2025, and a
    rehearsal of classifying it is the point — two historical entries,
    one of them inside the series rather than after it. It happens in a
    throwaway tree. The real registry is not touched and this decides
    nothing about that month.
    """
    present = {o["period"] for o in
               sr.load(Path(root) / sr.TIMESERIES)["observations"]}
    span = sorted(present)
    missing = [month for month in fc.calendar_months_between(span[0], span[-1])
               if month not in present
               and month not in sr.reviewed_ids(root)]
    if not missing:
        raise unittest.SkipTest("the series has no unclassified gap to use")
    for month in missing:
        sr.approve_unavailable(root, month)
    return (f"{len(sr.reviewed_ids(root))} reviewed entries, including the "
            f"historical {', '.join(missing)}")


#: Each derives a valid published state from whatever the tree holds. No
#: date is named: pinning 2026-12 here would be the same mistake one
#: level up.
ADVANCED_BASES = {
    "a December latest release": advance_to_a_december,
    "four consecutive months": advance_to_four_consecutive,
    "one reviewed month pending": review_the_month_after_the_latest,
    "two reviewed months pending": review_the_two_months_after_the_latest,
    "a classified historical gap": review_an_unclassified_historical_month,
}


class _AdvancedBases(unittest.TestCase):
    """One pristine light copy, cloned per case. See ADVANCED_BASES."""

    @classmethod
    def setUpClass(cls):
        cls._workspace = Path(tempfile.mkdtemp(prefix="dmi-fc-bases-"))
        cls._bases = {}
        for name, derive in ADVANCED_BASES.items():
            tree = sr.materialise(cls._workspace / f"base-{len(cls._bases)}",
                                  exclude=LIGHT_COPY)
            try:
                cls._bases[name] = (tree, derive(tree))
            except unittest.SkipTest as exc:
                cls._bases[name] = (None, str(exc))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls._workspace, ignore_errors=True)

    def clone(self, name: str) -> Path:
        source, description = self._bases[name]
        if source is None:
            self.skipTest(description)
        destination = Path(tempfile.mkdtemp(prefix="dmi-fc-clone-")) / "tree"
        self.addCleanup(shutil.rmtree, destination.parent, ignore_errors=True)
        return sr.materialise(destination, source_root=source,
                              exclude=LIGHT_COPY)


@NOT_INSIDE_A_SCENARIO
class TestEveryScenarioHoldsOnAnAdvancedBase(_AdvancedBases):
    """Every builder, against every derived base.

    All nine, on all of them, because the claim being tested is that no
    builder depends on the state it starts from. Running only the
    combinations a review happened to name would leave the next one to
    be found by the next review.
    """

    def check(self, base: str, key: str) -> None:
        root = self.clone(base)
        failures = []
        fc.SCENARIOS[key].build(
            root, lambda name, ok, detail="":
            failures.append(f"{name} — {detail}") if not ok else None)
        self.assertEqual(
            failures, [],
            f"scenario {key} does not hold on a base with "
            f"{self._bases[base][1]}")


def _attach_scenario_cases() -> None:
    for base in ADVANCED_BASES:
        for key in fc.SCENARIOS:
            slug = base.replace(" ", "_")
            def case(self, base=base, key=key):
                self.check(base, key)
            case.__doc__ = f"Scenario {key} on a base with {base}."
            setattr(TestEveryScenarioHoldsOnAnAdvancedBase,
                    f"test_scenario_{key}_on_{slug}", case)


_attach_scenario_cases()


@NOT_INSIDE_A_SCENARIO
class TestTheDerivedBasesAreValid(_AdvancedBases):
    """A base that is not itself a legal published state proves nothing."""

    def test_each_base_reconciles(self):
        for name in ADVANCED_BASES:
            with self.subTest(base=name):
                root = self.clone(name)
                self.assertEqual(reconcile_repository(root), [],
                                 f"the {name!r} base does not reconcile")

    def test_each_base_differs_from_the_checkout(self):
        """A base that did not actually advance would test nothing."""
        here = (sr.latest_release_id(ROOT), sorted(sr.reviewed_ids(ROOT)),
                sr.observation_count(ROOT))
        for name in ADVANCED_BASES:
            with self.subTest(base=name):
                root = self.clone(name)
                there = (sr.latest_release_id(root),
                         sorted(sr.reviewed_ids(root)),
                         sr.observation_count(root))
                self.assertNotEqual(here, there, f"{name} changed nothing")

    def test_no_base_names_a_date(self):
        """The derivations must not encode today's calendar.

        What made the scenarios wrong was an assumption about the
        published state. A test written to catch that must not carry the
        same assumption, so no derivation may contain a literal period.
        """
        import inspect
        for name, derive in ADVANCED_BASES.items():
            with self.subTest(base=name):
                source = inspect.getsource(derive)
                self.assertNotRegex(
                    source, r"[\"']\d{4}-(0[1-9]|1[0-2])[\"']",
                    f"{derive.__name__} names a reference period")


class TestTheSimulatorIsIsolated(unittest.TestCase):
    """Nothing here may reach the repository, the network or a secret."""

    def test_the_checkout_this_came_from_carries_no_marker(self):
        """A real checkout is never marked, so it can never be written.

        Inside a scenario tree the marker records the checkout it was
        copied from; that checkout is the one that must be unmarked. Run
        in the repository, the marker is absent and the check is about
        the repository itself.
        """
        # ROOT on purpose: the question is whether *this* tree is a
        # copy, which is the one thing CHECKOUT cannot answer.
        marker = ROOT / sr.MARKER_NAME
        source = (Path(json.loads(marker.read_text())["source_root"])
                  if marker.is_file() else ROOT)
        self.assertFalse((source / sr.MARKER_NAME).exists(),
                         f"{source} is marked synthetic")
        with self.assertRaises(sr.NotASyntheticTree):
            sr.require_synthetic(source)

    def test_a_tree_is_writable_only_once_it_is_marked(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "tree"
            tree.mkdir()
            with self.assertRaises(sr.NotASyntheticTree):
                sr.require_synthetic(tree)
            (tree / sr.MARKER_NAME).write_text("{}")
            self.assertEqual(sr.require_synthetic(tree), tree.resolve())

    def test_neither_module_opens_the_network_or_reads_a_credential(self):
        forbidden = ("requests", "urllib.request", "urlopen", "http.client",
                     "socket", "BLS_API_KEY", "DEPLOY_KEY", "GITHUB_TOKEN",
                     "paramiko", "rsync", "ssh")
        for module in (sr, fc):
            source = Path(module.__file__).read_text()
            body = "\n".join(line for line in source.splitlines()
                             if not line.strip().startswith("#"))
            for needle in forbidden:
                with self.subTest(module=Path(module.__file__).name,
                                  needle=needle):
                    self.assertNotIn(needle, body)

    def test_the_runner_dispatches_no_workflow_and_prepares_no_live_data(self):
        source = Path(fc.__file__).read_text()
        for needle in ("workflow_dispatch", "gh pr", "gh workflow", "gh api",
                       "deploy_production", "prepare_monthly", "fetch_bls",
                       "--production"):
            with self.subTest(needle=needle):
                self.assertNotIn(needle, source)

    def test_the_child_environment_carries_no_credentials(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "tree"
            tree.mkdir()
            (tree / sr.MARKER_NAME).write_text("{}")
            env = sr._child_env(tree)
        for name in env:
            with self.subTest(variable=name):
                self.assertNotIn("KEY", name.upper().replace("PATHEXT", ""))
                self.assertNotIn("TOKEN", name.upper())
                self.assertNotIn("SECRET", name.upper())


class TestAFailureCannotSkipTheIntegrityCheck(unittest.TestCase):
    """§7: the checkout is verified even when a scenario blows up.

    ``run_scenario`` reports an exception as a failed result instead of
    propagating it, so the run always reaches the after-hash and always
    cleans up. A scenario that raised halfway through a mutation is
    exactly the case where leaving the checkout unverified would matter.
    """

    def test_a_raising_scenario_is_reported_and_its_tree_removed(self):
        import tempfile

        def explode(root, note):
            note("got as far as the tree", True, str(root))
            raise RuntimeError("deliberate failure inside a scenario")

        broken = fc.Scenario("Z", "deliberately broken", "test only",
                             explode, (f"{Path(__file__).name}::nothing",))
        with tempfile.TemporaryDirectory() as tmp:
            with unittest.mock.patch.dict(fc.SCENARIOS, {"Z": broken}):
                result = fc.run_scenario("Z", Path(tmp))
            self.assertFalse(result.ok)
            self.assertIn("deliberate failure", result.error)
            self.assertEqual([c.name for c in result.checks],
                             ["got as far as the tree"])
            self.assertEqual(list(Path(tmp).iterdir()), [],
                             "the tree was left behind")

    def test_the_integrity_hash_covers_the_published_areas(self):
        checkout = CHECKOUT
        hashed = sr.tree_fingerprint(checkout)
        for relative in ("data/outputs/releases.json",
                         "data/outputs/published/dmi_timeseries.json",
                         "web/health.json", "deploy/health.json",
                         REGISTRY_RELATIVE_PATH.as_posix(),
                         ".github/workflows/pr_ci.yml"):
            with self.subTest(path=relative):
                self.assertIn(relative, hashed)

    def test_a_single_changed_byte_is_visible_to_it(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "t"
            (tree / "data").mkdir(parents=True)
            target = tree / "data" / "x.json"
            target.write_text("{}")
            before = sr.tree_fingerprint(tree)
            target.write_text("{ }")
            self.assertNotEqual(before, sr.tree_fingerprint(tree))


class TestTheRunnerCannotPassVacuously(unittest.TestCase):
    """§5: absence is never evidence.

    A scenario must not be satisfied by a suite that collected nothing,
    by a required test that was never collected, or by one that skipped.
    """

    def result(self, **counts) -> fc.SuiteResult:
        counts.setdefault("returncode", fc.PYTEST_ALL_PASSED)
        return fc.SuiteResult(**counts)

    def test_a_suite_that_collected_nothing_is_not_a_pass(self):
        self.assertFalse(self.result(collected=0, passed=0).ok)
        self.assertTrue(self.result(collected=1, passed=1).ok)

    def test_a_failure_or_an_error_is_not_a_pass(self):
        self.assertFalse(self.result(collected=2, passed=1, failed=1).ok)
        self.assertFalse(self.result(collected=2, passed=1, errors=1).ok)

    def test_a_green_report_from_a_crashed_run_is_not_a_pass(self):
        """The finding this rule exists for.

        pytest can die after writing a report whose every testcase
        element passed — an internal error (3), an interruption (2), a
        usage error (4), or nothing collected (5). Reading the report
        alone called all of those a pass.
        """
        for returncode in (2, 3, 4, 5, None):
            with self.subTest(returncode=returncode):
                suite = fc.SuiteResult(collected=9, passed=9,
                                       returncode=returncode)
                self.assertFalse(suite.ok, suite.status_text)
        self.assertTrue(fc.SuiteResult(collected=9, passed=9,
                                       returncode=0).ok)

    def test_a_run_and_a_report_that_disagree_are_rejected(self):
        """Either direction: a green report from exit 1, or the reverse."""
        import xml.etree.ElementTree as ElementTree

        green = ElementTree.fromstring(
            '<testsuites><testsuite>'
            '<testcase classname="tests.t.C" name="test_x"/>'
            '</testsuite></testsuites>')
        said_failed = fc.read_report(
            green, fc.SuiteResult(returncode=fc.PYTEST_TESTS_FAILED))
        self.assertFalse(said_failed.ok)
        self.assertTrue(any("disagree" in f for f in said_failed.failures),
                        said_failed.failures)

        red = ElementTree.fromstring(
            '<testsuites><testsuite><testcase classname="tests.t.C" '
            'name="test_x"><failure message="no">no</failure></testcase>'
            '</testsuite></testsuites>')
        said_passed = fc.read_report(
            red, fc.SuiteResult(returncode=fc.PYTEST_ALL_PASSED))
        self.assertFalse(said_passed.ok)
        self.assertTrue(any("disagree" in f for f in said_passed.failures),
                        said_passed.failures)

    def test_every_pytest_exit_status_has_a_name_in_the_report(self):
        for returncode in range(6):
            with self.subTest(returncode=returncode):
                self.assertIn(str(returncode),
                              fc.SuiteResult(returncode=returncode).status_text)
                self.assertNotIn("unknown",
                                 fc.SuiteResult(returncode=returncode).status_text)

    def test_a_required_test_that_did_not_run_fails(self):
        suite = self.result(collected=1, passed=1)
        suite.outcomes = {"tests.test_x.TestA::test_one": "passed"}
        checks = fc.required_test_checks(
            suite, ("tests/test_x.py::TestA::test_one",
                    "tests/test_x.py::TestA::test_missing",
                    "tests/test_y.py::*"))
        self.assertEqual([c.ok for c in checks], [True, False, False])
        self.assertIn("not collected", checks[1].detail)
        self.assertIn("none collected", checks[2].detail)

    def test_a_required_test_that_skipped_fails(self):
        suite = self.result(collected=2, passed=1, skipped=1)
        suite.outcomes = {"tests.test_x.TestA::test_one": "passed",
                          "tests.test_x.TestA::test_two": "skipped"}
        checks = fc.required_test_checks(suite, ("tests/test_x.py::TestA::*",))
        self.assertFalse(checks[0].ok)
        self.assertIn("skipped", checks[0].detail)

    def test_a_whole_module_requirement_matches_every_class_in_it(self):
        suite = self.result(collected=2, passed=2)
        suite.outcomes = {"tests.test_x.TestA::test_one": "passed",
                          "tests.test_x.TestB::test_two": "passed"}
        checks = fc.required_test_checks(suite, ("tests/test_x.py::*",))
        self.assertTrue(checks[0].ok)
        self.assertIn("2 case(s)", checks[0].detail)

    def test_a_module_requirement_does_not_match_a_similarly_named_one(self):
        suite = self.result(collected=1, passed=1)
        suite.outcomes = {"tests.test_xyz.TestA::test_one": "passed"}
        checks = fc.required_test_checks(suite, ("tests/test_x.py::*",))
        self.assertFalse(checks[0].ok)

    def test_a_scenario_that_skips_more_than_the_baseline_fails(self):
        baseline = fc.ScenarioResult(key="B", title="b")
        baseline.suite = self.result(collected=100, passed=95, skipped=5)
        moved = fc.ScenarioResult(key="C", title="c")
        moved.suite = self.result(collected=100, passed=93, skipped=7)
        shrunk = fc.ScenarioResult(key="D", title="d")
        shrunk.suite = self.result(collected=90, passed=85, skipped=5)
        same = fc.ScenarioResult(key="E", title="e")
        same.suite = self.result(collected=100, passed=95, skipped=5)
        problems = fc.skip_baseline_problems([baseline, moved, shrunk, same])
        self.assertEqual(len(problems), 2, problems)
        self.assertTrue(any(p.startswith("C:") for p in problems))
        self.assertTrue(any(p.startswith("D:") for p in problems))

    def control(self, **kwargs) -> fc.NegativeControl:
        kwargs.setdefault("kind", "mutation")
        kwargs.setdefault("scenario", "B")
        kwargs.setdefault("selection", ("tests",))
        kwargs.setdefault("mutate", lambda root, built: None)
        return fc.NegativeControl(key="probe", title="probe", **kwargs)

    def suite(self, outcomes: dict, returncode: int, **extra):
        counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
        for outcome in outcomes.values():
            counts["passed" if outcome == "passed"
                   else "failed" if outcome == "failure"
                   else "errors" if outcome == "error"
                   else "skipped"] += 1
        return fc.SuiteResult(collected=len(outcomes), returncode=returncode,
                              outcomes=dict(outcomes), **counts, **extra)

    NODE = "tests.test_x.TestA::test_the_thing"

    def test_a_break_that_changes_nothing_is_rejected(self):
        """The case the whole mechanism rests on.

        If the mutation has no effect, the suite is green both times and
        the control must fail — otherwise a control that stopped
        breaking anything would keep reporting CAUGHT for ever. Verified
        end to end during review against a real tree; pinned here so it
        costs nothing to keep verifying.
        """
        green = self.suite({self.NODE: "passed"}, fc.PYTEST_ALL_PASSED)
        checks = fc.control_checks(
            self.control(expect_failing=(self.NODE,)), green, green)
        failed = [c.name for c in checks if not c.ok]
        self.assertIn("pytest reports failing tests, not an error", failed)
        self.assertIn("test_the_thing fails", failed)

    def test_a_break_that_works_is_accepted(self):
        before = self.suite({self.NODE: "passed"}, fc.PYTEST_ALL_PASSED)
        after = self.suite({self.NODE: "failure"}, fc.PYTEST_TESTS_FAILED,
                           failures=["the thing is wrong"])
        checks = fc.control_checks(
            self.control(expect_failing=(self.NODE,),
                         expect_message=("the thing is wrong",)),
            before, after)
        self.assertEqual([c.name for c in checks if not c.ok], [])

    def test_a_named_test_that_was_already_failing_is_rejected(self):
        """Red before and red after is not a demonstration either."""
        red = self.suite({self.NODE: "failure"}, fc.PYTEST_TESTS_FAILED)
        checks = fc.control_checks(
            self.control(expect_failing=(self.NODE,)), red, red)
        self.assertIn("before the break, the assertion under test passes",
                      [c.name for c in checks if not c.ok])

    def test_a_crash_is_not_a_caught_failure(self):
        before = self.suite({self.NODE: "passed"}, fc.PYTEST_ALL_PASSED)
        for returncode in (2, 3, 4, 5):
            with self.subTest(returncode=returncode):
                after = self.suite({self.NODE: "failure"}, returncode)
                self.assertIn(
                    "pytest reports failing tests, not an error",
                    [c.name for c in fc.control_checks(
                        self.control(expect_failing=(self.NODE,)),
                        before, after) if not c.ok])

    def test_collateral_damage_is_rejected(self):
        other = "tests.test_x.TestA::test_something_else"
        before = self.suite({self.NODE: "passed", other: "passed"},
                            fc.PYTEST_ALL_PASSED)
        after = self.suite({self.NODE: "failure", other: "error"},
                           fc.PYTEST_TESTS_FAILED)
        self.assertIn("nothing else failed or errored",
                      [c.name for c in fc.control_checks(
                          self.control(expect_failing=(self.NODE,)),
                          before, after) if not c.ok])

    def test_a_named_test_that_vanished_is_rejected(self):
        before = self.suite({self.NODE: "passed"}, fc.PYTEST_ALL_PASSED)
        after = self.suite({"tests.test_x.TestA::test_other": "failure"},
                           fc.PYTEST_TESTS_FAILED)
        failed = [c.name for c in fc.control_checks(
            self.control(expect_failing=(self.NODE,)), before, after)
            if not c.ok]
        self.assertIn("test_the_thing fails", failed)
        self.assertIn("nothing else failed or errored", failed)

    def test_a_skip_in_place_of_a_failure_is_rejected(self):
        before = self.suite({self.NODE: "passed"}, fc.PYTEST_ALL_PASSED)
        after = self.suite({self.NODE: "skipped"}, fc.PYTEST_ALL_PASSED)
        failed = [c.name for c in fc.control_checks(
            self.control(expect_failing=(self.NODE,)), before, after)
            if not c.ok]
        self.assertIn("nothing was skipped instead of failing", failed)

    def test_a_negative_control_needs_its_checks_not_just_a_red_suite(self):
        control = fc.ScenarioResult(key="x", title="x", expects_failure=True)
        control.suite = self.result(collected=3, passed=1, failed=2)
        self.assertTrue(control.ok, "a failing suite is the point here")
        control.checks.append(fc.Check("the failure names it", False, ""))
        self.assertFalse(control.ok)


class TestTheWorkspaceIsNeverSomebodyElses(unittest.TestCase):
    """§7: a simulation writes only a directory it created itself.

    `materialise` used to delete whatever stood at the destination. With
    ``--workspace`` pointed at a real directory — which is exactly what
    the flag is for, inspecting a failure — a scenario path that
    happened to collide would have taken someone's data with it. It now
    refuses, and cleanup removes only trees carrying this run's id.

    Every case here builds its own temporary directories. None of them
    touches a real workspace, the repository, or ``--workspace``.
    """

    def workspace(self) -> Path:
        path = Path(tempfile.mkdtemp(prefix="dmi-fc-ws-"))
        self.addCleanup(shutil.rmtree, path, ignore_errors=True)
        return path

    def test_an_existing_directory_is_refused_not_deleted(self):
        workspace = self.workspace()
        theirs = workspace / "scenario-A"
        theirs.mkdir()
        (theirs / "their-work.txt").write_text("not ours")
        with self.assertRaises(sr.UnsafeDestination):
            sr.materialise(theirs, exclude=LIGHT_COPY)
        self.assertEqual((theirs / "their-work.txt").read_text(), "not ours",
                         "a simulation deleted a directory it did not create")

    def test_an_existing_file_is_refused(self):
        workspace = self.workspace()
        target = workspace / "scenario-B"
        target.write_text("a file, not a tree")
        with self.assertRaises(sr.UnsafeDestination):
            sr.materialise(target, exclude=LIGHT_COPY)
        self.assertTrue(target.is_file())

    def test_a_symlinked_destination_is_refused(self):
        workspace = self.workspace()
        elsewhere = self.workspace()
        (elsewhere / "keep.txt").write_text("elsewhere")
        link = workspace / "scenario-C"
        link.symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaises(sr.UnsafeDestination):
            sr.materialise(link, exclude=LIGHT_COPY)
        self.assertEqual((elsewhere / "keep.txt").read_text(), "elsewhere")

    def test_a_destination_inside_the_source_is_refused(self):
        source = sr.materialise(self.workspace() / "src", exclude=LIGHT_COPY)
        with self.assertRaises(sr.UnsafeDestination) as caught:
            sr.materialise(source / "nested", source_root=source,
                           exclude=LIGHT_COPY)
        self.assertIn("overlaps", str(caught.exception))

    def test_a_destination_containing_the_source_is_refused(self):
        workspace = self.workspace()
        source = sr.materialise(workspace / "inner" / "src",
                                exclude=LIGHT_COPY)
        with self.assertRaises(sr.UnsafeDestination):
            sr.materialise(workspace / "inner", source_root=source,
                           exclude=LIGHT_COPY)
        self.assertTrue(source.is_dir(), "the source was destroyed")

    def test_the_source_itself_is_refused(self):
        source = sr.materialise(self.workspace() / "src", exclude=LIGHT_COPY)
        with self.assertRaises(sr.UnsafeDestination):
            sr.materialise(source, source_root=source, exclude=LIGHT_COPY)

    def test_repeated_runs_in_one_workspace_do_not_collide(self):
        """Each invocation gets its own subdirectory under --workspace.

        Refusing an existing path would otherwise make the second run
        against the same workspace fail on every scenario.
        """
        workspace = self.workspace()
        first = workspace / "run-aaaaaaaaaaaa" / "scenario-A"
        second = workspace / "run-bbbbbbbbbbbb" / "scenario-A"
        for path in (first, second):
            sr.materialise(path, exclude=LIGHT_COPY)
        self.assertTrue(first.is_dir() and second.is_dir())
        self.assertNotEqual(first, second)

    def test_cleanup_removes_only_a_tree_this_run_created(self):
        workspace = self.workspace()
        ours = sr.materialise(workspace / "ours", exclude=LIGHT_COPY)
        self.assertTrue(sr.created_by_this_run(ours))

        # A marked tree from some earlier run: writable, but not ours.
        theirs = workspace / "theirs"
        shutil.copytree(ours, theirs, symlinks=True)
        marker = json.loads((theirs / sr.MARKER_NAME).read_text())
        marker["created_by"] = "an-earlier-run"
        (theirs / sr.MARKER_NAME).write_text(json.dumps(marker))
        self.assertFalse(sr.created_by_this_run(theirs))

        fc._discard(theirs)
        self.assertTrue(theirs.is_dir(), "cleanup removed another run's tree")
        fc._discard(ours)
        self.assertFalse(ours.exists())

    def test_cleanup_refuses_an_unmarked_directory(self):
        plain = self.workspace() / "plain"
        plain.mkdir()
        (plain / "keep.txt").write_text("keep")
        fc._discard(plain)
        self.assertTrue((plain / "keep.txt").is_file())

    def test_the_sentinel_survives_a_collision(self):
        """A refused collision must leave the real checkout's state alone."""
        before = sr.tree_fingerprint(CHECKOUT)
        workspace = self.workspace()
        (workspace / "scenario-A").mkdir()
        with self.assertRaises(sr.UnsafeDestination):
            sr.materialise(workspace / "scenario-A", exclude=LIGHT_COPY)
        self.assertEqual(before, sr.tree_fingerprint(CHECKOUT))
        self.assertFalse((CHECKOUT / sr.MARKER_NAME).exists())


class TestTheSimulatedEvidenceIsVisiblySynthetic(unittest.TestCase):
    """A simulated registry entry must not borrow a real one's citations.

    The first version copied ``periods[0]`` and overwrote some fields,
    which put BLS news-release URLs about the 2025 appropriations lapse
    behind a claim about an invented month. In a throwaway tree it hurt
    nobody, but fabricated evidence that looks sourced is not something
    to leave in a generator.
    """

    def tree(self) -> Path:
        path = Path(tempfile.mkdtemp(prefix="dmi-fc-ev-"))
        self.addCleanup(shutil.rmtree, path, ignore_errors=True)
        return sr.materialise(path / "tree", exclude=LIGHT_COPY)

    def test_the_entry_borrows_nothing_from_the_real_registry(self):
        """Compared with the *committed* registry: the only real one.

        A tree this module runs in may already hold synthetic entries,
        whose citations are synthetic too and would make "not one of
        these" trivially false.
        """
        root = self.tree()
        real = {source["url"]
                for entry in load(CHECKOUT / REGISTRY_RELATIVE_PATH)["periods"]
                for source in entry["sources"]}
        entry = sr.approve_unavailable(root, sr.next_period(root))
        self.assertTrue(real, "the committed registry cites nothing to borrow")
        for source in entry["sources"]:
            with self.subTest(url=source["url"]):
                self.assertNotIn(source["url"], real)
                self.assertIn("invalid", source["url"],
                              "a simulated citation must not resolve")

    def test_every_text_field_says_it_is_synthetic(self):
        root = self.tree()
        entry = sr.approve_unavailable(root, sr.next_period(root))
        for field in ("reason", "detail"):
            with self.subTest(field=field):
                self.assertIn("synthetic", entry[field].lower())
        self.assertIn("synthetic", entry["sources"][0]["title"].lower())

    def test_the_entry_satisfies_the_real_registry_contract(self):
        root = self.tree()
        sr.approve_unavailable(root, sr.next_period(root))
        _, problems = load_registry(sr.registry_path(root))
        self.assertEqual(problems, [])

    def test_a_month_is_never_reviewed_twice(self):
        root = self.tree()
        month = sr.next_period(root)
        sr.approve_unavailable(root, month)
        with self.assertRaises(ValueError):
            sr.approve_unavailable(root, month)


class TestEveryAssertionReadsTheRightTree(unittest.TestCase):
    """ROOT is the tree running; CHECKOUT is the tree committed.

    Confusing the two is the single most common mistake in this module —
    three times now, each caught by a scenario rather than by a test.
    The symptom is always the same: an assertion about what is
    *committed* reads ROOT, passes in a checkout, and fails in a
    synthetic tree where the registry, manifest and series have all
    legitimately moved.

    So the distinction is checked here rather than left to care. Any
    statement about committed content must go through CHECKOUT, and the
    classes that make such statements must not name ROOT at all.
    """

    #: Classes whose subject is the committed repository, not the tree.
    ABOUT_THE_COMMITTED_TREE = (
        "TestNoSyntheticArtifactIsCommitted",
        "TestTheSimulatedEvidenceIsVisiblySynthetic",
    )

    def source(self) -> str:
        return Path(__file__).read_text()

    def test_the_two_are_defined_and_different_in_a_synthetic_tree(self):
        self.assertEqual(CHECKOUT, sr.source_checkout(ROOT))
        if (ROOT / sr.MARKER_NAME).is_file():
            self.assertNotEqual(CHECKOUT, ROOT,
                                "inside a synthetic tree these must differ")
        else:
            self.assertEqual(CHECKOUT, ROOT)

    def test_the_committed_tree_is_never_marked_synthetic(self):
        self.assertFalse((CHECKOUT / sr.MARKER_NAME).exists())

    def test_classes_about_committed_content_do_not_name_root(self):
        import ast

        module = ast.parse(self.source())
        classes = {n.name: n for n in ast.walk(module)
                   if isinstance(n, ast.ClassDef)}
        for name in self.ABOUT_THE_COMMITTED_TREE:
            with self.subTest(cls=name):
                self.assertIn(name, classes)
                named = [n.id for n in ast.walk(classes[name])
                         if isinstance(n, ast.Name) and n.id == "ROOT"]
                self.assertEqual(
                    named, [],
                    f"{name} is about what is committed, so it must read "
                    f"CHECKOUT; naming ROOT makes it pass in a checkout and "
                    f"fail in a synthetic tree")

    def test_no_test_asks_the_simulator_to_write_the_tree_it_runs_in(self):
        """``ROOT`` is never an argument to a mutator.

        ``require_synthetic`` would refuse a real checkout, but inside a
        synthetic tree ROOT *is* writable — so a test that passed ROOT
        would quietly publish into the scenario's own tree and corrupt
        whatever that scenario was measuring. The guard is here because
        the guard in synthetic_release cannot catch this one.
        """
        import ast

        mutators = {"approve_unavailable", "publish_release",
                    "write_registry", "rebuild_deploy", "materialise"}
        offenders = []
        for node in ast.walk(ast.parse(self.source())):
            if not isinstance(node, ast.Call):
                continue
            called = getattr(node.func, "attr", None) or \
                getattr(node.func, "id", "")
            if called not in mutators:
                continue
            for argument in node.args:
                if isinstance(argument, ast.Name) and argument.id in (
                        "ROOT", "CHECKOUT"):
                    offenders.append(f"line {node.lineno}: "
                                     f"{called}({argument.id})")
        self.assertEqual(offenders, [], "; ".join(offenders))


class TestForwardCoverageIsComplete(unittest.TestCase):
    """How the coverage is selected, and how it stays selected.

    The runner executes the whole suite inside each scenario tree. That
    is deliberate: a hand-maintained list of "tests that depend on the
    published state" would drift the moment someone wrote a new one. The
    tests below hold the runner to it, so narrowing the selection
    without declaring why fails here.
    """

    def state_dependent_modules(self) -> set:
        found = set()
        for path in sorted((ROOT / "tests").glob("test_*.py")):
            text = path.read_text()
            if any(marker in text for marker in fc.MUTABLE_STATE_MARKERS):
                found.add(path.name)
        return found

    def test_the_runner_runs_the_whole_suite(self):
        self.assertEqual(fc.SUITE_SELECTION, ("tests",))

    def test_every_state_dependent_module_runs_in_every_scenario(self):
        missing = (self.state_dependent_modules()
                   - fc.modules_run_in_scenarios(ROOT)
                   - set(fc.SUITE_EXCLUSIONS))
        self.assertEqual(missing, set(),
                         "these read mutable published state but no scenario "
                         "runs them; add them or declare an exclusion with a "
                         "reason in SUITE_EXCLUSIONS")

    def test_there_is_something_to_select_from(self):
        self.assertGreater(len(self.state_dependent_modules()), 10)
        self.assertGreater(len(fc.modules_run_in_scenarios(ROOT)), 30)

    def test_every_exclusion_names_an_existing_module_and_a_reason(self):
        for name, reason in fc.SUITE_EXCLUSIONS.items():
            with self.subTest(module=name):
                self.assertTrue((ROOT / "tests" / name).is_file(),
                                f"{name} is excluded but does not exist")
                self.assertGreater(len(reason.strip()), 40,
                                   "an exclusion needs a substantive reason")

    def test_every_mandatory_scenario_is_declared(self):
        """The brief's scenarios A to I, each with required test outcomes."""
        self.assertEqual(sorted(fc.SCENARIOS), list("ABCDEFGHI"))
        for key, scenario in fc.SCENARIOS.items():
            with self.subTest(scenario=key):
                self.assertTrue(scenario.title)
                self.assertTrue(scenario.required_tests)
                for node in scenario.required_tests:
                    self.assertTrue(node.startswith("tests/"))
                    self.assertIn("::", node)

    def test_the_required_tests_exist_in_this_suite(self):
        """A scenario cannot pass because its required test vanished."""
        for key, scenario in fc.SCENARIOS.items():
            for node in scenario.required_tests:
                with self.subTest(scenario=key, node=node):
                    path, _, selector = node.partition("::")
                    self.assertTrue((ROOT / path).is_file(), path)
                    named = [part for part in selector.split("::")
                             if part and part != "*"]
                    for part in named:
                        self.assertIn(part, (ROOT / path).read_text(),
                                      f"{path} no longer defines {part}")

    def test_every_control_names_a_test_that_exists(self):
        """A control whose node id matches nothing proves nothing.

        It happened: four controls named their test with a file path
        where JUnit uses a dotted module path, so every expectation read
        "not collected" and the control still reported CAUGHT on the
        strength of the suite being red for other reasons.
        """
        for control in fc.NEGATIVE_CONTROLS:
            for node in control.expect_failing:
                with self.subTest(control=control.key, node=node):
                    module, _, rest = node.partition("::")
                    parts = module.split(".")
                    self.assertEqual(parts[0], "tests", node)
                    if control.kind == "brittle":
                        # The module does not exist in the repository:
                        # the control writes it into a throwaway tree.
                        # Its source is the prepare function's own.
                        import inspect
                        text = inspect.getsource(control.prepare)
                        self.assertEqual(parts[1], "test_zz_brittle", node)
                    else:
                        path = ROOT / "tests" / f"{parts[1]}.py"
                        self.assertTrue(path.is_file(), f"{node}: no {path}")
                        text = path.read_text()
                    self.assertIn(f"class {parts[2]}", text, node)
                    self.assertIn(f"def {rest}", text, node)

    def test_every_control_is_a_before_and_after_demonstration(self):
        for control in fc.NEGATIVE_CONTROLS:
            with self.subTest(control=control.key):
                self.assertIn(control.kind, ("brittle", "mutation"))
                self.assertIn(control.scenario, fc.SCENARIOS)
                self.assertTrue(control.expect_failing,
                                "a control must name the test it breaks")
                if control.kind == "brittle":
                    self.assertIsNotNone(control.prepare)
                    self.assertIsNone(control.mutate)
                else:
                    self.assertIsNone(control.prepare)
                    self.assertIsNotNone(control.mutate)

    def test_the_only_conditional_skip_is_the_advanced_base_sweep(self):
        """One documented skip, and scenario B shares it.

        The advanced-base cases derive their own bases, so they run in
        the ordinary suite and are skipped inside a scenario tree. That
        is sound only because *every* scenario skips them, B included,
        which is what makes the skip-baseline check see no change. If
        some other test ever skipped conditionally on the guard, the
        baseline would stop meaning what it says.
        """
        source = Path(__file__).read_text()
        # Lines that *are* the decorator, not lines that mention it: this
        # test's own prose names it, and a plain substring count reads
        # that as a third use. The same trap caught a workflow check
        # earlier in this branch.
        decorated = [line for line in source.splitlines()
                     if line.strip() == "@NOT_INSIDE_A_SCENARIO"]
        self.assertEqual(len(decorated), 2,
                         "only the two advanced-base classes may skip inside "
                         "a scenario tree")

        # No *other* skip may depend on where the tests are running.
        # A condition that is the same in a checkout and in a scenario
        # tree is harmless — _DashboardTest skips when Node is absent,
        # which is a property of the machine, and CI pins Node so it is
        # false on both sides. A condition that reads the guard is not
        # harmless, because it is false in one tree and true in the
        # other.
        import ast

        offenders = []
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.ClassDef):
                continue
            for decorator in node.decorator_list:
                text = ast.get_source_segment(source, decorator) or ""
                names_the_guard = ("RECURSION_GUARD" in text
                                   or "INSIDE_A_SCENARIO" in text)
                if names_the_guard and text != "NOT_INSIDE_A_SCENARIO":
                    offenders.append(f"{node.name}: @{text}")
        self.assertEqual(
            offenders, [],
            "a skip conditional on the guard, other than "
            f"NOT_INSIDE_A_SCENARIO, moves a scenario's skip count off "
            f"the baseline: {offenders}")

    def test_the_advanced_base_sweep_covers_every_scenario(self):
        cases = {name for name in dir(TestEveryScenarioHoldsOnAnAdvancedBase)
                 if name.startswith("test_scenario_")}
        self.assertEqual(len(cases),
                         len(fc.SCENARIOS) * len(ADVANCED_BASES))
        for key in fc.SCENARIOS:
            with self.subTest(scenario=key):
                self.assertTrue(any(f"_{key}_on_" in name for name in cases))


class TestTheRunnerCannotRecurse(unittest.TestCase):
    """A scenario runs the suite; the suite must not run scenarios."""

    def test_the_runner_marks_its_children(self):
        self.assertTrue(fc.RECURSION_GUARD_VARIABLE)
        self.assertIn(fc.RECURSION_GUARD_VARIABLE,
                      Path(fc.__file__).read_text())

    def test_the_runner_refuses_to_run_inside_itself(self):
        """The guard fires before anything is built, so this costs nothing.

        ``--list`` is deliberately exempt: it prints declarations and
        builds no tree, and the coverage tests call it from inside a
        scenario's own suite.
        """
        environment = dict(os.environ)
        environment[fc.RECURSION_GUARD_VARIABLE] = "1"
        result = subprocess.run(
            [sys.executable, "-m", "scripts.verify_forward_compatibility",
             "--scenario", "B", "--jobs", "1", "--no-negative-controls"],
            cwd=ROOT, env=environment, capture_output=True, text=True,
            timeout=60)
        self.assertEqual(result.returncode, 2)
        self.assertIn("already inside", (result.stdout + result.stderr).lower())
        self.assertNotIn("RESULT", result.stdout)

    def test_no_test_in_the_suite_invokes_the_runner(self):
        """Not even this one: the guard above runs ``--list``, which
        builds nothing, and every other reference is to the module's
        declarations rather than to its entry point."""
        offenders = []
        for path in sorted((ROOT / "tests").glob("test_*.py")):
            for line in path.read_text().splitlines():
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                if "verify_forward_compatibility" in stripped and (
                        '"--scenario' in stripped or "'--scenario" in stripped
                        or "main(" in stripped):
                    offenders.append(f"{path.name}: {stripped}")
        self.assertEqual(offenders, [])


class TestTheWorkflowRequiresForwardCompatibility(unittest.TestCase):
    """§6: mandatory, on both interpreters, with no way past it."""

    @classmethod
    def setUpClass(cls):
        cls.path = ROOT / ".github" / "workflows" / "pr_ci.yml"
        cls.text = cls.path.read_text()
        cls.document = yaml.safe_load(cls.text)

    def step(self) -> dict:
        steps = self.document["jobs"]["verify"]["steps"]
        matching = [s for s in steps if s.get("name") == fc.CI_STEP_NAME]
        self.assertEqual(len(matching), 1,
                         f"expected exactly one {fc.CI_STEP_NAME!r} step")
        return matching[0]

    def test_the_step_is_in_the_verify_job(self):
        self.assertIn("python -m scripts.verify_forward_compatibility",
                      self.step()["run"])

    def test_it_runs_on_both_supported_interpreters(self):
        matrix = self.document["jobs"]["verify"]["strategy"]["matrix"]
        self.assertEqual(matrix["python-version"], ["3.12", "3.13"])

    def test_it_cannot_be_bypassed(self):
        step = self.step()
        self.assertNotIn("continue-on-error", step)
        self.assertNotIn("if", step)
        commands = "\n".join(line for line in step["run"].splitlines()
                             if not line.strip().startswith("#"))
        for forbidden in ("|| true", "|| exit 0", "set +e", "--no-fail",
                          "|| echo", "exit 0"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, commands)

    def test_it_runs_on_every_pull_request_to_main(self):
        triggers = self.document[True] if True in self.document \
            else self.document["on"]
        self.assertEqual(triggers["pull_request"]["branches"], ["main"])

    def test_the_four_required_check_identities_are_unchanged(self):
        self.assertEqual(sorted(self.document["jobs"]), ["portability", "verify"])
        self.assertEqual(
            self.document["jobs"]["portability"]["strategy"]["matrix"]["os"],
            ["macos-latest", "windows-latest"])

    def test_the_workflow_stays_read_only(self):
        self.assertEqual(self.document["permissions"], {"contents": "read"})
        for job in self.document["jobs"].values():
            with self.subTest(job=job.get("runs-on")):
                self.assertNotIn("permissions", job)

    def test_the_step_needs_no_secret(self):
        step = self.step()
        self.assertNotIn("secrets.", json.dumps(step))
        self.assertNotIn("env", step)

    def test_the_step_reports_scenario_by_scenario(self):
        self.assertIn("--summary", self.step()["run"])


class TestTheStandardIsDocumented(unittest.TestCase):
    """§8: the engineering standard exists and says what it must."""

    @classmethod
    def setUpClass(cls):
        cls.path = ROOT / "docs" / "engineering" / "FORWARD_COMPATIBILITY.md"
        cls.text = cls.path.read_text() if cls.path.is_file() else ""

    def test_the_document_exists(self):
        self.assertTrue(self.path.is_file(), f"{self.path} is missing")

    def test_it_covers_each_required_subject(self):
        for heading in ("Historical integrity",
                        "Current-state reconciliation",
                        "Forward compatibility",
                        "frozen historical fixtures",
                        "dynamically derived expectations",
                        "Adding a release-dependent test",
                        "Reproducing a forward-compatibility failure",
                        "A methodological change is not test brittleness",
                        "Simulation is not publication"):
            with self.subTest(heading=heading):
                self.assertIn(heading, self.text)

    def test_it_names_the_command_that_runs_it(self):
        self.assertIn("python -m scripts.verify_forward_compatibility",
                      self.text)

    def test_it_is_reachable_from_the_repository_root(self):
        readme = (ROOT / "README.md").read_text()
        self.assertIn("docs/engineering/FORWARD_COMPATIBILITY.md", readme)


class TestTheSyntheticBuilderMatchesTheRealOne(unittest.TestCase):
    """The simulation must not drift from the writers it stands in for."""

    def test_it_reuses_the_repository_writers(self):
        source = Path(sr.__file__).read_text()
        for authority in ("build_release_summary",
                          "generate_release_note_html",
                          "build_spec_urls",
                          "next_eligible_period",
                          "sync_observation_count",
                          "scripts.prepare_deployment"):
            with self.subTest(authority=authority):
                self.assertIn(authority, source)

    def test_it_computes_no_dmi_of_its_own(self):
        """Synthetic numbers are offsets, never a calculation."""
        source = Path(sr.__file__).read_text()
        for forbidden in ("import numpy", "import pandas", "dmi_calculator",
                          "compute_dmi_release", "log(", "exp("):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, source)

    def test_its_offsets_are_deterministic(self):
        first = [sr._shift(step, index) for step in range(1, 4)
                 for index in range(5)]
        second = [sr._shift(step, index) for step in range(1, 4)
                  for index in range(5)]
        self.assertEqual(first, second)
        self.assertEqual(len(set(first)), len(first), "offsets must differ")


class TestNoSyntheticArtifactIsCommitted(unittest.TestCase):
    """§1: synthetic observations stay ephemeral."""

    def test_the_published_documents_carry_no_simulation_marker(self):
        """Read the committed tree, not whichever copy this is running in.

        A synthetic tree's registry *does* carry a synthetic entry — that
        is the simulation working. The assertion is about what is
        committed, so it resolves the checkout the tree came from. (This
        test pinned ``ROOT`` when it was first written, and four
        scenarios caught it, which is the whole argument for the
        exercise.)
        """
        checkout = CHECKOUT
        for relative in ("data/outputs/releases.json",
                         "data/outputs/latest.json",
                         "data/outputs/published/dmi_timeseries.json",
                         "web/health.json",
                         REGISTRY_RELATIVE_PATH.as_posix()):
            text = (checkout / relative).read_text().lower()
            for marker in ("synthetic", "simulation", "forward-compatibility"):
                with self.subTest(document=relative, marker=marker):
                    self.assertNotIn(marker, text)

    def test_no_marker_file_is_tracked(self):
        checkout = CHECKOUT
        result = subprocess.run(["git", "ls-files", sr.MARKER_NAME],
                                cwd=checkout, capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), "")

    def test_the_marker_is_ignored(self):
        self.assertIn(sr.MARKER_NAME,
                      (CHECKOUT / ".gitignore").read_text())


class TestTheRunnerIsOfflineAndDeterministic(unittest.TestCase):

    def test_it_declares_its_scenarios_without_building_anything(self):
        result = subprocess.run(
            [sys.executable, "-m", "scripts.verify_forward_compatibility",
             "--list"],
            cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for key in fc.SCENARIOS:
            with self.subTest(scenario=key):
                self.assertIn(key, result.stdout)

    def test_it_reads_no_clock_for_a_decision(self):
        """Dates come from the reference period, never from today.

        ``time`` is used for durations in the report, which no assertion
        depends on; nothing selects a period or an expectation from the
        current date.
        """
        tree = ast.parse(Path(fc.__file__).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in (
                    "today", "now", "utcnow", "fromtimestamp"):
                self.fail(f"the runner reads the clock: .{node.attr}")

    def test_the_synthetic_publication_date_follows_the_period(self):
        for release_id in ("2026-11", "2026-12", "2027-01"):
            with self.subTest(release=release_id):
                published = sr._publication_date(release_id)
                self.assertEqual(
                    published[:7],
                    release_id_for(month_index(release_id) + 1))


if __name__ == "__main__":
    unittest.main()
