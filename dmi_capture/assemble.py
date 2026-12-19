"""Bind a period's captures, the approved weights and the code that will run.

Labor first, then prices
------------------------
The operator collects labor data on its own release day and prices five days
later, so the two captures are sealed days apart. An assembly manifest is how
the second joins the first: a new object that *refers* to receipts already
sealed. The labor receipt is never reopened to add a CPI field. Nothing in
:mod:`dmi_capture.archive` can reopen it — that is enforced there, not
promised here.

A partial assembly is written too, with ``complete: false``, so "labor captured,
prices not yet" is a recorded state rather than a gap. It is ineligible for
replay until the prices arrive and a new, complete assembly is sealed.

What else the manifest binds
----------------------------
A replay that regenerates the same numbers proves nothing unless the inputs
were the same ones. So the manifest records, by digest: the approved 2023
weight vector and its approval id, the year file and the ``latest`` alias, the
source CE workbook and mapping checksums the approval itself names, the series
catalog, the calculation code, the dependency lock, the interpreter and the
platform.

One of those is a reference rather than a copy. ``data/raw/`` in this
repository holds only ``.gitkeep``: the CE workbook that produced the approved
weights is not committed. The manifest records the digest the approval record
states and marks the workbook ``not_in_repository``. It does not pretend to
have verified a file it cannot see, and :func:`weights_binding` says so in the
record rather than leaving a reader to assume otherwise.
"""

from __future__ import annotations

import hashlib
import json
import platform
import sys
from pathlib import Path
from typing import Optional, Sequence

from dmi_capture.archive import ASSEMBLY_SCHEMA, canonical_json, sha256_bytes, utcnow
from dmi_capture.errors import ArchiveError
from dmi_capture.select import RECONCILIATION_PENDING, SelectionError

REPO_ROOT = Path(__file__).resolve().parent.parent

#: Every file whose contents can change a published number. Hashed together
#: into one `calculation_code_sha256`, and listed individually so a reviewer
#: can see what was covered.
CALCULATION_CODE = (
    "dmi_calculator/core.py",
    "scripts/compute_dmi.py",
    "scripts/weights_identity.py",
    "dmi_capture/select.py",
    "dmi_capture/replay.py",
)

CURATED_DIR = "data/curated"
ALIAS_NAME = "weights_by_group_latest.json"
CATALOG = "registry/series_catalog_v0_1.json"
APPROVAL_POLICY = "registry/policies/approved_weight_identities_v0_1.json"


def _digest(path: Path) -> Optional[str]:
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def lock_path(root: Path) -> Path:
    major_minor = f"{sys.version_info.major}.{sys.version_info.minor}"
    return root / "requirements-lock" / f"python{major_minor}.txt"


