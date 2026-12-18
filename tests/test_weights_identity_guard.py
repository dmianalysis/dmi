"""The operational weights boundary must refuse an unapproved weight set.

Weights reach a release through two files: the monthly workflow reads
``weights_year`` from ``data/curated/weights_by_group_latest.json`` and
``scripts.compute_dmi_release`` opens
``data/curated/weights_by_group_<weights_year>.json``. The existing vintage
gate only reacts when the *year* changes, so replacing the numbers inside an
already-published vintage passed every check: no year moved, every group still
summed to one, and every schema still validated.

These tests replace the alias, the year file, and both together, in disposable
copies, with each candidate and with a balanced mutation that still sums to
one, and require rejection before any release output is written. They also
confirm that the unmodified legacy path and a simulated future release
carrying the approved identity still pass.

The expected identity comes from the committed pin in
``registry/policies/approved_weight_identities_v0_1.json``, never from the
documents under test.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dmi_pipeline.agents.ce_weights_builder import numeric_digest
import scripts.weights_identity as weights_identity_module
from scripts.weights_identity import (
    APPROVED_IDENTITIES_PATH,
    REQUIRED_APPROVAL_FIELDS,
    WeightsIdentityError,
    assert_approved_weights,
    canonical_digest,
    weights_identity,
)

ROOT = Path(__file__).resolve().parents[1]
CURATED = ROOT / "data" / "curated"
ALIAS = "weights_by_group_latest.json"
YEAR_FILE = "weights_by_group_2023.json"
POLICY = json.loads(APPROVED_IDENTITIES_PATH.read_text())
APPROVED = POLICY["approved"][0]


def legacy_document() -> dict:
    return json.loads((CURATED / YEAR_FILE).read_text())


def candidate_rows(candidate_id: str) -> list:
    """Build a candidate's rows from the frozen fixture, not from the builder."""
    fixture = json.loads(
        (ROOT / "tests/fixtures/ce_2023_required_cells.json").read_text()
    )
    weights = fixture["variants"][candidate_id]["weights"]
    return [
        {"group_id": group, "category_id": category, "weight": weight}
        for group in sorted(weights)
        for category, weight in sorted(weights[group].items())
    ]


def balanced_mutation(rows: list) -> list:
    """A wrong weight vector that still sums to exactly one per group.

    Moves weight from Food and beverages to Housing. A sum check cannot see
    this; the numerical identity can.
    """
    mutated = [dict(row) for row in rows]
    by_group: dict = {}
    for row in mutated:
        by_group.setdefault(row["group_id"], {})[row["category_id"]] = row
    for group, cells in by_group.items():
        shift = cells["CPI_FOOD_BEVERAGES"]["weight"] * 0.10
        cells["CPI_FOOD_BEVERAGES"]["weight"] -= shift
        cells["CPI_HOUSING"]["weight"] += shift
    return mutated


class _Curated:
    """A disposable data/curated directory seeded with the legacy pair."""

    def __enter__(self) -> Path:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "curated"
        self.path.mkdir(parents=True)
        for name in (YEAR_FILE, ALIAS):
            shutil.copy2(CURATED / name, self.path / name)
        return self.path

    def __exit__(self, *exc):
        self._tmp.cleanup()
        return False


def write_rows(path: Path, rows: list, *, weights_year: int = 2023) -> None:
    document = legacy_document()
    document["weights_year"] = weights_year
    document["rows"] = rows
    path.write_text(json.dumps(document, indent=2))


def install_test_only_approval(tree_root: Path, document: dict, *,
                               approval_id: str = "TEST_ONLY_VINTAGE") -> Path:
    """Add one explicit approval for ``document`` inside a disposable tree.

    Some tests genuinely need a weight vintage the production pin does not
    approve — a simulated 2024 release, for instance. They get an approval of
    their own, written into the tree's own copy of the policy, with
    ``APPROVED_IDENTITIES_PATH`` pointed at that copy for the duration of the
    test. The committed pin is never edited: ``TestThePinItself`` asserts it
    still holds exactly one approval, the legacy one.

    Returns the path to the test-only policy; the caller patches the module
    constant to it.
    """
    policy = json.loads(APPROVED_IDENTITIES_PATH.read_text())
    record = dict(policy["approved"][0])
    metadata = document.get("metadata", {})
    record.update(
        approval_id=approval_id,
        status="test_only",
        weights_year=document["weights_year"],
        grouping=document["grouping"],
        row_count=len(document["rows"]),
        numeric_digest=numeric_digest(document["rows"]),
        canonical_digest=canonical_digest(document),
        source_checksum=metadata.get("source_checksum"),
        source_file=metadata.get("source_file"),
        scope="Created by a test, inside a disposable tree. Never shipped.",
    )
    policy["approved"] = [policy["approved"][0], record]
    target = tree_root / "registry" / "policies" / APPROVED_IDENTITIES_PATH.name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(policy, indent=2) + "\n")
    # The guard resolves the mapping and policy artifacts relative to the policy
    # it is reading, and checks their content hashes. Put the real, unmodified
    # artifacts where this copy of the policy expects them, so the binding is
    # still enforced rather than side-stepped.
    for relative in (record["mapping_artifact"], record["policy_artifact"]):
        destination = tree_root / relative
        if not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / relative, destination)
    return target


