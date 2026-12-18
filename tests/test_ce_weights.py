"""CE expenditure weight extraction — mandatory offline coverage.

Every test here runs offline, with no network and no workbook binary in the
repository. Workbooks are generated into temporary directories by
``tests.ce_workbook_factory`` from ``tests/fixtures/ce_2023_required_cells.json``,
an attributed, frozen record of the cells the recipe needs.

Expected amounts and weights are derived in :class:`TestIndependentDerivation`
from those cells with plain decimal arithmetic. Nothing in the derivation calls
the production matching, aggregation or normalization code, so a fixture never
takes its expected answer from the implementation under test.

Negative cases mutate exactly one thing on top of a valid table and are run
through the real parser, so a checksum failure cannot mask a broken parser and
each failure is attributable to the rule it breaks.

Two rules are deliberately defensive and are not reachable through a generated
workbook, which is stated rather than claimed as covered:

* ``CE_SHARE_ROW_REUSED`` — the Mean/Share pairing rule already forces every
  resolved item onto its own Share row (a second label between an item and its
  Mean row fails pairing first, and a label standing on a Mean row is not a
  blank cell). The duplicate-key protection at the output end is reachable and
  is covered by :class:`TestNumericDigest`.
* ``CE_SHARE_NOT_FINITE`` — XLSX cannot carry NaN or infinity; openpyxl writes
  them as empty cells. :meth:`TestShareCellRejections.test_non_finite_source_becomes_a_missing_cell`
  proves such a cell is rejected as missing rather than read as zero.
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
import tempfile
import os
import shutil
import unittest
import dmi_pipeline.agents.ce_weights_builder as ce_builder
from dataclasses import replace
from unittest.mock import patch
from decimal import Decimal, getcontext
from pathlib import Path

from dmi_pipeline.agents.ce_weights_builder import (
    CETableError,
    CandidateError,
    SOURCE_TRUST_PINNED,
    SOURCE_TRUST_TEST_ONLY,
    UnsupportedCETable,
    build_candidate_weights,
    build_ledger_document,
    build_weights_document,
    candidate_ids,
    extract_ce_ledger,
    load_candidates_artifact,
    numeric_digest,
    rules_fingerprint,
    CODE_ROOT,
    authoritative_provenance,
    DEFAULT_CANDIDATES_PATH,
    REVIEWED_WORKBOOK_SHA256,
    reviewed_contract,
    reviewed_group_ids,
    reviewed_category_ids,
    validate_candidate_documents,
    write_candidate_outputs,
    LEDGER_VERSION, NUMERIC_DIGEST_ALGORITHM, REVIEWED_DEFINITION_SHA256,
)
from tests import ce_workbook_factory as factory
from tests.ce_workbook_factory import Row, blank, item, write_valid_2023, write_workbook

getcontext().prec = 50

REPO_ROOT = Path(__file__).resolve().parents[1]
CANDIDATES_PATH = REPO_ROOT / "registry/artifacts/ce_weight_candidates_v0_2.json"
FIXTURE = factory.load_fixture()
GROUPS = ("Q1", "Q2", "Q3", "Q4", "Q5")
CATEGORIES = (
    "CPI_APPAREL", "CPI_EDU_COMM", "CPI_FOOD_BEVERAGES", "CPI_HOUSING",
    "CPI_MEDICAL_CARE", "CPI_OTHER", "CPI_RECREATION", "CPI_TRANSPORTATION",
)


def candidates() -> dict:
    return load_candidates_artifact(CANDIDATES_PATH)


class _Tmp:
    """A temporary directory that is removed on exit."""

    def __enter__(self) -> Path:
        self._tmp = tempfile.TemporaryDirectory()
        return Path(self._tmp.name)

    def __exit__(self, *exc):
        self._tmp.cleanup()
        return False


def build(path: Path, candidate_id: str = "C", *, artifact=None, **kwargs):
    """Parse a generated workbook through the real parser.

    Generated workbooks are test-only inputs by construction: they do not hash
    to the reviewed source, and a build from one is stamped
    ``source_trust='test-only-unverified'`` so it can never be presented as the
    candidate export. The export claim itself is covered separately by
    :class:`TestTheRealSourceIsPinned`.
    """
    art = artifact or candidates()
    kwargs.setdefault("source_trust", SOURCE_TRUST_TEST_ONLY)
    ledger = extract_ce_ledger(path, "quintile", weights_year=2023,
                               candidates=art, **kwargs)
    return ledger, build_candidate_weights(ledger, candidate_id, candidates=art)


#: Every candidate in this module is built from a generated workbook, so the
#: shared rules digest is the one the committed artifact declares.
RULES_SHA256 = rules_fingerprint(candidates()["common_rules"])


def repin(artifact: dict) -> dict:
    """Re-pin a deliberately altered ruleset so it describes itself truthfully.

    ``build_candidate_weights`` refuses any artifact whose candidate labels do
    not agree with ``common_rules.reviewed_variants``. A test that reduces the
    recipe is writing a different, self-consistent ruleset on purpose, so the
    pin is recomputed for it here. Tests that mean to break the binding mutate
    the artifact *after* this, and :class:`TestCandidateBinding` checks that an
    unre-pinned change is refused.
    """
    rules = artifact["common_rules"]
    sha = rules_fingerprint(rules)
    rules["reviewed_variants"] = {
        variant["candidate_id"]: {
            "mapping_id": variant["mapping_id"],
            "food_numerator_add_ce_items":
                list(variant["food_numerator"]["add_ce_items"]),
            "rules_sha256": sha,
            "artifact_version": str(artifact.get("artifact_version")),
        }
        for variant in artifact["variants"]
    }
    return artifact


def valid_build(tmp: Path, candidate_id: str = "C", **kwargs):
    return build(write_valid_2023(tmp / "ce.xlsx", **kwargs), candidate_id)


# --------------------------------------------------------------------------
# the fixture, and expectations derived from it without the builder
# --------------------------------------------------------------------------


class TestFixtureProvenance(unittest.TestCase):
    """The frozen fixture must carry enough provenance to be auditable."""

    def test_attribution_is_complete(self):
        attribution = FIXTURE["attribution"]
        for field in ("publisher", "survey", "table", "bls_table_number",
                      "calendar_year", "source_url", "workbook_sha256",
                      "worksheet", "units"):
            self.assertTrue(attribution.get(field), field)
        self.assertEqual(len(attribution["workbook_sha256"]), 64)
        self.assertTrue(attribution["source_url"].startswith("https://www.bls.gov/"))
        self.assertEqual(attribution["calendar_year"], 2023)
        self.assertEqual(attribution["bls_table_number"], 1101)
        self.assertTrue(FIXTURE["extraction_notes"])

    def test_every_cell_carries_its_coordinates(self):
        for label, cell in FIXTURE["cells"].items():
            for field in ("indent", "label_row", "mean_row", "share_row",
                          "disposition"):
                self.assertIn(field, cell, label)
            self.assertEqual(cell["share_row"], cell["mean_row"] + 1, label)
            self.assertEqual(set(cell["shares"]), set(GROUPS), label)

    def test_the_fixture_matches_the_pinned_source_workbook(self):
        self.assertEqual(
            FIXTURE["attribution"]["workbook_sha256"],
            candidates()["applies_to"]["workbook_sha256"],
        )

    def test_fourteen_top_level_parents_and_one_nested_requirement(self):
        top = [l for l, c in FIXTURE["cells"].items() if c["indent"] == 2]
        nested = [l for l, c in FIXTURE["cells"].items() if c["indent"] > 2]
        self.assertEqual(len(top), 14)
        self.assertEqual(nested, ["Telephone services"])
        self.assertEqual(FIXTURE["cells"]["Telephone services"]["parent_label"],
                         "Housing")


class TestIndependentDerivation(unittest.TestCase):
    """Derive the expected answers from the cells, without the builder.

    This recomputes the whole recipe in decimal arithmetic from the fixture's
    cell values. It imports no matching, aggregation or normalization helper.
    """

    RECIPE = {
        "CPI_FOOD_BEVERAGES": (["Food"], []),
        "CPI_HOUSING": (["Housing"], ["Telephone services"]),
        "CPI_APPAREL": (["Apparel and services"], []),
        "CPI_TRANSPORTATION": (["Transportation"], []),
        "CPI_MEDICAL_CARE": (["Healthcare"], []),
        "CPI_RECREATION": (["Entertainment", "Reading"], []),
        "CPI_EDU_COMM": (["Education", "Telephone services"], []),
        "CPI_OTHER": (["Personal care products and services",
                       "Tobacco products and smoking supplies",
                       "Miscellaneous"], []),
    }
    EXCLUSIONS = ("Cash contributions", "Personal insurance and pensions")

    def share(self, label, group):
        return Decimal(FIXTURE["cells"][label]["shares"][group])

    def amounts(self, variant, group):
        out = {}
        for category, (add, sub) in self.RECIPE.items():
            total = sum((self.share(l, group) for l in add), Decimal(0))
            total -= sum((self.share(l, group) for l in sub), Decimal(0))
            if variant == "A" and category == "CPI_FOOD_BEVERAGES":
                total += self.share("Alcoholic beverages", group)
            out[category] = total
        return out

    def test_the_budget_identities_hold_exactly(self):
        for group in GROUPS:
            T = sum((Decimal(FIXTURE["cells"][l]["shares"][group])
                     for l, c in FIXTURE["cells"].items() if c["indent"] == 2),
                    Decimal(0))
            X = sum((self.share(l, group) for l in self.EXCLUSIONS), Decimal(0))
            B = self.share("Alcoholic beverages", group)
            I_C = sum(self.amounts("C", group).values(), Decimal(0))
            I_A = sum(self.amounts("A", group).values(), Decimal(0))
            with self.subTest(group=group):
                self.assertEqual(I_C + X + B, T)
                self.assertEqual(I_A + X, T)
                self.assertEqual(I_A - I_C, B)
                self.assertEqual(T, Decimal(FIXTURE["reconciliation"][group]["T_parent_total"]))
                self.assertLessEqual(abs(T - 100), Decimal("0.70"))

    def test_source_precision_is_one_decimal_place(self):
        """The +/-0.70 residual bound depends on this, so it is asserted."""
        for label, cell in FIXTURE["cells"].items():
            for group, value in cell["shares"].items():
                with self.subTest(label=label, group=group):
                    self.assertLessEqual(-Decimal(value).as_tuple().exponent, 1)

    def test_derived_weights_match_the_fixture_and_pin_both_digests(self):
        for variant in ("C", "A"):
            rows = []
            for group in GROUPS:
                amounts = self.amounts(variant, group)
                I = sum(amounts.values(), Decimal(0))
                self.assertEqual(
                    str(I),
                    FIXTURE["variants"][variant]["denominator_I_percentage_points"][group],
                )
                for category in CATEGORIES:
                    weight = float(amounts[category] / I)
                    self.assertEqual(
                        weight,
                        FIXTURE["variants"][variant]["weights"][group][category],
                        f"{variant}/{group}/{category}",
                    )
                    rows.append({"group_id": group, "category_id": category,
                                 "weight": weight})
            self.assertEqual(numeric_digest(rows),
                             FIXTURE["variants"][variant]["numeric_digest"])

    def test_the_two_candidates_are_numerically_distinct(self):
        self.assertNotEqual(FIXTURE["variants"]["C"]["numeric_digest"],
                            FIXTURE["variants"]["A"]["numeric_digest"])


# --------------------------------------------------------------------------
# positive extraction
# --------------------------------------------------------------------------


class TestValidExtraction(unittest.TestCase):

    def test_a_valid_table_reproduces_the_independently_derived_weights(self):
        with _Tmp() as tmp:
            for variant in ("C", "A"):
                ledger, built = valid_build(tmp / variant, variant)
                self.assertEqual(built.numeric_digest(),
                                 FIXTURE["variants"][variant]["numeric_digest"])
                self.assertEqual(built.mapping_id,
                                 FIXTURE["variants"][variant]["mapping_id"])
                for group in GROUPS:
                    for category in CATEGORIES:
                        self.assertEqual(
                            built.weights[group][category],
                            FIXTURE["variants"][variant]["weights"][group][category],
                            f"{variant}/{group}/{category}",
                        )

    def test_forty_distinct_keys_that_sum_to_one(self):
        with _Tmp() as tmp:
            _, built = valid_build(tmp)
            rows = built.rows()
            self.assertEqual(len(rows), 40)
            self.assertEqual(len({(r["group_id"], r["category_id"]) for r in rows}), 40)
            reloaded = json.loads(json.dumps(rows))
            for group in GROUPS:
                total = sum(r["weight"] for r in reloaded if r["group_id"] == group)
                self.assertLess(abs(total - 1.0), 1e-12, group)
                self.assertTrue(all(r["weight"] > 0 for r in reloaded
                                    if r["group_id"] == group))

    def test_the_quintiles_differ_from_each_other(self):
        with _Tmp() as tmp:
            _, built = valid_build(tmp)
            lowest = built.weights["Q1"]
            highest = built.weights["Q5"]
            self.assertNotEqual(lowest, highest)
            self.assertGreater(lowest["CPI_FOOD_BEVERAGES"],
                               highest["CPI_FOOD_BEVERAGES"])
            self.assertGreater(lowest["CPI_MEDICAL_CARE"],
                               highest["CPI_MEDICAL_CARE"])

    def test_the_all_consumer_units_column_is_ignored(self):
        """A leading aggregate column must never be read as a quintile."""
        with _Tmp() as tmp:
            body = factory.valid_2023_body()
            for row in body:
                if row.label == "Share" and row.values:
                    row.values["all"] = 99.0
            path = write_workbook(tmp / "all.xlsx", body)
            _, built = build(path)
            self.assertEqual(built.numeric_digest(),
                             FIXTURE["variants"]["C"]["numeric_digest"])
            self.assertEqual(set(built.weights), set(GROUPS))

    def test_reordered_group_columns_keep_their_meaning(self):
        headers = list(factory.DEFAULT_HEADERS)
        reordered = [headers[0], headers[5], headers[3], headers[1],
                     headers[4], headers[2]]
        with _Tmp() as tmp:
            path = write_workbook(tmp / "reordered.xlsx",
                                  factory.valid_2023_body(), headers=reordered)
            ledger, built = build(path)
            self.assertEqual(built.numeric_digest(),
                             FIXTURE["variants"]["C"]["numeric_digest"])
            self.assertEqual(ledger.group_columns["Q5"], 3)
            self.assertEqual(ledger.group_columns["Q1"], 5)

    def test_whitespace_and_row_order_changes_preserve_the_result(self):
        with _Tmp() as tmp:
            body = factory.valid_2023_body()
            # Move a whole parent block to the end of the expenditure block.
            start = factory.find_row(body, "Reading")
            block = body[start:start + 5]
            del body[start:start + 5]
            insert_at = factory.find_row(body, "Personal insurance and pensions") + 5
            body[insert_at:insert_at] = block
            for row in body:
                if row.label in ("Food", "Housing", "Education", "Reading"):
                    row.label = f"  {row.label}\n "
            path = write_workbook(tmp / "ws.xlsx", body)
            _, built = build(path)
            self.assertEqual(built.numeric_digest(),
                             FIXTURE["variants"]["C"]["numeric_digest"])

    def test_a_required_item_below_row_600_is_processed(self):
        with _Tmp() as tmp:
            ledger, built = valid_build(tmp, filler_rows=120)
            self.assertGreater(ledger.items["Education"].label_row, 600)
            self.assertGreater(ledger.block_last_row, 600)
            self.assertEqual(built.numeric_digest(),
                             FIXTURE["variants"]["C"]["numeric_digest"])

    def test_valid_subordinate_detail_does_not_change_any_parent(self):
        with _Tmp() as tmp:
            _, with_detail = valid_build(tmp / "with", include_food_detail=True)
            _, without = valid_build(tmp / "without", include_food_detail=False)
            self.assertEqual(with_detail.numeric_digest(), without.numeric_digest())
            self.assertEqual(with_detail.weights, without.weights)

    def test_the_ledger_records_source_coordinates(self):
        with _Tmp() as tmp:
            ledger, _ = valid_build(tmp)
            for label, cell in FIXTURE["cells"].items():
                entry = ledger.items[label]
                with self.subTest(label=label):
                    self.assertEqual(entry.indent, cell["indent"])
                    self.assertEqual(entry.share_row, entry.mean_row + 1)
                    self.assertEqual(entry.disposition, cell["disposition"])
                    self.assertEqual(entry.parent_label, cell["parent_label"])


class TestTelephoneTransfer(unittest.TestCase):
    """The debit and the credit must each happen exactly once."""

    def test_the_same_amount_leaves_housing_and_enters_communication(self):
        with _Tmp() as tmp:
            ledger, built = valid_build(tmp)
            for group in GROUPS:
                housing = ledger.share("Housing", group)
                education = ledger.share("Education", group)
                telephone = ledger.share("Telephone services", group)
                with self.subTest(group=group):
                    self.assertEqual(built.amounts[group]["CPI_HOUSING"],
                                     housing - telephone)
                    self.assertEqual(built.amounts[group]["CPI_EDU_COMM"],
                                     education + telephone)
                    self.assertEqual(
                        built.amounts[group]["CPI_HOUSING"]
                        + built.amounts[group]["CPI_EDU_COMM"],
                        housing + education,
                    )
                    self.assertGreater(telephone, 0)
                    self.assertLess(telephone, housing)
                    self.assertEqual(
                        built.reconciliation[group]["telephone_transferred"],
                        str(telephone),
                    )

    def test_actual_telephone_shares_for_all_five_groups(self):
        """Pinned from the frozen fixture, in source percentage points."""
        self.assertEqual(
            {g: FIXTURE["cells"]["Telephone services"]["shares"][g] for g in GROUPS},
            {"Q1": "2.4", "Q2": "2.4", "Q3": "2.2", "Q4": "1.9", "Q5": "1.3"},
        )

    def test_a_missing_debit_is_rejected(self):
        artifact = copy.deepcopy(candidates())
        for rule in artifact["common_rules"]["recipe"]:
            if rule["category_id"] == "CPI_HOUSING":
                rule.pop("subtract_ce_items")
        repin(artifact)
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            with self.assertRaises(CandidateError) as caught:
                build(path, "C", artifact=artifact)
        self.assertIn("not debited from Housing exactly once", str(caught.exception))

    def test_a_duplicate_credit_inside_one_category_is_rejected(self):
        artifact = copy.deepcopy(candidates())
        for rule in artifact["common_rules"]["recipe"]:
            if rule["category_id"] == "CPI_EDU_COMM":
                rule["add_ce_items"].append("Telephone services")
        repin(artifact)
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            with self.assertRaises(CandidateError) as caught:
                build(path, "C", artifact=artifact)
        self.assertIn("not credited to CPI_EDU_COMM exactly once", str(caught.exception))

    def test_a_second_credit_in_another_category_breaks_the_budget(self):
        artifact = copy.deepcopy(candidates())
        for rule in artifact["common_rules"]["recipe"]:
            if rule["category_id"] == "CPI_OTHER":
                rule["add_ce_items"].append("Telephone services")
        repin(artifact)
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            with self.assertRaises(CandidateError) as caught:
                build(path, "C", artifact=artifact)
        self.assertIn("budget identity failed", str(caught.exception))


class TestArithmeticUnits(unittest.TestCase):
    """Hand-checkable arithmetic, read through the real parser.

    These use a reduced ruleset holding only the items and categories each
    case needs, so the expected weights can be checked by hand. Full
    extraction still runs against the complete valid table elsewhere in this
    module.
    """

    EXCLUSIONS = ("Cash contributions", "Personal insurance and pensions")

    def _ruleset(self, *, categories, top_level, nested=(), transfer=None,
                 food_add=("Food",)):
        base = candidates()
        rules = copy.deepcopy(base["common_rules"])
        rules["recipe"] = categories
        rules["required_top_level_items"] = top_level
        rules["required_nested_items"] = list(nested)
        if transfer is None:
            rules.pop("transfer", None)
        else:
            rules["transfer"] = transfer
        artifact = copy.deepcopy(base)
        artifact["common_rules"] = rules
        for variant in artifact["variants"]:
            if variant["candidate_id"] == "C":
                variant["food_numerator"]["add_ce_items"] = list(food_add)
        return repin(artifact)

    def _write(self, tmp, rows, name="unit.xlsx"):
        body = [Row("Average annual expenditures", 0), blank()]
        body += rows
        body += [blank(), Row("Sources of income and personal taxes:", 0)]
        return write_workbook(tmp / name, body)

    @staticmethod
    def _shares(value):
        return {g: value for g in GROUPS}

    def test_splitting_food_twenty_into_twelve_and_eight_leaves_food_at_twenty(self):
        """Food 20 beside Housing 80, broken into 12 and 8, still weighs 20%."""
        artifact = self._ruleset(
            categories=[
                {"category_id": "CPI_FOOD_BEVERAGES", "add_ce_items": ["Food"]},
                {"category_id": "CPI_HOUSING", "add_ce_items": ["Housing"]},
            ],
            top_level=[
                {"ce_item_label": "Food", "disposition": "mapped"},
                {"ce_item_label": "Housing", "disposition": "mapped"},
                {"ce_item_label": "Alcoholic beverages",
                 "disposition": "variant_dependent"},
                {"ce_item_label": "Cash contributions",
                 "disposition": "excluded_out_of_scope"},
                {"ce_item_label": "Personal insurance and pensions",
                 "disposition": "excluded_out_of_scope"},
            ],
        )
        plain = [*item("Food", 2, self._shares(20.0)),
                 *item("Housing", 2, self._shares(80.0))]
        split = [*item("Food", 2, self._shares(20.0)),
                 *item("Food at home", 4, self._shares(12.0)),
                 *item("Food away from home", 4, self._shares(8.0)),
                 *item("Housing", 2, self._shares(80.0))]
        tail = [*item("Alcoholic beverages", 2, self._shares(0.0)),
                *item("Cash contributions", 2, self._shares(0.0)),
                *item("Personal insurance and pensions", 2, self._shares(0.0))]
        with _Tmp() as tmp:
            for name, rows in (("plain", plain), ("split", split)):
                path = self._write(tmp, rows + tail, f"{name}.xlsx")
                _, built = build(path, "C", artifact=artifact)
                for group in GROUPS:
                    with self.subTest(table=name, group=group):
                        self.assertEqual(built.amounts[group]["CPI_FOOD_BEVERAGES"],
                                         Decimal("20"))
                        self.assertEqual(built.amounts[group]["CPI_HOUSING"],
                                         Decimal("80"))
                        self.assertEqual(built.weights[group]["CPI_FOOD_BEVERAGES"],
                                         0.20)
                        self.assertEqual(built.weights[group]["CPI_HOUSING"], 0.80)

    def test_the_full_food_breakdown_cannot_change_the_parent(self):
        """Every descendant the substring matcher used to claim, at once."""
        artifact = self._ruleset(
            categories=[
                {"category_id": "CPI_FOOD_BEVERAGES", "add_ce_items": ["Food"]},
                {"category_id": "CPI_HOUSING", "add_ce_items": ["Housing"]},
            ],
            top_level=[
                {"ce_item_label": "Food", "disposition": "mapped"},
                {"ce_item_label": "Housing", "disposition": "mapped"},
                {"ce_item_label": "Alcoholic beverages",
                 "disposition": "variant_dependent"},
                {"ce_item_label": "Cash contributions",
                 "disposition": "excluded_out_of_scope"},
                {"ce_item_label": "Personal insurance and pensions",
                 "disposition": "excluded_out_of_scope"},
            ],
        )
        rows = [*item("Food", 2, self._shares(20.0)),
                *item("Food at home", 4, self._shares(11.0)),
                *item("Other food at home", 6, self._shares(4.0)),
                *item("Miscellaneous foods", 8, self._shares(2.0)),
                *item("Fish and seafood", 8, self._shares(1.0)),
                *item("Food away from home", 4, self._shares(9.0)),
                *item("Housing", 2, self._shares(80.0)),
                *item("Alcoholic beverages", 2, self._shares(0.0)),
                *item("Cash contributions", 2, self._shares(0.0)),
                *item("Personal insurance and pensions", 2, self._shares(0.0))]
        with _Tmp() as tmp:
            _, built = build(self._write(tmp, rows), "C", artifact=artifact)
        for group in GROUPS:
            self.assertEqual(built.weights[group]["CPI_FOOD_BEVERAGES"], 0.20)

    def test_telephone_five_inside_housing_eighty_gives_twenty_seventyfive_five(self):
        artifact = self._ruleset(
            categories=[
                {"category_id": "CPI_FOOD_BEVERAGES", "add_ce_items": ["Food"]},
                {"category_id": "CPI_HOUSING", "add_ce_items": ["Housing"],
                 "subtract_ce_items": ["Telephone services"]},
                {"category_id": "CPI_EDU_COMM",
                 "add_ce_items": ["Education", "Telephone services"]},
            ],
            top_level=[
                {"ce_item_label": "Food", "disposition": "mapped"},
                {"ce_item_label": "Housing", "disposition": "mapped"},
                {"ce_item_label": "Education", "disposition": "mapped"},
                {"ce_item_label": "Alcoholic beverages",
                 "disposition": "variant_dependent"},
                {"ce_item_label": "Cash contributions",
                 "disposition": "excluded_out_of_scope"},
                {"ce_item_label": "Personal insurance and pensions",
                 "disposition": "excluded_out_of_scope"},
            ],
            nested=[{"ce_item_label": "Telephone services",
                     "nested_under": "Housing", "minimum_indent": 3}],
            transfer={"debit": {"from": "Housing",
                                "ce_item_label": "Telephone services", "times": 1},
                      "credit": {"to": "CPI_EDU_COMM",
                                 "ce_item_label": "Telephone services", "times": 1}},
        )
        rows = [*item("Food", 2, self._shares(20.0)),
                *item("Housing", 2, self._shares(80.0)),
                *item("Utilities, fuels, and public services", 4,
                      self._shares(10.0)),
                *item("Telephone services", 6, self._shares(5.0)),
                *item("Education", 2, self._shares(0.0)),
                *item("Alcoholic beverages", 2, self._shares(0.0)),
                *item("Cash contributions", 2, self._shares(0.0)),
                *item("Personal insurance and pensions", 2, self._shares(0.0))]
        with _Tmp() as tmp:
            _, built = build(self._write(tmp, rows), "C", artifact=artifact)
        for group in GROUPS:
            with self.subTest(group=group):
                self.assertEqual(built.amounts[group]["CPI_FOOD_BEVERAGES"],
                                 Decimal("20"))
                self.assertEqual(built.amounts[group]["CPI_HOUSING"], Decimal("75"))
                self.assertEqual(built.amounts[group]["CPI_EDU_COMM"], Decimal("5"))
                self.assertEqual(built.weights[group]["CPI_FOOD_BEVERAGES"], 0.20)
                self.assertEqual(built.weights[group]["CPI_HOUSING"], 0.75)
                self.assertEqual(built.weights[group]["CPI_EDU_COMM"], 0.05)


class TestShippedRulesetDeclaresTheTransfer(unittest.TestCase):
    """A ruleset may omit `transfer`; the shipped one must not."""

    def test_the_transfer_is_declared_once_in_each_direction(self):
        transfer = candidates()["common_rules"]["transfer"]
        self.assertEqual(transfer["debit"], {"from": "Housing",
                                             "ce_item_label": "Telephone services",
                                             "times": 1})
        self.assertEqual(transfer["credit"], {"to": "CPI_EDU_COMM",
                                              "ce_item_label": "Telephone services",
                                              "times": 1})

    def test_a_transfer_that_claims_to_move_twice_is_refused(self):
        artifact = copy.deepcopy(candidates())
        artifact["common_rules"]["transfer"]["credit"]["times"] = 2
        repin(artifact)
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            with self.assertRaises(CandidateError) as caught:
                build(path, "C", artifact=artifact)
        self.assertIn("debit once and credit once", str(caught.exception))


# --------------------------------------------------------------------------
# negative cases, one mutation each
# --------------------------------------------------------------------------


class _Rejects(unittest.TestCase):
    def assert_rejected(self, body, substring, *, exc=CETableError, **write_kwargs):
        with _Tmp() as tmp:
            path = write_workbook(tmp / "bad.xlsx", body, **write_kwargs)
            with self.assertRaises(exc) as caught:
                extract_ce_ledger(path, "quintile", weights_year=2023,
                                  candidates=candidates(),
                                  source_trust=SOURCE_TRUST_TEST_ONLY)
        message = str(caught.exception)
        self.assertIn(substring, message)
        return message


class TestGroupColumnRejections(_Rejects):

    def test_a_missing_required_group_header_is_rejected(self):
        headers = [h for h in factory.DEFAULT_HEADERS if h[0] != "Q3"]
        self.assert_rejected(factory.valid_2023_body(group_ids=("Q1", "Q2", "Q4", "Q5")),
                             "CE_GROUP_HEADER_NOT_FOUND", headers=headers)

    def test_an_ambiguous_duplicated_group_header_is_rejected(self):
        headers = list(factory.DEFAULT_HEADERS) + [("dup", "Lowest\n20\npercent")]
        self.assert_rejected(factory.valid_2023_body(),
                             "CE_GROUP_HEADER_AMBIGUOUS", headers=headers)


class TestStructureRejections(_Rejects):

    def test_a_required_top_level_item_that_is_absent_is_rejected(self):
        body = factory.valid_2023_body()
        start = factory.find_row(body, "Reading")
        del body[start:start + 5]
        message = self.assert_rejected(body, "CE_REQUIRED_ITEM_MISSING")
        self.assertIn("Reading", message)

    def test_a_duplicated_required_item_is_rejected(self):
        body = factory.valid_2023_body()
        start = factory.find_row(body, "Reading")
        body[start:start] = copy.deepcopy(body[start:start + 5])
        message = self.assert_rejected(body, "CE_DUPLICATE_REQUIRED_ITEM")
        self.assertIn("Reading", message)

    def test_a_new_top_level_parent_is_rejected(self):
        body = factory.valid_2023_body()
        at = factory.find_row(body, "Reading")
        body[at:at] = item("Digital subscriptions", 2, {g: 1.0 for g in GROUPS})
        message = self.assert_rejected(body, "CE_UNDECLARED_TOP_LEVEL_ITEM")
        self.assertIn("Digital subscriptions", message)

    def test_a_child_promoted_beside_its_parent_is_rejected(self):
        """Parent/child overlap: the exact shape of the double count."""
        body = factory.valid_2023_body()
        body[factory.find_row(body, "Food at home")].indent = 2
        message = self.assert_rejected(body, "CE_UNDECLARED_TOP_LEVEL_ITEM")
        self.assertIn("Food at home", message)

    def test_telephone_nested_under_the_wrong_parent_is_rejected(self):
        body = factory.valid_2023_body()
        start = factory.find_row(body, "Telephone services")
        block = body[start:start + 5]
        del body[start:start + 5]
        at = factory.find_row(body, "Transportation") + 5
        body[at:at] = block
        message = self.assert_rejected(body, "CE_NESTING_CHANGED")
        self.assertIn("Transportation", message)

    def test_telephone_promoted_to_a_parent_is_rejected(self):
        body = factory.valid_2023_body()
        body[factory.find_row(body, "Telephone services")].indent = 2
        self.assert_rejected(body, "CE_UNDECLARED_TOP_LEVEL_ITEM")

    def test_a_label_above_the_top_level_inside_the_block_closes_it(self):
        """An indent-0 label ends the block, so a later parent goes missing."""
        body = factory.valid_2023_body()
        body[factory.find_row(body, "Reading")].indent = 0
        self.assert_rejected(body, "CE_REQUIRED_ITEM_MISSING")

    def test_a_missing_expenditure_block_is_rejected(self):
        body = factory.valid_2023_body()
        body[factory.find_row(body, "Average annual expenditures")].label = "Expenditures"
        self.assert_rejected(body, "CE_EXPENDITURE_BLOCK_NOT_FOUND")


class TestPairingRejections(_Rejects):

    def test_share_before_mean_is_an_invalid_pairing(self):
        body = factory.valid_2023_body()
        at = factory.find_row(body, "Reading")
        body[at + 1], body[at + 2] = body[at + 2], body[at + 1]
        message = self.assert_rejected(body, "CE_MEAN_SHARE_PAIRING")
        self.assertIn("'Share'", message)

    def test_an_rse_row_cannot_stand_in_for_a_mean_row(self):
        """A statistical row must never be read as the item's own Mean."""
        body = factory.valid_2023_body()
        at = factory.find_row(body, "Reading")
        body[at + 1].label = "RSE"
        self.assert_rejected(body, "CE_MEAN_SHARE_PAIRING")

    def test_an_item_without_a_share_row_cannot_claim_the_next_items_share(self):
        """The phantom-RSE claim: the parser must not scan ahead."""
        body = factory.valid_2023_body()
        at = factory.find_row(body, "Reading")
        body[at + 2].label = "RSE"          # Reading's own Share row is gone
        message = self.assert_rejected(body, "CE_MEAN_SHARE_PAIRING")
        self.assertIn("must be 'Share'", message)

    def test_two_labels_cannot_claim_one_share_row(self):
        body = factory.valid_2023_body()
        at = factory.find_row(body, "Reading")
        del body[at + 1:at + 5]             # Reading keeps only its label row
        self.assert_rejected(body, "CE_MEAN_SHARE_PAIRING")


