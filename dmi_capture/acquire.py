"""Capture the bytes that were actually consumed, before anything reads them.

Why this exists
---------------
``dmi_pipeline.agents.bls_api_client.fetch_cpi_data`` parses first. It calls
``response.json()``, drops every observation whose value is ``'-'`` or empty,
keeps four fields per row, and only then hands a DataFrame on to be staged. By
the time anything is written to disk, the original is gone: the footnotes, the
preliminary flags, the revision markers, the observations outside the window,
and the exact reported precision of the numbers that were kept. A staged file
cannot be re-derived into the response it came from, so a later question about
what BLS actually sent has no answer.

So capture happens one layer earlier, at a byte boundary this module defines:

    the HTTP entity body, after Content-Encoding has been removed and before
    any character decoding, JSON parsing, filtering, pivoting or conversion.

That is the string of bytes whose SHA-256 is recorded, and the same bytes are
what a replay re-parses. Nothing is normalised on the way in.

Credentials
-----------
The BLS v2 API takes its key in the request *body* as ``registrationkey``. A
capture that stored the request as sent would store the key. So request
metadata is built from an allowlist — named fields copied in, never a dict
copied and pruned — and the key is not in it. Headers, cookies and any URL
holding credentials are excluded for the same reason.

The response is checked too. If a body echoes a credential, the body is **not
archived**: a sanitized failure is recorded, the capture is marked for operator
review, and nothing is silently redacted and called original. A redacted
payload is not the original payload, and labelling it as one would make every
later integrity check a lie.
"""

from __future__ import annotations

import json
import os
import platform
import sys
from typing import Callable, Optional, Sequence

from dmi_capture.archive import (
    Archive,
    RECEIPT_SCHEMA,
    ReceiptLog,
    sha256_bytes,
    utcnow,
)
from dmi_capture.errors import AcquisitionError, CredentialLeakError

#: The exact boundary at which bytes are preserved. Recorded in every receipt
#: so a reader never has to guess which layer the digest covers.
BYTE_BOUNDARY = (
    "http-entity-body-after-content-decoding-before-character-decoding"
)

PARSER_VERSION = "dmi_capture.acquire/1"

BLS_ENDPOINT = "https://api.bls.gov/publicAPI/v2/timeseries/data/"

#: Request fields that may be recorded. An allowlist, so a field added to the
#: API later is absent from the receipt rather than captured by accident.
REQUEST_PARAMETER_ALLOWLIST = (
    "seriesid", "startyear", "endyear", "catalog", "calculations",
    "annualaverage", "aspects",
)

#: Fields that must never be recorded, named so a reader can see the decision
#: rather than infer it from the allowlist.
REQUEST_PARAMETER_DENYLIST = (
    "registrationkey", "api_key", "apikey", "key", "token", "authorization",
    "cookie", "password", "secret",
)

DATASETS = ("cpi", "u3", "u6")


def environment_record() -> dict:
    """Interpreter and platform, for the receipt and the replay comparison."""
    return {
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "machine": platform.machine(),
    }


def sanitized_request(series_ids: Sequence[str], start_year: int,
                      end_year: int) -> dict:
    """Build the recorded request from named fields only.

    Constructed, never filtered. A filter over the real payload would record
    whatever a future field happened to be called; this records only what is
    listed.
    """
    recorded = {
        "seriesid": list(series_ids),
        "startyear": str(start_year),
        "endyear": str(end_year),
    }
    for field in recorded:
        assert field in REQUEST_PARAMETER_ALLOWLIST, field
    return recorded


def _credential_sentinels(api_key: Optional[str],
                          extra: Sequence[str] = ()) -> list:
    sentinels = [s for s in ([api_key] if api_key else []) if len(s) >= 8]
    sentinels += [s for s in extra if s]
    return sentinels


