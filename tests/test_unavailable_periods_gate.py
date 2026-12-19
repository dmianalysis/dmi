"""Missing-period gate and releases-schema 3.0.0 / 3.1.0 compatibility.

Finalization must refuse a release that follows an unpublished month
unless that month is a reviewed entry in registry/unavailable_periods.json
with a substantive reason, sources and the approving pull request.
Dry-run and live finalization run the same gate.

The releases schema accepts 3.0.0 and 3.1.0, and validates each document
against the rules of the version it declares. Nonconsecutive comparisons
exist only in 3.1.0, where their fields are required and month-over-month
fields are forbidden.

Schema-compatibility tests here read frozen v3.0.0 fixtures
(tests/fixtures/, see its README), never the current published manifests,
because those advance with every release: their schema version, their
newest entry and whether that entry is a consecutive or a nonconsecutive
comparison all change. The committed manifests are still checked, but only
for what stays true across releases - that they declare a supported
version and that they validate.

BLS is mocked and every write lands in a scratch copy of the tree.
"""

from __future__ import annotations

import ast
import contextlib
import copy
import io
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator

from scripts.unavailable_periods import (
    REGISTRY_RELATIVE_PATH,
    check_registry,
    gap_problems,
    intervening_months,
    load_registry,
    month_index,
    release_id_for,
)

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / REGISTRY_RELATIVE_PATH
SCHEMA = json.loads((ROOT / "schemas" / "releases.schema.json").read_text())
OUTPUTS = ROOT / "data" / "outputs"
FIXTURES = ROOT / "tests" / "fixtures"
#: Genuine published manifests from just before the November 2026 release
#: (commit 419f0ac), frozen. Every entry is a consecutive month-over-month
#: comparison; the document declares 3.0.0.
FROZEN_3_0_0_RELEASES = FIXTURES / "releases_v3_0_0_through_2026-09.json"
FROZEN_3_0_0_LATEST = FIXTURES / "latest_v3_0_0_through_2026-09.json"
#: A release in the frozen fixture whose preceding calendar month is
#: published, so its facts are month-over-month. Named, never positional.
CONSECUTIVE_RELEASE_ID = "2026-09"


def frozen_3_0_0() -> dict:
    """The frozen v3.0.0 releases manifest, as a fresh mutable copy."""
    return json.loads(FROZEN_3_0_0_RELEASES.read_text())


def entry_for(doc: dict, release_id: str) -> dict:
    """A release entry looked up by id. Entry order carries no meaning."""
    return next(r for r in doc["releases"] if r["release_id"] == release_id)


class _Quiet(contextlib.ExitStack):
    def __enter__(self):
        super().__enter__()
        self.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.enter_context(contextlib.redirect_stderr(io.StringIO()))
        return self


def valid_entry(release_id="2026-10"):
    return copy.deepcopy(next(e for e in json.loads(REGISTRY.read_text())["periods"]
                              if e["release_id"] == "2026-10")) | {"release_id": release_id}


def registry_doc(*entries):
    return {"description": "test registry", "periods": list(entries)}


# -- The registry ------------------------------------------------------------


def workflow_registry_violations(text: str) -> list:
    """Lines in a workflow that could READ OR WRITE the reviewed registry.

    A workflow must not reach the registry at all: entries are added by hand in
    a reviewed pull request, and a workflow that could touch one — even to read
    it — would be a second author of the contract.

    But a workflow may NAME it. The publication hold's acquisition report has
    to tell the operator, in as many words, that a held month is not an
    unavailable period and that nothing in the run licenses an entry in
    `registry/unavailable_periods.json`. A scan that forbade the words would
    make the workflow pass by deleting the sentence that prevents the mistake,
    which is the wrong direction. So this checks what a line could EXECUTE: a
    comment or an `echo` is text, anything else is a reach.
    """
    problems = []
    for number, line in enumerate(text.splitlines(), start=1):
        if "unavailable_periods" not in line:
            continue
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if re.match(r"^echo\b", stripped) and not re.search(r"[<>|`$(]", stripped):
            continue
        problems.append(f"line {number}: {stripped}")
    return problems


class TestWorkflowsCannotReachTheRegistry(unittest.TestCase):
    """Non-vacuity for the sweep above: each reach is caught, text is not."""

    def test_an_echo_that_names_the_registry_is_allowed(self):
        self.assertEqual(workflow_registry_violations(
            '            echo "not an entry in registry/unavailable_periods.json"'), [])

    def test_a_comment_that_names_the_registry_is_allowed(self):
        self.assertEqual(workflow_registry_violations(
            "      # see registry/unavailable_periods.json"), [])

    def test_a_write_is_caught(self):
        for line in (
            '          python -c "json.dump(d, open(\'registry/unavailable_periods.json\',\'w\'))"',
            "          cp /tmp/x registry/unavailable_periods.json",
            '          echo "{}" > registry/unavailable_periods.json',
            "          python -m scripts.unavailable_periods --add 2026-12",
            '          echo "$(cat registry/unavailable_periods.json)"',
            "          cat registry/unavailable_periods.json | jq .",
        ):
            with self.subTest(line=line):
                self.assertTrue(workflow_registry_violations(line), line)

    def test_the_real_workflows_are_clean(self):
        for workflow in (ROOT / ".github" / "workflows").glob("*.yml"):
            with self.subTest(workflow=workflow.name):
                self.assertEqual(
                    workflow_registry_violations(workflow.read_text()), [])

    def test_the_hold_still_says_a_held_month_is_not_an_unavailable_period(self):
        """The sentence the sweep exists to permit must actually be there."""
        text = (ROOT / ".github" / "workflows" / "monthly_dmi.yml").read_text()
        self.assertIn("registry/unavailable_periods.json", text)
        self.assertIn("NOT an unavailable period", text)


