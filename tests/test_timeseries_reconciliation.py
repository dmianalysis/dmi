#!/usr/bin/env python3
"""The published series reconciled against the release manifest.

January 2026 was published — release artifact, release note, manifest
entry, all on 2026-02-15 — and its five time-series rows were never
written. The omission survived nine subsequent releases because the two
documents described the same releases from two directions and nothing
compared them. ``docs/known-issues/TIMESERIES_CALENDAR_GAPS.md`` has the
root cause.

This module covers the control that now compares them
(``scripts.reconcile_timeseries``) and the repair it would have caught.

Two things it must get right in opposite directions:

  catch     Every release the manifest publishes is in the series, five
            observations, values equal to the baseline release artifact.
            Each deliberate mutation below breaks exactly one of those
            and must be reported.

  permit    Most observations predate the manifest and have no entry
            in it; they are legitimate history. Calendar months are
            absent on purpose — one still unclassified, one a reviewed
            exception. None of that is a defect and none of it may be
            reported as one.

Fixtures, and what is asserted against live data
------------------------------------------------
A scenario that needs *particular* counts, dates or months — the
pre-repair series, the repair itself, the stale health count — runs
against ``tests/fixtures/pre_repair_tree``, the repository's genuine
published documents as they stood immediately before this change. It is
frozen, so the numbers in those tests stay true however the published
series grows. See ``tests/fixtures/README.md``.

What is asserted against the live published documents is only what
stays true across releases: that they reconcile, that every release the
manifest publishes has five observations equal to its baseline
artifact, that the declared and advertised counts agree, that
pre-manifest history is present and unreported, and that every absent
month the registry covers keeps its reviewed classification.

Where a test grows a tree instead, the month it publishes next is
derived from ``scripts.unavailable_periods``, the publication-eligibility
contract, and not from the calendar: see ``next_release_id``.

Every destructive test runs against an isolated copy of a tree. Neither
the repository's published data nor the frozen fixture is ever written,
and nothing here writes the registry or classifies a real month.
Offline: no network, no clock, no environment.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from scripts.compute_dmi import build_release_summary
from scripts.compute_dmi_release import MONTH_NAMES
from scripts.health_endpoints import sync_observation_count
from scripts.reconcile_timeseries import (
    DEPLOY_HEALTH_RELATIVE,
    MANIFEST_RELATIVE,
    QUINTILES,
    REGISTRY_RELATIVE,
    REPO_HEALTH_RELATIVE,
    TIMESERIES_RELATIVE,
    reconcile,
    reconcile_deploy_tree,
    reconcile_repository,
    release_artifact_name,
)
from scripts.unavailable_periods import (
    gap_problems,
    intervening_months,
    load_registry,
    month_index,
    reasons,
    release_id_for,
)

ROOT = Path(__file__).resolve().parents[1]
#: The repository's published documents as they stood immediately before
#: this change: 940 observations across 188 months, January 2026
#: published in the manifest and absent from the series. Frozen; see
#: tests/fixtures/README.md.
PRE_REPAIR_TREE = ROOT / "tests" / "fixtures" / "pre_repair_tree"

#: The month restored by this change, and the release that is its only
#: economic source.
RESTORED = "2026-01"
#: The genuine pre-repair figures, read from the frozen fixture rather
#: than written here, so the fixture and the expectation cannot drift.
PRE_REPAIR_OBSERVATIONS = 940
PRE_REPAIR_MONTHS = 188
RESTORED_OBSERVATIONS = PRE_REPAIR_OBSERVATIONS + len(QUINTILES)
RESTORED_MONTHS = PRE_REPAIR_MONTHS + 1
#: Absent on purpose, and not defects: see the known-issues document.
#: Whether 2025-10 stays unclassified is a reviewer's decision, so no
#: test here requires it to.
UNCLASSIFIED_GAP = "2025-10"
APPROVED_GAP = "2026-10"


def load(path: Path) -> dict:
    return json.loads(path.read_text())


def without(mapping: dict, *fields: str) -> dict:
    """A copy of `mapping` with `fields` removed."""
    return {k: v for k, v in mapping.items() if k not in fields}


def run_updater(tree: "_IsolatedTree", period: str) -> None:
    """The canonical updater, inside an isolated tree. Nothing else."""
    result = subprocess.run(
        [sys.executable, "-m", "scripts.update_timeseries", period],
        cwd=tree.root, capture_output=True, text=True,
        env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"},
    )
    if result.returncode:
        raise AssertionError(
            f"scripts.update_timeseries {period} failed: {result.stderr}")


def repo_timeseries() -> dict:
    return load(ROOT / TIMESERIES_RELATIVE)


def repo_manifest() -> dict:
    return load(ROOT / MANIFEST_RELATIVE)


def release_ids() -> list[str]:
    return [r["release_id"] for r in repo_manifest()["releases"]]


class _IsolatedTree:
    """A copy of the repository's published documents, safe to mutate.

    Only the directories reconciliation reads are copied, so a test
    cannot reach the real published data even by accident.
    """

    def __init__(self, source_root: Path = ROOT) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "tree"
        for relative in ("data/outputs", "registry", "web"):
            source = Path(source_root) / relative
            destination = self.root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(source, destination)

    # -- reading ---------------------------------------------------------
    @property
    def timeseries_path(self) -> Path:
        return self.root / TIMESERIES_RELATIVE

    @property
    def health_path(self) -> Path:
        return self.root / REPO_HEALTH_RELATIVE

    @property
    def manifest_path(self) -> Path:
        return self.root / MANIFEST_RELATIVE

    @property
    def registry_path(self) -> Path:
        return self.root / REGISTRY_RELATIVE

    def timeseries(self) -> dict:
        return load(self.timeseries_path)

    # -- writing ---------------------------------------------------------
    def write_timeseries(self, doc: dict) -> None:
        self.timeseries_path.write_text(json.dumps(doc, indent=2))

    def write_health(self, doc: dict) -> None:
        self.health_path.write_text(json.dumps(doc, indent=2))

    def write_manifest(self, doc: dict) -> None:
        self.manifest_path.write_text(json.dumps(doc, indent=2))

    def write_registry(self, doc: dict) -> None:
        self.registry_path.write_text(json.dumps(doc, indent=2))

    def write_release(self, release_id: str, doc: dict) -> None:
        (self.root / "data/outputs" / release_artifact_name(release_id)
         ).write_text(json.dumps(doc, indent=2))

    def release(self, release_id: str) -> dict:
        return load(self.root / "data/outputs" / release_artifact_name(release_id))

    def mutate_timeseries(self, mutator) -> None:
        """Apply `mutator` to the series' observation list and save.

        The declared count and health's advertised count are kept in
        step, so a test that removes an observation is testing the
        removal rather than the bookkeeping that follows from it.
        """
        doc = self.timeseries()
        doc["observations"] = mutator(doc["observations"])
        doc["observations_count"] = len(doc["observations"])
        self.write_timeseries(doc)
        health = load(self.health_path)
        health["observations_count"] = len(doc["observations"])
        self.write_health(health)

    def reconcile(self) -> list[str]:
        return reconcile(self.root, REPO_HEALTH_RELATIVE)

    def close(self) -> None:
        self._tmp.cleanup()


class _MutationTest(unittest.TestCase):
    """Base class giving each test its own disposable tree."""

    def setUp(self) -> None:
        self.tree = _IsolatedTree()
        self.addCleanup(self.tree.close)

    def assertClean(self) -> None:
        problems = self.tree.reconcile()
        self.assertEqual(problems, [], f"unmutated copy did not reconcile: {problems}")

    def assertCaught(self, *fragments: str) -> list[str]:
        """The mutation is reported, and the report names it."""
        problems = self.tree.reconcile()
        self.assertTrue(problems, "the mutation was not reported")
        joined = "\n".join(problems)
        for fragment in fragments:
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, joined)
        return problems


# -- the repository as it stands ---------------------------------------------


class TestRepositoryReconciles(unittest.TestCase):
    """Positive coverage: the published documents agree."""

    def test_the_repository_reconciles_cleanly(self):
        self.assertEqual(reconcile_repository(ROOT), [])

    def test_january_2026_is_in_the_series(self):
        """The repair itself, asserted from the published documents."""
        observations = [o for o in repo_timeseries()["observations"]
                        if o["period"] == RESTORED]
        self.assertEqual(sorted(o["group_id"] for o in observations),
                         list(QUINTILES))

    def test_every_published_release_is_in_the_series(self):
        periods = {o["period"] for o in repo_timeseries()["observations"]}
        for release_id in release_ids():
            with self.subTest(release=release_id):
                self.assertIn(release_id, periods)

    def test_the_series_declares_its_own_count(self):
        doc = repo_timeseries()
        self.assertEqual(doc["observations_count"], len(doc["observations"]))

    def test_health_advertises_the_same_count(self):
        health = load(ROOT / REPO_HEALTH_RELATIVE)
        self.assertEqual(health["observations_count"],
                         len(repo_timeseries()["observations"]))

    def test_no_duplicate_observations(self):
        keys = [(o["period"], o["group_id"])
                for o in repo_timeseries()["observations"]]
        self.assertEqual(len(keys), len(set(keys)))


class TestRestoredJanuaryMatchesItsSource(unittest.TestCase):
    """§2: the five rows are a verbatim copy, not a recomputation."""

    @classmethod
    def setUpClass(cls):
        cls.release = load(ROOT / "data/outputs" / release_artifact_name(RESTORED))
        cls.observations = {
            o["group_id"]: o for o in repo_timeseries()["observations"]
            if o["period"] == RESTORED
        }

    def test_exactly_five_observations_one_per_quintile(self):
        self.assertEqual(sorted(self.observations), list(QUINTILES))

    def test_every_value_equals_the_published_release_exactly(self):
        source = {g["group_id"]: g for g in self.release["dmi_by_group"]}
        for group_id in QUINTILES:
            held, published = self.observations[group_id], source[group_id]
            for field in ("dmi", "inflation", "slack"):
                with self.subTest(group=group_id, field=field):
                    # Exact: the series copies, it does not recompute.
                    self.assertEqual(held[field], published[field])

    def test_the_weights_vintage_is_the_release_s_own(self):
        expected = self.release["parameters"]["weights_year"]
        self.assertEqual(expected, 2023)
        for group_id in QUINTILES:
            with self.subTest(group=group_id):
                self.assertEqual(self.observations[group_id]["weights_vintage"],
                                 expected)

    def test_the_reference_period_is_january_2026(self):
        self.assertEqual(self.release["reference_period"], RESTORED)


class TestJanuaryRestorationIsIdempotent(unittest.TestCase):
    """§2: running the updater again changes nothing."""

    def test_rerunning_the_updater_on_the_published_series_is_a_no_op(self):
        tree = _IsolatedTree()
        self.addCleanup(tree.close)
        before = tree.timeseries_path.read_bytes()
        run_updater(tree, RESTORED)
        self.assertEqual(tree.timeseries_path.read_bytes(), before,
                         "a second restoration must change nothing")
        self.assertEqual(tree.reconcile(), [])

    def test_rerunning_the_updater_on_the_repaired_fixture_is_a_no_op(self):
        """The repair replayed, then replayed again: byte-identical."""
        tree = _IsolatedTree(PRE_REPAIR_TREE)
        self.addCleanup(tree.close)
        run_updater(tree, RESTORED)
        once = tree.timeseries_path.read_bytes()
        run_updater(tree, RESTORED)
        self.assertEqual(tree.timeseries_path.read_bytes(), once)


# -- the defect this change repaired, on frozen evidence ---------------------


class TestThePreRepairTree(unittest.TestCase):
    """``tests/fixtures/pre_repair_tree``: the state that was published.

    The repository's own documents at commit 7ccdd07, verbatim. Every
    figure this change is measured by lives here rather than in an
    assertion, so a later release cannot make the record of the defect
    wrong.
    """

    @classmethod
    def setUpClass(cls):
        cls.timeseries = load(PRE_REPAIR_TREE / TIMESERIES_RELATIVE)
        cls.manifest = load(PRE_REPAIR_TREE / MANIFEST_RELATIVE)
        cls.health = load(PRE_REPAIR_TREE / REPO_HEALTH_RELATIVE)

    def test_the_fixture_is_the_state_this_change_corrected(self):
        observations = self.timeseries["observations"]
        self.assertEqual(len(observations), PRE_REPAIR_OBSERVATIONS)
        self.assertEqual(self.timeseries["observations_count"],
                         PRE_REPAIR_OBSERVATIONS)
        self.assertEqual(len({o["period"] for o in observations}),
                         PRE_REPAIR_MONTHS)
        self.assertEqual(self.health["observations_count"],
                         PRE_REPAIR_OBSERVATIONS)
        self.assertNotIn(RESTORED, {o["period"] for o in observations})
        self.assertIn(RESTORED,
                      {r["release_id"] for r in self.manifest["releases"]})

    def test_it_would_have_failed_the_control(self):
        """§4: the keystone. One discrepancy, naming January 2026."""
        problems = reconcile(PRE_REPAIR_TREE, REPO_HEALTH_RELATIVE)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(RESTORED, problems[0])
        self.assertIn("holds no observation for it", problems[0])

    def test_the_control_exits_nonzero_on_it(self):
        """The CLI, not only the function: CI must actually fail."""
        result = subprocess.run(
            [sys.executable, "-m", "scripts.reconcile_timeseries",
             "--repo-root", str(PRE_REPAIR_TREE)],
            cwd=ROOT, capture_output=True, text=True,
            env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"},
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn(RESTORED, result.stderr)
        self.assertIn("never repaired automatically", result.stderr)

    def test_the_fixture_is_not_written_by_reconciling_it(self):
        before = {f: f.read_bytes() for f in PRE_REPAIR_TREE.rglob("*")
                  if f.is_file()}
        reconcile(PRE_REPAIR_TREE, REPO_HEALTH_RELATIVE)
        after = {f: f.read_bytes() for f in PRE_REPAIR_TREE.rglob("*")
                 if f.is_file()}
        self.assertEqual(before, after)

    def test_replaying_the_repair_produces_the_restored_state(self):
        """§2: the repair itself, reproduced from frozen inputs."""
        tree = _IsolatedTree(PRE_REPAIR_TREE)
        self.addCleanup(tree.close)
        pre = tree.timeseries()
        run_updater(tree, RESTORED)
        post = tree.timeseries()

        self.assertEqual(len(post["observations"]), RESTORED_OBSERVATIONS)
        self.assertEqual(post["observations_count"], RESTORED_OBSERVATIONS)
        self.assertEqual(len({o["period"] for o in post["observations"]}),
                         RESTORED_MONTHS)
        self.assertEqual(post["start_period"], pre["start_period"])
        self.assertEqual(post["end_period"], pre["end_period"])

        # Every pre-existing observation survives untouched.
        key = lambda o: (o["period"], o["group_id"])
        before = {key(o): o for o in pre["observations"]}
        after = {key(o): o for o in post["observations"]}
        self.assertEqual(set(before) - set(after), set())
        for k, observation in before.items():
            self.assertEqual(after[k], observation, k)

        # And the five new ones equal the frozen release artifact.
        source = {g["group_id"]: g for g in load(
            PRE_REPAIR_TREE / "data/outputs" /
            release_artifact_name(RESTORED))["dmi_by_group"]}
        restored = {o["group_id"]: o for o in post["observations"]
                    if o["period"] == RESTORED}
        self.assertEqual(sorted(restored), list(QUINTILES))
        for group_id in QUINTILES:
            for field in ("dmi", "inflation", "slack"):
                with self.subTest(group=group_id, field=field):
                    self.assertEqual(restored[group_id][field],
                                     source[group_id][field])

    def test_the_repaired_fixture_reconciles(self):
        tree = _IsolatedTree(PRE_REPAIR_TREE)
        self.addCleanup(tree.close)
        run_updater(tree, RESTORED)
        health = load(tree.health_path)
        sync_observation_count(health, tree.timeseries_path)
        tree.write_health(health)
        self.assertEqual(tree.reconcile(), [])


# -- deliberate mutations ----------------------------------------------------


class TestAnEntirePublishedMonthRemoved(_MutationTest):
    """The January defect itself, reproduced for every release."""

    def test_removing_january_2026_is_caught(self):
        self.assertClean()
        self.tree.mutate_timeseries(
            lambda rows: [o for o in rows if o["period"] != RESTORED])
        self.assertCaught(
            f"{RESTORED}: the manifest publishes this release, but the time "
            f"series holds no observation for it")

    def test_removing_the_restored_month_is_caught_in_the_live_tree(self):
        """The same defect, reintroduced into the published data."""
        self.tree.mutate_timeseries(
            lambda rows: [o for o in rows if o["period"] != RESTORED])
        problems = self.tree.reconcile()
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(RESTORED, problems[0])
        self.assertIn("holds no observation for it", problems[0])

    def test_removing_any_published_month_is_caught(self):
        for release_id in release_ids():
            tree = _IsolatedTree()
            try:
                tree.mutate_timeseries(
                    lambda rows, rid=release_id: [
                        o for o in rows if o["period"] != rid])
                problems = tree.reconcile()
                with self.subTest(release=release_id):
                    self.assertTrue(any(release_id in p for p in problems),
                                    problems)
            finally:
                tree.close()


class TestOneMissingQuintile(_MutationTest):

    def test_a_dropped_quintile_is_caught(self):
        self.assertClean()
        self.tree.mutate_timeseries(lambda rows: [
            o for o in rows
            if not (o["period"] == "2026-09" and o["group_id"] == "Q3")])
        self.assertCaught("2026-09: no observation for Q3")

    def test_each_quintile_is_checked(self):
        for group_id in QUINTILES:
            tree = _IsolatedTree()
            try:
                tree.mutate_timeseries(lambda rows, g=group_id: [
                    o for o in rows
                    if not (o["period"] == "2026-11" and o["group_id"] == g)])
                with self.subTest(group=group_id):
                    self.assertCaughtIn(tree, f"no observation for {group_id}")
            finally:
                tree.close()

    def assertCaughtIn(self, tree, fragment):
        problems = tree.reconcile()
        self.assertIn(fragment, "\n".join(problems))


class TestADuplicateQuintile(_MutationTest):

    def test_a_duplicated_observation_is_caught(self):
        self.assertClean()

        def duplicate(rows):
            extra = deepcopy(next(o for o in rows if o["period"] == "2026-08"
                                  and o["group_id"] == "Q2"))
            return rows + [extra]

        self.tree.mutate_timeseries(duplicate)
        self.assertCaught(
            "time series holds 2 observations for 2026-08 Q2",
            "2026-08: 2 observations for Q2")

    def test_a_duplicate_with_a_different_value_is_also_caught(self):
        def duplicate(rows):
            extra = deepcopy(next(o for o in rows if o["period"] == "2026-08"
                                  and o["group_id"] == "Q2"))
            extra["dmi"] = extra["dmi"] + 1.0
            return rows + [extra]

        self.tree.mutate_timeseries(duplicate)
        problems = self.assertCaught("2 observations for 2026-08 Q2")
        self.assertTrue(any("dmi is" in p for p in problems), problems)


class TestAlteredValues(_MutationTest):
    """A series value that no longer equals its published source."""

    def _alter(self, field: str, delta: float):
        def mutator(rows):
            rows = deepcopy(rows)
            for observation in rows:
                if observation["period"] == "2026-05" and observation["group_id"] == "Q4":
                    observation[field] = observation[field] + delta
            return rows
        self.tree.mutate_timeseries(mutator)

    def test_an_altered_dmi_is_caught(self):
        self.assertClean()
        self._alter("dmi", 0.01)
        self.assertCaught("2026-05 Q4: dmi is")

    def test_an_altered_inflation_is_caught(self):
        self._alter("inflation", -0.25)
        self.assertCaught("2026-05 Q4: inflation is")

    def test_an_altered_slack_is_caught(self):
        self._alter("slack", 0.1)
        self.assertCaught("2026-05 Q4: slack is")

    def test_the_smallest_representable_change_is_caught(self):
        """No tolerance: the series copies its source, it does not round."""
        import math

        def mutator(rows):
            rows = deepcopy(rows)
            for observation in rows:
                if observation["period"] == "2026-05" and observation["group_id"] == "Q4":
                    observation["dmi"] = math.nextafter(observation["dmi"], math.inf)
            return rows

        self.tree.mutate_timeseries(mutator)
        self.assertCaught("2026-05 Q4: dmi is")


class TestIncorrectWeightsVintage(_MutationTest):

    def test_a_wrong_vintage_is_caught(self):
        self.assertClean()

        def mutator(rows):
            rows = deepcopy(rows)
            for observation in rows:
                if observation["period"] == "2026-07" and observation["group_id"] == "Q1":
                    observation["weights_vintage"] = 2021
            return rows

        self.tree.mutate_timeseries(mutator)
        self.assertCaught("2026-07 Q1: weights_vintage is 2021")

    def test_a_release_with_no_declared_vintage_is_reported(self):
        """Unverifiable is reported, not assumed correct."""
        release = self.tree.release("2026-07")
        del release["parameters"]["weights_year"]
        self.tree.write_release("2026-07", release)
        self.assertCaught("declares no parameters.weights_year")


class TestMissingBaselineReleaseArtifact(_MutationTest):

    def test_a_missing_artifact_is_caught(self):
        self.assertClean()
        (self.tree.root / "data/outputs"
         / release_artifact_name("2026-06")).unlink()
        self.assertCaught(
            "2026-06: its baseline release artifact "
            "dmi_release_2026-06.json is missing")

    def test_an_unreadable_artifact_is_caught(self):
        (self.tree.root / "data/outputs"
         / release_artifact_name("2026-06")).write_text("{ not json")
        self.assertCaught("is not valid JSON")

    def test_an_unverifiable_release_is_never_passed(self):
        """A missing source is a failure, not a reason to skip the month."""
        (self.tree.root / "data/outputs"
         / release_artifact_name("2026-06")).unlink()
        problems = self.tree.reconcile()
        self.assertTrue(any("cannot be verified" in p for p in problems),
                        problems)


class TestIncorrectReferencePeriod(_MutationTest):

    def test_a_mismatched_reference_period_is_caught(self):
        self.assertClean()
        release = self.tree.release("2026-04")
        release["reference_period"] = "2026-03"
        self.tree.write_release("2026-04", release)
        self.assertCaught(
            "2026-04: baseline release artifact declares reference_period "
            "'2026-03', which is not its release id")


class TestIncorrectObservationCounts(_MutationTest):

    def test_a_wrong_declared_count_is_caught(self):
        self.assertClean()
        doc = self.tree.timeseries()
        doc["observations_count"] = doc["observations_count"] + 7
        self.tree.write_timeseries(doc)
        self.assertCaught("declares observations_count")

    def test_a_wrong_health_count_is_caught(self):
        actual = len(self.tree.timeseries()["observations"])
        health = load(self.tree.health_path)
        health["observations_count"] = actual - 5
        self.tree.write_health(health)
        self.assertCaught(
            f"health.json advertises observations_count {actual - 5} but the "
            f"time series holds {actual} observations")

    def test_a_missing_health_count_is_caught(self):
        health = load(self.tree.health_path)
        del health["observations_count"]
        self.tree.write_health(health)
        self.assertCaught("advertises observations_count None")

    def test_a_stale_health_count_is_caught(self):
        """A count left behind by a repair: the repair's own risk."""
        actual = len(self.tree.timeseries()["observations"])
        health = load(self.tree.health_path)
        health["observations_count"] = actual - len(QUINTILES)
        self.tree.write_health(health)
        problems = self.tree.reconcile()
        self.assertEqual(len(problems), 1, problems)


