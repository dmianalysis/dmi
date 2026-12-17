#!/usr/bin/env python3
"""Reconcile the published time series against the release manifest.

Why this exists
---------------
``data/outputs/published/dmi_timeseries.json`` and
``data/outputs/releases.json`` describe the same published releases from
two directions, and nothing compared them. January 2026 fell through the
gap that left: its release file, its release note and its manifest entry
were all published on 2026-02-15, but a bulk backfill on 2026-03-22
stopped at 2025-12 and the automation that took over on 2026-03-23
started at 2026-02. The five time-series rows for January were never
written, and the omission survived nine subsequent releases because no
check looked. See ``docs/known-issues/TIMESERIES_CALENDAR_GAPS.md``.

What it checks
--------------
The manifest must exist, parse, and publish at least one release: an
empty ``releases`` list would otherwise make every other check vacuous.
The reviewed unavailable-period registry must exist and validate, for
the same reason.

For every release named in the manifest:

- its authoritative baseline release artifact exists and parses;
- that artifact's ``reference_period`` is the release id;
- that artifact holds **exactly one** well-formed entry for each of
  Q1-Q5 and no other group: no duplicate (identical or conflicting), no
  missing group, no unexpected group, and a numeric ``dmi``,
  ``inflation`` and ``slack`` in each. A group with more than one entry
  has no authoritative value, so nothing is compared against it and
  neither occurrence is preferred to the other;
- the series holds exactly one observation for each of Q1-Q5;
- every observation equals the baseline artifact on ``dmi``,
  ``inflation``, ``slack`` and the applicable weights vintage;
- no observation is duplicated.

And across the documents:

- the series' declared ``observations_count`` equals its actual count,
  and ``health.json`` advertises the same number;
- no month listed in ``registry/unavailable_periods.json`` is also a
  published release or carries observations.

What it deliberately does not check
-----------------------------------
**Observations may legitimately predate the manifest.** The series runs
from 2011-01; the manifest begins at 2025-12 and covers only the months
published under it. 890 of the 945 observations have no manifest entry
and are correct. Requiring one would condemn fourteen years of
legitimate history.

**An absent calendar month is not a defect.** October 2025 is absent and
unclassified, pending a reviewer's decision; October 2026 is a reviewed
unavailable period approved in ``dmianalysis/dmi#40``. Neither is an
error, and this module does not infer one from a gap. What it does check
is the inverse: a month the manifest says was *published* must be in the
series.

Values are compared exactly. The series is a verbatim copy of the
release artifact — nothing here recomputes a DMI — so any difference at
all means the copy diverged from its source, and a tolerance would hide
precisely the corruption this is looking for.

What it never does
------------------
It reports and fails closed. It never writes, repairs or reconciles
anything: a discrepancy in published data is a human decision, as the
January repair was. ``--help`` offers no fix-it flag because there is
none to offer.

Offline and deterministic: four JSON documents and the baseline release
artifacts, no network, no clock, no environment.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parents[1]

#: Where each document lives, relative to the tree being reconciled.
MANIFEST_RELATIVE = Path("data/outputs/releases.json")
TIMESERIES_RELATIVE = Path("data/outputs/published/dmi_timeseries.json")
RELEASE_DIR_RELATIVE = Path("data/outputs")
REGISTRY_RELATIVE = Path("registry/unavailable_periods.json")
#: The repository serves health.json from `web/`; the deploy tree from
#: its root. Everything else sits at the same path in both.
REPO_HEALTH_RELATIVE = Path("web/health.json")
DEPLOY_HEALTH_RELATIVE = Path("health.json")

QUINTILES = ("Q1", "Q2", "Q3", "Q4", "Q5")
#: Fields the series copies verbatim from the baseline release artifact.
VALUE_FIELDS = ("dmi", "inflation", "slack")
PERIOD_RE = re.compile(r"\d{4}-(0[1-9]|1[0-2])")


def release_artifact_name(release_id: str) -> str:
    return f"dmi_release_{release_id}.json"


def _read_json(path: Path) -> tuple[Optional[object], Optional[str]]:
    """Return ``(document, problem)``; exactly one is None."""
    if not path.is_file():
        return None, "is missing"
    try:
        return json.loads(path.read_text()), None
    except OSError as exc:
        return None, f"could not be read: {exc}"
    except ValueError as exc:
        return None, f"is not valid JSON: {exc}"


def _observation_key(observation: dict) -> tuple:
    return (observation.get("period"), observation.get("group_id"))



def _is_number(value: object) -> bool:
    """A JSON number, not a bool (``True`` is an ``int`` in Python)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _baseline_groups(
    label: str,
    groups: list,
) -> tuple[dict[str, dict], set[str], list[str]]:
    """The authoritative row per quintile in a baseline release artifact.

    Returns ``(source, published_groups, problems)``. ``source`` holds a
    row only for a quintile the artifact publishes exactly once, with a
    numeric value in every comparison field; ``published_groups`` names
    every group the artifact mentions at all, so a caller can tell a
    group that is absent from one that is present but unusable.

    A group with more than one entry is **not** resolved by position.
    Neither occurrence is authoritative — taking the first would make the
    outcome depend on the order the entries happen to appear in, so that
    reversing two conflicting duplicates changed whether the discrepancy
    was found at all. Both are reported and neither is used.
    """
    problems: list[str] = []
    occurrences: dict[str, list[tuple[int, dict]]] = {}

    for index, row in enumerate(groups):
        if not isinstance(row, dict):
            problems.append(
                f"{label}: baseline release artifact dmi_by_group[{index}] "
                f"is not an object"
            )
            continue
        group_id = row.get("group_id")
        if not isinstance(group_id, str):
            problems.append(
                f"{label}: baseline release artifact dmi_by_group[{index}] "
                f"has no string group_id (got {group_id!r})"
            )
            continue
        occurrences.setdefault(group_id, []).append((index, row))

    source: dict[str, dict] = {}
    for group_id in sorted(occurrences):
        rows = occurrences[group_id]
        positions = ", ".join(str(index) for index, _ in rows)
        if group_id not in QUINTILES:
            problems.append(
                f"{label}: baseline release artifact publishes unexpected "
                f"group {group_id!r} at dmi_by_group[{positions}]; expected "
                f"exactly {', '.join(QUINTILES)}"
            )
            continue
        if len(rows) > 1:
            first = rows[0][1]
            agreement = (
                "identical"
                if all(other == first for _, other in rows[1:])
                else "conflicting"
            )
            problems.append(
                f"{label} {group_id}: baseline release artifact holds "
                f"{len(rows)} {agreement} entries for it at "
                f"dmi_by_group[{positions}]; exactly one is expected, and "
                f"none of them is authoritative"
            )
            continue
        row = rows[0][1]
        absent = [field for field in VALUE_FIELDS if not _is_number(row.get(field))]
        if absent:
            problems.append(
                f"{label} {group_id}: baseline release artifact entry at "
                f"dmi_by_group[{positions}] has no numeric "
                f"{', '.join(absent)}, so the series cannot be verified "
                f"against it"
            )
            continue
        source[group_id] = row

    for group_id in QUINTILES:
        if group_id not in occurrences:
            problems.append(
                f"{label}: baseline release artifact publishes no entry for "
                f"{group_id}"
            )

    return source, set(occurrences), problems


