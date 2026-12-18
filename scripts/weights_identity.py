"""Approved-weight-identity guard for the operational release boundary.

Why this exists
---------------
Weights reach a release through two files. The monthly workflow reads
``weights_year`` from the alias ``data/curated/weights_by_group_latest.json``
and passes it to ``scripts.compute_dmi_release``, which opens
``data/curated/weights_by_group_<weights_year>.json``. The existing
``vintage_change_policy`` in ``registry/policies/ce_weights_policy_v0_1.json``
reacts only when ``weights_year`` *changes*. Replacing the numbers inside an
already-published vintage — the exact shape of a weight correction — changes no
year, keeps every group summing to one, and passes that policy untouched. This
module is a separate, explicit approval gate; it does not replace the vintage
policy and the vintage policy does not replace it.

What is pinned
--------------
Two digests of each weights document, both read from
``registry/policies/approved_weight_identities_v0_1.json``:

``numeric_digest``
    The numbers alone, so re-serializing identical weights with different JSON
    formatting is still the same weight set and changing one bit is not.

``canonical_digest``
    The *whole document*, serialized canonically: keys sorted, no insignificant
    whitespace. Harmless whitespace and object key ordering therefore remain
    acceptable, while every value is bound — the declared ``weights_year``, the
    ``grouping``, the source checksum and file, and anything else the document
    says about itself. Approving a digest is approving a described artifact,
    not forty anonymous floats.

Both files are checked against the approval record *and* against each other, so
an alias that misdescribes itself is caught even when the numbers agree. The
expected identity is never computed from the documents being checked.

The guard also returns the rows it verified. Callers must compute from that
snapshot rather than re-opening the file, so nothing can be substituted between
the check and the use.

The policy is read relative to the *code*, not the working directory, because
the pin ships with the code that enforces it. Tests may point ``policy_path``
elsewhere; operational callers must not.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from dmi_pipeline.agents.ce_weights_builder import numeric_digest

__all__ = [
    "WeightsIdentityError",
    "APPROVED_IDENTITIES_PATH",
    "canonical_digest",
    "weights_identity",
    "assert_approved_weights",
]

#: Anchored to the installed code, not to the current working directory.
APPROVED_IDENTITIES_PATH = (
    Path(__file__).resolve().parents[1]
    / "registry"
    / "policies"
    / "approved_weight_identities_v0_1.json"
)

ALIAS_NAME = "weights_by_group_latest.json"

#: Every approval record must carry all of these. A partial record is an
#: ambiguous approval and is refused rather than interpreted generously.
REQUIRED_APPROVAL_FIELDS = (
    "approval_id",
    "weights_year",
    "numeric_digest",
    "canonical_digest",
    "grouping",
    "row_count",
    "group_ids",
    "category_ids",
    "source_checksum",
    "source_file",
    "mapping_id",
    "mapping_artifact",
    "mapping_artifact_sha256",
    "policy_artifact",
    "policy_artifact_sha256",
    "metadata_must_not_declare",
)


class WeightsIdentityError(RuntimeError):
    """The weights offered to a release are not an approved weight set."""


def _load_bytes(path: Path) -> Tuple[Dict, bytes]:
    """Read a document once and parse that exact byte string."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError as exc:
        raise WeightsIdentityError(f"missing weights document: {path}") from exc
    try:
        document = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise WeightsIdentityError(f"{path}: not valid UTF-8 ({exc})") from exc
    except json.JSONDecodeError as exc:
        raise WeightsIdentityError(f"{path}: not valid JSON ({exc})") from exc
    if not isinstance(document, dict):
        raise WeightsIdentityError(f"{path}: top level is not an object")
    return document, raw


def _load(path: Path) -> Dict:
    return _load_bytes(path)[0]


