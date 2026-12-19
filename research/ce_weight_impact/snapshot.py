"""A snapshot root: the repository state a study run reads, and its inventory.

Every number in this study comes from files under one explicit root. The root
is named on the command line, its inventory is hashed, and the inventory
travels with the results, so a reader can tell exactly which state produced
them.

Two things this module refuses to do quietly.

**Merge disagreeing input vintages.** The preserved CPI staging files overlap,
and on the overlap they do not always agree: ``cpi_levels_2023_2024.json`` and
``cpi_levels_2025_2026.json`` both carry 2024-01 through 2024-12, and for
``CPI_OTHER`` they carry different series levels (for example 315.605 against
564.600 for 2024-12). Concatenating them would produce a panel whose answer
depends on iteration order. So a direct replay must draw both of its endpoints
from a *single* staging file, and a request that would need two disagreeing
files raises :class:`MixedSnapshotError`.

**Guess at a missing input.** A period the snapshot does not carry is reported
as unavailable. Nothing is interpolated, carried forward or estimated.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .vectors import CATEGORY_IDS

#: Files a snapshot must carry for the study to run at all.
REQUIRED_INPUTS: Tuple[str, ...] = (
    "data/curated/weights_by_group_2023.json",
    "data/curated/weights_by_group_latest.json",
    "tests/fixtures/ce_2023_required_cells.json",
    "data/outputs/releases.json",
    "data/outputs/published/dmi_timeseries.json",
    "registry/unavailable_periods.json",
    "registry/series_catalog_v0_1.json",
    "research/inputs/bls_cpi_u_other_vs_all_items_2023_2024.csv",
    "research/inputs/SHA256SUMS.txt",
)

#: Preserved price and labour inputs. Optional: without them the study still
#: runs, reporting that no case qualifies for a direct replay.
STAGING_GLOBS: Tuple[str, ...] = (
    "data/staging/cpi_levels_*.json",
    "data/staging/slack_u3_*.json",
    "data/staging/slack_u6_*.json",
)


class SnapshotError(Exception):
    """The snapshot root is not usable as named."""


class MixedSnapshotError(SnapshotError):
    """A request would have to combine input files that disagree."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _period_key(period: str) -> Tuple[int, int]:
    try:
        year, month = period.split("-")
        y, m = int(year), int(month)
    except (ValueError, AttributeError) as exc:
        raise SnapshotError(f"{period!r} is not a YYYY-MM period") from exc
    if len(year) != 4 or not 1 <= m <= 12:
        raise SnapshotError(f"{period!r} is not a YYYY-MM period")
    return y, m


def shift_months(period: str, delta: int) -> str:
    """``shift_months('2026-01', -12) == '2025-01'``."""
    y, m = _period_key(period)
    total = y * 12 + (m - 1) + delta
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


def month_range(first: str, last: str) -> List[str]:
    """Every calendar month from ``first`` to ``last``, both included."""
    a, b = _period_key(first), _period_key(last)
    if a > b:
        raise SnapshotError(f"{first} is after {last}")
    out: List[str] = []
    cur = first
    while _period_key(cur) <= b:
        out.append(cur)
        cur = shift_months(cur, 1)
    return out


@dataclass(frozen=True)
class CpiSource:
    """One preserved CPI level file, kept whole and separate."""

    name: str
    relative_path: str
    sha256: str
    #: ``period -> {category_id: level}``
    levels: Mapping[str, Mapping[str, float]]

    def covers(self, *periods: str) -> bool:
        return all(p in self.levels for p in periods)


@dataclass(frozen=True)
class SlackSource:
    """One preserved unemployment file."""

    name: str
    relative_path: str
    sha256: str
    measure: str
    values: Mapping[str, float]