class TestThePinItself(unittest.TestCase):

    def test_the_legacy_pair_is_pinned_by_numerical_identity(self):
        self.assertEqual(
            numeric_digest(legacy_document()["rows"]), APPROVED["numeric_digest"]
        )
        self.assertEqual(APPROVED["row_count"], 40)
        self.assertEqual(APPROVED["grouping"], "quintile")
        self.assertEqual(APPROVED["status"], "legacy_published")

    def test_exactly_one_weight_set_is_approved(self):
        self.assertEqual(len(POLICY["approved"]), 1)

    def test_both_candidates_are_recorded_as_unapproved(self):
        recorded = {entry["candidate_id"]: entry["numeric_digest"]
                    for entry in POLICY["known_unapproved"]}
        self.assertEqual(sorted(recorded), ["A", "C"])
        approved = {entry["numeric_digest"] for entry in POLICY["approved"]}
        for candidate_id, digest in recorded.items():
            with self.subTest(candidate=candidate_id):
                self.assertEqual(digest, numeric_digest(candidate_rows(candidate_id)))
                self.assertNotIn(digest, approved)

    def test_the_serialized_file_hashes_are_recorded_separately(self):
        import hashlib

        for relative, expected in APPROVED["serialized_file_sha256"].items():
            with self.subTest(relative=relative):
                body = (ROOT / relative).read_bytes()
                self.assertEqual(hashlib.sha256(body).hexdigest(), expected)
        self.assertEqual(POLICY["enforced_identity"],
                         ["numeric_digest", "canonical_digest"])


