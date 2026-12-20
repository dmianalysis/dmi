"""``dmi-capture`` — the operator's command line for private source capture.

    python -m dmi_capture <command> --archive <private root> ...

Every command names its periods and its destination explicitly. There is no
default archive root, because a default would eventually be the working
directory, and the working directory is sometimes the repository.

Commands
--------
``capture-labor``   U-3 and U-6 for one month, on labor release day.
``capture-prices``  The eight weighted CPI categories, both endpoints.
``assemble``        Join sealed captures into an assembly manifest.
``verify``          Check the archive against its independently held log.
``due``             What is outstanding, privately, from the BLS calendar.
``replay``          Recompute both specifications offline from the archive.
``demo``            End-to-end on synthetic fixtures, in a throwaway archive.

Separation
----------
``capture-labor`` and ``capture-prices`` are separate commands on purpose. The
labor release precedes the price release by five days, and the first available
labor vintage has to be preserved on its own day rather than waiting for a
single monthly job to fetch both. The monthly workflow fetched both at once;
that is what loses the first vintage.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
from pathlib import Path
from typing import Optional

from dmi_capture import assemble as assemble_module
from dmi_capture.acquire import BLS_ENDPOINT, capture, urllib_transport
from dmi_capture.archive import Archive, ReceiptLog, storage_assessment, verify
from dmi_capture.destination import (describe_permissions,
                                     validate_output_file,
                                     write_private_output)
from dmi_capture.errors import CaptureError, IntegrityError, SelectionError
from dmi_capture.acquire import SOURCE_MODE_FIXTURE, SOURCE_MODE_LIVE
from dmi_capture.select import (LABOR_SERIES, ROLE_ABSENT, base_period,
                                trusted_index,
                                role_dispositions, select, weighted_categories)

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_FAILED = 3

#: Confirmed against the BLS 2027 release calendars on 2026-12-19. Labor comes
#: first every month; prices five or six days later. Both at 08:30 ET.
#: `due` reads these; it never schedules or triggers anything.
RELEASE_CALENDAR = {
    "2026-12": {"labor": "2027-01-08", "prices": "2027-01-13"},
    "2027-01": {"labor": "2027-02-05", "prices": "2027-02-11"},
    "2027-02": {"labor": "2027-03-05", "prices": "2027-03-11"},
}


def _archive(args, *, create: bool = False) -> Archive:
    return Archive(args.archive, create=create or args.create_archive,
                   simulated=getattr(args, "simulated", False))


def _log(args, archive: Archive) -> ReceiptLog:
    if not args.receipt_log:
        raise CaptureError(
            "no receipt log was given. The archive is verified against a "
            "record held somewhere else; a digest stored beside its own "
            "payload proves nothing. Pass --receipt-log, outside --archive.",
            "CAPTURE_LOG_MISSING")
    return ReceiptLog(args.receipt_log, archive_root=archive.root)


def _api_key(args) -> str:
    if args.api_key_file:
        key = Path(args.api_key_file).expanduser().read_text(
            encoding="utf-8").strip()
        if not key:
            raise CaptureError(f"{args.api_key_file} is empty",
                               "CAPTURE_API_KEY_EMPTY")
        return key
    key = os.environ.get("BLS_API_KEY", "")
    if not key:
        raise CaptureError(
            "no BLS API key. Set BLS_API_KEY or pass --api-key-file. The key "
            "is never written to the archive, never recorded in a receipt and "
            "never printed.",
            "CAPTURE_API_KEY_MISSING")
    return key


def _transport(args):
    if args.fixture_dir:
        return _fixture_transport(Path(args.fixture_dir))
    return urllib_transport()


def _fixture_transport(directory: Path):
    """Serve synthetic responses from files, for the demo and for tests."""
    from dmi_capture.acquire import Response

    def send(endpoint, payload, api_key):
        series = sorted(payload.get("seriesid") or [])
        name = "cpi" if any(s.startswith("CUUR") for s in series) else (
            "u3" if LABOR_SERIES["u3"] in series else "u6")
        path = directory / f"{name}.json"
        if not path.exists():
            raise CaptureError(f"{path} is missing from the fixture directory",
                               "CAPTURE_FIXTURE_MISSING")
        return Response(200, path.read_bytes(), content_type="application/json")

    return send


# ---------------------------------------------------------------------------

def cmd_capture_labor(args) -> int:
    archive = _archive(args)
    log = _log(args, archive)
    transport = _transport(args)
    key = None if args.fixture_dir else _api_key(args)
    mode = SOURCE_MODE_FIXTURE if args.fixture_dir else SOURCE_MODE_LIVE
    year = int(args.period.split("-")[0])
    sealed = {}
    for metric in ("u3", "u6"):
        receipt = capture(
            dataset=metric,
            reference_period=args.period,
            series_ids=[LABOR_SERIES[metric]],
            start_year=year,
            end_year=year,
            archive=archive,
            log=log,
            transport=transport,
            api_key=key,
            endpoint=args.endpoint,
            attempt=args.attempt,
            source_release_date=args.source_release_date,
            source_vintage=args.source_vintage,
            required_periods=[args.period],
            source_mode=mode,
        )
        sealed[metric] = receipt
        print(f"sealed {receipt['receipt_id']}  {metric.upper()}  "
              f"{receipt['byte_count']} bytes  sha256 {receipt['sha256'][:16]}…")
    print(f"\nLabor for {args.period} is preserved. Capture prices separately "
          f"on the CPI release day; do not wait for one job to fetch both.")
    return EXIT_OK


def cmd_capture_prices(args) -> int:
    archive = _archive(args)
    log = _log(args, archive)
    transport = _transport(args)
    key = None if args.fixture_dir else _api_key(args)
    mode = SOURCE_MODE_FIXTURE if args.fixture_dir else SOURCE_MODE_LIVE
    categories = weighted_categories()
    base = base_period(args.period)
    receipt = capture(
        dataset="cpi",
        reference_period=args.period,
        series_ids=sorted(categories.values()),
        start_year=int(base.split("-")[0]),
        end_year=int(args.period.split("-")[0]),
        archive=archive,
        log=log,
        transport=transport,
        api_key=key,
        endpoint=args.endpoint,
        attempt=args.attempt,
        source_release_date=args.source_release_date,
        source_vintage=args.source_vintage,
        # Both endpoints, confirmed in the bytes before this is called
        # complete. A year-over-year figure needs t and t-12; a response
        # holding only one of them is not a usable price capture.
        required_periods=[base, args.period],
        source_mode=mode,
    )
    print(f"sealed {receipt['receipt_id']}  CPI  {receipt['byte_count']} bytes "
          f" sha256 {receipt['sha256'][:16]}…")
    print(f"both endpoints requested: {base} and {args.period}")
    return EXIT_OK


def _find_receipt(archive: Archive, period: str, dataset: str,
                  log=None) -> list:
    """Complete receipts for this cell that the ledger vouches for.

    This scanned the receipt files alone. The third independent review then
    edited a receipt's vintage after sealing, relabelled three receipts'
    source mode, removed a receipt's ledger line and removed a raw object's
    ledger line; in all four cases ``verify`` or ``replay`` refused and this
    scan sealed an assembly anyway, because it asked the filesystem a
    question only the ledger can answer.

    It now applies the same check ``due`` applies, from the same function, so
    assembly and the checklist cannot disagree about which evidence exists.
    """
    from dmi_capture.select import _receipt_is_usable, ledger_index

    trusted = {}
    if log is not None:
        # A ledger that cannot be read, or that disagrees with itself, stops
        # assembly. Swallowing the failure and carrying on with an empty
        # index asked the filesystem a question only the ledger can answer --
        # which is the defect this scan was written to close -- and it let a
        # malformed record seal an assembly while verify and due refused.
        try:
            trusted, contradictions = ledger_index(log)
        except IntegrityError as exc:
            raise SelectionError(
                f"the custody ledger cannot be read, so no receipt can be "
                f"vouched for and nothing may be sealed: {exc}",
                "CAPTURE_LOG_CORRUPT") from None
        except Exception as exc:
            raise SelectionError(
                f"the custody ledger cannot be read "
                f"({type(exc).__name__}), so no receipt can be vouched for "
                "and nothing may be sealed.",
                "CAPTURE_LOG_CORRUPT") from None
        if contradictions:
            raise SelectionError(
                "the custody ledger contradicts itself, so it cannot "
                "establish which bytes were committed, and nothing may be "
                "sealed against it: " + contradictions[0],
                "CAPTURE_LOG_CONTRADICTORY")
    candidates = []
    for receipt_id in archive.receipts():
        receipt = archive.receipt(receipt_id)
        if not (receipt.get("dataset") == dataset
                and receipt.get("reference_period") == period
                and receipt.get("outcome") == "complete"):
            continue
        receipt["_relative_path"] = f"receipts/{receipt_id}.json"
        if log is not None:
            # require_live is False here: whether a fixture capture may feed
            # an assembly is a separate question from whether the archive
            # vouches for it, and an all-fixture demonstration is a valid
            # thing to assemble. The origin is recorded, not suppressed.
            verdict = _receipt_is_usable(archive, trusted, receipt,
                                         require_live=False)
            if not verdict["usable"]:
                receipt["_rejected"] = verdict
                candidates.append(receipt)
                continue
        candidates.append(receipt)
    return sorted(candidates, key=lambda r: r["sealed_at_utc"])


def _choose_receipt(archive, period: str, dataset: str,
                    chosen_ids: dict, log=None) -> Optional[dict]:
    """The one receipt for this dataset, or a refusal naming the alternatives.

    The previous version took whichever eligible receipt was sealed last. Two
    responses for the same cell that disagree — a revision, a mistake, a
    different vintage — were therefore resolved by clock order, silently. The
    independent review captured two CPI responses whose Apparel index differed
    (132.655 against 150.000) and watched the assembly pick 150.000 and exit 0
    without saying a word about the other one.

    Sealing time is a fact about when bytes arrived here. It is not evidence
    about which figure BLS published, so it cannot settle a disagreement. An
    identical retry is not a disagreement and needs no decision; anything else
    stops and asks.
    """
    candidates = _find_receipt(archive, period, dataset, log)
    if not candidates:
        return None

    # Evidence the ledger does not vouch for is not a candidate, and saying
    # so by name is what tells the operator which object to go and look at.
    untrusted = [r for r in candidates if r.get("_rejected")]
    candidates = [r for r in candidates if not r.get("_rejected")]
    if untrusted and not candidates:
        raise SelectionError(
            f"every complete {dataset} receipt for {period} fails its custody "
            "check, so there is nothing to assemble from:\n"
            + "\n".join(f"    {r['receipt_id']}: {r['_rejected']['detail']}"
                         for r in untrusted)
            + "\n  Run `verify` for the whole picture. An assembly built on "
              "evidence the ledger does not vouch for is not a record of "
              "anything.",
            "CAPTURE_ASSEMBLY_EVIDENCE_UNTRUSTED")

    named = chosen_ids.get(dataset)
    if named:
        for receipt in untrusted:
            if receipt["receipt_id"] == named:
                raise SelectionError(
                    f"--use-{dataset} names receipt {named!r}, which fails "
                    f"its custody check: {receipt['_rejected']['detail']}",
                    "CAPTURE_ASSEMBLY_EVIDENCE_UNTRUSTED")
        for receipt in candidates:
            if receipt["receipt_id"] == named:
                return receipt
        raise SelectionError(
            f"--use-{dataset} names receipt {named!r}, which is not a "
            f"complete {dataset} receipt for {period}. Eligible: "
            f"{[r['receipt_id'] for r in candidates]}",
            "CAPTURE_CHOSEN_RECEIPT_UNKNOWN")

    if len(candidates) == 1:
        return candidates[0]

    # Several. Identical bytes are a retry, not a competing vintage — but
    # identical bytes from DIFFERENT origins are not a retry either. The
    # review captured a fixture and then the mocked API: the same bytes under
    # two source modes. `due` credited the API capture, because it discounts
    # fixtures; this took whichever was sealed first, which was the fixture.
    # Two answers to "which receipt is this month's evidence" is the defect,
    # whatever either answer is.
    #
    # The documented rule is `due`'s rule: a live capture outranks a fixture,
    # so the checklist and the assembly name the same receipt. --use-<role>
    # still overrides it, and the chosen mode is recorded in the manifest.
    distinct = {r["sha256"] for r in candidates}
    if len(distinct) == 1:
        modes = {r.get("source_mode") for r in candidates}
        if len(modes) == 1:
            return candidates[0]
        live = [r for r in candidates if r.get("source_mode") == "live_api"]
        if len(live) == 1:
            return live[0]
        if not live:
            return candidates[0]
        raise SelectionError(
            f"{len(live)} live {dataset} receipts for {period} carry the same "
            f"bytes, and so do {len(candidates) - len(live)} others of "
            f"another origin. Name the one to use with --use-{dataset}.",
            "CAPTURE_ORIGIN_AMBIGUOUS")

    raise SelectionError(
        f"{len(candidates)} complete {dataset} receipts for {period} carry "
        f"{len(distinct)} different payloads, so there is more than one "
        f"candidate for the same cells and nothing here can say which is "
        f"right. Sealing order is when bytes arrived, not what was published.\n"
        + "\n".join(
            f"    {r['receipt_id']}  sealed {r['sealed_at_utc']}  "
            f"sha256 {r['sha256'][:16]}…  "
            f"release_date={r.get('source_release_date') or 'unknown'}  "
            f"vintage={r.get('source_vintage') or 'unknown'}"
            for r in candidates)
        + f"\n  Name the one to use with --use-{dataset} <receipt_id>. If it "
          "supersedes an earlier assembly, name that too with --supersedes, "
          "so the earlier choice is preserved and the succession is recorded. "
          "Nothing is deleted either way.",
        "CAPTURE_COMPETING_VINTAGES",
        detail={"dataset": dataset, "period": period,
                "candidates": [
                    {"receipt_id": r["receipt_id"],
                     "sealed_at_utc": r["sealed_at_utc"],
                     "sha256": r["sha256"],
                     "source_release_date": r.get("source_release_date"),
                     "source_vintage": r.get("source_vintage")}
                    for r in candidates]})


def cmd_assemble(args) -> int:
    archive = _archive(args)
    log = _log(args, archive)
    chosen = {"u3": args.use_u3, "u6": args.use_u6, "cpi": args.use_cpi}
    predecessor = _check_supersedes(archive, args.period, args.supersedes, log)
    labor = {role: _choose_receipt(archive, args.period, role, chosen, log)
             for role in ("u3", "u6")}
    cpi = _choose_receipt(archive, args.period, "cpi", chosen, log)

    # Labor comes first by design: it is released first and its first vintage
    # is the one worth preserving. Prices without it is the wrong order, and
    # until the review tried it the CLI indexed a None and died with a
    # TypeError, which tells an operator nothing about what to do next.
    missing_labor = sorted(role for role, receipt in labor.items()
                           if receipt is None)
    if cpi is not None and missing_labor:
        raise SelectionError(
            f"prices are sealed for {args.period} but {missing_labor} "
            f"{'is' if len(missing_labor) == 1 else 'are'} not. Labor is "
            "released first and captured first: its first vintage is the one "
            "that cannot be recovered later. Capture it with "
            f"`capture-labor --period {args.period}`, then assemble. The "
            "sealed price capture is untouched and will be used as it is.",
            "CAPTURE_LABOR_MISSING",
            detail={"period": args.period, "missing": missing_labor})

    selection = None
    if cpi is not None:
        selection = select(
            reference_period=args.period,
            cpi_payload=archive.read_raw(cpi["raw_relative_path"]),
            u3_payload=archive.read_raw(labor["u3"]["raw_relative_path"]),
            u6_payload=archive.read_raw(labor["u6"]["raw_relative_path"]),
        )
    # Checked BEFORE anything is sealed. A destination fault discovered after
    # the assembly is written leaves a sealed, selectable manifest with no
    # report beside it and an exit code that says the command failed — the
    # review's "a failed output request must not leave a misleading
    # successful assembly".
    if args.reconciliation:
        validate_output_file(args.reconciliation,
                             what="reconciliation report",
                             archive_root=archive.root)

    report = None
    if selection is not None:
        from dmi_capture.select import reconciliation
        report = reconciliation(selection, reference=_reference(args))

    manifest = assemble_module.assemble(
        reference_period=args.period,
        labor_receipts=labor,
        cpi_receipt=cpi,
        selection=selection,
        reconciliation=report,
        supersedes=args.supersedes,
        predecessor=predecessor,
    )
    stored = archive.put_assembly(manifest, log)
    print(f"sealed {stored['id']}  complete={manifest['complete']}  "
          f"sha256 {stored['sha256'][:16]}…")
    if selection is not None:
        print(f"{selection['cell_count']} cells bound "
              f"({selection['base_period']} and {args.period})")
        print(f"reconciliation: {manifest['reconciliation']['status']}")
        if args.reconciliation:
            written = write_private_output(
                Path(args.reconciliation),
                json.dumps(report, indent=2) + "\n",
                what="reconciliation report", archive_root=archive.root)
            print(f"reconciliation for all {report['cell_count']} cells -> "
                  f"{written}")
            print(f"  independent comparisons: {report['compared']}"
                  + ("" if report["compared"] else
                     "  (no reference supplied: --reference names an "
                     "attributed published source to compare against)"))
            if report.get("disagreements"):
                print(f"  DISAGREEMENTS: {len(report['disagreements'])}")
    else:
        print("partial: prices are not captured yet; this manifest is "
              "ineligible for replay")
    return EXIT_OK


def _check_supersedes(archive, period: str, assembly_id: Optional[str],
                      log=None) -> Optional[dict]:
    """``--supersedes`` must name a real, readable, compatible predecessor.

    It was recorded verbatim with nothing checked, so the independent review
    passed ``asm-2025-04-0000000000000000`` — an assembly that does not exist,
    for a period this one is not about — and the manifest was sealed naming it
    as its predecessor. A succession record that can name anything records
    nothing, and the audit trail it is supposed to carry becomes a sentence
    somebody typed.
    """
    if not assembly_id:
        return None
    from dmi_capture.errors import ArchiveError, IntegrityError
    from dmi_capture.select import SelectionError

    try:
        predecessor = archive.assembly(assembly_id)
    except (ArchiveError, IntegrityError, FileNotFoundError, KeyError):
        raise SelectionError(
            f"--supersedes names {assembly_id!r}, which is not an assembly in "
            "this archive. Succession is a claim about a specific earlier "
            "object; it cannot point at nothing.",
            "CAPTURE_SUPERSEDES_UNKNOWN") from None

    earlier = predecessor.get("reference_period")
    if earlier != period:
        raise SelectionError(
            f"--supersedes names {assembly_id!r}, which is for {earlier!r}, "
            f"not {period!r}. One month's capture does not supersede "
            "another's.",
            "CAPTURE_SUPERSEDES_WRONG_PERIOD")

    # The predecessor and its whole chain must be sound BEFORE a successor is
    # written. The review removed only the predecessor's ledger line:
    # verification failed and a successor was sealed anyway, so the archive
    # gained a record whose own history it could not vouch for. Succeeding a
    # record you cannot verify records nothing.
    if log is not None:
        from dmi_capture.select import ledger_record_fault

        try:
            trusted = trusted_index(log)
        except Exception as exc:
            raise SelectionError(
                f"--supersedes names {assembly_id!r}, and the custody ledger "
                f"cannot be read ({type(exc).__name__}), so the predecessor "
                "cannot be verified.",
                "CAPTURE_SUPERSEDES_UNVERIFIED") from None
        # EVERY ancestor, not just the immediate one. The fourth independent
        # review sealed two linked versions, removed only the FIRST version's
        # ledger record, and a third version was sealed -- while verification
        # failed both before and after the command. Removing the immediate
        # predecessor's record was refused correctly; one generation further
        # back was not looked at. A chain is only as good as its weakest link,
        # and a successor inherits the whole chain, not its last link.
        chain, walker, seen = [], assembly_id, set()
        document = predecessor
        while walker:
            if walker in seen:
                raise SelectionError(
                    f"--supersedes names {assembly_id!r}, whose history forms "
                    f"a cycle at {walker!r}. A record cannot be its own "
                    "ancestor, and a cycle has no first vintage to trace back "
                    f"to. Chain walked: {chain + [walker]}",
                    "CAPTURE_SUPERSEDES_CYCLE")
            seen.add(walker)
            chain.append(walker)
            if document is None:
                try:
                    document = archive.assembly(walker)
                except (ArchiveError, IntegrityError, FileNotFoundError,
                        KeyError):
                    raise SelectionError(
                        f"--supersedes names {assembly_id!r}, whose ancestor "
                        f"{walker!r} is not an assembly in this archive. A "
                        "succession chain with a missing generation records a "
                        f"history that cannot be read. Chain walked: {chain}",
                        "CAPTURE_SUPERSEDES_BROKEN_CHAIN") from None
            generation = ("the predecessor" if walker == assembly_id
                          else f"its ancestor {walker!r}")
            if document.get("reference_period") != period:
                raise SelectionError(
                    f"--supersedes names {assembly_id!r}, and {generation} is "
                    f"for {document.get('reference_period')!r}, not "
                    f"{period!r}. One month's capture does not supersede "
                    "another's, at any generation.",
                    "CAPTURE_SUPERSEDES_WRONG_PERIOD")
            fault = ledger_record_fault(
                archive, trusted.get(("assembly", walker)),
                object_id=walker, kind="assembly",
                relative_path=f"assemblies/{walker}.json", what="assembly")
            if fault is not None:
                raise SelectionError(
                    f"--supersedes names {assembly_id!r}, and {generation} "
                    f"cannot be verified: {fault}. A successor to an "
                    "unverifiable record carries its uncertainty forward "
                    f"without recording it. Chain walked: {chain}",
                    "CAPTURE_SUPERSEDES_UNVERIFIED")
            # And every member that generation rests on.
            for member in document.get("members") or []:
                receipt_id = member.get("receipt_id")
                fault = ledger_record_fault(
                    archive, trusted.get(("receipt", receipt_id)),
                    object_id=receipt_id, kind="receipt",
                    relative_path=f"receipts/{receipt_id}.json",
                    what="receipt")
                if fault is None:
                    fault = ledger_record_fault(
                        archive, trusted.get(("raw", member.get("sha256"))),
                        object_id=member.get("sha256"), kind="raw",
                        relative_path=member.get("raw_relative_path") or "",
                        what="payload")
                if fault is not None:
                    raise SelectionError(
                        f"--supersedes names {assembly_id!r}, and "
                        f"{generation} has a "
                        f"{member.get('role', '?').upper()} member that "
                        f"cannot be verified: {fault}",
                        "CAPTURE_SUPERSEDES_UNVERIFIED")
            walker = document.get("supersedes")
            document = None
    return predecessor


def _expected_results(args) -> Optional[dict]:
    """The results to replay against, if the operator supplied any.

    --expected went straight to read_text() and json.loads(). An absent file
    raised FileNotFoundError out of the process as a traceback and exit 1,
    and malformed JSON raised JSONDecodeError the same way. The third review
    found both: a mistyped path is an ordinary operator error and gets the
    same named diagnostic and exit 2 as every other one, with no result
    printed, because a replay that compared against nothing has compared
    against nothing.
    """
    from dmi_capture.errors import ReplayError

    path = getattr(args, "expected", None)
    if not path:
        return None
    target = Path(path).expanduser()
    try:
        payload = target.read_bytes()
    except FileNotFoundError:
        raise ReplayError(
            f"the expected-results file {target} does not exist. --expected "
            "names a results document from an earlier replay or release to "
            "compare against; check the path.",
            "CAPTURE_EXPECTED_ABSENT") from None
    except IsADirectoryError:
        raise ReplayError(
            f"the expected-results path {target} is a directory, not a "
            "document.", "CAPTURE_EXPECTED_NOT_A_FILE") from None
    except OSError as exc:
        raise ReplayError(
            f"the expected-results file {target} cannot be read "
            f"({type(exc).__name__}).",
            "CAPTURE_EXPECTED_UNREADABLE") from None
    from dmi_capture.strictjson import DuplicateKey
    from dmi_capture.strictjson import load_bytes as strict_load_bytes

    try:
        document = strict_load_bytes(payload)
    except DuplicateKey as exc:
        # Decoding keeps the last of two entries sharing a key, so the
        # validation below would have run on a document missing a value it
        # was given. The sixth review put both 99 and the real score under
        # two "dmi" keys in one Q1 object and got exit 0 with agrees=true:
        # agreement about the number the decoder had already discarded, and
        # the worst answer this code can give because nothing looks wrong.
        raise ReplayError(
            f"the expected-results file {target} gives {exc.key!r} twice in "
            "one object. Two values were supplied for one field and only one "
            "can be meant; comparing against either would be a verdict about "
            "a number nobody asked about.",
            "CAPTURE_EXPECTED_DUPLICATE_FIELD") from None
    except (UnicodeDecodeError, ValueError) as exc:
        raise ReplayError(
            f"the expected-results file {target} is not readable JSON "
            f"({type(exc).__name__}). A comparison needs results to compare "
            "against.", "CAPTURE_EXPECTED_MALFORMED") from None
    if not isinstance(document, dict) or not document:
        raise ReplayError(
            f"the expected-results file {target} holds "
            f"{type(document).__name__}, not an object of specifications.",
            "CAPTURE_EXPECTED_NOT_RESULTS") from None

    # The file parsing is not the validation. The fourth independent review
    # set one specification to null -- the comparator reached into it and the
    # process died with an AttributeError traceback and exit 1 -- and
    # separately set one inflation contribution to NaN, which compared equal
    # to nothing and produced exit 0, agrees=true and a written report. A
    # comparison is only as good as the thing compared against, so the whole
    # structure is checked before any calculation runs or anything is
    # written.
    from dmi_capture.replay import SPECS

    # Both specifications, named exactly. The fifth review removed
    # `slack_plus` and the comparison reported a disagreement with a written
    # report and a new ledger line -- a half-document answered as though it
    # were a finding about the results, when it is a fault in the question.
    missing = [name for name in SPECS if name not in document]
    unknown = sorted(set(document) - set(SPECS))
    if missing or unknown:
        raise ReplayError(
            f"the expected-results file {target} must give exactly the "
            f"specifications {', '.join(SPECS)}"
            + (f"; missing {', '.join(missing)}" if missing else "")
            + (f"; unexpected {', '.join(unknown)}" if unknown else "")
            + ". A comparison against half a document is not a comparison.",
            "CAPTURE_EXPECTED_SPECIFICATIONS",
            detail={"missing": missing, "unexpected": unknown}) from None

    for name, spec in sorted(document.items()):
        if not isinstance(spec, dict) or not spec:
            raise ReplayError(
                f"the expected-results file {target} gives specification "
                f"{name!r} as {type(spec).__name__}, not an object of "
                "results. A comparison cannot read values out of it.",
                "CAPTURE_EXPECTED_SPEC_NOT_AN_OBJECT",
                detail={"specification": name,
                        "found": type(spec).__name__}) from None
        fault = _nonfinite_field(spec, path=name)
        if fault is not None:
            where, value = fault
            raise ReplayError(
                f"the expected-results file {target} holds a value that is "
                f"not a finite number at {where}: {value!r}. NaN compares "
                "equal to nothing, including itself, and an infinity has no "
                "difference from anything -- either one makes 'agrees' and "
                "'differs' both untrue, so the comparison is refused rather "
                "than reported.",
                "CAPTURE_EXPECTED_NOT_FINITE",
                detail={"field": where, "value": repr(value)}) from None
        fault = _structure_fault(spec, path=name)
        if fault is not None:
            raise ReplayError(
                f"the expected-results file {target} does not hold results "
                f"for {name!r}: {fault}. A document that is not shaped like a "
                "result set cannot be compared against one; the fifth review "
                "replaced a specification with a single unrelated field and "
                "the comparison answered with a disagreement rather than "
                "refusing the question.",
                "CAPTURE_EXPECTED_STRUCTURE",
                detail={"specification": name, "fault": fault}) from None
        fault = _ambiguous_path(spec, path=name)
        if fault is not None:
            raise ReplayError(
                f"the expected-results file {target} holds a field name that "
                f"reads as a path to somewhere else: {fault}. Two locations "
                "that print alike cannot both be answered for, so the "
                "document is refused rather than resolved in one of their "
                "favours.",
                "CAPTURE_EXPECTED_AMBIGUOUS_FIELD",
                detail={"specification": name, "field": fault}) from None
    return document


#: What a specification must hold for a comparison to mean anything: the two
#: lists the verdicts are computed from, and the leaf in each that carries the
#: number. Anything else in the document is compared as it stands.
#: field -> the leaves each row must carry. Every leaf named here is read by
#: the comparison, the ranking or the displayed view, so a row missing one
#: cannot be compared even though it looks like a row.
REQUIRED_RESULT_LISTS = {
    "dmi_by_group": ("group_id", "dmi", "inflation", "slack"),
    "inflation_contributions": ("category_id", "contribution", "group_id"),
}

#: Leaves that must hold a real number, as against an identifier.
_NUMERIC_LEAVES = frozenset({"dmi", "inflation", "slack", "contribution"})

#: Specification keys the verdicts are drawn from. `summary_metrics` carries
#: the spread and tilt a release quotes; the sixth review removed it and the
#: comparison still reported a disagreement, as though a document missing the
#: metrics were a finding about the metrics.
REQUIRED_SPEC_KEYS = ("dmi_by_group", "inflation_contributions",
                      "summary_metrics")


def _structure_fault(spec: dict, *, path: str):
    """Why this specification is not a result set, or ``None``.

    Types, identities and cardinalities, all before any calculation runs. The
    sixth review supplied five separately malformed documents -- a dropped
    quintile, absent summary metrics, a null inflation, a null group id, and a
    contribution missing its category -- and every one of them came back as
    exit 3 with a written report and a new ledger line. Each is a fault in the
    question, not a finding about the results, and the difference matters: a
    disagreement report is evidence about the archive, and these documents
    support no evidence about anything.
    """
    for field in REQUIRED_SPEC_KEYS:
        if field not in spec:
            return f"{path}.{field} is absent"
    metrics = spec.get("summary_metrics")
    if not isinstance(metrics, dict) or not metrics:
        return (f"{path}.summary_metrics is "
                f"{type(metrics).__name__}, not a non-empty object")
    for field, leaves in sorted(REQUIRED_RESULT_LISTS.items()):
        rows = spec.get(field)
        if rows is None:
            return f"{path}.{field} is absent"
        if not isinstance(rows, list) or not rows:
            return (f"{path}.{field} is {type(rows).__name__}, not a "
                    "non-empty list")
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                return (f"{path}.{field}[{index}] is "
                        f"{type(row).__name__}, not an object")
            for leaf in leaves:
                if leaf not in row:
                    return f"{path}.{field}[{index}].{leaf} is absent"
                value = row[leaf]
                if leaf in _NUMERIC_LEAVES and (
                        isinstance(value, bool)
                        or not isinstance(value, (int, float))):
                    return (f"{path}.{field}[{index}].{leaf} is "
                            f"{type(value).__name__}, not a number")
                if leaf not in _NUMERIC_LEAVES and (
                        not isinstance(value, str) or not value):
                    return (f"{path}.{field}[{index}].{leaf} is "
                            f"{type(value).__name__}, not an identifier")
    # Cardinality. Each of these lists is indexed by income group, and a list
    # that is merely self-consistent compares equal to itself however many
    # rows it has.
    from dmi_capture.replay import RESULT_GROUPS

    reported = [row["group_id"] for row in spec["dmi_by_group"]]
    if tuple(reported) != RESULT_GROUPS:
        return (f"{path}.dmi_by_group reports groups "
                f"{', '.join(reported) or 'none'} where the results carry "
                f"{', '.join(RESULT_GROUPS)}")
    covered = {row["group_id"] for row in spec["inflation_contributions"]}
    absent = [group for group in RESULT_GROUPS if group not in covered]
    unknown = sorted(covered - set(RESULT_GROUPS))
    if absent or unknown:
        return (f"{path}.inflation_contributions covers groups "
                + (f"without {', '.join(absent)}" if absent else "")
                + ("; " if absent and unknown else "")
                + (f"and unknown {', '.join(unknown)}" if unknown else ""))
    return None


def _ambiguous_path(value, *, path: str):
    """A field name that renders as a path into another location, or ``None``.

    The comparison keys on structural tuples, so such a name no longer
    collides there. It is still refused here: a document carrying both a
    nested leaf and a flat field that prints identically cannot be reported
    on without one of the two printed paths meaning two things.
    """
    if isinstance(value, dict):
        for key in sorted(value, key=str):
            if isinstance(key, str) and ("[" in key or "." in key):
                return f"{path}.{key}"
            found = _ambiguous_path(value[key], path=f"{path}.{key}")
            if found is not None:
                return found
        return None
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            found = _ambiguous_path(item, path=f"{path}[{index}]")
            if found is not None:
                return found
    return None


def _nonfinite_field(value, *, path: str):
    """``(path, value)`` of the first non-finite number, or ``None``.

    Every nested field, because the review's NaN was four levels down, in one
    element of one specification's ``inflation_contributions`` list. A booby
    trap at depth is still a booby trap.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        return None if math.isfinite(value) else (path, value)
    if isinstance(value, int):
        # 10**400 is an exact integer and perfectly finite as an integer; it
        # simply has no float. The comparison arithmetic is float arithmetic,
        # so this is where that is caught -- the fifth review's 10**400 got
        # past here and died inside `float(a)` with an OverflowError
        # traceback at exit 1.
        try:
            converted = float(value)
        except (OverflowError, ValueError):
            return (path, value)
        return None if math.isfinite(converted) else (path, value)
    if isinstance(value, dict):
        for key in sorted(value, key=str):
            found = _nonfinite_field(value[key], path=f"{path}.{key}")
            if found is not None:
                return found
        return None
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            found = _nonfinite_field(item, path=f"{path}[{index}]")
            if found is not None:
                return found
        return None
    return None


