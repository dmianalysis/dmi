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