def scan_for_credentials(payload: bytes, sentinels: Sequence[str]) -> list:
    """Which sentinels appear in the payload. Returns names, never values."""
    found = []
    for index, sentinel in enumerate(sentinels):
        if sentinel.encode("utf-8", "ignore") in payload:
            found.append(f"sentinel #{index + 1} ({len(sentinel)} characters)")
    return found


def safe_error(exc: BaseException) -> str:
    """An error description with no payload, URL or credential in it.

    Unfiltered exception text is a leak path: ``requests`` puts the full URL in
    a ``RequestException``, and an API error message can quote the request. So
    only the type and a short, length-capped message survive, with anything
    that looks like a key removed.
    """
    message = str(exc)
    for marker in ("registrationkey", "key=", "token", "Authorization",
                   "api.bls.gov/publicAPI"):
        if marker.lower() in message.lower():
            return (f"{type(exc).__name__}: message withheld because it "
                    f"mentions {marker!r}, which may carry a credential")
    return f"{type(exc).__name__}: {message[:200]}"


class Response:
    """What a transport must return. No requests/urllib types cross this line."""

    def __init__(self, status: int, body: bytes, *, content_encoding: str = "",
                 content_type: str = "", reason: str = ""):
        self.status = int(status)
        self.body = bytes(body)
        self.content_encoding = content_encoding
        self.content_type = content_type
        self.reason = reason


Transport = Callable[[str, dict, Optional[str]], Response]


def urllib_transport(timeout: int = 30) -> Transport:
    """The real one. Decodes Content-Encoding and returns the entity body."""

    def send(endpoint: str, payload: dict, api_key: Optional[str]) -> Response:
        import gzip
        import urllib.error
        import urllib.request
        import zlib

        body = dict(payload)
        if api_key:
            body["registrationkey"] = api_key
        data = json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            endpoint, data=data,
            headers={"Content-Type": "application/json",
                     "Accept-Encoding": "gzip, deflate",
                     "User-Agent": "dmi-private-capture"},
            method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                encoding = (response.headers.get("Content-Encoding") or "").lower()
                raw = response.read()
                if encoding == "gzip":
                    raw = gzip.decompress(raw)
                elif encoding == "deflate":
                    raw = zlib.decompress(raw)
                elif encoding not in ("", "identity"):
                    raise AcquisitionError(
                        f"unsupported Content-Encoding {encoding!r}: the byte "
                        "boundary this capture records is the decoded entity "
                        "body, and it cannot be produced.",
                        "CAPTURE_UNSUPPORTED_ENCODING")
                return Response(response.status, raw,
                                content_encoding=encoding,
                                content_type=response.headers.get("Content-Type", ""))
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return Response(exc.code, raw, reason=safe_error(exc))

    return send