def weights_binding(*, weights_year: int = 2023,
                    root: Optional[Path] = None) -> dict:
    """The approved weight identity, everything it rests on, and its limits."""
    from scripts.weights_identity import assert_approved_weights

    root = Path(root or REPO_ROOT)
    verified = assert_approved_weights(
        weights_year,
        curated_dir=root / CURATED_DIR,
        policy_path=root / APPROVAL_POLICY,
        repo_root=root,
    )
    record = verified["record"]

    workbook_relative = record.get("source_file")
    workbook_path = root / workbook_relative if workbook_relative else None
    workbook_present = bool(workbook_path and workbook_path.exists())
    # Presence is not provenance. The previous version reported
    # "verified_in_repository" on the strength of `exists()` alone, so any file
    # at that path — the independent review used one containing the bytes
    # "not a CE workbook" — was reported as verified provenance back to the CE
    # source. Hash it and compare it with the digest the approval states.
    expected_workbook = record.get("source_workbook_sha256")
    workbook_digest = _digest(workbook_path) if workbook_present else None
    workbook_matches = bool(
        workbook_present and expected_workbook
        and workbook_digest == expected_workbook)
    if workbook_present and not workbook_matches:
        workbook_status = "present_but_does_not_match_the_approval"
        workbook_limitation = (
            f"A file is present at {workbook_relative}, but it hashes to "
            f"{workbook_digest}, while approval {verified['approval_id']!r} "
            f"states {expected_workbook}. This is NOT the workbook the "
            "approved weights were derived from. Provenance is refused, not "
            "merely unverified: remove or replace the file.")
    elif workbook_matches:
        workbook_status = "verified_in_repository"
        workbook_limitation = None
    else:
        workbook_status = "not_in_repository"
        workbook_limitation = (
            f"{workbook_relative} is not committed: data/raw/ holds only "
            ".gitkeep. The digest recorded here is the one the approval "
            "record states, not one this run computed. Provenance back to the "
            "CE workbook is therefore asserted by the approval and NOT "
            "independently verified. To verify it, place the workbook at that "
            "path privately and run `dmi-capture verify --check-workbook`.")

    lock = lock_path(root)
    code_digests = {}
    for relative in CALCULATION_CODE:
        digest = _digest(root / relative)
        if digest is None:
            raise ArchiveError(
                f"{relative} is named as calculation code but is absent. A "
                "binding that silently omits a file it claims to cover is "
                "worse than no binding.",
                "CAPTURE_CODE_BINDING_INCOMPLETE")
        code_digests[relative] = digest

    return {
        "weights_year": weights_year,
        "approval_id": verified["approval_id"],
        "numeric_digest": verified["numeric_digest"],
        "canonical_digest": verified["canonical_digest"],
        "row_count": len(verified["rows"]),
        "year_file": f"{CURATED_DIR}/weights_by_group_{weights_year}.json",
        "year_file_sha256": _digest(
            root / CURATED_DIR / f"weights_by_group_{weights_year}.json"),
        "latest_alias": f"{CURATED_DIR}/{ALIAS_NAME}",
        "latest_alias_sha256": _digest(root / CURATED_DIR / ALIAS_NAME),
        "approval_policy": APPROVAL_POLICY,
        "approval_policy_sha256": _digest(root / APPROVAL_POLICY),
        "source_workbook": workbook_relative,
        "source_workbook_sha256": expected_workbook,
        "source_workbook_present": workbook_present,
        "source_workbook_computed_sha256": workbook_digest,
        "source_workbook_verified": workbook_matches,
        "source_workbook_status": workbook_status,
        "source_workbook_limitation": workbook_limitation,
        "mapping_artifact_sha256": record.get("mapping_artifact_sha256"),
        "policy_artifact_sha256": record.get("policy_artifact_sha256"),
        "series_catalog": CATALOG,
        "series_catalog_sha256": _digest(root / CATALOG),
        "calculation_code": code_digests,
        "calculation_code_sha256": hashlib.sha256(
            canonical_json(code_digests)).hexdigest(),
        "dependency_lock": lock.relative_to(root).as_posix() if lock.exists() else None,
        "dependency_lock_sha256": _digest(lock),
        "interpreter": {
            "version": platform.python_version(),
            "implementation": platform.python_implementation(),
            "executable_basename": Path(sys.executable).name,
        },
        "platform": {
            "platform": platform.platform(),
            "machine": platform.machine(),
            "system": platform.system(),
        },
    }


def _member(receipt: dict, role: str) -> dict:
    if receipt.get("outcome") != "complete":
        raise ArchiveError(
            f"receipt {receipt.get('receipt_id')!r} has outcome "
            f"{receipt.get('outcome')!r}, so it is ineligible for an assembly. "
            "A partial, rejected or superseded attempt is kept as evidence and "
            "never used as an input.",
            "CAPTURE_MEMBER_INELIGIBLE")
    return {
        "role": role,
        "dataset": receipt["dataset"],
        "receipt_id": receipt["receipt_id"],
        "capture_id": receipt["capture_id"],
        "raw_relative_path": receipt["raw_relative_path"],
        "sha256": receipt["sha256"],
        "byte_count": receipt["byte_count"],
        "retrieved_at_utc": receipt["retrieved_at_utc"],
        "source_release_date": receipt.get("source_release_date"),
        "source_vintage": receipt.get("source_vintage"),
        "vintage_known": receipt.get("vintage_known", False),
        "attempt": receipt.get("attempt"),
    }


