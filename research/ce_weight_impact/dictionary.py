"""The data dictionary for the research outputs, written beside them."""

from __future__ import annotations

from typing import Dict

from .inversion import AGREEMENT_TOLERANCE, RECOVERY_TOLERANCE
from .metrics import DISPLAY_DECIMALS
from .vectors import CATEGORY_IDS, GROUP_IDS, REVIEWED_DIGESTS, VECTOR_ROLES

#: Bumped when the shape or meaning of results.json changes.
RESULTS_SCHEMA_VERSION = "1.0.0"


def data_dictionary() -> Dict[str, object]:
    return {
        "research_only": True,
        "schema_version": RESULTS_SCHEMA_VERSION,
        "purpose": (
            "Definitions for every key in results.json. Nothing described here "
            "is published, authorized or deployed."
        ),
        "identifiers": {
            "case_id": "<reference_period>|<spec_id>, for example '2026-09|baseline'",
            "reference_period": "YYYY-MM, the month the DMI describes",
            "comparison_period": (
                "YYYY-MM, the 12-month base month the year-over-year "
                "inflation is measured against"
            ),
            "spec_id": "'baseline' (U-3 slack) or 'slack_plus' (U-6 slack)",
            "group_id": f"income quintile, one of {list(GROUP_IDS)}, Q1 lowest",
            "category_id": f"weighted CPI-U major group, one of {list(CATEGORY_IDS)}",
        },
        "vectors": {
            vid: {"role": role, "numeric_digest": REVIEWED_DIGESTS[vid]}
            for vid, role in VECTOR_ROLES.items()
        },
        "metrics": {
            "inflation": "group-weighted year-over-year inflation, percent",
            "dmi": "scale_factor × (alpha × inflation + (1 − alpha) × slack), points",
            "slack": "national unemployment rate, percent; one value per case",
            "dmi_median": "median of the five quintile DMI values, points",
            "dmi_stress": "maximum of the five quintile DMI values, points",
            "income_pressure_spread": "maximum − minimum DMI, points; never negative",
            "income_pressure_tilt": (
                "Q1 DMI − Q5 DMI, points; signed, positive when the bottom "
                "fifth is under more pressure"
            ),
            "contribution": (
                "a category's scaled share of its quintile's inflation, in "
                "points, on the same convention as the published artifacts: "
                "100 · w · ln(rel) · (π / Σ 100 · w · ln(rel))"
            ),
        },
        "legacy_fields": {
            "dmi_income_pressure_gap": (
                "written by every file under data/outputs/published/historical/. "
                "It is Q1 − Q5, the signed Tilt — NOT max − min. It is negative "
                "in 54 of the 167 historical files, which a spread cannot be. "
                "Mapped to income_pressure_tilt on load."
            ),
            "contributions": (
                "the historical generation's name for the array the later "
                "generations call inflation_contributions. Same convention."
            ),
            "absent spec_id": (
                "before methodology v0.1.12 a release document carried no "
                "spec_id and the only published specification was the baseline "
                "U-3 series. Those files are read as baseline by convention, "
                "and the inference is recorded in specification_source."
            ),
        },
        "evidence_basis": {
            "direct_replay": (
                "one coherent preserved CPI file covers the reference month and "
                "its 12-month base, and those levels reproduce the published "
                "inflation through P. Carries documented input provenance."
            ),
            "contribution_inversion": (
                "the published scaled contributions invert into eight category "
                "relatives whose five per-quintile estimates agree, and those "
                "relatives reproduce the published inflation through P. A "
                "weight sensitivity on implied price relatives; NOT a claim to "
                "have recovered the raw CPI vintage."
            ),
            "separate_vintage": (
                "preserved inputs cover the month but do not reproduce the "
                "published inflation. Scores are labelled P*, C*, A*; P* − P "
                "is an input/reproduction residual, never attributed to the "
                "weight correction and never pooled with the same-input "
                "impact estimates."
            ),
            "insufficient": (
                "no path supports a candidate value. The observed P is "
                "retained and the candidate fields are null, with the reason. "
                "A simulated or synthetic release lands here: its per-quintile "
                "contributions are not generated from one common price "
                "relative per category, so the five estimates of ln(rel) "
                "disagree and the inversion refuses the month rather than "
                "inventing relatives for it. Note that scores is still present "
                "and still a mapping, holding an explicit null per vector; "
                "test it with has_candidate_scores, never for truthiness."
            ),
            "calendar_gap": (
                "a reviewed unavailable period. Calendar slot only: no "
                "observation, no comparison, no synthetic value."
            ),
        },
        "snapshot": {
            "required_inputs": (
                "every file the study read, with its sha256, so the inventory "
                "is verifiable from the output alone"
            ),
            "cpi_cross_file_disagreements": (
                "every month and category where two preserved CPI files carry "
                "different levels. Reported, never reconciled"
            ),
            "mixed_snapshot_months": (
                "months the study would have replayed directly but could not, "
                "because two files covering their endpoints disagree. Any such "
                "month makes the snapshot root more than one input vintage, and "
                "the command refuses it rather than falling back to the "
                "contribution path without saying so"
            ),
            "mixed_snapshot_allowed": (
                "true only when --allow-mixed-snapshot was passed and the "
                "snapshot really is mixed, which is the case where the "
                "conflict itself is the subject"
            ),
        },
        "monthly_changes": {
            "rule": (
                "adjacent observed calendar months only, pairing months that "
                "carry candidate scores"
            ),
            "consecutive": "elapsed_months == 1",
            "bridged_unavailable_periods": (
                "calendar months between the pair that are reviewed "
                "unavailable periods, each with its reviewed reason"
            ),
            "bridged_unscored_periods": (
                "calendar months between the pair that carry an observation "
                "but no candidate score. Named, not absorbed: the pair still "
                "reports its true elapsed-month count"
            ),
            "observed_months_without_candidate_scores": (
                "every observed month dropped from the pairing, with its "
                "evidence_basis and reason, so the denominator is visible"
            ),
        },
        "comparisons": {
            "C_minus_P": "candidate C minus published P, same inputs",
            "A_minus_C": "candidate A minus candidate C, same inputs",
            "A_minus_P": "candidate A minus published P, same inputs",
            "additive_identity": (
                "(C − P) + (A − C) = (A − P) must hold for every scalar at "
                "source precision; the residual is reported per scalar"
            ),
        },
        "tolerances": {
            "point_tolerance": (
                "1e-10 points absolute, zero relative, for full-precision "
                "numeric comparison"
            ),
            "agreement_tolerance_log": AGREEMENT_TOLERANCE,
            "recovery_tolerance_points": RECOVERY_TOLERANCE,
        },
        "ties_and_display": {
            "display_decimals": DISPLAY_DECIMALS,
            "display_rule": (
                "published surfaces render DMI and the summary scalars with two "
                "decimals: toFixed(2) in web/dashboard.html and the release "
                "notes, number_format_i18n($v, 2) in the WordPress plugins"
            ),
            "numerical_tie": "two quintiles equal as IEEE-754 doubles",
            "display_tie": (
                "two quintiles that differ numerically but render identically "
                "at two decimals"
            ),
            "half_way": (
                "true when Python's round-half-to-even and JavaScript's "
                "round-half-away-from-zero would render a value differently; "
                "reported so no conclusion rests on an unexamined assumption"
            ),
        },
        "missing_values": {
            "null": (
                "not supported by the evidence. Every null is accompanied by "
                "an evidence_basis and a reason; none means zero."
            ),
        },
        "determinism": (
            "results.json contains no timestamp, hostname, interpreter version "
            "or absolute path. Machine-specific and time-varying metadata live "
            "in run_metadata.json, so two runs on one snapshot produce "
            "byte-identical results.json."
        ),
    }
