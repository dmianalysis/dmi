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
import socket
import ssl
import sys
import urllib.error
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


#: The failure codes a receipt may carry. Nothing else is ever written.
#:
#: This is an allowlist, and that is the whole design. The previous version
#: passed exception text through after checking it for marker words
#: (``registrationkey``, ``token``, ``Authorization``...), which is a denylist:
#: it stops the leaks you thought of. ``OSError('test error <key>')`` mentions
#: no marker, so the key went straight into the stored receipt. An unlabelled
#: credential in exception text is exactly the case a denylist cannot see, and
#: the independent review found it on the first try.
#:
#: So no message is persisted at all. The code says what kind of failure it
#: was, which is what the runbook keys off, and the exception class name says
#: the rest. Neither is derived from text the far end controls.
FAILURE_CODES = (
    "transport_timeout",
    "transport_connection_refused",
    "transport_dns",
    "transport_tls",
    "transport_http_error",
    "transport_os_error",
    "transport_protocol",
    "transport_interrupted",
    "transport_unclassified",
)


def classify_failure(exc: BaseException) -> str:
    """Map an exception to one allowlisted failure code.

    The mapping reads the exception's TYPE and, for ``OSError``, its numeric
    ``errno``. It never reads ``str(exc)``, because that is the one part of an
    exception the remote end and the credential both reach.
    """
    import errno as _errno

    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "transport_timeout"
    if isinstance(exc, KeyboardInterrupt):
        return "transport_interrupted"
    if isinstance(exc, socket.gaierror):
        return "transport_dns"
    if isinstance(exc, ssl.SSLError):
        return "transport_tls"
    if isinstance(exc, urllib.error.HTTPError):
        return "transport_http_error"
    if isinstance(exc, ConnectionRefusedError):
        return "transport_connection_refused"
    if isinstance(exc, (ConnectionError, urllib.error.URLError)):
        return "transport_connection_refused"
    if isinstance(exc, OSError):
        if exc.errno in (_errno.ETIMEDOUT,):
            return "transport_timeout"
        if exc.errno in (_errno.ECONNREFUSED,):
            return "transport_connection_refused"
        if exc.errno in (_errno.EINTR,):
            return "transport_interrupted"
        return "transport_os_error"
    if isinstance(exc, (ValueError, TypeError)):
        return "transport_protocol"
    return "transport_unclassified"


def safe_error(exc: BaseException) -> str:
    """A failure description built from the exception's type, never its text.

    Returns ``"<code>: <ExceptionClass>"``. No message, no URL, no payload,
    no credential — because none of those is read.

    A caller that wants the untruncated message for an interactive terminal
    must ask for it deliberately and accept that it is not safe to persist;
    see :func:`unsafe_error_text_for_terminal`. Nothing in this package
    persists that, and the test suite asserts so.
    """
    code = classify_failure(exc)
    assert code in FAILURE_CODES, code
    return f"{code}: {type(exc).__name__}"


def unsafe_error_text_for_terminal(exc: BaseException,
                                   secrets: Sequence[str] = ()) -> str:
    """The message, for a human at a terminal, with known secrets removed.

    Deliberately named for what it is. Even with every known secret stripped
    this is not safe to write to a file, a log, a receipt or CI output,
    because a credential this process never saw can still be in there. It
    exists so an operator debugging interactively is not left blind, and it is
    never called by the capture path.
    """
    message = str(exc)
    for secret in secrets:
        if secret:
            message = message.replace(secret, "[redacted]")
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


#: Where a payload came from. Recorded in every receipt, carried into the
#: assembly and the replay, and checked by anything that reports operational
#: readiness. Synthetic bytes must never satisfy the real release calendar.
SOURCE_MODE_LIVE = "live_api"
SOURCE_MODE_FIXTURE = "synthetic_fixture"
SOURCE_MODE_UNVERIFIED = "unverified"
SOURCE_MODES = (SOURCE_MODE_LIVE, SOURCE_MODE_FIXTURE, SOURCE_MODE_UNVERIFIED)


def _checked_source_mode(mode: str) -> str:
    if mode not in SOURCE_MODES:
        raise AcquisitionError(
            f"unknown source mode {mode!r}; expected one of {list(SOURCE_MODES)}",
            "CAPTURE_SOURCE_MODE_UNKNOWN")
    return mode


