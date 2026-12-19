"""Offline regressions for the CE weight impact research package.

Design constraints this file is written to.

**No fixed snapshot expectations here.** The month counts, case counts and
measured impacts for the frozen merge live in the dated analysis
(``docs/engineering/CE_WEIGHT_IMPACT_RESEARCH.md`` and the committed
``research/results/`` document). Tests that read the live repository assert
*relationships* — the calendar is the observed months plus the reviewed gaps,
every observed month is classified, P is recovered at source precision — so a
future release or a new registry entry extends the study rather than breaking
CI.

**Seeded faults are proven to reach the check they are aimed at.** Each
mutation starts from a snapshot that is validated as *valid* first, changes one
thing, and asserts the specific message, so a test cannot pass because an
unrelated error fired earlier.

**No network, no Desktop, no workbook.** Every fixture is built under
``tmp_path`` from two committed files: the published weight set and the frozen
candidate fixture.
"""

from __future__ import annotations

import json
import math
import re
import shutil
from pathlib import Path

import pytest

from research.ce_weight_impact import (
    CATEGORY_IDS,
    GROUP_IDS,
    VECTOR_IDS,
)
from research.ce_weight_impact.artifacts import (
    ArtifactError,
    build_case_population,
    discover_artifacts,
    load_series,
    read_artifact,
)
from research.ce_weight_impact.dictionary import data_dictionary
from research.ce_weight_impact.inversion import (
    InversionError,
    implied_log_relatives,
    inflation_from_log_relatives,
    log_relatives_from_levels,
)
from research.ce_weight_impact.metrics import (
    DisplayRule,
    MetricsError,
    legacy_summary_fields,
    rank,
    score_vector,
    summarize,
)
from research.ce_weight_impact.runner import build_results, write_results
from research.ce_weight_impact.snapshot import (
    MixedSnapshotError,
    SnapshotError,
    load_snapshot,
    month_range,
    shift_months,
)
from research.ce_weight_impact.study import (
    CATEGORY_EXCEPTION_PERIOD,
    COMPARISONS,
    POINT_TOLERANCE,
    StudyError,
    _try_inversion,
    VERIFIED_ADJUDICATION_POPULATION,
    assess_input_category,
    check_adjudication_population,
    has_candidate_scores,
    run_endpoint_study,
)
from research.ce_weight_impact.series_identity import (
    SeriesIdentityError,
    category_effect,
    classify_levels,
    load_reference_series,
    load_series_catalog,
)
from research.ce_weight_impact.vectors import (
    REVIEWED_DIGESTS,
    VectorError,
    load_candidate_vector,
    load_published_vector,
    load_vectors,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

ALPHA = 0.5
SCALE = 2.0

#: Eight plausible log relatives, one per category, distinct enough that a
#: swapped or dropped category changes the answer.
BASE_RELATIVES = {
    "CPI_APPAREL": 0.004,
    "CPI_EDU_COMM": 0.007,
    "CPI_FOOD_BEVERAGES": 0.021,
    "CPI_HOUSING": 0.034,
    "CPI_MEDICAL_CARE": 0.028,
    "CPI_OTHER": 0.040,
    "CPI_RECREATION": 0.012,
    "CPI_TRANSPORTATION": 0.016,
}


# ---------------------------------------------------------------------------
# a synthetic snapshot, built from committed files only
# ---------------------------------------------------------------------------


def _published_weights() -> dict:
    vector = load_published_vector(REPO_ROOT)
    return {(g, c): vector.weight(g, c) for g in GROUP_IDS for c in CATEGORY_IDS}


def _case_numbers(relatives, weights, slack):
    """Inflation, DMI and contributions for one case, on the core convention."""
    inflation, dmi, contributions = {}, {}, {}
    for group in GROUP_IDS:
        log_sum = math.fsum(weights[(group, c)] * relatives[c] for c in CATEGORY_IDS)
        pi = 100.0 * math.expm1(log_sum)
        inflation[group] = pi
        dmi[group] = SCALE * (ALPHA * pi + (1.0 - ALPHA) * slack)
        naive = {c: 100.0 * weights[(group, c)] * relatives[c] for c in CATEGORY_IDS}
        total = math.fsum(naive.values())
        factor = (pi / total) if total != 0.0 else 1.0
        contributions[group] = {c: naive[c] * factor for c in CATEGORY_IDS}
    return inflation, dmi, contributions


def make_artifact(period, spec_id, relatives, weights, slack, *, generation="spec_aware"):
    """One release document, in whichever format generation is asked for."""
    inflation, dmi, contributions = _case_numbers(relatives, weights, slack)
    values = [dmi[g] for g in GROUP_IDS]
    rows = [
        {"group_id": g, "dmi": dmi[g], "inflation": inflation[g], "slack": slack}
        for g in GROUP_IDS
    ]
    contrib_rows = [
        {"group_id": g, "category_id": c, "contribution": contributions[g][c]}
        for g in GROUP_IDS for c in CATEGORY_IDS
    ]
    params = {"alpha": ALPHA, "scale_factor": SCALE, "weights_year": 2023}
    doc = {"reference_period": period, "parameters": params, "dmi_by_group": rows,
           "metadata": {"computed_at": "2026-01-01T00:00:00Z"}}
    if generation == "historical":
        doc["contributions"] = contrib_rows
        doc["summary_metrics"] = {
            "dmi_median": sorted(values)[2],
            "dmi_stress": max(values),
            # The legacy field is Q1 − Q5, the signed Tilt.
            "dmi_income_pressure_gap": dmi["Q1"] - dmi["Q5"],
        }
    else:
        doc["inflation_contributions"] = contrib_rows
        doc["summary_metrics"] = {
            "dmi_median": sorted(values)[2],
            "dmi_stress": max(values),
            "income_pressure_spread": max(values) - min(values),
            "income_pressure_tilt": dmi["Q1"] - dmi["Q5"],
            "most_pressured_group": max(GROUP_IDS, key=lambda g: (dmi[g], g)),
            "least_pressured_group": min(GROUP_IDS, key=lambda g: (dmi[g], g)),
        }
        if generation == "spec_aware":
            params["spec_id"] = spec_id
            params["slack_measure"] = "u3" if spec_id == "baseline" else "u6"
            params["inflation_measure"] = "HEADLINE_CPI"
            doc["specification"] = spec_id
            doc["description"] = "synthetic"
    return doc, dmi, inflation


def build_snapshot(
    tmp_path,
    *,
    months=("2026-01", "2026-02"),
    slack_plus_months=(),
    gaps=(),
    relatives_by_month=None,
    generation="spec_aware",
    with_staging=False,
    staging_conflict=False,
    unscorable_months=(),
):
    """Write a complete, valid synthetic snapshot and return its root.

    ``unscorable_months`` reproduces a real forward-compatibility state: a
    published month whose contributions were not generated from one common
    price relative per category, as the repository's synthetic-release
    generator produces. Scaling a single quintile's contributions leaves the
    document structurally valid and its DMI rows reconciling, and makes the
    five per-quintile estimates of ln(rel) disagree, so the inversion refuses
    the month instead of inventing relatives for it.
    """
    root = tmp_path / "snapshot"
    for rel in ("data/curated", "data/outputs/published/historical",
                "tests/fixtures", "registry", "data/staging", "research/inputs"):
        (root / rel).mkdir(parents=True, exist_ok=True)
    for rel in ("data/curated/weights_by_group_2023.json",
                "data/curated/weights_by_group_latest.json",
                "tests/fixtures/ce_2023_required_cells.json",
                # the registry's own category mapping and the attributed
                # reference rows that settle the CPI_OTHER question offline
                "registry/series_catalog_v0_1.json",
                "research/inputs/bls_cpi_u_other_vs_all_items_2023_2024.csv",
                "research/inputs/SHA256SUMS.txt"):
        shutil.copy(REPO_ROOT / rel, root / rel)

    weights = _published_weights()
    relatives_by_month = relatives_by_month or {}
    observations, releases = [], []
    for period in months:
        relatives = relatives_by_month.get(period, BASE_RELATIVES)
        slack = 4.0
        doc, dmi, inflation = make_artifact(
            period, "baseline", relatives, weights, slack, generation=generation
        )
        if period in unscorable_months:
            field = "contributions" if generation == "historical" else "inflation_contributions"
            for row in doc[field]:
                if row["group_id"] == "Q2":
                    row["contribution"] *= 1.000001
        (root / f"data/outputs/dmi_release_{period}.json").write_text(json.dumps(doc))
        for group in GROUP_IDS:
            observations.append({
                "period": period, "group_id": group, "dmi": dmi[group],
                "inflation": inflation[group], "slack": slack,
                "weights_vintage": 2023,
            })
        spec_urls = {"baseline": {"csv": f"/data/outputs/dmi-{period}-baseline.csv"}}
        if period in slack_plus_months:
            sp, _, _ = make_artifact(
                period, "slack_plus", relatives, weights, 7.5, generation="spec_aware"
            )
            (root / f"data/outputs/dmi_release_{period}_slack_plus.json").write_text(
                json.dumps(sp)
            )
            spec_urls["slack_plus"] = {"csv": f"/data/outputs/dmi-{period}-slack_plus.csv"}
        releases.append({
            "release_id": period, "status": "superseded",
            "methodology_version": "v0.1.12", "published_at": "2026-01-01",
            "spec_urls": spec_urls,
        })

    ordered = sorted({o["period"] for o in observations})
    calendar_last = max(list(ordered) + list(gaps))
    (root / "data/outputs/releases.json").write_text(json.dumps({
        "schema_version": "3.1.0", "current_release_id": ordered[-1],
        "releases": releases,
    }))
    (root / "data/outputs/published/dmi_timeseries.json").write_text(json.dumps({
        "series_id": "DMI_NATIONAL_QUINTILE",
        "start_period": ordered[0], "end_period": calendar_last,
        "geography": "US", "grouping": "quintile",
        "observations_count": len(observations), "observations": observations,
    }))
    (root / "registry/unavailable_periods.json").write_text(json.dumps({
        "description": "synthetic",
        "periods": [
            {"release_id": g, "reason": f"synthetic reviewed gap {g}",
             "detail": "synthetic", "approved_in": "test", "sources": []}
            for g in gaps
        ],
    }))

    if with_staging:
        levels = {}
        for period in months:
            base = shift_months(period, -12)
            relatives = relatives_by_month.get(period, BASE_RELATIVES)
            levels[base] = {c: 100.0 for c in CATEGORY_IDS}
            levels[period] = {c: 100.0 * math.exp(relatives[c]) for c in CATEGORY_IDS}
        (root / "data/staging/cpi_levels_main.json").write_text(json.dumps({
            "data": [{"period": p, **cells} for p, cells in sorted(levels.items())],
            "metadata": {"dataset": "synthetic"},
        }))
        if staging_conflict:
            other = {p: dict(cells) for p, cells in levels.items()}
            for cells in other.values():
                cells["CPI_OTHER"] = cells["CPI_OTHER"] * 1.75
            (root / "data/staging/cpi_levels_other.json").write_text(json.dumps({
                "data": [{"period": p, **cells} for p, cells in sorted(other.items())],
                "metadata": {"dataset": "synthetic-conflicting"},
            }))
        (root / "data/staging/slack_u3_main.json").write_text(json.dumps(
            [{"period": p, "value": 4.0} for p in months]
        ))
    return root


@pytest.fixture
def valid_snapshot(tmp_path):
    return build_snapshot(tmp_path)


# ---------------------------------------------------------------------------
# the fixture itself is valid before anything is mutated
# ---------------------------------------------------------------------------


class TestTheSyntheticSnapshotIsValidFirst:
    def test_a_clean_synthetic_snapshot_produces_a_complete_study(self, valid_snapshot):
        snapshot = load_snapshot(valid_snapshot)
        vectors = load_vectors(snapshot.root)
        results = build_results(snapshot, vectors)
        assert results["case_audit"]["case_count"] == 2
        assert results["history"]["observed_month_count"] == 2
        assert results["history"]["gap_month_count"] == 0
        for case in results["case_audit"]["cases"]:
            assert case["evidence_basis"] == "contribution_inversion"
            assert case["max_P_recovery_error_points"] <= POINT_TOLERANCE

    def test_every_case_recovers_the_published_P_scores(self, valid_snapshot):
        snapshot = load_snapshot(valid_snapshot)
        results = build_results(snapshot, load_vectors(snapshot.root))
        for case in results["case_audit"]["cases"]:
            artifact = json.loads(
                (snapshot.root / case["artifact"]).read_text()
            )
            published = {r["group_id"]: r["dmi"] for r in artifact["dmi_by_group"]}
            for group in GROUP_IDS:
                assert abs(case["scores"]["P"]["dmi_by_group"][group]
                           - published[group]) <= POINT_TOLERANCE


# ---------------------------------------------------------------------------
# the two valid evidence paths
# ---------------------------------------------------------------------------


class TestBothEvidencePathsWork:
    def test_the_contribution_path_recovers_the_relatives_that_built_it(self):
        weights = _published_weights()
        inflation, _, contributions = _case_numbers(BASE_RELATIVES, weights, 4.0)
        rows = [{"group_id": g, "category_id": c, "contribution": contributions[g][c]}
                for g in GROUP_IDS for c in CATEGORY_IDS]
        implied = implied_log_relatives(
            rows, inflation, load_published_vector(REPO_ROOT)
        )
        for category in CATEGORY_IDS:
            assert abs(implied.log_relatives[category]
                       - BASE_RELATIVES[category]) <= 1e-12
        assert implied.max_agreement_spread <= 1e-12
        assert implied.max_recovery_error <= POINT_TOLERANCE
        assert implied.non_identifiable == ()

    def test_the_direct_path_is_preferred_when_matched_inputs_exist(self, tmp_path):
        root = build_snapshot(tmp_path, with_staging=True)
        snapshot = load_snapshot(root)
        results = build_results(snapshot, load_vectors(snapshot.root))
        for case in results["case_audit"]["cases"]:
            assert case["evidence_basis"] == "direct_replay"
            assert case["relatives_provenance"]["kind"] == "matched_cpi_levels"
            assert case["relatives_provenance"]["source"] == "cpi_levels_main.json"
            # Both paths ran, and they agree.
            assert case["relatives_provenance"][
                "cross_path_max_log_difference"] <= 1e-12

    def test_the_two_paths_give_the_same_relatives(self, tmp_path):
        root = build_snapshot(tmp_path, with_staging=True)
        snapshot = load_snapshot(root)
        levels = snapshot.cpi_sources[0].levels
        direct = log_relatives_from_levels(levels["2026-01"], levels["2025-01"])
        artifact = read_artifact(snapshot, "data/outputs/dmi_release_2026-01.json")
        implied = implied_log_relatives(
            artifact.contribution_rows, artifact.inflation_map(),
            load_published_vector(REPO_ROOT),
        )
        for category in CATEGORY_IDS:
            assert abs(direct[category] - implied.log_relatives[category]) <= 1e-12

    def test_a_snapshot_without_staging_reports_no_direct_replay(self, valid_snapshot):
        snapshot = load_snapshot(valid_snapshot)
        results = build_results(snapshot, load_vectors(snapshot.root))
        for case in results["case_audit"]["cases"]:
            verdict = case["paths_attempted"]["direct_replay"]
            assert verdict["status"] == "unavailable"
            assert "no preserved CPI file" in verdict["detail"]
        assert any("no preserved CPI levels" in note
                   for note in results["snapshot"]["notes"])


# ---------------------------------------------------------------------------
# legacy field names and signs
# ---------------------------------------------------------------------------


class TestLegacyFieldNamesAndSigns:
    def test_the_legacy_gap_field_is_read_as_tilt_not_spread(self, tmp_path):
        root = build_snapshot(tmp_path, generation="historical")
        snapshot = load_snapshot(root)
        artifact = read_artifact(snapshot, "data/outputs/dmi_release_2026-01.json")
        assert artifact.generation == "historical"
        assert artifact.contributions_field == "contributions"
        assert "dmi_income_pressure_gap" in artifact.raw_summary
        assert artifact.summary["legacy_tilt_field"] == "dmi_income_pressure_gap"
        tilt = artifact.dmi["Q1"] - artifact.dmi["Q5"]
        assert artifact.summary["income_pressure_tilt"] == pytest.approx(tilt, abs=0)
        # Crucially, it is NOT mapped to a spread.
        assert "income_pressure_spread" not in artifact.summary

    def test_a_negative_legacy_gap_keeps_its_sign(self):
        legacy = {"dmi_median": 10.99, "dmi_stress": 11.02,
                  "dmi_income_pressure_gap": -0.18265510649804284}
        out = legacy_summary_fields(legacy)
        assert out["income_pressure_tilt"] == -0.18265510649804284
        assert "income_pressure_spread" not in out

    def test_the_real_historical_files_all_carry_tilt_in_the_gap_field(self):
        """A spread can never be negative; the published record says this one is."""
        directory = REPO_ROOT / "data/outputs/published/historical"
        negative = 0
        checked = 0
        for path in sorted(directory.glob("dmi_release_*.json")):
            doc = json.loads(path.read_text())
            gap = doc["summary_metrics"]["dmi_income_pressure_gap"]
            dmi = {r["group_id"]: r["dmi"] for r in doc["dmi_by_group"]}
            checked += 1
            assert gap == pytest.approx(dmi["Q1"] - dmi["Q5"], abs=1e-12)
            if gap < 0:
                negative += 1
        assert checked > 0
        assert negative > 0, (
            "if no legacy gap were negative, the tilt-versus-spread distinction "
            "would not be observable in the published record and this guard "
            "would be vacuous"
        )

    def test_a_document_carrying_both_contribution_fields_is_refused(self, valid_snapshot):
        path = valid_snapshot / "data/outputs/dmi_release_2026-01.json"
        doc = json.loads(path.read_text())
        doc["contributions"] = doc["inflation_contributions"]
        path.write_text(json.dumps(doc))
        snapshot = load_snapshot(valid_snapshot)
        with pytest.raises(ArtifactError, match="carries both"):
            read_artifact(snapshot, "data/outputs/dmi_release_2026-01.json")

    def test_swapped_metric_labels_are_caught(self, valid_snapshot):
        """Spread and Tilt written into each other's field must not pass."""
        path = valid_snapshot / "data/outputs/dmi_release_2026-01.json"
        doc = json.loads(path.read_text())
        summary = doc["summary_metrics"]
        summary["income_pressure_spread"], summary["income_pressure_tilt"] = (
            summary["income_pressure_tilt"], summary["income_pressure_spread"]
        )
        # Choose a month whose Tilt is not equal to its Spread, or the swap is
        # not observable. BASE_RELATIVES makes Q1 the maximum, so make it not.
        doc["dmi_by_group"] = list(reversed(doc["dmi_by_group"]))
        path.write_text(json.dumps(doc))
        snapshot = load_snapshot(valid_snapshot)
        vectors = load_vectors(snapshot.root)
        with pytest.raises(StudyError, match="differs from the published value|"
                                             "published most_pressured_group"):
            build_results(snapshot, vectors)

    def test_a_missing_spec_id_is_read_as_baseline_and_the_inference_recorded(
            self, tmp_path):
        root = build_snapshot(tmp_path, generation="pre_manifest")
        snapshot = load_snapshot(root)
        artifact = read_artifact(snapshot, "data/outputs/dmi_release_2026-01.json")
        assert artifact.generation == "pre_manifest"
        assert artifact.spec_id == "baseline"
        assert "historical convention" in artifact.spec_id_source
        assert artifact.slack_measure == "u3"


# ---------------------------------------------------------------------------
# structural faults in the raw arrays
# ---------------------------------------------------------------------------


class TestStructuralFaultsAreRefused:
    def _mutate(self, root, period, mutate):
        path = root / f"data/outputs/dmi_release_{period}.json"
        doc = json.loads(path.read_text())
        mutate(doc)
        path.write_text(json.dumps(doc))

    def test_shuffled_contribution_rows_change_nothing(self, valid_snapshot):
        snapshot = load_snapshot(valid_snapshot)
        before = build_results(snapshot, load_vectors(snapshot.root))
        reference = {c["case_id"]: c["category_log_relatives"]
                     for c in before["case_audit"]["cases"]}

        def shuffle(doc):
            rows = doc["inflation_contributions"]
            doc["inflation_contributions"] = rows[::-1]
            doc["dmi_by_group"] = doc["dmi_by_group"][::-1]
        self._mutate(valid_snapshot, "2026-01", shuffle)

        snapshot = load_snapshot(valid_snapshot)
        after = build_results(snapshot, load_vectors(snapshot.root))
        for case in after["case_audit"]["cases"]:
            for category in CATEGORY_IDS:
                assert case["category_log_relatives"][category] == pytest.approx(
                    reference[case["case_id"]][category], abs=0
                )

    # The structural checks moved into read_artifact, so a malformed document
    # is refused on the way in rather than inside whichever evidence path
    # happens to read it. PR #51 validated the array only in the inversion
    # path, so a Slack Plus release with a duplicated row passed: the
    # inversion reported the duplicate, the direct replay succeeded on the
    # document's own CPI levels, and the case was accepted on that strength.
    #
    # Each case below therefore asserts twice. First that the reader refuses,
    # which is the behaviour that matters. Then, on rows handed straight to
    # the inversion, that the deeper field-level guard is still there and
    # still specific: it must not go untested merely because an earlier check
    # now fires first.

    def _rows(self, root, period="2026-01"):
        path = root / f"data/outputs/dmi_release_{period}.json"
        return json.loads(path.read_text())["inflation_contributions"]

    def _inflation(self, root, period="2026-01"):
        doc = json.loads(
            (root / f"data/outputs/dmi_release_{period}.json").read_text()
        )
        return {row["group_id"]: row["inflation"] for row in doc["dmi_by_group"]}

    def test_a_duplicate_contribution_key_is_refused(self, valid_snapshot):
        rows = self._rows(valid_snapshot)
        inflation = self._inflation(valid_snapshot)
        self._mutate(valid_snapshot, "2026-01", lambda d: d[
            "inflation_contributions"].append(d["inflation_contributions"][0]))
        snapshot = load_snapshot(valid_snapshot)
        with pytest.raises(ArtifactError, match="more than once"):
            read_artifact(snapshot, "data/outputs/dmi_release_2026-01.json")
        with pytest.raises(InversionError, match="duplicate contribution key"):
            implied_log_relatives(rows + [dict(rows[0])], inflation,
                                  load_published_vector(REPO_ROOT))

    def test_a_missing_contribution_key_is_refused(self, valid_snapshot):
        rows = self._rows(valid_snapshot)
        inflation = self._inflation(valid_snapshot)
        self._mutate(valid_snapshot, "2026-01",
                     lambda d: d["inflation_contributions"].pop(3))
        snapshot = load_snapshot(valid_snapshot)
        with pytest.raises(ArtifactError,
                           match="covers 39 of 40 quintile x category pairs"):
            read_artifact(snapshot, "data/outputs/dmi_release_2026-01.json")
        with pytest.raises(InversionError,
                           match=r"covers 39 of 40 quintile × category pairs"):
            implied_log_relatives(rows[:3] + rows[4:], inflation,
                                  load_published_vector(REPO_ROOT))

    def test_an_unexpected_category_is_refused(self, valid_snapshot):
        rows = self._rows(valid_snapshot)
        inflation = self._inflation(valid_snapshot)
        invented = {"group_id": "Q1", "category_id": "CPI_INVENTED",
                    "contribution": 0.1}
        self._mutate(valid_snapshot, "2026-01", lambda d: d[
            "inflation_contributions"].append(dict(invented)))
        snapshot = load_snapshot(valid_snapshot)
        with pytest.raises(ArtifactError,
                           match=r"unexpected categories \['CPI_INVENTED'\]"):
            read_artifact(snapshot, "data/outputs/dmi_release_2026-01.json")
        with pytest.raises(InversionError,
                           match=r"unexpected categories \['CPI_INVENTED'\]"):
            implied_log_relatives(rows + [invented], inflation,
                                  load_published_vector(REPO_ROOT))

    def test_a_nonfinite_contribution_is_refused(self, valid_snapshot):
        rows = self._rows(valid_snapshot)
        inflation = self._inflation(valid_snapshot)
        path = valid_snapshot / "data/outputs/dmi_release_2026-01.json"
        doc = json.loads(path.read_text())
        doc["inflation_contributions"][0]["contribution"] = None
        path.write_text(json.dumps(doc))
        snapshot = load_snapshot(valid_snapshot)
        with pytest.raises(ArtifactError, match="is not a finite number"):
            read_artifact(snapshot, "data/outputs/dmi_release_2026-01.json")
        broken = [dict(rows[0], contribution=float("nan"))] + rows[1:]
        with pytest.raises(InversionError, match="is not finite"):
            implied_log_relatives(broken, inflation,
                                  load_published_vector(REPO_ROOT))

    def test_more_than_one_slack_value_across_quintiles_is_refused(self, valid_snapshot):
        self._mutate(valid_snapshot, "2026-01",
                     lambda d: d["dmi_by_group"][2].update({"slack": 9.9}))
        snapshot = load_snapshot(valid_snapshot)
        with pytest.raises(ArtifactError, match="more than one slack value"):
            read_artifact(snapshot, "data/outputs/dmi_release_2026-01.json")

    def test_an_altered_contribution_breaks_the_five_quintile_agreement(
            self, valid_snapshot):
        self._mutate(valid_snapshot, "2026-01", lambda d: d[
            "inflation_contributions"][0].update(
                {"contribution": d["inflation_contributions"][0]["contribution"] * 1.01}))
        snapshot = load_snapshot(valid_snapshot)
        artifact = read_artifact(snapshot, "data/outputs/dmi_release_2026-01.json")
        with pytest.raises(InversionError, match="do not agree"):
            implied_log_relatives(artifact.contribution_rows,
                                  artifact.inflation_map(),
                                  load_published_vector(REPO_ROOT))

    def test_contributions_consistent_with_each_other_but_not_with_P_are_refused(
            self, valid_snapshot):
        """Scaling all forty contributions keeps them mutually consistent."""
        self._mutate(valid_snapshot, "2026-01", lambda d: [
            row.update({"contribution": row["contribution"] * 1.05})
            for row in d["inflation_contributions"]
        ])
        snapshot = load_snapshot(valid_snapshot)
        artifact = read_artifact(snapshot, "data/outputs/dmi_release_2026-01.json")
        with pytest.raises(InversionError, match="do not reproduce the published"):
            implied_log_relatives(artifact.contribution_rows,
                                  artifact.inflation_map(),
                                  load_published_vector(REPO_ROOT))


# ---------------------------------------------------------------------------
# wrong specification, wrong vintage, wrong population
# ---------------------------------------------------------------------------


class TestSpecificationVintageAndPopulation:
    def test_a_spec_id_that_disagrees_with_the_manifest_is_refused(self, tmp_path):
        root = build_snapshot(tmp_path, months=("2026-01",),
                              slack_plus_months=("2026-01",))
        path = root / "data/outputs/dmi_release_2026-01_slack_plus.json"
        doc = json.loads(path.read_text())
        doc["parameters"]["spec_id"] = "baseline"
        doc["specification"] = "baseline"
        doc["parameters"]["slack_measure"] = "u3"
        path.write_text(json.dumps(doc))
        snapshot = load_snapshot(root)
        # The filename is an independent statement of identity, so the reader
        # now catches this before the manifest join does. Both refusals are
        # asserted: the reader's, and then the population's on a document whose
        # filename agrees with the mislabelled spec, which is the only way to
        # reach the manifest check at all.
        with pytest.raises(ArtifactError, match="cannot be both"):
            build_case_population(snapshot)

    def test_the_manifest_spec_check_is_retained_behind_the_filename_check(
        self, tmp_path
    ):
        """Both checks are kept; the reader's now fires first, by design.

        ``build_case_population`` derives each artifact's path from the
        manifest's own spec key using the same naming convention the reader
        enforces, so its ``declares spec`` assertion can no longer be reached
        from a mutated snapshot: the reader refuses any document whose
        identity disagrees with its filename before the join compares them.
        The assertion is kept as defence in depth against a future population
        builder that resolves paths some other way, and this test records that
        the earlier check is the one in force rather than leaving the reader
        unasserted.
        """
        root = build_snapshot(tmp_path, months=("2026-01",),
                              slack_plus_months=("2026-01",))
        path = root / "data/outputs/dmi_release_2026-01_slack_plus.json"
        doc = json.loads(path.read_text())
        doc["parameters"]["spec_id"] = "baseline"
        doc["specification"] = "baseline"
        doc["parameters"]["slack_measure"] = "u3"
        path.write_text(json.dumps(doc))
        with pytest.raises(ArtifactError, match="cannot be both"):
            build_case_population(load_snapshot(root))
        source = (REPO_ROOT / "research/ce_weight_impact/artifacts.py").read_text()
        assert "the manifest declares" in source

    def test_a_spec_paired_with_the_wrong_slack_measure_is_refused(self, tmp_path):
        root = build_snapshot(tmp_path, months=("2026-01",),
                              slack_plus_months=("2026-01",))
        path = root / "data/outputs/dmi_release_2026-01_slack_plus.json"
        doc = json.loads(path.read_text())
        doc["parameters"]["slack_measure"] = "u3"
        path.write_text(json.dumps(doc))
        snapshot = load_snapshot(root)
        with pytest.raises(ArtifactError, match="the reviewed pairing is 'u6'"):
            read_artifact(snapshot, "data/outputs/dmi_release_2026-01_slack_plus.json")

    def test_a_non_2023_weights_vintage_is_refused(self, valid_snapshot):
        path = valid_snapshot / "data/outputs/dmi_release_2026-01.json"
        doc = json.loads(path.read_text())
        doc["parameters"]["weights_year"] = 2021
        path.write_text(json.dumps(doc))
        snapshot = load_snapshot(valid_snapshot)
        with pytest.raises(StudyError, match="declares weights_year 2021"):
            build_results(snapshot, load_vectors(snapshot.root))

    def test_an_artifact_whose_period_contradicts_the_manifest_is_refused(
            self, valid_snapshot):
        path = valid_snapshot / "data/outputs/dmi_release_2026-01.json"
        doc = json.loads(path.read_text())
        doc["reference_period"] = "2025-01"
        path.write_text(json.dumps(doc))
        snapshot = load_snapshot(valid_snapshot)
        with pytest.raises(ArtifactError, match="declares reference_period"):
            build_case_population(snapshot)

    def test_a_manifest_release_with_no_artifact_is_refused(self, valid_snapshot):
        (valid_snapshot / "data/outputs/dmi_release_2026-01.json").unlink()
        snapshot = load_snapshot(valid_snapshot)
        with pytest.raises(ArtifactError, match="has no artifact at"):
            build_case_population(snapshot)

    def test_the_population_is_the_manifest_not_a_filename_glob(self, valid_snapshot):
        """An extra file on disk must not become a case."""
        snapshot = load_snapshot(valid_snapshot)
        before = {c.case_id for c in build_case_population(snapshot)}
        extra = valid_snapshot / "data/outputs/dmi_release_2099-07.json"
        doc = json.loads(
            (valid_snapshot / "data/outputs/dmi_release_2026-01.json").read_text()
        )
        doc["reference_period"] = "2099-07"
        extra.write_text(json.dumps(doc))
        snapshot = load_snapshot(valid_snapshot)
        after = {c.case_id for c in build_case_population(snapshot)}
        assert after == before
        # Discovery still sees it; discovery is inventory, not population.
        assert any(a.reference_period == "2099-07" for a in discover_artifacts(snapshot))

    def test_the_real_repository_glob_would_overcount_the_population(self):
        """The trap the brief names, measured on the live tree."""
        snapshot = load_snapshot(REPO_ROOT)
        population = build_case_population(snapshot)
        glob_count = len(list((REPO_ROOT / "data/outputs").glob("dmi_release_*.json")))
        assert glob_count > len(population), (
            "if the glob and the manifest ever agreed, this guard would stop "
            "demonstrating why the manifest is the population"
        )


# ---------------------------------------------------------------------------
# zero and indeterminate cases
# ---------------------------------------------------------------------------


class TestZeroAndIndeterminateCases:
    def test_zero_published_inflation_uses_the_unscaled_branch(self):
        """π = 0 makes the originating implementation skip the rescaling."""
        weights = _published_weights()
        flat = {c: 0.0 for c in CATEGORY_IDS}
        inflation, _, contributions = _case_numbers(flat, weights, 4.0)
        assert all(v == 0.0 for v in inflation.values())
        rows = [{"group_id": g, "category_id": c, "contribution": contributions[g][c]}
                for g in GROUP_IDS for c in CATEGORY_IDS]
        implied = implied_log_relatives(
            rows, inflation, load_published_vector(REPO_ROOT)
        )
        for category in CATEGORY_IDS:
            assert implied.log_relatives[category] == 0.0
        assert implied.non_identifiable == ()

    def test_a_zero_contribution_with_nonzero_inflation_means_zero_movement(self):
        weights = _published_weights()
        relatives = dict(BASE_RELATIVES, CPI_APPAREL=0.0)
        inflation, _, contributions = _case_numbers(relatives, weights, 4.0)
        rows = [{"group_id": g, "category_id": c, "contribution": contributions[g][c]}
                for g in GROUP_IDS for c in CATEGORY_IDS]
        implied = implied_log_relatives(
            rows, inflation, load_published_vector(REPO_ROOT)
        )
        assert implied.log_relatives["CPI_APPAREL"] == pytest.approx(0.0, abs=1e-15)
        assert implied.log_relatives["CPI_HOUSING"] == pytest.approx(0.034, abs=1e-12)

    def test_a_zero_weight_makes_a_category_non_identifiable_not_zero(self):
        """An undefined ratio must never be read as 'the price did not move'."""
        from dataclasses import replace
        vector = load_published_vector(REPO_ROOT)
        weights = dict(vector.weights)
        blanked = replace(
            vector,
            weights={**weights, ("Q1", "CPI_APPAREL"): 0.0},
        )
        full = _published_weights()
        inflation, _, contributions = _case_numbers(BASE_RELATIVES, full, 4.0)
        rows = [{"group_id": g, "category_id": c, "contribution": contributions[g][c]}
                for g in GROUP_IDS for c in CATEGORY_IDS]
        with pytest.raises(InversionError, match="do not agree"):
            # Q1's estimate is dropped, but the other four still disagree with
            # the contributions that were built from the real Q1 weight.
            implied_log_relatives(rows, inflation, blanked,
                                  agreement_tolerance=1e-18)
        implied = implied_log_relatives(rows, inflation, blanked,
                                        recovery_tolerance=1e9)
        assert any(entry["group_id"] == "Q1"
                   and entry["category_id"] == "CPI_APPAREL"
                   and "no weight" in entry["reason"]
                   for entry in implied.non_identifiable)
        assert implied.log_relatives["CPI_APPAREL"] != 0.0


# ---------------------------------------------------------------------------
# narrow rank reversals and the display rule
# ---------------------------------------------------------------------------


class TestNarrowRankReversalsAndDisplay:
    def test_a_margin_below_the_display_resolution_is_a_display_tie(self):
        rule = DisplayRule()
        scores = {"Q1": 7.0, "Q2": 7.1, "Q3": 7.2, "Q4": 8.141983375502633,
                  "Q5": 8.141002076059834}
        ranking = rank(scores, rule)
        assert ranking.highest == "Q4"
        assert ranking.top_two_margin == pytest.approx(0.000981299, abs=1e-9)
        assert ranking.top_two_display_tie is True
        assert ("Q4", "Q5") in ranking.display_ties
        assert ranking.numerical_ties == ()

    def test_a_narrow_margin_across_a_rounding_boundary_is_not_a_display_tie(self):
        """The two rules disagree here, and only one of them is published."""
        rule = DisplayRule()
        scores = {"Q1": 7.0, "Q2": 7.1, "Q3": 7.2, "Q4": 8.125532322663304,
                  "Q5": 8.123451823440533}
        ranking = rank(scores, rule)
        assert rule.render(scores["Q4"]) == "8.13"
        assert rule.render(scores["Q5"]) == "8.12"
        assert ranking.top_two_display_tie is False
        # The margin-rounding rule would call this a tie. It is not the rule
        # any published surface uses.
        assert ranking.top_two_margin_rounds_to_zero is True

    def test_an_exact_numerical_tie_is_reported_as_one(self):
        rule = DisplayRule()
        scores = {"Q1": 7.0, "Q2": 7.0, "Q3": 7.2, "Q4": 8.0, "Q5": 8.0}
        ranking = rank(scores, rule)
        assert ("Q4", "Q5") in ranking.numerical_ties
        assert ("Q1", "Q2") in ranking.numerical_ties
        assert set(ranking.highest_tied_with) == {"Q4", "Q5"}
        assert ranking.min_margin == 0.0

    def test_a_rank_reversal_of_one_ulp_is_still_a_rank_reversal(self):
        rule = DisplayRule()
        base = 7.5
        up = math.nextafter(base, math.inf)
        before = rank({"Q1": 1.0, "Q2": 2.0, "Q3": 3.0, "Q4": base, "Q5": up}, rule)
        after = rank({"Q1": 1.0, "Q2": 2.0, "Q3": 3.0, "Q4": up, "Q5": base}, rule)
        assert before.highest == "Q5" and after.highest == "Q4"
        assert before.order != after.order
        assert after.top_two_display_tie is True

    def test_the_published_rule_rounds_half_away_from_zero(self):
        rule = DisplayRule()
        # 8.125 is exactly representable, so it really is a half-way case.
        assert rule.render(8.125) == "8.13"          # toFixed(2) / number_format
        assert rule.render_half_even(8.125) == "8.12"  # Python's own format
        assert rule.half_way(8.125) is True
        # 2.675 and 8.135 are not exactly representable; both conventions
        # follow the binary value and agree.
        assert rule.render(2.675) == rule.render_half_even(2.675) == "2.67"
        assert rule.render(8.135) == rule.render_half_even(8.135) == "8.13"
        assert rule.half_way(2.675) is False
        assert rule.half_way(8.135) is False

    def test_no_value_in_the_real_study_is_a_half_way_case(self):
        """Stated as a finding, not assumed: the study checks and reports it."""
        snapshot = load_snapshot(REPO_ROOT)
        results = build_results(snapshot, load_vectors(snapshot.root))
        assert results["display_study"]["any_half_way_value"] is False

    def test_summarize_rejects_a_missing_quintile(self):
        with pytest.raises(MetricsError, match=r"missing \['Q5'\]"):
            summarize({"Q1": 1.0, "Q2": 2.0, "Q3": 3.0, "Q4": 4.0})

    def test_summarize_rejects_a_nonfinite_score(self):
        with pytest.raises(MetricsError, match="is not finite"):
            summarize({"Q1": 1.0, "Q2": 2.0, "Q3": 3.0, "Q4": 4.0,
                       "Q5": float("nan")})


# ---------------------------------------------------------------------------
# gaps and nonconsecutive comparisons
# ---------------------------------------------------------------------------


class TestGapsAndNonconsecutiveComparisons:
    def test_a_reviewed_gap_is_a_calendar_slot_and_nothing_else(self, tmp_path):
        root = build_snapshot(
            tmp_path, months=("2026-01", "2026-03"), gaps=("2026-02",)
        )
        snapshot = load_snapshot(root)
        results = build_results(snapshot, load_vectors(snapshot.root))
        history = results["history"]
        assert history["calendar_month_count"] == 3
        assert history["observed_month_count"] == 2
        assert history["gap_month_count"] == 1
        gap = next(m for m in history["months"] if m["reference_period"] == "2026-02")
        assert gap["evidence_basis"] == "calendar_gap"
        assert gap["observed"] is False
        assert gap["scores"] is None
        assert gap["comparisons"] is None
        assert gap["reviewed_reason"] == "synthetic reviewed gap 2026-02"

    def test_two_reviewed_gaps_are_both_preserved_with_distinct_reasons(self, tmp_path):
        root = build_snapshot(
            tmp_path, months=("2026-01", "2026-04"), gaps=("2026-02", "2026-03")
        )
        snapshot = load_snapshot(root)
        history = build_results(snapshot, load_vectors(snapshot.root))["history"]
        gaps = [m for m in history["months"] if not m["observed"]]
        assert [g["reference_period"] for g in gaps] == ["2026-02", "2026-03"]
        assert len({g["reviewed_reason"] for g in gaps}) == 2

    def test_an_unexplained_missing_month_is_refused(self, tmp_path):
        """A silently missing month is not an acceptable result."""
        root = build_snapshot(tmp_path, months=("2026-01", "2026-03"), gaps=())
        snapshot = load_snapshot(root)
        with pytest.raises(StudyError, match="not a reviewed unavailable period"):
            build_results(snapshot, load_vectors(snapshot.root))

    def test_a_pair_across_a_gap_is_labelled_nonconsecutive(self, tmp_path):
        root = build_snapshot(
            tmp_path, months=("2026-01", "2026-03"), gaps=("2026-02",)
        )
        snapshot = load_snapshot(root)
        history = build_results(snapshot, load_vectors(snapshot.root))["history"]
        pairs = history["monthly_changes"]["pairs"]
        assert len(pairs) == 1
        pair = pairs[0]
        assert pair["consecutive"] is False
        assert pair["elapsed_months"] == 2
        assert pair["bridged_unavailable_periods"][0]["reference_period"] == "2026-02"
        assert history["monthly_changes"]["nonconsecutive_pairs"]

    def test_the_real_calendar_accounts_for_every_slot(self):
        """A relationship, not a fixed count, so a new release cannot break it."""
        snapshot = load_snapshot(REPO_ROOT)
        history = build_results(snapshot, load_vectors(snapshot.root))["history"]
        assert (history["observed_month_count"] + history["gap_month_count"]
                == history["calendar_month_count"])
        assert (history["reconstructed_row_count"]
                == history["published_row_count"])
        assert len(history["months"]) == history["calendar_month_count"]
        bases = {m["evidence_basis"] for m in history["months"]}
        assert bases <= {"direct_replay", "contribution_inversion",
                         "separate_vintage", "insufficient", "calendar_gap"}
        evidenced = 0
        for month in history["months"]:
            if month["evidence_basis"] in ("direct_replay", "contribution_inversion"):
                assert month["max_P_recovery_error_points"] <= POINT_TOLERANCE
                evidenced += 1
        # A relationship again, not a count: a month no path can score reports
        # no recovery error, and must not be asserted against one.
        assert evidenced == sum(
            1 for m in history["months"] if has_candidate_scores(m)
        )

    def test_the_real_gaps_come_from_the_reviewed_registry(self):
        snapshot = load_snapshot(REPO_ROOT)
        history = build_results(snapshot, load_vectors(snapshot.root))["history"]
        registry = json.loads(
            (REPO_ROOT / "registry/unavailable_periods.json").read_text()
        )
        listed = {e["release_id"] for e in registry["periods"]}
        observed_gaps = {m["reference_period"] for m in history["months"]
                         if not m["observed"]}
        assert observed_gaps <= listed
        for month in history["months"]:
            if not month["observed"]:
                assert month["reviewed_reason"]
                assert month["approved_in"]


# ---------------------------------------------------------------------------
# the snapshot contract
# ---------------------------------------------------------------------------


class TestTheSnapshotContract:
    def test_a_missing_required_input_is_named(self, valid_snapshot):
        (valid_snapshot / "registry/unavailable_periods.json").unlink()
        with pytest.raises(SnapshotError, match="unavailable_periods.json"):
            load_snapshot(valid_snapshot)

    def test_a_disagreeing_pair_of_cpi_files_refuses_a_direct_replay(self, tmp_path):
        root = build_snapshot(tmp_path, with_staging=True, staging_conflict=True)
        snapshot = load_snapshot(root)
        with pytest.raises(MixedSnapshotError, match="two different CPI vintages"):
            snapshot.coherent_cpi_sources("2026-01", "2025-01")

    def test_a_mixed_snapshot_is_refused_by_the_command_not_downgraded(
            self, tmp_path):
        """The refusal must not be a quiet fallback to weaker evidence.

        Two files disagreeing about a month the study would otherwise replay
        directly means the snapshot is not one input vintage. Falling back to
        the contribution path would still produce an answer, from thinner
        evidence, with nothing in the result saying so.
        """
        root = build_snapshot(tmp_path, with_staging=True, staging_conflict=True)
        snapshot = load_snapshot(root)
        with pytest.raises(SnapshotError, match="mixed snapshot"):
            build_results(snapshot, load_vectors(snapshot.root))

    def test_a_mixed_snapshot_may_be_studied_when_that_is_the_point(self, tmp_path):
        root = build_snapshot(tmp_path, with_staging=True, staging_conflict=True)
        snapshot = load_snapshot(root)
        results = build_results(snapshot, load_vectors(snapshot.root),
                                allow_mixed_snapshot=True)
        assert results["snapshot"]["mixed_snapshot_allowed"] is True
        affected = results["snapshot"]["mixed_snapshot_months"]
        assert [m["reference_period"] for m in affected] == ["2026-01", "2026-02"]
        assert "two different CPI vintages" in affected[0]["detail"]
        for case in results["case_audit"]["cases"]:
            verdict = case["paths_attempted"]["direct_replay"]
            assert verdict["status"] == "refused_mixed_snapshot"
            # The study still answers, on the other path -- but only because
            # the conflict was acknowledged on the command line.
            assert case["evidence_basis"] == "contribution_inversion"
        assert results["snapshot"]["cpi_cross_file_disagreements"]

    def test_a_coherent_snapshot_reports_no_mixed_months(self, tmp_path):
        root = build_snapshot(tmp_path, with_staging=True)
        snapshot = load_snapshot(root)
        results = build_results(snapshot, load_vectors(snapshot.root))
        assert results["snapshot"]["mixed_snapshot_months"] == []
        assert results["snapshot"]["mixed_snapshot_allowed"] is False

    def test_the_real_snapshot_is_not_a_mixed_snapshot(self):
        """It carries a real disagreement, but not on a month it replays.

        The preserved files disagree on CPI_OTHER for 2024. No month whose
        direct replay the study performs has two covering files that
        contradict each other, so the gate accepts the tree while still
        reporting the disagreement.
        """
        snapshot = load_snapshot(REPO_ROOT)
        results = build_results(snapshot, load_vectors(snapshot.root))
        assert results["snapshot"]["mixed_snapshot_months"] == []
        assert results["snapshot"]["cpi_cross_file_disagreements"]

    def test_the_real_snapshot_records_its_known_cpi_disagreement(self):
        """The preserved staging files really do disagree; it is reported."""
        snapshot = load_snapshot(REPO_ROOT)
        disagreements = snapshot.cpi_disagreements()
        assert disagreements, (
            "if the preserved CPI files ever agree everywhere, the "
            "mixed-snapshot guard stops being exercised by the real tree"
        )
        assert all(d["kind"] in ("value", "presence") for d in disagreements)

    def test_a_duplicate_period_in_a_cpi_file_is_refused(self, tmp_path):
        root = build_snapshot(tmp_path, with_staging=True)
        path = root / "data/staging/cpi_levels_main.json"
        doc = json.loads(path.read_text())
        doc["data"].append(doc["data"][0])
        path.write_text(json.dumps(doc))
        with pytest.raises(SnapshotError, match="more than once"):
            load_snapshot(root)

    def test_period_arithmetic_crosses_year_boundaries(self):
        assert shift_months("2026-01", -12) == "2025-01"
        assert shift_months("2026-01", -1) == "2025-12"
        assert shift_months("2025-12", 1) == "2026-01"
        assert month_range("2025-11", "2026-02") == [
            "2025-11", "2025-12", "2026-01", "2026-02"
        ]
        with pytest.raises(SnapshotError):
            shift_months("2026-13", 0)
        with pytest.raises(SnapshotError):
            month_range("2026-05", "2026-01")


# ---------------------------------------------------------------------------
# the vectors
# ---------------------------------------------------------------------------


class TestTheWeightVectors:
    def test_all_three_vectors_carry_the_reviewed_digests(self):
        vectors = load_vectors(REPO_ROOT)
        assert set(vectors) == set(VECTOR_IDS)
        for vector_id, vector in vectors.items():
            assert vector.numeric_digest == REVIEWED_DIGESTS[vector_id]
            for group in GROUP_IDS:
                assert vector.group_sum(group) == pytest.approx(1.0, abs=1e-9)

    def test_a_vector_whose_numbers_moved_is_refused(self, valid_snapshot, tmp_path):
        path = valid_snapshot / "data/curated/weights_by_group_2023.json"
        doc = json.loads(path.read_text())
        doc["rows"][0]["weight"] = doc["rows"][0]["weight"] * 1.000001
        path.write_text(json.dumps(doc))
        with pytest.raises(VectorError, match="does not carry the reviewed numbers"):
            load_published_vector(valid_snapshot)

    def test_a_duplicate_weight_key_is_refused(self, valid_snapshot):
        path = valid_snapshot / "data/curated/weights_by_group_2023.json"
        doc = json.loads(path.read_text())
        doc["rows"].append(doc["rows"][0])
        path.write_text(json.dumps(doc))
        with pytest.raises(VectorError, match="duplicate weight key"):
            load_published_vector(valid_snapshot)

    def test_an_unexpected_category_in_a_vector_is_refused(self, valid_snapshot):
        path = valid_snapshot / "data/curated/weights_by_group_2023.json"
        doc = json.loads(path.read_text())
        doc["rows"].append(
            {"group_id": "Q1", "category_id": "CPI_ALL_ITEMS", "weight": 0.0}
        )
        path.write_text(json.dumps(doc))
        with pytest.raises(VectorError, match="unexpected categories"):
            load_published_vector(valid_snapshot)

    def test_a_wrong_weights_year_is_refused(self, valid_snapshot):
        path = valid_snapshot / "data/curated/weights_by_group_2023.json"
        doc = json.loads(path.read_text())
        doc["weights_year"] = 2021
        path.write_text(json.dumps(doc))
        with pytest.raises(VectorError, match="not 2023"):
            load_published_vector(valid_snapshot)

    def test_an_unfrozen_fixture_is_refused(self, valid_snapshot):
        path = valid_snapshot / "tests/fixtures/ce_2023_required_cells.json"
        doc = json.loads(path.read_text())
        doc["frozen"] = False
        path.write_text(json.dumps(doc))
        with pytest.raises(VectorError, match="does not declare itself frozen"):
            load_candidate_vector(valid_snapshot, "C")

    def test_the_candidate_fixture_matches_the_reviewed_candidate_artifact(self):
        """The fixture is only usable because PR #50 proved it equals the build."""
        fixture = json.loads(
            (REPO_ROOT / "tests/fixtures/ce_2023_required_cells.json").read_text()
        )
        for vector_id in ("C", "A"):
            assert (fixture["variants"][vector_id]["numeric_digest"]
                    == REVIEWED_DIGESTS[vector_id])

    def test_P_C_and_A_are_three_different_vectors(self):
        vectors = load_vectors(REPO_ROOT)
        digests = {v.numeric_digest for v in vectors.values()}
        assert len(digests) == 3
        # And the correction really does move Food and beverages the most.
        deltas = {
            c: abs(vectors["C"].weight("Q1", c) - vectors["P"].weight("Q1", c))
            for c in CATEGORY_IDS
        }
        assert max(deltas, key=deltas.get) == "CPI_FOOD_BEVERAGES"


# ---------------------------------------------------------------------------
# output handling, determinism and the command
# ---------------------------------------------------------------------------


class TestOutputHandling:
    def test_two_clean_runs_are_byte_identical(self, valid_snapshot, tmp_path):
        snapshot = load_snapshot(valid_snapshot)
        vectors = load_vectors(snapshot.root)
        first, second = tmp_path / "run1", tmp_path / "run2"
        write_results(build_results(snapshot, vectors), first)
        write_results(build_results(load_snapshot(valid_snapshot),
                                    load_vectors(snapshot.root)), second)
        for name in ("results.json", "history_months.json",
                     "evidence_inventory.json", "data_dictionary.json"):
            assert (first / name).read_bytes() == (second / name).read_bytes()

    def test_an_existing_file_is_never_overwritten(self, valid_snapshot, tmp_path):
        snapshot = load_snapshot(valid_snapshot)
        results = build_results(snapshot, load_vectors(snapshot.root))
        out = tmp_path / "out"
        out.mkdir()
        (out / "results.json").write_text("keep me")
        (out / "unrelated.txt").write_text("keep me too")
        with pytest.raises(FileExistsError, match="refusing to overwrite"):
            write_results(results, out)
        assert (out / "results.json").read_text() == "keep me"
        assert (out / "unrelated.txt").read_text() == "keep me too"
        # Nothing at all was written, not even the file that had no clash.
        assert not (out / "data_dictionary.json").exists()

    def test_an_output_path_is_not_permission_to_delete(self, valid_snapshot, tmp_path):
        snapshot = load_snapshot(valid_snapshot)
        results = build_results(snapshot, load_vectors(snapshot.root))
        out = tmp_path / "out"
        out.mkdir()
        (out / "precious.json").write_text('{"keep": true}')
        write_results(results, out)
        assert json.loads((out / "precious.json").read_text()) == {"keep": True}

    def test_results_carry_no_timestamp_or_machine_detail(self, valid_snapshot,
                                                          tmp_path):
        snapshot = load_snapshot(valid_snapshot)
        results = build_results(snapshot, load_vectors(snapshot.root))
        out = tmp_path / "out"
        write_results(results, out)
        text = (out / "results.json").read_text()
        for marker in ("generated_at", "python_version", "platform",
                       "snapshot_root", str(valid_snapshot)):
            assert marker not in text, f"{marker!r} leaked into results.json"

    def test_run_metadata_is_separate_and_optional(self, valid_snapshot, tmp_path):
        snapshot = load_snapshot(valid_snapshot)
        results = build_results(snapshot, load_vectors(snapshot.root))
        without = tmp_path / "without"
        write_results(results, without)
        assert not (without / "run_metadata.json").exists()
        with_meta = tmp_path / "with"
        write_results(results, with_meta,
                      run_metadata={"generated_at": "2026-01-01T00:00:00Z"})
        assert (with_meta / "run_metadata.json").exists()
        assert (without / "results.json").read_bytes() == \
               (with_meta / "results.json").read_bytes()

    def test_every_output_is_labelled_research_only(self, valid_snapshot, tmp_path):
        snapshot = load_snapshot(valid_snapshot)
        results = build_results(snapshot, load_vectors(snapshot.root))
        out = tmp_path / "out"
        write_results(results, out)
        for name in ("results.json", "history_months.json",
                     "evidence_inventory.json", "data_dictionary.json"):
            doc = json.loads((out / name).read_text())
            assert doc["research_only"] is True
        doc = json.loads((out / "results.json").read_text())
        assert "RESEARCH ONLY" in doc["notice"]
        for vector in doc["vectors"].values():
            assert vector["authorized_for_publication"] is False

    def test_the_command_runs_offline_against_a_snapshot(self, valid_snapshot,
                                                        tmp_path, capsys):
        from research.ce_weight_impact.__main__ import main
        out = tmp_path / "cli"
        code = main(["--snapshot-root", str(valid_snapshot),
                     "--out-dir", str(out), "--print-summary"])
        assert code == 0
        assert (out / "results.json").is_file()
        captured = capsys.readouterr().out
        assert "RESEARCH ONLY" in captured

    def test_the_command_refuses_to_clobber_and_reports_it(self, valid_snapshot,
                                                           tmp_path, capsys):
        from research.ce_weight_impact.__main__ import main
        out = tmp_path / "cli"
        assert main(["--snapshot-root", str(valid_snapshot),
                     "--out-dir", str(out)]) == 0
        before = (out / "results.json").read_bytes()
        assert main(["--snapshot-root", str(valid_snapshot),
                     "--out-dir", str(out)]) == 2
        assert (out / "results.json").read_bytes() == before
        assert "refusing to overwrite" in capsys.readouterr().err

    def test_the_command_reports_a_bad_snapshot_root(self, tmp_path, capsys):
        from research.ce_weight_impact.__main__ import main
        assert main(["--snapshot-root", str(tmp_path / "nowhere")]) == 2
        assert "SnapshotError" in capsys.readouterr().err

    def test_the_data_dictionary_defines_every_evidence_basis(self):
        dictionary = data_dictionary()
        assert set(dictionary["evidence_basis"]) == {
            "direct_replay", "contribution_inversion", "separate_vintage",
            "insufficient", "calendar_gap", "artifact_unavailable",
        }
        assert set(dictionary["input_category"]) >= {
            "verified", "substituted_series", "ambiguous", "unrecognised",
            "not_assessed",
        }
        assert set(dictionary["slack_corroboration"]) >= {
            "corroborated", "mixed", "contradicted", "uncorroborated",
        }
        assert set(dictionary["vectors"]) == set(VECTOR_IDS)
        assert "dmi_income_pressure_gap" in dictionary["legacy_fields"]
        assert "mode" in dictionary["snapshot"]
        assert "population_check" in dictionary["pr50_adjudication"]


# ---------------------------------------------------------------------------
# the identities the whole study rests on
# ---------------------------------------------------------------------------


class TestTheIdentities:
    def test_the_additive_identity_holds_on_every_scored_case(self):
        snapshot = load_snapshot(REPO_ROOT)
        results = build_results(snapshot, load_vectors(snapshot.root))
        checked = 0
        for block in (results["case_audit"]["cases"],
                      results["history"]["months"]):
            for case in block:
                identity = case.get("additive_identity")
                if not identity:
                    continue
                checked += 1
                assert identity["holds"], case["case_id"]
                assert identity["max_abs_residual_points"] <= POINT_TOLERANCE
        assert checked > 0

    def test_slack_cancels_out_of_every_weight_comparison(self):
        """Proved, not assumed: it is what lets Slack Plus be reported apart."""
        snapshot = load_snapshot(REPO_ROOT)
        results = build_results(snapshot, load_vectors(snapshot.root))
        identity = results["case_audit"]["specification_identity"]
        assert identity["pairs_tested"] > 0
        assert identity["holds"]
        assert identity["max_abs_difference_points"] <= POINT_TOLERANCE

    def test_contributions_sum_to_their_quintile_inflation(self):
        snapshot = load_snapshot(REPO_ROOT)
        results = build_results(snapshot, load_vectors(snapshot.root))
        checked = 0
        for case in results["case_audit"]["cases"]:
            if not has_candidate_scores(case):
                continue
            checked += 1
            for vector_id in VECTOR_IDS:
                scores = case["scores"][vector_id]
                for group in GROUP_IDS:
                    assert math.fsum(scores["contributions"][group].values()) \
                        == pytest.approx(scores["inflation_by_group"][group],
                                         abs=POINT_TOLERANCE)
        assert checked > 0

    def test_the_log_space_decomposition_reconciles_with_the_points_change(self):
        snapshot = load_snapshot(REPO_ROOT)
        results = build_results(snapshot, load_vectors(snapshot.root))
        attribution = results["case_audit"]["category_attribution"]["cases"]
        assert attribution
        for per_case in attribution.values():
            for per_comparison in per_case.values():
                for per_group in per_comparison.values():
                    assert per_group["log_space_residual"] <= 1e-15
                    assert per_group[
                        "nonlinear_reconciliation_residual_points"] <= POINT_TOLERANCE

    def test_scoring_is_independent_of_category_order(self):
        vectors = load_vectors(REPO_ROOT)
        forward = score_vector(vectors["C"], BASE_RELATIVES, 4.0,
                               alpha=ALPHA, scale_factor=SCALE)
        shuffled = score_vector(
            vectors["C"], dict(reversed(list(BASE_RELATIVES.items()))), 4.0,
            alpha=ALPHA, scale_factor=SCALE,
        )
        for group in GROUP_IDS:
            assert forward.inflation[group] == shuffled.inflation[group]

    def test_the_published_series_reconciles_with_exactly_one_artifact_per_month(self):
        snapshot = load_snapshot(REPO_ROOT)
        series = load_series(snapshot)
        artifacts = discover_artifacts(snapshot)
        baseline = [a for a in artifacts if a.spec_id == "baseline"]
        reconciling = [a for a in baseline if a.reconciles_with_series]
        assert len(reconciling) == len(series.observed)
        assert {a.reference_period for a in reconciling} == set(series.observed)

    def test_a_separate_vintage_artifact_is_recorded_and_not_preferred(self):
        """The real tree carries one; it must be visible and excluded."""
        snapshot = load_snapshot(REPO_ROOT)
        history = build_results(snapshot, load_vectors(snapshot.root))["history"]
        duplicates = history["duplicate_or_variant_artifacts"]
        assert duplicates, (
            "if the duplicate 2024-11 artifact is ever removed, this guard "
            "stops proving that a non-reconciling duplicate is reported"
        )
        for entry in duplicates:
            assert entry["max_abs_difference_from_series_points"] > POINT_TOLERANCE
            assert "neither preferred nor discarded" in entry["verdict"]


# ---------------------------------------------------------------------------
# separate input vintages
# ---------------------------------------------------------------------------


class TestSeparateInputVintages:
    def test_inputs_that_do_not_reproduce_P_become_a_starred_reconstruction(
            self, tmp_path):
        """P* − P is an input residual, kept apart from the weight impact."""
        root = build_snapshot(tmp_path, with_staging=True)
        # Move one preserved level so the replay no longer reproduces P, while
        # the published contributions stay internally consistent.
        path = root / "data/staging/cpi_levels_main.json"
        doc = json.loads(path.read_text())
        for row in doc["data"]:
            if row["period"] == "2026-01":
                row["CPI_HOUSING"] = row["CPI_HOUSING"] * 1.002
        path.write_text(json.dumps(doc))

        snapshot = load_snapshot(root)
        results = build_results(snapshot, load_vectors(snapshot.root))
        case = next(c for c in results["case_audit"]["cases"]
                    if c["reference_period"] == "2026-01")
        assert case["paths_attempted"]["direct_replay"]["status"] == "vintage_mismatch"
        # The case itself falls back to the contribution path and still
        # reproduces P exactly.
        assert case["evidence_basis"] == "contribution_inversion"
        assert case["max_P_recovery_error_points"] <= POINT_TOLERANCE
        # And the other vintage is reported beside it, clearly starred.
        residual = case["separate_vintage_reconstruction"]
        assert residual["label"] == "P*/C*/A*"
        assert residual["max_abs_P_star_minus_P_points"] > POINT_TOLERANCE
        assert "never attributed to the weight correction" in residual["treatment"]
        assert set(residual["scores"]) == set(VECTOR_IDS)

    @staticmethod
    def _divergent_snapshot(tmp_path):
        """A snapshot that genuinely produces every ineligible evidence basis.

        PR #51's version of this test built a clean fixture, so
        ``excluded_months`` was empty and its loop body never executed. Nothing
        was proved, and the assertion inside it could not have failed in any
        case: it compared one string against two different values with ``or``,
        and a string that is not ``"contribution_inversion"`` is still not
        ``"direct_replay"``, so one side always held. Replacing the operator
        alone would have left the loop running over nothing.

        This fixture instead produces all four ineligible bases at once:

        ``insufficient``
            2026-02, whose contributions were not generated from one common
            relative per category and whose staging levels do not reproduce it
            either, so neither evidence path can score it.
        ``calendar_gap``
            2026-03, a reviewed unavailable period.
        ``artifact_unavailable``
            2026-06, published in the series with no release document.
        a starred alternative
            2026-02 and 2026-04, whose staging levels cover both endpoints and
            do not reproduce the published P, so ``P*/C*/A*`` is generated on
            that other vintage.
        """
        root = build_snapshot(
            tmp_path,
            months=("2026-01", "2026-02", "2026-04", "2026-05", "2026-06"),
            gaps=("2026-03",),
            unscorable_months=("2026-02",),
            with_staging=True,
        )
        levels = root / "data/staging/cpi_levels_main.json"
        doc = json.loads(levels.read_text())
        for row in doc["data"]:
            if row["period"] in ("2026-02", "2026-04"):
                row["CPI_OTHER"] *= 1.02
        levels.write_text(json.dumps(doc))

        (root / "data/outputs/dmi_release_2026-06.json").unlink()
        manifest = root / "data/outputs/releases.json"
        entries = json.loads(manifest.read_text())
        entries["releases"] = [r for r in entries["releases"]
                               if r["release_id"] != "2026-06"]
        entries["current_release_id"] = "2026-05"
        manifest.write_text(json.dumps(entries))
        return root

    ELIGIBLE = ("direct_replay", "contribution_inversion")

    def test_a_starred_reconstruction_is_excluded_from_the_impact_aggregate(
            self, tmp_path):
        root = self._divergent_snapshot(tmp_path)
        snapshot = load_snapshot(root)
        history = build_results(snapshot, load_vectors(snapshot.root))["history"]
        impact = history["impact"]
        months = {m["reference_period"]: m for m in history["months"]}

        # 1. The alternative was generated, and it is a different answer.
        starred = {p: m["separate_vintage_reconstruction"]
                   for p, m in months.items()
                   if m.get("separate_vintage_reconstruction")}
        assert sorted(starred) == ["2026-02", "2026-04"]
        for period, residual in starred.items():
            assert residual["label"] == "P*/C*/A*"
            assert residual["max_abs_P_star_minus_P_points"] > 1e-6, period
            assert any(v != 0.0 for v in
                       residual["P_star_minus_P_by_quintile_points"].values())
            # and it moves the very figures the aggregate is built from
            same_input = months[period].get("comparisons")
            if same_input:
                assert residual["comparisons"] != same_input

        # 2. Every ineligible basis is actually present, so the checks below
        #    run over something.
        bases = {m["evidence_basis"] for m in history["months"]}
        assert {"insufficient", "calendar_gap", "artifact_unavailable"} <= bases
        assert bases & set(self.ELIGIBLE)

        # 3. Membership, both ways. Not "every excluded month is ineligible",
        #    which says nothing about what got in, but set equality between
        #    what entered the aggregate and what was eligible to.
        eligible = {
            m["reference_period"] for m in history["months"]
            if m.get("observed") and m["evidence_basis"] in self.ELIGIBLE
            and m.get("comparisons")
        }
        excluded = {e["reference_period"] for e in impact["excluded_months"]}
        every_slot = {m["reference_period"] for m in history["months"]}
        assert eligible == {"2026-01", "2026-04", "2026-05"}
        assert excluded == every_slot - eligible
        assert eligible & excluded == set()
        assert eligible | excluded == every_slot
        for entry in impact["excluded_months"]:
            month = months[entry["reference_period"]]
            assert not (month.get("observed")
                        and month["evidence_basis"] in self.ELIGIBLE
                        and month.get("comparisons")), entry

        # 4. Counts, from the population rather than from a constant.
        assert impact["comparable_month_count"] == len(eligible)
        assert impact["comparable_month_count"] + len(excluded) == len(every_slot)
        assert impact["comparable_period_range"] == [min(eligible), max(eligible)]

        # 5. The numerical summaries, recomputed here from the eligible months
        #    alone, agree to the point tolerance.
        for name, _, _ in COMPARISONS:
            reported = impact[name]["summary_metrics"]
            for metric in ("dmi_median", "dmi_stress", "income_pressure_spread",
                           "income_pressure_tilt"):
                values = [months[p]["comparisons"][name][metric]
                          for p in sorted(eligible)]
                assert reported[metric]["largest_absolute_change_points"] == \
                    pytest.approx(max(abs(v) for v in values), abs=1e-10, rel=0)
                assert reported[metric]["signed_mean_points"] == pytest.approx(
                    math.fsum(values) / len(values), abs=1e-10, rel=0
                )
                assert reported[metric]["mean_absolute_movement_points"] == \
                    pytest.approx(math.fsum(abs(v) for v in values) / len(values),
                                  abs=1e-10, rel=0)
                assert (reported[metric]["months_increased"]
                        + reported[metric]["months_decreased"]
                        + reported[metric]["months_unchanged"]) == len(eligible)

    def test_seeded_contamination_of_the_aggregate_is_detected(self, tmp_path):
        """The exclusion test can fail.

        A test that passes on the study as it stands proves nothing unless it
        would fail on a study that let an ineligible month in. This seeds that
        contamination into the summary and checks each assertion of the test
        above notices.
        """
        root = self._divergent_snapshot(tmp_path)
        snapshot = load_snapshot(root)
        history = build_results(snapshot, load_vectors(snapshot.root))["history"]
        months = {m["reference_period"]: m for m in history["months"]}
        eligible = sorted(
            m["reference_period"] for m in history["months"]
            if m.get("observed") and m["evidence_basis"] in self.ELIGIBLE
            and m.get("comparisons")
        )
        intruder = "2026-02"
        assert months[intruder]["evidence_basis"] not in self.ELIGIBLE
        assert months[intruder].get("comparisons") is None
        # Its only figures are the starred ones, computed on the other input
        # vintage. Those are the values that must never reach the aggregate,
        # so those are what this seeds.
        starred = months[intruder]["separate_vintage_reconstruction"]["comparisons"]

        detected = 0
        for name, _, _ in COMPARISONS:
            for metric in ("dmi_median", "dmi_stress", "income_pressure_spread",
                           "income_pressure_tilt"):
                clean = [months[p]["comparisons"][name][metric]
                         for p in eligible]
                dirty = clean + [starred[name][metric]]
                reported = history["impact"][name]["summary_metrics"][metric]
                assert reported["signed_mean_points"] == pytest.approx(
                    math.fsum(clean) / len(clean), abs=1e-10, rel=0
                )
                # the contaminated mean is a different number, so an aggregate
                # that had included the intruder would have failed the check
                if abs(math.fsum(dirty) / len(dirty)
                       - math.fsum(clean) / len(clean)) > 1e-10:
                    detected += 1
                assert reported["months_increased"] + \
                    reported["months_decreased"] + \
                    reported["months_unchanged"] == len(eligible)
        # the seeded value really does move the summaries, on every metric of
        # every contrast, so the assertions above are not vacuous
        assert detected == len(COMPARISONS) * 4

        # and the membership assertion itself: with the intruder added, the
        # set equality the test above relies on no longer holds
        excluded = {e["reference_period"] for e in history["impact"]["excluded_months"]}
        assert (set(eligible) | {intruder}) & excluded == {intruder}
        assert set(eligible) & excluded == set()


# ---------------------------------------------------------------------------
# the package is syntax-checked here, because CI's roots are fixed
# ---------------------------------------------------------------------------


class TestThePackageParsesAtTheMinimumFeatureLevel:
    def test_every_research_module_parses_against_python_3_12(self):
        """PR CI's compileall and AST roots are fixed in .github and exclude
        ``research``. This workflow file is out of scope for this change, so
        the same guarantee is asserted here instead: every module under
        ``research/`` must parse at the 3.12 feature set, which is the minimum
        supported version and the production runtime.
        """
        import ast
        modules = sorted((REPO_ROOT / "research").rglob("*.py"))
        assert modules, "the research package should contain modules"
        for path in modules:
            ast.parse(path.read_text(), filename=str(path),
                      feature_version=(3, 12))

    def test_nothing_in_the_package_writes_outside_a_named_directory(self):
        """A crude but effective guard: no module names a production path."""
        forbidden = ("data/curated/weights_by_group", "data/outputs/published/",
                     "deploy/", "web/", "registry/policies/")
        for path in sorted((REPO_ROOT / "research").rglob("*.py")):
            text = path.read_text()
            for marker in forbidden:
                if marker in text:
                    # Reading such a path is fine; writing to one is not.
                    for line in text.splitlines():
                        if marker in line:
                            assert "write_text" not in line and "open(" not in line, (
                                f"{path.name} may write to a production path: {line}"
                            )


class TestAMonthTheEvidenceCannotScore:
    """A published month no path can invert must not break the study.

    This is the fault the forward-compatibility scenarios found. A month the
    evidence cannot support still carries a ``scores`` key, holding an explicit
    ``null`` per vector so the absence is stated rather than left out. That
    makes the key a non-empty dict, so ``if case["scores"]`` passes and the next
    line reads ``["dmi_median"]`` off a ``None``. Seven of the nine scenarios
    hit it, because each publishes a simulated release whose per-quintile
    contributions do not share one price relative per category.
    """

    def test_the_inversion_refuses_a_month_built_from_inconsistent_quintiles(
            self, tmp_path):
        root = build_snapshot(
            tmp_path, months=("2026-01", "2026-02", "2026-03"),
            unscorable_months=("2026-02",),
        )
        snapshot = load_snapshot(root)
        artifact = next(
            a for a in discover_artifacts(snapshot)
            if a.reference_period == "2026-02"
        )
        verdict = _try_inversion(artifact, load_vectors(root)["P"])
        assert verdict["status"] == "failed"
        assert "do not agree" in verdict["detail"]

    def test_the_study_still_builds_and_names_the_month_it_could_not_score(
            self, tmp_path):
        root = build_snapshot(
            tmp_path, months=("2026-01", "2026-02", "2026-03"),
            unscorable_months=("2026-02",),
        )
        snapshot = load_snapshot(root)
        history = build_results(snapshot, load_vectors(root))["history"]

        by_period = {m["reference_period"]: m for m in history["months"]}
        assert by_period["2026-02"]["evidence_basis"] == "insufficient"
        assert by_period["2026-02"]["scores"] == {"P": None, "C": None, "A": None}
        assert not has_candidate_scores(by_period["2026-02"])
        assert has_candidate_scores(by_period["2026-01"])

        named = history["monthly_changes"]["observed_months_without_candidate_scores"]
        assert [m["reference_period"] for m in named] == ["2026-02"]
        assert named[0]["evidence_basis"] == "insufficient"

    def test_the_pair_spanning_it_carries_its_true_elapsed_count(self, tmp_path):
        """Not silently bridged: the two-month span is stated as two months."""
        root = build_snapshot(
            tmp_path, months=("2026-01", "2026-02", "2026-03"),
            unscorable_months=("2026-02",),
        )
        snapshot = load_snapshot(root)
        changes_ = build_results(snapshot, load_vectors(root))["history"][
            "monthly_changes"]
        pairs = {(p["from_period"], p["to_period"]): p for p in changes_["pairs"]}
        assert list(pairs) == [("2026-01", "2026-03")]
        pair = pairs[("2026-01", "2026-03")]
        assert pair["elapsed_months"] == 2
        assert pair["consecutive"] is False
        # 2026-02 is not a reviewed gap, so it is not reported as one.
        assert pair["bridged_unavailable_periods"] == []
        assert pair["bridged_unscored_periods"] == ["2026-02"]

    def test_it_is_excluded_from_the_historical_impact_and_counted(self, tmp_path):
        root = build_snapshot(
            tmp_path, months=("2026-01", "2026-02", "2026-03"),
            unscorable_months=("2026-02",),
        )
        snapshot = load_snapshot(root)
        impact = build_results(snapshot, load_vectors(root))["history"]["impact"]
        assert impact["comparable_month_count"] == 2
        assert {e["reference_period"] for e in impact["excluded_months"]} == {"2026-02"}

    def test_the_display_study_skips_it_rather_than_crashing(self, tmp_path):
        root = build_snapshot(
            tmp_path, months=("2026-01", "2026-02", "2026-03"),
            slack_plus_months=(),
            unscorable_months=("2026-01",),
        )
        snapshot = load_snapshot(root)
        results = build_results(snapshot, load_vectors(root))
        scored = {c["case_id"] for c in results["display_study"]["cases"]}
        assert "2026-01|baseline" not in scored

    def test_the_endpoint_study_refuses_an_unscored_endpoint(self, tmp_path):
        """Present but null is not the same as present and scored."""
        case_audit = {
            "cases": [
                {"case_id": "2026-09|baseline",
                 "scores": {"P": None, "C": None, "A": None}},
                {"case_id": "2026-11|baseline",
                 "scores": {"P": None, "C": None, "A": None}},
            ]
        }
        study = run_endpoint_study(case_audit)
        assert study["status"] == "unavailable"
        assert "scored cases" in study["detail"]

    def test_the_predicate_rejects_every_partial_shape(self):
        assert has_candidate_scores(None) is False
        assert has_candidate_scores({}) is False
        assert has_candidate_scores({"scores": None}) is False
        assert has_candidate_scores({"scores": {}}) is False
        assert has_candidate_scores(
            {"scores": {"P": {}, "C": {}, "A": None}}) is False
        assert has_candidate_scores(
            {"scores": {"P": {}, "C": {}, "A": {}}}) is True


# ---------------------------------------------------------------------------
# which CPI series a preserved file actually carries
# ---------------------------------------------------------------------------


class TestSeriesIdentity:
    def test_the_registry_is_the_authority_on_what_a_category_is(self):
        catalog = load_series_catalog(REPO_ROOT)
        assert catalog["CPI_OTHER"].series_id == "CUUR0000SAG"
        assert catalog["CPI_OTHER"].label == "Other goods and services"
        assert catalog["CPI_ALL_ITEMS"].series_id == "CUUR0000SA0"
        assert catalog["CPI_ALL_ITEMS"].label == "All items"

    def test_the_reference_rows_are_hash_checked_on_load(self, tmp_path):
        root = tmp_path / "root"
        (root / "research/inputs").mkdir(parents=True)
        for name in ("bls_cpi_u_other_vs_all_items_2023_2024.csv",
                     "SHA256SUMS.txt"):
            shutil.copy(REPO_ROOT / "research/inputs" / name,
                        root / "research/inputs" / name)
        assert load_reference_series(root)

        csv_path = root / "research/inputs/bls_cpi_u_other_vs_all_items_2023_2024.csv"
        csv_path.write_text(csv_path.read_text().replace("299.170", "299.171"))
        with pytest.raises(SeriesIdentityError,
                           match="does not match its recorded checksum"):
            load_reference_series(root)

    def test_every_reference_row_says_whether_it_was_verified(self):
        series = load_reference_series(REPO_ROOT)
        assert sorted(series) == ["CUUR0000SA0", "CUUR0000SAG"]
        for sid, entry in series.items():
            assert len(entry.levels) == 24, sid
            assert set(entry.verified) == set(entry.levels), sid
            assert all(url.startswith("https://www.bls.gov/")
                       for url in entry.sources.values()), sid
        verified = sum(1 for e in series.values()
                       for ok in e.verified.values() if ok)
        assert verified == 9

    def test_the_preserved_files_carry_two_different_series(self):
        """The finding, stated as a test.

        Every one of the 24 CPI_OTHER cells in the earlier file is All items to
        the printed digit, and none is Other goods and services; the later
        files are the other way round. A revision to one series does not
        reproduce a different series two dozen times, so this is a category
        substitution and not a vintage conflict.
        """
        reference = load_reference_series(REPO_ROOT)
        verdicts = {}
        for name in ("2023_2024", "2024_2025", "2025_2026"):
            doc = json.loads(
                (REPO_ROOT / f"data/staging/cpi_levels_{name}.json").read_text()
            )
            levels = {row["period"]: row for row in doc["data"]}
            verdicts[name] = classify_levels(levels, reference)

        early = verdicts["2023_2024"]
        assert early["exact_match_series"] == ["CUUR0000SA0"]
        assert early["substituted_series"] == ["CUUR0000SA0"]
        assert early["carries_the_registry_series"] is False
        assert early["by_series"]["CUUR0000SA0"]["periods_compared"] == 24
        assert early["by_series"]["CUUR0000SA0"]["periods_matching"] == 24
        assert early["by_series"]["CUUR0000SAG"]["periods_matching"] == 0

        for name in ("2024_2025", "2025_2026"):
            later = verdicts[name]
            assert later["exact_match_series"] == ["CUUR0000SAG"], name
            assert later["carries_the_registry_series"] is True, name
            assert later["substituted_series"] == [], name
            assert later["by_series"]["CUUR0000SAG"]["periods_matching"] == 12, name
            assert later["by_series"]["CUUR0000SA0"]["periods_matching"] == 0, name

    def test_the_two_later_files_agree_with_each_other(self):
        docs = {}
        for name in ("2024_2025", "2025_2026"):
            doc = json.loads(
                (REPO_ROOT / f"data/staging/cpi_levels_{name}.json").read_text()
            )
            docs[name] = {row["period"]: row for row in doc["data"]}
        shared = sorted(set(docs["2024_2025"]) & set(docs["2025_2026"]))
        assert len(shared) == 21
        for period in shared:
            for category in CATEGORY_IDS:
                assert docs["2024_2025"][period][category] == \
                    docs["2025_2026"][period][category], (period, category)

    def test_the_category_effect_is_signed_registry_minus_substituted(self):
        reference = load_reference_series(REPO_ROOT)
        weights = _published_weights()
        flat = {g: {c: weights[(g, c)] for c in CATEGORY_IDS} for g in GROUP_IDS}
        others = {c: 0.0 for c in CATEGORY_IDS}
        effect = category_effect(
            flat, others,
            reference["CUUR0000SA0"], reference["CUUR0000SAG"],
            "2024-12", "2023-12", group_ids=GROUP_IDS,
        )
        assert effect["sign_convention"] == (
            "Other goods and services minus All items"
        )
        # Other goods and services rose faster over that window, so moving to
        # the intended category raises every quintile
        assert all(v > 0 for v in
                   effect["inflation_change_points_by_group"].values())
        assert effect["median_change_points"] == pytest.approx(
            sorted(effect["inflation_change_points_by_group"].values())[2],
            abs=0,
        )


class TestTheTwoJudgmentsAreKeptApart:
    def test_december_2024_reproduces_and_still_fails_the_category_test(self):
        """A reproduction under the wrong category certifies nothing.

        December 2024 is the case that separates the two judgments: its
        recorded computation reproduces the published figures exactly, and the
        input it used is All items rather than the Other goods and services the
        registry maps the category to.
        """
        snapshot = load_snapshot(REPO_ROOT)
        results = build_results(snapshot, load_vectors(snapshot.root))
        summary = results["history"]["input_category_summary"]

        judgments = summary["judgment_2_input_category_verified"]
        assert judgments["by_status"]["substituted_series"] == \
            [CATEGORY_EXCEPTION_PERIOD]
        assert judgments["by_status"]["verified"] == [
            f"2024-{m:02d}" for m in range(1, 12)
        ]

        comparison = results["history"]["input_category_comparison"]
        assert comparison["research_only"] is True
        assert comparison["affected_case_count"] == 1
        affected = comparison["affected_cases"][0]
        assert affected["case_id"] == f"{CATEGORY_EXCEPTION_PERIOD}|baseline"
        assert affected["computation_reproducible"] is True
        assert affected["input_category_verified"] is False
        assert affected["reconciles_with_published_series"] is True

    def test_the_category_effect_is_not_folded_into_any_weight_comparison(self):
        """It is an input defect, and the aggregates must not absorb it."""
        snapshot = load_snapshot(REPO_ROOT)
        results = build_results(snapshot, load_vectors(snapshot.root))
        history = results["history"]
        effect = history["input_category_comparison"]["affected_cases"][0]
        magnitude = abs(effect["largest_absolute_change_points"])
        assert magnitude > 1e-3

        # the December month's own reported comparisons are the same-input
        # ones, computed on the relatives as used, with no category term added
        december = next(m for m in history["months"]
                        if m["reference_period"] == CATEGORY_EXCEPTION_PERIOD)
        for name, before, after in COMPARISONS:
            reported = december["comparisons"][name]
            for group in GROUP_IDS:
                direct = (december["scores"][after]["dmi_by_group"][group]
                          - december["scores"][before]["dmi_by_group"][group])
                assert reported["dmi_by_group"][group] == pytest.approx(
                    direct, abs=1e-10, rel=0
                )

    def test_fifteen_direct_replays_are_not_fifteen_matched_inputs(self):
        snapshot = load_snapshot(REPO_ROOT)
        results = build_results(snapshot, load_vectors(snapshot.root))
        replays = results["history"]["input_category_summary"]["direct_replays"]
        assert replays["count"] == 15
        assert replays["price_inputs_matched"] == 15
        # four of them have a preserved labour reading that disagrees
        assert replays["slack_corroboration_counts"] == {
            "corroborated": 11, "mixed": 4,
        }
        assert replays["fully_matched_input_replay_count"] == 11
        assert replays["slack_corroboration"]["mixed"] == [
            "2025-02", "2025-05", "2025-07", "2025-11",
        ]


class TestSlackCorroborationGatesTheCertification:
    @staticmethod
    def _slack_snapshot(tmp_path, *, value=None, remove=False):
        root = build_snapshot(tmp_path, months=("2026-01", "2026-02"),
                              slack_plus_months=("2026-01",), with_staging=True)
        path = root / "data/staging/slack_u6_main.json"
        path.write_text(json.dumps(
            [] if remove else [{"period": "2026-01", "value": value}]
        ))
        if remove:
            path.unlink()
        return root

    def test_an_agreeing_reading_corroborates(self, tmp_path):
        root = self._slack_snapshot(tmp_path, value=7.5)
        snapshot = load_snapshot(root)
        case = next(
            c for c in build_results(snapshot, load_vectors(snapshot.root))
            ["case_audit"]["cases"] if c["case_id"] == "2026-01|slack_plus"
        )
        direct = case["paths_attempted"]["direct_replay"]
        assert direct["status"] == "supported"
        assert direct["slack_corroboration"] == "corroborated"
        assert direct["matched_input_replay"] is True

    def test_a_contradicting_reading_refuses_the_certification(self, tmp_path):
        root = self._slack_snapshot(tmp_path, value=18.0)
        snapshot = load_snapshot(root)
        results = build_results(snapshot, load_vectors(snapshot.root))
        case = next(c for c in results["case_audit"]["cases"]
                    if c["case_id"] == "2026-01|slack_plus")
        direct = case["paths_attempted"]["direct_replay"]
        assert direct["status"] == "refused_contradicted_slack"
        assert direct["slack_corroboration"] == "contradicted"
        assert "18.0" in direct["slack_corroboration_detail"]
        assert direct.get("matched_input_replay") is None
        # the published observation and the weight comparison both survive:
        # national slack cancels out of every difference between vectors
        assert case["evidence_basis"] == "contribution_inversion"
        assert case["slack"] == 7.5
        assert case["scores"]["P"] is not None

    def test_an_absent_reading_is_uncorroborated_not_matched(self, tmp_path):
        root = self._slack_snapshot(tmp_path, remove=True)
        snapshot = load_snapshot(root)
        case = next(
            c for c in build_results(snapshot, load_vectors(snapshot.root))
            ["case_audit"]["cases"] if c["case_id"] == "2026-01|slack_plus"
        )
        direct = case["paths_attempted"]["direct_replay"]
        assert direct["status"] == "supported"
        assert direct["slack_corroboration"] == "uncorroborated"
        assert direct["matched_input_replay"] is False
        assert "not a fully matched replay" in direct["matched_input_detail"]
        assert direct["slack_inputs"] == []
        assert case["slack"] == 7.5
        assert case["scores"]["P"] is not None


class TestDatedClaimsAreBoundToTheirPopulation:
    def test_the_population_check_answers_for_whatever_tree_it_is_given(self):
        """The gate, not the snapshot.

        Asserting that this checkout holds exactly the nineteen reviewed cases
        would be a fixed-snapshot expectation, and a later release published
        into the tree is a legitimate state, not a regression. What must hold
        in every state is the implication: the dated correction appears when
        and only when the population is the reviewed one.
        """
        snapshot = load_snapshot(REPO_ROOT)
        audit = build_results(snapshot, load_vectors(snapshot.root))["case_audit"]
        check = check_adjudication_population(audit)
        assert check["reviewed_case_count"] == len(
            VERIFIED_ADJUDICATION_POPULATION
        )
        assert check["actual_case_count"] == audit["case_count"]
        if check["applicable"]:
            assert check["cases_absent"] == []
            assert check["cases_not_in_the_reviewed_set"] == []
            assert check["cases_with_different_artifact_bytes"] == []
            assert check["actual_case_count"] == check["reviewed_case_count"]
        else:
            assert (check["cases_absent"]
                    or check["cases_not_in_the_reviewed_set"]
                    or check["cases_with_different_artifact_bytes"])
            assert "does not apply" in check["detail"]

    def test_a_removed_case_withholds_the_dated_correction(self):
        audit = {"cases": [
            {"case_id": cid, "artifact_sha256": sha}
            for cid, sha in list(VERIFIED_ADJUDICATION_POPULATION.items())[:-1]
        ]}
        check = check_adjudication_population(audit)
        assert check["applicable"] is False
        assert len(check["cases_absent"]) == 1

    def test_a_same_count_substitution_withholds_it_too(self):
        items = list(VERIFIED_ADJUDICATION_POPULATION.items())
        audit = {"cases": (
            [{"case_id": cid, "artifact_sha256": sha} for cid, sha in items[:-1]]
            + [{"case_id": "2026-12|baseline", "artifact_sha256": items[-1][1]}]
        )}
        check = check_adjudication_population(audit)
        assert check["applicable"] is False
        assert check["actual_case_count"] == check["reviewed_case_count"]
        assert check["cases_not_in_the_reviewed_set"] == ["2026-12|baseline"]

    def test_changed_artifact_bytes_withhold_it_too(self):
        audit = {"cases": [
            {"case_id": cid, "artifact_sha256": "0" * 64 if i == 0 else sha}
            for i, (cid, sha) in enumerate(VERIFIED_ADJUDICATION_POPULATION.items())
        ]}
        check = check_adjudication_population(audit)
        assert check["applicable"] is False
        assert len(check["cases_with_different_artifact_bytes"]) == 1


class TestVerifiedAndDiagnosticModesAreDistinct:
    def test_the_mode_follows_the_inventory_and_gates_the_dated_claims(self):
        """Again the implication, so a published later release is not a failure.

        A tree with a new release in it is a diagnostic run by design. The
        invariant is that the mode follows the inventory digest and that the
        dated correction text appears only in the verified case.
        """
        snapshot = load_snapshot(REPO_ROOT)
        results = build_results(snapshot, load_vectors(snapshot.root))
        mode = results["snapshot"]["mode"]
        adjudication = results["pr50_adjudication"]
        matches = mode["inventory_digest"] == mode["verified_inventory_digest"]
        assert mode["is_the_verified_study"] is matches
        assert mode["mode"] == ("verified" if matches else "diagnostic")
        assert mode["declared_overrides"] == []
        if matches:
            assert mode["why_diagnostic"] == []
            assert adjudication["applicable"] is True
            assert adjudication["proposed_correction"] is not None
        else:
            assert mode["why_diagnostic"]
            assert adjudication["applicable"] is False
            assert adjudication["proposed_correction"] is None
            assert "Across 19 reviewed cases" not in json.dumps(results)

    def test_a_synthetic_root_is_a_diagnostic_run(self, valid_snapshot):
        snapshot = load_snapshot(valid_snapshot)
        results = build_results(snapshot, load_vectors(snapshot.root))
        mode = results["snapshot"]["mode"]
        assert mode["mode"] == "diagnostic"
        assert mode["is_the_verified_study"] is False
        assert mode["why_diagnostic"]
        adjudication = results["pr50_adjudication"]
        assert adjudication["applicable"] is False
        assert adjudication["proposed_correction"] is None
        assert adjudication["findings"] == []
        assert "Across 19 reviewed cases" not in json.dumps(results)

    def test_a_declared_override_is_a_diagnostic_run_even_on_a_clean_root(
        self, tmp_path
    ):
        root = build_snapshot(tmp_path, with_staging=True, staging_conflict=True)
        snapshot = load_snapshot(root)
        with pytest.raises(SnapshotError, match="mixed snapshot"):
            build_results(snapshot, load_vectors(snapshot.root))
        results = build_results(load_snapshot(root), load_vectors(root),
                                allow_mixed_snapshot=True)
        mode = results["snapshot"]["mode"]
        assert mode["mode"] == "diagnostic"
        assert mode["declared_overrides"] == ["allow_mixed_snapshot"]
        assert any("allow-mixed-snapshot" in r for r in mode["why_diagnostic"])
        assert results["pr50_adjudication"]["applicable"] is False


class TestTheVintageIsCheckedOnEveryStatementOfIt:
    def test_a_single_changed_series_row_is_caught(self, tmp_path):
        root = build_snapshot(tmp_path, months=("2026-01", "2026-02"))
        path = root / "data/outputs/published/dmi_timeseries.json"
        doc = json.loads(path.read_text())
        doc["observations"][3]["weights_vintage"] = 2024
        path.write_text(json.dumps(doc))
        snapshot = load_snapshot(root)
        with pytest.raises(StudyError, match="not coerced"):
            build_results(snapshot, load_vectors(snapshot.root))

    def test_a_malformed_artifact_year_is_not_coerced(self, tmp_path):
        root = build_snapshot(tmp_path, months=("2026-01",),
                              slack_plus_months=("2026-01",))
        path = root / "data/outputs/dmi_release_2026-01_slack_plus.json"
        doc = json.loads(path.read_text())
        doc["parameters"]["weights_year"] = 2024
        path.write_text(json.dumps(doc))
        snapshot = load_snapshot(root)
        with pytest.raises(StudyError, match="weights_year 2024"):
            build_results(snapshot, load_vectors(snapshot.root))

    def test_a_non_integer_year_is_refused_by_the_reader(self, tmp_path):
        root = build_snapshot(tmp_path, months=("2026-01",))
        path = root / "data/outputs/dmi_release_2026-01.json"
        doc = json.loads(path.read_text())
        doc["parameters"]["weights_year"] = "2023"
        path.write_text(json.dumps(doc))
        with pytest.raises(ArtifactError, match="which is not a year"):
            read_artifact(load_snapshot(root),
                          "data/outputs/dmi_release_2026-01.json")

    def test_the_verified_verdict_carries_no_formatted_float(self):
        """Committed output must not depend on the machine that produced it.

        The reviewed head wrote the residual into the verdict string with
        ``%.3e``, so the file differed between platforms that compute the last
        bits of a sum differently. The verdict is now a stable token and the
        number has its own field.
        """
        snapshot = load_snapshot(REPO_ROOT)
        history = build_results(snapshot, load_vectors(snapshot.root))["history"]
        verdicts = {m["weights_vintage_verified"] for m in history["months"]
                    if m.get("observed")}
        # A month the evidence cannot score reports "unverified", which a
        # simulated later release legitimately produces. Whichever verdicts
        # appear, none of them may carry a formatted float.
        assert verdicts <= {
            "verified: recomputing with the 2023 published vector P reproduces "
            "the published inflation and DMI within the point tolerance",
            "unverified",
            "artifact_unavailable",
        }
        assert verdicts
        assert not any(re.search(r"\de-\d", v) for v in verdicts)
        for month in history["months"]:
            if not month.get("observed"):
                continue
            detail = month["weights_vintage_verification_detail"]
            assert detail["rows_checked"] == 5
            assert detail["declared_by_published_rows"] == [2023]
            assert detail["max_P_recovery_error_points"] is None or isinstance(
                detail["max_P_recovery_error_points"], float
            )


class TestAbsentArtifactEvidence:
    @staticmethod
    def _without_one_artifact(tmp_path):
        root = build_snapshot(
            tmp_path, months=("2026-01", "2026-02", "2026-03"), with_staging=True
        )
        (root / "data/outputs/dmi_release_2026-03.json").unlink()
        path = root / "data/outputs/releases.json"
        doc = json.loads(path.read_text())
        doc["releases"] = [r for r in doc["releases"]
                           if r["release_id"] != "2026-03"]
        doc["current_release_id"] = "2026-02"
        path.write_text(json.dumps(doc))
        return root

    def test_absent_evidence_preserves_P_and_nulls_the_candidates(self, tmp_path):
        root = self._without_one_artifact(tmp_path)
        snapshot = load_snapshot(root)
        history = build_results(snapshot, load_vectors(snapshot.root))["history"]
        month = next(m for m in history["months"]
                     if m["reference_period"] == "2026-03")
        assert month["evidence_basis"] == "artifact_unavailable"
        assert month["observed"] is True
        assert month["scores"] is None
        assert month["comparisons"] is None
        assert len(month["published_P_dmi_by_group"]) == 5
        assert month["weights_vintage_verification"] == "artifact_unavailable"

    def test_the_calendar_slot_is_kept_and_the_denominator_adjusts(self, tmp_path):
        root = self._without_one_artifact(tmp_path)
        snapshot = load_snapshot(root)
        history = build_results(snapshot, load_vectors(snapshot.root))["history"]
        assert history["calendar_month_count"] == 3
        assert history["observed_month_count"] == 3
        assert history["impact"]["comparable_month_count"] == 2
        assert [e["reference_period"] for e in history["impact"]["excluded_months"]] \
            == ["2026-03"]

    def test_two_reconciling_authorities_remain_an_error(self, tmp_path):
        """Absent evidence and contradictory evidence are different things."""
        root = build_snapshot(tmp_path, months=("2026-01", "2026-02"))
        source = root / "data/outputs/dmi_release_2026-01.json"
        (root / "data/outputs/published/historical").mkdir(
            parents=True, exist_ok=True
        )
        shutil.copy(
            source,
            root / "data/outputs/published/historical/dmi_release_2026-01.json",
        )
        snapshot = load_snapshot(root)
        with pytest.raises(StudyError, match="not this study's to decide"):
            build_results(snapshot, load_vectors(snapshot.root))


class TestSignedDirectionReversals:
    def test_the_counts_are_ten_zero_and_ten_over_186_adjacent_pairs(self):
        snapshot = load_snapshot(REPO_ROOT)
        history = build_results(snapshot, load_vectors(snapshot.root))["history"]
        reversals = history["monthly_changes"]["signed_median_direction_reversals"]
        assert history["monthly_changes"]["adjacent_pair_count"] == 186
        expected = {"C_minus_P": 10, "A_minus_C": 0, "A_minus_P": 10}
        for name, count in expected.items():
            entry = reversals[name]
            assert entry["reversal_count"] == count, name
            assert entry["denominator_adjacent_pairs"] == 186, name
            assert entry["exact_zero_change_pairs"] == [], name
            assert len(entry["reversals"]) == count, name

    def test_each_reversal_lists_both_changes_with_opposite_signs(self):
        snapshot = load_snapshot(REPO_ROOT)
        history = build_results(snapshot, load_vectors(snapshot.root))["history"]
        reversals = history["monthly_changes"]["signed_median_direction_reversals"]
        for name, before, after in COMPARISONS:
            for entry in reversals[name]["reversals"]:
                a = entry[f"{before}_change_points"]
                b = entry[f"{after}_change_points"]
                assert a != 0.0 and b != 0.0
                assert (a > 0) != (b > 0)
                assert entry["from_period"] < entry["to_period"]

    def test_the_two_month_gap_is_never_counted_as_a_monthly_change(self):
        snapshot = load_snapshot(REPO_ROOT)
        changes_block = build_results(
            snapshot, load_vectors(snapshot.root)
        )["history"]["monthly_changes"]
        nonconsecutive = {
            (p["from_period"], p["to_period"])
            for p in changes_block["nonconsecutive_pairs"]
        }
        assert ("2026-09", "2026-11") in nonconsecutive
        for name, _, _ in COMPARISONS:
            pairs = {
                (r["from_period"], r["to_period"])
                for r in changes_block["signed_median_direction_reversals"][name]
                ["reversals"]
            }
            assert pairs & nonconsecutive == set(), name

    def test_the_december_2024_pairs_are_flagged(self):
        snapshot = load_snapshot(REPO_ROOT)
        changes_block = build_results(
            snapshot, load_vectors(snapshot.root)
        )["history"]["monthly_changes"]
        flagged = {
            (p["from_period"], p["to_period"])
            for p in changes_block[
                "adjacent_pairs_touching_the_december_2024_exception"
            ]
        }
        assert flagged == {("2024-11", "2024-12"), ("2024-12", "2025-01")}


class TestHistoryWideCategoryAttribution:
    def test_every_distinct_extremum_is_decomposed(self):
        snapshot = load_snapshot(REPO_ROOT)
        attribution = build_results(
            snapshot, load_vectors(snapshot.root)
        )["history"]["category_attribution"]
        assert attribution["comparable_month_count"] == 189
        for name, _, _ in COMPARISONS:
            for key in ("dmi_median", "dmi_stress", "income_pressure_spread",
                        "income_pressure_tilt"):
                entry = attribution["extrema"][name][key]
                assert entry["holding_cases"], (name, key)
                for case_id in entry["holding_cases"]:
                    assert case_id in attribution["cases"], (name, key, case_id)
        for period in ("2026-09", "2026-11"):
            assert f"{period}|baseline" in attribution["cases"]

    def test_the_eight_log_terms_reconcile_to_each_quintile_change(self):
        snapshot = load_snapshot(REPO_ROOT)
        attribution = build_results(
            snapshot, load_vectors(snapshot.root)
        )["history"]["category_attribution"]
        for case_id, case in attribution["cases"].items():
            for name, per_group in case["by_comparison"].items():
                for group, block in per_group.items():
                    assert len(block["log_space_terms"]) == 8, (case_id, group)
                    assert block["log_space_residual"] < 1e-12, (case_id, group)
                    assert block["nonlinear_reconciliation_residual_points"] \
                        < 1e-10, (case_id, name, group)
                    assert math.fsum(block["log_space_terms"].values()) == \
                        pytest.approx(block["log_space_total"], abs=1e-12, rel=0)

    def test_a_group_switch_is_distinguished_from_a_within_group_change(self):
        snapshot = load_snapshot(REPO_ROOT)
        attribution = build_results(
            snapshot, load_vectors(snapshot.root)
        )["history"]["category_attribution"]
        switches = [
            (case_id, name, metric, block)
            for case_id, case in attribution["cases"].items()
            for name, per_metric in case["group_identity"].items()
            for metric, block in per_metric.items()
            if block["group_changed"]
        ]
        assert switches, "the September 2026 Stress maximum switches group"
        for case_id, name, metric, block in switches:
            assert block["group_before"] != block["group_after"]
            assert block["change_attributable_to_the_switch_points"] != 0.0
            assert "switches from" in block["reading"]
            assert block["total_change_points"] == pytest.approx(
                block["within_group_change_points_for_the_group_after"]
                + block["change_attributable_to_the_switch_points"],
                abs=1e-12, rel=0,
            )
        september = attribution["cases"]["2026-09|baseline"]["group_identity"]
        stress = september["C_minus_P"]["dmi_stress"]
        assert stress["group_changed"] is True
        assert (stress["group_before"], stress["group_after"]) == ("Q5", "Q4")

    def test_the_median_is_explained_by_the_group_that_supplies_it(self):
        snapshot = load_snapshot(REPO_ROOT)
        results = build_results(snapshot, load_vectors(snapshot.root))
        attribution = results["history"]["category_attribution"]
        months = {m["reference_period"]: m for m in results["history"]["months"]}
        for case_id, case in attribution["cases"].items():
            period = case_id.split("|")[0]
            scores = months[period]["scores"]
            for name, before, after in COMPARISONS:
                block = case["group_identity"][name]["dmi_median"]
                for vector, key in ((before, "group_before"), (after, "group_after")):
                    group = block[key]
                    assert scores[vector]["dmi_by_group"][group] == pytest.approx(
                        scores[vector]["dmi_median"], abs=0
                    ), (case_id, vector)


class TestTheRealCommandOnAStagedRepositoryCopy:
    """The CLI's own behaviour on the four archive states and the six refusals.

    These exercise ``main`` against a disposable copy of the repository's own
    required inputs, because the states under test are statements about real
    artifacts and their agreement with the real published series. Each case
    proves three things together: the mutation changed a file, the run reached
    the check it is aimed at, and the command's answer — exit code, diagnostic
    and whether anything was written — is the required one.
    """

    ARCHIVE = "data/outputs/published/historical/dmi_release_2011-01.json"
    NOV_ROOT = "data/outputs/dmi_release_2024-11.json"
    NOV_HIST = "data/outputs/published/historical/dmi_release_2024-11.json"

    @staticmethod
    def _stage(tmp_path):
        """Copy the study's own required inputs into a disposable tree."""
        snapshot = load_snapshot(REPO_ROOT)
        results = build_results(snapshot, load_vectors(snapshot.root))
        root = tmp_path / "staged"
        for rel in results["snapshot"]["required_inputs"]:
            dst = root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO_ROOT / rel, dst)
        return root, results

    @staticmethod
    def _edit(root, rel, change):
        path = root / rel
        before = path.read_bytes()
        doc = json.loads(path.read_text())
        change(doc)
        path.write_text(json.dumps(doc))
        assert path.read_bytes() != before, f"mutation did not change {rel}"

    @staticmethod
    def _run(root, out_dir, capsys):
        from research.ce_weight_impact.__main__ import main
        code = main(["--snapshot-root", str(root), "--out-dir", str(out_dir)])
        captured = capsys.readouterr()
        written = sorted(p.name for p in out_dir.glob("*")) if out_dir.is_dir() else []
        return code, captured.err, written

    # ------------------------------------------------- the four archive states

    def test_an_absent_archive_stays_a_diagnostic_and_preserves_P(
            self, tmp_path, capsys):
        """State one: no candidate at all. Absence is reported, not refused."""
        root, baseline = self._stage(tmp_path)
        baseline_comparable = baseline["history"]["impact"]["comparable_month_count"]
        (root / self.ARCHIVE).unlink()
        code, err, written = self._run(root, tmp_path / "out", capsys)
        assert code == 0 and err == "" and len(written) == 4

        months = json.loads(
            (tmp_path / "out/history_months.json").read_text())["months"]
        slot, = [m for m in months if m["reference_period"] == "2011-01"]
        assert slot["evidence_basis"] == "artifact_unavailable"
        assert slot["observed"] is True and slot["artifact"] is None

        series = json.loads(
            (root / "data/outputs/published/dmi_timeseries.json").read_text())
        published = {o["group_id"]: o["dmi"] for o in series["observations"]
                     if o["period"] == "2011-01"}
        assert len(published) == 5
        assert slot["published_P_dmi_by_group"] == published
        assert slot["scores"] is None and slot["comparisons"] is None

        # Relationships, not a fixed snapshot: a later published release
        # legitimately lengthens the calendar, so what must hold is that the
        # slot survives, the gaps are untouched, and exactly one month has
        # dropped out of the comparable population.
        results = json.loads((tmp_path / "out/results.json").read_text())
        gaps = [m for m in months if not m["observed"]]
        assert len(months) == sum(m["observed"] for m in months) + len(gaps)
        assert slot in months and slot["observed"] is True
        scorable = [m for m in months
                    if m["observed"] and has_candidate_scores(m)]
        assert slot not in scorable
        assert (results["history"]["impact"]["comparable_month_count"]
                == len(scorable) == baseline_comparable - 1)
        assert results["pr50_adjudication"]["applicable"] is False
        assert results["pr50_adjudication"]["proposed_correction"] is None

    def test_a_present_archive_that_contradicts_the_series_is_refused(
            self, tmp_path, capsys):
        """State two: a candidate exists and none reconciles.

        The reviewed head reported this as ``artifact_unavailable`` and wrote
        four files, which said a record that is right there is missing. It is
        a contradiction, and the refusal has to name what disagrees.
        """
        root, _ = self._stage(tmp_path)
        original = json.loads((root / self.ARCHIVE).read_text())
        was, = [r["dmi"] for r in original["dmi_by_group"] if r["group_id"] == "Q1"]

        def change(doc):
            row, = [r for r in doc["dmi_by_group"] if r["group_id"] == "Q1"]
            row["dmi"] = 99
        self._edit(root, self.ARCHIVE, change)

        code, err, written = self._run(root, tmp_path / "out", capsys)
        assert code == 2 and written == []
        assert "Traceback (" not in err and "usage:" not in err.lower()
        assert "StudyError" in err
        # the period, the file, its digest, the field and both values
        assert "2011-01" in err and self.ARCHIVE in err
        assert "Q1.dmi" in err
        assert repr(was) in err and "99.0" in err
        assert "contradictory rather than absent" in err
        assert "never reported as missing" in err

    def test_one_reconciling_archive_is_used_and_the_other_kept_as_contrary(
            self, tmp_path, capsys):
        """State three: exactly one reconciles. November 2024 is the real case."""
        root, results = self._stage(tmp_path)
        code, err, written = self._run(root, tmp_path / "out", capsys)
        assert code == 0 and err == "" and len(written) == 4

        months = json.loads(
            (tmp_path / "out/history_months.json").read_text())["months"]
        slot, = [m for m in months if m["reference_period"] == "2024-11"]
        assert slot["artifact"] == self.NOV_HIST

        fresh = json.loads((tmp_path / "out/results.json").read_text())
        contrary = [a for a in fresh["history"]["duplicate_or_variant_artifacts"]
                    if a["relative_path"] == self.NOV_ROOT]
        assert len(contrary) == 1, "the alternate must be retained, not discarded"
        assert contrary[0]["sha256"] == (
            results["snapshot"]["required_inputs"][self.NOV_ROOT])
        assert contrary[0]["max_abs_difference_from_series_points"] > 0

    def test_two_reconciling_archives_are_refused_even_when_identical(
            self, tmp_path, capsys):
        """State four: ambiguous authority. Identical bytes do not resolve it."""
        root, _ = self._stage(tmp_path)
        shutil.copyfile(root / self.NOV_HIST, root / self.NOV_ROOT)
        assert (root / self.NOV_HIST).read_bytes() == (root / self.NOV_ROOT).read_bytes()

        code, err, written = self._run(root, tmp_path / "out", capsys)
        assert code == 2 and written == []
        assert "Traceback (" not in err
        assert "2024-11" in err and "reconcile" in err
        assert self.NOV_HIST in err and self.NOV_ROOT in err
        assert "not this study's to decide" in err

    # ------------------------------------------------------- the six refusals

    @pytest.mark.parametrize("name,rel,change,expected", [
        (
            "row vintage",
            "data/outputs/published/dmi_timeseries.json",
            lambda d: d["observations"][0].update(weights_vintage=2024),
            ("weights_vintage", "2024", "not coerced"),
        ),
        (
            "slack_plus year",
            "data/outputs/dmi_release_2026-03_slack_plus.json",
            lambda d: d["parameters"].update(weights_year=2024),
            ("weights_year 2024", "never coerced"),
        ),
        (
            "duplicate contribution, spec-aware format",
            "data/outputs/dmi_release_2026-03_slack_plus.json",
            lambda d: d["inflation_contributions"].append(
                dict(d["inflation_contributions"][0])),
            ("more than once", "whichever evidence path"),
        ),
        (
            "duplicate contribution, historical format",
            "data/outputs/published/historical/dmi_release_2011-01.json",
            lambda d: d["contributions"].append(dict(d["contributions"][0])),
            ("more than once",),
        ),
        (
            "contradictory specification label",
            "data/outputs/dmi_release_2026-01.json",
            lambda d: d.update(specification="slack_plus"),
            ("slack_plus", "cannot be both"),
        ),
        (
            "a manifest entry with no artifact",
            "data/outputs/releases.json",
            lambda d: d["releases"].__setitem__(
                next(i for i, r in enumerate(d["releases"])
                     if r["release_id"] == "2026-09"),
                {**next(r for r in d["releases"]
                        if r["release_id"] == "2026-09"),
                 "release_id": "2026-10", "reference_period": "2026-10"}),
            ("2026-10", "no artifact"),
        ),
    ])
    def test_a_contradictory_input_earns_a_controlled_refusal(
            self, tmp_path, capsys, name, rel, change, expected):
        """Nonzero exit, specific diagnostic, no traceback, nothing written."""
        root, _ = self._stage(tmp_path)
        self._edit(root, rel, change)
        out = tmp_path / "out"
        code, err, written = self._run(root, out, capsys)
        assert code == 2, f"{name}: expected a controlled refusal"
        assert written == [], f"{name}: a refusal wrote {written}"
        assert not out.exists() or list(out.glob("*")) == []
        assert "Traceback (" not in err, f"{name}: uncaught exception"
        assert "usage:" not in err.lower(), f"{name}: argument-parser error"
        for fragment in expected:
            assert fragment in err, f"{name}: diagnostic lacks {fragment!r}"

    def test_a_programmer_error_is_not_swallowed_by_the_refusal_path(self):
        """The boundary catches typed validation errors and nothing wider."""
        from research.ce_weight_impact.__main__ import VALIDATION_ERRORS
        assert set(VALIDATION_ERRORS) == {
            SnapshotError, VectorError, StudyError, ArtifactError,
            SeriesIdentityError,
        }
        for caught in VALIDATION_ERRORS:
            assert issubclass(caught, Exception)
            assert not issubclass(AttributeError, caught)
            assert not issubclass(TypeError, caught)
            assert not issubclass(KeyError, caught)

    # ------------------------------------------- identity, not arithmetic

    def test_an_equal_count_substitution_of_a_published_month_is_caught(
            self, tmp_path, capsys):
        """An unchanged case count does not certify the population.

        The earlier September-to-October substitution pointed the manifest at
        a month with no artifact, so the run stopped before the population was
        ever examined; that case is a missing-artifact probe and nothing more.
        This one swaps a listed release for a published month whose artifact
        exists, so the audit completes with the same number of cases actually
        audited and the population check is the only thing that can catch it.
        """
        root, results = self._stage(tmp_path)
        reviewed = {c["case_id"] for c in results["case_audit"]["cases"]}

        # Derive both ends rather than naming them: a published month whose
        # artifact is present but which the manifest does not list, and a
        # baseline case the manifest does list. Naming 2026-01 and 2025-11
        # would hardcode this snapshot, and a later release moves both.
        manifest = json.loads(
            (root / "data/outputs/releases.json").read_text())
        listed = {r["release_id"] for r in manifest["releases"]}
        series = json.loads(
            (root / "data/outputs/published/dmi_timeseries.json").read_text())
        candidates = sorted(
            p for p in {o["period"] for o in series["observations"]}
            if p not in listed
            and (root / f"data/outputs/dmi_release_{p}.json").is_file()
        )
        assert candidates, "need a published month with an artifact, unlisted"
        substitute = candidates[-1]
        # The release being replaced must be baseline-only and must not be the
        # current one. Replacing a release that also has a Slack Plus artifact
        # would point the manifest at a specification the substitute has no
        # artifact for, and the run would refuse on the missing-artifact path
        # instead of reaching the population check this test is aimed at.
        replaceable = sorted(
            r["release_id"] for r in manifest["releases"]
            if set(r.get("spec_urls", {})) == {"baseline"}
            and r["release_id"] != manifest.get("current_release_id")
            and f"{r['release_id']}|baseline" in reviewed
        )
        assert replaceable, "need a baseline-only manifest release to replace"
        replaced = replaceable[-1]
        absent, extra = f"{replaced}|baseline", f"{substitute}|baseline"
        assert absent in reviewed and extra not in reviewed
        assert f"{substitute}|slack_plus" not in reviewed

        def change(doc):
            row, = [r for r in doc["releases"] if r["release_id"] == replaced]
            row["release_id"] = substitute
        self._edit(root, "data/outputs/releases.json", change)

        code, err, written = self._run(root, tmp_path / "out", capsys)
        assert code == 0 and err == "" and len(written) == 4

        fresh = json.loads((tmp_path / "out/results.json").read_text())
        audit = fresh["case_audit"]
        got = {c["case_id"] for c in audit["cases"]}
        # the count is unchanged, which is the whole point: arithmetic alone
        # cannot certify the population
        assert audit["case_count"] == len(got) == len(reviewed)
        assert reviewed - got == {absent}
        assert got - reviewed == {extra}

        adjudication = fresh["pr50_adjudication"]
        check = adjudication["population_check"]
        assert check["applicable"] is False
        # Membership, not list equality: in a tree that also holds a later
        # published release the extra set legitimately carries that release
        # too. What the swap must produce is this pair, and the count the swap
        # itself leaves unchanged is asserted above against the staged tree's
        # own population — not against the fixed reviewed count, which a tree
        # with a newer release exceeds for reasons that are not a defect.
        assert absent in check["cases_absent"]
        assert extra in check["cases_not_in_the_reviewed_set"]
        assert adjudication["applicable"] is False
        assert adjudication["findings"] == []
        assert adjudication["proposed_correction"] is None
        assert fresh["snapshot"]["mode"]["mode"] == "diagnostic"
        assert fresh["snapshot"]["mode"]["is_the_verified_study"] is False

        blob = json.dumps(fresh)
        assert f"Across {len(reviewed)} reviewed cases" not in blob


