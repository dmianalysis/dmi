#!/usr/bin/env python3
"""Synthetic release construction, for forward-compatibility simulation.

**This is not a publication tool.** Nothing here computes a DMI, reads
official source data, or writes anything the public ever sees. It builds
*ephemeral* copies of the repository in a temporary directory and adds
plausibly-shaped future releases to them, so that
``scripts.verify_forward_compatibility`` can run the repository's own
tests against a published state that has moved on. The numbers it invents
are not economics; they exist only to have the shape and the internal
relationships of a release.

Why it exists
-------------
Three consecutive repairs were needed because tests had quietly become
dependent on the published state of one particular month:

* PR #44 — frozen schema fixtures, after manifests advanced past 3.0.0.
* PR #46 — calendar-gap presentation, after October 2026 became
  unavailable.
* PR #47 — the January 2026 restoration, which broke ten tests that had
  pinned the published observation count, and whose own new tests then
  broke under a simulated December release and a simulated second
  registry entry.

Every one of those was discoverable before merge by publishing a
synthetic next month and running the suite. That is all this module is
for. See ``docs/engineering/FORWARD_COMPATIBILITY.md``.

Isolation
---------
Every mutator takes the root of a tree and refuses to touch one that is
not marked synthetic. ``materialise`` writes the marker; the repository
itself never has one, so a mistaken call against a real checkout raises
``NotASyntheticTree`` instead of writing. ``scripts.prepare_deployment``
is invoked with ``cwd`` inside the tree and never with repository paths.

Reuse, not reimplementation
---------------------------
The economics, the summaries, the release note and the deployment tree
all come from the repository's own writers —
``scripts.compute_dmi.build_release_summary``,
``scripts.compute_dmi.generate_release_note_html``,
``scripts.prepare_deployment`` — and the month to publish next comes from
``scripts.unavailable_periods.next_eligible_period``. A second
implementation of any of those would be a second thing to keep in step,
and a simulation that agreed with itself rather than with the
repository.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import uuid
from copy import deepcopy
from pathlib import Path
from typing import Iterable, Optional

from scripts.schema_versions import RELEASES_SCHEMA_VERSION
from scripts.unavailable_periods import (
    REGISTRY_RELATIVE_PATH,
    intervening_months,
    load_registry,
    month_index,
    next_eligible_period,
    release_id_for,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

#: Identifies trees this process created, so cleanup never removes one
#: it merely found. New for each interpreter run; never persisted.
RUN_ID = uuid.uuid4().hex

#: Written into the root of every tree this module creates. Its presence
#: is the licence to write; the repository has no such file.
MARKER_NAME = ".dmi-synthetic-tree"

QUINTILES = ("Q1", "Q2", "Q3", "Q4", "Q5")

OUTPUTS = Path("data") / "outputs"
MANIFEST = OUTPUTS / "releases.json"
LATEST = OUTPUTS / "latest.json"
SPECIFICATIONS = OUTPUTS / "specifications.json"
TIMESERIES = OUTPUTS / "published" / "dmi_timeseries.json"
HEALTH = Path("web") / "health.json"
REGISTRY = REGISTRY_RELATIVE_PATH

#: Directories never copied into a synthetic tree: build caches and
#: virtual environments. Everything else is copied, because a test that
#: reads an unexpected file must read the same file it would read in the
#: checkout.
#:
#: ``.git`` *is* copied. Two tests enumerate tracked Markdown with
#: ``git ls-files``; without the index they silently enumerate nothing
#: and pass vacuously, which is precisely the failure mode this whole
#: exercise exists to prevent. The copy is read-only in practice: nothing
#: here runs a git command that writes.
COPY_EXCLUDE = ("venv", ".venv", "__pycache__", ".pytest_cache",
                "node_modules", ".mypy_cache", ".ruff_cache")

MONTH_LABELS = ("January", "February", "March", "April", "May", "June",
                "July", "August", "September", "October", "November",
                "December")


class NotASyntheticTree(RuntimeError):
    """Raised when a mutator is pointed at anything but a synthetic tree."""


# -- marker and guard --------------------------------------------------


def is_synthetic(root: Path) -> bool:
    return (Path(root) / MARKER_NAME).is_file()


def source_checkout(root: Path = REPO_ROOT) -> Path:
    """The real checkout ``root`` came from: itself, unless it is synthetic.

    A test about what is *committed* must read the committed tree, not
    whichever copy it happens to be running in. Inside a synthetic tree
    the marker records where it was copied from; in a checkout there is
    no marker and the answer is the checkout.
    """
    marker = Path(root) / MARKER_NAME
    if marker.is_file():
        recorded = json.loads(marker.read_text()).get("source_root")
        if recorded:
            return Path(recorded)
    return Path(root)


def require_synthetic(root: Path) -> Path:
    """The guard every mutator passes through first.

    A tree is writable only if it carries the marker and is not the
    repository. Both are checked: the marker could in principle be
    created inside a checkout by hand, and the resolved-path comparison
    catches that.
    """
    root = Path(root).resolve()
    if root == REPO_ROOT:
        raise NotASyntheticTree(
            f"{root} is the repository itself. Synthetic releases are never "
            f"written into a real checkout.")
    if not is_synthetic(root):
        raise NotASyntheticTree(
            f"{root} carries no {MARKER_NAME}, so it is not a synthetic tree. "
            f"Build one with materialise() instead of writing here.")
    return root


# -- reading -----------------------------------------------------------


def load(path: Path):
    return json.loads(Path(path).read_text())


def write_json(path: Path, doc) -> None:
    """Write `doc`, keeping whatever trailing-newline convention the file
    already uses, so a synthetic tree is formatted like the checkout it
    came from rather than like this module.
    """
    path = Path(path)
    trailing = ""
    if path.is_file():
        existing = path.read_bytes()
        if existing.endswith(b"\n"):
            trailing = "\n"
    path.write_text(json.dumps(doc, indent=2) + trailing)


def published_ids(root: Path) -> list[str]:
    """Every release id the tree's manifest publishes, oldest first."""
    return sorted(r["release_id"] for r in load(Path(root) / MANIFEST)["releases"])