class TestObservationsForAnApprovedUnavailablePeriod(_MutationTest):
    """A reviewed exception cannot also carry data or be published."""

    def test_observations_for_an_approved_gap_are_caught(self):
        self.assertClean()

        def mutator(rows):
            rows = deepcopy(rows)
            template = [o for o in rows if o["period"] == "2026-09"]
            for observation in deepcopy(template):
                observation["period"] = APPROVED_GAP
                rows.append(observation)
            return rows

        self.tree.mutate_timeseries(mutator)
        self.assertCaught(
            f"{APPROVED_GAP}: listed in {REGISTRY_RELATIVE.as_posix()} as "
            f"having no published DMI, but the time series holds 5 "
            f"observation(s) for it")

    def test_publishing_an_approved_gap_is_caught(self):
        manifest = load(self.tree.manifest_path)
        entry = deepcopy(manifest["releases"][0])
        entry["release_id"] = APPROVED_GAP
        manifest["releases"].append(entry)
        self.tree.write_manifest(manifest)
        self.assertCaught(
            f"{APPROVED_GAP}: listed in {REGISTRY_RELATIVE.as_posix()} as "
            f"having no published DMI, but the release manifest publishes it")

    def test_an_unvalidatable_registry_fails_closed(self):
        (self.tree.root / REGISTRY_RELATIVE).write_text(
            json.dumps({"periods": [{"release_id": "2026-10", "reason": "x"}]}))
        self.assertCaught("did not validate, so reviewed unavailable periods "
                          "could not be reconciled")


