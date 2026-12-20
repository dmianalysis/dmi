"""The missing-release watchdog (scripts/monthly_release_watchdog.py).

Every test runs against ``FakeGitHub``, an in-memory stand-in for the
GitHub REST API. Nothing here touches the network or creates a real
Issue. Job and step records are built from the real step names in
``monthly_dmi.yml``, and job logs from the real fetch step's script and
the real ``scripts.test_bls_api`` output (run against a fake BLS), so a
renamed step or a reworded error breaks these tests rather than silently
changing the classification.
"""

from __future__ import annotations

import ast
import base64
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import traceback
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML is a repo dependency
    yaml = None

from scripts import monthly_release_watchdog as wd
from scripts import workflow_shape as shape

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
WATCHDOG_WORKFLOW = WORKFLOWS / "monthly_release_watchdog.yml"
MODULE = ROOT / "scripts" / "monthly_release_watchdog.py"
REPO = "dmianalysis/dmi"
REAL_REGISTRY = json.loads((ROOT / "registry" / "unavailable_periods.json").read_text())


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def monthly_step_names() -> list[str]:
    doc = yaml.safe_load((WORKFLOWS / "monthly_dmi.yml").read_text())
    return [s["name"] for s in doc["jobs"]["prepare-dmi"]["steps"]]


def hold_step_names() -> list[str]:
    doc = yaml.safe_load((WORKFLOWS / "monthly_dmi.yml").read_text())
    return [s["name"] for s in doc["jobs"]["hold"]["steps"]]


def hold_log(period, run_id, attempt, *, action="prepare_release",
             requested_by="schedule", policy=None, ref="main",
             revision="c" * 40):
    """A gate-job log whose receipt line the real gate module wrote.

    Nothing here hand-writes a receipt. The line in the log is whatever
    ``scripts.publication_hold`` prints, so a change to the receipt format
    breaks these tests rather than quietly changing the classification.
    """
    from scripts import publication_hold as ph
    argv = ["decide", "--action", action, "--requested-by", requested_by,
            "--period", period, "--run-id", str(run_id),
            "--run-attempt", str(attempt), "--workflow",
            "dmianalysis/dmi/.github/workflows/monthly_dmi.yml@refs/heads/main",
            "--ref", ref, "--revision", revision]
    if policy is not None:
        argv += ["--policy", str(policy)]
    out = io.StringIO()
    env = dict(os.environ)
    for key in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
        env.pop(key, None)
    with patch.dict(os.environ, env, clear=True), redirect_stdout(out), \
            redirect_stderr(io.StringIO()):
        code = ph.main(argv)
    doc = yaml.safe_load((WORKFLOWS / "monthly_dmi.yml").read_text())
    step = next(s for s in doc["jobs"]["hold"]["steps"]
                if s["name"] == wd.HOLD_STEP)
    script = step["run"].splitlines()
    lines = ["##[group]Run actions/checkout@v6", "with:", "##[endgroup]",
             "Syncing repository: dmianalysis/dmi",
             "##[group]Run " + script[0]]
    lines += [f"\x1b[36;1m{line}\x1b[0m" for line in script]
    lines += ["shell: /usr/bin/bash -e {0}", "env:",
              "  GITHUB_TOKEN: ***", "##[endgroup]"]
    lines += out.getvalue().splitlines()
    if code:
        lines.append(f"##[error]Process completed with exit code {code}.")
    lines.append("Post job cleanup.")
    return "\n".join(f"2026-12-15T10:18:0{i % 10}.{i:07d}Z {line}"
                     for i, line in enumerate(lines))


LIVE_ONLY = {"Fetch CPI data (live only)", "Compute DMI Baseline (live only)",
             "Compute DMI Slack+ (live only)",
             "Finalize release (gates, then publish) — live only"}
FIXTURE_ONLY = {"Verify release gates against committed artifacts — fixture only"}
PREPARE_ONLY = {"Ensure workflow files are not included in release PR",
                "Create Release PR (no deployment)"}


def job_record(failed_step=None, data_source="live"):
    """A jobs-API record for monthly_dmi.yml, failing at ``failed_step``."""
    steps, state = [{"name": "Set up job", "conclusion": "success"}], "success"
    for name in monthly_step_names():
        if state != "success":
            conclusion = "skipped"
        elif data_source == "fixture" and (name in LIVE_ONLY or name in PREPARE_ONLY):
            conclusion = "skipped"
        elif data_source == "live" and name in FIXTURE_ONLY:
            conclusion = "skipped"
        elif name == failed_step:
            conclusion = state = "failure"
        else:
            conclusion = "success"
        steps.append({"name": name, "conclusion": conclusion})
    if failed_step is not None:
        assert state == "failure", f"unknown step {failed_step!r}"
    return {"name": "prepare-dmi", "conclusion": state, "steps": steps}


# -- Job logs -----------------------------------------------------------------

def fetch_output(period, failure=None):
    """(stdout, stderr) of the real ``scripts.test_bls_api`` for ``period``.

    ``failure`` makes the BLS fetch raise instead, as the real client does
    for an HTTP, authentication or network error; the traceback is what
    the interpreter would print to stderr.
    """
    from scripts import test_bls_api as fetch
    from tests.test_reference_period_staging import FakeBLS
    out, err = io.StringIO(), io.StringIO()
    bls = FakeBLS(last_published="2026-11" if period <= "2026-11" else period,
                  drop=failure if isinstance(failure, set) else ())
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "registry").mkdir()
        shutil.copy2(ROOT / "registry" / "series_catalog_v0_1.json", work / "registry")
        cwd = Path.cwd()
        os.chdir(work)
        try:
            with bls.installed(), redirect_stdout(out), redirect_stderr(err):
                if isinstance(failure, BaseException):
                    def raising(*args, **kwargs):
                        raise failure
                    with patch.object(fetch, "fetch_cpi_data", raising):
                        try:
                            code = fetch.main(["--reference-period", period])
                        except BaseException as exc:  # what the interpreter prints
                            err.write("".join(traceback.format_exception(
                                type(exc), exc, exc.__traceback__)))
                            code = 1
                else:
                    code = fetch.main(["--reference-period", period])
        finally:
            os.chdir(cwd)
    return out.getvalue(), err.getvalue(), code


def actions_log(period, stdout, stderr, code, stderr_first=True):
    """A job log in GitHub's format around the real fetch step.

    Python buffers stdout but not stderr when it is not a terminal, so in a
    real log stderr usually comes first. Both orders are produced.
    """
    doc = yaml.safe_load((WORKFLOWS / "monthly_dmi.yml").read_text())
    step = next(s for s in doc["jobs"]["prepare-dmi"]["steps"] if s["name"] == wd.FETCH_STEP)
    script = step["run"].replace("${{ steps.period.outputs.period }}", period).splitlines()
    lines = ["##[group]Run actions/checkout@v6", "with:", "##[endgroup]",
             "Syncing repository: dmianalysis/dmi",
             "##[group]Run " + script[0]]
    lines += [f"\x1b[36;1m{line}\x1b[0m" for line in script]
    lines += ["shell: /usr/bin/bash -e {0}", "env:", "  BLS_API_KEY: ***", "##[endgroup]"]
    streams = [stderr.splitlines(), stdout.splitlines()]
    for stream in (streams if stderr_first else streams[::-1]):
        lines += stream
    if code:
        lines.append(f"##[error]Process completed with exit code {code}.")
    lines.append("Post job cleanup.")
    return "\n".join(f"2026-11-15T10:21:03.{i:07d}Z {line}" for i, line in enumerate(lines))


def october_log(**kwargs):
    """The log the approved October 2026 exception predicts."""
    return actions_log("2026-10", *fetch_output("2026-10"), **kwargs)