def latest_release_id(root: Path) -> str:
    return published_ids(root)[-1]


def reviewed_ids(root: Path) -> set[str]:
    entries, _ = load_registry(Path(root) / REGISTRY)
    return set(entries)


def next_period(root: Path) -> str:
    """The next reference period this tree is eligible to publish.

    Derived through ``scripts.unavailable_periods``: the next calendar
    month, unless reviewers have approved it (and any months after it) as
    unavailable, in which case those are stepped over. Never named, so a
    simulation stays correct as the published set and the registry grow.
    """
    return next_eligible_period(latest_release_id(root), Path(root) / REGISTRY)


def observation_count(root: Path) -> int:
    return len(load(Path(root) / TIMESERIES)["observations"])


def period_label(release_id: str) -> str:
    year, month = release_id.split("-")
    return f"{MONTH_LABELS[int(month) - 1]} {year}"


def fingerprint(root: Path, relatives: Iterable[Path] = None) -> dict[str, str]:
    """A hash per published artifact, for before/after integrity checks."""
    import hashlib

    root = Path(root)
    if relatives is None:
        relatives = [MANIFEST, LATEST, SPECIFICATIONS, TIMESERIES, HEALTH,
                     REGISTRY]
    out = {}
    for relative in relatives:
        path = root / relative
        key = Path(relative).as_posix()
        out[key] = (hashlib.sha256(path.read_bytes()).hexdigest()
                    if path.is_file() else "<absent>")
    return out


def tree_fingerprint(root: Path) -> dict[str, str]:
    """A hash per file under the paths a simulation could plausibly touch.

    Used to prove that a run left the original checkout alone, including
    when it failed.
    """
    import hashlib

    root = Path(root)
    out = {}
    for area in ("data", "deploy", "web", "registry", "schemas", "scripts",
                 "tests", ".github"):
        base = root / area
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            out[path.relative_to(root).as_posix()] = hashlib.sha256(
                path.read_bytes()).hexdigest()
    return out


