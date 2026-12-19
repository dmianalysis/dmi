"""Published release artifacts: discovery, classification and reconciliation.

Three format generations are in the tree at the frozen merge, and they are
read, not assumed:

``historical`` (167 files, 2011-01 … 2024-11, ``data/outputs/published/historical/``)
    ``contributions``; summary carries ``dmi_income_pressure_gap``; no
    ``spec_id``. Written by ``scripts/backfill_historical.py``.
``pre_manifest`` (15 files, 2024-11 … 2026-02, ``data/outputs/``)
    ``inflation_contributions``; summary carries spread and tilt; no
    ``spec_id``. The baseline convention applies by position, not by a field.
``spec_aware`` (16 files, 2026-03 … 2026-11, ``data/outputs/``)
    adds ``spec_id``, ``slack_measure``, ``inflation_measure`` and
    ``specification``.

The case population is taken from ``data/outputs/releases.json`` — the release
manifest — and never from a filename glob. A glob over ``data/outputs`` at the
frozen merge matches 31 files, 12 of which were never manifest releases
(2024-11, and 2024-12 through 2025-11). A glob is a listing of what is on
disk; the manifest is the record of what was published.

A file is not accepted as evidence about a period until it reconciles with
``data/outputs/published/dmi_timeseries.json``. One does not: a second
``2024-11`` artifact in ``data/outputs/`` disagrees with both the published
series and the backfill file by 0.0325 points on every quintile, because it
was computed from a different CPI vintage. It is recorded as a separate-vintage
artifact, not preferred and not discarded.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .metrics import legacy_summary_fields
from .snapshot import Snapshot, SnapshotError, month_range
from .vectors import CATEGORY_IDS, GROUP_IDS

#: Where published artifacts live, in the order they are searched.
ARTIFACT_LOCATIONS: Tuple[str, ...] = (
    "data/outputs/published/historical",
    "data/outputs",
)

#: Specification ids this study recognizes, with the slack measure each uses.
SPEC_SLACK_MEASURE: Dict[str, str] = {"baseline": "u3", "slack_plus": "u6"}

#: Agreement required between an artifact and the published series, in points.
RECONCILE_TOLERANCE = 1e-12


class ArtifactError(Exception):
    """A release artifact is unusable or inconsistent."""


@dataclass(frozen=True)
class ReleaseArtifact:
    """One release document, with its format and its reconciliation verdict."""

    relative_path: str
    sha256: str
    location: str
    reference_period: str
    spec_id: str
    spec_id_source: str
    generation: str
    contributions_field: str
    alpha: float
    scale_factor: float
    weights_year: int
    slack_measure: str
    slack: float
    #: ``group_id -> inflation`` and ``group_id -> dmi`` exactly as published.
    inflation: Mapping[str, float]
    dmi: Mapping[str, float]
    #: The raw contribution rows, unprojected.
    contribution_rows: Tuple[Mapping, ...]
    #: The published summary block, normalized across generations.
    summary: Mapping[str, object]
    raw_summary: Mapping[str, object]
    reconciles_with_series: Optional[bool]
    reconciliation_max_error: Optional[float]

    def inflation_map(self) -> Dict[str, float]:
        return dict(self.inflation)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_group_block(doc: Mapping, relative: str) -> Tuple[Dict[str, float], Dict[str, float], float]:
    rows = doc.get("dmi_by_group")
    if not isinstance(rows, list):
        raise ArtifactError(f"{relative} carries no dmi_by_group array")
    inflation: Dict[str, float] = {}
    dmi: Dict[str, float] = {}
    slacks: List[float] = []
    seen: set[str] = set()
    for row in rows:
        try:
            g = str(row["group_id"])
            d = row["dmi"]
            i = row["inflation"]
            s = row["slack"]
        except (KeyError, TypeError) as exc:
            raise ArtifactError(f"{relative} has an incomplete group row: {row!r}") from exc
        if g in seen:
            raise ArtifactError(f"{relative} carries {g} more than once")
        seen.add(g)
        for name, value in (("dmi", d), ("inflation", i), ("slack", s)):
            if not isinstance(value, (int, float)) or isinstance(value, bool) \
                    or not math.isfinite(value):
                raise ArtifactError(f"{relative} {g}.{name} is not finite: {value!r}")
        inflation[g] = float(i)
        dmi[g] = float(d)
        slacks.append(float(s))
    missing = sorted(set(GROUP_IDS) - seen)
    extra = sorted(seen - set(GROUP_IDS))
    if missing or extra:
        raise ArtifactError(
            f"{relative} is missing quintiles {missing} and carries unexpected {extra}"
        )
    if len(set(slacks)) != 1:
        raise ArtifactError(
            f"{relative} carries more than one slack value across quintiles: "
            f"{sorted(set(slacks))}. DMI v0.1 applies one national measure."
        )
    return inflation, dmi, slacks[0]


def _check_contribution_rows(
    rows: Sequence, relative: str, field: str
) -> None:
    """Exactly Q1-Q5 times the eight reviewed categories, unique and finite.

    Raised on the way in so that the verdict does not depend on which evidence
    path the study later takes. The PR #51 probe that appended a duplicate row
    to a Slack Plus release passed, because the inversion path reported the
    duplicate while the direct replay succeeded on the document's CPI levels
    and the case was accepted on that. Structure is not an evidence question.
    """
    seen: Dict[Tuple[str, str], float] = {}
    groups, categories = set(), set()
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise ArtifactError(
                f"{relative}.{field}[{index}] is not an object: {row!r}"
            )
        try:
            g = str(row["group_id"])
            c = str(row["category_id"])
            k = row["contribution"]
        except KeyError as exc:
            raise ArtifactError(
                f"{relative}.{field}[{index}] is missing {exc.args[0]!r}"
            ) from exc
        if (g, c) in seen:
            raise ArtifactError(
                f"{relative}.{field} carries {(g, c)!r} more than once; a "
                f"duplicate contribution row makes the array ambiguous "
                f"whichever evidence path reads it"
            )
        if isinstance(k, bool) or not isinstance(k, (int, float)) \
                or not math.isfinite(k):
            raise ArtifactError(
                f"{relative}.{field} contribution for {(g, c)!r} is not a "
                f"finite number: {k!r}"
            )
        seen[(g, c)] = float(k)
        groups.add(g)
        categories.add(c)

    missing_g = sorted(set(GROUP_IDS) - groups)
    extra_g = sorted(groups - set(GROUP_IDS))
    missing_c = sorted(set(CATEGORY_IDS) - categories)
    extra_c = sorted(categories - set(CATEGORY_IDS))
    if missing_g or extra_g or missing_c or extra_c:
        raise ArtifactError(
            f"{relative}.{field} does not carry the reviewed identities: "
            f"missing groups {missing_g}, unexpected groups {extra_g}, "
            f"missing categories {missing_c}, unexpected categories {extra_c}"
        )
    expected = len(GROUP_IDS) * len(CATEGORY_IDS)
    if len(seen) != expected:
        raise ArtifactError(
            f"{relative}.{field} covers {len(seen)} of {expected} "
            f"quintile x category pairs"
        )
    if len(rows) != expected:
        raise ArtifactError(
            f"{relative}.{field} has {len(rows)} rows for {expected} "
            f"quintile x category pairs"
        )


def read_artifact(snapshot: Snapshot, relative: str) -> ReleaseArtifact:
    """Read and classify one release document under the snapshot root."""
    path = snapshot.path(relative)
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ArtifactError(f"cannot read {relative}: {exc}") from exc
    if not isinstance(doc, dict):
        raise ArtifactError(f"{relative} is not a release document")

    period = doc.get("reference_period")
    if not isinstance(period, str):
        raise ArtifactError(f"{relative} carries no reference_period")

    if "contributions" in doc and "inflation_contributions" in doc:
        raise ArtifactError(
            f"{relative} carries both 'contributions' and "
            "'inflation_contributions'; which one the summary was built from "
            "cannot be determined"
        )
    if "contributions" in doc:
        contributions_field = "contributions"
    elif "inflation_contributions" in doc:
        contributions_field = "inflation_contributions"
    else:
        raise ArtifactError(f"{relative} carries no contribution array")
    rows = doc[contributions_field]
    if not isinstance(rows, list):
        raise ArtifactError(f"{relative}.{contributions_field} is not an array")
    # Validate the raw array here, on the way in, not inside one evidence path.
    # A duplicate, missing or extra key is a defect in the document whichever
    # path the study later chooses, and a document whose CPI levels happen to
    # reproduce P must not carry a malformed contribution array through on that
    # strength. Both artifact generations go through the same check.
    _check_contribution_rows(rows, relative, contributions_field)

    params = doc.get("parameters")
    if not isinstance(params, dict):
        raise ArtifactError(f"{relative} carries no parameters block")
    for key in ("alpha", "scale_factor", "weights_year"):
        if key not in params:
            raise ArtifactError(f"{relative}.parameters is missing {key!r}")

    raw_summary = doc.get("summary_metrics")
    if not isinstance(raw_summary, dict):
        raise ArtifactError(f"{relative} carries no summary_metrics block")

    # Generation and specification. Only the spec-aware generation states its
    # specification; for the two older ones the baseline convention applies,
    # and that is recorded as an inference rather than asserted as a field.
    if contributions_field == "contributions":
        generation = "historical"
    elif "spec_id" in params:
        generation = "spec_aware"
    else:
        generation = "pre_manifest"

    declared = doc.get("specification")
    if "spec_id" in params:
        spec_id = str(params["spec_id"])
        spec_id_source = "parameters.spec_id"
        if declared is not None and str(declared) != spec_id:
            raise ArtifactError(
                f"{relative} declares specification={declared!r} and "
                f"parameters.spec_id={spec_id!r}"
            )
    elif declared is not None:
        # A document with no spec_id but an explicit top-level specification
        # states which one it is. Read it rather than assuming the historical
        # convention: assuming would silently overwrite a contradiction with
        # the answer the convention happens to give.
        spec_id = str(declared)
        spec_id_source = "document.specification, with no parameters.spec_id"
    else:
        spec_id = "baseline"
        spec_id_source = (
            "historical convention: before v0.1.12 a release document carried "
            "no spec_id and the only published specification was the baseline "
            "U-3 series"
        )
    if spec_id not in SPEC_SLACK_MEASURE:
        raise ArtifactError(f"{relative} names an unknown spec_id {spec_id!r}")

    # The filename is a second, independent statement of identity in this
    # repository: a non-baseline release is published as
    # dmi_release_<period>_<spec>.json. Where the two disagree the document is
    # self-contradictory and nothing downstream can resolve it.
    stem = Path(relative).stem
    filename_spec = "baseline"
    for candidate in sorted(SPEC_SLACK_MEASURE, key=len, reverse=True):
        if candidate != "baseline" and stem.endswith(f"_{candidate}"):
            filename_spec = candidate
            break
    if filename_spec != spec_id:
        raise ArtifactError(
            f"{relative} identifies as specification {spec_id!r} (from "
            f"{spec_id_source}) but its filename identifies it as "
            f"{filename_spec!r}; a release document cannot be both"
        )

    slack_measure = str(params.get("slack_measure") or SPEC_SLACK_MEASURE[spec_id])
    if slack_measure != SPEC_SLACK_MEASURE[spec_id]:
        raise ArtifactError(
            f"{relative} pairs spec_id {spec_id!r} with slack_measure "
            f"{slack_measure!r}; the reviewed pairing is "
            f"{SPEC_SLACK_MEASURE[spec_id]!r}"
        )

    weights_year_raw = params["weights_year"]
    if isinstance(weights_year_raw, bool) or not isinstance(weights_year_raw, int):
        raise ArtifactError(
            f"{relative}.parameters.weights_year is {weights_year_raw!r}, "
            f"which is not a year. It is never coerced to a default."
        )

    inflation, dmi, slack = _read_group_block(doc, relative)

    location = "historical" if "published/historical" in relative else "outputs"
    return ReleaseArtifact(
        relative_path=relative,
        sha256=_sha256(path),
        location=location,
        reference_period=period,
        spec_id=spec_id,
        spec_id_source=spec_id_source,
        generation=generation,
        contributions_field=contributions_field,
        alpha=float(params["alpha"]),
        scale_factor=float(params["scale_factor"]),
        weights_year=int(params["weights_year"]),
        slack_measure=slack_measure,
        slack=slack,
        inflation=inflation,
        dmi=dmi,
        contribution_rows=tuple(rows),
        summary=legacy_summary_fields(raw_summary),
        raw_summary=dict(raw_summary),
        reconciles_with_series=None,
        reconciliation_max_error=None,
    )


@dataclass(frozen=True)
class PublishedSeries:
    """The published baseline time series, validated on load."""

    sha256: str
    start_period: str
    end_period: str
    calendar: Tuple[str, ...]
    observed: Tuple[str, ...]
    gaps: Tuple[str, ...]
    #: ``(period, group_id) -> observation row``
    rows: Mapping[Tuple[str, str], Mapping]
    declared_count: int

    def dmi(self, period: str, group_id: str) -> float:
        return float(self.rows[(period, group_id)]["dmi"])


def load_series(snapshot: Snapshot) -> PublishedSeries:
    """Read the published series and derive the calendar from it."""
    rel = "data/outputs/published/dmi_timeseries.json"
    doc = snapshot.read_json(rel)
    if not isinstance(doc, dict):
        raise ArtifactError(f"{rel} is not a time-series document")
    observations = doc.get("observations")
    if not isinstance(observations, list):
        raise ArtifactError(f"{rel} carries no observations array")

    rows: Dict[Tuple[str, str], Mapping] = {}
    for row in observations:
        try:
            period = str(row["period"])
            group = str(row["group_id"])
        except (KeyError, TypeError) as exc:
            raise ArtifactError(f"{rel} has an incomplete observation: {row!r}") from exc
        if (period, group) in rows:
            raise ArtifactError(f"{rel} carries ({period}, {group}) more than once")
        for field_name in ("dmi", "inflation", "slack"):
            value = row.get(field_name)
            if not isinstance(value, (int, float)) or isinstance(value, bool) \
                    or not math.isfinite(value):
                raise ArtifactError(
                    f"{rel} ({period}, {group}).{field_name} is not finite: {value!r}"
                )
        rows[(period, group)] = row

    declared = doc.get("observations_count")
    if declared != len(observations):
        raise ArtifactError(
            f"{rel} declares observations_count={declared!r} but carries "
            f"{len(observations)}"
        )

    periods = sorted({p for p, _ in rows})
    for period in periods:
        groups = sorted(g for p, g in rows if p == period)
        if groups != list(GROUP_IDS):
            raise ArtifactError(
                f"{rel} carries quintiles {groups} for {period}, not all five"
            )
    start = str(doc.get("start_period"))
    end = str(doc.get("end_period"))
    if periods and (periods[0] != start or periods[-1] != end):
        raise ArtifactError(
            f"{rel} declares {start}..{end} but carries {periods[0]}..{periods[-1]}"
        )
    calendar = month_range(start, end)
    observed = set(periods)
    gaps = tuple(m for m in calendar if m not in observed)
    return PublishedSeries(
        sha256=snapshot.inventory[rel],
        start_period=start,
        end_period=end,
        calendar=tuple(calendar),
        observed=tuple(periods),
        gaps=gaps,
        rows=rows,
        declared_count=declared,
    )


def reconcile(artifact: ReleaseArtifact, series: PublishedSeries) -> ReleaseArtifact:
    """Attach the artifact's agreement with the published baseline series.

    Only a baseline artifact is comparable: the slack_plus specification is a
    companion series and is deliberately absent from the baseline time series.
    """
    if artifact.spec_id != "baseline":
        return _replace(artifact, reconciles_with_series=None,
                        reconciliation_max_error=None)
    keys = [(artifact.reference_period, g) for g in GROUP_IDS]
    if any(k not in series.rows for k in keys):
        return _replace(artifact, reconciles_with_series=False,
                        reconciliation_max_error=None)
    worst = 0.0
    for group in GROUP_IDS:
        row = series.rows[(artifact.reference_period, group)]
        worst = max(
            worst,
            abs(float(row["dmi"]) - artifact.dmi[group]),
            abs(float(row["inflation"]) - artifact.inflation[group]),
            abs(float(row["slack"]) - artifact.slack),
        )
    return _replace(artifact, reconciles_with_series=worst <= RECONCILE_TOLERANCE,
                    reconciliation_max_error=worst)


def _replace(artifact: ReleaseArtifact, **changes) -> ReleaseArtifact:
    from dataclasses import replace
    return replace(artifact, **changes)


def discover_artifacts(snapshot: Snapshot) -> List[ReleaseArtifact]:
    """Every release document in both locations, classified and reconciled.

    Discovery is for *inventory*: knowing what exists, including duplicates and
    variants. It is never the case population — see
    :func:`build_case_population`.
    """
    series = load_series(snapshot)
    out: List[ReleaseArtifact] = []
    for location in ARTIFACT_LOCATIONS:
        directory = snapshot.path(location)
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("dmi_release_*.json")):
            relative = str(path.relative_to(snapshot.root))
            snapshot.inventory.setdefault(relative, _sha256(path))
            out.append(reconcile(read_artifact(snapshot, relative), series))
    return out


@dataclass(frozen=True)
class Case:
    """One manifest release × specification, with the artifact backing it."""

    release_id: str
    spec_id: str
    reference_period: str
    published_at: str
    status: str
    methodology_version: str
    artifact: ReleaseArtifact

    @property
    def case_id(self) -> str:
        return f"{self.release_id}|{self.spec_id}"


def build_case_population(snapshot: Snapshot) -> List[Case]:
    """The manifest's releases × specifications, joined to their artifacts.

    Joined on release id, reference period and specification. A manifest entry
    whose artifact is missing, whose artifact names a different period, or
    whose artifact's specification disagrees, is an error — not a case quietly
    dropped from the population.
    """
    rel = "data/outputs/releases.json"
    doc = snapshot.read_json(rel)
    if not isinstance(doc, dict) or not isinstance(doc.get("releases"), list):
        raise ArtifactError(f"{rel} is not a release manifest")

    cases: List[Case] = []
    seen: set[Tuple[str, str]] = set()
    for entry in doc["releases"]:
        release_id = entry.get("release_id")
        if not isinstance(release_id, str):
            raise ArtifactError(f"{rel} has a release with no release_id: {entry!r}")
        spec_urls = entry.get("spec_urls")
        if not isinstance(spec_urls, dict) or not spec_urls:
            raise ArtifactError(f"{rel} release {release_id} declares no spec_urls")
        for spec_id in sorted(spec_urls):
            if spec_id not in SPEC_SLACK_MEASURE:
                raise ArtifactError(
                    f"{rel} release {release_id} declares unknown spec {spec_id!r}"
                )
            key = (release_id, spec_id)
            if key in seen:
                raise ArtifactError(f"{rel} declares {key!r} more than once")
            seen.add(key)
            suffix = "" if spec_id == "baseline" else f"_{spec_id}"
            relative = f"data/outputs/dmi_release_{release_id}{suffix}.json"
            if not snapshot.path(relative).is_file():
                raise ArtifactError(
                    f"{rel} release {release_id} spec {spec_id} has no artifact "
                    f"at {relative}"
                )
            snapshot.inventory.setdefault(relative, _sha256(snapshot.path(relative)))
            artifact = read_artifact(snapshot, relative)
            if artifact.reference_period != release_id:
                raise ArtifactError(
                    f"{relative} declares reference_period "
                    f"{artifact.reference_period!r} for release {release_id!r}"
                )
            if artifact.spec_id != spec_id:
                raise ArtifactError(
                    f"{relative} declares spec {artifact.spec_id!r}, "
                    f"the manifest declares {spec_id!r}"
                )
            cases.append(Case(
                release_id=release_id,
                spec_id=spec_id,
                reference_period=release_id,
                published_at=str(entry.get("published_at")),
                status=str(entry.get("status")),
                methodology_version=str(entry.get("methodology_version")),
                artifact=artifact,
            ))
    cases.sort(key=lambda c: (c.release_id, c.spec_id))
    return cases