class FakeGitHub:
    """Serves the endpoints the watchdog reads, and records every request."""

    def __init__(self):
        self.runs, self.jobs, self.pulls = [], {}, []
        self.logs, self.log_status, self.downloads = {}, {}, []
        #: job id -> (renderer, the revision it was last rendered at)
        self.follow = {}
        self.download_error = None
        self.issues, self.comments = [], {}
        self.manifest_ids = ["2026-09", "2026-08"]
        self.registry = REAL_REGISTRY
        #: The reviewed hold policy, exactly as committed. A test that wants a
        #: receipt written against a different document replaces these bytes.
        self.hold_policy = (ROOT / "policy" / "publication_hold.json").read_bytes()
        #: The reviewed gate workflow, exactly as committed.
        self.hold_workflow = (ROOT / wd.WORKFLOW_PATH).read_bytes()
        self.requests = []
        self.fail = {}  # path prefix -> (status, message)

    # -- builders --------------------------------------------------------
    def _current_log(self, job_id):
        """This job's log, with an unpinned receipt following its run.

        The real gate writes its receipt at the GITHUB_SHA of the run that
        executes it, so the two can never name different commits by accident.
        A fixture that rewrites the run's commit after the fact -- which the
        pinned `round3.py` and probes drivers both do -- would otherwise leave
        the receipt behind and manufacture a state the gate cannot produce.

        Only an UNTOUCHED unpinned log follows: if a test has edited the text,
        the stored bytes no longer match what the recorded revision renders,
        and the edit is honoured. A test that wants the receipt and the run to
        disagree passes `revision=` and is never registered here at all.
        """
        log = self.logs[job_id]
        follow = self.follow.get(job_id)
        if not follow:
            return log
        spec, rendered_at, handed_out = follow
        # Against the text that was stored, not against a fresh render: the
        # gate's own output is not byte-identical across calls, so re-rendering
        # to detect an edit would report every untouched log as edited.
        if log != handed_out:
            return log
        run = next((r for r in self.runs if r["id"] == spec.run_id), None)
        current = (run or {}).get("head_sha") or rendered_at
        if current != rendered_at:
            log = spec(current)
            self.logs[job_id] = log
            self.follow[job_id] = (spec, current, log)
        return log

    def materialise(self, job_id):
        """The job's log as text, with no further following.

        A test that edits the receipt wants a fixed string.
        """
        log = self._current_log(job_id)
        self.follow.pop(job_id, None)
        return log

    def run(self, run_id, created, event="schedule", conclusion="success",
            failed_step=None, data_source="live", status="completed", branch="main",
            attempt=1, hold=None, hold_step_conclusion="success", prepared=None,
            path=None, head_sha=None, job_head_sha=None, job_status="completed",
            job_conclusion=None, hold_steps=1, job_run_id=...,
            job_run_attempt=None, step_status="completed"):
        """One workflow run.

        ``hold`` is the gate job's log, or ``None`` for a run that predates the
        hold. When a gate job is present the preparation job is reported
        skipped, which is what GitHub records for a job whose `if:` was false,
        unless ``prepared`` says otherwise.
        """
        # GitHub sends `path` and `head_sha` on every run, and `head_sha`
        # and `status` on every job. This fake omitted all of them, which is
        # why the watchdog could read a run of monthly_dmi.yml.backup, or a
        # cancelled gate job, as a clean hold: the fields that would have
        # contradicted it were never there to compare.
        sha = head_sha if head_sha is not None else "c" * 40
        self.runs.append({"id": run_id, "event": event, "status": status,
                          "conclusion": conclusion if status == "completed" else None,
                          "created_at": created, "head_branch": branch,
                          "run_attempt": attempt, "head_sha": sha,
                          "path": wd.WORKFLOW_PATH if path is None else path,
                          "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}"})
        jobs = []
        if hold is not None or hold_step_conclusion != "success":
            jobs.append(self._hold_job(
                run_id, hold, hold_step_conclusion,
                head_sha=sha if job_head_sha is None else job_head_sha,
                status=job_status, conclusion=job_conclusion,
                hold_steps=hold_steps, job_run_id=job_run_id,
                job_run_attempt=(attempt if job_run_attempt is None
                                 else job_run_attempt),
                step_status=step_status))
        if prepared is None:
            prepared = hold is None and hold_step_conclusion == "success"
        if prepared:
            jobs.append({**job_record(failed_step, data_source), "id": run_id * 10})
        else:
            # A skipped job has no steps at all.
            jobs.append({"name": "prepare-dmi", "conclusion": "skipped",
                         "steps": [], "id": run_id * 10})
        self.jobs[run_id] = jobs

    def _hold_job(self, run_id, log, step_conclusion, *, head_sha="c" * 40,
                  status="completed", conclusion=None, hold_steps=1,
                  job_run_id=..., job_run_attempt=1, step_status="completed"):
        """One gate job, shaped as the jobs API actually sends one.

        The real API carries `run_id` and `run_attempt` on every job, and a
        `status` on every step. This fake omitted all three, so the watchdog's
        checks on them never ran against it -- the fifth independent review
        had to set them itself before its probes could even reach the code
        under test. A fixture that omits what the source always sends tests
        the fixture, not the watchdog.
        """
        job_id = run_id * 10 + 1
        steps = [{"name": "Set up job", "conclusion": "success",
                  "status": "completed"}]
        state = "success"
        for name in hold_step_names():
            if state != "success":
                steps.append({"name": name, "conclusion": "skipped",
                              "status": "completed"})
                continue
            if name == wd.HOLD_STEP and step_conclusion != "success":
                state = step_conclusion
                steps.append({"name": name, "conclusion": step_conclusion,
                              "status": step_status})
                continue
            steps.append({"name": name, "conclusion": "success",
                          "status": step_status if name == wd.HOLD_STEP
                          else "completed"})
            if name == wd.HOLD_STEP:
                # A job that declares the gate step more than once, which is
                # contradictory evidence rather than a stronger claim.
                for _ in range(hold_steps - 1):
                    steps.append({"name": name, "conclusion": "skipped",
                                  "status": "completed"})
        if log is not None:
            self.logs[job_id] = log
        job = {"name": wd.HOLD_JOB,
               "conclusion": conclusion if conclusion is not None
               else ("success" if state == "success" else state),
               "status": status, "head_sha": head_sha,
               "run_id": run_id if job_run_id is ... else job_run_id,
               "run_attempt": job_run_attempt,
               "steps": steps, "id": job_id}
        return {k: v for k, v in job.items() if v is not None
                or k not in ("run_id", "run_attempt")}

    def pr(self, number, period, created, merged_at=None, state="open", closed_at=None,
           title=None, labels=("automated", "release", "not-deployed"), branch=None):
        self.pulls.append({
            "number": number, "state": state, "created_at": created,
            "merged_at": merged_at, "closed_at": closed_at or merged_at,
            "title": title or f"DMI Release: {period} (not deployed)",
            "head": {"ref": branch or f"release/{period}-20261215103000"},
            "base": {"ref": "main"}, "labels": [{"name": n} for n in labels],
            "html_url": f"https://github.com/{REPO}/pull/{number}"})

    def issue(self, number, period, state="open", fingerprint=None):
        body = wd.issue_marker(period) + "\nreported earlier"
        if fingerprint:
            body += "\n" + wd.state_marker(fingerprint)
        self.issues.append({"number": number, "state": state, "body": body,
                            "title": wd.issue_title(period)})
        self.comments[number] = []

    # -- transport -------------------------------------------------------
    def __call__(self, method, path, body):
        self.requests.append((method, path, body))
        url = urlsplit(path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        route = url.path.removeprefix(f"/repos/{REPO}")
        for prefix, failure in self.fail.items():
            if route.startswith(prefix):
                return failure[0], {"message": failure[1]}
        if method == "POST":
            return self._post(route, body)
        if method != "GET":
            return 405, {"message": "fake supports GET and POST only"}
        if query.get("page", "1") != "1":
            return 200, {"workflow_runs": []} if route.endswith("/runs") else []
        if route == "/actions/workflows/monthly_dmi.yml":
            return 200, {"id": 7, "path": ".github/workflows/monthly_dmi.yml",
                         "html_url": f"https://github.com/{REPO}/actions/workflows/monthly_dmi.yml"}
        if route == "/actions/workflows/7/runs":
            since = query["created"].removeprefix(">=")
            return 200, {"workflow_runs": [r for r in self.runs if r["created_at"] >= since]}
        m = re.fullmatch(r"/actions/runs/(\d+)/jobs", route)
        if m:
            return 200, {"jobs": self.jobs[int(m.group(1))]}
        m = re.fullmatch(r"/actions/jobs/(\d+)/logs", route)
        if m:
            job_id = int(m.group(1))
            if job_id in self.log_status:
                return self.log_status[job_id], {"message": "log unavailable"}
            if job_id in self.logs:
                return 302, {"location": f"https://results.example/{job_id}?sig=s"}
            return 404, {"message": "Not Found"}
        if route == "/pulls":
            return 200, sorted(self.pulls, key=lambda p: p["created_at"], reverse=True)
        if route == "/contents/data/outputs/releases.json":
            return 200, self._file({"releases": [{"release_id": r} for r in self.manifest_ids]})
        if route == "/contents/policy/publication_hold.json":
            if self.hold_policy is None:
                return 404, {"message": "Not Found"}
            return 200, {"encoding": "base64",
                         "content": base64.b64encode(self.hold_policy).decode()}
        if route == "/contents/" + wd.WORKFLOW_PATH:
            # The gate's own source at the revision asked for. The watchdog
            # reads it to check the workflow that produced a receipt is the
            # reviewed one, so the fake has to serve it or the check would
            # pass by never running.
            if self.hold_workflow is None:
                return 404, {"message": "Not Found"}
            return 200, {"encoding": "base64",
                         "content": base64.b64encode(self.hold_workflow).decode()}
        if route == "/contents/registry/unavailable_periods.json":
            if self.registry is None:
                return 404, {"message": "Not Found"}
            return 200, self._file(self.registry)
        if route == "/issues":
            wanted = query.get("state", "open")
            return 200, [i for i in reversed(self.issues) if wanted in ("all", i["state"])]
        m = re.fullmatch(r"/issues/(\d+)/comments", route)
        if m:
            return 200, self.comments[int(m.group(1))]
        return 404, {"message": f"fake has no route {route}"}

    def download(self, url):
        """The signed-URL fetch. It receives only the URL, never the token."""
        self.downloads.append(url)
        if self.download_error:
            raise wd.WatchdogError(self.download_error)
        job_id = int(urlsplit(url).path.strip("/"))
        return self._current_log(job_id)

    @property
    def log_requests(self):
        return [p for _, p, _ in self.requests if p.endswith("/logs")]

    @staticmethod
    def _file(doc):
        return {"encoding": "base64", "content": base64.b64encode(json.dumps(doc).encode()).decode()}

    def _post(self, route, body):
        if route == "/issues":
            number = 900 + len(self.issues)
            self.issues.append({"number": number, "state": "open", **body})
            self.comments[number] = []
            return 201, {"number": number}
        m = re.fullmatch(r"/issues/(\d+)/comments", route)
        if m:
            self.comments[int(m.group(1))].append(body)
            return 201, {"id": 1}
        return 404, {"message": f"fake has no POST route {route}"}

    @property
    def writes(self):
        return [(m, p) for m, p, _ in self.requests if m != "GET"]


DEC = "2026-12-17T16:37:00Z"  # first December check; expects 2026-11
NOV = "2026-11-17T16:37:00Z"  # first November check; expects 2026-10


def check(fake, as_of=DEC):
    gh = wd.GitHubClient(REPO, fake, download=fake.download)
    ev = wd.gather(gh, utc(as_of))
    return ev, wd.classify(ev)


def run_main(fake, *argv, as_of=DEC):
    out, err = io.StringIO(), io.StringIO()
    with tempfile.TemporaryDirectory() as tmp:
        summary = Path(tmp) / "summary.md"
        old = os.environ.get("GITHUB_STEP_SUMMARY")
        os.environ["GITHUB_STEP_SUMMARY"] = str(summary)
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = wd.main(["--repo", REPO, *argv], transport=fake,
                               now=lambda: utc(as_of),
                               download=getattr(fake, "download", None))
        finally:
            if old is None:
                os.environ.pop("GITHUB_STEP_SUMMARY")
            else:
                os.environ["GITHUB_STEP_SUMMARY"] = old
        text = summary.read_text() if summary.exists() else ""
    return code, out.getvalue(), err.getvalue(), text


def healthy_december(fake):
    """The ordinary December cycle: scheduled run succeeded, PR opened."""
    fake.run(501, "2026-12-15T10:20:00Z")
    fake.pr(61, "2026-11", "2026-12-15T10:40:00Z")


# ---------------------------------------------------------------------------


@unittest.skipIf(yaml is None, "PyYAML not available")
class TestClassification(unittest.TestCase):

    def test_01_november_scheduled_run_absent_after_grace(self):
        ev, v = check(FakeGitHub(), NOV)
        self.assertEqual(ev.period, "2026-10")
        self.assertEqual(v.classification, wd.SCHEDULED_RUN_MISSING)
        self.assertTrue(v.alert)
        # October's approved data gap does not excuse a missing trigger.
        self.assertTrue(ev.approved_unavailable)
        self.assertIn("not a missing schedule trigger", v.reason)

    def test_not_yet_due_inside_the_grace_period(self):
        ev, v = check(FakeGitHub(), "2026-12-17T10:00:00Z")
        self.assertEqual(v.classification, wd.NOT_YET_DUE)
        self.assertFalse(v.alert)

    def test_02_python_setup_failure_before_release_preparation(self):
        fake = FakeGitHub()
        fake.run(502, "2026-12-15T17:14:00Z", conclusion="failure", failed_step="Set up Python")
        ev, v = check(fake)
        self.assertEqual(v.classification, wd.SCHEDULED_RUN_FAILED)
        self.assertEqual((v.run.id, v.run.failed_job, v.run.failed_step),
                         (502, "prepare-dmi", "Set up Python"))
        self.assertIn("no approved exception", v.reason)
        self.assertEqual(fake.log_requests, [], "a setup failure needs no log")
        body = wd.render(ev, v)
        for needed in ("2026-11", "SCHEDULED_RUN_FAILED", "Set up Python",
                       "https://github.com/dmianalysis/dmi/actions/runs/502",
                       "Suggested action", "2026-12-17 16:37 UTC"):
            self.assertIn(needed, body)

    def test_03_successful_run_that_produced_no_pr(self):
        fake = FakeGitHub()
        fake.run(503, "2026-12-15T10:20:00Z")
        _, v = check(fake)
        self.assertEqual(v.classification, wd.RUN_SUCCEEDED_NO_RELEASE_PR)
        self.assertTrue(v.alert)

    def test_03b_closed_unmerged_pr_is_not_a_release(self):
        fake = FakeGitHub()
        fake.run(503, "2026-12-15T10:20:00Z")
        fake.pr(62, "2026-11", "2026-12-15T10:40:00Z", state="closed",
                closed_at="2026-12-16T09:00:00Z")
        _, v = check(fake)
        self.assertEqual(v.classification, wd.RUN_SUCCEEDED_NO_RELEASE_PR)
        self.assertIn("#62", " ".join(v.notes))

    def test_03c_pr_must_match_title_branch_and_labels(self):
        for kwargs in ({"labels": ("release",)}, {"branch": "fix/2026-11"},
                       {"title": "DMI Release: 2026-11"}):
            with self.subTest(**kwargs):
                fake = FakeGitHub()
                fake.run(503, "2026-12-15T10:20:00Z")
                fake.pr(63, "2026-11", "2026-12-15T10:40:00Z", **kwargs)
                self.assertEqual(check(fake)[1].classification,
                                 wd.RUN_SUCCEEDED_NO_RELEASE_PR)

    def test_04_open_release_pr_awaiting_review(self):
        fake = FakeGitHub()
        healthy_december(fake)
        _, v = check(fake)
        self.assertEqual(v.classification, wd.RELEASE_PR_PENDING_REVIEW)
        self.assertFalse(v.alert)
        self.assertEqual(v.pr.url, "https://github.com/dmianalysis/dmi/pull/61")
        code, out, _, _ = run_main(fake, "--notify")
        self.assertEqual(code, 0)
        self.assertEqual(fake.writes, [], "an open release PR must not open an Issue")

    def test_05_pr_merged_but_manifest_not_updated(self):
        fake = FakeGitHub()
        fake.run(505, "2026-12-15T10:20:00Z")
        fake.pr(65, "2026-11", "2026-12-15T10:40:00Z", state="closed",
                merged_at="2026-12-16T12:00:00Z")
        _, v = check(fake)
        self.assertEqual(v.classification, wd.MERGED_BUT_NOT_IN_MANIFEST)
        self.assertTrue(v.alert)

    def test_06_valid_merged_release_recorded_in_main(self):
        fake = FakeGitHub()
        fake.run(506, "2026-12-15T10:20:00Z")
        fake.pr(66, "2026-11", "2026-12-15T10:40:00Z", state="closed",
                merged_at="2026-12-16T12:00:00Z")
        fake.manifest_ids.insert(0, "2026-11")
        ev, v = check(fake)
        self.assertEqual(v.classification, wd.RELEASE_MERGED)
        self.assertFalse(v.alert)
        self.assertIn("does not deploy", v.reason)
        self.assertNotIn("deployed to", wd.render(ev, v))

    def test_06b_replayed_date_sees_the_pr_as_it_was(self):
        fake = FakeGitHub()
        fake.run(506, "2026-12-15T10:20:00Z")
        fake.pr(66, "2026-11", "2026-12-15T10:40:00Z", state="closed",
                merged_at="2026-12-20T12:00:00Z")
        self.assertEqual(check(fake, DEC)[1].classification, wd.RELEASE_PR_PENDING_REVIEW)

    def test_07_manual_recovery_after_a_scheduled_failure(self):
        fake = FakeGitHub()
        fake.run(507, "2026-12-15T17:14:00Z", conclusion="failure", failed_step="Set up Python")
        fake.run(508, "2026-12-16T09:00:00Z", event="workflow_dispatch")
        fake.pr(67, "2026-11", "2026-12-16T09:30:00Z")
        ev, v = check(fake)
        self.assertEqual(v.classification, wd.RELEASE_PR_PENDING_REVIEW)
        self.assertIn("recovered by PR #67", " ".join(v.notes))
        self.assertEqual(ev.manual_runs[0].data_source, "live")
        self.assertTrue(ev.manual_runs[0].opened_pr)

    def test_07b_manual_recovery_without_any_scheduled_trigger_still_warns(self):
        fake = FakeGitHub()
        fake.run(508, "2026-12-16T09:00:00Z", event="workflow_dispatch")
        fake.pr(67, "2026-11", "2026-12-16T09:30:00Z")
        _, v = check(fake)
        self.assertEqual(v.classification, wd.SCHEDULED_TRIGGER_MISSING)
        self.assertTrue(v.alert)
        self.assertIn(wd.RELEASE_PR_PENDING_REVIEW, v.reason)

    def test_08_manual_fixture_validation_is_not_release_preparation(self):
        fake = FakeGitHub()
        fake.run(509, "2026-12-15T17:14:00Z", conclusion="failure", failed_step="Set up Python")
        fake.run(510, "2026-12-16T09:00:00Z", event="workflow_dispatch", data_source="fixture")
        ev, v = check(fake)
        self.assertEqual(v.classification, wd.SCHEDULED_RUN_FAILED)
        self.assertEqual(ev.manual_runs[0].data_source, "fixture")
        self.assertIn("validate/fixture (not release preparation)", ev.manual_runs[0].describe())

    def test_08b_fixture_runs_do_not_stand_in_for_a_scheduled_run(self):
        fake = FakeGitHub()
        fake.run(510, "2026-12-15T11:00:00Z", event="workflow_dispatch", data_source="fixture")
        self.assertEqual(check(fake)[1].classification, wd.SCHEDULED_RUN_MISSING)

    def test_09_october_2026_registered_as_unavailable(self):
        fake = FakeGitHub()
        fake.run(511, "2026-11-15T10:20:00Z", conclusion="failure",
                 failed_step=wd.FETCH_STEP)
        fake.logs[5110] = october_log()
        ev, v = check(fake, NOV)
        self.assertEqual(ev.period, "2026-10")
        self.assertTrue(ev.approved_unavailable)
        self.assertEqual(v.classification, wd.APPROVED_SOURCE_UNAVAILABLE)
        self.assertFalse(v.alert)
        self.assertIn("dmianalysis/dmi#40", v.reason)
        self.assertIn("CPI comparison data are unavailable", v.reason)
        self.assertIn("only because CPI has no observations for 2025-10", v.reason)

    def test_10_approved_gap_does_not_conceal_an_infrastructure_failure(self):
        # This is what actually happened on November 15, 2026.
        for step in ("Set up Python", "Install dependencies", "Resolve reference period"):
            with self.subTest(step=step):
                fake = FakeGitHub()
                fake.run(512, "2026-11-15T17:14:00Z", conclusion="failure", failed_step=step)
                ev, v = check(fake, NOV)
                self.assertTrue(ev.approved_unavailable)
                self.assertEqual(v.classification, wd.SCHEDULED_RUN_FAILED)
                self.assertIn("does not explain this failure", v.reason)

    def test_10b_failure_after_the_fetch_is_not_explained_either(self):
        fake = FakeGitHub()
        fake.run(513, "2026-11-15T10:20:00Z", conclusion="failure",
                 failed_step="Compute DMI Baseline (live only)")
        self.assertEqual(check(fake, NOV)[1].classification, wd.SCHEDULED_RUN_FAILED)

    def test_10c_cancelled_run_is_not_explained(self):
        fake = FakeGitHub()
        fake.run(514, "2026-11-15T10:20:00Z", conclusion="cancelled")
        self.assertEqual(check(fake, NOV)[1].classification, wd.SCHEDULED_RUN_FAILED)

    def test_11_failed_cpi_acquisition_with_an_approved_exception(self):
        for stderr_first in (True, False):
            with self.subTest(stderr_first=stderr_first):
                fake = FakeGitHub()
                fake.run(515, "2026-11-15T10:20:00Z", conclusion="failure",
                         failed_step=wd.FETCH_STEP)
                fake.logs[5150] = october_log(stderr_first=stderr_first)
                ev, v = check(fake, NOV)
                self.assertTrue(v.run.steps_before_failure_succeeded)
                self.assertEqual(v.classification, wd.APPROVED_SOURCE_UNAVAILABLE)
                self.assertEqual(fake.downloads, ["https://results.example/5150?sig=s"])
                code, _, _, _ = run_main(fake, "--notify", as_of=NOV)
                self.assertEqual((code, fake.writes), (0, []))

    def test_11c_failing_at_the_fetch_step_is_not_enough(self):
        fake = FakeGitHub()
        fake.run(515, "2026-11-15T10:20:00Z", conclusion="failure", failed_step=wd.FETCH_STEP)
        ev, v = check(fake, NOV)  # no log available: 404
        self.assertEqual(v.classification, wd.SCHEDULED_RUN_FAILED)
        self.assertIn("job log could not be read", v.reason)
        self.assertIn("needs investigation", v.reason)

    def test_11b_an_invalid_registry_approves_nothing(self):
        fake = FakeGitHub()
        fake.registry = json.loads(json.dumps(REAL_REGISTRY))
        october = next(e for e in fake.registry["periods"]
                       if e["release_id"] == "2026-10")
        october["reason"] = "TODO"
        fake.run(515, "2026-11-15T10:20:00Z", conclusion="failure", failed_step=wd.FETCH_STEP)
        fake.logs[5150] = october_log()
        ev, v = check(fake, NOV)
        self.assertFalse(ev.approved_unavailable)
        self.assertEqual(fake.log_requests, [], "no log is read for an unapproved period")
        self.assertEqual(v.classification, wd.SCHEDULED_RUN_FAILED)
        self.assertIn("registry is not valid", v.reason)

    def test_12_future_missing_month_with_no_approved_exception(self):
        period = "2027-03"
        fake = FakeGitHub()
        # The classification under test is the one for a month the
        # registry does not cover, so the month is removed from the copy
        # this run reads rather than assumed absent from it: whether
        # reviewers ever approve this month is their decision, and the
        # test must not depend on them never having made it.
        fake.registry = {**REAL_REGISTRY,
                         "periods": [e for e in REAL_REGISTRY["periods"]
                                     if e["release_id"] != period]}
        fake.run(516, "2027-04-15T10:20:00Z", conclusion="failure", failed_step=wd.FETCH_STEP)
        fake.logs[5160] = actions_log(period, *fetch_output(period, {"2026-03"}))
        ev, v = check(fake, "2027-04-17T16:37:00Z")
        self.assertEqual(ev.period, period)
        self.assertEqual(v.classification, wd.SCHEDULED_RUN_FAILED)
        self.assertIn("no approved exception", v.reason)
        self.assertEqual(fake.log_requests, [])

    def test_stalled_and_in_progress_runs(self):
        fake = FakeGitHub()
        fake.run(517, "2026-12-17T10:20:00Z", status="in_progress")
        self.assertEqual(check(fake)[1].classification, wd.RUN_IN_PROGRESS)
        fake = FakeGitHub()
        fake.run(518, "2026-12-15T10:20:00Z", status="queued")
        self.assertEqual(check(fake)[1].classification, wd.SCHEDULED_RUN_STALLED)

    def test_scheduled_runs_from_another_cycle_are_ignored(self):
        fake = FakeGitHub()
        fake.run(519, "2026-11-15T10:20:00Z")
        self.assertEqual(check(fake)[1].classification, wd.SCHEDULED_RUN_MISSING)


@unittest.skipIf(yaml is None, "PyYAML not available")
class TestSourceFailureEvidence(unittest.TestCase):
    """Only the documented limitation, shown in the job log, is expected.

    Every case fails at "Fetch CPI data (live only)" after every earlier
    step succeeded, in the approved period 2026-10. Only the first is
    explained.
    """

    def classify_with_log(self, log=None, status=None, download_error=None):
        fake = FakeGitHub()
        fake.run(560, "2026-11-15T10:20:00Z", conclusion="failure", failed_step=wd.FETCH_STEP)
        if log is not None:
            fake.logs[5600] = log
        if status is not None:
            fake.log_status[5600] = status
        fake.download_error = download_error
        ev, v = check(fake, NOV)
        return fake, ev, v

    def assert_alert(self, log=None, fragment="", **kwargs):
        fake, ev, v = self.classify_with_log(log, **kwargs)
        self.assertTrue(ev.approved_unavailable)
        self.assertEqual(v.classification, wd.SCHEDULED_RUN_FAILED, v.reason)
        self.assertTrue(v.alert)
        self.assertIn("needs investigation", v.reason)
        self.assertIn(fragment, v.reason)
        self.assertIn("job log:", wd.render(ev, v))
        code, _, _, _ = run_main(fake, "--notify", as_of=NOV)
        self.assertEqual((code, len(fake.issues)), (0, 1), "an Issue must be opened")
        return v

    def test_missing_october_2025_cpi_is_recognised(self):
        stdout, stderr, code = fetch_output("2026-10")
        self.assertIn("CPI has no observations for 2025-10 (12-month CPI base month).", stderr)
        _, _, v = self.classify_with_log(actions_log("2026-10", stdout, stderr, code))
        self.assertEqual(v.classification, wd.APPROVED_SOURCE_UNAVAILABLE)

    def test_bls_authentication_failure_alerts(self):
        exc = ValueError("BLS API error: The key provided by the User is invalid.")
        self.assert_alert(actions_log("2026-10", *fetch_output("2026-10", exc)),
                          "traceback")

    def test_network_failure_alerts(self):
        exc = ValueError("Failed to fetch CPI data from BLS API: HTTPSConnectionPool("
                         "host='api.bls.gov', port=443): Max retries exceeded "
                         "(Caused by NewConnectionError('Failed to establish a new connection'))")
        self.assert_alert(actions_log("2026-10", *fetch_output("2026-10", exc)), "traceback")

    def test_timeout_alerts(self):
        self.assert_alert(actions_log("2026-10", *fetch_output("2026-10", TimeoutError(
            "The read operation timed out"))), "traceback")

    def test_unexpected_exception_alerts(self):
        self.assert_alert(actions_log("2026-10", *fetch_output("2026-10", KeyError("series"))),
                          "traceback")

    def test_more_missing_data_than_documented_alerts(self):
        from tests.test_reference_period_staging import CPI_SERIES, U3_SERIES
        some_cpi = sorted(CPI_SERIES)[0]
        for drop, problem in (({"2026-10"}, "reference month"),
                              ({("2026-10", some_cpi)}, "CPI observation missing"),
                              ({("2026-10", U3_SERIES)}, "U-3 has no observation")):
            with self.subTest(problem=problem):
                stdout, stderr, code = fetch_output("2026-10", drop)
                self.assertIn(problem, stderr)
                self.assert_alert(actions_log("2026-10", stdout, stderr, code),
                                  "the acquisition error lists")

    def test_log_for_another_period_alerts(self):
        self.assert_alert(actions_log("2026-09", *fetch_output("2026-10")), "no single")

    def test_log_without_the_exit_or_validation_alerts(self):
        stdout, stderr, _ = fetch_output("2026-10")
        self.assert_alert(actions_log("2026-10", stdout, stderr, 0), "exit with code 1")
        cut = stdout.split("[3/3]")[0]
        self.assert_alert(actions_log("2026-10", cut, stderr, 1), "did not complete")

    def test_repeated_acquisition_error_alerts(self):
        stdout, stderr, code = fetch_output("2026-10")
        self.assert_alert(actions_log("2026-10", stdout, stderr + stderr, code), "exactly one")

    def test_unreadable_log_alerts(self):
        for status in (401, 403, 404, 410, 500):
            with self.subTest(status=status):
                self.assert_alert(status=status, fragment=f"HTTP {status}")
        self.assert_alert(october_log(), "download failed",
                          download_error="job log download failed: timed out")

    def test_registry_entry_must_name_the_missing_base_month(self):
        fake = FakeGitHub()
        fake.registry = json.loads(json.dumps(REAL_REGISTRY))
        # The entry under test is October 2026's, whatever its position.
        entry = next(e for e in fake.registry["periods"]
                     if e["release_id"] == "2026-10")
        entry["detail"] = entry["detail"].replace("October 2025", "the base month")
        fake.run(560, "2026-11-15T10:20:00Z", conclusion="failure", failed_step=wd.FETCH_STEP)
        fake.logs[5600] = october_log()
        ev, v = check(fake, NOV)
        self.assertTrue(ev.approved_unavailable)
        self.assertEqual(v.classification, wd.SCHEDULED_RUN_FAILED)
        self.assertIn("does not name 2025-10", v.reason)

    def test_base_month(self):
        self.assertEqual(wd.base_month("2026-10"), "2025-10")
        self.assertEqual(wd.base_month("2027-01"), "2026-01")


class TestLogTransport(unittest.TestCase):
    """The token goes to the API only, never to the redirected log host."""

    def test_redirects_are_not_followed(self):
        handler = wd._NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, "Found", {},
                                                   "https://results.example/x"))

    def test_api_transport_is_built_without_redirect_following(self):
        built = []
        real = wd.urllib.request.build_opener

        def capture(*handlers):
            built.append(handlers)
            return real(*handlers)
        with patch.object(wd.urllib.request, "build_opener", capture):
            wd.urllib_transport("token", "https://api.github.com")
        self.assertEqual(built, [(wd._NoRedirect,)])

    def test_download_sends_no_token(self):
        seen = []

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout):
            seen.append(req)
            return Response(b"log text")
        with patch.object(wd.urllib.request, "urlopen", fake_urlopen):
            self.assertEqual(wd.urllib_download("https://results.example/1?sig=s"), "log text")
        self.assertEqual(len(seen), 1)
        self.assertNotIn("Authorization", {k.title() for k in seen[0].headers})

    def test_download_refuses_plain_http(self):
        def must_not_open(req, timeout):
            raise AssertionError("an http URL must be refused before any request")
        with patch.object(wd.urllib.request, "urlopen", must_not_open), \
                self.assertRaises(wd.WatchdogError):
            wd.urllib_download("http://results.example/1")

    def test_client_without_a_downloader_cannot_follow(self):
        fake = FakeGitHub()
        fake.logs[1] = "x"
        with self.assertRaises(wd.WatchdogError):
            wd.GitHubClient(REPO, fake).job_log(1)