def _check_manifest_release(
    release_id: str,
    release_dir: Path,
    by_period: dict[str, list[dict]],
) -> list[str]:
    """One published release against its baseline artifact."""
    problems: list[str] = []
    label = f"{release_id}"
    artifact = release_dir / release_artifact_name(release_id)

    baseline, failure = _read_json(artifact)
    if failure is not None:
        return [
            f"{label}: its baseline release artifact "
            f"{release_artifact_name(release_id)} {failure}, so its "
            f"observations cannot be verified"
        ]
    if not isinstance(baseline, dict):
        return [f"{label}: baseline release artifact is not a JSON object"]

    reference_period = baseline.get("reference_period")
    if reference_period != release_id:
        problems.append(
            f"{label}: baseline release artifact declares reference_period "
            f"{reference_period!r}, which is not its release id"
        )

    groups = baseline.get("dmi_by_group")
    if not isinstance(groups, list):
        return problems + [
            f"{label}: baseline release artifact has no dmi_by_group list"
        ]
    source, published_groups, group_problems = _baseline_groups(label, groups)
    problems.extend(group_problems)

    weights_year = (baseline.get("parameters") or {}).get("weights_year")
    if weights_year is None:
        problems.append(
            f"{label}: baseline release artifact declares no "
            f"parameters.weights_year, so the weights vintage of its "
            f"observations cannot be verified"
        )

    observations = by_period.get(release_id, [])
    if not observations:
        problems.append(
            f"{label}: the manifest publishes this release, but the time "
            f"series holds no observation for it"
        )
        return problems

    seen: dict[str, int] = {}
    for observation in observations:
        group_id = observation.get("group_id")
        seen[group_id] = seen.get(group_id, 0) + 1

    for group_id in QUINTILES:
        count = seen.get(group_id, 0)
        if count == 0:
            problems.append(
                f"{label}: no observation for {group_id}, which the "
                f"baseline release artifact publishes"
            )
        elif count > 1:
            problems.append(
                f"{label}: {count} observations for {group_id}; exactly one "
                f"is expected"
            )
    for group_id in sorted(set(seen) - set(QUINTILES)):
        problems.append(
            f"{label}: observation for unexpected group {group_id!r}"
        )

    for observation in sorted(observations, key=lambda o: str(o.get("group_id"))):
        group_id = observation.get("group_id")
        row = source.get(group_id)
        if row is None:
            # A group the artifact publishes unusably — duplicated, or
            # missing a comparison field — has already been reported with
            # its own reason; saying it is "not published" would be wrong.
            if group_id in QUINTILES and group_id not in published_groups:
                problems.append(
                    f"{label}: the series holds {group_id}, which the "
                    f"baseline release artifact does not publish"
                )
            continue
        for field in VALUE_FIELDS:
            published = row.get(field)
            held = observation.get(field)
            if held != published:
                problems.append(
                    f"{label} {group_id}: {field} is {held!r} in the time "
                    f"series and {published!r} in the baseline release "
                    f"artifact"
                )
        if weights_year is not None:
            held_vintage = observation.get("weights_vintage")
            if held_vintage != weights_year:
                problems.append(
                    f"{label} {group_id}: weights_vintage is "
                    f"{held_vintage!r} in the time series and "
                    f"{weights_year!r} in the baseline release artifact"
                )
    return problems


