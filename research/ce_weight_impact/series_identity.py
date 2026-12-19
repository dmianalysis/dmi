"""Which CPI series a preserved level file actually carries.

The project's preserved CPI files disagree about the category labelled
``CPI_OTHER``. The earlier file and the two later ones give different levels
for the same month, and the PR #51 study first read that as two input vintages
in conflict. It is not. ``registry/series_catalog_v0_1.json`` maps ``CPI_OTHER``
to ``CUUR0000SAG``, "Other goods and services", and ``CPI_ALL_ITEMS`` to
``CUUR0000SA0``, "All items"; all 24 cells of
``data/staging/cpi_levels_2023_2024.json`` match All items exactly and none
matches Other goods and services, while the twelve overlapping cells of each
later file match Other goods and services exactly and none matches All items.
A revision to one series does not reproduce another series to the last printed
digit twenty-four times. It is a category substitution.

That distinction carries the whole weight of the finding, so this module keeps
two judgments apart and never lets one stand in for the other:

``computation_reproducible``
    recomputing from the levels the document was built on reproduces its
    published numbers. This says the arithmetic is sound.

``input_category_verified``
    those levels are the series the registry says the category is. This says
    the arithmetic was done on the intended input.

A document can be reproducible and still fail the second test — December 2024
is exactly that case — and a reproduction under the wrong category is evidence
of what happened, not a certificate of the intended input.
"""

from __future__ import annotations

import csv
import hashlib
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Sequence

#: Where the attributed reference rows live, relative to the snapshot root.
REFERENCE_CSV = "research/inputs/bls_cpi_u_other_vs_all_items_2023_2024.csv"
REFERENCE_SHA256 = "research/inputs/SHA256SUMS.txt"
SERIES_CATALOG = "registry/series_catalog_v0_1.json"

#: An index level is printed to three decimals, so two series either agree to
#: the printed digit or they are different series. This is a bytes-level
#: identity test, not a numerical tolerance.
LEVEL_EXACT = 0.0


class SeriesIdentityError(Exception):
    """The reference rows or the registry mapping are unusable."""


@dataclass(frozen=True)
class SeriesDefinition:
    """One CPI series, as the repository's own registry declares it."""

    series_id: str
    label: str
    category_id: str


@dataclass(frozen=True)
class ReferenceSeries:
    """One attributed series of published index levels."""

    series_id: str
    label: str
    category_id: str
    #: ``period -> index level``
    levels: Mapping[str, float]
    #: ``period -> True`` when that cell was re-verified against the release
    verified: Mapping[str, bool]
    #: ``period -> release URL``
    sources: Mapping[str, str]

    def covers(self, *periods: str) -> bool:
        return all(p in self.levels for p in periods)

    def log_relative(self, reference: str, base: str) -> float:
        return math.log(self.levels[reference] / self.levels[base])


def load_series_catalog(root: Path) -> Dict[str, SeriesDefinition]:
    """The registry's own category-to-series mapping, keyed by category id."""
    import json

    path = Path(root) / SERIES_CATALOG
    if not path.is_file():
        raise SeriesIdentityError(f"{SERIES_CATALOG} is not in this snapshot")
    doc = json.loads(path.read_text(encoding="utf-8"))
    try:
        sets = doc["cpi"]["series_sets"]
    except (KeyError, TypeError) as exc:
        raise SeriesIdentityError(f"{SERIES_CATALOG} has no cpi.series_sets") from exc
    out: Dict[str, SeriesDefinition] = {}
    for series_set in sets:
        for entry in series_set.get("categories", ()):
            definition = SeriesDefinition(
                series_id=str(entry["series_id"]),
                label=str(entry["label"]),
                category_id=str(entry["category_id"]),
            )
            if definition.category_id in out and out[definition.category_id] != definition:
                raise SeriesIdentityError(
                    f"{SERIES_CATALOG} maps {definition.category_id} twice, "
                    f"inconsistently"
                )
            out[definition.category_id] = definition
    return out


