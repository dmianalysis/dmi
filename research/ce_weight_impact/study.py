"""The two studies: the 19 manifest cases, and the whole published calendar.

Both run on one snapshot and produce one deterministic result document. They
are reported separately and their denominators are never pooled: the 19 cases
are a manifest population with full-precision artifacts behind them, and the
calendar is 191 monthly slots of mixed evidence quality.

Evidence basis, strongest first. A case is classified by the *strongest* path
that actually succeeded on it, and every path that was tried is recorded.

``direct_replay``
    A single coherent preserved CPI file covers both the reference month and
    its 12-month base, and pushing those levels through vector ``P`` reproduces
    the published inflation. Conclusions carry documented input provenance.
``contribution_inversion``
    The published scaled contributions invert into eight category relatives
    whose five per-quintile estimates agree, and those relatives reproduce the
    published inflation through ``P``. This is a weight sensitivity on implied
    price relatives. It is **not** a claim to have recovered the raw CPI
    vintage.
``separate_vintage``
    Preserved inputs cover the month but do not reproduce the published
    inflation. Scores computed on them are labelled ``P*``, ``C*``, ``A*``;
    ``P* − P`` is an input/reproduction residual and is never attributed to the
    weight correction, nor pooled into the same-input impact estimates.
``insufficient``
    Nothing supports a candidate value. The observed ``P`` is retained and the
    candidate fields are null, with the reason recorded.
``calendar_gap``
    A reviewed unavailable period. No observation, no comparison, no synthetic
    value — only the calendar slot and the reviewed reason.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .artifacts import (
    RECONCILE_TOLERANCE,
    ArtifactError,
    Case,
    PublishedSeries,
    ReleaseArtifact,
    build_case_population,
    discover_artifacts,
    load_series,
)
from .inversion import (
    AGREEMENT_TOLERANCE,
    ImpliedRelatives,
    InversionError,
    RECOVERY_TOLERANCE,
    implied_log_relatives,
    inflation_from_log_relatives,
    log_relatives_from_levels,
)
from .metrics import CaseScores, DisplayRule, changes, score_vector
from .series_identity import (
    REFERENCE_CSV,
    REFERENCE_SHA256,
    SERIES_CATALOG,
    ReferenceSeries,
    SeriesDefinition,
    category_effect,
    classify_levels,
    load_reference_series,
    load_series_catalog,
)
from .snapshot import MixedSnapshotError, Snapshot, month_range, shift_months
from .vectors import CATEGORY_IDS, GROUP_IDS, VECTOR_IDS, WeightVector, load_vectors

#: Absolute tolerance for a full-precision numeric comparison, in points.
#: Zero relative tolerance: a comparison that scales with the value would let a
#: large score hide a real disagreement.
POINT_TOLERANCE = 1e-10

#: The one published month whose own observation rests on the substituted CPI
#: series. Comparisons that cross this boundary are qualified wherever they are
#: reported; no published observation is changed.
CATEGORY_EXCEPTION_PERIOD = "2024-12"

#: The three differences the study reports, in order.
COMPARISONS: Tuple[Tuple[str, str, str], ...] = (
    ("C_minus_P", "P", "C"),
    ("A_minus_C", "C", "A"),
    ("A_minus_P", "P", "A"),
)

#: Summary scalars compared on every case.
SUMMARY_KEYS: Tuple[str, ...] = (
    "dmi_median", "dmi_stress", "income_pressure_spread", "income_pressure_tilt",
)

#: The brief's own names for those scalars, used in the report tables.
SUMMARY_LABELS: Dict[str, str] = {
    "dmi_median": "Median",
    "dmi_stress": "Stress",
    "income_pressure_spread": "Spread",
    "income_pressure_tilt": "Tilt",
}


class StudyError(Exception):
    """The study could not be completed as specified."""


# ---------------------------------------------------------------------------
# one case
# ---------------------------------------------------------------------------


@dataclass
class CaseResult:
    """One (period, specification) case under all three vectors."""

    case_id: str
    reference_period: str
    comparison_period: str
    spec_id: str
    spec_id_source: str
    generation: str
    slack_measure: str
    slack: float
    alpha: float
    scale_factor: float
    weights_year: int
    artifact_path: str
    artifact_sha256: str
    contributions_field: str
    evidence_basis: str
    paths_attempted: Dict[str, dict] = field(default_factory=dict)
    scores: Dict[str, CaseScores] = field(default_factory=dict)
    log_relatives: Dict[str, float] = field(default_factory=dict)
    relatives_provenance: Dict[str, object] = field(default_factory=dict)
    p_recovery_max_error: Optional[float] = None
    published_summary: Dict[str, object] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)
    vintage_residual: Optional[Dict[str, object]] = None
    input_category: Optional[Dict[str, object]] = None

    @property
    def label_suffix(self) -> str:
        return "*" if self.evidence_basis == "separate_vintage" else ""


def _published_inflation(artifact: ReleaseArtifact) -> Dict[str, float]:
    return artifact.inflation_map()


def _try_direct_replay(
    snapshot: Snapshot,
    artifact: ReleaseArtifact,
    published: WeightVector,
) -> dict:
    """Attempt a matched-input replay. Returns a verdict dict, never raises."""
    reference = artifact.reference_period
    base = shift_months(reference, -12)
    verdict: dict = {
        "path": "direct_replay",
        "reference_period": reference,
        "comparison_period": base,
        "horizon_months": 12,
    }
    try:
        sources = snapshot.coherent_cpi_sources(reference, base)
    except MixedSnapshotError as exc:
        verdict.update(status="refused_mixed_snapshot", detail=str(exc))
        return verdict
    if not sources:
        verdict.update(
            status="unavailable",
            detail=(
                "no preserved CPI file carries both "
                f"{reference} and its 12-month base {base}"
            ),
        )
        return verdict

    attempts = []
    for source in sources:
        try:
            relatives = log_relatives_from_levels(
                source.levels[reference], source.levels[base]
            )
        except InversionError as exc:
            attempts.append({"source": source.name, "status": "unusable",
                             "detail": str(exc)})
            continue
        errors = {
            g: abs(inflation_from_log_relatives(relatives, published, g)
                   - artifact.inflation[g])
            for g in GROUP_IDS
        }
        worst = max(errors.values())
        attempts.append({
            "source": source.name,
            "source_sha256": source.sha256,
            "max_abs_inflation_error_points": worst,
            "per_quintile_error_points": errors,
            "status": "reproduces_published_P" if worst <= POINT_TOLERANCE
                      else "does_not_reproduce_published_P",
            "log_relatives": relatives,
        })
    verdict["attempts"] = attempts

    # Corroboration of the published slack by a preserved labour input. The
    # slack is held at the published value either way: it is national, it is
    # identical across the three vectors, and so it cannot move any difference
    # this study reports. What it can do is tell us whether the document was
    # built from the inputs the snapshot preserves, and that is a separate
    # question from whether the prices reproduce.
    readings = snapshot.slack_for(artifact.slack_measure, reference)
    agreeing = [(s, v) for s, v in readings if v == artifact.slack]
    disagreeing = [(s, v) for s, v in readings if v != artifact.slack]
    if not readings:
        corroboration = "uncorroborated"
        corroboration_detail = (
            f"no preserved {artifact.slack_measure.upper()} reading covers "
            f"{reference}. The published slack is kept; it is not confirmed."
        )
    elif not agreeing:
        corroboration = "contradicted"
        corroboration_detail = (
            f"every preserved {artifact.slack_measure.upper()} reading for "
            f"{reference} disagrees with the published slack "
            f"{artifact.slack!r}: "
            + ", ".join(f"{s.name} has {v!r}" for s, v in disagreeing)
        )
    elif disagreeing:
        corroboration = "mixed"
        corroboration_detail = (
            f"a preserved {artifact.slack_measure.upper()} reading agrees "
            f"({', '.join(s.name for s, _ in agreeing)}) and another "
            f"disagrees ("
            + ", ".join(f"{s.name} has {v!r}" for s, v in disagreeing)
            + "). The published slack is kept and the conflict is reported."
        )
    else:
        corroboration = "corroborated"
        corroboration_detail = (
            f"{len(agreeing)} preserved {artifact.slack_measure.upper()} "
            f"reading(s) agree with the published slack"
        )
    verdict["slack_inputs"] = [
        {"source": s.name, "measure": s.measure, "value": v,
         "agrees_with_published": v == artifact.slack}
        for s, v in readings
    ]
    verdict["slack_corroboration"] = corroboration
    verdict["slack_corroboration_detail"] = corroboration_detail

    good = [a for a in attempts if a.get("status") == "reproduces_published_P"]
    if not good:
        verdict.update(status="vintage_mismatch")
        return verdict
    if corroboration == "contradicted":
        # A document whose recorded slack contradicts every preserved labour
        # reading cannot be certified as reproduced from matched inputs, even
        # though its prices reproduce. The case falls to the contribution
        # path, which needs no labour input, and the published slack and P are
        # kept. The weight comparison is unaffected either way, because
        # national slack cancels out of every difference between vectors.
        verdict.update(
            status="refused_contradicted_slack",
            detail=corroboration_detail,
            would_have_been_supported_by=good[0]["source"],
        )
        return verdict
    verdict.update(status="supported", chosen_source=good[0]["source"])
    verdict["matched_input_replay"] = corroboration == "corroborated"
    verdict["matched_input_detail"] = (
        "prices and slack both matched against preserved inputs"
        if corroboration == "corroborated" else
        f"prices matched against preserved inputs; slack {corroboration}. "
        f"This is a price-input replay, not a fully matched replay."
    )
    return verdict


def _try_inversion(artifact: ReleaseArtifact, published: WeightVector) -> dict:
    verdict: dict = {"path": "contribution_inversion",
                     "contributions_field": artifact.contributions_field}
    try:
        implied = implied_log_relatives(
            artifact.contribution_rows, _published_inflation(artifact), published
        )
    except InversionError as exc:
        verdict.update(status="failed", detail=str(exc))
        return verdict
    verdict.update(
        status="supported",
        max_agreement_spread_log=implied.max_agreement_spread,
        agreement_tolerance_log=AGREEMENT_TOLERANCE,
        max_P_recovery_error_points=implied.max_recovery_error,
        recovery_tolerance_points=RECOVERY_TOLERANCE,
        non_identifiable=list(implied.non_identifiable),
        log_relatives=dict(implied.log_relatives),
        per_quintile_agreement_spread_log=dict(implied.agreement_spread),
    )
    return verdict


def analyse_case(
    snapshot: Snapshot,
    artifact: ReleaseArtifact,
    vectors: Mapping[str, WeightVector],
    *,
    case_id: str,
    rule: DisplayRule,
) -> CaseResult:
    """Score one case under P, C and A on one set of category relatives."""
    published = vectors["P"]
    # Probe 2. The vintage gate belongs here, where every case passes, not in
    # the historical loop alone. PR #51 checked baseline months and let a
    # Slack Plus release declaring weights_year 2024 through, reporting it as
    # 2024 and certifying it as a supported direct replay against 2023 vectors.
    if artifact.weights_year != 2023:
        raise StudyError(
            f"{case_id}: {artifact.relative_path} declares weights_year "
            f"{artifact.weights_year!r}. All three of this study's vectors are "
            f"2023 vintages, so the comparison is not defined, and the declared "
            f"year is never coerced to the one the study wants."
        )
    direct = _try_direct_replay(snapshot, artifact, published)
    inverted = _try_inversion(artifact, published)

    result = CaseResult(
        case_id=case_id,
        reference_period=artifact.reference_period,
        comparison_period=shift_months(artifact.reference_period, -12),
        spec_id=artifact.spec_id,
        spec_id_source=artifact.spec_id_source,
        generation=artifact.generation,
        slack_measure=artifact.slack_measure,
        slack=artifact.slack,
        alpha=artifact.alpha,
        scale_factor=artifact.scale_factor,
        weights_year=artifact.weights_year,
        artifact_path=artifact.relative_path,
        artifact_sha256=artifact.sha256,
        contributions_field=artifact.contributions_field,
        evidence_basis="insufficient",
        paths_attempted={"direct_replay": direct, "contribution_inversion": inverted},
        published_summary=dict(artifact.summary),
    )

    if direct.get("status") == "supported":
        chosen = next(a for a in direct["attempts"]
                      if a["source"] == direct["chosen_source"])
        result.evidence_basis = "direct_replay"
        result.log_relatives = dict(chosen["log_relatives"])
        result.relatives_provenance = {
            "kind": "matched_cpi_levels",
            "source": chosen["source"],
            "source_sha256": chosen["source_sha256"],
            "reference_period": artifact.reference_period,
            "comparison_period": result.comparison_period,
            "category_ids": list(CATEGORY_IDS),
            "max_abs_P_inflation_error_points": chosen["max_abs_inflation_error_points"],
        }
        result.p_recovery_max_error = chosen["max_abs_inflation_error_points"]
    elif inverted.get("status") == "supported":
        result.evidence_basis = "contribution_inversion"
        result.log_relatives = dict(inverted["log_relatives"])
        result.relatives_provenance = {
            "kind": "implied_from_published_contributions",
            "contributions_field": artifact.contributions_field,
            "artifact": artifact.relative_path,
            "artifact_sha256": artifact.sha256,
            "category_ids": list(CATEGORY_IDS),
            "max_agreement_spread_log": inverted["max_agreement_spread_log"],
            "max_abs_P_inflation_error_points": inverted["max_P_recovery_error_points"],
            "caveat": (
                "implied price relatives; the raw CPI vintage behind this "
                "release was not recovered"
            ),
        }
        result.p_recovery_max_error = inverted["max_P_recovery_error_points"]
    else:
        result.notes.append(
            "no path recovered this case's category relatives; the observed P "
            "is retained and the candidate fields are null"
        )
        return result

    for vector_id in VECTOR_IDS:
        result.scores[vector_id] = score_vector(
            vectors[vector_id],
            result.log_relatives,
            artifact.slack,
            alpha=artifact.alpha,
            scale_factor=artifact.scale_factor,
            rule=rule,
        )

    # P must come back to the published numbers at source precision. This is
    # the gate: if it does not, nothing is said about C or A on this case.
    worst_dmi = max(abs(result.scores["P"].dmi[g] - artifact.dmi[g]) for g in GROUP_IDS)
    worst_inf = max(
        abs(result.scores["P"].inflation[g] - artifact.inflation[g]) for g in GROUP_IDS
    )
    if max(worst_dmi, worst_inf) > POINT_TOLERANCE:
        raise StudyError(
            f"case {case_id}: recomputing P does not reproduce the published "
            f"scores (worst DMI {worst_dmi:.3e}, worst inflation {worst_inf:.3e} "
            f"points, tolerance {POINT_TOLERANCE:.1e})"
        )
    result.notes.append(
        f"P reproduced to {max(worst_dmi, worst_inf):.3e} points on DMI and inflation"
    )

    # Published summary scalars, where the generation records them.
    for key in SUMMARY_KEYS:
        if key in artifact.summary:
            recomputed = {
                "dmi_median": result.scores["P"].median,
                "dmi_stress": result.scores["P"].stress,
                "income_pressure_spread": result.scores["P"].spread,
                "income_pressure_tilt": result.scores["P"].tilt,
            }[key]
            error = abs(float(artifact.summary[key]) - recomputed)
            if error > POINT_TOLERANCE:
                raise StudyError(
                    f"case {case_id}: recomputed P {key} differs from the "
                    f"published value by {error:.3e} points"
                )
    for key in ("most_pressured_group", "least_pressured_group"):
        if key in artifact.summary:
            recomputed = getattr(result.scores["P"], key)
            if artifact.summary[key] != recomputed:
                raise StudyError(
                    f"case {case_id}: published {key} is "
                    f"{artifact.summary[key]!r}, recomputed {recomputed!r}"
                )

    # Where both paths ran, compare them. A disagreement is reported, never
    # averaged away.
    if direct.get("status") == "supported" and inverted.get("status") == "supported":
        both = {
            c: abs(direct_lr - inverted["log_relatives"][c])
            for c, direct_lr in result.log_relatives.items()
        } if result.evidence_basis == "direct_replay" else {}
        if both:
            result.relatives_provenance["cross_path_max_log_difference"] = max(both.values())
            result.relatives_provenance["cross_path_per_category_log_difference"] = both
    return result


def assess_input_category(
    result: CaseResult,
    reference: Mapping[str, "ReferenceSeries"],
    catalog: Mapping[str, "SeriesDefinition"],
    *,
    category_id: str = "CPI_OTHER",
) -> None:
    """Did the published computation use the series the registry intends?

    A second, independent judgment, and the one PR #51 was missing. The first
    judgment -- is the computation reproducible -- asks whether recomputing
    from the recorded inputs gives the published numbers. This one asks whether
    those inputs are the series ``registry/series_catalog_v0_1.json`` says the
    category is. The answers come apart: December 2024 reproduces exactly and
    was built on the wrong series, and a reproduction under the wrong category
    is evidence of what happened, never a certificate of the intended input.

    The test works off the as-used log relative, so it applies the same way
    whichever evidence path supplied it. Where the reference rows do not cover
    the window the honest answer is that it was not assessed.
    """
    intended = catalog.get(category_id)
    used = result.log_relatives.get(category_id)
    d, b = result.reference_period, result.comparison_period
    if intended is None or used is None:
        result.input_category = {
            "category_id": category_id,
            "status": "not_assessed",
            "detail": "no registry mapping or no recovered relative",
        }
        return
    candidates = {
        sid: series.log_relative(d, b)
        for sid, series in sorted(reference.items())
        if series.covers(d, b)
    }
    if not candidates:
        result.input_category = {
            "category_id": category_id,
            "status": "not_assessed",
            "registry_series_id": intended.series_id,
            "registry_series_label": intended.label,
            "detail": (
                f"the attributed reference rows do not cover both {d} and {b}, "
                f"so which series was used cannot be decided from them"
            ),
        }
        return
    matches = [sid for sid, lg in candidates.items()
               if abs(lg - used) <= AGREEMENT_TOLERANCE]
    payload: Dict[str, object] = {
        "category_id": category_id,
        "registry_series_id": intended.series_id,
        "registry_series_label": intended.label,
        "as_used_log_relative": used,
        "candidate_log_relatives": candidates,
        "matching_series_ids": matches,
        "agreement_tolerance_log": AGREEMENT_TOLERANCE,
    }
    if matches == [intended.series_id]:
        payload["status"] = "verified"
        payload["detail"] = (
            f"the as-used relative is {intended.series_id} "
            f"({intended.label}), which the registry maps to {category_id}"
        )
    elif intended.series_id in matches:
        payload["status"] = "ambiguous"
        payload["detail"] = (
            f"more than one reference series fits the as-used relative: "
            f"{matches}. The intended series is among them."
        )
    elif matches:
        substituted = reference[matches[0]]
        payload["status"] = "substituted_series"
        payload["substituted_series_id"] = substituted.series_id
        payload["substituted_series_label"] = substituted.label
        payload["detail"] = (
            f"the as-used relative is {substituted.series_id} "
            f"({substituted.label}), not the {intended.series_id} "
            f"({intended.label}) the registry maps to {category_id}. The "
            f"computation is reproducible; its input is not the intended "
            f"category."
        )
    else:
        payload["status"] = "unrecognised"
        payload["detail"] = (
            "the as-used relative matches neither reference series; it may be "
            "a different vintage of one of them"
        )
    result.input_category = payload


def attach_vintage_residual(
    result: CaseResult,
    snapshot: Snapshot,
    artifact: ReleaseArtifact,
    vectors: Mapping[str, WeightVector],
    rule: DisplayRule,
) -> None:
    """Record a separate-vintage reconstruction beside a case, never inside it.

    When preserved inputs cover a month but do not reproduce the published
    inflation, the scores they give are a different thing: ``P*``, ``C*``,
    ``A*`` on another input vintage. ``P* − P`` is an input/reproduction
    residual. It is attached for completeness and excluded from every
    same-input impact estimate.
    """
    direct = result.paths_attempted["direct_replay"]
    if direct.get("status") != "vintage_mismatch":
        return
    usable = [a for a in direct.get("attempts", []) if "log_relatives" in a]
    if not usable:
        return
    attempt = usable[0]
    relatives = attempt["log_relatives"]
    starred = {
        vid: score_vector(
            vectors[vid], relatives, artifact.slack,
            alpha=artifact.alpha, scale_factor=artifact.scale_factor, rule=rule,
        )
        for vid in VECTOR_IDS
    }
    result.vintage_residual = {
        "label": "P*/C*/A*",
        "source": attempt["source"],
        "source_sha256": attempt["source_sha256"],
        "max_abs_P_star_minus_P_points": attempt["max_abs_inflation_error_points"],
        "P_star_minus_P_by_quintile_points": {
            g: starred["P"].dmi[g] - artifact.dmi[g] for g in GROUP_IDS
        },
        "scores": {vid: _scores_payload(starred[vid]) for vid in VECTOR_IDS},
        "comparisons": {
            name: changes(starred[before], starred[after])
            for name, before, after in COMPARISONS
        },
        "treatment": (
            "input/reproduction residual; excluded from the same-input impact "
            "estimates and never attributed to the weight correction"
        ),
    }


def has_candidate_scores(payload: Mapping | None) -> bool:
    """True only when a case payload carries real scores for all three vectors.

    A case the evidence could not support still carries a ``scores`` key, with
    an explicit ``null`` for each vector, so that a missing value is stated
    rather than left out. That makes the key itself a dict and therefore
    truthy, which is the trap: ``if case["scores"]`` passes on a case that has
    no numbers in it. A forward-compatibility scenario reached exactly that
    state — a future release whose artifact no path could invert — and a
    truthiness test crashed on it. Every caller that is about to read a number
    out of ``scores`` asks this question instead.
    """
    if not isinstance(payload, Mapping):
        return False
    scores = payload.get("scores")
    if not isinstance(scores, Mapping):
        return False
    return all(isinstance(scores.get(vid), Mapping) for vid in VECTOR_IDS)


def _scores_payload(scores: CaseScores, *, detail: str = "full") -> Dict[str, object]:
    """One vector's scores for one case.

    ``detail='compact'`` omits the per-category contribution block, the
    rendered strings and the per-quintile inflation. Across 189 historical
    months the contributions alone are 120 numbers each, and the inflation is
    exactly recoverable from what is kept: with this release family's
    parameters, ``dmi = scale · (α · π + (1 − α) · S)``, so
    ``π = dmi / (scale · α) − ((1 − α) / α) · S`` with ``slack`` and both
    parameters recorded on the case. The category decomposition is reported in
    full for the 19 manifest cases, where the question is asked. Nothing a
    conclusion rests on is dropped at either level.
    """
    payload: Dict[str, object] = {
        "dmi_by_group": dict(scores.dmi),
        "slack": scores.slack,
        "dmi_median": scores.median,
        "dmi_stress": scores.stress,
        "income_pressure_spread": scores.spread,
        "income_pressure_tilt": scores.tilt,
        "most_pressured_group": scores.most_pressured_group,
        "least_pressured_group": scores.least_pressured_group,
        "ranking_high_to_low": ">".join(scores.ranking.order),
        "median_group": scores.ranking.median_group,
        "top_two_margin_points": scores.ranking.top_two_margin,
        "top_two_display_tie": scores.ranking.top_two_display_tie,
        "top_two_margin_rounds_to_zero": scores.ranking.top_two_margin_rounds_to_zero,
        "rendered_dmi_by_group": {
            g: DisplayRule().render(scores.dmi[g]) for g in GROUP_IDS
        },
        "numerical_ties": [list(t) for t in scores.ranking.numerical_ties],
        "display_ties": [list(t) for t in scores.ranking.display_ties],
        "min_pairwise_margin_points": scores.ranking.min_margin,
    }
    if detail == "full":
        payload["inflation_by_group"] = dict(scores.inflation)
        payload["contributions"] = {
            g: dict(v) for g, v in scores.contributions.items()
        }
        payload["rendered_dmi_by_group"] = payload.pop("rendered_dmi_by_group")
    else:
        payload.pop("rendered_dmi_by_group", None)
    return payload


# ---------------------------------------------------------------------------
# the 19 manifest cases
# ---------------------------------------------------------------------------


def run_case_audit(
    snapshot: Snapshot,
    vectors: Mapping[str, WeightVector],
    rule: DisplayRule,
) -> Dict[str, object]:
    """The manifest population: every release × specification, all three vectors."""
    cases = build_case_population(snapshot)
    reference_series = load_reference_series(snapshot.root)
    series_catalog = load_series_catalog(snapshot.root)
    results: List[CaseResult] = []
    for case in cases:
        result = analyse_case(
            snapshot, case.artifact, vectors, case_id=case.case_id, rule=rule
        )
        attach_vintage_residual(result, snapshot, case.artifact, vectors, rule)
        assess_input_category(result, reference_series, series_catalog)
        result.notes.append(
            f"manifest release {case.release_id} ({case.status}, methodology "
            f"{case.methodology_version}, published {case.published_at})"
        )
        results.append(result)

    payload: Dict[str, object] = {
        "population_source": "data/outputs/releases.json",
        "population_rule": (
            "every release in the manifest, crossed with the specifications "
            "that release declares in spec_urls, joined to its artifact on "
            "release id, reference period and specification. A filename glob "
            "over data/outputs is not the population: at this snapshot it "
            "matches 31 files, 12 of which were never manifest releases."
        ),
        "case_count": len(results),
        "distinct_months": sorted({r.reference_period for r in results}),
        "quintile_scores": len(results) * len(GROUP_IDS),
        "by_specification": {
            spec: sorted(r.case_id for r in results if r.spec_id == spec)
            for spec in sorted({r.spec_id for r in results})
        },
        "by_evidence_basis": {
            basis: sorted(r.case_id for r in results if r.evidence_basis == basis)
            for basis in sorted({r.evidence_basis for r in results})
        },
        "max_P_recovery_error_points": max(
            (r.p_recovery_max_error for r in results
             if r.p_recovery_max_error is not None),
            default=None,
        ),
        "cases": [_case_payload(r) for r in results],
    }
    payload["extrema"] = _extrema(results)
    payload["ordering"] = _ordering_findings(results)
    payload["specification_identity"] = _specification_identity(results)
    payload["category_attribution"] = _category_attribution(results, vectors)
    return payload


def _case_payload(result: CaseResult, *, detail: str = "full") -> Dict[str, object]:
    out: Dict[str, object] = {
        "case_id": result.case_id,
        "reference_period": result.reference_period,
        "comparison_period": result.comparison_period,
        "specification": result.spec_id,
        "specification_source": result.spec_id_source,
        "artifact_generation": result.generation,
        "artifact": result.artifact_path,
        "artifact_sha256": result.artifact_sha256,
        "contributions_field": result.contributions_field,
        "slack_measure": result.slack_measure,
        "slack": result.slack,
        "alpha": result.alpha,
        "scale_factor": result.scale_factor,
        "weights_year": result.weights_year,
        "evidence_basis": result.evidence_basis,
        "label_suffix": result.label_suffix,
        "published_summary": result.published_summary,
        "relatives_provenance": result.relatives_provenance,
        "max_P_recovery_error_points": result.p_recovery_max_error,
        "input_category": result.input_category,
        "computation_reproducible": result.evidence_basis in (
            "direct_replay", "contribution_inversion"),
        "notes": list(result.notes),
    }
    if detail == "full":
        out["category_log_relatives"] = dict(result.log_relatives)
        out["paths_attempted"] = {
            name: {k: v for k, v in verdict.items() if k != "log_relatives"}
            for name, verdict in result.paths_attempted.items()
        }
    else:
        out["paths_attempted"] = {
            name: {k: verdict.get(k) for k in (
                "path", "status", "detail", "slack_corroboration",
                "slack_corroboration_detail", "slack_inputs",
                "matched_input_replay", "matched_input_detail",
            ) if k in verdict}
            for name, verdict in result.paths_attempted.items()
        }
    if result.scores:
        out["scores"] = {vid: _scores_payload(result.scores[vid], detail=detail)
                         for vid in VECTOR_IDS}
        comparisons = {
            name: changes(result.scores[before], result.scores[after])
            for name, before, after in COMPARISONS
        }
        identity = _additive_identity(comparisons)
        if detail != "full":
            # Δdmi equals Δπ exactly when slack is held fixed, so the
            # inflation block would repeat the DMI block number for number,
            # and the slack delta is zero by construction.
            for block in comparisons.values():
                block.pop("inflation_by_group", None)
                block.pop("slack", None)
            identity.pop("per_scalar_abs_residual_points", None)
        out["comparisons"] = comparisons
        out["additive_identity"] = identity
    else:
        out["scores"] = {"P": None, "C": None, "A": None}
        out["comparisons"] = None
        out["additive_identity"] = None
    if result.vintage_residual is not None:
        out["separate_vintage_reconstruction"] = result.vintage_residual
    return out


def _additive_identity(comparisons: Mapping[str, Mapping]) -> Dict[str, object]:
    """``(C − P) + (A − C) == (A − P)`` for every scalar, at source precision."""
    worst = 0.0
    detail: Dict[str, float] = {}
    for key in SUMMARY_KEYS + ("slack",):
        lhs = comparisons["C_minus_P"][key] + comparisons["A_minus_C"][key]
        rhs = comparisons["A_minus_P"][key]
        detail[key] = abs(lhs - rhs)
        worst = max(worst, detail[key])
    for group in GROUP_IDS:
        for block in ("dmi_by_group", "inflation_by_group"):
            lhs = (comparisons["C_minus_P"][block][group]
                   + comparisons["A_minus_C"][block][group])
            rhs = comparisons["A_minus_P"][block][group]
            detail[f"{block}.{group}"] = abs(lhs - rhs)
            worst = max(worst, detail[f"{block}.{group}"])
    return {
        "max_abs_residual_points": worst,
        "tolerance_points": POINT_TOLERANCE,
        "holds": worst <= POINT_TOLERANCE,
        "per_scalar_abs_residual_points": detail,
    }


def _extrema(results: Sequence[CaseResult]) -> Dict[str, object]:
    """The largest absolute movement of each scalar under each comparison.

    Every extremum is reported with its month, specification, signed change and
    every tied case, so a maximum quoted without its location cannot be
    reproduced from this output by accident.
    """
    out: Dict[str, object] = {}
    scored = [r for r in results if r.scores]
    for name, before, after in COMPARISONS:
        per_metric: Dict[str, object] = {}
        for key in SUMMARY_KEYS:
            rows = []
            for r in scored:
                delta = changes(r.scores[before], r.scores[after])[key]
                rows.append((abs(delta), delta, r.case_id, r.reference_period, r.spec_id))
            if not rows:
                continue
            peak = max(row[0] for row in rows)
            tied = [row for row in rows if row[0] == peak]
            # A baseline case and its Slack Plus twin carry the same movement
            # but can differ in the last bits, so an exact-equality tie test
            # alone would name only one of a pair. Both are reported.
            near = [row for row in rows
                    if row[0] != peak and abs(row[0] - peak) <= POINT_TOLERANCE]
            per_metric[key] = {
                "metric_label": SUMMARY_LABELS[key],
                "max_abs_change_points": peak,
                "at": [
                    {
                        "case_id": row[2],
                        "reference_period": row[3],
                        "specification": row[4],
                        "signed_change_points": row[1],
                    }
                    for row in sorted(tied, key=lambda row: row[2])
                ],
                "tied_case_count": len(tied),
                "near_tied_within_tolerance": [
                    {
                        "case_id": row[2],
                        "reference_period": row[3],
                        "specification": row[4],
                        "signed_change_points": row[1],
                        "abs_difference_from_peak_points": abs(row[0] - peak),
                    }
                    for row in sorted(near, key=lambda row: row[2])
                ],
            }
        out[name] = per_metric
    return out


def _ordering_findings(results: Sequence[CaseResult]) -> Dict[str, object]:
    """What "no ordering change" means, resolved into five distinct questions."""
    scored = [r for r in results if r.scores]
    out: Dict[str, object] = {
        "definitions": {
            "full_ranking": "the order of all five quintiles, highest DMI first",
            "median_group": "which quintile holds the median score",
            "highest_group": "which quintile is the most pressured",
            "lowest_group": "which quintile is the least pressured",
            "q1_vs_q5": "the sign of Tilt (Q1 − Q5)",
            "numerical_tie": "two quintiles equal as IEEE-754 doubles",
            "display_tie": (
                "two quintiles that differ numerically but render identically "
                "at two decimals, the published rule"
            ),
        }
    }
    for name, before, after in COMPARISONS:
        rows = []
        for r in scored:
            delta = changes(r.scores[before], r.scores[after])
            rows.append({
                "case_id": r.case_id,
                "reference_period": r.reference_period,
                "specification": r.spec_id,
                "full_ranking_changed": delta["full_ranking_changed"],
                "full_ranking_transition": delta["full_ranking_transition"],
                "highest_group_changed": delta["most_pressured_group_changed"],
                "highest_group_transition": delta["most_pressured_group_transition"],
                "lowest_group_changed": delta["least_pressured_group_changed"],
                "lowest_group_transition": delta["least_pressured_group_transition"],
                "median_group_changed": delta["median_group_changed"],
                "median_group_transition": delta["median_group_transition"],
                "tilt_sign_changed": delta["tilt_sign_changed"],
                "tilt_signs": delta["tilt_signs"],
                "tilt_change_points": delta["income_pressure_tilt"],
                "tilt_changed_numerically": delta["income_pressure_tilt"] != 0.0,
                "min_margin_before_points": r.scores[before].ranking.min_margin,
                "min_margin_after_points": r.scores[after].ranking.min_margin,
                "display_ties_before": [list(t) for t in r.scores[before].ranking.display_ties],
                "display_ties_after": [list(t) for t in r.scores[after].ranking.display_ties],
                "numerical_ties_before": [list(t) for t in r.scores[before].ranking.numerical_ties],
                "numerical_ties_after": [list(t) for t in r.scores[after].ranking.numerical_ties],
            })
        out[name] = {
            "cases": rows,
            "full_ranking_changed_cases": sorted(
                row["case_id"] for row in rows if row["full_ranking_changed"]
            ),
            "full_ranking_changed_months": sorted({
                row["reference_period"] for row in rows if row["full_ranking_changed"]
            }),
            "highest_group_changed_cases": sorted(
                row["case_id"] for row in rows if row["highest_group_changed"]
            ),
            "highest_group_changed_months": sorted({
                row["reference_period"] for row in rows if row["highest_group_changed"]
            }),
            "median_group_changed_cases": sorted(
                row["case_id"] for row in rows if row["median_group_changed"]
            ),
            "median_group_changed_months": sorted({
                row["reference_period"] for row in rows if row["median_group_changed"]
            }),
            "tilt_sign_changed_cases": sorted(
                row["case_id"] for row in rows if row["tilt_sign_changed"]
            ),
            "tilt_changed_numerically_in_all_cases": all(
                row["tilt_changed_numerically"] for row in rows
            ),
            "cases_with_unchanged_tilt": sorted(
                row["case_id"] for row in rows if not row["tilt_changed_numerically"]
            ),
        }
    return out


def _specification_identity(results: Sequence[CaseResult]) -> Dict[str, object]:
    """Prove that the weight impact is identical across specifications.

    Slack is national and enters every quintile equally, so changing it shifts
    all five DMI values by the same amount. The argmax, argmin and median group
    are therefore unchanged, and so is every *difference* between vectors. A
    Slack Plus case and its baseline twin must show the same Median, Stress,
    Spread and Tilt movement, to double precision. This is checked rather than
    asserted, because it is what lets Slack Plus coverage be reported without
    reconstructing a U-6 history.
    """
    scored = {r.case_id: r for r in results if r.scores}
    pairs: List[dict] = []
    worst = 0.0
    for case_id, baseline in sorted(scored.items()):
        if baseline.spec_id != "baseline":
            continue
        twin_id = f"{baseline.reference_period}|slack_plus"
        twin = scored.get(twin_id)
        if twin is None:
            continue
        per_comparison: Dict[str, float] = {}
        for name, before, after in COMPARISONS:
            a = changes(baseline.scores[before], baseline.scores[after])
            b = changes(twin.scores[before], twin.scores[after])
            diff = max(abs(a[key] - b[key]) for key in SUMMARY_KEYS)
            per_comparison[name] = diff
            worst = max(worst, diff)
        pairs.append({
            "reference_period": baseline.reference_period,
            "baseline_case": baseline.case_id,
            "slack_plus_case": twin_id,
            "baseline_slack": baseline.slack,
            "slack_plus_slack": twin.slack,
            "max_abs_difference_in_movement_points": per_comparison,
        })
    return {
        "claim": (
            "for a given month, the Median, Stress, Spread and Tilt movement "
            "from one weight vector to another is identical under baseline and "
            "Slack Plus, because national slack shifts all five quintiles "
            "equally and so cancels in every difference"
        ),
        "pairs_tested": len(pairs),
        "max_abs_difference_points": worst,
        "tolerance_points": POINT_TOLERANCE,
        "holds": worst <= POINT_TOLERANCE,
        "pairs": pairs,
    }


def _attribution_cases(results: Sequence[CaseResult]) -> List[str]:
    """Which cases get the full eight-category decomposition.

    The brief asks for it "at least for the largest effects and the
    September-November example". That is exactly this set: every case holding
    an extremum of any of the four scalars under any of the three comparisons,
    plus September and November 2026 under both specifications. Running it over
    all 208 scored cases would add about 350 KB of derived numbers that repeat
    what the weight deltas and the relatives already determine.
    """
    wanted = {
        f"{period}|{spec}"
        for period in ("2026-09", "2026-11")
        for spec in ("baseline", "slack_plus")
    }
    scored = [r for r in results if r.scores]
    for name, before, after in COMPARISONS:
        for key in SUMMARY_KEYS:
            peak = max(
                (abs(changes(r.scores[before], r.scores[after])[key]) for r in scored),
                default=0.0,
            )
            for r in scored:
                if abs(changes(r.scores[before], r.scores[after])[key]) >= peak:
                    wanted.add(r.case_id)
    available = {r.case_id for r in scored}
    return sorted(wanted & available)


def _category_attribution(
    results: Sequence[CaseResult],
    vectors: Mapping[str, WeightVector],
) -> Dict[str, object]:
    """How the eight individual weight changes account for the inflation change.

    In weighted log space the account is exact and additive::

        L_g(after) − L_g(before) = Σ_c [w_after(g,c) − w_before(g,c)] · ln(rel_c)

    and the inflation difference in points is the nonlinear image of that::

        π(after) − π(before) = 100 · [exp(L_after) − exp(L_before)]

    The two are reported side by side with the reconciliation between them,
    rather than adding percentage-point contributions across the exponential as
    if it were linear.
    """
    selected = _attribution_cases(results)
    out: Dict[str, object] = {
        "method": (
            "exact decomposition in weighted log space, with the nonlinear "
            "step to points reported separately and reconciled"
        ),
        "selection_rule": (
            "every case holding an extremum of Median, Stress, Spread or Tilt "
            "under any of the three comparisons, plus September and November "
            "2026 under both specifications"
        ),
        "selected_cases": selected,
        "cases": {},
    }
    for result in results:
        if not result.scores or result.case_id not in selected:
            continue
        per_case: Dict[str, object] = {}
        for name, before, after in COMPARISONS:
            per_group: Dict[str, object] = {}
            for group in GROUP_IDS:
                terms = {
                    c: (vectors[after].weight(group, c) - vectors[before].weight(group, c))
                       * result.log_relatives[c]
                    for c in CATEGORY_IDS
                }
                log_delta = math.fsum(terms.values())
                l_before = math.fsum(
                    vectors[before].weight(group, c) * result.log_relatives[c]
                    for c in CATEGORY_IDS
                )
                l_after = math.fsum(
                    vectors[after].weight(group, c) * result.log_relatives[c]
                    for c in CATEGORY_IDS
                )
                points = 100.0 * (math.exp(l_after) - math.exp(l_before))
                observed = (result.scores[after].inflation[group]
                            - result.scores[before].inflation[group])
                per_group[group] = {
                    "log_space_terms": terms,
                    "log_space_total": log_delta,
                    "log_space_residual": abs(log_delta - (l_after - l_before)),
                    "weight_deltas": {
                        c: vectors[after].weight(group, c) - vectors[before].weight(group, c)
                        for c in CATEGORY_IDS
                    },
                    "inflation_change_points": points,
                    "observed_inflation_change_points": observed,
                    "nonlinear_reconciliation_residual_points": abs(points - observed),
                    "largest_terms": [
                        {"category_id": c, "log_space_term": terms[c]}
                        for c in sorted(terms, key=lambda c: -abs(terms[c]))[:3]
                    ],
                }
            per_case[name] = per_group
        out["cases"][result.case_id] = per_case
    return out


# ---------------------------------------------------------------------------
# the whole published calendar
# ---------------------------------------------------------------------------


def _gap_registry(snapshot: Snapshot) -> Dict[str, dict]:
    doc = snapshot.read_json("registry/unavailable_periods.json")
    if not isinstance(doc, dict) or not isinstance(doc.get("periods"), list):
        raise StudyError("registry/unavailable_periods.json is not a gap registry")
    out: Dict[str, dict] = {}
    for entry in doc["periods"]:
        release_id = entry.get("release_id")
        if not isinstance(release_id, str):
            raise StudyError(f"gap registry entry has no release_id: {entry!r}")
        if release_id in out:
            raise StudyError(f"gap registry lists {release_id} more than once")
        out[release_id] = {
            "release_id": release_id,
            "reason": entry.get("reason"),
            "detail": entry.get("detail"),
            "approved_in": entry.get("approved_in"),
            "source_count": len(entry.get("sources") or ()),
        }
    return out


def worst_reconciliation_discrepancy(
    artifact: ReleaseArtifact, series: PublishedSeries
) -> Optional[dict]:
    """Name the single field on which an artifact most disagrees with the series.

    ``reconcile`` records only the magnitude, which is enough to decide
    whether an artifact reconciles but not enough to say what is wrong with
    one that does not. A refusal has to name the field, so this walks the same
    comparison again and keeps the worst offender.
    """
    keys = [(artifact.reference_period, g) for g in GROUP_IDS]
    if any(k not in series.rows for k in keys):
        return None
    worst: Optional[dict] = None
    for group in GROUP_IDS:
        row = series.rows[(artifact.reference_period, group)]
        for field_name, published, found in (
            ("dmi", float(row["dmi"]), artifact.dmi[group]),
            ("inflation", float(row["inflation"]), artifact.inflation[group]),
            ("slack", float(row["slack"]), artifact.slack),
        ):
            difference = abs(published - found)
            if worst is None or difference > worst["difference_points"]:
                worst = {
                    "group_id": group,
                    "field": field_name,
                    "published": published,
                    "in_artifact": found,
                    "difference_points": difference,
                }
    return worst


def run_history(
    snapshot: Snapshot,
    vectors: Mapping[str, WeightVector],
    rule: DisplayRule,
    case_ids_in_audit: Sequence[str],
) -> Dict[str, object]:
    """Every calendar slot the published series defines, classified and scored.

    The 19 manifest cases are analysed again here on the same evidence, but
    they are flagged ``also_in_case_audit`` and the baseline months are never
    counted twice in a historical aggregate.
    """
    series = load_series(snapshot)
    artifacts = discover_artifacts(snapshot)
    gaps = _gap_registry(snapshot)
    audit_ids = set(case_ids_in_audit)
    reference_series = load_reference_series(snapshot.root)
    series_catalog = load_series_catalog(snapshot.root)

    by_period_baseline: Dict[str, List[ReleaseArtifact]] = {}
    slack_plus: Dict[str, ReleaseArtifact] = {}
    for artifact in artifacts:
        if artifact.spec_id == "baseline":
            by_period_baseline.setdefault(artifact.reference_period, []).append(artifact)
        else:
            if artifact.reference_period in slack_plus:
                raise StudyError(
                    f"two slack_plus artifacts for {artifact.reference_period}"
                )
            slack_plus[artifact.reference_period] = artifact

    slots: List[dict] = []
    results: Dict[str, CaseResult] = {}
    duplicates: List[dict] = []

    for period in series.calendar:
        if period not in set(series.observed):
            entry = gaps.get(period)
            if entry is None:
                raise StudyError(
                    f"{period} has no published observation and is not a "
                    "reviewed unavailable period; a silently missing month is "
                    "not an acceptable result"
                )
            slots.append({
                "reference_period": period,
                "evidence_basis": "calendar_gap",
                "observed": False,
                "reviewed_reason": entry["reason"],
                "reviewed_detail": entry["detail"],
                "approved_in": entry["approved_in"],
                "source_count": entry["source_count"],
                "scores": None,
                "comparisons": None,
                "note": (
                    "calendar slot only: no observation, no comparison and no "
                    "synthetic value under any vector"
                ),
            })
            continue

        candidates = by_period_baseline.get(period, [])
        reconciling = [a for a in candidates if a.reconciles_with_series]
        others = [a for a in candidates if not a.reconciles_with_series]
        if len(reconciling) > 1:
            # Two authorities for one month is a contradiction in the snapshot,
            # not a gap in it. It stays an error: picking one would be a
            # choice the evidence does not support.
            raise StudyError(
                f"{period} has {len(reconciling)} baseline artifacts that both "
                f"reconcile with the published series "
                f"({', '.join(a.relative_path for a in reconciling)}); exactly "
                f"one is required, and choosing between them is not this "
                f"study's to decide"
            )
        if candidates and not reconciling:
            # A record that is present but disagrees with the published series
            # is a contradiction, not a gap. Reporting it as absent evidence
            # would be a false statement about a file that is right there, so
            # this refuses and names what disagrees.
            detail = []
            for found in candidates:
                worst = worst_reconciliation_discrepancy(found, series)
                if worst is None:
                    detail.append(
                        f"{found.relative_path} (sha256 {found.sha256}) covers "
                        f"no published row for {period}"
                    )
                    continue
                detail.append(
                    f"{found.relative_path} (sha256 {found.sha256}) differs "
                    f"from the published series at {worst['group_id']}."
                    f"{worst['field']}: published {worst['published']!r}, "
                    f"artifact {worst['in_artifact']!r}, max absolute "
                    f"difference {worst['difference_points']:.6e} points "
                    f"against a tolerance of {RECONCILE_TOLERANCE:.0e}"
                )
            raise StudyError(
                f"{period} has {len(candidates)} baseline artifact(s) present "
                f"and none reconciles with the published series, so the "
                f"evidence is contradictory rather than absent: "
                + "; ".join(detail)
                + ". A present record is never reported as missing, and this "
                "study does not choose which of a published row and its own "
                "artifact is wrong"
            )
        if not reconciling:
            # Absent evidence is not a contradiction. The published rows are
            # still there, so P is preserved exactly as published; what cannot
            # be done is recover the category relatives, so C, A and every
            # difference stay null. The calendar slot is kept, and because the
            # aggregates select on evidence basis the denominators adjust by
            # themselves.
            observed_p = {
                g: float(series.rows[(period, g)]["dmi"]) for g in GROUP_IDS
            }
            slots.append({
                "reference_period": period,
                "evidence_basis": "artifact_unavailable",
                "observed": True,
                "also_in_case_audit": f"{period}|baseline" in audit_ids,
                "specification": "baseline",
                "artifact": None,
                "artifact_sha256": None,
                "artifact_generation": None,
                "contributions_field": None,
                "weights_vintage_declared": None,
                "weights_vintage_verified": "unverified",
                "weights_vintage_verification": "artifact_unavailable",
                "max_P_recovery_error_points": None,
                "duplicate_artifacts": [a.relative_path for a in others],
                "published_P_dmi_by_group": observed_p,
                "published_P_slack": float(series.rows[(period, GROUP_IDS[0])]["slack"]),
                "scores": None,
                "comparisons": None,
                "paths_attempted": {},
                "relatives_provenance": None,
                "input_category": {
                    "category_id": "CPI_OTHER",
                    "status": "not_assessed",
                    "detail": "no artifact, so no as-used relative to assess",
                },
                "notes": [
                    "no release artifact for this published month is present in "
                    "the snapshot. The five published P observations are "
                    "preserved exactly as published and reported above; the "
                    "category relatives cannot be recovered, so C, A and every "
                    "difference are null rather than estimated.",
                ],
                "note": (
                    "observed month with absent artifact evidence: P preserved, "
                    "candidates null, calendar slot retained, excluded from "
                    "every aggregate"
                ),
            })
            continue
        artifact = reconciling[0]
        for extra in others:
            duplicates.append({
                "reference_period": period,
                "relative_path": extra.relative_path,
                "sha256": extra.sha256,
                "location": extra.location,
                "generation": extra.generation,
                "max_abs_difference_from_series_points": extra.reconciliation_max_error,
                "verdict": (
                    "a second artifact for this period that does not reconcile "
                    "with the published series; recorded as a separate-vintage "
                    "artifact, neither preferred nor discarded"
                ),
            })

        case_id = f"{period}|baseline"
        result = analyse_case(
            snapshot, artifact, vectors, case_id=case_id, rule=rule
        )
        attach_vintage_residual(result, snapshot, artifact, vectors, rule)
        assess_input_category(result, reference_series, series_catalog)
        results[case_id] = result
        slot = {
            "reference_period": period,
            "observed": True,
            "also_in_case_audit": case_id in audit_ids,
            "weights_vintage_declared": artifact.weights_year,
            "weights_vintage_verified": None,
            "duplicate_artifacts": [
                d["relative_path"] for d in duplicates if d["reference_period"] == period
            ],
        }
        slot.update(_case_payload(result, detail="compact"))
        slots.append(slot)

    # Confirm every observed row's declared weights vintage, and verify the
    # underlying vector where the evidence allows. Metadata alone proves
    # nothing: the proof is that recomputing with P reproduces the published
    # numbers, which analyse_case has already required.
    for slot in slots:
        if not slot.get("observed"):
            continue
        period = slot["reference_period"]
        declared = slot["weights_vintage_declared"]
        if slot["evidence_basis"] == "artifact_unavailable":
            pass
        elif declared != 2023:
            raise StudyError(
                f"{period} declares weights_year {declared!r}; "
                "the study's three vectors are all 2023 vintages"
            )

        # Probe 1. The artifact declares a vintage and so does every published
        # row, and PR #51 checked only the artifact. A single series row
        # changed to 2024 passed, and the study still reported the month as
        # "verified". The two are separate statements about the same month and
        # both have to hold.
        row_years = {
            g: series.rows[(period, g)].get("weights_vintage") for g in GROUP_IDS
        }
        disagreeing = {g: y for g, y in row_years.items() if y != 2023}
        if disagreeing:
            raise StudyError(
                f"{period}: the published series declares weights_vintage "
                f"{sorted(set(disagreeing.values()))} for "
                f"{sorted(disagreeing)}; the study's three vectors are all "
                f"2023 vintages, and a declared year is not coerced"
            )
        if declared is not None and any(y != declared for y in row_years.values()):
            raise StudyError(
                f"{period}: its artifact declares weights_year {declared!r} "
                f"and its published rows declare {sorted(set(row_years.values()))}"
            )
        slot["weights_vintage_rows_checked"] = len(row_years)

        # Two statements, kept apart. The verdict is a stable token; the number
        # is its own field. Formatting a float into committed output made the
        # file depend on the machine that produced it, which the independent
        # review saw as changed residual strings across platforms.
        evidenced = slot["evidence_basis"] in ("direct_replay", "contribution_inversion")
        if slot["evidence_basis"] != "artifact_unavailable":
            slot["weights_vintage_verification"] = (
                "verified" if evidenced else "unverified"
            )
        slot["weights_vintage_verified"] = (
            "verified: recomputing with the 2023 published vector P reproduces "
            "the published inflation and DMI within the point tolerance"
            if evidenced else "unverified"
        )
        slot["weights_vintage_verification_detail"] = {
            "declared_by_artifact": declared,
            "declared_by_published_rows": sorted(set(row_years.values())),
            "rows_checked": len(row_years),
            "recomputation_reproduces_published_P": evidenced,
            "max_P_recovery_error_points": slot["max_P_recovery_error_points"],
            "point_tolerance": POINT_TOLERANCE,
        }

    observed_slots = [s for s in slots if s.get("observed")]
    gap_slots = [s for s in slots if not s.get("observed")]
    by_basis: Dict[str, List[str]] = {}
    for slot in slots:
        by_basis.setdefault(slot["evidence_basis"], []).append(slot["reference_period"])

    payload: Dict[str, object] = {
        "calendar_source": "data/outputs/published/dmi_timeseries.json",
        "calendar_sha256": series.sha256,
        "start_period": series.start_period,
        "end_period": series.end_period,
        "calendar_month_count": len(series.calendar),
        "observed_month_count": len(observed_slots),
        "gap_month_count": len(gap_slots),
        "published_row_count": series.declared_count,
        "reconstructed_row_count": len(observed_slots) * len(GROUP_IDS),
        "by_evidence_basis": {k: sorted(v) for k, v in sorted(by_basis.items())},
        "by_evidence_basis_counts": {k: len(v) for k, v in sorted(by_basis.items())},
        "duplicate_or_variant_artifacts": duplicates,
        "months": slots,
    }
    payload["slack_plus_coverage"] = _slack_plus_coverage(
        snapshot, series, slack_plus, results, vectors, rule
    )
    payload["impact"] = _history_impact(slots)
    payload["monthly_changes"] = _monthly_changes(slots, series, gaps)
    payload["category_attribution"] = history_category_attribution(
        results, vectors, slots
    )
    payload["input_category_comparison"] = run_category_comparison(
        snapshot, vectors, results, series, duplicates
    )
    payload["input_category_summary"] = _input_category_summary(slots)
    return payload


def _input_category_summary(slots: Sequence[Mapping]) -> Dict[str, object]:
    """The two judgments, side by side, counted separately.

    PR #51 reported 15 direct replays as 15 months whose inputs were matched.
    They are not the same claim and this keeps the counts apart.
    """
    reproducible = [s for s in slots if s.get("observed")
                    and s["evidence_basis"] in ("direct_replay",
                                                "contribution_inversion")]
    by_status: Dict[str, List[str]] = {}
    for slot in slots:
        info = slot.get("input_category")
        if slot.get("observed") and info:
            by_status.setdefault(str(info["status"]), []).append(
                slot["reference_period"]
            )
    direct = [s for s in slots if s["evidence_basis"] == "direct_replay"]
    by_corroboration: Dict[str, List[str]] = {}
    for slot in direct:
        attempted = (slot.get("paths_attempted") or {}).get("direct_replay") or {}
        by_corroboration.setdefault(
            str(attempted.get("slack_corroboration", "not_recorded")), []
        ).append(slot["reference_period"])
    fully_matched = [
        s["reference_period"] for s in direct
        if ((s.get("paths_attempted") or {}).get("direct_replay") or {})
        .get("matched_input_replay") is True
    ]
    return {
        "judgment_1_computation_reproducible": {
            "what_it_asks": (
                "does recomputing from the inputs the document was built on "
                "reproduce its published numbers?"
            ),
            "month_count": len(reproducible),
        },
        "judgment_2_input_category_verified": {
            "what_it_asks": (
                "are those inputs the series registry/series_catalog_v0_1.json "
                "says the category is?"
            ),
            "by_status_counts": {k: len(v) for k, v in sorted(by_status.items())},
            "by_status": {k: sorted(v) for k, v in sorted(by_status.items())},
        },
        "direct_replays": {
            "count": len(direct),
            "price_inputs_matched": len(direct),
            "slack_corroboration_counts": {
                k: len(v) for k, v in sorted(by_corroboration.items())
            },
            "slack_corroboration": {
                k: sorted(v) for k, v in sorted(by_corroboration.items())
            },
            "fully_matched_input_replays": sorted(fully_matched),
            "fully_matched_input_replay_count": len(fully_matched),
            "correction": (
                "PR #51 reported every direct replay as a matched-input "
                "replay. A direct replay establishes that the published "
                "prices reproduce. Whether the slack was corroborated, and "
                "whether the price inputs are the intended category, are "
                "separate questions with their own answers above, and a "
                "reproduction under a substituted series certifies neither."
            ),
        },
    }


def _slack_plus_coverage(
    snapshot: Snapshot,
    series: PublishedSeries,
    slack_plus: Mapping[str, ReleaseArtifact],
    baseline_results: Mapping[str, CaseResult],
    vectors: Mapping[str, WeightVector],
    rule: DisplayRule,
) -> Dict[str, object]:
    """Slack Plus coverage, reported on its own denominator.

    No U-6 history is manufactured. A month is a Slack Plus case only when a
    published slack_plus artifact exists for it. Preserved U-6 readings that
    have no published release are listed as inputs available without a
    published case, and nothing is computed from them.
    """
    u6_inputs: Dict[str, List[dict]] = {}
    for source in snapshot.slack_sources:
        if source.measure != "u6":
            continue
        for period, value in source.values.items():
            u6_inputs.setdefault(period, []).append(
                {"source": source.name, "value": value}
            )
    published = sorted(slack_plus)
    unpublished = sorted(p for p in u6_inputs if p not in slack_plus)
    return {
        "published_case_months": published,
        "published_case_count": len(published),
        "published_case_range": (
            [published[0], published[-1]] if published else []
        ),
        "baseline_month_count": len(series.observed),
        "coverage_of_observed_calendar": (
            f"{len(published)} of {len(series.observed)} observed months"
        ),
        "u6_inputs_without_a_published_release": [
            {"reference_period": p, "readings": u6_inputs[p]} for p in unpublished
        ],
        "policy": (
            "Slack Plus coverage is reported separately and is not extended "
            "backwards. A preserved U-6 reading is an input, not a release; "
            "computing a Slack Plus score for a month that has no published "
            "slack_plus artifact would invent an observation."
        ),
        "why_no_separate_impact_estimate": (
            "national slack shifts all five quintiles equally, so the Median, "
            "Stress, Spread and Tilt movement between any two weight vectors is "
            "identical under both specifications for a given month. The "
            "case audit proves this on all eight published pairs; the Slack "
            "Plus impact therefore adds no independent information about the "
            "weight correction beyond its own DMI levels."
        ),
    }


def _history_impact(slots: Sequence[Mapping]) -> Dict[str, object]:
    """Signed and absolute movement over the comparable baseline months.

    Only same-input cases enter: a slot whose evidence basis is
    ``separate_vintage``, ``insufficient`` or ``calendar_gap`` is excluded and
    counted, so every denominator is visible.
    """
    comparable = [
        s for s in slots
        if s.get("observed")
        and s["evidence_basis"] in ("direct_replay", "contribution_inversion")
        and s.get("comparisons")
    ]
    excluded = [
        {"reference_period": s["reference_period"], "evidence_basis": s["evidence_basis"]}
        for s in slots
        if not (s.get("observed") and s["evidence_basis"] in
                ("direct_replay", "contribution_inversion") and s.get("comparisons"))
    ]
    out: Dict[str, object] = {
        "comparable_month_count": len(comparable),
        "comparable_period_range": (
            [comparable[0]["reference_period"], comparable[-1]["reference_period"]]
            if comparable else []
        ),
        "excluded_months": excluded,
        "specification": "baseline",
    }
    for name, _, _ in COMPARISONS:
        per_metric: Dict[str, object] = {}
        for key in SUMMARY_KEYS:
            values = [s["comparisons"][name][key] for s in comparable]
            if not values:
                continue
            ordered = sorted(values)
            n = len(ordered)
            median = (ordered[n // 2] if n % 2
                      else (ordered[n // 2 - 1] + ordered[n // 2]) / 2.0)
            peak = max(values, key=abs)
            at = [s["reference_period"] for s in comparable
                  if s["comparisons"][name][key] == peak]
            per_metric[key] = {
                "metric_label": SUMMARY_LABELS[key],
                "signed_mean_points": math.fsum(values) / n,
                "median_change_points": median,
                "mean_absolute_movement_points": math.fsum(abs(v) for v in values) / n,
                "largest_absolute_change_points": abs(peak),
                "largest_absolute_change_signed_points": peak,
                "largest_absolute_change_months": sorted(at),
                "months_increased": sum(1 for v in values if v > 0),
                "months_decreased": sum(1 for v in values if v < 0),
                "months_unchanged": sum(1 for v in values if v == 0),
            }
        quintile: Dict[str, object] = {}
        for group in GROUP_IDS:
            values = [s["comparisons"][name]["dmi_by_group"][group] for s in comparable]
            quintile[group] = {
                "signed_mean_points": math.fsum(values) / len(values),
                "mean_absolute_movement_points": math.fsum(abs(v) for v in values) / len(values),
                "largest_absolute_change_points": max(abs(v) for v in values),
            }
        rank_changed = [s["reference_period"] for s in comparable
                        if s["comparisons"][name]["full_ranking_changed"]]
        high_changed = [s["reference_period"] for s in comparable
                        if s["comparisons"][name]["most_pressured_group_changed"]]
        tilt_flipped = [s["reference_period"] for s in comparable
                        if s["comparisons"][name]["tilt_sign_changed"]]
        out[name] = {
            "summary_metrics": per_metric,
            "by_quintile_dmi": quintile,
            "full_ranking_changed_months": rank_changed,
            "full_ranking_changed_count": len(rank_changed),
            "most_pressured_group_changed_months": high_changed,
            "most_pressured_group_changed_count": len(high_changed),
            "tilt_sign_changed_months": tilt_flipped,
            "tilt_sign_changed_count": len(tilt_flipped),
        }
    return out


def _monthly_changes(
    slots: Sequence[Mapping],
    series: PublishedSeries,
    gaps: Mapping[str, dict],
) -> Dict[str, object]:
    """Month-over-month DMI Median change, adjacent observed months only.

    A gap is not bridged silently. Where the two months either side of a
    reviewed unavailable period are compared, the comparison is labelled
    nonconsecutive and carries the elapsed-month count, following the
    convention ``releases.json`` already uses for 2026-11 against 2026-09.
    """
    observed = [
        s for s in slots if s.get("observed") and has_candidate_scores(s)
    ]
    unscored = [
        {"reference_period": s["reference_period"],
         "evidence_basis": s["evidence_basis"],
         "reason": "no path recovered this month's category relatives"}
        for s in slots
        if s.get("observed") and not has_candidate_scores(s)
    ]
    rows: List[dict] = []
    for previous, current in zip(observed, observed[1:]):
        elapsed = (
            (int(current["reference_period"][:4]) * 12 + int(current["reference_period"][5:]))
            - (int(previous["reference_period"][:4]) * 12 + int(previous["reference_period"][5:]))
        )
        bridged = [
            m for m in series.calendar
            if previous["reference_period"] < m < current["reference_period"]
        ]
        row = {
            "from_period": previous["reference_period"],
            "to_period": current["reference_period"],
            "elapsed_months": elapsed,
            "consecutive": elapsed == 1,
            "bridged_unavailable_periods": [
                {"reference_period": m, "reviewed_reason": gaps[m]["reason"]}
                for m in bridged if m in gaps
            ],
            "bridged_unscored_periods": [m for m in bridged if m not in gaps],
            "comparable_methodologies": (
                previous["evidence_basis"] == current["evidence_basis"]
            ),
            "evidence_bases": [previous["evidence_basis"], current["evidence_basis"]],
        }
        for vector_id in VECTOR_IDS:
            row[f"dmi_median_change_{vector_id}_points"] = (
                current["scores"][vector_id]["dmi_median"]
                - previous["scores"][vector_id]["dmi_median"]
            )
        rows.append(row)
    nonconsecutive = [r for r in rows if not r["consecutive"]]
    adjacent = [r for r in rows if r["consecutive"]]
    reversals: Dict[str, object] = {}
    for name, first, second in COMPARISONS:
        found, zeros = [], []
        for r in adjacent:
            a = r[f"dmi_median_change_{first}_points"]
            b = r[f"dmi_median_change_{second}_points"]
            if a == 0.0 or b == 0.0:
                zeros.append({"from_period": r["from_period"],
                              "to_period": r["to_period"],
                              f"{first}_change_points": a,
                              f"{second}_change_points": b})
            elif (a > 0) != (b > 0):
                found.append({
                    "from_period": r["from_period"],
                    "to_period": r["to_period"],
                    f"{first}_change_points": a,
                    f"{second}_change_points": b,
                    "touches_the_december_2024_input_exception": (
                        CATEGORY_EXCEPTION_PERIOD in (r["from_period"], r["to_period"])
                    ),
                })
        reversals[name] = {
            "reversal_count": len(found),
            "denominator_adjacent_pairs": len(adjacent),
            "exact_zero_change_pairs": zeros,
            "exact_zero_handling": (
                "a pair where either change is exactly zero has no direction to "
                "reverse and is counted here rather than either way"
            ),
            "reversals": found,
            "reversals_touching_the_december_2024_exception": [
                r for r in found
                if r["touches_the_december_2024_input_exception"]
            ],
        }
    december_pairs = [
        {"from_period": r["from_period"], "to_period": r["to_period"]}
        for r in adjacent
        if CATEGORY_EXCEPTION_PERIOD in (r["from_period"], r["to_period"])
    ]
    return {
        "signed_median_direction_reversals": reversals,
        "adjacent_pair_count": len(adjacent),
        "reversal_rule": (
            "a signed reversal is an adjacent observed calendar pair where the "
            "month-over-month change in the Median moves one way under the "
            "first vector and the other way under the second. Gap months and "
            "observed months the evidence could not score are excluded, so "
            "September to November 2026 is kept as a two-month change and "
            "never counted as a monthly reversal."
        ),
        "adjacent_pairs_touching_the_december_2024_exception": december_pairs,
        "evidence_basis_note": (
            "a pair whose two months rest on different evidence sources is "
            "flagged as such. A different evidence source is not a different "
            "methodology: all three generations compute the same formula with "
            "the same 2023 vintage, and the basis records how the inputs were "
            "recovered, not how the number was produced."
        ),
        "rule": (
            "adjacent observed calendar months only. A pair separated by a "
            "reviewed unavailable period is reported as nonconsecutive with "
            "its elapsed-month count and the bridged period named; it is never "
            "presented as a monthly change."
        ),
        "pair_count": len(rows),
        "observed_months_without_candidate_scores": unscored,
        "pairing_note": (
            "an observed month the evidence could not score is dropped from "
            "the pairing and listed above, and the pair that then spans it is "
            "reported with its true elapsed-month count. It is never silently "
            "bridged."
        ),
        "nonconsecutive_pairs": [
            {k: r[k] for k in ("from_period", "to_period", "elapsed_months",
                               "bridged_unavailable_periods")}
            for r in nonconsecutive
        ],
        "pairs": rows,
    }


# ---------------------------------------------------------------------------
# the September-to-November 2026 endpoints
# ---------------------------------------------------------------------------


def run_endpoint_study(
    case_audit: Mapping[str, object],
    *,
    first: str = "2026-09",
    last: str = "2026-11",
    spec_id: str = "baseline",
) -> Dict[str, object]:
    """The published nonconsecutive comparison, recomputed on each vector.

    October 2026 is a reviewed unavailable period, so September and November
    are two months apart and the comparison is reported as such — the same
    convention ``releases.json`` uses for the published 2026-11 release. Both
    endpoints are scored on the *same* vector before differencing, so the
    comparison is like-for-like at both ends.
    """
    by_case = {c["case_id"]: c for c in case_audit["cases"]}
    a = by_case.get(f"{first}|{spec_id}")
    b = by_case.get(f"{last}|{spec_id}")
    if not has_candidate_scores(a) or not has_candidate_scores(b):
        # A snapshot that does not carry both endpoints *scored* is not an
        # error: the
        # endpoint study is a question about two specific published months, and
        # the honest answer on such a snapshot is that it cannot be asked.
        return {
            "first_period": first,
            "last_period": last,
            "specification": spec_id,
            "status": "unavailable",
            "detail": (
                f"this snapshot does not carry scored cases for both "
                f"{first}|{spec_id} and {last}|{spec_id}"
            ),
            "by_vector": {},
            "claims_tested": None,
        }

    elapsed = ((int(last[:4]) * 12 + int(last[5:])) - (int(first[:4]) * 12 + int(first[5:])))
    out: Dict[str, object] = {
        "first_period": first,
        "last_period": last,
        "specification": spec_id,
        "status": "available",
        "elapsed_months": elapsed,
        "consecutive": elapsed == 1,
        "bridged_unavailable_periods": ["2026-10"] if elapsed == 2 else [],
        "comparison_note": (
            "a two-month change over the reviewed October 2026 gap, not a "
            "monthly change. The gap is preserved: nothing is interpolated for "
            "October."
        ),
        "rate_versus_level": (
            "median year-over-year inflation is a *rate*. A rate that declines "
            "while remaining positive means prices are still rising, more "
            "slowly. None of the figures below describes a fall in the price "
            "level, and no vector changes that reading."
        ),
        "by_vector": {},
    }
    for vector_id in VECTOR_IDS:
        sa, sb = a["scores"][vector_id], b["scores"][vector_id]
        median_inflation_a = sorted(sa["inflation_by_group"].values())[2]
        median_inflation_b = sorted(sb["inflation_by_group"].values())[2]
        out["by_vector"][vector_id] = {
            "dmi_median": {
                first: sa["dmi_median"], last: sb["dmi_median"],
                "change_points": sb["dmi_median"] - sa["dmi_median"],
                "direction": _direction(sb["dmi_median"] - sa["dmi_median"]),
            },
            "median_year_over_year_inflation_percent": {
                first: median_inflation_a, last: median_inflation_b,
                "change_percentage_points": median_inflation_b - median_inflation_a,
                "direction": _direction(median_inflation_b - median_inflation_a),
                "both_endpoints_positive": median_inflation_a > 0 and median_inflation_b > 0,
            },
            "national_unemployment_u3_percent": {
                first: sa["slack"], last: sb["slack"],
                "change_percentage_points": sb["slack"] - sa["slack"],
                "direction": _direction(sb["slack"] - sa["slack"]),
            },
            "dmi_stress": {
                first: sa["dmi_stress"], last: sb["dmi_stress"],
                "change_points": sb["dmi_stress"] - sa["dmi_stress"],
            },
            "income_pressure_spread": {
                first: sa["income_pressure_spread"], last: sb["income_pressure_spread"],
                "change_points": (sb["income_pressure_spread"]
                                  - sa["income_pressure_spread"]),
            },
            "income_pressure_tilt": {
                first: sa["income_pressure_tilt"], last: sb["income_pressure_tilt"],
                "change_points": sb["income_pressure_tilt"] - sa["income_pressure_tilt"],
            },
            "most_pressured_group": {first: sa["most_pressured_group"],
                                     last: sb["most_pressured_group"]},
        }
    medians = {
        v: out["by_vector"][v]["dmi_median"]["change_points"] for v in VECTOR_IDS
    }
    inflations = {
        v: out["by_vector"][v]["median_year_over_year_inflation_percent"]
             ["change_percentage_points"]
        for v in VECTOR_IDS
    }
    out["claims_tested"] = {
        "median_dmi_fell_under_all_three": all(v < 0 for v in medians.values()),
        "dmi_median_change_points": medians,
        "median_inflation_rose_under_P": inflations["P"] > 0,
        "median_inflation_declined_under_C": inflations["C"] < 0,
        "median_inflation_declined_under_A": inflations["A"] < 0,
        "median_inflation_change_percentage_points": inflations,
    }
    return out


def _direction(delta: float) -> str:
    if delta > 0:
        return "increase"
    if delta < 0:
        return "decrease"
    return "unchanged"


# ---------------------------------------------------------------------------
# the display rule, applied where the claims turn on it
# ---------------------------------------------------------------------------


def run_display_study(
    case_audit: Mapping[str, object],
    rule: DisplayRule,
) -> Dict[str, object]:
    """Every case's top two quintiles under the published rendering rule.

    Two rules are reported side by side because an earlier analysis used the
    second one and the two disagree in both directions:

    ``rendered_values``
        render each DMI at two decimals and compare the strings. This is what
        ``toFixed(2)`` in the dashboard and release notes, and
        ``number_format_i18n($v, 2)`` in the WordPress plugins, actually do.
    ``margin_rounds_to_zero``
        round the gap between the two to two decimals and ask whether it is
        zero. This reads a tie wherever the margin is under 0.005 points,
        regardless of where the two values sit relative to a rounding
        boundary, and it is not the published rule.
    """
    rows: List[dict] = []
    for case in case_audit["cases"]:
        if not has_candidate_scores(case):
            continue
        entry = {
            "case_id": case["case_id"],
            "reference_period": case["reference_period"],
            "specification": case["specification"],
        }
        for vector_id in VECTOR_IDS:
            scores = case["scores"][vector_id]
            order = scores["ranking_high_to_low"].split(">")
            first, second = order[0], order[1]
            a = scores["dmi_by_group"][first]
            b = scores["dmi_by_group"][second]
            entry[vector_id] = {
                "first": first,
                "second": second,
                "first_unrounded": a,
                "second_unrounded": b,
                "margin_points": a - b,
                "first_rendered": rule.render(a),
                "second_rendered": rule.render(b),
                "display_tie_by_rendered_values": rule.render(a) == rule.render(b),
                "tie_by_margin_rounding": round(a - b, rule.decimals) == 0.0,
                "rendered_half_even": [rule.render_half_even(a),
                                       rule.render_half_even(b)],
                "rules_disagree": (
                    (rule.render(a) == rule.render(b))
                    != (round(a - b, rule.decimals) == 0.0)
                ),
                "half_way_values": [rule.half_way(a), rule.half_way(b)],
            }
        rows.append(entry)

    disagreeing = [
        {"case_id": r["case_id"], "vector": v,
         "rendered": [r[v]["first_rendered"], r[v]["second_rendered"]],
         "margin_points": r[v]["margin_points"]}
        for r in rows for v in VECTOR_IDS if r[v]["rules_disagree"]
    ]
    return {
        "display_decimals": rule.decimals,
        "published_rule": (
            "render each value at two decimals and compare; toFixed(2) in "
            "web/dashboard.html and the release notes, number_format_i18n("
            "$value, 2) in the WordPress plugins"
        ),
        "any_half_way_value": any(
            any(r[v]["half_way_values"]) for r in rows for v in VECTOR_IDS
        ),
        "half_way_note": (
            "no value in this study sits where Python's round-half-to-even and "
            "JavaScript's round-half-away-from-zero would render differently, "
            "so no conclusion here depends on which of the two is used"
        ),
        "display_ties_by_published_rule": {
            vector_id: sorted(
                r["case_id"] for r in rows
                if r[vector_id]["display_tie_by_rendered_values"]
            )
            for vector_id in VECTOR_IDS
        },
        "ties_by_margin_rounding": {
            vector_id: sorted(
                r["case_id"] for r in rows if r[vector_id]["tie_by_margin_rounding"]
            )
            for vector_id in VECTOR_IDS
        },
        "cases_where_the_two_rules_disagree": disagreeing,
        "cases": rows,
    }


# ---------------------------------------------------------------------------
# adjudicating the PR #50 description
# ---------------------------------------------------------------------------

#: The three statements PR #50's merged description makes about the 19 cases,
#: quoted from the body retrieved at the frozen merge. Each is tested against
#: this study's independent recomputation, and against PR #50's own evidence.
PR50_CLAIMS: Tuple[dict, ...] = (
    {
        "claim_id": "no_ordering_change",
        "quote": "C against P: no ordering change",
        "metric": "full five-group ranking and most-pressured group",
    },
    {
        "claim_id": "largest_median_move",
        "quote": "C against P: ... largest median move 0.0372",
        "metric": "maximum absolute change in Median, points",
    },
    {
        "claim_id": "september_display_tie",
        "quote": "The September 2026 display tie survives under all three weight sets.",
        "metric": "two-decimal rendering of the top two quintiles in 2026-09",
    },
)


#: The population the dated PR #50 adjudication was established on: the case
#: ids, and the sha256 of each case's artifact. A dated finding about "the 19
#: reviewed cases" is a statement about *these* cases. Run the study on any
#: other population and the finding does not transfer to it, however the new
#: numbers come out. PR #51 printed its dated correction text whatever the
#: population was, including a run with September 2026 removed, where it still
#: announced a result "across 19 reviewed cases" from 17.
VERIFIED_ADJUDICATION_POPULATION: Mapping[str, str] = {
    "2025-12|baseline": "7afb853520b3721c22e7c23b0450f7c77ba3d1bcddd2c2bf5e0693ae39278816",
    "2026-01|baseline": "fafc71a8b61bb78d831593b445cd5cd73c24e08786d71c5e0bc466683c689051",
    "2026-02|baseline": "df809470a4163b5162f552f5d6899226e48ab23a4e60cb1f4cdbb1e6c99ce2fc",
    "2026-03|baseline": "fa119f563d824efa236bf563a63afa77e1c020ead147ea0c0878a85c6a7d7489",
    "2026-03|slack_plus": "0a6331c3dcc8b9586add3cf05fcce803736a63ec55d166dc795fce2dccb094b0",
    "2026-04|baseline": "96040df71e83cd6190b33de7ba0b955ff8469e3f53d3b6bd23e8a715c6552fae",
    "2026-04|slack_plus": "1cabbae33a8f67ca3b5cbca189d7b3fd96e1eda604461762debfdc66a254eafd",
    "2026-05|baseline": "38a6973d67536c7cfccb4bed83a70ea2046e315e87a78489382a2945f091286f",
    "2026-05|slack_plus": "05dc644b01932bcd449062805656b431d69e7d15704b5dc9700c88d7b191a2d7",
    "2026-06|baseline": "3077a55c90c25d4c738512d951d382583938a805561ed32ec2ef435651051402",
    "2026-06|slack_plus": "d945ddcefd9fa5cb2874f3841ed745618abd693bf9a620ad08f7f21660b2b638",
    "2026-07|baseline": "037f92de2c83721b2d3fe9b1969b0cb4804239d9b4b0871c956e381755ace422",
    "2026-07|slack_plus": "33ee32abc36065e5c455262ed1ca4fd03c3c401d342bd224d9dae69e92ff10f8",
    "2026-08|baseline": "d8702c43fdf075cc7ef76f0bbc93682e8e75a1a1b29e8e78de8cae9a3dc7a918",
    "2026-08|slack_plus": "35358d2cc5212aee42f3f72c7c29d13b104d3cb678ba477e0402bef8317935e7",
    "2026-09|baseline": "71346bf907fc4bbb9649fcc09dc513c908ed64837293bb93abda3be5c9735d9d",
    "2026-09|slack_plus": "c11eda019db7a9653617c9f5fad9e4b48aa57c5ed5e516eb3d7af6cb6758abca",
    "2026-11|baseline": "21e43cb47ba9c461a4897b29e624219d16ebb4273260632e6e5b5a49e50eb158",
    "2026-11|slack_plus": "7fc7936fe7f74c24411b3f6cd381617be8eac4f13b0d55dcd8f911018e8a5ec7",
}


def _population_fingerprint(case_audit: Mapping[str, object]) -> Dict[str, str]:
    return {
        str(c["case_id"]): str(c["artifact_sha256"])
        for c in case_audit["cases"]  # type: ignore[index]
    }


def check_adjudication_population(
    case_audit: Mapping[str, object],
) -> Dict[str, object]:
    """Is this the population the dated PR #50 finding was established on?

    Identity, not count. A same-count substitution is as disqualifying as a
    removal: swap one case for another and the dated finding is about a
    population that no longer exists.
    """
    actual = _population_fingerprint(case_audit)
    expected = dict(VERIFIED_ADJUDICATION_POPULATION)
    missing = sorted(set(expected) - set(actual))
    unexpected = sorted(set(actual) - set(expected))
    changed = sorted(
        cid for cid in set(expected) & set(actual)
        if expected[cid] != actual[cid]
    )
    applicable = not (missing or unexpected or changed)
    reasons = []
    if missing:
        reasons.append(f"{len(missing)} reviewed case(s) absent: {missing}")
    if unexpected:
        reasons.append(f"{len(unexpected)} case(s) not in the reviewed set: {unexpected}")
    if changed:
        reasons.append(
            f"{len(changed)} case(s) whose artifact bytes differ from the "
            f"reviewed one: {changed}"
        )
    return {
        "applicable": applicable,
        "reviewed_case_count": len(expected),
        "actual_case_count": len(actual),
        "cases_absent": missing,
        "cases_not_in_the_reviewed_set": unexpected,
        "cases_with_different_artifact_bytes": changed,
        "detail": (
            "this run's population is the one the dated finding was "
            "established on"
            if applicable else
            "this run's population is not the one the dated finding was "
            "established on, so the finding does not apply to it: "
            + "; ".join(reasons)
        ),
        "rule": (
            "a dated correction and the external evidence claims that go with "
            "it belong to the verified study and to no other run. An altered "
            "population does not inherit the original adjudication, and no "
            "recomputation on it can restore the inheritance."
        ),
    }


def adjudicate_pr50(
    case_audit: Mapping[str, object],
    display_study: Mapping[str, object],
    *,
    snapshot_mode: Optional[Mapping[str, object]] = None,
) -> Dict[str, object]:
    """Test each PR #50 statement against the independent recomputation."""
    population = check_adjudication_population(case_audit)
    diagnostic = bool(snapshot_mode) and not snapshot_mode.get("is_the_verified_study")
    ordering = case_audit["ordering"]["C_minus_P"]
    extrema = case_audit["extrema"]["C_minus_P"]
    findings: List[dict] = []

    rank_cases = ordering["full_ranking_changed_cases"]
    high_cases = ordering["highest_group_changed_cases"]
    findings.append({
        **PR50_CLAIMS[0],
        "verdict": "not supported" if rank_cases else "supported",
        "independent_result": {
            "full_ranking_changed_cases": rank_cases,
            "full_ranking_changed_case_count": len(rank_cases),
            "full_ranking_changed_months": ordering["full_ranking_changed_months"],
            "most_pressured_group_changed_cases": high_cases,
            "most_pressured_group_changed_months": (
                ordering["highest_group_changed_months"]
            ),
            "tilt_sign_changed_cases": ordering["tilt_sign_changed_cases"],
        },
        "what_is_true": (
            "no Tilt sign changes in any of the 19 cases, which is the part of "
            "the statement the evidence supports"
        ),
    })

    median_peak = extrema["dmi_median"]["max_abs_change_points"]
    tilt_peak = extrema["income_pressure_tilt"]["max_abs_change_points"]
    findings.append({
        **PR50_CLAIMS[1],
        "verdict": "not supported as stated",
        "independent_result": {
            "max_abs_median_change_points": median_peak,
            "max_abs_median_change_at": extrema["dmi_median"]["at"],
            "max_abs_tilt_change_points": tilt_peak,
            "max_abs_tilt_change_at": extrema["income_pressure_tilt"]["at"],
        },
        "what_is_true": (
            f"0.0372 is the largest absolute *Tilt* movement under C − P, in "
            f"January 2026 ({tilt_peak:.6f}). The largest *Median* movement is "
            f"{median_peak:.6f}, in September 2026, under both specifications."
        ),
    })

    sept = [r for r in display_study["cases"] if r["reference_period"] == "2026-09"]
    findings.append({
        **PR50_CLAIMS[2],
        "verdict": "not supported",
        "independent_result": {
            "2026-09": [
                {
                    "case_id": r["case_id"],
                    **{
                        v: {
                            "pair": [r[v]["first"], r[v]["second"]],
                            "unrounded": [r[v]["first_unrounded"], r[v]["second_unrounded"]],
                            "rendered": [r[v]["first_rendered"], r[v]["second_rendered"]],
                            "margin_points": r[v]["margin_points"],
                            "display_tie": r[v]["display_tie_by_rendered_values"],
                        }
                        for v in VECTOR_IDS
                    },
                }
                for r in sept
            ],
        },
        "what_is_true": (
            "the September 2026 display tie holds under C only. Under P the top "
            "two render 7.91 and 7.96, a margin of 0.0529 points and no tie at "
            "all. Under A they render 8.13 and 8.12: the margin is 0.0021 "
            "points but the two values fall either side of a rounding boundary, "
            "so they do not render alike."
        ),
    })

    if not population["applicable"] or diagnostic:
        return {
            "population_check": population,
            "snapshot_mode": dict(snapshot_mode) if snapshot_mode else None,
            "applicable": False,
            "findings": [],
            "cause": None,
            "proposed_correction": None,
            "withheld": (
                "no dated correction text and no external evidence claim is "
                "emitted for this run. The findings below the population check "
                "were established on a different set of cases; this run's "
                "numbers, whatever they are, are not those findings. "
                + str(population["detail"])
                + (
                    " This is also a diagnostic run: "
                    + str((snapshot_mode or {}).get("consequence", ""))
                    if diagnostic else ""
                )
            ),
            "what_you_can_still_do": (
                "the case audit, history, display study and endpoint study "
                "above are computed from this run's actual population and "
                "stand on their own. Only the dated adjudication of "
                "dmianalysis/dmi#50 is withheld."
            ),
        }
    return {
        "population_check": population,
        "snapshot_mode": dict(snapshot_mode) if snapshot_mode else None,
        "applicable": True,
        "source": {
            "pull_request": "dmianalysis/dmi#50",
            "state": "merged",
            "merge_commit": "fc4e39f5d1c913f5ed51844492c13d7abb7f975a",
            "head_commit": "becf094ccfc3b318f24ad166c8f326ee3d020799",
            "description_sha256": (
                "012cfe89e45fdcdefefe31f092fbda53673fac209da5a36b9b44fdd79957c6de"
            ),
            "retrieved_at": "2026-12-19",
            "note": (
                "the merged pull request is left intact. This is a dated, "
                "proposed correction to its description, for human review."
            ),
        },
        "findings": findings,
        "cause": {
            "metric_confusion": True,
            "population_difference": False,
            "vintage_difference": False,
            "rounding_or_display_rule": True,
            "implementation_error": False,
            "explanation": (
                "PR #50's own evidence packet carries the correct numbers. Its "
                "impact_by_case.csv reports d_median_C_minus_P peaking at "
                "0.229040 in 2026-09 and d_tilt_C_minus_P at 0.037165 in "
                "2026-01, and its ordering_changes_C column is True in 14 of "
                "19 cases with max_group_flips_C True in 6. The description "
                "states the opposite of its own analysis on ordering, and "
                "attaches the Tilt maximum to the word 'median'. The "
                "September claim has a second, independent cause: the packet's "
                "two_decimal_tie_at_top_* column was computed by rounding the "
                "*margin* to two decimals rather than by rendering each value "
                "and comparing, which reads a tie under A where the values "
                "render 8.13 and 8.12, and misses the genuine August 2026 "
                "ties under C and A entirely. Neither rule supports extending "
                "the tie to P. These are verified misstatements in the prose, "
                "not calculation errors: no recomputation was needed to find "
                "them, only a reading of the artifacts the pull request itself "
                "produced."
            ),
        },
        "proposed_correction": {
            "date": "2026-12-19",
            "applies_to": "the Results section of dmianalysis/dmi#50",
            "status": "proposed for human review; nothing has been edited",
            "replacement_text": (
                "Across 19 reviewed cases — five direct replays of published "
                "releases and fourteen contribution-based sensitivity cases — "
                "the measured impact is:\n\n"
                "* **C against P:** no Tilt sign changes in any of the 19 "
                "cases, but the ordering does move. The full five-group "
                "ranking changes in 14 of the 19 cases, spanning seven "
                "distinct months from March to September 2026, and the "
                "most-pressured group changes from Q5 to Q4 in May, August "
                "and September 2026. The largest Median movement is 0.2290 "
                "points, in September 2026; the largest Tilt movement is "
                "0.0372 points, in January 2026.\n"
                "* **A against C:** Tilt values move in all 19 cases, by up "
                "to 0.0100, while every Tilt sign is preserved and no "
                "ranking changes at all. A is a different methodology, not a "
                "refinement of C.\n"
                "* The September 2026 display tie appears under C only. Under "
                "P the top two quintiles render 7.91 and 7.96; under A they "
                "render 8.13 and 8.12. A separate two-decimal tie appears in "
                "August 2026 under both C and A."
            ),
        },
    }