def capture(
    *,
    dataset: str,
    reference_period: str,
    series_ids: Sequence[str],
    start_year: int,
    end_year: int,
    archive: Archive,
    log: ReceiptLog,
    transport: Transport,
    api_key: Optional[str] = None,
    endpoint: str = BLS_ENDPOINT,
    attempt: int = 1,
    source_release_date: Optional[str] = None,
    source_vintage: Optional[str] = None,
    credential_sentinels: Sequence[str] = (),
) -> dict:
    """Fetch once, archive the original bytes, seal a receipt.

    Returns the sealed receipt. Raises :class:`AcquisitionError` after writing
    an ``incomplete/`` attempt record when the response cannot be archived, so
    a failure is evidence rather than an absence.
    """
    if dataset not in DATASETS:
        raise AcquisitionError(f"unknown dataset {dataset!r}; expected one of "
                               f"{list(DATASETS)}", "CAPTURE_UNKNOWN_DATASET")

    request_parameters = sanitized_request(series_ids, start_year, end_year)
    requested_at = utcnow()
    problems = []
    body = b""
    status = 0
    content_encoding = ""
    content_type = ""
    transport_error = None

    try:
        response = transport(endpoint, dict(request_parameters), api_key)
        status = response.status
        body = response.body
        content_encoding = response.content_encoding
        content_type = response.content_type
        if response.reason:
            problems.append(response.reason)
    except AcquisitionError:
        raise
    except BaseException as exc:  # a transport may raise anything
        transport_error = safe_error(exc)
        problems.append(transport_error)

    sentinels = _credential_sentinels(api_key, credential_sentinels)
    leaked = scan_for_credentials(body, sentinels) if body else []

    base = {
        "schema_version": RECEIPT_SCHEMA,
        "dataset": dataset,
        "reference_period": reference_period,
        "series_ids": list(series_ids),
        "requested_years": [int(start_year), int(end_year)],
        "source_endpoint": endpoint,
        "request_parameters": request_parameters,
        "request_parameters_excluded": list(REQUEST_PARAMETER_DENYLIST),
        "retrieved_at_utc": requested_at,
        "sealed_at_utc": utcnow(),
        "attempt": int(attempt),
        "http_status": status,
        "content_encoding": content_encoding or "identity",
        "content_type": content_type,
        "byte_boundary": BYTE_BOUNDARY,
        "parser_version": PARSER_VERSION,
        "environment": environment_record(),
        # Retrieval time is not release time, and a download date is not a
        # vintage. Both are recorded as unknown unless the operator supplies
        # them from the source itself.
        "source_release_date": source_release_date,
        "source_vintage": source_vintage,
        "vintage_known": bool(source_vintage),
        "vintage_unknown_reason": (
            None if source_vintage else
            "BLS does not return a vintage identifier. The retrieval time is "
            "recorded instead and is NOT a vintage: a later download of a "
            "revised series is a different vintage carrying the same series "
            "ids. Supply --source-vintage from the release itself to record "
            "one."),
    }

    if leaked:
        receipt = {
            **base,
            "receipt_id": _receipt_id(dataset, reference_period, "leak", attempt),
            "capture_id": None,
            "sha256": None,
            "byte_count": len(body),
            "raw_relative_path": None,
            "response_status": None,
            "observation_locators": [],
            "outcome": "rejected",
            "eligible_for_replay": False,
            "problems": problems + [
                "the response echoed a credential (" + "; ".join(leaked) + "), "
                "so the body was NOT archived. Nothing was redacted: a "
                "redacted payload is not the original, and storing one as if "
                "it were would make every later integrity check untrue. "
                "Operator review is required before retrying."],
            "requires_operator_review": True,
        }
        archive.put_receipt(receipt, log)
        raise CredentialLeakError(
            f"{dataset} {reference_period}: the response echoed a credential; "
            f"the payload was not archived. Attempt recorded as "
            f"{receipt['receipt_id']}.",
            detail={"receipt_id": receipt["receipt_id"]},
        )

    if transport_error is not None or status != 200 or not body:
        receipt = {
            **base,
            "receipt_id": _receipt_id(dataset, reference_period, "failed", attempt),
            "capture_id": None,
            "sha256": sha256_bytes(body) if body else None,
            "byte_count": len(body),
            "raw_relative_path": None,
            "response_status": None,
            "observation_locators": [],
            "outcome": "rejected",
            "eligible_for_replay": False,
            "problems": problems or [f"HTTP {status} with an empty body"],
            "requires_operator_review": False,
        }
        archive.put_receipt(receipt, log)
        raise AcquisitionError(
            f"{dataset} {reference_period}: acquisition failed "
            f"(HTTP {status}); attempt recorded as {receipt['receipt_id']} and "
            "is ineligible for replay.",
            detail={"receipt_id": receipt["receipt_id"]},
        )

    stored = archive.put_raw(body)
    log.append("raw", stored["sha256"], stored["sha256"],
               relative_path=stored["relative_path"],
               dataset=dataset, reference_period=reference_period)

    # Only now is the payload parsed, and only to record locators. The archived
    # bytes are already fixed; nothing below can change them.
    response_status, locators, parse_problems = _locators(body, series_ids)
    problems += parse_problems

    capture_id = f"cap-{dataset}-{reference_period}-{stored['sha256'][:16]}"
    complete = response_status == "REQUEST_SUCCEEDED" and not parse_problems
    receipt = {
        **base,
        "receipt_id": _receipt_id(dataset, reference_period,
                                  stored["sha256"][:16], attempt),
        "capture_id": capture_id,
        "sha256": stored["sha256"],
        "byte_count": stored["byte_count"],
        "raw_relative_path": stored["relative_path"],
        "reused_existing_bytes": stored["reused_existing_bytes"],
        "response_status": response_status,
        "observation_locators": locators,
        "outcome": "complete" if complete else "partial",
        "eligible_for_replay": complete,
        "problems": problems,
        "requires_operator_review": False,
    }
    archive.put_receipt(receipt, log)
    if not complete:
        raise AcquisitionError(
            f"{dataset} {reference_period}: the response is not a complete "
            f"successful result ({response_status or 'no status'}; "
            f"{'; '.join(problems) or 'no detail'}). The bytes are archived as "
            f"{capture_id} and the attempt is recorded as "
            f"{receipt['receipt_id']}, ineligible for replay.",
            "CAPTURE_RESPONSE_NOT_SUCCESSFUL",
            detail={"receipt_id": receipt["receipt_id"],
                    "capture_id": capture_id},
        )
    return receipt