# -- what must NOT be reported ----------------------------------------------


class TestLegitimateHistoryIsPreserved(_MutationTest):
    """The control must not condemn correct data."""

    def test_pre_manifest_observations_need_no_manifest_entry(self):
        """Most observations predate the manifest and are correct.

        Derived: the manifest-era share grows with every release, and
        every one of those releases adds exactly five observations.
        """
        manifest_ids = set(release_ids())
        observations = repo_timeseries()["observations"]
        pre_manifest = [o for o in observations
                        if o["period"] not in manifest_ids]
        in_manifest = len(observations) - len(pre_manifest)
        self.assertGreater(len(pre_manifest), 0,
                           "the series holds no pre-manifest history")
        self.assertEqual(in_manifest, len(manifest_ids) * len(QUINTILES))
        self.assertEqual(reconcile_repository(ROOT), [])

    def test_the_earliest_history_is_not_reported(self):
        oldest = min(o["period"] for o in repo_timeseries()["observations"])
        self.assertEqual(oldest, "2011-01")
        self.assertNotIn(oldest, release_ids())
        self.assertEqual("\n".join(reconcile_repository(ROOT)), "")

    def test_adding_more_pre_manifest_history_is_not_reported(self):
        """A legitimate backfill of older months must pass."""
        self.assertClean()

        def mutator(rows):
            rows = deepcopy(rows)
            template = [o for o in rows if o["period"] == "2011-01"]
            for observation in deepcopy(template):
                observation["period"] = "2010-12"
                rows.append(observation)
            return rows

        self.tree.mutate_timeseries(mutator)
        doc = self.tree.timeseries()
        doc["start_period"] = "2010-12"
        self.tree.write_timeseries(doc)
        health = load(self.tree.health_path)
        health["observations_count"] = len(doc["observations"])
        self.tree.write_health(health)
        self.assertEqual(self.tree.reconcile(), [])

    def test_the_two_calendar_gaps_are_not_reported(self):
        """October 2025 unclassified, October 2026 approved. Neither is a bug."""
        periods = {o["period"] for o in repo_timeseries()["observations"]}
        self.assertNotIn(UNCLASSIFIED_GAP, periods)
        self.assertNotIn(APPROVED_GAP, periods)
        self.assertNotIn(UNCLASSIFIED_GAP, release_ids())
        self.assertNotIn(APPROVED_GAP, release_ids())
        problems = reconcile_repository(ROOT)
        self.assertEqual(problems, [])

    def test_a_further_calendar_gap_is_not_inferred_to_be_a_defect(self):
        """Absence alone is never reported; only a published month's absence."""
        self.assertClean()
        self.tree.mutate_timeseries(
            lambda rows: [o for o in rows if o["period"] != "2019-05"])
        self.assertNotIn("2019-05", release_ids())
        self.assertEqual(self.tree.reconcile(), [],
                         "an absent month with no manifest entry is not a defect")

    def test_october_2026_keeps_its_classification(self):
        registry = load(ROOT / REGISTRY_RELATIVE)
        entry = next(p for p in registry["periods"]
                     if p["release_id"] == APPROVED_GAP)
        self.assertEqual(entry["approved_in"], "dmianalysis/dmi#40")

    def test_every_reviewed_month_is_absent_and_unpublished(self):
        """The registry's own months, whatever reviewers add to it."""
        registry = load(ROOT / REGISTRY_RELATIVE)
        reviewed = [p["release_id"] for p in registry["periods"]]
        self.assertTrue(reviewed)
        periods = {o["period"] for o in repo_timeseries()["observations"]}
        published = set(release_ids())
        for release_id in reviewed:
            with self.subTest(period=release_id):
                self.assertNotIn(release_id, periods)
                self.assertNotIn(release_id, published)