def _missing_observations(locators, series_ids: Sequence[str],
                          required_periods: Sequence[str]) -> list:
    """Which (series, period) pairs the response does not actually carry.

    Checked against the locators, which are read from the archived bytes, not
    against anything the response claims about itself.
    """
    if not required_periods:
        return []
    # A locator records the period as BLS reports it: year plus "M01".."M12".
    # The caller asks in "YYYY-MM". Compare in one form.
    present = set()
    for loc in locators:
        year = str(loc.get("year") or "")
        period = str(loc.get("period") or "")
        if len(period) == 3 and period.startswith("M") and year:
            present.add((loc.get("series_id"), f"{year}-{period[1:]}"))
        else:
            # An annual average (M13) or anything else is not a month and
            # cannot satisfy a month.
            present.add((loc.get("series_id"), f"{year}-{period}"))
    missing = [f"{series}@{period}"
               for series in sorted(series_ids)
               for period in sorted(required_periods)
               if (series, period) not in present]
    return missing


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
    required_periods: Sequence[str] = (),
    source_mode: str = SOURCE_MODE_UNVERIFIED,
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

    # Whether the archive these bytes are being written into is a
    # demonstration. It travels with the receipt so the label survives a
    # restoration: source_mode says how the bytes were fetched, this says
    # whether any of it was real.
    simulated = bool(getattr(archive, "simulated", False))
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
        # Where these bytes came from, carried from here to the assembly and
        # the replay. A fixture archive used to satisfy the real collection
        # calendar: `due` could not tell a demonstration from a capture.
        "source_mode": _checked_source_mode(source_mode),
        # The mode says how the bytes were fetched; this says whether any of
        # it was real. It travels with the receipt so the label survives a
        # restoration into a fresh directory.
        "simulated": simulated,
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

    # Does the response actually hold what the capture was FOR?
    #
    # A BLS response can be a complete, successful, well-formed result and
    # still not contain the month you asked about: the series exists, earlier
    # months are there, the one you need is not published yet. The review
    # deleted December's U-6 observation and watched capture exit 0 and `due`
    # report the period complete — the failure only surfaced at assembly,
    # days later, by which time the release-day opportunity is gone.
    missing_observations = _missing_observations(locators, series_ids,
                                                 required_periods)
    if missing_observations:
        problems.append(
            "the response is well-formed and successful but holds no "
            "observation for " + ", ".join(missing_observations)
            + ". This capture was for "
            + ", ".join(required_periods) + ", so it did not get what it was "
            "for. The bytes are archived as evidence of what the source "
            "returned; the receipt is partial and cannot feed a calculation.")

    # Present is not usable. A placeholder and a contradictory duplicate both
    # satisfy "the month is in the response", and neither can feed a
    # calculation. The same checks assembly applies, applied here, because
    # release day is the only day the first vintage exists.
    from dmi_capture.select import observation_faults

    unusable_observations = observation_faults(locators, series_ids,
                                               required_periods)
    if unusable_observations:
        problems.append(
            "the response holds the required months but they are not usable: "
            + "; ".join(unusable_observations)
            + " The bytes are archived as evidence of what the source "
            "returned; the receipt is partial and cannot feed a calculation. "
            "Re-request before the vintage is superseded.")

    # Whether assembly's own parser can read this response as one vintage.
    # Asked here with the SAME function assembly uses, because a row outside
    # the required months -- an annual average, an invalid period code, a
    # contradictory duplicate of an earlier month -- invalidates the whole
    # document and the per-month check above never sees it.
    from dmi_capture.select import structural_faults

    structure = structural_faults(body, label=f"{dataset} {reference_period}")
    if structure:
        problems.append(
            "the response cannot be read as one vintage, so assembly will "
            "refuse it: " + "; ".join(sentence for sentence, _ in structure)
            + " The bytes are archived as evidence of what the source "
            "returned; the receipt is partial and cannot feed a calculation. "
            "Re-request before the vintage is superseded.")

    capture_id = f"cap-{dataset}-{reference_period}-{stored['sha256'][:16]}"
    complete = (response_status == "REQUEST_SUCCEEDED"
                and not parse_problems and not missing_observations
                and not unusable_observations and not structure)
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
        "required_periods": list(required_periods),
        "missing_observations": missing_observations,
        "unusable_observations": unusable_observations,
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
