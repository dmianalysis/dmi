"""Failures of private capture, each with a diagnostic a test can assert on.

Prose changes; diagnostics should not. Every refusal below names one, so a
negative test can require the *reason* rather than merely a non-zero exit, and
an operator reading a log can tell a bad destination from a bad payload.
"""

from __future__ import annotations


class CaptureError(RuntimeError):
    """Base class. Carries a stable diagnostic code and a human reason."""

    diagnostic = "CAPTURE_ERROR"

    def __init__(self, reason: str, diagnostic: str | None = None, *,
                 detail: dict | None = None, **extra):
        super().__init__(reason)
        self.reason = reason
        if diagnostic is not None:
            self.diagnostic = diagnostic
        # Both spellings reach the same place: `detail={"problems": [...]}`
        # for a structured payload, and `missing=[...]` for one field. Without
        # this, `detail=` would land under self.detail["detail"], which reads
        # like a working field and is not one.
        self.detail = {**(detail or {}), **extra}

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"[{self.diagnostic}] {self.reason}"


class DestinationError(CaptureError):
    """The archive root is not a usable private destination."""

    diagnostic = "CAPTURE_DESTINATION_REFUSED"


class AcquisitionError(CaptureError):
    """The source could not be read, or what came back cannot be archived."""

    diagnostic = "CAPTURE_ACQUISITION_FAILED"


class CredentialLeakError(AcquisitionError):
    """The response echoed a credential. The payload is NOT archived."""

    diagnostic = "CAPTURE_CREDENTIAL_IN_RESPONSE"


class ArchiveError(CaptureError):
    """The archive refused a write, or cannot be read back."""

    diagnostic = "CAPTURE_ARCHIVE_REFUSED"


class IntegrityError(CaptureError):
    """Stored bytes do not match the evidence recorded for them."""

    diagnostic = "CAPTURE_INTEGRITY_FAILED"


class SelectionError(CaptureError):
    """The captured observations cannot support the requested period."""

    diagnostic = "CAPTURE_SELECTION_REFUSED"


class ReplayError(CaptureError):
    """The replay cannot run, or its inputs are not the verified ones."""

    diagnostic = "CAPTURE_REPLAY_REFUSED"