def assemble(
    *,
    reference_period: str,
    labor_receipts: dict,
    cpi_receipt: Optional[dict] = None,
    selection: Optional[dict] = None,
    reconciliation: Optional[dict] = None,
    weights_year: int = 2023,
    root: Optional[Path] = None,
    supersedes: Optional[str] = None,
) -> dict:
    """Build an assembly manifest. ``cpi_receipt=None`` makes a partial one."""
    from dmi_capture.select import base_period

    members = []
    for role in ("u3", "u6"):
        receipt = labor_receipts.get(role)
        if receipt is None:
            raise ArchiveError(
                f"the {role.upper()} capture is missing. The first available "
                "labor vintage is preserved separately and before prices, so "
                "an assembly without it is not a partial assembly — it is the "
                "wrong order.",
                "CAPTURE_LABOR_MISSING")
        members.append(_member(receipt, role))
    if cpi_receipt is not None:
        members.append(_member(cpi_receipt, "cpi"))

    complete = cpi_receipt is not None and selection is not None
    digest_source = canonical_json({
        "reference_period": reference_period,
        "members": [m["sha256"] for m in members],
    })
    assembly_id = (f"asm-{reference_period}-"
                   f"{sha256_bytes(digest_source)[:16]}"
                   f"{'' if complete else '-partial'}")

    manifest = {
        "schema_version": ASSEMBLY_SCHEMA,
        "assembly_id": assembly_id,
        "reference_period": reference_period,
        "base_period": base_period(reference_period),
        "created_at_utc": utcnow(),
        "members": members,
        "complete": complete,
        "eligible_for_replay": complete,
        "supersedes": supersedes,
        "order": [
            "Labor was captured and sealed first, on its own release day.",
            "Prices were added through this manifest, which refers to the "
            "labor receipts. No sealed receipt was reopened.",
        ],
        "weights_binding": weights_binding(weights_year=weights_year, root=root),
    }
    if complete:
        if selection["reference_period"] != reference_period:
            raise ArchiveError(
                f"the selection is for {selection['reference_period']}, not "
                f"{reference_period}",
                "CAPTURE_ASSEMBLY_PERIOD_MISMATCH")
        manifest["selection"] = {
            "cell_count": selection["cell_count"],
            "values": {k: repr(v) for k, v in sorted(selection["values"].items())},
            "locators": selection["locators"],
            "digest": sha256_bytes(canonical_json(
                {k: repr(v) for k, v in sorted(selection["values"].items())})),
        }
        # Reconciliation status travels with the assembly, so a replay cannot
        # present numbers as confirmed when nothing independent ever confirmed
        # them, and cannot stay quiet about a cell that disagreed.
        manifest["reconciliation"] = {
            "status": (reconciliation or {}).get("status", RECONCILIATION_PENDING),
            "compared": (reconciliation or {}).get("compared", 0),
            "uncompared": (reconciliation or {}).get(
                "uncompared", selection["cell_count"]),
            "disagreements": (reconciliation or {}).get("disagreements", []),
            "reference_attribution": (
                (reconciliation or {}).get("reference_attribution")),
            "note": (
                "No attributed reference was supplied, so no cell in this "
                "assembly has been independently confirmed. The numbers are "
                "reproducible from the archived bytes; that is a different "
                "claim from being right."
                if not (reconciliation or {}).get("compared") else
                "Reconciled against the attributed reference recorded above."),
        }
    else:
        manifest["incomplete_reason"] = (
            "The CPI capture for this period is not sealed yet. This manifest "
            "records what exists so far and is ineligible for replay; a "
            "complete assembly will be sealed separately and will name this "
            "one under `supersedes`.")
    return manifest