@unittest.skipIf(yaml is None, "PyYAML not available")
class TestIssues(unittest.TestCase):

    def failing(self):
        fake = FakeGitHub()
        fake.run(520, "2026-12-15T17:14:00Z", conclusion="failure", failed_step="Set up Python")
        return fake

    def test_alert_creates_one_assigned_issue(self):
        fake = self.failing()
        code, out, _, _ = run_main(fake, "--notify")
        self.assertEqual(code, 0)
        self.assertEqual(fake.writes, [("POST", f"/repos/{REPO}/issues")])
        body = fake.requests[-1][2]
        self.assertEqual(body["title"],
                         "[DMI Watchdog] 2026-11 — release preparation requires attention")
        self.assertTrue(body["body"].startswith("<!-- dmi-watchdog:2026-11 -->"))
        self.assertEqual(body["assignees"], ["tcwilliams79"])

    def test_13_repeated_daily_checks_produce_no_duplicate(self):
        fake = self.failing()
        for day in ("2026-12-17T16:37:00Z", "2026-12-18T16:37:00Z", "2026-12-19T16:37:00Z"):
            self.assertEqual(run_main(fake, "--notify", as_of=day)[0], 0)
        self.assertEqual(len(fake.issues), 1)
        self.assertEqual(len(fake.writes), 1)

    def test_a_meaningful_change_adds_exactly_one_update(self):
        fake = self.failing()
        run_main(fake, "--notify")
        fake.run(521, "2026-12-18T09:00:00Z", event="workflow_dispatch")
        fake.pr(68, "2026-11", "2026-12-18T09:30:00Z")
        for day in ("2026-12-18T16:37:00Z", "2026-12-19T16:37:00Z"):
            run_main(fake, "--notify", as_of=day)
        number = fake.issues[0]["number"]
        self.assertEqual(len(fake.comments[number]), 1)
        self.assertIn("no action needed now", fake.comments[number][0]["body"])
        self.assertEqual(fake.issues[0]["state"], "open", "never closed automatically")

    def test_14_closed_issue_is_not_duplicated(self):
        fake = self.failing()
        fake.issue(77, "2026-11", state="closed",
                   fingerprint="2026-11:SCHEDULED_RUN_MISSING")
        run_main(fake, "--notify")
        self.assertEqual(len(fake.issues), 1, "no second Issue for the same period")
        self.assertEqual(fake.writes, [("POST", f"/repos/{REPO}/issues/77/comments")])
        self.assertEqual(fake.issues[0]["state"], "closed", "never reopened automatically")
        run_main(fake, "--notify", as_of="2026-12-18T16:37:00Z")
        self.assertEqual(len(fake.writes), 1)

    def test_14b_closed_issue_gets_nothing_when_all_is_well(self):
        fake = FakeGitHub()
        healthy_december(fake)
        fake.issue(78, "2026-11", state="closed", fingerprint="2026-11:SCHEDULED_RUN_MISSING")
        run_main(fake, "--notify")
        self.assertEqual(fake.writes, [])

    def test_issues_for_other_periods_are_not_reused(self):
        fake = self.failing()
        fake.issue(79, "2026-10", state="open")
        run_main(fake, "--notify")
        self.assertEqual([i["number"] for i in fake.issues], [79, 901])