def _reference(args) -> Optional[dict]:
    """The attributed reference document, if the operator supplied one."""
    path = getattr(args, "reference", None)
    if not path:
        return None
    from dmi_capture.select import SelectionError, load_reference

    target = Path(path).expanduser()
    # read_bytes() on an absent or unreadable path raised OSError straight
    # through argparse and out of the process as a traceback. A mistyped
    # --reference is an ordinary operator error and deserves the same
    # treatment as every other one: a named diagnostic and exit 2.
    try:
        payload = target.read_bytes()
    except FileNotFoundError:
        raise SelectionError(
            f"the reference document {target} does not exist. "
            "--reference names a file you transcribed from the published "
            "release; check the path.",
            "CAPTURE_REFERENCE_ABSENT") from None
    except IsADirectoryError:
        raise SelectionError(
            f"the reference path {target} is a directory, not a document.",
            "CAPTURE_REFERENCE_NOT_A_FILE") from None
    except OSError as exc:
        raise SelectionError(
            f"the reference document {target} cannot be read "
            f"({type(exc).__name__}).",
            "CAPTURE_REFERENCE_UNREADABLE") from None
    return load_reference(payload)


def cmd_verify(args) -> int:
    archive = _archive(args)
    log = _log(args, archive)
    report = verify(archive, log)
    report["storage"] = storage_assessment(archive, log)
    report["permissions"] = describe_permissions(archive.root)
    if args.check_workbook:
        # Named in the limitation text that every assembly carries, so it has
        # to exist and has to answer the question that text poses.
        from dmi_capture.assemble import weights_binding
        binding = weights_binding()
        report["workbook"] = {
            field: binding[field] for field in (
                "source_workbook", "source_workbook_sha256",
                "source_workbook_present", "source_workbook_computed_sha256",
                "source_workbook_verified", "source_workbook_status",
                "source_workbook_limitation")
        }
        if not binding["source_workbook_verified"]:
            report["ok"] = False
            report["problems"] = list(report["problems"]) + [
                f"CE workbook provenance is not verified: "
                f"{binding['source_workbook_status']}. "
                f"{binding['source_workbook_limitation']}"]
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"archive   {archive.root}")
        print(f"log       {log.path}")
        print(f"checked   {report['checked']}")
        for problem in report["problems"]:
            print(f"PROBLEM   {problem}")
        print(f"result    {'ok' if report['ok'] else 'FAILED'}")
        if "workbook" in report:
            print("\nCE workbook provenance")
            for key, value in report["workbook"].items():
                print(f"  {key}: {value}")
        print("\nstorage assessment")
        for key, value in report["storage"].items():
            if isinstance(value, list):
                for item in value:
                    print(f"  - {item}")
            else:
                print(f"  {key}: {value}")
    return EXIT_OK if report["ok"] else EXIT_FAILED