def canonical_digest(document: Dict) -> str:
    """SHA-256 of a document serialized canonically.

    Keys sorted, no insignificant whitespace, UTF-8. Reformatting a document
    does not change this; changing any value does. ``NaN`` and the infinities
    are rejected rather than serialized, because they have no JSON spelling and
    must never become part of an approved identity.
    """
    try:
        payload = json.dumps(
            document, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, allow_nan=False,
        )
    except ValueError as exc:  # NaN / Infinity
        raise WeightsIdentityError(
            f"document cannot be canonicalized: {exc}"
        ) from exc
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def weights_identity(document: Dict, origin: str) -> Dict:
    """Summarize one weights document's identity, numbers and description."""
    rows = document.get("rows")
    if not isinstance(rows, list) or not rows:
        raise WeightsIdentityError(f"{origin}: 'rows' is missing or empty")
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise WeightsIdentityError(f"{origin}: rows[{index}] is not an object")
        for field_name in ("group_id", "category_id", "weight"):
            if field_name not in row:
                raise WeightsIdentityError(
                    f"{origin}: rows[{index}] has no {field_name!r}"
                )
        if isinstance(row["weight"], bool) or not isinstance(
            row["weight"], (int, float)
        ):
            raise WeightsIdentityError(
                f"{origin}: rows[{index}].weight is not a number"
            )
    try:
        digest = numeric_digest(rows)
    except ValueError as exc:  # duplicate keys
        raise WeightsIdentityError(f"{origin}: {exc}") from exc
    metadata = document.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    return {
        "origin": origin,
        "weights_year": document.get("weights_year"),
        "grouping": document.get("grouping"),
        "row_count": len(rows),
        "group_ids": sorted({str(r["group_id"]) for r in rows}),
        "category_ids": sorted({str(r["category_id"]) for r in rows}),
        "numeric_digest": digest,
        "canonical_digest": canonical_digest(document),
        "source_checksum": metadata.get("source_checksum"),
        "source_file": metadata.get("source_file"),
        "metadata_keys": sorted(metadata),
        "rows": rows,
    }


def _approved_entries(policy_path: Path) -> List[Dict]:
    """Load the pins and refuse an incomplete or ambiguous policy."""
    policy = _load(policy_path)
    approved = policy.get("approved")
    if not isinstance(approved, list) or not approved:
        raise WeightsIdentityError(
            f"{policy_path}: no approved weight identities are pinned"
        )
    for index, record in enumerate(approved):
        if not isinstance(record, dict):
            raise WeightsIdentityError(
                f"{policy_path}: approved[{index}] is not an object"
            )
        missing = [f for f in REQUIRED_APPROVAL_FIELDS if record.get(f) is None]
        if missing:
            raise WeightsIdentityError(
                f"{policy_path}: approval "
                f"{record.get('approval_id', f'approved[{index}]')!r} is "
                f"incomplete; it does not pin {missing}. An approval that does "
                "not fully describe the artifact it approves is refused."
            )
    # An approval identifies one document, so approval_id and canonical_digest
    # must each be unique. numeric_digest may legitimately repeat: the same
    # numbers can be approved for more than one vintage, each in its own
    # document, and the canonical digest is what tells those apart.
    for field_name in ("approval_id", "canonical_digest"):
        seen = [str(r[field_name]) for r in approved]
        duplicates = sorted({v for v in seen if seen.count(v) > 1})
        if duplicates:
            raise WeightsIdentityError(
                f"{policy_path}: duplicate {field_name} in 'approved': "
                f"{duplicates}. Approvals must be unambiguous."
            )
    return approved


def _file_sha256(path: Path, label: str) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError as exc:
        raise WeightsIdentityError(
            f"the approval names a {label} that is not present: {path}"
        ) from exc