RESULTS_DIR = REPO_ROOT / "research/results/2026-12-19-fc4e39f"
NOTICE = REPO_ROOT / "research/drafts/dmi-public-notice.md"
PR50_DRAFT = REPO_ROOT / "research/drafts/pr50-results-correction.md"
RESEARCH_DOC = REPO_ROOT / "docs/engineering/CE_WEIGHT_IMPACT_RESEARCH.md"


def _committed(name):
    return json.loads((RESULTS_DIR / name).read_text())


def _enclosing_sentence(text, position):
    """The sentence the character at ``position`` sits in.

    Used so that a sentence retiring a claim is not mistaken for the claim.
    A fixed character window would exempt a genuinely revived claim that
    happened to sit near an unrelated retirement note; a sentence boundary
    will not.
    """
    start = max((text.rfind(stop, 0, position) for stop in (". ", ".\n", "\n\n")),
                default=-1)
    end = min((e for e in (text.find(stop, position) for stop in (". ", ".\n", "\n\n"))
               if e != -1), default=len(text))
    return text[start + 1:end + 1]


def narrative_problems(text, results, months):
    """Check a prose document against the figures the study actually produced.

    Every expectation is derived here from ``results.json`` — nothing is
    hardcoded — so regenerating the study with different inputs moves the
    expectations with it instead of freezing a snapshot into the test. The
    return value is a list of human-readable problems, empty when the prose
    agrees.

    This reads figures and explicit claims only. It is not a substitute for
    reading the prose; see the reviewer notes in each draft.
    """
    problems = []
    cases = {c["case_id"]: c for c in results["case_audit"]["cases"]}
    observed = [m for m in months if m["observed"]]

    def median(month, vector):
        return month["scores"][vector]["dmi_median"]

    def rendered(case_id, vector, group):
        return cases[case_id]["scores"][vector]["rendered_dmi_by_group"][group]

    # --- the two transition magnitudes, and which one belongs where ---
    peaks = {}
    for a, b in (("C", "P"), ("A", "P"), ("A", "C")):
        peaks[a + b] = max(
            abs(median(m, a) - median(m, b))
            for m in observed if has_candidate_scores(m)
        )
    selected = f"{peaks['AP']:.2f}"          # the selected methodology, A − P
    repair_only = f"{peaks['CP']:.2f}"       # the repair alone, C − P
    # The figure has to be right *where it is used*, not merely present
    # somewhere in the file. Checking the document as a whole lets a false
    # claim in the body be excused by a correct one in the reviewer notes,
    # which is exactly how the wrong maximum survived review. So each
    # occurrence is judged in its own sentence.
    #
    # A sentence is "about a changeover" when it discusses comparing across,
    # or moving to, the selected methodology — that is where a reader needs
    # A − P. A sentence describing the repair itself may quote C − P.
    # "about the selected methodology" is the trigger, whether the sentence
    # reaches it by discussing a changeover or by naming the selection
    # outright: either way the reader is being given A - P's number.
    changeover = re.compile(
        r"compar|cross|transition|changeover|switch|activat|"
        r"methodology change|select|\bA\s*[-−]\s*P\b", re.I)
    repairing = re.compile(r"correct|repair|double.?count|two faults|fix", re.I)
    for match in re.finditer(re.escape(repair_only), text):
        sentence = _enclosing_sentence(text, match.start())
        # Markdown emphasis and line wraps sit between the number and its
        # unit, so the unit is matched across whitespace and asterisks.
        if not re.search(re.escape(repair_only) + r"[*\s]*(?:points?|pp\b)",
                         sentence, re.I):
            continue                      # not a magnitude in points
        if re.search(r"\b(?:C\s*[-−]\s*P|repair[- ]only)\b", sentence):
            continue                      # explicitly labelled as C − P
        if changeover.search(sentence) and not repairing.search(sentence):
            problems.append(
                f"{repair_only} (the C − P maximum) is quoted in a sentence "
                f"about comparing across the methodology change, where the "
                f"selected methodology's figure {selected} (A − P) belongs: "
                f"{' '.join(sentence.split())[:160]!r}")
    # And a document that quotes neither, while discussing the changeover
    # magnitude, is not failed: a draft about the 19-case audit carries no
    # historical maximum at all.

    # --- the display ties, per month, from the rendered strings themselves ---
    #
    # A tie is two equal rendered strings. Q4 and Q5 are rendered separately
    # for each specification and compared as strings; a rounded margin cannot
    # decide a tie, so no margin is consulted here at all.
    for period in sorted({c["reference_period"] for c in cases.values()}):
        specs = [cid for cid in cases if cid.startswith(period + "|")]
        tie_vectors = sorted(
            v for v in VECTOR_IDS
            if all(rendered(cid, v, "Q4") == rendered(cid, v, "Q5")
                   for cid in specs)
        )
        if not tie_vectors:
            continue
        claim = f"{month_name(period)} {period[:4]}"
        if claim.lower() not in text.lower():
            continue
        # a document that names the month must not deny its tie
        if re.search(rf"{claim}[^.]{{0,200}}?not? (?:a )?tie", text, re.I):
            problems.append(f"{claim} ties under {tie_vectors} but the text denies it")
        if re.search(rf"{claim}[^.]{{0,120}}under any vector", text, re.I):
            problems.append(
                f"{claim} ties under {tie_vectors}; 'under any vector' is false")
        # ...and must not attribute the tie to the wrong vector. "under C
        # only", "under C alone", "under **A only**": the emphasis markers and
        # any line wrap sit between the words, so both are skipped over.
        # The span between the month and its attribution must not run past
        # another month, or August's claim is read onto September's wording.
        # Both orders appear: "September 2026 ... under C alone" in the
        # explanation, and "under C alone ... September 2026" in the proposed
        # replacement.
        others = "|".join(
            month_name(q) + " " + q[:4]
            for q in sorted({c["reference_period"] for c in cases.values()})
            if q != period)
        gap = rf"(?:(?!{others})[^.])" if others else r"[^.]"
        for pattern in (
            rf"{claim}{gap}{{0,200}}?under[*\s]+([A-Z])[*\s]+(?:only|alone)\b",
            rf"under[*\s]+([A-Z])[*\s]+(?:only|alone){gap}{{0,200}}?{claim}",
        ):
            for exclusive in re.finditer(pattern, text, re.I | re.S):
                named = exclusive.group(1).upper()
                if [named] != tie_vectors:
                    problems.append(
                        f"{claim} is said to tie under {named} alone, but the "
                        f"rendered Q4/Q5 strings tie under {tie_vectors} "
                        f"({', '.join(sorted(specs))})")

    # --- A - C is not consistently signed ---
    up = sum(1 for m in observed
             if has_candidate_scores(m) and median(m, "A") > median(m, "C"))
    down = sum(1 for m in observed
               if has_candidate_scores(m) and median(m, "A") < median(m, "C"))
    if re.search(r"A\s*[-−]\s*C[^.]{0,120}consistently signed", text):
        problems.append(
            f"A - C is called consistently signed; it raises the Median in {up} "
            f"months and lowers it in {down}")

    # --- the retired end-to-end claim ---
    direct = [m for m in observed if m["evidence_basis"] == "direct_replay"]
    corroborated = results["history"]["input_category_summary"][
        "direct_replays"]["slack_corroboration"]["corroborated"]
    # A sentence that retires the claim necessarily quotes it. Reading the
    # surrounding text is what tells the two apart; without this the check
    # fails the very correction it exists to require.
    withdrawn = re.compile(
        r"retire|withdraw|no longer|earlier phrasing|was wrong|does not leave|"
        r"invited the stronger reading|should be labelled|conflates|"
        r"\bnor does\b|does not identify|is not a category verdict", re.I)
    # Both spellings, and the label as well as the count: "Fourteen clean
    # replays" is the same claim as "14 clean end-to-end replays". The number
    # on its own is not the problem — the PR #50 audit legitimately has
    # fourteen contribution-based cases — so a replay or validation word has
    # to be nearby.
    revived = [
        m for m in re.finditer(
            r"\b(?:14|fourteen)\b[^.]{0,80}?"
            r"(?:clean|end[- ]to[- ]end|validated|verified|full[a-z]* "
            r"(?:match|valid))[^.]{0,40}?(?:replay|month|series)?",
            text, re.I)
        if not withdrawn.search(_enclosing_sentence(text, m.start()))
    ]
    # The same claim reached by subtraction rather than stated outright.
    for m in re.finditer(r"(?:15|fifteen)\s+replays?\s+less|"
                         r"less\s+(?:the\s+)?December\s+2024", text, re.I):
        sentence = _enclosing_sentence(text, m.start())
        if not withdrawn.search(sentence):
            revived.append(m)
    if revived:
        problems.append(
            f"a 'fourteen validated replays' claim is present; there are "
            f"{len(direct)} direct replays, {len(corroborated)} with unanimous "
            f"slack, and of those {len(corroborated)} only December 2024 has "
            f"any category verdict at all — subtracting it leaves no validated "
            f"set")

    # --- what a reproduction can and cannot establish about the inputs ---
    #
    # A replay shows which series reproduces a published figure. It cannot
    # identify the file originally read, because more than one file can carry
    # the same levels, and no month's production lineage is established. So a
    # sentence that says a published figure "was computed from" a named file,
    # without disclaiming the lineage, is making a claim the study does not
    # support.
    lineage_disclaimed = re.compile(
        r"cannot identify|does not identify|not establish|unresolved|"
        r"this replay|reproduce using|which series reproduce|"
        r"no longer says|no longer|does not record", re.I)
    for match in re.finditer(
            r"(?:figures?|readings?|numbers?)\b[^.]{0,80}?\b"
            r"(?:were|was)\s+computed\s+from\b|"
            r"\bcame\s+from\s+(?:the\s+)?(?:file|other files)",
            text, re.I | re.S):
        sentence = _enclosing_sentence(text, match.start())
        if lineage_disclaimed.search(sentence):
            continue
        problems.append(
            "a published figure is attributed to a particular input file; a "
            "reproduction shows which series reproduces a figure, not which "
            "file was originally read, and no month's lineage is established: "
            f"{' '.join(sentence.split())[:160]!r}")
    # The contribution-inversion months are not independent input checks: the
    # relatives are recovered from the published figures and fed back in. A
    # document claiming the whole history was independently verified against
    # its inputs is claiming 174 checks that were never possible.
    inverted = [m for m in observed if m["evidence_basis"] != "direct_replay"]
    for match in re.finditer(
            r"independently\s+(?:recomputed|verified|reproduced|checked)"
            r"[^.]{0,120}?(?:every month|whole history|all \d+|entire history)|"
            r"(?:every month|whole history|entire history)[^.]{0,120}?"
            r"independently\s+(?:recomputed|verified|reproduced|checked)",
            text, re.I | re.S):
        sentence = _enclosing_sentence(text, match.start())
        if re.search(r"arithmetic|worked backwards|recovered from|inversion|"
                     r"cannot check|reconstruct", sentence, re.I):
            continue
        problems.append(
            f"the whole history is called independently verified; "
            f"{len(direct)} of {len(observed)} months replay from preserved "
            f"price inputs and the other {len(inverted)} are reconstructed "
            f"from the published figures themselves, which cannot check the "
            f"inputs it works backwards from")

    # --- every disagreement is not a contribution-only month ---
    # The withdrawn claim said the cross-file disagreements all land on months
    # the study reaches by inversion, so a direct replay could never be
    # affected. December 2024 is the counterexample: a direct replay that
    # carries two of the differences itself. The counterexample is derived by
    # joining the recorded periods to each month's evidence basis, so it
    # follows the study rather than a number written here.
    disagreement_periods = {
        row["period"] for row in results["snapshot"]["cpi_cross_file_disagreements"]
    }
    replayed_and_disagreeing = sorted(
        m["reference_period"] for m in observed
        if m["reference_period"] in disagreement_periods
        and m["evidence_basis"] == "direct_replay")
    retracted = re.compile(
        r"was false|were false|no longer|retire|withdraw|not true|"
        r"earlier phrasing|was wrong|turned out|refut", re.I)
    for match in re.finditer(
            r"disagreements?\b[^.]{0,120}?\ball\s+fall\s+on\b|"
            r"\bevery\s+(?:one\s+of\s+the\s+)?disagreements?\b[^.]{0,80}?"
            r"\bfalls?\s+on\b|"
            r"\ball\s+fall\s+on\s+months\b[^.]{0,80}?contribution",
            text, re.I | re.S):
        sentence = _enclosing_sentence(text, match.start())
        if retracted.search(sentence):
            continue
        if not re.search(r"contribution|inver|reconstruct", sentence, re.I):
            continue
        if replayed_and_disagreeing:
            problems.append(
                f"the disagreements are said to fall only on months reached by "
                f"contribution inversion; "
                f"{', '.join(replayed_and_disagreeing)} "
                f"{'is a direct replay' if len(replayed_and_disagreeing) == 1 else 'are direct replays'}"
                f" and carries recorded differences")

    # --- uniqueness claims must name the population they are true of ---
    # "Exactly one published month rests on the substituted series" is true of
    # the twelve months whose category could be assessed, not of the 189
    # published ones. The qualification has to be in the same sentence.
    assessed = [m for m in observed
                if m["input_category"]["status"] != "not_assessed"]
    unassessed = len(observed) - len(assessed)
    for match in re.finditer(
            r"(?:exactly|only|just)\s+one\s+published\s+month\b|"
            r"\bthe\s+one\s+published\s+month\b|"
            r"\bonly\s+published\s+month\b",
            text, re.I):
        sentence = _enclosing_sentence(text, match.start())
        if not re.search(r"substitut|All items", sentence, re.I):
            continue
        if re.search(rf"assessed|{len(assessed)}\s+(?:of|published)|"
                     rf"\b{unassessed}\b|could be (?:assessed|checked)|"
                     rf"we could (?:assess|check)", sentence, re.I):
            continue
        problems.append(
            f"a uniqueness claim is made across the published series; the "
            f"category could be assessed for only {len(assessed)} of "
            f"{len(observed)} observed months, and the other {unassessed} "
            f"carry no verdict either way")

    # --- Food does not offset Transportation ---
    if re.search(r"Food[^.]{0,90}(dominates|outweighs|offsets)[^.]{0,60}Transport",
                 text, re.I):
        sep, nov = cases["2026-09|baseline"], cases["2026-11|baseline"]
        w = results["vectors"]["P"]["weights"]["Q3"]
        pair = sum(
            100 * w[c] * (nov["category_log_relatives"][c]
                          - sep["category_log_relatives"][c])
            for c in ("CPI_FOOD_BEVERAGES", "CPI_TRANSPORTATION"))
        problems.append(
            f"Food is said to outweigh Transportation; together they come to "
            f"{pair:+.6f} under P, and the other six carry the total")
    return problems