class TestRegistry(unittest.TestCase):

    def test_committed_registry_is_valid(self):
        """Derived: reviewers add entries, and that is not a failure."""
        document = json.loads(REGISTRY.read_text())
        entries, problems = load_registry(REGISTRY)
        self.assertEqual(problems, [])
        self.assertEqual(set(entries),
                         {e["release_id"] for e in document["periods"]})
        self.assertTrue(entries, "the registry holds no reviewed entry")

    def test_october_2026_provenance(self):
        entry = load_registry(REGISTRY)[0]["2026-10"]
        self.assertEqual(entry["reason"],
                         "the required official CPI comparison data are unavailable")
        urls = {s["url"] for s in entry["sources"]}
        self.assertEqual(urls, {
            "https://www.bls.gov/bls/news-release/cpi.htm",
            "https://www.bls.gov/cpi/additional-resources/"
            "2025-federal-government-shutdown-impact-cpi-faq.htm",
        })
        self.assertIn("lapse in federal government appropriations", entry["detail"])
        self.assertIn("not estimated, interpolated or backfilled", entry["detail"])
        self.assertEqual(entry["approved_in"], "dmianalysis/dmi#40")

    def test_october_2025_provenance(self):
        entry = load_registry(REGISTRY)[0]["2025-10"]
        self.assertEqual(
            entry["reason"],
            "required October 2025 CPI-U category indexes and the official "
            "U-3 unemployment rate are unavailable")
        urls = {s["url"] for s in entry["sources"]}
        self.assertEqual(urls, {
            "https://www.bls.gov/cpi/additional-resources/"
            "2025-federal-government-shutdown-impact-cpi-faq.htm",
            "https://www.bls.gov/cps/methods/"
            "2025-federal-government-shutdown-impact-cps.htm",
            "https://www.bls.gov/news.release/archives/cpi_12182025.htm",
            "https://www.bls.gov/news.release/archives/empsit_12162025.htm",
        })
        # Both inputs, not CPI alone: the household survey was not run.
        self.assertIn("Current Population Survey", entry["detail"])
        self.assertIn("lack required category indexes", entry["detail"])
        self.assertIn("unestimated", entry["detail"])
        self.assertEqual(entry["approved_in"], "dmianalysis/dmi#49")

    def test_no_october_2025_value_exists(self):
        self.assertFalse(list(OUTPUTS.glob("dmi_release_2025-10*")))
        self.assertFalse(list(OUTPUTS.glob("qa_report_2025-10*")))
        for name in ("releases.json", "latest.json"):
            ids = {r["release_id"]
                   for r in json.loads((OUTPUTS / name).read_text())["releases"]}
            self.assertNotIn("2025-10", ids)
        series = json.loads(
            (OUTPUTS / "published" / "dmi_timeseries.json").read_text())
        self.assertEqual(
            [o for o in series["observations"] if o["period"] == "2025-10"], [])

    def test_no_october_2026_value_exists(self):
        self.assertFalse(list(OUTPUTS.glob("dmi_release_2026-10*")))
        self.assertFalse(list(OUTPUTS.glob("qa_report_2026-10*")))
        for name in ("releases.json", "latest.json"):
            ids = {r["release_id"] for r in json.loads((OUTPUTS / name).read_text())["releases"]}
            self.assertNotIn("2026-10", ids)

    def _problems(self, *entries):
        return check_registry(registry_doc(*entries))[1]

    def test_malformed_entries_are_rejected(self):
        cases = {
            "missing reason": lambda e: e.pop("reason"),
            "short reason": lambda e: e.update(reason="no data"),
            "placeholder reason": lambda e: e.update(
                reason="monthly job failed, TODO explain properly"),
            "short detail": lambda e: e.update(detail="BLS"),
            "no sources": lambda e: e.update(sources=[]),
            "source without url": lambda e: e.update(sources=[{"title": "BLS"}]),
            "http source": lambda e: e.update(
                sources=[{"title": "BLS", "url": "http://www.bls.gov/cpi/"}]),
            "untitled source": lambda e: e.update(
                sources=[{"title": " ", "url": "https://www.bls.gov/cpi/"}]),
            "no approval": lambda e: e.pop("approved_in"),
            "vague approval": lambda e: e.update(approved_in="approved"),
            "bad period": lambda e: e.update(release_id="2026-13"),
            "unknown field": lambda e: e.update(estimated_value=7.1),
        }
        for name, mutate in cases.items():
            with self.subTest(case=name):
                entry = valid_entry()
                mutate(entry)
                self.assertNotEqual(self._problems(entry), [])

    def test_duplicates_are_rejected(self):
        problems = self._problems(valid_entry(), valid_entry())
        self.assertEqual(len(problems), 1)
        self.assertIn("duplicate entry for 2026-10", problems[0])

    def test_structure_is_required(self):
        for doc in ([], {}, {"periods": {}}, {"periods": ["2026-10"]}):
            with self.subTest(doc=doc):
                self.assertNotEqual(check_registry(doc)[1], [])

    def test_unreadable_registry_fails_the_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "unavailable_periods.json"
            path.write_text("{not json")
            problems = gap_problems("2026-11", {"2026-09"}, path)
        self.assertTrue(any("not readable JSON" in p for p in problems), problems)

    def test_nothing_writes_the_registry(self):
        """Entries are reviewed by hand; no code or workflow creates them."""
        writers = {"write_text", "write_bytes", "dump", "open", "mkdir", "touch"}
        tree = ast.parse((ROOT / "scripts" / "unavailable_periods.py").read_text())
        called = {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
                  for n in ast.walk(tree) if isinstance(n, ast.Call)}
        self.assertFalse(called & writers, called & writers)
        referencing = {
            p.relative_to(ROOT).as_posix()
            for base in ("scripts", "dmi_pipeline", "dmi_calculator")
            for p in (ROOT / base).rglob("*.py")
            if "unavailable_periods" in p.read_text()
        }
        self.assertEqual(referencing, {"scripts/unavailable_periods.py",
                                       "scripts/compute_dmi.py",
                                       "scripts/finalize_release.py",
                                       # Reads it from main through the API; never writes.
                                       "scripts/monthly_release_watchdog.py",
                                       # Publishes a read-only byte copy at
                                       # /registry/unavailable_periods.json; copies
                                       # out of the reviewed file, never into it.
                                       "scripts/prepare_deployment.py",
                                       # Reads the reviewed entries to check that
                                       # no listed month is also published or
                                       # carries observations. Reports only.
                                       "scripts/reconcile_timeseries.py",
                                       # Adds a synthetic reviewed entry to a
                                       # *copy* of the repository, to simulate
                                       # registry growth before it happens. It
                                       # cannot write a real checkout; the
                                       # guard below is what makes that true.
                                       "scripts/synthetic_release.py",
                                       # Drives the simulator across throwaway
                                       # copies. It never opens the reviewed
                                       # file itself; the assertion below
                                       # holds it to that.
                                       "scripts/verify_forward_compatibility.py",
                                       # Names a test node id that lives in
                                       # tests/test_unavailable_periods_gate.py
                                       # as one row of the acceptance matrix.
                                       # It runs pytest and nothing else: it
                                       # opens no registry, names no registry
                                       # path, and the assertion below holds
                                       # it to that.
                                       "scripts/verify_hold_and_capture.py"})
        runner = (ROOT / "scripts" / "verify_hold_and_capture.py").read_text()
        self.assertNotIn("registry/", runner)
        self.assertNotIn("unavailable_periods.json", runner)
        self.assertEqual(
            [line for line in runner.splitlines()
             if "unavailable_periods" in line and "tests/" not in line], [])
        runner = (ROOT / "scripts" / "verify_forward_compatibility.py").read_text()
        # The runner drives the simulator across throwaway copies; it must
        # not reach a registry itself. It re-implements no part of the
        # contract, names no registry path, and the only registry write
        # available to it is a guarded synthetic_release mutator.
        for absent in ("REGISTRY_RELATIVE_PATH", "check_registry(",
                       "sr.REGISTRY"):
            with self.subTest(absent=absent):
                self.assertNotIn(absent, runner)
        for number, line in enumerate(runner.splitlines(), 1):
            if "registry" in line.lower() and any(
                    writer in line for writer in
                    ("write_text", "write_bytes", "write_json", "json.dump")):
                self.fail(f"line {number} writes a registry outside the "
                          f"guarded mutators: {line.strip()}")
        # The reconciliation validator reads the registry; like the module
        # that owns it, it must not be able to write one.
        reconcile = ast.parse(
            (ROOT / "scripts" / "reconcile_timeseries.py").read_text())
        reconcile_calls = {
            n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
            for n in ast.walk(reconcile) if isinstance(n, ast.Call)
        }
        self.assertFalse(reconcile_calls & writers, reconcile_calls & writers)
        for workflow in (ROOT / ".github" / "workflows").glob("*.yml"):
            with self.subTest(workflow=workflow.name):
                self.assertEqual(
                    workflow_registry_violations(workflow.read_text()), [],
                    f"{workflow.name} reaches the registry operationally")

    def test_the_simulator_can_only_write_a_synthetic_tree(self):
        """``synthetic_release`` writes registries, so prove where it can.

        It is the one module allowed to add a reviewed entry, because it
        adds it to a throwaway copy of the repository in order to test
        what happens when a reviewer adds a real one. That licence is
        worth exactly as much as the guard behind it, so: every mutator
        must call ``require_synthetic`` before it calls anything that
        writes, and ``require_synthetic`` must refuse the repository.

        Call *order* rather than "the first statement": the first
        statement rule broke as soon as a mutator needed a local import,
        and order is the property that actually matters.
        """
        from scripts import synthetic_release as sr

        module = ast.parse((ROOT / "scripts" / "synthetic_release.py").read_text())
        functions = {n.name: n for n in module.body
                     if isinstance(n, ast.FunctionDef)}
        writers = {"write_json", "write_registry", "write_text",
                   "write_bytes", "copytree", "mkdir", "run", "dump"}
        mutators = ("approve_unavailable", "publish_release", "rebuild_deploy",
                    "write_registry")
        for name in mutators:
            with self.subTest(mutator=name):
                self.assertIn(name, functions)
                calls = [
                    (node.lineno,
                     getattr(node.func, "id", None)
                     or getattr(node.func, "attr", ""))
                    for node in ast.walk(functions[name])
                    if isinstance(node, ast.Call)
                ]
                calls.sort()
                guard_lines = [line for line, called in calls
                               if called == "require_synthetic"]
                write_lines = [line for line, called in calls
                               if called in writers]
                self.assertTrue(guard_lines,
                                f"{name} never calls require_synthetic")
                if write_lines:
                    self.assertLess(
                        min(guard_lines), min(write_lines),
                        f"{name} writes before it checks the marker")

        with self.assertRaises(sr.NotASyntheticTree):
            sr.require_synthetic(ROOT)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(sr.NotASyntheticTree):
                sr.require_synthetic(Path(tmp))
            marked = Path(tmp) / "tree"
            marked.mkdir()
            (marked / sr.MARKER_NAME).write_text("{}")
            self.assertEqual(sr.require_synthetic(marked), marked.resolve())

    def test_the_committed_registry_carries_no_synthetic_entry(self):
        """A simulation's entries never reach the reviewed file.

        Read the committed tree. Inside a forward-compatibility scenario
        this module runs from a throwaway copy whose registry *does*
        carry a synthetic entry, which is the simulation working; the
        assertion is about what is committed.
        """
        from scripts.synthetic_release import source_checkout

        text = (source_checkout(ROOT)
                / REGISTRY_RELATIVE_PATH).read_text().lower()
        for marker in ("synthetic", "simulation", "dmianalysis/dmi#0"):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, text)

    def test_the_publisher_only_reads_the_registry(self):
        """The deployment builder publishes a copy; it never writes the source.

        scripts/prepare_deployment.py stages the reviewed registry at a
        read-only URL. That makes it the one module outside the gate that
        names the file, so it gets its own check: the registry is reached
        through the staging copy helper, and the module never opens the
        reviewed path for writing or routes a different registry path to it.
        """
        from scripts.prepare_deployment import (
            PUBLISHED_REGISTRY_SOURCE,
            PUBLISHED_REGISTRY_URL,
            StageError,
            _url_to_source,
        )
        self.assertEqual(PUBLISHED_REGISTRY_SOURCE,
                         REGISTRY_RELATIVE_PATH.as_posix())
        self.assertEqual(PUBLISHED_REGISTRY_URL,
                         "/" + REGISTRY_RELATIVE_PATH.as_posix())

        source = Path("scripts/prepare_deployment.py").read_text()
        for forbidden in ('open(PUBLISHED_REGISTRY_SOURCE', '"w"', "'w'"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, source)

        # Only the one approved path resolves; no sibling is reachable.
        self.assertEqual(_url_to_source(PUBLISHED_REGISTRY_URL, ROOT),
                         ROOT / REGISTRY_RELATIVE_PATH)
        for url in ("/registry/", "/registry/secrets.json",
                    "/registry/unavailable_periods.json.bak",
                    "/registry/../web/health.json"):
            with self.subTest(url=url):
                with self.assertRaises(StageError):
                    _url_to_source(url, ROOT)