class TestTheGuard(unittest.TestCase):

    def test_the_unmodified_legacy_pair_is_approved(self):
        with _Curated() as curated:
            record = assert_approved_weights(2023, curated_dir=curated)
        self.assertEqual(record["approval_id"], APPROVED["approval_id"])

    def test_replacing_the_alias_alone_is_rejected(self):
        for candidate_id in ("C", "A"):
            with self.subTest(candidate=candidate_id), _Curated() as curated:
                write_rows(curated / ALIAS, candidate_rows(candidate_id))
                with self.assertRaises(WeightsIdentityError) as caught:
                    assert_approved_weights(2023, curated_dir=curated)
                self.assertIn("different weight sets", str(caught.exception))

    def test_replacing_the_year_file_alone_is_rejected(self):
        for candidate_id in ("C", "A"):
            with self.subTest(candidate=candidate_id), _Curated() as curated:
                write_rows(curated / YEAR_FILE, candidate_rows(candidate_id))
                with self.assertRaises(WeightsIdentityError) as caught:
                    assert_approved_weights(2023, curated_dir=curated)
                self.assertIn("different weight sets", str(caught.exception))

    def test_replacing_both_together_is_rejected(self):
        """The case every existing check passes: same year, sums still one."""
        for candidate_id in ("C", "A"):
            with self.subTest(candidate=candidate_id), _Curated() as curated:
                rows = candidate_rows(candidate_id)
                write_rows(curated / ALIAS, rows)
                write_rows(curated / YEAR_FILE, rows)
                for group in ("Q1", "Q2", "Q3", "Q4", "Q5"):
                    total = sum(r["weight"] for r in rows if r["group_id"] == group)
                    self.assertLess(abs(total - 1.0), 1e-12)
                with self.assertRaises(WeightsIdentityError) as caught:
                    assert_approved_weights(2023, curated_dir=curated)
                message = str(caught.exception)
                self.assertIn("not an approved weight set", message)
                self.assertIn("separate human review", message)

    def test_a_balanced_mutation_under_the_same_year_is_rejected(self):
        with _Curated() as curated:
            rows = balanced_mutation(legacy_document()["rows"])
            write_rows(curated / ALIAS, rows)
            write_rows(curated / YEAR_FILE, rows)
            for group in ("Q1", "Q2", "Q3", "Q4", "Q5"):
                total = sum(r["weight"] for r in rows if r["group_id"] == group)
                self.assertLess(abs(total - 1.0), 1e-12, group)
            with self.assertRaises(WeightsIdentityError) as caught:
                assert_approved_weights(2023, curated_dir=curated)
        self.assertIn("not an approved weight set", str(caught.exception))

    def test_a_cross_group_swap_is_rejected(self):
        with _Curated() as curated:
            swap = {"Q1": "Q5", "Q5": "Q1"}
            rows = [{**row, "group_id": swap.get(row["group_id"], row["group_id"])}
                    for row in legacy_document()["rows"]]
            write_rows(curated / ALIAS, rows)
            write_rows(curated / YEAR_FILE, rows)
            with self.assertRaises(WeightsIdentityError):
                assert_approved_weights(2023, curated_dir=curated)

    def test_reserializing_the_same_numbers_is_still_approved(self):
        """The enforced identity is numerical, not a file hash."""
        with _Curated() as curated:
            document = legacy_document()
            (curated / YEAR_FILE).write_text(json.dumps(document, indent=7))
            (curated / ALIAS).write_text(
                json.dumps(document, separators=(",", ":"))
            )
            record = assert_approved_weights(2023, curated_dir=curated)
        self.assertEqual(record["approval_id"], APPROVED["approval_id"])

    def test_relabelling_the_approved_set_as_a_later_vintage_is_refused(self):
        """The same 40 numbers under weights_year 2024 are not approved.

        This is the whole point of binding approval to the document rather than
        to the numbers. An earlier version of this test asserted the opposite
        and passed.
        """
        with _Curated() as curated:
            rows = legacy_document()["rows"]
            write_rows(curated / "weights_by_group_2024.json", rows,
                       weights_year=2024)
            write_rows(curated / ALIAS, rows, weights_year=2024)
            with self.assertRaises(WeightsIdentityError) as caught:
                assert_approved_weights(2024, curated_dir=curated)
        message = str(caught.exception)
        self.assertIn("covers weights_year=2023", message)
        self.assertIn("A later weight vintage needs", message)

    def test_an_explicit_test_only_approval_admits_another_vintage(self):
        """A different vintage is admitted only by approving it explicitly."""
        with _Curated() as curated:
            tree_root = curated.parent
            rows = legacy_document()["rows"]
            write_rows(curated / "weights_by_group_2024.json", rows,
                       weights_year=2024)
            write_rows(curated / ALIAS, rows, weights_year=2024)
            document = json.loads((curated / "weights_by_group_2024.json").read_text())
            policy = install_test_only_approval(tree_root, document)
            with patch.object(weights_identity_module,
                              "APPROVED_IDENTITIES_PATH", policy):
                approval = assert_approved_weights(
                    2024, curated_dir=curated, repo_root=ROOT)
        self.assertEqual(approval["approval_id"], "TEST_ONLY_VINTAGE")
        self.assertEqual(approval["weights_year"], 2024)

    def test_disagreeing_years_are_rejected(self):
        with _Curated() as curated:
            document = legacy_document()
            document["weights_year"] = 2024
            (curated / ALIAS).write_text(json.dumps(document))
            with self.assertRaises(WeightsIdentityError) as caught:
                assert_approved_weights(2023, curated_dir=curated)
        message = str(caught.exception)
        self.assertIn("describe themselves differently", message)
        self.assertIn("weights_year", message)

    def test_a_requested_year_that_does_not_match_the_files_is_rejected(self):
        with _Curated() as curated:
            rows = legacy_document()["rows"]
            write_rows(curated / "weights_by_group_2024.json", rows, weights_year=2023)
            with self.assertRaises(WeightsIdentityError) as caught:
                assert_approved_weights(2024, curated_dir=curated)
        self.assertIn("not the requested weights_year", str(caught.exception))

    def test_a_missing_alias_is_rejected(self):
        with _Curated() as curated:
            (curated / ALIAS).unlink()
            with self.assertRaises(WeightsIdentityError) as caught:
                assert_approved_weights(2023, curated_dir=curated)
        self.assertIn("missing weights document", str(caught.exception))

    def test_a_missing_year_file_is_rejected(self):
        with _Curated() as curated:
            with self.assertRaises(WeightsIdentityError):
                assert_approved_weights(1999, curated_dir=curated)

    def test_a_malformed_document_is_rejected(self):
        with _Curated() as curated:
            (curated / YEAR_FILE).write_text("{not json")
            with self.assertRaises(WeightsIdentityError) as caught:
                assert_approved_weights(2023, curated_dir=curated)
        self.assertIn("not valid JSON", str(caught.exception))

    def test_duplicate_keys_are_rejected(self):
        with _Curated() as curated:
            rows = legacy_document()["rows"]
            write_rows(curated / YEAR_FILE, rows + [dict(rows[0])])
            with self.assertRaises(WeightsIdentityError) as caught:
                assert_approved_weights(2023, curated_dir=curated)
        self.assertIn("duplicate weight key", str(caught.exception))

    def test_an_approved_digest_cannot_carry_a_different_shape(self):
        """A document whose digest matches but whose grouping does not."""
        with _Curated() as curated:
            for name in (ALIAS, YEAR_FILE):
                document = json.loads((curated / name).read_text())
                document["grouping"] = "decile"
                (curated / name).write_text(json.dumps(document))
            with self.assertRaises(WeightsIdentityError) as caught:
                assert_approved_weights(2023, curated_dir=curated)
        self.assertIn("expects grouping", str(caught.exception))

    def test_a_non_numeric_weight_is_rejected(self):
        with _Curated() as curated:
            rows = [dict(row) for row in legacy_document()["rows"]]
            rows[0]["weight"] = "0.3"
            write_rows(curated / YEAR_FILE, rows)
            with self.assertRaises(WeightsIdentityError) as caught:
                assert_approved_weights(2023, curated_dir=curated)
        self.assertIn("is not a number", str(caught.exception))

    def test_the_identity_summary_reports_what_it_checked(self):
        summary = weights_identity(legacy_document(), "legacy")
        self.assertEqual(summary["row_count"], 40)
        self.assertEqual(summary["group_ids"], ["Q1", "Q2", "Q3", "Q4", "Q5"])
        self.assertEqual(summary["category_ids"], sorted(APPROVED["category_ids"]))
        self.assertEqual(summary["numeric_digest"], APPROVED["numeric_digest"])