class TestShareCellRejections(_Rejects):

    def _mutate_share(self, label, value, group="Q3"):
        body = factory.valid_2023_body()
        at = factory.find_row(body, label)
        share = next(row for row in body[at:at + 5] if row.label == "Share")
        share.values[group] = value
        return body

    def test_a_missing_share_cell_is_never_treated_as_zero(self):
        body = factory.valid_2023_body()
        at = factory.find_row(body, "Reading")
        share = next(row for row in body[at:at + 5] if row.label == "Share")
        del share.values["Q3"]
        message = self.assert_rejected(body, "CE_SHARE_MISSING")
        self.assertIn("never zero", message)
        self.assertIn("group=Q3", message)

    def test_a_suppressed_value_is_rejected(self):
        message = self.assert_rejected(self._mutate_share("Reading", "c/"),
                                       "CE_SHARE_SUPPRESSED_OR_TEXT")
        self.assertIn("suppressed", message)

    def test_a_boolean_share_is_rejected(self):
        self.assert_rejected(self._mutate_share("Reading", True),
                             "CE_SHARE_NOT_NUMERIC")

    def test_a_negative_share_is_rejected(self):
        self.assert_rejected(self._mutate_share("Reading", -0.1),
                             "CE_SHARE_OUT_OF_RANGE")

    def test_a_share_above_one_hundred_is_rejected(self):
        self.assert_rejected(self._mutate_share("Reading", 100.1),
                             "CE_SHARE_OUT_OF_RANGE")

    def test_non_finite_source_becomes_a_missing_cell(self):
        """XLSX cannot carry NaN; it must still not be read as zero."""
        self.assert_rejected(self._mutate_share("Reading", float("nan")),
                             "CE_SHARE_MISSING")

    def test_unexpected_precision_is_investigated_not_absorbed(self):
        self.assert_rejected(self._mutate_share("Reading", 0.123),
                             "CE_SHARE_PRECISION_CONFLICT")