# -- The gap rule ------------------------------------------------------------


class TestGapRule(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "unavailable_periods.json"

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, *entries):
        self.path.write_text(json.dumps(registry_doc(*entries)))

    def test_intervening_months(self):
        self.assertEqual(intervening_months("2026-09", "2026-11"), ["2026-10"])
        self.assertEqual(intervening_months("2026-11", "2027-02"), ["2026-12", "2027-01"])
        self.assertEqual(intervening_months("2026-12", "2027-01"), [])

    def test_consecutive_needs_no_registry(self):
        self.assertFalse(self.path.exists())
        self.assertEqual(gap_problems("2026-10", {"2026-08", "2026-09"}, self.path), [])
        self.assertEqual(gap_problems("2027-01", {"2026-12"}, self.path), [])

    def test_first_release_has_no_gap(self):
        self.assertEqual(gap_problems("2025-12", set(), self.path), [])

    def test_documented_gap_passes(self):
        self.write(valid_entry("2026-10"))
        self.assertEqual(gap_problems("2026-11", {"2026-08", "2026-09"}, self.path), [])

    def test_undocumented_gap_fails_and_names_every_month(self):
        problems = gap_problems("2026-11", {"2026-09"}, self.path)
        self.assertEqual(len(problems), 1)
        self.assertIn("2026-11 follows 2026-09", problems[0])
        self.assertIn(": 2026-10.", problems[0])
        self.assertIn("Do not add an entry only because a monthly run failed", problems[0])

    def test_unexplained_future_gap_fails(self):
        """2026-10 is documented; a later gap is not covered by it."""
        self.write(valid_entry("2026-10"))
        published = {"2026-09", "2026-11"}
        problems = gap_problems("2027-02", published, self.path)
        self.assertEqual(len(problems), 1)
        self.assertIn("2027-02 follows 2026-11", problems[0])
        self.assertIn("2026-12, 2027-01", problems[0])

    def test_partly_documented_gap_names_only_the_undocumented_month(self):
        self.write(valid_entry("2026-10"))
        problems = gap_problems("2026-12", {"2026-09"}, self.path)
        self.assertEqual(len(problems), 1)
        self.assertIn(": 2026-11.", problems[0])

    def test_entry_for_a_published_month_is_contradictory(self):
        self.write(valid_entry("2026-10"), valid_entry("2026-08"))
        problems = gap_problems("2026-11", {"2026-08", "2026-09"}, self.path)
        self.assertEqual(len(problems), 1)
        self.assertIn("2026-08 is listed", problems[0])
        self.assertIn("but it is published", problems[0])

    def test_entry_for_the_month_being_finalized_is_contradictory(self):
        self.write(valid_entry("2026-10"))
        problems = gap_problems("2026-10", {"2026-09"}, self.path)
        self.assertEqual(len(problems), 1)
        self.assertIn("2026-10 is listed", problems[0])
        self.assertIn("cannot be finalized", problems[0])

    def test_malformed_registry_fails_even_without_a_gap(self):
        bad = valid_entry("2026-10")
        bad["sources"] = []
        self.write(bad)
        self.assertNotEqual(gap_problems("2026-10", {"2026-09"}, self.path), [])