def reconcile(root: Path, health_relative: Path) -> list[str]:
    """Return every discrepancy found in the tree at ``root``.

    An empty list means the published series, the release manifest, the
    baseline release artifacts, the health manifest and the reviewed
    unavailable-period registry are mutually consistent.
    """
    root = Path(root)
    problems: list[str] = []

    manifest, failure = _read_json(root / MANIFEST_RELATIVE)
    if failure is not None:
        return [f"{MANIFEST_RELATIVE.as_posix()} {failure}"]
    timeseries, failure = _read_json(root / TIMESERIES_RELATIVE)
    if failure is not None:
        return [f"{TIMESERIES_RELATIVE.as_posix()} {failure}"]
    if not isinstance(manifest, dict) or not isinstance(manifest.get("releases"), list):
        return [
            f"{MANIFEST_RELATIVE.as_posix()}: must be an object with a "
            f"'releases' list"
        ]
    if not manifest["releases"]:
        # Every check below is driven by the releases the manifest names,
        # so an empty list would reconcile anything at all. A published
        # tree always has at least one release; a manifest that names
        # none is a failure of the manifest, not a clean bill of health.
        return [
            f"{MANIFEST_RELATIVE.as_posix()}: publishes no releases, so "
            f"nothing can be reconciled against it"
        ]
    if not isinstance(timeseries, dict) or not isinstance(
            timeseries.get("observations"), list):
        return [
            f"{TIMESERIES_RELATIVE.as_posix()}: must be an object with an "
            f"'observations' list"
        ]

    observations = timeseries["observations"]
    by_period: dict[str, list[dict]] = {}
    duplicates: dict[tuple, int] = {}
    for observation in observations:
        if not isinstance(observation, dict):
            problems.append("time series holds an observation that is not an object")
            continue
        period = observation.get("period")
        if isinstance(period, str):
            by_period.setdefault(period, []).append(observation)
        key = _observation_key(observation)
        duplicates[key] = duplicates.get(key, 0) + 1
    for key, count in sorted((k, c) for k, c in duplicates.items() if c > 1):
        period, group_id = key
        problems.append(
            f"time series holds {count} observations for {period} "
            f"{group_id}; exactly one is expected"
        )

    # -- the releases the manifest publishes --------------------------------
    release_ids: list[str] = []
    seen_ids: set[str] = set()
    for index, entry in enumerate(manifest["releases"]):
        if not isinstance(entry, dict):
            problems.append(f"releases[{index}]: must be an object")
            continue
        release_id = entry.get("release_id")
        if not isinstance(release_id, str) or not PERIOD_RE.fullmatch(release_id):
            problems.append(
                f"releases[{index}]: release_id must be YYYY-MM, got "
                f"{release_id!r}"
            )
            continue
        if release_id in seen_ids:
            problems.append(f"{release_id}: duplicate entry in the release manifest")
            continue
        seen_ids.add(release_id)
        release_ids.append(release_id)

    release_dir = root / RELEASE_DIR_RELATIVE
    for release_id in sorted(release_ids):
        problems.extend(_check_manifest_release(release_id, release_dir, by_period))

    # -- declared counts, and what health.json advertises -------------------
    actual = len(observations)
    declared = timeseries.get("observations_count")
    if declared != actual:
        problems.append(
            f"{TIMESERIES_RELATIVE.as_posix()} declares observations_count "
            f"{declared!r} but holds {actual} observations"
        )
    health, failure = _read_json(root / health_relative)
    if failure is not None:
        problems.append(f"{health_relative.as_posix()} {failure}")
    elif not isinstance(health, dict):
        problems.append(f"{health_relative.as_posix()}: must be a JSON object")
    else:
        advertised = health.get("observations_count")
        if advertised != actual:
            problems.append(
                f"{health_relative.as_posix()} advertises observations_count "
                f"{advertised!r} but the time series holds {actual} "
                f"observations"
            )

    # -- reviewed unavailable periods ---------------------------------------
    problems.extend(_check_unavailable_periods(root, set(release_ids), by_period))
    return problems


