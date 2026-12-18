"""Build realistic temporary CE workbooks for the weight-extraction tests.

No workbook binary lives in the repository. These helpers generate an XLSX
that reproduces the structure of a BLS CE published table — a title in A1, a
header row naming the income-group columns, an ``Average annual expenditures``
block whose hierarchy is carried by column A indentation, and
``Mean``/``Share``/``SE``/``RSE`` rows under every item — so the tests exercise
the real parser rather than a stub.

Cell values for the positive cases come from
``tests/fixtures/ce_2023_required_cells.json``, which is attributed and frozen.
Negative cases mutate one thing at a time on top of a valid table, so each
failure is attributable to the rule it is meant to break.

This module is a helper, not a test module: it defines no ``test_*``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

import re
import zipfile
from datetime import datetime

import openpyxl
from openpyxl.styles import Alignment

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "ce_2023_required_cells.json"

TITLE_2023 = (
    "Table 1101. Quintiles of income before taxes: Annual expenditure means, "
    "shares, standard errors, and relative standard errors, Consumer "
    "Expenditure Surveys, 2023"
)

#: Header text as the real table writes it, newlines included.
DEFAULT_HEADERS = (
    ("all", "All\nconsumer\nunits"),
    ("Q1", "Lowest\n20\npercent"),
    ("Q2", "Second\n20\npercent"),
    ("Q3", "Third\n20\npercent"),
    ("Q4", "Fourth\n20\npercent"),
    ("Q5", "Highest\n20\npercent"),
)

GROUP_IDS = ("Q1", "Q2", "Q3", "Q4", "Q5")

STRUCT_ORDER = ("Mean", "Share", "SE", "RSE")


def load_fixture() -> Dict:
    return json.loads(FIXTURE_PATH.read_text())


class Row:
    """One worksheet row: a column A label at an indent, plus optional values."""

    __slots__ = ("label", "indent", "values")

    def __init__(self, label: Optional[str], indent: int = 0,
                 values: Optional[Dict[str, object]] = None):
        self.label = label
        self.indent = indent
        self.values = values or {}


def blank() -> Row:
    return Row(None)


def item(
    label: str,
    indent: int,
    shares: Dict[str, object],
    *,
    order: Sequence[str] = STRUCT_ORDER,
    all_share: object = None,
    mean: Optional[Dict[str, object]] = None,
    share_label: str = "Share",
) -> List[Row]:
    """A label row followed by its structural rows, the real table's layout."""
    rows = [Row(label, indent)]
    numeric = [v for v in shares.values() if isinstance(v, (int, float))]
    for name in order:
        if name == "Mean":
            values = mean or {g: float(v) * 1000 for g, v in shares.items()
                              if isinstance(v, (int, float))}
            rows.append(Row("Mean", 0, dict(values)))
        elif name == share_label or name == "Share":
            values = dict(shares)
            if all_share is not None:
                values["all"] = all_share
            rows.append(Row(share_label, 0, values))
        elif name == "SE":
            rows.append(Row("SE", 0, {g: 0.1 for g in shares}))
        elif name == "RSE":
            rows.append(Row("RSE", 0, {g: 1.5 for g in shares}))
        else:
            rows.append(Row(name, 0, {g: 0.0 for g in shares}))
    if not numeric:  # keep the signature honest about unusual share cells
        pass
    return rows


def filler(count: int, label: str = "Other detail", indent: int = 4) -> List[Row]:
    """Valid subordinate detail, used to push a required item far down the sheet."""
    rows: List[Row] = []
    for index in range(count):
        rows.extend(item(f"{label} {index + 1}", indent, {g: 0.1 for g in GROUP_IDS}))
    return rows


