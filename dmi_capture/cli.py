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
import os
import sys
import tempfile
from pathlib import Path

from dmi_capture import assemble as assemble_module
from dmi_capture.acquire import BLS_ENDPOINT, capture, urllib_transport
from dmi_capture.archive import Archive, ReceiptLog, storage_assessment, verify
from dmi_capture.destination import describe_permissions
from dmi_capture.errors import CaptureError
from dmi_capture.select import LABOR_SERIES, base_period, select, weighted_categories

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
    return Archive(args.archive, create=create or args.create_archive)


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
    )
    print(f"sealed {receipt['receipt_id']}  CPI  {receipt['byte_count']} bytes "
          f" sha256 {receipt['sha256'][:16]}…")
    print(f"both endpoints requested: {base} and {args.period}")
    return EXIT_OK


def _find_receipt(archive: Archive, period: str, dataset: str) -> dict | None:
    best = None
    for receipt_id in archive.receipts():
        receipt = archive.receipt(receipt_id)
        if (receipt.get("dataset") == dataset
                and receipt.get("reference_period") == period
                and receipt.get("outcome") == "complete"):
            if best is None or receipt["sealed_at_utc"] > best["sealed_at_utc"]:
                best = receipt
    return best


def cmd_assemble(args) -> int:
    archive = _archive(args)
    log = _log(args, archive)
    labor = {role: _find_receipt(archive, args.period, role)
             for role in ("u3", "u6")}
    cpi = _find_receipt(archive, args.period, "cpi")
    selection = None
    if cpi is not None:
        selection = select(
            reference_period=args.period,
            cpi_payload=archive.read_raw(cpi["raw_relative_path"]),
            u3_payload=archive.read_raw(labor["u3"]["raw_relative_path"]),
            u6_payload=archive.read_raw(labor["u6"]["raw_relative_path"]),
        )
    manifest = assemble_module.assemble(
        reference_period=args.period,
        labor_receipts=labor,
        cpi_receipt=cpi,
        selection=selection,
        supersedes=args.supersedes,
    )
    stored = archive.put_assembly(manifest, log)
    print(f"sealed {stored['id']}  complete={manifest['complete']}  "
          f"sha256 {stored['sha256'][:16]}…")
    if selection is not None:
        print(f"{selection['cell_count']} cells bound "
              f"({selection['base_period']} and {args.period})")
        if args.reconciliation:
            from dmi_capture.select import reconciliation
            report = reconciliation(selection)
            Path(args.reconciliation).write_text(
                json.dumps(report, indent=2) + "\n", encoding="utf-8")
            print(f"reconciliation for all {report['cell_count']} cells -> "
                  f"{args.reconciliation}")
    else:
        print("partial: prices are not captured yet; this manifest is "
              "ineligible for replay")
    return EXIT_OK


def cmd_verify(args) -> int:
    archive = _archive(args)
    log = _log(args, archive)
    report = verify(archive, log)
    report["storage"] = storage_assessment(archive, log)
    report["permissions"] = describe_permissions(archive.root)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"archive   {archive.root}")
        print(f"log       {log.path}")
        print(f"checked   {report['checked']}")
        for problem in report["problems"]:
            print(f"PROBLEM   {problem}")
        print(f"result    {'ok' if report['ok'] else 'FAILED'}")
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
    today = args.today or __import__("datetime").date.today().isoformat()
    rows = []
    for period in sorted(args.period or RELEASE_CALENDAR):
        schedule = RELEASE_CALENDAR.get(period)
        if schedule is None:
            rows.append({"period": period, "status": "no calendar entry",
                         "labor_due": None, "prices_due": None})
            continue
        have = {role: _find_receipt(archive, period, role) is not None
                for role in ("u3", "u6", "cpi")}
        rows.append({
            "period": period,
            "labor_due": schedule["labor"],
            "prices_due": schedule["prices"],
            "u3_captured": have["u3"],
            "u6_captured": have["u6"],
            "cpi_captured": have["cpi"],
            "labor_overdue": today >= schedule["labor"] and not (
                have["u3"] and have["u6"]),
            "prices_overdue": today >= schedule["prices"] and not have["cpi"],
            "complete": all(have.values()),
        })
    outstanding = [r for r in rows
                   if r.get("labor_overdue") or r.get("prices_overdue")]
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
        print("\nThis check runs against the private archive. GitHub Actions "
              "cannot see it, so a held month's acquisition status is unknown "
              "from a workflow run alone.")
    return EXIT_OK if not outstanding else EXIT_REFUSED


def cmd_replay(args) -> int:
    from dmi_capture.replay import CROSS_INTERPRETER_TOLERANCE, EXACT, replay

    archive = _archive(args)
    log = _log(args, archive)
    expected = None
    if args.expected:
        expected = json.loads(Path(args.expected).read_text(encoding="utf-8"))
    tolerance = (CROSS_INTERPRETER_TOLERANCE if args.cross_interpreter else EXACT)
    with tempfile.TemporaryDirectory(prefix="dmi-replay-") as tmp:
        report = replay(archive=archive, log=log, assembly_id=args.assembly,
                        workdir=Path(tmp), expected=expected,
                        tolerance=tolerance)
    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        destination = Path(args.output)
        destination.write_text(rendered, encoding="utf-8")
        import hashlib
        digest = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        # The report's own digest is recorded separately from the archive, so
        # a later reader can tell whether the report itself was edited.
        print(f"replay report -> {destination}")
        print(f"report sha256   {digest}")
        if args.receipt_log:
            log.append("replay_report", report["assembly_id"], digest,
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
    joined.add_argument("--reconciliation",
                        help="write an independent 18-cell report here")
    joined.set_defaults(func=cmd_assemble)

    checked = sub.add_parser("verify", parents=[shared], help="check against the trusted log")
    checked.set_defaults(func=cmd_verify)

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