def load_reference_series(root: Path) -> Dict[str, ReferenceSeries]:
    """The committed attributed levels, keyed by series id, hash checked."""
    root = Path(root)
    path = root / REFERENCE_CSV
    if not path.is_file():
        raise SeriesIdentityError(f"{REFERENCE_CSV} is not in this snapshot")

    sums = root / REFERENCE_SHA256
    if not sums.is_file():
        raise SeriesIdentityError(f"{REFERENCE_SHA256} is not in this snapshot")
    expected = {}
    for line in sums.read_text(encoding="utf-8").splitlines():
        if line.strip():
            digest, name = line.split(None, 1)
            expected[name.strip()] = digest
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    want = expected.get(path.name)
    if want is None:
        raise SeriesIdentityError(f"{REFERENCE_SHA256} does not list {path.name}")
    if want != actual:
        raise SeriesIdentityError(
            f"{REFERENCE_CSV} does not match its recorded checksum: "
            f"expected {want}, found {actual}"
        )

    rows = list(csv.DictReader(path.open(encoding="utf-8")))
    if not rows:
        raise SeriesIdentityError(f"{REFERENCE_CSV} is empty")
    grouped: Dict[str, Dict[str, dict]] = {}
    for row in rows:
        sid = row["series_id"]
        period = row["period"]
        bucket = grouped.setdefault(sid, {})
        if period in bucket:
            raise SeriesIdentityError(
                f"{REFERENCE_CSV} lists {sid} {period} more than once"
            )
        bucket[period] = row

    out: Dict[str, ReferenceSeries] = {}
    for sid, bucket in grouped.items():
        first = next(iter(bucket.values()))
        out[sid] = ReferenceSeries(
            series_id=sid,
            label=first["series_label"],
            category_id=first["category_id"],
            levels={p: float(r["index_level"]) for p, r in bucket.items()},
            verified={p: r["independently_verified"] == "yes" for p, r in bucket.items()},
            sources={p: r["release_url"] for p, r in bucket.items()},
        )
    return out


def classify_levels(
    levels: Mapping[str, Mapping[str, float]],
    reference: Mapping[str, ReferenceSeries],
    *,
    category_id: str = "CPI_OTHER",
) -> Dict[str, object]:
    """Which published series a file's values for one category match.

    Compares printed digits, not a tolerance: either the file carries that
    series or it does not.
    """
    per_series: Dict[str, dict] = {}
    for sid, series in sorted(reference.items()):
        compared = matched = 0
        mismatched: List[str] = []
        for period, cells in sorted(levels.items()):
            if category_id not in cells or period not in series.levels:
                continue
            compared += 1
            if abs(cells[category_id] - series.levels[period]) <= LEVEL_EXACT:
                matched += 1
            else:
                mismatched.append(period)
        per_series[sid] = {
            "series_id": sid,
            "series_label": series.label,
            "registry_category_id": series.category_id,
            "periods_compared": compared,
            "periods_matching": matched,
            "exact_match_for_every_compared_period": compared > 0 and matched == compared,
            "first_mismatching_periods": mismatched[:3],
        }
    exact = [sid for sid, v in per_series.items()
             if v["exact_match_for_every_compared_period"]]
    return {
        "category_id": category_id,
        "by_series": per_series,
        "exact_match_series": exact,
        "carries_the_registry_series": any(
            reference[sid].category_id == category_id for sid in exact
        ),
        "substituted_series": [
            sid for sid in exact if reference[sid].category_id != category_id
        ],
    }


def category_effect(
    weights: Mapping[str, Mapping[str, float]],
    other_relatives: Mapping[str, float],
    from_series: ReferenceSeries,
    to_series: ReferenceSeries,
    reference: str,
    base: str,
    *,
    category_id: str = "CPI_OTHER",
    group_ids: Sequence[str],
) -> Dict[str, object]:
    """What swapping one category's series alone would do, under fixed weights.

    Signed as ``to_series`` minus ``from_series``. Every other category
    relative, the slack, the weights, the horizon and the formula are held
    fixed; only this one category's two endpoints move. The result is reported
    on its own and never folded into a weight comparison: it measures an input
    defect, not a change of weights.
    """
    lg = {
        "from": from_series.log_relative(reference, base),
        "to": to_series.log_relative(reference, base),
    }
    inflation: Dict[str, Dict[str, float]] = {}
    for which, value in lg.items():
        inflation[which] = {}
        for g in group_ids:
            total = math.fsum(
                w * (value if c == category_id else other_relatives[c])
                for c, w in weights[g].items()
            )
            inflation[which][g] = 100 * math.expm1(total)
    delta = {g: inflation["to"][g] - inflation["from"][g] for g in group_ids}
    ordered = sorted(delta.values())
    by_abs = max(group_ids, key=lambda g: (abs(delta[g]), g))
    return {
        "category_id": category_id,
        "reference_period": reference,
        "base_period": base,
        "from_series": {"series_id": from_series.series_id,
                        "label": from_series.label,
                        "log_relative": lg["from"]},
        "to_series": {"series_id": to_series.series_id,
                      "label": to_series.label,
                      "log_relative": lg["to"]},
        "sign_convention": f"{to_series.label} minus {from_series.label}",
        "inflation_change_points_by_group": delta,
        "median_change_points": ordered[len(ordered) // 2],
        "largest_absolute_change_points": delta[by_abs],
        "largest_absolute_change_group": by_abs,
        "smallest_absolute_change_points": min(delta.values(), key=abs),
        "range_points": [min(delta.values()), max(delta.values())],
        "note": (
            "research only: an input-category effect under fixed P, reported "
            "apart from every weight comparison and never added into C - P, "
            "A - C or A - P"
        ),
    }
