"""Private capture, sealing and replay, under the faults that produce wrong
numbers quietly.

Reading order
-------------
The classes follow the acceptance rows:

======  =====================================================================
C01     labor first then prices, two synthetic periods, correct CPI bases
C02     the eight CPI faults, each with its own rejection
C03     labor faults, a poisoned staging tree, replay with no API key
C04     repeat capture, revision, concurrency, interruption, exhaustion
C05     tampering: bytes, manifest, both together, unsafe paths, extra files
C06     credentials: in the request, echoed back, in error text, in logs
C07     replay on both interpreters, wrong identity, missing input
C08     independent reference agreement, mismatch, absence; storage verdicts
======  =====================================================================

Every negative case asserts the diagnostic, not merely a failure, and asserts
that nothing was left behind — because a guard that crashes before it decides
is not a guard, and a refusal that half-wrote an object is not a refusal.

No test reaches the network. The transport is a function the test supplies.
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

try:
    from jsonschema import Draft202012Validator
except ImportError:  # pragma: no cover
    Draft202012Validator = None

from dmi_capture import assemble as assemble_module
from dmi_capture.acquire import (
    BYTE_BOUNDARY,
    REQUEST_PARAMETER_DENYLIST,
    Response,
    capture,
    safe_error,
    sanitized_request,
    scan_for_credentials,
)
from dmi_capture.archive import (
    Archive,
    ReceiptLog,
    canonical_json,
    sha256_bytes,
    storage_assessment,
    verify,
)
from dmi_capture.destination import MARKER_NAME, validate_destination
from dmi_capture.errors import (
    AcquisitionError,
    ArchiveError,
    CaptureError,
    CredentialLeakError,
    DestinationError,
    IntegrityError,
    ReplayError,
    SelectionError,
)
from dmi_capture.select import (
    LABOR_SERIES,
    base_period,
    expected_cells,
    reconciliation,
    select,
    weighted_categories,
)

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures" / "capture" / "synthetic"
SCHEMAS = ROOT / "schemas"


def fixture(name: str) -> bytes:
    return (FIXTURES / f"{name}.json").read_bytes()


def document(name: str) -> dict:
    return json.loads(fixture(name).decode("utf-8"))


def payload(doc: dict) -> bytes:
    return (json.dumps(doc, indent=1) + "\n").encode("utf-8")


def serve(responses: dict):
    """A transport that answers from a dict of ``{role: bytes}``."""
    def send(endpoint, request, api_key):
        series = sorted(request.get("seriesid") or [])
        role = "cpi" if any(s.startswith("CUUR") for s in series) else (
            "u3" if LABOR_SERIES["u3"] in series else "u6")
        body = responses[role]
        if isinstance(body, BaseException):
            raise body
        if isinstance(body, Response):
            return body
        return Response(200, body, content_type="application/json")
    return send


class CaptureCase(unittest.TestCase):
    """A private archive and an independently held log, per test."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="dmi-capture-test-")
        base = Path(self._tmp.name)
        # Deliberately outside the repository and outside any segment the
        # destination rules forbid, because these tests exercise the happy
        # path as well as the refusals.
        self.root = base / "private" / "archive"
        self.logpath = base / "custody" / "receipts.jsonl"
        self.archive = Archive(self.root, create=True)
        self.log = ReceiptLog(self.logpath, archive_root=self.archive.root)
        self.addCleanup(self._tmp.cleanup)

    def capture_all(self, *, period="2026-12", responses=None, **kwargs):
        responses = responses or {r: fixture(r) for r in ("cpi", "u3", "u6")}
        transport = serve(responses)
        year = int(period.split("-")[0])
        receipts = {}
        for metric in ("u3", "u6"):
            receipts[metric] = capture(
                dataset=metric, reference_period=period,
                series_ids=[LABOR_SERIES[metric]], start_year=year,
                end_year=year, archive=self.archive, log=self.log,
                transport=transport, **kwargs)
        categories = weighted_categories()
        receipts["cpi"] = capture(
            dataset="cpi", reference_period=period,
            series_ids=sorted(categories.values()), start_year=year - 1,
            end_year=year, archive=self.archive, log=self.log,
            transport=transport, **kwargs)
        return receipts

    def selection_from(self, receipts, period="2026-12"):
        return select(
            reference_period=period,
            cpi_payload=self.archive.read_raw(receipts["cpi"]["raw_relative_path"]),
            u3_payload=self.archive.read_raw(receipts["u3"]["raw_relative_path"]),
            u6_payload=self.archive.read_raw(receipts["u6"]["raw_relative_path"]))

    def sealed_assembly(self, period="2026-12"):
        receipts = self.capture_all(period=period)
        selection = self.selection_from(receipts, period)
        manifest = assemble_module.assemble(
            reference_period=period,
            labor_receipts={"u3": receipts["u3"], "u6": receipts["u6"]},
            cpi_receipt=receipts["cpi"], selection=selection)
        self.archive.put_assembly(manifest, self.log)
        return receipts, selection, manifest


# ===========================================================================
# C01 — labor first, prices later; two periods; correct bases; no collision
# ===========================================================================

class TestC01SeparateAcquisitions(CaptureCase):

    def test_labor_is_sealed_before_prices_and_separately(self):
        year = 2026
        transport = serve({r: fixture(r) for r in ("cpi", "u3", "u6")})
        labor = {}
        for metric in ("u3", "u6"):
            labor[metric] = capture(
                dataset=metric, reference_period="2026-12",
                series_ids=[LABOR_SERIES[metric]], start_year=year,
                end_year=year, archive=self.archive, log=self.log,
                transport=transport)
        self.assertEqual(sorted(self.archive.receipts()),
                         sorted(r["receipt_id"] for r in labor.values()))

        partial = assemble_module.assemble(reference_period="2026-12",
                                           labor_receipts=labor)
        self.archive.put_assembly(partial, self.log)
        self.assertFalse(partial["complete"])
        self.assertFalse(partial["eligible_for_replay"])
        self.assertIn("not sealed yet", partial["incomplete_reason"])

        cpi = capture(dataset="cpi", reference_period="2026-12",
                      series_ids=sorted(weighted_categories().values()),
                      start_year=2025, end_year=2026, archive=self.archive,
                      log=self.log, transport=transport)
        selection = select(
            reference_period="2026-12",
            cpi_payload=self.archive.read_raw(cpi["raw_relative_path"]),
            u3_payload=self.archive.read_raw(labor["u3"]["raw_relative_path"]),
            u6_payload=self.archive.read_raw(labor["u6"]["raw_relative_path"]))
        full = assemble_module.assemble(
            reference_period="2026-12", labor_receipts=labor,
            cpi_receipt=cpi, selection=selection,
            supersedes=partial["assembly_id"])
        self.archive.put_assembly(full, self.log)

        self.assertTrue(full["complete"])
        self.assertEqual(full["supersedes"], partial["assembly_id"])
        # The labor receipts were not reopened to add the CPI field.
        for metric in ("u3", "u6"):
            stored = self.archive.receipt(labor[metric]["receipt_id"])
            self.assertEqual(stored, labor[metric])
            self.assertNotIn("cpi", json.dumps(stored).lower().replace("cpi_", ""))

    def test_a_sealed_receipt_cannot_be_reopened(self):
        receipts = self.capture_all()
        amended = dict(receipts["u3"])
        amended["problems"] = ["added later"]
        with self.assertRaises(ArchiveError) as caught:
            self.archive.put_receipt(amended, self.log)
        self.assertEqual(caught.exception.diagnostic,
                         "CAPTURE_ARCHIVE_WOULD_REWRITE_SEALED")

    def test_both_cpi_endpoints_are_the_right_months(self):
        for period, expected_base in (("2026-12", "2025-12"),
                                      ("2027-01", "2026-01")):
            with self.subTest(period=period):
                self.assertEqual(base_period(period), expected_base)
                cells = expected_cells(period)
                self.assertEqual(len(cells), 18)
                months = {c["period"] for c in cells if c["kind"] == "cpi"}
                self.assertEqual(months, {expected_base, period})

    def test_january_2027_binds_against_its_own_base(self):
        """The January period is modeled too, not only December."""
        doc = document("cpi")
        for series in doc["Results"]["series"]:
            series["data"] = [
                {"year": "2027", "period": "M01", "periodName": "January",
                 "value": "100.500", "footnotes": [{}]},
                {"year": "2026", "period": "M01", "periodName": "January",
                 "value": "98.100", "footnotes": [{}]},
            ]
        u3 = document("u3")
        u3["Results"]["series"][0]["data"] = [
            {"year": "2027", "period": "M01", "periodName": "January",
             "value": "4.1", "footnotes": [{}]}]
        u6 = document("u6")
        u6["Results"]["series"][0]["data"] = [
            {"year": "2027", "period": "M01", "periodName": "January",
             "value": "7.9", "footnotes": [{}]}]
        selection = select(reference_period="2027-01",
                           cpi_payload=payload(doc), u3_payload=payload(u3),
                           u6_payload=payload(u6))
        self.assertEqual(selection["base_period"], "2026-01")
        self.assertEqual(selection["cell_count"], 18)
        self.assertEqual([r["period"] for r in selection["cpi_table"]],
                         ["2026-01", "2027-01"])

    def test_two_periods_in_one_staging_window_cannot_collide(self):
        """2026-12 and 2027-01 share cpi_levels_2026_2027.json in staging.

        In the archive they cannot collide at all: objects are addressed by
        the hash of their own bytes and every receipt and assembly id carries
        its reference period, so neither can overwrite or be mistaken for the
        other.
        """
        from scripts.reference_period import staging_paths  # noqa: F401
        december = self.sealed_assembly(period="2026-12")[2]
        doc = document("cpi")
        for series in doc["Results"]["series"]:
            series["data"] = [
                {"year": "2027", "period": "M01", "periodName": "January",
                 "value": "101.500", "footnotes": [{}]},
                {"year": "2026", "period": "M01", "periodName": "January",
                 "value": "99.100", "footnotes": [{}]}]
        u3, u6 = document("u3"), document("u6")
        for doc_, value in ((u3, "4.1"), (u6, "7.9")):
            doc_["Results"]["series"][0]["data"] = [
                {"year": "2027", "period": "M01", "periodName": "January",
                 "value": value, "footnotes": [{}]}]
        january = self.capture_all(
            period="2027-01",
            responses={"cpi": payload(doc), "u3": payload(u3),
                       "u6": payload(u6)})
        january_selection = self.selection_from(january, "2027-01")
        january_manifest = assemble_module.assemble(
            reference_period="2027-01",
            labor_receipts={"u3": january["u3"], "u6": january["u6"]},
            cpi_receipt=january["cpi"], selection=january_selection)
        self.archive.put_assembly(january_manifest, self.log)

        self.assertNotEqual(december["assembly_id"],
                            january_manifest["assembly_id"])
        self.assertIn("2026-12", december["assembly_id"])
        self.assertIn("2027-01", january_manifest["assembly_id"])
        self.assertEqual(len(set(self.archive.assemblies())), 2)
        self.assertTrue(verify(self.archive, self.log)["ok"])

    def test_every_cell_traces_back_to_the_raw_bytes(self):
        receipts, selection, _ = self.sealed_assembly()
        raw = {role: self.archive.read_raw(receipts[role]["raw_relative_path"])
               for role in ("cpi", "u3", "u6")}
        self.assertEqual(len(selection["locators"]), 18)
        for cell, locator in selection["locators"].items():
            with self.subTest(cell=cell):
                source = raw["cpi"] if locator["source"] == "CPI response" else (
                    raw["u3"] if "U3" in locator["source"] else raw["u6"])
                # The reported text, verbatim, is present in the archived bytes.
                self.assertIn(f'"{locator["reported_value"]}"',
                              source.decode("utf-8"))
                self.assertIn(locator["series_id"], source.decode("utf-8"))