class TestReorderedSourceGroups(_MutationTest):
    """Reconciliation matches by group_id, never by position."""

    def test_a_reordered_release_artifact_still_reconciles(self):
        self.assertClean()
        release = self.tree.release("2026-02")
        release["dmi_by_group"] = list(reversed(release["dmi_by_group"]))
        self.assertEqual(release["dmi_by_group"][0]["group_id"], "Q5")
        self.tree.write_release("2026-02", release)
        self.assertEqual(self.tree.reconcile(), [])

    def test_reordered_observations_still_reconcile(self):
        self.tree.mutate_timeseries(lambda rows: list(reversed(rows)))
        self.assertEqual(self.tree.reconcile(), [])

    def test_a_reordered_release_with_swapped_values_is_still_caught(self):
        """Order-independence must not become value-blindness."""
        release = self.tree.release("2026-02")
        rows = {g["group_id"]: g for g in release["dmi_by_group"]}
        rows["Q1"]["dmi"], rows["Q5"]["dmi"] = rows["Q5"]["dmi"], rows["Q1"]["dmi"]
        release["dmi_by_group"] = list(reversed(list(rows.values())))
        self.tree.write_release("2026-02", release)
        self.assertCaught("2026-02 Q1: dmi is", "2026-02 Q5: dmi is")


# -- the published set grows ------------------------------------------------


def next_period(period: str) -> str:
    """The calendar month after `period`."""
    year, month = (int(part) for part in period.split("-"))
    return f"{year + month // 12}-{month % 12 + 1:02d}"


def data_through_label(release_id: str) -> str:
    """The label the release pipeline itself would give this month."""
    year, month = release_id.split("-")
    return f"{MONTH_NAMES[int(month) - 1]} {year}"


def add_reviewed_entry(tree: "_IsolatedTree", release_id: str,
                       *, approved_in: str = None) -> dict:
    """A valid reviewed entry, in an isolated tree, for one month.

    Modelled on the registry's own first entry, so it is valid by the
    registry's real contract rather than by a shape written here. A
    valid entry is still only ever created by human review: nothing in
    the pipeline writes this file, and nothing here writes the
    repository's copy of it.
    """
    registry = load(tree.registry_path)
    entry = deepcopy(registry["periods"][0])
    entry["release_id"] = release_id
    if approved_in is not None:
        entry["approved_in"] = approved_in
    registry["periods"].append(entry)
    registry["periods"].sort(key=lambda e: e["release_id"])
    tree.write_registry(registry)
    return entry


def reviewed_periods(tree: "_IsolatedTree" = None) -> set[str]:
    """The months a tree's registry records as reviewed exceptions.

    Read through the registry's own loader, so a month is treated as
    reviewed here exactly when the publication gate treats it so.
    """
    path = tree.registry_path if tree else ROOT / REGISTRY_RELATIVE
    entries, _ = load_registry(path)
    return set(entries)


def next_eligible_period(latest_release_id: str, registry_path: Path) -> str:
    """The next reference period eligible for publication after one.

    The first month after ``latest_release_id`` that the reviewed
    registry at ``registry_path`` does not list. See ``next_release_id``
    for why that, and not the next calendar month.

    Path-based, so the finalization tests can derive the same month from
    the same contract without a second copy of the rule.
    """
    reviewed, _ = load_registry(registry_path)
    index = month_index(latest_release_id) + 1
    while release_id_for(index) in reviewed:
        index += 1
    return release_id_for(index)


def next_release_id(tree: "_IsolatedTree" = None) -> str:
    """The next reference period a tree is *eligible* to publish.

    Not simply the next calendar month. ``scripts.unavailable_periods``
    is the publication-eligibility contract, and it says two things: a
    month the reviewed registry lists cannot be finalized at all, and
    every month between a release and the most recent earlier one must
    be listed. So the next eligible period is the first month after the
    newest release that the registry does **not** list, and the months
    skipped on the way are precisely the reviewed ones that make
    skipping them legitimate.

    Derived, never named. A tree that already publishes 2026-12 must
    get 2027-01; a tree whose reviewers have approved 2026-12 as
    unavailable must also get 2027-01, by a different route. Naming the
    next calendar month would make these tests fail the moment either
    the published set or the registry grew — and a test that resists
    legitimate growth tests the calendar, not the control.

    This derives what the production gate already decides. It does not
    restate the policy: ``test_the_derivation_agrees_with_the_gate``
    holds the two together.
    """
    manifest = load(tree.manifest_path) if tree else repo_manifest()
    return next_eligible_period(
        max(r["release_id"] for r in manifest["releases"]),
        tree.registry_path if tree else ROOT / REGISTRY_RELATIVE)


def publish_another_month(tree: "_IsolatedTree", release_id: str = None,
                          *, published_at: str = None) -> dict:
    """Add one more release to an isolated tree, correctly.

    A plausible next eligible month: its own baseline release artifact,
    its own manifest entry with its own publication date and its own
    comparison reference, and five observations copied from that
    artifact. The values are invented — the point is the shape of a
    release, not its economics — and nothing outside the isolated tree
    is touched.

    The comparison reference comes from the repository's own generator,
    ``scripts.compute_dmi.build_release_summary``, against the most
    recent earlier published release and the tree's own reviewed
    reasons. So when reviewed unavailable months intervene, the entry
    carries the nonconsecutive facts the manifest schema requires of it
    — ``comparison_release_id``, ``comparison_months_elapsed`` and
    every intervening month in ``unavailable_release_ids`` — and when
    none intervene it carries the month-over-month facts instead. A
    copied summary would keep naming whichever release the previous
    entry was compared against, which is a claim about data this month
    does not have.
    """
    release_id = release_id or next_release_id(tree)
    published_at = published_at or f"{next_period(release_id)}-15"
    manifest = load(tree.manifest_path)
    prior_id = max(r["release_id"] for r in manifest["releases"])
    release = deepcopy(tree.release(prior_id))
    release["reference_period"] = release_id
    for index, row in enumerate(release["dmi_by_group"]):
        row["dmi"] = row["dmi"] + 0.05 + index * 0.001
        row["inflation"] = row["inflation"] + 0.05 + index * 0.001
    tree.write_release(release_id, release)

    prior_entry = next(r for r in manifest["releases"]
                       if r["release_id"] == prior_id)
    entry = deepcopy(prior_entry)
    entry["release_id"] = release_id
    entry["published_at"] = published_at
    entry["data_through_label"] = data_through_label(release_id)
    entry["metrics"] = dict(entry["metrics"])
    for key in ("dmi_median", "dmi_stress"):
        entry["metrics"][key] = entry["metrics"][key] + 0.05
    entry["summary_facts"], entry["summary"] = build_release_summary(
        {key: entry[key]
         for key in ("release_id", "data_through_label", "metrics")},
        {key: prior_entry[key] for key in ("release_id", "metrics")},
        unavailable_reasons=reasons(tree.registry_path),
    )
    manifest["releases"].insert(0, entry)
    tree.write_manifest(manifest)

    doc = tree.timeseries()
    for row in release["dmi_by_group"]:
        doc["observations"].append({
            "period": release_id,
            "group_id": row["group_id"],
            "dmi": row["dmi"],
            "inflation": row["inflation"],
            "slack": row["slack"],
            "weights_vintage": release["parameters"]["weights_year"],
        })
    doc["observations_count"] = len(doc["observations"])
    doc["end_period"] = release_id
    tree.write_timeseries(doc)

    health = load(tree.health_path)
    sync_observation_count(health, tree.timeseries_path)
    health["latest_period"] = release_id
    health["last_updated"] = published_at
    tree.write_health(health)
    return release


