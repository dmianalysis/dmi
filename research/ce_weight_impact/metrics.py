"""Summary metrics, rankings, ties and the display rule.

Every summary is recomputed from that vector's own five quintile scores. None
is differenced from a published summary and none is carried across vectors:
``Stress`` is the maximum of whichever quintile is highest *under that vector*,
and reusing P's extremum group would hide exactly the categorical transitions
this study is looking for.

The definitions follow ``dmi_calculator.core.compute_summary_metrics``:

``Median``
    the median of the five DMI values.
``Stress``
    the maximum.
``Spread``
    maximum − minimum; never negative.
``Tilt``
    Q1 − Q5; signed, positive when the bottom fifth is under more pressure.

The legacy field ``dmi_income_pressure_gap``, written by every file under
``data/outputs/published/historical/``, is **Tilt**, not Spread. It was named
"gap" and sits where a dispersion metric would sit, and it is negative in 54 of
the 167 historical files, which a max-minus-min spread can never be. Reading it
as a spread would invert the sign of the regressivity conclusion for a third of
the record. :func:`legacy_summary_fields` is the only place that mapping is
made.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .vectors import CATEGORY_IDS, GROUP_IDS, WeightVector

#: Published surfaces render DMI, Median, Stress, Spread and Tilt with two
#: decimals: ``toFixed(2)`` in web/dashboard.html and in the release notes,
#: ``number_format_i18n($value, 2)`` in the WordPress plugins.
DISPLAY_DECIMALS = 2

#: Two scores are a *display* tie when they render identically at
#: DISPLAY_DECIMALS even though they differ numerically.
#: A *numerical* tie is exact equality of the doubles.
NEAR_TIE_POINTS = 0.005


class MetricsError(Exception):
    """A set of quintile scores could not be summarized."""


@dataclass(frozen=True)
class DisplayRule:
    """The published rounding rule, applied explicitly rather than assumed."""

    decimals: int = DISPLAY_DECIMALS

    def render(self, value: float) -> str:
        """Two decimals, exactly as the published surfaces show it.

        Every published surface rounds half away from zero: JavaScript's
        ``toFixed(2)`` in ``web/dashboard.html`` and the release notes, PHP's
        ``number_format_i18n($value, 2)`` in the WordPress plugins. So that is
        the rule here.

        ``Decimal(value)`` is the double's *exact* decimal expansion, so the
        comparison with the half-way point is made on the real number the
        double represents. Rescaling by a power of ten first would introduce a
        second rounding error, on exactly the values that matter.
        """
        quantum = Decimal(1).scaleb(-self.decimals)
        return str(Decimal(value).quantize(quantum, rounding=ROUND_HALF_UP))

    def render_half_even(self, value: float) -> str:
        """What Python's own ``format(value, '.2f')`` would print.

        Carried only so :meth:`half_way` can say whether any conclusion in
        this study would change under the other convention. It is not the
        published rule.
        """
        return f"{value:.{self.decimals}f}"

    def half_way(self, value: float) -> bool:
        """True when the two rounding conventions disagree on this value.

        Only a double that lands *exactly* on a half-way point can do this —
        8.125 renders as 8.13 under the published rule and 8.12 under
        round-half-to-even. The study reports whether any value it touches is
        such a case, rather than assuming none is.
        """
        return self.render(value) != self.render_half_even(value)


@dataclass(frozen=True)
class Ranking:
    """How the five quintiles order under one vector, with the ties named."""

    #: Group ids from highest DMI to lowest. Exact ties keep Q-order.
    order: Tuple[str, ...]
    highest: str
    lowest: str
    #: Groups tied, numerically, with the highest score.
    highest_tied_with: Tuple[str, ...]
    lowest_tied_with: Tuple[str, ...]
    #: Pairs equal as doubles.
    numerical_ties: Tuple[Tuple[str, str], ...]
    #: Adjacent pairs that render identically but are not equal.
    display_ties: Tuple[Tuple[str, str], ...]
    #: Smallest absolute difference between any two quintiles, in points.
    min_margin: float
    #: Q1 − Q5, repeated here so a rank reading never has to re-derive it.
    tilt: float
    #: The quintile holding the median score. A change of this label is a
    #: categorical transition, not a quantity, and is reported as such.
    median_group: str
    #: The gap between the first and second ranked quintiles, in points.
    top_two_margin: float
    #: Whether the top two render identically under the published rule.
    top_two_display_tie: bool
    #: Whether rounding the *margin* to two decimals would read as a tie.
    #: This is NOT the published rule. It is carried because an earlier
    #: analysis used it, and the two rules disagree in both directions: it
    #: calls September 2026 a tie under A where the values render 8.13 and
    #: 8.12, and misses August 2026 where they render 7.63 and 7.63.
    top_two_margin_rounds_to_zero: bool


@dataclass(frozen=True)
class CaseScores:
    """One case under one weight vector: everything the study differences."""

    vector_id: str
    #: ``group_id -> inflation in percent``
    inflation: Mapping[str, float]
    #: ``group_id -> DMI in points``
    dmi: Mapping[str, float]
    slack: float
    alpha: float
    scale_factor: float
    median: float
    stress: float
    spread: float
    tilt: float
    most_pressured_group: str
    least_pressured_group: str
    ranking: Ranking
    #: ``group_id -> {category_id: scaled contribution}``, same convention as
    #: the published artifacts.
    contributions: Mapping[str, Mapping[str, float]] = field(default_factory=dict)


def _validate_scores(dmi_by_group: Mapping[str, float]) -> None:
    missing = sorted(set(GROUP_IDS) - set(dmi_by_group))
    extra = sorted(set(dmi_by_group) - set(GROUP_IDS))
    if missing or extra:
        raise MetricsError(
            f"quintile scores are missing {missing} and carry unexpected {extra}"
        )
    for group, value in dmi_by_group.items():
        if not isinstance(value, (int, float)) or isinstance(value, bool) \
                or not math.isfinite(value):
            raise MetricsError(f"DMI for {group} is not finite: {value!r}")


def rank(dmi_by_group: Mapping[str, float], rule: DisplayRule) -> Ranking:
    """Order the quintiles and name every tie, numerical and rendered."""
    _validate_scores(dmi_by_group)
    # Sorting by (−dmi, group_id) is stable and order-independent: an exact tie
    # resolves by quintile label rather than by input order.
    order = tuple(sorted(GROUP_IDS, key=lambda g: (-dmi_by_group[g], g)))
    top = dmi_by_group[order[0]]
    bottom = dmi_by_group[order[-1]]
    highest_tied = tuple(g for g in GROUP_IDS if dmi_by_group[g] == top)
    lowest_tied = tuple(g for g in GROUP_IDS if dmi_by_group[g] == bottom)

    numerical: List[Tuple[str, str]] = []
    display: List[Tuple[str, str]] = []
    margins: List[float] = []
    for i, a in enumerate(GROUP_IDS):
        for b in GROUP_IDS[i + 1:]:
            diff = dmi_by_group[a] - dmi_by_group[b]
            margins.append(abs(diff))
            if diff == 0.0:
                numerical.append((a, b))
            elif rule.render(dmi_by_group[a]) == rule.render(dmi_by_group[b]):
                display.append((a, b))

    ordered_values = sorted(dmi_by_group.values())
    median_value = ordered_values[2]
    median_group = next(g for g in GROUP_IDS if dmi_by_group[g] == median_value)
    top_two_margin = dmi_by_group[order[0]] - dmi_by_group[order[1]]
    return Ranking(
        order=order,
        highest=order[0],
        lowest=order[-1],
        highest_tied_with=highest_tied,
        lowest_tied_with=lowest_tied,
        numerical_ties=tuple(numerical),
        display_ties=tuple(display),
        min_margin=min(margins),
        tilt=dmi_by_group["Q1"] - dmi_by_group["Q5"],
        median_group=median_group,
        top_two_margin=top_two_margin,
        top_two_display_tie=(
            rule.render(dmi_by_group[order[0]]) == rule.render(dmi_by_group[order[1]])
        ),
        top_two_margin_rounds_to_zero=round(top_two_margin, rule.decimals) == 0.0,
    )


def summarize(
    dmi_by_group: Mapping[str, float],
    rule: Optional[DisplayRule] = None,
) -> Dict[str, object]:
    """The five summary scalars plus the extremum groups, recomputed."""
    _validate_scores(dmi_by_group)
    rule = rule or DisplayRule()
    values = [dmi_by_group[g] for g in GROUP_IDS]
    ordered = sorted(values)
    ranking = rank(dmi_by_group, rule)
    return {
        "dmi_median": ordered[2],
        "dmi_stress": max(values),
        "income_pressure_spread": max(values) - min(values),
        "income_pressure_tilt": dmi_by_group["Q1"] - dmi_by_group["Q5"],
        "most_pressured_group": ranking.highest,
        "least_pressured_group": ranking.lowest,
    }


def score_vector(
    vector: WeightVector,
    log_relatives: Mapping[str, float],
    slack: float,
    *,
    alpha: float,
    scale_factor: float,
    rule: Optional[DisplayRule] = None,
) -> CaseScores:
    """Apply one vector to one case's category relatives.

    ``slack`` is national and is held fixed across the three vectors: the
    weight correction changes expenditure coverage, not the labour market. The
    DMI formula and its parameters come from the case's own release
    parameters, never from a default assumed here.
    """
    from .inversion import inflation_from_log_relatives  # local: avoid a cycle

    rule = rule or DisplayRule()
    if not math.isfinite(slack):
        raise MetricsError(f"slack is not finite: {slack!r}")

    inflation: Dict[str, float] = {}
    dmi: Dict[str, float] = {}
    contributions: Dict[str, Dict[str, float]] = {}
    for group in GROUP_IDS:
        pi = inflation_from_log_relatives(log_relatives, vector, group)
        inflation[group] = pi
        dmi[group] = scale_factor * (alpha * pi + (1.0 - alpha) * slack)
        # Same scaling as dmi_calculator.core, so a contribution computed here
        # is directly comparable with a published one.
        naive = {
            c: 100.0 * vector.weight(group, c) * log_relatives[c]
            for c in CATEGORY_IDS
        }
        naive_sum = math.fsum(naive.values())
        factor = (pi / naive_sum) if naive_sum != 0.0 else 1.0
        contributions[group] = {c: naive[c] * factor for c in CATEGORY_IDS}

    summary = summarize(dmi, rule)
    return CaseScores(
        vector_id=vector.vector_id,
        inflation=inflation,
        dmi=dmi,
        slack=slack,
        alpha=alpha,
        scale_factor=scale_factor,
        median=summary["dmi_median"],
        stress=summary["dmi_stress"],
        spread=summary["income_pressure_spread"],
        tilt=summary["income_pressure_tilt"],
        most_pressured_group=summary["most_pressured_group"],
        least_pressured_group=summary["least_pressured_group"],
        ranking=rank(dmi, rule),
        contributions=contributions,
    )


def legacy_summary_fields(summary_metrics: Mapping[str, object]) -> Dict[str, object]:
    """Normalize a published summary block across the three format generations.

    ``dmi_income_pressure_gap`` (historical backfill files) is Q1 − Q5, the
    signed Tilt. It is mapped to ``income_pressure_tilt`` and deliberately NOT
    to ``income_pressure_spread``: the two are equal only when Q1 happens to be
    the maximum and Q5 the minimum, which is false in 76 of the 167 historical
    files.
    """
    out: Dict[str, object] = {}
    if "dmi_median" in summary_metrics:
        out["dmi_median"] = summary_metrics["dmi_median"]
    if "dmi_stress" in summary_metrics:
        out["dmi_stress"] = summary_metrics["dmi_stress"]
    if "income_pressure_tilt" in summary_metrics:
        out["income_pressure_tilt"] = summary_metrics["income_pressure_tilt"]
    elif "dmi_income_pressure_gap" in summary_metrics:
        out["income_pressure_tilt"] = summary_metrics["dmi_income_pressure_gap"]
        out["legacy_tilt_field"] = "dmi_income_pressure_gap"
    if "income_pressure_spread" in summary_metrics:
        out["income_pressure_spread"] = summary_metrics["income_pressure_spread"]
    for key in ("most_pressured_group", "least_pressured_group"):
        if key in summary_metrics:
            out[key] = summary_metrics[key]
    return out


def changes(before: CaseScores, after: CaseScores) -> Dict[str, object]:
    """``after − before`` for every scalar, plus the categorical transitions.

    Scalars are differenced; group identities are not. A change of extremum
    group is reported as a transition with both labels, because subtracting
    ``'Q5'`` from ``'Q4'`` is not a quantity.
    """
    out: Dict[str, object] = {
        "dmi_by_group": {g: after.dmi[g] - before.dmi[g] for g in GROUP_IDS},
        "inflation_by_group": {
            g: after.inflation[g] - before.inflation[g] for g in GROUP_IDS
        },
        "dmi_median": after.median - before.median,
        "dmi_stress": after.stress - before.stress,
        "income_pressure_spread": after.spread - before.spread,
        "income_pressure_tilt": after.tilt - before.tilt,
        "slack": after.slack - before.slack,
        "most_pressured_group_changed": (
            before.most_pressured_group != after.most_pressured_group
        ),
        "most_pressured_group_transition": [
            before.most_pressured_group, after.most_pressured_group
        ],
        "least_pressured_group_changed": (
            before.least_pressured_group != after.least_pressured_group
        ),
        "least_pressured_group_transition": [
            before.least_pressured_group, after.least_pressured_group
        ],
        "median_group_changed": (
            before.ranking.median_group != after.ranking.median_group
        ),
        "median_group_transition": [
            before.ranking.median_group, after.ranking.median_group
        ],
        "full_ranking_changed": before.ranking.order != after.ranking.order,
        # Joined with '>' rather than nested as two arrays: it is the form
        # the earlier analysis used, it reads at a glance, and across 189
        # months the arrays cost several hundred kilobytes of indentation.
        "full_ranking_transition": [
            ">".join(before.ranking.order), ">".join(after.ranking.order)
        ],
        "tilt_sign_changed": _sign(before.tilt) != _sign(after.tilt),
        "tilt_signs": [_sign(before.tilt), _sign(after.tilt)],
        "q1_above_q5_changed": (before.tilt > 0) != (after.tilt > 0),
    }
    return out


def _sign(value: float) -> int:
    if value > 0:
        return 1
    if value < 0:
        return -1
    return 0
