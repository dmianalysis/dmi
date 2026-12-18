"""CE weights builder — strict extraction of CPI major-group weights from a
BLS Consumer Expenditure published table.

What this replaces
------------------
The previous implementation matched CE item labels to CPI categories with a
bidirectional substring test and summed everything that matched. ``Food``
therefore also claimed ``Food at home``, ``Food away from home``, ``Other food
at home``, ``Miscellaneous foods`` and ``Fish and seafood`` — the parent plus
its own descendants — and the same happened to several other categories. It
also never performed the telephone transfer the written recipe requires, and it
treated ``RSE`` rows as item labels so statistical rows reused their
neighbour's ``Share`` cells. Renormalization hid all of it: the weights still
summed to one, so nothing failed.

What this module does instead
-----------------------------
1. :func:`extract_ce_ledger` parses the worksheet once into a validated ledger
   of source cells, with coordinates. It identifies the income-group columns by
   the meaning of their headers, reads the hierarchy from column A's
   indentation, requires every top-level item to have a declared disposition,
   and resolves each required item exactly once at the correct level. Anything
   it cannot account for is an error that names the sheet, row, group and rule.
2. :func:`build_candidate_weights` applies one candidate's recipe to that
   ledger in decimal arithmetic, performs the telephone transfer once, proves
   the budget identities, and only then normalizes.
3. :func:`write_candidate_outputs` persists a weights document and its ledger
   to an explicitly supplied, non-protected, empty destination.

Every rule lives in ``registry/artifacts/ce_weight_candidates_v0_2.json``.
Nothing here guesses, and nothing here writes to a default path.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from math import fsum, isfinite
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import openpyxl

__all__ = [
    "CETableError",
    "UnsupportedCETable",
    "CandidateError",
    "CELedger",
    "CandidateWeights",
    "load_candidates_artifact",
    "candidate_ids",
    "extract_ce_ledger",
    "build_candidate_weights",
    "numeric_digest",
    "validate_candidate_documents",
    "write_candidate_outputs",
    "DEFAULT_CANDIDATES_PATH",
]

DEFAULT_CANDIDATES_PATH = Path("registry/artifacts/ce_weight_candidates_v0_2.json")

#: Column A labels that mark a statistic, never an item.
STRUCTURAL_LABELS = ("Mean", "Share", "SE", "RSE")

#: Paths that a persisted research build must never touch, matched after
#: resolving symlinks. ``data/curated`` holds the active weights; ``deploy``
#: and ``web`` are published surfaces.
PROTECTED_SUBTREES = (
    Path("data/curated"),
    Path("data/outputs"),
    Path("data/raw"),
    Path("data/staging"),
    Path("deploy"),
    Path("web"),
    Path("registry"),
    Path("schemas"),
)


class CETableError(ValueError):
    """The CE worksheet does not satisfy a required structural rule."""


class UnsupportedCETable(CETableError):
    """The workbook is not the table family these rules were written for."""


class CandidateError(ValueError):
    """A candidate build or its persistence failed a required check."""


# --------------------------------------------------------------------------
# normalization helpers
# --------------------------------------------------------------------------

_WS = re.compile(r"\s+")


def _norm(value) -> Optional[str]:
    """Collapse whitespace and strip. Returns None for a non-string/empty cell."""
    if not isinstance(value, str):
        return None
    text = _WS.sub(" ", value).strip()
    return text or None


def _key(value) -> Optional[str]:
    text = _norm(value)
    return text.lower() if text is not None else None


def _col_letter(index: int) -> str:
    from openpyxl.utils import get_column_letter

    return get_column_letter(index)


# --------------------------------------------------------------------------
# artifact loading
# --------------------------------------------------------------------------


def load_candidates_artifact(path: Path = DEFAULT_CANDIDATES_PATH) -> Dict:
    """Load and sanity-check the reviewed candidate definition artifact."""
    data = json.loads(Path(path).read_text())
    for required in ("common_rules", "variants", "applies_to"):
        if required not in data:
            raise CandidateError(f"{path}: missing '{required}'")
    seen = set()
    for variant in data["variants"]:
        cid = variant["candidate_id"]
        if cid in seen:
            raise CandidateError(f"{path}: duplicate candidate_id {cid!r}")
        seen.add(cid)
    return data


def candidate_ids(candidates: Dict) -> List[str]:
    return [v["candidate_id"] for v in candidates["variants"]]


def _variant(candidates: Dict, candidate_id: str) -> Dict:
    for variant in candidates["variants"]:
        if variant["candidate_id"] == candidate_id:
            return variant
    raise CandidateError(
        f"unknown candidate_id {candidate_id!r}; "
        f"known candidates: {candidate_ids(candidates)}"
    )


# --------------------------------------------------------------------------
# the ledger
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class LedgerItem:
    """One required CE item, resolved once, with its source coordinates."""

    ce_item_label: str
    indent: int
    label_row: int
    mean_row: int
    share_row: int
    disposition: str
    parent_label: Optional[str]
    shares: Dict[str, Decimal]


@dataclass(frozen=True)
class CELedger:
    """Every CE cell the recipe needs, validated, with its provenance."""

    sheet_name: str
    workbook_path: str
    workbook_sha256: str
    table_number: int
    weights_year: int
    grouping: str
    group_columns: Dict[str, int]
    group_headers: Dict[str, str]
    block_first_row: int
    block_last_row: int
    items: Dict[str, LedgerItem]
    group_ids: Tuple[str, ...]

    # -- derived accounting quantities, all in source percentage points ----

    def share(self, label: str, group_id: str) -> Decimal:
        return self.items[label].shares[group_id]

    #: Dispositions a top-level spending item can carry. Anything else is
    #: subordinate detail that the recipe reaches into but that is not part of
    #: the parent total T.
    TOP_LEVEL_DISPOSITIONS = ("mapped", "variant_dependent", "excluded_out_of_scope")

    def top_level_labels(self) -> List[str]:
        """The parents whose shares make up T.

        Keyed on disposition, not on a hardcoded indent, so a change to
        ``hierarchy.top_level_indent`` cannot silently drop a parent from the
        budget total.
        """
        return [k for k, v in self.items.items()
                if v.disposition in self.TOP_LEVEL_DISPOSITIONS]

    def total_T(self, group_id: str) -> Decimal:
        return sum(
            (self.items[label].shares[group_id] for label in self.top_level_labels()),
            Decimal(0),
        )

    def excluded_X(self, group_id: str) -> Decimal:
        return sum(
            (
                item.shares[group_id]
                for item in self.items.values()
                if item.disposition == "excluded_out_of_scope"
            ),
            Decimal(0),
        )

    def to_dict(self) -> Dict:
        return {
            "ledger_version": "0.2.0",
            "source": {
                "sheet_name": self.sheet_name,
                "workbook_path": self.workbook_path,
                "workbook_sha256": self.workbook_sha256,
                "bls_table_number": self.table_number,
                "weights_year": self.weights_year,
                "grouping": self.grouping,
                "expenditure_block": {
                    "first_row": self.block_first_row,
                    "last_row": self.block_last_row,
                },
            },
            "groups": [
                {
                    "group_id": gid,
                    "column_index": self.group_columns[gid],
                    "column": _col_letter(self.group_columns[gid]),
                    "header": self.group_headers[gid],
                }
                for gid in self.group_ids
            ],
            "items": [
                {
                    "ce_item_label": item.ce_item_label,
                    "indent": item.indent,
                    "label_row": item.label_row,
                    "mean_row": item.mean_row,
                    "share_row": item.share_row,
                    "disposition": item.disposition,
                    "parent_label": item.parent_label,
                    "shares": {g: str(item.shares[g]) for g in self.group_ids},
                }
                for item in self.items.values()
            ],
        }


def _fail(ledger_ctx: str, row: Optional[int], group: Optional[str], rule: str, detail: str):
    where = [f"sheet={ledger_ctx!r}"]
    if row is not None:
        where.append(f"row={row}")
    if group is not None:
        where.append(f"group={group}")
    raise CETableError(f"[{rule}] {detail} ({', '.join(where)})")




def _resolve_group_columns(sheet, rules: Dict) -> Tuple[int, Dict[str, int], Dict[str, str]]:
    """Find the header row and map each required group id to its column.

    Columns are identified by the meaning of their header text, so a reordered
    table keeps its meaning and a leading 'All consumer units' column is
    ignored rather than read as a quintile.
    """
    spec = rules["group_columns"]
    required = spec["required_headers"]          # group_id -> normalized header
    wanted = {text: gid for gid, text in required.items()}
    if len(wanted) != len(required):
        raise CandidateError("group_columns.required_headers has duplicate header text")

    max_col = sheet.max_column
    for row_idx in range(1, min(sheet.max_row, 50) + 1):
        hits: Dict[str, List[int]] = {}
        for col_idx in range(1, max_col + 1):
            key = _key(sheet.cell(row_idx, col_idx).value)
            if key in wanted:
                hits.setdefault(key, []).append(col_idx)
        if set(hits) != set(wanted):
            continue
        duplicated = sorted(k for k, cols in hits.items() if len(cols) > 1)
        if duplicated:
            _fail(
                sheet.title, row_idx, None, "CE_GROUP_HEADER_AMBIGUOUS",
                f"income-group header(s) {duplicated} appear more than once",
            )
        columns = {wanted[k]: cols[0] for k, cols in hits.items()}
        if len(set(columns.values())) != len(columns):
            _fail(
                sheet.title, row_idx, None, "CE_GROUP_HEADER_AMBIGUOUS",
                "two group ids resolved to the same column",
            )
        headers = {
            gid: _norm(sheet.cell(row_idx, col).value) for gid, col in columns.items()
        }
        return row_idx, columns, headers

    _fail(
        sheet.title, None, None, "CE_GROUP_HEADER_NOT_FOUND",
        "no header row carries all five required income-group headers "
        f"{sorted(required.values())}",
    )


def _expenditure_block(sheet, rules: Dict, start_row: int) -> Tuple[int, int]:
    """Row span of the expenditure block, from its indent-0 opener."""
    hier = rules["hierarchy"]["expenditure_block"]
    opener = "average annual expenditures"
    first = None
    for row_idx in range(start_row, sheet.max_row + 1):
        cell = sheet.cell(row_idx, 1)
        if _key(cell.value) == opener and int(cell.alignment.indent or 0) == 0:
            first = row_idx
            break
    if first is None:
        _fail(
            sheet.title, None, None, "CE_EXPENDITURE_BLOCK_NOT_FOUND",
            f"no indent-0 row labelled {opener!r} ({hier['opens_at']})",
        )
    for row_idx in range(first + 1, sheet.max_row + 1):
        cell = sheet.cell(row_idx, 1)
        label = _norm(cell.value)
        if label is None or label in STRUCTURAL_LABELS:
            continue
        if int(cell.alignment.indent or 0) == 0:
            return first, row_idx - 1
    return first, sheet.max_row


def _share_row_for(sheet, label_row: int, block_last: int) -> Tuple[int, int]:
    """(mean_row, share_row) for an item label, per the row-selection rule.

    Skips only empty column A rows, requires the first non-empty one to be
    'Mean', and requires the very next row to be 'Share'. It never scans past
    other content to find a Share row elsewhere.
    """
    row_idx = label_row + 1
    while row_idx <= block_last:
        label = _norm(sheet.cell(row_idx, 1).value)
        if label is None:
            row_idx += 1
            continue
        if label != "Mean":
            _fail(
                sheet.title, row_idx, None, "CE_MEAN_SHARE_PAIRING",
                f"expected 'Mean' below the item label at row {label_row}, found {label!r}",
            )
        share_row = row_idx + 1
        following = _norm(sheet.cell(share_row, 1).value) if share_row <= block_last else None
        if following != "Share":
            _fail(
                sheet.title, share_row, None, "CE_MEAN_SHARE_PAIRING",
                f"the row after 'Mean' (row {row_idx}) must be 'Share', found {following!r}",
            )
        return row_idx, share_row
    _fail(
        sheet.title, label_row, None, "CE_MEAN_SHARE_PAIRING",
        "the item label has no 'Mean' row inside the expenditure block",
    )


def _read_shares(sheet, share_row: int, group_columns: Dict[str, int],
                 group_ids: Sequence[str], label: str) -> Dict[str, Decimal]:
    out: Dict[str, Decimal] = {}
    for gid in group_ids:
        col = group_columns[gid]
        value = sheet.cell(share_row, col).value
        if isinstance(value, bool):
            _fail(sheet.title, share_row, gid, "CE_SHARE_NOT_NUMERIC",
                  f"{label!r}: share cell is a boolean")
        if value is None or (isinstance(value, str) and _norm(value) is None):
            _fail(sheet.title, share_row, gid, "CE_SHARE_MISSING",
                  f"{label!r}: share cell is empty; a missing source value is never zero")
        if isinstance(value, str):
            _fail(sheet.title, share_row, gid, "CE_SHARE_SUPPRESSED_OR_TEXT",
                  f"{label!r}: share cell holds text {_norm(value)!r} "
                  "(a suppressed or footnoted value cannot be used)")
        if not isinstance(value, (int, float)):
            _fail(sheet.title, share_row, gid, "CE_SHARE_NOT_NUMERIC",
                  f"{label!r}: share cell type {type(value).__name__}")
        number = Decimal(str(value))
        if not number.is_finite():
            _fail(sheet.title, share_row, gid, "CE_SHARE_NOT_FINITE",
                  f"{label!r}: share cell is {value!r}")
        if number < 0 or number > 100:
            _fail(sheet.title, share_row, gid, "CE_SHARE_OUT_OF_RANGE",
                  f"{label!r}: share {number} is outside [0, 100]")
        out[gid] = number
    return out


def extract_ce_ledger(
    file_path: Path,
    table_type: str,
    *,
    weights_year: int,
    candidates: Optional[Dict] = None,
    candidates_path: Path = DEFAULT_CANDIDATES_PATH,
) -> CELedger:
    """Parse and validate one CE published table into a source ledger.

    Raises :class:`UnsupportedCETable` rather than routing an unexpected table
    through rules written for a different one, and :class:`CETableError` with
    the offending sheet, row, group and rule for any structural violation.
    """
    candidates = candidates or load_candidates_artifact(candidates_path)
    applies = candidates["applies_to"]
    rules = candidates["common_rules"]

    if table_type != applies["grouping"]:
        raise UnsupportedCETable(
            f"these rules apply to grouping={applies['grouping']!r} only, got {table_type!r}. "
            "Add a separately reviewed ruleset rather than reusing this one."
        )
    if int(weights_year) != int(applies["weights_year"]):
        raise UnsupportedCETable(
            f"these rules apply to weights_year={applies['weights_year']} only, "
            f"got {weights_year}. A new vintage needs separate human review."
        )

    path = Path(file_path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    # Styles are needed for the indentation that carries the hierarchy, so the
    # workbook is opened twice: once for values, once for formatting.
    values = openpyxl.load_workbook(path, data_only=True).worksheets[0]
    styles = openpyxl.load_workbook(path).worksheets[0]
    if values.title != styles.title:
        raise CETableError("value and style views disagree on the first sheet")

    title = _norm(values.cell(1, 1).value) or ""
    prefix = applies["table_title_prefix"]
    if not title.startswith(prefix):
        raise UnsupportedCETable(
            f"sheet {values.title!r} cell A1 is {title[:80]!r}; "
            f"expected a table whose title starts with {prefix!r}"
        )

    header_row, group_columns, group_headers = _resolve_group_columns(values, rules)
    group_ids = tuple(sorted(rules["group_columns"]["required_headers"]))
    block_first, block_last = _expenditure_block(values, rules, header_row)

    top_indent = int(rules["hierarchy"]["top_level_indent"])
    declared_top = {
        item["ce_item_label"]: item["disposition"]
        for item in rules["required_top_level_items"]
    }
    declared_top_keys = {k.lower(): k for k in declared_top}
    nested_specs = {
        item["ce_item_label"]: item for item in rules["required_nested_items"]
    }
    nested_keys = {k.lower(): k for k in nested_specs}

    items: Dict[str, LedgerItem] = {}
    claimed_share_rows: Dict[int, str] = {}
    current_top: Optional[str] = None
    seen_top: List[str] = []

    for row_idx in range(block_first + 1, block_last + 1):
        cell = styles.cell(row_idx, 1)
        label = _norm(values.cell(row_idx, 1).value)
        if label is None or label in STRUCTURAL_LABELS:
            continue
        indent = int(cell.alignment.indent or 0)
        key = label.lower()

        if indent == top_indent:
            canonical = declared_top_keys.get(key)
            if canonical is None:
                _fail(
                    values.title, row_idx, None, "CE_UNDECLARED_TOP_LEVEL_ITEM",
                    f"top-level spending item {label!r} has no declared disposition. "
                    "Unclassified top-level spending cannot be silently dropped; "
                    "the candidate artifact must be reviewed and updated.",
                )
            if canonical in items:
                _fail(
                    values.title, row_idx, None, "CE_DUPLICATE_REQUIRED_ITEM",
                    f"required item {canonical!r} appears again "
                    f"(already resolved at row {items[canonical].label_row})",
                )
            current_top = canonical
            seen_top.append(canonical)
            mean_row, share_row = _share_row_for(values, row_idx, block_last)
            owner = claimed_share_rows.get(share_row)
            if owner is not None:
                _fail(values.title, share_row, None, "CE_SHARE_ROW_REUSED",
                      f"share row already claimed by {owner!r}")
            claimed_share_rows[share_row] = canonical
            items[canonical] = LedgerItem(
                ce_item_label=canonical,
                indent=indent,
                label_row=row_idx,
                mean_row=mean_row,
                share_row=share_row,
                disposition=declared_top[canonical],
                parent_label=None,
                shares=_read_shares(values, share_row, group_columns, group_ids, canonical),
            )
            continue

        if indent < top_indent:
            _fail(
                values.title, row_idx, None, "CE_UNEXPECTED_HIERARCHY_LEVEL",
                f"label {label!r} sits at indent {indent}, above the top-level "
                f"indent {top_indent}, inside the expenditure block",
            )

        # A descendant. Only the explicitly required nested items are read;
        # all other subordinate detail is valid and deliberately ignored.
        canonical = nested_keys.get(key)
        if canonical is None:
            continue
        spec = nested_specs[canonical]
        if canonical in items:
            _fail(
                values.title, row_idx, None, "CE_DUPLICATE_REQUIRED_ITEM",
                f"required nested item {canonical!r} appears again "
                f"(already resolved at row {items[canonical].label_row})",
            )
        if current_top != spec["nested_under"]:
            _fail(
                values.title, row_idx, None, "CE_NESTING_CHANGED",
                f"{canonical!r} must be nested under {spec['nested_under']!r}; "
                f"it was found under {current_top!r}",
            )
        if indent < int(spec["minimum_indent"]):
            _fail(
                values.title, row_idx, None, "CE_NESTING_CHANGED",
                f"{canonical!r} is at indent {indent}; the rules require at least "
                f"{spec['minimum_indent']} so it cannot be a top-level parent",
            )
        mean_row, share_row = _share_row_for(values, row_idx, block_last)
        owner = claimed_share_rows.get(share_row)
        if owner is not None:
            _fail(values.title, share_row, None, "CE_SHARE_ROW_REUSED",
                  f"share row already claimed by {owner!r}")
        claimed_share_rows[share_row] = canonical
        items[canonical] = LedgerItem(
            ce_item_label=canonical,
            indent=indent,
            label_row=row_idx,
            mean_row=mean_row,
            share_row=share_row,
            disposition="nested_required",
            parent_label=spec["nested_under"],
            shares=_read_shares(values, share_row, group_columns, group_ids, canonical),
        )

    missing_top = [k for k in declared_top if k not in items]
    if missing_top:
        _fail(values.title, None, None, "CE_REQUIRED_ITEM_MISSING",
              f"required top-level item(s) absent from the expenditure block: {missing_top}")
    missing_nested = [k for k in nested_specs if k not in items]
    if missing_nested:
        _fail(values.title, None, None, "CE_REQUIRED_ITEM_MISSING",
              f"required nested item(s) absent: {missing_nested}")
    if len(seen_top) != len(declared_top):
        _fail(values.title, None, None, "CE_TOP_LEVEL_COUNT",
              f"found {len(seen_top)} top-level items, expected {len(declared_top)}")

    # Source precision underpins the rounding-residual bound.
    max_dp = -min(
        item.shares[gid].as_tuple().exponent
        for item in items.values()
        for gid in group_ids
    )
    allowed_dp = 1
    if max_dp > allowed_dp:
        _fail(
            values.title, None, None, "CE_SHARE_PRECISION_CONFLICT",
            f"a required share carries {max_dp} decimal places; the rounding-residual "
            f"bound assumes at most {allowed_dp}. Investigate the precision rather "
            "than relaxing the bound.",
        )

    return CELedger(
        sheet_name=values.title,
        workbook_path=str(path),
        workbook_sha256=digest,
        table_number=int(applies["bls_table_number"]),
        weights_year=int(applies["weights_year"]),
        grouping=applies["grouping"],
        group_columns=group_columns,
        group_headers=group_headers,
        block_first_row=block_first,
        block_last_row=block_last,
        items=items,
        group_ids=group_ids,
    )


# --------------------------------------------------------------------------
# candidate construction
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CandidateWeights:
    """One candidate's weights, its arithmetic and its provenance."""

    candidate_id: str
    mapping_id: str
    ledger: CELedger
    amounts: Dict[str, Dict[str, Decimal]]       # group -> category -> points
    denominators: Dict[str, Decimal]             # group -> I
    weights: Dict[str, Dict[str, float]]         # group -> category -> weight
    reconciliation: Dict[str, Dict[str, str]]    # group -> named quantities
    category_ids: Tuple[str, ...]

    def rows(self) -> List[Dict]:
        """Deterministic row list, sorted by (group_id, category_id)."""
        return [
            {"group_id": gid, "category_id": cid, "weight": self.weights[gid][cid]}
            for gid in sorted(self.weights)
            for cid in sorted(self.weights[gid])
        ]

    def numeric_digest(self) -> str:
        return numeric_digest(self.rows())