class TestTheNextEligibleReferencePeriod(_MutationTest):
    """§1: which month a tree may publish next is derived, not named.

    A tree whose reviewers had approved the very next calendar month as
    an unavailable period used to be handed that month to publish. The
    publication gate forbids exactly that, and reconciliation reports
    the contradiction, so four tests failed. Nothing was wrong with
    either control: the helper was reading the calendar where it should
    have been reading ``scripts.unavailable_periods``.

    Every month below is derived from the tree in front of it, and each
    scenario is built on the tree rather than described in a constant.
    So none of these tests can be invalidated by a real release or a
    real reviewed entry, and none of them classifies a real month.
    """

    def latest(self) -> str:
        return max(r["release_id"]
                   for r in load(self.tree.manifest_path)["releases"])

    def published(self) -> set:
        return {r["release_id"]
                for r in load(self.tree.manifest_path)["releases"]}

    def newest_entry(self) -> dict:
        manifest = load(self.tree.manifest_path)
        return max(manifest["releases"], key=lambda r: r["release_id"])

    def clear_entries_after_latest(self) -> None:
        """Start from a tree with nothing reviewed ahead of it.

        Reviewed entries for months at or before the latest release are
        left exactly as they are — they are history, and the registry
        must still be there and still validate. Only entries ahead of
        the latest release are dropped, so each scenario below starts
        from a known position whatever the real registry holds.
        """
        latest = self.latest()
        registry = load(self.tree.registry_path)
        registry["periods"] = [entry for entry in registry["periods"]
                               if entry["release_id"] <= latest]
        self.tree.write_registry(registry)
        self.assertClean()

    def assertGatePermits(self, release_id: str) -> None:
        """The production gate agrees this month may be finalized."""
        problems = gap_problems(release_id, self.published(),
                                self.tree.registry_path)
        self.assertEqual(problems, [],
                         f"the gate refuses {release_id}: {problems}")

    def assertGateRefuses(self, release_id: str, *fragments: str) -> None:
        problems = gap_problems(release_id, self.published(),
                                self.tree.registry_path)
        self.assertTrue(problems, f"the gate permits {release_id}")
        joined = "\n".join(problems)
        for fragment in fragments:
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, joined)

    def approve(self, count: int) -> list:
        """Approve `count` consecutive months after the latest release."""
        approved, month = [], next_period(self.latest())
        for _ in range(count):
            add_reviewed_entry(self.tree, month)
            approved.append(month)
            month = next_period(month)
        return approved

    # -- 1: nothing intervenes ------------------------------------------
    def test_with_nothing_reviewed_ahead_it_is_the_next_calendar_month(self):
        self.clear_entries_after_latest()
        self.assertEqual(next_release_id(self.tree), next_period(self.latest()))
        self.assertGatePermits(next_release_id(self.tree))

    def test_with_nothing_reviewed_ahead_the_release_is_month_over_month(self):
        """Scenario 1: no intervening months, so no comparison reference."""
        self.clear_entries_after_latest()
        prior = self.latest()
        publish_another_month(self.tree)
        self.assertEqual(self.tree.reconcile(), [])
        facts = self.newest_entry()["summary_facts"]
        self.assertNotEqual(facts["overall_direction"], "nonconsecutive")
        self.assertNotIn("comparison_release_id", facts)
        self.assertEqual(self.latest(), next_period(prior))

    # -- 2: one reviewed month intervenes --------------------------------
    def test_one_reviewed_month_is_stepped_over(self):
        self.clear_entries_after_latest()
        prior = self.latest()
        [skipped] = self.approve(1)
        self.assertEqual(self.tree.reconcile(), [])
        eligible = next_release_id(self.tree)
        self.assertEqual(eligible, next_period(skipped))
        self.assertGateRefuses(skipped, "cannot be finalized")
        self.assertGatePermits(eligible)
        publish_another_month(self.tree)
        self.assertEqual(self.latest(), eligible)
        self.assertEqual(self.tree.reconcile(), [])
        facts = self.newest_entry()["summary_facts"]
        self.assertEqual(facts["overall_direction"], "nonconsecutive")
        self.assertEqual(facts["comparison_release_id"], prior)
        self.assertEqual(facts["comparison_months_elapsed"], 2)
        self.assertEqual(facts["unavailable_release_ids"], [skipped])

    # -- 3: several consecutive reviewed months --------------------------
    def test_consecutive_reviewed_months_are_all_stepped_over(self):
        self.clear_entries_after_latest()
        prior = self.latest()
        skipped = self.approve(3)
        self.assertEqual(self.tree.reconcile(), [])
        eligible = next_release_id(self.tree)
        self.assertEqual(eligible, next_period(skipped[-1]))
        self.assertEqual(intervening_months(prior, eligible), skipped)
        for month in skipped:
            with self.subTest(month=month):
                self.assertGateRefuses(month, "cannot be finalized")
        self.assertGatePermits(eligible)

    def test_the_release_after_several_reviewed_months_names_each_of_them(self):
        """§: every intervening month, not just the first."""
        self.clear_entries_after_latest()
        prior = self.latest()
        skipped = self.approve(3)
        publish_another_month(self.tree)
        self.assertEqual(self.tree.reconcile(), [])
        facts = self.newest_entry()["summary_facts"]
        self.assertEqual(facts["comparison_release_id"], prior)
        self.assertEqual(facts["comparison_months_elapsed"], len(skipped) + 1)
        self.assertEqual(facts["unavailable_release_ids"], skipped)
        for month in skipped:
            with self.subTest(month=month):
                self.assertNotIn(month, self.published())
                self.assertEqual(
                    [o for o in self.tree.timeseries()["observations"]
                     if o["period"] == month], [])

    # -- 4: across a calendar-year boundary ------------------------------
    def test_the_step_crosses_a_calendar_year(self):
        """Scenario 4: months, not month numbers.

        The tree is advanced until the month after its latest release is
        a December, whatever year that falls in; December is then
        approved as unavailable. The next eligible period must be the
        following January, in the following year.
        """
        self.clear_entries_after_latest()
        while not next_period(self.latest()).endswith("-12"):
            publish_another_month(self.tree)
        december = next_period(self.latest())
        prior = self.latest()
        add_reviewed_entry(self.tree, december)
        self.assertEqual(self.tree.reconcile(), [])
        january = next_release_id(self.tree)
        self.assertEqual(january, next_period(december))
        self.assertTrue(january.endswith("-01"))
        self.assertEqual(int(january[:4]), int(december[:4]) + 1)
        self.assertGateRefuses(december, "cannot be finalized")
        self.assertGatePermits(january)
        publish_another_month(self.tree)
        self.assertEqual(self.latest(), january)
        self.assertEqual(self.tree.reconcile(), [])
        facts = self.newest_entry()["summary_facts"]
        self.assertEqual(facts["comparison_release_id"], prior)
        self.assertEqual(facts["unavailable_release_ids"], [december])

    def test_several_reviewed_months_cross_a_calendar_year(self):
        """The same, with the gap straddling the boundary."""
        self.clear_entries_after_latest()
        while not next_period(self.latest()).endswith("-11"):
            publish_another_month(self.tree)
        skipped = self.approve(3)
        self.assertEqual([month[-2:] for month in skipped],
                         ["11", "12", "01"])
        self.assertEqual(len({month[:4] for month in skipped}), 2)
        eligible = next_release_id(self.tree)
        self.assertEqual(eligible, next_period(skipped[-1]))
        self.assertTrue(eligible.endswith("-02"))
        self.assertGatePermits(eligible)

    # -- 5: reviewed, and nothing published after it yet ------------------
    def test_a_reviewed_month_right_after_the_latest_release(self):
        """Scenario 5: the simulation that exposed this, on its own.

        A valid reviewed entry for the month immediately after the
        latest published release, with nothing published since. The tree
        reconciles as it stands — the registry records an absence, and
        an absence is not a defect — and the month these tests may
        publish next is the one after it, not the reviewed one.
        """
        self.clear_entries_after_latest()
        [pending] = self.approve(1)
        self.assertEqual(self.tree.reconcile(), [])
        self.assertEqual(reconcile_repository(self.tree.root), [])
        self.assertNotIn(pending, self.published())
        self.assertEqual(
            [o for o in self.tree.timeseries()["observations"]
             if o["period"] == pending], [])
        self.assertEqual(next_release_id(self.tree), next_period(pending))
        self.assertNotEqual(next_release_id(self.tree), pending)

    def test_the_latest_release_is_unaffected_by_approving_the_month_after(self):
        """Approving a future month restates no published release."""
        self.clear_entries_after_latest()
        before = load(self.tree.manifest_path)
        before_health = load(self.tree.health_path)
        self.approve(1)
        self.assertEqual(load(self.tree.manifest_path), before)
        self.assertEqual(load(self.tree.health_path), before_health)

    # -- the derivation and the gate must not drift apart -----------------
    def test_the_derivation_agrees_with_the_gate(self):
        """The keystone: whatever is approved, the two agree.

        For zero through four consecutive reviewed months, the month
        this helper derives is the month the production gate permits,
        and every month stepped over is one the gate refuses. If the
        publication policy ever changes, this fails rather than the
        helper quietly disagreeing with it.
        """
        self.clear_entries_after_latest()
        prior = self.latest()
        for count in range(5):
            with self.subTest(reviewed_ahead=count):
                eligible = next_release_id(self.tree)
                self.assertGatePermits(eligible)
                for month in intervening_months(prior, eligible):
                    self.assertIn(month, reviewed_periods(self.tree))
                    self.assertGateRefuses(month)
                self.assertEqual(self.tree.reconcile(), [])
            add_reviewed_entry(self.tree, next_period(
                max([prior] + sorted(reviewed_periods(self.tree)))))

    # -- the same derivation, on a frozen fixture --------------------------
    def test_the_frozen_fixture_derives_its_own_next_month(self):
        """Nothing live involved: a frozen manifest and a frozen registry.

        The fixture's registry covers a month before its latest release,
        so nothing intervenes and the next eligible period is the next
        calendar month — derived from those two documents, not from
        the repository's.
        """
        latest = max(r["release_id"] for r in
                     load(PRE_REPAIR_TREE / MANIFEST_RELATIVE)["releases"])
        registry = PRE_REPAIR_TREE / REGISTRY_RELATIVE
        self.assertTrue(all(month <= latest for month in
                            load_registry(registry)[0]))
        self.assertEqual(next_eligible_period(latest, registry),
                         next_period(latest))

    def test_the_derivation_reads_the_registry_it_is_handed(self):
        """The same frozen manifest, a registry that approves ahead of it.

        The registry is written into an isolated tree, never the
        fixture: the frozen documents are read and never modified.
        """
        tree = _IsolatedTree(PRE_REPAIR_TREE)
        self.addCleanup(tree.close)
        latest = max(r["release_id"] for r in
                     load(tree.manifest_path)["releases"])
        before = (PRE_REPAIR_TREE / REGISTRY_RELATIVE).read_bytes()
        approved = [next_period(latest)]
        approved.append(next_period(approved[0]))
        for month in approved:
            add_reviewed_entry(tree, month)
        self.assertEqual(next_eligible_period(latest, tree.registry_path),
                         next_period(approved[-1]))
        self.assertEqual((PRE_REPAIR_TREE / REGISTRY_RELATIVE).read_bytes(),
                         before)

    # -- the negative case is preserved -----------------------------------
    def test_deliberately_publishing_a_reviewed_month_is_still_caught(self):
        """Stepping over a month must not become a way past the rule.

        Naming the reviewed month instead of deriving one still
        produces exactly the failures it should: the publication gate
        refuses it, and reconciliation reports the manifest and the
        registry contradicting each other.
        """
        self.clear_entries_after_latest()
        [reviewed] = self.approve(1)
        self.assertGateRefuses(reviewed, "cannot be finalized")
        publish_another_month(self.tree, reviewed)
        self.assertCaught(f"{reviewed}: listed in",
                          "but the release manifest publishes it")

    def test_publishing_past_an_unreviewed_month_is_still_refused(self):
        """The other half of the rule: a gap needs a reviewed entry.

        With nothing reviewed ahead, the month after next is not
        eligible, because the month in between has neither a release nor
        an entry.
        """
        self.clear_entries_after_latest()
        skipped = next_period(self.latest())
        self.assertGateRefuses(next_period(skipped), skipped,
                               "no reviewed entry")
        self.assertNotEqual(next_release_id(self.tree), next_period(skipped))