def _receipt_id(dataset: str, period: str, tag: str, attempt: int) -> str:
    return f"rcpt-{dataset}-{period}-{tag}-a{int(attempt):03d}"


def _locators(body: bytes, requested: Sequence[str]) -> tuple:
    """Normalized locators into the raw document, plus any structural problem.

    A locator is a path a reader can follow back into the archived bytes, with
    the value exactly as reported — as a string, so the original precision
    survives, and with its flags and footnotes beside it.
    """
    problems = []
    try:
        document = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        return None, [], [f"the archived body is not valid JSON: "
                          f"{type(exc).__name__}"]
    if not isinstance(document, dict):
        return None, [], ["the archived body is not a JSON object"]

    status = document.get("status")
    series = ((document.get("Results") or {}).get("series")
              if isinstance(document.get("Results"), dict) else None)
    if series is None:
        problems.append("the response carries no Results.series array, so it "
                        "is incomplete or truncated")
        return status, [], problems
    if not isinstance(series, list):
        problems.append("Results.series is not an array")
        return status, [], problems

    returned = [s.get("seriesID") for s in series if isinstance(s, dict)]
    missing = [s for s in requested if s not in returned]
    if missing:
        problems.append(f"requested series absent from the response: {missing}")
    unexpected = [s for s in returned if s not in requested]
    if unexpected:
        problems.append(f"the response carries series that were not requested: "
                        f"{unexpected}")

    locators = []
    for index, entry in enumerate(series):
        if not isinstance(entry, dict):
            problems.append(f"Results.series[{index}] is not an object")
            continue
        observations = entry.get("data")
        if not isinstance(observations, list):
            problems.append(f"Results.series[{index}].data is not an array")
            continue
        for position, observation in enumerate(observations):
            if not isinstance(observation, dict):
                problems.append(
                    f"Results.series[{index}].data[{position}] is not an object")
                continue
            locators.append({
                "locator": f"Results.series[{index}].data[{position}]",
                "series_id": entry.get("seriesID"),
                "year": observation.get("year"),
                "period": observation.get("period"),
                "period_name": observation.get("periodName"),
                # As reported. Not float()ed: 315.605 and 315.6050 are the
                # same number and different reports.
                "value": observation.get("value"),
                "footnotes": [f.get("text") for f in observation.get("footnotes") or []
                              if isinstance(f, dict)],
                "latest": observation.get("latest"),
                "calculations_present": "calculations" in observation,
            })
    return status, locators, problems