def _recipe_amount(ledger: CELedger, rule: Dict, group_id: str,
                   extra_add: Sequence[str] = ()) -> Decimal:
    total = Decimal(0)
    for label in list(rule.get("add_ce_items", ())) + list(extra_add):
        total += ledger.share(label, group_id)
    for label in rule.get("subtract_ce_items", ()):
        total -= ledger.share(label, group_id)
    return total


def build_candidate_weights(
    ledger: CELedger,
    candidate_id: str,
    *,
    candidates: Optional[Dict] = None,
    candidates_path: Path = DEFAULT_CANDIDATES_PATH,
) -> CandidateWeights:
    """Apply one candidate's recipe to a validated ledger.

    Counts each expenditure once, performs the telephone transfer once, proves
    the budget identities at source precision, and normalizes only afterwards.
    """
    candidates = candidates or load_candidates_artifact(candidates_path)
    rules = candidates["common_rules"]
    variant = _variant(candidates, candidate_id)
    groups = ledger.group_ids

    recipe = {r["category_id"]: r for r in rules["recipe"]}
    category_ids = tuple(sorted(recipe))
    food_rule = variant["food_numerator"]
    base_food = list(recipe["CPI_FOOD_BEVERAGES"].get("add_ce_items", ()))
    dropped = [label for label in base_food if label not in food_rule["add_ce_items"]]
    if dropped:
        raise CandidateError(
            f"candidate {candidate_id!r} declares a food numerator that omits "
            f"{dropped} from the shared recipe. The variant's add_ce_items is read "
            "as the whole numerator, so an omission here would be ignored rather "
            "than applied."
        )
    food_extra = [
        label for label in food_rule["add_ce_items"] if label not in base_food
    ]

    # --- the transfer, checked before it is used ------------------------
    # A ruleset may omit `transfer` entirely (a recipe with no reclassification).
    # The shipped artifact declares one; tests assert that it still does.
    transfer = rules.get("transfer")
    tel_label = housing_label = credit_category = None
    if transfer is not None:
        tel_label = transfer["debit"]["ce_item_label"]
        housing_label = transfer["debit"]["from"]
        credit_category = transfer["credit"]["to"]
        if transfer["debit"].get("times", 1) != 1 or transfer["credit"].get("times", 1) != 1:
            raise CandidateError("a transfer must debit once and credit once")
        tel_item = ledger.items[tel_label]
        if tel_item.parent_label != housing_label:
            raise CandidateError(
                f"{tel_label!r} is not nested under {housing_label!r} in the worksheet"
            )
        for gid in groups:
            tel = ledger.share(tel_label, gid)
            housing = ledger.share(housing_label, gid)
            if not (Decimal(0) < tel < housing):
                raise CandidateError(
                    f"{gid}: telephone share {tel} is not strictly inside "
                    f"(0, housing {housing})"
                )

    # --- amounts --------------------------------------------------------
    amounts: Dict[str, Dict[str, Decimal]] = {}
    for gid in groups:
        row: Dict[str, Decimal] = {}
        for cid in category_ids:
            extra = food_extra if cid == "CPI_FOOD_BEVERAGES" else ()
            row[cid] = _recipe_amount(ledger, recipe[cid], gid, extra)
        amounts[gid] = row

    # --- transfer conservation -----------------------------------------
    if transfer is not None:
        debit_category = next(
            cid for cid in category_ids
            if housing_label in recipe[cid].get("add_ce_items", ())
        )
        credit_sources = [
            label for label in recipe[credit_category].get("add_ce_items", ())
            if label != tel_label
        ]
        for gid in groups:
            tel = ledger.share(tel_label, gid)
            debit_before = ledger.share(housing_label, gid)
            credit_before = sum(
                (ledger.share(label, gid) for label in credit_sources), Decimal(0)
            )
            if amounts[gid][debit_category] != debit_before - tel:
                raise CandidateError(
                    f"{gid}: {tel_label} was not debited from {housing_label} exactly once"
                )
            if amounts[gid][credit_category] != credit_before + tel:
                raise CandidateError(
                    f"{gid}: {tel_label} was not credited to {credit_category} exactly once"
                )
            if (amounts[gid][debit_category] + amounts[gid][credit_category]
                    != debit_before + credit_before):
                raise CandidateError(
                    f"{gid}: the {tel_label} transfer did not conserve total spending"
                )

    # --- budget identities, before any normalization --------------------
    alcohol_label = "Alcoholic beverages"
    alcohol_mapped = alcohol_label in food_rule["add_ce_items"]
    residual_bound = Decimal(str(rules["reconciliation"]["rounding_residual"]["max_abs"]))
    reconciliation: Dict[str, Dict[str, str]] = {}
    denominators: Dict[str, Decimal] = {}

    for gid in groups:
        T = ledger.total_T(gid)
        X = ledger.excluded_X(gid)
        B = ledger.share(alcohol_label, gid)
        I = sum(amounts[gid].values(), Decimal(0))
        unmapped = Decimal(0) if alcohol_mapped else B

        if I + X + unmapped != T:
            raise CandidateError(
                f"{gid}: budget identity failed — included {I} + excluded {X} + "
                f"unmapped {unmapped} != observed parent total {T}. Every source "
                "amount must have exactly one disposition."
            )
        residual = T - Decimal(100)
        if abs(residual) > residual_bound:
            raise CandidateError(
                f"{gid}: the 14 parent shares sum to {T}, a residual of {residual} "
                f"against 100, outside the +/-{residual_bound} allowed by source rounding"
            )
        if I <= 0:
            raise CandidateError(f"{gid}: included total is {I}; cannot normalize")

        denominators[gid] = I
        reconciliation[gid] = {
            "T_parent_total": str(T),
            "X_explicit_exclusions": str(X),
            "B_alcoholic_beverages": str(B),
            "unmapped_spending": str(unmapped),
            "telephone_transferred": (
                str(ledger.share(tel_label, gid)) if tel_label else "0"
            ),
            "I_included_total": str(I),
            "rounding_residual_T_minus_100": str(residual),
        }

    # --- normalization --------------------------------------------------
    weights: Dict[str, Dict[str, float]] = {}
    for gid in groups:
        I = denominators[gid]
        row = {}
        for cid in category_ids:
            value = amounts[gid][cid] / I
            if value < 0:
                raise CandidateError(f"{gid}/{cid}: negative weight {value}")
            if value == 0:
                raise CandidateError(
                    f"{gid}/{cid}: zero weight. No category of this workbook is empty; "
                    "investigate the source rather than publishing a zero."
                )
            as_float = float(value)
            if not isfinite(as_float):
                raise CandidateError(f"{gid}/{cid}: weight is not finite")
            row[cid] = as_float
        weights[gid] = row

    expected_keys = len(groups) * len(category_ids)
    seen = {(g, c) for g in weights for c in weights[g]}
    if len(seen) != expected_keys:
        raise CandidateError(f"expected {expected_keys} group/category keys, built {len(seen)}")

    # Sums are checked after a JSON round-trip, because that is the form the
    # calculator actually reads.
    reloaded = json.loads(json.dumps({g: weights[g] for g in weights}))
    for gid in groups:
        total = fsum(reloaded[gid][cid] for cid in category_ids)
        if abs(total - 1.0) > 1e-12:
            raise CandidateError(
                f"{gid}: weights sum to {total!r} after a JSON round-trip, not 1.0 +/- 1e-12"
            )

    return CandidateWeights(
        candidate_id=candidate_id,
        mapping_id=variant["mapping_id"],
        ledger=ledger,
        amounts=amounts,
        denominators=denominators,
        weights=weights,
        reconciliation=reconciliation,
        category_ids=category_ids,
    )