class TestUnsupportedTables(unittest.TestCase):
    """An unsupported table is refused, never routed through these rules."""

    def test_a_decile_request_is_refused(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            with self.assertRaises(UnsupportedCETable):
                extract_ce_ledger(path, "decile", weights_year=2023,
                                  candidates=candidates(),
                                  source_trust=SOURCE_TRUST_TEST_ONLY)

    def test_another_vintage_is_refused(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            with self.assertRaises(UnsupportedCETable) as caught:
                extract_ce_ledger(path, "quintile", weights_year=2024,
                                  candidates=candidates(),
                                  source_trust=SOURCE_TRUST_TEST_ONLY)
        self.assertIn("separate human review", str(caught.exception))

    def test_another_table_title_is_refused(self):
        with _Tmp() as tmp:
            path = write_workbook(
                tmp / "ce.xlsx", factory.valid_2023_body(),
                title="Table 1110. Deciles of income before taxes, 2023",
            )
            with self.assertRaises(UnsupportedCETable):
                extract_ce_ledger(path, "quintile", weights_year=2023,
                                  candidates=candidates(),
                                  source_trust=SOURCE_TRUST_TEST_ONLY)

    def test_the_first_sheet_is_the_one_read(self):
        with _Tmp() as tmp:
            path = write_workbook(tmp / "ce.xlsx", factory.valid_2023_body(),
                                  extra_sheets=("Notes", "Technical"))
            ledger = extract_ce_ledger(path, "quintile", weights_year=2023,
                                       candidates=candidates(),
                                       source_trust=SOURCE_TRUST_TEST_ONLY)
            self.assertEqual(ledger.sheet_name, "Table 1101")


class TestChecksumDoesNotMaskTheParser(unittest.TestCase):
    """A wrong digest is refused, and a right digest never excuses a bad table."""

    def test_a_wrong_expected_digest_refuses_and_writes_nothing(self):
        from scripts.test_ce_pipeline import main as build_candidate

        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            out = tmp / "out"
            code = build_candidate([
                "--workbook", str(path), "--candidate", "C",
                "--output-dir", str(out),
                "--expect-workbook-sha256", "0" * 64,
            ])
        self.assertEqual(code, 2)
        self.assertFalse(out.exists())

    def test_a_mutated_table_still_reaches_the_parser(self):
        body = factory.valid_2023_body()
        at = factory.find_row(body, "Reading")
        del body[at:at + 5]
        with _Tmp() as tmp:
            path = write_workbook(tmp / "bad.xlsx", body)
            with self.assertRaises(CETableError):
                extract_ce_ledger(path, "quintile", weights_year=2023,
                                  candidates=candidates(),
                                  source_trust=SOURCE_TRUST_TEST_ONLY)


# --------------------------------------------------------------------------
# candidates
# --------------------------------------------------------------------------


class TestCandidateIdentities(unittest.TestCase):

    def test_the_artifact_declares_exactly_the_two_candidates(self):
        self.assertEqual(candidate_ids(candidates()), ["C", "A"])

    def test_an_unknown_candidate_is_refused(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            ledger = extract_ce_ledger(path, "quintile", weights_year=2023,
                                       candidates=candidates(),
                                       source_trust=SOURCE_TRUST_TEST_ONLY)
            with self.assertRaises(CandidateError):
                build_candidate_weights(ledger, "B", candidates=candidates())

    def test_swapped_candidate_labels_are_refused(self):
        """Swapping the labels must stop the build, not relabel the answer.

        Observing that the digests swap is not coverage: the earlier version of
        this test asserted exactly that, and passed, while a request for C
        produced A's numbers under C's name and mapping id.
        """
        artifact = copy.deepcopy(candidates())
        first, second = artifact["variants"]
        first["candidate_id"], second["candidate_id"] = (
            second["candidate_id"], first["candidate_id"])
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            for requested in ("C", "A"):
                with self.subTest(candidate=requested):
                    with self.assertRaises(CandidateError) as caught:
                        build(path, requested, artifact=artifact)
                    self.assertIn("is reviewed as mapping_id",
                                  str(caught.exception))
            _, correct = build(path, "C")
            self.assertEqual(correct.numeric_digest(),
                             FIXTURE["variants"]["C"]["numeric_digest"])

    def test_zero_alcohol_gives_identical_numbers_but_distinct_identities(self):
        """B = 0. The amount is moved into Miscellaneous so T is unchanged."""
        body = factory.valid_2023_body()
        at = factory.find_row(body, "Alcoholic beverages")
        alcohol = next(row for row in body[at:at + 5] if row.label == "Share")
        at = factory.find_row(body, "Miscellaneous")
        misc = next(row for row in body[at:at + 5] if row.label == "Share")
        for group in GROUPS:
            misc.values[group] = round(misc.values[group] + alcohol.values[group], 1)
            alcohol.values[group] = 0.0
        with _Tmp() as tmp:
            path = write_workbook(tmp / "nob.xlsx", body)
            _, built_c = build(path, "C")
            _, built_a = build(path, "A")
        self.assertEqual(built_c.weights, built_a.weights)
        self.assertEqual(built_c.numeric_digest(), built_a.numeric_digest())
        self.assertNotEqual(built_c.mapping_id, built_a.mapping_id)
        self.assertEqual(built_c.candidate_id, "C")
        self.assertEqual(built_a.candidate_id, "A")

    def test_a_positive_alcohol_amount_produces_exactly_the_prescribed_change(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            ledger, built_c = build(path, "C")
            _, built_a = build(path, "A")
        for group in GROUPS:
            alcohol = ledger.share("Alcoholic beverages", group)
            self.assertGreater(alcohol, 0)
            with self.subTest(group=group):
                # only the food numerator moves, by exactly B
                self.assertEqual(
                    built_a.amounts[group]["CPI_FOOD_BEVERAGES"]
                    - built_c.amounts[group]["CPI_FOOD_BEVERAGES"],
                    alcohol,
                )
                for category in CATEGORIES:
                    if category == "CPI_FOOD_BEVERAGES":
                        continue
                    self.assertEqual(built_a.amounts[group][category],
                                     built_c.amounts[group][category], category)
                self.assertEqual(built_a.denominators[group],
                                 built_c.denominators[group] + alcohol)
                # and every non-food weight scales by I_C / I_A
                factor = built_c.denominators[group] / built_a.denominators[group]
                for category in CATEGORIES:
                    if category == "CPI_FOOD_BEVERAGES":
                        continue
                    self.assertAlmostEqual(
                        built_a.weights[group][category],
                        float(Decimal(str(built_c.weights[group][category])) * factor),
                        places=15, msg=category,
                    )
                self.assertGreater(built_a.weights[group]["CPI_FOOD_BEVERAGES"],
                                   built_c.weights[group]["CPI_FOOD_BEVERAGES"])


class TestRulesetConsistency(unittest.TestCase):
    """Guards against a ruleset edit that would be read differently than written."""

    def test_the_parent_total_follows_disposition_not_a_hardcoded_indent(self):
        with _Tmp() as tmp:
            ledger, _ = valid_build(tmp)
        self.assertEqual(sorted(ledger.top_level_labels()),
                         sorted(l for l, c in FIXTURE["cells"].items()
                                if c["indent"] == 2))
        self.assertNotIn("Telephone services", ledger.top_level_labels())
        self.assertEqual(len(ledger.top_level_labels()), 14)

    def test_a_food_numerator_that_drops_a_shared_item_is_refused(self):
        """The variant list is the whole numerator, so an omission must not pass."""
        artifact = copy.deepcopy(candidates())
        for variant in artifact["variants"]:
            if variant["candidate_id"] == "A":
                variant["food_numerator"]["add_ce_items"] = ["Alcoholic beverages"]
        repin(artifact)   # reach the recipe check, not the binding check
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            with self.assertRaises(CandidateError) as caught:
                build(path, "A", artifact=artifact)
        self.assertIn("omits ['Food']", str(caught.exception))

    def test_the_shipped_variants_declare_their_full_numerator(self):
        artifact = candidates()
        base = next(r for r in artifact["common_rules"]["recipe"]
                    if r["category_id"] == "CPI_FOOD_BEVERAGES")["add_ce_items"]
        for variant in artifact["variants"]:
            with self.subTest(candidate=variant["candidate_id"]):
                for label in base:
                    self.assertIn(label, variant["food_numerator"]["add_ce_items"])


class TestNumericDigest(unittest.TestCase):

    def test_duplicate_keys_are_rejected_before_hashing(self):
        rows = [{"group_id": "Q1", "category_id": "CPI_HOUSING", "weight": 0.5},
                {"group_id": "Q1", "category_id": "CPI_HOUSING", "weight": 0.5}]
        with self.assertRaises(CandidateError):
            numeric_digest(rows)

    def test_row_order_does_not_change_the_digest(self):
        rows = [{"group_id": g, "category_id": c, "weight": 1 / 8}
                for g in GROUPS for c in CATEGORIES]
        self.assertEqual(numeric_digest(rows), numeric_digest(list(reversed(rows))))

    def test_one_changed_bit_changes_the_digest(self):
        import math

        rows = [{"group_id": g, "category_id": c, "weight": 1 / 8}
                for g in GROUPS for c in CATEGORIES]
        before = numeric_digest(rows)
        rows[7]["weight"] = math.nextafter(rows[7]["weight"], 1.0)
        self.assertNotEqual(numeric_digest(rows), before)

    def test_cross_group_swaps_change_the_digest(self):
        with _Tmp() as tmp:
            _, built = valid_build(tmp)
        rows = built.rows()
        swapped = []
        for row in rows:
            group = {"Q1": "Q5", "Q5": "Q1"}.get(row["group_id"], row["group_id"])
            swapped.append({**row, "group_id": group})
        self.assertNotEqual(numeric_digest(swapped), numeric_digest(rows))


# --------------------------------------------------------------------------
# persistence
# --------------------------------------------------------------------------


class TestPersistence(unittest.TestCase):

    WRITE_KWARGS = dict(
        source_release_id="BLS_CE_2023_TABLE_1101",
        build_run_id="TEST_RUN",
        policy_revision="0.3.0",
        calculation_revision="ce_candidate_calculation/0.2.0",
        builder_revision="ce_weights_builder/0.2.0",
        candidates_artifact_version="0.3.0",
        rules_sha256=RULES_SHA256,
        created_at="2026-12-18T12:00:00Z",
    )

    def _built(self, tmp, candidate_id="C"):
        return valid_build(tmp, candidate_id)[1]

    def test_new_documents_validate_against_the_strict_schemas(self):
        with _Tmp() as tmp:
            built = self._built(tmp)
            out = tmp / "out"
            written = write_candidate_outputs(built, out, repo_root=REPO_ROOT,
                                              **self.WRITE_KWARGS)
            weights = json.loads(written["weights"].read_text())
            ledger = json.loads(written["ledger"].read_text())
        validate_candidate_documents(weights, ledger, repo_root=REPO_ROOT)
        self.assertNotIn("excluded_share", weights)
        for field in ("source_dataset_id", "source_release_id", "build_run_id",
                      "created_at", "mapping_id", "candidate_id",
                      "numeric_digest", "source_checksum", "policy_revision",
                      "calculation_revision", "builder_revision"):
            self.assertIn(field, weights["metadata"], field)
        self.assertIs(weights["metadata"]["authorized_for_publication"], False)
        self.assertEqual(len(ledger["groups"]), 5)
        self.assertEqual(len(ledger["items"]), 15)
        self.assertEqual(ledger["numeric_digest"], weights["metadata"]["numeric_digest"])

    def test_a_bad_created_at_fails_validation(self):
        with _Tmp() as tmp:
            built = self._built(tmp)
            kwargs = dict(self.WRITE_KWARGS, created_at="December 2026")
            with self.assertRaises(CandidateError) as caught:
                write_candidate_outputs(built, tmp / "out", repo_root=REPO_ROOT,
                                        **kwargs)
            self.assertIn("created_at", str(caught.exception))
            self.assertFalse((tmp / "out").exists())

    def test_a_corrupted_ledger_document_is_refused(self):
        with _Tmp() as tmp:
            built = self._built(tmp)
            weights = build_weights_document(built, **self.WRITE_KWARGS)
            ledger = build_ledger_document(built, build_run_id="TEST_RUN",
                                           rules_sha256=RULES_SHA256,
                                           created_at="2026-12-18T12:00:00Z")
            ledger["reconciliation"]["Q1"].pop("I_included_total")
            with self.assertRaises(CandidateError) as caught:
                validate_candidate_documents(weights, ledger, repo_root=REPO_ROOT)
        self.assertIn("ledger document", str(caught.exception))

    def test_protected_destinations_are_refused(self):
        with _Tmp() as tmp:
            built = self._built(tmp)
            for relative in ("data/curated", "data/outputs", "data/raw", "deploy",
                             "web", "registry", "schemas"):
                with self.subTest(relative=relative):
                    with self.assertRaises(CandidateError) as caught:
                        write_candidate_outputs(built, REPO_ROOT / relative,
                                                repo_root=REPO_ROOT,
                                                **self.WRITE_KWARGS)
                    self.assertIn("protected subtree", str(caught.exception))

    def test_a_symlink_into_a_protected_tree_is_refused(self):
        with _Tmp() as tmp:
            built = self._built(tmp)
            link = tmp / "link"
            link.symlink_to(REPO_ROOT / "data" / "curated")
            with self.assertRaises(CandidateError) as caught:
                write_candidate_outputs(built, link, repo_root=REPO_ROOT,
                                        **self.WRITE_KWARGS)
        self.assertIn("protected subtree", str(caught.exception))

    def test_a_destination_that_already_exists_is_refused(self):
        """A second export to the same directory must not touch the first."""
        with _Tmp() as tmp:
            built = self._built(tmp)
            out = tmp / "out"
            write_candidate_outputs(built, out, repo_root=REPO_ROOT,
                                    **self.WRITE_KWARGS)
            before = {path.name: path.read_bytes() for path in out.iterdir()}
            with self.assertRaises(CandidateError) as caught:
                write_candidate_outputs(built, out, repo_root=REPO_ROOT,
                                        **self.WRITE_KWARGS)
            self.assertIn("existing destination", str(caught.exception))
            self.assertEqual(
                {path.name: path.read_bytes() for path in out.iterdir()}, before)

    def test_a_directory_holding_someone_elses_files_is_refused(self):
        with _Tmp() as tmp:
            built = self._built(tmp)
            out = tmp / "out"
            out.mkdir()
            (out / "notes.txt").write_text("not ours\n")
            with self.assertRaises(CandidateError) as caught:
                write_candidate_outputs(built, out, repo_root=REPO_ROOT,
                                        **self.WRITE_KWARGS)
            self.assertIn("existing destination", str(caught.exception))
            self.assertEqual(sorted(p.name for p in out.iterdir()), ["notes.txt"])
            self.assertEqual((out / "notes.txt").read_text(), "not ours\n")

    def test_candidates_are_written_under_separate_names_and_directories(self):
        with _Tmp() as tmp:
            written_names = []
            for candidate_id in ("C", "A"):
                built = self._built(tmp / candidate_id, candidate_id)
                out = tmp / "out" / candidate_id
                written = write_candidate_outputs(built, out, repo_root=REPO_ROOT,
                                                  **self.WRITE_KWARGS)
                self.assertIn(f"candidate_{candidate_id}", written["weights"].name)
                self.assertEqual(len(sorted(out.iterdir())), 2)
                written_names.extend(path.name for path in out.iterdir())
        self.assertEqual(len(set(written_names)), 4)

    def test_two_clean_builds_agree_once_run_metadata_is_isolated(self):
        """Build twice from one workbook file, so the source really is identical.

        Building from two separately generated workbooks would compare two
        different ``source_checksum`` values, because a saved XLSX carries the
        clock. That is the generator varying, not the builder.
        """
        with _Tmp() as tmp:
            workbook = write_valid_2023(tmp / "ce.xlsx")
            documents = []
            for run in ("a", "b"):
                built = build(workbook, "C")[1]
                written = write_candidate_outputs(built, tmp / f"out-{run}",
                                                  repo_root=REPO_ROOT,
                                                  **self.WRITE_KWARGS)
                documents.append((json.loads(written["weights"].read_text()),
                                  json.loads(written["ledger"].read_text())))
            (weights_a, ledger_a), (weights_b, ledger_b) = documents
        for document in (weights_a, weights_b):
            document["metadata"].pop("git_sha", None)
        self.assertEqual(weights_a, weights_b)
        self.assertEqual(ledger_a, ledger_b)

    def test_the_generated_workbook_is_byte_stable(self):
        """The factory must not embed the clock, or the test above goes flaky."""
        with _Tmp() as tmp:
            first = write_valid_2023(tmp / "a.xlsx").read_bytes()
            time.sleep(1.05)   # cross a second boundary, which is what broke it
            second = write_valid_2023(tmp / "b.xlsx").read_bytes()
        self.assertEqual(hashlib.sha256(first).hexdigest(),
                         hashlib.sha256(second).hexdigest())

    def test_two_builds_from_separate_workbooks_agree_on_every_number(self):
        """Regenerating the table changes its bytes but none of its numbers."""
        with _Tmp() as tmp:
            a = build(write_valid_2023(tmp / "a.xlsx"), "C")[1]
            b = build(write_valid_2023(tmp / "b.xlsx", filler_rows=0), "C")[1]
        self.assertEqual(a.numeric_digest(), b.numeric_digest())
        self.assertEqual(a.weights, b.weights)
        self.assertEqual(a.amounts, b.amounts)
        self.assertEqual(a.denominators, b.denominators)


# --------------------------------------------------------------------------
# the historical artifacts are preserved, not repaired
# --------------------------------------------------------------------------


class TestLegacyArtifactsPreserved(unittest.TestCase):
    """The published files keep their known violations; the schema stays strict."""

    CURATED = REPO_ROOT / "data" / "curated"

    def _legacy(self, name):
        return json.loads((self.CURATED / name).read_text())

    def test_the_known_schema_violations_are_still_exactly_four(self):
        from jsonschema import Draft202012Validator

        schema = json.loads((REPO_ROOT / "schemas/weights.schema.json").read_text())
        validator = Draft202012Validator(schema)
        for name in ("weights_by_group_2023.json", "weights_by_group_latest.json"):
            errors = sorted(validator.iter_errors(self._legacy(name)),
                            key=lambda e: list(e.absolute_path))
            messages = [f"{list(e.absolute_path)}:{e.validator}" for e in errors]
            with self.subTest(name=name):
                self.assertEqual(
                    messages,
                    ["[]:additionalProperties", "['metadata']:required",
                     "['metadata']:required", "['metadata']:required"],
                )

    def test_the_schema_still_forbids_the_exclusion_scalar(self):
        schema = json.loads((REPO_ROOT / "schemas/weights.schema.json").read_text())
        self.assertFalse(schema["additionalProperties"])
        self.assertNotIn("excluded_share", schema["properties"])
        self.assertEqual(
            sorted(schema["properties"]["metadata"]["required"]),
            ["build_run_id", "created_at", "source_dataset_id", "source_release_id"],
        )

    def test_the_legacy_scalar_described_one_quintile_only(self):
        legacy = self._legacy("weights_by_group_2023.json")
        self.assertIn("excluded_share", legacy)
        self.assertEqual(round(legacy["excluded_share"], 3), 6.042)

    def test_the_legacy_mapping_and_policy_are_unchanged_in_shape(self):
        mapping = json.loads(
            (REPO_ROOT / "registry/artifacts/ce_table_to_cpi_mapping_v0_1.json").read_text())
        policy = json.loads(
            (REPO_ROOT / "registry/policies/ce_weights_policy_v0_1.json").read_text())
        self.assertEqual(mapping["mapping_id"], "ce_table_to_cpi_major_groups")
        self.assertEqual(len(mapping["rows"]), 14)
        self.assertEqual(len(policy["expected_ce_item_labels"]), 14)
        self.assertIn("Telephone services", policy["expected_ce_item_labels"])
        self.assertNotIn("Alcoholic beverages", policy["expected_ce_item_labels"])


if __name__ == "__main__":
    unittest.main()


# --------------------------------------------------------------------------
# regressions: the export claim, the candidate binding and the output pair
# --------------------------------------------------------------------------


PINNED_SHA256 = FIXTURE["attribution"]["workbook_sha256"]


class TestTheRealSourceIsPinned(unittest.TestCase):
    """A candidate export must come from the independently verified workbook.

    The expected hash used to be an optional command-line argument, and the
    title check was a prefix. A generated workbook titled '...2024' therefore
    passed the default command and produced an artifact labelled 2023, carrying
    the generated file's checksum as its provenance.

    Nothing here needs the real workbook: the point is what happens to inputs
    that are *not* it.
    """

    def _cli(self, args):
        from scripts.test_ce_pipeline import main as build_candidate
        return build_candidate(args)

    def test_a_generated_workbook_is_refused_by_the_default_command(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            out = tmp / "out"
            code = self._cli(["--workbook", str(path), "--candidate", "C",
                              "--output-dir", str(out)])
        self.assertEqual(code, 2)
        self.assertFalse(out.exists())

    def test_a_mislabelled_year_in_the_title_is_refused_at_the_parser(self):
        title = FIXTURE["attribution"]["table"].replace("2023", "2024")
        self.assertIn("2024", title)
        with _Tmp() as tmp:
            path = write_workbook(tmp / "ce.xlsx", factory.valid_2023_body(),
                                  title=title)
            with self.assertRaises(UnsupportedCETable) as caught:
                extract_ce_ledger(path, "quintile", weights_year=2023,
                                  candidates=candidates(),
                                  source_trust=SOURCE_TRUST_TEST_ONLY)
        message = str(caught.exception)
        self.assertIn("does not name the period 2023", message)

    def test_a_title_that_names_no_period_is_refused(self):
        title = "Table 1101. Quintiles of income before taxes: provisional"
        with _Tmp() as tmp:
            path = write_workbook(tmp / "ce.xlsx", factory.valid_2023_body(),
                                  title=title)
            with self.assertRaises(UnsupportedCETable) as caught:
                extract_ce_ledger(path, "quintile", weights_year=2023,
                                  candidates=candidates(),
                                  source_trust=SOURCE_TRUST_TEST_ONLY)
        self.assertIn("does not name the period 2023", str(caught.exception))

    def test_the_pin_cannot_be_relaxed_by_a_caller_supplied_digest(self):
        """Supplying the generated file's own hash must not admit it."""
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            own = hashlib.sha256(path.read_bytes()).hexdigest()
            out = tmp / "out"
            code = self._cli(["--workbook", str(path), "--candidate", "C",
                              "--output-dir", str(out),
                              "--expect-workbook-sha256", own])
            self.assertEqual(code, 2)
            self.assertFalse(out.exists())
            with self.assertRaises(UnsupportedCETable) as caught:
                extract_ce_ledger(path, "quintile", weights_year=2023,
                                  candidates=candidates(),
                                  expect_source_sha256=own)
        self.assertIn("not the reviewed source workbook", str(caught.exception))

    def test_a_caller_supplied_digest_adds_a_check(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            with self.assertRaises(UnsupportedCETable) as caught:
                extract_ce_ledger(path, "quintile", weights_year=2023,
                                  candidates=candidates(),
                                  source_trust=SOURCE_TRUST_TEST_ONLY,
                                  expect_source_sha256="0" * 64)
        self.assertIn("caller-supplied sha256", str(caught.exception))

    def test_an_unknown_trust_level_is_refused(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            with self.assertRaises(CandidateError) as caught:
                extract_ce_ledger(path, "quintile", weights_year=2023,
                                  candidates=candidates(),
                                  source_trust="whatever")
        self.assertIn("unknown source_trust", str(caught.exception))

    def test_the_pinned_hash_is_the_one_the_fixture_attributes(self):
        applies = candidates()["applies_to"]
        self.assertEqual(applies["workbook_sha256"], PINNED_SHA256)
        self.assertEqual(applies["table_title"], FIXTURE["attribution"]["table"])
        self.assertEqual(applies["weights_year"],
                         FIXTURE["attribution"]["calendar_year"])

    def test_a_test_only_build_says_so_in_both_documents(self):
        with _Tmp() as tmp:
            ledger, built = valid_build(tmp)
            self.assertEqual(ledger.source_trust, SOURCE_TRUST_TEST_ONLY)
            weights = build_weights_document(
                built, **TestPersistence.WRITE_KWARGS)
            ledger_doc = build_ledger_document(
                built, build_run_id="TEST_RUN", rules_sha256=RULES_SHA256,
                created_at="2026-12-18T12:00:00Z")
        self.assertEqual(weights["metadata"]["source_trust"],
                         SOURCE_TRUST_TEST_ONLY)
        self.assertEqual(ledger_doc["source"]["source_trust"],
                         SOURCE_TRUST_TEST_ONLY)
        validate_candidate_documents(weights, ledger_doc, repo_root=REPO_ROOT)

    def test_the_pinned_comparison_uses_the_digest_the_code_holds(self):
        """What a pinned parse compares against, in isolation.

        This replaces an earlier test that moved the artifact's pin onto a
        generated file's own hash so that pinned trust would accept it. That
        made the test pass by doing exactly what the parser must now refuse, so
        it could not survive the fix. The comparison itself is still covered
        here -- the digest comes from the running code, the shipped artifact
        agrees with it, and a non-matching source is named precisely -- and the
        end-to-end build from the real workbook is in the review evidence.
        """
        self.assertEqual(reviewed_contract()["applies_to"]["workbook_sha256"],
                         REVIEWED_WORKBOOK_SHA256)
        artifact = copy.deepcopy(candidates())
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            own = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertNotEqual(own, REVIEWED_WORKBOOK_SHA256)
            # The comparison itself, with the reviewed definitions in force.
            with self.assertRaises(CETableError) as caught:
                extract_ce_ledger(path, "quintile", weights_year=2023,
                                  source_trust=SOURCE_TRUST_PINNED)
            message = str(caught.exception)
            self.assertIn(REVIEWED_WORKBOOK_SHA256, message)
            self.assertIn(own, message)
            # And moving the pin in a copy no longer admits the file at all.
            artifact["applies_to"]["workbook_sha256"] = own
            with self.assertRaises(UnsupportedCETable) as refused:
                extract_ce_ledger(path, "quintile", weights_year=2023,
                                  candidates=artifact,
                                  source_trust=SOURCE_TRUST_PINNED)
            self.assertIn("the supplied definitions are not them",
                          str(refused.exception))
        # The same generated source parses, labelled for what it is.
        artifact = copy.deepcopy(candidates())
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            ledger = extract_ce_ledger(path, "quintile", weights_year=2023,
                                       candidates=artifact,
                                       source_trust=SOURCE_TRUST_TEST_ONLY)
            self.assertEqual(ledger.source_trust, SOURCE_TRUST_TEST_ONLY)
            self.assertEqual(ledger.workbook_sha256,
                             hashlib.sha256(path.read_bytes()).hexdigest())
            built = build_candidate_weights(ledger, "C", candidates=artifact)
        # The arithmetic is unaffected: only the trust designation differs.
        self.assertEqual(built.numeric_digest(),
                         FIXTURE["variants"]["C"]["numeric_digest"])


class TestTheCommandCannotRedefineACandidate(unittest.TestCase):
    """The reviewed definitions are not a command-line argument."""

    def test_there_is_no_rules_override_option(self):
        from scripts.test_ce_pipeline import parse_args

        with _Tmp() as tmp, self.assertRaises(SystemExit):
            parse_args(["--workbook", str(tmp / "x.xlsx"), "--candidate", "C",
                        "--output-dir", str(tmp / "out"),
                        "--candidates-artifact", str(tmp / "mine.json")])

    def test_the_command_reads_the_committed_artifact(self):
        """And through reviewed_contract(), so the digests are checked."""
        import inspect
        from scripts import test_ce_pipeline

        source = inspect.getsource(test_ce_pipeline.main)
        self.assertIn("reviewed_contract()", source)
        self.assertNotIn("load_candidates_artifact(", source)

    def test_the_command_derives_provenance_from_the_shared_helper(self):
        """Restating the revisions in the command let the two disagree."""
        import inspect
        from scripts import test_ce_pipeline

        source = inspect.getsource(test_ce_pipeline)
        self.assertIn("authoritative_provenance(ledger, candidates)", source)
        for restated in ('BUILDER_REVISION = "', 'CALCULATION_REVISION = "'):
            self.assertNotIn(restated, source)


class TestCandidateBinding(unittest.TestCase):
    """A label, its mapping id and its recipe must agree, or nothing is built."""

    def _artifact(self):
        return copy.deepcopy(candidates())

    def _refused(self, artifact, candidate_id="C"):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            with self.assertRaises(CandidateError) as caught:
                build(path, candidate_id, artifact=artifact)
        return str(caught.exception)

    def test_the_shipped_artifact_pins_both_candidates(self):
        reviewed = candidates()["common_rules"]["reviewed_variants"]
        self.assertEqual(sorted(reviewed), ["A", "C"])
        for variant in candidates()["variants"]:
            pin = reviewed[variant["candidate_id"]]
            self.assertEqual(pin["mapping_id"], variant["mapping_id"])
            self.assertEqual(pin["food_numerator_add_ce_items"],
                             variant["food_numerator"]["add_ce_items"])
            self.assertEqual(pin["rules_sha256"], RULES_SHA256)

    def test_a_relabelled_mapping_id_is_refused(self):
        artifact = self._artifact()
        for variant in artifact["variants"]:
            if variant["candidate_id"] == "C":
                variant["mapping_id"] = (
                    "ce_table_to_cpi_major_groups_alcohol_inclusive_v0_2")
        self.assertIn("is reviewed as mapping_id", self._refused(artifact))

    def test_a_changed_food_numerator_is_refused(self):
        artifact = self._artifact()
        for variant in artifact["variants"]:
            if variant["candidate_id"] == "C":
                variant["food_numerator"]["add_ce_items"] = [
                    "Food", "Alcoholic beverages"]
        self.assertIn("is reviewed with food numerator", self._refused(artifact))

    def test_a_changed_recipe_invalidates_every_label(self):
        artifact = self._artifact()
        for rule in artifact["common_rules"]["recipe"]:
            if rule["category_id"] == "CPI_OTHER":
                rule["add_ce_items"].append("Reading")
        for candidate_id in ("C", "A"):
            with self.subTest(candidate=candidate_id):
                self.assertIn("is reviewed against shared rules",
                              self._refused(artifact, candidate_id))

    def test_a_changed_transfer_invalidates_every_label(self):
        artifact = self._artifact()
        artifact["common_rules"]["transfer"]["credit"]["to"] = "CPI_OTHER"
        self.assertIn("is reviewed against shared rules", self._refused(artifact))

    def test_a_missing_pin_refuses_to_build(self):
        artifact = self._artifact()
        artifact["common_rules"].pop("reviewed_variants")
        self.assertIn("declares no reviewed_variants", self._refused(artifact))

    def test_an_added_variant_is_refused(self):
        artifact = self._artifact()
        extra = copy.deepcopy(artifact["variants"][0])
        extra["candidate_id"] = "D"
        artifact["variants"].append(extra)
        self.assertIn("added, removed or relabelled", self._refused(artifact))

    def test_a_duplicated_candidate_id_is_refused(self):
        artifact = self._artifact()
        artifact["variants"].append(copy.deepcopy(artifact["variants"][0]))
        self.assertIn("is declared 2 times", self._refused(artifact))

    def test_a_mismatched_artifact_version_is_refused(self):
        artifact = self._artifact()
        artifact["artifact_version"] = "9.9.9"
        self.assertIn("reviewed against artifact_version", self._refused(artifact))


class TestTheDocumentPairIsValidatedTogether(unittest.TestCase):
    """Two schema-valid documents can still be an invalid pair.

    Every case here was accepted when validation looked at each document alone.
    A correct per-group sum is never treated as evidence: the swap case leaves
    every sum at exactly one.
    """

    WRITE = TestPersistence.WRITE_KWARGS

    def _pair(self, tmp, candidate_id="C"):
        _, built = valid_build(tmp, candidate_id)
        weights = build_weights_document(built, **self.WRITE)
        ledger = build_ledger_document(
            built, build_run_id=self.WRITE["build_run_id"],
            rules_sha256=RULES_SHA256, created_at=self.WRITE["created_at"])
        return built, weights, ledger

    def _refused(self, weights, ledger, substring):
        with self.assertRaises(CandidateError) as caught:
            validate_candidate_documents(weights, ledger, repo_root=REPO_ROOT)
        message = str(caught.exception)
        self.assertIn(substring, message)
        return message

    def test_the_matching_pair_validates(self):
        with _Tmp() as tmp:
            _, weights, ledger = self._pair(tmp)
        validate_candidate_documents(weights, ledger, repo_root=REPO_ROOT)

    def test_cross_paired_candidates_are_refused(self):
        with _Tmp() as tmp:
            _, weights_c, _ = self._pair(tmp / "c", "C")
            _, _, ledger_a = self._pair(tmp / "a", "A")
        self._refused(weights_c, ledger_a, "disagree on candidate_id")

    def test_a_corrupted_included_total_is_refused(self):
        with _Tmp() as tmp:
            _, weights, ledger = self._pair(tmp)
        before = ledger["reconciliation"]["Q1"]["I_included_total"]
        self.assertEqual(before, "95.2")
        ledger["reconciliation"]["Q1"]["I_included_total"] = "88.8"
        self._refused(weights, ledger, "the mapped amounts sum to 95.2")

    def test_a_corrupted_parent_total_is_refused(self):
        with _Tmp() as tmp:
            _, weights, ledger = self._pair(tmp)
        ledger["reconciliation"]["Q3"]["T_parent_total"] = "101.0"
        message = self._refused(weights, ledger, "Q3")
        self.assertIn("which is not the reported parent total", message)

    def test_a_tampered_denominator_is_refused(self):
        with _Tmp() as tmp:
            _, weights, ledger = self._pair(tmp)
        ledger["denominators_percentage_points"]["Q2"] = "90.0"
        self._refused(weights, ledger, "the normalization denominator is 90.0")

    def test_a_changed_weight_with_the_old_digest_is_refused(self):
        with _Tmp() as tmp:
            _, weights, ledger = self._pair(tmp)
        weights["rows"][0]["weight"] += 1e-6
        self._refused(weights, ledger, "is not the digest of these rows")

    def test_a_changed_weight_with_a_freshly_computed_digest_is_refused(self):
        """A digest that looks right because it was recomputed after the edit."""
        with _Tmp() as tmp:
            _, weights, ledger = self._pair(tmp)
        weights["rows"][0]["weight"] += 1e-6
        fresh = numeric_digest(weights["rows"])
        weights["metadata"]["numeric_digest"] = fresh
        ledger["numeric_digest"] = fresh
        self._refused(weights, ledger, "the ledger says")

    def test_two_categories_swapped_with_every_sum_intact_is_refused(self):
        with _Tmp() as tmp:
            _, weights, ledger = self._pair(tmp)
        left, right = "CPI_APPAREL", "CPI_OTHER"
        for group in ledger["weights"]:
            cells = ledger["weights"][group]
            cells[left], cells[right] = cells[right], cells[left]
        for row in weights["rows"]:
            if row["category_id"] in (left, right):
                row["weight"] = ledger["weights"][row["group_id"]][row["category_id"]]
        fresh = numeric_digest(weights["rows"])
        weights["metadata"]["numeric_digest"] = fresh
        ledger["numeric_digest"] = fresh
        # Every group still sums to one.
        for group, cells in ledger["weights"].items():
            self.assertAlmostEqual(sum(cells.values()), 1.0, places=12)
        self._refused(weights, ledger, "is not 2.8/95.2")

    def test_a_mismatched_build_run_id_is_refused(self):
        with _Tmp() as tmp:
            _, weights, ledger = self._pair(tmp)
        weights["metadata"]["build_run_id"] = "SOME_OTHER_RUN"
        self._refused(weights, ledger, "disagree on build_run_id")

    def test_a_mismatched_rules_digest_is_refused(self):
        with _Tmp() as tmp:
            _, weights, ledger = self._pair(tmp)
        ledger["rules_sha256"] = "0" * 64
        self._refused(weights, ledger, "disagree on rules_sha256")

    def test_a_mismatched_source_checksum_is_refused(self):
        with _Tmp() as tmp:
            _, weights, ledger = self._pair(tmp)
        weights["metadata"]["source_checksum"] = "0" * 64
        self._refused(weights, ledger, "disagree on source_checksum")

    def test_a_document_claiming_publication_authority_is_refused(self):
        with _Tmp() as tmp:
            _, weights, ledger = self._pair(tmp)
        weights["metadata"]["authorized_for_publication"] = True
        self._refused(weights, ledger, "must declare authorized_for_publication false")

    def test_a_missing_key_is_refused(self):
        with _Tmp() as tmp:
            _, weights, ledger = self._pair(tmp)
        weights["rows"] = [row for row in weights["rows"]
                           if not (row["group_id"] == "Q4"
                                   and row["category_id"] == "CPI_HOUSING")]
        weights["metadata"]["numeric_digest"] = numeric_digest(weights["rows"])
        ledger["numeric_digest"] = weights["metadata"]["numeric_digest"]
        self._refused(weights, ledger, "not exactly the 5x8 expected keys")

    def test_an_extra_key_is_refused(self):
        with _Tmp() as tmp:
            _, weights, ledger = self._pair(tmp)
        weights["rows"].append({"group_id": "Q6", "category_id": "CPI_HOUSING",
                                "weight": 0.0})
        weights["metadata"]["numeric_digest"] = numeric_digest(weights["rows"])
        ledger["numeric_digest"] = weights["metadata"]["numeric_digest"]
        self._refused(weights, ledger, "unexpected [('Q6', 'CPI_HOUSING')]")

    def test_a_removed_disposition_is_refused(self):
        """The schema catches this first, which is the stronger check.

        The cross-document pass also requires a disposition on every item; that
        is defence in depth for a document reaching the validator by some route
        where the enum no longer applies, and is deliberately not claimed as the
        reachable path here.
        """
        with _Tmp() as tmp:
            _, weights, ledger = self._pair(tmp)
        ledger["items"][0]["disposition"] = ""
        self._refused(weights, ledger, "is not one of ['mapped'")

    def test_a_tampered_transfer_amount_is_refused(self):
        with _Tmp() as tmp:
            _, weights, ledger = self._pair(tmp)
        ledger["reconciliation"]["Q1"]["telephone_transferred"] = "9.9"
        self._refused(weights, ledger, "the source cell for 'Telephone services' is 2.4")

    def test_a_telephone_cell_outside_its_parent_is_refused(self):
        with _Tmp() as tmp:
            _, weights, ledger = self._pair(tmp)
        for item in ledger["items"]:
            if item["ce_item_label"] == "Telephone services":
                item["shares"]["Q1"] = "99.0"
        ledger["reconciliation"]["Q1"]["telephone_transferred"] = "99.0"
        self._refused(weights, ledger, "is not inside its parent")

    def test_an_altered_source_cell_is_refused(self):
        """Changing a share must break the parent total it feeds."""
        with _Tmp() as tmp:
            _, weights, ledger = self._pair(tmp)
        for item in ledger["items"]:
            if item["ce_item_label"] == "Housing":
                item["shares"]["Q5"] = "30.0"
        self._refused(weights, ledger, "top-level source cells sum to")

    def test_zero_alcohol_pairs_validate_despite_one_shared_digest(self):
        """Identical numbers under two labels is a valid outcome, not an error."""
        body = factory.valid_2023_body()
        at = factory.find_row(body, "Alcoholic beverages")
        alcohol = next(row for row in body[at:at + 5] if row.label == "Share")
        at = factory.find_row(body, "Miscellaneous")
        misc = next(row for row in body[at:at + 5] if row.label == "Share")
        for group in GROUPS:
            misc.values[group] = round(misc.values[group] + alcohol.values[group], 1)
            alcohol.values[group] = 0.0
        with _Tmp() as tmp:
            path = write_workbook(tmp / "nob.xlsx", body)
            documents = {}
            for candidate_id in ("C", "A"):
                _, built = build(path, candidate_id)
                documents[candidate_id] = (
                    build_weights_document(built, **self.WRITE),
                    build_ledger_document(
                        built, build_run_id=self.WRITE["build_run_id"],
                        rules_sha256=RULES_SHA256,
                        created_at=self.WRITE["created_at"]),
                )
        self.assertEqual(documents["C"][0]["metadata"]["numeric_digest"],
                         documents["A"][0]["metadata"]["numeric_digest"])
        self.assertNotEqual(documents["C"][0]["metadata"]["mapping_id"],
                            documents["A"][0]["metadata"]["mapping_id"])
        for candidate_id, (weights, ledger) in documents.items():
            with self.subTest(candidate=candidate_id):
                validate_candidate_documents(weights, ledger, repo_root=REPO_ROOT)
        # ...and the pair still has to be its own pair.
        self._refused(documents["C"][0], documents["A"][1],
                      "disagree on candidate_id")


class TestTheWriterRefusesTheSamePairs(unittest.TestCase):
    """Validation at the writer, not only in the validation function."""

    WRITE = TestPersistence.WRITE_KWARGS

    def test_a_tampered_candidate_is_never_persisted(self):
        """Corrupt the ledger the writer will build, through the candidate."""
        import dmi_pipeline.agents.ce_weights_builder as builder

        with _Tmp() as tmp:
            _, built = valid_build(tmp)
            out = tmp / "out"
            real_builder = builder.build_ledger_document

            def corrupt(candidate, **kwargs):
                document = real_builder(candidate, **kwargs)
                document["reconciliation"]["Q1"]["I_included_total"] = "88.8"
                return document

            with patch.object(builder, "build_ledger_document", corrupt):
                with self.assertRaises(CandidateError) as caught:
                    write_candidate_outputs(built, out, repo_root=REPO_ROOT,
                                            **self.WRITE)
            self.assertIn("the mapped amounts sum to", str(caught.exception))
            self.assertFalse(out.exists())
            self.assertEqual(sorted(p.name for p in tmp.iterdir()), ["ce.xlsx"])

    def test_a_swapped_mapping_id_is_never_persisted(self):
        import dmi_pipeline.agents.ce_weights_builder as builder

        with _Tmp() as tmp:
            _, built = valid_build(tmp)
            out = tmp / "out"
            real_builder = builder.build_weights_document

            def relabel(candidate, **kwargs):
                document = real_builder(candidate, **kwargs)
                document["metadata"]["mapping_id"] = "something_else"
                return document

            with patch.object(builder, "build_weights_document", relabel):
                with self.assertRaises(CandidateError) as caught:
                    write_candidate_outputs(built, out, repo_root=REPO_ROOT,
                                            **self.WRITE)
            self.assertIn("disagree on mapping_id", str(caught.exception))
            self.assertFalse(out.exists())


class TestTheOutputPairIsCompleteOrAbsent(unittest.TestCase):
    """A failure part-way through must leave no destination at all.

    The first implementation recorded a file as written only after its write
    returned, so a short write followed by an error left a ten-byte ledger in
    place and no cleanup.
    """

    WRITE = TestPersistence.WRITE_KWARGS
    NAMES = ("weights_by_group_2023_candidate_C.json",
             "weights_by_group_2023_candidate_C.ledger.json")

    def _short_write_on(self, target_name):
        """Patch open() so writing *target_name* truncates and then fails."""
        import builtins
        real_open = builtins.open

        def opener(file, mode="r", *args, **kwargs):
            handle = real_open(file, mode, *args, **kwargs)
            if str(file).endswith(target_name) and "w" in mode:
                real_write = handle.write

                def short(payload):
                    real_write(payload[:10])
                    raise OSError("no space left on device")

                handle.write = short
            return handle

        return patch.object(builtins, "open", opener)

    def test_a_short_write_on_either_file_leaves_nothing(self):
        for name in self.NAMES:
            with self.subTest(file=name), _Tmp() as tmp:
                _, built = valid_build(tmp)
                out = tmp / "out"
                with self._short_write_on(name):
                    with self.assertRaises((OSError, CandidateError)):
                        write_candidate_outputs(built, out, repo_root=REPO_ROOT,
                                                **self.WRITE)
                self.assertFalse(out.exists(), "a destination was left behind")
                leftovers = sorted(p.name for p in tmp.iterdir()
                                   if p.name != "ce.xlsx")
                self.assertEqual(leftovers, [], f"staging left: {leftovers}")

    def test_a_failure_during_finalization_leaves_nothing(self):
        with _Tmp() as tmp:
            _, built = valid_build(tmp)
            out = tmp / "out"
            with patch("os.replace", side_effect=OSError("cross-device link")):
                with self.assertRaises(OSError):
                    write_candidate_outputs(built, out, repo_root=REPO_ROOT,
                                            **self.WRITE)
            self.assertFalse(out.exists())
            self.assertEqual(sorted(p.name for p in tmp.iterdir()), ["ce.xlsx"])

    def test_a_successful_write_produces_exactly_the_pair(self):
        with _Tmp() as tmp:
            _, built = valid_build(tmp)
            out = tmp / "nested" / "out"
            written = write_candidate_outputs(built, out, repo_root=REPO_ROOT,
                                              **self.WRITE)
            self.assertEqual(sorted(p.name for p in out.iterdir()),
                             sorted(self.NAMES))
            for path in written.values():
                self.assertTrue(path.is_file())
                json.loads(path.read_text())

    def test_the_serialized_pair_is_what_was_validated(self):
        """A truncation that still parses must be caught after serialization."""
        with _Tmp() as tmp:
            _, built = valid_build(tmp)
            out = tmp / "out"
            written = write_candidate_outputs(built, out, repo_root=REPO_ROOT,
                                              **self.WRITE)
            weights = json.loads(written["weights"].read_text())
            ledger = json.loads(written["ledger"].read_text())
        validate_candidate_documents(weights, ledger, repo_root=REPO_ROOT)
        self.assertEqual(weights["metadata"]["numeric_digest"],
                         ledger["numeric_digest"])
        self.assertEqual(weights["metadata"]["numeric_digest"],
                         FIXTURE["variants"]["C"]["numeric_digest"])

    def test_a_symlinked_destination_is_refused(self):
        with _Tmp() as tmp:
            _, built = valid_build(tmp)
            real = tmp / "real"
            real.mkdir()
            link = tmp / "link"
            link.symlink_to(real, target_is_directory=True)
            with self.assertRaises(CandidateError) as caught:
                write_candidate_outputs(built, link, repo_root=REPO_ROOT,
                                        **self.WRITE)
            self.assertIn("existing destination", str(caught.exception))
            self.assertEqual(sorted(real.iterdir()), [])


# --------------------------------------------------------------------------
# regressions: the export boundary verifies against independent evidence
# --------------------------------------------------------------------------


class TestTheExportIsVerifiedAgainstItsSource(unittest.TestCase):
    """A coherent pair can still misrepresent the source or the recipe.

    Each mutation below produced two schema-valid documents that agreed with
    each other, and the writer persisted all of them.

    An earlier revision of these tests asserted that the document validator
    *passes* every one of them, on the reasoning that it reads the ledger's own
    cells and so cannot see a contradiction. That was too generous to the
    mutations. The reviewed contract and the ledger's stated cells between them
    establish most of these: the recipe can be resolved from the declared label
    and the arithmetic recomputed from the cells the ledger itself states. Only
    a substitution in which the cells *and* every figure derived from them move
    together genuinely needs the workbook bytes.

    So each case now asserts the layer that actually catches it, named
    explicitly, and the writer is exercised independently in every case.
    """

    WRITE = TestPersistence.WRITE_KWARGS

    def _candidates(self, tmp):
        """A genuine C and A built from one generated workbook."""
        path = write_valid_2023(tmp / "ce.xlsx")
        return build(path, "C")[1], build(path, "A")[1]

    def _documents(self, candidate, opts):
        weights = build_weights_document(candidate, **opts)
        ledger = build_ledger_document(
            candidate, build_run_id=opts["build_run_id"],
            rules_sha256=opts["rules_sha256"], created_at=opts["created_at"])
        return weights, ledger

    def _assert_no_residue(self, tmp, dest):
        self.assertFalse(dest.exists(), "a destination was left behind")
        residue = sorted(x.name for x in tmp.iterdir() if x.name != "ce.xlsx")
        self.assertEqual(residue, [], f"staging residue: {residue}")

    def _assert_refused_standalone(self, candidate, opts, tmp, substring,
                                   *, writer_substring=None):
        """Caught without the workbook, and independently by the writer too.

        ``substring`` names the contradiction the standalone validator finds.
        The writer is then exercised separately on the same object, because a
        refusal upstream in the writer must not be mistaken for this layer
        working.
        """
        weights, ledger = self._documents(candidate, opts)
        with self.assertRaises(CandidateError) as caught:
            validate_candidate_documents(weights, ledger, repo_root=REPO_ROOT)
        message = str(caught.exception)
        self.assertIn(substring, message)

        dest = tmp / "out"
        with self.assertRaises(CandidateError) as writer_caught:
            write_candidate_outputs(candidate, dest, repo_root=REPO_ROOT, **opts)
        if writer_substring is not None:
            self.assertIn(writer_substring, str(writer_caught.exception))
        self._assert_no_residue(tmp, dest)
        return message

    def _assert_refused_only_by_the_writer(self, candidate, opts, tmp, substring):
        """Kept only for defects that genuinely need the workbook bytes.

        The documents are internally coherent and pass their own contract; only
        a comparison against the original bytes can see the problem.
        """
        weights, ledger = self._documents(candidate, opts)
        validate_candidate_documents(weights, ledger, repo_root=REPO_ROOT)

        dest = tmp / "out"
        with self.assertRaises(CandidateError) as caught:
            write_candidate_outputs(candidate, dest, repo_root=REPO_ROOT, **opts)
        message = str(caught.exception)
        self.assertIn(substring, message)
        self._assert_no_residue(tmp, dest)
        return message

    # -- the control -------------------------------------------------------

    def test_a_genuine_candidate_still_writes_both_files(self):
        for candidate_id in ("C", "A"):
            with self.subTest(candidate=candidate_id), _Tmp() as tmp:
                path = write_valid_2023(tmp / "ce.xlsx")
                built = build(path, candidate_id)[1]
                written = write_candidate_outputs(
                    built, tmp / "out", repo_root=REPO_ROOT, **self.WRITE)
                self.assertEqual(len(written), 2)
                document = json.loads(written["weights"].read_text())
                self.assertEqual(document["metadata"]["numeric_digest"],
                                 FIXTURE["variants"][candidate_id]["numeric_digest"])

    # -- 1. the label ------------------------------------------------------

    def test_a_consistently_relabelled_candidate_is_refused(self):
        """C's numbers presented as A, with A's mapping id and A's filename."""
        for src, dst in (("C", "A"), ("A", "C")):
            with self.subTest(relabelled=f"{src}->{dst}"), _Tmp() as tmp:
                path = write_valid_2023(tmp / "ce.xlsx")
                forged = replace(build(path, src)[1],
                                 candidate_id=dst,
                                 mapping_id=build(path, dst)[1].mapping_id)
                self._assert_refused_standalone(
                    forged, dict(self.WRITE), tmp,
                    "does not follow from the cells the ledger states",
                    writer_substring="is not the included total derived from "
                                     "the source cells")

    def test_a_relabelled_candidate_cannot_choose_its_filename(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            forged = replace(build(path, "C")[1], candidate_id="A",
                             mapping_id=build(path, "A")[1].mapping_id)
            with self.assertRaises(CandidateError):
                write_candidate_outputs(forged, tmp / "out",
                                        repo_root=REPO_ROOT, **self.WRITE)
            self.assertFalse((tmp / "out").exists())

    def test_a_mapping_id_that_is_not_the_reviewed_one_is_refused(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            forged = replace(build(path, "C")[1], mapping_id="something_plausible")
            self._assert_refused_standalone(
                forged, dict(self.WRITE), tmp,
                "but the reviewed mapping for it is",
                writer_substring="is not the reviewed mapping for")

    # -- 2. the amounts ----------------------------------------------------

    def test_a_coordinated_amount_and_weight_swap_is_refused(self):
        """Both moved together, the digest refreshed, every group still at 1."""
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            for row in (built.amounts["Q1"], built.weights["Q1"]):
                x, y = "CPI_APPAREL", "CPI_OTHER"
                row[x], row[y] = row[y], row[x]
            # The forgery is internally perfect: sums intact, digest refreshed.
            self.assertAlmostEqual(sum(built.weights["Q1"].values()), 1.0, places=12)
            self.assertNotEqual(built.numeric_digest(),
                                FIXTURE["variants"]["C"]["numeric_digest"])
            self._assert_refused_standalone(
                built, dict(self.WRITE), tmp,
                "amount '3.7' does not follow from the cells the ledger states",
                writer_substring="is not the amount the reviewed recipe derives "
                                 "from the source cells")

    def test_a_single_changed_weight_is_refused(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            built.weights["Q3"]["CPI_HOUSING"] += 1e-9
            self._assert_refused_standalone(
                built, dict(self.WRITE), tmp, "is not 32.4/87.4",
                writer_substring="is not the weight derived from the source cells")

    def test_a_changed_denominator_is_refused(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            built.denominators["Q2"] = built.denominators["Q2"] + Decimal("0.1")
            self._assert_refused_standalone(
                built, dict(self.WRITE), tmp,
                "the normalization denominator is 91.0",
                writer_substring="is not the included total derived from the "
                                 "source cells")

    # -- 3. the source cells ----------------------------------------------

    def test_swapped_parent_shares_that_preserve_the_total_are_refused(self):
        """T is unchanged, the amounts are untouched, the digest is genuine."""
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            before = built.ledger.total_T("Q1")
            food = built.ledger.items["Food"].shares
            housing = built.ledger.items["Housing"].shares
            food["Q1"], housing["Q1"] = housing["Q1"], food["Q1"]
            self.assertEqual(built.ledger.total_T("Q1"), before)
            self.assertEqual(built.numeric_digest(),
                             FIXTURE["variants"]["C"]["numeric_digest"])
            self._assert_refused_standalone(
                built, dict(self.WRITE), tmp,
                "does not follow from the cells the ledger states",
                writer_substring="but the source bytes give")

    def test_a_balanced_but_wrong_exclusion_disposition_is_refused(self):
        """Re-labelling an exclusion as mapped, with nothing else changed."""
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            item = built.ledger.items["Cash contributions"]
            self.assertEqual(item.disposition, "excluded_out_of_scope")
            built.ledger.items["Cash contributions"] = replace(
                item, disposition="mapped")
            # The structural layer now answers this one first, and more
            # directly than the budget identity did: the reviewed disposition
            # for this item is a fact of the contract, not an inference from
            # the totals. The writer's own evidence-based refusal is still
            # exercised independently by the helper.
            self._assert_refused_standalone(
                built, dict(self.WRITE), tmp,
                "the reviewed disposition is 'excluded_out_of_scope'",
                writer_substring="the ledger claims disposition='mapped'")

    def test_an_altered_source_coordinate_is_refused(self):
        """A coordinate that is internally plausible but not the source's.

        Both rows move together, so the reviewed relationship -- Share
        immediately after Mean, below the label -- still holds and the
        structural layer has nothing to object to. Only a comparison against
        the reparsed source can see that these are not the rows the figures
        came from, which is why this one is the writer's to catch.
        """
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            item = built.ledger.items["Apparel and services"]
            moved = replace(item, mean_row=item.mean_row + 4,
                            share_row=item.share_row + 4)
            self.assertEqual(moved.share_row, moved.mean_row + 1)
            self.assertLess(moved.label_row, moved.mean_row)
            built.ledger.items["Apparel and services"] = moved
            self._assert_refused_only_by_the_writer(
                built, dict(self.WRITE), tmp, "share_row")

    # -- 4. the trust label ------------------------------------------------

    def test_a_forged_pinned_trust_label_is_refused(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            forged = replace(built, ledger=replace(
                built.ledger, source_trust=SOURCE_TRUST_PINNED))
            message = self._assert_refused_standalone(
                forged, dict(self.WRITE), tmp,
                "claims source_trust='pinned' but records source_checksum=",
                writer_substring="its source bytes are not the reviewed workbook")
            self.assertIn(FIXTURE["attribution"]["workbook_sha256"], message)

    def test_copying_the_real_digest_into_synthetic_metadata_is_refused(self):
        """The recorded checksum is checked against the bytes, not believed."""
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            forged = replace(built, ledger=replace(
                built.ledger,
                workbook_sha256=FIXTURE["attribution"]["workbook_sha256"],
                source_trust=SOURCE_TRUST_PINNED))
            self._assert_refused_only_by_the_writer(
                forged, dict(self.WRITE), tmp,
                "but its own source bytes hash to")

    def test_a_candidate_with_no_source_bytes_is_refused(self):
        """Absent evidence is never a pass."""
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            stripped = replace(built, ledger=replace(
                built.ledger, source_bytes=None))
            self._assert_refused_only_by_the_writer(
                stripped, dict(self.WRITE), tmp, "carries no source bytes")

    def test_the_downgrade_branch_fires_on_matching_bytes(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            own = built.ledger.workbook_sha256
            artifact = copy.deepcopy(candidates())
            artifact["applies_to"]["workbook_sha256"] = own
            reviewed = {"common_rules": artifact["common_rules"],
                        "applies_to": artifact["applies_to"],
                        "variants": artifact["variants"],
                        "artifact_version": artifact["artifact_version"]}
            with patch.object(ce_builder, "reviewed_contract",
                              lambda repo_root: reviewed):
                with self.assertRaises(CandidateError) as caught:
                    write_candidate_outputs(built, tmp / "out",
                                            repo_root=REPO_ROOT, **self.WRITE)
            self.assertIn("silently downgraded", str(caught.exception))
            self.assertFalse((tmp / "out").exists())

    # -- 5. the rules fingerprint -----------------------------------------

    def test_a_wrong_rules_hash_in_both_documents_is_refused(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            opts = dict(self.WRITE, rules_sha256="0" * 64)
            weights, ledger = self._documents(built, opts)
            # Both documents repeat the same false hash, so they agree with
            # each other. Agreement is not authority: the fingerprint is
            # recomputed from the reviewed rules the running code holds.
            self.assertEqual(weights["metadata"]["rules_sha256"],
                             ledger["rules_sha256"])
            self._assert_refused_standalone(
                built, opts, tmp,
                "contradicts the reviewed definition",
                writer_substring="is not the fingerprint of the reviewed "
                                 "shared rules")

    def test_a_wrong_artifact_version_is_refused(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            opts = dict(self.WRITE, candidates_artifact_version="0.2.0")
            with self.assertRaises(CandidateError) as caught:
                write_candidate_outputs(built, tmp / "out",
                                        repo_root=REPO_ROOT, **opts)
            self.assertIn("is not the reviewed artifact version",
                          str(caught.exception))
            self.assertFalse((tmp / "out").exists())

    def test_the_fingerprint_is_recomputed_not_accepted(self):
        reviewed = reviewed_contract(REPO_ROOT)
        self.assertEqual(rules_fingerprint(reviewed["common_rules"]), RULES_SHA256)
        for pin in reviewed["common_rules"]["reviewed_variants"].values():
            self.assertEqual(pin["rules_sha256"], RULES_SHA256)


class TestTheReviewedContract(unittest.TestCase):
    """The shape of the reviewed definitions, asserted rather than assumed.

    The validator takes its expected group and category sets from here, not
    from the pair under inspection, so these are the numbers everything else is
    measured against.
    """

    def setUp(self):
        self.reviewed = reviewed_contract(REPO_ROOT)
        self.rules = self.reviewed["common_rules"]

    def test_five_groups_and_eight_categories(self):
        self.assertEqual(reviewed_group_ids(self.rules),
                         ("Q1", "Q2", "Q3", "Q4", "Q5"))
        self.assertEqual(len(reviewed_category_ids(self.rules)), 8)
        self.assertEqual(reviewed_category_ids(self.rules), tuple(sorted((
            "CPI_FOOD_BEVERAGES", "CPI_HOUSING", "CPI_APPAREL",
            "CPI_TRANSPORTATION", "CPI_MEDICAL_CARE", "CPI_RECREATION",
            "CPI_EDU_COMM", "CPI_OTHER"))))
        self.assertNotIn("CPI_ALL_ITEMS", reviewed_category_ids(self.rules))

    def test_fourteen_parents_and_one_nested_row(self):
        self.assertEqual(len(self.rules["required_top_level_items"]), 14)
        nested = self.rules["required_nested_items"]
        self.assertEqual([spec["ce_item_label"] for spec in nested],
                         ["Telephone services"])
        self.assertEqual(nested[0]["nested_under"], "Housing")

    def test_each_parent_is_counted_once(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            ledger = build(path, "C")[0]
        parents = ledger.top_level_labels()
        self.assertEqual(len(parents), 14)
        self.assertEqual(len(set(parents)), 14)
        self.assertNotIn("Telephone services", parents)

    def test_the_two_explicit_exclusions(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            ledger = build(path, "C")[0]
        excluded = sorted(label for label, item in ledger.items.items()
                          if item.disposition == "excluded_out_of_scope")
        self.assertEqual(excluded,
                         ["Cash contributions",
                          "Personal insurance and pensions"])

    def test_the_transfer_debits_once_and_credits_once(self):
        transfer = self.rules["transfer"]
        self.assertEqual(transfer["debit"]["ce_item_label"], "Telephone services")
        self.assertEqual(transfer["debit"]["from"], "Housing")
        self.assertEqual(transfer["credit"]["to"], "CPI_EDU_COMM")
        self.assertEqual(transfer["debit"].get("times", 1), 1)
        self.assertEqual(transfer["credit"].get("times", 1), 1)

    def test_c_uses_food_alone_and_a_adds_alcohol_once(self):
        pins = self.rules["reviewed_variants"]
        self.assertEqual(pins["C"]["food_numerator_add_ce_items"], ["Food"])
        self.assertEqual(pins["A"]["food_numerator_add_ce_items"],
                         ["Food", "Alcoholic beverages"])
        self.assertEqual(pins["A"]["food_numerator_add_ce_items"].count(
            "Alcoholic beverages"), 1)

    def test_the_residual_bound_applies_only_to_T_against_100(self):
        bound = self.rules["reconciliation"]["rounding_residual"]["max_abs"]
        self.assertEqual(Decimal(str(bound)), Decimal("0.7"))
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
        for gid, row in built.reconciliation.items():
            residual = Decimal(row["rounding_residual_T_minus_100"])
            self.assertEqual(residual,
                             Decimal(row["T_parent_total"]) - Decimal(100))
            self.assertLessEqual(abs(residual), Decimal("0.7"))
            # The identities themselves hold exactly, with no tolerance.
            self.assertEqual(
                Decimal(row["I_included_total"])
                + Decimal(row["X_explicit_exclusions"])
                + Decimal(row["unmapped_spending"]),
                Decimal(row["T_parent_total"]))

    def test_the_two_recipes_differ_by_exactly_the_alcohol_share(self):
        """I_A - I_C = B, at source precision, for every group."""
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            ledger, built_c = build(path, "C")
            built_a = build(path, "A")[1]
        for gid in reviewed_group_ids(self.rules):
            B = ledger.share("Alcoholic beverages", gid)
            self.assertGreater(B, 0)
            with self.subTest(group=gid):
                self.assertEqual(
                    built_a.denominators[gid] - built_c.denominators[gid], B)
                # ...and each identity in its own form
                self.assertEqual(
                    built_c.denominators[gid]
                    + ledger.excluded_X(gid) + B, ledger.total_T(gid))
                self.assertEqual(
                    built_a.denominators[gid]
                    + ledger.excluded_X(gid), ledger.total_T(gid))

    def test_a_consistently_renamed_group_is_refused(self):
        """A pair that agrees on a group the contract does not declare."""
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            weights = build_weights_document(
                built, **TestPersistence.WRITE_KWARGS)
            ledger = build_ledger_document(
                built, build_run_id="TEST_RUN", rules_sha256=RULES_SHA256,
                created_at="2026-12-18T12:00:00Z")
        for document in (weights, ledger):
            for key in ("weights", "amounts_percentage_points",
                        "denominators_percentage_points", "reconciliation"):
                if key in document:
                    document[key]["Q6"] = document[key].pop("Q5")
        for row in weights["rows"]:
            if row["group_id"] == "Q5":
                row["group_id"] = "Q6"
        weights["metadata"]["numeric_digest"] = numeric_digest(weights["rows"])
        ledger["numeric_digest"] = weights["metadata"]["numeric_digest"]
        with self.assertRaises(CandidateError) as caught:
            validate_candidate_documents(weights, ledger, repo_root=REPO_ROOT)
        self.assertIn("not the reviewed", str(caught.exception))


class TestAuthorityIsAnchoredToTheRunningCode(unittest.TestCase):
    """A caller-supplied root must never become the source of trust.

    Copying the schemas and the definitions to another directory, changing only
    ``applies_to.workbook_sha256`` there, and passing that directory as
    ``repo_root`` used to make a substituted workbook its own authority: a
    different workbook was parsed, both documents were labelled ``pinned``, and
    the standalone validator accepted them even when given the genuine root.

    Authority now comes from the running code's own checkout.
    """

    WRITE = TestPersistence.WRITE_KWARGS

    @staticmethod
    def _altered_workbook(tmp):
        """The reviewer's alteration: Q1 Apparel +0.5, Q1 Housing -0.5."""
        body = factory.valid_2023_body()
        for label, delta in (("Apparel and services", 0.5), ("Housing", -0.5)):
            start = factory.find_row(body, label)
            share = next(r for r in body[start:start + 5] if r.label == "Share")
            share.values["Q1"] = round(share.values["Q1"] + delta, 1)
        return write_workbook(tmp / "local.xlsx", body)

    def _substituted_root(self, tmp, source):
        """A copied root whose only change is the workbook pin."""
        other = tmp / "other-root"
        shutil.copytree(REPO_ROOT / "schemas", other / "schemas")
        artifact = reviewed_contract()
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        self.assertNotEqual(artifact["applies_to"]["workbook_sha256"], digest)
        artifact["applies_to"]["workbook_sha256"] = digest
        target = other / DEFAULT_CANDIDATES_PATH
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps(artifact))
        return other, artifact, digest

    def _forged(self, tmp):
        """Build the altered pair and stamp the false pinned claim here.

        The parser no longer lets any dictionary confer pinned trust, so the
        forgery is made where a forgery belongs -- in test code. The altered
        workbook is parsed for what it is, test-only, and the claim is then
        moved to ``pinned`` with :func:`dataclasses.replace`. The real source
        bytes and their actual checksum are left intact, so the pair is exactly
        the one the earlier substitution produced: pinned label, non-reviewed
        digest, every figure internally coherent.
        """
        source = self._altered_workbook(tmp)
        other, artifact, digest = self._substituted_root(tmp, source)
        ledger = extract_ce_ledger(source, "quintile", weights_year=2023,
                                   source_trust=SOURCE_TRUST_TEST_ONLY)
        built = build_candidate_weights(ledger, "C")
        self.assertNotEqual(built.numeric_digest(),
                            FIXTURE["variants"]["C"]["numeric_digest"])
        self.assertEqual(ledger.workbook_sha256, digest)
        built = replace(built, ledger=replace(built.ledger,
                                              source_trust=SOURCE_TRUST_PINNED))
        self.assertEqual(built.ledger.source_trust, SOURCE_TRUST_PINNED)
        return built, other, digest

    def test_the_code_root_is_the_authority(self):
        self.assertEqual(CODE_ROOT, Path(ce_builder.__file__).resolve().parents[2])
        self.assertTrue((CODE_ROOT / DEFAULT_CANDIDATES_PATH).is_file())
        # Independent of the current directory.
        here = Path.cwd()
        try:
            os.chdir(tempfile.gettempdir())
            self.assertEqual(reviewed_contract()["artifact_version"], "0.3.0")
        finally:
            os.chdir(here)

    def test_a_supplied_root_cannot_redefine_the_definitions(self):
        """The copied-root writer, exercised on its own.

        A genuine test-only build is handed to the writer with the substituted
        root, so the refusal can only come from the root check rather than from
        a forged claim caught upstream.
        """
        with _Tmp() as tmp:
            source = self._altered_workbook(tmp)
            other, _, _ = self._substituted_root(tmp, source)
            ledger = extract_ce_ledger(source, "quintile", weights_year=2023,
                                       source_trust=SOURCE_TRUST_TEST_ONLY)
            built = build_candidate_weights(ledger, "C")
            with self.assertRaises(CandidateError) as caught:
                write_candidate_outputs(built, tmp / "substitute",
                                        repo_root=other, **self.WRITE)
            message = str(caught.exception)
            self.assertIn("cannot redefine what is reviewed", message)
            self.assertFalse((tmp / "substitute").exists())
            self.assertEqual(
                sorted(p.name for p in tmp.iterdir()),
                sorted(["local.xlsx", "other-root"]),
            )

    def test_the_forged_pair_is_refused_by_the_standalone_validator(self):
        """The check the reviewer's script loses once the writer refuses.

        Their harness nests this inside the substitution case, so a writer
        refusal makes it disappear. The pair is therefore constructed directly
        here and handed to the standalone validator with the genuine root.
        """
        with _Tmp() as tmp:
            built, _, digest = self._forged(tmp)
            weights = build_weights_document(built, **self.WRITE)
            ledger = build_ledger_document(
                built, build_run_id=self.WRITE["build_run_id"],
                rules_sha256=self.WRITE["rules_sha256"],
                created_at=self.WRITE["created_at"])
        # Both documents claim the pinned trust level, as they did before.
        self.assertEqual(weights["metadata"]["source_trust"], SOURCE_TRUST_PINNED)
        self.assertEqual(ledger["source"]["source_trust"], SOURCE_TRUST_PINNED)
        self.assertEqual(weights["metadata"]["source_checksum"], digest)

        with self.assertRaises(CandidateError) as caught:
            validate_candidate_documents(weights, ledger, repo_root=REPO_ROOT)
        message = str(caught.exception)
        self.assertIn("claims source_trust='pinned' but records source_checksum=",
                      message)
        self.assertIn(REVIEWED_WORKBOOK_SHA256, message)

    def test_the_forged_pair_is_refused_through_the_real_writer_too(self):
        """Exercised independently, in case the writer refuses earlier."""
        with _Tmp() as tmp:
            built, _, _ = self._forged(tmp)
            with self.assertRaises(CandidateError) as caught:
                write_candidate_outputs(built, tmp / "out",
                                        repo_root=REPO_ROOT, **self.WRITE)
            self.assertIn("not the reviewed workbook", str(caught.exception))
            self.assertFalse((tmp / "out").exists())

    def test_altered_rules_with_a_recomputed_self_pin_are_refused(self):
        """A copied definition that re-pins itself is still not reviewed."""
        with _Tmp() as tmp:
            artifact = copy.deepcopy(reviewed_contract())
            for rule in artifact["common_rules"]["recipe"]:
                if rule["category_id"] == "CPI_OTHER":
                    rule["add_ce_items"].append("Reading")
            fresh = rules_fingerprint(artifact["common_rules"])
            for pin in artifact["common_rules"]["reviewed_variants"].values():
                pin["rules_sha256"] = fresh
            other = tmp / "root"
            (other / DEFAULT_CANDIDATES_PATH).parent.mkdir(parents=True)
            (other / DEFAULT_CANDIDATES_PATH).write_text(json.dumps(artifact))
            shutil.copytree(REPO_ROOT / "schemas", other / "schemas")

            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            with self.assertRaises(CandidateError) as caught:
                write_candidate_outputs(built, tmp / "out", repo_root=other,
                                        **dict(self.WRITE, rules_sha256=fresh))
            self.assertIn("cannot redefine what is reviewed", str(caught.exception))
            self.assertFalse((tmp / "out").exists())

    def test_a_substituted_definitions_file_in_the_code_root_is_refused(self):
        """Tampering with the checked-in artifact itself fails closed."""
        artifact = copy.deepcopy(reviewed_contract())
        artifact["applies_to"]["workbook_sha256"] = "0" * 64
        with patch.object(ce_builder, "load_candidates_artifact",
                          lambda path=None: artifact):
            with self.assertRaises(CandidateError) as caught:
                reviewed_contract()
        self.assertIn("not the reviewed definitions this code was built against",
                      str(caught.exception))

    def test_schemas_are_read_from_the_code_root(self):
        """An alternate root cannot supply a weaker contract."""
        import inspect
        source = inspect.getsource(ce_builder.validate_candidate_documents)
        self.assertIn("trusted_path(WEIGHTS_SCHEMA)", source)
        self.assertIn("trusted_path(LEDGER_SCHEMA)", source)
        self.assertNotIn("repo_root / WEIGHTS_SCHEMA", source)

    def test_an_alternate_root_cannot_authorize_writes_into_the_real_checkout(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            elsewhere = tmp / "root"
            elsewhere.mkdir()
            for subtree in ("data", "deploy", "web", "registry", "schemas"):
                target = CODE_ROOT / subtree / "candidate-out"
                with self.subTest(subtree=subtree):
                    with self.assertRaises(CandidateError) as caught:
                        write_candidate_outputs(built, target,
                                                repo_root=elsewhere, **self.WRITE)
                    self.assertIn("protected subtree", str(caught.exception))
                    self.assertFalse(target.exists())

    def test_a_legitimate_worktree_still_works(self):
        """CODE_ROOT follows the code, so a worktree copy is fine."""
        self.assertTrue((CODE_ROOT / "dmi_pipeline" / "agents"
                         / "ce_weights_builder.py").is_file())
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            written = write_candidate_outputs(built, tmp / "out",
                                              repo_root=CODE_ROOT, **self.WRITE)
            self.assertEqual(len(written), 2)


class TestProvenanceIsDerivedNotAsserted(unittest.TestCase):
    """Fields that follow from the source and the code are not a caller's.

    Each of these was written verbatim into the documents, so an export could
    describe itself as a different release, policy revision, calculation or
    builder than the one that produced it.
    """

    WRITE = TestPersistence.WRITE_KWARGS

    CONTRADICTIONS = {
        "source_release_id": "BLS_CE_2024_TABLE_1101",
        "policy_revision": "9.9.9",
        "calculation_revision": "unknown",
        "builder_revision": "unknown",
        "candidates_artifact_version": "0.2.0",
        "rules_sha256": "0" * 64,
    }

    def test_the_authority_is_what_the_reviewed_definition_says(self):
        with _Tmp() as tmp:
            ledger = build(write_valid_2023(tmp / "ce.xlsx"), "C")[0]
        authority = authoritative_provenance(ledger, reviewed_contract())
        self.assertEqual(authority["source_release_id"], "BLS_CE_2023_TABLE_1101")
        self.assertEqual(authority["policy_revision"], "0.3.0")
        self.assertEqual(authority["candidates_artifact_version"], "0.3.0")
        self.assertEqual(authority["calculation_revision"],
                         "ce_candidate_calculation/0.2.0")
        self.assertEqual(authority["builder_revision"], "ce_weights_builder/0.2.0")
        self.assertEqual(authority["rules_sha256"], RULES_SHA256)

    def test_each_contradictory_claim_is_refused(self):
        for field, value in self.CONTRADICTIONS.items():
            with self.subTest(field=field), _Tmp() as tmp:
                path = write_valid_2023(tmp / "ce.xlsx")
                built = build(path, "C")[1]
                dest = tmp / "out"
                with self.assertRaises(CandidateError) as caught:
                    write_candidate_outputs(
                        built, dest, repo_root=REPO_ROOT,
                        **dict(self.WRITE, **{field: value}))
                message = str(caught.exception)
                self.assertIn(field, message)
                self.assertFalse(dest.exists())
                residue = sorted(p.name for p in tmp.iterdir()
                                 if p.name != "ce.xlsx")
                self.assertEqual(residue, [])

    def test_the_candidate_policy_revision_is_not_the_approval_policy(self):
        """They are different documents and must not be conflated."""
        approval = json.loads(
            (REPO_ROOT / "registry" / "policies"
             / "approved_weight_identities_v0_1.json").read_text())
        with _Tmp() as tmp:
            ledger = build(write_valid_2023(tmp / "ce.xlsx"), "C")[0]
        authority = authoritative_provenance(ledger, reviewed_contract())
        self.assertEqual(approval["policy_version"], "0.2.0")
        self.assertEqual(authority["policy_revision"], "0.3.0")
        self.assertNotEqual(approval["policy_version"],
                            authority["policy_revision"])

    def test_run_specific_metadata_is_still_the_callers(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            written = write_candidate_outputs(
                built, tmp / "out", repo_root=REPO_ROOT,
                **dict(self.WRITE, build_run_id="A_PARTICULAR_RUN",
                       git_sha="0" * 40))
            document = json.loads(written["weights"].read_text())
        self.assertEqual(document["metadata"]["build_run_id"], "A_PARTICULAR_RUN")
        self.assertEqual(document["metadata"]["git_sha"], "0" * 40)
        self.assertEqual(document["metadata"]["created_at"],
                         self.WRITE["created_at"])


class TestExactKeySetsAreEnforced(unittest.TestCase):
    """Extra keys were silently discarded rather than refused."""

    WRITE = TestPersistence.WRITE_KWARGS

    def _refused(self, mutate, substring):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = copy.deepcopy(build(path, "C")[1])
            mutate(built)
            dest = tmp / "out"
            with self.assertRaises(CandidateError) as caught:
                write_candidate_outputs(built, dest, repo_root=REPO_ROOT,
                                        **self.WRITE)
            self.assertIn(substring, str(caught.exception))
            self.assertFalse(dest.exists())
            residue = sorted(p.name for p in tmp.iterdir() if p.name != "ce.xlsx")
            self.assertEqual(residue, [])

    def test_an_extra_group_denominator_is_refused(self):
        def mutate(built):
            built.denominators["Q6"] = built.denominators["Q1"]
        self._refused(mutate, "unexpected ['Q6']")

    def test_an_extra_category_amount_is_refused(self):
        def mutate(built):
            built.amounts["Q1"]["CPI_X"] = built.amounts["Q1"]["CPI_OTHER"]
        self._refused(mutate, "unexpected ['CPI_X']")

    def test_an_extra_group_in_amounts_is_refused(self):
        def mutate(built):
            built.amounts["Q6"] = dict(built.amounts["Q1"])
        self._refused(mutate, "unexpected ['Q6']")

    def test_an_extra_weight_key_is_refused(self):
        def mutate(built):
            built.weights["Q1"]["CPI_X"] = 0.01
        self._refused(mutate, "unexpected ['CPI_X']")

    def test_a_missing_group_is_refused(self):
        def mutate(built):
            del built.denominators["Q5"]
        self._refused(mutate, "missing ['Q5']")

    def test_an_extra_source_item_is_refused(self):
        def mutate(built):
            built.ledger.items["Invented line"] = replace(
                built.ledger.items["Reading"], ce_item_label="Invented line")
        self._refused(mutate,
                      "the ledger carries item(s) absent from the source: "
                      "['Invented line']")


class TestTheStagedPairMatchesTheSource(unittest.TestCase):
    """A construction fault injected after verification must still fail."""

    WRITE = TestPersistence.WRITE_KWARGS

    def test_an_altered_share_row_is_refused(self):
        """The arithmetic still reconciles and the document round-trips."""
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            real = ce_builder.build_ledger_document

            def wrong_coordinate(*args, **kwargs):
                document = real(*args, **kwargs)
                # Moved as a pair, so the row relationships still hold and the
                # structural layer passes: this probes the comparison against
                # the independently reparsed ledger.
                document["items"][0]["mean_row"] += 2
                document["items"][0]["share_row"] += 2
                return document

            dest = tmp / "out"
            with patch.object(ce_builder, "build_ledger_document",
                              wrong_coordinate):
                with self.assertRaises(CandidateError) as caught:
                    write_candidate_outputs(built, dest, repo_root=REPO_ROOT,
                                            **self.WRITE)
            message = str(caught.exception)
            self.assertIn("does not describe the verified source", message)
            self.assertIn("share_row", message)
            self.assertFalse(dest.exists())
            self.assertEqual(sorted(p.name for p in tmp.iterdir()), ["ce.xlsx"])

    def test_an_altered_group_header_is_refused(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            real = ce_builder.build_ledger_document

            def wrong_header(*args, **kwargs):
                document = real(*args, **kwargs)
                document["groups"][0]["header"] = "Something else entirely"
                return document

            dest = tmp / "out"
            with patch.object(ce_builder, "build_ledger_document", wrong_header):
                with self.assertRaises(CandidateError) as caught:
                    write_candidate_outputs(built, dest, repo_root=REPO_ROOT,
                                            **self.WRITE)
            self.assertIn("header", str(caught.exception))
            self.assertFalse(dest.exists())

    def test_a_schema_valid_alteration_during_staging_is_refused(self):
        """Injected between validation and the final rename."""
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            real_dumps = ce_builder.json.dumps
            state = {"done": False}

            def tamper(obj, *args, **kwargs):
                # Only the ledger document; the reviewed artifact also has a
                # "reconciliation" key, and it is not this shape.
                if (not state["done"] and isinstance(obj, dict)
                        and obj.get("ledger_version") and "reconciliation" in obj):
                    state["done"] = True
                    obj = copy.deepcopy(obj)
                    obj["reconciliation"]["Q1"]["I_included_total"] = "95.3"
                return real_dumps(obj, *args, **kwargs)

            dest = tmp / "out"
            with patch.object(ce_builder.json, "dumps", tamper):
                with self.assertRaises(CandidateError) as caught:
                    write_candidate_outputs(built, dest, repo_root=REPO_ROOT,
                                            **self.WRITE)
            self.assertTrue(state["done"], "the tamper never fired")
            self.assertFalse(dest.exists())
            self.assertEqual(sorted(p.name for p in tmp.iterdir()), ["ce.xlsx"])


class TestTheParserTrustsOnlyTheRunningCode(unittest.TestCase):
    """What may confer pinned trust on a parse: nothing a caller controls.

    The default definitions used to be loaded from a relative path, resolved
    against the current directory, and a supplied dictionary was taken at face
    value. Either channel let a different workbook be parsed and labelled
    ``pinned``.
    """

    def _substitute(self, tmp):
        """A workbook that is not the reviewed one, and a copied definition."""
        source = write_valid_2023(tmp / "ce.xlsx")
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        self.assertNotEqual(digest, REVIEWED_WORKBOOK_SHA256)
        artifact = copy.deepcopy(reviewed_contract())
        artifact["applies_to"]["workbook_sha256"] = digest
        root = tmp / "other"
        target = root / DEFAULT_CANDIDATES_PATH
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps(artifact))
        return source, root, artifact, digest

    def test_the_working_directory_cannot_supply_the_definitions(self):
        """Case parser-default-cwd."""
        with _Tmp() as tmp:
            source, root, _, digest = self._substitute(tmp)
            here = Path.cwd()
            try:
                os.chdir(root)
                with self.assertRaises(CETableError) as caught:
                    extract_ce_ledger(source, "quintile", weights_year=2023)
            finally:
                os.chdir(here)
            message = str(caught.exception)
            self.assertIn("is not the reviewed source workbook", message)
            self.assertIn(REVIEWED_WORKBOOK_SHA256, message)
            self.assertIn(digest, message)

    def test_a_supplied_dictionary_cannot_change_the_authority(self):
        """Case parser-supplied-dictionary, from the genuine directory.

        The reviewer's harness runs both parser probes from the substituted
        directory, so a path error there could mask this one. It is isolated
        here: the working directory is the real checkout, and the only thing
        offered to the parser is the dictionary itself.
        """
        with _Tmp() as tmp:
            source, _, artifact, _ = self._substitute(tmp)
            self.assertEqual(Path.cwd(), Path.cwd())  # unchanged, by construction
            with self.assertRaises(UnsupportedCETable) as caught:
                extract_ce_ledger(source, "quintile", weights_year=2023,
                                  candidates=artifact)
            message = str(caught.exception)
            self.assertIn("a pinned parse uses the reviewed definitions", message)
            self.assertIn(REVIEWED_DEFINITION_SHA256, message)

    def test_a_supplied_path_is_no_longer_an_authority_channel(self):
        """The parameter that resolved against the current directory is gone."""
        import inspect

        signature = inspect.signature(extract_ce_ledger)
        self.assertNotIn("candidates_path", signature.parameters)
        self.assertNotIn("candidates_path",
                         inspect.signature(build_candidate_weights).parameters)

    def test_the_reviewed_definitions_are_still_accepted_when_supplied(self):
        """Passing the genuine definitions explicitly is only a check."""
        with _Tmp() as tmp:
            source = write_valid_2023(tmp / "ce.xlsx")
            ledger = extract_ce_ledger(source, "quintile", weights_year=2023,
                                       candidates=reviewed_contract(),
                                       source_trust=SOURCE_TRUST_TEST_ONLY)
            self.assertEqual(ledger.source_trust, SOURCE_TRUST_TEST_ONLY)

    def test_test_only_parsing_still_accepts_alternative_definitions(self):
        """The offline tests must keep being able to vary the rules."""
        with _Tmp() as tmp:
            source, _, artifact, digest = self._substitute(tmp)
            ledger = extract_ce_ledger(source, "quintile", weights_year=2023,
                                       candidates=artifact,
                                       source_trust=SOURCE_TRUST_TEST_ONLY)
            self.assertEqual(ledger.source_trust, SOURCE_TRUST_TEST_ONLY)
            self.assertEqual(ledger.workbook_sha256, digest)
            built = build_candidate_weights(ledger, "C", candidates=artifact)
            self.assertEqual(built.numeric_digest(),
                             FIXTURE["variants"]["C"]["numeric_digest"])

    def test_a_pinned_request_is_never_silently_downgraded(self):
        """It fails; it does not quietly become test-only."""
        with _Tmp() as tmp:
            source = write_valid_2023(tmp / "ce.xlsx")
            with self.assertRaises(CETableError):
                extract_ce_ledger(source, "quintile", weights_year=2023,
                                  source_trust=SOURCE_TRUST_PINNED)


class TestTheRawLedgerArraysAreChecked(unittest.TestCase):
    """Cases renamed-exclusion .. missing-telephone.

    Each mutation is applied to a fresh, valid document pair, and each is
    checked by the standalone validator with no workbook available.
    """

    WRITE = TestPersistence.WRITE_KWARGS

    def _pair(self, tmp):
        path = write_valid_2023(tmp / "ce.xlsx")
        built = build(path, "C")[1]
        weights = build_weights_document(built, **self.WRITE)
        ledger = build_ledger_document(
            built, build_run_id=self.WRITE["build_run_id"],
            rules_sha256=self.WRITE["rules_sha256"],
            created_at=self.WRITE["created_at"])
        # Valid before the mutation, so each test proves its own change.
        validate_candidate_documents(weights, ledger, repo_root=REPO_ROOT)
        return weights, ledger

    def _refused(self, weights, ledger, substring):
        with self.assertRaises(CandidateError) as caught:
            validate_candidate_documents(weights, ledger, repo_root=REPO_ROOT)
        message = str(caught.exception)
        self.assertIn(substring, message)
        return message

    @staticmethod
    def _item(ledger, label):
        return next(x for x in ledger["items"] if x["ce_item_label"] == label)

    def test_a_renamed_exclusion_is_refused(self):
        """Case renamed-exclusion: every figure still reconciles."""
        with _Tmp() as tmp:
            weights, ledger = self._pair(tmp)
            self._item(ledger, "Cash contributions")["ce_item_label"] = \
                "Unreviewed expense"
            message = self._refused(ledger=ledger, weights=weights,
                                    substring="unexpected ['Unreviewed expense']")
            self.assertIn("missing ['Cash contributions']", message)
            # The second exclusion is untouched and still required.
            self.assertEqual(
                self._item(ledger, "Personal insurance and pensions")
                ["disposition"], "excluded_out_of_scope")

    def test_an_extra_parent_is_refused(self):
        """Case extra-parent: a fifteenth, zero-valued top-level item."""
        with _Tmp() as tmp:
            weights, ledger = self._pair(tmp)
            cash = self._item(ledger, "Cash contributions")
            ledger["items"].append(dict(cash, ce_item_label="Additional expense",
                                        shares={g: "0.0" for g in cash["shares"]}))
            message = self._refused(weights, ledger,
                                    "unexpected ['Additional expense']")
            self.assertIn("14 reviewed top-level items", message)

    def test_a_duplicated_item_is_refused(self):
        """Counts as well as identities: the same label twice."""
        with _Tmp() as tmp:
            weights, ledger = self._pair(tmp)
            ledger["items"].append(dict(self._item(ledger, "Reading")))
            self._refused(weights, ledger, "['Reading'] more than once")

    def test_swapped_group_headers_are_refused(self):
        """Case swapped-headers: Q1 and Q5 keep their ids, swap meanings."""
        with _Tmp() as tmp:
            weights, ledger = self._pair(tmp)
            groups = ledger["groups"]
            groups[0]["header"], groups[4]["header"] = (
                groups[4]["header"], groups[0]["header"])
            message = self._refused(weights, ledger, "does not normalize to the")
            self.assertIn("Q1 is the lowest fifth and Q5 the highest", message)

    def test_a_reordered_but_correctly_labelled_column_stays_valid(self):
        """The positive side: order is not meaning."""
        with _Tmp() as tmp:
            weights, ledger = self._pair(tmp)
            ledger["groups"] = list(reversed(ledger["groups"]))
            validate_candidate_documents(weights, ledger, repo_root=REPO_ROOT)

    def test_a_header_differing_only_in_spacing_stays_valid(self):
        """Normalization is the parser's, so whitespace and case are fine."""
        with _Tmp() as tmp:
            weights, ledger = self._pair(tmp)
            entry = ledger["groups"][0]
            entry["header"] = "  " + entry["header"].upper() + "  "
            validate_candidate_documents(weights, ledger, repo_root=REPO_ROOT)

    def test_a_share_on_the_mean_row_is_refused(self):
        """Case share-on-mean-row: the two can never be the same row."""
        with _Tmp() as tmp:
            weights, ledger = self._pair(tmp)
            item = ledger["items"][0]
            item["share_row"] = item["mean_row"]
            self._refused(weights, ledger,
                          "Share immediately follows Mean inside the "
                          "expenditure block")

    def test_a_label_below_its_mean_row_is_refused(self):
        """The label precedes Mean, whatever the row numbers are."""
        with _Tmp() as tmp:
            weights, ledger = self._pair(tmp)
            item = ledger["items"][0]
            item["label_row"] = item["mean_row"] + 1
            self._refused(weights, ledger, "the label precedes Mean")

    def test_a_valid_gap_between_label_and_mean_stays_valid(self):
        """Only the relationships are enforced, not the distances."""
        with _Tmp() as tmp:
            weights, ledger = self._pair(tmp)
            for item in ledger["items"]:
                item["mean_row"] += 10
                item["share_row"] += 10
            validate_candidate_documents(weights, ledger, repo_root=REPO_ROOT)

    def test_a_sixth_share_is_refused(self):
        """Case extra-share: on an excluded item, which is still read."""
        with _Tmp() as tmp:
            weights, ledger = self._pair(tmp)
            self._item(ledger, "Cash contributions")["shares"]["Q6"] = "10.0"
            message = self._refused(weights, ledger, "unexpected ['Q6']")
            self.assertIn("Cash contributions", message)

    def test_a_missing_share_is_refused(self):
        """The same check in the other direction."""
        with _Tmp() as tmp:
            weights, ledger = self._pair(tmp)
            del self._item(ledger, "Reading")["shares"]["Q3"]
            self._refused(weights, ledger, "missing ['Q3']")

    def test_a_missing_telephone_item_is_refused_before_dereference(self):
        """Case missing-telephone: a named domain error, not a KeyError."""
        with _Tmp() as tmp:
            weights, ledger = self._pair(tmp)
            ledger["items"] = [x for x in ledger["items"]
                               if x["ce_item_label"] != "Telephone services"]
            message = self._refused(weights, ledger,
                                    "missing ['Telephone services']")
            self.assertIn("required nested item", message)

    def test_the_calculation_names_a_missing_telephone_item(self):
        """And the dereference itself is guarded, for any caller."""
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            stripped = {k: v for k, v in built.ledger.items.items()
                        if k != "Telephone services"}
            ledger = replace(built.ledger, items=stripped)
            with self.assertRaises(CandidateError) as caught:
                build_candidate_weights(ledger, "C")
            message = str(caught.exception)
            self.assertIn("Telephone services", message)
            self.assertIn("Housing", message)
            self.assertIn("CPI_EDU_COMM", message)
            # A domain error, not a KeyError escaping from a dereference.
            self.assertNotIsInstance(caught.exception, KeyError)

    def test_a_misplaced_nested_item_is_refused(self):
        """It is never a top-level parent, and never under anything else."""
        with _Tmp() as tmp:
            weights, ledger = self._pair(tmp)
            self._item(ledger, "Telephone services")["parent_label"] = "Food"
            self._refused(weights, ledger, "the rules place it under 'Housing'")

    def test_a_wrong_disposition_is_refused(self):
        """The reviewed disposition is a fact of the contract."""
        with _Tmp() as tmp:
            weights, ledger = self._pair(tmp)
            self._item(ledger, "Cash contributions")["disposition"] = "mapped"
            self._refused(weights, ledger,
                          "the reviewed disposition is 'excluded_out_of_scope'")

    def test_an_extra_reconciliation_quantity_is_refused(self):
        """Case extra-reconciliation-key, in a serialized document.

        Here the strict schema answers first, which is the stronger refusal:
        the ledger contract allows no additional properties.
        """
        with _Tmp() as tmp:
            weights, ledger = self._pair(tmp)
            ledger["reconciliation"]["Q1"]["undeclared"] = "100.0"
            self._refused(weights, ledger,
                          "('undeclared' was unexpected)")

    def test_an_extra_reconciliation_quantity_on_the_supplied_object(self):
        """And the reviewer's case itself: on the object handed to the writer.

        No schema applies yet at that point. The export used to succeed,
        discarding the field on the way -- which is still an acceptance.
        """
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            built.reconciliation["Q1"]["undeclared"] = "100.0"
            dest = tmp / "out"
            with self.assertRaises(CandidateError) as caught:
                write_candidate_outputs(built, dest, repo_root=REPO_ROOT,
                                        **self.WRITE)
            message = str(caught.exception)
            self.assertIn("unexpected ['undeclared']", message)
            self.assertIn("Q1", message)
            self.assertFalse(dest.exists())
            self.assertEqual(sorted(x.name for x in tmp.iterdir()), ["ce.xlsx"])

    def test_a_missing_reconciliation_quantity_on_the_supplied_object(self):
        """The same comparison in the other direction."""
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            dropped = sorted(built.reconciliation["Q3"])[0]
            del built.reconciliation["Q3"][dropped]
            with self.assertRaises(CandidateError) as caught:
                write_candidate_outputs(built, tmp / "out",
                                        repo_root=REPO_ROOT, **self.WRITE)
            self.assertIn(f"missing ['{dropped}']", str(caught.exception))


class TestFixedProvenanceFieldsAreChecked(unittest.TestCase):
    """Cases source_dataset_id, numeric_digest_algorithm and ledger_version.

    Each is fixed by the reviewed definition or by this code, so a construction
    fault that rewrites one after the figures are computed has to be caught by
    comparison with a trusted expectation rather than by anything in the pair.
    """

    WRITE = TestPersistence.WRITE_KWARGS

    def _inject(self, tmp, field, value):
        """Reproduce the reviewer's injection and prove it executed."""
        path = write_valid_2023(tmp / "ce.xlsx")
        built = build(path, "C")[1]
        is_ledger = field == "ledger_version"
        name = "build_ledger_document" if is_ledger else "build_weights_document"
        original = getattr(ce_builder, name)
        seen = []

        def faulty(*args, **kwargs):
            document = original(*args, **kwargs)
            target = document if is_ledger else document["metadata"]
            seen.append(target.get(field))
            target[field] = value
            return document

        dest = tmp / "out"
        with patch.object(ce_builder, name, faulty):
            with self.assertRaises(CandidateError) as caught:
                write_candidate_outputs(built, dest, repo_root=REPO_ROOT,
                                        **self.WRITE)
        # The fault really ran, and really changed a correct value.
        self.assertTrue(seen, "the injected builder was never called")
        self.assertNotEqual(seen[0], value)
        self.assertFalse(dest.exists())
        self.assertEqual(sorted(x.name for x in tmp.iterdir()), ["ce.xlsx"])
        return str(caught.exception), seen[0]

    def test_an_unrelated_source_dataset_id_is_refused(self):
        with _Tmp() as tmp:
            message, before = self._inject(tmp, "source_dataset_id", "UNRELATED")
            self.assertEqual(before, reviewed_contract()["source_dataset_id"])
            self.assertIn("source_dataset_id='UNRELATED'", message)
            self.assertIn(reviewed_contract()["source_dataset_id"], message)

    def test_a_wrong_numeric_digest_algorithm_is_refused(self):
        with _Tmp() as tmp:
            message, before = self._inject(tmp, "numeric_digest_algorithm",
                                           "wrong")
            self.assertEqual(before, NUMERIC_DIGEST_ALGORITHM)
            self.assertIn("numeric_digest_algorithm='wrong'", message)
            self.assertIn(NUMERIC_DIGEST_ALGORITHM, message)

    def test_a_bumped_ledger_version_is_refused(self):
        with _Tmp() as tmp:
            message, before = self._inject(tmp, "ledger_version", "9.9.9")
            self.assertEqual(before, LEDGER_VERSION)
            self.assertIn("ledger_version='9.9.9'", message)
            self.assertIn(LEDGER_VERSION, message)

    def test_the_three_fields_are_checked_standalone_as_well(self):
        """Not only at the writer: with no workbook in sight."""
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            built = build(path, "C")[1]
            for field, value, in_ledger in (
                    ("source_dataset_id", "UNRELATED", False),
                    ("numeric_digest_algorithm", "wrong", False),
                    ("ledger_version", "9.9.9", True)):
                weights = build_weights_document(built, **self.WRITE)
                ledger = build_ledger_document(
                    built, build_run_id=self.WRITE["build_run_id"],
                    rules_sha256=self.WRITE["rules_sha256"],
                    created_at=self.WRITE["created_at"])
                (ledger if in_ledger else weights["metadata"])[field] = value
                with self.assertRaises(CandidateError) as caught:
                    validate_candidate_documents(weights, ledger,
                                                 repo_root=REPO_ROOT)
                self.assertIn(field, str(caught.exception))

    def test_the_ledger_format_version_is_not_the_artifact_version(self):
        """They move independently, and are not interchangeable."""
        self.assertEqual(LEDGER_VERSION, "0.2.0")
        self.assertEqual(reviewed_contract()["artifact_version"], "0.3.0")
        self.assertNotEqual(LEDGER_VERSION,
                            reviewed_contract()["artifact_version"])