def assert_approved_weights(
    weights_year: int,
    *,
    curated_dir: Path,
    policy_path: Optional[Path] = None,
    repo_root: Optional[Path] = None,
) -> Dict:
    """Require the alias and the year file to be one fully approved weight set.

    Returns a dict carrying the matching approval record and, under ``rows``,
    the exact row list that was verified. The caller must compute from those
    rows; re-reading the file would reopen the gap this closes.

    Raises :class:`WeightsIdentityError` with a specific reason otherwise; the
    caller must not continue.
    """
    policy_path = Path(policy_path or APPROVED_IDENTITIES_PATH)
    repo_root = Path(repo_root or policy_path.resolve().parents[2])
    curated_dir = Path(curated_dir)
    approved = _approved_entries(policy_path)

    year_file = curated_dir / f"weights_by_group_{weights_year}.json"
    alias_file = curated_dir / ALIAS_NAME

    # Each document is read once and parsed from those same bytes, so every
    # check below describes one snapshot rather than several reads.
    year_doc, year_raw = _load_bytes(year_file)
    alias_doc, alias_raw = _load_bytes(alias_file)
    year_identity = weights_identity(year_doc, str(year_file))
    alias_identity = weights_identity(alias_doc, str(alias_file))

    # 1. The two files must describe the same weight set — the same numbers and
    #    the same statements about them. A replacement that updates only one of
    #    them, or an alias that misdescribes itself, is caught here.
    if year_identity["numeric_digest"] != alias_identity["numeric_digest"]:
        raise WeightsIdentityError(
            "the latest alias and the year file are different weight sets: "
            f"{ALIAS_NAME} numeric_digest={alias_identity['numeric_digest']} "
            f"but weights_by_group_{weights_year}.json numeric_digest="
            f"{year_identity['numeric_digest']}"
        )
    if year_identity["canonical_digest"] != alias_identity["canonical_digest"]:
        differing = sorted(
            field
            for field in ("weights_year", "grouping", "source_checksum",
                          "source_file", "metadata_keys")
            if year_identity[field] != alias_identity[field]
        )
        raise WeightsIdentityError(
            "the latest alias and the year file carry the same numbers but "
            "describe themselves differently: canonical_digest "
            f"{alias_identity['canonical_digest']} vs "
            f"{year_identity['canonical_digest']}"
            + (f"; they disagree on {differing}" if differing else "")
        )

    # 2. The vintage both files advertise must be the vintage being computed.
    if year_identity["weights_year"] != int(weights_year):
        raise WeightsIdentityError(
            f"weights_by_group_{weights_year}.json declares weights_year="
            f"{year_identity['weights_year']!r}, which is not the requested "
            f"weights_year {int(weights_year)}"
        )

    # 3. The weight set must be pinned as approved, by its numbers *and* by the
    #    document those numbers came in. A same-year replacement changes the
    #    numeric digest; relabelling or re-describing an approved set changes
    #    the canonical digest. Neither is approved by the other.
    digest = year_identity["numeric_digest"]
    canonical = year_identity["canonical_digest"]
    by_numbers = [e for e in approved if e["numeric_digest"] == digest]
    if not by_numbers:
        raise WeightsIdentityError(
            "these weights are not an approved weight set.\n"
            f"  numeric_digest : {digest}\n"
            f"  weights_year   : {year_identity['weights_year']}\n"
            f"  grouping       : {year_identity['grouping']}\n"
            f"  alias          : {alias_file}\n"
            f"  year file      : {year_file}\n"
            f"  approved pins  : {policy_path}\n"
            "A new source workbook, mapping, policy revision or numerical "
            "identity needs separate human review and its own entry in that "
            "policy file before any release output may be written."
        )
    exact = [e for e in by_numbers if e["canonical_digest"] == canonical]
    if len(exact) == 1:
        record = exact[0]
    elif len(by_numbers) == 1:
        # One approval carries these numbers but not this document. Use it for
        # the field checks below, which name the specific difference; the
        # canonical check at the end is the backstop.
        record = by_numbers[0]
    else:
        raise WeightsIdentityError(
            "these numbers are approved for other documents, but not for this "
            "one.\n"
            f"  numeric_digest   : {digest}\n"
            f"  canonical_digest : {canonical}\n"
            f"  approvals with these numbers : "
            f"{[e['approval_id'] for e in by_numbers]}\n"
            f"  their documents  : {[e['canonical_digest'] for e in by_numbers]}\n"
            "Approval covers the described artifact, not the numbers alone."
        )

    # 4. Everything the approval describes must hold, for *both* files, so an
    #    approved identity cannot be carried by a document describing a
    #    different vintage, grouping, source, or set of groups and categories.
    for identity in (year_identity, alias_identity):
        where = identity["origin"]
        if identity["weights_year"] != record["weights_year"]:
            raise WeightsIdentityError(
                f"approval {record['approval_id']!r} covers weights_year="
                f"{record['weights_year']!r}; {where} declares "
                f"{identity['weights_year']!r}. A later weight vintage needs "
                "its own approval, even when the numbers are unchanged. "
                "Computing a later reference month from approved "
                f"{record['weights_year']} weights is fine and is not this."
            )
        for field_name in ("grouping", "row_count", "source_checksum", "source_file"):
            if identity[field_name] != record[field_name]:
                raise WeightsIdentityError(
                    f"approval {record['approval_id']!r} expects {field_name}="
                    f"{record[field_name]!r}; {where} has "
                    f"{identity[field_name]!r}"
                )
        for field_name in ("group_ids", "category_ids"):
            if identity[field_name] != sorted(record[field_name]):
                raise WeightsIdentityError(
                    f"approval {record['approval_id']!r} expects {field_name}="
                    f"{sorted(record[field_name])!r}; {where} has "
                    f"{identity[field_name]!r}"
                )
        intruders = sorted(
            set(identity["metadata_keys"]) & set(record["metadata_must_not_declare"])
        )
        if intruders:
            raise WeightsIdentityError(
                f"{where} metadata declares {intruders}, which an approved "
                "legacy weight set must not. Those keys belong to candidate "
                "exports; a document carrying them is a candidate, whatever "
                "its numbers are, and candidates are not approved."
            )

    # 5. The mapping and policy the approval names must be the reviewed ones.
    #    Binding them by content hash means editing either is a methodology
    #    change that needs its own review, not a silent input swap.
    for label, name_field, hash_field in (
        ("mapping artifact", "mapping_artifact", "mapping_artifact_sha256"),
        ("policy artifact", "policy_artifact", "policy_artifact_sha256"),
    ):
        artifact_path = repo_root / record[name_field]
        found = _file_sha256(artifact_path, label)
        if found != record[hash_field]:
            raise WeightsIdentityError(
                f"approval {record['approval_id']!r} pins the {label} "
                f"{record[name_field]} at sha256 {record[hash_field]}, found "
                f"{found}. Changing the reviewed mapping or policy is a "
                "methodology change and needs its own approval."
            )

    # 6. Finally, the whole document must be the approved artifact. The field
    #    checks above name the usual problems; this catches anything else that
    #    was altered, including a value no explicit check anticipates.
    if canonical != record["canonical_digest"]:
        raise WeightsIdentityError(
            "these numbers are approved but this document is not: its "
            "canonical_digest does not match the approval.\n"
            f"  numeric_digest   : {digest}\n"
            f"  canonical_digest : {canonical}\n"
            f"  approved         : {record['canonical_digest']}\n"
            f"  approval         : {record['approval_id']}\n"
            "Approval covers the described artifact, not the numbers alone. "
            "Altering anything the document says about itself makes it a "
            "different artifact needing separate human review."
        )

    return {
        "approval_id": record["approval_id"],
        "numeric_digest": digest,
        "canonical_digest": canonical,
        "weights_year": record["weights_year"],
        "record": record,
        # The verified snapshot. Compute from this, never from a second read.
        "rows": [dict(row) for row in year_identity["rows"]],
        "serialized_sha256": {
            str(year_file): hashlib.sha256(year_raw).hexdigest(),
            str(alias_file): hashlib.sha256(alias_raw).hexdigest(),
        },
    }