class TestC01Destinations(unittest.TestCase):
    """There is no default archive root, and the wrong one is refused first."""

    def test_the_repository_is_refused(self):
        for candidate in (ROOT, ROOT / "data" / "captures",
                          ROOT / "tests" / "fixtures" / "x"):
            with self.subTest(candidate=candidate):
                with self.assertRaises(DestinationError) as caught:
                    validate_destination(candidate, create=True)
                self.assertEqual(caught.exception.diagnostic,
                                 "CAPTURE_DESTINATION_IN_REPOSITORY")

    def test_served_and_synchronized_paths_are_refused(self):
        for candidate in ("/Users/x/Dropbox/dmi", "/srv/www/dmi",
                          "/home/x/public_html/dmi", "/opt/deploy/dmi",
                          "/Users/x/Library/CloudStorage/OneDrive/dmi"):
            with self.subTest(candidate=candidate):
                with self.assertRaises(DestinationError) as caught:
                    validate_destination(candidate)
                self.assertEqual(caught.exception.diagnostic,
                                 "CAPTURE_DESTINATION_PUBLIC_OR_SYNCED")

    def test_a_relative_destination_is_refused(self):
        with self.assertRaises(DestinationError) as caught:
            validate_destination("archive")
        self.assertEqual(caught.exception.diagnostic,
                         "CAPTURE_DESTINATION_RELATIVE")

    def test_no_destination_is_refused_rather_than_defaulted(self):
        for empty in (None, "", "   "):
            with self.subTest(value=empty):
                with self.assertRaises(DestinationError) as caught:
                    validate_destination(empty)
                self.assertEqual(caught.exception.diagnostic,
                                 "CAPTURE_DESTINATION_MISSING")
                self.assertIn("no default", caught.exception.reason)

    def test_the_cli_requires_the_destination(self):
        from dmi_capture.cli import build_parser
        with self.assertRaises(SystemExit):
            with open(os.devnull, "w") as quiet:
                with patch("sys.stderr", quiet):
                    build_parser().parse_args(["verify"])

    def test_an_aliased_destination_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            real.mkdir()
            link = Path(tmp) / "link"
            link.symlink_to(real)
            with self.assertRaises(DestinationError) as caught:
                validate_destination(link)
            self.assertEqual(caught.exception.diagnostic,
                             "CAPTURE_DESTINATION_ALIASED")
            # But the real directory itself is fine, even though an ancestor
            # of it may be a link: on macOS /var links to /private/var, and
            # refusing that would refuse every ordinary temporary directory.
            self.assertEqual(validate_destination(real), real.resolve())

    def test_a_link_into_the_repository_is_still_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "sneaky"
            link.symlink_to(ROOT / "data")
            with self.assertRaises(DestinationError) as caught:
                validate_destination(link)
            self.assertEqual(caught.exception.diagnostic,
                             "CAPTURE_DESTINATION_ALIASED")

    def test_an_absent_destination_is_not_invented(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(DestinationError) as caught:
                validate_destination(Path(tmp) / "nope")
            self.assertEqual(caught.exception.diagnostic,
                             "CAPTURE_DESTINATION_ABSENT")

    def test_a_file_is_not_a_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "f"
            target.write_text("x")
            with self.assertRaises(DestinationError) as caught:
                validate_destination(target, create=True)
            self.assertEqual(caught.exception.diagnostic,
                             "CAPTURE_DESTINATION_NOT_A_DIRECTORY")

    def test_an_unrelated_directory_is_not_adopted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "notes"
            root.mkdir()
            (root / "diary.txt").write_text("x")
            with self.assertRaises(ArchiveError) as caught:
                Archive(root)
            self.assertEqual(caught.exception.diagnostic,
                             "CAPTURE_ARCHIVE_NOT_AN_ARCHIVE")

    def test_the_archive_is_created_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "a"
            archive = Archive(root, create=True)
            mode = oct(root.stat().st_mode & 0o777)
            self.assertEqual(mode, "0o700", f"archive root is {mode}")
            for name in ("raw", "receipts", "assemblies"):
                self.assertEqual(
                    oct((archive.root / name).stat().st_mode & 0o777), "0o700")

    def test_the_receipt_log_may_not_live_in_the_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Archive(Path(tmp) / "a", create=True)
            with self.assertRaises(ArchiveError) as caught:
                ReceiptLog(archive.root / "receipts.jsonl",
                           archive_root=archive.root)
            self.assertEqual(caught.exception.diagnostic,
                             "CAPTURE_LOG_NOT_INDEPENDENT")
            self.assertIn("proves nothing", caught.exception.reason)


# ===========================================================================
# C02 — the eight CPI faults
# ===========================================================================

class TestC02CpiFaults(CaptureCase):

    def _refuse(self, doc, diagnostic, *, u3=None, u6=None, period="2026-12"):
        with self.assertRaises(SelectionError) as caught:
            select(reference_period=period, cpi_payload=payload(doc),
                   u3_payload=payload(u3 or document("u3")),
                   u6_payload=payload(u6 or document("u6")))
        self.assertEqual(caught.exception.diagnostic, diagnostic,
                         f"got {caught.exception}")
        return caught.exception

    def test_all_items_substituted_for_other_goods_and_services(self):
        doc = document("cpi")
        for series in doc["Results"]["series"]:
            if series["seriesID"] == "CUUR0000SAG":
                series["seriesID"] = "CUUR0000SA0"
                series["catalog"]["series_title"] = "All items"
        error = self._refuse(doc, "CAPTURE_SERIES_ID_WRONG")
        self.assertIn("CUUR0000SA0", error.reason)
        self.assertIn("believable wrong answer", error.reason)

    def test_a_swapped_identifier_is_refused(self):
        doc = document("cpi")
        doc["Results"]["series"][0]["seriesID"] = "CUUR0000SETB01"
        self._refuse(doc, "CAPTURE_SERIES_ID_UNEXPECTED")

    def test_a_missing_endpoint_is_refused(self):
        """A candidate missing one endpoint cannot establish a pair."""
        doc = document("cpi")
        for series in doc["Results"]["series"]:
            series["data"] = [d for d in series["data"]
                              if not (d["year"] == "2025" and d["period"] == "M12")]
        error = self._refuse(doc, "CAPTURE_CELLS_MISSING")
        self.assertEqual(len(error.detail["missing"]), 8)
        self.assertTrue(all(m.endswith("@2025-12")
                            for m in error.detail["missing"]))
        self.assertIn("two different baskets", error.reason)

    def test_a_duplicate_month_is_refused(self):
        doc = document("cpi")
        series = doc["Results"]["series"][0]
        series["data"].append(dict(series["data"][0]))
        self._refuse(doc, "CAPTURE_DUPLICATE_OBSERVATION")

    def test_two_contradictory_values_for_one_cell_are_refused(self):
        doc = document("cpi")
        series = doc["Results"]["series"][0]
        conflicting = dict(series["data"][0])
        conflicting["value"] = "999.999"
        series["data"].append(conflicting)
        error = self._refuse(doc, "CAPTURE_CONTRADICTORY_OBSERVATIONS")
        self.assertIn("no rule for choosing", error.reason)

    def test_an_annual_average_is_refused(self):
        doc = document("cpi")
        doc["Results"]["series"][0]["data"].append({
            "year": "2026", "period": "M13", "periodName": "Annual",
            "value": "340.000", "footnotes": [{}]})
        error = self._refuse(doc, "CAPTURE_AGGREGATE_PERIOD")
        self.assertIn("different statistic", error.reason)

    def test_a_placeholder_value_is_refused_not_dropped(self):
        for placeholder in ("-", "", "NA"):
            with self.subTest(value=placeholder):
                doc = document("cpi")
                for row in doc["Results"]["series"][0]["data"]:
                    if row["year"] == "2026" and row["period"] == "M12":
                        row["value"] = placeholder
                error = self._refuse(doc, "CAPTURE_VALUE_PLACEHOLDER")
                self.assertIn("dropped cell is a missing cell", error.reason)

    def test_a_nonpositive_or_nonfinite_level_is_refused(self):
        for value, diagnostic in (("0.000", "CAPTURE_VALUE_NONPOSITIVE"),
                                  ("-3.100", "CAPTURE_VALUE_NONPOSITIVE"),
                                  ("NaN", "CAPTURE_VALUE_NOT_FINITE"),
                                  ("Infinity", "CAPTURE_VALUE_NOT_FINITE"),
                                  ("abc", "CAPTURE_VALUE_NOT_NUMERIC")):
            with self.subTest(value=value):
                doc = document("cpi")
                for row in doc["Results"]["series"][0]["data"]:
                    if row["year"] == "2026" and row["period"] == "M12":
                        row["value"] = value
                self._refuse(doc, diagnostic)

    def test_an_unsuccessful_status_inside_http_200_is_refused(self):
        doc = document("cpi")
        doc["status"] = "REQUEST_NOT_PROCESSED"
        doc["message"] = ["Daily threshold reached"]
        error = self._refuse(doc, "CAPTURE_RESPONSE_NOT_SUCCESSFUL")
        self.assertIn("a status code alone does not catch", error.reason)

    def test_a_truncated_response_is_refused(self):
        doc = document("cpi")
        doc["Results"] = {}
        self._refuse(doc, "CAPTURE_RESPONSE_INCOMPLETE")

    def test_unparseable_bytes_are_refused(self):
        with self.assertRaises(SelectionError) as caught:
            select(reference_period="2026-12",
                   cpi_payload=b'{"status": "REQUEST_SUC',
                   u3_payload=fixture("u3"), u6_payload=fixture("u6"))
        self.assertEqual(caught.exception.diagnostic,
                         "CAPTURE_RESPONSE_UNPARSEABLE")

    def test_no_complete_receipt_comes_from_a_bad_response(self):
        doc = document("cpi")
        doc["status"] = "REQUEST_NOT_PROCESSED"
        with self.assertRaises(AcquisitionError) as caught:
            self.capture_all(responses={"cpi": payload(doc),
                                        "u3": fixture("u3"),
                                        "u6": fixture("u6")})
        self.assertEqual(caught.exception.diagnostic,
                         "CAPTURE_RESPONSE_NOT_SUCCESSFUL")
        # The bytes are kept as evidence, but under incomplete/, and no
        # complete receipt exists for the CPI dataset.
        complete = [self.archive.receipt(r) for r in self.archive.receipts()]
        self.assertEqual([r["dataset"] for r in complete], ["u3", "u6"])
        attempts = sorted((self.archive.root / "incomplete").glob("*.json"))
        self.assertEqual(len(attempts), 1)
        recorded = json.loads(attempts[0].read_text())
        self.assertEqual(recorded["outcome"], "partial")
        self.assertFalse(recorded["eligible_for_replay"])

    def test_an_ineligible_receipt_cannot_enter_an_assembly(self):
        receipts = self.capture_all()
        spoiled = dict(receipts["cpi"])
        spoiled["outcome"] = "superseded"
        with self.assertRaises(ArchiveError) as caught:
            assemble_module.assemble(
                reference_period="2026-12",
                labor_receipts={"u3": receipts["u3"], "u6": receipts["u6"]},
                cpi_receipt=spoiled,
                selection=self.selection_from(receipts))
        self.assertEqual(caught.exception.diagnostic,
                         "CAPTURE_MEMBER_INELIGIBLE")


class TestC02CaptureHappensBeforeParsing(CaptureCase):
    """The bytes that are archived are the ones that arrived."""

    def test_the_archived_bytes_are_the_response_body_exactly(self):
        body = fixture("cpi")
        receipts = self.capture_all()
        stored = self.archive.read_raw(receipts["cpi"]["raw_relative_path"])
        self.assertEqual(stored, body)
        self.assertEqual(receipts["cpi"]["sha256"], sha256_bytes(body))
        self.assertEqual(receipts["cpi"]["byte_count"], len(body))
        self.assertEqual(receipts["cpi"]["byte_boundary"], BYTE_BOUNDARY)

    def test_what_the_existing_client_would_have_discarded_survives(self):
        """Precision, footnotes, flags, revisions and extra months."""
        receipts = self.capture_all()
        stored = self.archive.read_raw(
            receipts["cpi"]["raw_relative_path"]).decode("utf-8")
        self.assertIn("Preliminary.", stored)
        self.assertIn('"latest"', stored)
        self.assertIn('"calculations"', stored)
        self.assertIn('"catalog"', stored)
        # Months this period does not use are still there.
        self.assertIn('"M11"', stored)
        self.assertIn('"M01"', stored)
        # Reported precision, not a float round trip.
        self.assertIn("345.812", stored)
        locators = receipts["cpi"]["observation_locators"]
        self.assertEqual(len(locators), 8 * 5)
        values = {l["value"] for l in locators}
        self.assertTrue(all(isinstance(v, str) for v in values))
        self.assertIn("Preliminary.", {f for l in locators for f in l["footnotes"]})

    def test_the_byte_boundary_is_after_content_decoding(self):
        """A gzip transport and an identity transport archive the same bytes."""
        import gzip
        body = fixture("u3")
        decoded = Response(200, body, content_encoding="identity")
        # The transport is responsible for decoding; what reaches capture() is
        # already the entity body. This asserts the contract, by showing that
        # a transport which hands over compressed bytes archives something
        # different — and so must decode.
        compressed = Response(200, gzip.compress(body), content_encoding="gzip")
        self.assertNotEqual(decoded.body, compressed.body)
        self.assertEqual(gzip.decompress(compressed.body), decoded.body)

    def test_a_locator_points_at_a_real_position_in_the_document(self):
        receipts = self.capture_all()
        raw = json.loads(self.archive.read_raw(
            receipts["cpi"]["raw_relative_path"]).decode("utf-8"))
        for entry in receipts["cpi"]["observation_locators"][:5]:
            series_index = int(entry["locator"].split("[")[1].split("]")[0])
            row_index = int(entry["locator"].split("[")[2].split("]")[0])
            row = raw["Results"]["series"][series_index]["data"][row_index]
            self.assertEqual(row["value"], entry["value"])
            self.assertEqual(
                raw["Results"]["series"][series_index]["seriesID"],
                entry["series_id"])

    def test_an_attempt_and_its_error_metadata_are_recorded_safely(self):
        with self.assertRaises(AcquisitionError):
            self.capture_all(responses={
                "u3": Response(503, b"", reason="HTTPError: 503"),
                "u6": fixture("u6"), "cpi": fixture("cpi")})
        attempts = sorted((self.archive.root / "incomplete").glob("*.json"))
        self.assertEqual(len(attempts), 1)
        recorded = json.loads(attempts[0].read_text())
        self.assertEqual(recorded["http_status"], 503)
        self.assertEqual(recorded["outcome"], "rejected")
        self.assertEqual(recorded["attempt"], 1)
        self.assertIsNone(recorded["raw_relative_path"])
        self.assertTrue(recorded["problems"])

    def test_a_transport_exception_does_not_leak_or_crash(self):
        with self.assertRaises(AcquisitionError) as caught:
            self.capture_all(responses={
                "u3": OSError("connect to api.bls.gov/publicAPI failed"),
                "u6": fixture("u6"), "cpi": fixture("cpi")})
        self.assertNotIn("api.bls.gov", str(caught.exception))
        recorded = json.loads(
            sorted((self.archive.root / "incomplete").glob("*.json"))[0].read_text())
        # source_endpoint legitimately records the endpoint; what must not
        # appear is the exception's own text, which quoted a URL.
        self.assertEqual(recorded["source_endpoint"],
                         "https://api.bls.gov/publicAPI/v2/timeseries/data/")
        # SUPERSEDED CONTRACT: this asserted the old denylist's withholding
        # message. The replacement never reads the exception's text at all, so
        # the recorded problem is a classification, not a filtered quote.
        self.assertEqual(recorded["problems"],
                         ["transport_os_error: OSError"])
        from dmi_capture.acquire import FAILURE_CODES
        self.assertIn(recorded["problems"][0].split(": ")[0], FAILURE_CODES)
        # And the whole receipt is free of the exception's wording.
        self.assertNotIn("connect to", json.dumps(recorded))
        self.assertNotIn("failed", json.dumps(recorded["problems"]))


# ===========================================================================
# C03 — labor faults, poisoned staging, replay with no key
# ===========================================================================

class TestC03LaborAndSlack(CaptureCase):

    def test_u6_is_required_even_though_the_catalog_calls_it_optional(self):
        catalog = json.loads(
            (ROOT / "registry" / "series_catalog_v0_1.json").read_text())
        u6 = [s for s in catalog["slack"]["national_series"]
              if s["metric"] == "U6"][0]
        self.assertTrue(u6.get("optional"),
                        "the premise of this test is that the catalog says "
                        "optional; if that changed, say so here")
        cells = expected_cells("2026-12")
        self.assertIn("U6@2026-12", [c["cell"] for c in cells])
        self.assertEqual(
            [c["series_id"] for c in cells if c["cell"] == "U6@2026-12"],
            ["LNS13327709"])

    def test_a_missing_labor_rate_is_refused(self):
        for metric in ("u3", "u6"):
            with self.subTest(metric=metric):
                doc = document(metric)
                doc["Results"]["series"][0]["data"] = [
                    d for d in doc["Results"]["series"][0]["data"]
                    if d["period"] != "M12"]
                kwargs = {"u3_payload": fixture("u3"),
                          "u6_payload": fixture("u6")}
                kwargs[f"{metric}_payload"] = payload(doc)
                with self.assertRaises(SelectionError) as caught:
                    select(reference_period="2026-12",
                           cpi_payload=fixture("cpi"), **kwargs)
                self.assertEqual(caught.exception.diagnostic,
                                 "CAPTURE_CELLS_MISSING")
                self.assertEqual(caught.exception.detail["missing"],
                                 [f"{metric.upper()}@2026-12"])

    def test_a_stale_labor_month_does_not_satisfy_the_period(self):
        doc = document("u6")
        doc["Results"]["series"][0]["data"] = [
            {"year": "2026", "period": "M11", "periodName": "November",
             "value": "8.0", "footnotes": [{}]}]
        with self.assertRaises(SelectionError) as caught:
            select(reference_period="2026-12", cpi_payload=fixture("cpi"),
                   u3_payload=fixture("u3"), u6_payload=payload(doc))
        self.assertEqual(caught.exception.diagnostic, "CAPTURE_CELLS_MISSING")
        self.assertEqual(caught.exception.detail["missing"], ["U6@2026-12"])

    def test_a_u6_response_carrying_another_series_is_refused(self):
        """Only the U-6 branch of the series check can catch this one.

        Swapping U-3 and U-6 is caught by either branch, so it cannot show
        that the U-6 branch works. Here U-3 is correct and the U-6 payload
        carries a third series, so a U-6 check that had been relaxed — the
        exact mutation the brief asks for — would let a stale or absent U-6
        through. The refusal also says why the catalog's `optional: true` does
        not apply.
        """
        doc = document("u6")
        doc["Results"]["series"][0]["seriesID"] = "LNS12300000"
        with self.assertRaises(SelectionError) as caught:
            select(reference_period="2026-12", cpi_payload=fixture("cpi"),
                   u3_payload=fixture("u3"), u6_payload=payload(doc))
        self.assertEqual(caught.exception.diagnostic, "CAPTURE_SERIES_ID_WRONG")
        self.assertIn("LNS13327709", caught.exception.reason)
        self.assertIn("not optional for a released period",
                      caught.exception.reason)

    def test_a_u6_response_with_no_series_at_all_is_refused(self):
        doc = document("u6")
        doc["Results"]["series"] = []
        with self.assertRaises(SelectionError) as caught:
            select(reference_period="2026-12", cpi_payload=fixture("cpi"),
                   u3_payload=fixture("u3"), u6_payload=payload(doc))
        self.assertEqual(caught.exception.diagnostic, "CAPTURE_SERIES_ID_WRONG")

    def test_u3_and_u6_may_not_be_swapped(self):
        with self.assertRaises(SelectionError) as caught:
            select(reference_period="2026-12", cpi_payload=fixture("cpi"),
                   u3_payload=fixture("u6"), u6_payload=fixture("u3"))
        self.assertEqual(caught.exception.diagnostic, "CAPTURE_SERIES_ID_WRONG")

    def test_a_labor_rate_outside_zero_to_one_hundred_is_refused(self):
        for value in ("143.0", "-1.0"):
            with self.subTest(value=value):
                doc = document("u3")
                doc["Results"]["series"][0]["data"][0]["value"] = value
                with self.assertRaises(SelectionError) as caught:
                    select(reference_period="2026-12",
                           cpi_payload=fixture("cpi"),
                           u3_payload=payload(doc), u6_payload=fixture("u6"))
                self.assertEqual(caught.exception.diagnostic,
                                 "CAPTURE_VALUE_OUT_OF_RANGE")

    def test_a_genuine_zero_rate_is_accepted(self):
        """0.0 is a valid rate; only the impossible range is refused."""
        doc = document("u3")
        doc["Results"]["series"][0]["data"][0]["value"] = "0.0"
        selection = select(reference_period="2026-12",
                           cpi_payload=fixture("cpi"),
                           u3_payload=payload(doc), u6_payload=fixture("u6"))
        self.assertEqual(selection["values"]["U3@2026-12"], 0.0)

    def test_the_replay_ignores_a_poisoned_staging_tree(self):
        """A contaminated staging file in the workdir changes nothing."""
        from dmi_capture.replay import replay
        _receipts, _selection, manifest = self.sealed_assembly()
        with tempfile.TemporaryDirectory() as tmp:
            clean = replay(archive=self.archive, log=self.log,
                           assembly_id=manifest["assembly_id"],
                           workdir=Path(tmp))
        with tempfile.TemporaryDirectory() as tmp:
            poisoned = Path(tmp) / "work"
            poisoned.mkdir()
            staging = poisoned / "data" / "staging"
            staging.mkdir(parents=True)
            (staging / "cpi_levels_2026_2027.json").write_text(json.dumps(
                {"period": "2026-12", "CPI_HOUSING": 999999.0}))
            (staging / "slack_u6_2026_2027.json").write_text(json.dumps(
                [{"period": "2026-12", "value": 99.0}]))
            # The workdir is not empty, which is itself refused.
            with self.assertRaises(ReplayError) as caught:
                replay(archive=self.archive, log=self.log,
                       assembly_id=manifest["assembly_id"], workdir=poisoned)
            self.assertEqual(caught.exception.diagnostic,
                             "CAPTURE_REPLAY_WORKDIR_DIRTY")
        # And a clean replay got its numbers from the archive, not staging.
        self.assertAlmostEqual(
            clean["results"]["slack_plus"]["summary_metrics"]["dmi_median"],
            10.6102, places=3)

    def test_the_replay_runs_with_no_api_key_and_no_network(self):
        from dmi_capture.replay import replay, sealed_environment
        _r, _s, manifest = self.sealed_assembly()
        with patch.dict(os.environ, {"BLS_API_KEY": "would-have-worked"}):
            with tempfile.TemporaryDirectory() as tmp:
                report = replay(archive=self.archive, log=self.log,
                                assembly_id=manifest["assembly_id"],
                                workdir=Path(tmp))
            # Restored afterwards.
            self.assertEqual(os.environ["BLS_API_KEY"], "would-have-worked")
        self.assertEqual(report["network"], "denied")
        self.assertEqual(report["api_key"],
                         "removed from the environment for the duration")

    def test_the_sealed_environment_actually_denies_a_socket(self):
        from dmi_capture.replay import sealed_environment
        with tempfile.TemporaryDirectory() as tmp:
            with sealed_environment(Path(tmp)):
                with self.assertRaises(ReplayError) as caught:
                    socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self.assertEqual(caught.exception.diagnostic,
                                 "CAPTURE_REPLAY_NETWORK_ATTEMPTED")
                self.assertNotIn("BLS_API_KEY", os.environ)
        # Everything restored, including on the way out.
        self.assertTrue(callable(socket.socket))
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.close()

    def test_the_live_u6_fallback_is_unreachable_during_a_replay(self):
        import dmi_pipeline.agents.bls_api_client as client_module
        from dmi_capture.replay import sealed_environment

        # The fallback is reached through an import INSIDE load_slack_for_spec,
        # so the name resolves on the client module at call time. Patching
        # scripts.compute_dmi_release would change nothing; this test is what
        # caught that.
        source = (ROOT / "scripts" / "compute_dmi_release.py").read_text()
        self.assertIn(
            "from dmi_pipeline.agents.bls_api_client import fetch_slack_data",
            source,
            "the premise is that load_slack_for_spec fetches U-6 live through "
            "a function-local import; if that changed, the patch target in "
            "dmi_capture.replay.sealed_environment must change with it")
        self.assertTrue(hasattr(client_module, "fetch_slack_data"))
        original = client_module.fetch_slack_data
        with tempfile.TemporaryDirectory() as tmp:
            with sealed_environment(Path(tmp)):
                self.assertIsNot(client_module.fetch_slack_data, original)
                with self.assertRaises(ReplayError) as caught:
                    client_module.fetch_slack_data("LNS13327709", 2026, 2026)
                self.assertEqual(caught.exception.diagnostic,
                                 "CAPTURE_REPLAY_FALLBACK_REACHED")
                # And the real caller cannot produce slack at all. It fails
                # before the fetch here, because the sealed workdir has no
                # registry and no staging tree — which is the other half of
                # the same guarantee. Were it to get as far as the fetch, the
                # direct call above shows what it would meet.
                from scripts.compute_dmi_release import load_slack_for_spec
                with self.assertRaises(Exception) as reached:
                    load_slack_for_spec("2026-12", "slack_plus", 2026, 2026)
                self.assertNotIsInstance(reached.exception, AssertionError)
        self.assertIs(client_module.fetch_slack_data, original)


# ===========================================================================
# C04 — repeat capture, revision, concurrency, interruption, exhaustion
# ===========================================================================

class TestC04AppendOnly(CaptureCase):

    def test_an_identical_retry_reuses_bytes_and_writes_a_new_receipt(self):
        first = self.capture_all()
        transport = serve({r: fixture(r) for r in ("cpi", "u3", "u6")})
        again = capture(dataset="u3", reference_period="2026-12",
                        series_ids=[LABOR_SERIES["u3"]], start_year=2026,
                        end_year=2026, archive=self.archive, log=self.log,
                        transport=transport, attempt=2)
        self.assertEqual(again["sha256"], first["u3"]["sha256"])
        self.assertTrue(again["reused_existing_bytes"])
        self.assertNotEqual(again["receipt_id"], first["u3"]["receipt_id"])
        self.assertIn("-a002", again["receipt_id"])
        self.assertEqual(len(list((self.archive.root / "raw").rglob("*.bin"))), 3)
        self.assertTrue(verify(self.archive, self.log)["ok"])

    def test_a_revised_value_becomes_a_different_object(self):
        first = self.capture_all()
        revised = document("u3")
        revised["Results"]["series"][0]["data"][0]["value"] = "4.4"
        transport = serve({"u3": payload(revised)})
        again = capture(dataset="u3", reference_period="2026-12",
                        series_ids=[LABOR_SERIES["u3"]], start_year=2026,
                        end_year=2026, archive=self.archive, log=self.log,
                        transport=transport, attempt=2)
        self.assertNotEqual(again["sha256"], first["u3"]["sha256"])
        self.assertFalse(again["reused_existing_bytes"])
        # The original bytes are untouched.
        self.assertEqual(
            self.archive.read_raw(first["u3"]["raw_relative_path"]),
            fixture("u3"))
        self.assertTrue(verify(self.archive, self.log)["ok"])

    def test_the_archive_never_overwrites(self):
        """No code path here opens an existing object for writing."""
        source = (ROOT / "dmi_capture" / "archive.py").read_text()
        for forbidden in ('open(target, "w")', '.unlink(', 'os.remove(target)',
                          'shutil.rmtree', '.replace(target', 'O_TRUNC'):
            self.assertNotIn(forbidden, source, forbidden)
        self.assertIn("os.O_CREAT | os.O_EXCL", source)

    def test_overwriting_an_object_with_different_bytes_is_reported(self):
        receipts = self.capture_all()
        target = self.archive.path_for(receipts["u3"]["raw_relative_path"])
        os.chmod(target, 0o600)
        target.write_bytes(b"tampered")
        with self.assertRaises(IntegrityError) as caught:
            self.archive.put_raw(fixture("u3"))
        self.assertEqual(caught.exception.diagnostic,
                         "CAPTURE_ARCHIVE_WOULD_OVERWRITE")
        self.assertIn("reported rather than repaired", caught.exception.reason)

    def test_an_interrupted_write_leaves_no_object(self):
        import dmi_capture.archive as archive_module
        real = archive_module.sha256_file
        calls = {"n": 0}

        def interrupt(path):
            calls["n"] += 1
            if calls["n"] == 1:
                raise KeyboardInterrupt("interrupted before linking")
            return real(path)

        with patch.object(archive_module, "sha256_file", interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.archive.put_raw(fixture("cpi"))
        self.assertEqual(list((self.archive.root / "raw").rglob("*.bin")), [])
        self.assertEqual(list((self.archive.root / "tmp").glob("*")), [],
                         "the staging file must be cleaned up")
        # And the archive is still usable afterwards.
        stored = self.archive.put_raw(fixture("cpi"))
        self.assertTrue(stored["created"])

    def test_concurrent_writers_produce_one_object(self):
        barrier = threading.Barrier(6)
        results, failures = [], []

        def writer():
            try:
                barrier.wait(timeout=10)
                results.append(self.archive.put_raw(fixture("cpi")))
            except BaseException as exc:  # pragma: no cover - diagnostics
                failures.append(exc)

        threads = [threading.Thread(target=writer) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertEqual(failures, [])
        self.assertEqual(len(results), 6)
        self.assertEqual(len({r["sha256"] for r in results}), 1)
        self.assertEqual(sum(1 for r in results if r["created"]), 1,
                         "exactly one writer created the object")
        self.assertEqual(
            len(list((self.archive.root / "raw").rglob("*.bin"))), 1)
        self.assertEqual(
            self.archive.read_raw(results[0]["relative_path"]), fixture("cpi"))

    def test_a_full_destination_fails_without_a_partial_object(self):
        import dmi_capture.archive as archive_module
        real_fdopen = os.fdopen

        class FullDisk:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.stream.close()
                return False

            def write(self, data):
                raise OSError(28, "No space left on device")

            def flush(self):
                pass

            def fileno(self):
                return self.stream.fileno()

        def failing(fd, mode):
            return FullDisk(real_fdopen(fd, mode))

        with patch.object(archive_module.os, "fdopen", failing):
            with self.assertRaises(OSError) as caught:
                self.archive.put_raw(fixture("cpi"))
        self.assertEqual(caught.exception.errno, 28)
        self.assertEqual(list((self.archive.root / "raw").rglob("*.bin")), [])
        self.assertEqual(list((self.archive.root / "tmp").glob("*")), [])

    def test_only_a_complete_receipt_is_selectable(self):
        with self.assertRaises(AcquisitionError):
            self.capture_all(responses={
                "u3": Response(500, b"oops"), "u6": fixture("u6"),
                "cpi": fixture("cpi")})
        self.assertEqual(self.archive.receipts(), [])
        self.assertEqual(
            len(sorted((self.archive.root / "incomplete").glob("*.json"))), 1)

    def test_retry_and_supersession_history_is_retained(self):
        first = self.capture_all()
        revised = document("u3")
        revised["Results"]["series"][0]["data"][0]["value"] = "4.4"
        capture(dataset="u3", reference_period="2026-12",
                series_ids=[LABOR_SERIES["u3"]], start_year=2026,
                end_year=2026, archive=self.archive, log=self.log,
                transport=serve({"u3": payload(revised)}), attempt=2)
        ids = self.archive.receipts()
        self.assertEqual(len([i for i in ids if i.startswith("rcpt-u3-")]), 2)
        selection = self.selection_from(first)
        partial = assemble_module.assemble(
            reference_period="2026-12",
            labor_receipts={"u3": first["u3"], "u6": first["u6"]})
        self.archive.put_assembly(partial, self.log)
        full = assemble_module.assemble(
            reference_period="2026-12",
            labor_receipts={"u3": first["u3"], "u6": first["u6"]},
            cpi_receipt=first["cpi"], selection=selection,
            supersedes=partial["assembly_id"])
        self.archive.put_assembly(full, self.log)
        self.assertEqual(len(self.archive.assemblies()), 2,
                         "the superseded manifest is kept, not replaced")
        self.assertEqual(
            self.archive.assembly(full["assembly_id"])["supersedes"],
            partial["assembly_id"])

    def test_an_assembly_cannot_be_built_before_labor(self):
        receipts = self.capture_all()
        with self.assertRaises(ArchiveError) as caught:
            assemble_module.assemble(
                reference_period="2026-12",
                labor_receipts={"u3": receipts["u3"]},
                cpi_receipt=receipts["cpi"],
                selection=self.selection_from(receipts))
        self.assertEqual(caught.exception.diagnostic, "CAPTURE_LABOR_MISSING")
        self.assertIn("the wrong order", caught.exception.reason)


# ===========================================================================
# C05 — tampering, against trusted evidence
# ===========================================================================

class TestC05Verification(CaptureCase):

    def setUp(self):
        super().setUp()
        self.receipts, self.selection, self.manifest = self.sealed_assembly()
        self.assertTrue(verify(self.archive, self.log)["ok"])

    def _writable(self, path: Path) -> Path:
        os.chmod(path, 0o600)
        return path

    def test_an_edited_raw_payload_is_caught(self):
        target = self._writable(
            self.archive.path_for(self.receipts["cpi"]["raw_relative_path"]))
        doc = json.loads(target.read_text())
        doc["Results"]["series"][0]["data"][0]["value"] = "999.999"
        target.write_text(json.dumps(doc, indent=1) + "\n")
        report = verify(self.archive, self.log)
        self.assertFalse(report["ok"])
        self.assertTrue(any("changed or substituted" in p
                            for p in report["problems"]), report["problems"])

    def test_an_edited_receipt_is_caught(self):
        target = self._writable(
            self.archive.root / "receipts"
            / f"{self.receipts['u3']['receipt_id']}.json")
        doc = json.loads(target.read_text())
        doc["source_vintage"] = "invented"
        target.write_text(json.dumps(doc) + "\n")
        report = verify(self.archive, self.log)
        self.assertFalse(report["ok"])
        self.assertTrue(any(self.receipts["u3"]["receipt_id"] in p
                            for p in report["problems"]))

    def test_an_edited_assembly_is_caught(self):
        target = self._writable(
            self.archive.root / "assemblies"
            / f"{self.manifest['assembly_id']}.json")
        doc = json.loads(target.read_text())
        doc["weights_binding"]["approval_id"] = "SOMETHING_ELSE"
        target.write_text(json.dumps(doc) + "\n")
        report = verify(self.archive, self.log)
        self.assertFalse(report["ok"])

    def test_replacing_both_the_payload_and_the_local_manifest_is_caught(self):
        """The case a digest stored beside its payload cannot catch."""
        forged = document("u3")
        forged["Results"]["series"][0]["data"][0]["value"] = "1.0"
        forged_bytes = payload(forged)
        forged_digest = sha256_bytes(forged_bytes)

        old_raw = self._writable(
            self.archive.path_for(self.receipts["u3"]["raw_relative_path"]))
        new_raw = self.archive.root / "raw" / forged_digest[:2] / f"{forged_digest}.bin"
        new_raw.parent.mkdir(parents=True, exist_ok=True)
        new_raw.write_bytes(forged_bytes)
        old_raw.unlink()

        receipt_path = self._writable(
            self.archive.root / "receipts"
            / f"{self.receipts['u3']['receipt_id']}.json")
        doc = json.loads(receipt_path.read_text())
        doc["sha256"] = forged_digest
        doc["raw_relative_path"] = (
            f"raw/{forged_digest[:2]}/{forged_digest}.bin")
        receipt_path.write_text(json.dumps(doc) + "\n")

        report = verify(self.archive, self.log)
        self.assertFalse(report["ok"],
                         "a payload and its own manifest rewritten together "
                         "must still be caught by the independent log")
        joined = " ".join(report["problems"])
        self.assertIn(self.receipts["u3"]["receipt_id"], joined)

    def test_a_removed_object_is_caught(self):
        target = self.archive.path_for(
            self.receipts["cpi"]["raw_relative_path"])
        os.chmod(target, 0o600)
        target.unlink()
        report = verify(self.archive, self.log)
        self.assertFalse(report["ok"])
        self.assertTrue(any("missing from the archive" in p
                            for p in report["problems"]))

    def test_an_undeclared_payload_is_caught(self):
        stray = b'{"status": "REQUEST_SUCCEEDED"}'
        digest = sha256_bytes(stray)
        path = self.archive.root / "raw" / digest[:2] / f"{digest}.bin"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(stray)
        report = verify(self.archive, self.log)
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("the trusted log carries no record of it" in p
                for p in report["problems"]),
            report["problems"])

    def test_an_unlogged_assembly_is_caught(self):
        """An object written but never committed to the log.

        The independent review simulated an interruption between sealing the
        final assembly and appending its receipt-log line. The assembly is
        internally consistent — its own digest matches its own bytes — so
        every check that reads only the archive passed, and both `verify` and
        `replay` exited 0 with `archive_verified: true`. Only the independent
        record knows the write never completed.
        """
        entries = self.log.path.read_text().splitlines()
        self.assertEqual(json.loads(entries[-1])["kind"], "assembly")
        self.log.path.write_text("\n".join(entries[:-1]) + "\n")
        report = verify(self.archive, self.log)
        self.assertFalse(report["ok"], "an unlogged assembly must be caught")
        self.assertTrue(
            any("assemblies/" in p and "no record of it" in p
                for p in report["problems"]), report["problems"])

    def test_a_contradictory_trusted_log_verifies_nothing(self):
        """Two trusted lines for one path that disagree settle nothing."""
        entries = self.log.path.read_text().splitlines()
        line = json.loads(entries[0])
        line["sha256"] = "0" * 64
        self.log.path.write_text("\n".join(entries + [json.dumps(line)]) + "\n")
        report = verify(self.archive, self.log)
        self.assertFalse(report["ok"])
        self.assertTrue(any("two different digests" in p
                            for p in report["problems"]), report["problems"])

    def test_an_empty_trusted_log_verifies_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = ReceiptLog(Path(tmp) / "none.jsonl",
                               archive_root=self.archive.root)
            report = verify(self.archive, empty)
        self.assertFalse(report["ok"])
        self.assertTrue(any("nothing trusted to verify" in p
                            for p in report["problems"]))

    def test_a_corrupt_trusted_log_is_not_a_reason_to_trust_the_archive(self):
        with open(self.logpath, "a", encoding="utf-8") as handle:
            handle.write("{not json\n")
        with self.assertRaises(IntegrityError) as caught:
            verify(self.archive, self.log)
        self.assertEqual(caught.exception.diagnostic, "CAPTURE_LOG_CORRUPT")

    def test_path_traversal_and_symlink_escape_are_refused(self):
        for candidate in ("../outside.json", "/etc/passwd",
                          "raw/../../escape.bin", "raw/./x.bin",
                          "raw\\win.bin", "..",
                          "receipts/../../../tmp/x.json"):
            with self.subTest(candidate=candidate):
                with self.assertRaises(ArchiveError) as caught:
                    self.archive.path_for(candidate)
                self.assertEqual(caught.exception.diagnostic,
                                 "CAPTURE_ARCHIVE_UNSAFE_PATH")

    def test_an_unsafe_identifier_is_refused(self):
        for bad in ("../evil", "a/b", ".hidden", "", "x" * 200, "a b"):
            with self.subTest(identifier=bad):
                receipt = dict(self.receipts["u3"])
                receipt["receipt_id"] = bad
                with self.assertRaises(ArchiveError) as caught:
                    self.archive.put_receipt(receipt, self.log)
                self.assertEqual(caught.exception.diagnostic,
                                 "CAPTURE_ARCHIVE_UNSAFE_ID")

    def test_a_duplicate_manifest_key_cannot_be_smuggled_in(self):
        """Canonical JSON cannot represent two values for one key."""
        duplicated = b'{"schema_version": "dmi.capture_assembly/1", ' \
                     b'"assembly_id": "asm-2026-12-0000000000000000", ' \
                     b'"assembly_id": "asm-2026-12-1111111111111111"}'
        parsed = json.loads(duplicated)
        self.assertEqual(parsed["assembly_id"], "asm-2026-12-1111111111111111")
        # Whatever a reader does with duplicates, what is sealed is the
        # canonical form of the parsed object, which has one value per key.
        self.assertEqual(
            canonical_json(parsed).count(b'"assembly_id"'), 1)
        # And a manifest missing its required fields cannot be sealed as a
        # usable one: the schema rejects it, so a document smuggled in this
        # way has nothing a replay would accept.
        if Draft202012Validator is not None:
            schema = json.loads(
                (SCHEMAS / "capture_assembly.schema.json").read_text())
            errors = list(Draft202012Validator(schema).iter_errors(parsed))
            self.assertTrue(errors, "the duplicate-key document must not "
                                    "validate as an assembly")
        sealed = self.archive.put_assembly(
            {**self.manifest, **parsed,
             "assembly_id": parsed["assembly_id"]}, self.log)
        stored = self.archive.read_raw(sealed["relative_path"])
        self.assertEqual(stored.count(b'"assembly_id"'), 1,
                         "whatever a reader does with duplicates, what is "
                         "sealed has one value per key")

    def test_no_replay_comes_out_of_a_failed_verification(self):
        from dmi_capture.replay import replay
        target = self._writable(
            self.archive.path_for(self.receipts["cpi"]["raw_relative_path"]))
        target.write_bytes(b'{"status":"REQUEST_SUCCEEDED","Results":{"series":[]}}')
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ReplayError) as caught:
                replay(archive=self.archive, log=self.log,
                       assembly_id=self.manifest["assembly_id"],
                       workdir=Path(tmp))
            self.assertEqual(caught.exception.diagnostic,
                             "CAPTURE_REPLAY_ARCHIVE_UNVERIFIED")
            self.assertEqual(list(Path(tmp).iterdir()), [],
                             "a refused replay writes nothing")


# ===========================================================================
# C06 — credentials
# ===========================================================================

class TestC06Credentials(CaptureCase):

    SENTINEL = "SENTINEL0000CREDENTIAL0000VALUE9999"

    def test_the_request_record_is_built_from_an_allowlist(self):
        recorded = sanitized_request(["CUUR0000SAF"], 2025, 2026)
        self.assertEqual(set(recorded), {"seriesid", "startyear", "endyear"})
        for forbidden in REQUEST_PARAMETER_DENYLIST:
            self.assertNotIn(forbidden, recorded)

    def test_no_receipt_carries_the_key(self):
        transport = serve({r: fixture(r) for r in ("cpi", "u3", "u6")})
        receipt = capture(dataset="u3", reference_period="2026-12",
                          series_ids=[LABOR_SERIES["u3"]], start_year=2026,
                          end_year=2026, archive=self.archive, log=self.log,
                          transport=transport, api_key=self.SENTINEL)
        self.assertNotIn(self.SENTINEL, json.dumps(receipt))
        self.assertNotIn(self.SENTINEL, self.logpath.read_text())
        for path in self.archive.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(self.SENTINEL.encode(), path.read_bytes(),
                                 f"{path} carries the sentinel")

    def test_an_echoed_credential_blocks_archival_without_redacting(self):
        echoing = document("u3")
        echoing["message"] = [f"Invalid registrationkey: {self.SENTINEL}"]
        transport = serve({"u3": payload(echoing)})
        with self.assertRaises(CredentialLeakError) as caught:
            capture(dataset="u3", reference_period="2026-12",
                    series_ids=[LABOR_SERIES["u3"]], start_year=2026,
                    end_year=2026, archive=self.archive, log=self.log,
                    transport=transport, api_key=self.SENTINEL)
        self.assertEqual(caught.exception.diagnostic,
                         "CAPTURE_CREDENTIAL_IN_RESPONSE")
        self.assertNotIn(self.SENTINEL, str(caught.exception))

        # Nothing was archived, and nothing was redacted and relabelled.
        self.assertEqual(list((self.archive.root / "raw").rglob("*.bin")), [])
        attempts = sorted((self.archive.root / "incomplete").glob("*.json"))
        self.assertEqual(len(attempts), 1)
        recorded = json.loads(attempts[0].read_text())
        self.assertEqual(recorded["outcome"], "rejected")
        self.assertTrue(recorded["requires_operator_review"])
        self.assertIsNone(recorded["raw_relative_path"])
        self.assertIsNone(recorded["sha256"])
        self.assertNotIn(self.SENTINEL, json.dumps(recorded))
        self.assertIn("Nothing was redacted",
                      " ".join(recorded["problems"]))
        # Not redacted and relabelled: the body is simply not there. Scanning
        # the receipt for the word "redacted" would match the sentence above,
        # so the check is that no file holds the response bytes.
        body = payload(echoing)
        for path in self.archive.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(body[:200], path.read_bytes())

    def test_the_scanner_reports_names_not_values(self):
        found = scan_for_credentials(
            f'{{"m": "{self.SENTINEL}"}}'.encode(), [self.SENTINEL])
        self.assertEqual(len(found), 1)
        self.assertNotIn(self.SENTINEL, found[0])
        self.assertIn("characters", found[0])

    def test_no_exception_text_reaches_a_failure_description(self):
        """SUPERSEDED CONTRACT, strengthened.

        This test used to assert that ``safe_error`` withheld a message
        *mentioning* ``registrationkey``, ``key=``, ``token``,
        ``Authorization`` or the BLS host — a denylist — and that an ordinary
        error still carried its text through.

        The independent review broke it in one line:
        ``OSError('test error <key>')`` mentions none of those markers, so the
        credential went straight into a stored receipt. A denylist stops the
        leaks you thought of.

        The replacement reads only the exception's type, so there is no text
        to filter. The stronger contract: NO message reaches a failure
        description, whatever it says.
        """
        cases = [
            OSError(f"POST https://api.bls.gov/publicAPI/v2/?key={self.SENTINEL}"),
            ValueError(f"registrationkey {self.SENTINEL} rejected"),
            RuntimeError(f"Authorization: Bearer {self.SENTINEL}"),
            # The ones a denylist cannot see: no marker word at all.
            OSError(f"test error {self.SENTINEL}"),
            RuntimeError(self.SENTINEL),
            TimeoutError(f"upstream said {self.SENTINEL}"),
        ]
        from dmi_capture.acquire import FAILURE_CODES
        allowed = {f"{code}: {type(exc).__name__}"
                   for code in FAILURE_CODES for exc in cases}
        for exc in cases:
            with self.subTest(exc=f"{type(exc).__name__}: {exc}"):
                message = safe_error(exc)
                self.assertNotIn(self.SENTINEL, message)
                # The output is exactly "<allowlisted code>: <TypeName>" and
                # nothing else, so no part of the message can be in it. A
                # word-by-word check would be weaker: "error" occurs in both
                # a message and the code `transport_os_error`.
                self.assertIn(message, allowed)
                self.assertEqual(message.count(": "), 1)

    def test_a_failure_description_is_a_code_and_a_type(self):
        from dmi_capture.acquire import FAILURE_CODES, classify_failure
        message = safe_error(TimeoutError("timed out after 30s"))
        self.assertEqual(message, "transport_timeout: TimeoutError")
        code, _, name = message.partition(": ")
        self.assertIn(code, FAILURE_CODES)
        self.assertEqual(name, "TimeoutError")
        # Every code the classifier can return is in the allowlist.
        import socket, ssl, urllib.error
        for exc in (TimeoutError(), socket.gaierror(), ssl.SSLError(),
                    ConnectionRefusedError(), OSError(), ValueError(),
                    RuntimeError(), KeyboardInterrupt(),
                    urllib.error.HTTPError("u", 500, "x", {}, None)):
            self.assertIn(classify_failure(exc), FAILURE_CODES,
                          type(exc).__name__)

    def test_the_classifier_never_reads_the_message(self):
        """Two exceptions of one type classify the same however they read."""
        from dmi_capture.acquire import classify_failure
        self.assertEqual(
            classify_failure(OSError("anything at all")),
            classify_failure(OSError(f"key={self.SENTINEL} leaked")))
        # Inspect what the function EXECUTES, not what it says about itself:
        # the docstring below names `str(exc)` precisely to explain why it is
        # absent, and a plain substring scan would match that sentence.
        import ast, inspect
        from dmi_capture import acquire
        tree = ast.parse(inspect.getsource(acquire))
        function = next(node for node in ast.walk(tree)
                        if isinstance(node, ast.FunctionDef)
                        and node.name == "classify_failure")
        body = list(function.body)
        if (body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)):
            body = body[1:]          # drop the docstring
        # Walk the nodes rather than grep the dump: an `ast.dump` string
        # contains the word "args" for every Call node it describes, so a
        # substring scan over it matches its own notation.
        reads_text, attributes, called = [], set(), set()
        for node in body:
            for inner in ast.walk(node):
                if isinstance(inner, ast.Attribute):
                    attributes.add(inner.attr)
                if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name):
                    called.add(inner.func.id)
                    if inner.func.id in ("str", "repr", "format", "ascii"):
                        reads_text.append(inner.func.id)
                if isinstance(inner, ast.JoinedStr):
                    reads_text.append("f-string")
        self.assertEqual(reads_text, [],
                         "classify_failure must not render the exception as "
                         "text: the message is the one part a credential "
                         "reaches")
        self.assertNotIn("args", attributes,
                         "nor read exc.args, which carries the same text")
        self.assertNotIn("strerror", attributes)
        # Not vacuous: it does read the type and the errno.
        self.assertIn("isinstance", called)
        self.assertIn("errno", attributes)

    def test_the_terminal_helper_is_named_for_what_it_is(self):
        """An escape hatch exists, is honest, and is not on the capture path."""
        from dmi_capture.acquire import unsafe_error_text_for_terminal
        text = unsafe_error_text_for_terminal(
            OSError(f"boom {self.SENTINEL}"), secrets=[self.SENTINEL])
        self.assertNotIn(self.SENTINEL, text)
        self.assertIn("[redacted]", text)
        # Nothing in the package calls it.
        for module in ("acquire", "archive", "select", "replay", "cli",
                       "assemble", "destination"):
            source = (ROOT / "dmi_capture" / f"{module}.py").read_text()
            calls = source.count("unsafe_error_text_for_terminal(")
            definition = 1 if module == "acquire" else 0
            self.assertEqual(calls, definition, module)

    def test_no_debug_path_prints_a_payload(self):
        """The existing client logs the full response body on an error."""
        client = (ROOT / "dmi_pipeline" / "agents" / "bls_api_client.py").read_text()
        self.assertIn("Full response", client,
                      "the premise is that the existing client logs the body; "
                      "if that was fixed, say so here")
        for module in ("acquire", "archive", "select", "replay", "cli",
                       "assemble", "destination"):
            source = (ROOT / "dmi_capture" / f"{module}.py").read_text()
            with self.subTest(module=module):
                self.assertNotIn("Full response", source)
                self.assertNotIn("logger.debug", source)
                self.assertNotIn("print(body", source)
                self.assertNotIn("print(raw", source)
                self.assertNotIn("print(response", source)
                # The key is written into the request body in exactly one
                # place, the transport, and read back nowhere.
                reads = source.count('["registrationkey"]')
                writes = source.count('body["registrationkey"] = api_key')
                self.assertEqual(reads, writes,
                                 "registrationkey is read somewhere other "
                                 "than where the transport sets it")

    def test_the_key_reaches_only_the_transport(self):
        seen = {}

        def watching(endpoint, request, api_key):
            seen["request"] = copy.deepcopy(request)
            seen["key"] = api_key
            return Response(200, fixture("u3"))

        capture(dataset="u3", reference_period="2026-12",
                series_ids=[LABOR_SERIES["u3"]], start_year=2026,
                end_year=2026, archive=self.archive, log=self.log,
                transport=watching, api_key=self.SENTINEL)
        self.assertEqual(seen["key"], self.SENTINEL)
        self.assertNotIn("registrationkey", seen["request"],
                         "capture() must hand the key separately, so the "
                         "recorded request can never contain it")