def _check_unavailable_periods(
    root: Path,
    release_ids: set[str],
    by_period: dict[str, list[dict]],
) -> list[str]:
    """A reviewed exception cannot also be published or carry data.

    The registry's own structural contract is enforced by
    ``scripts.unavailable_periods`` — at finalization, and again on the
    published copy by the deployment builder. This restates none of it:
    it reads the entries and checks only what the other two cannot see,
    which is the series and the manifest.
    """
    from scripts.unavailable_periods import load_registry

    path = root / REGISTRY_RELATIVE
    if not path.is_file():
        # load_registry treats a missing file as an empty registry, which
        # is right for a repository that has never needed one and is kept
        # unchanged for its other callers. It is wrong here: a published
        # tree carries the registry, and a tree without it cannot show
        # that no published month is also a reviewed exception.
        return [
            f"{REGISTRY_RELATIVE.as_posix()} is missing, so reviewed "
            f"unavailable periods could not be reconciled"
        ]
    entries, registry_problems = load_registry(path)
    if registry_problems:
        return [
            f"{REGISTRY_RELATIVE.as_posix()} did not validate, so reviewed "
            f"unavailable periods could not be reconciled: "
            f"{registry_problems[0]}"
        ]

    problems: list[str] = []
    for release_id in sorted(entries):
        if release_id in release_ids:
            problems.append(
                f"{release_id}: listed in "
                f"{REGISTRY_RELATIVE.as_posix()} as having no published DMI, "
                f"but the release manifest publishes it"
            )
        held = by_period.get(release_id, [])
        if held:
            problems.append(
                f"{release_id}: listed in "
                f"{REGISTRY_RELATIVE.as_posix()} as having no published DMI, "
                f"but the time series holds {len(held)} observation(s) for it"
            )
    return problems


def reconcile_repository(repo_root: Path = REPO_ROOT) -> list[str]:
    """Reconcile the repository's published documents."""
    return reconcile(Path(repo_root), REPO_HEALTH_RELATIVE)


def reconcile_deploy_tree(deploy_dir: Path) -> list[str]:
    """Reconcile an assembled deploy tree, before it is uploaded."""
    return reconcile(Path(deploy_dir), DEPLOY_HEALTH_RELATIVE)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--repo-root", default=None,
        help="Repository to reconcile (default: this checkout).",
    )
    parser.add_argument(
        "--deploy-tree", default=None,
        help=(
            "Reconcile an assembled deploy tree instead of a repository. "
            "The same checks; health.json is read from the tree root."
        ),
    )
    args = parser.parse_args(argv)

    if args.deploy_tree is not None:
        target = Path(args.deploy_tree)
        problems = reconcile_deploy_tree(target)
    else:
        target = Path(args.repo_root) if args.repo_root else REPO_ROOT
        problems = reconcile_repository(target)

    if problems:
        print(
            f"reconciliation FAILED for {target}: {len(problems)} "
            f"discrepancy(ies). Nothing has been changed.",
            file=sys.stderr,
        )
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        print(
            "\nPublished data is never repaired automatically. Investigate "
            "each discrepancy and correct it in a reviewed change.",
            file=sys.stderr,
        )
        return 1

    print(f"reconciliation passed for {target}: the published time series, "
          f"release manifest, baseline release artifacts, health manifest "
          f"and reviewed unavailable periods agree.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
