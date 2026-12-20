"""Verify a sealed capture packet, and the archive inside it, independently.

The documented adapter for the third independent review's ``packet_check.py``.

That driver is retained unchanged as historical evidence. It is pinned to one
ZIP digest and to the acceptance case list as it stood at
``6253dbc3d1b7c00a98924af82ec9d6a897c7a2b1``, so re-pinning the matrix
invalidates it by construction: its line

    assert read(m/'acceptance_cases.json')==expected

compares the packet's copy of the case list with the checkout's, and those
differ as soon as a case is added. Its original outcome at that revision is
preserved in the evidence packet: **exit 0 on 3.12.16 and 3.13.18**, with
``synthetic_due = [0, true]`` and ``independently_confirmed = true`` on the
reconciled successor beside ``copied_reference = true``. Those two verdicts
were the finding, not the exit code.

This performs the equivalent assertions against a current packet, and adds
the ones that round asked for:

* the manifest, the payload count and every digest, from a fresh extraction;
* the matrix CSV against the checkout's pinned case list;
* the protected-path digest pairs;
* a restoration of the supplied archive and the **backup** ledger into a
  fresh location, kept separate from the originals;
* a replay of every complete assembly and both specifications, with the
  maximum numeric difference and where it was found;
* the simulation, agreement, independence, confirmation and eligibility
  verdicts asserted **explicitly** -- a successful exit alone proves no
  verdict, which is the whole point of the exercise;
* the tamper controls repeated.

Read-only with respect to the packet. Everything it writes goes to a
temporary directory it owns.
"""
from __future__ import annotations

import argparse
import collections
import csv
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: The interpreter families the repository locks, and therefore the families
#: the matrix's cross-interpreter claim is about. Two version strings are not
#: two interpreters: the fifth review relabelled every 3.13 row "3.12.99".
REQUIRED_FAMILIES = ("3.12", "3.13")

#: The specifications every complete assembly reports.
SPECIFICATIONS = ("baseline", "slack_plus")

#: The prefixes the protected inventory must cover. Kept here so the expected
#: paths are derived from this checkout rather than read back out of the
#: packet -- an inventory cannot be its own evidence of completeness.
PROTECTED_PREFIXES = ("data/", "registry/", "deploy/", "web/", "research/",
                      "requirements", "schemas/", "tests/fixtures/",
                      "dmi_calculator/", "dmi_pipeline/",
                      "scripts/compute_dmi.py", "CITATION.cff")


def _positive(value) -> bool:
    """Whether a case-row column records a nonzero count.

    Columns arrive from CSV as text, so `"0"`, `""` and `None` all mean "none
    of these happened" and anything else means it did.
    """
    if value in (None, "", "0", 0):
        return False
    try:
        return int(str(value).strip()) != 0
    except ValueError:
        return True