def cmd_due(args) -> int:
    """What is outstanding. Private by construction: Actions cannot see this."""
    archive = _archive(args)
    log = _log(args, archive)
    today = args.today or __import__("datetime").date.today().isoformat()
    rows = []
    for period in sorted(args.period or RELEASE_CALENDAR):
        schedule = RELEASE_CALENDAR.get(period)
        if schedule is None:
            rows.append({"period": period, "status": "no calendar entry",
                         "labor_due": None, "prices_due": None})
            continue
        # "Captured" has to mean usable, and the shared check is what makes
        # due, assemble and the capture summary agree about it. Counting
        # receipt files let the review delete the custody ledger, and
        # separately a raw payload, and still be told the period was
        # complete — while `verify` exited 3 on the same archive.
        dispositions = role_dispositions(archive, log, period)
        have = {role: dispositions[role]["usable"] for role in dispositions}
        blocked = {role: d for role, d in dispositions.items()
                   if not d["usable"] and d["disposition"] != ROLE_ABSENT}
        rows.append({
            "period": period,
            "labor_due": schedule["labor"],
            "prices_due": schedule["prices"],
            "u3_captured": have["u3"],
            "u6_captured": have["u6"],
            "cpi_captured": have["cpi"],
            # Labor is due on its own day, independently of prices, because
            # its first vintage is the one that cannot be recovered.
            "labor_overdue": today >= schedule["labor"] and not (
                have["u3"] and have["u6"]),
            "prices_overdue": today >= schedule["prices"] and not have["cpi"],
            "complete": all(have.values()),
            # The receipt id and mode travel with the verdict. The third
            # review asked for them per role through replay: without the id,
            # "complete" names no object an operator can go and look at, and
            # without the mode a demonstration reads like a capture.
            "dispositions": {role: {"usable": d["usable"],
                                    "disposition": d["disposition"],
                                    "detail": d["detail"],
                                    "receipt_id": d.get("receipt_id"),
                                    "source_mode": d.get("source_mode")}
                             for role, d in dispositions.items()},
            # Evidence that exists and cannot be used is the actionable case:
            # something was captured and something is now wrong with it.
            "unusable": {role: d["disposition"] for role, d in blocked.items()},
            "source_modes": {
                role: d.get("source_mode") for role, d in dispositions.items()
                if d.get("source_mode")},
        })
    outstanding = [r for r in rows
                   if r.get("labor_overdue") or r.get("prices_overdue")
                   or r.get("unusable")]
    if args.json:
        print(json.dumps({"as_of": today, "rows": rows,
                          "outstanding": len(outstanding)}, indent=2))
    else:
        print(f"as of {today}   archive {archive.root}\n")
        print(f"{'period':9} {'labor due':11} {'prices due':11} u3 u6 cpi  state")
        for row in rows:
            flags = "".join(
                " y " if row.get(k) else " . "
                for k in ("u3_captured", "u6_captured", "cpi_captured"))
            state = ("OVERDUE" if row in outstanding
                     else "complete" if row.get("complete") else "not yet due")
            print(f"{row['period']:9} {str(row.get('labor_due')):11} "
                  f"{str(row.get('prices_due')):11}{flags} {state}")
            for role, disposition in sorted(row.get("unusable", {}).items()):
                print(f"{'':9} {'':11} {'':11}     {role.upper()}: "
                      f"{disposition} — "
                      f"{row['dispositions'][role]['detail']}")
        print("\nThis check runs against the private archive. GitHub Actions "
              "cannot see it, so a held month's acquisition status is unknown "
              "from a workflow run alone.")
    return EXIT_OK if not outstanding else EXIT_REFUSED