#: Every generated workbook is stamped with this instant instead of the clock.
#: openpyxl writes ``dcterms:created`` and ``dcterms:modified`` into
#: ``docProps/core.xml`` and takes each ZIP member's timestamp from
#: ``time.localtime()``, so two identical tables written a second apart would
#: otherwise differ in bytes — and therefore in SHA-256. A test that builds the
#: same table twice would then compare two different source checksums and fail
#: only when the two writes happened to straddle a second boundary.
FIXED_TIMESTAMP = datetime(2023, 1, 1, 0, 0, 0)
_ZIP_DATE_TIME = (1980, 1, 1, 0, 0, 0)
_CREATED = re.compile(
    rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*(</dcterms:(?:created|modified)>)")


def _make_deterministic(path: Path) -> Path:
    """Rewrite a saved workbook so its bytes depend only on its contents."""
    with zipfile.ZipFile(path) as archive:
        members = [(info.filename, archive.read(info.filename))
                   for info in archive.infolist()]
    stamp = FIXED_TIMESTAMP.strftime("%Y-%m-%dT%H:%M:%SZ").encode("ascii")
    rewritten = []
    for name, data in members:
        if name == "docProps/core.xml":
            data = _CREATED.sub(rb"\g<1>" + stamp + rb"\g<2>", data)
        rewritten.append((name, data))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in rewritten:
            info = zipfile.ZipInfo(name, date_time=_ZIP_DATE_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            archive.writestr(info, data)
    return path


def write_workbook(
    path: Path,
    body: Iterable[Row],
    *,
    title: str = TITLE_2023,
    headers: Sequence = DEFAULT_HEADERS,
    header_gap: int = 1,
    sheet_title: str = "Table 1101",
    extra_sheets: Sequence[str] = (),
) -> Path:
    """Write an XLSX whose layout matches the CE published-table family."""
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = sheet_title
    sheet.cell(1, 1).value = title

    header_row = 2 + header_gap
    sheet.cell(header_row, 1).value = "Item"
    for offset, (_, text) in enumerate(headers, start=2):
        sheet.cell(header_row, offset).value = text

    column_of = {key: index for index, (key, _) in enumerate(headers, start=2)}

    row_index = header_row + 1
    for row in body:
        if row.label is not None:
            cell = sheet.cell(row_index, 1)
            cell.value = row.label
            if row.indent:
                cell.alignment = Alignment(indent=row.indent)
        for key, value in row.values.items():
            if key in column_of:
                sheet.cell(row_index, column_of[key]).value = value
        row_index += 1

    for name in extra_sheets:
        workbook.create_sheet(name)

    workbook.properties.created = FIXED_TIMESTAMP
    workbook.properties.modified = FIXED_TIMESTAMP
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)
    return _make_deterministic(path)


# --------------------------------------------------------------------------
# the complete, valid 2023 table
# --------------------------------------------------------------------------

#: Subordinate detail that must not change any parent result. These are the
#: labels the superseded substring matcher also claimed for their parents.
FOOD_DETAIL = (
    ("Food at home", 4, 0.55),
    ("Other food at home", 6, 0.20),
    ("Miscellaneous foods", 8, 0.10),
    ("Fish and seafood", 8, 0.05),
    ("Food away from home", 4, 0.45),
)


def valid_2023_body(
    fixture: Optional[Dict] = None,
    *,
    include_food_detail: bool = True,
    filler_rows: int = 0,
    group_ids: Sequence[str] = GROUP_IDS,
) -> List[Row]:
    """The expenditure block of the real table, from the frozen fixture.

    ``include_food_detail`` adds real subordinate Food rows; a correct parser
    ignores them. ``filler_rows`` pads before the final parents so a required
    item falls well below row 600.
    """
    fixture = fixture or load_fixture()
    cells = fixture["cells"]

    def shares(label: str) -> Dict[str, float]:
        return {g: float(cells[label]["shares"][g]) for g in group_ids}

    def fraction_of(label: str, factor: float) -> Dict[str, float]:
        return {g: round(float(cells[label]["shares"][g]) * factor, 2)
                for g in group_ids}

    rows: List[Row] = [Row("Average annual expenditures", 0), blank()]

    rows += item("Food", 2, shares("Food"))
    if include_food_detail:
        for label, indent, factor in FOOD_DETAIL:
            rows += item(label, indent, fraction_of("Food", factor))
    rows += item("Alcoholic beverages", 2, shares("Alcoholic beverages"))

    rows += item("Housing", 2, shares("Housing"))
    rows += item("Shelter", 4, fraction_of("Housing", 0.55))
    rows += item("Utilities, fuels, and public services", 4,
                 fraction_of("Housing", 0.21))
    rows += item("Natural gas", 6, fraction_of("Housing", 0.02))
    rows += item("Telephone services", 6, shares("Telephone services"))
    rows += item("Residential phone service", 8,
                 fraction_of("Telephone services", 0.1))

    for label in ("Apparel and services", "Transportation", "Healthcare",
                  "Entertainment", "Personal care products and services",
                  "Reading"):
        rows += item(label, 2, shares(label))

    if filler_rows:
        rows += filler(filler_rows)

    for label in ("Education", "Tobacco products and smoking supplies",
                  "Miscellaneous", "Cash contributions",
                  "Personal insurance and pensions"):
        rows += item(label, 2, shares(label))

    rows += [blank(), Row("Sources of income and personal taxes:", 0), blank()]
    rows += item("Income before taxes", 2, {g: 50.0 for g in group_ids})
    rows += [blank(), Row("Addenda:", 0)]
    rows += item("Other financial information:", 2, {g: 1.0 for g in group_ids})
    return rows


def write_valid_2023(path: Path, **kwargs) -> Path:
    """Write the complete, valid 2023 table."""
    body_kwargs = {k: kwargs.pop(k) for k in
                   ("include_food_detail", "filler_rows", "group_ids", "fixture")
                   if k in kwargs}
    return write_workbook(path, valid_2023_body(**body_kwargs), **kwargs)


def find_row(body: Sequence[Row], label: str, *, occurrence: int = 0) -> int:
    """Index of a label inside a body list, for targeted mutation."""
    seen = -1
    for index, row in enumerate(body):
        if row.label == label:
            seen += 1
            if seen == occurrence:
                return index
    raise AssertionError(f"{label!r} (occurrence {occurrence}) not in body")