class TestAnotherPublishedMonth(_MutationTest):
    """§1: the control must welcome the next release, not resist it.

    Every assertion here is about a tree that has grown by one correct
    release. None of them names a month the published data must or must
    not hold.
    """

    def setUp(self):
        super().setUp()
        self.next_id = next_release_id(self.tree)

    def test_a_correct_additional_release_reconciles(self):
        self.assertClean()
        publish_another_month(self.tree)
        self.assertEqual(self.tree.reconcile(), [])

    def test_the_additional_release_adds_exactly_five_observations(self):
        before = len(self.tree.timeseries()["observations"])
        publish_another_month(self.tree)
        after = self.tree.timeseries()["observations"]
        self.assertEqual(len(after) - before, len(QUINTILES))
        added = [o for o in after if o["period"] == self.next_id]
        self.assertEqual(sorted(o["group_id"] for o in added),
                         list(QUINTILES))

    def test_a_new_release_date_fails_no_historical_test(self):
        """§1: advancing latest_period and last_updated is legitimate."""
        before = load(self.tree.health_path)
        publish_another_month(self.tree)
        after = load(self.tree.health_path)
        self.assertNotEqual(after["last_updated"], before["last_updated"])
        self.assertNotEqual(after["latest_period"], before["latest_period"])
        self.assertEqual(self.tree.reconcile(), [])

    def test_removing_the_additional_month_is_still_caught(self):
        publish_another_month(self.tree)
        self.tree.mutate_timeseries(
            lambda rows: [o for o in rows if o["period"] != self.next_id])
        self.assertCaught(
            f"{self.next_id}: the manifest publishes this release, but the "
            f"time series holds no observation for it")

    def test_removing_an_older_month_is_still_caught_after_growth(self):
        """Growth must not shrink what the control looks at."""
        publish_another_month(self.tree)
        self.tree.mutate_timeseries(
            lambda rows: [o for o in rows if o["period"] != RESTORED])
        self.assertCaught(RESTORED, "holds no observation for it")

    def test_a_wrong_value_in_the_additional_month_is_caught(self):
        publish_another_month(self.tree)
        self.tree.mutate_timeseries(lambda rows: [
            dict(o, dmi=o["dmi"] + 0.25)
            if (o["period"] == self.next_id and o["group_id"] == "Q2") else o
            for o in rows])
        self.assertCaught(f"{self.next_id} Q2: dmi is")

    def test_an_additional_month_with_no_artifact_is_caught(self):
        publish_another_month(self.tree)
        (self.tree.root / "data/outputs" /
         release_artifact_name(self.next_id)).unlink()
        self.assertCaught(
            f"{self.next_id}: its baseline release artifact "
            f"{release_artifact_name(self.next_id)} is missing")

    def test_several_further_releases_still_reconcile(self):
        """Not one special case: the tree keeps growing."""
        before = len(self.tree.timeseries()["observations"])
        for _ in range(3):
            publish_another_month(self.tree)
        self.assertEqual(self.tree.reconcile(), [])
        self.assertEqual(len(self.tree.timeseries()["observations"]),
                         before + 3 * len(QUINTILES))


class TestAnotherReviewedUnavailablePeriod(_MutationTest):
    """§2: the registry grows too, and growing it is a human act."""

    HYPOTHETICAL = "2024-03"

    def add_reviewed_entry(self, release_id: str = None) -> dict:
        """A valid reviewed entry for a month that has no observations."""
        return add_reviewed_entry(self.tree, release_id or self.HYPOTHETICAL)

    def clear_month(self, release_id: str) -> None:
        self.tree.mutate_timeseries(
            lambda rows: [o for o in rows if o["period"] != release_id])
        manifest = load(self.tree.manifest_path)
        manifest["releases"] = [r for r in manifest["releases"]
                                if r["release_id"] != release_id]
        self.tree.write_manifest(manifest)

    def test_a_second_reviewed_entry_reconciles(self):
        self.assertClean()
        self.clear_month(self.HYPOTHETICAL)
        self.add_reviewed_entry()
        self.assertEqual(self.tree.reconcile(), [])

    def test_a_reviewed_entry_for_a_month_with_data_is_caught(self):
        """The rule is unchanged however many entries there are."""
        self.add_reviewed_entry("2026-09")
        self.assertCaught("2026-09: listed in",
                          "but the time series holds 5 observation(s) for it")

    def test_a_reviewed_entry_for_a_published_month_is_caught(self):
        self.tree.mutate_timeseries(
            lambda rows: [o for o in rows if o["period"] != "2026-09"])
        self.add_reviewed_entry("2026-09")
        self.assertCaught("but the release manifest publishes it")

    def test_several_reviewed_entries_are_each_checked(self):
        before = len(load(self.tree.root / REGISTRY_RELATIVE)["periods"])
        added = ("2024-03", "2024-07", "2025-04")
        for release_id in added:
            self.clear_month(release_id)
            self.add_reviewed_entry(release_id)
        registry = load(self.tree.root / REGISTRY_RELATIVE)
        self.assertEqual(len(registry["periods"]), before + len(added))
        self.assertEqual(self.tree.reconcile(), [])
        # And one of them gaining data is still reported.
        self.tree.mutate_timeseries(lambda rows: rows + [
            {"period": "2024-07", "group_id": g, "dmi": 7.0,
             "inflation": 2.0, "slack": 4.0, "weights_vintage": 2023}
            for g in QUINTILES])
        self.assertCaught("2024-07: listed in")

    def test_an_unreviewed_entry_cannot_be_added_by_growth(self):
        """§2: a valid entry is still only ever created by human review."""
        path = self.tree.root / REGISTRY_RELATIVE
        registry = load(path)
        registry["periods"].append(
            {"release_id": self.HYPOTHETICAL, "reason": "x"})
        path.write_text(json.dumps(registry, indent=2))
        self.assertCaught("did not validate")

    def test_growth_and_a_new_release_together_reconcile(self):
        """Scenario D: both at once."""
        self.clear_month(self.HYPOTHETICAL)
        self.add_reviewed_entry()
        publish_another_month(self.tree)
        self.assertEqual(self.tree.reconcile(), [])


