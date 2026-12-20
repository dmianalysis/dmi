"""Drive the whole private-capture sequence and keep every artifact.

The second independent review found that the evidence packet's capture
record held a README and two text logs: no raw responses, no sealed
receipts or assemblies, no separately retained ledger, no selection or
reconciliation tables, no replay output and no runnable driver. Logs of a
run are not the run. This script *is* the driver, it is in the repository
rather than in the packet, and what it writes is what the packet carries,
so the exercise can be repeated from the extraction.

Synthetic fixtures only. Nothing here contacts BLS, GitHub or a host.

    python -m scripts.capture_exercise --into <empty dir>

Exit 0 if every stage behaved as expected, 1 otherwise. The checks are
stated inline so a reader can see what "as expected" means.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures" / "capture" / "synthetic"


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Exercise:
    def __init__(self, into: Path):
        self.into = into
        self.archive = into / "archive"
        self.ledger = into / "custody" / "ledger.jsonl"
        self.reports = into / "reports"
        self.fixtures = into / "fixtures"
        self.steps = []
        shutil.copytree(FIXTURES, self.fixtures)
        self.reports.mkdir(parents=True, exist_ok=True)

    def run(self, label, *args, live=False, create=False, expect=0):
        from dmi_capture import cli

        # --simulated on every invocation. The label lives in the archive
        # marker and in each receipt, so it survives the archive being copied
        # into a fresh directory, which is exactly what the third independent
        # review did before `due` credited the operational calendar from it.
        opts = ["--archive", str(self.archive), "--receipt-log",
                str(self.ledger), "--simulated"]
        if create:
            opts += ["--create-archive"]
        if not live:
            opts += ["--fixture-dir", str(self.fixtures)]
        out, err = io.StringIO(), io.StringIO()
        ctx = patch.object(cli, "urllib_transport",
                           return_value=cli._fixture_transport(self.fixtures))
        with ctx, patch.dict(os.environ,
                             {"BLS_API_KEY": "TEST_ONLY_NOT_A_REAL_KEY_123"},
                             clear=False):
            with redirect_stdout(out), redirect_stderr(err):
                try:
                    code = cli.main(opts + list(args))
                except SystemExit as exc:          # argparse
                    code = int(exc.code or 0)
        text = out.getvalue() + err.getvalue()
        self.steps.append({
            "step": label,
            "command": "python -m dmi_capture " + " ".join(
                a.replace(str(self.into), "<EXERCISE>") for a in opts + list(args)),
            "expected_exit": expect,
            "actual_exit": code,
            "as_expected": code == expect,
            "output": text.replace(str(self.into), "<EXERCISE>"),
        })
        return code, text

    def sequence(self):
        self.run("01 absent destination refused", "due", expect=2)
        self.run("02 explicit initialisation", "due", create=True)
        self.run("03 labor on its own release day", "capture-labor",
                 "--period", "2026-12", "--source-release-date", "2027-01-08",
                 live=True)
        self.run("04 partial assembly recorded", "assemble", "--period", "2026-12")
        self.run("05 prices five days later", "capture-prices",
                 "--period", "2026-12", "--source-release-date", "2027-01-13",
                 live=True)
        code, text = self.run("06 complete assembly with reconciliation",
                              "assemble", "--period", "2026-12",
                              "--reconciliation", str(self.reports / "reconciliation.json"))
        self.assembly = self._newest_complete()
        self.run("07 report destination is create-only", "assemble",
                 "--period", "2026-12", "--reconciliation",
                 str(self.reports / "reconciliation.json"), expect=2)
        self.run("08 verify", "verify")
        self.run("09 verify --check-workbook", "verify", "--check-workbook",
                 expect=3)
        self.run("10 replay", "replay", "--assembly", self.assembly,
                 "--output", str(self.reports / "replay.json"))
        # A simulated archive must NOT satisfy the operational calendar, and
        # this is the step that shows it. The exercise drives the live code
        # path with the transport replaced, so every receipt records
        # live_api; the archive's own simulation label is what keeps the
        # checklist honest about it.
        self.run("11 due refuses to credit a simulated archive", "due",
                 "--period", "2026-12", "--today", "2027-01-20", expect=2)
        self._later_reference()
        self._negative_controls()

    def _newest_complete(self):
        best = None
        for path in sorted((self.archive / "assemblies").glob("*.json")):
            doc = json.loads(path.read_bytes())
            if doc.get("complete"):
                best = doc["assembly_id"]
        return best

    def _later_reference(self):
        manifest = json.loads(
            (self.archive / "assemblies" / f"{self.assembly}.json").read_bytes())
        reference = self.into / "reference-2026-12.json"
        reference.write_text(json.dumps({
            "source": "Synthetic offline fixture (NOT a published release)",
            "source_url_or_citation": "tests/fixtures/capture/synthetic",
            "release_date": "2027-01-13",
            "vintage": "synthetic",
            "retrieved_at_utc": "2027-01-13T15:00:00Z",
            # These figures are this capture's own selection, copied. That is
            # a fair test of the comparison and no basis at all for claiming
            # independent corroboration, so the document says so and the
            # replay reports agreement without confirmation. The third review
            # found this reading independently_confirmed=true.
            "provenance": "derived_from_capture",
            "values": manifest["selection"]["values"],
        }, indent=2) + "\n")
        self.before = (self.archive / "assemblies" / f"{self.assembly}.json").read_bytes()
        self.run("12 corroboration supplied later", "assemble",
                 "--period", "2026-12", "--reference", str(reference),
                 "--supersedes", self.assembly,
                 "--reconciliation", str(self.reports / "reconciliation-later.json"))
        after = (self.archive / "assemblies" / f"{self.assembly}.json").read_bytes()
        self.steps.append({
            "step": "13 the predecessor is byte-identical",
            "command": "(comparison, not a command)",
            "expected_exit": 0, "actual_exit": 0,
            "as_expected": after == self.before,
            "output": ("the superseded assembly is unchanged"
                       if after == self.before else "THE PREDECESSOR CHANGED"),
        })

    def _negative_controls(self):
        """Each removes exactly one thing and records what the tools then say."""
        held = self.into / "held-aside"
        held.mkdir(exist_ok=True)

        self.ledger.rename(held / "ledger.jsonl")
        self.run("N1 verify with the ledger gone", "verify", expect=3)
        self.run("N2 due with the ledger gone", "due", "--period", "2026-12",
                 "--today", "2027-01-20", expect=2)
        (held / "ledger.jsonl").rename(self.ledger)

        payload = next((self.archive / "raw").rglob("*.bin"))
        payload.rename(held / payload.name)
        self.run("N3 verify with a raw payload gone", "verify", expect=3)
        self.run("N4 due with a raw payload gone", "due", "--period", "2026-12",
                 "--today", "2027-01-20", expect=2)
        (held / payload.name).rename(payload)

        # Names an assembly that is neither in this archive nor for this
        # period. UNKNOWN fires first, which is the right order: there is
        # nothing to compare periods against until the object is found. The
        # wrong-period case is covered separately in the suite, against a
        # predecessor that does exist.
        self.run("N5 supersedes naming no assembly in this archive", "assemble",
                 "--period", "2026-12",
                 "--supersedes", "asm-2025-04-0000000000000000", expect=2)
        self.run("N6 reference that does not exist", "assemble",
                 "--period", "2026-12",
                 "--reference", str(self.into / "absent.json"), expect=2)
        self._ledger_destination_controls()
        self._custody_and_restoration()

    def _ledger_destination_controls(self):
        """The ledger is refused where any other private output would be."""
        from dmi_capture import cli

        for label, parts in (("N7 ledger under 'public'", ("public", "ledger")),
                             ("N8 ledger under 'www'", ("www", "ledger")),
                             ("N9 ledger inside the archive",
                              ("archive", "ledger"))):
            target = self.into.joinpath(*parts)
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                try:
                    code = cli.main([
                        "--archive", str(self.archive),
                        "--receipt-log", str(target), "--create-archive",
                        "--fixture-dir", str(self.fixtures),
                        "capture-labor", "--period", "2026-12"])
                except SystemExit as exc:
                    code = int(exc.code or 0)
            text = (out.getvalue() + err.getvalue()).replace(str(self.into),
                                                             "<EXERCISE>")
            self.steps.append({
                "step": label,
                "command": ("python -m dmi_capture --receipt-log "
                            + "<EXERCISE>/" + "/".join(parts)
                            + " capture-labor --period 2026-12"),
                "expected_exit": 2, "actual_exit": code,
                "as_expected": code in (2, 3) and not target.exists(),
                "output": text,
                "side_effect": ("none: the destination was not created"
                                if not target.exists()
                                else "THE LEDGER WAS CREATED"),
            })

    def _custody_and_restoration(self):
        """What a retention backend would have to do, simulated and labelled.

        This is a SIMULATION. It shows the shape of the controls an
        owner-controlled backend must enforce, using filesystem permissions
        on a disposable directory. Permissions are not retention: the owner
        can always put them back, and this script does exactly that two steps
        later. Nothing here is evidence that production storage enforces
        anything, and `verify` goes on reporting both custody and retention
        as unverified for that reason.
        """
        custody = self.ledger.parent
        backup = self.into / "backup" / "ledger.jsonl"
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.ledger, backup)
        before = digest(self.ledger)

        self.steps.append({
            "step": "S1 backup taken before the custody simulation",
            "command": "(copy, not a command)",
            "expected_exit": 0, "actual_exit": 0,
            "as_expected": digest(backup) == before,
            "output": f"ledger sha256 {before}",
            "side_effect": "a copy exists under backup/",
        })

        custody.chmod(0o500)                       # no write for the owner
        replaced = deleted = None
        try:
            self.ledger.with_name("intruder.jsonl").write_text("x\n")
            replaced = "ALLOWED"
        except OSError as exc:
            replaced = f"refused ({type(exc).__name__})"
        try:
            os.unlink(self.ledger)
            deleted = "ALLOWED"
        except OSError as exc:
            deleted = f"refused ({type(exc).__name__})"
        custody.chmod(0o700)

        self.steps.append({
            "step": "S2 SIMULATED writer replacement and deletion denial",
            "command": "(permission change on a disposable directory)",
            "expected_exit": 0, "actual_exit": 0,
            "as_expected": replaced.startswith("refused")
                           and deleted.startswith("refused"),
            "output": (f"replacement: {replaced}; deletion: {deleted}. "
                       "SIMULATION ONLY: these are filesystem permissions on "
                       "a disposable directory, and the next step puts them "
                       "back. Permissions are not retention and this is not "
                       "evidence about production storage."),
            "side_effect": "the permission bits were restored",
        })

        restored = digest(self.ledger) == before
        self.steps.append({
            "step": "S3 the ledger survived and still verifies",
            "command": "(digest comparison)",
            "expected_exit": 0, "actual_exit": 0,
            "as_expected": restored,
            "output": f"ledger sha256 unchanged: {restored}",
        })

        os.unlink(self.ledger)
        self.run("S4 verify with the ledger destroyed", "verify", expect=3)
        shutil.copy2(backup, self.ledger)
        self.run("S5 verify after restoring from the backup", "verify")
        self.steps.append({
            "step": "S6 restoration returned the exact bytes",
            "command": "(digest comparison)",
            "expected_exit": 0, "actual_exit": 0,
            "as_expected": digest(self.ledger) == before,
            "output": f"restored sha256 matches the pre-exercise digest: "
                      f"{digest(self.ledger) == before}",
        })

    def manifest(self):
        files = []
        for path in sorted(self.into.rglob("*")):
            if path.is_file():
                files.append({
                    "path": path.relative_to(self.into).as_posix(),
                    "sha256": digest(path),
                    "bytes": path.stat().st_size,
                })
        return files


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--into", required=True,
                        help="an empty directory to build the exercise in")
    args = parser.parse_args(argv)

    into = Path(args.into).expanduser().absolute()
    into.mkdir(parents=True, exist_ok=True)
    if any(into.iterdir()):
        print(f"{into} is not empty; give a fresh directory", file=sys.stderr)
        return 2

    sys.path.insert(0, str(ROOT))
    exercise = Exercise(into)
    exercise.sequence()

    unexpected = [s for s in exercise.steps if not s["as_expected"]]
    record = {
        "exercise": "private capture, synthetic fixtures only",
        "steps": exercise.steps,
        "unexpected": [s["step"] for s in unexpected],
        "artifacts": exercise.manifest(),
    }
    (into / "exercise.json").write_text(json.dumps(record, indent=2) + "\n")
    for step in exercise.steps:
        flag = "ok  " if step["as_expected"] else "FAIL"
        print(f"{flag} {step['step']}  (exit {step['actual_exit']}, "
              f"expected {step['expected_exit']})")
    print(f"\n{len(exercise.steps)} steps, {len(unexpected)} unexpected")
    print(f"{len(record['artifacts'])} artifacts kept under {into}")
    return 0 if not unexpected else 1


if __name__ == "__main__":
    raise SystemExit(main())