def month_name(period):
    return ["January", "February", "March", "April", "May", "June", "July",
            "August", "September", "October", "November",
            "December"][int(period[5:7]) - 1]


class TestTheProseAgreesWithTheFigures:
    """Targeted consistency checks over the drafts and the research document.

    These bind the claims that the independent review found wrong. They read
    figures and explicit assertions; prose is still reviewed by reading it,
    and each draft carries its reviewer notes for that purpose.
    """

    @pytest.fixture(scope="class")
    def study(self):
        return _committed("results.json"), _committed("history_months.json")["months"]

    @pytest.mark.parametrize("path", [NOTICE, PR50_DRAFT, RESEARCH_DOC])
    def test_each_document_agrees_with_the_study(self, path, study):
        results, months = study
        problems = narrative_problems(path.read_text(encoding="utf-8"),
                                      results, months)
        assert problems == [], f"{path.name}: " + "; ".join(problems)

    def test_a_false_september_tie_claim_is_detected(self, study):
        """Seeded contradiction: deny the September tie that C produces."""
        results, months = study
        seeded = (NOTICE.read_text(encoding="utf-8")
                  + "\n\nSeptember 2026 does not tie under any vector.\n")
        problems = narrative_problems(seeded, results, months)
        assert any("under any vector" in p for p in problems), problems

    def test_the_wrong_transition_figure_is_detected(self, study):
        """Seeded contradiction: quote the C - P maximum as the selected one."""
        results, months = study
        observed = [m for m in months
                    if m["observed"] and has_candidate_scores(m)]
        cp = max(abs(m["scores"]["C"]["dmi_median"] - m["scores"]["P"]["dmi_median"])
                 for m in observed)
        ap = max(abs(m["scores"]["A"]["dmi_median"] - m["scores"]["P"]["dmi_median"])
                 for m in observed)
        assert f"{cp:.2f}" != f"{ap:.2f}", "the two maxima must be distinguishable"
        seeded = (
            "The selected methodology moves the median by up to "
            f"{cp:.2f} points.\n"
        )
        problems = narrative_problems(seeded, results, months)
        assert any(f"{ap:.2f}" in p for p in problems), problems

    def test_a_revived_end_to_end_claim_is_detected(self, study):
        results, months = study
        seeded = "Of 189 published months, 14 reproduce end to end.\n"
        problems = narrative_problems(seeded, results, months)
        # The diagnostic now names the claim rather than the phrasing, because
        # the check covers "Fourteen" and the subtraction as well as "14".
        assert any("fourteen validated replays" in p for p in problems), problems

    def test_a_revived_consistent_sign_claim_is_detected(self, study):
        results, months = study
        seeded = "The A − C difference is small and consistently signed.\n"
        problems = narrative_problems(seeded, results, months)
        assert any("consistently signed" in p for p in problems), problems

    def test_a_revived_food_dominates_claim_is_detected(self, study):
        results, months = study
        seeded = ("Under P the Food acceleration dominates the Transportation "
                  "deceleration and the rate ticks up.\n")
        problems = narrative_problems(seeded, results, months)
        assert any("other six" in p for p in problems), problems

    def test_the_drafts_stay_unposted_and_under_human_review(self):
        for path in (NOTICE, PR50_DRAFT):
            text = path.read_text(encoding="utf-8")
            assert "not posted" in text.lower() or "unposted" in text.lower()
            assert "human review" in text.lower() or "for human" in text.lower()
        # the publication decision is named in the notice, which is the only
        # one of the two that would ever be published
        assert "Thomas C. Williams" in NOTICE.read_text(encoding="utf-8")

    def test_no_editorial_placeholder_survives_in_a_draft(self):
        for path in (NOTICE, PR50_DRAFT):
            text = path.read_text(encoding="utf-8")
            for placeholder in ("Decide which", "TODO", "TBD", "XXX", "FIXME"):
                assert placeholder not in text, f"{path.name} still says {placeholder}"