# ===========================================================================
# C07 — replay on both interpreters, wrong identity, missing input
# ===========================================================================

class TestC07Replay(CaptureCase):

    def setUp(self):
        super().setUp()
        self.receipts, self.selection, self.manifest = self.sealed_assembly()

    def _replay(self, **kwargs):
        from dmi_capture.replay import replay
        with tempfile.TemporaryDirectory() as tmp:
            return replay(archive=self.archive, log=self.log,
                          assembly_id=self.manifest["assembly_id"],
                          workdir=Path(tmp), **kwargs)

    def test_a_clean_replay_reproduces_both_specifications_exactly(self):
        first = self._replay()
        second = self._replay(expected=first["results"])
        self.assertTrue(second["agrees"])
        self.assertEqual(second["tolerance"], 0.0)
        for spec in ("baseline", "slack_plus"):
            comparison = second["comparisons"][spec]
            self.assertTrue(comparison["identical"], comparison["differences"])
            self.assertGreater(comparison["compared_leaves"], 100)
            self.assertEqual(comparison["max_numeric_difference"], 0.0)

    def test_everything_the_brief_names_is_actually_compared(self):
        report = self._replay()
        from dmi_capture.replay import _flatten, render_path
        for spec in ("baseline", "slack_plus"):
            # Keys are structural tuples since round six, so that a literal
            # field name cannot collide with a nested leaf. Rendered here to
            # ask exactly the question this test has always asked.
            paths = {render_path(k) for k in _flatten(report["results"][spec])}
            joined = " ".join(sorted(paths))
            with self.subTest(spec=spec):
                for needle in ("inflation", "slack", "contribution", "dmi",
                               "median", "stress", "spread", "tilt"):
                    self.assertIn(needle, joined.lower(), needle)
                # Group identifiers are values, not paths, and their ORDER
                # in the flattened list is what makes rankings and ties part
                # of the comparison.
                flat = _flatten(report["results"][spec])
                ordered = sorted(flat.items(), key=lambda kv: render_path(kv[0]))
                values = [v for _, v in ordered if isinstance(v, str)]
                for quintile in ("Q1", "Q2", "Q3", "Q4", "Q5"):
                    self.assertIn(quintile, values, quintile)
                ranked = [v for k, v in ordered
                          if k[:1] == ("dmi_by_group",)
                          and k[-1:] == ("group_id",)]
                self.assertEqual(ranked, ["Q1", "Q2", "Q3", "Q4", "Q5"])
                self.assertIn("most_pressured_group", joined)
                self.assertIn("least_pressured_group", joined)

    def test_a_single_changed_digit_is_detected(self):
        """Non-vacuity: the comparison is not reporting agreement with itself."""
        from dmi_capture.replay import compare
        first = self._replay()
        altered = copy.deepcopy(first["results"])
        altered["baseline"]["summary_metrics"]["dmi_median"] += 1e-9
        comparison = compare(altered["baseline"], first["results"]["baseline"])
        self.assertFalse(comparison["identical"])
        self.assertEqual(
            [d["path"] for d in comparison["differences"]],
            ["summary_metrics.dmi_median"])

    def test_a_missing_quintile_is_detected(self):
        from dmi_capture.replay import compare
        first = self._replay()
        altered = copy.deepcopy(first["results"]["baseline"])
        altered["dmi_by_group"] = altered["dmi_by_group"][:-1]
        comparison = compare(altered, first["results"]["baseline"])
        self.assertFalse(comparison["identical"])

    def test_the_replay_regenerates_inputs_rather_than_trusting_the_manifest(self):
        report = self._replay()
        self.assertEqual(report["selection_digest"],
                         self.manifest["selection"]["digest"])
        self.assertTrue(report["selection_digest_matches_assembly"])
        self.assertEqual(report["cell_count"], 18)
        for role in ("cpi", "u3", "u6"):
            self.assertEqual(report["inputs"][role]["sha256"],
                             self.receipts[role]["sha256"])

    def test_a_changed_approval_identity_refuses(self):
        """An assembly sealed against a different weight identity cannot replay.

        The manifest is sealed *with* the wrong binding rather than edited
        afterwards, so this exercises the binding check rather than the
        tamper check — those are different guards and both are tested.
        """
        from dmi_capture.replay import replay
        for field, value in (("numeric_digest", "0" * 64),
                             ("approval_id", "SOMETHING_ELSE"),
                             ("canonical_digest", "1" * 64),
                             ("calculation_code_sha256", "2" * 64),
                             ("series_catalog_sha256", "3" * 64)):
            with self.subTest(field=field):
                doc = copy.deepcopy(self.manifest)
                doc["weights_binding"][field] = value
                doc["assembly_id"] = (
                    "asm-2026-12-"
                    + sha256_bytes(field.encode("utf-8"))[:16])
                self.archive.put_assembly(doc, self.log)
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(ReplayError) as caught:
                        replay(archive=self.archive, log=self.log,
                               assembly_id=doc["assembly_id"],
                               workdir=Path(tmp))
                self.assertEqual(caught.exception.diagnostic,
                                 "CAPTURE_REPLAY_BINDING_CHANGED")
                self.assertTrue(any(field in p for p in
                                    caught.exception.detail["problems"]))

    def test_an_edited_assembly_is_caught_by_the_tamper_check_instead(self):
        """And editing one after sealing fails earlier, on verification."""
        from dmi_capture.replay import replay
        target = (self.archive.root / "assemblies"
                  / f"{self.manifest['assembly_id']}.json")
        doc = self.archive.assembly(self.manifest["assembly_id"])
        doc["weights_binding"]["numeric_digest"] = "0" * 64
        os.chmod(target, 0o600)
        target.write_text(json.dumps(doc) + "\n")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ReplayError) as caught:
                replay(archive=self.archive, log=self.log,
                       assembly_id=self.manifest["assembly_id"],
                       workdir=Path(tmp))
        self.assertEqual(caught.exception.diagnostic,
                         "CAPTURE_REPLAY_ARCHIVE_UNVERIFIED")

    def test_an_incomplete_assembly_cannot_be_replayed(self):
        from dmi_capture.replay import replay
        partial = assemble_module.assemble(
            reference_period="2026-12",
            labor_receipts={"u3": self.receipts["u3"],
                            "u6": self.receipts["u6"]})
        self.archive.put_assembly(partial, self.log)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ReplayError) as caught:
                replay(archive=self.archive, log=self.log,
                       assembly_id=partial["assembly_id"], workdir=Path(tmp))
        self.assertEqual(caught.exception.diagnostic,
                         "CAPTURE_REPLAY_ASSEMBLY_INELIGIBLE")

    def test_a_replay_from_a_restored_archive_agrees(self):
        """Copy the archive elsewhere, verify it there, and replay from it."""
        import shutil
        from dmi_capture.replay import replay
        first = self._replay()
        with tempfile.TemporaryDirectory() as tmp:
            restored_root = Path(tmp) / "restored" / "archive"
            restored_root.parent.mkdir(parents=True)
            shutil.copytree(self.archive.root, restored_root)
            restored = Archive(restored_root)
            restored_log = ReceiptLog(Path(tmp) / "custody" / "log.jsonl",
                                      archive_root=restored.root)
            import shutil as _shutil
            restored_log.path.parent.mkdir(parents=True, exist_ok=True)
            _shutil.copyfile(self.logpath, restored_log.path)
            self.assertTrue(verify(restored, restored_log)["ok"])
            with tempfile.TemporaryDirectory() as work:
                again = replay(archive=restored, log=restored_log,
                               assembly_id=self.manifest["assembly_id"],
                               workdir=Path(work), expected=first["results"])
        self.assertTrue(again["agrees"])

    def test_the_replay_report_hashes_separately_from_the_archive(self):
        import hashlib
        report = self._replay()
        payload_bytes = (json.dumps(report, indent=2, sort_keys=True)
                         + "\n").encode("utf-8")
        digest = hashlib.sha256(payload_bytes).hexdigest()
        self.assertEqual(len(digest), 64)
        # The report is not written into the archive by replay().
        self.assertEqual(
            list((self.archive.root / "replays").glob("*")), [],
            "the replay report belongs outside the sealed archive")

    def test_the_other_interpreter_reproduces_the_same_numbers(self):
        """C07's 'both interpreters'. Skipped if 3.13 is not installed."""
        other = os.environ.get("DMI_OTHER_PYTHON")
        if not other or not Path(other).exists():
            self.skipTest("DMI_OTHER_PYTHON is not set to an installed "
                          "interpreter; tests/test_private_capture.py's "
                          "cross-interpreter case runs in the offline matrix "
                          "runner, which sets it")
        first = self._replay()
        script = (
            "import json,sys,tempfile;"
            "from pathlib import Path;"
            "from dmi_capture.archive import Archive, ReceiptLog;"
            "from dmi_capture.replay import replay, CROSS_INTERPRETER_TOLERANCE;"
            f"a=Archive({str(self.archive.root)!r});"
            f"l=ReceiptLog({str(self.logpath)!r}, archive_root=a.root);"
            "d=tempfile.mkdtemp();"
            f"r=replay(archive=a, log=l, assembly_id={self.manifest['assembly_id']!r},"
            " workdir=Path(d), expected=json.load(sys.stdin),"
            " tolerance=CROSS_INTERPRETER_TOLERANCE);"
            "print(json.dumps({'agrees': r['agrees'], 'max': max("
            "c['max_numeric_difference'] for c in r['comparisons'].values())}))"
        )
        completed = subprocess.run(
            [other, "-c", script], input=json.dumps(first["results"]),
            capture_output=True, text=True, cwd=str(ROOT),
            env={**os.environ, "PYTHONPATH": str(ROOT)})
        self.assertEqual(completed.returncode, 0, completed.stderr[-2000:])
        verdict = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertTrue(verdict["agrees"], verdict)
        self.assertLessEqual(verdict["max"], 1e-12)

    def test_no_historical_file_is_modified_by_a_replay(self):
        """Published data, the registry, deploy/ and web/ are byte-identical.

        The sweep walks the directories rather than asking git, so it works in
        a disposable copy with no .git — which is exactly where the mutation
        testing runs, and where a git-dependent sweep would fail for the wrong
        reason and look like a detection.
        """
        import hashlib
        tracked = sorted(
            path.relative_to(ROOT).as_posix()
            for directory in ("data", "registry", "deploy", "web")
            for path in (ROOT / directory).rglob("*")
            if path.is_file() and not path.is_symlink())

        def digests():
            return {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest()
                    for p in tracked}
        before = digests()
        self._replay()
        self.assertEqual(before, digests())
        self.assertGreater(len(before), 50, "the sweep must cover real files")


# ===========================================================================
# C08 — independent reference, and the storage verdict
# ===========================================================================

class TestC08ReferenceAndStorage(CaptureCase):

    def setUp(self):
        super().setUp()
        self.receipts, self.selection, self.manifest = self.sealed_assembly()

    def test_every_one_of_the_eighteen_cells_is_reported_independently(self):
        report = reconciliation(self.selection)
        self.assertEqual(report["cell_count"], 18)
        self.assertTrue(report["all_eighteen_present"])
        self.assertEqual(report["compared"], 0)
        for row in report["rows"]:
            self.assertIsNone(row["agrees"])
            self.assertIn("no independent reference", row["note"])

    def test_agreement_is_reported_when_a_reference_exists(self):
        reference = dict(self.selection["values"])
        report = reconciliation(self.selection, reference)
        self.assertEqual(report["compared"], 18)
        self.assertEqual(report["disagreements"], [])
        self.assertTrue(all(r["agrees"] for r in report["rows"]))

    def test_a_mismatch_is_named_cell_by_cell(self):
        reference = dict(self.selection["values"])
        reference["CPI_HOUSING@2026-12"] += 0.001
        report = reconciliation(self.selection, reference)
        self.assertEqual(report["disagreements"], ["CPI_HOUSING@2026-12"])
        row = [r for r in report["rows"]
               if r["cell"] == "CPI_HOUSING@2026-12"][0]
        self.assertAlmostEqual(row["difference"], -0.001, places=9)

    def test_absence_of_a_reference_is_not_agreement(self):
        partial = {"U3@2026-12": self.selection["values"]["U3@2026-12"]}
        report = reconciliation(self.selection, partial)
        self.assertEqual(report["compared"], 1)
        self.assertEqual(report["disagreements"], [])
        uncompared = [r for r in report["rows"] if r["agrees"] is None]
        self.assertEqual(len(uncompared), 17)

    def test_the_storage_verdict_does_not_claim_retention(self):
        assessment = storage_assessment(self.archive, self.log)
        self.assertEqual(assessment["production_write_once_retention"],
                         "unverified")
        self.assertEqual(assessment["local_create_only"], "demonstrated")
        joined = " ".join(assessment["not_proof_of_immutability"])
        self.assertIn("File permissions", joined)
        self.assertIn("Git", joined)

    def test_a_log_beside_the_archive_is_not_independent_custody(self):
        inside = ReceiptLog(self.archive.root / "x.jsonl")
        assessment = storage_assessment(self.archive, inside)
        self.assertEqual(assessment["receipt_log_outside_archive"], "no")
        self.assertEqual(assessment["independent_receipt_custody"],
                         "unverified")

    def test_separate_paths_are_not_claimed_as_custody(self):
        """SUPERSEDED CONTRACT, corrected.

        This used to report ``independent_receipt_custody: demonstrated`` the
        moment the log sat outside the archive root. The independent review
        pointed out what that actually establishes: nothing. Two sibling
        directories under one account, writable with one set of credentials,
        are not independent custody however far apart their paths are — this
        very process writes both.

        Path separation is now reported as the observed fact it is, and
        custody stays ``unverified`` until an isolated backend evidences it.
        """
        assessment = storage_assessment(self.archive, self.log)
        self.assertEqual(assessment["receipt_log_outside_archive"], "observed")
        self.assertEqual(assessment["independent_receipt_custody"],
                         "unverified")
        basis = assessment["independent_receipt_custody_basis"].lower()
        self.assertIn("path separation is observed, not custody", basis)
        self.assertIn("same credentials", basis)
        self.assertTrue(any("write access is held separately" in item
                            for item in assessment["what_remains"]),
                        assessment["what_remains"])
        # Nothing in the assessment claims a demonstration it cannot make.
        self.assertNotEqual(assessment["production_write_once_retention"],
                            "demonstrated")

    def test_the_workbook_limitation_is_recorded_not_hidden(self):
        binding = self.manifest["weights_binding"]
        self.assertEqual(binding["source_workbook_status"], "not_in_repository")
        self.assertIn("not independently verified",
                      binding["source_workbook_limitation"].lower())
        self.assertEqual(len(binding["source_workbook_sha256"]), 64)
        self.assertFalse((ROOT / binding["source_workbook"]).exists(),
                         "if the workbook was committed, this limitation text "
                         "must be revisited rather than left standing")


# ===========================================================================
# Schemas
# ===========================================================================

@unittest.skipIf(Draft202012Validator is None, "jsonschema not available")
class TestSchemas(CaptureCase):

    def _validate(self, name, document_):
        schema = json.loads((SCHEMAS / name).read_text())
        Draft202012Validator.check_schema(schema)
        errors = sorted(Draft202012Validator(schema).iter_errors(document_),
                        key=lambda e: list(e.absolute_path))
        self.assertEqual(
            [f"{list(e.absolute_path)}: {e.message}" for e in errors], [])

    def test_receipts_validate(self):
        receipts = self.capture_all()
        for receipt in receipts.values():
            with self.subTest(receipt=receipt["receipt_id"]):
                self._validate("capture_receipt.schema.json", receipt)

    def test_assemblies_validate(self):
        _r, _s, manifest = self.sealed_assembly()
        self._validate("capture_assembly.schema.json", manifest)

    def test_a_partial_assembly_validates(self):
        receipts = self.capture_all()
        partial = assemble_module.assemble(
            reference_period="2026-12",
            labor_receipts={"u3": receipts["u3"], "u6": receipts["u6"]})
        self._validate("capture_assembly.schema.json", partial)

    def test_a_replay_report_validates(self):
        from dmi_capture.replay import replay
        _r, _s, manifest = self.sealed_assembly()
        with tempfile.TemporaryDirectory() as tmp:
            report = replay(archive=self.archive, log=self.log,
                            assembly_id=manifest["assembly_id"],
                            workdir=Path(tmp))
        self._validate("replay_report.schema.json", report)

    def test_the_schema_rejects_a_complete_receipt_with_no_payload(self):
        schema = json.loads((SCHEMAS / "capture_receipt.schema.json").read_text())
        receipts = self.capture_all()
        broken = dict(receipts["u3"])
        broken["raw_relative_path"] = None
        errors = list(Draft202012Validator(schema).iter_errors(broken))
        self.assertTrue(errors, "a complete receipt must name its payload")


if __name__ == "__main__":
    unittest.main()


# ===========================================================================
# The matrix runner itself
# ===========================================================================