class TestTheReleaseBoundary(unittest.TestCase):
    """The guard must stop a release runner before it writes anything."""

    PERIOD = "2026-11"

    def _tree(self):
        from tests.test_release_finalization import _RealTree

        tree = _RealTree()
        return tree

    def _stage(self, tree):
        """Seed a disposable tree with registry, curated weights and inputs."""
        from tests.test_reference_period_staging import FakeBLS, _quiet
        from scripts import test_bls_api as fetch

        shutil.copytree(ROOT / "registry", tree.root / "registry",
                        dirs_exist_ok=True)
        shutil.copytree(ROOT / "data" / "curated", tree.root / "data" / "curated")
        bls = FakeBLS(last_published=self.PERIOD)
        with bls.installed(), _quiet():
            fetch.acquire(self.PERIOD)
        return bls

    def _run(self, spec="baseline", weights_year=2023):
        from scripts.compute_dmi_release import main as compute_release
        from tests.test_reference_period_staging import _quiet

        with patch.object(sys, "argv", [
            "compute_dmi_release", self.PERIOD, "--spec", spec,
            "--weights-year", str(weights_year),
        ]), _quiet():
            return compute_release()

    def _outputs_snapshot(self, tree):
        return {
            path.relative_to(tree.root): path.read_bytes()
            for path in sorted(tree.root.rglob("*"))
            if path.is_file() and "data/outputs" in path.as_posix()
        }

    def test_the_unmodified_legacy_path_computes_normally(self):
        with self._tree() as tree:
            self._stage(tree)
            self.assertEqual(self._run(), 0)
            self.assertTrue(
                (tree.outputs / f"dmi_release_{self.PERIOD}.json").is_file()
            )

    def test_a_replaced_weight_set_is_refused_before_anything_is_written(self):
        for candidate_id in ("C", "A"):
            with self.subTest(candidate=candidate_id), self._tree() as tree:
                self._stage(tree)
                curated = tree.root / "data" / "curated"
                target = tree.outputs / f"dmi_release_{self.PERIOD}.json"
                target.unlink(missing_ok=True)
                rows = candidate_rows(candidate_id)
                write_rows(curated / ALIAS, rows)
                write_rows(curated / YEAR_FILE, rows)
                before = self._outputs_snapshot(tree)
                with self.assertRaises(SystemExit) as caught:
                    self._run()
                message = str(caught.exception)
                self.assertIn("Refusing to compute", message)
                self.assertIn("not an approved weight set", message)
                self.assertFalse(target.exists())
                self.assertEqual(self._outputs_snapshot(tree), before)

    def test_a_balanced_mutation_is_refused_for_both_specifications(self):
        for spec in ("baseline", "slack_plus"):
            with self.subTest(spec=spec), self._tree() as tree:
                self._stage(tree)
                curated = tree.root / "data" / "curated"
                rows = balanced_mutation(legacy_document()["rows"])
                write_rows(curated / ALIAS, rows)
                write_rows(curated / YEAR_FILE, rows)
                before = self._outputs_snapshot(tree)
                with self.assertRaises(SystemExit):
                    self._run(spec=spec)
                self.assertEqual(self._outputs_snapshot(tree), before)

    def test_replacing_only_the_alias_is_refused(self):
        with self._tree() as tree:
            self._stage(tree)
            curated = tree.root / "data" / "curated"
            write_rows(curated / ALIAS, candidate_rows("C"))
            before = self._outputs_snapshot(tree)
            with self.assertRaises(SystemExit) as caught:
                self._run()
            self.assertIn("different weight sets", str(caught.exception))
            self.assertEqual(self._outputs_snapshot(tree), before)

    def test_a_later_reference_month_on_approved_2023_weights_passes(self):
        """A future release is normal; a future weight vintage is not.

        The reference period here is later than any published one, and the
        weights are the approved 2023 set, unmodified. That must compute.
        """
        with self._tree() as tree:
            self._stage(tree)
            self.assertEqual(self._run(), 0)
            raw = json.loads(
                (tree.outputs / f"dmi_release_{self.PERIOD}.json").read_text()
            )
            self.assertEqual(raw["parameters"]["weights_year"], 2023)

    def test_a_later_weight_vintage_is_refused_without_its_own_approval(self):
        with self._tree() as tree:
            self._stage(tree)
            curated = tree.root / "data" / "curated"
            rows = legacy_document()["rows"]
            write_rows(curated / "weights_by_group_2024.json", rows,
                       weights_year=2024)
            write_rows(curated / ALIAS, rows, weights_year=2024)
            target = tree.outputs / f"dmi_release_{self.PERIOD}.json"
            target.unlink(missing_ok=True)
            before = self._outputs_snapshot(tree)
            with self.assertRaises(SystemExit) as caught:
                self._run(weights_year=2024)
            self.assertIn("A later weight vintage needs", str(caught.exception))
            self.assertFalse(target.exists())
            self.assertEqual(self._outputs_snapshot(tree), before)

    def test_a_simulated_future_vintage_passes_with_a_test_only_approval(self):
        """The production pin stays immutable; the tree gets its own approval."""
        with self._tree() as tree:
            self._stage(tree)
            curated = tree.root / "data" / "curated"
            rows = legacy_document()["rows"]
            write_rows(curated / "weights_by_group_2024.json", rows,
                       weights_year=2024)
            write_rows(curated / ALIAS, rows, weights_year=2024)
            document = json.loads(
                (curated / "weights_by_group_2024.json").read_text())
            policy = install_test_only_approval(tree.root, document)
            with patch.object(weights_identity_module,
                              "APPROVED_IDENTITIES_PATH", policy):
                self.assertEqual(self._run(weights_year=2024), 0)
            raw = json.loads(
                (tree.outputs / f"dmi_release_{self.PERIOD}.json").read_text()
            )
            self.assertEqual(raw["parameters"]["weights_year"], 2024)

    def test_the_repository_weights_are_untouched_by_these_tests(self):
        import hashlib

        for relative, expected in APPROVED["serialized_file_sha256"].items():
            with self.subTest(relative=relative):
                self.assertEqual(
                    hashlib.sha256((ROOT / relative).read_bytes()).hexdigest(),
                    expected,
                )


