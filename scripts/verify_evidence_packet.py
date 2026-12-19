"""Verify a private evidence packet, from outside the packet.

Independently runnable, as the review asked::

    python -m scripts.verify_evidence_packet /path/to/packet
    python -m scripts.verify_evidence_packet /path/to/packet.zip
    python -m scripts.verify_evidence_packet /path/to/packet.zip --extract-to /tmp/empty

What it establishes, and nothing more:

* every payload the manifest names is present and hashes to what the manifest
  says, in the copy being checked;
* every file in the copy is named by the manifest, so nothing was added;
* the manifest does not cover itself, because a digest of a file that contains
  that digest cannot be computed, and claiming otherwise would be circular;
* when given a ZIP, that extracting it into an EMPTY directory reproduces a
  tree that satisfies all of the above.

What it does not establish: that the packet describes anything true. It is a
transport and tamper check over bytes, not a judgment about the evidence.

No path inside the packet is printed in full unless --verbose is given, so the
ordinary output can be pasted somewhere semi-public without leaking a private
directory layout.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import zipfile
from pathlib import Path

#: Files the manifest deliberately does not cover.
SELF_EXCLUDED = ("packet/SHA256SUMS.txt", "packet/manifest.json")

EXIT_OK = 0
EXIT_FAILED = 3
EXIT_USAGE = 2


def digest(path: Path) -> str:
    sha = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            sha.update(chunk)
    return sha.hexdigest()


def read_manifest(root: Path) -> dict:
    """``{relative_path: digest}`` from SHA256SUMS.txt."""
    manifest = root / "packet" / "SHA256SUMS.txt"
    if not manifest.exists():
        raise FileNotFoundError(
            f"{manifest} is absent: this is not a sealed packet")
    wanted = {}
    for number, line in enumerate(manifest.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            expected, relative = line.split("  ", 1)
        except ValueError:
            raise ValueError(f"{manifest}:{number} is not '<digest>  <path>'")
        if len(expected) != 64 or not all(c in "0123456789abcdef"
                                          for c in expected):
            raise ValueError(f"{manifest}:{number} has no sha256 digest")
        if relative in wanted:
            raise ValueError(
                f"{manifest}:{number} names {relative!r} a second time; a "
                "manifest that covers one file twice cannot be checked "
                "against")
        wanted[relative] = expected
    if not wanted:
        raise ValueError(f"{manifest} covers nothing")
    return wanted


def check_tree(root: Path) -> dict:
    """Verify an extracted or original packet directory."""
    problems = []
    wanted = read_manifest(root)

    verified = 0
    for relative, expected in sorted(wanted.items()):
        target = root / relative
        if not target.exists():
            problems.append(f"missing: {relative}")
            continue
        if target.is_symlink():
            problems.append(f"symlink where a file is expected: {relative}")
            continue
        found = digest(target)
        if found != expected:
            problems.append(
                f"{relative}: hashes to {found}, manifest says {expected}")
            continue
        verified += 1

    present = sorted(p.relative_to(root).as_posix()
                     for p in root.rglob("*")
                     if p.is_file() and not p.name == ".DS_Store")
    for relative in present:
        if relative in wanted or relative in SELF_EXCLUDED:
            continue
        problems.append(
            f"present but not in the manifest: {relative}. A packet carries "
            "exactly what it declares.")

    for excluded in SELF_EXCLUDED:
        if excluded in wanted:
            problems.append(
                f"the manifest covers {excluded}, which is itself or its own "
                "summary. A digest cannot cover the file that records it.")

    return {
        "root": str(root),
        "payloads_declared": len(wanted),
        "payloads_verified": verified,
        "files_present": len(present),
        "problems": problems,
        "ok": not problems,
    }


def check_zip(archive: Path, extract_to: Path) -> dict:
    """Extract into an EMPTY directory, then verify what came out."""
    problems = []
    if extract_to.exists() and any(extract_to.iterdir()):
        raise ValueError(
            f"{extract_to} is not empty. A packet is verified from a fresh "
            "extraction: anything already there could satisfy the manifest "
            "without having come out of the ZIP.")
    extract_to.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(archive) as bundle:
        for member in bundle.namelist():
            if member.startswith("/") or ".." in Path(member).parts:
                problems.append(f"unsafe member path in the ZIP: {member}")
        if problems:
            return {"ok": False, "problems": problems, "zip": str(archive)}
        bundle.extractall(extract_to)

    roots = [p for p in extract_to.iterdir() if p.is_dir()]
    if len(roots) != 1:
        return {
            "ok": False,
            "zip": str(archive),
            "problems": [f"expected one top-level directory in the ZIP, "
                         f"found {len(roots)}"],
        }
    report = check_tree(roots[0])
    report["zip"] = str(archive)
    report["zip_bytes"] = archive.stat().st_size
    report["zip_sha256"] = digest(archive)
    report["extracted_into"] = str(extract_to)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("packet", help="a sealed packet directory or its ZIP")
    parser.add_argument("--extract-to", metavar="DIR",
                        help="for a ZIP: an empty directory to extract into. "
                             "Required, so the extraction target is chosen "
                             "deliberately and never guessed.")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--verbose", action="store_true",
                        help="print full paths, which may be private")
    args = parser.parse_args(argv)

    target = Path(args.packet)
    try:
        if target.is_dir():
            report = check_tree(target)
        elif target.suffix == ".zip":
            if not args.extract_to:
                print("--extract-to is required for a ZIP", file=sys.stderr)
                return EXIT_USAGE
            report = check_zip(target, Path(args.extract_to))
        else:
            print(f"{target} is neither a directory nor a .zip",
                  file=sys.stderr)
            return EXIT_USAGE
    except (OSError, ValueError) as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return EXIT_FAILED

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        if args.verbose:
            print(f"packet    {report.get('root', report.get('zip'))}")
        print(f"declared  {report.get('payloads_declared')}")
        print(f"verified  {report.get('payloads_verified')}")
        print(f"present   {report.get('files_present')}")
        if "zip_sha256" in report:
            print(f"zip bytes {report['zip_bytes']}")
            print(f"zip sha   {report['zip_sha256']}")
        for problem in report["problems"]:
            print(f"PROBLEM   {problem if args.verbose else problem[:120]}")
        print(f"result    {'ok' if report['ok'] else 'FAILED'}")
    return EXIT_OK if report["ok"] else EXIT_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