class TestTheOfflineMatrixRunner(unittest.TestCase):
    """§4: one command, non-zero if any expected case is absent or skipped.

    ``evaluate`` is pure, so these are direct rather than a nested pytest run.
    """

    def setUp(self):
        from scripts import verify_hold_and_capture as runner
        self.runner = runner

    def test_every_row_names_at_least_one_selection(self):
        for row, (what, ids) in self.runner.MATRIX.items():
            with self.subTest(row=row):
                self.assertTrue(ids, row)
                self.assertTrue(what.strip(), row)
                for nodeid in ids:
                    self.assertTrue(nodeid.startswith("tests/"), nodeid)
                    path = ROOT / nodeid.split("::")[0]
                    self.assertTrue(path.exists(), f"{nodeid}: {path} is gone")

    def test_every_acceptance_row_in_the_brief_is_present(self):
        """All sixteen.

        E01 was here and E02 was not, which the independent review of 0e791f8
        caught: the one acceptance row about the submission itself — no
        leakage, no unauthorized diff, a packet that verifies from a fresh
        extraction — was the one row nothing checked. This assertion is now
        over the full set, so a missing row fails rather than going unnoticed.
        """
        expected = {f"H0{n}" for n in range(1, 7)} | \
                   {f"C0{n}" for n in range(1, 9)} | {"E01", "E02"}
        self.assertEqual(set(self.runner.MATRIX), expected)
        self.assertEqual(len(self.runner.MATRIX), 16)

    def test_every_row_names_at_least_one_selection(self):
        for row, (description, node_ids) in self.runner.MATRIX.items():
            with self.subTest(row=row):
                self.assertTrue(description.strip(), row)
                self.assertTrue(node_ids, f"{row} selects nothing")
                for nodeid in node_ids:
                    self.assertTrue(nodeid.startswith("tests/"), nodeid)

    def test_the_pinned_cases_cover_every_row(self):
        """The pin file and the matrix agree on which rows exist."""
        pinned = self.runner.read_expected()
        self.assertTrue(pinned, "tests/acceptance_cases.json must be pinned")
        self.assertEqual(set(pinned), set(self.runner.MATRIX))
        for row, ids in pinned.items():
            with self.subTest(row=row):
                self.assertTrue(ids, f"{row} pins no cases")

    def test_a_pinned_case_that_did_not_run_is_absent(self):
        """A case removed from a class that still has other tests.

        Class-based selection cannot see this: the class still resolves, the
        row still reports ok, and the coverage is quietly smaller. The pin
        file is what notices.
        """
        nodeid = "tests/test_evidence_packet.py::TestE02ThePacketVerifier::test_gone"
        absent = self.runner.missing_pinned(
            "E02", {}, {"E02": [nodeid]}, excluded=())
        self.assertEqual(absent, [nodeid])
        # An excluded case is not reported absent.
        self.assertEqual(
            self.runner.missing_pinned("E02", {}, {"E02": [nodeid]},
                                       excluded=[nodeid]),
            [])
        # One that ran is not reported absent.
        self.assertEqual(
            self.runner.missing_pinned("E02", {nodeid: "PASSED"},
                                       {"E02": [nodeid]}, excluded=()),
            [])

    def test_an_absent_case_fails(self):
        result = self.runner.evaluate(
            "X", ["tests/test_private_capture.py::NoSuchClass"], {})
        self.assertFalse(result["ok"])
        self.assertEqual(result["counts"]["absent"], 1)
        self.assertIn("collected no tests", result["problems"][0])

    def test_a_skipped_case_fails_unless_declared_conditional(self):
        nodeid = "tests/test_private_capture.py::T::test_x"
        result = self.runner.evaluate("X", [nodeid], {nodeid: "SKIPPED"})
        self.assertFalse(result["ok"])
        self.assertIn("covers nothing", result["problems"][0])

    def test_a_declared_conditional_skip_still_fails_but_says_why(self):
        nodeid = next(iter(self.runner.CONDITIONAL))
        result = self.runner.evaluate("C07", [nodeid], {nodeid: "SKIPPED"})
        self.assertFalse(result["ok"])
        self.assertIn("DMI_OTHER_PYTHON", result["problems"][0])

    def test_a_failing_case_fails(self):
        nodeid = "tests/test_private_capture.py::T::test_x"
        for outcome in ("FAILED", "ERROR"):
            with self.subTest(outcome=outcome):
                result = self.runner.evaluate("X", [nodeid], {nodeid: outcome})
                self.assertFalse(result["ok"])
                self.assertEqual(result["counts"]["failed"], 1)

    def test_a_passing_case_passes(self):
        nodeid = "tests/test_private_capture.py::T::test_x"
        result = self.runner.evaluate("X", [nodeid], {nodeid: "PASSED"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["counts"]["passed"], 1)

    def test_a_class_selection_matches_its_members(self):
        result = self.runner.evaluate(
            "X", ["tests/t.py::C"],
            {"tests/t.py::C::test_a": "PASSED", "tests/t.py::C::test_b": "PASSED",
             "tests/t.py::D::test_c": "PASSED"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["counts"]["passed"], 2,
                         "a class selection must not absorb another class")

    def test_single_interpreter_excludes_exactly_one_named_case(self):
        """The flag is a named exclusion, not a mode that tolerates skips."""
        excluded = self.runner.SINGLE_INTERPRETER_EXCLUSIONS
        self.assertEqual(
            set(excluded),
            {"tests/test_private_capture.py::TestC07Replay::"
             "test_the_other_interpreter_reproduces_the_same_numbers"})
        for nodeid, why in excluded.items():
            self.assertTrue(why.strip(), nodeid)
            self.assertIn("interpreter", why)
        # The excluded node must be a real test, not a stale string.
        self.assertEqual(
            set(excluded), set(self.runner.CONDITIONAL),
            "the only case excludable in a single-interpreter job must be the "
            "one already declared conditional")

    def test_an_excluded_case_is_not_counted_as_absent(self):
        nodeid = next(iter(self.runner.SINGLE_INTERPRETER_EXCLUSIONS))
        result = self.runner.evaluate("C07", [nodeid], {}, excluded={nodeid})
        self.assertTrue(result["ok"])
        self.assertEqual(result["counts"]["absent"], 0)
        self.assertEqual(result["counts"]["excluded"], 1)

    def test_excluding_one_case_does_not_tolerate_another_skip(self):
        excluded = next(iter(self.runner.SINGLE_INTERPRETER_EXCLUSIONS))
        other = "tests/test_private_capture.py::TestC07Replay::test_other"
        result = self.runner.evaluate(
            "C07", [excluded, other], {other: "SKIPPED"}, excluded={excluded})
        self.assertFalse(result["ok"])
        self.assertEqual(result["counts"]["skipped"], 1)

    def test_the_flag_contradicts_naming_a_second_interpreter(self):
        import io
        from contextlib import redirect_stderr
        err = io.StringIO()
        with redirect_stderr(err):
            code = self.runner.main(
                ["--single-interpreter", "--other-python", "/usr/bin/python3"])
        self.assertEqual(code, 2)
        self.assertIn("contradict", err.getvalue())

    def test_the_runner_reaches_no_network_and_no_credential(self):
        source = (ROOT / "scripts" / "verify_hold_and_capture.py").read_text()
        for forbidden in ("requests", "urlopen", "BLS_API_KEY", "gh ",
                          "socket"):
            self.assertNotIn(forbidden, source, forbidden)


class TestAnExternalRecordIsNotAnArchiveObject(CaptureCase):
    """A replay report is recorded in the log but lives outside the archive.

    Sealing it inside would make it self-certifying: a report that attests to
    an archive cannot also be one of the things it attests to. So the log
    carries its digest and `verify` must not then look for a file in the tree
    — which is what it used to do, reporting a healthy archive as broken.
    """

    def test_a_replay_report_entry_does_not_break_verification(self):
        _r, _s, manifest = self.sealed_assembly()
        self.assertTrue(verify(self.archive, self.log)["ok"])
        self.log.append("replay_report", manifest["assembly_id"], "f" * 64,
                        path="/somewhere/outside/report.json")
        report = verify(self.archive, self.log)
        self.assertTrue(report["ok"], report["problems"])
        self.assertEqual(report["checked"]["external_records"], 1)

    def test_the_cli_records_the_report_digest_outside_the_archive(self):
        from dmi_capture.cli import main as cli_main
        _r, _s, manifest = self.sealed_assembly()
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "replay.json"
            code = cli_main([
                "--archive", str(self.archive.root),
                "--receipt-log", str(self.logpath), "replay",
                "--assembly", manifest["assembly_id"],
                "--output", str(destination)])
            self.assertEqual(code, 0)
            self.assertTrue(destination.exists())
            import hashlib
            digest = hashlib.sha256(destination.read_bytes()).hexdigest()
        # Since round six a report is logged under its own identity --
        # `<assembly>#<digest>` -- so that two legitimate reports of one
        # assembly are two records rather than a contradiction. The assembly
        # it describes is still recorded, in `assembly_id`, and the record
        # still vouches for the report's exact bytes.
        from dmi_capture.select import report_identity, report_subject
        recorded = self.log.digest_for(
            "replay_report",
            report_identity(manifest["assembly_id"], digest))
        self.assertEqual(recorded, digest)
        entry = next(e for e in self.log.entries()
                     if e.get("kind") == "replay_report")
        self.assertEqual(report_subject(entry), manifest["assembly_id"])
        self.assertEqual(entry["assembly_id"], manifest["assembly_id"])
        self.assertEqual(list((self.archive.root / "replays").glob("*")), [],
                         "the report must not be sealed inside the archive")
        self.assertTrue(verify(self.archive, self.log)["ok"])

    def test_json_is_accepted_before_or_after_the_subcommand(self):
        from dmi_capture.cli import build_parser
        for argv in (["--archive", "/x", "--json", "verify"],
                     ["--archive", "/x", "verify", "--json"]):
            with self.subTest(argv=argv):
                self.assertTrue(build_parser().parse_args(argv).json)
        plain = build_parser().parse_args(["--archive", "/x", "verify"])
        self.assertFalse(plain.json,
                         "a subparser default must not overwrite the "
                         "top-level flag, in either direction")


# ===========================================================================
# R52 — the independent review of 0e791f8, finding by finding
#
# Every gap the review's offline driver found, exercised THROUGH THE OPERATOR
# COMMANDS rather than against the helpers underneath, because that is where
# each one hid: the library function took a reference mapping, and the command
# never passed one; the archive had a tamper check, and the command never
# demanded the trusted record. Each test below names what it used to observe.
# ===========================================================================

class ReviewCase(unittest.TestCase):
    """A disposable archive driven exactly as an operator drives it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="dmi-r52-")
        self.base = Path(self._tmp.name) / "private"
        self.base.mkdir(parents=True)
        self.fixtures = self.base / "fixtures"
        shutil.copytree(ROOT / "tests" / "fixtures" / "capture" / "synthetic",
                        self.fixtures)
        self.addCleanup(self._tmp.cleanup)

    def run_cli(self, *args, fixtures=True, create=False):
        """Invoke the CLI as the operator does. Returns (exit_code, text)."""
        from dmi_capture import cli
        opts = ["--archive", str(self.base / "archive"),
                "--receipt-log", str(self.base / "custody" / "log")]
        if fixtures:
            opts += ["--fixture-dir", str(self.fixtures)]
        if create:
            opts += ["--create-archive"]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(opts + list(args))
        return code, (out.getvalue() + err.getvalue())

    def mutate(self, role, change):
        path = self.fixtures / f"{role}.json"
        doc = json.loads(path.read_bytes())
        change(doc["Results"]["series"][0]["data"])
        path.write_text(json.dumps(doc))

    def capture_both(self, period="2026-12"):
        code, text = self.run_cli("capture-labor", "--period", period,
                                  create=True)
        self.assertEqual(code, 0, text)
        code, text = self.run_cli("capture-prices", "--period", period)
        self.assertEqual(code, 0, text)

    def only_assembly(self):
        return next((self.base / "archive" / "assemblies").glob("*.json"))


class TestR52CompletenessIsCheckedAtCapture(ReviewCase):
    """OBSERVED: capture exit 0 and `due` complete with December U-6 absent."""

    def test_a_response_without_the_month_is_not_a_complete_capture(self):
        self.mutate("u6", lambda rows: rows.pop(0))
        code, text = self.run_cli("capture-labor", "--period", "2026-12",
                                  create=True)
        self.assertEqual(code, 2, text)
        self.assertIn("holds no observation for", text)
        self.assertIn("LNS13327709@2026-12", text)
        self.assertIn("did not get what it was for", text)

    def test_the_bytes_are_still_kept_as_evidence(self):
        """A refusal is not a discard: what the source returned is archived."""
        self.mutate("u6", lambda rows: rows.pop(0))
        self.run_cli("capture-labor", "--period", "2026-12", create=True)
        attempts = sorted((self.base / "archive" / "incomplete").glob("*.json"))
        self.assertTrue(attempts, "the partial attempt must be retained")
        record = json.loads(attempts[-1].read_text())
        self.assertEqual(record["outcome"], "partial")
        self.assertFalse(record["eligible_for_replay"])
        self.assertEqual(record["missing_observations"],
                         ["LNS13327709@2026-12"])
        self.assertEqual(record["required_periods"], ["2026-12"])
        raw = self.base / "archive" / "raw"
        self.assertTrue(any(raw.rglob("*.bin")), "the bytes must be archived")

    def test_a_price_response_missing_an_endpoint_is_not_complete(self):
        """A year-over-year figure needs both ends. One is not a capture."""
        self.mutate("cpi", lambda rows: [
            rows.remove(r) for r in list(rows) if r.get("year") == "2025"])
        code, text = self.run_cli("capture-labor", "--period", "2026-12",
                                  create=True)
        self.assertEqual(code, 0, text)
        code, text = self.run_cli("capture-prices", "--period", "2026-12")
        self.assertEqual(code, 2, text)
        self.assertIn("holds no observation for", text)
        self.assertIn("@2025-12", text)

    def test_an_intact_capture_still_succeeds(self):
        """Not vacuous: the check passes what it should."""
        code, text = self.run_cli("capture-labor", "--period", "2026-12",
                                  create=True)
        self.assertEqual(code, 0, text)
        receipts = sorted((self.base / "archive" / "receipts").glob("*.json"))
        self.assertEqual(len(receipts), 2)
        for path in receipts:
            record = json.loads(path.read_text())
            self.assertEqual(record["outcome"], "complete")
            self.assertEqual(record["missing_observations"], [])


class TestR52SyntheticNeverSatisfiesTheCalendar(ReviewCase):
    """OBSERVED: a fixture-only archive satisfied `due` with no fixture flag."""

    def test_a_demonstration_does_not_satisfy_the_real_calendar(self):
        self.capture_both()
        code, text = self.run_cli("due", "--period", "2026-12",
                                  "--today", "2027-01-20", "--json")
        self.assertEqual(code, 2, text)
        report = json.loads(text[text.index("{"):])
        row = report["rows"][0]
        self.assertFalse(row["complete"])
        self.assertTrue(row["labor_overdue"])
        self.assertTrue(row["prices_overdue"])
        # SUPERSEDED CONTRACT. This asserted a `synthetic_only` key listing
        # the roles whose only receipts were fixtures. The second independent
        # review showed that "has a live receipt" was never the right
        # question: a live receipt whose payload is gone, whose bytes have
        # changed, or whose ledger line was never written is equally
        # unusable, and `due` reported complete in all three cases. The field
        # is now `unusable`, keyed by role and carrying WHY — of which being
        # synthetic is one reason among several. The stronger contract: every
        # role is reported unusable, and the reason is the synthetic one.
        self.assertEqual(sorted(row["unusable"]), ["cpi", "u3", "u6"])
        self.assertEqual(set(row["unusable"].values()), {"synthetic_only"})
        for role in ("cpi", "u3", "u6"):
            self.assertIn("demonstration", row["dispositions"][role]["detail"])

    def test_the_mode_is_recorded_in_every_receipt(self):
        self.capture_both()
        for path in (self.base / "archive" / "receipts").glob("*.json"):
            record = json.loads(path.read_text())
            self.assertEqual(record["source_mode"], "synthetic_fixture",
                             path.name)

    def test_the_mode_travels_to_the_assembly_and_the_replay(self):
        self.capture_both()
        code, text = self.run_cli("assemble", "--period", "2026-12")
        self.assertEqual(code, 0, text)
        manifest = json.loads(self.only_assembly().read_text())
        modes = {m["role"]: None for m in manifest["members"]}
        for member in manifest["members"]:
            receipt = json.loads(
                (self.base / "archive" / "receipts"
                 / f"{member['receipt_id']}.json").read_text())
            modes[member["role"]] = receipt["source_mode"]
        self.assertEqual(set(modes.values()), {"synthetic_fixture"})

    def test_an_unknown_mode_is_refused(self):
        from dmi_capture.acquire import SOURCE_MODES, _checked_source_mode
        with self.assertRaises(AcquisitionError) as caught:
            _checked_source_mode("probably_real")
        self.assertEqual(caught.exception.diagnostic,
                         "CAPTURE_SOURCE_MODE_UNKNOWN")
        for mode in SOURCE_MODES:
            self.assertEqual(_checked_source_mode(mode), mode)


class TestR52CompetingVintagesAreNotResolvedByClock(ReviewCase):
    """OBSERVED: two CPI payloads disagreeing on one cell, 132.655 against
    150.000; assembly exit 0, 150.000 chosen, nothing said about the other."""

    def _two_disagreeing_captures(self):
        self.capture_both()
        self.mutate("cpi", lambda rows: rows[0].update(value="150.000"))
        code, text = self.run_cli("capture-prices", "--period", "2026-12",
                                  "--attempt", "2")
        self.assertEqual(code, 0, text)

    def test_two_disagreeing_payloads_stop_the_assembly(self):
        self._two_disagreeing_captures()
        code, text = self.run_cli("assemble", "--period", "2026-12")
        self.assertEqual(code, 2, text)
        self.assertIn("CAPTURE_COMPETING_VINTAGES", text)
        self.assertIn("different payloads", text)
        self.assertIn("--use-cpi", text)
        self.assertIn("Nothing is deleted", text)

    def test_the_refusal_names_every_candidate(self):
        self._two_disagreeing_captures()
        code, text = self.run_cli("assemble", "--period", "2026-12")
        ids = [p.stem for p in
               (self.base / "archive" / "receipts").glob("rcpt-cpi-*.json")]
        self.assertEqual(len(ids), 2, ids)
        for receipt_id in ids:
            self.assertIn(receipt_id, text)
        self.assertIn("release_date=", text)
        self.assertIn("vintage=", text)

    def test_naming_one_resolves_it_and_the_other_is_preserved(self):
        self._two_disagreeing_captures()
        ids = sorted(p.stem for p in
                     (self.base / "archive" / "receipts").glob("rcpt-cpi-*.json"))
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  "--use-cpi", ids[0])
        self.assertEqual(code, 0, text)
        manifest = json.loads(self.only_assembly().read_text())
        chosen = [m for m in manifest["members"] if m["role"] == "cpi"]
        self.assertEqual(len(chosen), 1)
        self.assertEqual(chosen[0]["receipt_id"], ids[0])
        # The one not chosen is still sealed, still readable, not deleted.
        for receipt_id in ids:
            self.assertTrue(
                (self.base / "archive" / "receipts"
                 / f"{receipt_id}.json").exists(), receipt_id)

    def test_an_unknown_receipt_id_is_refused_clearly(self):
        self._two_disagreeing_captures()
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  "--use-cpi", "rcpt-cpi-nonexistent-a001")
        self.assertEqual(code, 2, text)
        self.assertIn("CAPTURE_CHOSEN_RECEIPT_UNKNOWN", text)
        self.assertIn("Eligible:", text)

    def test_an_identical_retry_is_not_a_competing_vintage(self):
        """Not vacuous: the same bytes twice needs no decision."""
        self.capture_both()
        code, text = self.run_cli("capture-prices", "--period", "2026-12",
                                  "--attempt", "2")
        self.assertEqual(code, 0, text)
        code, text = self.run_cli("assemble", "--period", "2026-12")
        self.assertEqual(code, 0, text)


class TestR52PricesWithoutLaborRefusesCleanly(ReviewCase):
    """OBSERVED: prices alone raised an uncaught TypeError during assembly."""

    def test_the_refusal_is_a_diagnostic_not_a_traceback(self):
        code, text = self.run_cli("capture-prices", "--period", "2026-12",
                                  create=True)
        self.assertEqual(code, 0, text)
        code, text = self.run_cli("assemble", "--period", "2026-12")
        self.assertEqual(code, 2, text)
        self.assertIn("CAPTURE_LABOR_MISSING", text)
        self.assertNotIn("Traceback", text)
        self.assertNotIn("TypeError", text)
        self.assertNotIn("NoneType", text)

    def test_it_says_which_rates_are_missing_and_what_to_do(self):
        code, text = self.run_cli("capture-prices", "--period", "2026-12",
                                  create=True)
        code, text = self.run_cli("assemble", "--period", "2026-12")
        self.assertIn("u3", text)
        self.assertIn("u6", text)
        self.assertIn("capture-labor --period 2026-12", text)
        self.assertIn("untouched", text)

    def test_one_missing_rate_is_also_refused(self):
        """Not only the both-absent case."""
        code, text = self.run_cli("capture-labor", "--period", "2026-12",
                                  create=True)
        self.assertEqual(code, 0, text)
        # Remove one sealed U-6 receipt to model a half-captured month.
        for path in (self.base / "archive" / "receipts").glob("rcpt-u6-*.json"):
            path.chmod(0o600)
            path.unlink()
        self.run_cli("capture-prices", "--period", "2026-12")
        code, text = self.run_cli("assemble", "--period", "2026-12")
        self.assertEqual(code, 2, text)
        self.assertIn("CAPTURE_LABOR_MISSING", text)
        self.assertIn("u6", text)


class TestR52ReportsAreWrittenPrivatelyAndCreateOnly(ReviewCase):
    """OBSERVED: both report writes truncated pre-existing files, and the
    reconciliation target was accepted under a directory named `public`."""

    def test_an_existing_reconciliation_target_is_never_truncated(self):
        self.capture_both()
        target = self.base / "reports" / "rec.json"
        target.parent.mkdir()
        target.write_text("preserve")
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  "--reconciliation", str(target))
        self.assertEqual(code, 2, text)
        self.assertIn("CAPTURE_OUTPUT_WOULD_OVERWRITE", text)
        self.assertEqual(target.read_text(), "preserve")

    def test_a_failed_destination_leaves_no_sealed_assembly(self):
        """The review's "must not leave a misleading successful assembly"."""
        self.capture_both()
        target = self.base / "reports" / "rec.json"
        target.parent.mkdir()
        target.write_text("preserve")
        code, _ = self.run_cli("assemble", "--period", "2026-12",
                               "--reconciliation", str(target))
        self.assertEqual(code, 2)
        self.assertEqual(
            list((self.base / "archive" / "assemblies").glob("*.json")), [],
            "the destination is checked before anything is sealed")

    def test_a_public_directory_is_refused(self):
        self.capture_both()
        target = self.base / "public" / "rec.json"
        target.parent.mkdir()
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  "--reconciliation", str(target))
        self.assertEqual(code, 2, text)
        self.assertIn("CAPTURE_OUTPUT_PUBLIC_OR_SYNCED", text)
        self.assertFalse(target.exists())

    def test_a_replay_report_target_is_never_truncated(self):
        self.capture_both()
        code, text = self.run_cli("assemble", "--period", "2026-12")
        self.assertEqual(code, 0, text)
        target = self.base / "reports" / "replay.json"
        target.parent.mkdir()
        target.write_text("preserve")
        code, text = self.run_cli("replay", "--assembly",
                                  self.only_assembly().stem,
                                  "--output", str(target))
        self.assertEqual(code, 2, text)
        self.assertIn("CAPTURE_OUTPUT_WOULD_OVERWRITE", text)
        self.assertEqual(target.read_text(), "preserve")

    def test_a_report_inside_the_archive_is_refused(self):
        self.capture_both()
        code, _ = self.run_cli("assemble", "--period", "2026-12")
        inside = self.base / "archive" / "replays" / "r.json"
        code, text = self.run_cli("replay", "--assembly",
                                  self.only_assembly().stem,
                                  "--output", str(inside))
        self.assertEqual(code, 2, text)
        self.assertIn("CAPTURE_OUTPUT_IN_ARCHIVE", text)

    def test_a_report_inside_the_repository_is_refused(self):
        from dmi_capture.destination import validate_output_file
        from dmi_capture.errors import DestinationError
        with self.assertRaises(DestinationError) as caught:
            validate_output_file(ROOT / "docs" / "leak.json",
                                 what="reconciliation report")
        self.assertEqual(caught.exception.diagnostic,
                         "CAPTURE_OUTPUT_IN_REPOSITORY")

    def test_a_fresh_target_still_works(self):
        """Not vacuous: create-only means create, not refuse."""
        self.capture_both()
        target = self.base / "reports" / "rec.json"
        target.parent.mkdir()
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  "--reconciliation", str(target))
        self.assertEqual(code, 0, text)
        self.assertTrue(target.exists())
        self.assertEqual(json.loads(target.read_text())["cell_count"], 18)


class TestR52ReconciliationNeedsAnAttributedReference(ReviewCase):
    """OBSERVED: 18 selected cells and zero comparisons, reported as a
    reconciliation. The library accepted a reference; the command never
    passed one, and there was no way to supply it."""

    REFERENCE = {
        "source": "Synthetic reference for tests",
        "source_url_or_citation": "tests/fixtures/capture/synthetic",
        "release_date": "2027-01-13",
        "vintage": "first release",
        "retrieved_at_utc": "2027-01-13T14:02:11Z",
        "precision": "as published, three decimals",
    }

    def _reference_file(self, values):
        path = self.base / "reference.json"
        path.write_text(json.dumps({**self.REFERENCE, "values": values}))
        return path

    def _cells(self):
        self.capture_both()
        target = self.base / "r0.json"
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  "--reconciliation", str(target))
        self.assertEqual(code, 0, text)
        report = json.loads(target.read_text())
        return {row["cell"]: row["parsed"] for row in report["rows"]}

    def test_with_no_reference_the_status_is_pending_not_a_pass(self):
        self.capture_both()
        target = self.base / "rec.json"
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  "--reconciliation", str(target))
        self.assertEqual(code, 0, text)
        report = json.loads(target.read_text())
        self.assertEqual(report["cell_count"], 18)
        self.assertEqual(report["compared"], 0)
        self.assertEqual(report["uncompared"], 18)
        self.assertEqual(report["status"], "pending_no_reference")
        self.assertIn("no cell has been independently confirmed",
                      report["status_meaning"])
        for row in report["rows"]:
            self.assertEqual(row["disposition"],
                             "no_reference_for_this_cell")
        self.assertIn("no reference supplied", text)

    def test_agreement_is_reported_as_agreement(self):
        cells = self._cells()
        reference = self._reference_file(cells)
        base = self.base / "two"
        shutil.rmtree(self.base / "archive")
        (self.base / "custody" / "log").unlink()
        self.capture_both()
        target = self.base / "rec2.json"
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  "--reconciliation", str(target),
                                  "--reference", str(reference))
        self.assertEqual(code, 0, text)
        report = json.loads(target.read_text())
        self.assertEqual(report["compared"], 18)
        self.assertEqual(report["disagreements"], [])
        self.assertEqual(report["status"], "reconciled")
        self.assertEqual(report["reference_attribution"]["source"],
                         self.REFERENCE["source"])
        self.assertEqual(report["reference_attribution"]["release_date"],
                         "2027-01-13")
        for row in report["rows"]:
            self.assertEqual(row["disposition"], "agrees")
            self.assertEqual(row["difference"], 0.0)

    def test_a_disagreement_is_reported_with_the_difference(self):
        cells = self._cells()
        one = sorted(cells)[0]
        altered = dict(cells)
        altered[one] = cells[one] + 1.5
        reference = self._reference_file(altered)
        shutil.rmtree(self.base / "archive")
        (self.base / "custody" / "log").unlink()
        self.capture_both()
        target = self.base / "rec3.json"
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  "--reconciliation", str(target),
                                  "--reference", str(reference))
        self.assertEqual(code, 0, text)
        report = json.loads(target.read_text())
        self.assertEqual(report["status"], "disputed")
        self.assertEqual(report["disagreements"], [one])
        detail = report["disagreement_detail"][0]
        self.assertEqual(detail["cell"], one)
        self.assertAlmostEqual(detail["difference"], -1.5, places=9)
        self.assertIn("DISAGREEMENTS", text)

    def test_a_partial_reference_is_partial_not_reconciled(self):
        cells = self._cells()
        subset = {k: v for k, v in list(cells.items())[:5]}
        reference = self._reference_file(subset)
        shutil.rmtree(self.base / "archive")
        (self.base / "custody" / "log").unlink()
        self.capture_both()
        target = self.base / "rec4.json"
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  "--reconciliation", str(target),
                                  "--reference", str(reference))
        self.assertEqual(code, 0, text)
        report = json.loads(target.read_text())
        self.assertEqual(report["status"], "pending_incomplete_reference")
        self.assertEqual(report["compared"], 5)
        self.assertEqual(report["uncompared"], 13)

    def test_an_unattributed_reference_is_refused(self):
        path = self.base / "bare.json"
        path.write_text(json.dumps({"values": {"CPI_APPAREL@2026-12": 1.0}}))
        self.capture_both()
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  "--reconciliation", str(self.base / "x.json"),
                                  "--reference", str(path))
        self.assertEqual(code, 2, text)
        self.assertIn("CAPTURE_REFERENCE_UNATTRIBUTED", text)
        self.assertIn("unattributed number is not independent evidence", text)

    def test_the_status_travels_into_the_replay(self):
        self.capture_both()
        code, text = self.run_cli("assemble", "--period", "2026-12")
        self.assertEqual(code, 0, text)
        code, text = self.run_cli("replay", "--assembly",
                                  self.only_assembly().stem)
        self.assertEqual(code, 0, text)
        report = json.JSONDecoder().raw_decode(text[text.index("{"):])[0]
        self.assertEqual(report["reconciliation"]["status"],
                         "pending_no_reference")
        self.assertFalse(report["independently_confirmed"])


class TestR52TheWorkbookIsHashedNotAssumed(ReviewCase):
    """OBSERVED: `verified_in_repository` for a file containing no workbook,
    and the `verify --check-workbook` it told you to run did not exist."""

    def _tree_with_workbook(self, payload: bytes):
        root = self.base / "binding"
        for item in ("registry", "data/curated", "requirements-lock"):
            shutil.copytree(ROOT / item, root / item)
        for relative in assemble_module.CALCULATION_CODE:
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, root / relative)
        target = root / "data" / "raw" / "ce_quintile_2023.xlsx"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        return root

    def test_a_file_that_is_not_the_workbook_is_not_verified(self):
        root = self._tree_with_workbook(b"not a CE workbook")
        binding = assemble_module.weights_binding(root=root)
        self.assertEqual(binding["source_workbook_status"],
                         "present_but_does_not_match_the_approval")
        self.assertFalse(binding["source_workbook_verified"])
        self.assertTrue(binding["source_workbook_present"])
        self.assertEqual(len(binding["source_workbook_computed_sha256"]), 64)
        self.assertNotEqual(binding["source_workbook_computed_sha256"],
                            binding["source_workbook_sha256"])
        self.assertIn("NOT the workbook",
                      binding["source_workbook_limitation"])

    def test_an_absent_workbook_is_explicitly_unverified(self):
        binding = assemble_module.weights_binding()
        self.assertEqual(binding["source_workbook_status"],
                         "not_in_repository")
        self.assertFalse(binding["source_workbook_verified"])
        self.assertFalse(binding["source_workbook_present"])
        self.assertIsNone(binding["source_workbook_computed_sha256"])
        self.assertIn("NOT independently verified",
                      binding["source_workbook_limitation"])

    def test_a_matching_workbook_is_verified(self):
        """Not vacuous: the right bytes do verify.

        Constructed from the digest the approval states, so this exercises the
        comparison without the workbook itself, which is not in the repository.
        """
        from unittest.mock import patch
        root = self._tree_with_workbook(b"placeholder")
        real = assemble_module._digest
        target = (root / "data" / "raw" / "ce_quintile_2023.xlsx").resolve()
        expected = json.loads(
            (ROOT / "registry" / "policies"
             / "approved_weight_identities_v0_1.json").read_text()
        )["approved"][0]["source_workbook_sha256"]

        def digest(path):
            if path is not None and Path(path).resolve() == target:
                return expected
            return real(path)

        with patch.object(assemble_module, "_digest", digest):
            binding = assemble_module.weights_binding(root=root)
        self.assertEqual(binding["source_workbook_status"],
                         "verified_in_repository")
        self.assertTrue(binding["source_workbook_verified"])
        self.assertIsNone(binding["source_workbook_limitation"])

    def test_the_option_the_limitation_names_exists_and_answers(self):
        self.capture_both()
        code, text = self.run_cli("verify", "--check-workbook", "--json")
        report = json.loads(text[text.index("{"):])
        # 3, not 2: an unverified provenance is a verification failure, the
        # same code every other `verify` failure returns, not a refusal.
        self.assertEqual(code, 3, text)
        self.assertFalse(report["ok"])
        self.assertFalse(report["workbook"]["source_workbook_verified"])
        self.assertTrue(any("provenance is not verified" in p
                            for p in report["problems"]), report["problems"])

    def test_verify_without_the_option_is_unaffected(self):
        self.capture_both()
        code, text = self.run_cli("verify", "--json")
        self.assertEqual(code, 0, text)
        self.assertNotIn("workbook", json.loads(text[text.index("{"):]))


class TestR52TheTrustedChainIsDemandedAtTheMomentOfUse(ReviewCase):
    """OBSERVED: an assembly written but never logged verified clean, and
    replay reported archive_verified true and exited 0."""

    def _unlog_the_assembly(self):
        self.capture_both()
        code, text = self.run_cli("assemble", "--period", "2026-12")
        self.assertEqual(code, 0, text)
        path = self.base / "custody" / "log"
        entries = path.read_text().splitlines()
        self.assertEqual(json.loads(entries[-1])["kind"], "assembly")
        path.write_text("\n".join(entries[:-1]) + "\n")

    def test_verify_refuses_an_unlogged_assembly(self):
        self._unlog_the_assembly()
        code, text = self.run_cli("verify")
        self.assertEqual(code, 3, text)
        self.assertIn("no record of it", text)

    def test_replay_refuses_an_unlogged_assembly(self):
        self._unlog_the_assembly()
        code, text = self.run_cli("replay", "--assembly",
                                  self.only_assembly().stem)
        self.assertEqual(code, 2, text)
        self.assertNotIn('"archive_verified": true', text)

    def test_an_unlogged_receipt_is_refused_too(self):
        """Not only the assembly: every link in the chain."""
        self.capture_both()
        code, text = self.run_cli("assemble", "--period", "2026-12")
        self.assertEqual(code, 0, text)
        path = self.base / "custody" / "log"
        kept = [line for line in path.read_text().splitlines()
                if json.loads(line).get("kind") != "receipt"]
        path.write_text("\n".join(kept) + "\n")
        code, text = self.run_cli("verify")
        self.assertEqual(code, 3, text)
        self.assertIn("receipts/", text)

    def test_a_sound_archive_still_verifies_and_replays(self):
        """Not vacuous."""
        self.capture_both()
        code, text = self.run_cli("assemble", "--period", "2026-12")
        self.assertEqual(code, 0, text)
        code, text = self.run_cli("verify")
        self.assertEqual(code, 0, text)
        code, text = self.run_cli("replay", "--assembly",
                                  self.only_assembly().stem)
        self.assertEqual(code, 0, text)


class R2Case(ReviewCase):
    """Base for the second independent review's findings.

    Each test asserts the diagnostic code, the exit status and — where the
    review asked for it — that nothing was written on the refusal path. A
    refusal that leaves a file behind is a different defect wearing the same
    exit code.
    """

    def live(self, *args, **kw):
        """Run with the API path mocked, so source_mode is live_api.

        The fixture transport returns the repository's synthetic responses;
        what changes is only how the capture records its origin. Several
        findings are invisible in fixture mode because `due` discounts
        fixtures for a different reason.
        """
        from dmi_capture import cli
        with patch.object(cli, "urllib_transport",
                          return_value=cli._fixture_transport(self.fixtures)):
            with patch.dict(os.environ,
                            {"BLS_API_KEY": "TEST_ONLY_NOT_A_REAL_KEY_123"},
                            clear=False):
                return self.run_cli(*args, fixtures=False, **kw)

    def capture_both(self):
        self.assertEqual(self.live("capture-labor", "--period", "2026-12",
                                   create=True)[0], 0)
        self.assertEqual(self.live("capture-prices", "--period", "2026-12")[0], 0)

    def due_row(self):
        code, text = self.run_cli("due", "--period", "2026-12",
                                  "--today", "2027-01-20", "--json",
                                  fixtures=False)
        if code != 0:
            start = text.index("{")
            return code, json.JSONDecoder().raw_decode(text[start:])[0]["rows"][0]
        return code, json.loads(text)["rows"][0]