# -- construction ------------------------------------------------------


class UnsafeDestination(Exception):
    """A destination a simulation must not write to or remove."""


def safe_destination(destination: Path,
                     source_root: Path = REPO_ROOT) -> Path:
    """Vet a tree path before anything is copied to it.

    A simulation writes only into a directory it creates itself, so this
    refuses:

    * a path that already exists — an earlier run's leftovers, or
      somebody's own directory that happens to share the name. The
      previous version deleted it, which with ``--workspace`` pointed at
      a real directory would have destroyed data the run did not own;
    * a path whose final component is a symbolic link, so neither the
      copy nor the later cleanup can follow a link out of the workspace;
    * any overlap with the checkout being copied, in either direction —
      a destination inside the source would make ``copytree`` recurse,
      and a destination containing it would put the checkout inside a
      tree the run will delete.

    The parent is resolved first, so an ordinary symlinked temporary
    root (macOS puts ``$TMPDIR`` under ``/var``, itself a link to
    ``/private/var``) is accepted; it is the leaf that must be real.
    """
    destination = Path(destination)
    source = Path(source_root).resolve()
    parent = destination.parent
    parent.mkdir(parents=True, exist_ok=True)
    if not parent.is_dir():                  # pragma: no cover - defensive
        raise UnsafeDestination(f"{parent} is not a directory")
    target = parent.resolve() / destination.name

    if target.is_symlink() or destination.is_symlink():
        raise UnsafeDestination(
            f"{destination} is a symbolic link; a simulation writes only "
            f"inside real directories it creates, so that neither the copy "
            f"nor the cleanup can follow a link out of the workspace")
    if target.exists():
        raise UnsafeDestination(
            f"{target} already exists; a simulation only ever writes a "
            f"directory it created itself, and never deletes one it found. "
            f"Choose a fresh path, or remove it yourself first.")
    if target == source or source in target.parents \
            or target in source.parents:
        raise UnsafeDestination(
            f"{target} overlaps the checkout being copied ({source}); a "
            f"simulation tree must be wholly outside it")
    return target


def materialise(destination: Path, source_root: Path = REPO_ROOT, *,
                exclude: Iterable[str] = COPY_EXCLUDE) -> Path:
    """Copy a checkout into `destination` and mark it synthetic.

    The whole tree is copied apart from ``COPY_EXCLUDE``, because the
    point is to run the repository's own tests inside it and a test may
    read any file the checkout has.

    ``destination`` must not already exist: see `safe_destination`. The
    marker records this process's ``RUN_ID``, so cleanup can tell a tree
    this invocation created from one it merely found.

    `exclude` is for tests that exercise the *builders* only and never
    run the suite inside the tree: adding ``.git`` to it cuts the copy
    from about a second to a fifth of one. A tree that will run the
    suite must keep the default, or the two tests that enumerate tracked
    files with ``git ls-files`` pass vacuously.
    """
    target = safe_destination(destination, source_root)
    shutil.copytree(Path(source_root), target,
                    ignore=shutil.ignore_patterns(*exclude),
                    symlinks=True)
    (target / MARKER_NAME).write_text(json.dumps({
        "synthetic": True,
        "purpose": "forward-compatibility simulation; publishes nothing",
        "source_root": str(Path(source_root).resolve()),
        "created_by": RUN_ID,
    }, indent=2) + "\n")
    return target


def created_by_this_run(root: Path) -> bool:
    """True only for a tree `materialise` created in this process."""
    marker = Path(root) / MARKER_NAME
    if marker.is_symlink() or not marker.is_file():
        return False
    try:
        return json.loads(marker.read_text()).get("created_by") == RUN_ID
    except (OSError, ValueError):            # pragma: no cover - defensive
        return False