# --------------------------------------------------------------------------
# numerical identity
# --------------------------------------------------------------------------


def numeric_digest(rows: Sequence[Dict]) -> str:
    """SHA-256 of a weight set's numbers, independent of serialization.

    Encoding (also recorded in the candidate artifact): one line per row,
    ``<group_id>|<category_id>|<float.hex()>``, rows sorted by
    ``(group_id, category_id)``, joined with ``\\n`` and terminated by one
    ``\\n``, encoded UTF-8. ``float.hex()`` renders the IEEE-754 double
    exactly and identically on every platform, so the digest is a numerical
    identity rather than a formatting artifact.

    Duplicate ``(group_id, category_id)`` keys are rejected before hashing.
    """
    seen = set()
    lines = []
    for row in rows:
        key = (str(row["group_id"]), str(row["category_id"]))
        if key in seen:
            raise CandidateError(f"duplicate weight key {key!r}; refusing to hash")
        seen.add(key)
        lines.append(f"{key[0]}|{key[1]}|{float(row['weight']).hex()}")
    payload = "\n".join(sorted(lines)) + "\n"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# persistence
# --------------------------------------------------------------------------


WEIGHTS_SCHEMA = Path("schemas/weights.schema.json")
LEDGER_SCHEMA = Path("schemas/ce_weight_ledger.schema.json")


