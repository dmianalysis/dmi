"""E02 — protected paths, leakage, and the private evidence packet.

The independent review of 0e791f8 found E02 absent from the acceptance matrix
entirely: the row existed in the brief and no row in the runner covered it. So
the one acceptance condition about *the submission itself* — no leakage, no
unauthorized diff, a packet that verifies from a fresh extraction — was the
one condition nothing checked.

These tests are deliberately git-free where they can be. A mutation copy has
no ``.git`` directory, so a test that asks git a question "passes" in a mutant
for the wrong reason — which is exactly how mutation M3 appeared to be caught
in the previous round when it was not. The protected-path test skips
explicitly when git is unavailable rather than quietly succeeding.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts import verify_evidence_packet as verifier

ROOT = Path(__file__).resolve().parent.parent

#: Trees this change must not touch at all.
PROTECTED = ("data", "registry", "deploy", "web", "research")

#: Only this workflow may decide a production deployment.
DEPLOY_AUTHORITY = ".github/workflows/deploy_production.yml"

#: Things that must never appear in a tracked file, as regular expressions.
#:
#: Precision matters here more than reach. ``/Users/`` alone matches
#: ``.env.example`` documenting a variable, three existing tests that name the
#: prefix in order to assert its absence, and this file's own patterns. A
#: scan that has to be suppressed per file stops being a scan. So each pattern
#: describes a real leak: a home directory with a name after it, a credential
#: with a value after it — not the shape of one being discussed.
LEAK_PATTERNS = (
    # A home directory that EXISTS on the machine running this test.
    # See _home_directory_leaks: a placeholder in prose does not
    # resolve here and this machine's real home does. That is the
    # property, and it needs no username written down — which would
    # itself be the leak.
    # NOT /home/<name>/: the deployment host's home directory is
    # documented repository content, named all through docs/repair/
    # and the deploy workflows. This scan is about THIS machine
    # leaking into the repository, not about the server whose path
    # is the whole point of those files.
    # A credential with something credential-shaped after the '='.
    r"registrationkey=[A-Za-z0-9]{8,}",
    r"BLS_API_KEY=[\"']?(?!your_|<|\$)[A-Za-z0-9]{8,}",
    r"api_key=[A-Za-z0-9]{8,}",
    # NOT this session's scratch or worktree path as literals: they would be
    # in this file, and a scan that matches its own pattern list is the trap
    # this repository has walked into before. _workspace_leaks covers them,
    # because the checkout's absolute path contains both.
    # A 32-hex BLS key, which is what one actually looks like.
    r"\b[0-9a-f]{32}\b(?=.*(?:key|credential|registration))",
)


#: Absolute paths this repository documents on purpose. Both are **public**:
#: anyone can read them in the deploy workflows, the archived CI evidence and
#: the published runbooks, and neither identifies a private machine. Naming
#: them here reveals nothing that is not already tracked. This is an allowlist
#: of two public facts about the project, not a per-file exemption.
PUBLIC_PATHS = (
    # The deployment host's home. The whole point of docs/repair/ and the
    # deploy workflows is where the site lives.
    "/home/agiraces",
    # GitHub Actions' checkout root, recorded in archived CI evidence that was
    # produced by a runner. Fixed, documented and the same for everybody.
    "/home/runner",
)

#: Where a home directory lives, per platform.
_HOME_SHAPE = re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]{1,32}")


def _private_path_leaks(text: str) -> list:
    """Home-directory paths in ``text`` that are not public project facts.

    The property: a tracked file must not carry a path that identifies a
    **private** machine. The operator's own home is never written down to
    arrive at that — anything home-shaped and not on the short public list is
    a leak, so this catches a developer's path without naming them.

    Applied to the non-test population only, and that scoping is the finding
    rather than a convenience. Four framings were tried and each failed:

    * ``/Users/<name>/`` flagged ``.env.example`` and three existing tests
      that name the prefix precisely to assert its absence;
    * asking the filesystem whether the path exists passed here and failed in
      CI, because ``/home/runner`` exists on a runner;
    * this checkout's own absolute path failed in CI too, because on a runner
      that path *is* ``/home/runner/work/dmi/dmi`` — fixed, public, and
      legitimately recorded in evidence a runner produced;
    * a public allowlist still flagged five test files, including two added
      by this branch, which use home-shaped paths as sample data: a
      destination the archive must refuse, a remote base a withdrawal must
      reject, a link a doc scan must catch.

    The fourth attempt is the one that settles it. A pattern cannot separate
    a leaked path from a sample path, and a test needs sample paths the way a
    credential test needs credential-shaped values. So the population is
    where the question has an answer: source, docs, workflows, schemas and
    data — which have no legitimate use for a home path at all, and today
    contain none outside the two public ones.

    Tests are not left unchecked. ``dmi_capture`` is held to no absolute path
    of any kind, the packet verifier is held to printing none, and the
    credential patterns below apply to every tracked file including tests,
    because a credential has no legitimate sample form beyond the
    placeholders those patterns already exclude.
    """

    found = []
    for match in _HOME_SHAPE.finditer(text):
        path = match.group(0)
        if any(path.startswith(public) for public in PUBLIC_PATHS):
            continue
        found.append(path)
    return found


def _git(*args):
    return subprocess.run(["git", *args], cwd=str(ROOT),
                          capture_output=True, text=True)


class TestE02ProtectedPathsAndLeakage(unittest.TestCase):

    def setUp(self):
        if not (ROOT / ".git").exists():
            self.skipTest("no git checkout here, so a diff cannot be taken; "
                          "skipping rather than passing for the wrong reason")

    def test_no_protected_tree_is_modified(self):
        base = _git("merge-base", "HEAD", "origin/main")
        if base.returncode != 0:
            self.skipTest("origin/main is not available in this checkout")
        changed = _git("diff", "--name-only", base.stdout.strip(), "HEAD",
                       "--", *PROTECTED)
        self.assertEqual(changed.returncode, 0, changed.stderr)
        self.assertEqual(
            changed.stdout.strip(), "",
            "data/, registry/, deploy/, web/ and research/ must be "
            "byte-identical to the base of this change")

    def test_no_existing_schema_is_modified(self):
        base = _git("merge-base", "HEAD", "origin/main")
        if base.returncode != 0:
            self.skipTest("origin/main is not available in this checkout")
        modified = _git("diff", "--name-only", "--diff-filter=M",
                        base.stdout.strip(), "HEAD", "--", "schemas")
        self.assertEqual(
            modified.stdout.strip(), "",
            "schemas/ may gain files; it may not change one that exists")

    def test_only_one_workflow_decides_production(self):
        """Not a diff: a property of the tree as it stands."""
        import yaml
        deciders = []
        for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
            document = yaml.safe_load(path.read_text())
            triggers = document.get("on") or document.get(True) or {}
            if not isinstance(triggers, dict) or "push" not in triggers:
                continue
            branches = (triggers.get("push") or {}).get("branches") or []
            if "main" in branches:
                deciders.append(
                    path.relative_to(ROOT).as_posix())
        self.assertEqual(deciders, [DEPLOY_AUTHORITY],
                         "exactly one workflow may be reached by a push to "
                         "main; a new one is a new route to production")

    def test_no_tracked_file_leaks_a_private_path_or_credential(self):
        listing = _git("ls-files")
        self.assertEqual(listing.returncode, 0, listing.stderr)
        import re
        compiled = [(pattern, re.compile(pattern)) for pattern in LEAK_PATTERNS]
        offenders = []
        for relative in listing.stdout.split("\n"):
            if not relative:
                continue
            path = ROOT / relative
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for leak in ([] if relative.startswith("tests/")
                         else _private_path_leaks(text)):
                line = text[:text.index(leak)].count("\n") + 1
                offenders.append(
                    f"{relative}:{line} carries a private machine path")
            for pattern, expression in compiled:
                match = expression.search(text)
                if match:
                    # The matched text itself is NOT reported: that would put
                    # the leak in the test output, which is the thing being
                    # prevented. The pattern and the line number locate it.
                    line = text[:match.start()].count("\n") + 1
                    offenders.append(f"{relative}:{line} matched {pattern!r}")
        self.assertEqual(offenders, [], offenders)

    def test_the_path_scan_covers_a_real_population(self):
        """The scoping must not quietly become an exemption for everything.

        Tests are excluded from the path scan because they need sample paths
        (see _private_path_leaks). That is only defensible while the rest of
        the tree is genuinely scanned, so count it: source, docs, workflows,
        schemas and data, hundreds of files, every one of them read.
        """
        listing = _git("ls-files")
        scanned = [f for f in listing.stdout.split("\n")
                   if f and not f.startswith("tests/")]
        self.assertGreater(len(scanned), 200,
                           "the non-test population must be substantial")
        for required in ("dmi_capture/cli.py", "scripts/publication_hold.py",
                         "docs/operations/PRIVATE_CAPTURE.md",
                         ".github/workflows/deploy_production.yml"):
            self.assertIn(required, scanned)

    def test_the_leak_scan_is_not_vacuous(self):
        """Each pattern catches a real leak and spares its discussion."""
        import re
        # Built from pieces, deliberately. Written whole they would be
        # literals in this file, and the scan would match its own samples —
        # the self-referencing trap this repository has hit before. Split
        # across a concatenation, no pattern matches the source text while
        # every pattern still sees the assembled sample.
        value = "abcdef0123456789"
        leaks = ("registrationkey" + "=" + value,
                 'BLS_API_KEY' + '="' + value + '"',
                 "api_key" + "=" + value)
        spared = ("`/Users/...`",
                  # The deployment host's own home directory: documented
                  # repository content, named all through docs/repair/.
                  "/home/dmianalysis/public_html/",
                  "BLS_API_KEY=your_bls_api_key_here",
                  'export BLS_API_KEY="your_key_here"',
                  "BLS_API_KEY=$SECRET",
                  '_LOCAL_PATH_PREFIXES = ("/Users/", "/home/")')
        expressions = [re.compile(p) for p in LEAK_PATTERNS]
        for sample in leaks:
            with self.subTest(leak=sample):
                self.assertTrue(any(e.search(sample) for e in expressions),
                                f"{sample!r} should be caught")
        for sample in spared:
            with self.subTest(spared=sample):
                self.assertFalse(any(e.search(sample) for e in expressions),
                                 f"{sample!r} should not be caught")

    def test_the_private_path_check_separates_public_from_private(self):
        """Non-vacuous, and the same answer on every machine.

        A developer's home is caught without being written down: it is
        home-shaped and it is not one of the two public ones. That is why the
        operator's name stays out of the repository.

        The samples are built from pieces so that no literal in this file
        matches the pattern — this file is itself in the scanned tree for the
        credential patterns, and a scan matching its own samples is the trap
        this repository has hit before.
        """
        for private in ("/Users/" + "somebody/dev/dmi/x.sh",
                        "/home/" + "somebody/dev/dmi/x.sh"):
            with self.subTest(private=private):
                self.assertTrue(_private_path_leaks(private), private)
        for public in (
                # GitHub's checkout root, recorded in archived CI evidence a
                # runner produced. The case that failed CI twice.
                "/home/runner/work/dmi/dmi",
                # The deployment host's home, which is what docs/repair/ and
                # the deploy workflows are about.
                "/home/agiraces/public_html/index.html",
        ):
            with self.subTest(public=public):
                self.assertEqual(_private_path_leaks(public), [], public)

    def test_the_capture_package_hardcodes_no_absolute_path(self):
        for path in sorted((ROOT / "dmi_capture").glob("*.py")):
            text = path.read_text()
            with self.subTest(module=path.name):
                self.assertNotIn("/Users/", text)
                self.assertNotIn("/Volumes/", text)
                self.assertNotIn("C:\\\\", text)


class TestE02ThePacketVerifier(unittest.TestCase):
    """The verifier itself, against packets built for the purpose.

    It is checked here rather than only against the real packet, because a
    test that can only run where the real packet happens to be is not a test.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="dmi-packet-test-")
        self.base = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.packet = self.base / "packet-under-test"
        (self.packet / "01_baseline").mkdir(parents=True)
        (self.packet / "packet").mkdir()
        (self.packet / "01_baseline" / "a.md").write_text("alpha\n")
        (self.packet / "01_baseline" / "b.json").write_text('{"k": 1}\n')
        (self.packet / "00_README.md").write_text("readme\n")
        self._seal()

    def _seal(self):
        payloads = sorted(
            p.relative_to(self.packet).as_posix()
            for p in self.packet.rglob("*")
            if p.is_file() and p.relative_to(self.packet).as_posix()
            not in verifier.SELF_EXCLUDED)
        lines = [f"{verifier.digest(self.packet / rel)}  {rel}"
                 for rel in payloads]
        (self.packet / "packet" / "SHA256SUMS.txt").write_text(
            "\n".join(lines) + "\n")

    def _zip(self) -> Path:
        archive = self.base / "packet-under-test.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
            for path in sorted(self.packet.rglob("*")):
                if path.is_file():
                    bundle.write(path, f"{self.packet.name}/"
                                       f"{path.relative_to(self.packet).as_posix()}")
        return archive

    def test_a_sound_packet_verifies(self):
        report = verifier.check_tree(self.packet)
        self.assertTrue(report["ok"], report["problems"])
        self.assertEqual(report["payloads_declared"], 3)
        self.assertEqual(report["payloads_verified"], 3)

    def test_a_changed_payload_is_caught(self):
        (self.packet / "01_baseline" / "a.md").write_text("altered\n")
        report = verifier.check_tree(self.packet)
        self.assertFalse(report["ok"])
        self.assertTrue(any("01_baseline/a.md" in p
                            for p in report["problems"]), report["problems"])

    def test_a_removed_payload_is_caught(self):
        (self.packet / "01_baseline" / "b.json").unlink()
        report = verifier.check_tree(self.packet)
        self.assertFalse(report["ok"])
        self.assertTrue(any("missing: 01_baseline/b.json" in p
                            for p in report["problems"]))

    def test_an_added_file_is_caught(self):
        (self.packet / "01_baseline" / "extra.txt").write_text("surprise\n")
        report = verifier.check_tree(self.packet)
        self.assertFalse(report["ok"])
        self.assertTrue(any("not in the manifest" in p
                            for p in report["problems"]))

    def test_a_manifest_that_covers_itself_is_refused(self):
        manifest = self.packet / "packet" / "SHA256SUMS.txt"
        manifest.write_text(manifest.read_text()
                            + f"{'0' * 64}  packet/SHA256SUMS.txt\n")
        report = verifier.check_tree(self.packet)
        self.assertFalse(report["ok"])
        self.assertTrue(any("cannot cover the file that records it" in p
                            for p in report["problems"]))

    def test_a_duplicated_manifest_line_is_refused(self):
        manifest = self.packet / "packet" / "SHA256SUMS.txt"
        first = manifest.read_text().splitlines()[0]
        manifest.write_text(manifest.read_text() + first + "\n")
        with self.assertRaises(ValueError) as caught:
            verifier.check_tree(self.packet)
        self.assertIn("a second time", str(caught.exception))

    def test_an_absent_manifest_is_refused(self):
        (self.packet / "packet" / "SHA256SUMS.txt").unlink()
        with self.assertRaises(FileNotFoundError):
            verifier.check_tree(self.packet)

    def test_a_zip_verifies_from_a_fresh_extraction(self):
        archive = self._zip()
        target = self.base / "fresh"
        report = verifier.check_zip(archive, target)
        self.assertTrue(report["ok"], report.get("problems"))
        self.assertEqual(report["payloads_verified"], 3)
        self.assertEqual(report["zip_bytes"], archive.stat().st_size)
        self.assertEqual(len(report["zip_sha256"]), 64)

    def test_extracting_into_a_non_empty_directory_is_refused(self):
        archive = self._zip()
        target = self.base / "dirty"
        target.mkdir()
        (target / "already-here.txt").write_text("x")
        with self.assertRaises(ValueError) as caught:
            verifier.check_zip(archive, target)
        self.assertIn("is not empty", str(caught.exception))

    def test_an_unsafe_member_path_is_refused(self):
        archive = self.base / "evil.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("../escape.txt", "no")
        report = verifier.check_zip(archive, self.base / "evil-out")
        self.assertFalse(report["ok"])
        self.assertTrue(any("unsafe member path" in p
                            for p in report["problems"]))

    def test_the_command_line_returns_the_right_codes(self):
        self.assertEqual(verifier.main([str(self.packet)]), verifier.EXIT_OK)
        (self.packet / "00_README.md").write_text("tampered\n")
        self.assertEqual(verifier.main([str(self.packet)]),
                         verifier.EXIT_FAILED)
        self.assertEqual(verifier.main([str(self.base / "nope.zip")]),
                         verifier.EXIT_USAGE)
        self.assertEqual(verifier.main([str(self._zip())]),
                         verifier.EXIT_USAGE,
                         "a ZIP without --extract-to is a usage error, not a "
                         "guess at where to put it")

    def test_ordinary_output_does_not_print_full_private_paths(self):
        import io
        from contextlib import redirect_stdout
        (self.packet / "00_README.md").write_text("tampered\n")
        out = io.StringIO()
        with redirect_stdout(out):
            verifier.main([str(self.packet)])
        self.assertNotIn(str(self.packet), out.getvalue())
        out = io.StringIO()
        with redirect_stdout(out):
            verifier.main([str(self.packet), "--verbose"])
        self.assertIn(str(self.packet), out.getvalue())


