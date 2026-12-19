"""Recover category price relatives from published contributions.

The published artifacts do not carry CPI levels. They carry, for each quintile
and category, a *scaled contribution* to that quintile's inflation. Because the
scaling is an exact, invertible function of quantities the artifact also
carries, those contributions determine the eight category price relatives — and
the same eight relatives are then available to any weight vector.

The scaling, from ``dmi_calculator.core.compute_group_weighted_inflation`` and
unchanged in that function since the initial commit::

    L_g   = Σ_c w(g,c) · ln(rel_c)                 # weighted log change
    π_g   = 100 · (exp(L_g) − 1)                   # percent, as published
    naive = 100 · L_g
    k_gc  = 100 · w(g,c) · ln(rel_c) · (π_g / naive)   when naive ≠ 0
    k_gc  = 100 · w(g,c) · ln(rel_c)                   when naive = 0

so, inverting with ``L_g = log1p(π_g / 100)`` which the artifact's own
``inflation`` supplies::

    ln(rel_c) = k_gc · L_g / (w(g,c) · π_g)        when π_g ≠ 0
    ln(rel_c) = k_gc / (100 · w(g,c))              when π_g = 0

Each category is therefore estimated five times, once per quintile, from
independent numbers. ``ln(rel_c)`` does not depend on the group, so the five
estimates must agree; this module proves that they do before combining them,
and refuses the case otherwise. A ratio that is not defined — a zero weight, or
a quintile whose published inflation is zero while the branch above does not
apply — is reported as non-identifiable from that quintile and never read as
evidence that the price did not move.

What this recovers is an *implied* relative. It is not a claim to have
recovered the raw CPI vintage the release was computed from. Conclusions drawn
from it are labelled accordingly throughout the study.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .vectors import CATEGORY_IDS, GROUP_IDS, WeightVector

#: Required agreement between the five per-quintile estimates, in log space.
#: The brief sets 1e-12 for full-precision reference cases; the observed worst
#: case across every published artifact at the frozen merge is 4.5e-14.
AGREEMENT_TOLERANCE = 1e-12

#: Required accuracy when the recovered relatives are pushed back through the
#: published vector and compared with the published inflation, in points.
RECOVERY_TOLERANCE = 1e-10


class InversionError(Exception):
    """Contributions could not be inverted into category relatives."""


@dataclass(frozen=True)
class ImpliedRelatives:
    """Eight category log relatives, with the evidence that they agree."""

    #: ``category_id -> ln(rel)``
    log_relatives: Mapping[str, float]
    #: ``category_id -> [estimate from Q1, ..., estimate from Q5]``
    per_group_estimates: Mapping[str, Mapping[str, float]]
    #: ``category_id -> max − min across the five estimates``
    agreement_spread: Mapping[str, float]
    #: Quintiles from which a category was not identifiable, with the reason.
    non_identifiable: Sequence[dict]
    #: ``group_id -> |recovered π − published π|`` in points.
    recovery_error: Mapping[str, float]

    @property
    def max_agreement_spread(self) -> float:
        return max(self.agreement_spread.values()) if self.agreement_spread else 0.0

    @property
    def max_recovery_error(self) -> float:
        return max(self.recovery_error.values()) if self.recovery_error else 0.0


def _check_contribution_identities(
    contributions: Sequence[Mapping],
) -> Dict[Tuple[str, str], float]:
    """Validate the raw contribution array before any projection keys it."""
    seen: Dict[Tuple[str, str], float] = {}
    groups: set[str] = set()
    categories: set[str] = set()
    for row in contributions:
        try:
            g = str(row["group_id"])
            c = str(row["category_id"])
            k = row["contribution"]
        except (KeyError, TypeError) as exc:
            raise InversionError(
                f"contribution row is missing a required field: {row!r}"
            ) from exc
        if (g, c) in seen:
            raise InversionError(f"duplicate contribution key {(g, c)!r}")
        if not isinstance(k, (int, float)) or isinstance(k, bool) or not math.isfinite(k):
            raise InversionError(f"contribution for {(g, c)!r} is not finite: {k!r}")
        seen[(g, c)] = float(k)
        groups.add(g)
        categories.add(c)

    missing_g = sorted(set(GROUP_IDS) - groups)
    extra_g = sorted(groups - set(GROUP_IDS))
    missing_c = sorted(set(CATEGORY_IDS) - categories)
    extra_c = sorted(categories - set(CATEGORY_IDS))
    if missing_g or extra_g or missing_c or extra_c:
        raise InversionError(
            "the contribution array does not carry the reviewed identities: "
            f"missing groups {missing_g}, unexpected groups {extra_g}, "
            f"missing categories {missing_c}, unexpected categories {extra_c}"
        )
    if len(seen) != len(GROUP_IDS) * len(CATEGORY_IDS):
        raise InversionError(
            f"the contribution array covers {len(seen)} of "
            f"{len(GROUP_IDS) * len(CATEGORY_IDS)} quintile × category pairs"
        )
    return seen


def implied_log_relatives(
    contributions: Sequence[Mapping],
    inflation_by_group: Mapping[str, float],
    published: WeightVector,
    *,
    agreement_tolerance: float = AGREEMENT_TOLERANCE,
    recovery_tolerance: float = RECOVERY_TOLERANCE,
) -> ImpliedRelatives:
    """Invert one case's contributions into eight category log relatives.

    ``published`` must be the vector the contributions were computed with —
    vector ``P`` for every artifact in this repository. Inverting with any
    other vector is meaningless, so the recovery check at the end is what
    proves the pairing was right.
    """
    k = _check_contribution_identities(contributions)

    missing_pi = sorted(set(GROUP_IDS) - set(inflation_by_group))
    extra_pi = sorted(set(inflation_by_group) - set(GROUP_IDS))
    if missing_pi or extra_pi:
        raise InversionError(
            f"published inflation is missing {missing_pi} and carries "
            f"unexpected {extra_pi}"
        )
    for g, value in inflation_by_group.items():
        if not isinstance(value, (int, float)) or isinstance(value, bool) \
                or not math.isfinite(value):
            raise InversionError(f"published inflation for {g} is not finite: {value!r}")

    estimates: Dict[str, Dict[str, float]] = {}
    spreads: Dict[str, float] = {}
    non_identifiable: List[dict] = []
    combined: Dict[str, float] = {}

    for category in CATEGORY_IDS:
        per_group: Dict[str, float] = {}
        for group in GROUP_IDS:
            weight = published.weight(group, category)
            pi = float(inflation_by_group[group])
            if weight == 0.0:
                non_identifiable.append({
                    "group_id": group,
                    "category_id": category,
                    "reason": (
                        "the published vector gives this quintile no weight on "
                        "this category, so its contribution carries no "
                        "information about the price relative"
                    ),
                })
                continue
            if pi == 0.0:
                # L = log1p(0) = 0, so the originating implementation took the
                # naive_sum == 0 branch and wrote the unscaled contribution.
                per_group[group] = k[(group, category)] / (100.0 * weight)
                continue
            log_change = math.log1p(pi / 100.0)
            if log_change == 0.0:
                non_identifiable.append({
                    "group_id": group,
                    "category_id": category,
                    "reason": (
                        f"published inflation {pi!r} is non-zero but its "
                        "log1p underflows to zero, so the scale factor the "
                        "originating implementation used cannot be inverted"
                    ),
                })
                continue
            per_group[group] = k[(group, category)] * log_change / (weight * pi)

        if not per_group:
            raise InversionError(
                f"category {category} is not identifiable from any quintile"
            )
        values = list(per_group.values())
        spread = max(values) - min(values)
        spreads[category] = spread
        if spread > agreement_tolerance:
            raise InversionError(
                f"the per-quintile estimates of ln(rel) for {category} do not "
                f"agree: spread {spread:.3e} exceeds {agreement_tolerance:.1e}. "
                f"estimates {per_group!r}"
            )
        estimates[category] = per_group
        # Only combined after agreement is proven. With the five estimates
        # agreeing to ~1e-14 the mean is the obvious summary and is not
        # sensitive to which quintile happened to be best conditioned.
        combined[category] = math.fsum(values) / len(values)

    # Push the recovered relatives back through the published vector. This is
    # the check that the inversion used the right weights and the right
    # scaling: it compares against numbers that were not used to build it.
    recovery: Dict[str, float] = {}
    for group in GROUP_IDS:
        log_sum = math.fsum(
            published.weight(group, c) * combined[c] for c in CATEGORY_IDS
        )
        recovered = 100.0 * math.expm1(log_sum)
        recovery[group] = abs(recovered - float(inflation_by_group[group]))
    worst = max(recovery.values())
    if worst > recovery_tolerance:
        raise InversionError(
            "the recovered relatives do not reproduce the published inflation: "
            f"worst error {worst:.3e} points exceeds {recovery_tolerance:.1e}. "
            f"per-quintile {recovery!r}"
        )

    return ImpliedRelatives(
        log_relatives=combined,
        per_group_estimates=estimates,
        agreement_spread=spreads,
        non_identifiable=tuple(non_identifiable),
        recovery_error=recovery,
    )


def inflation_from_log_relatives(
    log_relatives: Mapping[str, float],
    vector: WeightVector,
    group_id: str,
) -> float:
    """``π(g) = 100 · (exp(Σ_c w(g,c) · ln(rel_c)) − 1)``, in percent.

    ``math.fsum`` sums the eight terms exactly before rounding once, so the
    result does not depend on category order.
    """
    log_sum = math.fsum(
        vector.weight(group_id, c) * log_relatives[c] for c in CATEGORY_IDS
    )
    return 100.0 * math.expm1(log_sum)


def log_relatives_from_levels(
    reference_levels: Mapping[str, float],
    base_levels: Mapping[str, float],
) -> Dict[str, float]:
    """``ln(rel_c) = ln(CPI(c, t) / CPI(c, t−12))`` for the eight categories."""
    out: Dict[str, float] = {}
    for category in CATEGORY_IDS:
        try:
            ref = float(reference_levels[category])
            base = float(base_levels[category])
        except (KeyError, TypeError, ValueError) as exc:
            raise InversionError(
                f"the snapshot has no usable level for {category}"
            ) from exc
        if not (ref > 0.0 and base > 0.0):
            raise InversionError(
                f"{category} levels must be positive: reference {ref!r}, base {base!r}"
            )
        out[category] = math.log(ref / base)
    return out
