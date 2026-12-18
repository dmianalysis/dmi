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
from scripts.weights_identity import (
    APPROVED_IDENTITIES_PATH,
    WeightsIdentityError,
    assert_approved_weights,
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
        self.assertEqual(POLICY["enforced_identity"], "numeric_digest")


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

    def test_a_future_vintage_with_the_approved_identity_is_accepted(self):
        """Authorized replay and a simulated future release still work."""
        with _Curated() as curated:
            rows = legacy_document()["rows"]
            write_rows(curated / "weights_by_group_2024.json", rows, weights_year=2024)
            write_rows(curated / ALIAS, rows, weights_year=2024)
            record = assert_approved_weights(2024, curated_dir=curated)
        self.assertEqual(record["approval_id"], APPROVED["approval_id"])

    def test_disagreeing_years_are_rejected(self):
        with _Curated() as curated:
            document = legacy_document()
            document["weights_year"] = 2024
            (curated / ALIAS).write_text(json.dumps(document))
            with self.assertRaises(WeightsIdentityError) as caught:
                assert_approved_weights(2023, curated_dir=curated)
        self.assertIn("declares weights_year", str(caught.exception))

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

    def test_a_simulated_future_release_with_the_approved_identity_passes(self):
        with self._tree() as tree:
            self._stage(tree)
            curated = tree.root / "data" / "curated"
            rows = legacy_document()["rows"]
            write_rows(curated / "weights_by_group_2024.json", rows,
                       weights_year=2024)
            write_rows(curated / ALIAS, rows, weights_year=2024)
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