class TestEveryReviewedMonthIsRefusedAsATarget(unittest.TestCase):
    """No reviewed month may be finalized, and no unreviewed month skipped.

    Both cases are derived from the committed registry and manifest rather
    than named here, so classifying another month does not make this stale
    and no count is frozen. The registry must not be empty, since an empty
    one would satisfy the loop vacuously.
    """

    def setUp(self):
        self.entries = load_registry(REGISTRY)[0]
        self.published = {
            r["release_id"]
            for r in json.loads((OUTPUTS / "releases.json").read_text())
                ["releases"]}

    def test_the_registry_is_not_empty(self):
        self.assertTrue(self.entries, "nothing below would be exercised")

    def test_each_reviewed_month_is_refused_as_a_publication_target(self):
        for release_id in sorted(self.entries):
            with self.subTest(release_id=release_id):
                problems = gap_problems(release_id, self.published, REGISTRY)
                self.assertTrue(
                    problems,
                    f"{release_id} is reviewed as unavailable, so finalizing "
                    "it must be refused")
                self.assertTrue(
                    any(release_id in p and "cannot be finalized" in p
                        for p in problems), problems)

    def test_no_reviewed_month_is_also_published(self):
        self.assertEqual(sorted(set(self.entries) & self.published), [])

    def first_unreviewed_after(self, latest):
        """The first month after ``latest`` the registry does not list.

        Walked rather than assumed: the month straight after the latest
        release may itself be reviewed, and a test that took it for
        granted would fail on a tree where consecutive months are
        reviewed — which is a state the registry may legitimately reach.
        """
        index = month_index(latest) + 1
        for _ in range(len(self.entries) + 24):
            candidate = release_id_for(index)
            if candidate not in self.entries:
                return candidate
            index += 1
        self.fail("no unreviewed month within the search bound")

    def test_skipping_an_unreviewed_month_is_refused(self):
        """A target one month past the first month nobody has reviewed."""
        latest = max(self.published)
        skipped = self.first_unreviewed_after(latest)
        target = release_id_for(month_index(skipped) + 1)
        self.assertNotIn(skipped, self.entries)
        self.assertGreater(skipped, latest)

        problems = gap_problems(target, self.published, REGISTRY)
        self.assertTrue(problems, f"{target} skips {skipped}, unreviewed")
        self.assertTrue(any(skipped in p and "no reviewed entry" in p
                            for p in problems), problems)

        # That month is itself publishable: everything between it and the
        # latest release, if anything, is reviewed.
        self.assertEqual(gap_problems(skipped, self.published, REGISTRY), [])


