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


#: The interpreters this repository locks dependencies for. A replay must
#: check the lock belonging to the interpreter it is running on, which is why
#: the digest of each is sealed into the manifest rather than only the one the
#: sealing interpreter happened to use.
SUPPORTED_LOCKS = ("python3.12", "python3.13")


def lock_key() -> str:
    """Which lock the running interpreter is held to."""
    return f"python{sys.version_info.major}.{sys.version_info.minor}"


def lock_path(root: Path, key: Optional[str] = None) -> Path:
    return root / "requirements-lock" / f"{key or lock_key()}.txt"


def dependency_locks(root: Path) -> dict:
    """The digest of every supported lock, by interpreter key.

    Sealed into each manifest so that a replay on 3.13 of a capture sealed on
    3.12 can still check its own lock. Recording only the sealing
    interpreter's digest made the cross-version comparison impossible to do
    correctly, which is part of why it was not being done at all.
    """
    return {key: _digest(lock_path(root, key)) for key in SUPPORTED_LOCKS}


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
        "dependency_lock_key": lock_key(),
        "dependency_locks": dependency_locks(root),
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
        # Where these bytes came from. Omitting it made integrity the only
        # thing a manifest said about its members, and integrity is silent
        # about origin: a fixture payload hashes exactly as well as a live
        # one. The independent review assembled fixture labor with
        # API-path prices and the manifest recorded nothing to tell them
        # apart.
        "source_mode": receipt.get("source_mode"),
        # Carried from the receipt so a restored archive keeps the label.
        "simulated": bool(receipt.get("simulated")),
    }


def _refuse_mixed_origins(members: list, *, allow_mixed: bool = False) -> None:
    """One assembly, one origin — unless the caller says otherwise, loudly.

    An assembly whose labor came from fixtures and whose prices came through
    the API path is not a capture of anything: half of it is a demonstration.
    Integrity cannot notice, because a fixture payload hashes exactly as well
    as a live one, and the review built one and watched ``assemble`` and
    ``replay`` both exit 0 with ``archive_verified: true``.

    An all-fixture assembly stays valid: that is how the demonstration and
    the test suite work, and ``due`` already refuses to credit it against the
    real calendar. What is refused is the mixture.

    ``allow_mixed`` exists for deliberate diagnostic output, and the caller
    that passes it marks the manifest ineligible; it is not a way to make the
    refusal go away.
    """
    modes = {m.get("source_mode") for m in members}
    if len(modes) <= 1:
        return
    if allow_mixed:
        return
    detail = ", ".join(
        f"{m['role']}={m.get('source_mode')!r}" for m in members)
    raise SelectionError(
        "the members of this assembly do not share one origin: " + detail
        + ". Half a capture and half a demonstration is neither. Integrity "
        "says nothing about origin — a fixture payload hashes as well as a "
        "live one — so the mixture is refused here rather than carried into a "
        "manifest that looks sound. Capture every role the same way, or pass "
        "--allow-mixed-origins for clearly labelled diagnostic output that is "
        "marked ineligible.",
        "CAPTURE_MIXED_SOURCE_MODES",
        detail={"modes": sorted(m for m in modes if m is not None),
                "members": [{"role": m["role"], "source_mode": m.get("source_mode")}
                            for m in members]})