@unittest.skipIf(yaml is None, "PyYAML not available")
class TestFailuresAreExplicit(unittest.TestCase):

    def test_15_authorization_failure_is_not_zero_runs(self):
        for prefix in ("/actions/workflows/7/runs", "/actions/runs/", "/pulls",
                       "/contents/data", "/issues"):
            with self.subTest(prefix=prefix):
                fake = FakeGitHub()
                fake.run(530, "2026-12-15T17:14:00Z", conclusion="failure",
                         failed_step="Set up Python")
                fake.fail[prefix] = (401, "Bad credentials")
                code, out, err, summary = run_main(fake, "--notify")
                self.assertEqual(code, 2)
                self.assertNotIn(wd.SCHEDULED_RUN_MISSING, out + err)
                self.assertIn("HTTP 401", err)
                self.assertIn("ERROR", summary)
                self.assertIn("not the same as finding nothing", summary)
                self.assertEqual(fake.writes, [])

    def test_missing_manifest_is_an_error_not_an_absent_release(self):
        fake = FakeGitHub()
        fake.fail["/contents/data/outputs/releases.json"] = (404, "Not Found")
        self.assertEqual(run_main(fake)[0], 2)

    def test_malformed_listing_is_an_error(self):
        fake = FakeGitHub()
        original = fake.__call__

        def broken(method, path, body):
            if "/runs?" in path:
                return 200, {"total_count": 0}
            return original(method, path, body)
        self.assertEqual(run_main(broken)[0], 2)

    def test_wrong_workflow_path_is_an_error(self):
        fake = FakeGitHub()
        original = fake.__call__

        def other(method, path, body):
            status, payload = original(method, path, body)
            if path.endswith("/actions/workflows/monthly_dmi.yml"):
                payload = {**payload, "path": ".github/workflows/other.yml"}
            return status, payload
        self.assertEqual(run_main(other)[0], 2)

    def test_missing_token_or_repo_fails(self):
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            env = {k: os.environ.pop(k) for k in ("GH_TOKEN", "GITHUB_TOKEN") if k in os.environ}
            try:
                self.assertEqual(wd.main(["--repo", REPO]), 2)
            finally:
                os.environ.update(env)
            self.assertEqual(wd.main(["--repo", "not a repo"], transport=FakeGitHub()), 2)