# -- Finalization end to end -------------------------------------------------


class _November2026Tree:
    """Scratch copy of the real tree with computed 2026-11 raw outputs.

    The copied manifests are replaced with the frozen v3.0.0 fixtures, so
    the scratch tree is the state this gate exists for: 2026-09 published,
    2026-10 unavailable, 2026-11 not yet published. The repository's own
    manifests already contain 2026-11, so using them would turn these
    tests into a re-finalization of an already published month and compare
    freshly computed mock values against real published ones.
    """

    def __enter__(self):
        from scripts import test_bls_api as fetch
        from scripts.compute_dmi_release import main as compute_release
        from tests.test_reference_period_staging import FakeBLS
        from tests.test_release_finalization import _RealTree
        from dmi_pipeline.agents import bls_api_client

        self._stack = contextlib.ExitStack()
        self.tree = self._stack.enter_context(_RealTree())
        root = self.tree.root
        # registry/ holds the series catalog the acquisition step reads as
        # well as the unavailable-periods file. _RealTree has already copied
        # the latter (it is in the deployment closure staged by step 7), so
        # merge rather than create; these tests then mutate or remove it.
        shutil.copytree(ROOT / "registry", root / "registry", dirs_exist_ok=True)
        shutil.copytree(ROOT / "data" / "curated", root / "data" / "curated")
        for name, fixture in (("releases.json", FROZEN_3_0_0_RELEASES),
                              ("latest.json", FROZEN_3_0_0_LATEST)):
            (self.tree.outputs / name).write_text(fixture.read_text())
        bls = FakeBLS(last_published="2026-11")
        weights_year = json.loads(
            (root / "data/curated/weights_by_group_latest.json").read_text())["weights_year"]
        with bls.installed(), _Quiet(), patch.object(
                bls_api_client, "fetch_slack_data",
                lambda sid, s, e, api_key=None: bls._frame([sid], s, e, lambda p: 7.9)):
            fetch.acquire("2026-11")
            for spec in ("baseline", "slack_plus"):
                with patch.object(sys, "argv", ["compute_dmi_release", "2026-11",
                                                "--spec", spec,
                                                "--weights-year", str(weights_year)]):
                    assert compute_release() == 0
        self.registry = root / REGISTRY_RELATIVE_PATH
        return self

    def __exit__(self, *exc):
        return self._stack.__exit__(*exc)

    def finalize(self, dry_run=False):
        from scripts.finalize_release import finalize
        with _Quiet():
            return finalize("2026-11", output_dir=self.tree.outputs,
                            repo_root=self.tree.root, dry_run=dry_run)

    def public(self):
        from scripts.finalize_release import public_digest
        return public_digest("2026-11", self.tree.root)