def approve_unavailable(root: Path, release_id: str, *,
                        approved_in: str = "dmianalysis/dmi#0",
                        reason: Optional[str] = None,
                        detail: Optional[str] = None) -> dict:
    """Add one valid reviewed unavailable-period entry to a tree.

    The entry is written out explicitly and is visibly synthetic in
    every text field. An earlier version copied ``periods[0]`` and
    overwrote some of its fields, which carried that real entry's
    citations — BLS news releases about the 2025 appropriations lapse —
    onto a month those sources say nothing about. A simulation must not
    put borrowed evidence behind a fabricated claim, even in a throwaway
    tree, and copying whichever entry happened to be first also made the
    result depend on the registry's contents.

    Validated against the registry's own contract before it is written,
    so "valid" means what `check_registry` means, and refused outright
    if the month is already reviewed.

    This simulates what a reviewer would have done in a pull request. It
    does not change the repository's registry and it is not a way to
    create one: in production an entry is only ever added by hand, in a
    reviewed change, and nothing in the pipeline writes that file.
    """
    from scripts.unavailable_periods import check_registry

    root = require_synthetic(root)
    path = root / REGISTRY
    document = load(path)
    if any(e.get("release_id") == release_id for e in document["periods"]):
        raise ValueError(
            f"{release_id} is already reviewed in {root}; a simulation must "
            f"not duplicate a registry entry")
    label = period_label(release_id)
    entry = {
        "release_id": release_id,
        "reason": reason or (
            "synthetic simulation: this month is treated as having no "
            "publishable DMI"),
        "detail": detail or (
            "Synthetic reviewed exception, created by a forward-"
            f"compatibility simulation to represent {label} having no "
            "published DMI. No official source was consulted and no real "
            "month is classified. It exists only inside a throwaway tree "
            "and is never committed."),
        "sources": [{
            "title": (f"Forward-compatibility simulation, {label} "
                      "(synthetic; not an official source)"),
            "url": "https://example.invalid/dmi/forward-compatibility",
        }],
        "approved_in": approved_in,
    }
    document["periods"].append(entry)
    document["periods"].sort(key=lambda e: e["release_id"])
    _, problems = check_registry(document)
    if problems:
        raise ValueError(
            f"the simulated registry would be invalid: {problems}")
    write_json(path, document)
    return entry


def write_registry(root: Path, document: dict) -> None:
    """Replace a synthetic tree's registry document.

    Used to rewrite the order of ``periods`` — array order is not part of
    the contract, and a simulation proves nothing depends on it. Guarded,
    so the only registry a caller can rewrite is a throwaway one.
    """
    root = require_synthetic(root)
    write_json(root / REGISTRY, document)


def registry_path(root: Path) -> Path:
    return Path(root) / REGISTRY


def registry_document(root: Path) -> dict:
    return load(registry_path(root))