# -- the authorities must be present and usable ------------------------------


class TestTheRegistryMustBeThere(_MutationTest):
    """§3: a missing registry is not a clean bill of health.

    ``scripts.unavailable_periods.load_registry`` treats a missing file
    as an empty registry, which is right for a repository that has never
    needed one, and is left alone for its other callers. It is wrong
    here: without the registry nothing can show that no published month
    is also a reviewed exception, so reconciliation says so.
    """

    def test_a_missing_registry_is_reported(self):
        self.assertClean()
        (self.tree.root / REGISTRY_RELATIVE).unlink()
        self.assertCaught(
            f"{REGISTRY_RELATIVE.as_posix()} is missing, so reviewed "
            f"unavailable periods could not be reconciled")

    def test_an_empty_registry_directory_is_reported(self):
        shutil.rmtree(self.tree.root / REGISTRY_RELATIVE.parent)
        self.assertCaught("is missing")

    def test_an_unreadable_registry_is_reported(self):
        (self.tree.root / REGISTRY_RELATIVE).write_text("{not json")
        self.assertCaught("did not validate")

    def test_an_unreviewed_entry_is_reported(self):
        """The loader's own contract still applies, through this path."""
        registry = load(self.tree.root / REGISTRY_RELATIVE)
        registry["periods"] = [{"release_id": "2024-03", "reason": "x"}]
        (self.tree.root / REGISTRY_RELATIVE).write_text(json.dumps(registry))
        self.assertCaught("did not validate")

    def test_the_shared_loader_still_permits_a_missing_file(self):
        """§3: the change is local to reconciliation.

        Other callers rely on an absent registry meaning "no reviewed
        exceptions", and that is unchanged.
        """
        from scripts.unavailable_periods import load_registry
        entries, problems = load_registry(
            self.tree.root / "registry" / "does-not-exist.json")
        self.assertEqual((entries, problems), ({}, []))


class TestTheManifestMustPublishSomething(_MutationTest):
    """§3: an empty manifest would reconcile anything at all."""

    def test_an_empty_release_list_is_reported(self):
        self.assertClean()
        manifest = load(self.tree.manifest_path)
        manifest["releases"] = []
        self.tree.write_manifest(manifest)
        self.assertCaught("publishes no releases, so nothing can be "
                          "reconciled against it")

    def test_an_empty_manifest_does_not_hide_a_missing_month(self):
        """The defect and the empty manifest together: still reported."""
        self.tree.mutate_timeseries(
            lambda rows: [o for o in rows if o["period"] != RESTORED])
        manifest = load(self.tree.manifest_path)
        manifest["releases"] = []
        self.tree.write_manifest(manifest)
        problems = self.tree.reconcile()
        self.assertTrue(problems)

    def test_a_missing_manifest_is_reported(self):
        self.tree.manifest_path.unlink()
        self.assertCaught(f"{MANIFEST_RELATIVE.as_posix()} is missing")

    def test_a_manifest_that_is_not_an_object_is_reported(self):
        for document in (None, [], "releases", {"schema_version": "3.1.0"},
                         {"releases": {}}, {"releases": "2026-11"}):
            with self.subTest(document=document):
                tree = _IsolatedTree()
                try:
                    tree.write_manifest(document)
                    self.assertTrue(tree.reconcile())
                finally:
                    tree.close()


class TestTheBaselineArtifactMustHoldOneRowPerQuintile(_MutationTest):
    """§3: no group resolved by position, ever.

    A duplicated group has no authoritative value. Taking the first
    occurrence made the outcome depend on the order two entries happened
    to appear in: a conflicting duplicate was caught when the wrong row
    came first and accepted when the right one did. Both are reported
    now, and neither is used.
    """

    RELEASE = "2026-05"

    def duplicate(self, *, correct_first: bool, conflicting: bool):
        release = self.tree.release(self.RELEASE)
        rows = release["dmi_by_group"]
        original = next(r for r in rows if r["group_id"] == "Q1")
        extra = deepcopy(original)
        if conflicting:
            extra["dmi"] = extra["dmi"] + 1.0
        rows.insert(rows.index(original) + (1 if correct_first else 0), extra)
        self.tree.write_release(self.RELEASE, release)

    def test_a_conflicting_duplicate_is_caught_whichever_comes_first(self):
        for correct_first in (True, False):
            tree = _IsolatedTree()
            try:
                self.tree = tree
                self.duplicate(correct_first=correct_first, conflicting=True)
                with self.subTest(correct_first=correct_first):
                    self.assertCaught(
                        f"{self.RELEASE} Q1: baseline release artifact holds "
                        f"2 conflicting entries for it")
            finally:
                tree.close()

    def test_an_identical_duplicate_is_caught(self):
        """Harmless-looking, and still ambiguous: one row is expected."""
        self.duplicate(correct_first=True, conflicting=False)
        self.assertCaught(
            f"{self.RELEASE} Q1: baseline release artifact holds 2 identical "
            f"entries for it")

    def test_a_duplicated_group_is_not_compared_against_either_row(self):
        """Neither occurrence may be treated as authoritative."""
        self.duplicate(correct_first=True, conflicting=True)
        problems = self.tree.reconcile()
        self.assertTrue(any("2 conflicting entries" in p for p in problems))
        self.assertFalse(
            any("dmi is" in p for p in problems),
            f"a duplicated group was compared against one of its rows: "
            f"{problems}")

    def test_a_missing_group_is_caught(self):
        release = self.tree.release(self.RELEASE)
        release["dmi_by_group"] = [r for r in release["dmi_by_group"]
                                   if r["group_id"] != "Q3"]
        self.tree.write_release(self.RELEASE, release)
        self.assertCaught(
            f"{self.RELEASE}: baseline release artifact publishes no entry "
            f"for Q3")

    def test_every_group_can_go_missing(self):
        for group_id in QUINTILES:
            tree = _IsolatedTree()
            try:
                release = tree.release(self.RELEASE)
                release["dmi_by_group"] = [
                    r for r in release["dmi_by_group"]
                    if r["group_id"] != group_id]
                tree.write_release(self.RELEASE, release)
                with self.subTest(group=group_id):
                    self.assertTrue(any(group_id in p
                                        for p in tree.reconcile()))
            finally:
                tree.close()

    def test_an_unexpected_group_is_caught(self):
        release = self.tree.release(self.RELEASE)
        extra = deepcopy(release["dmi_by_group"][0])
        extra["group_id"] = "Q6"
        release["dmi_by_group"].append(extra)
        self.tree.write_release(self.RELEASE, release)
        self.assertCaught(
            f"{self.RELEASE}: baseline release artifact publishes unexpected "
            f"group 'Q6'")

    def test_a_missing_comparison_field_is_caught(self):
        for field in ("dmi", "inflation", "slack"):
            tree = _IsolatedTree()
            try:
                release = tree.release(self.RELEASE)
                for row in release["dmi_by_group"]:
                    if row["group_id"] == "Q2":
                        del row[field]
                tree.write_release(self.RELEASE, release)
                with self.subTest(field=field):
                    problems = tree.reconcile()
                    self.assertTrue(
                        any(f"has no numeric {field}" in p for p in problems),
                        problems)
            finally:
                tree.close()

    def test_a_non_numeric_comparison_field_is_caught(self):
        for value in ("8.6", None, True, [8.6], {"value": 8.6}):
            tree = _IsolatedTree()
            try:
                release = tree.release(self.RELEASE)
                for row in release["dmi_by_group"]:
                    if row["group_id"] == "Q4":
                        row["dmi"] = value
                tree.write_release(self.RELEASE, release)
                with self.subTest(value=value):
                    self.assertTrue(
                        any("has no numeric dmi" in p
                            for p in tree.reconcile()))
            finally:
                tree.close()

    def test_a_malformed_row_is_caught(self):
        release = self.tree.release(self.RELEASE)
        release["dmi_by_group"].append("Q1")
        self.tree.write_release(self.RELEASE, release)
        self.assertCaught("is not an object")

    def test_a_row_without_a_group_id_is_caught(self):
        release = self.tree.release(self.RELEASE)
        extra = deepcopy(release["dmi_by_group"][0])
        del extra["group_id"]
        release["dmi_by_group"].append(extra)
        self.tree.write_release(self.RELEASE, release)
        self.assertCaught("has no string group_id")

    def test_an_empty_group_list_is_caught(self):
        release = self.tree.release(self.RELEASE)
        release["dmi_by_group"] = []
        self.tree.write_release(self.RELEASE, release)
        problems = self.tree.reconcile()
        for group_id in QUINTILES:
            with self.subTest(group=group_id):
                self.assertTrue(any(f"publishes no entry for {group_id}" in p
                                    for p in problems), problems)

    def test_a_correct_artifact_still_reconciles(self):
        """The guard: none of the above fires on well-formed data."""
        self.assertClean()


