"""Bind the eighteen cells a DMI period needs, and refuse anything else.

The eighteen
------------
A DMI period is a twelve-month comparison, so each weighted CPI category needs
two index levels: the reference month and the same month a year earlier. Eight
weighted categories — the nine in ``registry/series_catalog_v0_1.json`` minus
``CPI_ALL_ITEMS``, which carries no expenditure weight — give sixteen cells.
Two labor rates for the reference month complete the set:

* ``LNS14000000`` (U-3), the Baseline specification's slack term
* ``LNS13327709`` (U-6), the Slack-Plus specification's slack term

The catalog marks U-6 ``"optional": true``. It is not optional here. A released
period publishes both specifications, so a missing U-6 is a missing cell, not a
reason to carry on with one specification — and it must certainly never be a
reason to fetch one quietly at computation time.

Why every rejection below is a rejection
----------------------------------------
Each one is a way a plausible-looking response produces a wrong number
silently.

``CUUR0000SA0`` substituted for ``CUUR0000SAG`` is the dangerous one, and it
already has history here: a bidirectional substring match over CE category
labels is what produced the 2023 weight defect. All items and Other goods and
services differ by two characters in the series id, their labels both begin
with a capital letter and nothing else, and All items tracks the whole basket —
so a run using it produces an inflation figure that is wrong but entirely
believable. Nothing downstream would notice.

An annual average (``period: "M13"``) looks like a thirteenth month and is a
different statistic. A placeholder (``"-"``) parses to nothing but is dropped
silently by the existing client. A duplicate month, two contradictory values
for one cell, a swapped series id, an unemployment rate of 143 and an
unsuccessful BLS status inside an HTTP 200 all pass a naive reader.

So each is named, each has its own diagnostic, and each is refused before any
number reaches a calculation.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path, PurePosixPath
from typing import Optional, Sequence

from dmi_capture.errors import IntegrityError, SelectionError

REPO_ROOT = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO_ROOT / "registry" / "series_catalog_v0_1.json"

#: The category that carries no expenditure weight and must never substitute
#: for one that does.
UNWEIGHTED_CATEGORY = "CPI_ALL_ITEMS"
ALL_ITEMS_SERIES = "CUUR0000SA0"

U3_SERIES = "LNS14000000"
U6_SERIES = "LNS13327709"
LABOR_SERIES = {"u3": U3_SERIES, "u6": U6_SERIES}

#: BLS marks an annual average with period M13; S01/S02 are semiannual.
AGGREGATE_PERIODS = frozenset({"M13", "S01", "S02", "S03"})
MONTH_PERIOD = re.compile(r"M(0[1-9]|1[0-2])")
PERIOD_SHAPE = re.compile(r"\d{4}-(0[1-9]|1[0-2])")

#: Values BLS uses for "no observation". The existing client drops these
#: silently; here they are a refusal, because a dropped cell is a missing cell.
PLACEHOLDER_VALUES = frozenset({"", "-", "--", "NA", "N/A", "null", "None", "."})

SUCCESS_STATUS = "REQUEST_SUCCEEDED"


def weighted_categories(catalog_path: Optional[Path] = None) -> dict:
    """``{category_id: series_id}`` for the eight weighted CPI categories."""
    path = Path(catalog_path or CATALOG_PATH)
    catalog = json.loads(path.read_text(encoding="utf-8"))
    sets = catalog.get("cpi", {}).get("series_sets") or []
    if not sets:
        raise SelectionError(f"{path} declares no CPI series sets",
                             "CAPTURE_CATALOG_UNUSABLE")
    mapping = {}
    for entry in sets[0].get("categories") or []:
        mapping[entry["category_id"]] = entry["series_id"]
    if UNWEIGHTED_CATEGORY not in mapping:
        raise SelectionError(
            f"{path} no longer declares {UNWEIGHTED_CATEGORY}. This code "
            "excludes it by name; an unexplained change to the catalog's "
            "shape is refused rather than guessed at.",
            "CAPTURE_CATALOG_UNUSABLE")
    weighted = {k: v for k, v in mapping.items() if k != UNWEIGHTED_CATEGORY}
    if len(weighted) != 8:
        raise SelectionError(
            f"{path} declares {len(weighted)} weighted CPI categories, not 8. "
            "The expected cell count is derived from the registry, so a "
            "catalog change must be reviewed, not absorbed.",
            "CAPTURE_CATALOG_UNUSABLE", found=sorted(weighted))
    if weighted.get("CPI_OTHER") == ALL_ITEMS_SERIES:
        raise SelectionError(
            f"{path} maps CPI_OTHER to {ALL_ITEMS_SERIES}, which is All items.",
            "CAPTURE_SERIES_ID_WRONG")
    return weighted


def base_period(reference_period: str) -> str:
    """The month twelve before the reference month."""
    if not PERIOD_SHAPE.fullmatch(reference_period or ""):
        raise SelectionError(
            f"{reference_period!r} is not a YYYY-MM reference period",
            "CAPTURE_PERIOD_INVALID")
    year, month = reference_period.split("-")
    return f"{int(year) - 1}-{month}"


def expected_cells(reference_period: str,
                   catalog_path: Optional[Path] = None) -> list:
    """The eighteen cells, named, in a fixed order."""
    categories = weighted_categories(catalog_path)
    base = base_period(reference_period)
    cells = []
    for category_id in sorted(categories):
        for period in (base, reference_period):
            cells.append({
                "cell": f"{category_id}@{period}",
                "kind": "cpi",
                "category_id": category_id,
                "series_id": categories[category_id],
                "period": period,
            })
    for metric in ("u3", "u6"):
        cells.append({
            "cell": f"{metric.upper()}@{reference_period}",
            "kind": "labor",
            "category_id": metric,
            "series_id": LABOR_SERIES[metric],
            "period": reference_period,
        })
    return cells


def _period_key(year, period) -> Optional[str]:
    if not isinstance(year, str) or not year.isdigit() or len(year) != 4:
        return None
    if not isinstance(period, str) or not MONTH_PERIOD.fullmatch(period):
        return None
    return f"{year}-{period[1:]}"


def value_fault(text, *, kind: str, cell: str):
    """Why this observation cannot be used, or ``None``.

    The single rule set, so that capture, ``due``, assembly and replay cannot
    disagree about what a usable number is. They did: the third independent
    review captured U-3 of −1 per cent, U-6 of 101 per cent, a current CPI of
    zero and a year-earlier CPI of −1, and each gave a successful capture and
    ``due`` 0 with ``complete=true``, while assembly refused all four. The
    range and positivity rules existed here and were reached only at
    assembly, days after release day.

    Returns ``(sentence, diagnostic)`` or ``None``. Callers that must raise
    use :func:`_parse_value`; callers that must collect, such as capture, use
    :func:`observation_faults`. Neither carries a copy of the rules.
    """
    if text is None or (isinstance(text, str) and text.strip() in PLACEHOLDER_VALUES):
        return (f"{cell}: the observation carries the placeholder {text!r} "
                "instead of a value. The existing client drops these "
                "silently; a dropped cell is a missing cell.",
                "CAPTURE_VALUE_PLACEHOLDER")
    try:
        value = float(str(text).replace(",", ""))
    except (TypeError, ValueError):
        return (f"{cell}: value {text!r} is not a number",
                "CAPTURE_VALUE_NOT_NUMERIC")
    if math.isnan(value) or math.isinf(value):
        return (f"{cell}: value {text!r} is not finite. A NaN propagates "
                "through every quintile and publishes as a blank rather than "
                "a failure.", "CAPTURE_VALUE_NOT_FINITE")
    if kind == "cpi" and value <= 0:
        return (f"{cell}: CPI index level {value} is not positive. The "
                "inflation method takes a log change, so a nonpositive level "
                "is undefined, not merely unusual.",
                "CAPTURE_VALUE_NONPOSITIVE")
    if kind == "labor" and not (0.0 <= value <= 100.0):
        # Zero is valid: a genuine zero unemployment rate is a number, not a
        # fault, and the review keeps a control for it.
        return (f"{cell}: unemployment rate {value} is outside 0–100 per cent.",
                "CAPTURE_VALUE_OUT_OF_RANGE")
    return None


def _parse_value(text, *, kind: str, cell: str) -> float:
    fault = value_fault(text, kind=kind, cell=cell)
    if fault is not None:
        sentence, diagnostic = fault
        raise SelectionError(sentence, diagnostic)
    return float(str(text).replace(",", ""))


def read_document(payload: bytes, *, label: str) -> dict:
    """Parse archived bytes, refusing anything that is not a BLS success."""
    try:
        document = json.loads(payload.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise SelectionError(
            f"{label}: the archived bytes are not valid JSON "
            f"({type(exc).__name__})",
            "CAPTURE_RESPONSE_UNPARSEABLE") from exc
    if not isinstance(document, dict):
        raise SelectionError(f"{label}: the response is not a JSON object",
                             "CAPTURE_RESPONSE_UNPARSEABLE")
    status = document.get("status")
    if status != SUCCESS_STATUS:
        messages = document.get("message") or []
        raise SelectionError(
            f"{label}: BLS reported status {status!r} "
            f"({'; '.join(map(str, messages)) or 'no message'}). An "
            "unsuccessful result inside HTTP 200 is the failure mode a status "
            "code alone does not catch.",
            "CAPTURE_RESPONSE_NOT_SUCCESSFUL")
    results = document.get("Results")
    if not isinstance(results, dict) or not isinstance(results.get("series"), list):
        raise SelectionError(
            f"{label}: the response carries no Results.series array, so it is "
            "incomplete or truncated.",
            "CAPTURE_RESPONSE_INCOMPLETE")
    return document


def observations(document: dict, *, label: str) -> dict:
    """``{(series_id, 'YYYY-MM'): value_text}`` from one response.

    Aggregates are refused rather than skipped: a thirteenth month in a monthly
    series means the request asked for something this pipeline cannot use, and
    silently ignoring it hides that.
    """
    found = {}
    for index, series in enumerate(document["Results"]["series"]):
        if not isinstance(series, dict):
            raise SelectionError(f"{label}: Results.series[{index}] is not an "
                                 "object", "CAPTURE_RESPONSE_INCOMPLETE")
        series_id = series.get("seriesID")
        if not isinstance(series_id, str) or not series_id:
            raise SelectionError(f"{label}: Results.series[{index}] has no "
                                 "seriesID", "CAPTURE_RESPONSE_INCOMPLETE")
        rows = series.get("data")
        if not isinstance(rows, list):
            raise SelectionError(
                f"{label}: {series_id} carries no data array",
                "CAPTURE_RESPONSE_INCOMPLETE")
        for position, row in enumerate(rows):
            if not isinstance(row, dict):
                raise SelectionError(
                    f"{label}: {series_id}.data[{position}] is not an object",
                    "CAPTURE_RESPONSE_INCOMPLETE")
            period_code = row.get("period")
            if isinstance(period_code, str) and period_code in AGGREGATE_PERIODS:
                raise SelectionError(
                    f"{label}: {series_id} carries period {period_code!r} "
                    f"({row.get('periodName')!r}), an annual or semiannual "
                    "average. It is a different statistic from a monthly index "
                    "level and must not stand in for one.",
                    "CAPTURE_AGGREGATE_PERIOD")
            key = _period_key(row.get("year"), period_code)
            if key is None:
                raise SelectionError(
                    f"{label}: {series_id} carries an unusable period "
                    f"(year={row.get('year')!r}, period={period_code!r})",
                    "CAPTURE_PERIOD_INVALID")
            slot = (series_id, key)
            if slot in found:
                if str(found[slot]) == str(row.get("value")):
                    raise SelectionError(
                        f"{label}: {series_id} reports {key} twice. A "
                        "duplicated month means the response was assembled "
                        "from more than one result and cannot be trusted as "
                        "one vintage.",
                        "CAPTURE_DUPLICATE_OBSERVATION")
                raise SelectionError(
                    f"{label}: {series_id} reports {key} twice with different "
                    f"values ({found[slot]!r} and {row.get('value')!r}). There "
                    "is no rule for choosing between two eligible "
                    "observations, so neither is used.",
                    "CAPTURE_CONTRADICTORY_OBSERVATIONS")
            found[slot] = row.get("value")
    return found


def select(
    *,
    reference_period: str,
    cpi_payload: bytes,
    u3_payload: bytes,
    u6_payload: bytes,
    catalog_path: Optional[Path] = None,
    requested_cpi_series: Optional[Sequence[str]] = None,
) -> dict:
    """Bind all eighteen cells, or raise :class:`SelectionError`.

    Returns normalized inputs, regenerated from the archived bytes alone: the
    CPI table the calculator wants, both slack tables, and a record of which
    locator each number came from.
    """
    categories = weighted_categories(catalog_path)
    base = base_period(reference_period)
    cells = expected_cells(reference_period, catalog_path)

    cpi_document = read_document(cpi_payload, label="CPI response")
    cpi_observations = observations(cpi_document, label="CPI response")

    returned_series = {sid for sid, _ in cpi_observations}
    wanted = set(categories.values())

    # A swapped id is the failure that matters most: All items standing in for
    # Other goods and services produces a wrong number that looks right.
    if ALL_ITEMS_SERIES in returned_series and ALL_ITEMS_SERIES not in wanted:
        raise SelectionError(
            f"the CPI response carries {ALL_ITEMS_SERIES} (All items), which "
            "carries no expenditure weight and must never substitute for a "
            f"weighted category. Other goods and services is "
            f"{categories['CPI_OTHER']}; the two differ by two characters and "
            "produce an entirely believable wrong answer.",
            "CAPTURE_SERIES_ID_WRONG",
            offending=ALL_ITEMS_SERIES)

    unexpected = sorted(returned_series - wanted)
    if unexpected:
        raise SelectionError(
            f"the CPI response carries series that are not weighted DMI "
            f"categories: {unexpected}. A response holding something else was "
            "built from a different request than the one recorded.",
            "CAPTURE_SERIES_ID_UNEXPECTED", offending=unexpected)

    if requested_cpi_series is not None:
        asked = set(requested_cpi_series)
        if asked != wanted:
            raise SelectionError(
                f"the recorded request asked for {sorted(asked)}, but the "
                f"eight weighted categories are {sorted(wanted)}.",
                "CAPTURE_REQUEST_MISMATCH")

    labor = {}
    for metric, payload in (("u3", u3_payload), ("u6", u6_payload)):
        label = f"{metric.upper()} response"
        document = read_document(payload, label=label)
        found = observations(document, label=label)
        series_present = {sid for sid, _ in found}
        if series_present != {LABOR_SERIES[metric]}:
            raise SelectionError(
                f"{label}: expected exactly {LABOR_SERIES[metric]}, found "
                f"{sorted(series_present)}. "
                + ("U-6 is marked optional in the series catalog; it is not "
                   "optional for a released period, because both "
                   "specifications are published and the computation has a "
                   "live fetch-and-cache fallback that must stay unreachable."
                   if metric == "u6" else ""),
                "CAPTURE_SERIES_ID_WRONG")
        labor[metric] = found

    values = {}
    locators = {}
    missing = []
    for cell in cells:
        if cell["kind"] == "cpi":
            slot = (cell["series_id"], cell["period"])
            text = cpi_observations.get(slot)
            source = "CPI response"
        else:
            slot = (cell["series_id"], cell["period"])
            text = labor[cell["category_id"]].get(slot)
            source = f"{cell['category_id'].upper()} response"
        if text is None:
            missing.append(cell["cell"])
            continue
        values[cell["cell"]] = _parse_value(
            text, kind=cell["kind"], cell=cell["cell"])
        locators[cell["cell"]] = {
            "source": source,
            "series_id": cell["series_id"],
            "period": cell["period"],
            "reported_value": str(text),
        }

    if missing:
        raise SelectionError(
            f"{len(missing)} of {len(cells)} required cells are missing: "
            f"{missing}. Both CPI endpoints and both labor rates must be "
            "present before any candidate comparison, because a comparison "
            "that silently drops a cell compares two different baskets.",
            "CAPTURE_CELLS_MISSING", missing=missing)

    if len(values) != 18:
        raise SelectionError(
            f"{len(values)} cells were bound, not 18",
            "CAPTURE_CELL_COUNT_WRONG")

    cpi_table = []
    for period in (base, reference_period):
        row = {"period": period}
        for category_id in sorted(categories):
            row[category_id] = values[f"{category_id}@{period}"]
        cpi_table.append(row)

    return {
        "reference_period": reference_period,
        "base_period": base,
        "cell_count": len(values),
        "values": values,
        "locators": locators,
        "cpi_table": cpi_table,
        "slack": {
            "u3": [{"period": reference_period,
                    "value": values[f"U3@{reference_period}"]}],
            "u6": [{"period": reference_period,
                    "value": values[f"U6@{reference_period}"]}],
        },
        "categories": categories,
    }


#: What a reference document must declare about itself before a single value
#: in it is treated as independent evidence.
#:
#: An unattributed number is not a reference. If it cannot say where it came
#: from, when that source published it and which vintage it is, then "agrees"
#: means only that two unidentified numbers match.
REFERENCE_ATTRIBUTION = ("source", "source_url_or_citation", "release_date",
                         "vintage", "retrieved_at_utc")

#: Where a reference document's figures came from. Only a transcription from
#: an attributed published release can establish independent confirmation;
#: the rest can establish agreement, which is a different and smaller claim.
PROVENANCE_PUBLISHED = "published_release"
PROVENANCE_SYNTHETIC = "synthetic"
PROVENANCE_DERIVED = "derived_from_capture"
PROVENANCE_UNSTATED = "unstated"
REFERENCE_PROVENANCE = (PROVENANCE_PUBLISHED, PROVENANCE_SYNTHETIC,
                        PROVENANCE_DERIVED, PROVENANCE_UNSTATED)

#: Per-cell dispositions. ``absent`` is reported, never silently skipped.
DISPOSITION_AGREES = "agrees"
DISPOSITION_DIFFERS = "differs"
DISPOSITION_ABSENT = "no_reference_for_this_cell"
DISPOSITIONS = (DISPOSITION_AGREES, DISPOSITION_DIFFERS, DISPOSITION_ABSENT)

#: Overall reconciliation status, carried into the assembly and the replay.
RECONCILED = "reconciled"
RECONCILIATION_DISPUTED = "disputed"
RECONCILIATION_PENDING = "pending_no_reference"
RECONCILIATION_PARTIAL = "pending_incomplete_reference"


def load_reference(payload: bytes) -> dict:
    """Parse and attribute a reference document, or refuse it.

    Shape::

        {"source": "BLS CPI news release, Table 2",
         "source_url_or_citation": "https://www.bls.gov/news.release/cpi.t02.htm",
         "release_date": "2027-01-13",
         "vintage": "first release",
         "retrieved_at_utc": "2027-01-13T14:02:11Z",
         "precision": "as published, three decimals",
         "values": {"CPI_APPAREL@2026-12": 132.655, ...}}
    """
    try:
        document = json.loads(payload.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise SelectionError(
            f"the reference document is not readable JSON: {exc}",
            "CAPTURE_REFERENCE_UNPARSEABLE") from exc
    if not isinstance(document, dict):
        raise SelectionError(
            "a reference document is a JSON object",
            "CAPTURE_REFERENCE_UNPARSEABLE")
    missing = [field for field in REFERENCE_ATTRIBUTION
               if not str(document.get(field) or "").strip()]
    if missing:
        raise SelectionError(
            f"the reference document does not declare {missing}. An "
            "unattributed number is not independent evidence: without the "
            "source, its release date and its vintage, 'agrees' says only "
            "that two unidentified numbers match.",
            "CAPTURE_REFERENCE_UNATTRIBUTED",
            detail={"missing": missing})
    values = document.get("values")
    if not isinstance(values, dict) or not values:
        raise SelectionError(
            "the reference document carries no 'values' mapping",
            "CAPTURE_REFERENCE_EMPTY")
    parsed = {}
    for cell, value in values.items():
        try:
            parsed[str(cell)] = float(value)
        except (TypeError, ValueError) as exc:
            raise SelectionError(
                f"reference value for {cell!r} is not numeric: {value!r}",
                "CAPTURE_REFERENCE_NOT_NUMERIC") from exc
    document["values"] = parsed
    # Independence is a property of where the figures came from, not of
    # whether they match. The third independent review supplied the
    # exercise's own selection back as the reference: every cell agreed, and
    # the replay reported independently_confirmed=true on a comparison of the
    # capture against itself. Exact agreement is what a true match looks like
    # AND what a copy looks like, so content cannot settle it. The document
    # must say.
    provenance = str(document.get("provenance") or "").strip().lower()
    if provenance and provenance not in REFERENCE_PROVENANCE:
        raise SelectionError(
            f"the reference document declares provenance {provenance!r}, "
            f"which is not one of {list(REFERENCE_PROVENANCE)}.",
            "CAPTURE_REFERENCE_PROVENANCE_UNKNOWN")
    if not provenance:
        # Unstated provenance is treated as unverified rather than published:
        # a document that does not say where its numbers came from cannot
        # confirm anything, and saying so is cheaper than guessing wrong.
        provenance = PROVENANCE_UNSTATED
    document["provenance"] = provenance
    document["establishes_independence"] = provenance == PROVENANCE_PUBLISHED
    return document


def reconciliation(selection: dict,
                   reference: Optional[dict] = None) -> dict:
    """Report every cell independently, with its locator and any comparison.

    ``reference`` is an attributed document from :func:`load_reference`, or a
    bare ``{cell: value}`` mapping for a caller that has already attributed it.
    Where no reference covers a cell the row says so, with a disposition, and
    the overall status is ``pending`` — not a pass.

    The operator command passed no reference at all until the independent
    review pointed out that it reported eighteen cells and zero comparisons,
    which reads like a reconciliation and is not one.
    """
    attribution = None
    values_by_cell: dict = {}
    provenance = PROVENANCE_UNSTATED
    if isinstance(reference, dict) and "values" in reference:
        attribution = {field: reference.get(field)
                       for field in REFERENCE_ATTRIBUTION}
        attribution["precision"] = reference.get("precision")
        provenance = reference.get("provenance") or PROVENANCE_UNSTATED
        attribution["provenance"] = provenance
        values_by_cell = dict(reference["values"])
    elif reference:
        values_by_cell = {str(k): float(v) for k, v in reference.items()}

    rows = []
    for cell in sorted(selection["values"]):
        locator = selection["locators"][cell]
        parsed = selection["values"][cell]
        row = {
            "cell": cell,
            "series_id": locator["series_id"],
            "period": locator["period"],
            "reported": locator["reported_value"],
            "reported_precision": _precision_of(locator["reported_value"]),
            "parsed": parsed,
            "source": locator["source"],
        }
        if cell in values_by_cell:
            expected = values_by_cell[cell]
            agrees = parsed == expected
            row["reference"] = expected
            row["reference_precision"] = _precision_of(expected)
            row["difference"] = parsed - expected
            row["agrees"] = agrees
            row["disposition"] = (DISPOSITION_AGREES if agrees
                                  else DISPOSITION_DIFFERS)
        else:
            row["reference"] = None
            row["agrees"] = None
            row["disposition"] = DISPOSITION_ABSENT
            row["note"] = ("no independent reference supplied for this cell; "
                           "nothing is asserted about it")
        rows.append(row)

    compared = [r for r in rows if r["agrees"] is not None]
    disagreements = [r for r in compared if not r["agrees"]]
    if disagreements:
        status = RECONCILIATION_DISPUTED
    elif not compared:
        status = RECONCILIATION_PENDING
    elif len(compared) < len(rows):
        status = RECONCILIATION_PARTIAL
    else:
        status = RECONCILED

    return {
        "reference_period": selection["reference_period"],
        "base_period": selection["base_period"],
        "cell_count": len(rows),
        "rows": rows,
        "compared": len(compared),
        "uncompared": len(rows) - len(compared),
        "disagreements": [r["cell"] for r in disagreements],
        "disagreement_detail": [
            {"cell": r["cell"], "parsed": r["parsed"],
             "reference": r["reference"], "difference": r["difference"]}
            for r in disagreements],
        "all_eighteen_present": len(rows) == 18,
        "reference_attribution": attribution,
        # Three separate claims, reported separately, because the review
        # found them conflated: whether the figures agree, whether the
        # reference is independent of the capture, and whether the two
        # together amount to confirmation.
        "reference_provenance": provenance,
        "reference_establishes_independence": (
            provenance == PROVENANCE_PUBLISHED),
        "independence_basis": {
            PROVENANCE_PUBLISHED:
                "the reference is transcribed from an attributed published "
                "release, so agreement is independent corroboration",
            PROVENANCE_SYNTHETIC:
                "the reference is explicitly synthetic: agreement shows the "
                "comparison works, and confirms nothing about what was "
                "published",
            PROVENANCE_DERIVED:
                "the reference was derived from this capture, so agreement "
                "is the capture agreeing with itself",
            PROVENANCE_UNSTATED:
                "the reference does not declare where its figures came from, "
                "so it cannot establish independence",
        }[provenance],
        "status": status,
        "status_meaning": {
            RECONCILED: "every selected cell was compared with an attributed "
                        "reference and matched",
            RECONCILIATION_PARTIAL: "the reference covers only some cells; "
                                    "nothing is asserted about the rest",
            RECONCILIATION_PENDING: "no reference was supplied, so no cell "
                                    "has been independently confirmed",
            RECONCILIATION_DISPUTED: "at least one cell disagrees with the "
                                     "attributed reference",
        }[status],
    }


def _precision_of(value) -> Optional[int]:
    """Decimal places as reported, which a float cannot tell you afterwards."""
    text = str(value)
    if "." not in text or "e" in text.lower():
        return 0 if text.strip("-").isdigit() else None
    return len(text.split(".", 1)[1])


def series_kind(series_id: str) -> str:
    """Which rule set applies to this series: ``labor`` or ``cpi``.

    One mapping, so capture and assembly cannot disagree about whether a
    number is a rate bounded by 0–100 or an index level that must be
    positive. ``observation_faults`` applied neither, because it never asked
    the question.
    """
    return "labor" if series_id in set(LABOR_SERIES.values()) else "cpi"


def structural_faults(body: bytes, *, label: str) -> list:
    """Why assembly will refuse this response, asked at capture time.

    :func:`observation_faults` asks about the months the capture was *for*.
    This asks the rest of the same question: whether the response is one
    parseable vintage at all. It runs the very parser assembly runs --
    :func:`observations` -- rather than a second copy of its rules, so the two
    cannot drift apart.

    The fourth independent review supplied, separately, a numeric target year,
    an extra ``M13`` annual row, an invalid ``M14`` row and a contradictory
    duplicate of the previous month. All four captures exited 0, ``due``
    reported the period complete on January 20, and only assembly refused
    them -- days after the release-day window to re-request had closed. Each
    of those rows sits outside the required months, so the per-month check
    never looked at it.

    Returns ``(sentence, diagnostic)`` pairs, empty when assembly's parser
    accepts the document. It never raises: capture archives the bytes whatever
    they contain, and records why they cannot be used.
    """
    try:
        document = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return []  # the response-shape checks own this case, and already ran
    if not isinstance(document, dict) or "Results" not in document:
        return []
    try:
        observations(document, label=label)
    except SelectionError as exc:
        return [(str(exc), exc.diagnostic)]
    except (KeyError, TypeError, AttributeError):
        return []  # malformed in a way the shape checks already report
    return []


def observation_faults(locators, series_ids, required_periods) -> list:
    """Why the required observations in a response are not usable, if they aren't.

    The same question :func:`select` answers at assembly, asked at capture
    time against the locators alone — which is where it has to be asked,
    because release day is the only day the first vintage exists.

    The independent review replaced December's U-6 value with ``-`` and added
    a second, contradictory U-6 observation. Capture exited 0 and marked both
    receipts ``complete``; ``due`` then reported the period complete; and only
    ``assemble``, days later, refused them with
    ``CAPTURE_VALUE_PLACEHOLDER`` and
    ``CAPTURE_CONTRADICTORY_OBSERVATIONS``. The checks existed and ran too
    late to be worth anything.

    Returns a list of plain sentences, empty when every required cell holds
    exactly one usable value. It never raises: capture must archive the bytes
    whatever they contain, and record why they cannot be used.
    """
    wanted = set(required_periods)
    faults = []
    for series_id in series_ids:
        seen = {}
        for locator in locators:
            if locator.get("series_id") != series_id:
                continue
            month = _month_key(locator.get("year"), locator.get("period"))
            if month is None or month not in wanted:
                continue
            seen.setdefault(month, []).append(locator)
        for month in sorted(wanted):
            rows = seen.get(month, [])
            if not rows:
                continue  # absence is _missing_observations' finding, not this one
            values = [r.get("value") for r in rows]
            if len(rows) > 1:
                distinct = {str(v) for v in values}
                if len(distinct) == 1:
                    faults.append(
                        f"{series_id} reports {month} {len(rows)} times. A "
                        "duplicated month means the response was assembled "
                        "from more than one result and cannot be trusted as "
                        "one vintage.")
                else:
                    faults.append(
                        f"{series_id} reports {month} {len(rows)} times with "
                        f"different values ({', '.join(sorted(distinct))}). "
                        "There is no rule for choosing between two eligible "
                        "observations, so neither can be used.")
                continue
            # The same rules assembly applies, asked here rather than
            # restated here. The previous copy stopped after finiteness, so a
            # rate of 101 per cent and an index level of zero both captured
            # clean and were refused days later.
            fault = value_fault(values[0], kind=series_kind(series_id),
                                cell=f"{series_id} {month}")
            if fault is not None:
                faults.append(fault[0])
    return faults


def _month_key(year, period):
    """``2026`` + ``M12`` -> ``2026-12``; anything else -> None."""
    if year is None or not isinstance(period, str):
        return None
    if not MONTH_PERIOD.fullmatch(period):
        return None
    return f"{year}-{period[1:]}"


#: A role is usable, or it is not, for exactly one of these reasons.
ROLE_USABLE = "usable"
ROLE_ABSENT = "absent"
ROLE_UNTRUSTED = "not_in_trusted_log"
ROLE_BYTES_MISSING = "raw_payload_absent"
ROLE_BYTES_CHANGED = "raw_payload_changed"
ROLE_PARTIAL = "receipt_partial"
ROLE_AMBIGUOUS = "competing_vintages"
ROLE_SYNTHETIC = "synthetic_only"


def role_dispositions(archive, log, period: str, roles=("u3", "u6", "cpi"),
                      *, require_live: bool = True) -> dict:
    """Whether each role has evidence that could actually be used.

    One function, called by ``due``, by ``assemble`` and by the capture
    summary, so that the three cannot disagree about what "complete" means —
    which they did. ``due`` counted receipt files whose ``source_mode`` said
    ``live_api``. It did not ask whether the trusted log had ever heard of
    them, whether their bytes were still there, whether those bytes still
    hashed to what was sealed, or whether the observations inside were usable.

    The independent review removed the custody ledger, and separately removed
    one raw response, and ``due`` reported the period complete both times
    while ``verify`` exited 3. A checklist that says complete while the
    evidence is gone is worse than no checklist: it is the thing that loses a
    vintage.

    Returns ``{role: {...}}``. Each entry carries ``usable`` (bool),
    ``disposition`` (one of the ``ROLE_*`` constants) and ``detail`` (a
    sentence naming what is wrong), so every caller reports the same reason.
    """
    log_problem = None
    # Bound before the try, not inside it. The fifth review found a truncated
    # last line exiting 1 with an UnboundLocalError: the read raised, the
    # handler set `trusted` and not `contradictions`, and the branch below
    # reached a name that was never assigned. A damaged ledger must produce a
    # refusal that names the damage, never a crash.
    trusted, contradictions = {}, []
    try:
        entries = log.entries()
        trusted, contradictions = ledger_index(log, archive)
        if not log.path.exists():
            # entries() answers [] for an absent ledger. An absent ledger is
            # a custody failure about the whole archive, not a fact about any
            # one receipt, and saying so is what tells the operator to go
            # looking for the ledger rather than for a capture.
            log_problem = f"the ledger {log.path.name} does not exist"
        elif not entries:
            log_problem = f"the ledger {log.path.name} is empty"
    except IntegrityError as exc:
        # The reader already names the damaged line and why. Keep its
        # sentence: "line 8 is not valid JSON" tells an operator where to
        # look, where the exception's class name alone does not.
        trusted, contradictions = {}, []
        log_problem = str(exc)
    except Exception as exc:  # unreadable for some other reason
        trusted, contradictions = {}, []
        log_problem = f"{type(exc).__name__}"
    log_readable = log_problem is None

    out = {}
    for role in roles:
        receipts = [r for r in _all_receipts(archive)
                    if r.get("dataset") == role
                    and r.get("reference_period") == period]
        if not receipts:
            out[role] = {"usable": False, "disposition": ROLE_ABSENT,
                         "detail": f"no {role.upper()} receipt for {period}"}
            continue

        if not log_readable:
            # Before contradictions: if the ledger could not be read at all,
            # there is no index to disagree with itself, and reporting a
            # disagreement would describe a comparison that never happened.
            out[role] = {
                "usable": False, "disposition": ROLE_UNTRUSTED,
                "detail": (f"the custody ledger cannot be read ({log_problem}), "
                           "so no receipt can be trusted. Receipts and the "
                           "payloads they name live in the archive; only the "
                           "ledger establishes that each write completed."),
            }
            continue

        if contradictions:
            # Reported before any receipt is examined, because a log that
            # disagrees with itself is a fact about the whole archive rather
            # than about one receipt. The fourth review put a conflicting
            # digest BEFORE the valid record and the month read complete, then
            # after it and the month refused: the line order decided it.
            out[role] = {
                "usable": False, "disposition": ROLE_UNTRUSTED,
                "detail": ("the custody ledger contradicts itself, so it "
                           "cannot establish which bytes were committed: "
                           + contradictions[0]),
            }
            continue

        if not log_readable:
            out[role] = {
                "usable": False, "disposition": ROLE_UNTRUSTED,
                "detail": (f"the custody ledger cannot be read ({log_problem}), "
                           "so no receipt can be trusted. Receipts and the "
                           "payloads they name live in the archive; only the "
                           "ledger establishes that each write completed."),
            }
            continue

        candidates = []
        rejected = []
        for receipt in receipts:
            verdict = _receipt_is_usable(archive, trusted, receipt,
                                         require_live=require_live)
            (candidates if verdict["usable"] else rejected).append(
                (receipt, verdict))

        if not candidates:
            worst = rejected[0][1]
            out[role] = {"usable": False, "disposition": worst["disposition"],
                         "detail": worst["detail"],
                         "rejected": [v["disposition"] for _, v in rejected]}
            continue

        digests = {r["sha256"] for r, _ in candidates}
        if len(digests) > 1:
            out[role] = {
                "usable": False, "disposition": ROLE_AMBIGUOUS,
                "detail": (f"{len(digests)} usable {role.upper()} captures for "
                           f"{period} disagree on their bytes. Which is right "
                           "is an operator decision, not a clock comparison."),
            }
            continue

        receipt, _ = candidates[0]
        out[role] = {"usable": True, "disposition": ROLE_USABLE,
                     "detail": f"{receipt['receipt_id']} is trusted, present "
                               "and holds usable observations",
                     "receipt_id": receipt["receipt_id"],
                     "source_mode": receipt.get("source_mode"),
                     "sha256": receipt["sha256"]}
        if rejected:
            out[role]["also_rejected"] = [v["disposition"] for _, v in rejected]
    return out


def _all_receipts(archive) -> list:
    """Every receipt, complete and partial alike.

    A refused capture is archived under ``incomplete/`` — the review asked
    for exactly that, so the bytes the source returned are preserved with a
    partial disposition. But a role whose only evidence is a partial receipt
    must be reported as *partial*, not as *absent*: something was captured,
    something is wrong with it, and an operator can act on that. Reading only
    ``receipts/`` would report the honest refusal as nothing at all.
    """
    import json as _json

    out = []
    for receipt_id in archive.receipts():
        document = archive.receipt(receipt_id)
        # Where it actually is, so the ledger record can be checked against
        # the path rather than against a guess. A partial receipt lives under
        # incomplete/, and assuming receipts/ reported every honest refusal
        # as untrusted.
        document["_relative_path"] = f"receipts/{receipt_id}.json"
        out.append(document)
    incomplete = archive.root / "incomplete"
    if incomplete.is_dir():
        for path in sorted(incomplete.glob("*.json")):
            try:
                document = _json.loads(path.read_bytes())
            except ValueError:
                continue
            document["_relative_path"] = \
                path.relative_to(archive.root).as_posix()
            out.append(document)
    return out


#: The top-level directory an archive object of each kind lives under. The
#: mapping is read both ways: to say where a record's object belongs, and to
#: say what kind of record an object found at a path must have.
KIND_DIRECTORY = {"raw": "raw", "receipt": "receipts",
                  "attempt": "incomplete", "assembly": "assemblies"}
DIRECTORY_KIND = {v: k for k, v in KIND_DIRECTORY.items()}

# Records of things that are NOT objects in the archive. An archive object is
# written once and never again, so a second record under its identity is a
# contradiction. An external report is different in kind: a replay may
# legitimately be saved more than once for the same assembly -- an ordinary
# report and a cross-interpreter one, or the same report copied to a second
# destination -- and each of those is another true statement about that
# assembly, not a competing claim about one immutable object.
#
# The fifth independent review proved the cost of conflating them: on a clean
# restored archive, saving one further legitimate report made `verify` exit 3,
# `replay` exit 2 and the month lose its calendar credit. Keying every kind by
# (kind, id) made two reports for one assembly collide, because a report was
# logged under the id of the assembly it describes.
EXTERNAL_REPORT_KINDS = frozenset({"replay_report"})


def report_identity(assembly_id: str, digest: str) -> str:
    """The id an external report is logged under: distinct, and still linked.

    The assembly stays legible at the front -- an operator reading the ledger
    can still see which assembly a report describes -- and the report's own
    digest makes it distinct from every other report of that assembly.
    """
    return f"{assembly_id}#{digest}"


def report_subject(entry: dict) -> str:
    """Which assembly an external report entry describes.

    Reads the explicit field when present, and otherwise recovers it from the
    id -- a bare assembly id in the records written before report identities
    were distinct, or the linked form written since.
    """
    subject = entry.get("assembly_id")
    if subject:
        return subject
    identifier = entry.get("id") or ""
    return identifier.split("#", 1)[0]


def canonical_identity(archive, relative: str, *, digest: str = None):
    """The ``(kind, id)`` a ledger record for this path is obliged to carry.

    Derived from where the object sits and what it hashes to, never from what
    a log line claims about it. That is the whole point: the fourth
    independent review changed a receipt's id in the ledger and left the path
    and digest alone, and ``verify`` passed, because the index was keyed by
    path. A record naming the wrong object is not a record of this one.

    Returns ``None`` for anything that is not an addressable archive object.
    """
    parts = PurePosixPath(relative).parts
    if not parts:
        return None
    kind = DIRECTORY_KIND.get(parts[0])
    if kind is None:
        return None
    if kind == "raw":
        # A raw object is addressed by its own digest: the id IS the content
        # hash, so an id that is not the hash cannot be a record of it.
        if digest is None:
            from dmi_capture.archive import sha256_file
            target = archive.root / Path(*parts)
            if not target.exists():
                return None
            digest = sha256_file(target)
        return ("raw", digest)
    if len(parts) != 2 or not parts[1].endswith(".json"):
        return None
    return (kind, parts[1][: -len(".json")])


def ledger_index(log, archive=None):
    """One validated index of the custody ledger, for every decision.

    Returns ``(index, contradictions)``. The index is keyed by
    ``(kind, id)``; contradictions are sentences naming a log that disagrees
    with itself.

    Keying by id alone loses records -- a replay report is logged under the
    id of the assembly it describes, so an assembly lookup found a
    ``replay_report``. Keying by path loses the identity of what was
    recorded. Keeping only the last line for a key loses the disagreement
    itself: the fourth review inserted a contradicting digest **before** the
    valid record and ``due`` called the month complete, then inserted the same
    line **after** it and ``due`` refused. The order of two contradictory
    lines decided the answer.

    So a repeated key is examined rather than overwritten. An identical
    retry -- same path, same digest -- is normal and is kept. A repeat that
    disagrees about either is a contradiction, reported whichever line came
    first, and the key is marked unusable so no decision can resolve it by
    picking a side.
    """
    index, contradictions, poisoned = {}, [], set()
    for number, entry in enumerate(log.entries(), start=1):
        fault = ledger_record_shape_fault(entry, line=number)
        if fault is not None:
            # A record that is not a record cannot be indexed, and guessing
            # what it meant would be the silent repair this whole mechanism
            # exists to prevent. It is reported and the key it might have
            # carried stays empty.
            contradictions.append(fault)
            continue
        kind = entry.get("kind")
        identifier = entry.get("id")
        relative = entry.get("relative_path")
        if relative is None and kind == "raw" and entry.get("sha256") \
                and archive is not None:
            relative = str(archive.raw_relpath(entry["sha256"]))
            entry = dict(entry, relative_path=relative)
        if kind in EXTERNAL_REPORT_KINDS:
            # Identity by content, so two different reports of one assembly
            # are two records and not a contradiction, and the same report
            # recorded twice is still one. Records written before report
            # identities were distinct key the same way, so old lines keep
            # their meaning without being rewritten.
            key = (kind, entry.get("sha256"))
            index.setdefault(key, entry)
            continue
        key = (kind, identifier)
        previous = index.get(key)
        if previous is None:
            index[key] = entry
            continue
        same = (previous.get("sha256") == entry.get("sha256")
                and previous.get("relative_path") == entry.get("relative_path"))
        if same:
            continue
        poisoned.add(key)
        contradictions.append(
            f"the trusted log records {kind} {identifier!r} twice and the "
            f"lines disagree: {_entry_location(previous)!r} at "
            f"{previous.get('sha256')!r} against "
            f"{_entry_location(entry)!r} at {entry.get('sha256')!r}. A log "
            "that contradicts itself cannot settle anything about that "
            "object, and which line came first must not decide the answer.")
    for key in poisoned:
        # Neither line is trustworthy, so the key resolves to nothing at all
        # rather than to whichever the reader reached last.
        index.pop(key, None)
    return index, contradictions


def _entry_location(entry: dict):
    """Where a record says its bytes are.

    Archive objects carry ``relative_path``; an external report carries
    ``path``, because it lives outside the archive. Reading only the first
    reported both sides of a disagreement as ``None``, which named neither
    file and told an operator nothing.
    """
    return entry.get("relative_path") or entry.get("path")


def ledger_record_shape_fault(entry, *, line: int):
    """Why this line cannot be used as a custody record, or ``None``.

    Checked at the reader, before any decision consults the index. A JSON
    ``null`` row, a list, or a record missing the fields that give it meaning
    used to reach code that assumed a dict with a kind and a digest, and the
    failure surfaced as an ``AttributeError`` or an unbound local rather than
    as a refusal naming the damaged line.
    """
    if not isinstance(entry, dict):
        kind = type(entry).__name__
        return (f"line {line} of the custody ledger is a JSON {kind}, not a "
                "record. A line that is not an object cannot say what it "
                "vouches for.")
    missing = [field for field in ("kind", "id", "sha256")
               if not isinstance(entry.get(field), str) or not entry[field]]
    if missing:
        return (f"line {line} of the custody ledger is missing "
                f"{', '.join(missing)}. A record without those says nothing "
                "about any object.")
    # The location fields. A list-valued relative_path reached a set, where
    # every consumer but due died with `TypeError: unhashable type: 'list'`;
    # a path that is not a path cannot name the object it vouches for, which
    # is the whole content of the record.
    for field in ("relative_path", "path"):
        if field in entry and not isinstance(entry[field], str):
            kind = type(entry[field]).__name__
            return (f"line {line} of the custody ledger gives {field} as a "
                    f"{kind}, not a string. A record whose location is not a "
                    "path cannot name what it vouches for.")
    # A new external report carries its subject and its digest inside its own
    # identity. The three must agree, because the index keys reports by digest
    # alone: changing only the assembly link, or only the digest suffix, left
    # verify exiting 0 on a record that contradicted itself. Nothing is read
    # from outside the ledger to check this -- the record is checked against
    # itself.
    if entry["kind"] in EXTERNAL_REPORT_KINDS and "#" in entry["id"]:
        subject, _, suffix = entry["id"].partition("#")
        declared = entry.get("assembly_id")
        if isinstance(declared, str) and declared and subject != declared:
            return (f"line {line} of the custody ledger identifies report "
                    f"{entry['id'][:24]}… as belonging to {subject}, but "
                    f"records its assembly as {declared}. A record that "
                    "disagrees with itself about its subject vouches for "
                    "nothing.")
        if suffix != entry["sha256"]:
            return (f"line {line} of the custody ledger identifies a report "
                    f"by digest {suffix[:16]}… but records its digest as "
                    f"{entry['sha256'][:16]}…. The identity and the digest "
                    "are the same claim written twice, and they differ.")
    return None


def trusted_index(log) -> dict:
    """The validated index alone, for callers that report faults per object."""
    return ledger_index(log)[0]


def ledger_record_fault(archive, entry, *, object_id: str, kind: str,
                        relative_path: str, what: str):
    """Why this ledger record does not vouch for this object, or ``None``.

    Membership is not custody. The lookup here used to stop at "the id is in
    the log", which the third independent review exploited twice: it edited a
    receipt's vintage after sealing, and separately relabelled three
    receipts' source mode from fixture to live. Both receipts kept their ids
    and their raw payloads, so ``due`` went on calling the period complete
    while ``verify`` exited 3 — the ledger had recorded a digest nobody was
    comparing.

    The record must be the right kind, name the path the object is actually
    at, and carry the digest the object's own bytes hash to.
    """
    from dmi_capture.archive import sha256_file

    if entry is None:
        return (f"{what} {object_id!r} is in the archive but the trusted log "
                "carries no record of it")
    if entry.get("kind") != kind:
        return (f"the trusted log records {object_id!r} as a "
                f"{entry.get('kind')!r}, not a {kind!r}. A record of one kind "
                "of object says nothing about another")
    if entry.get("relative_path") != relative_path:
        return (f"the trusted log records {what} {object_id!r} at "
                f"{entry.get('relative_path')!r}, but it is at "
                f"{relative_path!r}")
    target = archive.root / relative_path
    if not target.exists():
        return (f"the trusted log records {what} {object_id!r} at "
                f"{relative_path}, and nothing is there")
    found = sha256_file(target)
    if found != entry.get("sha256"):
        return (f"{relative_path} hashes to {found}, but the trusted log "
                f"recorded {entry.get('sha256')!r} for {what} {object_id!r}. "
                "The ledger is the record that the write completed; bytes "
                "that no longer match it were changed after sealing")
    return None


def _receipt_is_usable(archive, trusted: dict, receipt: dict, *,
                       require_live: bool) -> dict:
    """One receipt, against the trusted log and the bytes on disk."""
    from dmi_capture.archive import sha256_file

    receipt_id = receipt.get("receipt_id")
    relative = receipt.get("_relative_path", f"receipts/{receipt_id}.json")
    # A sealed receipt is logged as a 'receipt'; a refused capture's receipt
    # is logged as an 'attempt' under incomplete/. Expecting 'receipt' for
    # both reported every honest refusal as untrusted, which is a different
    # and less useful thing to tell an operator than 'partial'.
    expected_kind = "attempt" if relative.startswith("incomplete/") else "receipt"
    entry = trusted.get((expected_kind, receipt_id))
    fault = ledger_record_fault(
        archive, entry, object_id=receipt_id, kind=expected_kind,
        relative_path=relative, what="receipt")
    if fault is not None:
        # A receipt whose own bytes no longer match the ledger is untrusted,
        # whatever its payload still hashes to.
        return {"usable": False, "disposition": ROLE_UNTRUSTED, "detail": fault}

    if receipt.get("outcome") != "complete" or not receipt.get("eligible_for_replay"):
        reasons = (receipt.get("unusable_observations")
                   or receipt.get("missing_observations")
                   or receipt.get("problems") or ["no detail recorded"])
        return {"usable": False, "disposition": ROLE_PARTIAL,
                "detail": (f"receipt {receipt_id!r} is "
                           f"{receipt.get('outcome')!r}: "
                           + "; ".join(str(r) for r in reasons))}

    raw_relative = receipt.get("raw_relative_path")
    payload = archive.root / raw_relative if raw_relative else None
    if payload is None or not payload.exists():
        return {"usable": False, "disposition": ROLE_BYTES_MISSING,
                "detail": (f"the payload {raw_relative} that receipt "
                           f"{receipt_id!r} names is not in the archive. A "
                           "receipt is not the bytes; a calculation needs "
                           "the bytes.")}

    found = sha256_file(payload)
    if found != receipt.get("sha256"):
        return {"usable": False, "disposition": ROLE_BYTES_CHANGED,
                "detail": (f"{raw_relative} hashes to {found}, but receipt "
                           f"{receipt_id!r} records {receipt.get('sha256')}")}

    # The payload needs its own ledger record, not merely a receipt that
    # names it. The review removed exactly that line and `verify` exited 0
    # while `replay` exited 2: verification counted raw objects THROUGH the
    # receipts, so a receipt vouching for bytes was treated as the ledger
    # vouching for them. Replay always required the direct record. Agreeing
    # with replay is the point of there being one check.
    raw_entry = trusted.get(("raw", receipt.get("sha256")))
    fault = ledger_record_fault(
        archive, raw_entry, object_id=receipt.get("sha256"), kind="raw",
        relative_path=raw_relative, what="payload")
    if fault is not None:
        return {"usable": False, "disposition": ROLE_UNTRUSTED,
                "detail": fault}
    # And it must be the record for THIS role and period: a raw object logged
    # against another dataset is not evidence about this one.
    if raw_entry.get("dataset") not in (None, receipt.get("dataset")):
        return {"usable": False, "disposition": ROLE_UNTRUSTED,
                "detail": (f"the trusted log records payload "
                           f"{receipt.get('sha256')!r} against dataset "
                           f"{raw_entry.get('dataset')!r}, not "
                           f"{receipt.get('dataset')!r}")}
    if raw_entry.get("reference_period") not in (
            None, receipt.get("reference_period")):
        return {"usable": False, "disposition": ROLE_UNTRUSTED,
                "detail": (f"the trusted log records payload "
                           f"{receipt.get('sha256')!r} against period "
                           f"{raw_entry.get('reference_period')!r}, not "
                           f"{receipt.get('reference_period')!r}")}

    if require_live and receipt.get("simulated"):
        # The archive's own label, carried in the receipt. The exercise drives
        # the live code path with its transport replaced, so every receipt in
        # it records live_api -- correctly, since that IS the path that ran.
        # The third review restored that archive into a fresh directory and
        # `due` credited the operational calendar from it. Exercising the real
        # path and being indistinguishable from a real capture are different
        # things, and only the second is a defect.
        return {"usable": False, "disposition": ROLE_SYNTHETIC,
                "detail": (f"receipt {receipt_id!r} belongs to a simulated "
                           "archive: the operational code path was exercised "
                           "with the transport replaced, so the bytes are "
                           "synthetic. A demonstration does not satisfy the "
                           "real calendar.")}
    if require_live and receipt.get("source_mode") != "live_api":
        return {"usable": False, "disposition": ROLE_SYNTHETIC,
                "detail": (f"receipt {receipt_id!r} was captured in "
                           f"{receipt.get('source_mode')!r} mode: a "
                           "demonstration does not satisfy the real calendar")}

    return {"usable": True, "disposition": ROLE_USABLE, "detail": "usable"}
