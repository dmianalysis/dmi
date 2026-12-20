"""An append-only, content-addressed archive of original source bytes.

Guarantees, and exactly what each one rests on
---------------------------------------------
**Create-only.** Every object is created with ``O_CREAT | O_EXCL``. There is no
code path here that opens an existing object for writing, truncates one,
renames over one, or deletes one — ``open(..., "w")``, ``unlink`` and
``replace`` do not appear. An identical retry reuses the validated bytes
already stored and writes a *separate* receipt, so retry history survives;
changed bytes hash differently and therefore become a different object with a
different id.

**Atomic.** A payload is written to a temporary file on the same filesystem,
flushed, ``fsync``-ed, closed, re-read and re-hashed from the closed file, and
only then linked into place. An interrupted write leaves a file under
``tmp/`` and no object, so a half-written payload is never visible as a
complete one.

**Sealed.** A receipt is the commit marker. A payload with no sealed receipt is
not selectable, and partial or rejected attempts are written under
``incomplete/`` where they are visible but ineligible.

**Verifiable against something else.** Hashes recorded beside the payload prove
nothing: rewrite both and they agree. So every sealed object is also appended
to a *receipt log* that must live outside the archive root, and
:func:`verify` checks the archive against that log. A payload swapped together
with its own manifest is detected; this is tested.

What this module does not claim
-------------------------------
It demonstrates local create-only behaviour and tamper detection. It does
**not** provide write-once retention: nothing here stops an operator with
filesystem access from deleting the whole tree. Production immutability needs
an owner-controlled backend with independently enforced retention, which this
code cannot and does not configure. :func:`storage_assessment` reports that
distinction rather than letting it be inferred.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Iterable, Optional

from dmi_capture.destination import (
    DIR_MODE,
    MARKER_NAME,
    SEALED_FILE_MODE,
    describe_permissions,
    restrict,
    validate_destination,
)
from dmi_capture.errors import ArchiveError, IntegrityError
from dmi_capture.strictjson import DuplicateKey
from dmi_capture.strictjson import loads as strict_loads

ARCHIVE_SCHEMA = "dmi.capture_archive/1"
RECEIPT_SCHEMA = "dmi.capture_receipt/1"
ASSEMBLY_SCHEMA = "dmi.capture_assembly/1"

#: Log kinds that describe the archive from outside it, so `verify` records
#: their digests without expecting to find a file in the tree.
EXTERNAL_KINDS = frozenset({"replay_report"})

RAW_DIR = "raw"
RECEIPT_DIR = "receipts"
INCOMPLETE_DIR = "incomplete"
ASSEMBLY_DIR = "assemblies"
DERIVED_DIR = "derived"
REPLAY_DIR = "replays"
TMP_DIR = "tmp"

ALL_DIRS = (RAW_DIR, RECEIPT_DIR, INCOMPLETE_DIR, ASSEMBLY_DIR, DERIVED_DIR,
            REPLAY_DIR, TMP_DIR)

#: Ids are used as filenames, so they are restricted to what cannot escape one.
_ID_SHAPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SHA256_SHAPE = re.compile(r"[0-9a-f]{64}")


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_json(document: dict) -> bytes:
    """One byte string per document, so a digest over it is reproducible."""
    return json.dumps(document, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def _check_id(value: str, label: str) -> str:
    if not isinstance(value, str) or not _ID_SHAPE.fullmatch(value):
        raise ArchiveError(
            f"{label} {value!r} is not a safe identifier. Ids become "
            "filenames, so they may not contain a path separator, '..', a "
            "leading dot, or anything outside [A-Za-z0-9._-].",
            "CAPTURE_ARCHIVE_UNSAFE_ID",
        )
    return value


def _check_relative(path: str, label: str) -> PurePosixPath:
    """A manifest path must stay inside the archive, spelled plainly."""
    if not isinstance(path, str) or not path:
        raise ArchiveError(f"{label} is empty", "CAPTURE_ARCHIVE_UNSAFE_PATH")
    pure = PurePosixPath(path)
    if pure.is_absolute() or ".." in pure.parts or path.startswith("/"):
        raise ArchiveError(
            f"{label} {path!r} is absolute or escapes the archive.",
            "CAPTURE_ARCHIVE_UNSAFE_PATH",
        )
    # PurePosixPath drops a '.' component, so check the spelling as given:
    # a path that normalizes to something else is not a plain relative path.
    if ("\\" in path or any(part in ("", ".") for part in path.split("/"))
            or any(part in ("", ".") for part in pure.parts)):
        raise ArchiveError(
            f"{label} {path!r} is not a plain relative path.",
            "CAPTURE_ARCHIVE_UNSAFE_PATH",
        )
    return pure


#: Fields that record WHEN something was written rather than WHAT it says.
#: Two writes of the same object differ in these and in nothing else.
VOLATILE_FIELDS = ("created_at_utc", "sealed_at_utc", "recorded_at_utc")


def _is_retry(target: Path, document: dict) -> bool:
    """Is the offered document the stored one, re-offered?

    An operator who runs the same command twice — the same members, the same
    attributed reference, the same claim — is making one statement, not two,
    and the second attempt differs from the first only in its timestamp.
    Refusing it as a rewrite was correct about the bytes and wrong about the
    intent, and it left the operator with a failing exit code and nothing to
    do about it.

    The comparison ignores only the timestamp fields. Any difference in what
    the document *says* is still a rewrite and is still refused.
    """
    try:
        stored = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return ({k: v for k, v in stored.items() if k not in VOLATILE_FIELDS}
            == {k: v for k, v in document.items() if k not in VOLATILE_FIELDS})


class ReceiptLog:
    """The trusted record, kept deliberately outside the archive.

    Append-only JSON Lines. Each line names one sealed object and the digest it
    had when it was sealed. :class:`Archive` writes here last and
    :func:`verify` reads here first, so detection does not depend on anything
    inside the tree being checked.
    """

    def __init__(self, path: os.PathLike | str, archive_root: Optional[Path] = None):
        from dmi_capture.destination import DestinationError, validate_receipt_log

        self.path = Path(str(path)).expanduser().absolute()
        # Every private output is held to a destination check; the ledger had
        # none, so a path under a directory named `public` was accepted and
        # created. The check runs here, in construction, so it covers the
        # first creation and every later append alike — a check done once at
        # setup is skipped by the next process that reopens the log.
        try:
            validate_receipt_log(self.path, archive_root=archive_root)
        except DestinationError as exc:
            raise ArchiveError(str(exc), exc.diagnostic) from exc

    def append(self, kind: str, identifier: str, digest: str, **extra) -> dict:
        entry = {
            "recorded_at_utc": utcnow(),
            "kind": kind,
            "id": identifier,
            "sha256": digest,
            **extra,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return entry

    def entries(self) -> list:
        if not self.path.exists():
            return []
        out = []
        # Read as bytes and decode here, so a damaged byte is an IntegrityError
        # naming the log rather than a UnicodeDecodeError escaping from under
        # whichever consumer happened to touch the file first. The sixth
        # review appended a single 0xFF and got exit 1 with a traceback out of
        # verify and replay, where due had refused cleanly.
        try:
            text = self.path.read_bytes().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise IntegrityError(
                f"{self.path}: byte {exc.start} is not valid UTF-8 "
                f"({exc.reason}). A trusted record that cannot be decoded "
                "cannot be read, and decoding it with replacements would "
                "invent characters nobody wrote.",
                "CAPTURE_LOG_CORRUPT",
            ) from exc
        for number, line in enumerate(text.splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            try:
                record = strict_loads(line)
            except DuplicateKey as exc:
                # Decoding would have kept the last of the two and handed a
                # consumer a record it could not tell was ambiguous. One
                # repeated "id" was enough for verify, due and replay to
                # credit the archive on the surviving value.
                raise IntegrityError(
                    f"{self.path}: line {number} gives {exc.key!r} twice. "
                    "Two values were recorded for one field of a trusted "
                    "record and only one can be meant; choosing either would "
                    "be the silent repair this log exists to prevent.",
                    "CAPTURE_LOG_CORRUPT",
                ) from None
            except ValueError as exc:
                raise IntegrityError(
                    f"{self.path}: line {number} is not valid JSON ({exc}). A "
                    "damaged trusted record is not a reason to trust the "
                    "archive instead.",
                    "CAPTURE_LOG_CORRUPT",
                ) from exc
            if not isinstance(record, dict):
                # Valid JSON is not yet a record. A bare `null` parsed
                # cleanly and travelled as far as `.get()`, where every
                # consumer died with an AttributeError instead of refusing.
                # Shape is checked here, once, so verify, due, assemble,
                # supersession and replay all refuse the same way.
                raise IntegrityError(
                    f"{self.path}: line {number} is a JSON "
                    f"{type(record).__name__}, not a record. A line that is "
                    "not an object cannot say what it vouches for, and "
                    "guessing what it meant would be the silent repair this "
                    "log exists to prevent.",
                    "CAPTURE_LOG_CORRUPT",
                )
            out.append(record)
        return out

    def digest_for(self, kind: str, identifier: str) -> Optional[str]:
        for entry in reversed(self.entries()):
            if entry.get("kind") == kind and entry.get("id") == identifier:
                return entry.get("sha256")
        return None


class Archive:
    """One private archive root."""

    def __init__(self, root: os.PathLike | str, *, create: bool = False,
                 repo_root: Optional[Path] = None, simulated: bool = False):
        self.root = validate_destination(root, create=create, repo_root=repo_root)
        #: Whether this archive is a demonstration. Recorded in the marker, so
        #: the label survives being copied somewhere else: the third
        #: independent review restored the exercise's archive into a fresh
        #: directory and `due` credited the operational calendar from it,
        #: because every receipt said live_api -- the exercise drives the live
        #: code path with its transport replaced, which is the right way to
        #: test that path and the wrong thing to be indistinguishable from.
        self.simulated = bool(simulated)
        marker = self.root / MARKER_NAME
        if marker.exists():
            try:
                document = json.loads(marker.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise ArchiveError(
                    f"{marker} is not valid JSON ({exc}); this directory is "
                    "not a usable capture archive.",
                    "CAPTURE_ARCHIVE_MARKER_INVALID",
                ) from exc
            if document.get("schema_version") != ARCHIVE_SCHEMA:
                raise ArchiveError(
                    f"{marker} declares schema_version "
                    f"{document.get('schema_version')!r}; this code implements "
                    f"{ARCHIVE_SCHEMA!r}.",
                    "CAPTURE_ARCHIVE_UNSUPPORTED",
                )
            # The archive's own label wins: an archive created as a
            # simulation stays one however it is opened later.
            if document.get("simulated"):
                self.simulated = True
            elif simulated:
                raise ArchiveError(
                    f"{self.root} was not created as a simulation, so its "
                    "captures cannot be relabelled as one now. Create a "
                    "separate archive with --simulated.",
                    "CAPTURE_ARCHIVE_NOT_A_SIMULATION",
                )
        elif create:
            self._write_marker(marker)
        else:
            if any(self.root.iterdir()):
                raise ArchiveError(
                    f"{self.root} has contents but no {MARKER_NAME}. Refusing "
                    "to treat an unrelated directory as a capture archive.",
                    "CAPTURE_ARCHIVE_NOT_AN_ARCHIVE",
                )
            self._write_marker(marker)
        for name in ALL_DIRS:
            directory = self.root / name
            directory.mkdir(mode=DIR_MODE, exist_ok=True)
            restrict(directory, DIR_MODE)
        restrict(self.root, DIR_MODE)

    # -- paths -----------------------------------------------------------
    def _write_marker(self, marker: Path) -> None:
        document = {
            "schema_version": ARCHIVE_SCHEMA,
            "created_at_utc": utcnow(),
            "purpose": "Private DMI source-data capture. Not for the "
                       "repository, a deployment tree or any published path.",
            "simulated": self.simulated,
        }
        if self.simulated:
            document["simulation_note"] = (
                "This archive is a DEMONSTRATION. Its captures exercise the "
                "operational code path with the transport replaced; the bytes "
                "are synthetic fixtures. Nothing in it satisfies the real "
                "capture calendar, and nothing derived from it is eligible "
                "for publication.")
        marker.write_text(json.dumps(document, indent=2) + "\n",
                          encoding="utf-8")
        restrict(marker, SEALED_FILE_MODE)

    def raw_relpath(self, digest: str) -> PurePosixPath:
        if not _SHA256_SHAPE.fullmatch(digest):
            raise ArchiveError(f"{digest!r} is not a sha256 hex digest",
                               "CAPTURE_ARCHIVE_UNSAFE_ID")
        return PurePosixPath(RAW_DIR) / digest[:2] / f"{digest}.bin"

    def receipt_relpath(self, receipt_id: str) -> PurePosixPath:
        """Where a COMPLETE receipt lives. An attempt lives elsewhere."""
        _check_id(receipt_id, "receipt id")
        return PurePosixPath(RECEIPT_DIR) / f"{receipt_id}.json"

    def assembly_relpath(self, assembly_id: str) -> PurePosixPath:
        _check_id(assembly_id, "assembly id")
        return PurePosixPath(ASSEMBLY_DIR) / f"{assembly_id}.json"

    def path_for(self, relative: str | PurePosixPath) -> Path:
        pure = _check_relative(str(relative), "archive path")
        return self.root / Path(*pure.parts)

    # -- create-only primitives ------------------------------------------
    def _create_exclusive(self, target: Path, payload: bytes,
                          expected_digest: str) -> bool:
        """Create ``target`` with ``payload``. Returns False if it existed.

        The sequence is: stage on the same filesystem, fsync, close, re-hash
        the CLOSED file, then link. Hashing the buffer we just wrote would
        prove only that memory matched itself.
        """
        target.parent.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
        if target.exists():
            found = sha256_file(target)
            if found != expected_digest:
                raise IntegrityError(
                    f"{target} already exists with sha256 {found}, not "
                    f"{expected_digest}. The archive never overwrites, so this "
                    "is reported rather than repaired.",
                    "CAPTURE_ARCHIVE_WOULD_OVERWRITE",
                )
            return False

        staging = self.root / TMP_DIR
        staging.mkdir(mode=DIR_MODE, exist_ok=True)
        handle, name = tempfile.mkstemp(dir=staging, suffix=".part")
        temporary = Path(name)
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            written = sha256_file(temporary)
            if written != expected_digest:
                raise IntegrityError(
                    f"the staged file hashes to {written}, not "
                    f"{expected_digest}; nothing was linked into the archive.",
                    "CAPTURE_ARCHIVE_STAGING_MISMATCH",
                )
            restrict(temporary, SEALED_FILE_MODE)
            try:
                os.link(temporary, target)
            except FileExistsError:
                # Another writer won the race. Theirs is already verified
                # against the same digest by the branch above, or will be.
                found = sha256_file(target)
                if found != expected_digest:
                    raise IntegrityError(
                        f"{target} was created concurrently with sha256 "
                        f"{found}, not {expected_digest}.",
                        "CAPTURE_ARCHIVE_WOULD_OVERWRITE",
                    ) from None
                return False
            except OSError:
                # Cross-device or a filesystem without hard links: fall back
                # to an exclusive create, which is still never an overwrite.
                descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                                     SEALED_FILE_MODE)
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
            restrict(target, SEALED_FILE_MODE)
            return True
        finally:
            if temporary.exists():
                os.remove(temporary)

    def put_raw(self, payload: bytes) -> dict:
        """Store original bytes. Identical bytes reuse the existing object."""
        digest = sha256_bytes(payload)
        relative = self.raw_relpath(digest)
        target = self.path_for(relative)
        created = self._create_exclusive(target, payload, digest)
        return {
            "sha256": digest,
            "byte_count": len(payload),
            "relative_path": str(relative),
            "created": created,
            "reused_existing_bytes": not created,
            "permissions": describe_permissions(target),
        }

    def _put_document(self, directory: str, identifier: str, document: dict,
                      log: Optional[ReceiptLog], kind: str) -> dict:
        _check_id(identifier, f"{kind} id")
        payload = canonical_json(document) + b"\n"
        digest = sha256_bytes(payload)
        relative = PurePosixPath(directory) / f"{identifier}.json"
        target = self.path_for(relative)
        if target.exists():
            found = sha256_file(target)
            if found != digest and not _is_retry(target, document):
                raise ArchiveError(
                    f"{kind} {identifier!r} already exists with different "
                    f"content (stored sha256 {found}, offered {digest}). A "
                    "sealed object is never reopened to add or change a "
                    "field; write a new one with a new id.",
                    "CAPTURE_ARCHIVE_WOULD_REWRITE_SEALED",
                )
            if found != digest:
                # A retry: the same object, offered again, differing only in
                # when it was offered. The stored one stands — it is the
                # first write and the log already names its digest — and the
                # caller is told which it is.
                return {"id": identifier, "sha256": found,
                        "relative_path": str(relative), "created": False,
                        "retry_of_identical_content": True, "log_entry": None}
        created = self._create_exclusive(target, payload, digest)
        entry = None
        if log is not None:
            entry = log.append(kind, identifier, digest,
                               relative_path=str(relative))
        return {
            "id": identifier,
            "kind": kind,
            "sha256": digest,
            "byte_count": len(payload),
            "relative_path": str(relative),
            "created": created,
            "log_entry": entry,
            "permissions": describe_permissions(target),
        }

    def put_receipt(self, receipt: dict, log: Optional[ReceiptLog] = None) -> dict:
        """Seal one acquisition receipt. This is the commit marker."""
        if receipt.get("schema_version") != RECEIPT_SCHEMA:
            raise ArchiveError(
                f"receipt declares schema_version "
                f"{receipt.get('schema_version')!r}, not {RECEIPT_SCHEMA!r}",
                "CAPTURE_ARCHIVE_UNSUPPORTED",
            )
        complete = receipt.get("outcome") == "complete"
        directory = RECEIPT_DIR if complete else INCOMPLETE_DIR
        return self._put_document(directory, receipt["receipt_id"], receipt,
                                  log, "receipt" if complete else "attempt")

    def put_assembly(self, assembly: dict, log: Optional[ReceiptLog] = None) -> dict:
        if assembly.get("schema_version") != ASSEMBLY_SCHEMA:
            raise ArchiveError(
                f"assembly declares schema_version "
                f"{assembly.get('schema_version')!r}, not {ASSEMBLY_SCHEMA!r}",
                "CAPTURE_ARCHIVE_UNSUPPORTED",
            )
        return self._put_document(ASSEMBLY_DIR, assembly["assembly_id"],
                                  assembly, log, "assembly")

    # -- reads -------------------------------------------------------------
    def read_json(self, relative: str | PurePosixPath) -> dict:
        target = self.path_for(relative)
        if not target.exists():
            raise IntegrityError(f"{relative} is missing from the archive",
                                 "CAPTURE_ARCHIVE_OBJECT_MISSING")
        try:
            return json.loads(target.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise IntegrityError(f"{relative} is not valid JSON: {exc}",
                                 "CAPTURE_ARCHIVE_OBJECT_CORRUPT") from exc

    def read_raw(self, relative: str | PurePosixPath) -> bytes:
        target = self.path_for(relative)
        if not target.exists():
            raise IntegrityError(f"{relative} is missing from the archive",
                                 "CAPTURE_ARCHIVE_OBJECT_MISSING")
        return target.read_bytes()

    def receipts(self) -> list:
        directory = self.root / RECEIPT_DIR
        return sorted(p.name[:-5] for p in directory.glob("*.json"))

    def assemblies(self) -> list:
        directory = self.root / ASSEMBLY_DIR
        return sorted(p.name[:-5] for p in directory.glob("*.json"))

    def receipt(self, receipt_id: str) -> dict:
        _check_id(receipt_id, "receipt id")
        return self.read_json(PurePosixPath(RECEIPT_DIR) / f"{receipt_id}.json")

    def assembly(self, assembly_id: str) -> dict:
        _check_id(assembly_id, "assembly id")
        return self.read_json(PurePosixPath(ASSEMBLY_DIR) / f"{assembly_id}.json")

    def relative_paths(self) -> list:
        """Every file in the archive, as archive-relative POSIX paths."""
        out = []
        for path in sorted(self.root.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(self.root).as_posix()
            if relative.startswith(f"{TMP_DIR}/"):
                continue
            out.append(relative)
        return out


# ---------------------------------------------------------------------------
# Verification against the trusted record
# ---------------------------------------------------------------------------

def verify(archive: Archive, log: ReceiptLog,
           *, expect: Optional[Iterable[str]] = None) -> dict:
    """Check every sealed object against the log, and report what is wrong.

    The log is read first and treated as the truth. That is the whole point: a
    payload and the manifest beside it can be rewritten together, and only an
    independently held digest notices.
    """
    problems = []
    checked = {"receipts": 0, "attempts": 0, "assemblies": 0, "raw": 0,
               "external_records": 0}
    entries = log.entries()
    if not entries:
        problems.append("the receipt log is empty; there is nothing trusted to "
                        "verify the archive against")

    # One validated index, the same one every other decision consults. It
    # reports a log that disagrees with itself whichever line came first,
    # which is what the path-keyed map below could not do.
    from dmi_capture.select import (canonical_identity, ledger_index,
                                    ledger_record_shape_fault)
    index, contradictions = ledger_index(log, archive)
    problems.extend(contradictions)

    # The sweep below reads the raw lines, because it has to notice a line the
    # index deliberately dropped. It must not then USE a dropped line: a
    # list-valued relative_path reached `trusted.get(relative)` and raised
    # `TypeError: unhashable type: 'list'` out of verify and replay, where due
    # had refused cleanly. The fault is already reported through
    # contradictions, so the record is skipped here rather than reported
    # twice.
    entries = [entry for number, entry in enumerate(entries, start=1)
               if ledger_record_shape_fault(entry, line=number) is None]

    seen_raw = set()
    #: relative path -> digest, as the trusted log records it. This is what
    #: makes the sweep below two-directional: an object in the archive with no
    #: line here is an orphan, whatever it claims about itself.
    trusted: dict = {}
    for entry in entries:
        kind = entry.get("kind")
        identifier = entry.get("id")
        expected = entry.get("sha256")
        relative = entry.get("relative_path")
        if kind == "raw" and not relative and expected:
            relative = str(archive.raw_relpath(expected))
        if relative and expected:
            previous = trusted.get(relative)
            if previous is not None and previous != expected:
                # Two trusted lines for one path that disagree. Whichever is
                # right, the log no longer says one thing about that object,
                # so it cannot settle anything about it.
                problems.append(
                    f"the trusted log records {relative} with two different "
                    f"digests, {previous} and {expected}. A log that "
                    "contradicts itself cannot verify the object it describes.")
            trusted[relative] = expected
        if kind in EXTERNAL_KINDS:
            # A replay report is deliberately NOT in the archive: it describes
            # the archive, so sealing it inside would make it self-certifying.
            # Its digest is still recorded here, which is the point — but it is
            # not an archive object and must not be looked for as one.
            checked["external_records"] += 1
            continue
        if kind == "raw":
            relative = relative or str(archive.raw_relpath(expected))
        if not relative:
            problems.append(f"{kind} {identifier!r}: the log records no path")
            continue
        target = archive.root / Path(*PurePosixPath(relative).parts)
        if not target.exists():
            problems.append(
                f"{kind} {identifier!r} is in the trusted log but missing from "
                f"the archive ({relative})")
            continue
        found = sha256_file(target)
        if found != expected:
            problems.append(
                f"{kind} {identifier!r} at {relative} hashes to {found}, but "
                f"the trusted log records {expected}. The stored object has "
                "been changed or substituted.")
            continue
        if kind == "raw":
            # A duplicate line is normal: an identical retry reuses the stored
            # bytes and records the reuse. Count the object, not the lines.
            if relative not in seen_raw:
                checked["raw"] += 1
            seen_raw.add(relative)
        elif kind == "assembly":
            checked["assemblies"] += 1
        elif kind == "attempt":
            checked["attempts"] += 1
        else:
            checked["receipts"] += 1

    # Every raw object a sealed receipt names must itself be intact AND
    # recorded in the trusted log.
    #
    # It used to be checked "whether or not the log happens to carry a line
    # for it", and that phrase was the defect. The third independent review
    # removed one raw object's ledger line and `verify` exited 0, because the
    # object was treated as accounted for by the receipt that named it —
    # while `replay` refused the same archive with
    # CAPTURE_REPLAY_NOT_IN_TRUSTED_LOG. A receipt lives inside the archive;
    # it cannot vouch for the archive. Only the independently held ledger
    # records that a write completed, which is the whole reason it is held
    # separately.
    named_by_receipt: dict = {}
    for receipt_id in archive.receipts():
        try:
            receipt = archive.receipt(receipt_id)
        except IntegrityError as exc:
            problems.append(str(exc))
            continue
        relative = receipt.get("raw_relative_path")
        if not relative:
            problems.append(f"receipt {receipt_id!r} names no raw payload")
            continue
        try:
            target = archive.path_for(relative)
        except ArchiveError as exc:
            problems.append(f"receipt {receipt_id!r}: {exc}")
            continue
        if not target.exists():
            problems.append(f"receipt {receipt_id!r} names {relative}, which is "
                            "missing from the archive")
            continue
        found = sha256_file(target)
        if found != receipt.get("sha256"):
            problems.append(
                f"receipt {receipt_id!r} records sha256 {receipt.get('sha256')} "
                f"for {relative}, which hashes to {found}")
        named_by_receipt[relative] = receipt_id
        if relative not in trusted:
            problems.append(
                f"receipt {receipt_id!r} names {relative}, which the trusted "
                "log carries no record of. The receipt is inside the archive "
                "and cannot vouch for it; only the independently held ledger "
                "records that the write completed. `replay` refuses this "
                "archive, and so must verification.")
        if relative not in seen_raw:
            seen_raw.add(relative)
            checked["raw"] += 1

    # Every sealed object must be accounted for by the trusted log — not only
    # raw payloads. An assembly written and then not recorded, because the
    # process died between the two, is selectable and looks sound: its own
    # digest matches its own bytes. Only the independent log knows it was
    # never committed. Checking raw/ alone let that case verify clean.
    accountable_dirs = (RAW_DIR, RECEIPT_DIR, INCOMPLETE_DIR, ASSEMBLY_DIR,
                        DERIVED_DIR)
    for relative in archive.relative_paths():
        top = relative.split("/", 1)[0]
        if top not in accountable_dirs:
            continue
        if relative not in trusted:
            problems.append(
                f"{relative} is in the archive but the trusted log carries no "
                "record of it. An object that was written and never committed "
                "to the log cannot be used: only the independent record "
                "establishes that the write completed.")
            continue
        # The path and the digest agreeing is not enough. A record vouches for
        # THIS object only if it names this object: the right kind, and the id
        # the object's own location and content oblige it to carry. The fourth
        # independent review changed a receipt's id in the ledger, relabelled
        # a receipt as an attempt, and corrupted a raw id, each on its own,
        # leaving path and digest untouched -- and verify exited 0 all three
        # times while replay went on to return both specifications.
        identity = canonical_identity(archive, relative,
                                      digest=trusted.get(relative))
        if identity is None:
            continue
        kind, identifier = identity
        record = index.get(identity)
        if record is None:
            held = sorted(i for (k, i) in index if k == kind)
            problems.append(
                f"{relative} holds {kind} {identifier!r}, and the trusted log "
                f"has no record of that {kind}. A log line that names a "
                "different object, or records this one as another kind, does "
                "not vouch for it however well its path and digest match. "
                f"The log records these {kind} ids: {held[:6]}")
            continue
        if record.get("relative_path") != relative:
            problems.append(
                f"the trusted log records {kind} {identifier!r} at "
                f"{record.get('relative_path')!r}, but it is at {relative!r}")

    for wanted in expect or ():
        if wanted not in archive.receipts() and wanted not in archive.assemblies():
            problems.append(f"{wanted!r} was expected but is not sealed in the "
                            "archive")

    return {
        "ok": not problems,
        "checked": checked,
        "problems": problems,
        "archive_root": str(archive.root),
        "receipt_log": str(log.path),
        "verified_at_utc": utcnow(),
    }


def _outside(path: Path, root: Path) -> bool:
    """Whether ``path`` resolves to somewhere outside ``root``."""
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
    except ValueError:
        return True
    return False


def storage_assessment(archive: Archive, log: ReceiptLog) -> dict:
    """State honestly what this archive's immutability rests on."""
    return {
        "local_create_only": "demonstrated",
        "local_tamper_detection": "demonstrated",
        # Two facts, kept apart. Where the log sits is observable from here.
        # Whether anyone but this account can overwrite it is not: sibling
        # directories under one owner, with one set of credentials, are not
        # independent custody however far apart their paths are.
        "receipt_log_outside_archive": (
            "observed" if _outside(log.path, archive.root) else "no"),
        "independent_receipt_custody": "unverified",
        "independent_receipt_custody_basis": (
            "Path separation is observed, not custody. This process can write "
            "both locations with the same credentials, so nothing here "
            "establishes that a routine writer is unable to replace or delete "
            "the log. That needs an isolated backend where write access is "
            "held separately, with replacement and deletion shown to be "
            "refused and a restoration exercised."),
        "production_write_once_retention": "unverified",
        "what_remains": [
            "An isolated receipt-log backend whose write access is held "
            "separately from the account that captures, with routine-writer "
            "replacement and deletion shown to be refused and one restoration "
            "exercised. Until then independent custody is unverified.",
            "An owner-controlled private backend with independently enforced "
            "write-once retention (object lock, immutable snapshots, or an "
            "append-only service), which this code cannot configure.",
            "Access restricted separately from the account that writes.",
            "A backup whose retention and recovery are somebody else's "
            "responsibility, exercised at least once.",
        ],
        "not_proof_of_immutability": [
            "File permissions: the owner can always change them back.",
            "Git: history is rewritable and the archive is not in it.",
            "A digest stored beside its payload.",
        ],
    }