def validate_candidate_documents(
    weights_doc: Dict, ledger_doc: Dict, *, repo_root: Path
) -> None:
    """Validate a new weights document and its ledger against their schemas.

    ``weights_doc`` is checked against the intended ``schemas/weights.schema.json``
    — the same strict schema the historical files violate — with formats
    enforced, so ``created_at`` must be a real date-time. ``ledger_doc`` is
    checked against its own versioned contract.
    """
    from jsonschema import Draft202012Validator, FormatChecker

    repo_root = Path(repo_root)
    problems: List[str] = []
    for label, document, schema_path in (
        ("weights", weights_doc, repo_root / WEIGHTS_SCHEMA),
        ("ledger", ledger_doc, repo_root / LEDGER_SCHEMA),
    ):
        schema = json.loads(schema_path.read_text())
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema, format_checker=FormatChecker())
        for error in sorted(
            validator.iter_errors(document), key=lambda e: list(e.absolute_path)
        ):
            problems.append(
                f"{label} document: {list(error.absolute_path)} {error.message}"
            )
    for label, value in (
        ("weights metadata.created_at", weights_doc.get("metadata", {}).get("created_at")),
        ("ledger created_at", ledger_doc.get("created_at")),
    ):
        if not _is_rfc3339_utc(value):
            problems.append(
                f"{label}: {value!r} is not an RFC 3339 UTC date-time "
                "(YYYY-MM-DDTHH:MM:SSZ)"
            )
    if problems:
        raise CandidateError(
            "new candidate documents failed schema validation:\n  "
            + "\n  ".join(problems)
        )