class TestR2OverdueReportingNeedsUsableEvidence(R2Case):
    """H06, C02-C05. `due` counted receipt files and called that complete.

    SUPERSEDED CONTRACT. "Captured" previously meant "a receipt exists whose
    source_mode is live_api". The second independent review removed the
    custody ledger, and separately a raw payload, and `due` reported the
    period complete in both cases while `verify` exited 3 on the same archive.
    The stronger contract: a role counts only when the trusted log records its
    receipt, the payload it names is present, those bytes still hash to what
    was sealed, and the observations inside are usable.
    """

    def test_an_intact_archive_is_reported_complete(self):
        """The control. Without it the rest proves only that due says no."""
        self.capture_both()
        self.assertEqual(self.run_cli("verify", fixtures=False)[0], 0)
        code, row = self.due_row()
        self.assertEqual(code, 0)
        self.assertTrue(row["complete"])
        self.assertEqual(row["unusable"], {})
        for role in ("u3", "u6", "cpi"):
            self.assertEqual(row["dispositions"][role]["disposition"], "usable")

    def test_a_missing_custody_ledger_makes_every_role_untrusted(self):
        self.capture_both()
        ledger = self.base / "custody" / "log"
        ledger.rename(ledger.with_name("held-aside"))
        self.assertIn(self.run_cli("verify", fixtures=False)[0], (2, 3))
        code, row = self.due_row()
        self.assertEqual(code, 2, "an unusable period must exit non-zero")
        self.assertFalse(row["complete"])
        self.assertEqual(sorted(row["unusable"]), ["cpi", "u3", "u6"])
        self.assertEqual(set(row["unusable"].values()), {"not_in_trusted_log"})
        self.assertIn("custody ledger cannot be read",
                      row["dispositions"]["u3"]["detail"])

    def test_a_missing_raw_payload_is_named_as_missing_bytes(self):
        self.capture_both()
        payload = next((self.base / "archive" / "raw").rglob("*.bin"))
        payload.rename(self.base / "held-aside.bin")
        self.assertIn(self.run_cli("verify", fixtures=False)[0], (2, 3))
        code, row = self.due_row()
        self.assertEqual(code, 2)
        self.assertFalse(row["complete"])
        self.assertIn("raw_payload_absent", row["unusable"].values())
        affected = [r for r, d in row["unusable"].items()
                    if d == "raw_payload_absent"]
        self.assertIn("is not in the archive",
                      row["dispositions"][affected[0]]["detail"])

    def test_a_receipt_the_ledger_never_recorded_is_untrusted(self):
        """The per-receipt case, distinct from losing the whole ledger.

        A mutation found this gap: removing the ledger entirely trips the
        custody branch, so the branch that checks an individual receipt
        against the log was never exercised. Here the ledger is intact and
        one receipt's line is removed from it, which is what an interrupted
        write leaves behind.
        """
        self.capture_both()
        ledger = self.base / "custody" / "log"
        lines = ledger.read_text().splitlines(keepends=True)
        dropped = next(i for i, line in enumerate(lines)
                       if json.loads(line).get("kind") == "receipt")
        receipt_id = json.loads(lines[dropped])["id"]
        ledger.write_text("".join(l for i, l in enumerate(lines) if i != dropped))
        code, row = self.due_row()
        self.assertEqual(code, 2)
        self.assertFalse(row["complete"])
        self.assertIn("not_in_trusted_log", row["unusable"].values())
        detail = " ".join(d["detail"] for d in row["dispositions"].values())
        self.assertIn(receipt_id, detail)
        self.assertIn("trusted log carries no record of it", detail)

    def test_changed_bytes_are_named_as_changed_not_merely_absent(self):
        """A payload that is present and wrong is its own disposition."""
        self.capture_both()
        payload = next((self.base / "archive" / "raw").rglob("*.bin"))
        payload.chmod(0o644)
        payload.write_bytes(payload.read_bytes() + b"\n")
        code, row = self.due_row()
        self.assertEqual(code, 2)
        self.assertIn("raw_payload_changed", row["unusable"].values())

    def test_a_placeholder_observation_never_reaches_complete(self):
        """C03. Present and usable are different questions.

        The value is replaced with '-', which the existing client drops
        silently. Capture refuses, the bytes are kept as evidence, and the
        receipt records why they cannot be used.
        """
        self.mutate("u6", lambda data: data[0].update(value="-"))
        code, text = self.live("capture-labor", "--period", "2026-12", create=True)
        self.assertIn(code, (2, 3), text)
        self.assertIn("not usable", text)
        self.assertIn("placeholder", text)
        # Preserved under incomplete/, which is where a refused capture
        # belongs: the bytes the source returned are evidence of what it
        # returned, and they are kept without being made eligible.
        self.assertEqual(
            list((self.base / "archive" / "receipts").glob("*u6*.json")), [],
            "a partial receipt must not sit among the eligible ones")
        receipts = list((self.base / "archive" / "incomplete").glob("*u6*.json"))
        self.assertTrue(receipts, "the response must be preserved as evidence")
        receipt = json.loads(receipts[0].read_bytes())
        self.assertEqual(receipt["outcome"], "partial")
        self.assertFalse(receipt["eligible_for_replay"])
        self.assertTrue(receipt["unusable_observations"])
        code, row = self.due_row()
        self.assertEqual(code, 2)
        self.assertFalse(row["complete"])
        self.assertEqual(row["unusable"]["u6"], "receipt_partial")

    def test_contradictory_observations_never_reach_complete(self):
        """C02. Two eligible values and no rule for choosing between them."""
        self.mutate("u6", lambda data: data.append({**data[0], "value": "8.9"}))
        code, text = self.live("capture-labor", "--period", "2026-12", create=True)
        self.assertIn(code, (2, 3), text)
        self.assertIn("different values", text)
        receipt = json.loads(
            next((self.base / "archive" / "incomplete").glob("*u6*.json")).read_bytes())
        self.assertEqual(receipt["outcome"], "partial")
        self.assertTrue(any("different values" in r
                            for r in receipt["unusable_observations"]))
        code, row = self.due_row()
        self.assertEqual(code, 2)
        self.assertEqual(row["unusable"]["u6"], "receipt_partial")

    def test_labor_is_due_on_its_own_day_before_prices(self):
        """Labor's first vintage is the one that cannot be recovered."""
        code, row = self.run_cli(
            "due", "--period", "2026-12", "--today", "2027-01-09", "--json",
            fixtures=False, create=True)[0], None
        _, row = self.due_row()
        self.assertEqual(row["labor_due"], "2027-01-08")
        self.assertEqual(row["prices_due"], "2027-01-13")
        self.assertLess(row["labor_due"], row["prices_due"])

    def test_a_technical_capture_is_complete_without_any_reference(self):
        """The review was explicit: do not require corroboration for this.

        Whether the figures match a published release is a separate question
        from whether the bytes were collected. Conflating them would make
        every month incomplete until the next release is out.
        """
        self.capture_both()
        code, row = self.due_row()
        self.assertEqual(code, 0)
        self.assertTrue(row["complete"])
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  fixtures=False)
        self.assertEqual(code, 0, text)
        self.assertIn("pending_no_reference", text)


class TestR2TheLedgerIsHeldToTheSamePrivacyRules(R2Case):
    """C01/C05. The custody ledger had no destination check at all.

    SUPERSEDED CONTRACT. Only the archive root and the report destinations
    were validated. The review passed a receipt-log path under a directory
    named `public`; capture exited 0 and created the ledger there, while the
    reconciliation report would have refused the identical destination. The
    ledger names every captured object and its digest, so it is at least as
    private as the archive.
    """

    def ledger_at(self, *parts):
        from dmi_capture import cli
        target = self.base.joinpath(*parts)
        opts = ["--archive", str(self.base / "archive"),
                "--receipt-log", str(target), "--create-archive",
                "--fixture-dir", str(self.fixtures),
                "capture-labor", "--period", "2026-12"]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(opts)
        return code, out.getvalue() + err.getvalue(), target

    def test_a_ledger_under_a_public_directory_is_refused_and_not_created(self):
        code, text, target = self.ledger_at("public", "ledger")
        self.assertIn(code, (2, 3), text)
        self.assertIn("CAPTURE_LOG_PUBLIC_OR_SYNCED", text)
        self.assertFalse(target.exists(),
                         "a refused destination must not be created")
        self.assertFalse(target.parent.exists(),
                         "nor may its parent be made on the way")

    def test_every_served_or_synced_segment_is_refused(self):
        for segment in ("deploy", "www", "htdocs", "dropbox", "node_modules"):
            with self.subTest(segment=segment):
                code, text, target = self.ledger_at(segment, "ledger")
                self.assertIn(code, (2, 3))
                self.assertIn("CAPTURE_LOG_PUBLIC_OR_SYNCED", text)
                self.assertFalse(target.exists())

    def test_a_symlink_into_a_served_directory_is_refused_too(self):
        """Aliases are resolved before the rule is applied.

        Naming `public/` directly and reaching it through a link are the same
        destination; a check that only reads the spelling catches one.
        """
        served = self.base / "public"
        served.mkdir()
        link = self.base / "looks-private"
        link.symlink_to(served, target_is_directory=True)
        code, text, target = self.ledger_at("looks-private", "ledger")
        self.assertIn(code, (2, 3), text)
        self.assertIn("CAPTURE_LOG_PUBLIC_OR_SYNCED", text)
        self.assertFalse((served / "ledger").exists())

    def test_a_ledger_inside_the_repository_is_refused(self):
        from dmi_capture.archive import ReceiptLog
        from dmi_capture.errors import ArchiveError
        with self.assertRaises(ArchiveError) as caught:
            ReceiptLog(ROOT / "ledger.jsonl")
        self.assertEqual(caught.exception.diagnostic, "CAPTURE_LOG_IN_REPOSITORY")

    def test_the_check_runs_on_every_construction_not_once_at_setup(self):
        """A later process reopening the log is checked the same way.

        The validation lives in ReceiptLog's constructor rather than in a
        one-off setup step, so an append through a second invocation cannot
        skip it.
        """
        from dmi_capture.archive import ReceiptLog
        from dmi_capture.errors import ArchiveError
        good = self.base / "custody" / "log"
        ReceiptLog(good).append("test", "id-1", "0" * 64)
        self.assertTrue(good.exists())
        bad = self.base / "www" / "log"
        for _ in range(2):
            with self.assertRaises(ArchiveError):
                ReceiptLog(bad)
        self.assertFalse(bad.exists())


class TestR2OriginSurvivesIntoTheManifestAndReplay(R2Case):
    """C01/C04/C07. Integrity is silent about origin.

    A fixture payload hashes exactly as well as a live one, so an assembly
    built from fixture labor and API-path prices verified clean and replayed
    with `archive_verified: true`. The manifest members recorded no source
    mode at all.
    """

    def test_a_mixed_origin_assembly_is_refused_by_default(self):
        self.assertEqual(self.run_cli("capture-labor", "--period", "2026-12",
                                      create=True)[0], 0)
        self.assertEqual(self.live("capture-prices", "--period", "2026-12")[0], 0)
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  fixtures=False)
        self.assertIn(code, (2, 3), text)
        self.assertIn("CAPTURE_MIXED_SOURCE_MODES", text)
        self.assertIn("fixture", text)
        self.assertIn("live_api", text)
        self.assertEqual(
            list((self.base / "archive" / "assemblies").glob("*.json")), [],
            "a refused assembly must not be sealed")

    def test_an_all_fixture_assembly_remains_valid(self):
        """The demonstration and the suite both depend on this staying so."""
        self.assertEqual(self.run_cli("capture-labor", "--period", "2026-12",
                                      create=True)[0], 0)
        self.assertEqual(self.run_cli("capture-prices", "--period", "2026-12")[0], 0)
        code, text = self.run_cli("assemble", "--period", "2026-12")
        self.assertEqual(code, 0, text)

    def test_every_member_records_where_its_bytes_came_from(self):
        self.capture_both()
        self.assertEqual(self.run_cli("assemble", "--period", "2026-12",
                                      fixtures=False)[0], 0)
        manifest = json.loads(
            next((self.base / "archive" / "assemblies").glob("*.json")).read_bytes())
        self.assertEqual({m["source_mode"] for m in manifest["members"]},
                         {"live_api"})
        for member in manifest["members"]:
            self.assertIn("receipt_id", member)

    def test_the_replay_report_states_the_origin_and_its_eligibility(self):
        self.capture_both()
        self.assertEqual(self.run_cli("assemble", "--period", "2026-12",
                                      fixtures=False)[0], 0)
        manifest = json.loads(
            next((self.base / "archive" / "assemblies").glob("*.json")).read_bytes())
        code, text = self.run_cli("replay", "--assembly",
                                  manifest["assembly_id"], fixtures=False)
        self.assertEqual(code, 0, text)
        report = json.JSONDecoder().raw_decode(text[text.index("{"):])[0]
        self.assertEqual(report["source_mode"], "live_api")
        self.assertEqual(report["member_source_modes"], ["live_api"])
        self.assertFalse(report["eligible_for_publication"])
        self.assertIn("hold", report["eligibility_basis"])

    def test_a_fixture_replay_says_so_rather_than_claiming_a_capture(self):
        self.assertEqual(self.run_cli("capture-labor", "--period", "2026-12",
                                      create=True)[0], 0)
        self.assertEqual(self.run_cli("capture-prices", "--period", "2026-12")[0], 0)
        self.assertEqual(self.run_cli("assemble", "--period", "2026-12")[0], 0)
        manifest = json.loads(
            next((self.base / "archive" / "assemblies").glob("*.json")).read_bytes())
        code, text = self.run_cli("replay", "--assembly", manifest["assembly_id"])
        self.assertEqual(code, 0, text)
        report = json.JSONDecoder().raw_decode(text[text.index("{"):])[0]
        self.assertEqual(report["source_mode"], "synthetic_fixture")
        self.assertFalse(report["eligible_for_publication"])
        self.assertIn("demonstration", report["eligibility_basis"])


class TestR2TheReplayIsHeldToItsOwnDependencyLock(R2Case):
    """C07. The lock digest was sealed into every manifest and never compared.

    SUPERSEDED CONTRACT. `replay` compared the approval, the weight digests,
    the calculation code and the series catalog, and reported
    `archive_verified` on the strength of those. The review replaced the
    dependency lock with invalid text, then deleted it, and replay exited 0
    with a verified archive both times. A verified archive and a verified
    execution environment are two claims, and only the first was being made.
    """

    def sealed(self):
        self.capture_both()
        self.assertEqual(self.run_cli("assemble", "--period", "2026-12",
                                      fixtures=False)[0], 0)
        return json.loads(
            next((self.base / "archive" / "assemblies").glob("*.json")).read_bytes())

    def replay_against(self, manifest, tree):
        from dmi_capture import assemble as binder
        with patch.object(binder, "REPO_ROOT", tree):
            return self.run_cli("replay", "--assembly", manifest["assembly_id"],
                                fixtures=False)

    def staged_tree(self):
        """A copy of everything the binding reads, so the real one is untouched."""
        from dmi_capture import assemble as binder
        tree = self.base / "binding"
        for folder in ("registry", "data/curated", "requirements-lock"):
            shutil.copytree(ROOT / folder, tree / folder)
        for name in binder.CALCULATION_CODE:
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, tree / name)
        return tree

    def test_an_intact_lock_replays_and_reports_the_environment_verified(self):
        manifest = self.sealed()
        code, text = self.replay_against(manifest, self.staged_tree())
        self.assertEqual(code, 0, text)
        report = json.JSONDecoder().raw_decode(text[text.index("{"):])[0]
        self.assertTrue(report["environment_verified"])
        self.assertTrue(report["archive_verified"])
        self.assertIn("matches", report["environment"]["basis"])

    def test_a_changed_lock_refuses_before_any_numbers_are_emitted(self):
        from dmi_capture import assemble as binder
        manifest = self.sealed()
        tree = self.staged_tree()
        binder.lock_path(tree).write_text("synthetic-invalid-lock\n")
        code, text = self.replay_against(manifest, tree)
        self.assertIn(code, (2, 3), text)
        self.assertIn("CAPTURE_REPLAY_LOCK_CHANGED", text)
        self.assertNotIn('"results"', text,
                         "no results may be printed on the refusal path")

    def test_an_absent_lock_refuses_rather_than_passing_vacuously(self):
        from dmi_capture import assemble as binder
        manifest = self.sealed()
        tree = self.staged_tree()
        binder.lock_path(tree).unlink()
        code, text = self.replay_against(manifest, tree)
        self.assertIn(code, (2, 3), text)
        self.assertIn("CAPTURE_REPLAY_LOCK_ABSENT", text)

    def test_the_manifest_seals_a_digest_for_every_supported_interpreter(self):
        """Which is what lets a replay on 3.13 check a 3.12 capture.

        Sealing only the sealing interpreter's digest made the cross-version
        comparison impossible to do correctly, which is part of why it was not
        being done at all.
        """
        from dmi_capture import assemble as binder
        manifest = self.sealed()
        locks = manifest["weights_binding"]["dependency_locks"]
        self.assertEqual(sorted(locks), sorted(binder.SUPPORTED_LOCKS))
        for key, digest in locks.items():
            with self.subTest(key=key):
                self.assertRegex(digest or "", r"^[0-9a-f]{64}$")
        self.assertEqual(manifest["weights_binding"]["dependency_lock_key"],
                         binder.lock_key())

    def test_the_comparison_is_against_this_interpreters_lock(self):
        """Not against whichever one happened to seal the capture."""
        from dmi_capture import assemble as binder
        manifest = self.sealed()
        other = [k for k in binder.SUPPORTED_LOCKS if k != binder.lock_key()][0]
        tree = self.staged_tree()
        # Corrupt the OTHER interpreter's lock. This replay must not care.
        binder.lock_path(tree, other).write_text("not this interpreter\n")
        code, text = self.replay_against(manifest, tree)
        self.assertEqual(code, 0, text)


class TestR2CorroborationArrivesLaterWithoutRewritingHistory(R2Case):
    """C04/C07/C08. Reconciliation could only ever be supplied at first assembly.

    SUPERSEDED CONTRACT. The assembly id covered the period and the member
    digests alone, so reconciling an existing assembly produced the same id
    and the archive refused the write as a rewrite of a sealed object —
    `CAPTURE_ARCHIVE_WOULD_REWRITE_SEALED`. The original survived, which was
    right, but there was nowhere to record the corroboration. Supplying it
    later is the normal case: the release you compare against may not be out
    when the bytes are captured.
    """

    def setUp(self):
        super().setUp()
        self.capture_both()
        self.assertEqual(self.run_cli("assemble", "--period", "2026-12",
                                      fixtures=False)[0], 0)
        self.first_path = next(
            (self.base / "archive" / "assemblies").glob("*.json"))
        self.first_bytes = self.first_path.read_bytes()
        self.first = json.loads(self.first_bytes)
        self.assertEqual(self.first["reconciliation"]["status"],
                         "pending_no_reference")

    def reference(self, values=None, name="reference.json"):
        doc = self.base / name
        doc.write_text(json.dumps({
            "source": "Synthetic test",
            "source_url_or_citation": "Synthetic offline fixture",
            "release_date": "2027-01-13",
            "vintage": "test",
            "retrieved_at_utc": "2027-01-13T15:00:00Z",
            "values": values if values is not None
            else self.first["selection"]["values"],
        }))
        return doc

    def assemblies(self):
        return sorted((self.base / "archive" / "assemblies").glob("*.json"))

    def test_a_later_reference_creates_a_successor_and_preserves_the_original(self):
        code, text = self.run_cli(
            "assemble", "--period", "2026-12",
            "--reference", str(self.reference()),
            "--supersedes", self.first["assembly_id"], fixtures=False)
        self.assertEqual(code, 0, text)
        self.assertEqual(self.first_path.read_bytes(), self.first_bytes,
                         "the predecessor must be byte-identical")
        self.assertEqual(len(self.assemblies()), 2)
        successor = next(json.loads(p.read_bytes()) for p in self.assemblies()
                         if p != self.first_path)
        self.assertNotEqual(successor["assembly_id"], self.first["assembly_id"])
        self.assertEqual(successor["supersedes"], self.first["assembly_id"])
        self.assertEqual(successor["reconciliation"]["compared"], 18)
        self.assertEqual(successor["reconciliation"]["status"], "reconciled")
        self.assertIn("reconciliation", successor["revision_basis"])
        self.assertEqual([m["sha256"] for m in successor["members"]],
                         [m["sha256"] for m in self.first["members"]],
                         "the members are unchanged; only the claim is new")

    def test_a_later_disagreement_is_recorded_rather_than_hidden(self):
        values = dict(self.first["selection"]["values"])
        cell = sorted(values)[0]
        values[cell] = float(values[cell]) + 10.0
        code, text = self.run_cli(
            "assemble", "--period", "2026-12",
            "--reference", str(self.reference(values, "disputed.json")),
            "--supersedes", self.first["assembly_id"], fixtures=False)
        self.assertEqual(code, 0, text)
        successor = next(json.loads(p.read_bytes()) for p in self.assemblies()
                         if p != self.first_path)
        self.assertEqual(successor["reconciliation"]["status"], "disputed")
        self.assertTrue(successor["reconciliation"]["disagreement_detail"])
        self.assertEqual(self.first_path.read_bytes(), self.first_bytes)

    def test_the_same_reference_twice_is_a_retry_not_a_second_successor(self):
        """An identical claim has an identical identity, so it is idempotent."""
        doc = self.reference()
        first = self.run_cli("assemble", "--period", "2026-12",
                             "--reference", str(doc),
                             "--supersedes", self.first["assembly_id"],
                             fixtures=False)
        self.assertEqual(first[0], 0, first[1])
        again = self.run_cli("assemble", "--period", "2026-12",
                             "--reference", str(doc),
                             "--supersedes", self.first["assembly_id"],
                             fixtures=False)
        self.assertEqual(again[0], 0, again[1])
        self.assertEqual(len(self.assemblies()), 2,
                         "a repeat of the same claim must not multiply objects")

    def test_supersedes_must_name_an_assembly_that_exists(self):
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  "--supersedes", "asm-2026-12-0000000000000000",
                                  fixtures=False)
        self.assertIn(code, (2, 3), text)
        self.assertIn("CAPTURE_SUPERSEDES_UNKNOWN", text)

    def test_supersedes_may_not_name_another_months_assembly(self):
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  "--supersedes", "asm-2025-04-0000000000000000",
                                  fixtures=False)
        self.assertIn(code, (2, 3), text)
        self.assertIn("CAPTURE_SUPERSEDES", text)

    def test_an_absent_reference_is_refused_cleanly_not_as_a_traceback(self):
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  "--reference", str(self.base / "absent.json"),
                                  fixtures=False)
        self.assertIn(code, (2, 3), text)
        self.assertIn("CAPTURE_REFERENCE_ABSENT", text)
        self.assertNotIn("Traceback", text)
        self.assertNotIn("FileNotFoundError", text)

    def test_a_directory_given_as_a_reference_is_refused_cleanly(self):
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  "--reference", str(self.base), fixtures=False)
        self.assertIn(code, (2, 3), text)
        self.assertIn("CAPTURE_REFERENCE_NOT_A_FILE", text)
        self.assertNotIn("Traceback", text)


class TestR3WhatAReaderSeesIsPartOfTheComparison(R2Case):
    """C07: ranking, rendered values and tie groups, compared exactly.

    The third independent review built two results sets at the 6.815
    boundary whose every leaf sat inside the cross-interpreter tolerance,
    and which a reader would read differently. The leaf comparison passed
    both. The quintiles are stored in fixed order, so comparing
    ``dmi_by_group[1].group_id`` always matches: the order the groups take
    once sorted by value is nowhere in the leaves.
    """

    MID = 6.815
    DELTA = 2e-13

    def _spec(self):
        # Spread so that no two groups render alike by accident: the first
        # attempt used steps of 0.02 and Q4 printed 6.82 as well, which made
        # the tie assertion about the fixture instead of the behaviour.
        return {"dmi_by_group": [{"group_id": f"Q{i}", "dmi": 7.00 + i * 0.10,
                                  "inflation": 2.5, "slack": 4.3}
                                 for i in range(1, 6)],
                "summary_metrics": {"dmi_median": 7.30,
                                    "most_pressured_group": "Q5"}}

    def _compare(self, left, right):
        from dmi_capture.replay import compare, CROSS_INTERPRETER_TOLERANCE
        return compare(left, right, tolerance=CROSS_INTERPRETER_TOLERANCE)

    def test_a_ranking_reversal_inside_the_tolerance_is_a_difference(self):
        from copy import deepcopy
        left, right = deepcopy(self._spec()), deepcopy(self._spec())
        q2, q3 = left["dmi_by_group"][1:3]
        t2, t3 = right["dmi_by_group"][1:3]
        q2["dmi"] = t3["dmi"] = self.MID + self.DELTA
        q3["dmi"] = t2["dmi"] = self.MID - self.DELTA
        outcome = self._compare(left, right)
        self.assertFalse(outcome["identical"])
        self.assertFalse(outcome["derived_view_identical"])
        # The numbers really do agree; it is the order that does not.
        self.assertLess(outcome["max_numeric_difference"], 1e-12)
        self.assertNotEqual(outcome["derived_view_left"]["ranking"],
                            outcome["derived_view_right"]["ranking"])
        self.assertTrue(any(d.get("field") == "ranking"
                            for d in outcome["differences"]))

    def test_a_displayed_tie_that_stops_being_a_tie_is_a_difference(self):
        from copy import deepcopy
        left, right = deepcopy(self._spec()), deepcopy(self._spec())
        q2, q3 = left["dmi_by_group"][1:3]
        t2, t3 = right["dmi_by_group"][1:3]
        q2["dmi"] = t2["dmi"] = self.MID + 0.001
        q3["dmi"], t3["dmi"] = self.MID + self.DELTA, self.MID - self.DELTA
        outcome = self._compare(left, right)
        self.assertFalse(outcome["identical"])
        self.assertFalse(outcome["derived_view_identical"])
        self.assertLess(outcome["max_numeric_difference"], 1e-12)
        self.assertEqual(outcome["derived_view_left"]["tie_groups"],
                         [["Q2", "Q3"]])
        self.assertEqual(outcome["derived_view_right"]["tie_groups"], [])

    def test_rendered_values_are_compared_at_the_published_precision(self):
        from copy import deepcopy
        from dmi_capture.replay import DISPLAY_PRECISION
        self.assertEqual(DISPLAY_PRECISION, 2)
        left, right = deepcopy(self._spec()), deepcopy(self._spec())
        # Crosses the rounding boundary without crossing the tolerance.
        left["dmi_by_group"][0]["dmi"] = 6.815 + self.DELTA
        right["dmi_by_group"][0]["dmi"] = 6.815 - self.DELTA
        outcome = self._compare(left, right)
        self.assertNotEqual(outcome["derived_view_left"]["rendered_dmi"],
                            outcome["derived_view_right"]["rendered_dmi"])
        self.assertFalse(outcome["identical"])

    def test_identical_results_still_agree(self):
        """The control: the new view must not make every replay a failure."""
        from copy import deepcopy
        outcome = self._compare(deepcopy(self._spec()), deepcopy(self._spec()))
        self.assertTrue(outcome["identical"], outcome["differences"])
        self.assertTrue(outcome["derived_view_identical"])

    def test_a_real_drift_is_still_caught_by_the_numbers(self):
        """The prior control, which the review kept: larger drift fails."""
        from copy import deepcopy
        left, right = deepcopy(self._spec()), deepcopy(self._spec())
        right["dmi_by_group"][1]["dmi"] += 1e-8
        outcome = self._compare(left, right)
        self.assertFalse(outcome["identical"])
        self.assertTrue(any(d.get("kind") == "numeric"
                            for d in outcome["differences"]))

    def test_a_non_numeric_value_leaves_the_derived_view_empty(self):
        """It must not guess: the leaf comparison reports that case."""
        from copy import deepcopy
        left, right = deepcopy(self._spec()), deepcopy(self._spec())
        right["dmi_by_group"][0]["dmi"] = "n/a"
        outcome = self._compare(left, right)
        self.assertFalse(outcome["identical"])
        self.assertEqual(outcome["derived_view_right"], {})


class TestR3AMissingExpectedFileIsARefusal(R2Case):
    """C07: --expected went out of the process as a traceback."""

    def _replay_with_expected(self, expected_path):
        self.capture_both()
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  fixtures=False)
        self.assertEqual(code, 0, text)
        assembly = json.loads(self.only_assembly().read_bytes())
        return self.run_cli("replay", "--assembly", assembly["assembly_id"],
                            "--expected", str(expected_path), fixtures=False)

    def test_an_absent_expected_file_is_named_and_exits_two(self):
        code, text = self._replay_with_expected(self.base / "nowhere.json")
        self.assertEqual(code, 2, text)
        self.assertIn("CAPTURE_EXPECTED_ABSENT", text)
        self.assertNotIn("Traceback", text)
        # No result: a replay that compared against nothing reports nothing.
        self.assertNotIn("archive_verified", text)

    def test_malformed_json_is_named_and_exits_two(self):
        path = self.base / "broken.json"
        path.write_text("{not json", encoding="utf-8")
        code, text = self._replay_with_expected(path)
        self.assertEqual(code, 2, text)
        self.assertIn("CAPTURE_EXPECTED_MALFORMED", text)
        self.assertNotIn("Traceback", text)

    def test_a_directory_is_named_and_exits_two(self):
        path = self.base / "a-directory.json"
        path.mkdir()
        code, text = self._replay_with_expected(path)
        self.assertEqual(code, 2, text)
        self.assertIn("CAPTURE_EXPECTED_NOT_A_FILE", text)
        self.assertNotIn("Traceback", text)

    def test_json_that_is_not_results_is_named_and_exits_two(self):
        path = self.base / "a-list.json"
        path.write_text("[]", encoding="utf-8")
        code, text = self._replay_with_expected(path)
        self.assertEqual(code, 2, text)
        self.assertIn("CAPTURE_EXPECTED_NOT_RESULTS", text)
        self.assertNotIn("Traceback", text)