def cmd_replay(args) -> int:
    from dmi_capture.replay import CROSS_INTERPRETER_TOLERANCE, EXACT, replay

    archive = _archive(args)
    log = _log(args, archive)
    expected = _expected_results(args)
    tolerance = (CROSS_INTERPRETER_TOLERANCE if args.cross_interpreter else EXACT)
    if args.output:
        validate_output_file(args.output, what="replay report",
                             archive_root=archive.root)
    with tempfile.TemporaryDirectory(prefix="dmi-replay-") as tmp:
        report = replay(archive=archive, log=log, assembly_id=args.assembly,
                        workdir=Path(tmp), expected=expected,
                        tolerance=tolerance)
    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        destination = write_private_output(
            Path(args.output), rendered, what="replay report",
            archive_root=archive.root)
        import hashlib
        digest = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        # The report's own digest is recorded separately from the archive, so
        # a later reader can tell whether the report itself was edited.
        print(f"replay report -> {destination}")
        print(f"report sha256   {digest}")
        if args.receipt_log:
            # Each saved report gets its own identity, linked to the assembly
            # it describes. Logging every report under the bare assembly id
            # made a second legitimate report -- an ordinary one and a
            # cross-interpreter one, say -- read as two competing claims
            # about one object, and the archive failed its next verification.
            from dmi_capture.select import report_identity
            log.append("replay_report",
                       report_identity(report["assembly_id"], digest),
                       digest,
                       assembly_id=report["assembly_id"],
                       path=str(destination))
    else:
        print(rendered)
    if report["compared"]:
        print(f"comparison: {'AGREES' if report['agrees'] else 'DISAGREES'} "
              f"(tolerance {tolerance})")
        return EXIT_OK if report["agrees"] else EXIT_FAILED
    print("comparison: none supplied; the replay reports its own results only")
    return EXIT_OK