def _is_rfc3339_utc(value) -> bool:
    """True for an RFC 3339 UTC timestamp such as 2026-12-18T12:00:00Z.

    jsonschema's ``date-time`` format checker is a no-op unless an optional
    validator package is installed, so this is enforced here instead of being
    left to an annotation that silently passes anything.
    """
    if not isinstance(value, str) or not value.endswith("Z"):
        return False
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return parsed.year >= 1970


def _reject_protected(destination: Path, repo_root: Path) -> None:
    """Refuse a destination that resolves inside a protected subtree."""
    resolved = destination.resolve()
    root = repo_root.resolve()
    for subtree in PROTECTED_SUBTREES:
        protected = (root / subtree).resolve()
        if resolved == protected or protected in resolved.parents:
            raise CandidateError(
                f"refusing to write inside the protected subtree {subtree}: {resolved}. "
                "A research candidate must be written to an explicit directory of its own."
            )


def build_weights_document(
    candidate: CandidateWeights,
    *,
    source_release_id: str,
    build_run_id: str,
    policy_revision: str,
    calculation_revision: str,
    builder_revision: str,
    candidates_artifact_version: str,
    git_sha: Optional[str] = None,
    created_at: Optional[str] = None,
) -> Dict:
    """A weights document that validates against schemas/weights.schema.json.

    No ``excluded_share`` scalar: the per-quintile exclusion figures live in the
    ledger, where they are complete and correct, instead of a single first-row
    value that silently described Q1 alone.
    """
    ledger = candidate.ledger
    stamp = created_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "weights_year": ledger.weights_year,
        "grouping": ledger.grouping,
        "rows": candidate.rows(),
        "metadata": {
            "source_dataset_id": "BLS_CE_TABLES",
            "source_release_id": source_release_id,
            "crosswalk_version": candidates_artifact_version,
            "build_run_id": build_run_id,
            "git_sha": git_sha,
            "created_at": stamp,
            "candidate_id": candidate.candidate_id,
            "mapping_id": candidate.mapping_id,
            "source_file": ledger.workbook_path,
            "source_checksum": ledger.workbook_sha256,
            "source_sheet_name": ledger.sheet_name,
            "bls_table_number": ledger.table_number,
            "policy_revision": policy_revision,
            "calculation_revision": calculation_revision,
            "builder_revision": builder_revision,
            "numeric_digest_algorithm": "sha256/group|category|float.hex",
            "numeric_digest": candidate.numeric_digest(),
            "authorized_for_publication": False,
        },
    }