def _revision_basis(*, supersedes, predecessor, members, selection,
                    reconciliation, reconciliation_identity):
    """What distinguishes this assembly from its predecessor, in words.

    Derived from the actual differences. It used to be chosen from whether a
    reconciliation was present at all, so a U-6 revision from 8.1 to 8.2 --
    different bytes, a different receipt, a different figure -- was recorded
    as "the members are unchanged and the predecessor is byte-identical",
    with a reference it had not been given. The third independent review
    found that sentence on a verified record, which is worse than no sentence:
    an audit trail that states the opposite of what happened.
    """
    if not supersedes:
        return None
    if predecessor is None:
        # Nothing to compare against; say that rather than assert a reason.
        return (f"supersedes {supersedes}; the predecessor was not available "
                "to this assembly, so what changed is not recorded here")

    changes = []
    before = {m.get("receipt_id"): m.get("sha256")
              for m in predecessor.get("members") or []}
    after = {m.get("receipt_id"): m.get("sha256") for m in members}
    added = sorted(set(after) - set(before))
    dropped = sorted(set(before) - set(after))
    by_role_before = {m.get("role"): m for m in predecessor.get("members") or []}
    by_role_after = {m.get("role"): m for m in members}
    replaced = sorted(
        role for role in set(by_role_before) & set(by_role_after)
        if by_role_before[role].get("sha256") != by_role_after[role].get("sha256"))
    new_roles = sorted(set(by_role_after) - set(by_role_before))

    if new_roles:
        changes.append(
            f"{', '.join(r.upper() for r in new_roles)} was added to a "
            "capture that did not carry it")
    if replaced:
        changes.append(
            f"{', '.join(r.upper() for r in replaced)} was replaced by a "
            "different capture of the same cell")
    for role in replaced:
        changes.append(
            f"{role.upper()}: receipt {by_role_before[role].get('receipt_id')} "
            f"-> {by_role_after[role].get('receipt_id')}")
    if dropped and not replaced and not new_roles:
        changes.append(f"{len(dropped)} member(s) were dropped")
    elif added and not replaced and not new_roles and not dropped:
        changes.append(f"{len(added)} member(s) were added")

    # What the figures themselves did, which is what a reader cares about.
    # A stored selection keeps its values as the source gave them, as text; a
    # fresh selection holds floats. Comparing those directly reported every
    # cell as changed and printed "133.215 -> 133.215", which is how this
    # comparison announced it was wrong.
    def _same(a, b) -> bool:
        if a == b:
            return True
        try:
            return float(str(a)) == float(str(b))
        except (TypeError, ValueError):
            return False

    old_values = ((predecessor.get("selection") or {}).get("values")) or {}
    new_values = ((selection or {}).get("values")) or {}
    moved = sorted(k for k in set(old_values) & set(new_values)
                   if not _same(old_values[k], new_values[k]))
    if moved:
        detail = "; ".join(f"{k} {old_values[k]} -> {new_values[k]}"
                           for k in moved[:4])
        changes.append(
            f"{len(moved)} selected value(s) changed ({detail}"
            + (", and others" if len(moved) > 4 else "") + ")")

    # And what happened to the corroboration, said separately. "Added" is
    # about whether anything was actually compared, not about whether a
    # reconciliation block exists: an unreconciled assembly already carries
    # one, recording that no reference was supplied and nothing was compared.
    old_rec = predecessor.get("reconciliation") or {}
    was, now = old_rec.get("status"), (reconciliation or {}).get("status")
    compared_before = old_rec.get("compared") or 0
    compared_now = (reconciliation or {}).get("compared") or 0
    # The human sentence is generated from the SAME provenance the
    # confirmation fields use. It used to say "attributed published
    # reference" whatever the reference was, so the successor ending
    # 10d3ad4d0e386091 described a published reference in its revision reason
    # while its own structured provenance correctly said the values came from
    # the capture itself. A reader who trusts the sentence and a reader who
    # trusts the field reached opposite conclusions from one manifest.
    provenance = (reconciliation or {}).get("reference_provenance") \
        or "unstated"
    described = {
        "published_release": "an attributed published reference",
        "synthetic": "an explicitly synthetic reference, which establishes "
                     "agreement and not independence",
        "derived_from_capture": "a reference derived from this capture, which "
                                "is the capture compared with itself and "
                                "establishes no independence",
        "unstated": "a reference of unstated provenance, which cannot "
                    "establish independence",
    }.get(provenance, f"a reference of provenance {provenance!r}")

    if predecessor.get("reconciliation_identity") != reconciliation_identity:
        if compared_now and not compared_before:
            changes.append(f"a reconciliation against {described} was added "
                           f"(status {now!r})")
        elif compared_before and not compared_now:
            changes.append("the reconciliation was removed")
        elif reconciliation_identity:
            changes.append(f"the reference it is compared against changed to "
                           f"{described} (status {was!r} -> {now!r})")

    if not changes:
        return (f"supersedes {supersedes}; no difference in members, selected "
                "values or reconciliation was found, which an identical "
                "retry would also show")
    return "; ".join(changes)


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
    allow_mixed: bool = False,
    predecessor: Optional[dict] = None,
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

    _refuse_mixed_origins(members, allow_mixed=allow_mixed)

    complete = cpi_receipt is not None and selection is not None
    # The identity covers the bytes AND what is claimed about them.
    #
    # It used to cover the period and the member digests alone, so an
    # assembly reconciled later against a published reference produced the
    # same id as the unreconciled original and the archive refused the write
    # as a rewrite of a sealed object. The effect was that corroboration could
    # only ever be supplied at the moment of first assembly: get it later —
    # which is the normal case, since the release you compare against may not
    # be out yet — and there was nowhere to put it.
    #
    # Including the reconciliation digest makes a reconciled assembly a
    # distinct versioned successor: the original stays byte-identical, the
    # successor names it under `supersedes`, and both remain in the archive.
    # The reconciliation identity covers the full reference CONTENT, not a
    # summary of it. It used to cover status, compared and attribution alone,
    # so correcting a reference figure from 987 to 988 while the comparison
    # stayed disputed produced the same identity and the archive refused the
    # write as a rewrite of a sealed object. A correction to the thing being
    # compared against is exactly the case a succession record exists for.
    reconciliation_identity = None
    if reconciliation:
        reconciliation_identity = sha256_bytes(canonical_json({
            "status": reconciliation.get("status"),
            "compared": reconciliation.get("compared"),
            "attribution": reconciliation.get("reference_attribution"),
            "reference_values": reconciliation.get("reference_values"),
            "disagreements": reconciliation.get("disagreements"),
            "agreements": reconciliation.get("agreements"),
        }))[:16]
    # Identity binds the predecessor and the receipts actually selected, as
    # well as the bytes. Two assemblies differing only in which receipt was
    # chosen, or in what they supersede, are different records.
    digest_source = canonical_json({
        "reference_period": reference_period,
        "members": [m["sha256"] for m in members],
        "receipts": [m["receipt_id"] for m in members],
        "reconciliation": reconciliation_identity,
        "supersedes": supersedes,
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
        # What distinguishes this assembly from its predecessor, in words,
        # so the audit trail does not have to be inferred from two digests.
        "revision_basis": _revision_basis(
            supersedes=supersedes, predecessor=predecessor, members=members,
            selection=selection, reconciliation=reconciliation,
            reconciliation_identity=reconciliation_identity),
        "reconciliation_identity": reconciliation_identity,
        # True when any member came from a simulated archive. A manifest that
        # does not say so reads exactly like a real one once it is copied
        # somewhere else, which is how the exercise's archive came to satisfy
        # the operational calendar in the review's restoration.
        "simulated": any(m.get("simulated") for m in members),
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
            # The cells, the values on both sides and the difference. Naming
            # which cell disagrees and by how much is the whole use of a
            # reconciliation; a count alone tells an operator nothing to act
            # on.
            "disagreement_detail": (
                (reconciliation or {}).get("disagreement_detail", [])),
            "reference_attribution": (
                (reconciliation or {}).get("reference_attribution")),
            # Sealed, so a replay of this manifest can report independence
            # without re-reading the reference document — which by then may
            # not exist. The attribution alone said who the source claimed to
            # be, never whether it was independent of this capture.
            "reference_provenance": (
                (reconciliation or {}).get("reference_provenance")),
            "reference_establishes_independence": bool(
                (reconciliation or {}).get(
                    "reference_establishes_independence")),
            "independence_basis": (
                (reconciliation or {}).get("independence_basis")),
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
