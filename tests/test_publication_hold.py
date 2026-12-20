"""The publication hold: the policy, the gate, and the wiring that uses it.

What is being tested, and why in this shape
-------------------------------------------
Before the hold, publication authority came from an event. A ``schedule`` meant
``mode=prepare_release, data_source=live`` in ``monthly_dmi.yml``; a ``push`` to
``main`` meant ``production=true`` in ``deploy_production.yml``. Neither asked
anything, and nothing reviewed had to agree.

So two things need proving, and they are different things:

* the decision function denies publication for every action, request kind and
  policy state it can be given, and says *why* in a way a reader can act on;
* every entry point actually consults it, before credentials, and nothing
  privileged is left reachable around the side.

The second cannot be shown by testing helper functions. A gate that is perfect
and disconnected is worth nothing, so the wiring tests parse the real workflow
YAML and each one has a mutation that disconnects exactly the thing it checks.

Nothing here touches the network. ``--require-reviewed-source`` is exercised
with an injected fetcher.
"""

from __future__ import annotations

import copy
import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML is a repo dependency
    yaml = None

try:
    from jsonschema import Draft202012Validator
except ImportError:  # pragma: no cover - jsonschema is a repo dependency
    Draft202012Validator = None

from scripts import publication_hold as ph

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
POLICY = ROOT / "policy" / "publication_hold.json"
SCHEMA = ROOT / "schemas" / "publication_hold.schema.json"

#: Every workflow the hold gates, with the job that holds the gate and the
#: action that job asks about. Checked against the workflow directory itself
#: by TestEveryGatedWorkflowIsListed, so this cannot go stale.
GATED = {
    "monthly_dmi.yml": ("hold", "prepare_release"),
    "deploy_production.yml": ("authorize", "deploy_production"),
    "deploy_web_dashboard.yml": ("hold", "deploy_dashboard"),
    "deploy_wp_plugins.yml": ("hold", "deploy_wp_plugins"),
    "release_gate_reminder.yml": ("hold", "prepare_release"),
}

#: The privileged work in each gated workflow: the job it lives in, and the
#: steps that must not be reachable while the hold is in force.
PRIVILEGED_STEPS = {
    "monthly_dmi.yml": ("prepare-dmi", (
        "Fetch CPI data (live only)",
        "Compute DMI Baseline (live only)",
        "Compute DMI Slack+ (live only)",
        "Finalize release (gates, then publish) — live only",
        "Ensure workflow files are not included in release PR",
        "Create Release PR (no deployment)",
    )),
    "deploy_production.yml": ("deploy-site", (
        "Install pinned host key (no trust-on-first-use)",
        "Deploy to iFastNet via rsync (pinned host key)",
    )),
    "deploy_web_dashboard.yml": ("deploy-web-dashboard", (
        "Install pinned host key (no trust-on-first-use)",
        "Deploy dashboard shell to iFastNet (pinned host key)",
    )),
    "deploy_wp_plugins.yml": ("deploy-wp-plugins", (
        "Install pinned host key (no trust-on-first-use)",
        "Deploy plugins to iFastNet (pinned host key)",
    )),
}


def load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def steps_of(doc: dict, job: str) -> list:
    return (doc.get("jobs") or {}).get(job, {}).get("steps") or []


def run_script(doc: dict, job: str) -> str:
    return "\n".join(str(s.get("run", "")) for s in steps_of(doc, job))


def write_policy(directory: Path, **overrides) -> Path:
    """The committed policy with fields replaced, for mutation tests."""
    document = json.loads(POLICY.read_text())
    for key, value in overrides.items():
        if value is ph:  # sentinel: delete the key
            document.pop(key, None)
        else:
            document[key] = value
    path = Path(directory) / "publication_hold.json"
    path.write_text(json.dumps(document, indent=2))
    return path


def decide_cli(*argv, policy=None, env=None):
    """Run the gate's command line and return (exit, stdout, stderr, outputs)."""
    out, err = io.StringIO(), io.StringIO()
    with tempfile.TemporaryDirectory() as tmp:
        output = Path(tmp) / "github_output"
        output.touch()
        args = ["decide", *argv, "--github-output", str(output)]
        if policy is not None:
            args += ["--policy", str(policy)]
        base = {k: v for k, v in os.environ.items()
                if k not in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "GITHUB_TOKEN")}
        base.update(env or {})
        with patch.dict(os.environ, base, clear=True), \
                redirect_stdout(out), redirect_stderr(err):
            code = ph.main(args)
        outputs = dict(
            line.split("=", 1) for line in output.read_text().splitlines() if "=" in line
        )
    return code, out.getvalue(), err.getvalue(), outputs


# ===========================================================================
# The decision itself
# ===========================================================================