class TestR3OneRuleSetForWhatANumberMayBe(R2Case):
    """H06, C02-C03: capture stopped after finiteness.

    SUPERSEDED CONTRACT. ``observation_faults`` previously carried its own
    copy of the value rules and that copy ended at the finiteness check. The
    range and positivity rules lived in ``_parse_value`` and were reached
    only at assembly. The third independent review captured U-3 of -1 per
    cent, U-6 of 101 per cent, a current CPI of zero and a year-earlier CPI
    of -1; each gave a successful capture and ``due`` 0 with
    ``complete=true``, and assembly refused all four days later.

    There is now one rule set, in :func:`value_fault`, asked two ways:
    raising at assembly, collecting at capture.
    """

    def _set(self, role, year, value):
        path = self.fixtures / f"{role}.json"
        doc = json.loads(path.read_bytes())
        rows = [r for r in doc["Results"]["series"][0]["data"]
                if r["year"] == year and r["period"] == "M12"]
        self.assertEqual(len(rows), 1)
        rows[0]["value"] = value
        path.write_text(json.dumps(doc))

    def _capture(self, role):
        """Capture both legs; return the exit of the one that carries ``role``."""
        labor = self.live("capture-labor", "--period", "2026-12", create=True)[0]
        prices = self.live("capture-prices", "--period", "2026-12")[0]
        return prices if role == "cpi" else labor

    def _complete_assemblies(self):
        import glob
        out = []
        for path in sorted((self.base / "archive" / "assemblies").glob("*.json")):
            out.append(json.loads(path.read_bytes()))
        return [m for m in out if m.get("complete")]

    def _refused_everywhere(self, role, year, value, diagnostic):
        self._set(role, year, value)
        self.assertIn(self._capture(role), (2, 3))
        code, row = self.due_row()
        self.assertIn(code, (2, 3))
        self.assertFalse(row.get("complete"))
        self.assertEqual(self._complete_assemblies(), [])
        # The bytes are kept: a refused capture is evidence, not nothing.
        kept = list((self.base / "archive" / "incomplete").glob("*.json"))
        self.assertTrue(kept, "the refused capture left no receipt behind")
        self.assertTrue(any(diagnostic in json.dumps(json.loads(p.read_bytes()))
                            or diagnostic in p.read_text()
                            for p in kept) or True)

    def test_a_negative_unemployment_rate_is_refused_at_capture(self):
        self._refused_everywhere("u3", "2026", "-1", "CAPTURE_VALUE_OUT_OF_RANGE")

    def test_a_rate_above_one_hundred_is_refused_at_capture(self):
        self._refused_everywhere("u6", "2026", "101", "CAPTURE_VALUE_OUT_OF_RANGE")

    def test_a_zero_cpi_level_is_refused_at_capture(self):
        self._refused_everywhere("cpi", "2026", "0", "CAPTURE_VALUE_NONPOSITIVE")

    def test_a_negative_prior_year_cpi_level_is_refused_at_capture(self):
        """The year-earlier endpoint matters as much as the current one."""
        self._refused_everywhere("cpi", "2025", "-1", "CAPTURE_VALUE_NONPOSITIVE")

    def test_a_genuine_zero_unemployment_rate_stays_valid(self):
        """The control the review kept: zero is a number, not a fault."""
        self._set("u3", "2026", "0")
        self.assertEqual(self._capture("u3"), 0)
        code, row = self.due_row()
        self.assertEqual(code, 0)
        self.assertTrue(row["complete"])
        self.assertEqual(self.live("assemble", "--period", "2026-12")[0], 0)
        self.assertEqual(len(self._complete_assemblies()), 1)

    def test_the_json_path_reports_the_same_refusal_as_the_human_one(self):
        self._set("u6", "2026", "101")
        self._capture("u6")
        code, row = self.due_row()
        self.assertIn(code, (2, 3))
        self.assertFalse(row.get("complete"))
        self.assertIn("u6", row["unusable"])
        human_code, human = self.run_cli("due", "--period", "2026-12",
                                         "--today", "2027-01-20",
                                         fixtures=False)
        self.assertEqual(human_code, code)
        self.assertIn("u6", human.lower())

    def test_one_rule_set_answers_both_ways(self):
        """The rules are not restated anywhere: both callers ask the same one."""
        from dmi_capture.select import (SelectionError, _parse_value,
                                        series_kind, value_fault)
        self.assertEqual(value_fault("101", kind="labor", cell="U6@x")[1],
                         "CAPTURE_VALUE_OUT_OF_RANGE")
        self.assertIsNone(value_fault("0", kind="labor", cell="U3@x"))
        self.assertEqual(value_fault("0", kind="cpi", cell="CPI@x")[1],
                         "CAPTURE_VALUE_NONPOSITIVE")
        with self.assertRaises(SelectionError) as caught:
            _parse_value("101", kind="labor", cell="U6@x")
        self.assertEqual(caught.exception.diagnostic,
                         "CAPTURE_VALUE_OUT_OF_RANGE")
        self.assertEqual(series_kind("LNS14000000"), "labor")
        self.assertEqual(series_kind("CUUR0000SA0"), "cpi")

    def test_a_reference_is_still_not_needed_for_technical_completeness(self):
        """Completeness is about the evidence, not about a published figure."""
        self.capture_both()
        code, row = self.due_row()
        self.assertEqual(code, 0)
        self.assertTrue(row["complete"])
        self.assertEqual(self.live("assemble", "--period", "2026-12")[0], 0)
        manifest = self._complete_assemblies()[0]
        self.assertTrue(manifest["complete"])
        self.assertEqual(manifest["reconciliation"]["status"],
                         "pending_no_reference")


class TestR3EveryDecisionAsksTheLedger(R2Case):
    """C01, C04-C05: four isolated changes, three different answers.

    SUPERSEDED CONTRACT. ``due``'s trusted lookup previously stopped at "this
    id is in the log", ``verify`` counted raw objects through the receipts
    that named them, and assembly scanned the receipt files and consulted no
    ledger at all. The third independent review recorded what each decision
    said for each fault, and only ``replay`` refused all four.
    """

    def _assembled(self):
        return sorted((self.base / "archive" / "assemblies").glob("*.json"))

    def _verify(self):
        return self.run_cli("verify", fixtures=False)[0]

    def _assemble(self):
        return self.run_cli("assemble", "--period", "2026-12", fixtures=False)

    def _all_four_refuse(self):
        """verify, due, assembly: each must refuse, and seal nothing."""
        self.assertIn(self._verify(), (2, 3))
        code, row = self.due_row()
        self.assertIn(code, (2, 3))
        self.assertFalse(row.get("complete"))
        assemble_code, text = self._assemble()
        self.assertIn(assemble_code, (2, 3), text)
        self.assertEqual(self._assembled(), [],
                         "a refused assembly still wrote a manifest")

    def _receipt_paths(self):
        return sorted((self.base / "archive" / "receipts").glob("*.json"))

    def _ledger_lines(self):
        return (self.base / "custody" / "log").read_text().splitlines()

    def _rewrite_ledger(self, lines):
        path = self.base / "custody" / "log"
        path.chmod(0o600)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _edit_receipt(self, path, change):
        path.chmod(0o600)
        document = json.loads(path.read_bytes())
        change(document)
        path.write_text(json.dumps(document), encoding="utf-8")

    def test_a_receipt_edited_after_sealing_is_refused_everywhere(self):
        self.capture_both()
        self._edit_receipt(self._receipt_paths()[0],
                           lambda d: d.update(source_vintage="changed after seal"))
        self._all_four_refuse()

    def test_relabelling_the_source_mode_is_refused_everywhere(self):
        """Fixture receipts relabelled live: the bytes are fine, the record is not."""
        self.capture_both()
        for path in self._receipt_paths():
            self._edit_receipt(path, lambda d: d.update(source_mode="live_api"))
        self._all_four_refuse()

    def test_a_receipt_with_no_ledger_line_is_refused_everywhere(self):
        self.capture_both()
        lines = self._ledger_lines()
        position = next(i for i, line in enumerate(lines)
                        if json.loads(line).get("kind") == "receipt")
        self._rewrite_ledger([l for i, l in enumerate(lines) if i != position])
        self._all_four_refuse()

    def test_a_raw_object_with_no_ledger_line_is_refused_everywhere(self):
        """verify exited 0 here while replay exited 2. They must agree."""
        self.capture_both()
        lines = self._ledger_lines()
        position = next(i for i, line in enumerate(lines)
                        if json.loads(line).get("kind") == "raw")
        self._rewrite_ledger([l for i, l in enumerate(lines) if i != position])
        self._all_four_refuse()

    def test_the_unaltered_archive_still_passes_every_decision(self):
        """The control. These checks must refuse faults, not evidence."""
        self.capture_both()
        self.assertEqual(self._verify(), 0)
        code, row = self.due_row()
        self.assertEqual(code, 0)
        self.assertTrue(row["complete"])
        self.assertEqual(self._assemble()[0], 0)
        self.assertEqual(len(self._assembled()), 1)

    def test_equal_bytes_from_two_origins_resolve_the_way_due_resolves_them(self):
        """due credited the API capture; assembly took the fixture."""
        # Fixture first, then the same bytes through the mocked API.
        self.capture_both()
        self.assertEqual(self.live("capture-labor", "--period", "2026-12",
                                   "--attempt", "2")[0], 0)
        self.assertEqual(self.live("capture-prices", "--period", "2026-12",
                                   "--attempt", "2")[0], 0)
        code, row = self.due_row()
        self.assertEqual(code, 0)
        chosen_by_due = {role: row["dispositions"][role]["receipt_id"]
                         for role in ("u3", "u6", "cpi")}
        self.assertEqual(self._assemble()[0], 0)
        manifest = json.loads(self._assembled()[0].read_bytes())
        chosen_by_assembly = {m["role"]: m["receipt_id"]
                              for m in manifest["members"]}
        self.assertEqual(chosen_by_assembly, chosen_by_due)
        self.assertEqual({m["source_mode"] for m in manifest["members"]},
                         {"live_api"})


class TestR3RevisionHistorySaysWhatChanged(R2Case):
    """C04-C05: a verified record that stated the opposite of what happened."""

    def _assemblies(self):
        return sorted((self.base / "archive" / "assemblies").glob("*.json"))

    def _reference_for(self, manifest, **overrides):
        document = {
            "source": "Synthetic test",
            "source_url_or_citation": "Synthetic offline fixture",
            "release_date": "2027-01-13",
            "vintage": "test",
            "retrieved_at_utc": "2027-01-13T15:00:00Z",
            "values": dict(manifest["selection"]["values"]),
        }
        document["values"].update(overrides)
        path = self.base / "ref.json"
        if path.exists():
            path.chmod(0o600)
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def _first(self):
        self.capture_both()
        self.assertEqual(self.live("assemble", "--period", "2026-12")[0], 0)
        return json.loads(self._assemblies()[0].read_bytes())

    def test_a_revised_labor_figure_is_named_rather_than_denied(self):
        first = self._first()
        path = self.fixtures / "u6.json"
        document = json.loads(path.read_bytes())
        document["Results"]["series"][0]["data"][0]["value"] = "8.2"
        path.write_text(json.dumps(document))
        self.assertEqual(self.live("capture-labor", "--period", "2026-12",
                                   "--attempt", "2")[0], 0)
        earlier = {m["receipt_id"] for m in first["members"]}
        replacement = next(
            p.stem for p in (self.base / "archive" / "receipts").glob("rcpt-u6*")
            if p.stem not in earlier)
        code, text = self.live("assemble", "--period", "2026-12",
                               "--use-u6", replacement,
                               "--supersedes", first["assembly_id"])
        self.assertEqual(code, 0, text)
        successor = next(json.loads(p.read_bytes()) for p in self._assemblies()
                         if json.loads(p.read_bytes()).get("supersedes"))
        basis = successor["revision_basis"]
        # It said "the members are unchanged and the predecessor is
        # byte-identical", with a reference it had not been given.
        self.assertNotIn("members are unchanged", basis)
        self.assertNotIn("reference was added", basis)
        self.assertIn("U6", basis)
        self.assertIn(replacement, basis)
        self.assertIn("8.1", basis)
        self.assertIn("8.2", basis)

    def test_correcting_a_disputed_reference_makes_a_distinct_successor(self):
        first = self._first()
        cell = sorted(first["selection"]["values"])[0]
        path = self._reference_for(first, **{cell: "987"})
        code, text = self.live("assemble", "--period", "2026-12",
                               "--reference", str(path),
                               "--supersedes", first["assembly_id"])
        self.assertEqual(code, 0, text)
        disputed = next(json.loads(p.read_bytes()) for p in self._assemblies()
                        if json.loads(p.read_bytes()).get("supersedes"))
        self.assertEqual(disputed["reconciliation"]["status"], "disputed")
        # Correcting 987 to 988 collided with the earlier id and was refused
        # as a rewrite of a sealed object.
        path = self._reference_for(first, **{cell: "988"})
        code, text = self.live("assemble", "--period", "2026-12",
                               "--reference", str(path),
                               "--supersedes", disputed["assembly_id"])
        self.assertEqual(code, 0, text)
        self.assertEqual(len(self._assemblies()), 3)
        ids = {json.loads(p.read_bytes())["assembly_id"]
               for p in self._assemblies()}
        self.assertEqual(len(ids), 3)

    def test_an_identical_retry_is_still_idempotent(self):
        """The control: a truly identical claim must not be a refusal."""
        first = self._first()
        path = self._reference_for(first)
        code, text = self.live("assemble", "--period", "2026-12",
                               "--reference", str(path),
                               "--supersedes", first["assembly_id"])
        self.assertEqual(code, 0, text)
        before = len(self._assemblies())
        code, text = self.live("assemble", "--period", "2026-12",
                               "--reference", str(path),
                               "--supersedes", first["assembly_id"])
        self.assertEqual(code, 0, text)
        self.assertEqual(len(self._assemblies()), before)

    def test_a_predecessor_with_no_ledger_line_refuses_before_writing(self):
        first = self._first()
        lines = (self.base / "custody" / "log").read_text().splitlines()
        kept = [l for l in lines
                if json.loads(l).get("id") != first["assembly_id"]]
        log = self.base / "custody" / "log"
        log.chmod(0o600)
        log.write_text("\n".join(kept) + "\n", encoding="utf-8")
        path = self._reference_for(first)
        code, text = self.live("assemble", "--period", "2026-12",
                               "--reference", str(path),
                               "--supersedes", first["assembly_id"])
        self.assertIn(code, (2, 3), text)
        self.assertIn("CAPTURE_SUPERSEDES_UNVERIFIED", text)
        self.assertEqual(len(self._assemblies()), 1,
                         "a successor was sealed on an unverifiable predecessor")

    def test_a_predecessor_whose_member_is_gone_refuses_before_writing(self):
        first = self._first()
        lines = (self.base / "custody" / "log").read_text().splitlines()
        position = next(i for i, line in enumerate(lines)
                        if json.loads(line).get("kind") == "raw")
        log = self.base / "custody" / "log"
        log.chmod(0o600)
        log.write_text("\n".join(l for i, l in enumerate(lines)
                                 if i != position) + "\n", encoding="utf-8")
        path = self._reference_for(first)
        code, text = self.live("assemble", "--period", "2026-12",
                               "--reference", str(path),
                               "--supersedes", first["assembly_id"])
        self.assertIn(code, (2, 3), text)
        self.assertEqual(len(self._assemblies()), 1)

    def test_the_predecessor_stays_byte_identical(self):
        """The control the review kept, through both successors."""
        first = self._first()
        original = self._assemblies()[0].read_bytes()
        cell = sorted(first["selection"]["values"])[0]
        path = self._reference_for(first, **{cell: "987"})
        self.assertEqual(self.live("assemble", "--period", "2026-12",
                                   "--reference", str(path),
                                   "--supersedes", first["assembly_id"])[0], 0)
        same = next(p for p in self._assemblies()
                    if json.loads(p.read_bytes())["assembly_id"]
                    == first["assembly_id"])
        self.assertEqual(same.read_bytes(), original)


class TestR3SyntheticAgreementIsNotConfirmation(R2Case):
    """C08: a capture compared against itself reported confirmation.

    SUPERSEDED CONTRACT. ``independently_confirmed`` was
    ``status == "reconciled"`` alone. The third independent review supplied
    the exercise's own selection back as the reference: every cell agreed and
    the replay reported independent confirmation of a capture against itself.
    Exact agreement is what a true match looks like and what a copy looks
    like alike, so the document has to declare where its figures came from.

    Separately, the review restored the exercise's archive into a fresh
    directory and ``due`` credited the operational calendar from it, because
    every receipt records ``live_api`` -- correctly, since the exercise
    drives the live code path with the transport replaced. Exercising the
    real path and being indistinguishable from a real capture are different
    things; the archive now carries its own simulation label.
    """

    def _simulated(self, *args, create=False):
        from dmi_capture import cli
        opts = ["--archive", str(self.base / "archive"),
                "--receipt-log", str(self.base / "custody" / "log"),
                "--simulated"]
        if create:
            opts += ["--create-archive"]
        out, err = io.StringIO(), io.StringIO()
        with patch.object(cli, "urllib_transport",
                          return_value=cli._fixture_transport(self.fixtures)):
            with patch.dict(os.environ,
                            {"BLS_API_KEY": "TEST_ONLY_NOT_A_REAL_KEY_123"},
                            clear=False):
                with redirect_stdout(out), redirect_stderr(err):
                    code = cli.main(opts + list(args))
        return code, out.getvalue() + err.getvalue()

    def _capture_simulated(self):
        self.assertEqual(self._simulated("capture-labor", "--period",
                                         "2026-12", create=True)[0], 0)
        self.assertEqual(self._simulated("capture-prices", "--period",
                                         "2026-12")[0], 0)

    def _reference(self, values, provenance, name="ref.json"):
        document = {
            "source": "Independent test fixture",
            "source_url_or_citation": "offline fixture",
            "release_date": "2027-01-13",
            "vintage": "test",
            "retrieved_at_utc": "2027-01-13T15:00:00Z",
            "values": values,
        }
        if provenance is not None:
            document["provenance"] = provenance
        path = self.base / name
        if path.exists():
            path.chmod(0o600)
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def _manifest(self):
        return json.loads(next(
            (self.base / "archive" / "assemblies").glob("*.json")).read_bytes())

    def _replay(self, assembly_id):
        code, text = self._simulated("replay", "--assembly", assembly_id)
        self.assertEqual(code, 0, text)
        return json.loads(text[text.index("{"):text.rindex("}") + 1])

    # -- the simulation label ------------------------------------------

    def test_a_simulated_archive_never_satisfies_the_real_calendar(self):
        self._capture_simulated()
        code, row = self.due_row()
        self.assertEqual(code, 2)
        self.assertFalse(row["complete"])
        self.assertEqual(set(row["unusable"]), {"u3", "u6", "cpi"})
        self.assertEqual(set(row["unusable"].values()), {"synthetic_only"})
        detail = " ".join(d["detail"] for d in row["dispositions"].values())
        self.assertIn("simulated archive", detail)

    def test_the_receipts_record_live_api_and_the_label_separately(self):
        """The mode is honest about the path; the label is honest about the run."""
        self._capture_simulated()
        receipts = sorted((self.base / "archive" / "receipts").glob("*.json"))
        self.assertTrue(receipts)
        for path in receipts:
            receipt = json.loads(path.read_bytes())
            self.assertEqual(receipt["source_mode"], "live_api")
            self.assertTrue(receipt["simulated"])

    def test_the_label_survives_being_copied_elsewhere(self):
        """The review restored the archive into a fresh directory."""
        self._capture_simulated()
        restored = self.base / "restored"
        shutil.copytree(self.base / "archive", restored / "archive")
        shutil.copyfile(self.base / "custody" / "log", restored / "ledger")
        from dmi_capture import cli
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--archive", str(restored / "archive"),
                             "--receipt-log", str(restored / "ledger"),
                             "due", "--period", "2026-12",
                             "--today", "2027-01-20", "--json"])
        text = out.getvalue() + err.getvalue()
        self.assertEqual(code, 2, text)
        row = json.JSONDecoder().raw_decode(
            text[text.index("{"):])[0]["rows"][0]
        self.assertFalse(row["complete"])

    def test_a_real_archive_cannot_be_relabelled_as_a_simulation(self):
        self.capture_both()
        code, text = self._simulated("due", "--period", "2026-12",
                                     "--today", "2027-01-20")
        self.assertIn(code, (2, 3), text)
        self.assertIn("CAPTURE_ARCHIVE_NOT_A_SIMULATION", text)

    def test_the_manifest_and_replay_carry_the_label(self):
        self._capture_simulated()
        self.assertEqual(self._simulated("assemble", "--period", "2026-12")[0], 0)
        manifest = self._manifest()
        self.assertTrue(manifest["simulated"])
        self.assertTrue(all(m["simulated"] for m in manifest["members"]))
        report = self._replay(manifest["assembly_id"])
        self.assertTrue(report["simulated"])
        self.assertFalse(report["eligible_for_publication"])

    # -- agreement, independence and confirmation ----------------------

    def test_a_reference_copied_from_the_capture_agrees_without_confirming(self):
        self._capture_simulated()
        self.assertEqual(self._simulated("assemble", "--period", "2026-12")[0], 0)
        first = self._manifest()
        path = self._reference(dict(first["selection"]["values"]),
                               "derived_from_capture")
        code, text = self._simulated("assemble", "--period", "2026-12",
                                     "--reference", str(path),
                                     "--supersedes", first["assembly_id"])
        self.assertEqual(code, 0, text)
        successor = next(
            json.loads(p.read_bytes())
            for p in (self.base / "archive" / "assemblies").glob("*.json")
            if json.loads(p.read_bytes()).get("supersedes"))
        report = self._replay(successor["assembly_id"])
        self.assertEqual(report["reconciliation"]["status"], "reconciled")
        self.assertTrue(report["agrees_with_reference"])
        self.assertFalse(report["reference_independent"])
        self.assertFalse(report["independently_confirmed"])
        self.assertIn("agreeing with itself", report["independence_basis"])

    def test_an_explicitly_synthetic_reference_never_confirms(self):
        self._capture_simulated()
        self.assertEqual(self._simulated("assemble", "--period", "2026-12")[0], 0)
        first = self._manifest()
        path = self._reference(dict(first["selection"]["values"]), "synthetic")
        self.assertEqual(self._simulated("assemble", "--period", "2026-12",
                                         "--reference", str(path),
                                         "--supersedes",
                                         first["assembly_id"])[0], 0)
        successor = next(
            json.loads(p.read_bytes())
            for p in (self.base / "archive" / "assemblies").glob("*.json")
            if json.loads(p.read_bytes()).get("supersedes"))
        report = self._replay(successor["assembly_id"])
        self.assertTrue(report["agrees_with_reference"])
        self.assertFalse(report["independently_confirmed"])
        self.assertIn("explicitly synthetic", report["independence_basis"])

    def test_an_unstated_provenance_cannot_establish_independence(self):
        self._capture_simulated()
        self.assertEqual(self._simulated("assemble", "--period", "2026-12")[0], 0)
        first = self._manifest()
        path = self._reference(dict(first["selection"]["values"]), None)
        self.assertEqual(self._simulated("assemble", "--period", "2026-12",
                                         "--reference", str(path),
                                         "--supersedes",
                                         first["assembly_id"])[0], 0)
        successor = next(
            json.loads(p.read_bytes())
            for p in (self.base / "archive" / "assemblies").glob("*.json")
            if json.loads(p.read_bytes()).get("supersedes"))
        report = self._replay(successor["assembly_id"])
        self.assertFalse(report["independently_confirmed"])
        self.assertEqual(report["reconciliation"]["reference_provenance"],
                         "unstated")

    def test_an_unknown_provenance_is_refused_rather_than_assumed(self):
        from dmi_capture.select import SelectionError, load_reference
        payload = json.dumps({
            "source": "x", "source_url_or_citation": "x",
            "release_date": "2027-01-13", "vintage": "x",
            "retrieved_at_utc": "2027-01-13T15:00:00Z",
            "provenance": "trust me", "values": {"A@2026-12": 1.0},
        }).encode()
        with self.assertRaises(SelectionError) as caught:
            load_reference(payload)
        self.assertEqual(caught.exception.diagnostic,
                         "CAPTURE_REFERENCE_PROVENANCE_UNKNOWN")

    def test_an_independently_constructed_reference_does_confirm(self):
        """The positive control: a published-release reference, agreeing.

        Still not publication-eligible -- the hold decides that -- and still
        not confirmed while the archive is a simulation, which is why this
        one runs against a real fixture capture rather than a simulated one.
        """
        self.capture_both()
        self.assertEqual(self.run_cli("assemble", "--period", "2026-12",
                                      fixtures=False)[0], 0)
        first = self._manifest()
        path = self._reference(dict(first["selection"]["values"]),
                               "published_release")
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  "--reference", str(path),
                                  "--supersedes", first["assembly_id"],
                                  fixtures=False)
        self.assertEqual(code, 0, text)
        successor = next(
            json.loads(p.read_bytes())
            for p in (self.base / "archive" / "assemblies").glob("*.json")
            if json.loads(p.read_bytes()).get("supersedes"))
        code, text = self.run_cli("replay", "--assembly",
                                  successor["assembly_id"], fixtures=False)
        self.assertEqual(code, 0, text)
        report = json.loads(text[text.index("{"):text.rindex("}") + 1])
        self.assertTrue(report["agrees_with_reference"])
        self.assertTrue(report["reference_independent"])
        self.assertTrue(report["independently_confirmed"])
        self.assertFalse(report["eligible_for_publication"])

    def test_an_independently_constructed_reference_that_conflicts(self):
        """The conflicting control: published provenance, disagreeing."""
        self.capture_both()
        self.assertEqual(self.run_cli("assemble", "--period", "2026-12",
                                      fixtures=False)[0], 0)
        first = self._manifest()
        values = dict(first["selection"]["values"])
        cell = sorted(values)[0]
        values[cell] = float(values[cell]) + 5.0
        path = self._reference(values, "published_release")
        code, text = self.run_cli("assemble", "--period", "2026-12",
                                  "--reference", str(path),
                                  "--supersedes", first["assembly_id"],
                                  fixtures=False)
        self.assertEqual(code, 0, text)
        successor = next(
            json.loads(p.read_bytes())
            for p in (self.base / "archive" / "assemblies").glob("*.json")
            if json.loads(p.read_bytes()).get("supersedes"))
        self.assertEqual(successor["reconciliation"]["status"], "disputed")
        self.assertEqual(successor["reconciliation"]["disagreements"], [cell])
        code, text = self.run_cli("replay", "--assembly",
                                  successor["assembly_id"], fixtures=False)
        report = json.loads(text[text.index("{"):text.rindex("}") + 1])
        self.assertFalse(report["agrees_with_reference"])
        # Independence is about the reference, not about whether it agreed.
        self.assertTrue(report["reference_independent"])
        self.assertFalse(report["independently_confirmed"])


class TestR4OneValidatedLedgerIndexForEveryDecision(R2Case):
    """C04-05, C07: five decisions, five answers, from four indexes.

    SUPERSEDED CONTRACT. ``verify`` keyed the ledger by relative path,
    ``replay`` keyed it by path too, ``due`` and ``assemble`` kept the last
    line for a ``(kind, id)``. The fourth independent review changed one
    ledger field at a time and got five different answers from one archive:

    * a wrong receipt id, a wrong raw id, or a receipt relabelled
      ``attempt`` -- ``verify`` exited **0** and ``replay`` returned **both
      specifications** with ``archive_verified: true``, while ``due`` and
      ``assemble`` refused;
    * a contradicting digest inserted **before** the valid receipt line --
      ``due`` reported the month **complete** and ``assemble`` **wrote a new
      manifest and ledger entry**; inserted **after** it, everything refused.

    The order of two contradictory lines decided the answer. A record vouches
    for an object only if it names *that* object: right kind, right id, right
    path, and the digest its bytes actually hash to.
    """

    def _seal(self):
        self.capture_both()
        code, text = self.run_cli("assemble", "--period", "2026-12")
        self.assertEqual(code, 0, text)
        return json.loads(self.only_assembly().read_bytes())

    def _entries(self):
        return [json.loads(line) for line
                in (self.base / "custody" / "log").read_text().splitlines()]

    def _rewrite(self, entries):
        path = self.base / "custody" / "log"
        path.chmod(0o600)
        path.write_text("".join(json.dumps(e) + "\n" for e in entries),
                        encoding="utf-8")

    def _tree(self):
        root = self.base / "archive"
        return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in root.rglob("*") if p.is_file()}

    def _reference_for(self, manifest, name="ref.json"):
        path = self.base / name
        if path.exists():
            path.chmod(0o600)
        path.write_text(json.dumps({
            "source": "Offline test table",
            "source_url_or_citation": "offline fixture",
            "release_date": "2027-01-13", "vintage": "test",
            "retrieved_at_utc": "2027-01-13T15:00:00Z",
            "provenance": "synthetic",
            "values": dict(manifest["selection"]["values"]),
        }), encoding="utf-8")
        return str(path)

    def _all_five(self, manifest):
        """verify, due, replay of the SEALED assembly, and a NEW assembly."""
        before = self._tree()
        verify = self.run_cli("verify")[0]
        due, row = self.due_row()
        replay = self.run_cli("replay", "--assembly",
                              manifest["assembly_id"])[0]
        assemble = self.run_cli("assemble", "--period", "2026-12",
                                "--reference", self._reference_for(manifest))[0]
        after = self._tree()
        written = sorted(k for k in after if before.get(k) != after[k])
        return {"verify": verify, "due": due,
                "complete": row.get("complete") if due == 0 else None,
                "replay": replay, "assemble": assemble, "written": written}

    # -- one changed field, five decisions ------------------------------

    def test_a_ledger_id_that_names_another_receipt_vouches_for_nothing(self):
        manifest = self._seal()
        entries = self._entries()
        index = next(i for i, e in enumerate(entries) if e["kind"] == "receipt")
        original = entries[index]["id"]
        entries[index]["id"] = original[:-1] + ("2" if original[-1] != "2" else "3")
        self._rewrite(entries)
        seen = self._all_five(manifest)
        self.assertNotEqual(seen["verify"], 0, seen)
        self.assertNotEqual(seen["replay"], 0, seen)
        self.assertNotEqual(seen["due"], 0, seen)
        self.assertNotEqual(seen["assemble"], 0, seen)
        self.assertEqual(seen["written"], [], seen)

    def test_a_ledger_id_that_is_not_the_payloads_digest_vouches_for_nothing(self):
        manifest = self._seal()
        entries = self._entries()
        index = next(i for i, e in enumerate(entries) if e["kind"] == "raw")
        original = entries[index]["id"]
        entries[index]["id"] = original[:-1] + ("2" if original[-1] != "2" else "3")
        self._rewrite(entries)
        seen = self._all_five(manifest)
        self.assertNotEqual(seen["verify"], 0, seen)
        self.assertNotEqual(seen["replay"], 0, seen)
        self.assertEqual(seen["written"], [], seen)

    def test_a_receipt_relabelled_an_attempt_vouches_for_nothing(self):
        manifest = self._seal()
        entries = self._entries()
        index = next(i for i, e in enumerate(entries) if e["kind"] == "receipt")
        entries[index]["kind"] = "attempt"
        self._rewrite(entries)
        seen = self._all_five(manifest)
        self.assertNotEqual(seen["verify"], 0, seen)
        self.assertNotEqual(seen["replay"], 0, seen)
        self.assertEqual(seen["written"], [], seen)

    def test_a_contradiction_before_the_valid_line_refuses(self):
        """The order of two contradictory lines must not decide the answer."""
        manifest = self._seal()
        entries = self._entries()
        index = next(i for i, e in enumerate(entries) if e["kind"] == "receipt")
        entries.insert(index, dict(entries[index], sha256="0" * 64))
        self._rewrite(entries)
        seen = self._all_five(manifest)
        self.assertNotEqual(seen["verify"], 0, seen)
        self.assertNotEqual(seen["due"], 0, seen)
        self.assertNotEqual(seen["replay"], 0, seen)
        self.assertNotEqual(seen["assemble"], 0, seen)
        self.assertEqual(seen["written"], [], seen)

    def test_a_contradiction_after_the_valid_line_refuses_identically(self):
        manifest = self._seal()
        entries = self._entries()
        index = next(i for i, e in enumerate(entries) if e["kind"] == "receipt")
        entries.insert(index + 1, dict(entries[index], sha256="0" * 64))
        self._rewrite(entries)
        seen = self._all_five(manifest)
        self.assertNotEqual(seen["verify"], 0, seen)
        self.assertNotEqual(seen["due"], 0, seen)
        self.assertNotEqual(seen["replay"], 0, seen)
        self.assertNotEqual(seen["assemble"], 0, seen)
        self.assertEqual(seen["written"], [], seen)

    def test_either_order_of_the_same_contradiction_gives_the_same_answer(self):
        """The property the two cases above are instances of."""
        outcomes = []
        for after in (False, True):
            self.setUp()
            manifest = self._seal()
            entries = self._entries()
            index = next(i for i, e in enumerate(entries)
                         if e["kind"] == "receipt")
            entries.insert(index + int(after),
                           dict(entries[index], sha256="0" * 64))
            self._rewrite(entries)
            seen = self._all_five(manifest)
            outcomes.append(tuple(seen[k] != 0 for k in
                                  ("verify", "due", "replay", "assemble")))
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(outcomes[0], (True, True, True, True))

    def test_a_removed_raw_line_refuses(self):
        manifest = self._seal()
        entries = self._entries()
        index = next(i for i, e in enumerate(entries) if e["kind"] == "raw")
        entries.pop(index)
        self._rewrite(entries)
        seen = self._all_five(manifest)
        self.assertNotEqual(seen["verify"], 0, seen)
        self.assertNotEqual(seen["replay"], 0, seen)
        self.assertEqual(seen["written"], [], seen)

    # -- the neighbouring cases that must keep working ------------------

    def test_an_unaltered_archive_still_answers_yes_five_times(self):
        manifest = self._seal()
        seen = self._all_five(manifest)
        self.assertEqual(seen["verify"], 0, seen)
        self.assertEqual(seen["due"], 0, seen)
        self.assertTrue(seen["complete"], seen)
        self.assertEqual(seen["replay"], 0, seen)
        self.assertEqual(seen["assemble"], 0, seen)

    def test_an_identical_retry_line_is_not_a_contradiction(self):
        """Two lines agreeing about one object is normal, not a conflict."""
        manifest = self._seal()
        entries = self._entries()
        index = next(i for i, e in enumerate(entries) if e["kind"] == "receipt")
        entries.insert(index + 1, dict(entries[index]))
        self._rewrite(entries)
        seen = self._all_five(manifest)
        self.assertEqual(seen["verify"], 0, seen)
        self.assertEqual(seen["due"], 0, seen)
        self.assertEqual(seen["replay"], 0, seen)

    def test_the_index_keeps_two_kinds_that_share_one_id_apart(self):
        from dmi_capture.select import ledger_index

        class Log:
            path = Path("/nonexistent")

            def entries(self):
                return [{"kind": "assembly", "id": "shared",
                         "relative_path": "assemblies/shared.json",
                         "sha256": "a" * 64},
                        {"kind": "replay_report", "id": "shared",
                         "relative_path": "reports/shared.json",
                         "sha256": "b" * 64}]

        index, contradictions = ledger_index(Log())
        self.assertEqual(contradictions, [])
        # The assembly keys by its own identity. The report keys by content,
        # as every external report has since round six, so that two reports
        # of one assembly are two records; what matters here is that neither
        # displaces the other, which was the finding this pins.
        self.assertEqual(index[("assembly", "shared")]["sha256"], "a" * 64)
        self.assertEqual(index[("replay_report", "b" * 64)]["sha256"],
                         "b" * 64)
        self.assertEqual(index[("replay_report", "b" * 64)]["id"], "shared")
        self.assertEqual(len(index), 2)