class TestFinalizationGate(unittest.TestCase):

    def test_november_2026_finalizes_with_october_documented(self):
        """A valid manifest finalizes under the current schema contract.

        The starting manifest is the frozen v3.0.0 fixture, so this also
        exercises the 3.0.0 to 3.1.0 migration: the writer advances the
        declared version while every historical entry is carried over
        byte-for-byte. The expected result is the writer's current version,
        read from the central constant rather than hardcoded, so a future
        schema bump is a one-line change in one place.
        """
        from scripts.schema_versions import RELEASES_SCHEMA_VERSION

        with _November2026Tree() as t:
            before = json.loads((t.tree.outputs / "releases.json").read_text())
            self.assertEqual(before["schema_version"], "3.0.0")
            self.assertNotIn("2026-11", {r["release_id"] for r in before["releases"]})

            # A dry run reports success without touching public artifacts.
            public_before = t.public()
            rc, problems, _ = t.finalize(dry_run=True)
            self.assertEqual((rc, problems), (0, []))
            self.assertEqual(t.public(), public_before, "dry run changed public tree")

            rc, problems, _ = t.finalize()
            self.assertEqual((rc, problems), (0, []))

            validator = Draft202012Validator(SCHEMA)
            for name in ("releases.json", "latest.json"):
                doc = json.loads((t.tree.outputs / name).read_text())
                with self.subTest(manifest=name):
                    self.assertEqual(doc["schema_version"], RELEASES_SCHEMA_VERSION)
                    validator.validate(doc)
                    for entry in doc["releases"]:
                        with self.subTest(release=entry["release_id"]):
                            self.assertEqual(list(validator.iter_errors(
                                dict(doc, releases=[entry]))), [])
                    entry = entry_for(doc, "2026-11")
                    facts = entry["summary_facts"]
                    self.assertEqual(facts["overall_direction"], "nonconsecutive")
                    self.assertEqual(facts["comparison_release_id"], "2026-09")
                    self.assertEqual(facts["comparison_months_elapsed"], 2)
                    self.assertEqual(facts["unavailable_release_ids"], ["2026-10"])
                    self.assertIn("September 2026", entry["summary"])
                    self.assertIn("because the required official CPI comparison data "
                                  "are unavailable", entry["summary"])

            # Historical entries are carried over unchanged.
            after = json.loads((t.tree.outputs / "releases.json").read_text())
            old = {r["release_id"]: r for r in before["releases"]}
            self.assertEqual(
                {r["release_id"] for r in after["releases"]} - {"2026-11"}, set(old),
                "finalization added or dropped a historical release")
            for entry in after["releases"]:
                if entry["release_id"] in old:
                    with self.subTest(release=entry["release_id"]):
                        prior = old[entry["release_id"]]
                        for key in ("metrics", "summary", "summary_facts", "spec_urls"):
                            self.assertEqual(entry[key], prior[key])

    def _assert_rejected(self, t, fragment):
        before = t.public()
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                rc, problems, _ = t.finalize(dry_run=dry_run)
                self.assertEqual(rc, 1)
                self.assertTrue(any(fragment in p for p in problems), problems)
                self.assertEqual(t.public(), before, "public tree changed")

    def test_rejected_when_the_registry_entry_is_absent(self):
        with _November2026Tree() as t:
            t.registry.unlink()
            self._assert_rejected(t, "no reviewed entry in registry/unavailable_periods.json: 2026-10")

    def test_rejected_when_the_registry_entry_is_invalid(self):
        with _November2026Tree() as t:
            doc = json.loads(t.registry.read_text())
            # By release_id, never by position: the registry grows, and
            # a positional pick would silently mutate another entry.
            entry = next(e for e in doc["periods"]
                         if e["release_id"] == "2026-10")
            entry["sources"] = []
            t.registry.write_text(json.dumps(doc))
            self._assert_rejected(t, "'sources' must list at least one source")

    def test_rejected_when_the_registry_contradicts_the_manifest(self):
        with _November2026Tree() as t:
            doc = json.loads(t.registry.read_text())
            doc["periods"].append(valid_entry("2026-09"))
            t.registry.write_text(json.dumps(doc))
            self._assert_rejected(t, "2026-09 is listed")

    def test_consecutive_release_needs_no_registry(self):
        from scripts.finalize_release import run_gates
        from tests.test_release_finalization import PERIOD, _RealTree
        with _RealTree() as tree, tempfile.TemporaryDirectory() as tmp:
            problems, _ = run_gates(PERIOD, tree.outputs,
                                    registry_path=Path(tmp) / "absent.json")
        self.assertEqual(problems, [])

    def test_gate_runs_before_publication(self):
        """A gap problem stops finalization before the snapshot/publish step."""
        with _November2026Tree() as t:
            t.registry.unlink()
            with patch("scripts.finalize_release.publish") as publish:
                rc, _, _ = t.finalize()
            self.assertEqual(rc, 1)
            publish.assert_not_called()