# ---------------------------------------------------------------------------
# the input-category effect, reported entirely apart from the weight study
# ---------------------------------------------------------------------------


def run_category_comparison(
    snapshot: Snapshot,
    vectors: Mapping[str, WeightVector],
    results: Mapping[str, CaseResult],
    series: PublishedSeries,
    duplicates: Sequence[Mapping],
) -> Dict[str, object]:
    """What the CPI_OTHER substitution did, under fixed P, on its own.

    Research only, and deliberately isolated. This measures an **input**
    defect: one category of one preserved file carries the wrong series. It is
    not a weight effect and it is never added into ``C - P``, ``A - C`` or
    ``A - P`` or any aggregate built from them. The sign convention is the
    registry series minus the substituted one, so a positive number is what the
    published figure would move by if the intended category were used.
    """
    reference = load_reference_series(snapshot.root)
    catalog = load_series_catalog(snapshot.root)
    intended = catalog["CPI_OTHER"]
    if intended.series_id not in reference:
        raise StudyError(
            f"the attributed reference rows do not carry {intended.series_id}"
        )

    classified = []
    for source in snapshot.cpi_sources:
        verdict = classify_levels(source.levels, reference)
        classified.append({
            "file": source.name,
            "sha256": source.sha256,
            "periods": [min(source.levels), max(source.levels)],
            "period_count": len(source.levels),
            "carries_the_registry_series": verdict["carries_the_registry_series"],
            "exact_match_series": verdict["exact_match_series"],
            "substituted_series": verdict["substituted_series"],
            "by_series": verdict["by_series"],
        })

    affected: List[dict] = []
    for case_id in sorted(results):
        result = results[case_id]
        info = result.input_category or {}
        if info.get("status") != "substituted_series":
            continue
        substituted = reference[info["substituted_series_id"]]
        others = {c: v for c, v in result.log_relatives.items() if c != "CPI_OTHER"}
        effect = category_effect(
            {g: {c: vectors["P"].weight(g, c) for c in CATEGORY_IDS}
             for g in GROUP_IDS},
            others, substituted, reference[intended.series_id],
            result.reference_period, result.comparison_period,
            group_ids=GROUP_IDS,
        )
        effect.update({
            "case_id": case_id,
            "artifact": result.artifact_path,
            "artifact_sha256": result.artifact_sha256,
            "computation_reproducible": True,
            "input_category_verified": False,
            "two_judgments": (
                "the recorded computation reproduces exactly, and the input it "
                "used is not the category the registry intends. The first is "
                "evidence of what happened; it does not certify the second."
            ),
            "reconciles_with_published_series": bool(
                all(abs(series.dmi(result.reference_period, g)
                        - result.scores["P"].dmi[g]) <= POINT_TOLERANCE
                    for g in GROUP_IDS)
                if result.scores else False
            ),
        })
        affected.append(effect)

    # The duplicate November artifact, with its real per-quintile range. PR #51
    # reported 0.032504 as if it applied to every quintile. It is the maximum.
    duplicate_detail = []
    for entry in duplicates:
        period = entry["reference_period"]
        try:
            doc = json.loads(snapshot.path(entry["relative_path"]).read_text())
        except (OSError, ValueError):
            continue
        per_group = {
            row["group_id"]: float(row["dmi"]) - series.dmi(period, row["group_id"])
            for row in doc.get("dmi_by_group", [])
            if (period, row["group_id"]) in series.rows
        }
        if not per_group:
            continue
        worst = max(per_group, key=lambda g: (abs(per_group[g]), g))
        duplicate_detail.append({
            "reference_period": period,
            "relative_path": entry["relative_path"],
            "sha256": entry["sha256"],
            "difference_from_series_points_by_group": per_group,
            "largest_absolute_difference_points": per_group[worst],
            "largest_absolute_difference_group": worst,
            "smallest_absolute_difference_points": min(per_group.values(), key=abs),
            "range_points": [min(per_group.values()), max(per_group.values())],
            "correction": (
                "the difference is not uniform across quintiles. The figure "
                "PR #51 reported as applying to every quintile is the maximum."
            ),
        })

    return {
        "research_only": True,
        "what_this_measures": (
            "an input-category defect in one preserved CPI file, under fixed P. "
            "Not a weight effect, and excluded from C - P, A - C, A - P and "
            "every aggregate built from them."
        ),
        "registry_mapping": {
            "category_id": intended.category_id,
            "series_id": intended.series_id,
            "series_label": intended.label,
            "source": SERIES_CATALOG,
        },
        "reference_rows": {
            "path": REFERENCE_CSV,
            "checksum_file": REFERENCE_SHA256,
            "series": sorted(reference),
            "independently_verified_cells": sum(
                1 for sr in reference.values() for ok in sr.verified.values() if ok
            ),
            "total_cells": sum(len(sr.levels) for sr in reference.values()),
            "attribution": (
                "U.S. Bureau of Labor Statistics CPI-U news releases, "
                "transcribed and attributed by the independent review of "
                "PR #51; see research/inputs/MANIFEST.json"
            ),
        },
        "preserved_files": classified,
        "affected_cases": affected,
        "affected_case_count": len(affected),
        "duplicate_artifacts": duplicate_detail,
        "december_2024_qualification": (
            "December 2024 is the one case where the published observation "
            "itself rests on the substituted series: its root artifact "
            "reproduces under All items and reconciles with the published "
            "series, so the published December figure carries the defect. Its "
            "direct replay drew both endpoints from the file that carries the "
            "substitution, which is why it reproduced. Comparisons that cross "
            "that boundary are qualified wherever they are reported, and no "
            "published observation is changed here."
        ),
        "not_a_vintage_conflict": (
            "all 24 cells of cpi_levels_2023_2024.json match All items exactly "
            "and none matches Other goods and services, while the overlapping "
            "cells of both later files match Other goods and services exactly "
            "and none matches All items. The two later files agree with each "
            "other on every period they share. A revision to one series does "
            "not reproduce a different series to the printed digit two dozen "
            "times; this is a category substitution, and PR #51 read it as two "
            "input vintages in conflict."
        ),
        "attribution_of_cause": (
            "what the files contain is established here. Which process or "
            "person produced them is not, and is not inferred."
        ),
    }