_INVENTORY_CACHE = {}


def _truthful_inventory():
    """A protected inventory that is true of this repository.

    The verifier now recomputes every digest from the object store at the two
    revisions the inventory names, because the sixth review fabricated an
    equal base/head pair and the stage reported no change -- two fabrications
    agreeing with each other is not evidence that nothing changed. So the
    fixture has to be truthful to exercise the stage at all, which is the
    point: a fixture carrying invented digests was what made inventing them
    look acceptable.

    Base is the branch's merge base, where this branch's added schemas and
    fixtures genuinely do not exist, so "added" entries are real additions
    rather than declared ones.
    """
    if not _INVENTORY_CACHE:
        from scripts.verify_capture_packet import (_git, _git_blob_digests,
                                                   _protected_paths)
        head = (_git(ROOT, "rev-parse", "HEAD") or "").strip()
        base = (_git(ROOT, "merge-base", "origin/main", "HEAD") or "").strip()
        names = sorted(_protected_paths(ROOT, head) or [])
        at_head = _git_blob_digests(ROOT, head, names)
        at_base = _git_blob_digests(ROOT, base, names) if base else {}
        _INVENTORY_CACHE["value"] = (base, head, {
            name: {"base_sha256": at_base.get(name),
                   "head_sha256": at_head.get(name)} for name in names})
    return _INVENTORY_CACHE["value"]


