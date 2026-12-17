#!/usr/bin/env python3
"""The published series reconciled against the release manifest.

January 2026 was published — release artifact, release note, manifest
entry, all on 2026-01-16 — and its five time-series rows were never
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

  permit    890 of the 945 observations predate the manifest and have no
            entry in it; they are legitimate history. Two calendar
            months are absent on purpose — October 2025 unclassified,
            October 2026 a reviewed exception. None of that is a defect
            and none of it may be reported as one.

Every destructive test runs against an isolated copy of the tree. The
repository's own published data is read, never written. Offline: no
network, no clock, no environment.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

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

ROOT = Path(__file__).resolve().parents[1]

#: The month restored by this change, and the release that is its only
#: economic source.
RESTORED = "2026-01"
#: Absent on purpose, and not defects: see the known-issues document.
UNCLASSIFIED_GAP = "2025-10"
APPROVED_GAP = "2026-10"


def load(path: Path) -> dict:
    return json.loads(path.read_text())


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

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "tree"
        for relative in ("data/outputs", "registry", "web"):
            source = ROOT / relative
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

    def timeseries(self) -> dict:
        return load(self.timeseries_path)

    # -- writing ---------------------------------------------------------
    def write_timeseries(self, doc: dict) -> None:
        self.timeseries_path.write_text(json.dumps(doc, indent=2))

    def write_health(self, doc: dict) -> None:
        self.health_path.write_text(json.dumps(doc, indent=2))

    def write_manifest(self, doc: dict) -> None:
        self.manifest_path.write_text(json.dumps(doc, indent=2))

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

    def test_rerunning_the_updater_is_a_no_op(self):
        tree = _IsolatedTree()
        self.addCleanup(tree.close)
        import subprocess
        import sys

        before = tree.timeseries_path.read_bytes()
        result = subprocess.run(
            [sys.executable, "-m", "scripts.update_timeseries", RESTORED],
            cwd=tree.root, capture_output=True, text=True,
            env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(tree.timeseries_path.read_bytes(), before,
                         "a second restoration must change nothing")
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

    def test_the_pre_repair_series_would_have_failed_the_control(self):
        """§4: the exact state this repair corrected.

        Built by removing January from the restored series, which is
        what the published series held before this change: 940
        observations across 188 months, January alone missing.
        """
        self.tree.mutate_timeseries(
            lambda rows: [o for o in rows if o["period"] != RESTORED])
        doc = self.tree.timeseries()
        self.assertEqual(len(doc["observations"]), 940)
        self.assertEqual(len({o["period"] for o in doc["observations"]}), 188)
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
        health = load(self.tree.health_path)
        health["observations_count"] = 940
        self.tree.write_health(health)
        self.assertCaught(
            "health.json advertises observations_count 940 but the time "
            "series holds 945 observations")

    def test_a_missing_health_count_is_caught(self):
        health = load(self.tree.health_path)
        del health["observations_count"]
        self.tree.write_health(health)
        self.assertCaught("advertises observations_count None")

    def test_the_stale_pre_repair_health_count_is_caught(self):
        """940 against a 945-observation series: the repair's own risk."""
        health = load(self.tree.health_path)
        health["observations_count"] = 940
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
        """890 of 945 observations predate the manifest and are correct."""
        manifest_ids = set(release_ids())
        observations = repo_timeseries()["observations"]
        pre_manifest = [o for o in observations
                        if o["period"] not in manifest_ids]
        self.assertEqual(len(pre_manifest), 890)
        self.assertEqual(len(observations) - len(pre_manifest), 55)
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

    def test_october_2025_keeps_its_classification(self):
        registry = load(ROOT / REGISTRY_RELATIVE)
        self.assertNotIn(UNCLASSIFIED_GAP,
                         {p["release_id"] for p in registry["periods"]})

    def test_october_2026_keeps_its_classification(self):
        registry = load(ROOT / REGISTRY_RELATIVE)
        entry = next(p for p in registry["periods"]
                     if p["release_id"] == APPROVED_GAP)
        self.assertEqual(entry["approved_in"], "dmianalysis/dmi#40")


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

    def test_the_release_date_was_not_restated_by_the_repair(self):
        """November 2026's publication date is untouched by this change."""
        health = load(ROOT / REPO_HEALTH_RELATIVE)
        self.assertEqual(health["latest_period"], "2026-11")
        self.assertEqual(health["last_updated"], "2026-12-16")


if __name__ == "__main__":
    unittest.main()