def _git(root: Path, *args, text=True):
    """Run git in `root`, returning its output, or None if it could not run."""
    import subprocess
    try:
        done = subprocess.run(["git", "-C", str(root), *args],
                              capture_output=True, text=text, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _protected_paths(root: Path, revision: str = "HEAD"):
    """Every tracked protected path at `revision`, from git.

    Returns None when git could not answer, which is NOT the same as an empty
    tree and must not read as one: a disposable `git archive` checkout has no
    history, the derivation silently returned [], and the completeness check
    below then passed because it had nothing to expect. A check that cannot
    run has not passed.
    """
    listing = _git(root, "ls-tree", "-r", "--name-only", revision)
    if listing is None:
        return None
    return [name for name in listing.split()
            if name.startswith(PROTECTED_PREFIXES)]


def _git_blob_digests(root: Path, revision: str, paths):
    """sha256 of each path's blob at `revision`, from the object store.

    Git's own bytes, so a symlink hashes as its target text rather than as
    whatever the link resolves to in the working tree, and a path absent at
    that revision maps to None. Nothing here reads the working tree, which is
    the point: the inventory's claims are checked against the objects, not
    against the numbers the inventory supplied for itself.
    """
    import subprocess
    names = list(paths)
    if not names:
        return {}
    request = "".join(f"{revision}:{name}\n" for name in names)
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "cat-file", "--batch"],
            input=request.encode(), capture_output=True, timeout=300)
    except (OSError, subprocess.SubprocessError):
        return {name: None for name in names}
    if done.returncode != 0:
        return {name: None for name in names}
    # One header line per request, then that many bytes, then a newline. A
    # path absent at the revision answers "<spec> missing" with no body.
    digests, stream = {}, done.stdout
    position = 0
    for name in names:
        end = stream.find(b"\n", position)
        if end < 0:
            digests[name] = None
            continue
        header = stream[position:end].decode("utf-8", "replace").split()
        position = end + 1
        if len(header) < 3 or not header[-1].isdigit():
            digests[name] = None
            continue
        size = int(header[-1])
        digests[name] = hashlib.sha256(
            stream[position:position + size]).hexdigest()
        position += size + 1
    return digests


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class Verifier:
    def __init__(self, packet: Path, workdir: Path, pythons):
        self.packet_arg = packet
        self.work = workdir
        self.pythons = pythons
        self.problems: list = []
        self.record: dict = {"packet": str(packet.name), "checks": []}
        self._expected_cache = None

    def stage(self, name: str, function, *args):
        """Run one stage, turning a crash into a reported problem.

        A verifier that exits on a traceback tells the reader less than one
        that names the stage that failed: a packet with a corrupted payload
        is exactly the case where later stages will also fall over, and the
        list of what failed is the finding.
        """
        try:
            return function(*args)
        except Exception as exc:  # noqa: BLE001 - the report IS the handling
            self.check(f"{name} completed without raising", False,
                       error=f"{type(exc).__name__}: {exc}")
            return None

    def check(self, name: str, ok: bool, **facts) -> bool:
        self.record["checks"].append(
            {"check": name, "ok": bool(ok), **facts})
        if not ok:
            self.problems.append(name)
        return bool(ok)

    # -- the packet itself ---------------------------------------------

    def extract(self) -> Path:
        """Into a new empty directory, never beside the original."""
        target = self.work / "extracted"
        target.mkdir(parents=True)
        if self.packet_arg.is_dir():
            root = self.packet_arg
            self.check("the packet is a directory, not a sealed ZIP", True,
                       note="digest and byte-count checks are skipped")
            shutil.copytree(root, target / root.name)
            return target / root.name
        with zipfile.ZipFile(self.packet_arg) as archive:
            names = archive.namelist()
            self.check("no duplicate members in the ZIP",
                       len(set(names)) == len(names), members=len(names))
            archive.extractall(target)
        self.check("the ZIP's own digest and size are recorded", True,
                   zip_bytes=self.packet_arg.stat().st_size,
                   zip_sha256=sha256_file(self.packet_arg))
        roots = [p for p in target.iterdir() if p.is_dir()]
        if len(roots) != 1:
            self.check("the ZIP holds exactly one packet directory", False,
                       found=[p.name for p in roots])
            raise SystemExit(self.finish())
        return roots[0]

    def manifest(self, root: Path) -> dict:
        packet = root / "packet"
        listed = [line.split("  ", 1) for line in
                  (packet / "SHA256SUMS.txt").read_text().splitlines() if line]
        present = {p.relative_to(root).as_posix()
                   for p in packet.rglob("*") if p.is_file()}
        excluded = {"packet/SHA256SUMS.txt", "packet/manifest.json"}
        payloads = present - excluded
        self.check("every payload is listed exactly once, and nothing else is",
                   {name for _, name in listed} == payloads
                   and len({name for _, name in listed}) == len(listed),
                   declared=len(listed), present=len(payloads))
        bad = [name for digest, name in listed
               if sha256_file(root / name) != digest]
        self.check("every listed payload hashes to its recorded digest",
                   not bad, mismatched=bad[:5])
        document = json.loads((packet / "manifest.json").read_text())
        self.check("the manifest's payload count agrees with the listing",
                   document.get("payload_count") == len(listed),
                   manifest_says=document.get("payload_count"),
                   listing_says=len(listed))

        # The manifest's own entries, against the bytes and against the
        # checksum list. Only the COUNT was reconciled, so the sixth review
        # zeroed the first payload's sha256 in manifest.json and the stage
        # passed -- two manifests ship precisely so that each can catch the
        # other, and one of them was not being read.
        # The packet format calls this list "files"; "payloads" is accepted
        # as an alias so a manifest written either way is still reconciled
        # rather than skipped for naming the list differently.
        entries = document.get("files")
        if not isinstance(entries, list):
            entries = document.get("payloads")
        self.check("the manifest lists its payloads individually",
                   isinstance(entries, list) and len(entries) == len(listed),
                   entries=len(entries) if isinstance(entries, list) else None)
        if isinstance(entries, list):
            sums = {name: digest for digest, name in listed}
            wrong_digest, wrong_size, unlisted = [], [], []
            for entry in entries:
                name = (entry or {}).get("path")
                if name not in sums:
                    unlisted.append(name)
                    continue
                target = root / name
                if entry.get("sha256") != sha256_file(target):
                    wrong_digest.append(name)
                elif entry.get("sha256") != sums[name]:
                    wrong_digest.append(name)
                if entry.get("bytes") != target.stat().st_size:
                    wrong_size.append(name)
            self.check("every manifest entry names a listed payload",
                       not unlisted, unlisted=unlisted[:5])
            self.check("every manifest digest matches the bytes and the "
                       "checksum list", not wrong_digest,
                       mismatched=wrong_digest[:5])
            self.check("every manifest size matches the bytes",
                       not wrong_size, mismatched=wrong_size[:5])
            self.check("the manifest's byte total matches its entries",
                       document.get("payload_bytes") == sum(
                           (root / e["path"]).stat().st_size for e in entries
                           if (e or {}).get("path") in sums),
                       manifest_says=document.get("payload_bytes"))
        self.record["payloads"] = len(listed)
        self.record["payload_bytes"] = sum(
            (root / name).stat().st_size for _, name in listed)
        self.record["head"] = document.get("head")
        return document

    def matrix(self, root: Path) -> None:
        packet = root / "packet" / "03-test-matrix"
        rows = list(csv.DictReader((packet / "cases.csv").open()))
        self.record["case_rows"] = len(rows)
        expected = json.loads(
            (ROOT / "tests" / "acceptance_cases.json").read_text())
        shipped = json.loads((packet / "acceptance_cases.json").read_text())
        # Unlike the historical driver, a difference here is reported rather
        # than asserted: a packet sealed before a case was added is stale, not
        # wrong, and saying which is more use than an AssertionError.
        self.check("the packet's case list matches this checkout's",
                   shipped == expected,
                   packet_cases=shipped.get("case_count"),
                   checkout_cases=expected.get("case_count"))
        Counter = collections.Counter
        pinned = Counter((row, node) for row, nodes in expected["rows"].items()
                         for node in nodes)
        interpreters = sorted({r["interpreter"] for r in rows})

        # The matrix is a CROSS-interpreter artifact: its whole claim is that
        # the same cases pass on each. Iterating over the interpreters that
        # happen to appear cannot notice one that stopped appearing, and the
        # fourth independent review deleted every 3.13 row and the stage
        # passed. A missing interpreter is the absence of evidence, which is
        # exactly what a verifier exists to report.
        self.check("the matrix covers at least two interpreters",
                   len(interpreters) >= 2, interpreters=interpreters)

        # Two labels are not two interpreters. The fifth independent review
        # relabelled every 3.13 row as "3.12.99" and the count above was
        # satisfied: the matrix then claimed cross-interpreter evidence while
        # reporting one interpreter twice under two version strings. The
        # families are named, because the repository locks exactly two and
        # the claim is about those.
        families = sorted({".".join(v.split(".")[:2]) for v in interpreters})
        self.check("the matrix covers exactly the required interpreter "
                   "families",
                   families == sorted(REQUIRED_FAMILIES),
                   families=families, required=sorted(REQUIRED_FAMILIES),
                   interpreters=interpreters)
        for family in sorted(REQUIRED_FAMILIES):
            same = [v for v in interpreters
                    if ".".join(v.split(".")[:2]) == family]
            self.check(f"exactly one {family} interpreter is reported",
                       len(same) == 1, family=family, reported=same)

        for interpreter in interpreters:
            # Counted, not collected into a set. A set of (row, node) pairs
            # silently absorbs a repeated assignment, and the review added one
            # row twice and the stage passed. Multiplicity is the point: each
            # pinned case is reported once per interpreter, and a case counted
            # twice is a case whose second report nobody looked at.
            mine = Counter((r["row"], r["node_id"]) for r in rows
                           if r["interpreter"] == interpreter
                           and r["pinned"] == "yes")
            duplicated = sorted(k for k, n in mine.items() if n > 1)
            self.check(
                f"every pinned case is reported exactly once for {interpreter}",
                mine == pinned, interpreter=interpreter,
                reported=sum(mine.values()), pinned=sum(pinned.values()),
                distinct_reported=len(mine), distinct_pinned=len(pinned),
                duplicated=duplicated[:5],
                missing=sorted(set(pinned) - set(mine))[:3],
                unexpected=sorted(set(mine) - set(pinned))[:3])

        unpinned = [r for r in rows if r["pinned"] != "yes"]
        self.check("no case row is reported as unpinned",
                   not unpinned,
                   rows=[r["node_id"] for r in unpinned][:5])
        self.check("no case row reports a failure",
                   all(r["actual_outcome"] == "PASSED" for r in rows),
                   failures=[r["node_id"] for r in rows
                             if r["actual_outcome"] != "PASSED"][:5])

        # Each row must agree with itself. The review marked one row PASSED
        # while its own columns recorded exit 1, a traceback and a protected
        # write, and the stage passed: the outcome column was read and the
        # columns that contradict it were not. A row that reports a pass and
        # a failure in the same breath is the clearest kind of bad evidence.
        contradictory = []
        for row in rows:
            if row.get("actual_outcome") != "PASSED":
                continue
            # A traceback, a protected write or an attempted network call is
            # a fault whatever the case expected. An exit code is not: a case
            # whose operation is *meant* to refuse reports 2 and is correct,
            # so the exit is judged against what the row said to expect.
            faults = {field: row.get(field)
                      for field in ("tracebacks", "protected_writes",
                                    "attempted_network_calls")
                      if _positive(row.get(field))}
            wanted = row.get("expected_exit")
            actual = row.get("actual_exit")
            if wanted in (None, ""):
                if _positive(actual):
                    faults["actual_exit"] = actual
            elif str(actual).strip() != str(wanted).strip():
                faults["actual_exit"] = actual
                faults["expected_exit"] = wanted
            if faults:
                contradictory.append({"node_id": row.get("node_id"),
                                      "interpreter": row.get("interpreter"),
                                      **faults})
        self.check("every case row's outcome agrees with its own diagnostics",
                   not contradictory, contradictory=contradictory[:5],
                   contradictory_count=len(contradictory))

    def protected(self, root: Path) -> None:
        path = (root / "packet" / "01-baseline-and-scope"
                / "protected-tree-digests.json")
        document = json.loads(path.read_text())
        files = document["files"]

        # An inventory of nothing is not a clean inventory. The review emptied
        # `files` and every check below passed vacuously, because each one
        # asked whether any entry was bad rather than whether the inventory
        # described the tree. The expected paths are derived here, from this
        # checkout, independently of whatever the packet chose to list.
        head_revision = document.get("head") or "HEAD"
        base_revision = document.get("base")
        derived = _protected_paths(ROOT, head_revision)
        # A derivation that could not run is a problem in its own right. It
        # used to return an empty list, which made the completeness check pass
        # by having nothing to expect -- the quietest possible failure, and
        # one this round reproduced by accident in a `git archive` checkout.
        self.check("the protected paths can be derived from git at "
                   f"{str(head_revision)[:12]}",
                   derived is not None, revision=head_revision)
        expected_paths = sorted(derived or [])
        listed = sorted(files)
        self.check("the protected inventory is not empty",
                   bool(files), listed=len(files))
        self.check("the protected inventory agrees with its own count",
                   document.get("file_count") == len(files),
                   file_count=document.get("file_count"), listed=len(files))
        self.check("the derived protected path list is not empty",
                   bool(expected_paths), derived=len(expected_paths))
        absent = [n for n in expected_paths if n not in files]
        self.check("the protected inventory covers every protected path in "
                   "this checkout",
                   not absent and bool(expected_paths),
                   expected=len(expected_paths),
                   listed=len(listed), absent=absent[:10],
                   absent_count=len(absent))

        # Every digest recomputed from the object store, at both revisions.
        # The checks below read `base_sha256` and `head_sha256` as given, so a
        # pair that agrees with ITSELF satisfied them however the numbers were
        # arrived at: the sixth review set both of calculator's digests to
        # zeros and the stage passed, reporting no change because the two
        # fabrications matched. The inventory is evidence about the tree, so
        # the tree is what it is checked against.
        if expected_paths and base_revision:
            truth_head = _git_blob_digests(ROOT, head_revision, listed)
            truth_base = _git_blob_digests(ROOT, base_revision, listed)
            misreported = sorted(
                f"{name}.{side}"
                for name in listed
                for side, claimed, actual in (
                    ("head_sha256", files[name].get("head_sha256"),
                     truth_head.get(name)),
                    ("base_sha256", files[name].get("base_sha256"),
                     truth_base.get(name)))
                if claimed != actual)
            self.check("every protected digest matches the git object at its "
                       "own revision", not misreported,
                       misreported=misreported[:10],
                       misreported_count=len(misreported),
                       base=str(base_revision)[:12],
                       head=str(head_revision)[:12])
        # Added, removed and changed are three different things, and only the
        # last two are defects. A pull request that adds a schema or a fixture
        # under a protected prefix has not modified protected data, and an
        # equality count over base-vs-head digests cannot tell the cases apart
        # -- an added file simply has no base digest.
        added = [n for n, m in files.items() if m["base_sha256"] is None]
        removed = [n for n, m in files.items() if m["head_sha256"] is None]
        changed = [n for n, m in files.items()
                   if m["base_sha256"] is not None
                   and m["head_sha256"] is not None
                   and m["base_sha256"] != m["head_sha256"]]
        self.check("no protected file was changed in place or removed",
                   not changed and not removed,
                   files=len(files), changed=changed[:5], removed=removed[:5],
                   added=added[:10], added_count=len(added))

        # An addition is not automatically harmless. Round four taught that a
        # new schema or fixture under a protected prefix is not a change to
        # protected data -- and the fourth review then declared a new file
        # under data/outputs/ and the stage passed, because "added" had become
        # a free pass. A new PUBLISHED OUTPUT is exactly the thing the hold
        # exists to prevent, whether it replaces a file or appears beside one.
        permitted_prefixes = ("schemas/", "tests/fixtures/")
        unauthorized = [n for n in added
                        if not n.startswith(permitted_prefixes)]
        self.check("every added protected path is an approved kind",
                   not unauthorized,
                   unauthorized=unauthorized[:10],
                   permitted_prefixes=list(permitted_prefixes),
                   added_count=len(added))

    # -- the archive inside it -----------------------------------------

    def restore(self, root: Path) -> Path:
        """The supplied archive and the BACKUP ledger, in a fresh location.

        Separately from the originals, which are never written to: the point
        of a restoration exercise is that it starts from the bytes in the
        packet and not from the directory they were produced in.
        """
        exercise = root / "packet" / "04-capture-and-recovery" / "exercise"
        if not exercise.is_dir():
            self.check("the packet carries the exercise artifacts", False)
            return None
        self.check("the packet carries the exercise artifacts", True)
        backup = exercise / "backup" / "ledger.jsonl"
        live = exercise / "custody" / "ledger.jsonl"
        self.check("the retained backup ledger matches the working one",
                   backup.is_file() and live.is_file()
                   and sha256_file(backup) == sha256_file(live))
        restored = self.work / "restored"
        shutil.copytree(exercise / "archive", restored / "archive")
        shutil.copyfile(backup, restored / "ledger")
        for item in (restored / "archive").rglob("*"):
            if item.is_file():
                item.chmod(0o600)
        self.check("the restoration is independent of the original directory",
                   restored.resolve() != exercise.resolve()
                   and not any(p.is_symlink()
                               for p in restored.rglob("*")))
        return restored

    def run(self, python: str, restored: Path, *args):
        environment = {k: v for k, v in os.environ.items()
                       if k != "BLS_API_KEY"}
        environment["PYTHONPATH"] = str(ROOT)
        done = subprocess.run(
            [python, "-B", "-m", "dmi_capture",
             "--archive", str(restored / "archive"),
             "--receipt-log", str(restored / "ledger"), *args],
            capture_output=True, text=True, cwd=str(ROOT), env=environment)
        return done.returncode, done.stdout, done.stderr

    def verdicts(self, restored: Path) -> None:
        """Replay every complete assembly, on every interpreter, explicitly."""
        manifests = [json.loads(p.read_bytes()) for p in
                     sorted((restored / "archive" / "assemblies").glob("*.json"))]
        complete = [m for m in manifests if m.get("complete")]
        self.check("the archive holds at least one complete assembly",
                   bool(complete), complete=len(complete),
                   total=len(manifests))

        simulated = all(m.get("simulated") for m in manifests)
        self.check("every assembly in a demonstration archive says so",
                   simulated,
                   labelled=[m["assembly_id"] for m in manifests
                             if m.get("simulated")],
                   unlabelled=[m["assembly_id"] for m in manifests
                               if not m.get("simulated")])

        for python in self.pythons:
            version = subprocess.run(
                [python, "-c", "import sys; print(sys.version.split()[0])"],
                capture_output=True, text=True).stdout.strip()
            code, out, err = self.run(python, restored, "verify")
            self.check(f"verify passes the restored archive on {version}",
                       code == 0, exit_code=code, stderr=err[-400:])
            # A demonstration must never satisfy the operational calendar.
            code, out, err = self.run(python, restored, "due",
                                      "--period", "2026-12",
                                      "--today", "2027-01-20", "--json")
            row = None
            try:
                text = out or err
                row = json.JSONDecoder().raw_decode(
                    text[text.index("{"):])[0]["rows"][0]
            except (ValueError, KeyError, IndexError):
                pass
            self.check(
                f"a demonstration does not satisfy the calendar on {version}",
                code != 0 and row is not None and not row.get("complete"),
                exit_code=code,
                complete=None if row is None else row.get("complete"),
                unusable=None if row is None else row.get("unusable"))

            for manifest in complete:
                self._replay_verdicts(python, version, restored, manifest)

            # Across the pair: a pending assembly must not agree, its
            # reconciled successor must -- and NEITHER may claim
            # independence, confirmation or publication eligibility, because
            # both rest on a simulated archive and a copied reference.
            pending = [m for m in complete
                       if (m.get("reconciliation") or {}).get("compared", 0) == 0]
            reconciled = [m for m in complete
                          if (m.get("reconciliation") or {}).get("compared", 0)]
            self.check(
                f"the archive holds one pending and one reconciled assembly "
                f"on {version}",
                len(pending) == 1 and len(reconciled) == 1,
                pending=[m["assembly_id"] for m in pending],
                reconciled=[m["assembly_id"] for m in reconciled])
            for group, expect in (("pending", False), ("reconciled", True)):
                for manifest in (pending if group == "pending" else reconciled):
                    code, out, _ = self.run(python, restored, "replay",
                                            "--assembly",
                                            manifest["assembly_id"])
                    if code != 0:
                        continue
                    report = json.loads(
                        out[out.index("{"):out.rindex("}") + 1])
                    self.check(
                        f"the {group} assembly reports agreement "
                        f"{str(expect).lower()} on {version}",
                        report.get("agrees_with_reference") is expect,
                        assembly=manifest["assembly_id"],
                        agrees=report.get("agrees_with_reference"))
                    self.check(
                        f"the {group} assembly claims no independence, no "
                        f"confirmation and no eligibility on {version}",
                        report.get("reference_independent") is False
                        and report.get("independently_confirmed") is False
                        and report.get("eligible_for_publication") is False,
                        assembly=manifest["assembly_id"],
                        independent=report.get("reference_independent"),
                        confirmed=report.get("independently_confirmed"),
                        eligible=report.get("eligible_for_publication"))

    def _replay_verdicts(self, python, version, restored, manifest) -> None:
        identifier = manifest["assembly_id"]
        # Both modes, each on its own. Only the cross-interpreter replay used
        # to run, so the sixth review made the ORDINARY replay refuse while
        # the cross-interpreter one succeeded and the stage passed: an
        # assembly that cannot be replayed plainly is not replayable, and
        # cross-interpreter agreement is a further claim on top of that, not
        # a substitute for it.
        plain = self.run(python, restored, "replay", "--assembly", identifier)
        self.check(f"ordinary replay of {identifier} on {version}",
                   plain[0] == 0, exit_code=plain[0], stderr=plain[2][-400:])
        code, out, err = self.run(python, restored, "replay",
                                  "--assembly", identifier,
                                  "--cross-interpreter")
        if code != 0 or plain[0] != 0:
            self.check(f"replay {identifier} on {version}", False,
                       exit_code=code, ordinary_exit=plain[0],
                       stderr=(err or plain[2])[-400:])
            return
        report = json.loads(out[out.index("{"):out.rindex("}") + 1])
        self.check(f"replay {identifier} on {version}", True, exit_code=0)
        # Which assembly the answer is about. Every check below reads this
        # report as evidence for `identifier`, and nothing established that it
        # was: the sixth review relabelled the successor's response with the
        # pending assembly's id and the whole stage passed, comparing one
        # assembly's numbers against the other's expectations.
        self.check(f"the replay of {identifier} answers about it on {version}",
                   report.get("assembly_id") == identifier,
                   requested=identifier, answered=report.get("assembly_id"))
        self.check(f"{identifier} reproduces both specifications on {version}",
                   sorted(report.get("specifications") or [])
                   == ["baseline", "slack_plus"],
                   specifications=report.get("specifications"))
        # Every verdict stated, not inferred from the exit code.
        verdicts = {k: report.get(k) for k in (
            "simulated", "archive_verified", "environment_verified",
            "agrees_with_reference", "reference_independent",
            "independently_confirmed", "eligible_for_publication")}

        # A replay that exits 0 while reporting its own archive unverified is
        # reporting two incompatible things, and the fourth review fed exactly
        # that back through this method and every assertion passed: each
        # verdict was checked on its own and none against another. Integrity
        # first, because a report about an archive that failed verification
        # describes nothing.
        self.check(f"{identifier} verified its archive on {version}",
                   verdicts["archive_verified"] is True, **verdicts)
        self.check(f"{identifier} verified its environment on {version}",
                   verdicts["environment_verified"] is True, **verdicts)
        status = (report.get("reconciliation") or {}).get("status")
        self.check(
            f"{identifier} agrees only when it reconciled, on {version}",
            verdicts["agrees_with_reference"] == (status == "reconciled"),
            reconciliation_status=status, **verdicts)
        self.check(
            f"{identifier} claims independence only from a published "
            f"reference, on {version}",
            verdicts["reference_independent"] == bool(
                (report.get("reconciliation") or {})
                .get("reference_establishes_independence")),
            provenance=(report.get("reconciliation") or {})
            .get("reference_provenance"), **verdicts)
        self.check(
            f"{identifier} confirms only when it both agrees and is "
            f"independent, on {version}",
            verdicts["independently_confirmed"] == (
                verdicts["agrees_with_reference"] is True
                and verdicts["reference_independent"] is True
                and verdicts["simulated"] is not True),
            **verdicts)
        self.check(f"{identifier} is marked simulated on {version}",
                   verdicts["simulated"] is True, **verdicts)
        self.check(f"{identifier} is publication-ineligible on {version}",
                   verdicts["eligible_for_publication"] is False, **verdicts)
        self.check(
            f"{identifier} claims no independent confirmation on {version}",
            verdicts["independently_confirmed"] is False,
            basis=report.get("independence_basis"), **verdicts)
        self.check(f"{identifier} records its selected receipts on {version}",
                   bool(report.get("selected_receipts")),
                   selected=report.get("selected_receipts"))

        # The identities and modes behind the numbers, not merely that some
        # receipt was chosen. A report naming no role, or a role whose mode
        # the manifest does not agree with, describes a different capture.
        selected = report.get("selected_receipts") or {}
        members = {m.get("role"): m for m in manifest.get("members", [])}
        self.check(f"{identifier} names a receipt for every role on {version}",
                   set(selected) == set(members) == {"u3", "u6", "cpi"},
                   report_roles=sorted(selected), manifest_roles=sorted(members))
        # Identity, mode AND digest. The digest was not compared, so the
        # sixth review set the U-6 receipt's sha256 to zeros and the stage
        # passed: the report named the right receipt and vouched for
        # different bytes of it.
        fields = ("receipt_id", "source_mode", "sha256")
        disagreeing = sorted(
            f"{role}.{field}" for role in selected for field in fields
            if selected[role].get(field) != members.get(role, {}).get(field))
        self.check(
            f"{identifier} agrees with its manifest about every receipt, "
            f"mode and digest on {version}", not disagreeing,
            disagreeing=disagreeing, selected=selected)
        self.check(f"{identifier} binds 18 cells on {version}",
                   report.get("cell_count") == 18,
                   cell_count=report.get("cell_count"))

        # The values a reader is actually shown, at published precision.
        # Derived here from the report's own numbers with the same rule the
        # dashboard and the uncertainty report use, because a plain replay
        # reports the full floats and the published figure is two decimals.
        for spec in sorted(report.get("results") or {}):
            groups = (report["results"][spec] or {}).get("dmi_by_group") or []
            rendered = {g.get("group_id"): f"{float(g['dmi']):.2f}"
                        for g in groups if g.get("dmi") is not None}
            self.check(
                f"{identifier} reports five quintiles for {spec} on {version}",
                sorted(rendered) == ["Q1", "Q2", "Q3", "Q4", "Q5"],
                rendered=rendered, specification=spec)
            self.check(
                f"{identifier} displays {spec} to two decimals on {version}",
                all(len(v.split(".")[-1]) == 2 for v in rendered.values()),
                rendered=rendered, specification=spec)

        # Against this assembly's own expected results. EVERY complete
        # assembly, not just the one a shipped report happened to name: the
        # comparison used to run only when a single discovered report matched
        # the identifier, so a wrong Q1 in the successor -- or a successor
        # with no results at all -- was never compared with anything. The
        # fifth independent review substituted a Q1 of 99 into the successor
        # and into a removed-results case and neither was detected.
        expected = self._expected_for(restored, identifier)
        self.check(
            f"the packet carries expected results for {identifier}",
            bool(expected), assembly=identifier,
            sources=sorted(self._expected_sources(restored)))
        if not expected:
            return
        self.check(
            f"the expected results for {identifier} hold both "
            f"specifications",
            set(expected) == set(SPECIFICATIONS),
            specifications=sorted(expected))
        worst, where = self._largest(expected, report.get("results"))
        self.check(
            f"{identifier} matches its expected results on {version}",
            worst is not None and worst <= 1e-12,
            max_difference=worst, located_at=where,
            assembly=identifier)
        # And the structures themselves, so "no results" cannot read as
        # "nothing differs".
        for spec in sorted(SPECIFICATIONS):
            actual_groups = ((report.get("results") or {}).get(spec)
                             or {}).get("dmi_by_group") or []
            wanted_groups = (expected.get(spec) or {}).get("dmi_by_group") or []
            self.check(
                f"{identifier} reports every expected group for {spec} on "
                f"{version}",
                [g.get("group_id") for g in actual_groups]
                == [g.get("group_id") for g in wanted_groups]
                and bool(wanted_groups),
                reported=[g.get("group_id") for g in actual_groups],
                expected=[g.get("group_id") for g in wanted_groups])

    def _expected_sources(self, restored: Path) -> dict:
        """Expected results per assembly, from everything the packet ships.

        Every saved replay report in the packet is an expected-results record
        for the assembly it names, and an explicit `expected-results.json`
        may name more. Collected once, keyed by assembly, so the comparison
        is driven by which assemblies exist rather than by which report was
        found first.
        """
        if self._expected_cache is not None:
            return self._expected_cache
        found = {}
        extracted = restored.parent / "extracted"
        explicit = list(extracted.rglob("expected-results.json"))
        for candidate in explicit:
            try:
                document = json.loads(candidate.read_bytes())
            except (ValueError, OSError):
                continue
            for assembly, results in (document or {}).items():
                if isinstance(results, dict):
                    found.setdefault(assembly, results)
        for candidate in sorted(extracted.rglob("*.json")):
            if "reports" not in candidate.parts:
                continue
            try:
                document = json.loads(candidate.read_bytes())
            except (ValueError, OSError):
                continue
            assembly = (document or {}).get("assembly_id")
            results = (document or {}).get("results")
            if assembly and isinstance(results, dict) and results:
                found.setdefault(assembly, results)
        self._expected_cache = found
        return found

    def _expected_for(self, restored: Path, identifier: str):
        return self._expected_sources(restored).get(identifier)

    def _largest(self, left, right, path="results"):
        """The largest numeric difference and the path it was found at."""
        if isinstance(left, dict) and isinstance(right, dict):
            if set(left) != set(right):
                return None, path
            worst, where = 0.0, path
            for key in sorted(left):
                if str(key).startswith("computed_at"):
                    continue
                value, at = self._largest(left[key], right[key],
                                          f"{path}.{key}")
                if value is None:
                    return None, at
                if value > worst:
                    worst, where = value, at
            return worst, where
        if isinstance(left, list) and isinstance(right, list):
            if len(left) != len(right):
                return None, path
            worst, where = 0.0, path
            for index, (a, b) in enumerate(zip(left, right)):
                value, at = self._largest(a, b, f"{path}[{index}]")
                if value is None:
                    return None, at
                if value > worst:
                    worst, where = value, at
            return worst, where
        if isinstance(left, bool) or isinstance(right, bool):
            return (0.0, path) if left == right else (None, path)
        if isinstance(left, (int, float)) and isinstance(right, (int, float)):
            # Before the subtraction. `abs(nan - x)` is nan, and `nan > worst`
            # is False, so a NaN used to be dropped on the way past and the
            # whole comparison reported no difference at all. The sixth
            # review put NaN into one slack_plus contribution and the stage
            # passed. A value that is not a number cannot be within a
            # tolerance of anything.
            for side, value in (("expected", left), ("reported", right)):
                try:
                    converted = float(value)
                except (OverflowError, ValueError):
                    return None, f"{path} ({side} has no float value)"
                if converted != converted or converted in (
                        float("inf"), float("-inf")):
                    return None, f"{path} ({side} is {converted})"
            return abs(float(left) - float(right)), path
        return (0.0, path) if left == right else (None, path)

    def tamper(self, restored: Path) -> None:
        """The controls repeated: a changed raw object must be refused."""
        python = self.pythons[0]
        target = next((restored / "archive" / "raw").rglob("*.bin"))
        original = target.read_bytes()
        target.chmod(0o600)
        target.write_bytes(original + b" ")
        verify = self.run(python, restored, "verify")[0]
        due = self.run(python, restored, "due", "--period", "2026-12",
                       "--today", "2027-01-20")[0]
        identifier = next(
            json.loads(p.read_bytes())["assembly_id"]
            for p in (restored / "archive" / "assemblies").glob("*.json")
            if json.loads(p.read_bytes()).get("complete"))
        replay = self.run(python, restored, "replay",
                          "--assembly", identifier)[0]
        self.check("a changed raw object is refused by verify, due and replay",
                   verify != 0 and due != 0 and replay != 0,
                   verify=verify, due=due, replay=replay)
        target.chmod(0o600)
        target.write_bytes(original)
        self.check("the control restored the archive it borrowed",
                   sha256_file(target) == hashlib.sha256(original).hexdigest())

    def finish(self) -> int:
        self.record["problems"] = self.problems
        self.record["ok"] = not self.problems
        print(json.dumps(self.record, indent=2, sort_keys=True))
        if self.problems:
            print(f"\n{len(self.problems)} PROBLEM(S):", file=sys.stderr)
            for problem in self.problems:
                print(f"  - {problem}", file=sys.stderr)
            return 1
        total = len(self.record["checks"])
        print(f"\nok  {total} checks passed; every verdict stated above was "
              "asserted, not inferred from an exit code.", file=sys.stderr)
        return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("packet", type=Path,
                        help="the sealed packet ZIP, or an extracted tree")
    parser.add_argument("--python", action="append", default=[],
                        help="an interpreter to replay with; repeatable. "
                             "Defaults to the one running this script.")
    parser.add_argument("--keep", type=Path,
                        help="keep the working directory here instead of "
                             "discarding it")
    args = parser.parse_args(argv)

    pythons = args.python or [sys.executable]
    holder = tempfile.TemporaryDirectory(prefix="dmi-packet-")
    work = Path(args.keep) if args.keep else Path(holder.name)
    work.mkdir(parents=True, exist_ok=True)
    try:
        verifier = Verifier(args.packet.resolve(), work, pythons)
        root = verifier.extract()
        verifier.stage("the manifest check", verifier.manifest, root)
        verifier.stage("the matrix check", verifier.matrix, root)
        verifier.stage("the protected-path check", verifier.protected, root)
        restored = verifier.stage("the restoration", verifier.restore, root)
        if restored is not None:
            verifier.stage("the verdict replays", verifier.verdicts, restored)
            verifier.stage("the tamper controls", verifier.tamper, restored)
        return verifier.finish()
    finally:
        holder.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