# -- Schema compatibility ----------------------------------------------------


NONCONSECUTIVE_ONLY_FIELDS = {
    "comparison_release_id": "2026-08",
    "comparison_months_elapsed": 2,
    "unavailable_release_ids": ["2026-10"],
    "median_delta_since_comparison": 0.1,
    "stress_delta_since_comparison": 0.1,
    "spread_delta_since_comparison": 0.1,
    "tilt_delta_since_comparison": 0.1,
    "unemployment_delta_since_comparison": 0.1,
}


def _gap_entry():
    """A valid nonconsecutive 2026-11 entry on the frozen v3.0.0 base.

    Built by the production summary writer from the frozen September
    entry, so the facts are the ones the pipeline actually emits rather
    than a hand-written guess. The base is the frozen fixture, which has
    no 2026-11 entry of its own, so inserting one cannot collide with a
    published release.
    """
    from scripts.compute_dmi import build_release_summary
    base = frozen_3_0_0()
    september = entry_for(base, CONSECUTIVE_RELEASE_ID)
    facts, text = build_release_summary(
        {"release_id": "2026-11", "data_through_label": "November 2026",
         "metrics": september["metrics"]}, september)
    return base, dict(copy.deepcopy(september), release_id="2026-11",
                      data_through_label="November 2026", summary=text,
                      summary_facts=facts)


