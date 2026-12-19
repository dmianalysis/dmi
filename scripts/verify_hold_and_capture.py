#!/usr/bin/env python3
"""Run the whole hold-and-capture matrix offline, and fail on an absent case.

    python -m scripts.verify_hold_and_capture

One command, one exit status. It returns non-zero if any expected case is
missing, skipped or unsuccessful — not only if a case fails. A matrix that
quietly stops covering something is the failure this guards against, and a
suite that reports "all green" while a class silently vanished reports nothing
at all.

So every row below names the node ids it expects, the runner asserts that each
one was collected and passed, and ``--list`` prints the lot. A renamed test
fails here until the row is updated, which is the point: the row is a claim
about what is covered.

It reaches no network, needs no credential, writes nothing outside a temporary
directory, and publishes nothing. ``--json`` emits the matrix as a
machine-readable record for the evidence packet.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: Acceptance row -> (what it demonstrates, the node ids that must pass).
#: Classes rather than individual tests where the whole class is the case;
#: individual ids where one specific behaviour is the claim.
MATRIX = {
    "H01": (
        "Scheduled event, explicit live preparation, rerun and manual period "
        "override: correct held or refusal status, no release output",
        [
            "tests/test_publication_hold.py::TestTheDecisionMatrix",
            "tests/test_publication_hold.py::TestTheReceipt",
        ],
    ),
    "H02": (
        "Matching main pushes including a workflow-only change, production "
        "dispatch, dashboard dispatch, plugin direct and reusable calls: "
        "blocked before privileged work, no secret inheritance",
        [
            "tests/test_publication_hold.py::TestTheGateIsWiredIn",
            "tests/test_publication_hold.py::TestHeldPathsReachNoCredential",
            "tests/test_publication_hold.py::TestTheSupersededContractsAreDocumented",
        ],
    ),
    "H03": (
        "Missing, invalid or conflicting policy, unexpected mode, untrusted "
        "ref, fake override and old attempt: refusal with the correct reason",
        [
            "tests/test_publication_hold.py::TestTheGateNeverGrantsPublication",
            "tests/test_publication_hold.py::TestAnUnusablePolicyRefuses",
            "tests/test_publication_hold.py::TestTheGateMustBeReviewedCode",
            "tests/test_publication_hold.py::TestThePolicyDocument",
        ],
    ),
    "H04": (
        "Fixture validation, deterministic local builds, private capture and "
        "offline replay succeed under the hold",
        [
            "tests/test_private_capture.py::TestC01SeparateAcquisitions",
            "tests/test_private_capture.py::TestC07Replay",
            "tests/test_monthly_workflow_safety.py",
        ],
    ),
    "H05": (
        "The watchdog classifies a held month only from evidence the run "
        "recorded, and never hides a missing or unexpected release",
        [
            "tests/test_monthly_release_watchdog.py::TestPublicationHeldClassification",
            "tests/test_monthly_release_watchdog.py::TestAHeldClassificationNeedsEachPieceOfEvidence",
            "tests/test_monthly_release_watchdog.py::TestAHoldNeverHidesARelease",
            "tests/test_monthly_release_watchdog.py::TestTheHoldDoesNotRewriteHistory",
        ],
    ),
    "H06": (
        "Gate jobs run before dependency installation and hold no write scope",
        [
            "tests/test_python_runtime_policy.py::TestPublicationHoldGateExemption",
            "tests/test_monthly_release_watchdog.py::TestNoPublicationAuthority",
        ],
    ),
    "C01": (
        "Labor first then prices, December 2026 and January 2027, correct CPI "
        "bases, every cell traced to raw bytes, no staging-window collision",
        [
            "tests/test_private_capture.py::TestC01SeparateAcquisitions",
            "tests/test_private_capture.py::TestC01Destinations",
        ],
    ),
    "C02": (
        "All Items under Other, id swap, missing endpoint, duplicate month, "
        "annual average, bad value, unsuccessful or truncated response, "
        "conflicting sources",
        [
            "tests/test_private_capture.py::TestC02CpiFaults",
            "tests/test_private_capture.py::TestC02CaptureHappensBeforeParsing",
        ],
    ),
    "C03": (
        "Missing, stale, swapped or wrong-month U-3/U-6, contaminated "
        "staging, absent API key during replay",
        ["tests/test_private_capture.py::TestC03LaborAndSlack"],
    ),
    "C04": (
        "Repeat capture, revised value, concurrent writers, interruption and "
        "a full destination",
        ["tests/test_private_capture.py::TestC04AppendOnly"],
    ),
    "C05": (
        "Edited bytes, manifest, receipt or identity, both payload and local "
        "manifest replaced, removed and added files, unsafe paths",
        ["tests/test_private_capture.py::TestC05Verification"],
    ),
    "C06": (
        "Sentinel in the request credential, the response echo, error text "
        "and every debug path",
        ["tests/test_private_capture.py::TestC06Credentials"],
    ),
    "C07": (
        "Clean and restored replay, wrong identity, conflicting alias, "
        "missing dependency or input, no historical modification",
        ["tests/test_private_capture.py::TestC07Replay"],
    ),
    "C08": (
        "Independent reference agreement, mismatch and absence; the storage "
        "and retention verdicts",
        [
            "tests/test_private_capture.py::TestC08ReferenceAndStorage",
            "tests/test_private_capture.py::TestSchemas",
        ],
    ),
    "E01": (
        "The real workflow graph, job permissions, and a deliberately "
        "disconnected gate",
        [
            "tests/test_publication_hold.py::TestTheGateIsWiredIn",
            "tests/test_publication_hold.py::TestADisconnectedGateFailsTheSuite",
            "tests/test_unavailable_periods_gate.py::TestWorkflowsCannotReachTheRegistry",
        ],
    ),
}

#: Cases that are expected to be skipped unless their precondition is met, and
#: what makes them run. Anything else skipped is a failure.
CONDITIONAL = {
    "tests/test_private_capture.py::TestC07Replay::"
    "test_the_other_interpreter_reproduces_the_same_numbers":
        "DMI_OTHER_PYTHON must point at the second interpreter",
}


def _report_path(directory: Path) -> Path:
    return directory / "report.json"


def run_pytest(node_ids, *, report: Path, extra=()) -> dict:
    command = [sys.executable, "-B", "-m", "pytest", *node_ids, "-q",
               "-p", "no:cacheprovider",
               f"--json-report-file={report}", *extra]
    environment = {**os.environ, "PYTHONPATH": str(ROOT),
                   "PYTHONDONTWRITEBYTECODE": "1"}
    started = time.time()
    completed = subprocess.run(command, cwd=str(ROOT), env=environment,
                               capture_output=True, text=True)
    return {
        "returncode": completed.returncode,
        "seconds": round(time.time() - started, 1),
        "stdout_tail": completed.stdout[-4000:],
        "stderr_tail": completed.stderr[-2000:],
    }


def collect_outcomes(node_ids) -> tuple:
    """Run the named ids and return ``(outcomes, raw)``.

    ``--json-report`` is not a repository dependency, so outcomes are parsed
    from pytest's own verbose line output instead. That keeps this runnable
    from a bare checkout with the repository lock and nothing else.
    """
    command = [sys.executable, "-B", "-m", "pytest", *node_ids, "-v",
               "-p", "no:cacheprovider", "--no-header", "-rN"]
    environment = {**os.environ, "PYTHONPATH": str(ROOT),
                   "PYTHONDONTWRITEBYTECODE": "1"}
    started = time.time()
    completed = subprocess.run(command, cwd=str(ROOT), env=environment,
                               capture_output=True, text=True)
    outcomes = {}
    pattern = re.compile(
        r"^(?P<nodeid>tests/\S+?::\S+?)\s+(?P<outcome>PASSED|FAILED|ERROR|"
        r"SKIPPED|XFAIL|XPASS)")
    for line in completed.stdout.splitlines():
        match = pattern.match(line.strip())
        if match:
            outcomes[match.group("nodeid")] = match.group("outcome")
    return outcomes, {
        "returncode": completed.returncode,
        "seconds": round(time.time() - started, 1),
        "collected": len(outcomes),
        "stdout_tail": completed.stdout[-3000:],
        "stderr_tail": completed.stderr[-1500:],
    }


def evaluate(row: str, node_ids, outcomes) -> dict:
    """Which of a row's cases ran, and how. Absent is a failure."""
    matched = {}
    for wanted in node_ids:
        found = {nodeid: outcome for nodeid, outcome in outcomes.items()
                 if nodeid == wanted or nodeid.startswith(wanted + "::")}
        matched[wanted] = found
    problems = []
    counts = {"passed": 0, "failed": 0, "skipped": 0, "absent": 0}
    for wanted, found in matched.items():
        if not found:
            counts["absent"] += 1
            problems.append(
                f"{row}: {wanted} collected no tests. An expected case that is "
                "absent is a failure, not a pass — if it was renamed, update "
                "MATRIX; if it was deleted, say why.")
            continue
        for nodeid, outcome in sorted(found.items()):
            if outcome == "PASSED":
                counts["passed"] += 1
            elif outcome == "SKIPPED":
                counts["skipped"] += 1
                if nodeid in CONDITIONAL:
                    problems.append(
                        f"{row}: {nodeid} was skipped. {CONDITIONAL[nodeid]}")
                else:
                    problems.append(
                        f"{row}: {nodeid} was skipped, and nothing declares it "
                        "conditional. A skipped case covers nothing.")
            else:
                counts["failed"] += 1
                problems.append(f"{row}: {nodeid} -> {outcome}")
    return {
        "row": row,
        "counts": counts,
        "cases": {w: len(f) for w, f in matched.items()},
        "problems": problems,
        "ok": not problems,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the publication-hold and private-capture acceptance "
                    "matrix offline. Non-zero if any expected case is absent, "
                    "skipped or unsuccessful.")
    parser.add_argument("--list", action="store_true",
                        help="print the matrix and exit")
    parser.add_argument("--rows", nargs="*", metavar="ROW",
                        help="run only these rows (default: all)")
    parser.add_argument("--json", metavar="PATH",
                        help="write the matrix as JSON here")
    parser.add_argument("--other-python", metavar="PATH",
                        help="a second interpreter, enabling the "
                             "cross-interpreter replay case")
    args = parser.parse_args(argv)

    if args.list:
        for row, (what, ids) in MATRIX.items():
            print(f"{row}  {what}")
            for nodeid in ids:
                print(f"      {nodeid}")
        return 0

    if args.other_python:
        os.environ["DMI_OTHER_PYTHON"] = args.other_python

    rows = args.rows or list(MATRIX)
    unknown = [r for r in rows if r not in MATRIX]
    if unknown:
        print(f"unknown row(s): {unknown}", file=sys.stderr)
        return 2

    # Every node id once, so the suite runs once rather than per row.
    wanted = sorted({nodeid for row in rows for nodeid in MATRIX[row][1]})
    print(f"running {len(wanted)} node selections for {len(rows)} rows "
          f"on {sys.version.split()[0]}\n")
    outcomes, raw = collect_outcomes(wanted)

    results = [evaluate(row, MATRIX[row][1], outcomes) for row in rows]
    width = max(len(r) for r in rows)
    print(f"{'row':{width}}  {'pass':>5} {'fail':>5} {'skip':>5} {'absent':>7}  status")
    for result in results:
        counts = result["counts"]
        print(f"{result['row']:{width}}  {counts['passed']:5} "
              f"{counts['failed']:5} {counts['skipped']:5} "
              f"{counts['absent']:7}  {'ok' if result['ok'] else 'FAILED'}")

    problems = [p for result in results for p in result["problems"]]
    if problems:
        print("\nproblems")
        for problem in problems:
            print(f"  - {problem}")

    record = {
        "generated_at_utc": __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc).isoformat(),
        "interpreter": sys.version.split()[0],
        "platform": sys.platform,
        "rows": results,
        "total_cases_collected": raw["collected"],
        "pytest_returncode": raw["returncode"],
        "seconds": raw["seconds"],
        "ok": not problems and raw["returncode"] == 0,
    }
    if args.json:
        Path(args.json).write_text(json.dumps(record, indent=2) + "\n",
                                   encoding="utf-8")
        print(f"\nmatrix -> {args.json}")

    total = sum(r["counts"]["passed"] for r in results)
    print(f"\n{total} cases passed across {len(rows)} rows "
          f"in {raw['seconds']}s")
    if raw["returncode"] != 0 and not problems:
        print("pytest exited non-zero with no row problem; see its output:",
              file=sys.stderr)
        print(raw["stdout_tail"][-1500:], file=sys.stderr)
    return 0 if record["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
