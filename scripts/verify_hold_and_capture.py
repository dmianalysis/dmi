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
            "tests/test_publication_hold.py::TestR52AContradictoryPolicyIsAConfigurationError",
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
            "tests/test_monthly_release_watchdog.py::TestR52AReceiptMustBeAboutThisCycle",
            "tests/test_monthly_release_watchdog.py::TestR2TheHoldDecisionMustBeTheRightOnesDecision",
            "tests/test_monthly_release_watchdog.py::TestR3AHoldNeedsAJobThatFinishedOnTheRightWorkflow",
            "tests/test_monthly_release_watchdog.py::TestR4MonitoringNeedsCompleteAndConsistentEvidence",
            "tests/test_monthly_release_watchdog.py::TestR6TheGateMustActuallyDecide",
            "tests/test_monthly_release_watchdog.py::TestWorkflowShapeReadsStructureNotText",
            "tests/test_monthly_release_watchdog.py::TestR71TheGateIsTheReviewedInvocation",
        ],
    ),
    "H06": (
        "Gate jobs run before dependency installation and hold no write scope",
        [
            "tests/test_python_runtime_policy.py::TestPublicationHoldGateExemption",
            "tests/test_monthly_release_watchdog.py::TestNoPublicationAuthority",
            "tests/test_private_capture.py::TestR2OverdueReportingNeedsUsableEvidence",
            "tests/test_private_capture.py::TestR3OneRuleSetForWhatANumberMayBe",
            "tests/test_private_capture.py::TestR4StructureIsCheckedBeforeCrediting",
            "tests/test_private_capture.py::TestR5ASecondReportIsNotACustodyFailure",
            "tests/test_private_capture.py::TestR5ADamagedLedgerRefusesRatherThanCrashes",
            "tests/test_private_capture.py::TestR6NothingIsDiscardedOnTheWayIn",
            "tests/test_private_capture.py::TestR6TheReaderKeepsCustodyEvidenceLegible",
        ],
    ),
    "C01": (
        "Labor first then prices, December 2026 and January 2027, correct CPI "
        "bases, every cell traced to raw bytes, no staging-window collision",
        [
            "tests/test_private_capture.py::TestC01SeparateAcquisitions",
            "tests/test_private_capture.py::TestC01Destinations",
            "tests/test_private_capture.py::TestR52SyntheticNeverSatisfiesTheCalendar",
            "tests/test_private_capture.py::TestR2TheLedgerIsHeldToTheSamePrivacyRules",
            "tests/test_private_capture.py::TestR2OriginSurvivesIntoTheManifestAndReplay",
            "tests/test_private_capture.py::TestR3EveryDecisionAsksTheLedger",
            "tests/test_private_capture.py::TestR4OneValidatedLedgerIndexForEveryDecision",
        ],
    ),
    "C02": (
        "All Items under Other, id swap, missing endpoint, duplicate month, "
        "annual average, bad value, unsuccessful or truncated response, "
        "conflicting sources",
        [
            "tests/test_private_capture.py::TestC02CpiFaults",
            "tests/test_private_capture.py::TestC02CaptureHappensBeforeParsing",
            "tests/test_private_capture.py::TestR52CompetingVintagesAreNotResolvedByClock",
            "tests/test_private_capture.py::TestR2OverdueReportingNeedsUsableEvidence",
            "tests/test_private_capture.py::TestR3OneRuleSetForWhatANumberMayBe",
        ],
    ),
    "C03": (
        "Missing, stale, swapped or wrong-month U-3/U-6, contaminated "
        "staging, absent API key during replay",
        [
            "tests/test_private_capture.py::TestC03LaborAndSlack",
            "tests/test_private_capture.py::TestR52CompletenessIsCheckedAtCapture",
            "tests/test_private_capture.py::TestR52PricesWithoutLaborRefusesCleanly",
            "tests/test_private_capture.py::TestR2OverdueReportingNeedsUsableEvidence",
            "tests/test_private_capture.py::TestR3OneRuleSetForWhatANumberMayBe",
            "tests/test_private_capture.py::TestR4StructureIsCheckedBeforeCrediting",
        ],
    ),
    "C04": (
        "Repeat capture, revised value, concurrent writers, interruption and "
        "a full destination",
        [
            "tests/test_private_capture.py::TestC04AppendOnly",
            "tests/test_private_capture.py::TestR3EveryDecisionAsksTheLedger",
            "tests/test_private_capture.py::TestR3RevisionHistorySaysWhatChanged",
            "tests/test_private_capture.py::TestR4OneValidatedLedgerIndexForEveryDecision",
            "tests/test_private_capture.py::TestR4EveryAncestorIsVerifiedBeforeSealing",
            "tests/test_private_capture.py::TestR5ASecondReportIsNotACustodyFailure",
            "tests/test_private_capture.py::TestR5ADamagedLedgerRefusesRatherThanCrashes",
            "tests/test_private_capture.py::TestR6NothingIsDiscardedOnTheWayIn",
            "tests/test_private_capture.py::TestR6TheReaderKeepsCustodyEvidenceLegible",
        ],
    ),
    "C05": (
        "Edited bytes, manifest, receipt or identity, both payload and local "
        "manifest replaced, removed and added files, unsafe paths",
        [
            "tests/test_private_capture.py::TestC05Verification",
            "tests/test_private_capture.py::TestR52TheTrustedChainIsDemandedAtTheMomentOfUse",
            "tests/test_private_capture.py::TestR52ReportsAreWrittenPrivatelyAndCreateOnly",
            "tests/test_private_capture.py::TestR2CorroborationArrivesLaterWithoutRewritingHistory",
            "tests/test_private_capture.py::TestR2OriginSurvivesIntoTheManifestAndReplay",
            "tests/test_private_capture.py::TestR2OverdueReportingNeedsUsableEvidence",
            "tests/test_private_capture.py::TestR2TheLedgerIsHeldToTheSamePrivacyRules",
            "tests/test_private_capture.py::TestR3EveryDecisionAsksTheLedger",
            "tests/test_private_capture.py::TestR3RevisionHistorySaysWhatChanged",
            "tests/test_private_capture.py::TestR4OneValidatedLedgerIndexForEveryDecision",
            "tests/test_private_capture.py::TestR4EveryAncestorIsVerifiedBeforeSealing",
            "tests/test_private_capture.py::TestR5ASecondReportIsNotACustodyFailure",
            "tests/test_private_capture.py::TestR5ADamagedLedgerRefusesRatherThanCrashes",
            "tests/test_private_capture.py::TestR6NothingIsDiscardedOnTheWayIn",
            "tests/test_private_capture.py::TestR6TheReaderKeepsCustodyEvidenceLegible",
        ],
    ),
    "C06": (
        "Sentinel in the request credential, the response echo, error text "
        "and every debug path",
        ["tests/test_private_capture.py::TestC06Credentials"],
    ),
    "C07": (
        "Clean and restored replay, wrong identity, conflicting alias, "
        "missing dependency or input, no historical modification",
        [
            "tests/test_private_capture.py::TestC07Replay",
            "tests/test_private_capture.py::TestR52TheWorkbookIsHashedNotAssumed",
            "tests/test_private_capture.py::TestR2TheReplayIsHeldToItsOwnDependencyLock",
            "tests/test_private_capture.py::TestR2CorroborationArrivesLaterWithoutRewritingHistory",
            "tests/test_private_capture.py::TestR3WhatAReaderSeesIsPartOfTheComparison",
            "tests/test_private_capture.py::TestR3AMissingExpectedFileIsARefusal",
            "tests/test_private_capture.py::TestR4ExpectedResultsAreValidatedBeforeAnythingRuns",
            "tests/test_private_capture.py::TestR4OneValidatedLedgerIndexForEveryDecision",
            "tests/test_private_capture.py::TestR5ASecondReportIsNotACustodyFailure",
            "tests/test_private_capture.py::TestR5TheComparisonCannotAgreeAboutAValueItNeverSaw",
            "tests/test_evidence_packet.py::TestR5TheVerifierCannotMissASuccessorOrAMislabelledRow",
            "tests/test_private_capture.py::TestR6NothingIsDiscardedOnTheWayIn",
            "tests/test_private_capture.py::TestR6AMalformedQuestionIsNotAFinding",
            "tests/test_evidence_packet.py::TestR6TheVerifierChecksWhatItClaimsToProve",
        ],
    ),
    "C08": (
        "Independent reference agreement, mismatch and absence; the storage "
        "and retention verdicts",
        [
            "tests/test_private_capture.py::TestC08ReferenceAndStorage",
            "tests/test_private_capture.py::TestSchemas",
            "tests/test_private_capture.py::TestR52ReconciliationNeedsAnAttributedReference",
            "tests/test_private_capture.py::TestR2CorroborationArrivesLaterWithoutRewritingHistory",
            "tests/test_private_capture.py::TestR3SyntheticAgreementIsNotConfirmation",
            "tests/test_private_capture.py::TestR4EveryAncestorIsVerifiedBeforeSealing",
            "tests/test_evidence_packet.py::TestR5TheVerifierCannotMissASuccessorOrAMislabelledRow",
            "tests/test_evidence_packet.py::TestR6TheVerifierChecksWhatItClaimsToProve",
        ],
    ),
    "E01": (
        "The real workflow graph, job permissions, and a deliberately "
        "disconnected gate",
        [
            "tests/test_publication_hold.py::TestTheGateIsWiredIn",
            "tests/test_publication_hold.py::TestADisconnectedGateFailsTheSuite",
            "tests/test_unavailable_periods_gate.py::TestWorkflowsCannotReachTheRegistry",
            "tests/test_monthly_release_watchdog.py::TestR2TheHoldDecisionMustBeTheRightOnesDecision",
            "tests/test_monthly_release_watchdog.py::TestR3AHoldNeedsAJobThatFinishedOnTheRightWorkflow",
            "tests/test_monthly_release_watchdog.py::TestR4MonitoringNeedsCompleteAndConsistentEvidence",
            "tests/test_monthly_release_watchdog.py::TestR6TheGateMustActuallyDecide",
            "tests/test_monthly_release_watchdog.py::TestWorkflowShapeReadsStructureNotText",
            "tests/test_monthly_release_watchdog.py::TestR71TheGateIsTheReviewedInvocation",
        ],
    ),
    "E02": (
        "Protected paths and the deployment allowlist are unchanged, no "
        "changed file leaks a private path or a credential, and the private "
        "evidence packet verifies from a fresh extraction",
        [
            "tests/test_evidence_packet.py::TestE02ProtectedPathsAndLeakage",
            "tests/test_evidence_packet.py::TestE02ThePacketVerifier",
            "tests/test_evidence_packet.py::TestR4TheCapturePacketVerifierDetectsWhatItChecks",
            "tests/test_evidence_packet.py::TestR5TheVerifierCannotMissASuccessorOrAMislabelledRow",
            "tests/test_evidence_packet.py::TestR6TheVerifierChecksWhatItClaimsToProve",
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

#: The one case that cannot run inside a single-interpreter job, and is
#: excluded there by --single-interpreter rather than skipped.
#:
#: A `verify` job installs one interpreter against one lock file. The other
#: interpreter on the runner image has none of the repository's dependencies,
#: so a replay under it would fail on `import pandas` — which would say nothing
#: about whether the two produce the same numbers. The cross-interpreter
#: property is a property of the MATRIX, not of one job: `verify (3.12)` and
#: `verify (3.13)` each reproduce the published values, and the comparison
#: itself runs locally, where both interpreters exist with their own locks.
#:
#: This is a named exclusion of one node, not a mode that tolerates skips.
#: Every other skip still fails, and TestTheOfflineMatrixRunner holds the flag
#: to excluding exactly this one.
SINGLE_INTERPRETER_EXCLUSIONS = {
    "tests/test_private_capture.py::TestC07Replay::"
    "test_the_other_interpreter_reproduces_the_same_numbers":
        "needs two interpreters, each with the repository's dependencies "
        "installed against its own lock file. A CI verify job has one.",
}


#: Where the pinned list of expected cases lives.
#:
#: Class-based selection alone cannot see a case REMOVED from a class that
#: still has other tests: the class still resolves, the row still reports
#: "ok", and the coverage is quietly smaller. The independent review named
#: exactly this. So the node ids are pinned in a file, the runner fails when a
#: pinned case is absent, and adding one is a deliberate edit with a visible
#: diff rather than a silent change in what the row means.
EXPECTED_CASES = ROOT / "tests" / "acceptance_cases.json"


def read_expected() -> dict:
    """``{row: [node_id, ...]}``, or an empty mapping if not pinned yet."""
    if not EXPECTED_CASES.exists():
        return {}
    document = json.loads(EXPECTED_CASES.read_text(encoding="utf-8"))
    return document.get("rows", {})


def write_expected(rows: dict) -> None:
    """Pin the current collection. A deliberate act, never automatic."""
    EXPECTED_CASES.write_text(json.dumps({
        "comment": [
            "Pinned node ids per acceptance row. The matrix runner fails if "
            "one of these is absent, because class-based selection cannot "
            "see a case removed from a class that still has other tests.",
            "Regenerate deliberately with --write-expected, and read the "
            "diff: a line disappearing is coverage disappearing.",
        ],
        "rows": {row: sorted(ids) for row, ids in sorted(rows.items())},
        "case_count": sum(len(ids) for ids in rows.values()),
    }, indent=2) + "\n", encoding="utf-8")


def missing_pinned(row: str, outcomes: dict, expected: dict,
                   excluded) -> list:
    """Pinned cases for ``row`` that did not run at all."""
    excluded = set(excluded)
    return sorted(nodeid for nodeid in expected.get(row, ())
                  if nodeid not in outcomes and nodeid not in excluded)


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


def evaluate(row: str, node_ids, outcomes, *, excluded=()) -> dict:
    """Which of a row's cases ran, and how. Absent is a failure."""
    excluded = set(excluded)
    matched = {}
    for wanted in node_ids:
        found = {nodeid: outcome for nodeid, outcome in outcomes.items()
                 if (nodeid == wanted or nodeid.startswith(wanted + "::"))
                 and nodeid not in excluded}
        matched[wanted] = found
    problems = []
    counts = {"passed": 0, "failed": 0, "skipped": 0, "absent": 0,
              "excluded": sum(1 for n in excluded
                              if any(n == w or n.startswith(w + "::")
                                     for w in node_ids))}
    for wanted, found in matched.items():
        if not found and wanted in excluded:
            # The whole selection was excluded by name. Not absent: named.
            continue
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


def _interpreter_version(executable) -> "str | None":
    """The version of the comparison interpreter, as it reports itself."""
    if not executable:
        return None
    try:
        done = subprocess.run([executable, "-c",
                               "import sys; print(sys.version.split()[0])"],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() or None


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
    parser.add_argument("--write-expected", action="store_true",
                        help="pin the cases that ran into "
                             "tests/acceptance_cases.json. A deliberate act: "
                             "read the diff, because a line disappearing is "
                             "coverage disappearing.")
    parser.add_argument("--single-interpreter", action="store_true",
                        help="exclude by name the one case that needs two "
                             "interpreters with dependencies installed. For a "
                             "CI job, which has one. Every other skip still "
                             "fails.")
    args = parser.parse_args(argv)

    if args.list:
        for row, (what, ids) in MATRIX.items():
            print(f"{row}  {what}")
            for nodeid in ids:
                print(f"      {nodeid}")
        return 0

    if args.other_python:
        os.environ["DMI_OTHER_PYTHON"] = args.other_python

    excluded = set()
    if args.single_interpreter:
        if args.other_python:
            print("--single-interpreter and --other-python contradict each "
                  "other", file=sys.stderr)
            return 2
        excluded = set(SINGLE_INTERPRETER_EXCLUSIONS)
        print("EXCLUDED BY NAME (--single-interpreter):")
        for nodeid, why in sorted(SINGLE_INTERPRETER_EXCLUSIONS.items()):
            print(f"  {nodeid}\n      {why}")
        print("  The cross-interpreter comparison is covered by the two "
              "verify jobs together and by the local matrix, which runs it.\n")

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

    expected = read_expected()
    results = []
    for row in rows:
        result = evaluate(row, MATRIX[row][1], outcomes, excluded=excluded)
        absent = missing_pinned(row, outcomes, expected, excluded)
        if absent:
            result["ok"] = False
            result["counts"]["absent"] += len(absent)
            result["problems"] = list(result.get("problems", ())) + [
                f"{nodeid} is pinned in {EXPECTED_CASES.name} for {row} but "
                "did not run. A case removed from a class that still has "
                "other tests is invisible to class-based selection."
                for nodeid in absent]
        result["pinned"] = len(expected.get(row, ()))
        result["pinned_absent"] = absent
        # Per case, so the evidence can name command, expectation and outcome
        # rather than only a row total.
        result["cases"] = sorted(
            ({"node_id": nodeid, "outcome": outcome,
              "command": f"python -m pytest '{nodeid}'"}
             for nodeid, outcome in outcomes.items()
             if any(nodeid == w or nodeid.startswith(w + "::")
                    for w in MATRIX[row][1]) and nodeid not in excluded),
            key=lambda case: case["node_id"])
        results.append(result)
    width = max(len(r) for r in rows)
    print(f"{'row':{width}}  {'pass':>5} {'fail':>5} {'skip':>5} "
          f"{'absent':>7} {'excl':>5}  status")
    for result in results:
        counts = result["counts"]
        print(f"{result['row']:{width}}  {counts['passed']:5} "
              f"{counts['failed']:5} {counts['skipped']:5} "
              f"{counts['absent']:7} {counts['excluded']:5}  "
              f"{'ok' if result['ok'] else 'FAILED'}")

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
        # The second interpreter this run compared against, if any. The
        # review asked for the second-interpreter configuration to be
        # recorded with the cases; without it a reader cannot tell a
        # cross-version run from a single-interpreter one.
        "other_python": args.other_python or None,
        "other_python_version": _interpreter_version(args.other_python),
        "single_interpreter": bool(getattr(args, "single_interpreter", False)),
        "rows": results,
        "excluded_by_name": sorted(excluded),
        "total_cases_collected": raw["collected"],
        "distinct_cases": len({case["node_id"] for r in results
                               for case in r["cases"]}),
        "case_assignments": sum(len(r["cases"]) for r in results),
        "expected_cases_file": EXPECTED_CASES.name,
        "pinned_cases": sum(r.get("pinned", 0) for r in results),
        "pytest_returncode": raw["returncode"],
        "seconds": raw["seconds"],
        "ok": not problems and raw["returncode"] == 0,
    }
    if args.json:
        Path(args.json).write_text(json.dumps(record, indent=2) + "\n",
                                   encoding="utf-8")
        print(f"\nmatrix -> {args.json}")

    if args.write_expected:
        write_expected({r["row"]: [c["node_id"] for c in r["cases"]]
                        for r in results})
        print(f"\npinned {sum(len(r['cases']) for r in results)} cases -> "
              f"{EXPECTED_CASES}")

    total = sum(r["counts"]["passed"] for r in results)
    distinct = len({case["node_id"] for r in results for case in r["cases"]})
    print(f"\n{total} case assignments passed across {len(rows)} rows "
          f"({distinct} distinct tests; rows overlap) in {raw['seconds']}s")
    if raw["returncode"] != 0 and not problems:
        print("pytest exited non-zero with no row problem; see its output:",
              file=sys.stderr)
        print(raw["stdout_tail"][-1500:], file=sys.stderr)
    return 0 if record["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
