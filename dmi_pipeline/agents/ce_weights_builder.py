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
import io
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, replace, field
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
#: Trust levels for the workbook a build is parsed from.
#:
#: ``pinned`` is the only level a candidate export may use: the bytes must hash
#: to the workbook the reviewed rules were written against. ``test-only`` lets
#: the offline tests parse generated and deliberately malformed workbooks
#: through the real parser; such a build is stamped as test-only so it can
#: never be mistaken for, or presented as, the reviewed export.
SOURCE_TRUST_PINNED = "pinned"
SOURCE_TRUST_TEST_ONLY = "test-only-unverified"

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


def rules_fingerprint(rules: Dict) -> str:
    """Canonical digest of the shared rules, excluding the pin that names it.

    Bound into every export so a changed recipe, transfer or reconciliation
    rule cannot be presented under a reviewed mapping identifier.
    """
    excluded = {"reviewed_variants", "reviewed_variants_note"}
    body = {k: v for k, v in rules.items() if k not in excluded}
    payload = json.dumps(body, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def reviewed_contract(repo_root: Path) -> Dict:
    """The reviewed candidate definitions, read from the repository itself.

    An export must not be defined by whatever its caller passes in. This reads
    the committed artifact from the trusted checkout, so the expected mapping,
    recipe, group set, category set and source pin all come from reviewed code
    rather than from the object under inspection.
    """
    path = Path(repo_root) / DEFAULT_CANDIDATES_PATH
    if not path.is_file():
        raise CandidateError(
            f"the reviewed candidate definitions are missing from the checkout: "
            f"{path} does not exist. A candidate export cannot be verified "
            "against definitions that are not there."
        )
    return load_candidates_artifact(path)


def reviewed_group_ids(rules: Dict) -> Tuple[str, ...]:
    """The group ids the reviewed contract declares, not those observed."""
    return tuple(sorted(rules["group_columns"]["required_headers"]))


def reviewed_category_ids(rules: Dict) -> Tuple[str, ...]:
    """The category ids the reviewed recipe declares, not those observed."""
    return tuple(sorted(rule["category_id"] for rule in rules["recipe"]))


def _variant(candidates: Dict, candidate_id: str) -> Dict:
    """Resolve one variant and require it to be the reviewed definition.

    Selecting by label alone is not enough: an artifact whose variant labels
    were swapped would answer a request for C with A's recipe, and the export
    would carry C's name over A's numbers. The reviewed pin in
    ``common_rules.reviewed_variants`` is the authority for what each label
    means, and every part of the variant that changes a number is checked
    against it.
    """
    matches = [v for v in candidates["variants"]
               if v.get("candidate_id") == candidate_id]
    if not matches:
        raise CandidateError(
            f"unknown candidate_id {candidate_id!r}; "
            f"known candidates: {candidate_ids(candidates)}"
        )
    if len(matches) > 1:
        raise CandidateError(
            f"candidate_id {candidate_id!r} is declared {len(matches)} times; "
            "an ambiguous candidate definition is refused rather than resolved."
        )
    variant = matches[0]

    rules = candidates["common_rules"]
    reviewed = rules.get("reviewed_variants")
    if not isinstance(reviewed, dict) or not reviewed:
        raise CandidateError(
            "common_rules declares no reviewed_variants, so no candidate label "
            "can be bound to a reviewed recipe. Refusing to build."
        )
    if sorted(reviewed) != sorted(candidate_ids(candidates)):
        raise CandidateError(
            f"the reviewed candidate labels {sorted(reviewed)} do not match the "
            f"variants present {sorted(candidate_ids(candidates))}; a variant "
            "has been added, removed or relabelled."
        )
    pin = reviewed.get(candidate_id)
    if not isinstance(pin, dict):
        raise CandidateError(
            f"candidate {candidate_id!r} has no reviewed definition in "
            "common_rules.reviewed_variants"
        )
    if variant.get("mapping_id") != pin.get("mapping_id"):
        raise CandidateError(
            f"candidate {candidate_id!r} is reviewed as mapping_id="
            f"{pin.get('mapping_id')!r} but this artifact declares "
            f"{variant.get('mapping_id')!r}. A candidate label, its mapping "
            "identifier and its recipe must agree; refusing to build."
        )
    declared_food = list((variant.get("food_numerator") or {}).get("add_ce_items", ()))
    if declared_food != list(pin.get("food_numerator_add_ce_items", ())):
        raise CandidateError(
            f"candidate {candidate_id!r} is reviewed with food numerator "
            f"{list(pin.get('food_numerator_add_ce_items', ()))} but this "
            f"artifact declares {declared_food}. Refusing to build."
        )
    expected_rules_sha = pin.get("rules_sha256")
    found_rules_sha = rules_fingerprint(rules)
    if expected_rules_sha and found_rules_sha != expected_rules_sha:
        raise CandidateError(
            f"candidate {candidate_id!r} is reviewed against shared rules "
            f"sha256 {expected_rules_sha}, found {found_rules_sha}. The recipe, "
            "transfer or reconciliation rules have changed; a changed ruleset "
            "needs its own review and its own identifiers."
        )
    expected_version = pin.get("artifact_version")
    found_version = str(candidates.get("artifact_version"))
    if expected_version and found_version != expected_version:
        raise CandidateError(
            f"candidate {candidate_id!r} is reviewed against artifact_version "
            f"{expected_version!r}, found {found_version!r}"
        )
    return variant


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
    source_trust: str
    table_number: int
    weights_year: int
    grouping: str
    group_columns: Dict[str, int]
    group_headers: Dict[str, str]
    block_first_row: int
    block_last_row: int
    items: Dict[str, LedgerItem]
    group_ids: Tuple[str, ...]

    #: The exact bytes that were hashed and parsed to build this ledger.
    #:
    #: This is the verification evidence an export boundary needs. A frozen
    #: dataclass still holds mutable dictionaries, and a caller can construct a
    #: replacement instance with ``dataclasses.replace``, so neither
    #: ``source_trust`` nor ``workbook_sha256`` is self-proving: both are
    #: claims. Keeping the bytes lets a later step re-hash and re-parse the
    #: same input and check those claims against it. It is never serialized.
    source_bytes: Optional[bytes] = None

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
                "source_trust": self.source_trust,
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
    source_trust: str = SOURCE_TRUST_PINNED,
    expect_source_sha256: Optional[str] = None,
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

    # One byte snapshot, hashed and parsed. Every view below — the digest, the
    # values and the styles — therefore describes the same input; reading the
    # file again per view would let them disagree.
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()

    pinned = applies["workbook_sha256"]
    if source_trust == SOURCE_TRUST_PINNED:
        if digest != pinned:
            raise UnsupportedCETable(
                f"{path} is not the reviewed source workbook.\n"
                f"  expected sha256 {pinned}\n"
                f"  found    sha256 {digest}\n"
                "The candidate export is defined against one independently "
                "verified workbook. Pass source_trust='test-only-unverified' "
                "to parse a generated or modified workbook; such a build is "
                "marked as test-only and is not a candidate export."
            )
    elif source_trust != SOURCE_TRUST_TEST_ONLY:
        raise CandidateError(
            f"unknown source_trust {source_trust!r}; expected "
            f"{SOURCE_TRUST_PINNED!r} or {SOURCE_TRUST_TEST_ONLY!r}"
        )
    # A caller-supplied digest is an additional check, never a substitute for
    # the pin above.
    if expect_source_sha256 is not None and digest != expect_source_sha256:
        raise UnsupportedCETable(
            f"{path} does not match the caller-supplied sha256.\n"
            f"  expected {expect_source_sha256}\n"
            f"  found    {digest}"
        )

    # Styles are needed for the indentation that carries the hierarchy, so the
    # snapshot is parsed twice: once for values, once for formatting.
    values = openpyxl.load_workbook(io.BytesIO(raw), data_only=True).worksheets[0]
    styles = openpyxl.load_workbook(io.BytesIO(raw)).worksheets[0]
    if values.title != styles.title:
        raise CETableError("value and style views disagree on the first sheet")

    title = _norm(values.cell(1, 1).value) or ""
    prefix = applies["table_title_prefix"]
    if not title.startswith(prefix):
        raise UnsupportedCETable(
            f"sheet {values.title!r} cell A1 is {title[:80]!r}; "
            f"expected a table whose title starts with {prefix!r}"
        )
    # The prefix alone does not carry the period, so a table of another year
    # with the same heading would pass it. Check the declared period too.
    period_token = str(applies["weights_year"])
    if not re.search(rf"(?<!\d){re.escape(period_token)}(?!\d)", title):
        raise UnsupportedCETable(
            f"sheet {values.title!r} cell A1 is {title[:120]!r}; it does not "
            f"name the period {period_token} these rules apply to. A table for "
            "another year must not be routed through this calculation."
        )
    expected_title = _norm(applies.get("table_title"))
    if expected_title and title != expected_title:
        raise UnsupportedCETable(
            f"sheet {values.title!r} cell A1 is {title[:120]!r}; the reviewed "
            f"table title is {expected_title[:120]!r}. Any other heading is a "
            "different table and needs separate review."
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
        source_trust=source_trust,
        table_number=int(applies["bls_table_number"]),
        weights_year=int(applies["weights_year"]),
        grouping=applies["grouping"],
        group_columns=group_columns,
        group_headers=group_headers,
        block_first_row=block_first,
        block_last_row=block_last,
        items=items,
        group_ids=group_ids,
        source_bytes=raw,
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
# independent verification at the export boundary
# --------------------------------------------------------------------------


#: Ledger fields that must survive a re-parse of the same bytes unchanged.
_LEDGER_IDENTITY_FIELDS = (
    "sheet_name", "workbook_sha256", "table_number", "weights_year",
    "grouping", "group_columns", "group_headers", "block_first_row",
    "block_last_row", "group_ids",
)

#: LedgerItem fields that must survive a re-parse of the same bytes unchanged.
_ITEM_IDENTITY_FIELDS = (
    "ce_item_label", "indent", "label_row", "mean_row", "share_row",
    "disposition", "parent_label", "shares",
)


def reparse_ledger_from_bytes(
    raw: bytes, *, reviewed: Dict, source_trust: str
) -> CELedger:
    """Parse a ledger from bytes already in hand, through the real parser.

    The bytes reach :func:`extract_ce_ledger` as a file because that is the
    one parser; writing them to a private temporary file keeps a single
    extraction implementation rather than a second one that could drift.
    """
    with tempfile.TemporaryDirectory(prefix=".ce-verify-") as scratch:
        probe = Path(scratch) / "source.xlsx"
        probe.write_bytes(raw)
        return extract_ce_ledger(
            probe,
            reviewed["applies_to"]["grouping"],
            weights_year=int(reviewed["applies_to"]["weights_year"]),
            candidates=reviewed,
            source_trust=source_trust,
        )


def _ledger_disagreements(claimed: CELedger, derived: CELedger) -> List[str]:
    """Where a supplied ledger differs from one re-parsed from its own bytes."""
    problems: List[str] = []
    for field in _LEDGER_IDENTITY_FIELDS:
        mine, theirs = getattr(claimed, field), getattr(derived, field)
        if mine != theirs:
            problems.append(
                f"the ledger claims {field}={mine!r} but the source bytes give "
                f"{theirs!r}"
            )
    missing = sorted(set(derived.items) - set(claimed.items))
    extra = sorted(set(claimed.items) - set(derived.items))
    if missing:
        problems.append(f"the ledger omits source item(s) {missing}")
    if extra:
        problems.append(f"the ledger carries item(s) absent from the source: {extra}")
    for label in sorted(set(claimed.items) & set(derived.items)):
        mine, theirs = claimed.items[label], derived.items[label]
        for field in _ITEM_IDENTITY_FIELDS:
            a, b = getattr(mine, field), getattr(theirs, field)
            if a != b:
                problems.append(
                    f"item {label!r}: the ledger claims {field}={a!r} but the "
                    f"source bytes give {b!r}"
                )
    return problems


def _candidate_disagreements(
    claimed: CandidateWeights, derived: CandidateWeights
) -> List[str]:
    """Where a supplied candidate differs from one rebuilt from the source.

    Every group and category is compared, including the ones no mutation was
    expected to touch: a swap moves two values and leaves every total intact,
    so only a per-key comparison against independently derived amounts can see
    it.
    """
    problems: List[str] = []
    if claimed.candidate_id != derived.candidate_id:
        problems.append(
            f"candidate_id {claimed.candidate_id!r} does not match the "
            f"calculation that was requested ({derived.candidate_id!r})"
        )
    if claimed.mapping_id != derived.mapping_id:
        problems.append(
            f"mapping_id {claimed.mapping_id!r} is not the reviewed mapping for "
            f"candidate {derived.candidate_id!r} ({derived.mapping_id!r})"
        )
    if tuple(claimed.category_ids) != tuple(derived.category_ids):
        problems.append(
            f"category_ids {tuple(claimed.category_ids)!r} are not the reviewed "
            f"categories {tuple(derived.category_ids)!r}"
        )
    for gid in derived.denominators:
        mine = claimed.denominators.get(gid)
        if mine != derived.denominators[gid]:
            problems.append(
                f"{gid}: denominator {mine} is not the included total derived "
                f"from the source cells ({derived.denominators[gid]})"
            )
    for gid in sorted(derived.amounts):
        for cid in sorted(derived.amounts[gid]):
            mine = claimed.amounts.get(gid, {}).get(cid)
            if mine != derived.amounts[gid][cid]:
                problems.append(
                    f"{gid}/{cid}: amount {mine} is not the amount the reviewed "
                    f"recipe derives from the source cells "
                    f"({derived.amounts[gid][cid]})"
                )
    for gid in sorted(derived.weights):
        for cid in sorted(derived.weights[gid]):
            mine = claimed.weights.get(gid, {}).get(cid)
            if mine != derived.weights[gid][cid]:
                problems.append(
                    f"{gid}/{cid}: weight {mine!r} is not the weight derived from "
                    f"the source cells ({derived.weights[gid][cid]!r})"
                )
    for gid in sorted(derived.reconciliation):
        for key in sorted(derived.reconciliation[gid]):
            mine = claimed.reconciliation.get(gid, {}).get(key)
            if mine != derived.reconciliation[gid][key]:
                expected = derived.reconciliation[gid][key]
                problems.append(
                    f"{gid}: reconciliation {key} is {mine!r}, but the source "
                    f"cells give {expected!r}"
                )
    if claimed.numeric_digest() != derived.numeric_digest():
        problems.append(
            f"numeric_digest {claimed.numeric_digest()} is not the digest of the "
            f"weights derived from the source cells ({derived.numeric_digest()})"
        )
    return problems


def verify_candidate_against_source(
    candidate: CandidateWeights,
    *,
    repo_root: Path,
    rules_sha256: str,
    candidates_artifact_version: str,
) -> CandidateWeights:
    """Re-derive a candidate from its own source bytes and reviewed definitions.

    This is *source verification*, which is distinct from the document checks in
    :func:`validate_candidate_documents`. Those prove a pair is internally
    coherent: they read the ledger's own cells and so cannot tell that those
    cells were altered, that a different recipe was applied, or that the trust
    label is false. Verification answers a different question — does this
    candidate follow from the reviewed source and the reviewed recipe? — and
    needs evidence the documents do not contain.

    A real export must complete both. Returns the independently derived
    candidate, which is the expected value every later comparison uses.
    """
    reviewed = reviewed_contract(repo_root)
    rules = reviewed["common_rules"]
    applies = reviewed["applies_to"]
    problems: List[str] = []

    # --- the recipe the build claims to have followed ---------------------
    expected_fingerprint = rules_fingerprint(rules)
    if rules_sha256 != expected_fingerprint:
        problems.append(
            f"rules_sha256 {rules_sha256!r} is not the fingerprint of the "
            f"reviewed shared rules ({expected_fingerprint!r}). The fingerprint "
            "is recomputed here from reviewed code; it is not a field a caller "
            "can assert."
        )
    if str(candidates_artifact_version) != str(reviewed["artifact_version"]):
        problems.append(
            f"candidates_artifact_version {candidates_artifact_version!r} is not "
            f"the reviewed artifact version ({reviewed['artifact_version']!r})"
        )
    if problems:
        raise CandidateError(
            "the candidate export could not be verified against the reviewed "
            "definitions:\n  " + "\n  ".join(problems)
        )

    # Resolving the label against the reviewed artifact is what binds the
    # requested calculation; _variant also cross-checks the pinned variant.
    _variant(reviewed, candidate.candidate_id)

    # --- the source the build claims to have read -------------------------
    ledger = candidate.ledger
    raw = ledger.source_bytes
    if raw is None:
        raise CandidateError(
            "this candidate carries no source bytes, so nothing it claims about "
            "its source can be checked. Build it through extract_ce_ledger, "
            "which keeps the bytes it hashed and parsed. Absent evidence is "
            "never treated as a pass."
        )
    digest = hashlib.sha256(raw).hexdigest()
    pinned = applies["workbook_sha256"]
    if digest != ledger.workbook_sha256:
        raise CandidateError(
            f"the ledger claims workbook_sha256={ledger.workbook_sha256} but its "
            f"own source bytes hash to {digest}"
        )
    if ledger.source_trust == SOURCE_TRUST_PINNED and digest != pinned:
        raise CandidateError(
            f"this export claims source_trust={SOURCE_TRUST_PINNED!r}, but its "
            f"source bytes are not the reviewed workbook.\n"
            f"  expected sha256 {pinned}\n"
            f"  found    sha256 {digest}\n"
            "The trust label is a claim about the bytes and is checked against "
            "them here, so repeating it in both documents does not establish it."
        )
    if ledger.source_trust == SOURCE_TRUST_TEST_ONLY and digest == pinned:
        raise CandidateError(
            "this export was built from the reviewed workbook but is labelled "
            f"source_trust={SOURCE_TRUST_TEST_ONLY!r}. A real export must not be "
            "silently downgraded to a test-only artifact; rebuild it with the "
            "pinned trust level."
        )
    if ledger.source_trust not in (SOURCE_TRUST_PINNED, SOURCE_TRUST_TEST_ONLY):
        raise CandidateError(f"unknown source_trust {ledger.source_trust!r}")

    # --- re-parse those bytes and re-derive the whole calculation ---------
    derived_ledger = reparse_ledger_from_bytes(
        raw, reviewed=reviewed, source_trust=ledger.source_trust
    )
    # A file's name is not recoverable from its bytes, so workbook_path is
    # carried from the claim as provenance rather than derived. It is recorded,
    # never relied on: every check above and below uses the bytes.
    derived_ledger = replace(derived_ledger, workbook_path=ledger.workbook_path)
    problems.extend(_ledger_disagreements(ledger, derived_ledger))

    expected_groups = reviewed_group_ids(rules)
    expected_categories = reviewed_category_ids(rules)
    if tuple(derived_ledger.group_ids) != expected_groups:
        problems.append(
            f"the source gives group ids {tuple(derived_ledger.group_ids)!r}, not "
            f"the reviewed {expected_groups!r}"
        )
    if problems:
        raise CandidateError(
            "the candidate export does not follow from its own source bytes:\n  "
            + "\n  ".join(problems)
        )

    derived = build_candidate_weights(
        derived_ledger, candidate.candidate_id, candidates=reviewed
    )
    if tuple(derived.category_ids) != expected_categories:
        problems.append(
            f"the reviewed recipe gives category ids "
            f"{tuple(derived.category_ids)!r}, not {expected_categories!r}"
        )
    problems.extend(_candidate_disagreements(candidate, derived))

    # --- the cross-candidate identity I_A - I_C = B -----------------------
    # Both candidates share one source, so the alcohol-inclusive included total
    # must exceed the corrected one by exactly the alcohol share, at source
    # precision. This cannot be checked from one candidate alone.
    others = [cid for cid in candidate_ids(reviewed) if cid != candidate.candidate_id]
    if len(others) == 1:
        counterpart = build_candidate_weights(
            derived_ledger, others[0], candidates=reviewed
        )
        pair = {candidate.candidate_id: derived, others[0]: counterpart}
        if {"C", "A"} <= set(pair):
            for gid in expected_groups:
                I_c = pair["C"].denominators[gid]
                I_a = pair["A"].denominators[gid]
                B = derived_ledger.share("Alcoholic beverages", gid)
                if I_a - I_c != B:
                    problems.append(
                        f"{gid}: I_A - I_C = {I_a - I_c} but the alcohol share is "
                        f"{B}; the two recipes do not differ by exactly B"
                    )

    if problems:
        raise CandidateError(
            "the candidate export does not follow from its own source bytes:\n  "
            + "\n  ".join(problems)
        )
    return derived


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
    # Cross-document checks assume both documents are shaped correctly; running
    # them on a document that failed its schema would raise on a missing field
    # instead of reporting the schema problem that explains it.
    if not problems:
        rules = reviewed_contract(repo_root)["common_rules"]
        problems.extend(_cross_document_problems(
            weights_doc, ledger_doc,
            reviewed_groups=reviewed_group_ids(rules),
            reviewed_categories=reviewed_category_ids(rules),
        ))
    if problems:
        raise CandidateError(
            "new candidate documents failed validation:\n  "
            + "\n  ".join(problems)
        )


def _cross_document_problems(
    weights_doc: Dict,
    ledger_doc: Dict,
    *,
    reviewed_groups: Sequence[str],
    reviewed_categories: Sequence[str],
) -> List[str]:
    """Check the pair against each other and recompute the arithmetic.

    Schema validation proves each document is shaped correctly; it cannot see
    that one belongs to a different candidate than the other, that a weight was
    edited, or that a reconciliation total no longer follows from the source
    cells. Everything here is recomputed from the documents themselves, so it
    holds for a pair read back from disk as well as for one just built. A
    correct per-group sum is never accepted as evidence: a swap between two
    categories leaves every sum intact.
    """
    problems: List[str] = []
    wmeta = weights_doc.get("metadata")
    wmeta = wmeta if isinstance(wmeta, dict) else {}

    # --- the two documents must be the same build of the same candidate ----
    for label, weights_value, ledger_value in (
        ("candidate_id", wmeta.get("candidate_id"), ledger_doc.get("candidate_id")),
        ("mapping_id", wmeta.get("mapping_id"), ledger_doc.get("mapping_id")),
        ("numeric_digest", wmeta.get("numeric_digest"), ledger_doc.get("numeric_digest")),
        ("build_run_id", wmeta.get("build_run_id"), ledger_doc.get("build_run_id")),
        ("rules_sha256", wmeta.get("rules_sha256"), ledger_doc.get("rules_sha256")),
    ):
        if weights_value != ledger_value:
            problems.append(
                f"the weights document and its ledger disagree on {label}: "
                f"{weights_value!r} vs {ledger_value!r}. These are two documents "
                "from different builds and must not be persisted as a pair."
            )
    source = ledger_doc.get("source")
    source = source if isinstance(source, dict) else {}
    for label, weights_value, ledger_value in (
        ("weights_year", weights_doc.get("weights_year"), source.get("weights_year")),
        ("grouping", weights_doc.get("grouping"), source.get("grouping")),
        ("source_checksum", wmeta.get("source_checksum"), source.get("workbook_sha256")),
        ("source_file", wmeta.get("source_file"), source.get("workbook_path")),
        ("source_trust", wmeta.get("source_trust"), source.get("source_trust")),
        ("source_sheet_name", wmeta.get("source_sheet_name"), source.get("sheet_name")),
        ("bls_table_number", wmeta.get("bls_table_number"), source.get("bls_table_number")),
    ):
        if weights_value != ledger_value:
            problems.append(
                f"the weights document and its ledger disagree on {label}: "
                f"{weights_value!r} vs {ledger_value!r}"
            )
    if wmeta.get("authorized_for_publication") is not False:
        problems.append(
            "a candidate weights document must declare "
            f"authorized_for_publication false, found "
            f"{wmeta.get('authorized_for_publication')!r}"
        )
    if problems:
        # Beyond this point the two documents are assumed to describe one build.
        return problems

    # --- the declared numerical identity must follow from the rows ---------
    rows = weights_doc.get("rows") or []
    try:
        recomputed = numeric_digest(rows)
    except (CandidateError, ValueError, TypeError, KeyError) as exc:
        return [f"the weights rows cannot be hashed: {exc}"]
    if recomputed != wmeta.get("numeric_digest"):
        problems.append(
            f"the declared numeric_digest {wmeta.get('numeric_digest')!r} is not "
            f"the digest of these rows ({recomputed}). A weight has been changed "
            "or the digest was copied from another build."
        )

    # --- the key set must be complete and exact ----------------------------
    # The expected keys come from the reviewed contract, not from the pair
    # under inspection. Inferring them from the documents would make a pair
    # that consistently dropped or renamed a group self-consistent, and so
    # acceptable.
    ledger_weights = ledger_doc.get("weights") or {}
    group_ids = list(reviewed_groups)
    category_ids = list(reviewed_categories)
    expected_keys = {(g, c) for g in group_ids for c in category_ids}
    for label, observed in (("ledger weights", sorted(ledger_weights)),
                            ("ledger amounts_percentage_points",
                             sorted(ledger_doc.get("amounts_percentage_points") or {})),
                            ("ledger denominators_percentage_points",
                             sorted(ledger_doc.get("denominators_percentage_points") or {})),
                            ("ledger reconciliation",
                             sorted(ledger_doc.get("reconciliation") or {}))):
        if observed != group_ids:
            problems.append(
                f"{label} covers groups {observed}, not the reviewed "
                f"{group_ids}"
            )
    row_keys = [(str(r.get("group_id")), str(r.get("category_id"))) for r in rows]
    if len(row_keys) != len(set(row_keys)):
        problems.append("the weights rows contain duplicate group/category keys")
    missing = sorted(expected_keys - set(row_keys))
    extra = sorted(set(row_keys) - expected_keys)
    if missing or extra:
        problems.append(
            f"the weights rows are not exactly the "
            f"{len(group_ids)}x{len(category_ids)} expected keys: "
            f"missing {missing}, unexpected {extra}"
        )
    for name, mapping in (("amounts_percentage_points",
                           ledger_doc.get("amounts_percentage_points") or {}),
                          ("weights", ledger_weights)):
        for gid in group_ids:
            observed = sorted((mapping.get(gid) or {}))
            if observed != category_ids:
                problems.append(
                    f"ledger {name}[{gid}] covers {observed}, not the expected "
                    f"{category_ids}"
                )

    # --- every source cell must have a disposition -------------------------
    items = ledger_doc.get("items") or []
    for item in items:
        if not item.get("disposition"):
            problems.append(
                f"ledger item {item.get('ce_item_label')!r} has no disposition; "
                "every source cell must state how it was used"
            )
    labels = [item.get("ce_item_label") for item in items]
    if len(labels) != len(set(labels)):
        problems.append("the ledger lists the same source item more than once")

    if problems:
        return problems

    # --- recompute the arithmetic, per group, from the ledger's own cells --
    shares = {item["ce_item_label"]: item.get("shares", {}) for item in items}
    weight_tolerance = Decimal("1e-12")
    for gid in group_ids:
        try:
            amounts = {cid: Decimal(str(v)) for cid, v
                       in ledger_doc["amounts_percentage_points"][gid].items()}
            parts = {k: Decimal(str(v)) for k, v
                     in ledger_doc["reconciliation"][gid].items()}
            denominator = Decimal(
                str(ledger_doc["denominators_percentage_points"][gid]))
        except (KeyError, TypeError, ArithmeticError, ValueError) as exc:
            problems.append(f"{gid}: the ledger's arithmetic is unreadable ({exc})")
            continue

        total_mapped = sum(amounts.values())
        if total_mapped != parts["I_included_total"]:
            problems.append(
                f"{gid}: the mapped amounts sum to {total_mapped}, but the ledger "
                f"reports I_included_total={parts['I_included_total']}"
            )
        if denominator != parts["I_included_total"]:
            problems.append(
                f"{gid}: the normalization denominator is {denominator}, but "
                f"I_included_total is {parts['I_included_total']}"
            )
        budget = (parts["I_included_total"] + parts["X_explicit_exclusions"]
                  + parts["unmapped_spending"])
        if budget != parts["T_parent_total"]:
            problems.append(
                f"{gid}: included {parts['I_included_total']} + excluded "
                f"{parts['X_explicit_exclusions']} + unmapped "
                f"{parts['unmapped_spending']} = {budget}, which is not the "
                f"reported parent total T={parts['T_parent_total']}"
            )
        residual = parts["T_parent_total"] - Decimal("100")
        if residual != parts["rounding_residual_T_minus_100"]:
            problems.append(
                f"{gid}: T-100 is {residual}, but the ledger reports a residual "
                f"of {parts['rounding_residual_T_minus_100']}"
            )

        # Each source parent must be accounted for exactly once.
        observed_T = sum(
            Decimal(str(item["shares"][gid])) for item in items
            if item.get("disposition") in CELedger.TOP_LEVEL_DISPOSITIONS
            and gid in (item.get("shares") or {})
        )
        if observed_T != parts["T_parent_total"]:
            problems.append(
                f"{gid}: the ledger's own top-level source cells sum to "
                f"{observed_T}, not the reported T={parts['T_parent_total']}"
            )

        # The transfer: the reported amount must be the telephone cell itself,
        # bounded by its parent, not merely a number that keeps a sum intact.
        transferred = parts.get("telephone_transferred")
        nested = [item for item in items
                  if item.get("disposition") == "nested_required"]
        for item in nested:
            cell = Decimal(str(item["shares"][gid]))
            if transferred is not None and cell != transferred:
                problems.append(
                    f"{gid}: the ledger reports telephone_transferred="
                    f"{transferred}, but the source cell for "
                    f"{item['ce_item_label']!r} is {cell}"
                )
            parent = item.get("parent_label")
            if parent in shares and gid in shares[parent]:
                parent_share = Decimal(str(shares[parent][gid]))
                if not (Decimal(0) < cell < parent_share):
                    problems.append(
                        f"{gid}: {item['ce_item_label']!r} is {cell}, which is not "
                        f"inside its parent {parent!r} at {parent_share}"
                    )

        # Normalization, per key, not merely per group total.
        if denominator <= 0:
            problems.append(f"{gid}: the denominator {denominator} is not positive")
            continue
        total_weight = Decimal(0)
        for cid in category_ids:
            declared = Decimal(str(ledger_weights[gid][cid]))
            expected = amounts[cid] / denominator
            if abs(declared - expected) > weight_tolerance:
                problems.append(
                    f"{gid}/{cid}: the weight {declared} is not {amounts[cid]}/"
                    f"{denominator} = {expected}"
                )
            total_weight += declared
        if abs(total_weight - Decimal(1)) > weight_tolerance:
            problems.append(f"{gid}: the ledger weights sum to {total_weight}, not 1")

    # The weights document's rows must be the ledger's weights, key by key.
    row_weight = {(str(r.get("group_id")), str(r.get("category_id"))): r.get("weight")
                  for r in rows}
    for gid in group_ids:
        for cid in category_ids:
            if row_weight.get((gid, cid)) != ledger_weights[gid][cid]:
                problems.append(
                    f"{gid}/{cid}: the weights document says "
                    f"{row_weight.get((gid, cid))!r} and the ledger says "
                    f"{ledger_weights[gid][cid]!r}"
                )
    return problems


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
    rules_sha256: str,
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
            "rules_sha256": rules_sha256,
            "source_trust": ledger.source_trust,
            "authorized_for_publication": False,
        },
    }