def cmd_demo(args) -> int:
    """The whole path, end to end, on synthetic data, in a throwaway archive."""
    fixtures = Path(args.fixture_dir or
                    Path(__file__).resolve().parent.parent
                    / "tests" / "fixtures" / "capture" / "synthetic")
    root = Path(args.archive)
    if root.exists() and any(root.iterdir()):
        raise CaptureError(
            f"{root} already holds a demo. Every receipt carries the time it "
            "was sealed, so a second run would try to rewrite a sealed object "
            "under the same id — which the archive refuses, correctly. Point "
            "--archive at a fresh directory.",
            "CAPTURE_DEMO_ARCHIVE_NOT_EMPTY")
    archive = Archive(root, create=True)
    log = ReceiptLog(args.receipt_log, archive_root=archive.root)
    transport = _fixture_transport(fixtures)
    period = args.period
    year = int(period.split("-")[0])

    print(f"1. labor for {period}, on its own release day")
    labor = {}
    for metric in ("u3", "u6"):
        labor[metric] = capture(
            dataset=metric, reference_period=period,
            series_ids=[LABOR_SERIES[metric]], start_year=year, end_year=year,
            archive=archive, log=log, transport=transport, api_key=None)
        print(f"   sealed {labor[metric]['receipt_id']}")

    print("2. a partial assembly, so 'labor only' is a recorded state")
    partial = assemble_module.assemble(reference_period=period,
                                       labor_receipts=labor)
    archive.put_assembly(partial, log)
    print(f"   sealed {partial['assembly_id']} (eligible_for_replay="
          f"{partial['eligible_for_replay']})")

    print("3. an identical retry: the same bytes, a separate receipt")
    retried = capture(
        dataset="u3", reference_period=period,
        series_ids=[LABOR_SERIES["u3"]], start_year=year, end_year=year,
        archive=archive, log=log, transport=transport, api_key=None,
        attempt=2)
    print(f"   sealed {retried['receipt_id']}  "
          f"reused_existing_bytes={retried['reused_existing_bytes']}  "
          f"same payload={retried['sha256'] == labor['u3']['sha256']}")
    assert retried["receipt_id"] != labor["u3"]["receipt_id"]

    print("4. prices, five days later")
    categories = weighted_categories()
    cpi = capture(dataset="cpi", reference_period=period,
                  series_ids=sorted(categories.values()),
                  start_year=year - 1, end_year=year,
                  archive=archive, log=log, transport=transport, api_key=None)
    print(f"   sealed {cpi['receipt_id']}")

    print("5. bind and validate the eighteen cells")
    selection = select(
        reference_period=period,
        cpi_payload=archive.read_raw(cpi["raw_relative_path"]),
        u3_payload=archive.read_raw(labor["u3"]["raw_relative_path"]),
        u6_payload=archive.read_raw(labor["u6"]["raw_relative_path"]))
    print(f"   {selection['cell_count']} cells "
          f"({selection['base_period']} and {period})")

    print("6. a complete assembly that refers to the sealed receipts")
    full = assemble_module.assemble(
        reference_period=period, labor_receipts=labor, cpi_receipt=cpi,
        selection=selection, supersedes=partial["assembly_id"])
    archive.put_assembly(full, log)
    print(f"   sealed {full['assembly_id']}")

    print("7. verify against the independently held log")
    report = verify(archive, log)
    print(f"   {'ok' if report['ok'] else 'FAILED'}  {report['checked']}")
    for problem in report["problems"]:
        print(f"   PROBLEM {problem}")

    print("8. replay offline, both specifications")
    from dmi_capture.replay import replay
    with tempfile.TemporaryDirectory(prefix="dmi-demo-replay-") as tmp:
        replayed = replay(archive=archive, log=log,
                          assembly_id=full["assembly_id"], workdir=Path(tmp))
    for spec in replayed["specifications"]:
        metrics = replayed["results"][spec]["summary_metrics"]
        print(f"   {spec:11} median DMI {metrics['dmi_median']:.4f}  "
              f"stress {metrics['dmi_stress']:.4f}  "
              f"spread {metrics['income_pressure_spread']:.4f}")

    print("9. replay a second time and compare at full precision")
    with tempfile.TemporaryDirectory(prefix="dmi-demo-replay2-") as tmp:
        again = replay(archive=archive, log=log,
                       assembly_id=full["assembly_id"], workdir=Path(tmp),
                       expected=replayed["results"])
    print(f"   {'identical' if again['agrees'] else 'DIFFERENT'} "
          f"across {sum(c['compared_leaves'] for c in again['comparisons'].values())} "
          f"compared values")
    return EXIT_OK if report["ok"] and again["agrees"] else EXIT_FAILED


# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dmi-capture",
        description="Private DMI source-data capture, sealing and replay. "
                    "Collects and verifies; publishes nothing.")
    parser.add_argument("--archive", required=True,
                        help="absolute path to the private archive root. "
                             "There is no default: not the working directory, "
                             "not a staging cache, not an Actions artifact.")
    parser.add_argument("--receipt-log",
                        help="append-only trusted record, OUTSIDE --archive")
    parser.add_argument("--simulated", action="store_true",
                        help="create this archive as a DEMONSTRATION. Its "
                             "captures exercise the operational code path "
                             "with the transport replaced; nothing in it "
                             "satisfies the real capture calendar, and "
                             "nothing derived from it is publication-"
                             "eligible. The label is written into the "
                             "archive marker, so it survives being copied.")
    parser.add_argument("--create-archive", action="store_true",
                        help="create the archive root if it is absent")
    parser.add_argument("--fixture-dir",
                        help="serve synthetic responses from this directory "
                             "instead of contacting BLS")
    parser.add_argument("--endpoint", default=BLS_ENDPOINT)
    parser.add_argument("--json", action="store_true",
                        help="emit the result as JSON (accepted before or "
                             "after the subcommand)")
    sub = parser.add_subparsers(dest="command", required=True)

    # --json reads naturally in either position. Without this it is a
    # top-level flag only, and `verify --json` is a usage error — which is
    # exactly the mistake an operator makes first.
    shared = argparse.ArgumentParser(add_help=False)
    # SUPPRESS, not None: a subparser default would be applied AFTER the
    # top-level one and would silently overwrite `--json verify` with False.
    shared.add_argument("--json", action="store_true",
                        default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    def period_args(p, *, many=False):
        if many:
            p.add_argument("--period", action="append",
                           help="YYYY-MM; repeatable")
        else:
            p.add_argument("--period", required=True, help="YYYY-MM")

    labor = sub.add_parser("capture-labor",
                           help="U-3 and U-6 for one month")
    period_args(labor)
    labor.add_argument("--attempt", type=int, default=1)
    labor.add_argument("--source-release-date")
    labor.add_argument("--source-vintage")
    labor.add_argument("--api-key-file")
    labor.set_defaults(func=cmd_capture_labor)

    prices = sub.add_parser("capture-prices",
                            help="the eight weighted CPI categories")
    period_args(prices)
    prices.add_argument("--attempt", type=int, default=1)
    prices.add_argument("--source-release-date")
    prices.add_argument("--source-vintage")
    prices.add_argument("--api-key-file")
    prices.set_defaults(func=cmd_capture_prices)

    joined = sub.add_parser("assemble", help="join sealed captures")
    period_args(joined)
    joined.add_argument("--supersedes")
    joined.add_argument(
        "--allow-mixed-origins", action="store_true",
        help=("Seal an assembly whose members came from different origins. "
              "Diagnostic output only: the replay reports source_mode "
              "'mixed' and is marked ineligible."))
    for role in ("u3", "u6", "cpi"):
        joined.add_argument(f"--use-{role}", metavar="RECEIPT_ID",
                            help=f"use this {role} receipt by id. Required "
                                 "when more than one complete receipt for the "
                                 "period carries different bytes: sealing "
                                 "order cannot decide which was published.")
    joined.add_argument("--reconciliation",
                        help="write an independent 18-cell report here "
                             "(absolute path, outside the repository, "
                             "create-only)")
    joined.add_argument("--reference",
                        help="an attributed reference document to reconcile "
                             "against: JSON declaring source, "
                             "source_url_or_citation, release_date, vintage "
                             "and retrieved_at_utc, with a 'values' mapping "
                             "of cell -> published value. Without it the "
                             "report's status is pending, because no cell has "
                             "been independently confirmed.")
    joined.set_defaults(func=cmd_assemble)

    checked = sub.add_parser("verify", parents=[shared], help="check against the trusted log")
    checked.add_argument("--check-workbook", action="store_true",
                         help="also hash the CE source workbook, if it is "
                              "present, and compare it with the digest the "
                              "approval record states. Without the workbook "
                              "this reports unverified and fails, which is "
                              "the honest answer.")
    checked.set_defaults(func=cmd_verify, check_workbook=False)

    outstanding = sub.add_parser("due", parents=[shared], help="what is outstanding, privately")
    period_args(outstanding, many=True)
    outstanding.add_argument("--today", help="YYYY-MM-DD, for testing")
    outstanding.set_defaults(func=cmd_due)

    again = sub.add_parser("replay", help="recompute offline from the archive")
    again.add_argument("--assembly", required=True)
    again.add_argument("--expected", help="JSON results to compare against")
    again.add_argument("--output", help="write the replay report here")
    again.add_argument("--cross-interpreter", action="store_true",
                       help="compare with the documented cross-interpreter "
                            "tolerance instead of exactly")
    again.set_defaults(func=cmd_replay)

    demo = sub.add_parser("demo", help="end-to-end on synthetic fixtures")
    demo.add_argument("--period", default="2026-12")
    demo.set_defaults(func=cmd_demo)

    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except CaptureError as exc:
        print(f"REFUSED [{exc.diagnostic}] {exc.reason}", file=sys.stderr)
        return EXIT_REFUSED
    except KeyboardInterrupt:  # pragma: no cover
        print("interrupted; no object was left half-written", file=sys.stderr)
        return EXIT_FAILED


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