def publish_release(root: Path, release_id: Optional[str] = None, *,
                    published_at: Optional[str] = None) -> str:
    """Add one internally consistent synthetic release to a tree.

    Writes, for ``release_id`` (the next eligible period when not given):

    * both specification artifacts, derived from the newest published
      pair so the baseline/slack_plus relationship still holds;
    * the per-specification CSV/Parquet exports and QA reports the
      deployment closure expects;
    * a manifest entry whose summary and ``summary_facts`` come from
      ``build_release_summary`` against the most recent *earlier*
      published release, so a release across reviewed unavailable months
      carries the nonconsecutive comparison the schema requires of it;
    * the release note, from ``generate_release_note_html``;
    * ``specifications.json`` and ``latest.json``;
    * five time-series observations and the counts that follow;
    * ``health.json``.

    It does not rebuild ``deploy/``: call ``rebuild_deploy`` for that,
    once, after the last release.

    Returns the release id written.
    """
    root = require_synthetic(root)
    outputs = root / OUTPUTS

    prior_id = latest_release_id(root)
    release_id = release_id or next_period(root)
    if month_index(release_id) <= month_index(prior_id):
        raise ValueError(
            f"{release_id} is not after {prior_id}, the newest published "
            f"release; a simulation only ever moves forward")
    published_at = published_at or _publication_date(release_id)
    label = period_label(release_id)
    step = month_index(release_id) - month_index(prior_id)

    # -- the two specification artifacts -------------------------------
    artifacts = {}
    for suffix in ("", "_slack_plus"):
        source = load(outputs / f"dmi_release_{prior_id}{suffix}.json")
        artifact = deepcopy(source)
        artifact["reference_period"] = release_id
        if "data_through_label" in artifact:
            artifact["data_through_label"] = label
        for index, row in enumerate(artifact["dmi_by_group"]):
            # A small, deterministic, per-quintile shift. `slack` is left
            # exactly as published: the baseline/slack_plus identity is
            # slack_plus.dmi - baseline.dmi == U6 - U3, and moving one
            # side's slack alone would break it.
            shift = _shift(step, index)
            row["dmi"] = row["dmi"] + shift
            row["inflation"] = row["inflation"] + shift
        for key in ("dmi_median", "dmi_stress"):
            if key in artifact.get("summary_metrics", {}):
                artifact["summary_metrics"][key] += _shift(step, 0)
        write_json(outputs / f"dmi_release_{release_id}{suffix}.json", artifact)
        artifacts["slack_plus" if suffix else "baseline"] = artifact

    for spec in ("baseline", "slack_plus"):
        for extension in ("csv", "parquet"):
            source = outputs / f"dmi-{prior_id}-{spec}.{extension}"
            if source.is_file():
                shutil.copyfile(source,
                                outputs / f"dmi-{release_id}-{spec}.{extension}")
        source = outputs / f"qa_report_{prior_id}_{spec}.json"
        if source.is_file():
            report = load(source)
            report["reference_period"] = release_id
            write_json(outputs / f"qa_report_{release_id}_{spec}.json", report)

    # -- the manifest entry --------------------------------------------
    from scripts.compute_dmi import build_release_summary, generate_release_note_html
    from scripts.release_evidence import build_spec_urls
    from scripts.unavailable_periods import reasons as unavailable_reasons

    manifest = load(outputs / "releases.json")
    prior_entry = next(r for r in manifest["releases"]
                       if r["release_id"] == prior_id)
    entry = deepcopy(prior_entry)
    entry["release_id"] = release_id
    entry["data_through_label"] = label
    entry["published_at"] = published_at
    entry["status"] = "current"
    entry["release_note"] = f"/data/outputs/releases/{release_id}.html"
    # §5: artifact URL construction belongs to scripts.release_evidence
    # alone, and it is evidence-based — a specification appears only when
    # its artifact and exports are actually there. Composing these URLs
    # here would be a second authority, and would hide the case where a
    # simulation forgot to write an export.
    entry["spec_urls"] = build_spec_urls(
        release_id, outputs, require=("baseline", "slack_plus"))
    entry["metrics"] = dict(entry["metrics"])
    for key in ("dmi_median", "dmi_stress"):
        entry["metrics"][key] = artifacts["baseline"]["summary_metrics"][key]
    entry["summary_facts"], entry["summary"] = build_release_summary(
        {key: entry[key]
         for key in ("release_id", "data_through_label", "metrics")},
        {key: prior_entry[key] for key in ("release_id", "metrics")},
        unavailable_reasons=unavailable_reasons(root / REGISTRY),
    )
    for release in manifest["releases"]:
        if release.get("status") == "current":
            release["status"] = "superseded"
    manifest["releases"].insert(0, entry)
    manifest["schema_version"] = RELEASES_SCHEMA_VERSION
    manifest["current_release_id"] = release_id
    write_json(outputs / "releases.json", manifest)

    # -- specifications.json, then the note that reads it ---------------
    specifications = load(outputs / "specifications.json")
    specifications["reference_period"] = release_id
    for spec in specifications["specifications"]:
        spec["release_json"] = spec["release_json"].replace(prior_id, release_id)
        source = artifacts.get(spec["spec_id"], artifacts["baseline"])
        for key in ("dmi_median", "dmi_stress"):
            if key in spec.get("metrics", {}) and key in source.get(
                    "summary_metrics", {}):
                spec["metrics"][key] = source["summary_metrics"][key]
    write_json(outputs / "specifications.json", specifications)

    note = generate_release_note_html(
        release_id, entry["metrics"], entry["summary"],
        specifications=specifications, published_at=published_at)
    (outputs / "releases" / f"{release_id}.html").write_text(note)

    latest = load(outputs / "latest.json")
    latest["current_release_id"] = release_id
    latest["schema_version"] = RELEASES_SCHEMA_VERSION
    if isinstance(latest.get("releases"), list):
        latest["releases"] = [entry]
    write_json(outputs / "latest.json", latest)

    # -- the published series and the health manifest -------------------
    series_path = root / TIMESERIES
    series = load(series_path)
    by_group = {row["group_id"]: row
                for row in artifacts["baseline"]["dmi_by_group"]}
    for group_id in QUINTILES:
        row = by_group[group_id]
        series["observations"].append({
            "period": release_id,
            "group_id": group_id,
            "dmi": row["dmi"],
            "inflation": row["inflation"],
            "slack": row["slack"],
            "weights_vintage": artifacts["baseline"]["parameters"]["weights_year"],
        })
    series["observations_count"] = len(series["observations"])
    series["end_period"] = release_id
    write_json(series_path, series)

    from scripts.health_endpoints import sync_observation_count

    health_path = root / HEALTH
    health = load(health_path)
    sync_observation_count(health, series_path)
    health["latest_period"] = release_id
    health["last_updated"] = published_at
    write_json(health_path, health)
    return release_id