class TestR4TheCapturePacketVerifierDetectsWhatItChecks(unittest.TestCase):
    """E02: the verifier's own stages accepted invalid inputs.

    SUPERSEDED CONTRACT. ``scripts/verify_capture_packet.py`` passed its
    stages on four deliberately broken inputs, which the fourth independent
    review fed to the methods directly:

    * **a whole interpreter's rows deleted** -- the matrix loop iterated over
      the interpreters that *appeared*, so one that stopped appearing was
      never missed;
    * **one assignment duplicated** -- assignments were collected into a set,
      which absorbs a repeat;
    * **an extra protected output declared** under ``data/outputs/`` -- round
      four had made "added" a free pass, and a new published output is
      exactly what the hold exists to prevent;
    * **a replay reporting its own archive unverified while claiming
      agreement and independence** -- each verdict was asserted on its own
      and none against another.

    A verifier that cannot fail is not evidence. Each stage is exercised here
    against a valid control as well, so a stage cannot pass these by
    refusing everything.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dmi-verifier-case-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "packet" / "03-test-matrix").mkdir(parents=True)
        (self.root / "packet" / "01-baseline-and-scope").mkdir(parents=True)
        self.pinned = json.loads(
            (ROOT / "tests" / "acceptance_cases.json").read_text())
        shutil.copyfile(ROOT / "tests" / "acceptance_cases.json",
                        self.root / "packet" / "03-test-matrix"
                        / "acceptance_cases.json")
        self.interpreters = ("3.12.16", "3.13.18")
        self._write_cases(self._rows())
        self._write_protected({})

    def _rows(self):
        return [{"row": row, "node_id": node, "interpreter": version,
                 "pinned": "yes", "actual_outcome": "PASSED"}
                for version in self.interpreters
                for row, nodes in sorted(self.pinned["rows"].items())
                for node in nodes]

    def _write_cases(self, rows):
        path = self.root / "packet" / "03-test-matrix" / "cases.csv"
        with path.open("w", newline="") as handle:
            writer = csv.DictWriter(
                handle, ["row", "node_id", "interpreter", "pinned",
                         "actual_outcome"])
            writer.writeheader()
            writer.writerows(rows)

    def _write_protected(self, extra):
        """A COMPLETE inventory, built from this checkout's own tracked tree.

        A two-entry fixture would now fail the completeness check, and
        rightly: the fifth review emptied the inventory and every other check
        passed vacuously, so the stage asks whether the inventory describes
        the tree before it asks whether anything in it is wrong. A fixture
        that cannot satisfy that check cannot exercise the stage.
        """
        base, head, files = _truthful_inventory()
        self.assertTrue(files, "no protected paths found in this checkout")
        files = {name: dict(value) for name, value in files.items()}
        files.update(extra)
        (self.root / "packet" / "01-baseline-and-scope"
         / "protected-tree-digests.json").write_text(json.dumps({
             "base": base, "head": head, "file_count": len(files),
             "files": files,
             "mismatches": [n for n, m in files.items()
                            if m["base_sha256"] != m["head_sha256"]]}))

    def _verifier(self):
        from scripts.verify_capture_packet import Verifier
        return Verifier(self.root / "nonexistent.zip", self.root, [])

    # -- the matrix stage -------------------------------------------------

    def test_a_valid_matrix_passes_the_matrix_stage(self):
        verifier = self._verifier()
        verifier.matrix(self.root)
        self.assertEqual(verifier.problems, [])

    def test_deleting_one_interpreters_rows_is_detected(self):
        self._write_cases([r for r in self._rows()
                           if r["interpreter"] != "3.13.18"])
        verifier = self._verifier()
        verifier.matrix(self.root)
        self.assertIn("the matrix covers at least two interpreters",
                      verifier.problems)

    def test_duplicating_one_assignment_is_detected(self):
        rows = self._rows()
        self._write_cases(rows + [rows[0]])
        verifier = self._verifier()
        verifier.matrix(self.root)
        self.assertTrue(
            any("exactly once" in p for p in verifier.problems),
            verifier.problems)
        reported = [c for c in verifier.record["checks"]
                    if "exactly once" in c["check"] and not c["ok"]]
        self.assertTrue(reported[0]["duplicated"], reported[0])

    def test_dropping_one_assignment_is_detected(self):
        self._write_cases(self._rows()[1:])
        verifier = self._verifier()
        verifier.matrix(self.root)
        self.assertTrue(any("exactly once" in p for p in verifier.problems),
                        verifier.problems)

    def test_an_unpinned_row_is_detected(self):
        rows = self._rows()
        rows[0] = dict(rows[0], pinned="no")
        self._write_cases(rows)
        verifier = self._verifier()
        verifier.matrix(self.root)
        self.assertIn("no case row is reported as unpinned", verifier.problems)

    def test_a_failing_row_is_detected(self):
        rows = self._rows()
        rows[0] = dict(rows[0], actual_outcome="FAILED")
        self._write_cases(rows)
        verifier = self._verifier()
        verifier.matrix(self.root)
        self.assertIn("no case row reports a failure", verifier.problems)

    # -- the protected stage ----------------------------------------------

    def test_a_valid_protected_inventory_passes(self):
        verifier = self._verifier()
        verifier.protected(self.root)
        self.assertEqual(verifier.problems, [])

    def test_an_added_published_output_is_detected(self):
        self._write_protected({"data/outputs/unapproved-test.json":
                               {"base_sha256": None, "head_sha256": "0" * 64}})
        verifier = self._verifier()
        verifier.protected(self.root)
        self.assertIn("every added protected path is an approved kind",
                      verifier.problems)

    def test_an_added_schema_is_still_permitted(self):
        """The round-four finding must not be undone by the later fixes.

        A real addition, not a declared one. This branch genuinely adds
        schemas that do not exist at the merge base, so the inventory records
        them with no base digest -- and that must still pass, because adding
        a schema is not changing protected data. Inventing a path with an
        invented digest would no longer reach the question: the digests are
        now recomputed from the object store, so a path git does not have is
        rejected before anything asks whether additions are permitted.
        """
        _, _, truthful = _truthful_inventory()
        added = sorted(name for name, value in truthful.items()
                       if value["base_sha256"] is None
                       and name.startswith("schemas/"))
        self.assertTrue(added, "this branch adds no schema to test with")
        self._write_protected({})
        verifier = self._verifier()
        verifier.protected(self.root)
        self.assertEqual(verifier.problems, [])
        recorded = json.loads(
            (self.root / "packet" / "01-baseline-and-scope"
             / "protected-tree-digests.json").read_text())["files"]
        for name in added:
            self.assertIsNone(recorded[name]["base_sha256"], name)
            self.assertIsNotNone(recorded[name]["head_sha256"], name)

    def test_a_protected_file_changed_in_place_is_detected(self):
        self._write_protected({"data/outputs/latest.json":
                               {"base_sha256": "b" * 64,
                                "head_sha256": "c" * 64}})
        verifier = self._verifier()
        verifier.protected(self.root)
        self.assertIn("no protected file was changed in place or removed",
                      verifier.problems)

    def test_a_protected_file_removed_is_detected(self):
        self._write_protected({"data/outputs/latest.json":
                               {"base_sha256": "b" * 64,
                                "head_sha256": None}})
        verifier = self._verifier()
        verifier.protected(self.root)
        self.assertIn("no protected file was changed in place or removed",
                      verifier.problems)

    # -- the replay-verdict stage -----------------------------------------

    def _report(self, **overrides):
        report = {
            "assembly_id": "asm-2026-12-test",
            "specifications": ["baseline", "slack_plus"],
            "simulated": True, "archive_verified": True,
            "environment_verified": True,
            "agrees_with_reference": False,
            "reference_independent": False,
            "independently_confirmed": False,
            "eligible_for_publication": False,
            "cell_count": 18,
            "selected_receipts": {
                role: {"receipt_id": f"rcpt-{role}",
                       "source_mode": "synthetic_fixture",
                       "sha256": hashlib.sha256(role.encode()).hexdigest()}
                for role in ("u3", "u6", "cpi")},
            "results": {spec: {"dmi_by_group": [
                {"group_id": f"Q{n}", "dmi": 6.9 - n / 50}
                for n in range(1, 6)]}
                for spec in ("baseline", "slack_plus")},
            "reconciliation": {"status": "pending_no_reference",
                               "reference_establishes_independence": False,
                               "reference_provenance": None},
        }
        report.update(overrides)
        return report

    def _verdicts_on(self, report, *, expected=...):
        verifier = self._verifier()
        manifest = {"assembly_id": report["assembly_id"],
                    "members": [{"role": role, "receipt_id": f"rcpt-{role}",
                                 "source_mode": "synthetic_fixture",
                                 "sha256": hashlib.sha256(
                                     role.encode()).hexdigest()}
                                for role in ("u3", "u6", "cpi")]}
        # Expected results for this assembly, as the packet now has to carry
        # for every complete one. Default: exactly what the report claims, so
        # a case that changes nothing agrees and a case that changes a value
        # is caught by the comparison rather than by the fixture.
        verifier._expected_cache = (
            {report["assembly_id"]: json.loads(json.dumps(report["results"]))}
            if expected is ... else expected)
        with patch.object(verifier, "run",
                          return_value=(0, json.dumps(report), "")):
            verifier._replay_verdicts("python", "test", self.root, manifest)
        return verifier

    def test_a_consistent_pending_replay_passes_the_verdict_stage(self):
        self.assertEqual(self._verdicts_on(self._report()).problems, [])

    def test_an_unverified_archive_is_detected(self):
        verifier = self._verdicts_on(self._report(archive_verified=False))
        self.assertTrue(any("verified its archive" in p
                            for p in verifier.problems), verifier.problems)

    def test_an_unverified_environment_is_detected(self):
        verifier = self._verdicts_on(self._report(environment_verified=False))
        self.assertTrue(any("verified its environment" in p
                            for p in verifier.problems), verifier.problems)

    def test_agreement_without_a_reconciliation_is_detected(self):
        verifier = self._verdicts_on(self._report(agrees_with_reference=True))
        self.assertTrue(any("agrees only when it reconciled" in p
                            for p in verifier.problems), verifier.problems)

    def test_independence_without_a_published_reference_is_detected(self):
        verifier = self._verdicts_on(self._report(reference_independent=True))
        self.assertTrue(any("claims independence only" in p
                            for p in verifier.problems), verifier.problems)

    def test_the_reviews_exact_contradiction_is_detected(self):
        """All four flipped fields at once, as the review supplied them."""
        verifier = self._verdicts_on(self._report(
            archive_verified=False, environment_verified=False,
            agrees_with_reference=True, reference_independent=True,
            independently_confirmed=False))
        self.assertTrue(verifier.problems)
        self.assertGreaterEqual(len(verifier.problems), 4, verifier.problems)

    def test_confirmation_without_agreement_is_detected(self):
        verifier = self._verdicts_on(
            self._report(independently_confirmed=True))
        self.assertTrue(any("confirms only when" in p
                            for p in verifier.problems), verifier.problems)

    def test_a_reconciled_published_reference_is_accepted(self):
        """The positive control: consistency, not a blanket refusal."""
        verifier = self._verdicts_on(self._report(
            simulated=True, agrees_with_reference=True,
            reference_independent=True, independently_confirmed=False,
            reconciliation={"status": "reconciled",
                            "reference_establishes_independence": True,
                            "reference_provenance": "published_release"}))
        self.assertEqual(verifier.problems, [])

    def test_a_wrong_cell_count_is_detected(self):
        verifier = self._verdicts_on(self._report(cell_count=17))
        self.assertTrue(any("binds 18 cells" in p for p in verifier.problems),
                        verifier.problems)

    def test_a_receipt_the_manifest_does_not_name_is_detected(self):
        report = self._report()
        report["selected_receipts"]["u6"] = {"receipt_id": "rcpt-somebody-else",
                                            "source_mode": "synthetic_fixture"}
        verifier = self._verdicts_on(report)
        self.assertTrue(any("agrees with its manifest" in p
                            for p in verifier.problems), verifier.problems)

    def test_a_mode_the_manifest_does_not_agree_with_is_detected(self):
        report = self._report()
        report["selected_receipts"]["cpi"]["source_mode"] = "live_api"
        verifier = self._verdicts_on(report)
        self.assertTrue(any("agrees with its manifest" in p
                            for p in verifier.problems), verifier.problems)

    def test_a_missing_role_is_detected(self):
        report = self._report()
        del report["selected_receipts"]["u3"]
        verifier = self._verdicts_on(report)
        self.assertTrue(any("a receipt for every role" in p
                            for p in verifier.problems), verifier.problems)

    def test_a_missing_quintile_is_detected(self):
        report = self._report()
        report["results"]["baseline"]["dmi_by_group"].pop()
        verifier = self._verdicts_on(report)
        self.assertTrue(any("five quintiles for baseline" in p
                            for p in verifier.problems), verifier.problems)

    def test_a_missing_specification_is_detected(self):
        verifier = self._verdicts_on(
            self._report(specifications=["baseline"]))
        self.assertTrue(any("both specifications" in p
                            for p in verifier.problems), verifier.problems)

    def test_a_digest_failure_cannot_stand_in_for_a_stage_result(self):
        """Each stage's verdict comes from that stage, not from a neighbour.

        A packet can fail its digest check and still have a valid matrix; a
        stage that reported the digest failure as its own finding would hide
        whether it ever looked.
        """
        verifier = self._verifier()
        verifier.check("a digest failure elsewhere", False, note="unrelated")
        before = list(verifier.problems)
        verifier.matrix(self.root)
        self.assertEqual(verifier.problems, before)


class TestR5TheVerifierCannotMissASuccessorOrAMislabelledRow(unittest.TestCase):
    """E02, C07-C08: five more stage inputs that the verifier accepted.

    SUPERSEDED CONTRACT. The fifth independent review repeated round four's
    four controls -- all four were detected -- and then made five further
    single changes, each of which passed:

    * **every 3.13 row relabelled `3.12.99`.** "At least two interpreters"
      counted distinct version strings, so one interpreter reported twice
      under two labels satisfied a check about cross-interpreter evidence.
    * **one row marked PASSED while its own columns recorded exit 1, a
      traceback and a protected write.** The outcome column was read; the
      columns contradicting it were not.
    * **an empty protected inventory.** Every protected check asked whether
      any listed entry was bad, and none asked whether the inventory
      described the tree, so listing nothing passed them all.
    * **a Q1 of 99 substituted into the successor assembly**, and
    * **the successor's results removed entirely.** The comparison ran only
      when a single discovered shipped report named the assembly being
      checked, so the successor was never compared with anything. The same
      change to the *pending* assembly was detected -- which is what made
      this look covered.

    Each gap is exercised against a valid control of the same shape, so a
    stage cannot satisfy these by refusing everything.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dmi-verifier-r5-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "packet" / "03-test-matrix").mkdir(parents=True)
        (self.root / "packet" / "01-baseline-and-scope").mkdir(parents=True)
        shutil.copyfile(ROOT / "tests" / "acceptance_cases.json",
                        self.root / "packet" / "03-test-matrix"
                        / "acceptance_cases.json")
        self.pinned = json.loads(
            (ROOT / "tests" / "acceptance_cases.json").read_text())
        self._write_cases(self._rows())

    def _rows(self, interpreters=("3.12.16", "3.13.18")):
        return [{"row": row, "node_id": node, "interpreter": version,
                 "pinned": "yes", "actual_outcome": "PASSED",
                 "expected_exit": "0", "actual_exit": "0", "tracebacks": "0",
                 "protected_writes": "0", "attempted_network_calls": "0"}
                for version in interpreters
                for row, nodes in sorted(self.pinned["rows"].items())
                for node in nodes]

    def _write_cases(self, rows):
        path = self.root / "packet" / "03-test-matrix" / "cases.csv"
        with path.open("w", newline="") as handle:
            writer = csv.DictWriter(
                handle, ["row", "node_id", "interpreter", "pinned",
                         "actual_outcome", "expected_exit", "actual_exit",
                         "tracebacks", "protected_writes",
                         "attempted_network_calls"])
            writer.writeheader()
            writer.writerows(rows)

    def _verifier(self):
        from scripts.verify_capture_packet import Verifier
        return Verifier(self.root / "nonexistent.zip", self.root, [])

    def _matrix(self, rows):
        self._write_cases(rows)
        verifier = self._verifier()
        verifier.matrix(self.root)
        return verifier

    # -- interpreter families ---------------------------------------------

    def test_two_real_interpreters_pass(self):
        verifier = self._matrix(self._rows())
        self.assertEqual([p for p in verifier.problems
                          if "interpreter" in p or "famil" in p], [])

    def test_relabelling_the_second_interpreter_is_detected(self):
        """The review's exact change: every 3.13 row becomes 3.12.99."""
        rows = [dict(r, interpreter="3.12.99")
                if r["interpreter"].startswith("3.13") else r
                for r in self._rows()]
        verifier = self._matrix(rows)
        self.assertTrue(
            any("required interpreter families" in p
                for p in verifier.problems), verifier.problems)

    def test_two_patch_versions_of_one_family_are_detected(self):
        rows = [dict(r, interpreter="3.12.7")
                if r["interpreter"].startswith("3.13") else r
                for r in self._rows()]
        verifier = self._matrix(rows)
        self.assertTrue(any("exactly one 3.12 interpreter" in p
                            for p in verifier.problems), verifier.problems)

    def test_a_third_interpreter_family_is_detected(self):
        verifier = self._matrix(
            self._rows(("3.12.16", "3.13.18", "3.14.0")))
        self.assertTrue(
            any("required interpreter families" in p
                for p in verifier.problems), verifier.problems)

    # -- a row that contradicts itself ------------------------------------

    def test_a_row_marked_passed_with_a_failing_exit_is_detected(self):
        rows = self._rows()
        rows[0] = dict(rows[0], actual_exit="1", tracebacks="1",
                       protected_writes="1")
        verifier = self._matrix(rows)
        self.assertTrue(
            any("agrees with its own diagnostics" in p
                for p in verifier.problems), verifier.problems)

    def test_each_contradicting_column_is_detected_on_its_own(self):
        for field in ("actual_exit", "tracebacks", "protected_writes",
                      "attempted_network_calls"):
            with self.subTest(field=field):
                rows = self._rows()
                rows[0] = dict(rows[0], **{field: "1"})
                verifier = self._matrix(rows)
                self.assertTrue(
                    any("agrees with its own diagnostics" in p
                        for p in verifier.problems),
                    (field, verifier.problems))

    def test_a_row_whose_actual_exit_misses_its_expected_exit_is_detected(self):
        rows = self._rows()
        rows[0] = dict(rows[0], expected_exit="2", actual_exit="0")
        verifier = self._matrix(rows)
        self.assertTrue(
            any("agrees with its own diagnostics" in p
                for p in verifier.problems), verifier.problems)

    def test_a_row_expected_to_refuse_and_refusing_still_passes(self):
        """The positive control: a nonzero exit is not itself a defect.

        A case whose operation is *expected* to refuse reports exit 2 and
        passes; it is the disagreement between the columns that is reported,
        not the exit.
        """
        rows = self._rows()
        rows[0] = dict(rows[0], expected_exit="2", actual_exit="2")
        verifier = self._matrix(rows)
        self.assertEqual([p for p in verifier.problems
                          if "agrees with its own diagnostics" in p], [])

    # -- the protected inventory ------------------------------------------

    def _write_protected(self, files, **document):
        base, head, _ = _truthful_inventory()
        payload = {"base": base, "head": head,
                   "file_count": len(files), "files": files,
                   "mismatches": [n for n, m in files.items()
                                  if m["base_sha256"] != m["head_sha256"]]}
        payload.update(document)
        (self.root / "packet" / "01-baseline-and-scope"
         / "protected-tree-digests.json").write_text(json.dumps(payload))

    def _complete(self):
        """Every protected path, with the digests the objects actually have."""
        return {name: dict(value)
                for name, value in _truthful_inventory()[2].items()}

    def test_a_complete_inventory_passes(self):
        self._write_protected(self._complete())
        verifier = self._verifier()
        verifier.protected(self.root)
        self.assertEqual(verifier.problems, [])

    def test_an_empty_inventory_is_detected(self):
        self._write_protected({})
        verifier = self._verifier()
        verifier.protected(self.root)
        self.assertIn("the protected inventory is not empty",
                      verifier.problems)

    def test_an_inventory_missing_protected_paths_is_detected(self):
        files = self._complete()
        files.pop(sorted(files)[0])
        self._write_protected(files)
        verifier = self._verifier()
        verifier.protected(self.root)
        self.assertTrue(
            any("covers every protected path" in p
                for p in verifier.problems), verifier.problems)

    def test_an_inventory_that_miscounts_itself_is_detected(self):
        self._write_protected(self._complete(), file_count=3)
        verifier = self._verifier()
        verifier.protected(self.root)
        self.assertTrue(any("agrees with its own count" in p
                            for p in verifier.problems), verifier.problems)

    # -- expected results, for every assembly -----------------------------

    def _results(self, q1=6.9):
        return {spec: {"dmi_by_group":
                       [{"group_id": f"Q{n}", "dmi": q1 if n == 1 else 6.8}
                        for n in range(1, 6)],
                       "inflation_contributions": [{"contribution": 2.6}]}
                for spec in ("baseline", "slack_plus")}

    def _report(self, identifier, results):
        return {"assembly_id": identifier,
                "specifications": ["baseline", "slack_plus"],
                "simulated": True, "archive_verified": True,
                "environment_verified": True,
                "agrees_with_reference": False, "reference_independent": False,
                "independently_confirmed": False,
                "eligible_for_publication": False, "cell_count": 18,
                "selected_receipts": {
                    role: {"receipt_id": f"rcpt-{role}",
                           "source_mode": "synthetic_fixture"}
                    for role in ("u3", "u6", "cpi")},
                "reconciliation": {"status": "pending_no_reference",
                                   "reference_establishes_independence": False,
                                   "reference_provenance": None},
                "results": results}

    def _check(self, identifier, reported, expected_map):
        verifier = self._verifier()
        verifier._expected_cache = expected_map
        manifest = {"assembly_id": identifier,
                    "members": [{"role": role, "receipt_id": f"rcpt-{role}",
                                 "source_mode": "synthetic_fixture"}
                                for role in ("u3", "u6", "cpi")]}
        report = self._report(identifier, reported)
        with patch.object(verifier, "run",
                          return_value=(0, json.dumps(report), "")):
            verifier._replay_verdicts("python", "test", self.root, manifest)
        return verifier

    def test_each_assembly_is_compared_against_its_own_expected_results(self):
        """The successor, not only the assembly a shipped report names."""
        for identifier in ("asm-pending", "asm-successor"):
            with self.subTest(assembly=identifier):
                expected = {"asm-pending": self._results(),
                            "asm-successor": self._results()}
                verifier = self._check(identifier, self._results(q1=99),
                                       expected)
                self.assertTrue(
                    any("matches its expected results" in p
                        for p in verifier.problems),
                    (identifier, verifier.problems))

    def test_a_successor_with_no_results_at_all_is_detected(self):
        expected = {"asm-successor": self._results()}
        verifier = self._check("asm-successor", {}, expected)
        self.assertTrue(verifier.problems)
        self.assertTrue(
            any("reports every expected group" in p or "both specifications"
                in p or "matches its expected results" in p
                for p in verifier.problems), verifier.problems)

    def test_an_assembly_with_no_expected_results_is_detected(self):
        verifier = self._check("asm-successor", self._results(), {})
        self.assertTrue(
            any("carries expected results" in p for p in verifier.problems),
            verifier.problems)

    def test_matching_results_pass_for_every_assembly(self):
        """The positive control, for both."""
        for identifier in ("asm-pending", "asm-successor"):
            with self.subTest(assembly=identifier):
                expected = {identifier: self._results()}
                verifier = self._check(identifier, self._results(), expected)
                self.assertEqual(verifier.problems, [], identifier)

    def test_expected_results_missing_a_specification_are_detected(self):
        expected = {"asm-successor": {"baseline": self._results()["baseline"]}}
        verifier = self._check("asm-successor", self._results(), expected)
        self.assertTrue(any("both specifications" in p
                            for p in verifier.problems), verifier.problems)