def build_ledger_document(
    candidate: CandidateWeights,
    *,
    build_run_id: str,
    rules_sha256: str,
    created_at: Optional[str] = None,
) -> Dict:
    """The per-quintile audit ledger bound to this candidate."""
    ledger = candidate.ledger
    doc = ledger.to_dict()
    doc["candidate_id"] = candidate.candidate_id
    doc["mapping_id"] = candidate.mapping_id
    doc["numeric_digest"] = candidate.numeric_digest()
    doc["rules_sha256"] = rules_sha256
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


def _assert_serialized_matches(
    serialized: Dict[str, Dict], verified: CandidateWeights, *, rules_sha256: str
) -> None:
    """Compare what is about to be published with the verified calculation.

    The rows, amounts, denominators, reconciliation and identity on disk must
    equal the ones derived from the source bytes. This runs on the parsed
    bytes, after serialization, so a value altered between validation and the
    final rename is still caught.
    """
    problems: List[str] = []
    weights_doc, ledger_doc = serialized["weights"], serialized["ledger"]
    metadata = weights_doc.get("metadata", {})

    expected_rows = {
        (row["group_id"], row["category_id"]): row["weight"]
        for row in verified.rows()
    }
    serialized_rows = {
        (row["group_id"], row["category_id"]): row["weight"]
        for row in weights_doc.get("rows", [])
    }
    if set(serialized_rows) != set(expected_rows):
        problems.append(
            "the serialized rows are not the reviewed group/category set: "
            f"missing {sorted(set(expected_rows) - set(serialized_rows))}, "
            f"unexpected {sorted(set(serialized_rows) - set(expected_rows))}"
        )
    for key in sorted(set(serialized_rows) & set(expected_rows)):
        if serialized_rows[key] != expected_rows[key]:
            problems.append(
                f"{key[0]}/{key[1]}: the serialized weight {serialized_rows[key]!r} "
                f"is not the verified weight {expected_rows[key]!r}"
            )
    for field, expected in (
        ("candidate_id", verified.candidate_id),
        ("mapping_id", verified.mapping_id),
        ("numeric_digest", verified.numeric_digest()),
        ("rules_sha256", rules_sha256),
        ("source_checksum", verified.ledger.workbook_sha256),
        ("source_trust", verified.ledger.source_trust),
    ):
        if metadata.get(field) != expected:
            problems.append(
                f"the serialized weights document says {field}="
                f"{metadata.get(field)!r}, verified {expected!r}"
            )
    if ledger_doc.get("numeric_digest") != verified.numeric_digest():
        problems.append(
            f"the serialized ledger says numeric_digest="
            f"{ledger_doc.get('numeric_digest')!r}, verified "
            f"{verified.numeric_digest()!r}"
        )
    for gid in sorted(verified.amounts):
        for cid in sorted(verified.amounts[gid]):
            got = ledger_doc.get("amounts_percentage_points", {}).get(gid, {}).get(cid)
            want = str(verified.amounts[gid][cid])
            if got != want:
                problems.append(
                    f"{gid}/{cid}: the serialized amount {got!r} is not the "
                    f"verified amount {want!r}"
                )
    for gid in sorted(verified.denominators):
        got = ledger_doc.get("denominators_percentage_points", {}).get(gid)
        want = str(verified.denominators[gid])
        if got != want:
            problems.append(
                f"{gid}: the serialized denominator {got!r} is not the verified "
                f"denominator {want!r}"
            )
    for gid in sorted(verified.reconciliation):
        for key in sorted(verified.reconciliation[gid]):
            got = ledger_doc.get("reconciliation", {}).get(gid, {}).get(key)
            want = verified.reconciliation[gid][key]
            if got != want:
                problems.append(
                    f"{gid}: the serialized {key} is {got!r}, verified {want!r}"
                )
    for item in ledger_doc.get("items", []):
        label = item.get("ce_item_label")
        source = verified.ledger.items.get(label)
        if source is None:
            problems.append(f"the serialized ledger carries unknown item {label!r}")
            continue
        for gid, value in sorted(item.get("shares", {}).items()):
            want = str(source.shares.get(gid))
            if value != want:
                problems.append(
                    f"item {label!r} {gid}: the serialized source cell {value!r} "
                    f"is not the verified cell {want!r}"
                )
    if problems:
        raise CandidateError(
            "the serialized pair does not match the verified calculation:\n  "
            + "\n  ".join(problems)
        )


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
    rules_sha256: str,
    git_sha: Optional[str] = None,
    created_at: Optional[str] = None,
) -> Dict[str, Path]:
    """Persist a candidate as a complete pair, to a destination that is new.

    The destination directory must not already exist: a candidate export is a
    fresh, distinct artifact, and writing into a directory that holds anything
    else risks both clobbering files this operation does not own and leaving a
    reader unable to tell which files belong to which build.

    Both documents are written into a private staging directory on the same
    filesystem, re-read from those bytes, and validated as a serialized pair.
    Only then is the staging directory moved into place, in one rename. A
    failure at any point — including a short write — leaves no destination and
    touches nothing outside the staging directory.
    """
    output_dir = Path(output_dir)
    _reject_protected(output_dir, repo_root)
    _reject_protected(output_dir.parent, repo_root)

    # Independent verification first: re-derive this candidate from its own
    # source bytes and the reviewed definitions in the checkout. Everything
    # below compares against `verified`, never against the supplied object's
    # own derived values, so a coherent pair that misrepresents the source or
    # the requested recipe is refused before any file is created.
    verified = verify_candidate_against_source(
        candidate,
        repo_root=repo_root,
        rules_sha256=rules_sha256,
        candidates_artifact_version=candidates_artifact_version,
    )

    if output_dir.is_symlink() or output_dir.exists():
        what = (
            "a symlink" if output_dir.is_symlink()
            else "a directory" if output_dir.is_dir() else "a file"
        )
        raise CandidateError(
            f"refusing to write into an existing destination: {output_dir} is "
            f"already {what}. Each candidate export needs its own new "
            "directory, so that nothing it does not own can be overwritten and "
            "every file present belongs to this build."
        )

    suffix = (
        f"weights_by_group_{verified.ledger.weights_year}"
        f"_candidate_{verified.candidate_id}"
    )
    names = {"weights": f"{suffix}.json", "ledger": f"{suffix}.ledger.json"}

    weights_doc = build_weights_document(
        verified,
        source_release_id=source_release_id,
        build_run_id=build_run_id,
        policy_revision=policy_revision,
        calculation_revision=calculation_revision,
        builder_revision=builder_revision,
        candidates_artifact_version=candidates_artifact_version,
        rules_sha256=rules_sha256,
        git_sha=git_sha,
        created_at=created_at,
    )
    ledger_doc = build_ledger_document(
        verified, build_run_id=build_run_id, rules_sha256=rules_sha256,
        created_at=created_at,
    )

    # Validate before anything is written, so a document that would not pass its
    # contract never reaches disk at all. The historical files predate these
    # requirements and are preserved as they are; new documents are strict.
    validate_candidate_documents(weights_doc, ledger_doc, repo_root=repo_root)

    output_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(
        prefix=f".{output_dir.name}.staging-", dir=str(output_dir.parent)
    ))
    try:
        for kind, doc in (("weights", weights_doc), ("ledger", ledger_doc)):
            target = staging / names[kind]
            payload = json.dumps(doc, indent=2, sort_keys=True) + "\n"
            with open(target, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            written = target.read_text(encoding="utf-8")
            if written != payload:
                raise CandidateError(
                    f"the {kind} document was not written completely: "
                    f"{len(written)} of {len(payload)} characters reached "
                    f"{target.name}"
                )

        # Validate what was actually serialized, not only what was in memory.
        # A truncated or re-encoded file that still parses would pass the
        # in-memory check above and fail here.
        serialized = {
            kind: json.loads((staging / names[kind]).read_text(encoding="utf-8"))
            for kind in names
        }
        validate_candidate_documents(
            serialized["weights"], serialized["ledger"], repo_root=repo_root
        )
        # ...and against the independently derived candidate, which is the one
        # comparison that can see schema-valid corruption of the serialized
        # numbers themselves.
        _assert_serialized_matches(serialized, verified, rules_sha256=rules_sha256)
        for kind in names:
            if serialized[kind] != {"weights": weights_doc, "ledger": ledger_doc}[kind]:
                raise CandidateError(
                    f"the serialized {kind} document does not round-trip to the "
                    "document that was validated"
                )

        if output_dir.is_symlink() or output_dir.exists():
            raise CandidateError(
                f"refusing to finalize: {output_dir} appeared while this export "
                "was being staged"
            )
        os.replace(staging, output_dir)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    return {kind: output_dir / names[kind] for kind in names}