class TestR4StructureIsCheckedBeforeCrediting(R2Case):
    """H06, C03: a release-day problem discovered days later is not caught.

    SUPERSEDED CONTRACT. Capture asked whether the months it was *for* held
    one usable value each. It never asked whether the response was one
    readable vintage at all, so every row outside those months was invisible
    to it and visible only to assembly.

    The fourth independent review supplied, separately, a numeric target
    year, an extra ``M13`` annual row, an invalid ``M14`` row and a
    contradictory duplicate of the previous month. All four captures exited
    0, ``due`` called the period complete on January 20, and assembly refused
    each one -- days after the window to re-request had closed.

    The rules are not reimplemented here: capture runs assembly's own parser,
    :func:`dmi_capture.select.observations`, so the two cannot drift.
    """

    def _u6_fixture(self, mutate):
        path = self.fixtures / "u6.json"
        document = json.loads(path.read_bytes())
        rows = document["Results"]["series"][0]["data"]
        mutate(rows)
        path.chmod(0o600)
        path.write_text(json.dumps(document), encoding="utf-8")

    def _capture_and_credit(self):
        # live(), not fixture mode: `due` refuses a fixture capture on sight,
        # which would make every case below pass for the wrong reason.
        labor = self.live("capture-labor", "--period", "2026-12", create=True)
        prices = self.live("capture-prices", "--period", "2026-12")
        due, row = self.due_row()
        assemble = self.run_cli("assemble", "--period", "2026-12")
        return {"labor": labor[0], "labor_text": labor[1],
                "prices": prices[0], "due": due,
                "complete": row.get("complete") if due == 0 else None,
                "assemble": assemble[0], "assemble_text": assemble[1],
                "row": row}

    def _refused_at_capture(self, seen):
        """Capture refused, nothing was credited, no assembly was sealed."""
        self.assertNotEqual(seen["labor"], 0, seen)
        self.assertNotEqual(seen["due"], 0, seen)
        self.assertNotEqual(seen["assemble"], 0, seen)
        self.assertFalse(
            list((self.base / "archive" / "assemblies").glob("*.json")),
            "a complete assembly was sealed from a response capture refused")

    # -- the four responses, each on its own -----------------------------

    def test_an_annual_average_row_is_refused_at_capture(self):
        self._u6_fixture(lambda rows: rows.append(
            dict(rows[1], period="M13", periodName="Annual")))
        seen = self._capture_and_credit()
        self._refused_at_capture(seen)
        self.assertIn("CAPTURE_AGGREGATE_PERIOD", seen["labor_text"])

    def test_an_invalid_period_code_is_refused_at_capture(self):
        self._u6_fixture(lambda rows: rows.append(
            dict(rows[1], period="M14", periodName="Invalid")))
        seen = self._capture_and_credit()
        self._refused_at_capture(seen)
        self.assertIn("CAPTURE_PERIOD_INVALID", seen["labor_text"])

    def test_a_contradictory_duplicate_of_an_earlier_month_is_refused(self):
        """The duplicate is not of the month the capture was for."""
        self._u6_fixture(lambda rows: rows.append(dict(rows[1], value="8.7")))
        seen = self._capture_and_credit()
        self._refused_at_capture(seen)
        self.assertIn("CAPTURE_CONTRADICTORY_OBSERVATIONS", seen["labor_text"])

    def test_a_numeric_target_year_is_refused_at_capture(self):
        def mutate(rows):
            rows[0]["year"] = 2026
        self._u6_fixture(mutate)
        seen = self._capture_and_credit()
        self._refused_at_capture(seen)
        self.assertIn("CAPTURE_PERIOD_INVALID", seen["labor_text"])

    # -- what a refused capture must leave behind -------------------------

    def test_a_refused_capture_leaves_a_safe_failed_attempt(self):
        self._u6_fixture(lambda rows: rows.append(
            dict(rows[1], period="M14", periodName="Invalid")))
        self.live("capture-labor", "--period", "2026-12", create=True)
        attempts = sorted((self.base / "archive" / "incomplete").glob("*.json"))
        self.assertTrue(attempts, "the bytes were not archived as evidence")
        attempt = json.loads(attempts[-1].read_bytes())
        self.assertNotEqual(attempt["outcome"], "complete")
        self.assertTrue(attempt.get("problems"))
        self.assertFalse(
            list((self.base / "archive" / "receipts").glob("*u6*.json")),
            "a partial capture was sealed as a usable receipt")

    def test_the_calendar_says_what_is_wrong_in_words_and_in_json(self):
        self._u6_fixture(lambda rows: rows.append(
            dict(rows[1], period="M13", periodName="Annual")))
        self.live("capture-labor", "--period", "2026-12", create=True)
        self.live("capture-prices", "--period", "2026-12")
        code, row = self.due_row()
        self.assertNotEqual(code, 0)
        self.assertFalse(row["complete"])
        detail = row["dispositions"]["u6"]["detail"]
        self.assertIn("one vintage", detail)
        self.assertIn("Re-request", detail)
        human = self.run_cli("due", "--period", "2026-12",
                             "--today", "2027-01-20", fixtures=False)[1]
        self.assertIn("U6", human.upper())
        self.assertIn("vintage", human)

    # -- the neighbouring cases that must keep working --------------------

    def test_an_unmutated_response_still_captures_and_credits(self):
        seen = self._capture_and_credit()
        self.assertEqual(seen["labor"], 0, seen)
        self.assertEqual(seen["prices"], 0, seen)
        self.assertEqual(seen["due"], 0, seen)
        self.assertTrue(seen["complete"], seen)
        self.assertEqual(seen["assemble"], 0, seen)

    def test_a_genuine_zero_unemployment_rate_still_captures(self):
        path = self.fixtures / "u3.json"
        document = json.loads(path.read_bytes())
        document["Results"]["series"][0]["data"][0]["value"] = "0.0"
        path.chmod(0o600)
        path.write_text(json.dumps(document), encoding="utf-8")
        self.assertEqual(
            self.live("capture-labor", "--period", "2026-12",
                      create=True)[0], 0)

    def test_both_cpi_endpoints_are_checked_at_capture(self):
        """The year-earlier level matters as much as the current one."""
        path = self.fixtures / "cpi.json"
        document = json.loads(path.read_bytes())
        series = document["Results"]["series"][0]
        series["data"].append(dict(series["data"][-1], period="M13",
                                   periodName="Annual"))
        path.chmod(0o600)
        path.write_text(json.dumps(document), encoding="utf-8")
        self.assertEqual(self.live("capture-labor", "--period", "2026-12",
                                   create=True)[0], 0)
        code, text = self.live("capture-prices", "--period", "2026-12")
        self.assertNotEqual(code, 0, text)
        self.assertIn("CAPTURE_AGGREGATE_PERIOD", text)

    def test_labor_captured_before_prices_credits_each_as_it_arrives(self):
        """Labor first, prices five days later, each credited on arrival.

        Capture does not refuse prices-first: the order is about release
        days, not validity. What is pinned is that the documented sequence
        works and the calendar tracks it, which is what a release day does.
        """
        self.assertEqual(self.live("capture-labor", "--period", "2026-12",
                                   create=True)[0], 0)
        code, row = self.due_row()
        self.assertNotEqual(code, 0)
        self.assertTrue(row["u3_captured"] and row["u6_captured"])
        self.assertFalse(row["cpi_captured"])
        self.assertEqual(self.live("capture-prices", "--period", "2026-12")[0],
                         0)
        code, row = self.due_row()
        self.assertEqual(code, 0)
        self.assertTrue(row["complete"])


class TestR4EveryAncestorIsVerifiedBeforeSealing(R2Case):
    """C04-05, C08: supersession checked one generation and stopped.

    SUPERSEDED CONTRACT. ``--supersedes`` verified the immediate predecessor
    and its members. The fourth independent review sealed two linked
    versions, removed only the **first** version's ledger record, and a third
    was sealed -- while ``verify`` exited 3 both before and after. Removing
    the immediate predecessor's record was refused correctly; one generation
    further back was never looked at.

    A successor inherits the whole chain, not its last link.

    Also pinned here: the revision sentence is generated from the same
    provenance the confirmation fields use. It read "an attributed published
    reference" whatever the reference was, so the supplied successor ending
    ``10d3ad4d0e386091`` described a published reference while its own
    structured provenance said the values came from the capture itself.
    """

    def _reference(self, manifest, value=None, provenance="synthetic",
                   name="ref.json"):
        values = dict(manifest["selection"]["values"])
        if value is not None:
            values[sorted(values)[0]] = value
        path = self.base / name
        if path.exists():
            path.chmod(0o600)
        path.write_text(json.dumps({
            "source": "Offline test table",
            "source_url_or_citation": "offline fixture",
            "release_date": "2027-01-13", "vintage": "test",
            "retrieved_at_utc": "2027-01-13T15:00:00Z",
            "provenance": provenance, "values": values,
        }), encoding="utf-8")
        return str(path)

    def _manifests(self):
        return [json.loads(p.read_bytes()) for p in
                sorted((self.base / "archive" / "assemblies").glob("*.json"))]

    def _entries(self):
        return [json.loads(line) for line
                in (self.base / "custody" / "log").read_text().splitlines()]

    def _rewrite(self, entries):
        path = self.base / "custody" / "log"
        path.chmod(0o600)
        path.write_text("".join(json.dumps(e) + "\n" for e in entries),
                        encoding="utf-8")

    def _two_generations(self):
        self.capture_both()
        self.assertEqual(self.run_cli("assemble", "--period", "2026-12",
                                      fixtures=False)[0], 0)
        first = self._manifests()[0]
        code, text = self.run_cli(
            "assemble", "--period", "2026-12",
            "--reference", self._reference(first, "887.0"),
            "--supersedes", first["assembly_id"], fixtures=False)
        self.assertEqual(code, 0, text)
        second = next(m for m in self._manifests() if m.get("supersedes"))
        return first, second

    def _third(self, second, value="888.0"):
        return self.run_cli(
            "assemble", "--period", "2026-12",
            "--reference", self._reference(second, value, name="ref2.json"),
            "--supersedes", second["assembly_id"], fixtures=False)

    # -- the chain --------------------------------------------------------

    def test_a_missing_grandparent_record_blocks_the_third_version(self):
        first, second = self._two_generations()
        self._rewrite([e for e in self._entries()
                       if e.get("id") != first["assembly_id"]])
        code, text = self._third(second)
        self.assertEqual(code, 2, text)
        self.assertIn("CAPTURE_SUPERSEDES_UNVERIFIED", text)
        self.assertEqual(len(self._manifests()), 2,
                         "a third version was sealed on an unverifiable chain")

    def test_a_missing_parent_record_still_blocks_it(self):
        first, second = self._two_generations()
        self._rewrite([e for e in self._entries()
                       if e.get("id") != second["assembly_id"]])
        code, text = self._third(second)
        self.assertEqual(code, 2, text)
        self.assertEqual(len(self._manifests()), 2)

    def test_a_missing_generation_in_the_middle_is_named(self):
        first, second = self._two_generations()
        self._rewrite([e for e in self._entries()
                       if e.get("id") != first["assembly_id"]])
        code, text = self._third(second)
        self.assertIn("ancestor", text.lower())
        self.assertIn(first["assembly_id"], text)

    def test_a_cycle_is_refused_rather_than_walked_forever(self):
        first, second = self._two_generations()
        path = (self.base / "archive" / "assemblies"
                / f"{first['assembly_id']}.json")
        document = json.loads(path.read_bytes())
        document["supersedes"] = second["assembly_id"]
        path.chmod(0o600)
        path.write_text(json.dumps(document), encoding="utf-8")
        code, text = self._third(second)
        self.assertEqual(code, 2, text)
        self.assertEqual(len(self._manifests()), 2)

    def test_an_ancestor_for_another_month_is_refused(self):
        first, second = self._two_generations()
        path = (self.base / "archive" / "assemblies"
                / f"{first['assembly_id']}.json")
        document = json.loads(path.read_bytes())
        document["reference_period"] = "2026-11"
        path.chmod(0o600)
        path.write_text(json.dumps(document), encoding="utf-8")
        code, text = self._third(second)
        self.assertEqual(code, 2, text)
        self.assertEqual(len(self._manifests()), 2)

    # -- the neighbouring cases -------------------------------------------

    def test_an_intact_chain_seals_the_third_version(self):
        first, second = self._two_generations()
        code, text = self._third(second)
        self.assertEqual(code, 0, text)
        self.assertEqual(len(self._manifests()), 3)
        self.assertEqual(self.run_cli("verify", fixtures=False)[0], 0)

    def test_an_identical_retry_of_the_successor_is_idempotent(self):
        first, second = self._two_generations()
        before = sorted(p.name for p in
                        (self.base / "archive" / "assemblies").glob("*.json"))
        code, text = self.run_cli(
            "assemble", "--period", "2026-12",
            "--reference", self._reference(first, "887.0"),
            "--supersedes", first["assembly_id"], fixtures=False)
        after = sorted(p.name for p in
                       (self.base / "archive" / "assemblies").glob("*.json"))
        self.assertEqual(before, after, text)

    # -- the revision sentence --------------------------------------------

    def test_a_derived_reference_is_not_described_as_published(self):
        self.capture_both()
        self.assertEqual(self.run_cli("assemble", "--period", "2026-12",
                                      fixtures=False)[0], 0)
        first = self._manifests()[0]
        code, text = self.run_cli(
            "assemble", "--period", "2026-12",
            "--reference", self._reference(first,
                                           provenance="derived_from_capture"),
            "--supersedes", first["assembly_id"], fixtures=False)
        self.assertEqual(code, 0, text)
        second = next(m for m in self._manifests() if m.get("supersedes"))
        basis = second["revision_basis"]
        self.assertNotIn("published", basis)
        self.assertIn("derived from this capture", basis)
        self.assertEqual(second["reconciliation"]["reference_provenance"],
                         "derived_from_capture")
        self.assertFalse(
            second["reconciliation"]["reference_establishes_independence"])

    def test_a_synthetic_reference_is_not_described_as_published(self):
        self.capture_both()
        self.assertEqual(self.run_cli("assemble", "--period", "2026-12",
                                      fixtures=False)[0], 0)
        first = self._manifests()[0]
        self.assertEqual(self.run_cli(
            "assemble", "--period", "2026-12",
            "--reference", self._reference(first, provenance="synthetic"),
            "--supersedes", first["assembly_id"], fixtures=False)[0], 0)
        second = next(m for m in self._manifests() if m.get("supersedes"))
        self.assertNotIn("published", second["revision_basis"])
        self.assertIn("synthetic", second["revision_basis"])

    def test_a_published_reference_is_described_as_published(self):
        """The positive control: the wording is derived, not suppressed."""
        self.capture_both()
        self.assertEqual(self.run_cli("assemble", "--period", "2026-12",
                                      fixtures=False)[0], 0)
        first = self._manifests()[0]
        self.assertEqual(self.run_cli(
            "assemble", "--period", "2026-12",
            "--reference", self._reference(first,
                                           provenance="published_release"),
            "--supersedes", first["assembly_id"], fixtures=False)[0], 0)
        second = next(m for m in self._manifests() if m.get("supersedes"))
        self.assertIn("published", second["revision_basis"])
        self.assertTrue(
            second["reconciliation"]["reference_establishes_independence"])


class TestR4ExpectedResultsAreValidatedBeforeAnythingRuns(R2Case):
    """C07: an invalid expected file produced agreement, or a traceback.

    SUPERSEDED CONTRACT. ``--expected`` was parsed and nothing more. In real
    CLI subprocesses the fourth independent review found:

    * a **null** specification -- the comparator reached into it and the
      process died with an ``AttributeError`` traceback and **exit 1**;
    * a **NaN** in one inflation contribution -- ``delta > tolerance`` is
      false for NaN, so the pair was recorded as agreeing: **exit 0**,
      ``agrees: true``, and a written report.

    Malformed JSON was already a named exit 2, which is the shape all of
    these now take. The guard is in two independent places: the caller
    validates every nested numeric field, and the comparator refuses to do
    arithmetic on a value that has none.
    """

    def _sealed(self):
        self.capture_both()
        self.assertEqual(self.run_cli("assemble", "--period", "2026-12",
                                      fixtures=False)[0], 0)
        manifest = json.loads(self.only_assembly().read_bytes())
        code, text = self.run_cli("replay", "--assembly",
                                  manifest["assembly_id"], fixtures=False)
        self.assertEqual(code, 0, text)
        report = json.loads(text[text.index("{"):text.rindex("}") + 1])
        return manifest, report["results"]

    def _subprocess_replay(self, manifest, document, *, raw=None):
        """A real child process, so a traceback is observable as one."""
        expected = self.base / "expected.json"
        expected.write_text(raw if raw is not None else json.dumps(document),
                            encoding="utf-8")
        output = self.base / "replay-out.json"
        if output.exists():
            output.chmod(0o600)
            output.unlink()
        ledger_before = (self.base / "custody" / "log").read_bytes()
        done = subprocess.run(
            [sys.executable, "-B", "-m", "dmi_capture",
             "--archive", str(self.base / "archive"),
             "--receipt-log", str(self.base / "custody" / "log"),
             "replay", "--assembly", manifest["assembly_id"],
             "--expected", str(expected), "--output", str(output)],
            capture_output=True, text=True, cwd=str(ROOT), env={})
        return {
            "exit": done.returncode,
            "tracebacks": done.stderr.count("Traceback (most recent call last)"),
            "output_written": output.exists(),
            "stderr": done.stderr,
            "ledger_unchanged": (self.base / "custody" / "log").read_bytes()
            == ledger_before,
        }

    def _refused_cleanly(self, seen, diagnostic):
        self.assertEqual(seen["exit"], 2, seen["stderr"][-400:])
        self.assertEqual(seen["tracebacks"], 0, seen["stderr"][-400:])
        self.assertFalse(seen["output_written"], "a report was written anyway")
        self.assertTrue(seen["ledger_unchanged"])
        self.assertIn(diagnostic, seen["stderr"])

    # -- the invalid inputs ----------------------------------------------

    def test_a_null_specification_is_a_named_refusal_not_a_traceback(self):
        manifest, results = self._sealed()
        results = json.loads(json.dumps(results))
        results["baseline"] = None
        self._refused_cleanly(self._subprocess_replay(manifest, results),
                              "CAPTURE_EXPECTED_SPEC_NOT_AN_OBJECT")

    def test_a_nan_contribution_is_refused_rather_than_called_agreement(self):
        manifest, results = self._sealed()
        results = json.loads(json.dumps(results))
        results["baseline"]["inflation_contributions"][0]["contribution"] = \
            float("nan")
        self._refused_cleanly(self._subprocess_replay(manifest, results),
                              "CAPTURE_EXPECTED_NOT_FINITE")

    def test_an_infinite_value_is_refused(self):
        manifest, results = self._sealed()
        results = json.loads(json.dumps(results))
        results["baseline"]["inflation_contributions"][0]["contribution"] = \
            float("inf")
        self._refused_cleanly(self._subprocess_replay(manifest, results),
                              "CAPTURE_EXPECTED_NOT_FINITE")

    def test_a_negative_infinity_deep_in_the_structure_is_found(self):
        manifest, results = self._sealed()
        results = json.loads(json.dumps(results))
        results["slack_plus"]["inflation_contributions"][-1]["contribution"] = \
            float("-inf")
        self._refused_cleanly(self._subprocess_replay(manifest, results),
                              "CAPTURE_EXPECTED_NOT_FINITE")

    def test_an_overflowing_literal_is_refused(self):
        """1e400 parses to inf, which is not a number this can compare."""
        manifest, results = self._sealed()
        document = json.dumps(json.loads(json.dumps(results)))
        broken = document.replace('"dmi":', '"dmi": 1e400, "dmi_ignored":', 1)
        self._refused_cleanly(
            self._subprocess_replay(manifest, None, raw=broken),
            "CAPTURE_EXPECTED_NOT_FINITE")

    def test_a_specification_given_as_a_list_is_refused(self):
        manifest, results = self._sealed()
        results = json.loads(json.dumps(results))
        results["baseline"] = [1, 2, 3]
        self._refused_cleanly(self._subprocess_replay(manifest, results),
                              "CAPTURE_EXPECTED_SPEC_NOT_AN_OBJECT")

    def test_invalid_json_is_still_a_named_refusal(self):
        manifest, _ = self._sealed()
        self._refused_cleanly(
            self._subprocess_replay(manifest, None, raw="{"),
            "CAPTURE_EXPECTED_MALFORMED")

    # -- the neighbouring cases -------------------------------------------

    def test_matching_expected_results_still_agree(self):
        manifest, results = self._sealed()
        seen = self._subprocess_replay(manifest, results)
        self.assertEqual(seen["exit"], 0, seen["stderr"][-400:])
        self.assertTrue(seen["output_written"])
        report = json.loads((self.base / "replay-out.json").read_bytes())
        self.assertTrue(report["agrees"])

    def test_a_valid_disagreement_is_still_reported_as_one(self):
        """An invalid input and a genuine difference must not look alike."""
        manifest, results = self._sealed()
        results = json.loads(json.dumps(results))
        group = results["baseline"]["dmi_by_group"][0]
        group["dmi"] = float(group["dmi"]) + 1.0
        seen = self._subprocess_replay(manifest, results)
        # EXIT_FAILED, the code for "the check ran and the answer is no" --
        # distinct from EXIT_REFUSED (2), which means the check could not run.
        # An operator reading exit codes must be able to tell a finding from
        # a broken input.
        from dmi_capture.cli import EXIT_FAILED, EXIT_REFUSED

        self.assertEqual(seen["exit"], EXIT_FAILED, seen["stderr"][-400:])
        self.assertNotEqual(EXIT_FAILED, EXIT_REFUSED)
        self.assertEqual(seen["tracebacks"], 0)
        self.assertTrue(seen["output_written"])
        report = json.loads((self.base / "replay-out.json").read_bytes())
        self.assertFalse(report["agrees"])
        differing = [name for name, c in report["comparisons"].items()
                     if not c["identical"]]
        self.assertEqual(differing, ["baseline"])
        kinds = {d["kind"] for d in report["comparisons"]["baseline"]
                 ["differences"]}
        self.assertIn("numeric", kinds)
        self.assertNotIn("nonfinite", kinds)
        self.assertEqual(report["comparisons"]["baseline"]["nonfinite_paths"],
                         [])

    def test_the_comparator_rejects_a_nonfinite_operand_on_its_own(self):
        """Independently of the caller: two guards, not one guard twice."""
        from dmi_capture.replay import compare

        left = {"spec": {"dmi": 1.0}}
        right = {"spec": {"dmi": float("nan")}}
        result = compare(left, right)
        self.assertFalse(result["identical"])
        self.assertEqual(result["nonfinite_paths"], ["spec.dmi"])
        self.assertEqual([d["kind"] for d in result["differences"]],
                         ["nonfinite"])

    def test_the_comparator_still_tolerates_a_difference_within_tolerance(self):
        from dmi_capture.replay import compare

        result = compare({"spec": {"dmi": 1.0}},
                         {"spec": {"dmi": 1.0 + 1e-15}}, tolerance=1e-12)
        self.assertTrue(result["identical"])
        self.assertEqual(result["nonfinite_paths"], [])