class TestDiagnosticsAreActionable(unittest.TestCase):
    """§3: a report must name the document, the month and the group."""

    def mutations(self):
        """`(name, mutate)` for one of each kind of discrepancy."""
        def drop_month(tree):
            tree.mutate_timeseries(
                lambda rows: [o for o in rows if o["period"] != RESTORED])

        def drop_quintile(tree):
            tree.mutate_timeseries(lambda rows: [
                o for o in rows
                if not (o["period"] == "2026-09" and o["group_id"] == "Q3")])

        def alter_value(tree):
            tree.mutate_timeseries(lambda rows: [
                dict(o, dmi=o["dmi"] + 0.5)
                if (o["period"] == "2026-05" and o["group_id"] == "Q4") else o
                for o in rows])

        def duplicate_group(tree):
            release = tree.release("2026-05")
            release["dmi_by_group"].append(
                deepcopy(release["dmi_by_group"][0]))
            tree.write_release("2026-05", release)

        def empty_manifest(tree):
            manifest = load(tree.manifest_path)
            manifest["releases"] = []
            tree.write_manifest(manifest)

        def no_registry(tree):
            (tree.root / REGISTRY_RELATIVE).unlink()

        return {
            "month removed": drop_month,
            "quintile removed": drop_quintile,
            "value altered": alter_value,
            "duplicated group": duplicate_group,
            "empty manifest": empty_manifest,
            "registry missing": no_registry,
        }

    def test_every_discrepancy_is_reported_and_exits_nonzero(self):
        for name, mutate in self.mutations().items():
            tree = _IsolatedTree()
            try:
                mutate(tree)
                before = {f: f.read_bytes() for f in tree.root.rglob("*")
                          if f.is_file()}
                result = subprocess.run(
                    [sys.executable, "-m", "scripts.reconcile_timeseries",
                     "--repo-root", str(tree.root)],
                    cwd=ROOT, capture_output=True, text=True,
                    env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"},
                )
                after = {f: f.read_bytes() for f in tree.root.rglob("*")
                         if f.is_file()}
                with self.subTest(case=name):
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn("reconciliation FAILED", result.stderr)
                    self.assertIn("Nothing has been changed", result.stderr)
                    self.assertIn("never repaired automatically",
                                  result.stderr)
                    self.assertEqual(before, after,
                                     "reconciliation wrote to its input")
            finally:
                tree.close()

    def test_a_clean_tree_exits_zero(self):
        tree = _IsolatedTree()
        self.addCleanup(tree.close)
        result = subprocess.run(
            [sys.executable, "-m", "scripts.reconcile_timeseries",
             "--repo-root", str(tree.root)],
            cwd=ROOT, capture_output=True, text=True,
            env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("reconciliation passed", result.stdout)


# -- the control is reachable where it must be -------------------------------


class TestReconciliationIsWiredIn(unittest.TestCase):
    """It has to run, not merely exist."""

    def test_deployment_verification_reconciles_the_staged_tree(self):
        from scripts.prepare_deployment import prepare_deployment, verify_deployment

        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "deploy"
            prepare_deployment(tree)
            self.assertEqual(verify_deployment(tree, ROOT), [])
            self.assertEqual(reconcile_deploy_tree(tree), [])

            # Remove a published month from the staged series only; the
            # tree then diverges from source AND fails to reconcile.
            staged = tree / TIMESERIES_RELATIVE
            doc = json.loads(staged.read_text())
            doc["observations"] = [o for o in doc["observations"]
                                   if o["period"] != RESTORED]
            doc["observations_count"] = len(doc["observations"])
            staged.write_text(json.dumps(doc, indent=2))
            problems = verify_deployment(tree, ROOT)
            self.assertTrue(
                any("reconciliation:" in p and RESTORED in p for p in problems),
                problems)

    def test_the_staged_tree_reads_health_from_its_root(self):
        from scripts.prepare_deployment import prepare_deployment

        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "deploy"
            prepare_deployment(tree)
            self.assertTrue((tree / DEPLOY_HEALTH_RELATIVE).is_file())
            self.assertFalse((tree / REPO_HEALTH_RELATIVE).exists())
            self.assertEqual(reconcile_deploy_tree(tree), [])

    def test_the_committed_deploy_tree_reconciles(self):
        self.assertEqual(reconcile_deploy_tree(ROOT / "deploy"), [])

    def test_pr_ci_runs_the_reconciliation(self):
        workflow = (ROOT / ".github/workflows/pr_ci.yml").read_text()
        self.assertIn("python -m scripts.reconcile_timeseries", workflow)

    def test_finalization_reaches_it_through_deployment_verification(self):
        """Step 8, inside the publication try-block, so a failure rolls back."""
        import inspect

        from scripts import finalize_release

        source = inspect.getsource(finalize_release.verify_published)
        self.assertIn("verify_deployment", source)
        finalize_source = inspect.getsource(finalize_release.finalize)
        self.assertIn("verify_published", finalize_source)
        self.assertIn("restore(snap", finalize_source)

    def test_the_validator_never_writes(self):
        """It reports. Repairing published data is a human decision."""
        import inspect

        from scripts import reconcile_timeseries

        source = inspect.getsource(reconcile_timeseries)
        body = "\n".join(line for line in source.splitlines()
                         if not line.strip().startswith("#"))
        for forbidden in ("write_text(", "write_bytes(", ".unlink(",
                          "shutil.", "json.dump(", "open("):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, body)

    def test_the_validator_is_offline_and_deterministic(self):
        import inspect

        from scripts import reconcile_timeseries

        source = inspect.getsource(reconcile_timeseries)
        for forbidden in ("requests", "urllib", "socket", "datetime",
                          "time.time", "os.environ", "random"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, source)

    def test_the_cli_fails_closed_and_offers_no_repair(self):
        import subprocess
        import sys

        tree = _IsolatedTree()
        self.addCleanup(tree.close)
        tree.mutate_timeseries(
            lambda rows: [o for o in rows if o["period"] != RESTORED])
        result = subprocess.run(
            [sys.executable, "-m", "scripts.reconcile_timeseries",
             "--repo-root", str(tree.root)],
            cwd=ROOT, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("reconciliation FAILED", result.stderr)
        self.assertIn("never repaired automatically", result.stderr)

        helped = subprocess.run(
            [sys.executable, "-m", "scripts.reconcile_timeseries", "--help"],
            cwd=ROOT, capture_output=True, text=True,
        )
        self.assertEqual(helped.returncode, 0)
        for flag in ("--fix", "--repair", "--write", "--update"):
            with self.subTest(flag=flag):
                self.assertNotIn(flag, helped.stdout)

    def test_a_clean_tree_exits_zero(self):
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-m", "scripts.reconcile_timeseries"],
            cwd=ROOT, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("reconciliation passed", result.stdout)


class TestHealthCountMechanism(unittest.TestCase):
    """One recount, shared by the release writer and any repair."""

    def test_the_count_is_read_from_the_series(self):
        from scripts.health_endpoints import observation_count

        self.assertEqual(observation_count(ROOT / TIMESERIES_RELATIVE),
                         len(repo_timeseries()["observations"]))

    def test_an_unreadable_series_yields_no_count(self):
        from scripts.health_endpoints import observation_count, sync_observation_count

        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "absent.json"
            self.assertIsNone(observation_count(missing))
            broken = Path(tmp) / "broken.json"
            broken.write_text("{ not json")
            self.assertIsNone(observation_count(broken))
            health = {"observations_count": 940}
            sync_observation_count(health, missing)
            self.assertNotIn("observations_count", health,
                             "a stale count must be dropped, never kept")

    def test_syncing_touches_nothing_but_the_count(self):
        """A repair must not restate when a release was published."""
        from scripts.health_endpoints import sync_observation_count

        health = load(ROOT / REPO_HEALTH_RELATIVE)
        before = deepcopy(health)
        sync_observation_count(health, ROOT / TIMESERIES_RELATIVE)
        differing = {k for k in set(before) | set(health)
                     if before.get(k) != health.get(k)}
        self.assertEqual(differing, set())
        for field in ("latest_period", "last_updated", "build_timestamp"):
            with self.subTest(field=field):
                self.assertEqual(health[field], before[field])

    def test_the_release_writer_uses_the_shared_recount(self):
        import inspect

        from scripts.compute_dmi import update_health_json

        source = inspect.getsource(update_health_json)
        self.assertIn("sync_observation_count", source)

    def test_replaying_the_repair_restates_no_release_date(self):
        """The mechanism itself, run against the frozen pre-repair tree."""
        tree = _IsolatedTree(PRE_REPAIR_TREE)
        self.addCleanup(tree.close)
        before = load(tree.health_path)
        sync_observation_count(before, tree.timeseries_path)
        self.assertEqual(before["observations_count"],
                         PRE_REPAIR_OBSERVATIONS)

        run_updater(tree, RESTORED)
        after = load(tree.health_path)
        sync_observation_count(after, tree.timeseries_path)
        self.assertEqual(after["observations_count"], RESTORED_OBSERVATIONS)
        self.assertEqual(without(before, "observations_count"),
                         without(after, "observations_count"))
        self.assertEqual(after["latest_period"], before["latest_period"])
        self.assertEqual(after["last_updated"], before["last_updated"])


if __name__ == "__main__":
    unittest.main()