# ---------------------------------------------------------------------------
# which quintile supplies a metric, and whether that changed
# ---------------------------------------------------------------------------


def _metric_group(dmi: Mapping[str, float], metric: str) -> Optional[str]:
    """The quintile whose value the metric reports, where there is one.

    Median and Stress are order statistics over the five quintiles, so each is
    *some* group's value, and which group that is can differ between two weight
    vectors. Spread and Tilt are differences between two groups and have no
    single supplier, so they return None.
    """
    if metric == "dmi_median":
        ordered = sorted(dmi, key=lambda g: (dmi[g], g))
        return ordered[2]
    if metric == "dmi_stress":
        return max(dmi, key=lambda g: (dmi[g], g))
    return None


def group_identity_analysis(
    result: CaseResult,
) -> Dict[str, object]:
    """Did the metric move because its group moved, or because it changed group?

    PR #51 explained median movements by decomposing a fixed quintile. That is
    only right when the same quintile supplies the median under both vectors.
    When the median group switches, the reported change is partly a change of
    which number is being read, and attributing all of it to one group's weight
    terms misdescribes it. Both parts are reported here, and the decomposition
    elsewhere is keyed to the group that actually supplies the value.
    """
    out: Dict[str, object] = {}
    for name, before, after in COMPARISONS:
        per_metric: Dict[str, object] = {}
        for metric in ("dmi_median", "dmi_stress"):
            dmi_before = result.scores[before].dmi
            dmi_after = result.scores[after].dmi
            g_before = _metric_group(dmi_before, metric)
            g_after = _metric_group(dmi_after, metric)
            total = (getattr(result.scores[after], metric.split("_")[1])
                     - getattr(result.scores[before], metric.split("_")[1]))
            within = dmi_after[g_after] - dmi_before[g_after]
            per_metric[metric] = {
                "group_before": g_before,
                "group_after": g_after,
                "group_changed": g_before != g_after,
                "total_change_points": total,
                "within_group_change_points_for_the_group_after": within,
                "change_attributable_to_the_switch_points": total - within,
                "ranking_before": ">".join(
                    sorted(dmi_before, key=lambda g: (-dmi_before[g], g))
                ),
                "ranking_after": ">".join(
                    sorted(dmi_after, key=lambda g: (-dmi_after[g], g))
                ),
                "reading": (
                    f"the same quintile ({g_after}) supplies the "
                    f"{'median' if metric == 'dmi_median' else 'maximum'} "
                    f"under both vectors, so the whole movement is that "
                    f"group's own"
                    if g_before == g_after else
                    f"the {'median' if metric == 'dmi_median' else 'maximum'} "
                    f"switches from {g_before} to {g_after}. Of the "
                    f"{total:+.6f} points, {within:+.6f} is {g_after}'s own "
                    f"movement and the remainder is the change in which "
                    f"quintile is being read."
                ),
            }
        out[name] = per_metric
    return out


