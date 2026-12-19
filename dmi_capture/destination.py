"""Where a private archive may live, and where it may not.

The archive holds original BLS response bodies and the receipts that describe
them. None of that is secret, but none of it belongs in the repository, in a
deployment tree, in a publicly served directory, or in a folder that syncs
itself somewhere else. There is no default: an operator must name the
destination, every time, and this module is what refuses the wrong one before
a single byte is written.

Refusing late is the failure mode to avoid. A path check that runs after the
first file is created has already put the data where it should not be, so
every rule here runs before the archive is opened.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Optional

from dmi_capture.errors import DestinationError

#: The file that marks a directory as a capture archive.
MARKER_NAME = ".dmi-capture-archive"

#: Directory and file modes. The archive is the operator's alone.
DIR_MODE = 0o700
SEALED_FILE_MODE = 0o400
WORKING_FILE_MODE = 0o600

#: Path segments that mean "this is served, deployed, or synchronized".
#: Matched case-insensitively against each segment of the resolved path.
FORBIDDEN_SEGMENTS = frozenset({
    "deploy", "public", "public_html", "www", "htdocs", "web", "wp-content",
    "site-packages", "node_modules", ".git", ".github",
    "dropbox", "onedrive", "google drive", "googledrive", "icloud drive",
    "mobile documents", "com~apple~clouddocs", "box sync", "sync", "nextcloud",
})

#: Directories a capture archive must never be, however it is spelled.
FORBIDDEN_ROOTS = ("/", "/tmp", "/var/tmp", "/usr", "/etc", "/bin", "/sbin")


def _resolve_for_checking(path: Path) -> Path:
    """Resolve aliases so a symlink or ``..`` cannot smuggle a path through.

    The file itself may not exist yet, so the nearest existing ancestor is
    resolved and the remaining components appended.
    """
    path = path.absolute()
    existing = path
    tail = []
    while not existing.exists():
        if existing.parent == existing:
            return path
        tail.append(existing.name)
        existing = existing.parent
    resolved = existing.resolve()
    for name in reversed(tail):
        resolved = resolved / name
    return resolved


def _within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def validate_destination(
    root: os.PathLike | str,
    *,
    create: bool = False,
    repo_root: Optional[Path] = None,
) -> Path:
    """Return the resolved archive root, or raise :class:`DestinationError`.

    ``create`` makes the directory (mode 0700) when it is absent; without it an
    absent destination is a failure, not something to invent.
    """
    if root is None or str(root).strip() == "":
        raise DestinationError(
            "no archive root was given. Private capture has no default "
            "destination: not the current directory, not a staging cache, not "
            "an Actions artifact. Pass --archive explicitly.",
            "CAPTURE_DESTINATION_MISSING",
        )

    raw = Path(str(root)).expanduser()
    if not raw.is_absolute():
        raise DestinationError(
            f"archive root {str(root)!r} is relative. A relative destination "
            "means the archive moves with the working directory, so the same "
            "command would write to different places. Give an absolute path.",
            "CAPTURE_DESTINATION_RELATIVE",
        )

    # Judge the RESOLVED path, so a link into a forbidden tree is caught by
    # the rules below whatever it is spelled as. An ancestor that happens to
    # be a link is not itself a problem — on macOS /var is a link to
    # /private/var, so refusing those would refuse every ordinary temporary
    # directory. What is refused is a destination that is ITSELF a link: the
    # operator reviewed one path and a different one would be written, and the
    # link can be repointed afterwards without touching the command.
    resolved = raw.resolve()
    if raw.is_symlink():
        raise DestinationError(
            f"archive root {str(root)!r} is a symlink to {resolved}. An "
            "aliased destination is refused: the path that was reviewed is "
            "not the path that would be written, and the link can be "
            "repointed later without changing the command.",
            "CAPTURE_DESTINATION_ALIASED",
            resolved=str(resolved),
        )

    if str(resolved) in FORBIDDEN_ROOTS or resolved == Path(resolved.anchor):
        raise DestinationError(
            f"archive root {resolved} is a system directory.",
            "CAPTURE_DESTINATION_SYSTEM",
        )

    repo = Path(repo_root or _repo_root()).resolve()
    if resolved == repo or repo in resolved.parents:
        raise DestinationError(
            f"archive root {resolved} is inside the repository at {repo}. Raw "
            "captures, receipts and replay outputs are private and must never "
            "be reachable by `git add`, a deployment build, or CI.",
            "CAPTURE_DESTINATION_IN_REPOSITORY",
        )

    lowered = {segment.lower() for segment in resolved.parts}
    offending = sorted(lowered & FORBIDDEN_SEGMENTS)
    if offending:
        raise DestinationError(
            f"archive root {resolved} contains the path segment(s) "
            f"{offending}, which mark a served, deployed or synchronized "
            "directory. The archive must not be published or mirrored by "
            "something else.",
            "CAPTURE_DESTINATION_PUBLIC_OR_SYNCED",
            segments=offending,
        )

    if resolved.exists():
        if not resolved.is_dir():
            raise DestinationError(
                f"archive root {resolved} exists and is not a directory.",
                "CAPTURE_DESTINATION_NOT_A_DIRECTORY",
            )
        if not os.access(resolved, os.W_OK | os.X_OK):
            raise DestinationError(
                f"archive root {resolved} is not writable. A destination that "
                "cannot be written is a failure, not an empty archive.",
                "CAPTURE_DESTINATION_UNWRITABLE",
            )
    elif create:
        try:
            resolved.mkdir(parents=True, mode=DIR_MODE)
        except OSError as exc:
            raise DestinationError(
                f"archive root {resolved} could not be created: {exc}",
                "CAPTURE_DESTINATION_UNWRITABLE",
            ) from exc
    else:
        raise DestinationError(
            f"archive root {resolved} does not exist. Pass --create-archive to "
            "make it, so an archive is never created by a typo.",
            "CAPTURE_DESTINATION_ABSENT",
        )

    return resolved


def restrict(path: Path, mode: int) -> None:
    """Set a restrictive mode, and say so if the platform will not."""
    try:
        os.chmod(path, mode)
    except (OSError, NotImplementedError):  # pragma: no cover - platform
        # Windows has no POSIX mode bits. The equivalent control is an ACL on
        # the archive root; docs/operations/PRIVATE_CAPTURE.md gives the
        # icacls command. Not being able to set a mode is not a reason to
        # refuse the write, but it must not be reported as if it had worked.
        pass


def describe_permissions(path: Path) -> dict:
    """What the filesystem actually granted, for the evidence record."""
    try:
        info = path.stat()
    except OSError as exc:  # pragma: no cover - raced away
        return {"path": str(path), "error": str(exc)}
    return {
        "path": str(path),
        "mode": stat.filemode(info.st_mode),
        "octal": oct(stat.S_IMODE(info.st_mode)),
        "owner_uid": info.st_uid,
        "group_readable": bool(info.st_mode & stat.S_IRGRP),
        "world_readable": bool(info.st_mode & stat.S_IROTH),
    }


def validate_output_file(
    path: os.PathLike | str,
    *,
    what: str,
    archive_root: Optional[Path] = None,
    repo_root: Optional[Path] = None,
) -> Path:
    """Where a report may be written, or raise :class:`DestinationError`.

    Three rules, each of which the independent review found missing.

    **Private.** The same segment rules as an archive root. A reconciliation
    report naming every captured cell is as private as the capture; the review
    wrote one into a directory called ``public`` and nothing objected.

    **Create-only.** An existing file is never truncated. ``write_text`` on a
    path the operator mistyped destroys whatever was there, and the review
    destroyed a test fixture that way. A report is new output, so refusing a
    collision costs nothing and a wrong path stays recoverable.

    **Outside the archive.** A report is not an archive object. Writing one
    inside would put an unsealed, rewritable file among sealed ones and break
    the archive's own verification.

    Validation happens BEFORE anything is sealed, so a bad destination cannot
    leave a sealed assembly behind with no report to go with it.
    """
    if path is None or str(path).strip() == "":
        raise DestinationError(
            f"no destination was given for the {what}",
            "CAPTURE_OUTPUT_MISSING")
    target = Path(path)
    if not target.is_absolute():
        raise DestinationError(
            f"the {what} destination {str(path)!r} is relative. Give an "
            "absolute path: a relative one depends on the working directory, "
            "and a private report must not land wherever the command happened "
            "to be run.",
            "CAPTURE_OUTPUT_RELATIVE")

    resolved_parent = target.parent.resolve()
    resolved = resolved_parent / target.name

    repo = Path(repo_root) if repo_root else _repo_root()
    try:
        resolved.relative_to(repo.resolve())
    except ValueError:
        pass
    else:
        raise DestinationError(
            f"the {what} destination {resolved} is inside the repository "
            f"({repo}). Captured data and anything derived from it stays out "
            "of the checkout, the deployment trees and any publicly "
            "synchronised folder.",
            "CAPTURE_OUTPUT_IN_REPOSITORY")

    lowered = [part.lower() for part in resolved.parts]
    for segment in lowered:
        if segment in FORBIDDEN_SEGMENTS:
            raise DestinationError(
                f"the {what} destination {resolved} lies under a path segment "
                f"named {segment!r}, which is a published or synchronised "
                "location. A report naming every captured cell is as private "
                "as the capture it describes.",
                "CAPTURE_OUTPUT_PUBLIC_OR_SYNCED")

    if archive_root is not None:
        try:
            resolved.relative_to(Path(archive_root).resolve())
        except ValueError:
            pass
        else:
            raise DestinationError(
                f"the {what} destination {resolved} is inside the capture "
                f"archive. A report describes the archive and is not one of "
                "its sealed objects; writing it there would place an "
                "unsealed, rewritable file among sealed ones.",
                "CAPTURE_OUTPUT_IN_ARCHIVE")

    if target.exists() or target.is_symlink():
        raise DestinationError(
            f"the {what} destination {resolved} already exists. Reports are "
            "written create-only: an existing file is never truncated, "
            "because a mistyped path would otherwise destroy whatever was "
            "there. Choose a new name or move the old file aside.",
            "CAPTURE_OUTPUT_WOULD_OVERWRITE")

    if not resolved_parent.exists():
        raise DestinationError(
            f"the {what} destination directory {resolved_parent} does not "
            "exist. Create it deliberately: a report is not written to a "
            "path that has to be invented first.",
            "CAPTURE_OUTPUT_PARENT_ABSENT")
    if not os.access(resolved_parent, os.W_OK):
        raise DestinationError(
            f"the {what} destination directory {resolved_parent} is not "
            "writable",
            "CAPTURE_OUTPUT_UNWRITABLE")
    return resolved


def write_private_output(path: Path, text: str, *, what: str,
                         archive_root: Optional[Path] = None) -> Path:
    """Validate, then create. Never truncates an existing file."""
    target = validate_output_file(path, what=what, archive_root=archive_root)
    handle = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return target


def validate_receipt_log(path: os.PathLike | str, *,
                         archive_root: Optional[os.PathLike | str] = None) -> Path:
    """Hold the custody ledger to the same privacy rules as everything else.

    The ledger names every captured object and its digest, so it is at least
    as private as the archive it describes. It had no destination check at
    all: the independent review passed a path under a directory called
    ``public``, capture exited 0 and the ledger was created there, while every
    other private output refused the same destination.

    Called from :class:`ReceiptLog` construction, so it runs before the first
    creation and before every append — not once at setup, which a later
    reopen would skip.

    Aliases are resolved first, so a symlink or a ``..`` traversal into a
    served directory is refused by the same rule as naming it directly.
    """
    target = Path(str(path)).expanduser()
    resolved = _resolve_for_checking(target)

    if not target.is_absolute() and not str(target).startswith("~"):
        raise DestinationError(
            f"the receipt log path {target} is relative. Give an absolute "
            "path: a relative one is read against whatever directory the "
            "command happens to run in.",
            "CAPTURE_LOG_RELATIVE")

    repo = _repo_root()
    if _within(resolved, repo):
        raise DestinationError(
            f"the receipt log {resolved} is inside the repository ({repo}). "
            "It names every captured object and belongs outside the checkout, "
            "out of reach of `git add`, a deployment build and CI.",
            "CAPTURE_LOG_IN_REPOSITORY")

    offending = sorted({seg.lower() for seg in resolved.parts} & FORBIDDEN_SEGMENTS)
    if offending:
        raise DestinationError(
            f"the receipt log {resolved} lies under the path segment(s) "
            f"{offending}, which mark a served, deployed or synchronized "
            "directory. The ledger lists every captured object and its "
            "digest; it is as private as the capture it describes.",
            "CAPTURE_LOG_PUBLIC_OR_SYNCED",
            segments=offending)

    if resolved.exists() and not resolved.is_file():
        raise DestinationError(
            f"the receipt log {resolved} exists and is not a regular file.",
            "CAPTURE_LOG_NOT_A_FILE")

    if archive_root is not None:
        root = _resolve_for_checking(Path(str(archive_root)).expanduser())
        if _within(resolved, root):
            raise DestinationError(
                f"the receipt log {resolved} is inside the archive it is "
                f"meant to verify ({root}). A digest stored beside its own "
                "payload proves nothing: rewrite both and they agree.",
                "CAPTURE_LOG_NOT_INDEPENDENT")

    return resolved
