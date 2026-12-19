"""Deterministic, offline research command.

    python -m research.ce_weight_impact --snapshot-root . --out-dir /tmp/run1

Reads only files under the snapshot root. No network, no download, no live
data preparation. Writes only into the directory named, and refuses to
overwrite a file that is already there.

``results.json`` and ``data_dictionary.json`` are deterministic: two runs on
one snapshot produce byte-identical files. Timestamps, the interpreter version
and the absolute paths live in ``run_metadata.json``, which is written only
when ``--with-run-metadata`` is given, precisely so the deterministic
comparison is not polluted by them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path

from .artifacts import ArtifactError
from .dictionary import RESULTS_SCHEMA_VERSION
from .runner import RESEARCH_ONLY_NOTICE, build_results, write_results
from .series_identity import SeriesIdentityError
from .snapshot import SnapshotError, load_snapshot
from .study import StudyError
from .vectors import VectorError, load_vectors

#: The typed validation errors this command is expected to meet when the
#: snapshot it is pointed at is wrong: a contradictory record, a malformed
#: artifact, a disagreeing series identity, a mixed checkout, an unusable
#: weight vector. Each is a statement about the *inputs*, so each earns a
#: concise diagnostic and a nonzero exit rather than a traceback. Anything
#: outside this tuple is a fault in this code and is deliberately left to
#: propagate, traceback and all.
VALIDATION_ERRORS = (
    SnapshotError,
    VectorError,
    StudyError,
    ArtifactError,
    SeriesIdentityError,
)


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m research.ce_weight_impact",
        description=(
            "Measure what the 2023 CE weight correction changes, over the 19 "
            "manifest cases and the whole published calendar. Research only."
        ),
    )
    parser.add_argument(
        "--snapshot-root", type=Path, default=Path("."),
        help="Repository state to read. Default: the current directory.",
    )
    parser.add_argument(
        "--out-dir", type=Path, default=None,
        help=(
            "Directory to write results.json and data_dictionary.json into. "
            "Created if absent; an existing file of either name stops the run. "
            "Omit to validate and print the summary without writing."
        ),
    )
    parser.add_argument(
        "--with-run-metadata", action="store_true",
        help=(
            "Also write run_metadata.json: timestamp, interpreter, platform "
            "and absolute paths. Kept out of results.json so that file stays "
            "deterministic."
        ),
    )
    parser.add_argument(
        "--allow-mixed-snapshot", action="store_true",
        help=(
            "Proceed when two preserved CPI files disagree about a month the "
            "study would otherwise replay directly, recording the affected "
            "months instead of refusing. Without this the snapshot is "
            "rejected, because every affected month would silently fall back "
            "to weaker evidence."
        ),
    )
    parser.add_argument(
        "--print-summary", action="store_true",
        help="Print a short human summary to stdout.",
    )
    return parser.parse_args(argv)


def _run_metadata(snapshot_root: Path, out_dir: Path | None) -> dict:
    return {
        "research_only": True,
        "notice": RESEARCH_ONLY_NOTICE,
        "generated_at": datetime.now(timezone.utc).isoformat(
            timespec="seconds").replace("+00:00", "Z"),
        "snapshot_root": str(Path(snapshot_root).resolve()),
        "out_dir": str(Path(out_dir).resolve()) if out_dir else None,
        "python_version": sys.version.split()[0],
        "platform": platform.platform(),
        "schema_version": RESULTS_SCHEMA_VERSION,
        "determinism_note": (
            "results.json and data_dictionary.json do not depend on anything "
            "in this file."
        ),
    }


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        snapshot = load_snapshot(args.snapshot_root)
        vectors = load_vectors(snapshot.root)
    except VALIDATION_ERRORS as exc:
        print(f"✗ {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    try:
        results = build_results(
            snapshot, vectors, allow_mixed_snapshot=args.allow_mixed_snapshot
        )
    except VALIDATION_ERRORS as exc:
        print(f"✗ {type(exc).__name__}: {exc}", file=sys.stderr)
        if isinstance(exc, SnapshotError) and "mixed snapshot" in str(exc):
            print(
                "  Point --snapshot-root at one coherent checkout, or pass "
                "--allow-mixed-snapshot to study the conflict itself.",
                file=sys.stderr,
            )
        return 2

    if args.out_dir is not None:
        metadata = _run_metadata(args.snapshot_root, args.out_dir) \
            if args.with_run_metadata else None
        try:
            written = write_results(results, args.out_dir, run_metadata=metadata)
        except FileExistsError as exc:
            print(f"✗ {exc}", file=sys.stderr)
            return 2
        for name, path in sorted(written.items()):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            print(f"  {name:22s} {path}")
            print(f"  {'':22s} sha256 {digest}")

    if args.print_summary or args.out_dir is None:
        audit = results["case_audit"]
        history = results["history"]
        mode = results["snapshot"]["mode"]
        print()
        print(RESEARCH_ONLY_NOTICE)
        print()
        if mode["is_the_verified_study"]:
            print("snapshot mode    : verified study")
        else:
            print("snapshot mode    : DIAGNOSTIC RUN -- not the verified study")
            for reason in mode["why_diagnostic"]:
                print(f"  reason         : {reason}")
            print(f"  {mode['consequence']}")
        print()
        print(f"cases            : {audit['case_count']} "
              f"({len(audit['distinct_months'])} months, "
              f"{audit['quintile_scores']} quintile scores)")
        for basis, ids in sorted(audit["by_evidence_basis"].items()):
            print(f"  {basis:24s} {len(ids)}")
        print(f"calendar slots   : {history['calendar_month_count']} "
              f"({history['observed_month_count']} observed, "
              f"{history['gap_month_count']} reviewed gaps, "
              f"{history['reconstructed_row_count']} rows)")
        for basis, count in sorted(history["by_evidence_basis_counts"].items()):
            print(f"  {basis:24s} {count}")
        print(f"slack plus cases : {history['slack_plus_coverage']['published_case_count']}")
        summary = history["input_category_summary"]
        print(f"input category   : "
              + ", ".join(f"{k} {v}" for k, v in sorted(
                  summary["judgment_2_input_category_verified"]
                  ["by_status_counts"].items())))
        print(f"matched replays  : "
              f"{summary['direct_replays']['fully_matched_input_replay_count']}"
              f" of {summary['direct_replays']['count']} direct replays have "
              f"both prices and slack matched")
        adjudication = results["pr50_adjudication"]
        if not adjudication["applicable"]:
            print()
            print("pr50 adjudication: WITHHELD")
            print(f"  {adjudication['withheld']}")
        for name in results["comparisons_reported"]:
            metric = audit["extrema"][name]
            cells = " ".join(
                f"{metric[k]['metric_label']}={metric[k]['max_abs_change_points']:.4f}"
                for k in ("dmi_median", "dmi_stress", "income_pressure_spread",
                          "income_pressure_tilt")
            )
            print(f"  {audit['case_count']}-case max |Δ| {name:12s} {cells}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