class TestDates(unittest.TestCase):

    def test_16_reference_period_from_the_check_date(self):
        cases = {
            "2026-11-17T16:37:00Z": "2026-10",
            "2026-12-17T16:37:00Z": "2026-11",
            "2027-01-17T16:37:00Z": "2026-12",
            "2027-01-01T00:00:00Z": "2026-12",
            "2026-12-31T23:59:59Z": "2026-11",
            # 19:30 on Dec 31 in New York is already January in UTC.
            "2026-12-31T19:30:00-05:00": "2026-12",
            "2027-02-28T16:37:00Z": "2027-01",
        }
        for when, period in cases.items():
            with self.subTest(when=when):
                self.assertEqual(wd.expected_period(utc(when)), period)

    def test_as_of_parsing(self):
        now = lambda: utc("2026-12-20T08:00:00Z")
        self.assertEqual(wd.parse_as_of(None, now), now())
        self.assertEqual(wd.parse_as_of("2026-12-17", now), utc("2026-12-17T23:59:59Z"))
        self.assertEqual(wd.parse_as_of("2026-12-17T16:37Z", now), utc("2026-12-17T16:37:00Z"))
        for bad in ("17/12/2026", "2026-12-17T16:37"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                wd.parse_as_of(bad, now)

    @unittest.skipIf(yaml is None, "PyYAML not available")
    def test_january_cycle_crosses_the_year(self):
        fake = FakeGitHub()
        fake.manifest_ids.insert(0, "2026-11")
        fake.run(540, "2027-01-15T10:20:00Z")
        fake.pr(70, "2026-12", "2027-01-15T10:40:00Z")
        ev, v = check(fake, "2027-01-17T16:37:00Z")
        self.assertEqual((ev.period, v.classification), ("2026-12", wd.RELEASE_PR_PENDING_REVIEW))


@unittest.skipIf(yaml is None, "PyYAML not available")
class TestDryRun(unittest.TestCase):

    def test_17_dry_run_makes_no_github_writes(self):
        fake = FakeGitHub()
        fake.run(550, "2026-12-15T17:14:00Z", conclusion="failure", failed_step="Set up Python")
        for argv in ((), ("--dry-run",), ("--dry-run", "--as-of", "2026-12-17")):
            with self.subTest(argv=argv):
                code, out, _, summary = run_main(fake, *argv)
                self.assertEqual(code, 0)
                self.assertEqual(fake.writes, [])
                for needed in ("dry run (no GitHub writes)", "Expected reference period:** 2026-11",
                               "Scheduled runs this cycle", "Release PRs for 2026-11",
                               "data/outputs/releases.json on main", "registry/unavailable_periods.json",
                               "Classification:** `SCHEDULED_RUN_FAILED`",
                               "Issue action:** create"):
                    self.assertIn(needed, out)
                self.assertEqual(out.strip(), summary.strip())

    def test_dry_run_client_refuses_writes_outright(self):
        gh = wd.GitHubClient(REPO, FakeGitHub(), allow_writes=False)
        with self.assertRaises(wd.WatchdogError):
            gh.post("/issues", {"title": "x"})

    def test_replayed_dates_cannot_notify(self):
        fake = FakeGitHub()
        code, _, err, _ = run_main(fake, "--notify", "--as-of", "2026-12-17")
        self.assertEqual((code, fake.writes), (2, []))
        self.assertIn("dry-run", err)


@unittest.skipIf(yaml is None, "PyYAML not available")
class TestNoPublicationAuthority(unittest.TestCase):
    """18: no reruns, merges, deployment or repository writes."""

    def test_client_permits_only_issue_creation_and_comments(self):
        sent = []

        def accepts_anything(method, path, body):
            sent.append((method, path))
            return 201, {}
        gh = wd.GitHubClient(REPO, accepts_anything, allow_writes=True)
        gh.post("/issues", {})
        gh.post("/issues/5/comments", {})
        self.assertEqual(len(sent), 2)
        for suffix in ("/actions/runs/1/rerun", "/actions/runs/1/rerun-failed-jobs",
                       "/actions/workflows/7/dispatches", "/pulls/1/merge",
                       "/pulls/1/reviews", "/merges", "/deployments", "/dispatches",
                       "/git/refs", "/issues/1/labels", "/contents/data/outputs/releases.json"):
            with self.subTest(suffix=suffix), self.assertRaises(wd.WatchdogError):
                gh.post(suffix, {})
        self.assertEqual(len(sent), 2, "a refused write must never be sent")
        self.assertFalse(hasattr(gh, "put") or hasattr(gh, "patch") or hasattr(gh, "delete"))

    def test_module_sends_only_get_and_post(self):
        methods = set(re.findall(r'_send\("([A-Z]+)"', MODULE.read_text()))
        self.assertEqual(methods, {"GET", "POST"})
        self.assertEqual(re.findall(r"\b(PUT|PATCH|DELETE)\b", MODULE.read_text()), [])

    def test_module_writes_no_local_files_except_the_run_summary(self):
        tree = ast.parse(MODULE.read_text())
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
        names = {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
                 for n in calls}
        self.assertFalse(names & {"write_text", "write_bytes", "dump", "mkdir", "unlink",
                                  "rmtree", "run", "Popen", "system"})
        opens = [n for n in calls if getattr(n.func, "id", "") == "open"]
        self.assertEqual(len(opens), 1)
        self.assertIn("GITHUB_STEP_SUMMARY", ast.get_source_segment(MODULE.read_text(),
                                                                   _enclosing(tree, opens[0])))

    #: The only repository modules the watchdog may import. Both are
    #: standard-library-only policy modules, not pipeline code: the watchdog
    #: exists to report failures of the pipeline and its Python setup, so it
    #: must not depend on either.
    #:
    #: `scripts.publication_hold` was added with the hold. The watchdog needs
    #: its receipt format and the policy path to recognise a held cycle, and
    #: re-implementing either here would mean two definitions of the same
    #: evidence that could drift apart. tests/test_python_runtime_policy.py
    #: keeps it dependency-free, by the same rule that keeps this module so.
    #: `scripts.workflow_shape` answers structural questions about a
    #: workflow using the standard library alone, so the watchdog can
    #: authenticate the gate without PyYAML and still run when
    #: dependency installation is what has broken.
    ALLOWED_REPO_IMPORTS = {"scripts.unavailable_periods",
                            "scripts.publication_hold",
                            "scripts.workflow_shape"}

    def test_module_is_independent_of_the_pipeline(self):
        imported = set()
        for node in ast.walk(ast.parse(MODULE.read_text())):
            if isinstance(node, ast.ImportFrom):
                imported.add(node.module)
            elif isinstance(node, ast.Import):
                imported |= {a.name for a in node.names}
        repo_modules = {m for m in imported if m and m.split(".")[0] in ("scripts", "dmi_pipeline",
                                                                       "dmi_calculator")}
        self.assertEqual(repo_modules, self.ALLOWED_REPO_IMPORTS)

    def test_the_allowed_imports_are_themselves_dependency_free(self):
        """Non-vacuity: the allowance must not smuggle in a dependency."""
        import sys
        for module in self.ALLOWED_REPO_IMPORTS:
            path = ROOT / (module.replace(".", "/") + ".py")
            with self.subTest(module=module):
                self.assertTrue(path.is_file(), f"{module} does not exist")
                for node in ast.walk(ast.parse(path.read_text())):
                    names = []
                    if isinstance(node, ast.ImportFrom) and node.module:
                        names = [node.module]
                    elif isinstance(node, ast.Import):
                        names = [a.name for a in node.names]
                    for name in names:
                        top = name.split(".")[0]
                        if name in self.ALLOWED_REPO_IMPORTS:
                            continue
                        self.assertIn(
                            top, sys.stdlib_module_names,
                            f"{module} imports {name}; a module the watchdog "
                            "imports must stay standard-library only")

    def test_workflow_permissions_and_triggers(self):
        doc = yaml.safe_load(WATCHDOG_WORKFLOW.read_text())
        self.assertEqual(doc["permissions"], {"contents": "read", "actions": "read",
                                              "pull-requests": "read", "issues": "write"})
        on = doc.get("on", doc.get(True))
        self.assertEqual(set(on), {"schedule", "workflow_dispatch"})
        self.assertEqual(on["schedule"], [{"cron": "37 16 17-28 * *"}])
        self.assertIs(on["workflow_dispatch"]["inputs"]["notify"]["default"], False)
        for job in doc["jobs"].values():
            self.assertEqual(job["runs-on"], "ubuntu-latest")
            self.assertNotIn("permissions", job)

    def test_workflow_holds_no_secrets_and_cannot_deploy(self):
        text = WATCHDOG_WORKFLOW.read_text()
        self.assertNotIn("secrets.", text)
        doc = yaml.safe_load(text)
        steps = [s for job in doc["jobs"].values() for s in job["steps"]]
        code = "\n".join(line for s in steps for line in str(s.get("run", "")).splitlines()
                         if not line.strip().startswith("#"))
        for forbidden in ("ssh", "rsync", "scp", "sftp", "deploy", "gh workflow", "gh run",
                          "gh pr", "gh api", "git push", "git commit", "curl", "rerun",
                          "finalize_release", "compute_dmi", "test_bls_api", "prepare_deployment"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, code)
        uses = {str(s.get("uses", "")).split("@")[0] for s in steps if s.get("uses")}
        self.assertEqual(uses, {"actions/checkout"})
        checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout"))
        self.assertIs(checkout["with"]["persist-credentials"], False)

    def test_watchdog_is_not_a_deployment_workflow(self):
        from tests import test_monthly_workflow_safety as safety
        self.assertIn(WATCHDOG_WORKFLOW, safety.ALL_WORKFLOWS)
        self.assertNotIn(WATCHDOG_WORKFLOW, safety.DEPLOY_WORKFLOWS)
        deploy = (WORKFLOWS / "deploy_production.yml").read_text()
        self.assertNotIn("monthly_release_watchdog", deploy)
        self.assertNotIn("workflow_run", WATCHDOG_WORKFLOW.read_text())

    def test_reminder_workflow_keeps_its_own_job(self):
        reminder = (WORKFLOWS / "release_gate_reminder.yml").read_text()
        self.assertNotIn("watchdog", reminder)
        self.assertNotIn("gh pr comment", WATCHDOG_WORKFLOW.read_text())


@unittest.skipIf(yaml is None, "PyYAML not available")
class TestWorkflowWiring(unittest.TestCase):
    """The workflow's shell picks the mode; run it against a stub python."""

    def run_step(self, event, as_of="", notify=""):
        doc = yaml.safe_load(WATCHDOG_WORKFLOW.read_text())
        step = next(s for s in doc["jobs"]["watch"]["steps"]
                    if s["name"] == "Check this month's release preparation")
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "python3"
            stub.write_text('#!/bin/sh\necho "$@"\n')
            stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
            env = {"PATH": f"{tmp}:{os.environ['PATH']}", "EVENT_NAME": event,
                   "INPUT_AS_OF": as_of, "INPUT_NOTIFY": notify}
            out = subprocess.run(["bash", "-e", "-c", step["run"]], env=env,
                                 capture_output=True, text=True, check=True)
        return out.stdout.split()

    def test_scheduled_runs_notify(self):
        self.assertEqual(self.run_step("schedule"),
                         ["-m", "scripts.monthly_release_watchdog", "--notify"])

    def test_manual_runs_default_to_dry_run(self):
        self.assertEqual(self.run_step("workflow_dispatch", notify="false")[-1], "--dry-run")
        self.assertEqual(self.run_step("workflow_dispatch")[-1], "--dry-run")

    def test_manual_notify_must_be_ticked(self):
        self.assertEqual(self.run_step("workflow_dispatch", notify="true")[-1], "--notify")

    def test_replayed_date_is_always_a_dry_run(self):
        args = self.run_step("workflow_dispatch", as_of="2026-12-17", notify="true")
        self.assertEqual(args[-3:], ["--as-of", "2026-12-17", "--dry-run"])
        self.assertNotIn("--notify", args)

    def test_classification_relies_on_real_step_names(self):
        names = monthly_step_names()
        for step in (wd.FETCH_STEP, wd.CREATE_PR_STEP, "Set up Python"):
            self.assertIn(step, names)
        monthly = yaml.safe_load((WORKFLOWS / "monthly_dmi.yml").read_text())
        on = monthly.get("on", monthly.get(True))
        self.assertEqual(on["schedule"], [{"cron": "17 10 15 * *"}],
                         "the watchdog's grace period assumes the 15th at 10:17 UTC")
        create = next(s for s in monthly["jobs"]["prepare-dmi"]["steps"]
                      if s["name"] == wd.CREATE_PR_STEP)["with"]
        self.assertEqual(create["title"],
                         "DMI Release: ${{ steps.period.outputs.period }} (not deployed)")
        self.assertEqual(create["branch"], "release/${{ steps.period.outputs.period }}")
        self.assertEqual(set(create["labels"].split()) & wd.RELEASE_LABELS, wd.RELEASE_LABELS)


def _enclosing(tree, target):
    """The innermost function definition containing ``target``."""
    best = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and any(n is target for n in ast.walk(node)):
            if best is None or node.lineno > best.lineno:
                best = node
    return best


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# H05 / H06: the publication hold, as the watchdog sees it.
#
# The question these answer is not "is there a hold?" — the watchdog can read
# today's policy and would always say yes. It is "did THIS cycle's run take a
# hold decision, and can it prove it?" A hold declared today must not
# retrospectively excuse a release that went missing last month, and a
# successful run with no release PR must not become a pass just because a
# policy file exists. So every held classification is reached from evidence
# the run itself recorded, and each requirement below has a case that removes
# exactly that evidence and shows the classification change.
# ---------------------------------------------------------------------------

def held_december(fake, *, period="2026-11", run_id=511, attempt=1,
                  created=None, **kwargs):
    """A December cycle in which the hold denied preparing November."""
    if created is None:
        year, month = (int(x) for x in period.split("-"))
        month += 1
        if month == 13:
            year, month = year + 1, 1
        created = f"{year:04d}-{month:02d}-15T10:20:00Z"
    # Keywords that describe the RUN and its gate job, as distinct from the
    # receipt text the gate wrote. Everything else goes to hold_log.
    run_keys = ("path", "head_sha", "job_head_sha", "job_status",
                "job_conclusion", "hold_steps", "event", "branch")
    run_kw = {k: kwargs.pop(k) for k in run_keys if k in kwargs}
    # The gate writes its receipt at GITHUB_SHA -- the revision of the run
    # executing it -- so an unpinned fixture follows the run, and follows it
    # even when a caller rewrites the run's commit after this returns. That
    # rewrite is what `round3.py` does, and a receipt that stayed behind would
    # describe a state the real gate cannot produce. A test that wants the
    # two to disagree passes `revision=` and gets a fixed receipt.
    pinned = "revision" in kwargs
    started_at = kwargs.pop("revision", None) or run_kw.get("head_sha") \
        or "c" * 40

    def render(revision, _kwargs=dict(kwargs)):
        return hold_log(period, run_id, attempt, revision=revision, **_kwargs)

    render.run_id = run_id
    fake.run(run_id, created, hold=render(started_at), attempt=attempt,
             **run_kw)
    if not pinned:
        # Unpinned: the receipt follows this run's commit, as the gate's own
        # receipt does. See FakeGitHub._current_log for why, and for what
        # happens when a test edits the text instead.
        job = fake.jobs[run_id][0]
        fake.follow[job["id"]] = (render, started_at, fake.logs[job["id"]])
    return run_id


class TestPublicationHeldClassification(unittest.TestCase):
    """H05: a held cycle is recognised, and only on positive evidence."""

    def test_a_held_cycle_is_classified_and_is_not_an_alert(self):
        fake = FakeGitHub()
        held_december(fake)
        ev, verdict = check(fake)
        self.assertEqual(verdict.classification, wd.PUBLICATION_HELD, verdict.reason)
        self.assertFalse(verdict.alert)
        self.assertIn("denied preparing a release", verdict.reason)

    def test_the_receipt_is_reported_with_the_cycle_it_names(self):
        fake = FakeGitHub()
        held_december(fake)
        ev, verdict = check(fake)
        report = wd.render(ev, verdict)
        self.assertIn("publication hold receipt: period=2026-11", report)
        self.assertIn("action=prepare_release", report)
        self.assertIn("policy/publication_hold.json on main", report)

    def test_a_held_month_is_not_an_unavailable_period(self):
        fake = FakeGitHub()
        held_december(fake)
        ev, verdict = check(fake)
        report = wd.render(ev, verdict)
        self.assertIn("neither missing official data nor a new unavailable "
                      "period", report)
        self.assertIn("registry/unavailable_periods.json", report)

    def test_capture_status_is_reported_as_unverified_not_as_fine(self):
        fake = FakeGitHub()
        held_december(fake)
        ev, verdict = check(fake)
        report = wd.render(ev, verdict)
        self.assertIn("capture happens privately, outside Actions", report)
        self.assertIn("unverified here", report)

    def test_a_hold_and_an_approved_gap_are_separate_facts(self):
        """H06: October 2026 is an approved gap; a hold does not absorb it."""
        fake = FakeGitHub()
        held_december(fake, period="2026-10", run_id=512)
        ev, verdict = check(fake, as_of=NOV)
        self.assertEqual(verdict.classification, wd.PUBLICATION_HELD, verdict.reason)
        report = wd.render(ev, verdict)
        self.assertIn("approved unavailable period", report)
        self.assertIn("neither establishes the other", report)

    def test_a_held_run_makes_no_write(self):
        fake = FakeGitHub()
        held_december(fake)
        code, out, err, summary = run_main(fake, "--notify")
        self.assertEqual(code, 0, err)
        self.assertEqual(fake.writes, [], "a held cycle needs no Issue")
        self.assertIn(wd.PUBLICATION_HELD, summary)


class TestAHeldClassificationNeedsEachPieceOfEvidence(unittest.TestCase):
    """H05: remove one requirement at a time and watch the verdict change."""

    def _verdict(self, **kwargs):
        fake = FakeGitHub()
        held_december(fake, **kwargs)
        return check(fake)

    def test_a_stale_marker_from_another_run_is_rejected(self):
        fake = FakeGitHub()
        # The gate's receipt names run 999; the run it sits in is 511.
        fake.run(511, "2026-12-15T10:20:00Z",
                 hold=hold_log("2026-11", 999, 1))
        ev, verdict = check(fake)
        self.assertEqual(verdict.classification, wd.RUN_SUCCEEDED_NO_RELEASE_PR)
        self.assertTrue(verdict.alert)
        self.assertIn("the receipt names run '999'", wd.render(ev, verdict))

    def test_a_marker_from_an_earlier_attempt_is_rejected(self):
        fake = FakeGitHub()
        fake.run(511, "2026-12-15T10:20:00Z", attempt=2,
                 hold=hold_log("2026-11", 511, 1), job_run_attempt=2)
        ev, verdict = check(fake)
        self.assertEqual(verdict.classification, wd.RUN_SUCCEEDED_NO_RELEASE_PR)
        self.assertIn("from an earlier attempt is stale", wd.render(ev, verdict))

    def test_a_receipt_for_another_period_is_rejected(self):
        fake = FakeGitHub()
        fake.run(511, "2026-12-15T10:20:00Z",
                 hold=hold_log("2026-07", 511, 1))
        ev, verdict = check(fake)
        self.assertEqual(verdict.classification, wd.RUN_SUCCEEDED_NO_RELEASE_PR)
        self.assertIn("names period '2026-07', not '2026-11'", wd.render(ev, verdict))

    def test_a_manual_run_does_not_stand_in_for_the_schedule(self):
        fake = FakeGitHub()
        fake.run(511, "2026-12-15T10:20:00Z", event="workflow_dispatch",
                 hold=hold_log("2026-11", 511, 1, requested_by="dispatch"))
        ev, verdict = check(fake)
        self.assertEqual(verdict.classification, wd.SCHEDULED_RUN_MISSING)
        self.assertTrue(verdict.alert)

    def test_a_gate_that_did_not_finish_is_rejected(self):
        fake = FakeGitHub()
        fake.run(511, "2026-12-15T10:20:00Z", conclusion="failure",
                 hold_step_conclusion="failure", hold=None)
        ev, verdict = check(fake)
        self.assertEqual(verdict.classification, wd.SCHEDULED_RUN_FAILED)
        self.assertIn("the hold decision did not complete", wd.render(ev, verdict))

    def test_a_gate_whose_log_carries_no_receipt_is_rejected(self):
        fake = FakeGitHub()
        fake.run(511, "2026-12-15T10:20:00Z",
                 hold="2026-12-15T10:18:00.0000000Z nothing to see here")
        ev, verdict = check(fake)
        self.assertEqual(verdict.classification, wd.RUN_SUCCEEDED_NO_RELEASE_PR)
        self.assertIn("carries no publication-hold receipt", wd.render(ev, verdict))

    def test_a_receipt_pasted_into_a_workflow_script_is_not_evidence(self):
        """Only what the gate PRINTED counts, never what a script contains."""
        fake = FakeGitHub()
        genuine = hold_log("2026-11", 511, 1)
        from scripts.publication_hold import RECEIPT_PREFIX
        receipt = next(line for line in genuine.splitlines()
                       if RECEIPT_PREFIX in line and "##[" not in line)
        bare = receipt.split("Z ", 1)[1]
        forged = "\n".join([
            "2026-12-15T10:18:00.0000000Z ##[group]Run echo " + bare,
            "2026-12-15T10:18:01.0000000Z \x1b[36;1mecho " + bare + "\x1b[0m",
            "2026-12-15T10:18:02.0000000Z ##[endgroup]",
            "2026-12-15T10:18:03.0000000Z Post job cleanup.",
        ])
        fake.run(511, "2026-12-15T10:20:00Z", hold=forged)
        ev, verdict = check(fake)
        self.assertEqual(verdict.classification, wd.RUN_SUCCEEDED_NO_RELEASE_PR)
        self.assertIn("carries no publication-hold receipt", wd.render(ev, verdict))

    def test_a_receipt_written_against_another_policy_is_rejected(self):
        fake = FakeGitHub()
        held_december(fake)
        fake.hold_policy = fake.hold_policy + b"\n"
        ev, verdict = check(fake)
        self.assertEqual(verdict.classification, wd.RUN_SUCCEEDED_NO_RELEASE_PR)
        self.assertIn("hashes to", wd.render(ev, verdict))

    def test_an_unreadable_policy_leaves_the_receipt_untrusted(self):
        fake = FakeGitHub()
        held_december(fake)
        fake.hold_policy = None
        ev, verdict = check(fake)
        self.assertEqual(verdict.classification, wd.RUN_SUCCEEDED_NO_RELEASE_PR)
        self.assertIn("no receipt can be trusted", wd.render(ev, verdict))

    def test_a_gate_log_that_cannot_be_read_leaves_it_unverified(self):
        fake = FakeGitHub()
        held_december(fake)
        fake.download_error = "signed URL expired"
        ev, verdict = check(fake)
        self.assertEqual(verdict.classification, wd.RUN_SUCCEEDED_NO_RELEASE_PR)
        self.assertIn("unverified", wd.render(ev, verdict))

    def test_a_run_that_opened_a_pr_is_not_held(self):
        fake = FakeGitHub()
        fake.run(511, "2026-12-15T10:20:00Z", hold=hold_log("2026-11", 511, 1),
                 prepared=True)
        ev, verdict = check(fake)
        self.assertNotEqual(verdict.classification, wd.PUBLICATION_HELD)


class TestAHoldNeverHidesARelease(unittest.TestCase):
    """H06: a release during the hold outranks every quieter verdict."""

    def test_an_open_release_pr_during_a_hold_is_an_alert(self):
        fake = FakeGitHub()
        held_december(fake)
        fake.pr(77, "2026-11", "2026-12-16T09:00:00Z")
        ev, verdict = check(fake)
        self.assertEqual(verdict.classification, wd.UNEXPECTED_RELEASE_DURING_HOLD)
        self.assertTrue(verdict.alert)
        self.assertIn("#77", wd.render(ev, verdict))

    def test_a_published_period_during_a_hold_is_an_alert(self):
        fake = FakeGitHub()
        held_december(fake)
        fake.manifest_ids = ["2026-11", "2026-09"]
        ev, verdict = check(fake)
        self.assertEqual(verdict.classification, wd.UNEXPECTED_RELEASE_DURING_HOLD)
        self.assertIn("is published in data/outputs/releases.json", verdict.reason)

    def test_the_alert_names_the_routes_the_hold_cannot_reach(self):
        fake = FakeGitHub()
        held_december(fake)
        fake.pr(77, "2026-11", "2026-12-16T09:00:00Z")
        ev, verdict = check(fake)
        report = wd.render(ev, verdict)
        self.assertIn("Do not merge or deploy it", report)
        self.assertIn("predates the hold", report)
        self.assertIn("cannot stop any of those on its own", report)

    def test_it_opens_an_issue(self):
        fake = FakeGitHub()
        held_december(fake)
        fake.pr(77, "2026-11", "2026-12-16T09:00:00Z")
        code, out, err, summary = run_main(fake, "--notify")
        self.assertEqual(code, 0, err)
        self.assertEqual([m for m, _ in fake.writes], ["POST"])
        self.assertEqual(len(fake.issues), 1)
        self.assertIn(wd.UNEXPECTED_RELEASE_DURING_HOLD, summary)
        self.assertIn(wd.UNEXPECTED_RELEASE_DURING_HOLD, fake.issues[0]["body"])


class TestTheHoldDoesNotRewriteHistory(unittest.TestCase):
    """H05/H06: a policy that exists today changes no past classification."""

    def test_a_failed_run_from_before_the_hold_stays_failed(self):
        fake = FakeGitHub()
        fake.run(511, "2026-12-15T10:20:00Z", conclusion="failure",
                 failed_step="Set up Python")
        ev, verdict = check(fake)
        self.assertEqual(verdict.classification, wd.SCHEDULED_RUN_FAILED)
        self.assertTrue(verdict.alert)
        self.assertIn("Set up Python", verdict.reason)

    def test_a_missing_run_from_before_the_hold_stays_missing(self):
        fake = FakeGitHub()
        ev, verdict = check(fake)
        self.assertEqual(verdict.classification, wd.SCHEDULED_RUN_MISSING)
        self.assertTrue(verdict.alert)

    def test_issue_42_regression_survives_the_hold(self):
        """A setup failure before CPI retrieval stays a failure for a gap month."""
        fake = FakeGitHub()
        fake.run(511, "2026-11-15T10:20:00Z", conclusion="failure",
                 failed_step="Set up Python")
        ev, verdict = check(fake, as_of=NOV)
        self.assertEqual(ev.period, "2026-10")
        self.assertTrue(ev.approved_unavailable)
        self.assertEqual(verdict.classification, wd.SCHEDULED_RUN_FAILED)
        self.assertIn("does not show the run reaching", verdict.reason)


class TestR52AReceiptMustBeAboutThisCycle(unittest.TestCase):
    """The independent review of 0e791f8, H05.

    OBSERVED: a receipt recording that ``deploy_production`` was held, and a
    receipt naming an unrelated ref, were both accepted as proof that the
    month's release preparation was held. Both returned PUBLICATION_HELD with
    no alert.

    Every held action gets a receipt and they all look alike. The watchdog
    checked period, run, attempt, status and policy digest — but not WHAT was
    held, WHO asked, WHICH workflow decided, or on WHICH ref. So a deployment
    receipt landing in the same job log excused a scheduled run that had
    prepared nothing, which is the one alert this watchdog exists to raise.
    """

    def _verdict(self, **options):
        fake = FakeGitHub()
        held_december(fake, **options)
        return check(fake)[1]

    def test_a_deployment_receipt_does_not_excuse_the_cycle(self):
        verdict = self._verdict(action="deploy_production")
        self.assertEqual(verdict.classification, wd.RUN_SUCCEEDED_NO_RELEASE_PR)
        self.assertTrue(verdict.alert)

    def test_an_unrelated_ref_does_not_excuse_the_cycle(self):
        verdict = self._verdict(ref="unrelated")
        self.assertEqual(verdict.classification, wd.RUN_SUCCEEDED_NO_RELEASE_PR)
        self.assertTrue(verdict.alert)

    def test_a_request_from_somebody_else_does_not_excuse_the_cycle(self):
        """Refused one step earlier, and still an alert.

        An explicit `workflow_dispatch` request for a held action is REFUSED
        by the gate, exit 2, and a refusal writes no receipt — a receipt
        describes a completed hold decision. So this case never reaches the
        requester check: the run has a succeeded gate step and no receipt,
        which is itself a problem and leaves the alerting classification.
        """
        verdict = self._verdict(requested_by="workflow_dispatch")
        self.assertEqual(verdict.classification, wd.RUN_SUCCEEDED_NO_RELEASE_PR)
        self.assertTrue(verdict.alert)

    def test_the_requester_field_is_checked_when_a_receipt_carries_one(self):
        """The check itself, on a receipt that does reach it.

        Reached by a receipt written for a scheduled hold and then altered,
        which is what a copied or forged marker would look like.
        """
        fake = FakeGitHub()
        run_id = held_december(fake)
        ev, _ = check(fake)
        run = next(r for r in ev.scheduled_runs if r.id == run_id)
        self.assertFalse(run.hold_problems, run.hold_problems)
        run.hold_problems.clear()
        run.hold_receipt = dict(run.hold_receipt,
                                requested_by="somebody_else")
        wd.check_hold_receipt(run, ev)
        self.assertTrue(any("somebody else's request" in p
                            for p in run.hold_problems), run.hold_problems)

    def test_a_receipt_from_another_workflow_is_checked(self):
        fake = FakeGitHub()
        run_id = held_december(fake)
        ev, _ = check(fake)
        run = next(r for r in ev.scheduled_runs if r.id == run_id)
        run.hold_problems.clear()
        run.hold_receipt = dict(
            run.hold_receipt,
            workflow="dmianalysis/dmi/.github/workflows/deploy_production.yml"
                     "@refs/heads/main")
        wd.check_hold_receipt(run, ev)
        self.assertTrue(any("not .github/workflows/monthly_dmi.yml" in p
                            for p in run.hold_problems), run.hold_problems)

    def test_a_gate_on_another_ref_is_checked(self):
        fake = FakeGitHub()
        run_id = held_december(fake)
        ev, _ = check(fake)
        run = next(r for r in ev.scheduled_runs if r.id == run_id)
        run.hold_problems.clear()
        run.hold_receipt = dict(
            run.hold_receipt,
            workflow="dmianalysis/dmi/.github/workflows/monthly_dmi.yml"
                     "@refs/heads/some-branch")
        wd.check_hold_receipt(run, ev)
        self.assertTrue(any("is not on 'main'" in p
                            for p in run.hold_problems), run.hold_problems)

    def test_each_refusal_says_which_requirement_failed(self):
        for options, phrase in (
            ({"action": "deploy_production"}, "was held, not"),
            ({"ref": "unrelated"}, "does not match the revision"),
            ({"requested_by": "workflow_dispatch"}, "carries no "
                                                    "publication-hold receipt"),
        ):
            with self.subTest(**options):
                fake = FakeGitHub()
                run_id = held_december(fake, **options)
                ev, _ = check(fake)
                run = next(r for r in ev.scheduled_runs if r.id == run_id)
                self.assertTrue(run.hold_problems)
                self.assertTrue(
                    any(phrase in problem for problem in run.hold_problems),
                    run.hold_problems)

    def test_the_correct_receipt_is_still_accepted(self):
        """Not vacuous: four new requirements, and a real receipt meets them."""
        verdict = self._verdict()
        self.assertEqual(verdict.classification, wd.PUBLICATION_HELD)
        self.assertFalse(verdict.alert)

    def test_a_ref_may_be_spelled_either_way(self):
        """GitHub writes `main` here and `refs/heads/main` there."""
        self.assertTrue(wd._ref_is("main", "main"))
        self.assertTrue(wd._ref_is("refs/heads/main", "main"))
        self.assertFalse(wd._ref_is("refs/tags/main", "main"))
        self.assertFalse(wd._ref_is("mainline", "main"))
        self.assertFalse(wd._ref_is("", "main"))
        self.assertFalse(wd._ref_is(None, "main"))

    def test_every_new_requirement_is_documented(self):
        doc = wd.check_hold_receipt.__doc__
        for phrase in ("prepare_release", "request from the schedule",
                       "monthly_dmi.yml", "names the branch the run is "
                       "recorded against"):
            self.assertIn(phrase, doc)


class TestR2TheHoldDecisionMustBeTheRightOnesDecision(unittest.TestCase):
    """H05/E01. A receipt from the wrong job or a lookalike workflow suppressed an alert.

    SUPERSEDED CONTRACT. The watchdog found the hold decision by looking for
    a step named ``HOLD_STEP`` in any job of the run, and accepted the
    receipt's workflow identity with ``WORKFLOW_PATH not in workflow_ref`` — a
    substring test. The second independent review renamed the emitting job to
    "Different job", and separately pointed the receipt at
    ``monthly_dmi.yml.backup``, and the watchdog reported ``PUBLICATION_HELD``
    with no alert both times. Neither demonstrated a deployment; both
    suppressed the monitoring that would have reported one.

    The stronger contract: the decision belongs to exactly one job named
    exactly ``HOLD_JOB``, and the receipt's workflow identity is compared
    component by component for equality.
    """

    def test_the_healthy_schedule_is_still_held_and_still_silent(self):
        """The control. Everything below is worthless without it."""
        fake = FakeGitHub()
        held_december(fake)
        _, verdict = check(fake)
        self.assertEqual(verdict.classification, "PUBLICATION_HELD")
        self.assertFalse(verdict.alert)

    def test_a_step_of_that_name_in_another_job_decides_nothing(self):
        fake = FakeGitHub()
        run_id = held_december(fake)
        fake.jobs[run_id][0]["name"] = "Different job"
        _, verdict = check(fake)
        self.assertTrue(verdict.alert)
        self.assertEqual(verdict.classification, "RUN_SUCCEEDED_NO_RELEASE_PR")

    def test_a_lookalike_workflow_path_is_not_this_workflow(self):
        fake = FakeGitHub()
        run_id = held_december(fake)
        job = fake.jobs[run_id][0]
        before = fake.materialise(job["id"])
        fake.logs[job["id"]] = before.replace("monthly_dmi.yml@",
                                              "monthly_dmi.yml.backup@")
        self.assertNotEqual(fake.logs[job["id"]], before)
        _, verdict = check(fake)
        self.assertTrue(verdict.alert)

    def test_two_jobs_of_the_right_name_are_ambiguous_not_resolved(self):
        """Which one decided cannot be guessed, so it is not guessed."""
        fake = FakeGitHub()
        run_id = held_december(fake)
        fake.jobs[run_id].append(dict(fake.jobs[run_id][0], id=99991))
        _, verdict = check(fake)
        self.assertTrue(verdict.alert)

    def test_the_workflow_ref_parser_compares_every_component(self):
        parsed = wd.parse_workflow_ref(
            "dmianalysis/dmi/.github/workflows/monthly_dmi.yml@refs/heads/main")
        self.assertEqual(parsed, ("dmianalysis/dmi",
                                  ".github/workflows/monthly_dmi.yml",
                                  "refs/heads/main"))

    def test_the_parser_refuses_shapes_it_cannot_compare(self):
        for value in ("", "no-at-sign", "a/b/.github/workflows/x.yml",
                      "a/b/.github/workflows/x.yml@",
                      "too/many/parts/.github/workflows/x.yml@main",
                      "a/b/.github/workflows/sub/x.yml@main",
                      "a/b/workflows/x.yml@main"):
            with self.subTest(value=value):
                self.assertIsNone(wd.parse_workflow_ref(value))

    def test_a_receipt_from_another_repository_decides_nothing_here(self):
        fake = FakeGitHub()
        run_id = held_december(fake)
        job = fake.jobs[run_id][0]
        fake.logs[job["id"]] = fake.materialise(job["id"]).replace(
            "dmianalysis/dmi/.github", "someone-else/dmi/.github")
        _, verdict = check(fake)
        self.assertTrue(verdict.alert)

    def test_the_lookalike_is_caught_by_equality_not_by_a_longer_denylist(self):
        """Any suffix, not just '.backup'. A denylist would need every one.

        The previous check could be defeated by any filename containing the
        real one. Equality is defeated by none of them, which is the reason to
        prefer it over patching the substring test.
        """
        for suffix in (".backup", ".old", ".yml", "-copy.yml", ".disabled"):
            with self.subTest(suffix=suffix):
                fake = FakeGitHub()
                run_id = held_december(fake)
                job = fake.jobs[run_id][0]
                fake.logs[job["id"]] = fake.materialise(job["id"]).replace(
                    "monthly_dmi.yml@", f"monthly_dmi.yml{suffix}@")
                _, verdict = check(fake)
                self.assertTrue(verdict.alert, suffix)


class TestR3AHoldNeedsAJobThatFinishedOnTheRightWorkflow(unittest.TestCase):
    """H05, E01: the third review suppressed the alert four ways.

    Each case returned PUBLICATION_HELD with alert=false. The watchdog read
    the gate STEP and the receipt, and never the job or the run those belong
    to. The fake client is part of the story: GitHub sends a path and head
    revision on every run, and a status and head revision on every job, and
    this fake sent none of them, so the contradicting fields were not there
    to compare.
    """

    def test_the_valid_held_cycle_is_still_held_and_still_silent(self):
        """The positive control the review kept. It must not regress."""
        fake = FakeGitHub()
        held_december(fake)
        ev, verdict = check(fake)
        self.assertEqual(verdict.classification, wd.PUBLICATION_HELD,
                         verdict.reason)
        self.assertFalse(verdict.alert)

    def test_a_cancelled_gate_job_leaves_the_cycle_undecided(self):
        fake = FakeGitHub()
        held_december(fake, job_conclusion="cancelled")
        ev, verdict = check(fake)
        self.assertTrue(verdict.alert)
        self.assertNotEqual(verdict.classification, wd.PUBLICATION_HELD)
        self.assertIn("concluded 'cancelled'", wd.render(ev, verdict))

    def test_a_gate_job_still_running_is_not_evidence(self):
        fake = FakeGitHub()
        held_december(fake, job_status="in_progress")
        ev, verdict = check(fake)
        self.assertTrue(verdict.alert)
        self.assertIn("not 'completed'", wd.render(ev, verdict))

    def test_two_gate_steps_are_contradictory_not_stronger(self):
        """A dict keeps only the last step of a name; the count is taken first."""
        fake = FakeGitHub()
        held_december(fake, hold_steps=2)
        ev, verdict = check(fake)
        self.assertTrue(verdict.alert)
        self.assertNotEqual(verdict.classification, wd.PUBLICATION_HELD)
        self.assertIn("steps named", wd.render(ev, verdict))

    def test_a_job_from_another_revision_decides_nothing_about_this_run(self):
        fake = FakeGitHub()
        held_december(fake, head_sha="a" * 40, job_head_sha="b" * 40)
        ev, verdict = check(fake)
        self.assertTrue(verdict.alert)
        self.assertIn("while the run is recorded against", wd.render(ev, verdict))

    def test_a_run_of_a_backup_copy_is_a_different_workflow(self):
        fake = FakeGitHub()
        held_december(fake, path=wd.WORKFLOW_PATH + ".backup")
        ev, verdict = check(fake)
        self.assertTrue(verdict.alert)
        self.assertIn("was started from", wd.render(ev, verdict))

    def test_a_run_with_no_recorded_revision_cannot_bind_its_receipt(self):
        fake = FakeGitHub()
        held_december(fake, head_sha="", job_head_sha="")
        ev, verdict = check(fake)
        self.assertTrue(verdict.alert)
        self.assertIn("no head revision", wd.render(ev, verdict))

    def test_the_job_and_run_revisions_agreeing_is_not_itself_a_hold(self):
        """Agreement is necessary, not sufficient: the receipt still rules."""
        fake = FakeGitHub()
        held_december(fake, head_sha="d" * 40, job_head_sha="d" * 40)
        ev, verdict = check(fake)
        self.assertEqual(verdict.classification, wd.PUBLICATION_HELD,
                         verdict.reason)
        self.assertFalse(verdict.alert)


class TestR4MonitoringNeedsCompleteAndConsistentEvidence(unittest.TestCase):
    """H05, E01: four more fake responses produced a clean hold.

    SUPERSEDED CONTRACT. The gate's revision was compared with the run's only
    when both were present and differed, jobs were collected only if they
    declared the gate step, and nothing checked which run or attempt a job
    said it belonged to. The fourth independent review got
    ``PUBLICATION_HELD`` with no alert from each of:

    * a gate job with **no** ``head_sha`` -- absence read as agreement;
    * a gate job reporting a **different** ``run_id``;
    * a gate job from a **different attempt** of the run;
    * a **second job named** ``Publication hold`` carrying no gate step,
      invisible because the collection filtered on the step first.

    A mismatched non-empty SHA already alerted, and still does.
    """

    def _held(self, **kwargs):
        fake = FakeGitHub()
        run_id = held_december(fake, **kwargs)
        job = fake.jobs[run_id][0]
        job["run_id"] = run_id
        job["run_attempt"] = 1
        return fake, run_id, job

    def _verdict(self, fake):
        return check(fake)[1]

    # -- incomplete or inconsistent evidence ------------------------------

    def test_a_gate_job_with_no_revision_alerts(self):
        fake, _, job = self._held()
        job.pop("head_sha")
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert)
        self.assertTrue(any("no head_sha" in p for p in verdict.notes),
                        verdict.notes)

    def test_a_gate_job_naming_another_run_alerts(self):
        fake, run_id, job = self._held()
        job["run_id"] = run_id + 12
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert)
        self.assertTrue(any("belongs to run" in p for p in verdict.notes),
                        verdict.notes)

    def test_a_gate_job_from_another_attempt_alerts(self):
        fake, _, job = self._held()
        job["run_attempt"] = 2
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert)
        self.assertTrue(any("attempt" in p for p in verdict.notes),
                        verdict.notes)

    def test_a_second_job_wearing_the_gates_name_alerts(self):
        """Even with no gate step, which is how it used to stay invisible."""
        fake, run_id, job = self._held()
        fake.jobs[run_id].append(dict(job, id=job["id"] + 98, steps=[]))
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert)
        self.assertTrue(any("jobs are named" in p for p in verdict.notes),
                        verdict.notes)

    def test_jobs_are_counted_by_name_before_steps_are_filtered(self):
        """The property the case above is an instance of."""
        fake, run_id, job = self._held()
        fake.jobs[run_id].append(dict(job, id=job["id"] + 98, steps=[]))
        evidence = check(fake)[0]
        run = next(r for r in evidence.scheduled_runs if r.id == run_id)
        self.assertEqual(len(run.named_hold_jobs), 2)
        self.assertEqual(len(run.hold_step_jobs), 1)

    # -- the policy and workflow bytes ------------------------------------

    def test_the_policy_is_read_at_the_revision_that_decided(self):
        fake, run_id, _ = self._held()
        evidence = check(fake)[0]
        run = next(r for r in evidence.scheduled_runs if r.id == run_id)
        self.assertEqual(evidence.hold_policy_ref, run.head_sha)
        self.assertIsNotNone(evidence.hold_policy_digest)
        self.assertIsNotNone(evidence.hold_workflow_digest)
        asked = [path for _, path, _ in fake.requests
                 if "/contents/policy/publication_hold.json" in path]
        self.assertTrue(asked, [p for _, p, _ in fake.requests])
        self.assertTrue(
            all(f"ref={run.head_sha}" in path for path in asked),
            f"the policy was not requested at {run.head_sha}: {asked}")
        self.assertFalse(
            any(f"ref={wd.DEFAULT_BRANCH}" in path for path in asked),
            "the policy was read from the branch, which moves")
        workflow = [path for _, path, _ in fake.requests
                    if wd.WORKFLOW_PATH in path and "/contents/" in path]
        self.assertTrue(workflow)
        self.assertTrue(all(f"ref={run.head_sha}" in p for p in workflow),
                        workflow)

    def test_a_gate_workflow_absent_at_that_revision_alerts(self):
        fake, _, _ = self._held()
        fake.hold_workflow = None
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert)
        self.assertTrue(any("gate workflow" in p for p in verdict.notes),
                        verdict.notes)

    # -- the neighbouring cases that must keep working --------------------

    def test_a_valid_held_cycle_is_still_held_and_still_silent(self):
        fake, _, _ = self._held()
        verdict = self._verdict(fake)
        self.assertEqual(verdict.classification, "PUBLICATION_HELD")
        self.assertFalse(verdict.alert, verdict.notes)

    def test_a_mismatched_nonempty_revision_still_alerts(self):
        fake, _, job = self._held()
        job["head_sha"] = "1" * 40
        self.assertTrue(self._verdict(fake).alert)

    def test_a_job_that_omits_run_metadata_is_not_evidence_of_a_hold(self):
        """REVERSED IN ROUND 6, on the fifth review's finding.

        Round four wrote the opposite of this test: GitHub always sends
        `run_id` and `run_attempt`, so an alert invented from an unsent field
        would make the watchdog cry wolf. The reasoning was wrong in a way
        worth keeping on the record. "The API always sends it" is an
        assumption about the source, and a watchdog whose job is to notice
        that the evidence does not add up cannot grant the source the benefit
        of the doubt about the very fields the evidence rests on. An absent
        `run_id` is indeed not a contradicting `run_id` -- it is no evidence
        at all, and a hold asserted on no evidence is the thing being
        watched for.

        The review removed each identifier in turn and got a clean hold every
        time. Each is now required, separately, with its own sentence.
        """
        for field in ("run_id", "run_attempt"):
            with self.subTest(field=field):
                fake, _, job = self._held()
                job.pop(field)
                verdict = self._verdict(fake)
                self.assertTrue(verdict.alert, verdict.notes)
                self.assertNotEqual(verdict.classification, "PUBLICATION_HELD")
                self.assertTrue(
                    any(f"records no {field}" in note for note in verdict.notes),
                    verdict.notes)

    def test_a_run_that_omits_its_own_attempt_is_not_evidence_of_a_hold(self):
        fake, _, _ = self._held()
        fake.runs[0].pop("run_attempt")
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert, verdict.notes)
        self.assertTrue(any("records no attempt number" in n
                            for n in verdict.notes), verdict.notes)

    def test_a_gate_step_still_running_cannot_have_concluded(self):
        fake, _, job = self._held()
        step = next(s for s in job["steps"] if s["name"] == wd.HOLD_STEP)
        step["status"] = "in_progress"
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert, verdict.notes)
        self.assertTrue(any("has not completed has not decided" in n
                            for n in verdict.notes), verdict.notes)

    def test_a_mutable_revision_is_refused_before_any_lookup(self):
        fake, _, job = self._held()
        job["head_sha"] = fake.runs[0]["head_sha"] = "main"
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert, verdict.notes)
        self.assertTrue(any("branch name and not a commit" in n
                            for n in verdict.notes), verdict.notes)

    def test_empty_workflow_bytes_are_not_the_gate(self):
        fake, _, _ = self._held()
        fake.hold_workflow = b""
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert, verdict.notes)
        self.assertTrue(any("is empty" in n for n in verdict.notes),
                        verdict.notes)

    def test_an_unrelated_workflow_is_not_the_gate(self):
        fake, _, _ = self._held()
        fake.hold_workflow = b"name: unrelated\non: workflow_dispatch\njobs: {}\n"
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert, verdict.notes)
        self.assertTrue(any("declares no" in n for n in verdict.notes),
                        verdict.notes)

    def test_a_gate_without_a_schedule_is_not_the_monthly_gate(self):
        fake, _, _ = self._held()
        fake.hold_workflow = (
            f"name: x\non: workflow_dispatch\njobs:\n  hold:\n"
            f"    name: {wd.HOLD_JOB}\n    steps:\n"
            f"      - name: {wd.HOLD_STEP}\n".encode())
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert, verdict.notes)
        self.assertTrue(any("declares no schedule" in n for n in verdict.notes),
                        verdict.notes)

    def test_the_real_gate_yaml_is_accepted_as_the_gate(self):
        """The positive control for all four content checks above.

        The bytes are the repository's own workflow file, so a check that
        rejected everything would fail here.
        """
        from scripts import monthly_release_watchdog as m
        payload = (ROOT / wd.WORKFLOW_PATH).read_bytes()
        self.assertIsNone(m._hold_workflow_fault(payload))

    def test_a_receipt_without_an_immutable_revision_is_refused(self):
        fake, _, _ = self._held()
        fake.logs[5111] = fake.materialise(5111).replace(
            " revision=" + "c" * 40, "").replace(
            "DMI-PUBLICATION-HELD v2", "DMI-PUBLICATION-HELD v1")
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert, verdict.notes)
        self.assertTrue(any("no immutable revision" in n
                            for n in verdict.notes), verdict.notes)

    def test_a_receipt_naming_a_branch_instead_of_a_commit_is_refused(self):
        """A receipt must name a commit, not a moving reference."""
        fake, _, _ = self._held()
        fake.logs[5111] = fake.materialise(5111).replace(
            "revision=" + "c" * 40, "revision=main")
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert, verdict.notes)
        self.assertTrue(any("is not a commit" in n for n in verdict.notes),
                        verdict.notes)

    def test_a_receipt_naming_a_revision_whose_gate_is_absent_is_refused(self):
        fake, _, _ = self._held()
        fake.hold_workflow = None
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert, verdict.notes)

    def test_a_receipt_written_against_another_policy_is_refused(self):
        """Neighbouring case: the digest must match the bytes at that ref."""
        fake, _, _ = self._held()
        fake.hold_policy = json.dumps({"hold": True, "changed": True}).encode()
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert, verdict.notes)
        self.assertTrue(any("hashes to" in n for n in verdict.notes),
                        verdict.notes)

    def test_a_missing_schedule_is_still_reported_as_one(self):
        fake = FakeGitHub()
        verdict = self._verdict(fake)
        self.assertNotEqual(verdict.classification, "PUBLICATION_HELD")

    def test_a_release_of_the_very_month_that_was_held_still_alerts(self):
        """The held cycle denied preparing 2026-11, so 2026-11 appearing in
        the manifest is the contradiction -- a later month is not."""
        fake, _, _ = self._held()
        fake.manifest_ids = ["2026-11"] + fake.manifest_ids
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert, verdict.notes)