class TestTheProseChecksCatchTheReviewedOverclaims:
    """Mutation tests for the four overclaims the final review reproduced.

    Each test starts from the corrected document, which passes, reinserts one
    withdrawn claim, and asserts both that the reinsertion changed exactly its
    intended target and that the checker fails for the stated reason. The
    corrected documents themselves are covered by
    ``TestTheProseAgreesWithTheFigures``; these prove the checks can fail.

    An earlier version of these checks read whole documents, which let a
    correct figure in the reviewer notes excuse a false one in the body. Every
    assertion below is therefore judged in its own sentence.
    """

    @pytest.fixture(scope="class")
    def study(self):
        return _committed("results.json"), _committed("history_months.json")["months"]

    @staticmethod
    def _mutate(path, old, new):
        """Replace ``old`` once in ``path``, proving the target was there."""
        text = path.read_text(encoding="utf-8")
        assert text.count(old) == 1, (
            f"{path.name}: expected exactly one {old!r}, found {text.count(old)}")
        mutated = text.replace(old, new, 1)
        assert mutated != text
        return text, mutated

    @staticmethod
    def _only_change_is(before, after, expected_removed, expected_added):
        """The mutation touched its target and nothing else."""
        assert before.count(expected_removed) - after.count(expected_removed) == 1
        assert after.count(expected_added) - before.count(expected_added) == 1
        assert len(before.splitlines()) == len(after.splitlines())

    # --- 1. the replay claims, separately, in both spellings ---------------

    @pytest.mark.parametrize("spelling", ["Fourteen", "14"])
    def test_a_revived_clean_replay_count_is_caught_in_either_spelling(
            self, spelling, study):
        """'Fourteen clean replays' is the same claim as '14 clean replays'."""
        results, months = study
        before, after = self._mutate(
            RESEARCH_DOC,
            "Subtracting it from 15 does not leave fourteen validated months.",
            f"{spelling} clean replays, not fifteen.")
        assert narrative_problems(before, results, months) == []
        problems = narrative_problems(after, results, months)
        assert any("fourteen validated replays" in p for p in problems), problems
        assert any("15 direct replays" in p and "11 with unanimous slack" in p
                   for p in problems), problems

    def test_the_raw_vintage_inference_is_caught_on_its_own(self, study):
        """Possession of raw vintages is a separate claim from the count.

        It is reinserted alone, with the replay-count correction left intact,
        so the failure cannot be credited to the other mutation.
        """
        results, months = study
        before, after = self._mutate(
            RESEARCH_DOC,
            'Nor does\n"fifteen replays less December 2024" identify a set of '
            'validated months — see\nthe replay table above, where ten of the '
            'eleven slack-corroborated months carry\nno category verdict.',
            'This study has those for fourteen months out of 189 — fifteen '
            'replays\nless the December 2024 exception.')
        assert narrative_problems(before, results, months) == []
        problems = narrative_problems(after, results, months)
        assert any("subtracting it leaves no validated set" in p
                   for p in problems), problems
        # the replay-count sentence is untouched, so this is the vintage claim
        assert "does not leave fourteen validated months" in after

    def test_a_withdrawn_quotation_still_passes(self, study):
        """A sentence retiring the claim necessarily quotes it."""
        results, months = study
        text = NOTICE.read_text(encoding="utf-8")
        assert 'The earlier phrasing, "14 clean end-to-end replays", has been' in text
        assert narrative_problems(text, results, months) == []

    def test_a_claim_revived_in_the_next_sentence_still_fails(self, study):
        """Proximity to a retirement must not launder a revival."""
        results, months = study
        revived = (NOTICE.read_text(encoding="utf-8")
                   + "\n\nThat leaves 14 clean end-to-end replays after all.\n")
        problems = narrative_problems(revived, results, months)
        assert any("fourteen validated replays" in p for p in problems), problems

    # --- 2. the transition magnitude, in each document separately ----------

    def test_the_wrong_transition_maximum_is_caught_in_the_report(self, study):
        """0.75 is C - P; a changeover sentence needs 0.71."""
        results, months = study
        before, after = self._mutate(
            RESEARCH_DOC,
            "gives the size of that artefact for the selected methodology — up to 0.71",
            "gives the size of that artefact for the selected methodology — up to 0.75")
        assert narrative_problems(before, results, months) == []
        problems = narrative_problems(after, results, months)
        assert any("0.75" in p and "0.71" in p and "comparing across" in p
                   for p in problems), problems

    def test_the_wrong_transition_maximum_is_caught_in_the_whole_notice(
            self, study):
        """The reviewer notes still carry 0.71; that must not excuse the body.

        This is the case the document-global check missed: the figure is wrong
        where a reader meets it and right where only a reviewer does.
        """
        results, months = study
        before, after = self._mutate(
            NOTICE, "is about **0.71\npoints**", "is about **0.75\npoints**")
        assert narrative_problems(before, results, months) == []
        assert "quoted as 0.71 in the guidance" in after, "notes must keep 0.71"
        problems = narrative_problems(after, results, months)
        assert any("comparing across the methodology change" in p
                   for p in problems), problems

    def test_legitimate_repair_only_wording_passes(self, study):
        """C - P may quote 0.75 where the repair itself is described."""
        results, months = study
        assert narrative_problems(
            "Correcting these two faults moves the median quintile's DMI by up "
            "to 0.75 points in a single month.", results, months) == []
        assert narrative_problems(
            "The repair on its own, C \u2212 P, has a Median maximum of 0.75 "
            "points when compared with the published series.",
            results, months) == []

    # --- 3. the display ties, rendered per specification ------------------

    @pytest.mark.parametrize("old,new", [
        ("under **C only**", "under **A only**"),
        ("September 2026 under C alone", "September 2026 under A alone"),
    ])
    def test_a_wrong_september_attribution_is_caught(self, old, new, study):
        """Both the explanation and the proposed replacement are checked."""
        results, months = study
        before, after = self._mutate(PR50_DRAFT, old, new)
        assert narrative_problems(before, results, months) == []
        problems = narrative_problems(after, results, months)
        assert any("September 2026 is said to tie under A alone" in p
                   and "['C']" in p for p in problems), problems

    def test_the_ties_come_from_rendered_strings_not_margins(self, study):
        """Q4 and Q5 are rendered separately, per specification.

        August ties under C and A, September under C alone, neither under P.
        The September margins are far below half a cent, so a rounded margin
        would call both months a tie under both vectors.
        """
        results, _ = study
        cases = {c["case_id"]: c for c in results["case_audit"]["cases"]}
        expected = {"2026-08": ["A", "C"], "2026-09": ["C"]}
        for period, want in expected.items():
            specs = sorted(c for c in cases if c.startswith(period + "|"))
            assert len(specs) == 2, specs
            for spec in specs:
                tied = sorted(
                    v for v in VECTOR_IDS
                    if (cases[spec]["scores"][v]["rendered_dmi_by_group"]["Q4"]
                        == cases[spec]["scores"][v]["rendered_dmi_by_group"]["Q5"]))
                assert tied == want, f"{spec}: {tied} != {want}"
                assert "P" not in tied
                # the margin alone cannot decide it
                for vector in VECTOR_IDS:
                    scores = cases[spec]["scores"][vector]
                    margin = abs(scores["dmi_by_group"]["Q4"]
                                 - scores["dmi_by_group"]["Q5"])
                    if period == "2026-09" and vector in ("A", "C"):
                        assert margin < 0.005, (spec, vector, margin)

    # --- 4. input lineage and the contribution-only claim -----------------

    def test_attributing_a_published_figure_to_a_file_is_caught(self, study):
        """A reproduction does not identify the file originally read."""
        results, months = study
        problems = narrative_problems(
            "The published January to November 2024 figures were computed from "
            "other files that carry the intended series, so those months are "
            "unaffected.", results, months)
        assert any("not which file was originally read" in p
                   for p in problems), problems

    def test_the_corrected_lineage_wording_passes(self, study):
        """Saying which series reproduces a figure is supported."""
        results, months = study
        assert narrative_problems(
            "The January to November 2024 figures reproduce using Other goods "
            "and services, the intended series. These comparisons cannot "
            "identify the original files used to produce them.",
            results, months) == []

    def test_calling_the_whole_history_independently_verified_is_caught(
            self, study):
        """174 of 189 months are reconstructed from the published figures."""
        results, months = study
        problems = narrative_problems(
            "The corrected weight vectors have been independently recomputed "
            "against the published series for every month of the index's "
            "history, and in every case the published figures reproduce from "
            "their own recorded inputs first.", results, months)
        assert any("independently verified" in p and "174" in p
                   for p in problems), problems
        observed = [m for m in months if m["observed"]]
        direct = [m for m in observed if m["evidence_basis"] == "direct_replay"]
        assert len(direct) == 15 and len(observed) - len(direct) == 174

    def test_the_corrected_independence_wording_passes(self, study):
        """Naming the arithmetic for what it is, is supported."""
        results, months = study
        assert narrative_problems(
            "For 15 of those 189 months the reproduction starts from preserved "
            "price files. For the other 174 it is arithmetic: the price "
            "movements are recovered from the published figures themselves, "
            "which cannot check the prices it was given.",
            results, months) == []

    # --- PR-body wording, as snippets: the body itself is not in the repo ---

    def test_the_pr_body_disagreement_wording_is_checkable(self, study):
        """The 24 disagreements are 12 months against two files, not 24 months.

        The pull request body is not a repository file, so its wording is
        checked here as a snippet and against the live body separately, by
        hand, before the description is updated. What this pins is the
        arithmetic the sentence rests on.
        """
        results, _ = study
        rows = results["snapshot"]["cpi_cross_file_disagreements"]
        periods = {r["period"] for r in rows}
        pairs = {(r["left_source"], r["right_source"]) for r in rows}
        assert len(rows) == 24
        assert len(periods) == 12
        assert len(pairs) == 2
        assert all(r["category_id"] == "CPI_OTHER" for r in rows)
        assert all(p[0] == "cpi_levels_2023_2024.json" for p in pairs)
        # every month carries exactly one disagreement per competing file
        assert all(sum(1 for r in rows if r["period"] == m) == 2 for m in periods)

    def test_the_contribution_only_disagreement_claim_is_caught(self, study):
        """The withdrawn sentence itself, through the checker.

        The earlier wording said the recorded disagreements all land on months
        the study reaches by inversion, so no direct replay could be touched.
        December 2024 refutes it: a direct replay carrying two of the
        differences. Counting the rows, which a neighbouring test does, never
        exercised this claim.
        """
        results, months = study
        claim = ("this\ntree's 24 real disagreements all fall on months that "
                 "rest on the contribution\npath anyway, so it passes while "
                 "still reporting every one of them.")
        problems = narrative_problems(claim, results, months)
        assert problems, "the contribution-only claim went undetected"
        assert any("direct replay" in p and "2024-12" in p for p in problems), (
            "flagged, but not for the direct-replay counterexample: "
            + "; ".join(problems))

    def test_the_explicit_withdrawal_of_that_claim_passes(self, study):
        """Saying the claim was false must not itself trip the check."""
        results, months = study
        assert narrative_problems(
            "The claim that every disagreement falls on a contribution-only "
            "month was false.", results, months) == []

    def test_a_december_statement_of_fact_passes(self, study):
        """The true version of the same facts carries no claim to refute."""
        results, months = study
        assert narrative_problems(
            "December 2024 has two cross-file differences and a direct "
            "replay.", results, months) == []

    def test_describing_the_check_does_not_trip_it(self, study):
        """Saying a claim is refuted must not read as making it.

        The pull request body describes what the new check does, and that
        description names the claim in order to say it is refuted. Found by
        running the checker over the live body: "refuted" was missing from the
        withdrawal vocabulary, so the explanation of the fix was flagged by the
        fix. A document that corrects an overclaim has to be able to name it.
        """
        results, months = study
        assert narrative_problems(
            "A claim that the disagreements all fall on contribution-path "
            "months is refuted by joining the recorded periods to each "
            "month's evidence basis.", results, months) == []

    def test_the_unqualified_uniqueness_claim_is_caught(self, study):
        """"Exactly one published month" is true of twelve, not of 189.

        The category could be assessed for 12 of the 189 observed months. A
        uniqueness claim pitched at the published series reads as a finding
        about all of them, and the other 177 carry no verdict either way.
        """
        results, months = study
        problems = narrative_problems(
            "Exactly one published month rests on the substituted series "
            "itself.", results, months)
        assert problems, "the unqualified uniqueness claim went undetected"
        assert any("uniqueness" in p and "177" in p for p in problems), (
            "flagged, but not for the unassessed remainder: "
            + "; ".join(problems))

    def test_the_same_claim_scoped_to_the_assessed_months_passes(self, study):
        """Naming the assessed population makes the identical claim true."""
        results, months = study
        assert narrative_problems(
            "Among the 12 assessed months, only December 2024 reproduces "
            "under All items. The other 177 months were not assessed.",
            results, months) == []

    def test_the_report_scopes_its_december_uniqueness_claim(self, study):
        """The committed report must carry the qualification, not just pass.

        A document can satisfy the checker by never making the claim. This
        asserts the report makes it *and* scopes it, so deleting the
        qualification is caught here as well as by the checker.
        """
        results, months = study
        report = RESEARCH_DOC.read_text(encoding="utf-8")
        assert re.search(
            r"12 published months whose price\s+category could be assessed",
            report), "the report no longer scopes the December claim"
        assert narrative_problems(report, results, months) == []

    def test_the_reports_basis_by_category_table_matches_the_study(self, study):
        """The report's basis-by-category grid, recomputed from the months.

        The grid states that the category evidence and the price-replay
        evidence meet only in December 2024. Every cell is derived here, so a
        change in the study moves the expectation instead of leaving a stale
        table behind in the prose.
        """
        _, months = study
        observed = [m for m in months if m["observed"]]
        grid = {}
        for m in observed:
            key = (m["evidence_basis"], m["input_category"]["status"])
            grid[key] = grid.get(key, 0) + 1
        assert grid.get(("direct_replay", "verified"), 0) == 0
        assert grid.get(("direct_replay", "substituted_series"), 0) == 1
        assert grid.get(("contribution_inversion", "substituted_series"), 0) == 0
        verified = grid.get(("contribution_inversion", "verified"), 0)
        rows = [
            ("direct replay", 0,
             grid.get(("direct_replay", "substituted_series"), 0),
             grid.get(("direct_replay", "not_assessed"), 0)),
            ("contribution inversion", verified, 0,
             grid.get(("contribution_inversion", "not_assessed"), 0)),
        ]
        report = RESEARCH_DOC.read_text(encoding="utf-8")
        for name, a, b, c in rows:
            total = a + b + c
            pattern = (rf"\|\s*{name}\s*\|\s*{a}\s*\|\s*{b}\s*\|"
                       rf"\s*{c}\s*\|\s*{total}\s*\|")
            assert re.search(pattern, report, re.I), (
                f"the report's {name!r} row no longer reads "
                f"{a}/{b}/{c}/{total}")
        # the only month where both kinds of evidence exist
        both = [m["reference_period"] for m in observed
                if m["evidence_basis"] == "direct_replay"
                and m["input_category"]["status"] != "not_assessed"]
        assert both == ["2024-12"], both

    def test_a_difference_at_one_endpoint_is_not_a_contradicted_window(self):
        """Why the mixed-snapshot check passed while the category check failed.

        December 2024's replay reads both endpoints from the 2023-2024 file.
        The two files that disagree at 2024-12 do not reach back to the
        2023-12 base, so neither covers the replay window and neither can
        contradict it. A disagreement at one endpoint is not a contradiction
        of the whole window.
        """
        covers = {}
        for name in ("cpi_levels_2023_2024.json", "cpi_levels_2024_2025.json",
                     "cpi_levels_2025_2026.json"):
            rows = json.loads(
                (REPO_ROOT / "data/staging" / name).read_text())["data"]
            covers[name] = {r["period"] for r in rows if "CPI_OTHER" in r}
        both = {n for n, p in covers.items() if {"2023-12", "2024-12"} <= p}
        assert both == {"cpi_levels_2023_2024.json"}
        for name in ("cpi_levels_2024_2025.json", "cpi_levels_2025_2026.json"):
            assert "2024-12" in covers[name]
            assert "2023-12" not in covers[name]
