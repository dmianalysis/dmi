"""Assemble one deterministic study run from one snapshot."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Dict, List, Mapping

from .dictionary import RESULTS_SCHEMA_VERSION, data_dictionary
from .metrics import DisplayRule
from .snapshot import Snapshot, SnapshotError, load_snapshot
from .study import (
    COMPARISONS,
    POINT_TOLERANCE,
    adjudicate_pr50,
    run_case_audit,
    run_display_study,
    run_endpoint_study,
    run_history,
)
from .vectors import (
    CATEGORY_IDS,
    GROUP_IDS,
    REVIEWED_DIGESTS,
    VECTOR_IDS,
    VECTOR_ROLES,
    WeightVector,
    load_vectors,
)

#: Fixed banner on every artifact this package writes.
RESEARCH_ONLY_NOTICE = (
    "RESEARCH ONLY. Nothing in this document is published, approved, "
    "activated or deployed. P remains the sole operationally recognized "
    "weight identity; C is unapproved; A is the selected successor "
    "methodology and is inactive pending separate authorization; the "
    "publication hold is in force. These numbers do not restate any "
    "published DMI observation."
)

#: Citations the study rests on, carried into the results.
ATTRIBUTION = {
    "methodology": {
        "author": "Thomas C. Williams",
        "title": "The Distributional Misery Index",
        "version": "v0.4.6",
        "url": "https://zenodo.org/records/21881671",
        "sections_used": ["4", "8.3", "8.4"],
    },
    "expenditure_source": {
        "publisher": "U.S. Bureau of Labor Statistics",
        "program": "Consumer Expenditure Surveys",
        "year": 2023,
        "table": (
            "Table 1101. Quintiles of income before taxes: Annual expenditure "
            "means, shares, standard errors, and relative standard errors"
        ),
        "url": "https://www.bls.gov/opub/reports/consumer-expenditures/2023/home.htm",
    },
    "price_classification": {
        "publisher": "U.S. Bureau of Labor Statistics",
        "program": "Consumer Price Index relative importance",
        "year": 2023,
        "url": "https://www.bls.gov/cpi/tables/relative-importance/2023.htm",
    },
    "price_series_note": (
        "C and A use the same combined price series as P: the eight weighted "
        "CPI-U major-group indexes. A changes expenditure coverage only. It "
        "does not estimate separate quintile-specific alcohol price changes, "
        "and no alcohol-specific index is introduced anywhere in this study."
    ),
}


def _vector_payload(vector: WeightVector) -> Dict[str, object]:
    return {
        "vector_id": vector.vector_id,
        "role": vector.role,
        "numeric_digest": vector.numeric_digest,
        "numeric_digest_algorithm": "sha256/group|category|float.hex",
        "mapping_id": vector.mapping_id,
        "source_path": vector.source_path,
        "authorized_for_publication": False,
        "group_sums": {g: vector.group_sum(g) for g in GROUP_IDS},
        "weights": {
            g: {c: vector.weight(g, c) for c in CATEGORY_IDS} for g in GROUP_IDS
        },
    }


def mixed_snapshot_months(*blocks: Mapping) -> List[dict]:
    """Every month whose direct replay was refused for a vintage conflict.

    ``Snapshot.coherent_cpi_sources`` refuses to replay a month when two
    preserved files that both carry its endpoints disagree, because the answer
    would then depend on which file was read first. That refusal is recorded
    per month. On its own it is only a downgrade: the month falls back to the
    contribution path and the study still runs, which is exactly how a bad
    vintage dropped into ``data/staging/`` could weaken the evidence without
    anyone noticing. This collects those months so the command can refuse the
    snapshot instead.
    """
    out: Dict[str, dict] = {}
    for block in blocks:
        for case in block.get("cases", ()) or ():
            verdict = (case.get("paths_attempted") or {}).get("direct_replay") or {}
            if verdict.get("status") == "refused_mixed_snapshot":
                out[case["case_id"]] = {
                    "case_id": case["case_id"],
                    "reference_period": case["reference_period"],
                    "detail": verdict.get("detail"),
                }
        for month in block.get("months", ()) or ():
            verdict = (month.get("paths_attempted") or {}).get("direct_replay") or {}
            if verdict.get("status") == "refused_mixed_snapshot":
                key = month.get("case_id") or month["reference_period"]
                out.setdefault(key, {
                    "case_id": key,
                    "reference_period": month["reference_period"],
                    "detail": verdict.get("detail"),
                })
    return [out[k] for k in sorted(out)]


#: The sha256 of the canonical JSON of the inventory this study was verified
#: on. One digest over all 211 required inputs, so any changed, added or
#: removed byte of them moves it. It gates the dated claims and nothing else:
#: a run on a different inventory is legitimate research, it is simply not the
#: verified study, and must not present itself as one.
VERIFIED_SNAPSHOT_INVENTORY_SHA256 = (
    "3e24619b1b87ce2e3e40c72bfc5034c02e7c18ac414a9cb08989fbd0a0555ea3"
)


def inventory_digest(snapshot: Snapshot) -> str:
    """One digest over the whole hashed inventory, order-independent."""
    canonical = json.dumps(
        {rel: digest for rel, digest in sorted(snapshot.inventory.items())},
        sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def snapshot_mode(snapshot: Snapshot, *, allow_mixed_snapshot: bool) -> Dict[str, object]:
    """Verified study, or diagnostic run. Never silently the first.

    The default is a strict comparison against the inventory the study was
    verified on. Anything else -- a mutated input, an added file, a removed
    one, or a declared override such as --allow-mixed-snapshot -- makes the run
    diagnostic. A diagnostic run computes everything it can and is clearly
    labelled; what it does not do is emit a dated certification, because it is
    not the population and inputs that certification was established on.
    """
    digest = inventory_digest(snapshot)
    matches = digest == VERIFIED_SNAPSHOT_INVENTORY_SHA256
    reasons = []
    if not matches:
        reasons.append(
            f"the hashed inventory digest is {digest}, and the verified study "
            f"ran on {VERIFIED_SNAPSHOT_INVENTORY_SHA256}"
        )
    if allow_mixed_snapshot:
        reasons.append(
            "--allow-mixed-snapshot was given, which is a declared diagnostic "
            "override of the default refusal"
        )
    verified = matches and not allow_mixed_snapshot
    return {
        "mode": "verified" if verified else "diagnostic",
        "is_the_verified_study": verified,
        "inventory_digest": digest,
        "verified_inventory_digest": VERIFIED_SNAPSHOT_INVENTORY_SHA256,
        "inventory_file_count": len(snapshot.inventory),
        "declared_overrides": (
            ["allow_mixed_snapshot"] if allow_mixed_snapshot else []
        ),
        "why_diagnostic": reasons,
        "consequence": (
            "this run is the verified study: dated claims about it are in "
            "scope"
            if verified else
            "this is a diagnostic run. Every number below is computed from "
            "the inputs actually present and is reported in full; no dated "
            "correction text and no external evidence claim is emitted, "
            "because those belong to the verified study and a changed root "
            "does not inherit its adjudication."
        ),
    }


def build_results(
    snapshot: Snapshot,
    vectors: Mapping[str, WeightVector],
    *,
    rule: DisplayRule | None = None,
    allow_mixed_snapshot: bool = False,
) -> Dict[str, object]:
    """The whole study, as one deterministic document.

    Refuses a mixed snapshot: if any month's direct replay was refused because
    two preserved CPI files disagree about its endpoints, the snapshot is not
    one coherent vintage and the study stops. ``allow_mixed_snapshot`` proceeds
    anyway and records the affected months in the output, for the case where
    the conflict is itself what is being studied.
    """
    rule = rule or DisplayRule()
    case_audit = run_case_audit(snapshot, vectors, rule)
    display = run_display_study(case_audit, rule)
    endpoints = run_endpoint_study(case_audit)
    history = run_history(
        snapshot, vectors, rule, [c["case_id"] for c in case_audit["cases"]]
    )
    # After the study, not before: the inventory is only complete once every
    # artifact has been read and hashed. A digest taken at load time would
    # cover the thirteen files load_snapshot itself opens and would miss a
    # mutated release document entirely.
    mode = snapshot_mode(snapshot, allow_mixed_snapshot=allow_mixed_snapshot)
    adjudication = adjudicate_pr50(case_audit, display, snapshot_mode=mode)
    mixed = mixed_snapshot_months(case_audit, history)
    if mixed and not allow_mixed_snapshot:
        periods = ", ".join(m["reference_period"] for m in mixed[:8])
        more = f" and {len(mixed) - 8} more" if len(mixed) > 8 else ""
        raise SnapshotError(
            f"mixed snapshot: {len(mixed)} month(s) cannot be replayed because "
            f"two preserved CPI files disagree about their endpoints "
            f"({periods}{more}). The snapshot under --snapshot-root is not one "
            f"coherent input vintage, and every affected month would silently "
            f"fall back to weaker evidence. First conflict: "
            f"{mixed[0]['detail']}"
        )
    return {
        "research_only": True,
        "notice": RESEARCH_ONLY_NOTICE,
        "study": "ce_weight_impact",
        "schema_version": RESULTS_SCHEMA_VERSION,
        "question_1": (
            "what did the correction and mapping change do in the 19 cases "
            "discussed in dmianalysis/dmi#50?"
        ),
        "question_2": (
            "how far back can the same analysis be supported, and which "
            "economic conclusions change?"
        ),
        "attribution": ATTRIBUTION,
        "comparisons_reported": [name for name, _, _ in COMPARISONS],
        "point_tolerance": POINT_TOLERANCE,
        "snapshot": {
            "mode": mode,
            "mixed_snapshot_months": mixed,
            "mixed_snapshot_allowed": bool(mixed) and allow_mixed_snapshot,
            "required_inputs": {
                rel: digest for rel, digest in sorted(snapshot.inventory.items())
            },
            "cpi_sources": [
                {"name": s.name, "relative_path": s.relative_path,
                 "sha256": s.sha256, "period_count": len(s.levels),
                 "first_period": min(s.levels), "last_period": max(s.levels)}
                for s in snapshot.cpi_sources
            ],
            "slack_sources": [
                {"name": s.name, "relative_path": s.relative_path,
                 "sha256": s.sha256, "measure": s.measure,
                 "period_count": len(s.values),
                 "first_period": min(s.values), "last_period": max(s.values)}
                for s in snapshot.slack_sources
            ],
            "cpi_cross_file_disagreements": snapshot.cpi_disagreements(),
            "notes": list(snapshot.notes),
        },
        "vectors": {vid: _vector_payload(vectors[vid]) for vid in VECTOR_IDS},
        "case_audit": case_audit,
        "display_study": display,
        "pr50_adjudication": adjudication,
        "endpoint_study": endpoints,
        "history": history,
    }


def evidence_inventory(results: Mapping[str, object]) -> Dict[str, object]:
    """One flat row per calendar month: what supports it, and how well.

    Small enough to read end to end, and complete: every slot the published
    calendar defines appears exactly once, gap months included.
    """
    history = results["history"]
    rows = []
    for month in history["months"]:
        row: Dict[str, object] = {
            "reference_period": month["reference_period"],
            "observed": month["observed"],
            "evidence_basis": month["evidence_basis"],
        }
        if month["observed"]:
            provenance = month.get("relatives_provenance") or {}
            row.update({
                "specification": month["specification"],
                "artifact": month["artifact"],
                "artifact_sha256": month["artifact_sha256"],
                "artifact_generation": month["artifact_generation"],
                "contributions_field": month["contributions_field"],
                "weights_vintage_declared": month["weights_vintage_declared"],
                "weights_vintage_verified": month["weights_vintage_verified"],
                "provenance_kind": provenance.get("kind"),
                "provenance_source": provenance.get("source")
                                     or provenance.get("artifact"),
                "max_P_recovery_error_points": month["max_P_recovery_error_points"],
                "also_in_case_audit": month["also_in_case_audit"],
                "duplicate_artifacts": month["duplicate_artifacts"],
                "separate_vintage_reconstruction": (
                    "separate_vintage_reconstruction" in month
                ),
                "candidate_values_present": month.get("scores") is not None,
            })
        else:
            row.update({
                "specification": None,
                "reviewed_reason": month["reviewed_reason"],
                "approved_in": month["approved_in"],
                "candidate_values_present": False,
                "note": month["note"],
            })
        rows.append(row)
    return {
        "research_only": True,
        "notice": RESEARCH_ONLY_NOTICE,
        "schema_version": RESULTS_SCHEMA_VERSION,
        "calendar_source": history["calendar_source"],
        "calendar_sha256": history["calendar_sha256"],
        "calendar_month_count": history["calendar_month_count"],
        "observed_month_count": history["observed_month_count"],
        "gap_month_count": history["gap_month_count"],
        "by_evidence_basis_counts": history["by_evidence_basis_counts"],
        "slack_plus_case_months": history["slack_plus_coverage"][
            "published_case_months"],
        "months": rows,
    }


def write_results(
    results: Mapping[str, object],
    out_dir: Path,
    *,
    run_metadata: Mapping[str, object] | None = None,
) -> Dict[str, Path]:
    """Write the study into a directory, refusing to touch anything present.

    An operator-supplied path is a destination, not permission to delete. The
    directory is created if it does not exist; an existing file with one of
    these names stops the run, and nothing at all is written.
    """
    out_dir = Path(out_dir)
    # The per-month history is split out. It is the bulk of the study by
    # volume and the least of it by argument: one file a reader can open and
    # one they can query, rather than one they cannot do either with.
    core = {k: v for k, v in results.items() if k != "history"}
    core["history"] = {
        k: v for k, v in results["history"].items() if k != "months"
    }
    core["history"]["months_file"] = "history_months.json"
    payloads: Dict[str, object] = {
        "results.json": core,
        "history_months.json": {
            "research_only": True,
            "notice": RESEARCH_ONLY_NOTICE,
            "schema_version": results["schema_version"],
            "calendar_sha256": results["history"]["calendar_sha256"],
            "month_count": len(results["history"]["months"]),
            "months": results["history"]["months"],
        },
        "evidence_inventory.json": evidence_inventory(results),
        "data_dictionary.json": data_dictionary(),
    }
    if run_metadata is not None:
        payloads["run_metadata.json"] = run_metadata

    if out_dir.exists() and not out_dir.is_dir():
        raise FileExistsError(f"output path exists and is not a directory: {out_dir}")
    clashes = [name for name in payloads if (out_dir / name).exists()]
    if clashes:
        raise FileExistsError(
            f"refusing to overwrite existing file(s) in {out_dir}: {sorted(clashes)}. "
            "Name an empty or new directory."
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    written: Dict[str, Path] = {}
    for name, payload in payloads.items():
        path = out_dir / name
        # sort_keys and a fixed separator make the bytes a function of the
        # content alone, so two runs on one snapshot are byte-identical.
        text = json.dumps(payload, indent=1, sort_keys=True,
                          ensure_ascii=False, allow_nan=False) + "\n"
        path.write_text(text, encoding="utf-8")
        written[name] = path
    return written


def run(snapshot_root: Path, out_dir: Path | None = None,
        run_metadata: Mapping[str, object] | None = None,
        *, allow_mixed_snapshot: bool = False) -> Dict[str, object]:
    """Load, study and optionally write. Returns the results document."""
    snapshot = load_snapshot(Path(snapshot_root))
    vectors = load_vectors(snapshot.root)
    results = build_results(
        snapshot, vectors, allow_mixed_snapshot=allow_mixed_snapshot
    )
    if out_dir is not None:
        write_results(results, Path(out_dir), run_metadata=run_metadata)
    return results