if __name__ == "__main__":
    unittest.main()


# --------------------------------------------------------------------------
# regressions: approval must bind the whole identity, and the checked data
# must be consumed once
# --------------------------------------------------------------------------


class TestApprovalBindsTheWholeIdentity(unittest.TestCase):
    """The same forty approved numbers, in a document that misdescribes itself.

    Every case here was accepted by the first implementation, which matched an
    approval on ``numeric_digest`` alone. None of them changes a single weight.
    """

    def _refused(self, mutate, *, requested_year=2023):
        with _Curated() as curated:
            mutate(curated)
            with self.assertRaises(WeightsIdentityError) as caught:
                assert_approved_weights(requested_year, curated_dir=curated)
        return str(caught.exception)

    @staticmethod
    def _edit(path: Path, change) -> None:
        document = json.loads(path.read_text())
        change(document)
        path.write_text(json.dumps(document, indent=2) + "\n")

    def _both(self, curated: Path, change) -> None:
        for name in (YEAR_FILE, ALIAS):
            self._edit(curated / name, change)

    def test_both_files_relabelled_as_2024_are_refused(self):
        def mutate(curated):
            self._both(curated, lambda d: d.__setitem__("weights_year", 2024))
            (curated / YEAR_FILE).rename(curated / "weights_by_group_2024.json")

        message = self._refused(mutate, requested_year=2024)
        self.assertIn("covers weights_year=2023", message)

    def test_an_all_zero_source_checksum_is_refused(self):
        message = self._refused(lambda c: self._both(
            c, lambda d: d["metadata"].__setitem__("source_checksum", "0" * 64)))
        self.assertIn("expects source_checksum=", message)

    def test_a_different_source_file_is_refused(self):
        message = self._refused(lambda c: self._both(
            c, lambda d: d["metadata"].__setitem__(
                "source_file", "data/raw/somewhere_else.xlsx")))
        self.assertIn("expects source_file=", message)

    def test_candidate_metadata_is_refused_however_it_is_worded(self):
        def mutate(curated):
            def change(document):
                document["metadata"]["candidate_id"] = "C"
                document["metadata"]["mapping_id"] = (
                    "ce_table_to_cpi_major_groups_corrected_v0_2")
                document["metadata"]["authorized_for_publication"] = False
            self._both(curated, change)

        message = self._refused(mutate)
        self.assertIn("metadata declares", message)
        self.assertIn("candidates are not approved", message)

    def test_an_alias_that_claims_deciles_is_refused(self):
        message = self._refused(lambda c: self._edit(
            c / ALIAS, lambda d: d.__setitem__("grouping", "decile")))
        self.assertIn("describe themselves differently", message)
        self.assertIn("grouping", message)

    def test_a_year_file_that_claims_deciles_is_refused(self):
        message = self._refused(lambda c: self._edit(
            c / YEAR_FILE, lambda d: d.__setitem__("grouping", "decile")))
        self.assertIn("describe themselves differently", message)

    def test_an_added_metadata_field_nobody_anticipated_is_refused(self):
        """The canonical digest is the backstop for anything not named above."""
        message = self._refused(lambda c: self._both(
            c, lambda d: d["metadata"].__setitem__("reviewed_by", "nobody")))
        self.assertIn("canonical_digest does not match", message)

    def test_reformatting_the_files_is_still_approved(self):
        """Whitespace and key order must stay harmless."""
        with _Curated() as curated:
            for name in (YEAR_FILE, ALIAS):
                document = json.loads((curated / name).read_text())
                reordered = {k: document[k] for k in reversed(list(document))}
                (curated / name).write_text(
                    json.dumps(reordered, indent=8, sort_keys=False))
            approval = assert_approved_weights(2023, curated_dir=curated)
        self.assertEqual(approval["approval_id"], APPROVED["approval_id"])

    def test_the_approval_record_is_complete(self):
        for field in REQUIRED_APPROVAL_FIELDS:
            with self.subTest(field=field):
                self.assertIsNotNone(APPROVED.get(field), field)
        self.assertEqual(APPROVED["weights_year"], 2023)
        self.assertEqual(
            APPROVED["canonical_digest"],
            canonical_digest(legacy_document()),
        )

    def test_an_incomplete_approval_record_is_refused(self):
        for field in ("weights_year", "canonical_digest", "source_checksum",
                      "metadata_must_not_declare", "mapping_artifact_sha256"):
            with self.subTest(dropped=field), _Curated() as curated:
                policy = json.loads(APPROVED_IDENTITIES_PATH.read_text())
                policy["approved"][0].pop(field)
                path = curated.parent / "partial_policy.json"
                path.write_text(json.dumps(policy))
                with self.assertRaises(WeightsIdentityError) as caught:
                    assert_approved_weights(2023, curated_dir=curated,
                                            policy_path=path, repo_root=ROOT)
                message = str(caught.exception)
                self.assertIn("is incomplete", message)
                self.assertIn(field, message)

    def test_two_approvals_of_the_same_document_are_refused_as_ambiguous(self):
        with _Curated() as curated:
            policy = json.loads(APPROVED_IDENTITIES_PATH.read_text())
            policy["approved"].append(dict(policy["approved"][0],
                                           approval_id="A_SECOND_OPINION"))
            path = curated.parent / "ambiguous_policy.json"
            path.write_text(json.dumps(policy))
            with self.assertRaises(WeightsIdentityError) as caught:
                assert_approved_weights(2023, curated_dir=curated,
                                        policy_path=path, repo_root=ROOT)
        message = str(caught.exception)
        self.assertIn("duplicate canonical_digest", message)
        self.assertIn("unambiguous", message)

    def test_a_repeated_approval_id_is_refused(self):
        with _Curated() as curated:
            policy = json.loads(APPROVED_IDENTITIES_PATH.read_text())
            twin = dict(policy["approved"][0], canonical_digest="f" * 64)
            policy["approved"].append(twin)
            path = curated.parent / "twin_policy.json"
            path.write_text(json.dumps(policy))
            with self.assertRaises(WeightsIdentityError) as caught:
                assert_approved_weights(2023, curated_dir=curated,
                                        policy_path=path, repo_root=ROOT)
        self.assertIn("duplicate approval_id", str(caught.exception))

    def test_the_reviewed_mapping_and_policy_are_bound_by_content(self):
        for field in ("mapping_artifact", "policy_artifact"):
            with self.subTest(artifact=field), _Curated() as curated:
                tree = curated.parent
                policy = json.loads(APPROVED_IDENTITIES_PATH.read_text())
                record = policy["approved"][0]
                for relative in (record["mapping_artifact"],
                                 record["policy_artifact"]):
                    destination = tree / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(ROOT / relative, destination)
                tampered = tree / record[field]
                tampered.write_text(tampered.read_text() + "\n")
                path = tree / "registry" / "policies" / APPROVED_IDENTITIES_PATH.name
                path.write_text(json.dumps(policy))
                with self.assertRaises(WeightsIdentityError) as caught:
                    assert_approved_weights(2023, curated_dir=curated,
                                            policy_path=path, repo_root=tree)
                message = str(caught.exception)
                self.assertIn("needs its own approval", message)
                self.assertIn(record[field], message)

    def test_the_committed_pin_approves_exactly_the_legacy_document(self):
        """The production pin stays immutable; test-only approvals are not in it."""
        self.assertEqual(len(POLICY["approved"]), 1)
        self.assertEqual(POLICY["approved"][0]["approval_id"],
                         "LEGACY_CE2023_QUINTILE_V0_1")
        self.assertEqual(
            sorted(entry["candidate_id"] for entry in POLICY["known_unapproved"]),
            ["A", "C"],
        )
        approved_digests = {entry["numeric_digest"] for entry in POLICY["approved"]}
        for entry in POLICY["known_unapproved"]:
            self.assertNotIn(entry["numeric_digest"], approved_digests)