class TestSchemaVersions(unittest.TestCase):

    def setUp(self):
        self.validator = Draft202012Validator(SCHEMA)

    def test_schema_is_valid_draft_2020_12(self):
        Draft202012Validator.check_schema(SCHEMA)

    # -- The frozen fixture itself -----------------------------------------

    def test_frozen_fixture_is_a_genuine_v3_0_0_manifest(self):
        """The fixture must stay a real 3.0.0 document of monthly entries.

        Everything below rests on it, so a regenerated or hand-edited
        fixture has to fail here rather than quietly weaken a later
        assertion.
        """
        doc = frozen_3_0_0()
        self.assertEqual(doc["schema_version"], "3.0.0")
        self.validator.validate(doc)
        ids = {r["release_id"] for r in doc["releases"]}
        self.assertIn(CONSECUTIVE_RELEASE_ID, ids)
        self.assertNotIn("2026-11", ids)
        for entry in doc["releases"]:
            facts = entry["summary_facts"]
            with self.subTest(release=entry["release_id"]):
                self.assertNotEqual(facts["overall_direction"], "nonconsecutive")
                self.assertEqual(set(facts) & set(NONCONSECUTIVE_ONLY_FIELDS), set())
        # The named consecutive release really is month-over-month.
        september = entry_for(doc, CONSECUTIVE_RELEASE_ID)
        self.assertIn("median_delta_mom", september["summary_facts"])

    def test_frozen_3_0_0_manifests_still_validate(self):
        """Backward compatibility: 3.0.0 stays accepted by the validator."""
        for path in (FROZEN_3_0_0_RELEASES, FROZEN_3_0_0_LATEST):
            doc = json.loads(path.read_text())
            with self.subTest(fixture=path.name):
                self.assertEqual(doc["schema_version"], "3.0.0")
                self.validator.validate(doc)

    # -- The current published manifests -----------------------------------

    def test_committed_manifests_declare_a_supported_version_and_validate(self):
        """What stays true of the published manifests across releases.

        Deliberately not an equality check against RELEASES_SCHEMA_VERSION:
        a committed manifest is allowed to lag the writer, exactly as every
        manifest did between PR #40 (which introduced 3.1.0) and PR #43
        (the first release to write it). The checks that do hold at all
        times are that the declared version is one the validator accepts -
        an unsupported version fails closed, see
        test_unknown_versions_are_rejected - that the document validates,
        and that the deployment copies agree with the sources they mirror.
        """
        from scripts.schema_versions import RELEASES_SCHEMA_VERSIONS_ACCEPTED

        versions = {}
        for path in (OUTPUTS / "releases.json", OUTPUTS / "latest.json",
                     ROOT / "deploy/data/outputs/releases.json",
                     ROOT / "deploy/data/outputs/latest.json"):
            if not path.exists():
                continue
            doc = json.loads(path.read_text())
            relative = path.relative_to(ROOT).as_posix()
            with self.subTest(path=relative):
                self.assertIn(doc["schema_version"], RELEASES_SCHEMA_VERSIONS_ACCEPTED)
                self.validator.validate(doc)
            versions[relative] = doc["schema_version"]

        self.assertIn("data/outputs/releases.json", versions)
        self.assertEqual(len(set(versions.values())), 1,
                         f"published manifests disagree on schema_version: {versions}")

    # -- Version-aware rules -----------------------------------------------

    def test_existing_entries_are_valid_under_3_1_0(self):
        """Every 3.0.0 entry is still valid when re-declared as 3.1.0."""
        doc = frozen_3_0_0()
        doc["schema_version"] = "3.1.0"
        self.validator.validate(doc)

    def _with_gap(self, version, mutate=None):
        base, entry = _gap_entry()
        doc = copy.deepcopy(base)
        doc["schema_version"] = version
        if mutate:
            mutate(entry["summary_facts"])
        doc["releases"].append(entry)
        doc["current_release_id"] = "2026-11"
        return doc

    def test_valid_monthly_and_nonconsecutive_entries_both_validate(self):
        """Both comparison types are accepted under 3.1.0."""
        monthly = frozen_3_0_0()
        monthly["schema_version"] = "3.1.0"
        self.validator.validate(monthly)
        self.validator.validate(self._with_gap("3.1.0"))

    def test_nonconsecutive_entry_is_valid_only_in_3_1_0(self):
        self.validator.validate(self._with_gap("3.1.0"))
        self.assertFalse(self.validator.is_valid(self._with_gap("3.0.0")))

    def test_3_1_0_requires_every_nonconsecutive_field(self):
        required = ["comparison_release_id", "comparison_months_elapsed",
                    "unavailable_release_ids", "median_delta_since_comparison",
                    "stress_delta_since_comparison", "spread_delta_since_comparison",
                    "tilt_delta_since_comparison", "unemployment_delta_since_comparison"]
        for field in required:
            with self.subTest(missing=field):
                self.assertFalse(self.validator.is_valid(
                    self._with_gap("3.1.0", lambda f: f.pop(field))))

    def test_3_1_0_forbids_monthly_fields_in_nonconsecutive_facts(self):
        forbidden = {
            "median_delta_mom": 0.1, "stress_delta_mom": 0.1, "spread_delta_mom": 0.1,
            "tilt_delta_mom": 0.1, "unemployment_delta_mom": 0.1,
            "spread_direction": "spread_widened_slightly",
        }
        for field, value in forbidden.items():
            with self.subTest(field=field):
                self.assertFalse(self.validator.is_valid(
                    self._with_gap("3.1.0", lambda f: f.update({field: value}))))

    def test_3_1_0_rejects_a_threshold_class_with_comparison_fields(self):
        doc = self._with_gap("3.1.0", lambda f: f.update(overall_direction="rose_sharply"))
        self.assertFalse(self.validator.is_valid(doc))

    def test_3_1_0_rejects_invalid_comparison_values(self):
        for mutate in (lambda f: f.update(comparison_months_elapsed=1),
                       lambda f: f.update(unavailable_release_ids=[]),
                       lambda f: f.update(comparison_release_id="2026-13")):
            with self.subTest():
                self.assertFalse(self.validator.is_valid(self._with_gap("3.1.0", mutate)))

    def test_monthly_entry_may_not_carry_comparison_fields(self):
        """A consecutive-month entry rejects every nonconsecutive field.

        The entry is looked up by release_id in the frozen fixture, not
        taken from the front of the current manifest: the newest published
        entry is November 2026, a legitimately nonconsecutive release, for
        which these fields are required rather than forbidden. The
        unmutated document is asserted valid first, so a rejection is
        attributable to the injected field and not to some other defect.
        """
        for version in ("3.0.0", "3.1.0"):
            clean = frozen_3_0_0()
            clean["schema_version"] = version
            with self.subTest(version=version, field=None):
                self.validator.validate(clean)
            for field, value in NONCONSECUTIVE_ONLY_FIELDS.items():
                bad = frozen_3_0_0()
                bad["schema_version"] = version
                entry_for(bad, CONSECUTIVE_RELEASE_ID)["summary_facts"][field] = value
                with self.subTest(version=version, field=field):
                    self.assertFalse(self.validator.is_valid(bad))

    def test_unknown_versions_are_rejected(self):
        doc = frozen_3_0_0()
        for version in ("2.0.0", "3.0.1", "3.2.0", "4.0.0", ""):
            bad = dict(doc, schema_version=version)
            with self.subTest(version=version):
                self.assertFalse(self.validator.is_valid(bad))


if __name__ == "__main__":
    unittest.main()