class TestR6TheGateMustActuallyDecide(unittest.TestCase):
    """Authenticating the gate as wiring, not as a set of labels.

    Round six searched the workflow text for the job name, the step name and
    the word ``schedule:``. The sixth independent review satisfied all three
    without a gate existing at all.
    """

    GATE = WORKFLOWS / "monthly_dmi.yml"

    def _held(self, **kwargs):
        fake = FakeGitHub()
        run_id = held_december(fake, **kwargs)
        return fake, run_id

    def _verdict(self, fake):
        return check(fake, as_of=DEC)[1]

    # -- the structural reading ---------------------------------------------

    def test_the_repositorys_own_gate_authenticates(self):
        """The positive control: this check must not pass by refusing all."""
        self.assertIsNone(wd._hold_workflow_fault(self.GATE.read_bytes()))

    def test_every_workflow_in_the_repository_parses(self):
        for path in sorted(WORKFLOWS.glob("*.yml")):
            with self.subTest(workflow=path.name):
                text = path.read_text()
                self.assertIn("jobs", shape.top_level(text))
                self.assertTrue(shape.jobs(text))

    def test_a_step_that_only_echoes_has_decided_nothing(self):
        payload = self.GATE.read_bytes().replace(
            b"python3 -m scripts.publication_hold decide",
            b"echo disconnected")
        self.assertNotEqual(payload, self.GATE.read_bytes())
        fault = wd._hold_workflow_fault(payload)
        self.assertIsNotNone(fault)
        self.assertIn("does not invoke", fault)

    def test_an_echoing_gate_alerts_through_the_watchdog(self):
        fake, _ = self._held()
        fake.hold_workflow = fake.hold_workflow.replace(
            b"python3 -m scripts.publication_hold decide",
            b"echo disconnected")
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert, verdict.notes)

    def test_labels_in_a_comment_are_not_a_gate(self):
        payload = (b"on: workflow_dispatch\njobs: {}\n"
                   b"# schedule: Publication hold "
                   b"Decide against the publication hold\n")
        self.assertIsNotNone(wd._hold_workflow_fault(payload))

    def test_comment_labels_alert_through_the_watchdog(self):
        fake, _ = self._held()
        fake.hold_workflow = (
            b"on: workflow_dispatch\njobs: {}\n"
            b"# schedule: Publication hold "
            b"Decide against the publication hold\n")
        self.assertTrue(self._verdict(fake).alert)

    def test_a_commented_out_command_has_not_run(self):
        """The invocation must survive comment stripping inside the body."""
        payload = self.GATE.read_bytes().replace(
            b"          python3 -m scripts.publication_hold decide",
            b"          # python3 -m scripts.publication_hold decide\n"
            b"          echo nothing")
        fault = wd._hold_workflow_fault(payload)
        self.assertIsNotNone(fault)
        self.assertIn("does not invoke", fault)

    def test_a_hash_inside_an_expression_is_not_a_comment(self):
        """Stripping must not eat real content, or every gate would fail."""
        self.assertEqual(
            shape.strip_comment('run: echo "${{ x }} # not a comment"'),
            'run: echo "${{ x }} # not a comment"')
        self.assertEqual(shape.strip_comment("run: a # tail"), "run: a ")
        self.assertEqual(shape.strip_comment("# whole line"), "")

    def test_the_gate_step_must_sit_inside_the_gate_job(self):
        payload = (b"on:\n  schedule:\n    - cron: '0 0 1 * *'\n"
                   b"jobs:\n  other:\n    name: Something else\n"
                   b"    steps:\n"
                   b"      - name: Decide against the publication hold\n"
                   b"        run: python3 -m scripts.publication_hold decide\n")
        fault = wd._hold_workflow_fault(payload)
        self.assertIsNotNone(fault)
        self.assertIn("no job named", fault)

    # -- one commit across receipt, run, job and lookup ----------------------

    def test_a_receipt_naming_another_commit_alerts(self):
        fake, run_id = self._held(revision="d" * 40, head_sha="c" * 40)
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert, verdict.notes)
        self.assertTrue(any("must be one commit" in n for n in verdict.notes),
                        verdict.notes)

    def test_a_job_naming_another_commit_alerts(self):
        fake, run_id = self._held(revision="c" * 40, head_sha="c" * 40,
                                  job_head_sha="d" * 40)
        self.assertTrue(self._verdict(fake).alert)

    def test_one_commit_everywhere_stays_quiet(self):
        """The positive control for the equality requirement."""
        fake, _ = self._held(revision="c" * 40, head_sha="c" * 40)
        verdict = self._verdict(fake)
        self.assertEqual(verdict.classification, "PUBLICATION_HELD")
        self.assertFalse(verdict.alert, verdict.notes)

    def test_an_unpinned_receipt_follows_the_run(self):
        """A rewritten run commit must not strand the receipt behind it.

        The gate writes its receipt at the GITHUB_SHA of the run executing
        it, so the two cannot disagree by accident. Fixtures that rewrite the
        run's commit afterwards would otherwise build a state the real gate
        cannot produce, and the pinned drivers do exactly that.
        """
        fake, run_id = self._held()
        job = fake.jobs[run_id][0]
        job["head_sha"] = fake.runs[0]["head_sha"] = "a" * 40
        fake.runs[0]["path"] = wd.WORKFLOW_PATH
        evidence, verdict = check(fake, as_of=DEC)
        run = next(r for r in evidence.scheduled_runs if r.id == run_id)
        self.assertEqual((run.hold_receipt or {}).get("revision"), "a" * 40)
        self.assertEqual(verdict.classification, "PUBLICATION_HELD")
        self.assertFalse(verdict.alert, verdict.notes)

    def test_an_edited_receipt_is_not_overwritten_by_following(self):
        """An explicit edit wins; following only fills an untouched log."""
        fake, run_id = self._held()
        job = fake.jobs[run_id][0]
        fake.logs[job["id"]] = fake.materialise(job["id"]).replace(
            "revision=" + "c" * 40, "revision=main")
        verdict = self._verdict(fake)
        self.assertTrue(verdict.alert, verdict.notes)
        self.assertTrue(any("is not a commit" in n for n in verdict.notes),
                        verdict.notes)