class TestTheCheckedDataIsConsumedOnce(unittest.TestCase):
    """The rows the guard verified must be the rows the release computes from.

    The first implementation approved the year file and then let the calculator
    reopen it. Replacing it in between was not detected: both specifications
    exited 0 and the synthetic median moved from 7.54346 to 7.26201.

    The probe here is deliberately not a bare mock. It asserts that the swap
    actually fired, that the file on disk really does hold candidate C
    afterwards, that the rows reaching the calculation are still P's, and that
    the published median is unchanged — and a companion test proves C would in
    fact have changed it, so an unchanged result cannot be mistaken for weights
    that never mattered.
    """

    PERIOD = "2026-11"
    #: The reference month's Food and Beverages level is lifted by this factor
    #: so that the food weight, which is where C differs most from P, moves the
    #: result. Without it a substitution could pass unnoticed.
    FOOD_BUMP = 1.02

    def _tree(self):
        from tests.test_release_finalization import _RealTree
        return _RealTree()

    def _stage(self, tree):
        from tests.test_reference_period_staging import FakeBLS, _quiet
        from scripts import test_bls_api as fetch

        shutil.copytree(ROOT / "registry", tree.root / "registry",
                        dirs_exist_ok=True)
        shutil.copytree(ROOT / "data" / "curated", tree.root / "data" / "curated")
        bls = FakeBLS(last_published=self.PERIOD)
        with bls.installed(), _quiet():
            fetch.acquire(self.PERIOD)

        staging = tree.root / "data" / "staging"
        bumped = 0
        for path in sorted(staging.glob("cpi_levels_*.json")):
            document = json.loads(path.read_text())
            for row in document["data"]:
                if str(row.get("period")) == self.PERIOD:
                    row["CPI_FOOD_BEVERAGES"] *= self.FOOD_BUMP
                    bumped += 1
            path.write_text(json.dumps(document, indent=2))
        if bumped != 1:
            raise AssertionError(
                f"expected one reference-month food level to bump, bumped {bumped}"
            )
        # FakeBLS stages U-3 only; slack_plus needs a U-6 series. The level is
        # irrelevant to what is being probed, so it is derived offline.
        for u3 in sorted(staging.glob("slack_u3_*.json")):
            rows = json.loads(u3.read_text())
            for row in rows:
                row["value"] = round(float(row["value"]) + 3.4, 4)
            u3.with_name(u3.name.replace("slack_u3_", "slack_u6_")).write_text(
                json.dumps(rows, indent=2)
            )
        return bls

    def _run(self, tree, spec, bls, *, swap_to=None, used=None):
        import scripts.compute_dmi_release as runner
        from tests.test_reference_period_staging import _quiet

        curated = tree.root / "data" / "curated"
        fired = {"count": 0}
        patches = []

        if swap_to is not None:
            real_guard = runner.assert_approved_weights

            def swap_after_approval(*args, **kwargs):
                approval = real_guard(*args, **kwargs)
                write_rows(curated / YEAR_FILE, candidate_rows(swap_to))
                fired["count"] += 1
                return approval

            patches.append(patch.object(runner, "assert_approved_weights",
                                        swap_after_approval))

        if used is not None:
            real_compute = runner.compute_dmi_for_period

            def record(*args, **kwargs):
                frame = kwargs["weights_df"]
                used.append(numeric_digest([
                    {"group_id": g, "category_id": c, "weight": w}
                    for g, c, w in zip(frame["group_id"], frame["category_id"],
                                       frame["weight"])
                ]))
                return real_compute(*args, **kwargs)

            patches.append(patch.object(runner, "compute_dmi_for_period", record))

        with bls.installed(), patch.object(sys, "argv", [
            "compute_dmi_release", self.PERIOD, "--spec", spec,
            "--weights-year", "2023",
        ]), _quiet():
            for item in patches:
                item.start()
            try:
                code = runner.main()
            finally:
                for item in reversed(patches):
                    item.stop()
        return code, fired["count"]

    def _median(self, tree, spec):
        suffix = "_slack_plus" if spec == "slack_plus" else ""
        document = json.loads(
            (tree.outputs / f"dmi_release_{self.PERIOD}{suffix}.json").read_text()
        )
        return document["summary_metrics"]["dmi_median"]

    def test_replacing_the_year_file_after_approval_changes_nothing(self):
        for spec in ("baseline", "slack_plus"):
            with self.subTest(spec=spec):
                with self._tree() as tree:
                    bls = self._stage(tree)
                    code, _ = self._run(tree, spec, bls)
                    self.assertEqual(code, 0)
                    clean = self._median(tree, spec)

                with self._tree() as tree:
                    bls = self._stage(tree)
                    curated = tree.root / "data" / "curated"
                    used: list = []
                    code, fired = self._run(tree, spec, bls, swap_to="C",
                                            used=used)
                    # The substitution must really have happened.
                    self.assertEqual(fired, 1, "the swap never fired")
                    on_disk = json.loads((curated / YEAR_FILE).read_text())
                    self.assertEqual(numeric_digest(on_disk["rows"]),
                                     numeric_digest(candidate_rows("C")))
                    # ...and the calculation must still have used P.
                    self.assertEqual(used, [APPROVED["numeric_digest"]])
                    self.assertEqual(code, 0)
                    self.assertEqual(self._median(tree, spec), clean)

    def test_candidate_c_would_have_changed_the_result(self):
        """Without this, an unchanged median proves nothing."""
        for spec in ("baseline", "slack_plus"):
            with self.subTest(spec=spec):
                with self._tree() as tree:
                    bls = self._stage(tree)
                    code, _ = self._run(tree, spec, bls)
                    self.assertEqual(code, 0)
                    with_p = self._median(tree, spec)

                with self._tree() as tree:
                    bls = self._stage(tree)
                    curated = tree.root / "data" / "curated"
                    rows = candidate_rows("C")
                    write_rows(curated / YEAR_FILE, rows)
                    write_rows(curated / ALIAS, rows)
                    document = json.loads((curated / YEAR_FILE).read_text())
                    policy = install_test_only_approval(
                        tree.root, document, approval_id="TEST_ONLY_CANDIDATE_C")
                    with patch.object(weights_identity_module,
                                      "APPROVED_IDENTITIES_PATH", policy):
                        code, _ = self._run(tree, spec, bls)
                    self.assertEqual(code, 0)
                    with_c = self._median(tree, spec)

                self.assertNotAlmostEqual(with_p, with_c, places=3)
                self.assertAlmostEqual(with_p - with_c, 0.28144678, places=6)