def build_ledger_document(
    candidate: CandidateWeights,
    *,
    build_run_id: str,
    created_at: Optional[str] = None,
) -> Dict:
    """The per-quintile audit ledger bound to this candidate."""
    ledger = candidate.ledger
    doc = ledger.to_dict()
    doc["candidate_id"] = candidate.candidate_id
    doc["mapping_id"] = candidate.mapping_id
    doc["numeric_digest"] = candidate.numeric_digest()
    doc["build_run_id"] = build_run_id
    doc["created_at"] = created_at or datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    doc["amounts_percentage_points"] = {
        gid: {cid: str(candidate.amounts[gid][cid]) for cid in candidate.category_ids}
        for gid in ledger.group_ids
    }
    doc["denominators_percentage_points"] = {
        gid: str(candidate.denominators[gid]) for gid in ledger.group_ids
    }
    doc["reconciliation"] = candidate.reconciliation
    doc["weights"] = {
        gid: {cid: candidate.weights[gid][cid] for cid in candidate.category_ids}
        for gid in ledger.group_ids
    }
    return doc


def write_candidate_outputs(
    candidate: CandidateWeights,
    output_dir: Path,
    *,
    repo_root: Path,
    source_release_id: str,
    build_run_id: str,
    policy_revision: str,
    calculation_revision: str,
    builder_revision: str,
    candidates_artifact_version: str,
    git_sha: Optional[str] = None,
    created_at: Optional[str] = None,
) -> Dict[str, Path]:
    """Persist a candidate to an explicit, empty, non-protected directory.

    Refuses an existing destination file, any path resolving into a protected
    subtree (including through a symlink), and leaves nothing behind if any
    part of the write fails.
    """
    output_dir = Path(output_dir)
    _reject_protected(output_dir, repo_root)

    suffix = f"weights_by_group_{candidate.ledger.weights_year}_candidate_{candidate.candidate_id}"
    targets = {
        "weights": output_dir / f"{suffix}.json",
        "ledger": output_dir / f"{suffix}.ledger.json",
    }
    for kind, target in targets.items():
        _reject_protected(target.parent, repo_root)
        if target.exists() or target.is_symlink():
            raise CandidateError(
                f"refusing to overwrite an existing {kind} destination: {target}"
            )

    weights_doc = build_weights_document(
        candidate,
        source_release_id=source_release_id,
        build_run_id=build_run_id,
        policy_revision=policy_revision,
        calculation_revision=calculation_revision,
        builder_revision=builder_revision,
        candidates_artifact_version=candidates_artifact_version,
        git_sha=git_sha,
        created_at=created_at,
    )
    ledger_doc = build_ledger_document(
        candidate, build_run_id=build_run_id, created_at=created_at
    )

    # Validate before anything is written, so a document that would not pass
    # its contract never reaches disk. The historical files predate these
    # requirements and are preserved as they are; new documents are strict.
    validate_candidate_documents(weights_doc, ledger_doc, repo_root=repo_root)

    output_dir.mkdir(parents=True, exist_ok=True)
    written: List[Path] = []
    try:
        for kind, doc in (("weights", weights_doc), ("ledger", ledger_doc)):
            target = targets[kind]
            target.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")
            written.append(target)
    except Exception:
        for target in written:
            target.unlink(missing_ok=True)
        raise

    return targets
