"""Missing-release watchdog: did this month's release preparation happen?

The scheduled ``monthly_dmi.yml`` run on the 15th prepares the release
for the previous calendar month and opens a review PR. On November 15,
2026 that run failed while setting up Python, no PR was opened, and
nothing noticed: ``release_gate_reminder.yml`` only watches PRs that
exist. This watchdog closes that gap.

From the 17th to the 28th of each month it works out which reference
period should have been prepared (the previous calendar month, from the
date alone), reads the GitHub evidence for it, classifies the outcome
and, when a human needs to act, opens or updates one GitHub Issue for
that period.

Evidence, all read through the GitHub REST API:

- runs of ``.github/workflows/monthly_dmi.yml`` in the cycle, with the
  failed job and step of any failed run;
- release PRs for the period: title ``DMI Release: YYYY-MM (not
  deployed)``, branch ``release/YYYY-MM[-suffix]``, labels ``release``
  and ``not-deployed``;
- ``data/outputs/releases.json`` on ``main``;
- ``registry/unavailable_periods.json`` on ``main``, checked with
  ``scripts.unavailable_periods``;
- for a run that failed at the CPI fetch in an approved period, the
  failed job's log, which must show the documented data limitation and
  nothing else before that failure is treated as expected.

The watchdog only reads, except for creating an Issue or commenting on
one. ``GitHubClient`` refuses every other write, so it cannot rerun a
workflow, merge or close a PR, change repository content or deploy. An
API error stops the run with a diagnostic; it is never read as "nothing
found".

It needs only the standard library and runs on the runner's own
``python3``: it must not depend on ``actions/setup-python`` or the DMI
dependency lock, whose failure it exists to report.

Run ``python3 -m scripts.monthly_release_watchdog --help``. Without
``--notify`` it is a dry run and makes no write at all.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shlex
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable, Optional

if sys.version_info < (3, 9):  # pragma: no cover - the runner image's python3
    sys.exit("monthly_release_watchdog needs Python 3.9 or newer")

from scripts.unavailable_periods import (  # noqa: E402
    REGISTRY_RELATIVE_PATH,
    check_registry,
    month_index,
    release_id_for,
)
from scripts.workflow_shape import (  # noqa: E402
    block as _wf_block,
    jobs as _wf_jobs,
    steps as _wf_steps,
    top_level as _wf_top,
)
from scripts.publication_hold import (  # noqa: E402
    POLICY_RELATIVE_PATH as HOLD_POLICY_PATH,
    parse_receipt,
)

WORKFLOW_PATH = ".github/workflows/monthly_dmi.yml"
#: The only repository whose receipts say anything about this cycle.
REPOSITORY = "dmianalysis/dmi"

#: The action a receipt must name for it to be evidence about THIS cycle.
#:
#: The gate writes a receipt for every held action, and they all look alike.
#: A `deploy_production` receipt proves a deployment was refused; it says
#: nothing about whether the month's release preparation was held, which is
#: what this watchdog classifies. Without this check a deploy receipt landing
#: in the same job log would excuse a scheduled run that never prepared
#: anything — the alert the watchdog exists to raise.
HELD_CYCLE_ACTION = "prepare_release"

#: What the receipt's ``requested_by`` must say for a scheduled cycle.
HELD_CYCLE_REQUESTER = "schedule"
MANIFEST_PATH = "data/outputs/releases.json"
DEFAULT_BRANCH = "main"
ASSIGNEE = "tcwilliams79"

#: monthly_dmi.yml runs at 10:17 UTC on the 15th. The first check is
#: allowed after two more days.
SCHEDULE_DAY = 15
SCHEDULE_TIME = time(10, 17, tzinfo=timezone.utc)
GRACE = timedelta(days=2)
#: A run still queued or in progress this long after it was created is
#: reported as stalled. GitHub cancels a job after 6 hours.
STALL_AFTER = timedelta(hours=24)

#: Step names in monthly_dmi.yml that the classification relies on.
FETCH_STEP = "Fetch CPI data (live only)"
CREATE_PR_STEP = "Create Release PR (no deployment)"
#: The gate step and the job that holds it. A held cycle is recognised from
#: these plus the receipt in the job's log, never from today's policy alone.
HOLD_STEP = "Decide against the publication hold"
HOLD_JOB = "Publication hold"
#: The command that step runs, as it appears in the job log.
FETCH_COMMAND = "python -m scripts.test_bls_api"
#: Job logs larger than this are not read.
MAX_LOG_BYTES = 20_000_000

RELEASE_LABELS = {"release", "not-deployed"}

# Classifications. ALERTS need a human; the rest do not.
SCHEDULED_RUN_MISSING = "SCHEDULED_RUN_MISSING"
SCHEDULED_RUN_FAILED = "SCHEDULED_RUN_FAILED"
SCHEDULED_RUN_STALLED = "SCHEDULED_RUN_STALLED"
RUN_SUCCEEDED_NO_RELEASE_PR = "RUN_SUCCEEDED_NO_RELEASE_PR"
MERGED_BUT_NOT_IN_MANIFEST = "MERGED_BUT_NOT_IN_MANIFEST"
SCHEDULED_TRIGGER_MISSING = "SCHEDULED_TRIGGER_MISSING"
RELEASE_PR_PENDING_REVIEW = "RELEASE_PR_PENDING_REVIEW"
RELEASE_MERGED = "RELEASE_MERGED"
#: The cycle ran, the publication hold denied preparation, and the run proved
#: it: no release output, and a receipt naming this cycle, this run and this
#: attempt, written by a gate whose policy matches the reviewed one. Not an
#: alert — but it is only reached on that evidence, never on the policy alone.
PUBLICATION_HELD = "PUBLICATION_HELD"
#: A release exists for a cycle the hold denied. Always an alert.
UNEXPECTED_RELEASE_DURING_HOLD = "UNEXPECTED_RELEASE_DURING_HOLD"
APPROVED_SOURCE_UNAVAILABLE = "APPROVED_SOURCE_UNAVAILABLE"
RUN_IN_PROGRESS = "RUN_IN_PROGRESS"
NOT_YET_DUE = "NOT_YET_DUE"

ALERTS = {
    SCHEDULED_RUN_MISSING,
    SCHEDULED_RUN_FAILED,
    SCHEDULED_RUN_STALLED,
    RUN_SUCCEEDED_NO_RELEASE_PR,
    MERGED_BUT_NOT_IN_MANIFEST,
    SCHEDULED_TRIGGER_MISSING,
    UNEXPECTED_RELEASE_DURING_HOLD,
}

ACTIONS = {
    SCHEDULED_RUN_MISSING: (
        "Check that the schedule in monthly_dmi.yml is intact and that Actions "
        "is enabled for the repository (GitHub disables schedules in a public "
        "repository after 60 days without activity). Then prepare the release "
        "manually: run "
        "Monthly DMI Preparation with mode=prepare_release, data_source=live and "
        "reference_period={period}."),
    SCHEDULED_RUN_FAILED: (
        "Open the run, read the failed step's log and fix the cause in a reviewed "
        "PR. Then prepare the release manually: run Monthly DMI Preparation with "
        "mode=prepare_release, data_source=live and reference_period={period}. "
        "If the official data for {period} do not exist, record that in "
        "registry/unavailable_periods.json in a reviewed PR; a failed run alone "
        "is not a reason to add an entry."),
    SCHEDULED_RUN_STALLED: (
        "The run has not finished. Cancel it in the Actions tab, then prepare the "
        "release manually with mode=prepare_release, data_source=live and "
        "reference_period={period}."),
    RUN_SUCCEEDED_NO_RELEASE_PR: (
        "The run reported success but no release PR for {period} exists. Check "
        "the 'Create Release PR (no deployment)' step and whether a PR was "
        "opened with a different title, branch or labels, or closed without "
        "merging."),
    MERGED_BUT_NOT_IN_MANIFEST: (
        "A release PR for {period} was merged, but data/outputs/releases.json on "
        "main has no {period} entry. Compare the merged PR with main before any "
        "deployment."),
    SCHEDULED_TRIGGER_MISSING: (
        "A release PR for {period} exists, so the release itself is not blocked, "
        "but no scheduled run of monthly_dmi.yml started this cycle. Check that "
        "the schedule is intact and Actions is enabled before next month."),
    UNEXPECTED_RELEASE_DURING_HOLD: (
        "A release for {period} exists while the publication hold denied "
        "preparing one. Do not merge or deploy it. Find out which route "
        "produced it: a dispatch against a ref that predates the hold, a "
        "workflow revision GitHub still has registered, or a direct push. "
        "Then apply the independent controls in the containment checklist "
        "(disable the workflow, restrict dispatch, move the deployment "
        "secrets behind a required reviewer). The hold in reviewed code "
        "cannot stop any of those on its own."),
}

_PERIOD = re.compile(r"\d{4}-(0[1-9]|1[0-2])")


class WatchdogError(RuntimeError):
    """Evidence could not be obtained. Never treated as an empty result."""


# --------------------------------------------------------------------------
# Dates
# --------------------------------------------------------------------------

def expected_period(as_of: datetime) -> str:
    """The reference period prepared in the month of ``as_of`` (UTC)."""
    as_of = as_of.astimezone(timezone.utc)
    year, month = (as_of.year, as_of.month - 1) if as_of.month > 1 else (as_of.year - 1, 12)
    return f"{year:04d}-{month:02d}"


def cycle_start(as_of: datetime) -> datetime:
    """Midnight UTC on the 1st of the month of ``as_of``."""
    as_of = as_of.astimezone(timezone.utc)
    return datetime(as_of.year, as_of.month, 1, tzinfo=timezone.utc)


def scheduled_at(as_of: datetime) -> datetime:
    start = cycle_start(as_of)
    return datetime.combine(start.date().replace(day=SCHEDULE_DAY), SCHEDULE_TIME)


def parse_as_of(text: Optional[str], now: Callable[[], datetime]) -> datetime:
    """``YYYY-MM-DD`` means the end of that UTC day; a full ISO time is kept."""
    if not text:
        return now().astimezone(timezone.utc)
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            day = date.fromisoformat(text)
            return datetime.combine(day, time(23, 59, 59, tzinfo=timezone.utc))
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SystemExit(f"--as-of must be YYYY-MM-DD or an ISO date-time: {exc}")
    if parsed.tzinfo is None:
        raise SystemExit("--as-of date-times must carry a UTC offset, e.g. 2026-12-17T16:37Z")
    return parsed.astimezone(timezone.utc)


def _ts(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# --------------------------------------------------------------------------
# GitHub access
# --------------------------------------------------------------------------

Transport = Callable[[str, str, Optional[dict]], tuple[int, object]]

#: The only writes the watchdog may make: create an Issue, comment on one.
_ALLOWED_WRITES = re.compile(r"/repos/[^/]+/[^/]+/issues(/\d+/comments)?")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Return redirects to the caller instead of following them.

    The job-log endpoint redirects to a signed storage URL. Following it
    here would send the token to that host as well.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urllib_transport(token: str, api_url: str) -> Transport:
    opener = urllib.request.build_opener(_NoRedirect)

    def send(method: str, path: str, body: Optional[dict]) -> tuple[int, object]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            api_url.rstrip("/") + path, data=data, method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "dmi-monthly-release-watchdog",
            })
        try:
            with opener.open(req, timeout=30) as resp:
                raw = resp.read()
                if "json" not in resp.headers.get("Content-Type", ""):
                    return resp.status, raw.decode("utf-8", errors="replace")
                return resp.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                return exc.code, {"location": exc.headers.get("Location")}
            detail = exc.read().decode(errors="replace")
            try:
                detail = json.loads(detail).get("message", detail)
            except (ValueError, AttributeError):
                pass
            return exc.code, {"message": str(detail)[:300]}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise WatchdogError(f"{method} {path}: GitHub API unreachable: {exc}") from exc
    return send


def urllib_download(url: str) -> str:
    """Fetch a signed log URL. No token is sent; it is not GitHub's API host."""
    if not url.startswith("https://"):
        raise WatchdogError("job log redirect is not an https URL")
    req = urllib.request.Request(url, headers={"User-Agent": "dmi-monthly-release-watchdog"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read(MAX_LOG_BYTES + 1)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise WatchdogError(f"job log download failed: {exc}") from exc
    if len(raw) > MAX_LOG_BYTES:
        raise WatchdogError(f"job log is larger than {MAX_LOG_BYTES} bytes")
    return raw.decode("utf-8", errors="replace")


class GitHubClient:
    """Read access to one repository, plus Issue creation and comments.

    With ``allow_writes=False`` (a dry run) every write is refused before
    it is sent. With writes allowed, only the two Issue endpoints are
    permitted; anything else raises.
    """

    def __init__(self, repo: str, transport: Transport, allow_writes: bool = False,
                 download: Optional[Callable[[str], str]] = None):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
            raise WatchdogError(f"repository must be owner/name, got {repo!r}")
        self.repo = repo
        self._send = transport
        self._download = download
        self.allow_writes = allow_writes

    def _path(self, suffix: str, params: Optional[dict] = None) -> str:
        path = f"/repos/{self.repo}{suffix}"
        if params:
            path += "?" + urllib.parse.urlencode(params)
        return path

    def get(self, suffix: str, params: Optional[dict] = None):
        path = self._path(suffix, params)
        status, payload = self._send("GET", path, None)
        if status != 200:
            message = payload.get("message") if isinstance(payload, dict) else payload
            raise WatchdogError(f"GET {path} returned HTTP {status}: {message}")
        return payload

    def pages(self, suffix: str, params: dict, key: Optional[str] = None,
              stop: Optional[Callable[[dict], bool]] = None, max_pages: int = 20):
        """Every item across pages; ``stop(item)`` ends paging early."""
        items = []
        for page in range(1, max_pages + 1):
            payload = self.get(suffix, {**params, "per_page": 100, "page": page})
            batch = payload.get(key) if key else payload
            if not isinstance(batch, list):
                raise WatchdogError(f"GET {suffix}: expected a list"
                                    f"{' under ' + key if key else ''}, got {type(batch).__name__}")
            for item in batch:
                if stop and stop(item):
                    return items
                items.append(item)
            if len(batch) < 100:
                return items
        raise WatchdogError(f"GET {suffix}: more than {max_pages} pages; refusing to "
                            "guess from a partial listing")

    def post(self, suffix: str, body: dict):
        path = self._path(suffix)
        if not self.allow_writes:
            raise WatchdogError(f"dry run: refused POST {path}")
        if not _ALLOWED_WRITES.fullmatch(path):
            raise WatchdogError(f"the watchdog may only create Issues and Issue "
                                f"comments; refused POST {path}")
        status, payload = self._send("POST", path, body)
        if status not in (200, 201):
            message = payload.get("message") if isinstance(payload, dict) else payload
            raise WatchdogError(f"POST {path} returned HTTP {status}: {message}")
        return payload

    def job_log(self, job_id: int) -> str:
        """The plain-text log of one Actions job (needs actions: read)."""
        path = self._path(f"/actions/jobs/{job_id}/logs")
        status, payload = self._send("GET", path, None)
        if status == 200 and isinstance(payload, str):
            return payload
        location = payload.get("location") if isinstance(payload, dict) else None
        if status in (301, 302, 303, 307, 308) and location:
            if self._download is None:
                raise WatchdogError(f"GET {path}: no way to download the redirected log")
            return self._download(location)
        message = payload.get("message") if isinstance(payload, dict) else payload
        raise WatchdogError(f"GET {path} returned HTTP {status}: {message}")

    def raw_file_at(self, path: str, ref: str) -> Optional[bytes]:
        """Exact bytes of a file at one immutable revision, or None.

        A commit SHA, not a branch. ``main`` moves: reading the policy from
        it answers "what does the policy say now", when the question a
        receipt raises is "what did the policy say when this decision was
        taken". The fourth independent review noted the watchdog still read
        from current main, so a policy edited after a hold would be compared
        against a receipt it never governed -- in either direction.
        """
        api_path = self._path(f"/contents/{path}", {"ref": ref})
        status, payload = self._send("GET", api_path, None)
        if status == 404:
            return None
        if status != 200 or not isinstance(payload, dict) or payload.get("encoding") != "base64":
            message = payload.get("message") if isinstance(payload, dict) else payload
            raise WatchdogError(f"GET {api_path} returned HTTP {status}: {message}")
        return base64.b64decode(payload["content"])

    def raw_file_on_main(self, path: str) -> Optional[bytes]:
        """Exact bytes of a file on the default branch, or None if absent."""
        api_path = self._path(f"/contents/{path}", {"ref": DEFAULT_BRANCH})
        status, payload = self._send("GET", api_path, None)
        if status == 404:
            return None
        if status != 200 or not isinstance(payload, dict) or payload.get("encoding") != "base64":
            message = payload.get("message") if isinstance(payload, dict) else payload
            raise WatchdogError(f"GET {api_path} returned HTTP {status}: {message}")
        return base64.b64decode(payload["content"])

    def file_on_main(self, path: str):
        """Parsed JSON of a file on the default branch, or None if absent."""
        api_path = self._path(f"/contents/{path}", {"ref": DEFAULT_BRANCH})
        status, payload = self._send("GET", api_path, None)
        if status == 404:
            return None
        if status != 200 or not isinstance(payload, dict) or payload.get("encoding") != "base64":
            message = payload.get("message") if isinstance(payload, dict) else payload
            raise WatchdogError(f"GET {api_path} returned HTTP {status}: {message}")
        try:
            return json.loads(base64.b64decode(payload["content"]))
        except ValueError as exc:
            raise WatchdogError(f"{path} on {DEFAULT_BRANCH} is not valid JSON: {exc}") from exc


# --------------------------------------------------------------------------
# Evidence
# --------------------------------------------------------------------------

@dataclass
class RunEvidence:
    id: int
    url: str
    event: str
    status: str
    conclusion: Optional[str]
    created_at: datetime
    branch: str
    failed_job: Optional[str] = None
    failed_job_id: Optional[int] = None
    failed_step: Optional[str] = None
    steps_before_failure_succeeded: bool = False
    #: "live" if the CPI fetch step ran, "fixture" if it was skipped,
    #: None when the run stopped before the mode was known.
    data_source: Optional[str] = None
    opened_pr: bool = False
    #: Set only for a fetch failure in an approved period, from the job log.
    source_explained: bool = False
    source_evidence: Optional[str] = None
    #: Which attempt of this run GitHub last recorded.
    attempt: int = 0
    #: The workflow file this run was started from, and the revision it ran.
    #: GitHub sends both on every run. The watchdog read neither, so a run
    #: of monthly_dmi.yml.backup was accepted as evidence about
    #: monthly_dmi.yml, and a gate job built from a different revision than
    #: the run it belongs to went unnoticed.
    path: str = ""
    head_sha: str = ""
    #: Publication-hold evidence, from the gate job's steps and its log.
    hold_step_conclusion: Optional[str] = None
    hold_job_id: Optional[int] = None
    #: Jobs that carry the hold step, by name. The step name alone is not an
    #: identity: any job in the run can declare a step of that name, and the
    #: independent review suppressed an alert by renaming the emitting job.
    hold_step_jobs: list = field(default_factory=list)
    #: Every job named exactly HOLD_JOB, recorded before any step filtering.
    #: hold_step_jobs above keeps only jobs declaring the gate step, so a
    #: second job wearing the gate's name without it was never counted.
    named_hold_jobs: list = field(default_factory=list)
    hold_job_name: Optional[str] = None
    hold_job_conclusion: Optional[str] = None
    hold_job_status: Optional[str] = None
    hold_job_head_sha: Optional[str] = None
    #: How many steps named HOLD_STEP the gate job declared. More than one is
    #: contradictory evidence and must be seen before the steps are indexed
    #: by name, because a dict keeps only the last of them.
    hold_step_count: int = 0
    hold_receipt: Optional[dict] = None
    hold_problems: list = field(default_factory=list)

    @property
    def held(self) -> bool:
        """The run carries a complete, verified publication-hold receipt."""
        return self.hold_receipt is not None and not self.hold_problems

    def describe(self) -> str:
        state = self.conclusion or self.status
        text = (f"run {self.id} ({self.event}, {self.created_at:%Y-%m-%d %H:%M} UTC, "
                f"branch {self.branch}): {state}")
        if self.failed_step or self.failed_job:
            text += f"; failed at job '{self.failed_job}', step '{self.failed_step or 'unknown'}'"
        if self.event == "workflow_dispatch":
            kind = {"live": "live release preparation", "fixture": "validate/fixture "
                    "(not release preparation)"}.get(self.data_source, "mode unknown")
            text += f"; {kind}"
        text += f" — {self.url}"
        if self.hold_receipt is not None:
            text += ("\n    - publication hold: receipt for "
                     f"{self.hold_receipt['period']} attempt "
                     f"{self.hold_receipt['attempt']}"
                     + (" (verified)" if self.held else " (NOT verified)"))
        for problem in self.hold_problems:
            text += f"\n    - publication hold: {problem}"
        if self.source_evidence:
            text += f"\n    - job log: {self.source_evidence}"
        return text


@dataclass
class PREvidence:
    number: int
    url: str
    title: str
    state: str
    merged_at: Optional[datetime]
    created_at: datetime
    branch: str

    @property
    def merged(self) -> bool:
        return self.merged_at is not None

    def describe(self) -> str:
        state = "merged" if self.merged else self.state
        return f"PR #{self.number} '{self.title}' ({state}, branch {self.branch}) — {self.url}"


@dataclass
class Evidence:
    period: str
    as_of: datetime
    workflow_url: str = ""
    scheduled_runs: list = field(default_factory=list)
    manual_runs: list = field(default_factory=list)
    release_prs: list = field(default_factory=list)
    closed_unmerged_prs: list = field(default_factory=list)
    manifest_ids: set = field(default_factory=set)
    manifest_found: bool = False
    registry_entry: Optional[dict] = None
    registry_problems: list = field(default_factory=list)
    #: SHA-256 of policy/publication_hold.json on the default branch, or None
    #: when the file is absent there. A receipt is trusted only if the gate
    #: that wrote it was reading this same document.
    hold_policy_digest: Optional[str] = None
    #: The immutable commit the policy and workflow were read at, never a
    #: branch. None means no run recorded one, which is itself reportable.
    hold_policy_ref: Optional[str] = None
    hold_workflow_digest: Optional[str] = None
    hold_workflow_problem: Optional[str] = None
    hold_policy_problem: Optional[str] = None

    @property
    def approved_unavailable(self) -> bool:
        return self.registry_entry is not None and not self.registry_problems


def parse_workflow_ref(value: str):
    """Split ``GITHUB_WORKFLOW_REF`` into (repository, workflow path, ref).

    The format is ``owner/repo/.github/workflows/file.yml@ref``. Returns None
    when the value is not of that shape, so an unparseable identity is refused
    rather than compared loosely.

    SUPERSEDED CONTRACT. The previous check was ``WORKFLOW_PATH not in
    workflow_ref`` — a substring test. ``monthly_dmi.yml.backup`` contains
    ``monthly_dmi.yml``, so the independent review suppressed an alert by
    pointing the receipt at a lookalike file; the watchdog reported
    ``PUBLICATION_HELD`` and said nothing. Each component is now compared for
    equality.
    """
    if not isinstance(value, str) or value.count("@") != 1:
        return None
    identity, ref = value.split("@", 1)
    marker = "/.github/workflows/"
    if marker not in identity or not ref:
        return None
    repository, _, tail = identity.partition(marker)
    if repository.count("/") != 1 or not tail or "/" in tail:
        return None
    return repository, f".github/workflows/{tail}", ref


def _receipt_revision(run):
    """The immutable commit this run's hold receipt names, if any."""
    receipt = run.hold_receipt or {}
    return receipt.get("revision") or None


#: What the gate step must actually invoke. A step that carries the right name
#: and prints a message instead of deciding is not the gate.
HOLD_COMMAND = "scripts.publication_hold"
HOLD_SUBCOMMAND = "decide"

#: The reviewed invocation, token for token. Round seven asked whether the
#: command text was present; the seventh review supplied ``echo`` followed by
#: that very text and the watchdog stayed quiet, because printing a command
#: and running it are indistinguishable to anything that searches for a
#: substring. The tokens are therefore matched in position from the front.
HOLD_INTERPRETER = "python3"
HOLD_INVOCATION = (HOLD_INTERPRETER, "-m", HOLD_COMMAND, HOLD_SUBCOMMAND)

#: Options the reviewed invocation binds, and what each must bind to. ``None``
#: means the value is the operator's request, passed through as given -- the
#: module itself discards anything that is not a period, so the watchdog has
#: no business pinning it. The two that are pinned are the two that decide
#: what the gate is permitted to believe: the cycle comes from the calendar
#: rather than from the caller, and the revision is the run's own immutable
#: commit rather than a reference that can point elsewhere tomorrow.
HOLD_REQUIRED_OPTIONS = {
    "--action": None,
    "--requested-by": None,
    "--period": None,
    "--period-from": "previous-month",
    "--revision": "${{ github.sha }}",
}

#: Flags the reviewed invocation carries. Without this one, a dispatch against
#: another ref could bring its own gate and have its answer believed.
HOLD_REQUIRED_FLAGS = ("--require-reviewed-source",)

#: The whitespace inside a ``${{ }}`` expression is formatting. The expression
#: itself is a binding, and a different binding is a different command.
_WF_EXPRESSION = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")


def _normalised(token: str) -> str:
    """`token` with the whitespace inside each ``${{ }}`` expression collapsed."""
    return _WF_EXPRESSION.sub(
        lambda found: "${{ " + " ".join(found.group(1).split()) + " }}", token)


def _quoted(text: str, limit: int = 72) -> str:
    """`text` as one short line, for a diagnostic that has to stay readable."""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[:limit - 1] + "\u2026"


def _shell_commands(body: str) -> list:
    """The commands in a ``run:`` body, one per line-continuation group.

    Not a shell parser: it joins trailing backslashes and nothing more. A body
    that chains or redirects is not the reviewed invocation anyway, and the
    token match below is what refuses it.
    """
    commands, pending = [], ""
    for line in body.splitlines():
        line = line.rstrip()
        if line.endswith("\\"):
            pending += line[:-1].rstrip() + " "
            continue
        pending += line
        if pending.strip():
            commands.append(pending.strip())
        pending = ""
    if pending.strip():
        commands.append(pending.strip())
    return commands


def _hold_binding_fault(arguments: list):
    """Why these arguments are not the reviewed bindings, or ``None``."""
    bound, flags, index = {}, set(), 0
    while index < len(arguments):
        token = arguments[index]
        if token in HOLD_REQUIRED_FLAGS:
            flags.add(token)
            index += 1
        elif token in HOLD_REQUIRED_OPTIONS:
            if index + 1 >= len(arguments):
                return (f"passes {token} with no value, so the gate would read "
                        "whatever follows it or nothing at all")
            bound[token] = arguments[index + 1]
            index += 2
        else:
            return (f"passes {_quoted(token)!r}, which the reviewed gate "
                    "invocation does not take; an argument nobody has "
                    "reviewed can change what the gate decides")
    missing = sorted(
        [name for name in HOLD_REQUIRED_OPTIONS if name not in bound]
        + [name for name in HOLD_REQUIRED_FLAGS if name not in flags])
    if missing:
        return ("omits " + ", ".join(missing) + "; the reviewed gate "
                "invocation binds every one of them, and a gate asked a "
                "narrower question answers a narrower question")
    for name, required in HOLD_REQUIRED_OPTIONS.items():
        if required is not None and bound[name] != required:
            return (f"binds {name} to {_quoted(bound[name])!r} rather than "
                    f"{required!r}, so the decision it reaches is not the one "
                    "that was reviewed")
    return None


def _hold_invocation_fault(body: str):
    """Why this ``run:`` body is not the reviewed gate invocation, or ``None``.

    Every command in the body must be the reviewed invocation. One that is
    not -- an ``echo`` of the command text included -- is unrecognized, and
    an unrecognized command in the gate step is a gate nobody has reviewed.
    """
    commands = _shell_commands(body)
    if not commands:
        return "runs nothing at all"
    for command in commands:
        try:
            tokens = [_normalised(token)
                      for token in shlex.split(command, comments=False)]
        except ValueError:
            return (f"does not invoke {HOLD_COMMAND} {HOLD_SUBCOMMAND}: "
                    f"{_quoted(command)!r} does not tokenize as a command, so "
                    "what it would run cannot be established")
        if not tokens:
            continue
        if tuple(tokens[:len(HOLD_INVOCATION)]) != HOLD_INVOCATION:
            return (f"does not invoke {HOLD_COMMAND} {HOLD_SUBCOMMAND}: it "
                    f"runs {_quoted(command)!r}, and the gate step may run "
                    f"only {' '.join(HOLD_INVOCATION)}. A command that merely "
                    "contains that text -- echoed, printed, quoted or handed "
                    "to something else -- has decided nothing")
        fault = _hold_binding_fault(tokens[len(HOLD_INVOCATION):])
        if fault is not None:
            return f"invokes {HOLD_COMMAND} {HOLD_SUBCOMMAND} but " + fault
    return None


def _hold_workflow_fault(payload: bytes):
    """Why these bytes are not the publication-hold gate, or ``None``.

    Read as structure, not searched as text. Round six looked for the job
    name, the step name and the word ``schedule:`` anywhere in the file, and
    the sixth independent review satisfied all three without a gate existing:
    it replaced the decision command with ``echo disconnected``, and supplied
    a workflow whose only occurrence of the three strings was one comment.

    A comment is not wiring and a label is not an invocation. The questions
    asked here are about blocks the runner would act on, through
    `scripts.workflow_shape` -- standard library only, because the watchdog
    has to answer when dependency installation is what has broken.

    Round seven then asked whether the gate step's command *contained*
    ``scripts.publication_hold`` and ``decide``. The seventh review answered
    that with ``echo python3 -m scripts.publication_hold decide``: the text
    was all there and nothing decided anything. Containment is no longer the
    question; `_hold_invocation_fault` matches the reviewed invocation token
    for token and refuses every command it does not recognize.
    """
    if not payload:
        return ("is empty, so it declares no gate at all; empty bytes hash "
                "to a digest like any others and prove nothing")
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return "is not UTF-8 text, so it is not a workflow definition"

    if "jobs" not in _wf_top(text):
        return "declares no jobs, so nothing in it can have decided anything"
    if not _wf_block(text, "on", "schedule"):
        return ("declares no scheduled trigger, so it cannot be the workflow "
                "that runs the monthly gate unprompted")
    declared = _wf_jobs(text)
    gate_ids = [job for job, name in declared.items() if name == HOLD_JOB]
    if not gate_ids:
        return (f"declares no job named {HOLD_JOB!r}, so it is not the "
                "workflow that took this decision")
    for job_id in gate_ids:
        entries = _wf_steps(text, job_id)
        gate_steps = [item for item in entries
                      if item.get("name") == HOLD_STEP]
        if not gate_steps:
            continue
        faults = []
        for item in gate_steps:
            fault = _hold_invocation_fault(item.get("run") or "")
            if fault is None:
                return None
            faults.append(fault)
        return (f"the {HOLD_STEP!r} step of job {job_id!r} " + faults[0])
    return (f"has no step named {HOLD_STEP!r} inside a {HOLD_JOB!r} job, so "
            "the decision this receipt reports has no author")


#: A 40-character hex string is a commit. Anything else -- a branch, a tag,
#: HEAD -- names something that can point somewhere else tomorrow.
_COMMIT = re.compile(r"\A[0-9a-f]{40}\Z")


def _is_mutable_ref(ref) -> bool:
    """Whether this revision string can point somewhere else later."""
    return not (isinstance(ref, str) and _COMMIT.match(ref))


def _select_hold_job(run: RunEvidence) -> None:
    """Pick the job that took the hold decision, by exact name.

    Called once the jobs listing has been walked. A run may contain many jobs
    and any of them may declare a step called ``HOLD_STEP``; the gate decision
    belongs to the job named exactly ``HOLD_JOB``, and to exactly one of them.
    Anything else is ambiguous evidence, and ambiguous evidence is refused
    rather than resolved: the review renamed the emitting job to "Different
    job" and the watchdog went on reporting ``PUBLICATION_HELD`` with no
    alert, because the step name was all it looked at.
    """
    # Count by name first. A job named for the gate that declares no gate
    # step is still a job claiming the gate's authority, and it has to be
    # counted before the step filter removes it from view.
    if len(run.named_hold_jobs) > 1:
        run.hold_problems.append(
            f"run {run.id}: {len(run.named_hold_jobs)} jobs are named "
            f"{HOLD_JOB!r} (ids "
            + ", ".join(str(j["id"]) for j in run.named_hold_jobs)
            + ", declaring "
            + ", ".join(str(j["hold_step_count"]) for j in run.named_hold_jobs)
            + f" steps named {HOLD_STEP!r} respectively). One decision needs "
            "one job: which of them took it cannot be established, and a "
            "second job wearing the gate's name is not resolved by ignoring "
            "the one without the step.")
        return
    for job in run.named_hold_jobs:
        # Positive revision evidence. An ABSENT job SHA is not agreement with
        # the run's: it is no evidence at all, and the review removed exactly
        # that field and got a clean hold, because the comparison only fired
        # when both sides were present and differed.
        if not job.get("head_sha"):
            run.hold_problems.append(
                f"run {run.id}: the {HOLD_JOB!r} job records no head_sha, so "
                "there is no evidence which revision took the decision. An "
                "absent revision is not a matching revision.")
            return
        # No exemption for absent identifiers. Round four reasoned that
        # GitHub always sends these, so an alert invented from an unsent
        # field would cry wolf. The fifth independent review removed each of
        # them in turn and got a clean hold every time, and it is right:
        # "GitHub always sends it" is an assumption about the source, and
        # this watchdog exists precisely to not depend on assumptions about
        # the source. A field this evidence rests on is either present and
        # matching, or the evidence does not establish the hold.
        if job.get("run_id") is None:
            run.hold_problems.append(
                f"run {run.id}: the {HOLD_JOB!r} job records no run_id, so "
                "nothing ties this job to this run. Evidence that cannot say "
                "which execution produced it establishes nothing about this "
                "one.")
            return
        if job["run_id"] != run.id:
            run.hold_problems.append(
                f"run {run.id}: the {HOLD_JOB!r} job reports it belongs to "
                f"run {job['run_id']}, not to this one. A job's decision "
                "belongs to the run that produced it; evidence collected "
                "from one run and attributed to another establishes nothing.")
            return
        if run.attempt is None:
            run.hold_problems.append(
                f"run {run.id}: the run records no attempt number, so there "
                "is no evidence which execution of it this is. A re-run is a "
                "different execution.")
            return
        if job.get("run_attempt") is None:
            run.hold_problems.append(
                f"run {run.id}: the {HOLD_JOB!r} job records no run_attempt, "
                "so there is no evidence which attempt it belongs to.")
            return
        if job["run_attempt"] != run.attempt:
            run.hold_problems.append(
                f"run {run.id}: the {HOLD_JOB!r} job is from attempt "
                f"{job['run_attempt']}, and this run is attempt "
                f"{run.attempt}. A re-run is a different execution: the "
                "earlier attempt's gate says nothing about this one.")
            return
        if _is_mutable_ref(job["head_sha"]):
            # Refused before any lookup. `main` moves, so bytes fetched at it
            # answer what the workflow says now, not what it said when the
            # decision was taken -- and the review set both revision fields
            # to `main` and got a silent hold built on exactly that.
            run.hold_problems.append(
                f"run {run.id}: the {HOLD_JOB!r} job reports its revision as "
                f"{job['head_sha']!r}, which is a branch name and not a "
                "commit. A moving reference cannot fix what was decided.")
            return

    named = [j for j in run.hold_step_jobs if j["name"] == HOLD_JOB]
    if len(named) == 1:
        unfinished = [st for st in named[0].get("step_statuses") or []
                      if st != "completed"]
        if unfinished:
            # A conclusion on a step that has not finished is a contradiction,
            # not a decision. The review left the gate step `in_progress`
            # while reporting `success` and the watchdog accepted it: a step
            # still running has not yet decided anything, whatever it claims
            # about how it will turn out.
            run.hold_problems.append(
                f"run {run.id}: the {HOLD_STEP!r} step reports "
                f"{named[0]['step_conclusion']!r} while its status is "
                + ", ".join(repr(st) for st in unfinished)
                + ". A step that has not completed has not decided; a "
                  "conclusion on an unfinished step is a contradiction.")
            return
        run.hold_job_name = named[0]["name"]
        run.hold_job_id = named[0]["id"]
        run.hold_step_conclusion = named[0]["step_conclusion"]
        run.hold_job_conclusion = named[0]["job_conclusion"]
        run.hold_job_status = named[0]["job_status"]
        run.hold_job_head_sha = named[0]["job_head_sha"]
        run.hold_step_count = named[0]["step_count"]
        if run.hold_step_count != 1:
            run.hold_problems.append(
                f"run {run.id}: {HOLD_JOB!r} declares {run.hold_step_count} "
                f"steps named {HOLD_STEP!r}, concluding "
                + ", ".join(repr(c) for c in named[0]["step_conclusions"])
                + ". One decision needs one step: contradictory steps of the "
                "same name are refused rather than resolved, because reading "
                "them by name keeps only the last.")
        return
    # Leave hold_step_conclusion None so the receipt check refuses, and say
    # why in terms the operator can act on.
    if not run.hold_step_jobs:
        return
    if not named:
        run.hold_problems.append(
            f"run {run.id}: {HOLD_STEP!r} was declared by "
            + ", ".join(repr(j["name"]) for j in run.hold_step_jobs)
            + f", and by no job named {HOLD_JOB!r}. The gate decision belongs "
            "to that job; a step of the same name in another job decides "
            "nothing about the hold.")
        return
    run.hold_problems.append(
        f"run {run.id}: {len(named)} jobs are named {HOLD_JOB!r} and each "
        f"declares {HOLD_STEP!r}. Which one decided is ambiguous, and an "
        "ambiguous hold decision is refused rather than resolved.")


def _release_pr_matches(pr: dict, period: str) -> bool:
    title_ok = pr.get("title") == f"DMI Release: {period} (not deployed)"
    branch_ok = bool(re.fullmatch(rf"release/{period}(-[\w.-]+)?",
                                  (pr.get("head") or {}).get("ref", "")))
    labels = {label.get("name") for label in pr.get("labels") or []}
    base_ok = (pr.get("base") or {}).get("ref") == DEFAULT_BRANCH
    return title_ok and branch_ok and base_ok and RELEASE_LABELS <= labels


def _run_details(gh: GitHubClient, run: RunEvidence) -> None:
    jobs = gh.get(f"/actions/runs/{run.id}/jobs", {"per_page": 100}).get("jobs")
    if not isinstance(jobs, list):
        raise WatchdogError(f"run {run.id}: jobs listing is malformed")
    for job in jobs:
        steps = job.get("steps") or []
        # Count the gate step before collapsing the steps into a mapping. A
        # dict keeps only the last step of a given name, so a job declaring
        # the gate twice with conflicting conclusions reads as whichever came
        # last: the independent review inserted a second, skipped gate step
        # and the watchdog reported a clean hold.
        hold_steps = [st for st in steps if st.get("name") == HOLD_STEP]
        by_name = {s.get("name"): s.get("conclusion") for s in steps}
        if job.get("name") == HOLD_JOB:
            # Every job bearing the gate's name, recorded BEFORE anything is
            # filtered by step. The collection below keeps only jobs that
            # declare the gate step, so a second job named 'Publication hold'
            # with no steps at all was invisible: the fourth independent
            # review added exactly that and the watchdog reported a clean
            # hold. Two jobs claiming to be the gate is ambiguous evidence
            # whether or not the impostor declares the step.
            run.named_hold_jobs.append(
                {"id": job.get("id"), "status": job.get("status"),
                 "conclusion": job.get("conclusion"),
                 "head_sha": job.get("head_sha"),
                 "run_id": job.get("run_id"),
                 "run_attempt": job.get("run_attempt"),
                 "hold_step_count": len(hold_steps)})
        if FETCH_STEP in by_name:
            run.data_source = {"skipped": "fixture", None: None}.get(by_name[FETCH_STEP], "live")
        if by_name.get(CREATE_PR_STEP) == "success":
            run.opened_pr = True
        if hold_steps:
            run.hold_step_jobs.append(
                {"name": job.get("name"), "id": job.get("id"),
                 "step_conclusion": by_name[HOLD_STEP],
                 "step_conclusions": [st.get("conclusion") for st in hold_steps],
                 "step_statuses": [st.get("status") for st in hold_steps],
                 "step_count": len(hold_steps),
                 "job_conclusion": job.get("conclusion"),
                 "job_status": job.get("status"),
                 "job_head_sha": job.get("head_sha")})
        if job.get("conclusion") == "failure" and run.failed_job is None:
            run.failed_job = job.get("name")
            run.failed_job_id = job.get("id")
            for i, step in enumerate(steps):
                if step.get("conclusion") == "failure":
                    run.failed_step = step.get("name")
                    run.steps_before_failure_succeeded = all(
                        s.get("conclusion") == "success" for s in steps[:i])
                    break
    _select_hold_job(run)


def gather(gh: GitHubClient, as_of: datetime) -> Evidence:
    period = expected_period(as_of)
    ev = Evidence(period=period, as_of=as_of)
    start = cycle_start(as_of)

    workflow = gh.get(f"/actions/workflows/{WORKFLOW_PATH.rsplit('/', 1)[-1]}")
    if workflow.get("path") != WORKFLOW_PATH:
        raise WatchdogError(f"workflow lookup returned {workflow.get('path')!r}, "
                            f"not {WORKFLOW_PATH}")
    ev.workflow_url = workflow.get("html_url", "")

    runs = gh.pages(f"/actions/workflows/{workflow['id']}/runs",
                    {"created": f">={start:%Y-%m-%d}"}, key="workflow_runs")
    for raw in sorted(runs, key=lambda r: r["created_at"]):
        created = _ts(raw["created_at"])
        if created < start or created > as_of:
            continue
        run = RunEvidence(
            id=raw["id"], url=raw.get("html_url", ""), event=raw.get("event", ""),
            status=raw.get("status", ""), conclusion=raw.get("conclusion"),
            created_at=created, branch=raw.get("head_branch") or "",
            # Kept absent when absent. Defaulting to 1 manufactured the
            # evidence the comparison then relied on: the fifth review
            # removed run_attempt from the run and the watchdog compared the
            # job's attempt against an invented 1 and agreed with itself.
            attempt=(int(raw["run_attempt"])
                     if raw.get("run_attempt") is not None else None),
            path=raw.get("path") or "", head_sha=raw.get("head_sha") or "")
        if run.event == "schedule" and created >= scheduled_at(as_of) - timedelta(hours=12):
            ev.scheduled_runs.append(run)
        elif run.event == "workflow_dispatch":
            ev.manual_runs.append(run)
        else:
            continue
        if run.status == "completed":
            _run_details(gh, run)

    # Newest first; a release PR for the period cannot predate the cycle.
    pulls = gh.pages("/pulls", {"state": "all", "sort": "created", "direction": "desc",
                                "base": DEFAULT_BRANCH},
                     stop=lambda pr: _ts(pr["created_at"]) < start)
    for raw in pulls:
        if not _release_pr_matches(raw, period) or _ts(raw["created_at"]) > as_of:
            continue
        merged_at = _ts(raw.get("merged_at"))
        closed_at = _ts(raw.get("closed_at"))
        # Replay the PR's state at as_of.
        if merged_at and merged_at > as_of:
            merged_at, state = None, "open"
        elif closed_at and closed_at > as_of:
            state = "open"
        else:
            state = raw.get("state", "")
        pr = PREvidence(number=raw["number"], url=raw.get("html_url", ""),
                        title=raw["title"], state=state, merged_at=merged_at,
                        created_at=_ts(raw["created_at"]), branch=raw["head"]["ref"])
        if pr.merged or pr.state == "open":
            ev.release_prs.append(pr)
        else:
            ev.closed_unmerged_prs.append(pr)

    manifest = gh.file_on_main(MANIFEST_PATH)
    if manifest is None:
        raise WatchdogError(f"{MANIFEST_PATH} not found on {DEFAULT_BRANCH}")
    try:
        ev.manifest_ids = {r["release_id"] for r in manifest["releases"]}
    except (KeyError, TypeError) as exc:
        raise WatchdogError(f"{MANIFEST_PATH} on {DEFAULT_BRANCH} has no releases list") from exc
    ev.manifest_found = True

    registry = gh.file_on_main(REGISTRY_RELATIVE_PATH.as_posix())
    entries, problems = check_registry(registry) if registry is not None else ({}, [])
    ev.registry_entry = entries.get(period)
    ev.registry_problems = problems
    if ev.registry_entry is not None and period in ev.manifest_ids:
        ev.registry_problems = problems + [
            f"{period} is listed as unavailable but is published"]

    # The receipts are read before the lookup, because the revision a receipt
    # names is the revision its own policy digest and gate have to be verified
    # at. Reading them afterwards left the lookup with only the run's recorded
    # commit to go on.
    for run in ev.scheduled_runs:
        if run.status == "completed" and run.hold_step_conclusion is not None:
            _read_hold_log(gh, run)

    # The policy and the workflow as they were AT THE REVISION THAT DECIDED,
    # never as they are on main now. A run records the commit it ran; that is
    # the only revision whose bytes can be compared with its receipt. With no
    # such run there is nothing to pin to, and the absence is reported rather
    # than papered over by falling back to the branch.
    # The commit the run itself recorded, and never a branch. The receipt's
    # own revision is required separately, and checked for being a commit;
    # sourcing the lookup from the receipt instead would make the existing
    # ref-versus-run check compare this function with its own choice, and
    # would answer a question the run's recorded commit already settles.
    deciding = next((r.head_sha for r in ev.scheduled_runs
                     if r.head_sha and not _is_mutable_ref(r.head_sha)
                     and r.hold_step_conclusion is not None),
                    None) or next(
                        (r.head_sha for r in ev.scheduled_runs
                         if r.head_sha and not _is_mutable_ref(r.head_sha)),
                        None)
    ev.hold_policy_ref = deciding
    if deciding is None:
        ev.hold_policy_problem = (
            "no scheduled run records a revision, so there is no immutable "
            f"commit at which to read {HOLD_POLICY_PATH.as_posix()}. Reading "
            f"it from {DEFAULT_BRANCH} would answer what the policy says now, "
            "not what it said when a decision was taken.")
        policy_bytes = None
    else:
        try:
            policy_bytes = gh.raw_file_at(HOLD_POLICY_PATH.as_posix(), deciding)
        except WatchdogError as exc:
            policy_bytes = None
            ev.hold_policy_problem = str(exc)
        if policy_bytes is None and ev.hold_policy_problem is None:  # noqa: E501
            ev.hold_policy_problem = (
                f"{HOLD_POLICY_PATH.as_posix()} is absent at {deciding[:12]}, "
                "the revision the run recorded")
    if policy_bytes is not None:
        ev.hold_policy_digest = hashlib.sha256(policy_bytes).hexdigest()
        try:
            workflow_bytes = gh.raw_file_at(WORKFLOW_PATH, deciding)
        except WatchdogError as exc:
            workflow_bytes = None
            ev.hold_workflow_problem = str(exc)
        if workflow_bytes is None:
            if ev.hold_workflow_problem is None:
                ev.hold_workflow_problem = (
                    f"{WORKFLOW_PATH} is absent at {deciding[:12]}, the "
                    "revision the run recorded, so the gate that produced "
                    "the receipt cannot be read")
        else:
            # A digest proves the bytes were fetched, not that they are the
            # gate. The review served empty bytes, and then an unrelated
            # workflow, and both produced a clean hold: the code computed a
            # digest and only ever asked whether one existed. So the content
            # is checked for the wiring the decision rests on, and the digest
            # is recorded only when it describes the actual gate.
            fault = _hold_workflow_fault(workflow_bytes)
            if fault is not None:
                ev.hold_workflow_problem = (
                    f"{WORKFLOW_PATH} at {deciding[:12]}, the revision the "
                    f"run recorded, {fault}")
            else:
                ev.hold_workflow_digest = hashlib.sha256(
                    workflow_bytes).hexdigest()

    for run in ev.scheduled_runs:
        if run.status != "completed":
            continue
        check_hold_receipt(run, ev)

    if ev.approved_unavailable:
        for run in ev.scheduled_runs:
            if _failed_at_fetch(run):
                _read_fetch_log(gh, run, ev)
    return ev


def _ref_is(value, branch: str) -> bool:
    """Whether a recorded ref names ``branch``.

    GitHub writes a ref as ``main`` in one place and ``refs/heads/main`` in
    another, so a bare string comparison would reject a correct receipt. It
    must still reject a different branch, a tag of the same name, and a blank.
    """
    if not value:
        return False
    text = str(value)
    return text in (branch, f"refs/heads/{branch}")


def check_hold_receipt(run: RunEvidence, ev: Evidence) -> None:
    """Decide whether this run proves the cycle was held, and say why not.

    Every requirement here is a piece of positive evidence. The point is that
    the current policy, on its own, proves nothing about a past run: a hold
    declared today must not retrospectively excuse last month's missing
    release. So a held classification is reached only from what the run itself
    recorded.

    Required, all of them:

    1. the run was started by the schedule — a manual run is not the cycle;
    2. it ran on the default branch — a dispatch against another ref decides
       nothing about the reviewed pipeline;
    3. the gate step is present and concluded ``success`` — an attempt that
       reached the gate and finished it;
    4. its job log carries exactly one receipt line;
    5. the receipt names this cycle's reference period;
    6. it names this run — not a stale marker copied from another;
    7. it names this run's current attempt — not an earlier one;
    8. it records ``status=complete``;
    9. its policy digest equals ``policy/publication_hold.json`` on the
       default branch — the gate was reading the reviewed document;
    10. the run opened no release PR;
    11. it records that ``prepare_release`` was held — not some other action.
        Every held action gets a receipt and they all look alike, so without
        this a ``deploy_production`` receipt in the same log would excuse a
        scheduled run that prepared nothing;
    12. it records a request from the schedule, matching the run's own event;
    13. it was written by ``monthly_dmi.yml`` on the default branch — a
        receipt from another workflow, or from a gate on another ref, is
        evidence about that one;
    14. its ``ref`` names the branch the run is recorded against.

    Anything missing leaves ``run.hold_problems`` non-empty, and the run is
    then classified by the ordinary rules: a successful scheduled run with no
    release PR and no verified receipt stays ``RUN_SUCCEEDED_NO_RELEASE_PR``,
    which is an alert. A successful run with no release PR proves nothing by
    itself, and never has.
    """
    problems = run.hold_problems
    if run.event != "schedule":
        problems.append(f"run {run.id} was started by {run.event!r}, not the "
                        "schedule; a manual run is not this cycle")
    if run.branch != DEFAULT_BRANCH:
        problems.append(f"run {run.id} ran on branch {run.branch!r}, not "
                        f"{DEFAULT_BRANCH!r}")
    # The run must be this workflow, at a revision the job agrees with. Both
    # come from GitHub on every run; neither was being read.
    if run.path != WORKFLOW_PATH:
        problems.append(f"run {run.id} was started from {run.path!r}, not "
                        f"{WORKFLOW_PATH}. The comparison is exact: a copy "
                        "such as a '.backup' is a different workflow, and a "
                        "hold it reports is a hold on that copy")
    if not run.head_sha:
        problems.append(f"run {run.id}: GitHub recorded no head revision for "
                        "it, so the receipt cannot be bound to the code that "
                        "ran")
    if run.hold_step_conclusion is None:
        problems.append(f"run {run.id} has no {HOLD_STEP!r} step, so no hold "
                        "decision was taken in it")
        return
    if run.hold_step_conclusion != "success":
        problems.append(f"run {run.id}: {HOLD_STEP!r} concluded "
                        f"{run.hold_step_conclusion!r}, so the hold decision "
                        "did not complete")
        return
    # One successful completed gate JOB, as well as one successful step. A
    # cancelled job can carry a step that had already concluded 'success';
    # the step says the decision was reached, the job says whether it stood.
    if run.hold_job_status != "completed":
        problems.append(f"run {run.id}: {HOLD_JOB!r} is recorded as "
                        f"{run.hold_job_status!r}, not 'completed'; an "
                        "unfinished gate job is not evidence that the gate held")
        return
    if run.hold_job_conclusion != "success":
        problems.append(f"run {run.id}: {HOLD_JOB!r} concluded "
                        f"{run.hold_job_conclusion!r}, not 'success'. A "
                        "cancelled or failed gate job leaves the cycle "
                        "undecided, whatever its steps had reached")
        return
    if run.hold_job_head_sha and run.head_sha and \
            run.hold_job_head_sha != run.head_sha:
        problems.append(f"run {run.id}: {HOLD_JOB!r} reports revision "
                        f"{run.hold_job_head_sha!r} while the run is recorded "
                        f"against {run.head_sha!r}. A gate decision taken on "
                        "one revision is not evidence about another")
        return
    if run.hold_receipt is None:
        problems.append(f"run {run.id}: the gate step succeeded but its job log "
                        "carries no publication-hold receipt")
        return

    receipt = run.hold_receipt
    if receipt.get("period") != ev.period:
        problems.append(f"run {run.id}: the receipt names period "
                        f"{receipt.get('period')!r}, not {ev.period!r}")
    if receipt.get("run") != str(run.id):
        problems.append(f"run {run.id}: the receipt names run "
                        f"{receipt.get('run')!r}; a marker from another run is "
                        "not evidence about this one")
    if receipt.get("attempt") != str(run.attempt):
        problems.append(f"run {run.id}: the receipt names attempt "
                        f"{receipt.get('attempt')!r}, but attempt "
                        f"{run.attempt} is the one recorded; a marker from an "
                        "earlier attempt is stale")
    if receipt.get("status") != "complete":
        problems.append(f"run {run.id}: the receipt records status "
                        f"{receipt.get('status')!r}, not 'complete'")
    if receipt.get("action") != HELD_CYCLE_ACTION:
        problems.append(f"run {run.id}: the receipt records that "
                        f"{receipt.get('action')!r} was held, not "
                        f"{HELD_CYCLE_ACTION!r}. A receipt for another action "
                        "is evidence about that action, not about whether "
                        "this cycle's release preparation was held")
    if receipt.get("requested_by") != HELD_CYCLE_REQUESTER:
        problems.append(f"run {run.id}: the receipt records a request from "
                        f"{receipt.get('requested_by')!r}, not "
                        f"{HELD_CYCLE_REQUESTER!r}; a receipt written for "
                        "somebody else's request is not evidence about the "
                        "scheduled cycle")
    workflow_ref = str(receipt.get("workflow") or "")
    parsed = parse_workflow_ref(workflow_ref)
    if parsed is None:
        problems.append(f"run {run.id}: the receipt names workflow "
                        f"{workflow_ref!r}, which is not of the form "
                        "owner/repo/.github/workflows/file.yml@ref; an "
                        "unparseable identity cannot be compared")
    else:
        repository, path, ref = parsed
        if repository != REPOSITORY:
            problems.append(f"run {run.id}: the receipt was written in "
                            f"{repository!r}, not {REPOSITORY!r}; a receipt "
                            "from another repository decides nothing here")
        if path != WORKFLOW_PATH:
            problems.append(f"run {run.id}: the receipt was written by "
                            f"{path!r}, which is not {WORKFLOW_PATH}. The "
                            "comparison is exact: a path that merely contains "
                            "it, such as a '.backup' copy, is a different "
                            "workflow and decides nothing about this one")
        if not _ref_is(ref, DEFAULT_BRANCH):
            problems.append(f"run {run.id}: the receipt names workflow "
                            f"revision {workflow_ref!r}, which is not on "
                            f"{DEFAULT_BRANCH!r}; a gate on another ref is "
                            "not reviewed code")
    # The immutable commit, bound to the job that decided. Without it the
    # receipt says which workflow file on which branch and never which bytes,
    # so there is nothing to fetch the gate and the policy at.
    revision = receipt.get("revision")
    if not revision:
        problems.append(
            f"run {run.id}: the receipt (version "
            f"{receipt.get('receipt_version', 'unknown')}) records no "
            "immutable revision. A branch ref names a file, not the bytes "
            "that decided, so there is nothing to verify the gate against")
    elif _is_mutable_ref(revision):
        problems.append(f"run {run.id}: the receipt names revision "
                        f"{revision!r}, which is not a commit. A moving "
                        "reference cannot fix what was decided")
    else:
        # One commit, named the same way by all four. Round six checked that
        # the receipt's revision was SHAPED like a commit and never that it
        # was THIS one, so the sixth review set the receipt to a different
        # valid commit while the run, the job and the lookup all agreed on
        # another, and the watchdog held without an alert. A receipt is
        # evidence about the decision it was written by; pointing at other
        # bytes makes it evidence about something else.
        elsewhere = {
            "the run": run.head_sha,
            "its job": run.hold_job_head_sha,
            "the gate and policy lookup": ev.hold_policy_ref,
        }
        disagreeing = sorted(
            (name, value) for name, value in elsewhere.items()
            if value and value != revision)
        if disagreeing:
            detail = "; ".join(f"{name} {value[:12]}"
                               for name, value in disagreeing)
            problems.append(
                f"run {run.id}: the receipt names revision "
                f"{revision[:12]}, but {detail}. The receipt, the run, its "
                "job and the bytes read must be one commit, or the receipt "
                "is evidence about a decision other than this one")

    if run.hold_job_name != HOLD_JOB:
        problems.append(f"run {run.id}: the hold decision is attributed to "
                        f"job {run.hold_job_name!r}, not {HOLD_JOB!r}")
    if not _ref_is(receipt.get("ref"), run.branch):
        problems.append(f"run {run.id}: the receipt names ref "
                        f"{receipt.get('ref')!r}, but the run is recorded "
                        f"against {run.branch!r}. A receipt that does not "
                        "match the revision the run used is not evidence "
                        "about it")
    # Against the bytes at the revision that decided, not at the branch tip.
    if ev.hold_policy_digest is None:
        problems.append("the reviewed hold policy could not be read at the "
                        "revision the run recorded"
                        + (f" ({ev.hold_policy_problem})"
                           if ev.hold_policy_problem else "")
                        + ", so no receipt can be trusted")
    elif receipt.get("policy_digest") != ev.hold_policy_digest:
        problems.append(f"run {run.id}: the receipt was written against policy "
                        f"digest {receipt.get('policy_digest')!r}, but "
                        f"{HOLD_POLICY_PATH.as_posix()} at "
                        f"{(ev.hold_policy_ref or '')[:12]} hashes to "
                        f"{ev.hold_policy_digest!r}")
    if ev.hold_workflow_digest is None:
        problems.append("the gate workflow could not be read at the revision "
                        "the run recorded"
                        + (f" ({ev.hold_workflow_problem})"
                           if ev.hold_workflow_problem else "")
                        + ", so it cannot be established that the receipt "
                        "came from the reviewed gate")
    if ev.hold_policy_ref and run.head_sha and ev.hold_policy_ref != run.head_sha:
        problems.append(f"run {run.id}: the policy and workflow were read at "
                        f"{ev.hold_policy_ref[:12]}, but this run ran "
                        f"{run.head_sha[:12]}. A decision is governed by the "
                        "bytes of its own revision, not another run's")
    if run.opened_pr:
        problems.append(f"run {run.id} reports that {CREATE_PR_STEP!r} "
                        "succeeded, which a held cycle must never do")


def _read_hold_log(gh: GitHubClient, run: RunEvidence) -> None:
    """Pull the one receipt line out of the gate job's log."""
    if run.hold_job_id is None:
        run.hold_problems.append(
            f"run {run.id}: the gate job has no id, so its log could not be read")
        return
    try:
        log = gh.job_log(run.hold_job_id)
    except WatchdogError as exc:
        run.hold_problems.append(
            f"run {run.id}: the gate job log could not be read ({exc}), so the "
            "hold decision is unverified")
        return
    receipts = []
    for line in _step_output_lines(log):
        parsed = parse_receipt(line)
        if parsed is not None and parsed not in receipts:
            receipts.append(parsed)
    if not receipts:
        return
    if len(receipts) > 1:
        run.hold_problems.append(
            f"run {run.id}: the gate job log carries {len(receipts)} different "
            "publication-hold receipts; which one describes this run is not "
            "determined")
        return
    run.hold_receipt = receipts[0]


def _failed_at_fetch(run: RunEvidence) -> bool:
    return (run.conclusion == "failure" and run.failed_step == FETCH_STEP
            and run.steps_before_failure_succeeded)


def _read_fetch_log(gh: GitHubClient, run: RunEvidence, ev: Evidence) -> None:
    """Look for the documented limitation in the failed job's log.

    A log that cannot be read leaves the failure unexplained, so it is
    reported for investigation; it is never taken as confirmation.
    """
    if run.failed_job_id is None:
        run.source_evidence = "the failed job has no id, so its log could not be read"
        return
    try:
        log = gh.job_log(run.failed_job_id)
    except WatchdogError as exc:
        run.source_evidence = f"the job log could not be read ({exc})"
        return
    run.source_explained, run.source_evidence = source_failure_evidence(
        log, ev.period, ev.registry_entry)


# --------------------------------------------------------------------------
# Job-log evidence
# --------------------------------------------------------------------------

_STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z ?")
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_MONTHS = ("January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December")


def base_month(period: str) -> str:
    """The 12-month CPI base month of a reference period."""
    return release_id_for(month_index(period) - 12)


def _clean_log(log_text: str) -> list:
    """Log lines with timestamps and ANSI escapes removed."""
    return [_ANSI.sub("", _STAMP.sub("", line)) for line in log_text.splitlines()]


def _step_output_lines(log_text: str) -> list:
    """Only the lines a step PRINTED, never the script it was given.

    Each step opens with ``##[group]Run <script>`` and closes the echo of its
    own script with ``##[endgroup]``. A line inside that block is text somebody
    wrote into the workflow; a line after it is something the step produced. A
    publication-hold receipt is only evidence if the gate printed it, so a
    receipt pasted into a workflow script is deliberately not read here.
    """
    out, in_script = [], False
    for line in _clean_log(log_text):
        if line.startswith("##[group]Run "):
            in_script = True
            continue
        if line == "##[endgroup]":
            in_script = False
            continue
        if not in_script:
            out.append(line)
    return out


def _fetch_output(log_text: str, period: str) -> Optional[list]:
    """Output lines of the fetch step for ``period``, or None if not found once.

    Each step in a job log opens with ``##[group]Run <first script line>``,
    lists its script until ``##[endgroup]``, then prints its output.
    """
    lines = _clean_log(log_text)
    sections, current = [], None
    for line in lines:
        if line.startswith("##[group]Run "):
            current = [line]
            sections.append(current)
        elif current is not None:
            current.append(line)
    found = []
    for section in sections:
        try:
            end = section.index("##[endgroup]")
        except ValueError:
            continue
        script = "\n".join(section[:end])
        if FETCH_COMMAND in script and f'"{period}"' in script:
            found.append(section[end + 1:])
    return found[0] if len(found) == 1 else None


def source_failure_evidence(log_text: str, period: str, entry: dict) -> tuple:
    """``(explained, evidence)`` for a fetch failure in an approved period.

    Explained only if the log shows all of: the fetch ran for ``period``,
    both BLS requests completed and validation ran; no traceback; the
    single acquisition error for ``period``, whose only problem is that
    CPI has no observations for the 12-month base month; exit code 1. The
    approved registry entry must name that base month too. Anything else,
    such as a BLS authentication error, a network failure, a timeout or
    any other exception, is not explained.

    Python buffers stdout but not stderr in Actions, so the order of the
    two streams in the log is not relied on. The error and its problem
    list come from one write and stay together.
    """
    base = base_month(period)
    output = _fetch_output(log_text, period)
    if output is None:
        return False, f"the log has no single '{FETCH_STEP}' section for {period}"
    text = "\n".join(output)
    if "Traceback (most recent call last)" in text:
        return False, "the step raised an exception (traceback in the log)"
    required = (
        (f"BLS acquisition for reference period {period}", "the fetch did not start for the period"),
        (f"12-month CPI base month: {base}", f"the fetch did not report {base} as the base month"),
        ("[3/3] Validating required observations...", "the BLS requests did not complete"),
        ("##[error]Process completed with exit code 1.", "the step did not exit with code 1"),
    )
    for needle, problem in required:
        if needle not in text:
            return False, f"{problem} (log lacks '{needle}')"
    header = f"ERROR: BLS data cannot support DMI reference period {period}; nothing was staged."
    starts = [i for i, line in enumerate(output) if line == header]
    if len(starts) != 1:
        return False, "the log does not contain exactly one acquisition error for the period"
    problems = []
    for line in output[starts[0] + 1:]:
        if not line.startswith("  - "):
            break
        problems.append(line[4:])
    expected = [f"CPI has no observations for {base} (12-month CPI base month)."]
    if problems != expected:
        return False, f"the acquisition error lists {problems}, not only {expected}"
    named = (base, f"{_MONTHS[int(base[5:]) - 1]} {base[:4]}")
    entry_text = f"{entry.get('reason', '')} {entry.get('detail', '')}"
    if not any(n in entry_text for n in named):
        return False, f"the registry entry for {period} does not name {base} as the missing data"
    return True, (f"the job log shows the fetch completed and stopped only because CPI has no "
                  f"observations for {base}, the 12-month base month, which the registry "
                  f"entry ({entry.get('approved_in')}) documents as unavailable")


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------

@dataclass
class Verdict:
    classification: str
    reason: str
    run: Optional[RunEvidence] = None
    pr: Optional[PREvidence] = None
    notes: list = field(default_factory=list)

    @property
    def alert(self) -> bool:
        return self.classification in ALERTS

    def fingerprint(self, period: str) -> str:
        parts = [period, self.classification]
        if self.run:
            parts.append(f"run={self.run.id}:{self.run.conclusion or self.run.status}")
        if self.pr:
            parts.append(f"pr={self.pr.number}")
        return ":".join(parts)


def _expected_source_failure(run: RunEvidence, ev: Evidence) -> bool:
    """A failure the approved exception is shown to explain.

    The period must have a valid registry entry; the run must have got
    through every earlier step and failed at the live CPI fetch; and the
    job log must show the documented limitation as the only cause (see
    ``source_failure_evidence``). Failing at the right step is not enough.
    """
    return ev.approved_unavailable and _failed_at_fetch(run) and run.source_explained


def classify(ev: Evidence) -> Verdict:
    p = ev.period
    if ev.as_of < scheduled_at(ev.as_of) + GRACE:
        return Verdict(NOT_YET_DUE, f"the check for {p} starts at "
                       f"{scheduled_at(ev.as_of) + GRACE:%Y-%m-%d %H:%M} UTC")

    run = ev.scheduled_runs[-1] if ev.scheduled_runs else None
    merged = next((pr for pr in ev.release_prs if pr.merged), None)
    open_pr = next((pr for pr in ev.release_prs if pr.state == "open"), None)
    notes = []
    if ev.registry_problems:
        notes.append("registry problems: " + "; ".join(ev.registry_problems))
    if ev.closed_unmerged_prs:
        notes.append("closed without merging (not a release): "
                     + ", ".join(f"#{pr.number}" for pr in ev.closed_unmerged_prs))

    if p in ev.manifest_ids:
        if merged is None:
            notes.append(f"no merged release PR for {p} was found; the manifest entry "
                         "is the evidence")
        verdict = Verdict(RELEASE_MERGED, f"{p} is in {MANIFEST_PATH} on {DEFAULT_BRANCH}. "
                          "Merging does not deploy; check deploy_production.yml for the "
                          "production deployment.", run, merged, notes)
    elif merged is not None:
        return Verdict(MERGED_BUT_NOT_IN_MANIFEST, f"PR #{merged.number} was merged but "
                       f"{MANIFEST_PATH} on {DEFAULT_BRANCH} has no {p} entry", run, merged, notes)
    elif open_pr is not None:
        verdict = Verdict(RELEASE_PR_PENDING_REVIEW, f"PR #{open_pr.number} is awaiting "
                          "review; release_gate_reminder.yml follows it up", run, open_pr, notes)
    else:
        verdict = None

    held_run = next((r for r in ev.scheduled_runs if r.held), None)
    if held_run is not None:
        notes.append(
            f"publication hold receipt: period={held_run.hold_receipt['period']} "
            f"action={held_run.hold_receipt['action']} "
            f"requested_by={held_run.hold_receipt['requested_by']} "
            f"attempt={held_run.hold_receipt['attempt']} "
            f"policy_digest={held_run.hold_receipt['policy_digest'][:16]}…")
    for other in ev.scheduled_runs:
        if other.hold_problems:
            notes.append("publication hold not verified for run "
                         f"{other.id}: " + "; ".join(other.hold_problems))

    if held_run is not None and (p in ev.manifest_ids or ev.release_prs):
        # The hold denied preparing a release and one exists anyway. The hold
        # must never hide that, so this outranks every quieter verdict,
        # including RELEASE_MERGED and RELEASE_PR_PENDING_REVIEW.
        where = []
        if p in ev.manifest_ids:
            where.append(f"{p} is published in {MANIFEST_PATH} on {DEFAULT_BRANCH}")
        where += [pr.describe() for pr in ev.release_prs]
        return Verdict(
            UNEXPECTED_RELEASE_DURING_HOLD,
            f"run {held_run.id} recorded a completed publication hold for {p}, "
            "and a release for it exists anyway: " + "; ".join(where)
            + ". Something outside the gated path produced it.",
            held_run, merged or open_pr, notes)

    if verdict is not None:
        # A release PR exists: preparation is done, by schedule or by hand.
        if run is None:
            return Verdict(SCHEDULED_TRIGGER_MISSING, f"{verdict.classification}: "
                           f"{verdict.reason}. But no scheduled run of {WORKFLOW_PATH} "
                           "started this cycle, so the scheduler is not shown to work.",
                           None, verdict.pr, notes)
        if run.conclusion != "success" and verdict.pr is not None:
            notes.append(f"scheduled run {run.id} ended {run.conclusion or run.status}; "
                         f"recovered by PR #{verdict.pr.number}")
        return verdict

    if run is None:
        reason = f"no scheduled run of {WORKFLOW_PATH} started this cycle"
        if ev.approved_unavailable:
            reason += (f". {p} is an approved unavailable period, but that explains a "
                       "missing release, not a missing schedule trigger")
        return Verdict(SCHEDULED_RUN_MISSING, reason, None, None, notes)

    if run.status != "completed":
        if ev.as_of - run.created_at > STALL_AFTER:
            return Verdict(SCHEDULED_RUN_STALLED, f"run {run.id} is still {run.status} "
                           f"after {ev.as_of - run.created_at}", run, None, notes)
        return Verdict(RUN_IN_PROGRESS, f"run {run.id} is {run.status}", run, None, notes)

    if run.conclusion == "success":
        if run.held:
            reason = (f"run {run.id} ran the {p} cycle and the publication hold "
                      f"denied preparing a release ({run.hold_receipt['action']} "
                      f"requested by {run.hold_receipt['requested_by']}). No "
                      "release branch, release PR or publishable artifact was "
                      "produced, and the run recorded a complete receipt for "
                      "this cycle and attempt.")
            held_notes = notes + [
                f"{p} is held, which is neither missing official data nor a "
                "new unavailable period. Nothing here licenses an entry in "
                f"{REGISTRY_RELATIVE_PATH.as_posix()}.",
                "Whether the month's source data were captured is not visible "
                "to this watchdog: capture happens privately, outside Actions. "
                "Treat its acquisition status as unverified here.",
            ]
            if ev.approved_unavailable:
                held_notes.append(
                    f"{p} is also an approved unavailable period "
                    f"({ev.registry_entry['approved_in']}). The hold and the "
                    "approved gap are separate facts; neither establishes the "
                    "other.")
            return Verdict(PUBLICATION_HELD, reason, run, None, held_notes)
        return Verdict(RUN_SUCCEEDED_NO_RELEASE_PR, f"run {run.id} succeeded but no open or "
                       f"merged release PR for {p} exists", run, None, notes)

    if _expected_source_failure(run, ev):
        return Verdict(APPROVED_SOURCE_UNAVAILABLE, f"{p} is an approved unavailable period "
                       f"({ev.registry_entry['approved_in']}): "
                       f"{ev.registry_entry['reason']}. Run {run.id} failed at "
                       f"'{FETCH_STEP}', and {run.source_evidence}.", run, None, notes)

    reason = f"run {run.id} ended {run.conclusion}"
    if run.failed_step or run.failed_job:
        reason += f" at job '{run.failed_job}', step '{run.failed_step or 'unknown'}'"
    if ev.approved_unavailable and run.source_evidence:
        reason += (f". {p} is an approved unavailable period, but the evidence does not "
                   f"link this failure to it: {run.source_evidence}. It needs investigation")
    elif ev.approved_unavailable:
        reason += (f". {p} is an approved unavailable period, but the record does not show "
                   f"the run reaching '{FETCH_STEP}' and failing there, so the approved "
                   "exception does not explain this failure")
    elif ev.registry_entry is not None:
        reason += (f". {p} has an entry in {REGISTRY_RELATIVE_PATH.as_posix()}, but the "
                   "registry is not valid, so it is not treated as an approved exception")
    else:
        reason += f". {p} has no approved exception in {REGISTRY_RELATIVE_PATH.as_posix()}"
    return Verdict(SCHEDULED_RUN_FAILED, reason, run, None, notes)


# --------------------------------------------------------------------------
# Issues
# --------------------------------------------------------------------------

def issue_marker(period: str) -> str:
    return f"<!-- dmi-watchdog:{period} -->"


def state_marker(fingerprint: str) -> str:
    return f"<!-- dmi-watchdog-state:{fingerprint} -->"


def issue_title(period: str) -> str:
    return f"[DMI Watchdog] {period} — release preparation requires attention"


def render(ev: Evidence, verdict: Verdict) -> str:
    lines = [
        f"**Expected reference period:** {ev.period}",
        f"**Classification:** `{verdict.classification}`",
        f"**Problem:** {verdict.reason}",
        f"**Checked at:** {ev.as_of:%Y-%m-%d %H:%M} UTC",
        "",
        "**Evidence**",
    ]
    for label, items in ((f"Scheduled runs this cycle ({WORKFLOW_PATH})", ev.scheduled_runs),
                         ("Manual runs this cycle", ev.manual_runs),
                         (f"Release PRs for {ev.period}", ev.release_prs)):
        lines.append(f"- {label}:" + ("" if items else " none"))
        lines += [f"  - {item.describe()}" for item in items]
    lines.append(f"- {MANIFEST_PATH} on {DEFAULT_BRANCH}: {ev.period} "
                 + ("present" if ev.period in ev.manifest_ids else "absent"))
    if ev.registry_entry is not None:
        status = "valid" if ev.approved_unavailable else "present but not valid"
        lines.append(f"- {REGISTRY_RELATIVE_PATH.as_posix()}: {ev.period} listed ({status}), "
                     f"approved in {ev.registry_entry.get('approved_in')}")
    else:
        lines.append(f"- {REGISTRY_RELATIVE_PATH.as_posix()}: {ev.period} not listed")
    if ev.hold_policy_digest:
        lines.append(f"- {HOLD_POLICY_PATH.as_posix()} on {DEFAULT_BRANCH}: "
                     f"sha256 {ev.hold_policy_digest[:16]}…")
    else:
        lines.append(f"- {HOLD_POLICY_PATH.as_posix()} on {DEFAULT_BRANCH}: "
                     f"not read ({ev.hold_policy_problem or 'reason unrecorded'})")
    lines += [f"- Note: {n}" for n in verdict.notes]
    action = ACTIONS.get(verdict.classification)
    if action:
        lines += ["", "**Suggested action**", action.format(period=ev.period)]
    lines += ["", "This watchdog never reruns workflows, merges PRs or deploys."]
    return "\n".join(lines)


def find_issue(gh: GitHubClient, period: str) -> Optional[dict]:
    marker = issue_marker(period)
    for issue in gh.pages("/issues", {"state": "all", "sort": "created", "direction": "desc"}):
        if "pull_request" in issue:
            continue
        if marker in (issue.get("body") or ""):
            return issue
    return None


def last_state(gh: GitHubClient, issue: dict) -> Optional[str]:
    found = re.findall(r"<!-- dmi-watchdog-state:(\S+) -->", issue.get("body") or "")
    for comment in gh.pages(f"/issues/{issue['number']}/comments", {}):
        found += re.findall(r"<!-- dmi-watchdog-state:(\S+) -->", comment.get("body") or "")
    return found[-1] if found else None


@dataclass
class IssuePlan:
    action: str  # "none", "create", "comment"
    detail: str
    number: Optional[int] = None


def plan_issue(gh: GitHubClient, ev: Evidence, verdict: Verdict) -> IssuePlan:
    if verdict.classification == NOT_YET_DUE:
        return IssuePlan("none", "not yet due; Issues were not checked")
    issue = find_issue(gh, ev.period)
    fp = verdict.fingerprint(ev.period)
    if issue is None:
        if verdict.alert:
            return IssuePlan("create", f"create '{issue_title(ev.period)}'")
        return IssuePlan("none", "no alert and no existing Issue")
    where = f"#{issue['number']} ({issue.get('state')})"
    if last_state(gh, issue) == fp:
        return IssuePlan("none", f"Issue {where} already records this state", issue["number"])
    if not verdict.alert and issue.get("state") == "closed":
        return IssuePlan("none", f"Issue {where} is closed and nothing needs attention",
                         issue["number"])
    return IssuePlan("comment", f"add one update to Issue {where}; it is never closed or "
                     "reopened automatically", issue["number"])


def apply_issue(gh: GitHubClient, ev: Evidence, verdict: Verdict, plan: IssuePlan) -> None:
    body = render(ev, verdict) + "\n\n" + state_marker(verdict.fingerprint(ev.period))
    if plan.action == "create":
        gh.post("/issues", {"title": issue_title(ev.period),
                            "body": issue_marker(ev.period) + "\n" + body,
                            "assignees": [ASSIGNEE]})
    elif plan.action == "comment":
        prefix = ("**Update: no action needed now.**\n\n" if not verdict.alert
                  else "**Update: the condition changed.**\n\n")
        gh.post(f"/issues/{plan.number}/comments", {"body": prefix + body})


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

def report(ev: Evidence, verdict: Verdict, plan: IssuePlan, notify: bool) -> str:
    mode = "live (notifications enabled)" if notify else "dry run (no GitHub writes)"
    return "\n".join([
        f"## DMI missing-release watchdog — {ev.period}",
        "",
        f"**Mode:** {mode}",
        render(ev, verdict),
        "",
        f"**Issue action:** {plan.action} — {plan.detail}",
    ])


def _summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")


def main(argv: Optional[list] = None, transport: Optional[Transport] = None,
         now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
         download: Optional[Callable[[str], str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m scripts.monthly_release_watchdog",
        description="Check that this month's DMI release preparation happened.")
    parser.add_argument("--as-of", help="evaluation date, YYYY-MM-DD (end of that UTC "
                        "day) or an ISO date-time; default now")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"),
                        help="owner/name; default $GITHUB_REPOSITORY")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="print the result and the Issue action; write nothing (default)")
    mode.add_argument("--notify", action="store_true",
                      help="create or update the Issue. Only for the current date.")
    args = parser.parse_args(argv)

    try:
        if not args.repo:
            raise WatchdogError("no repository: pass --repo or set GITHUB_REPOSITORY")
        if args.notify and args.as_of:
            raise WatchdogError("--notify cannot be combined with --as-of; a replayed "
                                "date may only be dry-run")
        as_of = parse_as_of(args.as_of, now)
        if transport is None:
            token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
            if not token:
                raise WatchdogError("no GitHub token: set GH_TOKEN or GITHUB_TOKEN")
            transport = urllib_transport(token, os.environ.get("GITHUB_API_URL",
                                                               "https://api.github.com"))
            download = download or urllib_download
        gh = GitHubClient(args.repo, transport, allow_writes=args.notify, download=download)
        ev = gather(gh, as_of)
        verdict = classify(ev)
        plan = plan_issue(gh, ev, verdict)
        text = report(ev, verdict, plan, args.notify)
        print(text)
        _summary(text)
        if args.notify:
            apply_issue(gh, ev, verdict, plan)
    except WatchdogError as exc:
        text = (f"## DMI missing-release watchdog — ERROR\n\n{exc}\n\n"
                "The watchdog could not establish the facts, so it reached no "
                "conclusion. This is not the same as finding nothing.")
        print(text, file=sys.stderr)
        _summary(text)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