class TestR6TheVerifierChecksWhatItClaimsToProve(unittest.TestCase):
    """Six single substitutions the sixth independent review got past it.

    Each stage was exercised in isolation against a real replay response, so
    each failure is about what the verifier reads rather than about how a
    packet was built. None of them changed the submitted evidence: the real
    scores and manifests passed. They mark what the verifier does not prove.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dmi-verifier-r6-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "packet" / "01-baseline-and-scope").mkdir(parents=True)
        (self.root / "packet" / "03-test-matrix").mkdir(parents=True)
        (self.root / "packet" / "03-test-matrix" / "note.txt").write_text("x")

    def _verifier(self):
        from scripts.verify_capture_packet import Verifier
        return Verifier(self.root, self.root, ["python"])

    def _report(self, **overrides):
        report = {
            "assembly_id": "asm-2026-12-test",
            "specifications": ["baseline", "slack_plus"],
            "simulated": True, "archive_verified": True,
            "environment_verified": True,
            "agrees_with_reference": False,
            "reference_independent": False,
            "independently_confirmed": False,
            "eligible_for_publication": False,
            "cell_count": 18,
            "selected_receipts": {
                role: {"receipt_id": f"rcpt-{role}",
                       "source_mode": "synthetic_fixture",
                       "sha256": hashlib.sha256(role.encode()).hexdigest()}
                for role in ("u3", "u6", "cpi")},
            "results": {spec: {"dmi_by_group": [
                {"group_id": f"Q{n}", "dmi": 6.9 - n / 50}
                for n in range(1, 6)]}
                for spec in ("baseline", "slack_plus")},
            "reconciliation": {"status": "pending_no_reference",
                               "reference_establishes_independence": False,
                               "reference_provenance": None},
        }
        report.update(overrides)
        return report

    def _manifest_for(self, report):
        return {"assembly_id": report["assembly_id"],
                "members": [{"role": role, "receipt_id": f"rcpt-{role}",
                             "source_mode": "synthetic_fixture",
                             "sha256": hashlib.sha256(
                                 role.encode()).hexdigest()}
                            for role in ("u3", "u6", "cpi")]}

    def _verdicts_on(self, report, *, expected=...):
        verifier = self._verifier()
        verifier._expected_cache = (
            {report["assembly_id"]: json.loads(json.dumps(report["results"]))}
            if expected is ... else expected)
        with patch.object(verifier, "run",
                          return_value=(0, json.dumps(report), "")):
            verifier._replay_verdicts("python", "test", self.root,
                                      self._manifest_for(report))
        return verifier

    def _write_protected(self, files, **document):
        base, head, _ = _truthful_inventory()
        payload = {"base": base, "head": head,
                   "file_count": len(files), "files": files,
                   "mismatches": [n for n, m in files.items()
                                  if m["base_sha256"] != m["head_sha256"]]}
        payload.update(document)
        (self.root / "packet" / "01-baseline-and-scope"
         / "protected-tree-digests.json").write_text(json.dumps(payload))

    def _complete(self):
        return {name: dict(value)
                for name, value in _truthful_inventory()[2].items()}

    # -- the replay answers about the assembly that was asked for ------------

    def test_a_response_relabelled_with_another_assembly_is_detected(self):
        report = self._report()
        manifest = self._manifest_for(report)
        verifier = self._verifier()
        verifier._expected_cache = {report["assembly_id"]: report["results"]}
        relabelled = dict(report, assembly_id="asm-2026-12-other")
        with patch.object(verifier, "run",
                          return_value=(0, json.dumps(relabelled), "")):
            verifier._replay_verdicts("python", "test", self.root, manifest)
        self.assertTrue(
            [p for p in verifier.problems if "answers about it" in p],
            verifier.problems)

    def test_a_response_about_the_requested_assembly_passes(self):
        verifier = self._verdicts_on(self._report())
        self.assertEqual([p for p in verifier.problems
                          if "answers about it" in p], [])

    # -- receipt digests, not only identities and modes ----------------------

    def test_a_wrong_receipt_digest_is_detected(self):
        report = self._report()
        report["selected_receipts"]["u6"]["sha256"] = "0" * 64
        verifier = self._verdicts_on(report)
        failed = [c for c in verifier.record["checks"]
                  if not c["ok"] and "receipt, mode and digest" in c["check"]]
        self.assertTrue(failed, verifier.record["checks"])
        self.assertIn("u6.sha256", failed[0]["disagreeing"])

    def test_every_role_is_checked_not_only_the_first(self):
        for role in ("u3", "u6", "cpi"):
            with self.subTest(role=role):
                report = self._report()
                report["selected_receipts"][role]["sha256"] = "0" * 64
                verifier = self._verdicts_on(report)
                failed = [c for c in verifier.record["checks"]
                          if not c["ok"]
                          and "receipt, mode and digest" in c["check"]]
                self.assertTrue(failed, verifier.record["checks"])
                self.assertIn(f"{role}.sha256", failed[0]["disagreeing"])

    def test_matching_receipts_pass(self):
        verifier = self._verdicts_on(self._report())
        self.assertEqual([p for p in verifier.problems
                          if "receipt, mode and digest" in p], [])

    # -- non-finite values, before any tolerance -----------------------------

    def test_a_nan_contribution_is_detected(self):
        """`abs(nan - x)` is nan and `nan > worst` is False, so it vanished."""
        report = self._report()
        for spec in ("baseline", "slack_plus"):
            report["results"][spec]["inflation_contributions"] = [
                {"category_id": "CPI_APPAREL", "group_id": "Q1",
                 "contribution": 0.1}]
        expected = json.loads(json.dumps(report["results"]))
        report["results"]["slack_plus"]["inflation_contributions"][0][
            "contribution"] = float("nan")
        verifier = self._verdicts_on(report, expected={
            report["assembly_id"]: expected})
        self.assertTrue(
            [p for p in verifier.problems
             if "matches its expected results" in p], verifier.problems)

    def test_the_largest_difference_rejects_every_non_finite(self):
        verifier = self._verifier()
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                worst, where = verifier._largest({"a": value}, {"a": 1.0})
                self.assertIsNone(worst, where)
                worst, where = verifier._largest({"a": 1.0}, {"a": value})
                self.assertIsNone(worst, where)
        worst, _ = verifier._largest({"a": 1.0}, {"a": 1.0})
        self.assertEqual(worst, 0.0)

    # -- both replay modes, each on its own -----------------------------------

    def test_a_refused_ordinary_replay_is_detected(self):
        verifier = self._verifier()
        manifest = {"assembly_id": "asm-2026-12-test",
                    "members": [{"role": r, "receipt_id": f"rcpt-{r}",
                                 "source_mode": "synthetic_fixture",
                                 "sha256": hashlib.sha256(
                                     r.encode()).hexdigest()}
                                for r in ("u3", "u6", "cpi")]}
        report = self._report()
        verifier._expected_cache = {report["assembly_id"]: report["results"]}

        def answer(python, location, *args):
            if "--cross-interpreter" in args:
                return 0, json.dumps(report), ""
            return 2, "", "controlled refusal"

        with patch.object(verifier, "run", side_effect=answer):
            verifier._replay_verdicts("python", "test", self.root, manifest)
        self.assertTrue(
            [p for p in verifier.problems if "ordinary replay" in p],
            verifier.problems)

    def test_both_replays_succeeding_passes(self):
        verifier = self._verdicts_on(self._report())
        self.assertEqual([p for p in verifier.problems
                          if "ordinary replay" in p], [])

    # -- both manifests, against the bytes -----------------------------------

    def _manifest_files(self):
        packet = self.root / "packet"
        payloads = sorted(
            q for q in packet.rglob("*")
            if q.is_file() and q.name not in ("manifest.json",
                                              "SHA256SUMS.txt"))
        from scripts.verify_capture_packet import sha256_file
        entries = [{"path": q.relative_to(self.root).as_posix(),
                    "bytes": q.stat().st_size,
                    "sha256": sha256_file(q)} for q in payloads]
        (packet / "SHA256SUMS.txt").write_text(
            "".join(f"{e['sha256']}  {e['path']}\n" for e in entries))
        return entries

    def _write_manifest(self, **overrides):
        entries = self._manifest_files()
        document = {"head": "0" * 40, "payload_count": len(entries),
                    "payload_bytes": sum(e["bytes"] for e in entries),
                    "files": entries}
        document.update(overrides)
        (self.root / "packet" / "manifest.json").write_text(
            json.dumps(document))
        return document

    def test_a_consistent_pair_of_manifests_passes(self):
        self._write_manifest()
        verifier = self._verifier()
        verifier.manifest(self.root)
        self.assertEqual(verifier.problems, [])

    def test_a_changed_manifest_digest_is_detected(self):
        document = self._write_manifest()
        document["files"][0]["sha256"] = "0" * 64
        (self.root / "packet" / "manifest.json").write_text(
            json.dumps(document))
        verifier = self._verifier()
        verifier.manifest(self.root)
        self.assertTrue(
            [p for p in verifier.problems if "manifest digest" in p],
            verifier.problems)

    def test_a_changed_manifest_size_is_detected(self):
        document = self._write_manifest()
        document["files"][0]["bytes"] += 1
        (self.root / "packet" / "manifest.json").write_text(
            json.dumps(document))
        verifier = self._verifier()
        verifier.manifest(self.root)
        self.assertTrue(
            [p for p in verifier.problems if "manifest size" in p],
            verifier.problems)

    def test_a_manifest_written_with_the_alias_is_still_reconciled(self):
        """`payloads` is accepted for `files`, and still checked."""
        document = self._write_manifest()
        entries = document.pop("files")
        document["payloads"] = entries
        (self.root / "packet" / "manifest.json").write_text(json.dumps(document))
        verifier = self._verifier()
        verifier.manifest(self.root)
        self.assertEqual(verifier.problems, [])
        document["payloads"][0]["sha256"] = "0" * 64
        (self.root / "packet" / "manifest.json").write_text(json.dumps(document))
        verifier = self._verifier()
        verifier.manifest(self.root)
        self.assertTrue(
            [p for p in verifier.problems if "manifest digest" in p],
            verifier.problems)

    def test_a_manifest_that_lists_nothing_is_detected(self):
        self._write_manifest(files=[])
        verifier = self._verifier()
        verifier.manifest(self.root)
        self.assertTrue(
            [p for p in verifier.problems if "individually" in p],
            verifier.problems)

    # -- protected digests, against the object store --------------------------

    def test_a_fabricated_equal_pair_is_detected(self):
        """Two fabrications agreeing is not evidence that nothing changed."""
        files = self._complete()
        self.assertIn("scripts/compute_dmi.py", files)
        files["scripts/compute_dmi.py"] = {"base_sha256": "0" * 64,
                                           "head_sha256": "0" * 64}
        self._write_protected(files)
        verifier = self._verifier()
        verifier.protected(self.root)
        self.assertTrue(
            [p for p in verifier.problems
             if "matches the git object" in p], verifier.problems)

    def test_truthful_digests_pass(self):
        self._write_protected(self._complete())
        verifier = self._verifier()
        verifier.protected(self.root)
        self.assertEqual(verifier.problems, [])

    def test_a_symlink_is_hashed_as_its_target_text(self):
        from scripts.verify_capture_packet import _git_blob_digests, ROOT
        _, head, truthful = _truthful_inventory()
        link = "web/data"
        if link not in truthful:
            self.skipTest("this checkout tracks no protected symlink")
        self.assertEqual(truthful[link]["head_sha256"],
                         _git_blob_digests(ROOT, head, [link])[link])
        self.assertEqual(
            truthful[link]["head_sha256"],
            hashlib.sha256(b"../data").hexdigest())

    def test_a_derivation_that_cannot_run_is_not_a_pass(self):
        """An empty derivation used to make completeness pass vacuously."""
        self._write_protected(self._complete())
        verifier = self._verifier()
        with patch("scripts.verify_capture_packet._protected_paths",
                   return_value=None):
            verifier.protected(self.root)
        self.assertTrue(
            [p for p in verifier.problems if "derived from git" in p],
            verifier.problems)