class TestTheGateNeverGrantsPublication(unittest.TestCase):
    """H03: the code under review cannot grant itself publication authority."""

    def test_no_combination_of_inputs_permits_publication(self):
        """Sweep the whole argument space, not a sample of it."""
        actions = list(ph.HELD_ACTIONS) + list(ph.PERMITTED_ACTIONS) + [
            "", "deploy", "prepare_release ", "PREPARE_RELEASE", "publish",
            "../../deploy_production", "release",
        ]
        periods = ["2026-12", "", "unresolved", "9999-99"]
        checked = 0
        for action in actions:
            for requested_by in list(ph.REQUEST_KINDS) + ["", "admin", "owner"]:
                for period in periods:
                    record = ph.decide(action, requested_by, period)
                    checked += 1
                    with self.subTest(action=action, by=requested_by, period=period):
                        self.assertIs(record["publication_permitted"], False)
                        self.assertNotEqual(record["decision"], "permitted_publication")
        self.assertGreater(checked, 200, "the sweep must be wide, not a token sample")

    def test_the_module_contains_no_branch_that_grants_it(self):
        """Non-vacuity for the sweep: inspect the source, not only behaviour.

        A sweep over arguments cannot see a branch reached only by a value it
        did not think of. ``publication_permitted`` is assigned exactly once,
        to ``False``, and is never reassigned.
        """
        source = (ROOT / "scripts" / "publication_hold.py").read_text()
        assignments = re.findall(
            r"^\s*publication_permitted\s*=\s*(.+)$", source, flags=re.M)
        self.assertEqual(assignments, ["False  # never reassigned; see the module docstring"])
        self.assertNotIn('"publication_permitted": True', source)

    def test_a_policy_claiming_to_be_released_still_refuses(self):
        """H03: a fake override is a configuration error, not a release."""
        with tempfile.TemporaryDirectory() as tmp:
            path = write_policy(Path(tmp), state="released")
            record = ph.decide("prepare_release", "schedule", "2026-12",
                               policy_path=path)
        self.assertEqual(record["decision"], ph.POLICY_ERROR)
        self.assertEqual(record["diagnostic"], ph.HOLD_POLICY_UNSUPPORTED)
        self.assertIn("not a policy edit", record["reason"])
        self.assertIs(record["publication_permitted"], False)

    def test_an_expiry_key_is_unsupported_rather_than_honoured(self):
        """No time expiry may release the hold — not even a plausible one."""
        for key, value in (("expires_at", "2026-12-01T00:00:00Z"),
                           ("release_after", "2027-01-01"),
                           ("override", True),
                           ("enabled", False)):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as tmp:
                path = write_policy(Path(tmp), **{key: value})
                record = ph.decide("prepare_release", "schedule", "2026-12",
                                   policy_path=path)
                self.assertEqual(record["diagnostic"], ph.HOLD_POLICY_UNSUPPORTED)
                self.assertIn(key, record["reason"])


