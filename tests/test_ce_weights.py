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
import unittest
from decimal import Decimal, getcontext
from pathlib import Path

from dmi_pipeline.agents.ce_weights_builder import (
    CETableError,
    CandidateError,
    UnsupportedCETable,
    build_candidate_weights,
    build_ledger_document,
    build_weights_document,
    candidate_ids,
    extract_ce_ledger,
    load_candidates_artifact,
    numeric_digest,
    validate_candidate_documents,
    write_candidate_outputs,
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


def build(path: Path, candidate_id: str = "C", *, artifact=None):
    art = artifact or candidates()
    ledger = extract_ce_ledger(path, "quintile", weights_year=2023, candidates=art)
    return ledger, build_candidate_weights(ledger, candidate_id, candidates=art)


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
        return artifact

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
                                  candidates=candidates())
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
                                  candidates=candidates())

    def test_another_vintage_is_refused(self):
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            with self.assertRaises(UnsupportedCETable) as caught:
                extract_ce_ledger(path, "quintile", weights_year=2024,
                                  candidates=candidates())
        self.assertIn("separate human review", str(caught.exception))

    def test_another_table_title_is_refused(self):
        with _Tmp() as tmp:
            path = write_workbook(
                tmp / "ce.xlsx", factory.valid_2023_body(),
                title="Table 1110. Deciles of income before taxes, 2023",
            )
            with self.assertRaises(UnsupportedCETable):
                extract_ce_ledger(path, "quintile", weights_year=2023,
                                  candidates=candidates())

    def test_the_first_sheet_is_the_one_read(self):
        with _Tmp() as tmp:
            path = write_workbook(tmp / "ce.xlsx", factory.valid_2023_body(),
                                  extra_sheets=("Notes", "Technical"))
            ledger = extract_ce_ledger(path, "quintile", weights_year=2023,
                                       candidates=candidates())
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
                                  candidates=candidates())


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
                                       candidates=candidates())
            with self.assertRaises(CandidateError):
                build_candidate_weights(ledger, "B", candidates=candidates())

    def test_swapped_candidate_labels_are_detected(self):
        """If the artifact's variants were swapped, the digests would swap."""
        artifact = copy.deepcopy(candidates())
        first, second = artifact["variants"]
        first["candidate_id"], second["candidate_id"] = (
            second["candidate_id"], first["candidate_id"])
        with _Tmp() as tmp:
            path = write_valid_2023(tmp / "ce.xlsx")
            _, swapped = build(path, "C", artifact=artifact)
            self.assertEqual(swapped.numeric_digest(),
                             FIXTURE["variants"]["A"]["numeric_digest"])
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
        policy_revision="0.2.0",
        calculation_revision="ce_candidate_calculation/0.2.0",
        builder_revision="ce_weights_builder/0.2.0",
        candidates_artifact_version="0.2.0",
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

    def test_an_existing_destination_file_is_refused(self):
        with _Tmp() as tmp:
            built = self._built(tmp)
            out = tmp / "out"
            write_candidate_outputs(built, out, repo_root=REPO_ROOT,
                                    **self.WRITE_KWARGS)
            before = (out / "weights_by_group_2023_candidate_C.json").read_bytes()
            with self.assertRaises(CandidateError) as caught:
                write_candidate_outputs(built, out, repo_root=REPO_ROOT,
                                        **self.WRITE_KWARGS)
            self.assertIn("refusing to overwrite", str(caught.exception))
            self.assertEqual(
                (out / "weights_by_group_2023_candidate_C.json").read_bytes(), before)

    def test_candidates_are_written_under_separate_names(self):
        with _Tmp() as tmp:
            out = tmp / "out"
            for candidate_id in ("C", "A"):
                built = self._built(tmp / candidate_id, candidate_id)
                written = write_candidate_outputs(built, out, repo_root=REPO_ROOT,
                                                  **self.WRITE_KWARGS)
                self.assertIn(f"candidate_{candidate_id}", written["weights"].name)
            self.assertEqual(len(sorted(out.iterdir())), 4)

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