class TestWorkflowShapeReadsStructureNotText(unittest.TestCase):
    """The stdlib-only reader behind gate authentication.

    Not a YAML parser, and it must not be mistaken for one. These tests pin
    the questions it does answer, including the two ways text searching was
    fooled: a comment carrying the labels, and a command commented out inside
    a step body.
    """

    def test_quotes_protect_a_hash(self):
        self.assertEqual(shape.strip_comment("a: 'x # y'"), "a: 'x # y'")
        self.assertEqual(shape.strip_comment('a: "x # y"'), 'a: "x # y"')
        self.assertEqual(shape.strip_comment("a: b#c"), "a: b#c")
        self.assertEqual(shape.strip_comment("a: b #c"), "a: b ")

    def test_a_block_scalar_is_joined_and_stripped(self):
        text = ("jobs:\n  j:\n    name: J\n    steps:\n"
                "      - name: S\n        run: |\n"
                "          first\n          # commented\n          second\n")
        steps = shape.steps(text, "j")
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["name"], "S")
        self.assertEqual(steps[0]["run"], "first\nsecond")

    def test_an_inline_run_is_read(self):
        text = ("jobs:\n  j:\n    name: J\n    steps:\n"
                "      - name: S\n        run: echo hello\n")
        self.assertEqual(shape.steps(text, "j")[0]["run"], "echo hello")

    def test_several_steps_are_kept_apart(self):
        text = ("jobs:\n  j:\n    name: J\n    steps:\n"
                "      - name: one\n        run: a\n"
                "      - name: two\n        run: b\n")
        self.assertEqual([(x["name"], x["run"]) for x in shape.steps(text, "j")],
                         [("one", "a"), ("two", "b")])

    def test_a_job_name_deeper_than_the_job_is_not_the_jobs(self):
        text = ("jobs:\n  j:\n    steps:\n      - name: a step\n")
        self.assertEqual(shape.jobs(text), {"j": None})

    def test_an_absent_block_is_empty_not_an_error(self):
        self.assertEqual(shape.block("jobs:\n  j:\n", "on", "schedule"), [])
        self.assertEqual(shape.jobs("name: x\n"), {})
        self.assertEqual(shape.steps("jobs:\n  j:\n", "j"), [])

    def test_the_repositorys_own_workflows_read_consistently(self):
        """Against PyYAML, which the watchdog may not import but tests may."""
        for path in sorted(WORKFLOWS.glob("*.yml")):
            with self.subTest(workflow=path.name):
                text = path.read_text()
                document = yaml.safe_load(text)
                expected = {
                    job: (body or {}).get("name")
                    for job, body in (document.get("jobs") or {}).items()}
                self.assertEqual(shape.jobs(text), expected)
                scheduled = "schedule" in (
                    document.get("on", document.get(True)) or {})
                self.assertEqual(bool(shape.block(text, "on", "schedule")),
                                 scheduled)

    def test_every_gate_step_matches_pyyaml(self):
        text = (WORKFLOWS / "monthly_dmi.yml").read_text()
        document = yaml.safe_load(text)
        for job_id, body in document["jobs"].items():
            with self.subTest(job=job_id):
                expected = [step.get("name")
                            for step in (body.get("steps") or [])]
                self.assertEqual([x.get("name")
                                  for x in shape.steps(text, job_id)],
                                 expected)
        gate = next(x for x in shape.steps(text, "hold")
                    if x["name"] == wd.HOLD_STEP)
        reference = next(s for s in document["jobs"]["hold"]["steps"]
                         if s["name"] == wd.HOLD_STEP)
        self.assertIn("scripts.publication_hold", gate["run"])
        self.assertIn("scripts.publication_hold", reference["run"])