def history_category_attribution(
    results: Mapping[str, CaseResult],
    vectors: Mapping[str, WeightVector],
    slots: Sequence[Mapping],
) -> Dict[str, object]:
    """The eight-term decomposition over the whole calendar, not a subset.

    PR #51 ran it over the 19 manifest cases only, so the historical extrema --
    which are where the movement actually is, several times larger than
    anything in the manifest window -- went unexplained. The selection here is
    every month holding a distinct extremum of Median, Stress, Spread or Tilt
    under any of the three contrasts, ties included, plus September and
    November 2026.
    """
    eligible = {
        s["reference_period"] for s in slots
        if s.get("observed")
        and s["evidence_basis"] in ("direct_replay", "contribution_inversion")
        and s.get("comparisons")
    }
    scored = [r for r in results.values()
              if r.scores and r.reference_period in eligible]
    wanted = {r.case_id for r in scored
              if r.reference_period in ("2026-09", "2026-11")}
    extrema_index: Dict[str, object] = {}
    for name, before, after in COMPARISONS:
        per_metric: Dict[str, object] = {}
        for key in SUMMARY_KEYS:
            values = {
                r.case_id: changes(r.scores[before], r.scores[after])[key]
                for r in scored
            }
            if not values:
                continue
            peak = max(abs(v) for v in values.values())
            # ties included: every case at the extremum, not the first found
            holders = sorted(c for c, v in values.items()
                             if abs(v) == peak)
            wanted.update(holders)
            per_metric[key] = {
                "largest_absolute_change_points": peak,
                "holding_cases": holders,
                "tie": len(holders) > 1,
                "signed_values": {c: values[c] for c in holders},
            }
        extrema_index[name] = per_metric

    selected = sorted(wanted)
    cases: Dict[str, object] = {}
    for case_id in selected:
        result = results[case_id]
        per_case: Dict[str, object] = {}
        for name, before, after in COMPARISONS:
            per_group: Dict[str, object] = {}
            for group in GROUP_IDS:
                terms = {
                    c: (vectors[after].weight(group, c)
                        - vectors[before].weight(group, c))
                       * result.log_relatives[c]
                    for c in CATEGORY_IDS
                }
                log_delta = math.fsum(terms.values())
                l_before = math.fsum(
                    vectors[before].weight(group, c) * result.log_relatives[c]
                    for c in CATEGORY_IDS
                )
                l_after = math.fsum(
                    vectors[after].weight(group, c) * result.log_relatives[c]
                    for c in CATEGORY_IDS
                )
                points = 100.0 * (math.exp(l_after) - math.exp(l_before))
                observed = (result.scores[after].inflation[group]
                            - result.scores[before].inflation[group])
                per_group[group] = {
                    "log_space_terms": terms,
                    "log_space_total": log_delta,
                    "log_space_residual": abs(log_delta - (l_after - l_before)),
                    "weight_deltas": {
                        c: vectors[after].weight(group, c)
                           - vectors[before].weight(group, c)
                        for c in CATEGORY_IDS
                    },
                    "inflation_change_points": points,
                    "observed_inflation_change_points": observed,
                    "nonlinear_reconciliation_residual_points": abs(points - observed),
                    "largest_terms": [
                        {"category_id": c, "log_space_term": terms[c]}
                        for c in sorted(terms, key=lambda c: -abs(terms[c]))[:3]
                    ],
                }
            per_case[name] = per_group
        cases[case_id] = {
            "by_comparison": per_case,
            "group_identity": group_identity_analysis(result),
            "input_category": result.input_category,
            "touches_the_december_2024_input_exception": (
                result.reference_period == CATEGORY_EXCEPTION_PERIOD
            ),
        }
    return {
        "population": "every comparable observed month of the published calendar",
        "comparable_month_count": len(eligible),
        "selection_rule": (
            "every month holding a distinct extremum of Median, Stress, Spread "
            "or Tilt under any of the three contrasts, ties included, plus "
            "September and November 2026. PR #51 ran this over the 19 manifest "
            "cases only, which left the historical extrema -- the largest "
            "movements in the study -- without a decomposition."
        ),
        "method": (
            "exact and additive in weighted log space: L_g(after) - L_g(before) "
            "= sum_c [w_after(g,c) - w_before(g,c)] * ln(rel_c), with the "
            "nonlinear step to points, 100 * [exp(L_after) - exp(L_before)], "
            "reported separately and reconciled against the observed change. "
            "Percentage-point contributions are never added across the "
            "exponential as if it were linear."
        ),
        "extrema": extrema_index,
        "selected_cases": selected,
        "cases": cases,
    }
