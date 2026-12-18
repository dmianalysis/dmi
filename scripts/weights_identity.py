"""Approved-weight-identity guard for the operational release boundary.

Why this exists
---------------
Weights reach a release through two files. The monthly workflow reads
``weights_year`` from the alias ``data/curated/weights_by_group_latest.json``
and passes it to ``scripts.compute_dmi_release``, which opens
``data/curated/weights_by_group_<weights_year>.json``. The existing vintage
gate only reacts when ``weights_year`` *changes*. Replacing the numbers inside
an already-published vintage — the exact shape of a weight correction — changes
no year, keeps every group summing to one, and passes every current check.

This module closes that gap. It computes the numerical identity of both files
and requires it to appear in ``registry/policies/approved_weight_identities_v0_1.json``,
a committed pin. The expected identity is never derived from the documents
being checked, so swapping the alias, the year file, or both together is
detected even when each document is internally valid.

The policy is read relative to the *code*, not the working directory, because
the pin ships with the code that enforces it. Tests may point ``policy_path``
elsewhere; operational callers must not.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Optional, Tuple

from dmi_pipeline.agents.ce_weights_builder import numeric_digest

__all__ = [
    "WeightsIdentityError",
    "APPROVED_IDENTITIES_PATH",
    "weights_identity",
    "assert_approved_weights",
]

#: Anchored to the installed code, not to the current working directory.
APPROVED_IDENTITIES_PATH = (
    Path(__file__).resolve().parents[1]
    / "registry"
    / "policies"
    / "approved_weight_identities_v0_1.json"
)

ALIAS_NAME = "weights_by_group_latest.json"


class WeightsIdentityError(RuntimeError):
    """The weights offered to a release are not an approved weight set."""


def _load(path: Path) -> Dict:
    try:
        document = json.loads(path.read_text())
    except FileNotFoundError as exc:
        raise WeightsIdentityError(f"missing weights document: {path}") from exc
    except json.JSONDecodeError as exc:
        raise WeightsIdentityError(f"{path}: not valid JSON ({exc})") from exc
    if not isinstance(document, dict):
        raise WeightsIdentityError(f"{path}: top level is not an object")
    return document


def weights_identity(document: Dict, origin: str) -> Dict:
    """Summarize one weights document's numerical identity."""
    rows = document.get("rows")
    if not isinstance(rows, list) or not rows:
        raise WeightsIdentityError(f"{origin}: 'rows' is missing or empty")
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise WeightsIdentityError(f"{origin}: rows[{index}] is not an object")
        for field_name in ("group_id", "category_id", "weight"):
            if field_name not in row:
                raise WeightsIdentityError(
                    f"{origin}: rows[{index}] has no {field_name!r}"
                )
        if isinstance(row["weight"], bool) or not isinstance(
            row["weight"], (int, float)
        ):
            raise WeightsIdentityError(
                f"{origin}: rows[{index}].weight is not a number"
            )
    try:
        digest = numeric_digest(rows)
    except ValueError as exc:  # duplicate keys
        raise WeightsIdentityError(f"{origin}: {exc}") from exc
    return {
        "origin": origin,
        "weights_year": document.get("weights_year"),
        "grouping": document.get("grouping"),
        "row_count": len(rows),
        "group_ids": sorted({str(r["group_id"]) for r in rows}),
        "category_ids": sorted({str(r["category_id"]) for r in rows}),
        "numeric_digest": digest,
    }


def _approved_entries(policy_path: Path) -> Tuple[Dict, list]:
    policy = _load(policy_path)
    approved = policy.get("approved")
    if not isinstance(approved, list) or not approved:
        raise WeightsIdentityError(
            f"{policy_path}: no approved weight identities are pinned"
        )
    return policy, approved


def assert_approved_weights(
    weights_year: int,
    *,
    curated_dir: Path,
    policy_path: Optional[Path] = None,
) -> Dict:
    """Require the alias and the year file to be one approved weight set.

    Returns the matching approval record. Raises :class:`WeightsIdentityError`
    with a specific reason otherwise; the caller must not continue.
    """
    policy_path = Path(policy_path or APPROVED_IDENTITIES_PATH)
    curated_dir = Path(curated_dir)
    _, approved = _approved_entries(policy_path)

    year_file = curated_dir / f"weights_by_group_{weights_year}.json"
    alias_file = curated_dir / ALIAS_NAME

    year_identity = weights_identity(_load(year_file), str(year_file))
    alias_identity = weights_identity(_load(alias_file), str(alias_file))

    # 1. The two files must describe the same weight set. A replacement that
    #    updates only one of them is caught here.
    if year_identity["numeric_digest"] != alias_identity["numeric_digest"]:
        raise WeightsIdentityError(
            "the latest alias and the year file are different weight sets: "
            f"{ALIAS_NAME} numeric_digest={alias_identity['numeric_digest']} "
            f"but weights_by_group_{weights_year}.json numeric_digest="
            f"{year_identity['numeric_digest']}"
        )

    # 2. The vintage the alias advertises must be the vintage being computed.
    if alias_identity["weights_year"] != year_identity["weights_year"]:
        raise WeightsIdentityError(
            f"{ALIAS_NAME} declares weights_year="
            f"{alias_identity['weights_year']!r} but "
            f"weights_by_group_{weights_year}.json declares "
            f"{year_identity['weights_year']!r}"
        )
    if year_identity["weights_year"] != int(weights_year):
        raise WeightsIdentityError(
            f"weights_by_group_{weights_year}.json declares weights_year="
            f"{year_identity['weights_year']!r}, which is not the requested "
            f"weights_year {int(weights_year)}"
        )

    # 3. The weight set itself must be pinned as approved. A same-year
    #    replacement changes this digest even though both files changed
    #    together and every group still sums to one.
    digest = year_identity["numeric_digest"]
    record = next((e for e in approved if e.get("numeric_digest") == digest), None)
    if record is None:
        raise WeightsIdentityError(
            "these weights are not an approved weight set.\n"
            f"  numeric_digest : {digest}\n"
            f"  weights_year   : {year_identity['weights_year']}\n"
            f"  grouping       : {year_identity['grouping']}\n"
            f"  alias          : {alias_file}\n"
            f"  year file      : {year_file}\n"
            f"  approved pins  : {policy_path}\n"
            "A new source workbook, mapping, policy revision or numerical "
            "identity needs separate human review and its own entry in that "
            "policy file before any release output may be written."
        )

    # 4. Shape must match the approval exactly, so an approved digest cannot
    #    be carried by a document describing different groups or categories.
    for field_name in ("grouping", "row_count"):
        expected = record.get(field_name)
        if expected is not None and year_identity[field_name] != expected:
            raise WeightsIdentityError(
                f"approval {record.get('approval_id')!r} expects {field_name}="
                f"{expected!r}, found {year_identity[field_name]!r}"
            )
    for field_name in ("group_ids", "category_ids"):
        expected = record.get(field_name)
        if expected is not None and year_identity[field_name] != sorted(expected):
            raise WeightsIdentityError(
                f"approval {record.get('approval_id')!r} expects {field_name}="
                f"{sorted(expected)!r}, found {year_identity[field_name]!r}"
            )

    return record
