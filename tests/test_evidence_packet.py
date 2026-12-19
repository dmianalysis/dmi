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

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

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