def _shift(step: int, index: int) -> float:
    """A deterministic per-release, per-quintile offset.

    Small enough to stay inside the QA policy's plausible range, and
    distinct per quintile so a test that confuses two groups fails.
    """
    return 0.05 * step + 0.001 * index


def _publication_date(release_id: str) -> str:
    """Mid-month of the month after the reference period.

    The repository's own cadence: November 2026 was published
    2026-12-16, January 2026 on 2026-02-15. The exact day does not
    matter to any contract; that it moves forward does.
    """
    return f"{release_id_for(month_index(release_id) + 1)}-15"


def rebuild_deploy(root: Path, *, python: Optional[str] = None) -> None:
    """Rebuild the tree's ``deploy/`` through the repository's own builder.

    The single builder, run with ``cwd`` inside the tree, so the staged
    tree is the one ``prepare_deployment`` would produce for this
    published state. Nothing is uploaded: ``prepare_deployment`` has no
    deployment authority, and this never passes ``--verify`` a path
    outside the tree.
    """
    root = require_synthetic(root)
    result = subprocess.run(
        [python or sys.executable, "-m", "scripts.prepare_deployment",
         "--output-dir", "deploy"],
        cwd=root, capture_output=True, text=True,
        env=_child_env(root),
    )
    if result.returncode:
        raise RuntimeError(
            "prepare_deployment failed in the synthetic tree:\n"
            + result.stdout[-4000:] + "\n" + result.stderr[-4000:])


def _child_env(root: Path) -> dict:
    """A minimal, offline environment for a child process in the tree."""
    import os

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(root),
        "PYTHONHASHSEED": "0",
        "HOME": os.environ.get("HOME", str(root)),
        "LC_ALL": "C",
        "TZ": "UTC",
        # No BLS_API_KEY, no deployment key, no token: a simulation has no
        # credentials and no network work to do with them.
    }
    for name in ("SYSTEMROOT", "COMSPEC", "PATHEXT", "TEMP", "TMP",
                 "APPDATA", "LOCALAPPDATA", "USERPROFILE"):
        if name in os.environ:          # Windows needs these to start python
            env[name] = os.environ[name]
    return env


def unavailable_between(root: Path, earlier: str, later: str) -> list[str]:
    """Calendar months between two releases that publish nothing."""
    published = set(published_ids(root))
    return [month for month in intervening_months(earlier, later)
            if month not in published]
