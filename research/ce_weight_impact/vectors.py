"""The three weight vectors, loaded from committed inputs and digest-checked.

Every vector is identified by its numerical digest under the repository's own
convention (``dmi_pipeline.agents.ce_weights_builder.numeric_digest``), not by
the file it came from. A vector whose digest does not match the reviewed
expectation is refused: a weight set that cannot prove which numbers it is
carries no research value.

Nothing here reads the CE workbook. ``P`` comes from the published weight
file; ``C`` and ``A`` come from the frozen fixture
``tests/fixtures/ce_2023_required_cells.json``, which was derived
independently of the production builder and is committed, so the comparison
runs offline, in CI, with no workbook, no network and no Desktop evidence.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Mapping, Sequence, Tuple

from dmi_pipeline.agents.ce_weights_builder import numeric_digest

#: The eight weighted CPI-U categories, in the order the published artifacts
#: use. ``CPI_ALL_ITEMS`` is reference-only and never carries a weight.
CATEGORY_IDS: Tuple[str, ...] = (
    "CPI_APPAREL",
    "CPI_EDU_COMM",
    "CPI_FOOD_BEVERAGES",
    "CPI_HOUSING",
    "CPI_MEDICAL_CARE",
    "CPI_OTHER",
    "CPI_RECREATION",
    "CPI_TRANSPORTATION",
)

#: The five income quintiles, lowest fifth first.
GROUP_IDS: Tuple[str, ...] = ("Q1", "Q2", "Q3", "Q4", "Q5")

#: The vector ids this study compares, in reporting order.
VECTOR_IDS: Tuple[str, ...] = ("P", "C", "A")

#: Reviewed numerical digests. These are the identities the PR #51 brief,
#: PR #50 and the frozen fixture all name; they are the contract between this
#: research code and the reviewed candidate work.
REVIEWED_DIGESTS: Dict[str, str] = {
    "P": "9396c89913bb6a54849bf1e194e3cab699244892ea8532de3784830b25fb8d42",
    "C": "9ab2c305e1a0ffb7e27d493260b7c63d72f2f78c0d7829a0cfff3f042344042e",
    "A": "ebe856f265430461f6bfce379f6d658eabd18e260be1d0a9f68b71c6bbf31105",
}

#: Each vector's role, carried into the outputs so a reader of the machine
#: readable results never has to infer it.
VECTOR_ROLES: Dict[str, str] = {
    "P": (
        "as-published reference; the sole currently recognized operational "
        "identity; immutable in this study"
    ),
    "C": (
        "technical correction under the reviewed written mapping; unapproved "
        "and not published"
    ),
    "A": (
        "selected successor methodology; inactive pending separate "
        "authorization; starts from C and includes alcoholic beverages once"
    ),
}

#: Where each vector is read from, relative to a snapshot root.
VECTOR_SOURCES: Dict[str, str] = {
    "P": "data/curated/weights_by_group_2023.json",
    "C": "tests/fixtures/ce_2023_required_cells.json",
    "A": "tests/fixtures/ce_2023_required_cells.json",
}

#: Weights are normalized within each quintile, so each group must sum to one.
#: The published vector sums to one only to double precision, so the check is
#: a tolerance rather than an equality.
GROUP_SUM_TOLERANCE = 1e-9


class VectorError(Exception):
    """A weight vector could not be loaded, or is not the reviewed one."""


@dataclass(frozen=True)
class WeightVector:
    """One quintile × category weight set, with its proven identity."""

    vector_id: str
    numeric_digest: str
    role: str
    source_path: str
    mapping_id: str | None
    #: ``(group_id, category_id) -> weight``. Complete: 5 × 8 entries.
    weights: Mapping[Tuple[str, str], float]

    def weight(self, group_id: str, category_id: str) -> float:
        return self.weights[(group_id, category_id)]

    def group_sum(self, group_id: str) -> float:
        return sum(self.weights[(group_id, c)] for c in CATEGORY_IDS)

    def rows(self) -> list[dict]:
        """The canonical row form, sorted, for digesting and serialization."""
        return [
            {"group_id": g, "category_id": c, "weight": self.weights[(g, c)]}
            for g in GROUP_IDS
            for c in CATEGORY_IDS
        ]


def _check_identities(rows: Sequence[Mapping]) -> Dict[Tuple[str, str], float]:
    """Validate the actual keys before anything indexes by expectation.

    A projection into a dictionary keyed by the categories this study expects
    would silently drop an unexpected category and silently substitute nothing
    for a missing one. So the identities are checked first, against the raw
    rows, in both directions.
    """
    seen: Dict[Tuple[str, str], float] = {}
    groups: set[str] = set()
    categories: set[str] = set()
    for row in rows:
        try:
            g = str(row["group_id"])
            c = str(row["category_id"])
            w = row["weight"]
        except (KeyError, TypeError) as exc:
            raise VectorError(f"weight row is missing a required field: {row!r}") from exc
        if (g, c) in seen:
            raise VectorError(f"duplicate weight key {(g, c)!r}")
        if not isinstance(w, (int, float)) or isinstance(w, bool):
            raise VectorError(f"weight for {(g, c)!r} is not a number: {w!r}")
        w = float(w)
        if w != w or w in (float("inf"), float("-inf")):
            raise VectorError(f"weight for {(g, c)!r} is not finite: {w!r}")
        seen[(g, c)] = w
        groups.add(g)
        categories.add(c)

    missing_g = sorted(set(GROUP_IDS) - groups)
    extra_g = sorted(groups - set(GROUP_IDS))
    missing_c = sorted(set(CATEGORY_IDS) - categories)
    extra_c = sorted(categories - set(CATEGORY_IDS))
    if missing_g or extra_g or missing_c or extra_c:
        raise VectorError(
            "weight rows do not carry the reviewed identities: "
            f"missing groups {missing_g}, unexpected groups {extra_g}, "
            f"missing categories {missing_c}, unexpected categories {extra_c}"
        )
    expected = {(g, c) for g in GROUP_IDS for c in CATEGORY_IDS}
    if set(seen) != expected:
        raise VectorError(
            "weight rows do not cover every quintile × category pair exactly "
            f"once: {len(seen)} of {len(expected)}"
        )
    return seen


def _finish(
    vector_id: str,
    rows: Sequence[Mapping],
    source_path: str,
    mapping_id: str | None,
) -> WeightVector:
    weights = _check_identities(rows)
    digest = numeric_digest(
        [
            {"group_id": g, "category_id": c, "weight": weights[(g, c)]}
            for g in GROUP_IDS
            for c in CATEGORY_IDS
        ]
    )
    expected = REVIEWED_DIGESTS[vector_id]
    if digest != expected:
        raise VectorError(
            f"vector {vector_id} read from {source_path} does not carry the "
            f"reviewed numbers.\n  expected numeric_digest {expected}\n"
            f"  found    numeric_digest {digest}"
        )
    vector = WeightVector(
        vector_id=vector_id,
        numeric_digest=digest,
        role=VECTOR_ROLES[vector_id],
        source_path=source_path,
        mapping_id=mapping_id,
        weights=weights,
    )
    for group_id in GROUP_IDS:
        total = vector.group_sum(group_id)
        if abs(total - 1.0) > GROUP_SUM_TOLERANCE:
            raise VectorError(
                f"vector {vector_id} group {group_id} sums to {total!r}, "
                f"not 1 within {GROUP_SUM_TOLERANCE}"
            )
    return vector


def load_published_vector(root: Path) -> WeightVector:
    """``P``: the active published 2023 weight set, read as published.

    The published document declares no numerical digest of its own, so the
    digest is recomputed from its rows under the repository convention and
    compared with the reviewed value. A document that declared a digest would
    still be checked this way: a claim in a file is not evidence about the
    numbers beside it.
    """
    rel = VECTOR_SOURCES["P"]
    path = root / rel
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise VectorError(f"cannot read the published weight set at {path}: {exc}") from exc
    if doc.get("weights_year") != 2023:
        raise VectorError(
            f"{rel} declares weights_year={doc.get('weights_year')!r}, not 2023"
        )
    if doc.get("grouping") != "quintile":
        raise VectorError(
            f"{rel} declares grouping={doc.get('grouping')!r}, not 'quintile'"
        )
    rows = doc.get("rows")
    if not isinstance(rows, list):
        raise VectorError(f"{rel} carries no 'rows' array")
    return _finish("P", rows, rel, mapping_id=None)


def load_candidate_vector(root: Path, vector_id: str) -> WeightVector:
    """``C`` or ``A``, from the frozen fixture.

    The fixture's own numbers were derived independently of the production
    builder with decimal arithmetic, and the fixture is committed, so this
    path needs neither the CE workbook nor a network. The digest check ties
    the fixture's numbers to the candidate the reviewed CLI builds from the
    pinned workbook: §1 of the study proves those agree cell by cell.
    """
    if vector_id not in ("C", "A"):
        raise VectorError(f"{vector_id!r} is not a candidate vector id")
    rel = VECTOR_SOURCES[vector_id]
    path = root / rel
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise VectorError(f"cannot read the frozen fixture at {path}: {exc}") from exc
    if doc.get("frozen") is not True:
        raise VectorError(f"{rel} does not declare itself frozen")
    variants = doc.get("variants")
    if not isinstance(variants, dict) or vector_id not in variants:
        raise VectorError(f"{rel} carries no variant {vector_id!r}")
    variant = variants[vector_id]
    nested = variant.get("weights")
    if not isinstance(nested, dict):
        raise VectorError(f"{rel} variant {vector_id} carries no weights mapping")

    # The fixture nests weights group -> category -> value. Flatten without
    # assuming either level's keys, so an unexpected or missing key is caught
    # by the identity check rather than absorbed by it.
    rows = [
        {"group_id": g, "category_id": c, "weight": w}
        for g, per_group in nested.items()
        for c, w in (per_group or {}).items()
    ]
    declared = variant.get("numeric_digest")
    if declared is not None and declared != REVIEWED_DIGESTS[vector_id]:
        raise VectorError(
            f"{rel} variant {vector_id} declares numeric_digest {declared!r}, "
            f"not the reviewed {REVIEWED_DIGESTS[vector_id]!r}"
        )
    return _finish(vector_id, rows, rel, mapping_id=variant.get("mapping_id"))


def load_vectors(root: Path) -> Dict[str, WeightVector]:
    """All three vectors, each digest-checked, keyed by vector id."""
    return {
        "P": load_published_vector(root),
        "C": load_candidate_vector(root, "C"),
        "A": load_candidate_vector(root, "A"),
    }