class TestR71TheGateIsTheReviewedInvocation(unittest.TestCase):
    """H05/E01: the gate step must run the reviewed command, not contain it.

    Round seven authenticated the gate by asking whether its command carried
    ``scripts.publication_hold`` and ``decide`` anywhere. The seventh
    independent review answered that with ``echo`` followed by the command's
    own text, kept a receipt that agreed about the commit, and watched the
    watchdog stay quiet. Printing a command and running it are the same thing
    to a substring search, so the command is now matched token for token.

    The third row of the review's own probe is `test_an_echo_of_the_command_
    text_alerts_with_a_matching_receipt`; the genuine hold beside it is the
    positive control that a check refusing everything would fail.
    """

    GATE = WORKFLOWS / "monthly_dmi.yml"
    LINE = b"python3 -m scripts.publication_hold decide"

    def setUp(self):
        self.gate = self.GATE.read_bytes()
        # The substitutions below rest on this: one invocation, one place.
        self.assertEqual(self.gate.count(self.LINE), 1)

    def _instead(self, replacement: bytes) -> bytes:
        payload = self.gate.replace(self.LINE, replacement)
        self.assertNotEqual(payload, self.gate)
        return payload

    def _verdict(self, payload):
        """The watchdog's verdict on a held December whose gate is `payload`.

        The receipt is left alone: it names the same commit it always did, so
        a row that alerts here alerts on the workflow bytes and nothing else.
        """
        fake = FakeGitHub()
        held_december(fake, revision="c" * 40)
        fake.hold_workflow = payload
        return check(fake, as_of=DEC)[1]

    # -- the reviewed command, and only it ----------------------------------

    def test_the_repositorys_own_gate_still_authenticates(self):
        """Positive control. Every refusal below is worthless without it."""
        self.assertIsNone(wd._hold_workflow_fault(self.gate))

    def test_a_genuine_hold_is_still_quiet(self):
        """The review's first row: the checked-in gate, correctly silent."""
        verdict = self._verdict(self.gate)
        self.assertFalse(verdict.alert, verdict.notes)
        self.assertEqual(verdict.classification, "PUBLICATION_HELD")

    def test_an_echo_of_the_command_text_is_not_an_invocation(self):
        fault = wd._hold_workflow_fault(self._instead(b"echo " + self.LINE))
        self.assertIsNotNone(fault)
        self.assertIn("does not invoke", fault)
        self.assertIn("has decided nothing", fault)

    def test_an_echo_of_the_command_text_alerts_with_a_matching_receipt(self):
        """The review's third row, which Round 7 left silent.

        Nothing but the workflow bytes differs from the quiet row above: the
        receipt, the run, its job and the policy lookup all still name the
        same commit.
        """
        verdict = self._verdict(self._instead(b"echo " + self.LINE))
        self.assertTrue(verdict.alert, verdict.notes)
        self.assertNotEqual(verdict.classification, "PUBLICATION_HELD")
        self.assertTrue(any("does not invoke" in n for n in verdict.notes),
                        verdict.notes)

    def test_an_unrelated_echo_still_alerts(self):
        """The review's second row, preserved: it passed before and passes."""
        self.assertTrue(self._verdict(self._instead(b"echo disconnected")).alert)

    def test_printing_the_command_through_another_tool_alerts(self):
        for replacement in (b"printf '%s' " + self.LINE,
                            b"true " + self.LINE,
                            b"sh -c " + self.LINE):
            with self.subTest(replacement=replacement):
                self.assertIsNotNone(
                    wd._hold_workflow_fault(self._instead(replacement)))

    def test_a_command_substitution_around_the_gate_alerts(self):
        """``$(...)`` runs the gate and discards its exit status."""
        self.assertIsNotNone(
            wd._hold_workflow_fault(self._instead(b"$(" + self.LINE)))

    def test_another_interpreter_is_not_the_reviewed_invocation(self):
        """The runner image's python3 is what was reviewed."""
        for replacement in (b"python -m scripts.publication_hold decide",
                            b"./venv/bin/python3 -m scripts.publication_hold"
                            b" decide"):
            with self.subTest(replacement=replacement):
                self.assertIsNotNone(
                    wd._hold_workflow_fault(self._instead(replacement)))

    def test_another_module_is_not_the_reviewed_invocation(self):
        self.assertIsNotNone(wd._hold_workflow_fault(
            self._instead(b"python3 -m scripts.publication_hold_copy decide")))

    def test_another_subcommand_is_not_the_reviewed_invocation(self):
        self.assertIsNotNone(wd._hold_workflow_fault(
            self._instead(b"python3 -m scripts.publication_hold explain")))

    # -- the bindings the decision rests on ---------------------------------

    def test_a_mutable_revision_binding_alerts(self):
        """``github.ref`` can point elsewhere tomorrow; ``github.sha`` cannot."""
        payload = self.gate.replace(b'--revision "${{ github.sha }}"',
                                    b'--revision "${{ github.ref }}"')
        self.assertNotEqual(payload, self.gate)
        fault = wd._hold_workflow_fault(payload)
        self.assertIsNotNone(fault)
        self.assertIn("--revision", fault)

    def test_dropping_reviewed_source_enforcement_alerts(self):
        payload = self.gate.replace(b" \\\n            "
                                    b"--require-reviewed-source", b"")
        self.assertNotEqual(payload, self.gate)
        fault = wd._hold_workflow_fault(payload)
        self.assertIsNotNone(fault)
        self.assertIn("--require-reviewed-source", fault)

    def test_dropping_the_calendar_cycle_alerts(self):
        payload = self.gate.replace(b"--period-from previous-month",
                                    b"--period-from caller")
        self.assertNotEqual(payload, self.gate)
        fault = wd._hold_workflow_fault(payload)
        self.assertIsNotNone(fault)
        self.assertIn("--period-from", fault)

    def test_an_unreviewed_argument_alerts(self):
        payload = self.gate.replace(b"--require-reviewed-source",
                                    b"--require-reviewed-source --force")
        self.assertNotEqual(payload, self.gate)
        fault = wd._hold_workflow_fault(payload)
        self.assertIsNotNone(fault)
        self.assertIn("does not take", fault)

    def test_an_option_that_swallows_the_next_one_alerts(self):
        """``--revision --require-reviewed-source`` binds the flag as a value.

        That is what the shell would do, so the watchdog reads it the same
        way and reports the enforcement flag as absent, which it is.
        """
        payload = self.gate.replace(b'--revision "${{ github.sha }}"',
                                    b"--revision")
        self.assertNotEqual(payload, self.gate)
        fault = wd._hold_workflow_fault(payload)
        self.assertIsNotNone(fault)
        self.assertIn("--require-reviewed-source", fault)

    def test_a_trailing_option_without_a_value_alerts(self):
        body = ("python3 -m scripts.publication_hold decide "
                "--action a --requested-by b --period c "
                "--period-from previous-month --require-reviewed-source "
                "--revision")
        fault = wd._hold_invocation_fault(body)
        self.assertIsNotNone(fault)
        self.assertIn("with no value", fault)

    def test_a_second_command_in_the_gate_step_alerts(self):
        """A step that also does something else is a step nobody reviewed."""
        payload = self.gate.replace(
            b"--require-reviewed-source",
            b"--require-reviewed-source\n          echo done")
        self.assertNotEqual(payload, self.gate)
        self.assertIsNotNone(wd._hold_workflow_fault(payload))

    # -- harmless formatting is harmless ------------------------------------

    def test_formatting_differences_are_accepted(self):
        """Whitespace, continuations and expression spacing are not wiring."""
        body = (
            b"python3  -m   scripts.publication_hold   decide \\\n"
            b"            --action \"${{ steps.request.outputs.action }}\" \\\n"
            b"            --requested-by "
            b"\"${{  steps.request.outputs.requested_by  }}\" \\\n"
            b"            --period \"${{ steps.request.outputs.period }}\" \\\n"
            b"            --period-from previous-month \\\n"
            b"            --revision \"${{github.sha}}\" \\\n"
            b"            --require-reviewed-source")
        payload = self.gate.replace(
            self.LINE + b" \\\n"
            b"            --action \"${{ steps.request.outputs.action }}\" \\\n"
            b"            --requested-by "
            b"\"${{ steps.request.outputs.requested_by }}\" \\\n"
            b"            --period \"${{ steps.request.outputs.period }}\" \\\n"
            b"            --period-from previous-month \\\n"
            b"            --revision \"${{ github.sha }}\" \\\n"
            b"            --require-reviewed-source", body)
        self.assertNotEqual(payload, self.gate)
        self.assertIsNone(wd._hold_workflow_fault(payload))

    def test_reordered_options_are_accepted(self):
        payload = self.gate.replace(
            b"--period-from previous-month \\\n"
            b"            --revision \"${{ github.sha }}\"",
            b"--revision \"${{ github.sha }}\" \\\n"
            b"            --period-from previous-month")
        self.assertNotEqual(payload, self.gate)
        self.assertIsNone(wd._hold_workflow_fault(payload))

    def test_single_quotes_around_an_expression_are_accepted(self):
        payload = self.gate.replace(b'--revision "${{ github.sha }}"',
                                    b"--revision '${{ github.sha }}'")
        self.assertNotEqual(payload, self.gate)
        self.assertIsNone(wd._hold_workflow_fault(payload))

    # -- nothing raises on malformed bytes ----------------------------------

    def test_an_unbalanced_quote_is_reported_not_raised(self):
        payload = self.gate.replace(b'--revision "${{ github.sha }}"',
                                    b'--revision "${{ github.sha }}')
        self.assertNotEqual(payload, self.gate)
        fault = wd._hold_workflow_fault(payload)
        self.assertIsNotNone(fault)
        self.assertIn("does not tokenize", fault)

    def test_an_empty_gate_step_body_is_reported(self):
        payload = self.gate.replace(self.LINE, b"")
        self.assertNotEqual(payload, self.gate)
        self.assertIsNotNone(wd._hold_workflow_fault(payload))

    # -- the review's probe, reproduced in the suite ------------------------

    def test_the_four_boundary_rows(self):
        """`boundary.py` from the seventh review, row for row."""
        expected = [("checked-in", False), ("plain echo", True),
                    ("echo command text", True),
                    ("echo command text without receipt", True)]
        for mode, alert in expected:
            with self.subTest(mode=mode):
                fake = FakeGitHub()
                run_id = held_december(fake, revision="c" * 40)
                if mode != "checked-in":
                    fake.hold_workflow = fake.hold_workflow.replace(
                        self.LINE, b"echo disconnected"
                        if mode == "plain echo" else b"echo " + self.LINE)
                if "without receipt" in mode:
                    fake.logs[fake.jobs[run_id][0]["id"]] = "gate did not run"
                verdict = check(fake, as_of=DEC)[1]
                self.assertEqual(verdict.alert, alert, verdict.notes)
