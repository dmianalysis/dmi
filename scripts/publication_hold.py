#!/usr/bin/env python3
"""The publication hold: one decision, made in reviewed code, before any
privileged step runs.

Why this module exists
----------------------
Before it, publication authority originated in two places that no reviewed
artifact controlled. ``monthly_dmi.yml`` turned a ``schedule`` event into
``mode=prepare_release, data_source=live`` unconditionally, and
``deploy_production.yml`` turned any ``push`` to ``main`` into
``production=true``. Both are event-derived: nothing in the repository had to
agree, and nothing had to be reviewed, for a release to be prepared or a tree
to be rsynced to the live host.

This module replaces that with a single explicit decision, taken from one
version-controlled policy document, consulted identically at every entry point
before credentials, checkouts or network access.

What it will not do
-------------------
It has no branch that returns publication authority. ``publication_permitted``
is constructed as ``False`` and never reassigned; no action, request kind,
policy field, environment variable, input or flag produces any other value.
That is deliberate: the brief forbids implementing a working unlock path, and
the code under review must not be able to grant itself the authority it exists
to withhold. Lifting the hold requires a separate change to this module, taken
through separate owner authorization and review.

A policy that is absent, unreadable, malformed, ambiguous or of an unsupported
version does not fall back to "permitted" and does not read as a deliberate
hold either. It refuses with its own diagnostic, so a configuration fault can
never be mistaken for a policy decision — in either direction.

Standard library only
---------------------
The gate runs before ``actions/setup-python`` and before any ``pip install``,
so a held job never reaches dependency installation. Nothing here may import a
third-party package.

Usage
-----
    python3 -m scripts.publication_hold decide \
        --action prepare_release --requested-by schedule --period 2026-12

Exit status
    0  a decision was rendered: the action is held, or it is one of the
       offline actions the hold permits. The caller must branch on
       ``decision``/``publication_permitted``, never on the exit status alone.
    2  the request is refused. An explicit request for a held action, or a
       request this module cannot interpret.
    3  the policy is absent, unreadable, malformed, ambiguous or unsupported.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent

#: The single version-controlled hold policy. Workflows read it from the
#: default branch, never from a dispatch-selected checkout.
POLICY_RELATIVE_PATH = Path("policy/publication_hold.json")
POLICY_PATH = REPO_ROOT / POLICY_RELATIVE_PATH

SCHEMA_VERSION = "dmi.publication_hold/1"

#: Actions the hold denies. These are the mechanisms that can place something
#: in front of the public: a release pull request, or an upload to the host.
HELD_ACTIONS = (
    "deploy_dashboard",
    "deploy_production",
    "deploy_wp_plugins",
    "prepare_release",
)

#: Actions the hold permits. Every one of them is offline, writes only to a
#: disposable or explicitly designated private destination, and cannot reach
#: the public surface. ``build_staging`` builds and verifies a deployment tree
#: locally; it never uploads it.
PERMITTED_ACTIONS = (
    "build_staging",
    "capture",
    "monitor",
    "replay",
    "validate",
)

#: How the request arrived. ``schedule`` and ``push`` are automatic: the hold
#: records them and lets the run continue to its safe offline work, so that
#: monitoring has positive evidence a decision was taken. Everything else is
#: somebody explicitly asking, and an explicit request for a held action is
#: refused rather than recorded as a success. The event selects the form of the
#: report; it never selects the authorization.
AUTOMATIC_REQUESTS = ("push", "schedule")
EXPLICIT_REQUESTS = ("call", "dispatch", "operator")
REQUEST_KINDS = tuple(sorted(AUTOMATIC_REQUESTS + EXPLICIT_REQUESTS))

#: Keys the policy may declare. Anything else makes it unsupported: an added
#: `expires_at`, `release_after`, `override` or `enabled` key must stop the
#: run, not be ignored.
POLICY_KEYS = frozenset({
    "schema_version", "state", "declared_by", "declared_at_utc", "reason",
    "scope", "held_actions", "permitted_actions", "lift_requires", "notes",
})
POLICY_REQUIRED_KEYS = frozenset({
    "schema_version", "state", "declared_by", "declared_at_utc", "reason",
    "scope", "held_actions", "permitted_actions", "lift_requires",
})

HELD = "held"
REFUSED = "refused"
PERMITTED = "permitted"
POLICY_ERROR = "policy_error"

EXIT_DECISION = 0
EXIT_REFUSED = 2
EXIT_POLICY_ERROR = 3

#: Stable diagnostic codes. Tests assert on these rather than on prose, and the
#: workflows print them, so a reader of a run log can tell a deliberate hold
#: from a configuration fault without reading English.
HOLD_IN_FORCE = "HOLD_IN_FORCE"
HOLD_REFUSES_EXPLICIT_REQUEST = "HOLD_REFUSES_EXPLICIT_REQUEST"
HOLD_UNKNOWN_ACTION = "HOLD_UNKNOWN_ACTION"
HOLD_UNKNOWN_REQUEST_KIND = "HOLD_UNKNOWN_REQUEST_KIND"
HOLD_ACTION_PERMITTED = "HOLD_ACTION_PERMITTED"
HOLD_POLICY_ABSENT = "HOLD_POLICY_ABSENT"
HOLD_POLICY_UNREADABLE = "HOLD_POLICY_UNREADABLE"
HOLD_POLICY_MALFORMED = "HOLD_POLICY_MALFORMED"
HOLD_POLICY_UNSUPPORTED = "HOLD_POLICY_UNSUPPORTED"
HOLD_POLICY_AMBIGUOUS = "HOLD_POLICY_AMBIGUOUS"
HOLD_SOURCE_NOT_REVIEWED = "HOLD_SOURCE_NOT_REVIEWED"
HOLD_SOURCE_UNVERIFIED = "HOLD_SOURCE_UNVERIFIED"

CONFIGURATION_DIAGNOSTICS = frozenset({
    HOLD_POLICY_ABSENT, HOLD_POLICY_UNREADABLE, HOLD_POLICY_MALFORMED,
    HOLD_POLICY_UNSUPPORTED, HOLD_POLICY_AMBIGUOUS, HOLD_SOURCE_NOT_REVIEWED,
    HOLD_SOURCE_UNVERIFIED,
})

#: The line the held workflows write to their job log and step summary. The
#: release watchdog looks for exactly this and will not accept a decision it
#: cannot tie to this cycle, this run and this attempt.
RECEIPT_PREFIX = "DMI-PUBLICATION-HELD"
#: v2 adds `revision`, the immutable commit the gate ran at. `workflow` ends
#: at a branch ref and `ref` is a branch name, so a v1 receipt says which file
#: on which branch and never which bytes -- the fifth independent review's
#: point exactly. The shape changed, so the version changed with it: one
#: version covering two shapes is the ambiguity this record exists to avoid.
RECEIPT_VERSION = "v2"
RECEIPT_FIELDS = ("period", "action", "requested_by", "run", "attempt",
                  "workflow", "ref", "revision", "policy_digest",
                  "decided_at", "status")
#: What v1 carried. Still parsed, and still refused as evidence by the
#: watchdog, because it genuinely lacks the immutable revision.
RECEIPT_FIELDS_V1 = ("period", "action", "requested_by", "run", "attempt",
                     "workflow", "ref", "policy_digest", "decided_at",
                     "status")
RECEIPT_VERSIONS = {"v1": RECEIPT_FIELDS_V1, "v2": RECEIPT_FIELDS}

_PERIOD_SHAPE = re.compile(r"\d{4}-(0[1-9]|1[0-2])")


#: How ``--period-from`` may name the cycle a request belongs to. The period is
#: recorded in the receipt and never used to decide anything, so resolving it
#: here rather than in shell costs nothing and keeps every gate job down to a
#: single interpreter invocation — which is what lets the gate run on the
#: runner image's own python3, before `actions/setup-python` and before any
#: dependency is installed. A held job must not reach dependency installation,
#: and a gate must still answer when that setup is itself what has broken.
PERIOD_SOURCES = ("previous-month", "latest-release")

LATEST_RELEASE_PATH = Path("data/outputs/latest.json")

#: What a period looks like, and what is recorded when it cannot be resolved.
PERIOD_UNRESOLVED = "unresolved"


def resolve_period(source: str, *, root: Optional[Path] = None) -> str:
    """Name the cycle, or return ``unresolved``. Never raises."""
    if source == "previous-month":
        today = datetime.now(timezone.utc).date()
        previous = today.replace(day=1) - timedelta(days=1)
        return f"{previous.year:04d}-{previous.month:02d}"
    if source == "latest-release":
        path = Path(root or REPO_ROOT) / LATEST_RELEASE_PATH
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            candidate = str(document["releases"][0]["release_id"])
        except Exception:
            return PERIOD_UNRESOLVED
        return candidate if _PERIOD_SHAPE.fullmatch(candidate) else PERIOD_UNRESOLVED
    return PERIOD_UNRESOLVED


class PolicyError(RuntimeError):
    """The policy cannot be used to decide anything."""

    def __init__(self, diagnostic: str, message: str):
        super().__init__(message)
        self.diagnostic = diagnostic
        self.message = message


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


#: The files that decide the hold. Both must match the default branch before a
#: decision is trusted; see :func:`assert_reviewed_source`.
GATE_SOURCE_PATHS = (
    POLICY_RELATIVE_PATH.as_posix(),
    "scripts/publication_hold.py",
)


def _api_file_sha256(repo: str, path: str, ref: str, token: str) -> str:
    """SHA-256 of one file on ``ref``, read through the REST contents API."""
    import base64
    import urllib.error
    import urllib.request

    api = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    url = f"{api}/repos/{repo}/contents/{path}?ref={ref}"
    request = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "dmi-publication-hold",
    })
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if payload.get("encoding") != "base64":
        raise RuntimeError(f"{path} on {ref}: unexpected encoding "
                           f"{payload.get('encoding')!r}")
    return hashlib.sha256(base64.b64decode(payload["content"])).hexdigest()


def assert_reviewed_source(
    repo: str,
    default_branch: str,
    token: str,
    *,
    root: Optional[Path] = None,
    fetch=None,
) -> Dict[str, str]:
    """Require the gate's own files to be identical to the default branch.

    A ``workflow_dispatch`` run executes the workflow, the scripts and the
    policy of whatever ref the operator selected. Without this check, pushing a
    branch that rewrote ``policy/publication_hold.json`` — or this module —
    would be enough to lift the hold, with no review at all. So before a
    decision is trusted, each file that decides it is hashed locally and
    compared with the same path on the default branch.

    Raises :class:`PolicyError`. A comparison that cannot be made is a refusal,
    not a pass: an unverified gate has proved nothing.
    """
    fetch = fetch or _api_file_sha256
    root = Path(root or REPO_ROOT)
    if not repo or not default_branch or not token:
        raise PolicyError(
            HOLD_SOURCE_UNVERIFIED,
            "the gate was asked to verify its own source against the default "
            f"branch but is missing {'repo' if not repo else ''}"
            f"{' default-branch' if not default_branch else ''}"
            f"{' token' if not token else ''}".strip()
            + ". An unverified gate refuses.",
        )
    digests = {}
    for relative in GATE_SOURCE_PATHS:
        local_path = root / relative
        if not local_path.exists():
            raise PolicyError(
                HOLD_SOURCE_NOT_REVIEWED,
                f"{relative} is absent from this checkout, so the gate cannot "
                "show it is running reviewed code.",
            )
        local = hashlib.sha256(local_path.read_bytes()).hexdigest()
        try:
            remote = fetch(repo, relative, default_branch, token)
        except Exception as exc:  # network, auth, API shape
            raise PolicyError(
                HOLD_SOURCE_UNVERIFIED,
                f"{relative} could not be compared with {default_branch}: "
                f"{type(exc).__name__}. An unverified gate refuses rather than "
                "assuming the checkout is reviewed.",
            ) from exc
        if local != remote:
            raise PolicyError(
                HOLD_SOURCE_NOT_REVIEWED,
                f"{relative} in this checkout (sha256 {local}) is not the "
                f"reviewed file on {default_branch} (sha256 {remote}). The "
                "publication hold is decided by reviewed code only; a ref that "
                "carries a different gate or policy cannot decide it.",
            )
        digests[relative] = local
    return digests


class _DuplicateKey(ValueError):
    """A JSON object declared the same key twice."""

    def __init__(self, key: str) -> None:
        super().__init__(f"duplicate key {key!r}")
        self.key = key


def _no_duplicate_keys(pairs):
    """``object_pairs_hook`` that refuses a repeated key at any depth.

    The default decoder silently keeps the last value. For a policy document
    that is the difference between reading a contradiction and resolving one.
    """
    seen = set()
    for key, _ in pairs:
        if key in seen:
            raise _DuplicateKey(key)
        seen.add(key)
    return dict(pairs)


def load_policy(policy_path: Optional[Path] = None) -> Dict:
    """Read and validate the hold policy, or raise :class:`PolicyError`.

    Every failure mode here refuses publication. None of them falls through to
    a permissive default, and none of them is reported as a deliberate hold.
    """
    path = Path(policy_path or POLICY_PATH)
    if not path.exists():
        raise PolicyError(
            HOLD_POLICY_ABSENT,
            f"the publication hold policy is absent at {path}. Publication is "
            "refused: an absent policy is not an absence of a hold.",
        )
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise PolicyError(
            HOLD_POLICY_UNREADABLE,
            f"the publication hold policy at {path} could not be read: {exc}",
        ) from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PolicyError(
            HOLD_POLICY_UNREADABLE,
            f"the publication hold policy at {path} is not valid UTF-8: {exc}",
        ) from exc
    try:
        document = json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except _DuplicateKey as exc:
        # json.loads keeps the LAST of a repeated key and discards the rest,
        # so {"state": "unknown", "state": "held"} reads as an ordinary hold
        # and a reader of the file sees a contradiction the parser resolved
        # silently. A policy that says two things does not say either of them.
        raise PolicyError(
            HOLD_POLICY_AMBIGUOUS,
            f"the publication hold policy at {path} declares "
            f"{exc.key!r} more than once. A policy that contradicts itself is "
            "a configuration error, not a decision: publication is refused "
            "until the file says one thing.",
        ) from exc
    except ValueError as exc:
        raise PolicyError(
            HOLD_POLICY_MALFORMED,
            f"the publication hold policy at {path} is not valid JSON: {exc}",
        ) from exc
    if not isinstance(document, dict):
        raise PolicyError(
            HOLD_POLICY_MALFORMED,
            f"the publication hold policy at {path} is a "
            f"{type(document).__name__}, not a JSON object",
        )

    declared = set(document)
    unknown = sorted(declared - POLICY_KEYS)
    if unknown:
        raise PolicyError(
            HOLD_POLICY_UNSUPPORTED,
            f"the publication hold policy at {path} declares {unknown}, which "
            "this version does not support. A key this code does not "
            "understand may be an attempt to express an expiry, an override or "
            "a release condition, so it refuses rather than ignoring it.",
        )
    missing = sorted(POLICY_REQUIRED_KEYS - declared)
    if missing:
        raise PolicyError(
            HOLD_POLICY_MALFORMED,
            f"the publication hold policy at {path} is missing {missing}",
        )
    if document["schema_version"] != SCHEMA_VERSION:
        raise PolicyError(
            HOLD_POLICY_UNSUPPORTED,
            f"the publication hold policy at {path} declares schema_version "
            f"{document['schema_version']!r}; this code implements "
            f"{SCHEMA_VERSION!r}",
        )
    if document["state"] != HELD:
        raise PolicyError(
            HOLD_POLICY_UNSUPPORTED,
            f"the publication hold policy at {path} declares state "
            f"{document['state']!r}. The only state this code implements is "
            f"{HELD!r}. Releasing the hold is not a policy edit: it needs a "
            "reviewed change to scripts/publication_hold.py under separate "
            "owner authorization.",
        )

    held = document["held_actions"]
    permitted = document["permitted_actions"]
    for label, value in (("held_actions", held), ("permitted_actions", permitted)):
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            raise PolicyError(
                HOLD_POLICY_MALFORMED,
                f"the publication hold policy at {path}: {label} must be a "
                "list of strings",
            )
    if tuple(sorted(held)) != HELD_ACTIONS:
        raise PolicyError(
            HOLD_POLICY_AMBIGUOUS,
            f"the publication hold policy at {path} lists held_actions "
            f"{sorted(held)}, but this code enforces {list(HELD_ACTIONS)}. The "
            "policy restates the vocabulary so one reviewed file shows the "
            "whole decision surface; when the two disagree it is not clear "
            "which was reviewed, so neither is used.",
        )
    if tuple(sorted(permitted)) != PERMITTED_ACTIONS:
        raise PolicyError(
            HOLD_POLICY_AMBIGUOUS,
            f"the publication hold policy at {path} lists permitted_actions "
            f"{sorted(permitted)}, but this code enforces "
            f"{list(PERMITTED_ACTIONS)}",
        )
    overlap = sorted(set(held) & set(permitted))
    if overlap:
        raise PolicyError(
            HOLD_POLICY_AMBIGUOUS,
            f"the publication hold policy at {path} lists {overlap} as both "
            "held and permitted",
        )

    return {
        "document": document,
        "path": str(path),
        "relative_path": POLICY_RELATIVE_PATH.as_posix(),
        "digest": hashlib.sha256(raw).hexdigest(),
        "byte_count": len(raw),
    }


def decide(
    action: str,
    requested_by: str,
    period: Optional[str] = None,
    *,
    policy_path: Optional[Path] = None,
    run_id: str = "",
    run_attempt: str = "",
    workflow: str = "",
    ref: str = "",
    revision: str = "",
    reviewed_source: Optional[Dict] = None,
) -> Dict:
    """Return the decision record for one requested action.

    ``publication_permitted`` is False in every record this function can
    produce. There is no argument, policy value or environment setting that
    changes that.
    """
    publication_permitted = False  # never reassigned; see the module docstring
    base = {
        "schema_version": SCHEMA_VERSION,
        "action": action,
        "requested_by": requested_by,
        "period": period or "",
        "publication_permitted": publication_permitted,
        "decided_at_utc": _utcnow(),
        "run": str(run_id or ""),
        "attempt": str(run_attempt or ""),
        "workflow": workflow or "",
        "ref": ref or "",
        # The immutable commit the gate ran at. `workflow` ends at a branch
        # ref, which moves, and `ref` is a branch name: between them they say
        # which file on which branch, never which bytes. The watchdog needs a
        # revision it can fetch the gate and the policy at and get back what
        # decided, so the commit is recorded in its own field.
        "revision": revision or "",
    }

    try:
        if reviewed_source is not None:
            base["reviewed_source"] = assert_reviewed_source(
                reviewed_source.get("repo", ""),
                reviewed_source.get("default_branch", ""),
                reviewed_source.get("token", ""),
                root=reviewed_source.get("root"),
                fetch=reviewed_source.get("fetch"),
            )
        policy = load_policy(policy_path)
    except PolicyError as exc:
        return {
            **base,
            "decision": POLICY_ERROR,
            "diagnostic": exc.diagnostic,
            "reason": exc.message,
            "policy_digest": "",
            "policy_path": str(Path(policy_path or POLICY_PATH)),
            "exit_status": EXIT_POLICY_ERROR,
        }

    base["policy_digest"] = policy["digest"]
    base["policy_path"] = policy["relative_path"]

    if requested_by not in REQUEST_KINDS:
        return {
            **base,
            "decision": REFUSED,
            "diagnostic": HOLD_UNKNOWN_REQUEST_KIND,
            "reason": (
                f"request kind {requested_by!r} is not one of "
                f"{list(REQUEST_KINDS)}. A request this gate cannot interpret "
                "is refused, not assumed to be safe."
            ),
            "exit_status": EXIT_REFUSED,
        }

    if action in PERMITTED_ACTIONS:
        return {
            **base,
            "decision": PERMITTED,
            "diagnostic": HOLD_ACTION_PERMITTED,
            "reason": (
                f"{action!r} is offline work the publication hold permits. It "
                "writes nothing to the public surface and confers no "
                "publication authority."
            ),
            "exit_status": EXIT_DECISION,
        }

    if action not in HELD_ACTIONS:
        return {
            **base,
            "decision": REFUSED,
            "diagnostic": HOLD_UNKNOWN_ACTION,
            "reason": (
                f"action {action!r} is not in this gate's vocabulary "
                f"(held: {list(HELD_ACTIONS)}; permitted: "
                f"{list(PERMITTED_ACTIONS)}). An unrecognized action is "
                "refused, because the gate cannot show it is safe."
            ),
            "exit_status": EXIT_REFUSED,
        }

    reason_tail = (
        f"Policy {policy['relative_path']} declares state {HELD!r}: "
        f"{policy['document']['reason']}"
    )
    if requested_by in AUTOMATIC_REQUESTS:
        return {
            **base,
            "decision": HELD,
            "diagnostic": HOLD_IN_FORCE,
            "reason": (
                f"{action!r} is held. The {requested_by} event is recorded as "
                f"a held cycle so monitoring can see that a decision was "
                f"taken, and the run continues only to work the hold permits. "
                f"{reason_tail}"
            ),
            "exit_status": EXIT_DECISION,
        }
    return {
        **base,
        "decision": REFUSED,
        "diagnostic": HOLD_REFUSES_EXPLICIT_REQUEST,
        "reason": (
            f"{action!r} was requested explicitly ({requested_by}) and is "
            f"refused. A forbidden request must not finish looking like a "
            f"successful publication, so this fails rather than being "
            f"recorded as a held cycle. {reason_tail}"
        ),
        "exit_status": EXIT_REFUSED,
    }


def receipt_line(record: Dict) -> str:
    """The single line the watchdog parses. Only a held cycle gets one."""
    if record["decision"] != HELD:
        raise ValueError(
            f"a receipt describes a completed hold decision; this record is "
            f"{record['decision']!r}"
        )
    fields = {
        "period": record["period"],
        "action": record["action"],
        "requested_by": record["requested_by"],
        "run": record["run"],
        "attempt": record["attempt"],
        "workflow": record["workflow"],
        "ref": record["ref"],
        "revision": record["revision"],
        "policy_digest": record["policy_digest"],
        "decided_at": record["decided_at_utc"],
        "status": "complete",
    }
    for key, value in fields.items():
        if not str(value):
            raise ValueError(
                f"a hold receipt cannot omit {key!r}: the watchdog needs "
                "positive evidence of the cycle, the attempt and the reviewed "
                "revision, and will reject a receipt that lacks any of them"
            )
        if " " in str(value):
            raise ValueError(f"hold receipt field {key!r} may not contain a space")
    body = " ".join(f"{k}={v}" for k, v in fields.items())
    return f"{RECEIPT_PREFIX} {RECEIPT_VERSION} {body}"


def parse_receipt(line: str) -> Optional[Dict[str, str]]:
    """Parse one receipt line, or return None if it is not one."""
    parts = line.strip().split()
    if len(parts) < 3 or parts[0] != RECEIPT_PREFIX:
        return None
    expected = RECEIPT_VERSIONS.get(parts[1])
    if expected is None:
        return None
    fields: Dict[str, str] = {}
    for token in parts[2:]:
        if "=" not in token:
            return None
        key, _, value = token.partition("=")
        if key in fields:
            return None
        fields[key] = value
    if set(fields) != set(expected):
        return None
    # The version travels with the fields, so a reader can tell a receipt
    # that omits the revision from one that was written before the field
    # existed -- and refuse both, for the stated reason.
    fields["receipt_version"] = parts[1]
    return fields


def _emit_github_output(record: Dict, target: Optional[str]) -> None:
    target = target or os.environ.get("GITHUB_OUTPUT")
    if not target:
        return
    keys = ("decision", "diagnostic", "publication_permitted", "policy_digest",
            "action", "requested_by", "period", "run", "attempt")
    with open(target, "a", encoding="utf-8") as handle:
        for key in keys:
            value = record.get(key, "")
            if isinstance(value, bool):
                value = "true" if value else "false"
            handle.write(f"{key}={value}\n")
        handle.write(f"held={'true' if record['decision'] == HELD else 'false'}\n")


def _emit_summary(text: str) -> None:
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(text.rstrip() + "\n")


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Decide one requested action against the publication hold.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    decide_cmd = sub.add_parser("decide", help="Decide one requested action.")
    decide_cmd.add_argument("--action", required=True,
                            help="The action being requested.")
    decide_cmd.add_argument("--requested-by", required=True,
                            help=f"How the request arrived: one of {list(REQUEST_KINDS)}.")
    decide_cmd.add_argument("--period", default="",
                            help="Reference period (YYYY-MM) when the request has one.")
    decide_cmd.add_argument(
        "--period-from", default=None, choices=PERIOD_SOURCES,
        help=("Resolve the period instead of passing it: `previous-month` for "
              "a monthly cycle, `latest-release` for the release a deployment "
              "would put in front of the public. Ignored when --period is "
              "given. Recorded in the receipt; never used to decide."))
    decide_cmd.add_argument("--policy", default=None, type=Path,
                            help="Policy path (tests only; defaults to the committed policy).")
    decide_cmd.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""))
    decide_cmd.add_argument("--run-attempt", default=os.environ.get("GITHUB_RUN_ATTEMPT", ""))
    decide_cmd.add_argument("--workflow", default=os.environ.get("GITHUB_WORKFLOW_REF", ""))
    decide_cmd.add_argument("--ref", default=os.environ.get("GITHUB_REF_NAME", ""))
    decide_cmd.add_argument("--revision", default=os.environ.get("GITHUB_SHA", ""),
                            help=("The immutable commit the gate ran at. "
                                  "Recorded in the receipt so the watchdog "
                                  "can read the gate and the policy at the "
                                  "revision that decided."))
    decide_cmd.add_argument(
        "--require-reviewed-source", action="store_true",
        help=("Before deciding, require policy/publication_hold.json and this "
              "module to be byte-identical to the repository's default "
              "branch. Workflows always pass this; a dispatch-selected ref "
              "cannot then carry its own gate."))
    decide_cmd.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""),
                            help="owner/name, for the reviewed-source check.")
    decide_cmd.add_argument(
        "--default-branch",
        default=os.environ.get("DMI_DEFAULT_BRANCH", ""),
        help="The branch the reviewed gate lives on.")
    decide_cmd.add_argument("--github-output", default=None,
                            help="File to append step outputs to; defaults to $GITHUB_OUTPUT.")
    decide_cmd.add_argument("--json", action="store_true",
                            help="Print the decision record as JSON.")

    show = sub.add_parser("show", help="Print the validated policy.")
    show.add_argument("--policy", default=None, type=Path)

    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)

    if args.command == "show":
        try:
            policy = load_policy(args.policy)
        except PolicyError as exc:
            print(f"{exc.diagnostic}: {exc.message}", file=sys.stderr)
            return EXIT_POLICY_ERROR
        print(json.dumps({"digest": policy["digest"], "path": policy["relative_path"],
                          "document": policy["document"]}, indent=2, sort_keys=True))
        return EXIT_DECISION

    reviewed_source = None
    if args.require_reviewed_source:
        reviewed_source = {
            "repo": args.repo,
            "default_branch": args.default_branch,
            "token": os.environ.get("GITHUB_TOKEN", ""),
        }

    period = args.period
    if not period and args.period_from:
        period = resolve_period(args.period_from)
    elif not period:
        period = PERIOD_UNRESOLVED
    elif not _PERIOD_SHAPE.fullmatch(period):
        period = PERIOD_UNRESOLVED

    record = decide(
        args.action, args.requested_by, period,
        policy_path=args.policy, run_id=args.run_id, run_attempt=args.run_attempt,
        workflow=args.workflow, ref=args.ref, revision=args.revision,
        reviewed_source=reviewed_source,
    )
    if record["decision"] == HELD:
        try:
            record["receipt"] = receipt_line(record)
        except ValueError as exc:
            # A held cycle that cannot produce a complete receipt is a caller
            # fault, not a hold: monitoring would have nothing to verify. Say
            # so cleanly and fail, rather than reporting a held success.
            print(f"CONFIGURATION ERROR [{HOLD_POLICY_AMBIGUOUS}]: the hold "
                  f"decision is complete but no receipt could be written: {exc}",
                  file=sys.stderr)
            _emit_summary(f"### Publication hold — incomplete receipt\n\n{exc}")
            return EXIT_POLICY_ERROR

    if args.json:
        # stdout stays a single JSON document, so a caller can parse it. The
        # receipt line is inside the record rather than printed beside it.
        print(json.dumps(record, indent=2, sort_keys=True))
    else:
        print(f"publication hold: {record['decision']} [{record['diagnostic']}]")
        print(f"  action            : {record['action']}")
        print(f"  requested by      : {record['requested_by']}")
        print(f"  reference period  : {record['period'] or '(none)'}")
        print(f"  policy            : {record['policy_path']}")
        print(f"  policy digest     : {record['policy_digest'] or '(unavailable)'}")
        print(f"  publication allowed: {record['publication_permitted']}")
        print(f"  reason            : {record['reason']}")

    _emit_github_output(record, args.github_output)

    if record["decision"] == HELD:
        line = record["receipt"]
        if not args.json:
            print(line)
        _emit_summary(f"### Publication hold\n\n`{line}`\n\n{record['reason']}")
    elif record["decision"] == POLICY_ERROR:
        print(f"CONFIGURATION ERROR [{record['diagnostic']}]: {record['reason']}",
              file=sys.stderr)
        _emit_summary(f"### Publication hold — configuration error\n\n"
                      f"`{record['diagnostic']}`\n\n{record['reason']}")
    elif record["decision"] == REFUSED:
        print(f"REFUSED [{record['diagnostic']}]: {record['reason']}", file=sys.stderr)
        _emit_summary(f"### Publication hold — request refused\n\n"
                      f"`{record['diagnostic']}`\n\n{record['reason']}")

    return int(record["exit_status"])


if __name__ == "__main__":
    sys.exit(main())