class TestTheDecisionMatrix(unittest.TestCase):
    """H01/H02: every requested action gets the right disposition and code."""

    CASES = (
        # action, requested_by, decision, diagnostic, exit
        ("prepare_release", "schedule", ph.HELD, ph.HOLD_IN_FORCE, 0),
        ("prepare_release", "dispatch", ph.REFUSED,
         ph.HOLD_REFUSES_EXPLICIT_REQUEST, 2),
        ("deploy_production", "push", ph.HELD, ph.HOLD_IN_FORCE, 0),
        ("deploy_production", "dispatch", ph.REFUSED,
         ph.HOLD_REFUSES_EXPLICIT_REQUEST, 2),
        ("deploy_dashboard", "dispatch", ph.REFUSED,
         ph.HOLD_REFUSES_EXPLICIT_REQUEST, 2),
        ("deploy_wp_plugins", "call", ph.REFUSED,
         ph.HOLD_REFUSES_EXPLICIT_REQUEST, 2),
        ("deploy_wp_plugins", "dispatch", ph.REFUSED,
         ph.HOLD_REFUSES_EXPLICIT_REQUEST, 2),
        ("validate", "dispatch", ph.PERMITTED, ph.HOLD_ACTION_PERMITTED, 0),
        ("build_staging", "push", ph.PERMITTED, ph.HOLD_ACTION_PERMITTED, 0),
        ("capture", "operator", ph.PERMITTED, ph.HOLD_ACTION_PERMITTED, 0),
        ("replay", "operator", ph.PERMITTED, ph.HOLD_ACTION_PERMITTED, 0),
        ("monitor", "schedule", ph.PERMITTED, ph.HOLD_ACTION_PERMITTED, 0),
        ("unrecognized_mode", "dispatch", ph.REFUSED, ph.HOLD_UNKNOWN_ACTION, 2),
        ("prepare_release", "telepathy", ph.REFUSED,
         ph.HOLD_UNKNOWN_REQUEST_KIND, 2),
    )

    def test_each_case_gets_its_own_diagnostic_and_exit_status(self):
        for action, by, decision, diagnostic, status in self.CASES:
            with self.subTest(action=action, by=by):
                code, out, err, outputs = decide_cli(
                    "--action", action, "--requested-by", by,
                    "--period", "2026-12", "--run-id", "1", "--run-attempt", "1",
                    "--workflow", "w", "--ref", "main", "--revision", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
                self.assertEqual(code, status)
                self.assertEqual(outputs["decision"], decision)
                self.assertEqual(outputs["diagnostic"], diagnostic)
                self.assertEqual(outputs["publication_permitted"], "false")
                self.assertNotIn("Traceback", out + err)

    def test_an_explicit_refusal_does_not_look_like_a_success(self):
        code, out, err, outputs = decide_cli(
            "--action", "prepare_release", "--requested-by", "dispatch",
            "--period", "2026-12", "--run-id", "1", "--run-attempt", "1",
            "--workflow", "w", "--ref", "main", "--revision", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
        self.assertNotEqual(code, 0)
        self.assertIn("REFUSED", err)
        self.assertEqual(outputs["held"], "false")
        self.assertNotIn(ph.RECEIPT_PREFIX, out,
                         "a refused request must not emit a hold receipt")

    def test_an_automatic_cycle_is_recorded_rather_than_failed(self):
        code, out, err, outputs = decide_cli(
            "--action", "prepare_release", "--requested-by", "schedule",
            "--period", "2026-12", "--run-id", "42", "--run-attempt", "1",
            "--workflow", "w", "--ref", "main", "--revision", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
        self.assertEqual(code, 0)
        self.assertEqual(outputs["held"], "true")
        self.assertIn(ph.RECEIPT_PREFIX, out)

    def test_a_configuration_fault_is_distinct_from_a_hold(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "absent.json"
            code, out, err, outputs = decide_cli(
                "--action", "prepare_release", "--requested-by", "schedule",
                "--period", "2026-12", "--run-id", "1", "--run-attempt", "1",
                "--workflow", "w", "--ref", "main", "--revision", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", policy=missing)
        self.assertEqual(code, 3, "a policy fault must not share the hold's status")
        self.assertEqual(outputs["decision"], ph.POLICY_ERROR)
        self.assertEqual(outputs["diagnostic"], ph.HOLD_POLICY_ABSENT)
        self.assertIn("CONFIGURATION ERROR", err)
        self.assertIn("not an absence of a hold", err)
        self.assertNotIn("Traceback", out + err)


class TestAnUnusablePolicyRefuses(unittest.TestCase):
    """H03: absent, unreadable, malformed, ambiguous, unsupported."""

    def _decide(self, write):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "publication_hold.json"
            write(path)
            return ph.decide("prepare_release", "schedule", "2026-12",
                             policy_path=path)

    def test_absent(self):
        record = self._decide(lambda p: None)
        self.assertEqual(record["diagnostic"], ph.HOLD_POLICY_ABSENT)

    def test_not_utf8(self):
        record = self._decide(lambda p: p.write_bytes(b"\xff\xfe{}"))
        self.assertEqual(record["diagnostic"], ph.HOLD_POLICY_UNREADABLE)

    def test_not_json(self):
        record = self._decide(lambda p: p.write_text("state: held\n"))
        self.assertEqual(record["diagnostic"], ph.HOLD_POLICY_MALFORMED)

    def test_not_an_object(self):
        record = self._decide(lambda p: p.write_text('["held"]'))
        self.assertEqual(record["diagnostic"], ph.HOLD_POLICY_MALFORMED)
        self.assertIn("not a JSON object", record["reason"])

    def test_missing_a_required_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_policy(Path(tmp), reason=ph)
            record = ph.decide("prepare_release", "schedule", "2026-12",
                               policy_path=path)
        self.assertEqual(record["diagnostic"], ph.HOLD_POLICY_MALFORMED)
        self.assertIn("reason", record["reason"])

    def test_an_unsupported_schema_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_policy(Path(tmp), schema_version="dmi.publication_hold/2")
            record = ph.decide("prepare_release", "schedule", "2026-12",
                               policy_path=path)
        self.assertEqual(record["diagnostic"], ph.HOLD_POLICY_UNSUPPORTED)

    def test_a_policy_that_disagrees_with_the_code_is_ambiguous(self):
        """A shortened held_actions list must not silently narrow the hold."""
        with tempfile.TemporaryDirectory() as tmp:
            path = write_policy(Path(tmp), held_actions=["prepare_release"])
            record = ph.decide("deploy_production", "push", "2026-12",
                               policy_path=path)
        self.assertEqual(record["diagnostic"], ph.HOLD_POLICY_AMBIGUOUS)
        self.assertIn("this code enforces", record["reason"])

    def test_an_action_listed_as_both_is_ambiguous(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_policy(
                Path(tmp),
                held_actions=sorted(ph.HELD_ACTIONS),
                permitted_actions=sorted(set(ph.PERMITTED_ACTIONS) | {"prepare_release"}))
            record = ph.decide("prepare_release", "schedule", "2026-12",
                               policy_path=path)
        self.assertEqual(record["diagnostic"], ph.HOLD_POLICY_AMBIGUOUS)

    def test_every_failure_mode_withholds_publication(self):
        for writer in (lambda p: None,
                       lambda p: p.write_bytes(b"\xff"),
                       lambda p: p.write_text("{"),
                       lambda p: p.write_text("3")):
            with self.subTest(writer=writer):
                record = self._decide(writer)
                self.assertIs(record["publication_permitted"], False)
                self.assertIn(record["diagnostic"], ph.CONFIGURATION_DIAGNOSTICS)


class TestTheGateMustBeReviewedCode(unittest.TestCase):
    """H03: a dispatch-selected ref cannot bring its own gate or policy."""

    def _fetch_matching(self):
        import hashlib
        return lambda repo, path, ref, token: hashlib.sha256(
            (ROOT / path).read_bytes()).hexdigest()

    def test_a_checkout_identical_to_the_default_branch_passes(self):
        digests = ph.assert_reviewed_source(
            "dmianalysis/dmi", "main", "token", root=ROOT,
            fetch=self._fetch_matching())
        self.assertEqual(set(digests), set(ph.GATE_SOURCE_PATHS))

    def test_a_rewritten_policy_on_another_ref_is_refused(self):
        def fetch(repo, path, ref, token):
            if path == ph.POLICY_RELATIVE_PATH.as_posix():
                return "0" * 64
            return self._fetch_matching()(repo, path, ref, token)
        with self.assertRaises(ph.PolicyError) as caught:
            ph.assert_reviewed_source("dmianalysis/dmi", "main", "token",
                                      root=ROOT, fetch=fetch)
        self.assertEqual(caught.exception.diagnostic, ph.HOLD_SOURCE_NOT_REVIEWED)
        self.assertIn("decided by reviewed code only", caught.exception.message)

    def test_a_rewritten_gate_module_on_another_ref_is_refused(self):
        def fetch(repo, path, ref, token):
            if path.endswith("publication_hold.py"):
                return "1" * 64
            return self._fetch_matching()(repo, path, ref, token)
        with self.assertRaises(ph.PolicyError) as caught:
            ph.assert_reviewed_source("dmianalysis/dmi", "main", "token",
                                      root=ROOT, fetch=fetch)
        self.assertEqual(caught.exception.diagnostic, ph.HOLD_SOURCE_NOT_REVIEWED)

    def test_a_comparison_that_cannot_be_made_is_a_refusal(self):
        def fetch(repo, path, ref, token):
            raise OSError("no route to host")
        with self.assertRaises(ph.PolicyError) as caught:
            ph.assert_reviewed_source("dmianalysis/dmi", "main", "token",
                                      root=ROOT, fetch=fetch)
        self.assertEqual(caught.exception.diagnostic, ph.HOLD_SOURCE_UNVERIFIED)
        self.assertIn("refuses rather than assuming", caught.exception.message)

    def test_missing_identity_or_token_is_a_refusal(self):
        for repo, branch, token in (("", "main", "t"), ("o/r", "", "t"),
                                    ("o/r", "main", "")):
            with self.subTest(repo=repo, branch=branch, token=bool(token)):
                with self.assertRaises(ph.PolicyError) as caught:
                    ph.assert_reviewed_source(repo, branch, token, root=ROOT,
                                              fetch=self._fetch_matching())
                self.assertEqual(caught.exception.diagnostic,
                                 ph.HOLD_SOURCE_UNVERIFIED)

    def test_the_decision_carries_the_refusal_through(self):
        record = ph.decide(
            "prepare_release", "schedule", "2026-12",
            reviewed_source={"repo": "o/r", "default_branch": "main",
                             "token": "t", "root": ROOT,
                             "fetch": lambda *a: "2" * 64})
        self.assertEqual(record["decision"], ph.POLICY_ERROR)
        self.assertEqual(record["diagnostic"], ph.HOLD_SOURCE_NOT_REVIEWED)

    def test_the_cli_refuses_without_a_token(self):
        code, out, err, outputs = decide_cli(
            "--action", "prepare_release", "--requested-by", "schedule",
            "--period", "2026-12", "--require-reviewed-source",
            "--repo", "dmianalysis/dmi", "--default-branch", "main")
        self.assertEqual(code, 3)
        self.assertEqual(outputs["diagnostic"], ph.HOLD_SOURCE_UNVERIFIED)


class TestTheReceipt(unittest.TestCase):
    """H05's evidence is produced here; this is its contract."""

    def _held(self, **kwargs):
        base = dict(run_id="7", run_attempt="2", workflow="wf", ref="main",
                    revision="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
        base.update(kwargs)
        return ph.decide("prepare_release", "schedule", "2026-12", **base)

    def test_a_receipt_names_the_cycle_the_attempt_and_the_policy(self):
        line = ph.receipt_line(self._held())
        fields = ph.parse_receipt(line)
        self.assertEqual(fields["period"], "2026-12")
        self.assertEqual(fields["run"], "7")
        self.assertEqual(fields["attempt"], "2")
        self.assertEqual(fields["status"], "complete")
        self.assertEqual(len(fields["policy_digest"]), 64)

    def test_a_receipt_is_only_written_for_a_completed_hold(self):
        for action, by in (("prepare_release", "dispatch"), ("validate", "dispatch")):
            with self.subTest(action=action, by=by):
                record = ph.decide(action, by, "2026-12", run_id="7",
                                   run_attempt="1", workflow="w", ref="main",
                                   revision="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
                with self.assertRaises(ValueError):
                    ph.receipt_line(record)

    def test_an_incomplete_receipt_is_refused_rather_than_written(self):
        for field in ("period", "run", "attempt", "workflow", "ref",
                      "policy_digest", "decided_at_utc"):
            with self.subTest(field=field):
                record = dict(self._held())
                record[field] = ""
                with self.assertRaises(ValueError) as caught:
                    ph.receipt_line(record)
                self.assertIn("cannot omit", str(caught.exception))

    def test_a_receipt_field_may_not_contain_a_space(self):
        record = dict(self._held())
        record["workflow"] = "two words"
        with self.assertRaises(ValueError) as caught:
            ph.receipt_line(record)
        self.assertIn("may not contain a space", str(caught.exception))

    def test_an_unresolvable_period_is_recorded_as_unresolved(self):
        """A deployment has no cycle of its own; it must not invent one."""
        code, out, err, outputs = decide_cli(
            "--action", "deploy_production", "--requested-by", "push",
            "--run-id", "7", "--run-attempt", "1", "--workflow", "w",
            "--revision", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "--ref", "main", "--period", "not-a-period")
        self.assertEqual(code, 0)
        self.assertEqual(outputs["period"], ph.PERIOD_UNRESOLVED)
        self.assertIn(f"period={ph.PERIOD_UNRESOLVED}", out)
        self.assertNotIn("Traceback", out + err)

    def test_an_unresolved_period_can_never_satisfy_the_cycle_check(self):
        """So recording `unresolved` is safe: it matches no reference period."""
        from scripts.monthly_release_watchdog import _PERIOD
        self.assertIsNone(_PERIOD.fullmatch(ph.PERIOD_UNRESOLVED))

    def test_a_held_record_that_cannot_be_receipted_exits_cleanly(self):
        """H01: a gate invoked without a period fails, with no traceback."""
        code, out, err, outputs = decide_cli(
            "--action", "deploy_production", "--requested-by", "push",
            "--run-id", "", "--run-attempt", "1", "--workflow", "w",
            "--revision", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "--ref", "main", "--period", "2026-11")
        self.assertEqual(code, 3)
        self.assertIn("no receipt could be written", err)
        self.assertNotIn("Traceback", out + err)

    def test_parse_rejects_a_line_that_is_not_a_receipt(self):
        for line in ("", "nothing", f"{ph.RECEIPT_PREFIX} v9 period=2026-12",
                     f"{ph.RECEIPT_PREFIX} v1 period=2026-12",
                     f"{ph.RECEIPT_PREFIX} v1 " + " ".join(
                         f"{k}=x" for k in ph.RECEIPT_FIELDS) + " extra=1"):
            with self.subTest(line=line):
                self.assertIsNone(ph.parse_receipt(line))

    def test_parse_accepts_what_the_gate_writes(self):
        self.assertIsNotNone(ph.parse_receipt(ph.receipt_line(self._held())))


class TestThePolicyDocument(unittest.TestCase):
    """The committed policy is the one the code implements."""

    def test_it_validates_against_its_schema(self):
        if Draft202012Validator is None:
            self.skipTest("jsonschema not available")
        schema = json.loads(SCHEMA.read_text())
        Draft202012Validator.check_schema(schema)
        errors = sorted(Draft202012Validator(schema).iter_errors(
            json.loads(POLICY.read_text())), key=lambda e: list(e.absolute_path))
        self.assertEqual([f"{list(e.absolute_path)}: {e.message}" for e in errors], [])

    def test_it_loads_and_declares_the_hold(self):
        policy = ph.load_policy(POLICY)
        self.assertEqual(policy["document"]["state"], "held")
        self.assertEqual(policy["digest"], ph.load_policy()["digest"])

    def test_it_declares_no_expiry_of_any_kind(self):
        text = POLICY.read_text().lower()
        for word in ("expires", "expiry", "until", "valid_through", "sunset"):
            self.assertNotIn(f'"{word}', text)

    def test_the_schema_and_the_code_agree_on_the_vocabulary(self):
        schema = json.loads(SCHEMA.read_text())
        held = schema["properties"]["held_actions"]["items"]["enum"]
        permitted = schema["properties"]["permitted_actions"]["items"]["enum"]
        self.assertEqual(tuple(sorted(held)), ph.HELD_ACTIONS)
        self.assertEqual(tuple(sorted(permitted)), ph.PERMITTED_ACTIONS)


# ===========================================================================
# E01: the wiring. A perfect gate that nothing consults is worth nothing.
# ===========================================================================

#: What a gate invocation looks like: the module run as a command, with the
#: `decide` subcommand. A workflow that merely *imports* the module to check
#: that it still answers — pr_ci.yml does, before any dependency is installed —
#: is exercising the gate, not acting as one, and must not be mistaken for a
#: gated workflow. TestTheGateDetectorIsSpecific holds that distinction.
GATE_INVOCATION = "scripts.publication_hold decide"


def gate_job_of(name: str, doc: dict) -> str | None:
    """The job in ``doc`` that runs the gate, or None."""
    found = [job for job in (doc.get("jobs") or {})
             if GATE_INVOCATION in run_script(doc, job)]
    return found[0] if len(found) == 1 else None


def wiring_violations(name: str, doc: dict) -> list:
    """Every way ``doc`` fails to put the gate in front of privileged work."""
    problems = []
    expected_job, expected_action = GATED[name]
    gate = gate_job_of(name, doc)
    if gate is None:
        return [f"{name}: no single job runs scripts.publication_hold"]
    if gate != expected_job:
        problems.append(f"{name}: the gate is in job {gate!r}, expected {expected_job!r}")
    script = run_script(doc, gate)
    if f"--action {expected_action}" not in script and expected_action not in script:
        problems.append(f"{name}: the gate does not ask about {expected_action!r}")
    if "--require-reviewed-source" not in script:
        problems.append(f"{name}: the gate does not require reviewed source")

    gate_perms = (doc["jobs"][gate].get("permissions")
                  or doc.get("permissions") or {})
    for scope, value in gate_perms.items():
        if value == "write":
            problems.append(f"{name}: the gate job holds {scope}: write")

    if (doc.get("permissions") or {}).get("contents") == "write":
        problems.append(f"{name}: the workflow grants contents: write to every job")

    job_name, step_names = PRIVILEGED_STEPS.get(name, (None, ()))
    if job_name:
        job = (doc.get("jobs") or {}).get(job_name) or {}
        needs = job.get("needs")
        needs = [needs] if isinstance(needs, str) else list(needs or [])
        gated_upstream = gate in needs or any(
            gate in (lambda n: [n] if isinstance(n, str) else list(n or []))(
                (doc["jobs"].get(dep) or {}).get("needs"))
            for dep in needs)
        if not gated_upstream:
            problems.append(f"{name}: job {job_name!r} does not need the gate job")
        guard = " ".join(str(job.get("if", "")).split())
        found = {s.get("name"): " ".join(str(s.get("if", "")).split())
                 for s in steps_of(doc, job_name)}
        for step in step_names:
            if step not in found:
                problems.append(f"{name}: privileged step {step!r} is missing; "
                                "the sweep would check nothing")
                continue
            condition = found[step] + " " + guard
            if ("publication_permitted == 'true'" not in condition
                    and "outputs.production == 'true'" not in condition):
                problems.append(
                    f"{name}: step {step!r} is reachable without the hold "
                    f"permitting publication (if: {found[step] or 'none'!r}, "
                    f"job if: {guard or 'none'!r})")

    for job, body in (doc.get("jobs") or {}).items():
        if str(body.get("secrets", "")) == "inherit":
            condition = " ".join(str(body.get("if", "")).split())
            if "publication_permitted == 'true'" not in condition:
                problems.append(f"{name}: job {job!r} inherits secrets without "
                                "the hold permitting publication")
    return problems


@unittest.skipIf(yaml is None, "PyYAML not available")
class TestTheGateIsWiredIn(unittest.TestCase):
    """E01: the real YAML, not a helper function."""

    def test_every_gated_workflow_is_wired(self):
        found = []
        for name in GATED:
            found += wiring_violations(name, load(name))
        self.assertEqual(found, [], "\n".join(found))

    def test_every_gated_workflow_is_listed(self):
        """Guard the guards: the list is checked against the directory."""
        running = set()
        for path in sorted(WORKFLOWS.glob("*.yml")):
            doc = yaml.safe_load(path.read_text())
            for job in (doc.get("jobs") or {}):
                if GATE_INVOCATION in run_script(doc, job):
                    running.add(path.name)
        self.assertEqual(running, set(GATED),
                         f"workflows running the gate: {sorted(running)}; "
                         f"listed: {sorted(GATED)}")

    def test_the_detector_distinguishes_a_gate_from_an_exercise(self):
        """Non-vacuity for the two sweeps above, in both directions."""
        gate = {"jobs": {"hold": {"steps": [
            {"run": "python3 -m scripts.publication_hold decide "
                    "--action prepare_release"}]}}}
        exercise = {"jobs": {"verify": {"steps": [
            {"run": "python3 -c 'from scripts.publication_hold import decide'"}]}}}
        self.assertEqual(gate_job_of("x.yml", gate), "hold")
        self.assertIsNone(gate_job_of("x.yml", exercise))

    def test_the_pr_workflow_exercises_the_gate_without_being_one(self):
        """And the real pr_ci.yml is on the exercise side of that line."""
        doc = load("pr_ci.yml")
        script = "\n".join(run_script(doc, job) for job in doc["jobs"])
        self.assertIn("from scripts.publication_hold import decide", script)
        self.assertNotIn(GATE_INVOCATION, script)
        self.assertIsNone(gate_job_of("pr_ci.yml", doc))

    def test_no_privileged_workflow_is_left_ungated(self):
        """Any workflow that can publish must be in GATED."""
        publishing = set()
        for path in sorted(WORKFLOWS.glob("*.yml")):
            doc = yaml.safe_load(path.read_text())
            script = "\n".join(run_script(doc, job) for job in (doc.get("jobs") or {}))
            code = "\n".join(line for line in script.splitlines()
                             if not line.strip().startswith("#"))
            uses = {str(s.get("uses", ""))
                    for job in (doc.get("jobs") or {})
                    for s in steps_of(doc, job)}
            uses |= {str((doc.get("jobs") or {})[job].get("uses", ""))
                     for job in (doc.get("jobs") or {})}
            publishes = (
                "rsync -avz" in code
                or "create-pull-request" in " ".join(uses)
                or "gh pr comment" in code
                or '"gh", "pr", "comment"' in code
                or any(u.endswith("deploy_wp_plugins.yml") for u in uses)
            )
            if publishes:
                publishing.add(path.name)
        self.assertEqual(publishing, set(GATED),
                         f"workflows that can publish: {sorted(publishing)}; "
                         f"gated: {sorted(GATED)}")


@unittest.skipIf(yaml is None, "PyYAML not available")
class TestADisconnectedGateFailsTheSuite(unittest.TestCase):
    """E01 non-vacuity: each wiring check has a mutation that trips it."""

    def _mutated(self, name, fn):
        doc = copy.deepcopy(load(name))
        fn(doc)
        return wiring_violations(name, doc)

    def test_removing_the_gate_job_is_caught(self):
        found = self._mutated("monthly_dmi.yml",
                              lambda d: d["jobs"].pop("hold"))
        self.assertTrue(any("no single job runs" in f for f in found), found)

    def test_dropping_the_needs_edge_is_caught(self):
        found = self._mutated("monthly_dmi.yml",
                              lambda d: d["jobs"]["prepare-dmi"].pop("needs"))
        self.assertTrue(any("does not need the gate job" in f for f in found), found)

    def test_ungating_the_pr_step_is_caught(self):
        def ungate(doc):
            for step in doc["jobs"]["prepare-dmi"]["steps"]:
                if step.get("name") == "Create Release PR (no deployment)":
                    step["if"] = "steps.mode.outputs.mode == 'prepare_release'"
        found = self._mutated("monthly_dmi.yml", ungate)
        self.assertTrue(any("Create Release PR" in f and "reachable" in f
                            for f in found), found)

    def test_ungating_the_rsync_step_is_caught(self):
        def ungate(doc):
            for step in doc["jobs"]["deploy-site"]["steps"]:
                if step.get("name", "").startswith("Deploy to iFastNet"):
                    step.pop("if")
        found = self._mutated("deploy_production.yml", ungate)
        self.assertTrue(any("Deploy to iFastNet" in f for f in found), found)

    def test_a_newly_exposed_write_route_is_caught(self):
        found = self._mutated(
            "monthly_dmi.yml",
            lambda d: d.__setitem__("permissions", {"contents": "write",
                                                    "pull-requests": "write"}))
        self.assertTrue(any("contents: write to every job" in f for f in found), found)

    def test_a_gate_job_granted_write_is_caught(self):
        found = self._mutated(
            "monthly_dmi.yml",
            lambda d: d["jobs"]["hold"].__setitem__("permissions",
                                                    {"contents": "write"}))
        self.assertTrue(any("gate job holds contents: write" in f for f in found), found)

    def test_ungated_secret_inheritance_is_caught(self):
        found = self._mutated(
            "deploy_production.yml",
            lambda d: d["jobs"]["deploy-wp-plugins"].pop("if"))
        self.assertTrue(any("inherits secrets without" in f for f in found), found)

    def test_dropping_the_reviewed_source_requirement_is_caught(self):
        def weaken(doc):
            for step in doc["jobs"]["hold"]["steps"]:
                if "scripts.publication_hold" in str(step.get("run", "")):
                    step["run"] = str(step["run"]).replace(
                        "--require-reviewed-source", "")
        found = self._mutated("monthly_dmi.yml", weaken)
        self.assertTrue(any("does not require reviewed source" in f for f in found),
                        found)

    def test_a_removed_privileged_step_is_caught(self):
        """A sweep that checks nothing must fail, not pass."""
        def remove(doc):
            doc["jobs"]["deploy-site"]["steps"] = [
                s for s in doc["jobs"]["deploy-site"]["steps"]
                if not str(s.get("name", "")).startswith("Deploy to iFastNet")]
        found = self._mutated("deploy_production.yml", remove)
        self.assertTrue(any("is missing; the sweep would check nothing" in f
                            for f in found), found)


@unittest.skipIf(yaml is None, "PyYAML not available")
class TestHeldPathsReachNoCredential(unittest.TestCase):
    """H02: a held path installs nothing and reads no secret."""

    def test_no_gate_job_references_a_secret(self):
        for name, (job, _action) in GATED.items():
            with self.subTest(workflow=name):
                body = yaml.safe_dump((load(name)["jobs"])[job])
                self.assertNotIn("secrets.IFASTNET", body)
                self.assertNotIn("secrets.BLS_API_KEY", body)

    def test_no_gate_job_installs_dependencies(self):
        for name, (job, _action) in GATED.items():
            with self.subTest(workflow=name):
                doc = load(name)
                script = run_script(doc, job)
                self.assertNotIn("pip install", script)
                for step in steps_of(doc, job):
                    self.assertNotIn("setup-python", str(step.get("uses", "")))

    def test_the_monthly_workflow_grants_no_write_scope_anywhere(self):
        doc = load("monthly_dmi.yml")
        self.assertEqual(doc["permissions"], {"contents": "read"})
        for job, body in doc["jobs"].items():
            with self.subTest(job=job):
                for scope, value in (body.get("permissions") or {}).items():
                    self.assertNotEqual(
                        value, "write",
                        f"{job} holds {scope}: write while the hold is in force")

    def test_the_reminder_cannot_comment_while_held(self):
        doc = load("release_gate_reminder.yml")
        remind = doc["jobs"]["remind"]
        self.assertEqual(
            " ".join(str(remind.get("if", "")).split()),
            "needs.hold.outputs.publication_permitted == 'true'")
        self.assertIn('"gh", "pr", "comment"', run_script(doc, "remind"))
        self.assertNotIn('"gh", "pr", "comment"', run_script(doc, "hold"))
        self.assertNotIn("gh pr comment", run_script(doc, "hold"))

    def test_the_reminder_still_shows_an_unexpected_release(self):
        script = run_script(load("release_gate_reminder.yml"), "hold")
        self.assertIn("gh pr list", script)
        self.assertIn("UNEXPECTED_RELEASE_DURING_HOLD", script)


@unittest.skipIf(yaml is None, "PyYAML not available")
class TestTheSupersededContractsAreDocumented(unittest.TestCase):
    """§5: where a test expected an automatic release, say what replaced it."""

    def test_the_monthly_resolver_says_the_schedule_branch_is_unreachable(self):
        doc = load("monthly_dmi.yml")
        step = next(s for s in steps_of(doc, "prepare-dmi")
                    if s.get("id") == "mode")
        self.assertIn("SUPERSEDED WHILE THE HOLD IS IN FORCE", step["run"])
        self.assertIn('if [ "$EVENT_NAME" = "schedule" ]', step["run"],
                      "the superseded branch must be kept, not deleted")

    def test_the_resolver_refuses_a_decision_it_does_not_match(self):
        step = next(s for s in steps_of(load("monthly_dmi.yml"), "prepare-dmi")
                    if s.get("id") == "mode")
        self.assertIn('"$HOLD_DECISION" != "permitted"', step["run"])
        self.assertIn('"$HOLD_ACTION" != "validate"', step["run"])

    def test_the_deploy_authorizer_says_the_push_branch_is_unreachable(self):
        step = next(s for s in steps_of(load("deploy_production.yml"), "authorize")
                    if s.get("id") == "decide")
        self.assertIn("SUPERSEDED CONTRACT", step["run"])
        self.assertIn('if [ "$EVENT_NAME" = "push" ]', step["run"])
        self.assertIn('"$HOLD_PERMITTED" != "true"', step["run"])

    def test_a_missing_hold_decision_reads_as_held(self):
        """Fail closed: a crashed or cancelled gate is not an authorization."""
        script = run_script(load("deploy_production.yml"), "authorize")
        self.assertIn("Fail closed", script)
        self.assertIn('-z "$HOLD_DECISION"', script)

    def test_a_held_deployment_reports_what_it_withheld(self):
        script = run_script(load("deploy_production.yml"), "deploy-site")
        self.assertIn("PUBLICATION HELD for period", script)
        self.assertIn("live site changed          : no", script)


if __name__ == "__main__":
    unittest.main()


class TestR52AContradictoryPolicyIsAConfigurationError(unittest.TestCase):
    """The independent review of 0e791f8, H03.

    OBSERVED: ``{"state": "unknown", "state": "held", ...}`` was accepted as
    an ordinary hold. Publication stayed denied, which is why it was not
    worse — but the gate reported a DECISION where it should have reported a
    configuration error, and a file that says two things had been silently
    resolved to one of them.

    ``json.loads`` keeps the last of a repeated key and discards the rest. For
    a policy document that is the difference between reading a contradiction
    and resolving one.
    """

    def _decide(self, text: str) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.json"
            path.write_text(text)
            return ph.decide("prepare_release", "schedule", "2026-12",
                             policy_path=path)

    def _policy_text(self) -> str:
        return (ROOT / "policy" / "publication_hold.json").read_text().strip()

    def test_a_duplicate_state_key_is_a_configuration_error(self):
        record = self._decide('{"state": "unknown",' + self._policy_text()[1:])
        self.assertEqual(record["decision"], ph.POLICY_ERROR)
        self.assertEqual(record["diagnostic"], ph.HOLD_POLICY_AMBIGUOUS)
        self.assertFalse(record["publication_permitted"])
        self.assertIn("more than once", record["reason"])

    def test_any_duplicated_key_is_refused_not_only_state(self):
        for key, value in (("schema_version", '"other"'),
                           ("held_actions", "[]"),
                           ("permitted_actions", "[]")):
            with self.subTest(key=key):
                record = self._decide(
                    "{" + f'"{key}": {value},' + self._policy_text()[1:])
                self.assertEqual(record["diagnostic"],
                                 ph.HOLD_POLICY_AMBIGUOUS, key)

    def test_a_duplicate_nested_key_is_refused_too(self):
        document = json.loads(self._policy_text())
        text = json.dumps(document)[:-1] + ', "extra": {"a": 1, "a": 2}}'
        record = self._decide(text)
        self.assertEqual(record["diagnostic"], ph.HOLD_POLICY_AMBIGUOUS)

    def test_the_real_policy_is_not_ambiguous(self):
        """Not vacuous: the committed document parses and decides."""
        record = ph.decide("prepare_release", "schedule", "2026-12")
        self.assertEqual(record["decision"], ph.HELD)
        self.assertEqual(record["diagnostic"], ph.HOLD_IN_FORCE)
        self.assertFalse(record["publication_permitted"])

    def test_the_hook_refuses_only_duplicates(self):
        self.assertEqual(ph._no_duplicate_keys([("a", 1), ("b", 2)]),
                         {"a": 1, "b": 2})
        with self.assertRaises(ph._DuplicateKey) as caught:
            ph._no_duplicate_keys([("a", 1), ("a", 2)])
        self.assertEqual(caught.exception.key, "a")

    def test_the_exit_code_is_a_configuration_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.json"
            path.write_text('{"state": "unknown",' + self._policy_text()[1:])
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = ph.main(["decide", "--action", "prepare_release",
                                "--requested-by", "schedule",
                                "--period", "2026-12", "--policy", str(path)])
        self.assertEqual(code, 3)
        combined = out.getvalue() + err.getvalue()
        self.assertIn(ph.HOLD_POLICY_AMBIGUOUS, combined)
        self.assertNotIn(ph.RECEIPT_PREFIX, combined,
                         "a configuration error is not a hold receipt")