@dataclass
class Snapshot:
    """One repository state, with a hashed inventory of what it supplied."""

    root: Path
    inventory: Dict[str, str] = field(default_factory=dict)
    cpi_sources: List[CpiSource] = field(default_factory=list)
    slack_sources: List[SlackSource] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    # -- inventory ---------------------------------------------------------

    def path(self, relative: str) -> Path:
        return self.root / relative

    def read_json(self, relative: str) -> object:
        path = self.path(relative)
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise SnapshotError(f"cannot read {relative}: {exc}") from exc

    # -- price inputs ------------------------------------------------------

    def cpi_disagreements(self) -> List[dict]:
        """Every cell on which two preserved CPI files disagree.

        Reported rather than resolved. Which vintage a published release used
        is a question about that release, not about this panel.
        """
        out: List[dict] = []
        for i, left in enumerate(self.cpi_sources):
            for right in self.cpi_sources[i + 1:]:
                shared = sorted(set(left.levels) & set(right.levels))
                for period in shared:
                    for category in CATEGORY_IDS:
                        a = left.levels[period].get(category)
                        b = right.levels[period].get(category)
                        if a is None or b is None:
                            if a != b:
                                out.append({
                                    "period": period,
                                    "category_id": category,
                                    "left_source": left.name,
                                    "right_source": right.name,
                                    "left_value": a,
                                    "right_value": b,
                                    "kind": "presence",
                                })
                            continue
                        if a != b:
                            out.append({
                                "period": period,
                                "category_id": category,
                                "left_source": left.name,
                                "right_source": right.name,
                                "left_value": a,
                                "right_value": b,
                                "kind": "value",
                            })
        return out

    def coherent_cpi_sources(self, reference: str, base: str) -> List[CpiSource]:
        """Files that carry both endpoints, checked for mutual agreement.

        Returns the candidates in file order. Raises
        :class:`MixedSnapshotError` when two of them carry different levels
        for either endpoint: the replay would then depend on which file the
        code happened to read first.
        """
        candidates = [s for s in self.cpi_sources if s.covers(reference, base)]
        for i, left in enumerate(candidates):
            for right in candidates[i + 1:]:
                for period in (reference, base):
                    for category in CATEGORY_IDS:
                        a = left.levels[period].get(category)
                        b = right.levels[period].get(category)
                        if a != b:
                            raise MixedSnapshotError(
                                "the snapshot carries two different CPI "
                                f"vintages for {period} {category}: "
                                f"{left.name} has {a!r}, {right.name} has "
                                f"{b!r}. A direct replay of {reference} "
                                "against a 12-month base of "
                                f"{base} would depend on which file is read."
                            )
        return candidates

    def slack_for(self, measure: str, period: str) -> List[Tuple[SlackSource, float]]:
        """Every preserved reading of ``measure`` for ``period``."""
        out = []
        for source in self.slack_sources:
            if source.measure == measure and period in source.values:
                out.append((source, source.values[period]))
        return out


def _load_cpi(root: Path, path: Path) -> CpiSource:
    doc = json.loads(path.read_text())
    if not isinstance(doc, dict) or not isinstance(doc.get("data"), list):
        raise SnapshotError(f"{path.name} is not a CPI levels document")
    levels: Dict[str, Dict[str, float]] = {}
    for row in doc["data"]:
        period = row.get("period")
        if not isinstance(period, str):
            raise SnapshotError(f"{path.name} has a row with no period: {row!r}")
        _period_key(period)
        if period in levels:
            raise SnapshotError(f"{path.name} carries {period} more than once")
        cells: Dict[str, float] = {}
        for category, value in row.items():
            if category == "period":
                continue
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise SnapshotError(
                    f"{path.name} {period} {category} is not a number: {value!r}"
                )
            cells[category] = float(value)
        levels[period] = cells
    return CpiSource(
        name=path.name,
        relative_path=str(path.relative_to(root)),
        sha256=_sha256(path),
        levels=levels,
    )


def _load_slack(root: Path, path: Path, measure: str) -> SlackSource:
    doc = json.loads(path.read_text())
    rows = doc if isinstance(doc, list) else doc.get("data")
    if not isinstance(rows, list):
        raise SnapshotError(f"{path.name} is not a slack document")
    values: Dict[str, float] = {}
    for row in rows:
        period = row.get("period")
        value = row.get("value")
        if not isinstance(period, str):
            raise SnapshotError(f"{path.name} has a row with no period: {row!r}")
        _period_key(period)
        if period in values:
            raise SnapshotError(f"{path.name} carries {period} more than once")
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise SnapshotError(f"{path.name} {period} value is not a number: {value!r}")
        values[period] = float(value)
    return SlackSource(
        name=path.name,
        relative_path=str(path.relative_to(root)),
        sha256=_sha256(path),
        measure=measure,
        values=values,
    )


def load_snapshot(root: Path) -> Snapshot:
    """Open a snapshot root and hash everything the study will read."""
    root = Path(root).resolve()
    if not root.is_dir():
        raise SnapshotError(f"snapshot root is not a directory: {root}")

    snapshot = Snapshot(root=root)
    missing = [rel for rel in REQUIRED_INPUTS if not (root / rel).is_file()]
    if missing:
        raise SnapshotError(
            f"snapshot root {root} is missing required input(s): {missing}"
        )
    for rel in REQUIRED_INPUTS:
        snapshot.inventory[rel] = _sha256(root / rel)

    for pattern in STAGING_GLOBS:
        for path in sorted(root.glob(pattern)):
            rel = str(path.relative_to(root))
            snapshot.inventory[rel] = _sha256(path)
            if path.name.startswith("cpi_levels_"):
                snapshot.cpi_sources.append(_load_cpi(root, path))
            elif path.name.startswith("slack_u3_"):
                snapshot.slack_sources.append(_load_slack(root, path, "u3"))
            elif path.name.startswith("slack_u6_"):
                snapshot.slack_sources.append(_load_slack(root, path, "u6"))

    if not snapshot.cpi_sources:
        snapshot.notes.append(
            "the snapshot carries no preserved CPI levels, so no case "
            "qualifies for a direct replay"
        )
    return snapshot