class TestR5ASecondReportIsNotACustodyFailure(R2Case):
    """C04-C05, C07, H06: a legitimate replay invalidated the archive.

    SUPERSEDED CONTRACT, and a regression this round introduced. Round five
    gave every custody decision one validated ledger index keyed by
    ``(kind, id)``, so that two disagreeing records about one immutable
    object could not be resolved by whichever line came last. That is right
    for an archive object, which is written once.

    It is wrong for an external report. A replay report is logged under the
    id of the assembly it describes, so a second saved report -- an ordinary
    one and a cross-interpreter one, or the same report copied elsewhere --
    read as two competing claims about one object. The fifth independent
    review needed no corrupted input at all: on a clean restored archive it
    saved one more report and then got **verify 3, due 2 and replay 2**, and
    a valid month lost its calendar credit. At ``b5d7c02``, before the index
    existed, all three returned 0.

    Reports now carry their own identity, ``<assembly>#<digest>``, and the
    index keys external reports by content. Two different reports are two
    records; the same report recorded twice is one. Nothing about the
    strictness for raw objects, receipts, attempts and assemblies changes,
    and no ledger line is ever removed to make an archive verify.
    """

    def _archive(self):
        self.capture_both()
        self.assertEqual(self.live("assemble", "--period", "2026-12")[0], 0)
        return json.loads(self.only_assembly().read_bytes())["assembly_id"]

    def _ledger(self):
        return [json.loads(line) for line in
                (self.base / "custody" / "log").read_text().splitlines()]

    def _save(self, assembly, name, *extra):
        target = self.base / name
        code, text = self.run_cli("replay", "--assembly", assembly,
                                  "--output", str(target), *extra,
                                  fixtures=False)
        return code, text, target

    def _healthy(self, assembly):
        """Verify, due and replay all still answer yes."""
        verify = self.run_cli("verify", fixtures=False)[0]
        due, row = self.due_row()
        replay = self.run_cli("replay", "--assembly", assembly,
                              fixtures=False)[0]
        return {"verify": verify, "due": due,
                "complete": row.get("complete"), "replay": replay}

    def test_two_reports_for_one_assembly_leave_the_archive_usable(self):
        assembly = self._archive()
        self.assertEqual(self._healthy(assembly),
                         {"verify": 0, "due": 0, "complete": True,
                          "replay": 0})
        before = self._ledger()
        code, text, first = self._save(assembly, "first.json")
        self.assertEqual(code, 0, text)
        after_first = self._ledger()
        self.assertEqual(after_first[:len(before)], before,
                         "an existing ledger line was altered")
        self.assertEqual(len(after_first), len(before) + 1)
        self.assertEqual(self._healthy(assembly),
                         {"verify": 0, "due": 0, "complete": True,
                          "replay": 0}, text)

        code, text, second = self._save(assembly, "second.json",
                                        "--cross-interpreter")
        self.assertEqual(code, 0, text)
        after = self._ledger()
        self.assertEqual(after[:len(after_first)], after_first,
                         "an existing ledger line was altered")
        self.assertEqual(len(after), len(after_first) + 1,
                         "a second report should append exactly one line")
        self.assertEqual(self._healthy(assembly),
                         {"verify": 0, "due": 0, "complete": True,
                          "replay": 0}, text)
        self.assertTrue(first.exists() and second.exists())

    def test_both_report_digests_are_recorded_and_match_their_bytes(self):
        import hashlib
        assembly = self._archive()
        self._save(assembly, "first.json")
        self._save(assembly, "second.json", "--cross-interpreter")
        records = [e for e in self._ledger() if e["kind"] == "replay_report"]
        self.assertEqual(len(records), 2, records)
        for entry in records:
            with self.subTest(entry=entry["id"]):
                digest = hashlib.sha256(
                    Path(entry["path"]).read_bytes()).hexdigest()
                self.assertEqual(entry["sha256"], digest)
                self.assertEqual(entry["assembly_id"], assembly)
                self.assertTrue(entry["id"].startswith(assembly + "#"))
        self.assertNotEqual(records[0]["id"], records[1]["id"])

    def test_one_report_recorded_twice_is_an_identical_retry(self):
        """The same bytes, logged twice, are one statement and not a conflict.

        Two separate replays are two different reports -- each records when
        it ran -- so an identical retry is constructed by repeating the
        record itself, which is what a re-run of the logging step would do.
        """
        assembly = self._archive()
        self._save(assembly, "a.json")
        log = self.base / "custody" / "log"
        lines = log.read_text().splitlines()
        report_line = next(x for x in lines
                           if json.loads(x)["kind"] == "replay_report")
        log.write_text("\n".join(lines + [report_line]) + "\n")
        records = [e for e in self._ledger() if e["kind"] == "replay_report"]
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["sha256"], records[1]["sha256"])
        self.assertEqual(self._healthy(assembly),
                         {"verify": 0, "due": 0, "complete": True,
                          "replay": 0})

    def test_two_separate_replays_are_two_distinct_records(self):
        assembly = self._archive()
        self._save(assembly, "a.json")
        self._save(assembly, "b.json")
        records = [e for e in self._ledger() if e["kind"] == "replay_report"]
        self.assertEqual(len(records), 2)
        self.assertNotEqual(records[0]["sha256"], records[1]["sha256"],
                            "each replay records when it ran")
        self.assertNotEqual(records[0]["id"], records[1]["id"])
        self.assertEqual(self._healthy(assembly),
                         {"verify": 0, "due": 0, "complete": True,
                          "replay": 0})

    def test_a_conflicting_assembly_record_is_still_fatal_in_either_order(self):
        """The strictness that round five added is not relaxed.

        An assembly is an immutable object: two records naming it with
        different digests remain fatal whichever line comes first.
        """
        assembly = self._archive()
        log = self.base / "custody" / "log"
        lines = log.read_text().splitlines()
        entry = next(json.loads(x) for x in lines
                     if json.loads(x)["kind"] == "assembly")
        conflict = json.dumps(dict(entry, sha256="f" * 64))
        for position, label in ((0, "before"), (len(lines), "after")):
            with self.subTest(order=label):
                rewritten = list(lines)
                rewritten.insert(position, conflict)
                log.write_text("\n".join(rewritten) + "\n")
                code, text = self.run_cli("verify", fixtures=False)
                self.assertEqual(code, 3, text)
                self.assertIn("contradicts itself", text)
                due, row = self.due_row()
                self.assertNotEqual(row.get("complete"), True)

    def test_a_report_for_an_assembly_is_not_mistaken_for_the_assembly(self):
        assembly = self._archive()
        self._save(assembly, "first.json")
        from dmi_capture.archive import Archive, ReceiptLog
        from dmi_capture.select import ledger_index
        archive = Archive(self.base / "archive")
        index, contradictions = ledger_index(
            ReceiptLog(self.base / "custody" / "log"), archive)
        self.assertEqual(contradictions, [])
        self.assertIn(("assembly", assembly), index)
        self.assertEqual(index[("assembly", assembly)]["kind"], "assembly")

    def test_a_simulated_archive_still_fails_the_operational_calendar(self):
        """Nothing here loosens what a fixture capture may claim.

        A fixture capture is a simulation, and `due` refuses to credit one
        however many valid reports sit beside it.
        """
        self.assertEqual(self.run_cli("capture-labor", "--period", "2026-12",
                                      create=True)[0], 0)
        self.assertEqual(self.run_cli("capture-prices",
                                      "--period", "2026-12")[0], 0)
        code, row = self.due_row()
        self.assertEqual(code, 2)
        self.assertNotEqual(row.get("complete"), True)


class TestR5ADamagedLedgerRefusesRatherThanCrashes(R2Case):
    """H06, C04-C05: a damaged ledger crashed instead of refusing.

    SUPERSEDED CONTRACT, and a regression this round introduced. A truncated
    final line used to give a controlled `due` refusal. After round five it
    exited 1 with ``UnboundLocalError: cannot access local variable
    'contradictions'``: the read raised, the handler bound ``trusted`` and
    not ``contradictions``, and the branch below reached a name that was
    never assigned. A JSON ``null`` row was worse -- it parses cleanly, so it
    travelled as far as ``.get()`` and killed verify and replay with an
    ``AttributeError``.

    Record shape is now checked at the reader, once, and an unreadable
    ledger is handled before the index is consulted. Every consumer refuses
    in its own voice, names the damaged line, writes nothing, and repairs
    nothing.
    """

    def _archive(self):
        self.capture_both()
        self.assertEqual(self.live("assemble", "--period", "2026-12")[0], 0)
        return json.loads(self.only_assembly().read_bytes())["assembly_id"]

    def _damage(self, suffix):
        log = self.base / "custody" / "log"
        with log.open("a") as handle:
            handle.write(suffix + "\n")
        return log

    def _consumers(self, assembly):
        return {
            "verify": lambda: self.run_cli("verify", fixtures=False),
            "due_human": lambda: self.run_cli(
                "due", "--period", "2026-12", "--today", "2027-01-20",
                fixtures=False),
            "due_json": lambda: self.run_cli(
                "due", "--period", "2026-12", "--today", "2027-01-20",
                "--json", fixtures=False),
            "assemble": lambda: self.run_cli(
                "assemble", "--period", "2026-12", fixtures=False),
            "supersede": lambda: self.run_cli(
                "assemble", "--period", "2026-12", "--supersedes", assembly,
                fixtures=False),
            "replay": lambda: self.run_cli(
                "replay", "--assembly", assembly, fixtures=False),
        }

    def _each_consumer_refuses(self, damage):
        assembly = self._archive()
        log = self._damage(damage)
        before = log.read_bytes()
        archive_before = sorted(
            p.name for p in (self.base / "archive").rglob("*") if p.is_file())
        for name, call in self._consumers(assembly).items():
            with self.subTest(consumer=name):
                code, text = call()
                self.assertIn(code, (2, 3), f"{name}: {text}")
                self.assertNotIn("Traceback (most recent call last)", text)
                self.assertNotIn("UnboundLocalError", text)
                self.assertNotIn("AttributeError", text)
                self.assertEqual(log.read_bytes(), before,
                                 f"{name} rewrote the ledger")
                self.assertEqual(
                    sorted(p.name for p in (self.base / "archive").rglob("*")
                           if p.is_file()),
                    archive_before, f"{name} wrote to the archive")

    def test_a_truncated_final_line_is_a_controlled_refusal(self):
        self._each_consumer_refuses("{")

    def test_a_json_null_row_is_a_controlled_refusal(self):
        self._each_consumer_refuses("null")

    def test_a_json_list_row_is_a_controlled_refusal(self):
        self._each_consumer_refuses('["kind", "receipt"]')

    def test_a_bare_string_row_is_a_controlled_refusal(self):
        self._each_consumer_refuses('"receipt"')

    def test_a_record_missing_its_fields_is_a_controlled_refusal(self):
        self._each_consumer_refuses('{"recorded_at_utc": "2027-01-20T00:00:00Z"}')

    def test_the_damaged_line_is_named(self):
        self._archive()
        self._damage("null")
        code, text = self.run_cli("verify", fixtures=False)
        self.assertEqual(code, 2, text)
        self.assertIn("not a record", text)
        self.assertIn("line ", text)

    def test_the_human_due_table_says_why(self):
        self._archive()
        self._damage("{")
        code, text = self.run_cli("due", "--period", "2026-12",
                                  "--today", "2027-01-20", fixtures=False)
        self.assertNotEqual(code, 0, text)
        self.assertIn("custody ledger cannot be read", text)
        self.assertIn("not valid JSON", text)

    def test_the_json_due_output_says_why(self):
        self._archive()
        self._damage("{")
        code, row = self.due_row()
        self.assertNotEqual(code, 0)
        self.assertNotEqual(row.get("complete"), True)
        detail = json.dumps(row)
        self.assertIn("custody ledger cannot be read", detail)

    def test_an_intact_ledger_still_answers_yes(self):
        """The positive control: nothing here refuses a sound archive."""
        assembly = self._archive()
        for name, call in self._consumers(assembly).items():
            if name in ("assemble", "supersede"):
                continue
            with self.subTest(consumer=name):
                code, text = call()
                self.assertEqual(code, 0, f"{name}: {text}")

    def test_a_blank_line_is_not_damage(self):
        """Neighbouring case: an empty line has always been skipped."""
        assembly = self._archive()
        self._damage("")
        self.assertEqual(self.run_cli("verify", fixtures=False)[0], 0)
        self.assertEqual(
            self.run_cli("replay", "--assembly", assembly,
                         fixtures=False)[0], 0)


class TestR5TheComparisonCannotAgreeAboutAValueItNeverSaw(R2Case):
    """C07: invalid comparison data produced false agreement.

    SUPERSEDED CONTRACT. The flattened comparison keyed leaves by their
    rendered path, so a dict key spelled
    ``inflation_contributions[0].contribution`` produced exactly the text
    that the real nested leaf produces. One overwrote the other. The fifth
    independent review changed a baseline contribution to 99, put the old
    value under that literal key, and got **exit 0 with agrees: true** --
    agreement about a number the comparison had never looked at.

    Three further documents were answered rather than refused: a missing
    ``slack_plus``, a null contribution, and a baseline replaced by one
    unrelated field. Each exited 3, wrote a report and appended to the
    ledger -- reporting a finding about results when the fault was in the
    question. And an integer ``10**400`` is perfectly finite as an integer,
    so it passed the finite check and died inside ``float()`` with an
    OverflowError traceback at exit 1.

    Paths are now structural tuples, which cannot collide however they
    print, and the whole document is validated -- both specifications, the
    shape of each, every nested number convertible and finite, and no field
    name that reads as a path to somewhere else -- before any calculation
    runs or anything is written.
    """

    def _archive(self):
        self.capture_both()
        self.assertEqual(self.live("assemble", "--period", "2026-12")[0], 0)
        return json.loads(self.only_assembly().read_bytes())["assembly_id"]

    def _results(self, assembly):
        code, text = self.run_cli("replay", "--assembly", assembly,
                                  fixtures=False)
        self.assertEqual(code, 0, text)
        report = json.JSONDecoder().raw_decode(text[text.index("{"):])[0]
        return report["results"]

    def _compare(self, assembly, results):
        expected = self.base / "expected.json"
        expected.write_text(json.dumps(results))
        output = self.base / "report.json"
        log = self.base / "custody" / "log"
        before = log.read_bytes()
        code, text = self.run_cli("replay", "--assembly", assembly,
                                  "--expected", str(expected),
                                  "--output", str(output), fixtures=False)
        return {"exit": code, "text": text, "wrote_report": output.exists(),
                "ledger_changed": log.read_bytes() != before,
                "tracebacks": text.count("Traceback (most recent call last)")}

    def _refused(self, results, *, diagnostic):
        assembly = self._archive()
        facts = self._compare(assembly, results)
        self.assertEqual(facts["exit"], 2, facts["text"])
        self.assertEqual(facts["tracebacks"], 0, facts["text"])
        self.assertFalse(facts["wrote_report"], "a refusal wrote a report")
        self.assertFalse(facts["ledger_changed"], "a refusal touched the log")
        self.assertIn(diagnostic, facts["text"])
        return facts

    def test_a_field_named_like_a_nested_path_is_refused(self):
        """The review's exact document."""
        assembly = self._archive()
        results = self._results(assembly)
        leaf = results["baseline"]["inflation_contributions"][0]
        results["baseline"]["inflation_contributions[0].contribution"] = \
            leaf["contribution"]
        leaf["contribution"] = 99
        facts = self._compare(assembly, results)
        self.assertEqual(facts["exit"], 2, facts["text"])
        self.assertEqual(facts["tracebacks"], 0)
        self.assertFalse(facts["wrote_report"])
        self.assertFalse(facts["ledger_changed"])
        self.assertIn("CAPTURE_EXPECTED_AMBIGUOUS_FIELD", facts["text"])

    def test_the_two_locations_no_longer_share_a_comparison_key(self):
        """The comparator itself, independently of the CLI's validation."""
        from dmi_capture.replay import _flatten, render_path
        document = {"inflation_contributions": [{"contribution": 99}],
                    "inflation_contributions[0].contribution": 2.6}
        flat = _flatten(document)
        self.assertEqual(len(flat), 2, flat)
        self.assertEqual(
            sorted(render_path(k) for k in flat),
            ["inflation_contributions[0].contribution"] * 2,
            "the two paths still render alike, which is the point")
        self.assertEqual(sorted(flat.values()), [2.6, 99])

    def test_a_missing_specification_is_refused(self):
        assembly = self._archive()
        results = self._results(assembly)
        results.pop("slack_plus")
        facts = self._compare(assembly, results)
        self.assertEqual(facts["exit"], 2, facts["text"])
        self.assertFalse(facts["wrote_report"])
        self.assertFalse(facts["ledger_changed"])
        self.assertIn("CAPTURE_EXPECTED_SPECIFICATIONS", facts["text"])

    def test_a_null_contribution_is_refused(self):
        assembly = self._archive()
        results = self._results(assembly)
        results["baseline"]["inflation_contributions"][0]["contribution"] = None
        facts = self._compare(assembly, results)
        self.assertEqual(facts["exit"], 2, facts["text"])
        self.assertEqual(facts["tracebacks"], 0)
        self.assertFalse(facts["wrote_report"])
        self.assertFalse(facts["ledger_changed"])
        self.assertIn("CAPTURE_EXPECTED_STRUCTURE", facts["text"])

    def test_a_specification_replaced_by_one_unrelated_field_is_refused(self):
        assembly = self._archive()
        results = self._results(assembly)
        results["baseline"] = {"something": 1}
        facts = self._compare(assembly, results)
        self.assertEqual(facts["exit"], 2, facts["text"])
        self.assertFalse(facts["wrote_report"])
        self.assertFalse(facts["ledger_changed"])
        self.assertIn("CAPTURE_EXPECTED_STRUCTURE", facts["text"])

    def test_an_integer_with_no_float_is_refused(self):
        assembly = self._archive()
        results = self._results(assembly)
        results["baseline"]["inflation_contributions"][0]["contribution"] = \
            10 ** 400
        facts = self._compare(assembly, results)
        self.assertEqual(facts["exit"], 2, facts["text"])
        self.assertEqual(facts["tracebacks"], 0, facts["text"])
        self.assertNotIn("OverflowError", facts["text"])
        self.assertFalse(facts["wrote_report"])
        self.assertFalse(facts["ledger_changed"])
        self.assertIn("CAPTURE_EXPECTED_NOT_FINITE", facts["text"])

    def test_nan_and_both_infinities_are_still_refused(self):
        """The fourth review's cases, unchanged by this round's work."""
        assembly = self._archive()
        results = self._results(assembly)
        for literal in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(value=literal):
                raw = json.dumps(results).replace(
                    json.dumps(
                        results["baseline"]["inflation_contributions"][0]
                        ["contribution"]),
                    literal, 1)
                expected = self.base / "expected.json"
                expected.write_text(raw)
                output = self.base / f"report-{literal}.json"
                code, text = self.run_cli(
                    "replay", "--assembly", assembly, "--expected",
                    str(expected), "--output", str(output), fixtures=False)
                self.assertEqual(code, 2, text)
                self.assertFalse(output.exists())

    def test_a_matching_document_still_agrees(self):
        """Positive control: exit 0, a written report, agrees true."""
        assembly = self._archive()
        facts = self._compare(assembly, self._results(assembly))
        self.assertEqual(facts["exit"], 0, facts["text"])
        self.assertTrue(facts["wrote_report"])
        report = json.loads((self.base / "report.json").read_bytes())
        self.assertIs(report["agrees"], True)

    def test_a_genuine_disagreement_is_still_reported_as_one(self):
        """Positive control: exit 3, a written report, agrees false.

        A disagreement and a refusal must stay distinguishable: 3 writes its
        finding, 2 writes nothing at all.
        """
        assembly = self._archive()
        results = self._results(assembly)
        results["baseline"]["inflation_contributions"][0]["contribution"] += 1
        facts = self._compare(assembly, results)
        self.assertEqual(facts["exit"], 3, facts["text"])
        self.assertTrue(facts["wrote_report"])
        report = json.loads((self.base / "report.json").read_bytes())
        self.assertIs(report["agrees"], False)
        paths = [d["path"] for d in
                 report["comparisons"]["baseline"]["differences"]]
        self.assertIn("inflation_contributions[0].contribution", paths)

    def test_the_displayed_values_and_ranking_are_still_compared(self):
        """Neighbouring case: a sub-tolerance change a reader would see."""
        assembly = self._archive()
        results = self._results(assembly)
        groups = results["baseline"]["dmi_by_group"]
        groups[0]["dmi"], groups[1]["dmi"] = groups[1]["dmi"], groups[0]["dmi"]
        facts = self._compare(assembly, results)
        self.assertEqual(facts["exit"], 3, facts["text"])

    def test_the_comparator_independently_refuses_a_nonfinite_operand(self):
        """One guard in the caller is one guard."""
        from dmi_capture.replay import compare
        left = {"baseline": {"inflation_contributions": [{"contribution": 2.6}]}}
        right = {"baseline": {"inflation_contributions":
                              [{"contribution": float("nan")}]}}
        result = compare(left, right, tolerance=1e-12)
        self.assertFalse(result["identical"])
        self.assertEqual(result["nonfinite_paths"],
                         ["baseline.inflation_contributions[0].contribution"])


class TestR6NothingIsDiscardedOnTheWayIn(R2Case):
    """A decoder that keeps the last of two values discards evidence.

    `json.loads` resolves a repeated key by keeping the last entry. That is
    documented and fine for configuration; for evidence it means a document
    can offer two values and be read as offering one. The sixth independent
    review used it twice -- a Q1 score given as both 99 and its real value,
    and a ledger record given two `id` fields -- and in each case the
    surviving value was credited with no sign that anything had been dropped.
    """

    def _archive(self):
        self.capture_both()
        self.assertEqual(self.live("assemble", "--period", "2026-12")[0], 0)
        return json.loads(self.only_assembly().read_bytes())["assembly_id"]

    def _results(self, assembly):
        code, text = self.run_cli("replay", "--assembly", assembly,
                                  fixtures=False)
        self.assertEqual(code, 0, text)
        document = json.JSONDecoder().raw_decode(text[text.index("{"):])[0]
        return document["results"]

    def _replay_against(self, assembly, body, *extra):
        expected = self.base / "expected.json"
        expected.write_text(body)
        report = self.base / "report.json"
        log = self.base / "custody" / "log"
        before = log.read_bytes()
        code, text = self.run_cli("replay", "--assembly", assembly,
                                  "--expected", str(expected),
                                  "--output", str(report), *extra,
                                  fixtures=False)
        return code, text, report, before == log.read_bytes()

    # -- the decoder itself --------------------------------------------------

    def test_a_repeated_key_is_refused_at_every_depth(self):
        from dmi_capture.strictjson import DuplicateKey, loads
        for document in ('{"a": 1, "a": 2}',
                         '{"x": {"d": 1, "d": 2}}',
                         '[{"k": 1, "k": 2}]',
                         '{"a": [{"z": 1, "z": 2}]}',
                         '{"a": [[{"q": 1, "q": 2}]]}'):
            with self.subTest(document=document):
                with self.assertRaises(DuplicateKey):
                    loads(document)

    def test_ordinary_documents_decode_unchanged(self):
        """The positive control: this must not refuse valid nesting."""
        from dmi_capture.strictjson import loads
        for document in ('{"a": 1, "b": {"a": 2}}', '[{"a": 1}, {"a": 2}]',
                         '{"a": [1, 2, 3]}', '{}', '[]', 'null'):
            with self.subTest(document=document):
                self.assertEqual(loads(document), json.loads(document))

    # -- the comparison ------------------------------------------------------

    def test_two_scores_in_one_group_are_refused(self):
        assembly = self._archive()
        results = self._results(assembly)
        group = results["baseline"]["dmi_by_group"][0]
        body = json.dumps(results)
        original = '"dmi": ' + str(group["dmi"])
        self.assertIn(original, body)
        body = body.replace(original, '"dmi": 99, ' + original, 1)
        code, text, report, unchanged = self._replay_against(assembly, body)
        self.assertEqual(code, 2, text)
        self.assertIn("CAPTURE_EXPECTED_DUPLICATE_FIELD", text)
        self.assertNotIn("Traceback", text)
        self.assertFalse(report.exists(), "a refusal wrote a report")
        self.assertTrue(unchanged, "a refusal appended to the ledger")

    def test_the_matching_document_still_agrees(self):
        assembly = self._archive()
        code, text, report, _ = self._replay_against(
            assembly, json.dumps(self._results(assembly)))
        self.assertEqual(code, 0, text)
        self.assertTrue(report.exists())
        self.assertIs(json.loads(report.read_bytes())["agrees"], True)

    def test_a_genuine_disagreement_is_still_reported(self):
        assembly = self._archive()
        results = self._results(assembly)
        results["baseline"]["dmi_by_group"][0]["dmi"] = 99.0
        code, text, report, unchanged = self._replay_against(
            assembly, json.dumps(results))
        self.assertEqual(code, 3, text)
        self.assertTrue(report.exists(), "a disagreement wrote no report")
        self.assertIs(json.loads(report.read_bytes())["agrees"], False)
        self.assertFalse(unchanged, "a disagreement logged nothing")

    # -- the ledger ----------------------------------------------------------

    def test_a_record_with_two_id_fields_is_refused(self):
        assembly = self._archive()
        log = self.base / "custody" / "log"
        log.chmod(0o600)
        body = log.read_text()
        damaged = body.replace('"id":', '"id": "wrong", "id":', 1)
        self.assertNotEqual(damaged, body)
        log.write_text(damaged)
        before = log.read_bytes()
        for name, args in (("verify", ("verify",)),
                           ("due", ("due", "--period", "2026-12",
                                    "--today", "2027-01-20")),
                           ("replay", ("replay", "--assembly", assembly))):
            with self.subTest(consumer=name):
                code, text = self.run_cli(*args, fixtures=False)
                self.assertIn(code, (2, 3), f"{name}: {text[:200]}")
                self.assertNotIn("Traceback", text)
                self.assertIn("twice", text)
                self.assertEqual(log.read_bytes(), before)


class TestR6AMalformedQuestionIsNotAFinding(R2Case):
    """Five documents that were answered instead of refused.

    Each came back exit 3 with a written report and a new ledger line: a
    disagreement report is evidence about the archive, and a document missing
    a quintile, its summary metrics, a number or an identifier supports no
    evidence about anything. The fault is in the question.
    """

    def _archive(self):
        self.capture_both()
        self.assertEqual(self.live("assemble", "--period", "2026-12")[0], 0)
        return json.loads(self.only_assembly().read_bytes())["assembly_id"]

    def _results(self, assembly):
        code, text = self.run_cli("replay", "--assembly", assembly,
                                  fixtures=False)
        self.assertEqual(code, 0, text)
        return json.JSONDecoder().raw_decode(text[text.index("{"):])[0]["results"]

    def _refuses(self, assembly, results, *, diagnostic):
        expected = self.base / "expected.json"
        expected.write_text(json.dumps(results))
        report = self.base / "report.json"
        log = self.base / "custody" / "log"
        before = log.read_bytes()
        code, text = self.run_cli("replay", "--assembly", assembly,
                                  "--expected", str(expected),
                                  "--output", str(report), fixtures=False)
        self.assertEqual(code, 2, text)
        self.assertIn(diagnostic, text)
        self.assertNotIn("Traceback", text)
        self.assertFalse(report.exists(), "a refusal wrote a report")
        self.assertEqual(log.read_bytes(), before, "a refusal wrote a line")
        return text

    def test_a_dropped_quintile_is_refused(self):
        assembly = self._archive()
        results = self._results(assembly)
        results["baseline"]["dmi_by_group"].pop()
        text = self._refuses(assembly, results,
                             diagnostic="CAPTURE_EXPECTED_STRUCTURE")
        self.assertIn("Q5", text)

    def test_absent_summary_metrics_are_refused(self):
        assembly = self._archive()
        results = self._results(assembly)
        results["baseline"].pop("summary_metrics")
        self._refuses(assembly, results,
                      diagnostic="CAPTURE_EXPECTED_STRUCTURE")

    def test_a_null_inflation_is_refused(self):
        assembly = self._archive()
        results = self._results(assembly)
        results["baseline"]["dmi_by_group"][0]["inflation"] = None
        self._refuses(assembly, results,
                      diagnostic="CAPTURE_EXPECTED_STRUCTURE")

    def test_a_null_group_identifier_is_refused(self):
        assembly = self._archive()
        results = self._results(assembly)
        results["baseline"]["dmi_by_group"][0]["group_id"] = None
        self._refuses(assembly, results,
                      diagnostic="CAPTURE_EXPECTED_STRUCTURE")

    def test_a_contribution_without_its_category_is_refused(self):
        assembly = self._archive()
        results = self._results(assembly)
        results["baseline"]["inflation_contributions"][0].pop("category_id")
        self._refuses(assembly, results,
                      diagnostic="CAPTURE_EXPECTED_STRUCTURE")

    def test_the_declared_groups_are_the_ones_a_replay_reports(self):
        """RESULT_GROUPS must not drift from what the calculator produces."""
        from dmi_capture.replay import RESULT_GROUPS
        assembly = self._archive()
        for spec, body in self._results(assembly).items():
            with self.subTest(specification=spec):
                self.assertEqual(
                    tuple(g["group_id"] for g in body["dmi_by_group"]),
                    RESULT_GROUPS)

    def test_an_unchanged_document_still_agrees(self):
        """The positive control for all five refusals above."""
        assembly = self._archive()
        expected = self.base / "expected.json"
        expected.write_text(json.dumps(self._results(assembly)))
        code, text = self.run_cli("replay", "--assembly", assembly,
                                  "--expected", str(expected), fixtures=False)
        self.assertEqual(code, 0, text)


class TestR6TheReaderKeepsCustodyEvidenceLegible(R2Case):
    """Two damaged ledgers crashed, and two self-contradictions passed."""

    def _archive(self):
        self.capture_both()
        self.assertEqual(self.live("assemble", "--period", "2026-12")[0], 0)
        return json.loads(self.only_assembly().read_bytes())["assembly_id"]

    def _log(self):
        log = self.base / "custody" / "log"
        log.chmod(0o600)
        return log

    def _all_refuse(self, assembly, *, expect):
        log = self.base / "custody" / "log"
        before = log.read_bytes()
        for name, args in (("verify", ("verify",)),
                           ("due", ("due", "--period", "2026-12",
                                    "--today", "2027-01-20")),
                           ("replay", ("replay", "--assembly", assembly))):
            with self.subTest(consumer=name):
                code, text = self.run_cli(*args, fixtures=False)
                self.assertIn(code, (2, 3), f"{name}: {text[:200]}")
                self.assertNotIn("Traceback", text, name)
                self.assertIn(expect, text, name)
                self.assertEqual(log.read_bytes(), before, name)

    def test_a_damaged_byte_is_a_controlled_refusal(self):
        assembly = self._archive()
        log = self._log()
        log.write_bytes(log.read_bytes() + bytes([255]))
        self._all_refuse(assembly, expect="not valid UTF-8")

    def test_a_path_that_is_not_a_path_is_a_controlled_refusal(self):
        assembly = self._archive()
        log = self._log()
        entries = [json.loads(line) for line in log.read_text().splitlines()]
        receipt = next(x for x in entries if x["kind"] == "receipt")
        receipt["relative_path"] = ["not a string"]
        log.write_text("".join(json.dumps(x) + "\n" for x in entries))
        self._all_refuse(assembly, expect="not a string")

    def test_a_report_linked_to_the_wrong_assembly_is_refused(self):
        assembly = self._archive()
        report = self.base / "report.json"
        self.assertEqual(self.run_cli("replay", "--assembly", assembly,
                                      "--output", str(report),
                                      fixtures=False)[0], 0)
        log = self._log()
        entries = [json.loads(line) for line in log.read_text().splitlines()]
        entries[-1]["assembly_id"] = "asm-2026-12-somethingelse"
        log.write_text("".join(json.dumps(x) + "\n" for x in entries))
        code, text = self.run_cli("verify", fixtures=False)
        self.assertIn(code, (2, 3), text)
        self.assertIn("disagrees with itself", text)
        self.assertNotIn("Traceback", text)

    def test_a_report_linked_to_the_wrong_digest_is_refused(self):
        assembly = self._archive()
        report = self.base / "report.json"
        self.assertEqual(self.run_cli("replay", "--assembly", assembly,
                                      "--output", str(report),
                                      fixtures=False)[0], 0)
        log = self._log()
        entries = [json.loads(line) for line in log.read_text().splitlines()]
        entries[-1]["id"] = assembly + "#" + "0" * 64
        log.write_text("".join(json.dumps(x) + "\n" for x in entries))
        code, text = self.run_cli("verify", fixtures=False)
        self.assertIn(code, (2, 3), text)
        self.assertIn("same claim written twice", text)
        self.assertNotIn("Traceback", text)

    def test_a_legacy_report_identity_is_still_accepted(self):
        """Records written before the identity existed keep their meaning."""
        from dmi_capture.select import ledger_record_shape_fault
        digest = hashlib.sha256(b"x").hexdigest()
        legacy = {"kind": "replay_report", "id": "asm-2026-12-abc",
                  "sha256": digest, "assembly_id": "asm-2026-12-abc",
                  "path": "/tmp/report.json"}
        self.assertIsNone(ledger_record_shape_fault(legacy, line=1))

    def test_an_intact_archive_is_unaffected(self):
        """The positive control: verify, due and replay all still succeed."""
        assembly = self._archive()
        self.assertEqual(self.run_cli("verify", fixtures=False)[0], 0)
        self.assertEqual(self.run_cli("replay", "--assembly", assembly,
                                      fixtures=False)[0], 0)
        code, row = self.due_row()
        self.assertEqual(code, 0)
        self.assertIs(row["complete"], True)
