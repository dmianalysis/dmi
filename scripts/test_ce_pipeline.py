#!/usr/bin/env python3
"""Build a CE expenditure weight candidate into an explicit, isolated directory.

This script used to download the CE table into ``data/raw`` and write the
extracted weights straight over ``data/curated/weights_by_group_2023.json`` —
the active weight set every published release reads. That default is gone.
There is no default output path, no default workbook, no default candidate and
no download: every run names what it reads and where it writes, the
destination must be outside the protected subtrees, and an existing output
file is refused rather than overwritten.

Nothing this script produces is authorized for publication. Candidates are
research artifacts; the release runner refuses any weight set that is not
pinned in ``registry/policies/approved_weight_identities_v0_1.json``.

    python -m scripts.test_ce_pipeline \
        --workbook /path/to/cu-income-quintiles-before-taxes-2023.xlsx \
        --candidate C \
        --output-dir /path/outside/the/repo/candidate-C
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

from dmi_pipeline.agents.ce_weights_builder import (
    CETableError,
    CandidateError,
    build_candidate_weights,
    candidate_ids,
    extract_ce_ledger,
    CODE_ROOT,
    DEFAULT_CANDIDATES_PATH,
    authoritative_provenance,
    reviewed_contract,
    UnsupportedCETable,
    write_candidate_outputs,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
# The calculation and builder revisions are properties of the library, not of
# this command, so they are imported rather than restated. Restating them here
# let the command and the library disagree.


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build one CE weight candidate into an explicit directory.",
    )
    parser.add_argument(
        "--workbook", required=True, type=Path,
        help="Path to the CE published-table XLSX. Required; never downloaded here.",
    )
    parser.add_argument(
        "--candidate", required=True,
        help="Candidate id from the candidates artifact (for example C or A).",
    )
    parser.add_argument(
        "--output-dir", required=True, type=Path,
        help="Directory to write into. Must be outside every protected subtree.",
    )
    parser.add_argument("--table-type", default="quintile", choices=["quintile", "decile"])
    parser.add_argument("--weights-year", type=int, default=2023)
    parser.add_argument(
        "--expect-workbook-sha256", default=None,
        help=(
            "An additional SHA-256 the workbook must also have. The reviewed "
            "source is pinned in the candidates artifact and is always enforced; "
            "this cannot relax it."
        ),
    )
    parser.add_argument(
        "--build-run-id", default=None,
        help="Identifier recorded in the outputs. Defaults to a digest-derived id.",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Validate and report, writing nothing.",
    )
    return parser.parse_args(argv)


def _git_sha() -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    sha = out.stdout.strip()
    return sha or None


def main(argv=None) -> int:
    args = parse_args(argv)

    if not args.workbook.is_file():
        print(f"✗ workbook not found: {args.workbook}", file=sys.stderr)
        return 2

    digest = hashlib.sha256(args.workbook.read_bytes()).hexdigest()
    if args.expect_workbook_sha256 and digest != args.expect_workbook_sha256:
        print(
            f"✗ workbook SHA-256 mismatch\n"
            f"    expected {args.expect_workbook_sha256}\n"
            f"    found    {digest}",
            file=sys.stderr,
        )
        return 2

    # The reviewed, committed definitions. There is deliberately no option to
    # supply another rules file: a candidate export is a claim about a reviewed
    # recipe, and a build is not entitled to redefine what "C" means. Tests that
    # need alternative rules call the library directly with candidates=...
    #
    # They come from the running code's own checkout through reviewed_contract(),
    # which also checks them against the digests the library holds. Reading the
    # file directly would skip that check.
    candidates = reviewed_contract()
    candidates_artifact = CODE_ROOT / DEFAULT_CANDIDATES_PATH
    if args.candidate not in candidate_ids(candidates):
        print(
            f"✗ unknown candidate {args.candidate!r}; "
            f"known: {candidate_ids(candidates)}",
            file=sys.stderr,
        )
        return 2

    print("=" * 72)
    print(f"CE weight candidate {args.candidate} — research build, not for publication")
    print("=" * 72)
    print(f"workbook        : {args.workbook}")
    print(f"workbook sha256 : {digest}")
    print(f"candidates      : {candidates_artifact}")

    try:
        ledger = extract_ce_ledger(
            args.workbook,
            args.table_type,
            weights_year=args.weights_year,
            candidates=candidates,
            expect_source_sha256=args.expect_workbook_sha256,
        )
        candidate = build_candidate_weights(
            ledger, args.candidate, candidates=candidates
        )
    except UnsupportedCETable as exc:
        print(f"✗ UnsupportedCETable: {exc}", file=sys.stderr)
        return 2
    except (CETableError, CandidateError) as exc:
        print(f"✗ {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(f"sheet           : {ledger.sheet_name}")
    print(f"block rows      : {ledger.block_first_row}–{ledger.block_last_row}")
    print(f"items resolved  : {len(ledger.items)}")
    print(f"mapping_id      : {candidate.mapping_id}")
    print(f"numeric_digest  : {candidate.numeric_digest()}")
    print("\nper-quintile reconciliation (percentage points):")
    for group_id in ledger.group_ids:
        parts = candidate.reconciliation[group_id]
        print(
            f"  {group_id}: T={parts['T_parent_total']:>6} "
            f"X={parts['X_explicit_exclusions']:>5} "
            f"B={parts['B_alcoholic_beverages']:>4} "
            f"unmapped={parts['unmapped_spending']:>4} "
            f"telephone={parts['telephone_transferred']:>4} "
            f"I={parts['I_included_total']:>6} "
            f"residual={parts['rounding_residual_T_minus_100']:>5}"
        )

    if args.dry_run:
        print("\n--dry-run: nothing written.")
        return 0

    run_id = args.build_run_id or f"CE_CANDIDATE_{args.candidate}_{digest[:12]}"
    try:
        written = write_candidate_outputs(
            candidate,
            args.output_dir,
            repo_root=REPO_ROOT,
            build_run_id=run_id,
            git_sha=_git_sha(),
            # Every other provenance field follows from the verified source and
            # the library, so it is derived from the one shared helper the
            # writer validates against rather than restated here.
            **authoritative_provenance(ledger, candidates),
        )
    except CandidateError as exc:
        print(f"✗ CandidateError: {exc}", file=sys.stderr)
        return 1

    print()
    for kind, path in written.items():
        body = path.read_bytes()
        print(f"  {kind:8s} {path}")
        print(f"           file sha256 {hashlib.sha256(body).hexdigest()}")
    print("\nNot authorized for publication. The release runner will refuse these.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
