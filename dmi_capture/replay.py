"""Recompute a period from archived bytes alone, with nothing to fall back on.

What a replay has to rule out
-----------------------------
A second run that agrees with the first proves nothing if either run could have
reached past its declared inputs. Three ways that can happen here, all real:

1. **The network.** ``scripts.compute_dmi_release.load_slack_for_spec`` fetches
   U-6 live and caches it when the staged file is absent or lacks the period.
   A replay that called it could silently acquire today's revised U-6 and still
   look like a reproduction of the capture. So the replay never calls it —
   slack is built from the archived observations — and the fetch function is
   replaced with one that raises, so the unreachability is demonstrated rather
   than asserted.

2. **Ordinary staging files.** ``data/staging/cpi_levels_<window>.json`` exists
   for several windows, and a 2026-12 release and a 2027-01 release share
   ``cpi_levels_2026_2027.json``. A replay run in the checkout could read one
   without noticing. So it runs in a fresh temporary directory with no staging
   tree at all.

3. **A credential.** With ``BLS_API_KEY`` in the environment, any accidental
   fetch succeeds. It is removed for the duration.

:func:`sealed_environment` installs all three and is what the test suite
asserts against; it restores everything afterwards, including on failure.

What is compared
----------------
Both specifications, five quintiles each: inflation, slack, every category
contribution, DMI, and the summary set — Median, Stress, Spread, Tilt, the most
and least pressured group, and the full ranking including ties. Comparison is
exact by default. Floating-point contributions differ by one or two units in
the last place across runner CPUs, so a cross-interpreter comparison passes a
stated tolerance; a same-interpreter replay uses 0.0 and is bit-identical.
"""

from __future__ import annotations

import json
import math
import os
import socket
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Optional

from dmi_capture.archive import (Archive, ReceiptLog, canonical_json,
                                 sha256_bytes, sha256_file, utcnow)
from dmi_capture.errors import ReplayError

#: Exact. A replay on one interpreter must reproduce bit-for-bit.
EXACT = 0.0

#: For comparing results computed by different interpreters or on different
#: CPUs, where the final one or two units in the last place of a contribution
#: legitimately differ. Stated here rather than chosen per test.
CROSS_INTERPRETER_TOLERANCE = 1e-12

SPECS = ("baseline", "slack_plus")
SPEC_SLACK = {"baseline": "u3", "slack_plus": "u6"}

#: The income groups every result set reports, in order. The calculator fixes
#: these, and `tests/test_private_capture.py` asserts this tuple against what
#: a real replay actually produces, so a change there cannot leave this stale.
#: Naming them is what lets a comparison notice a MISSING quintile: the sixth
#: review dropped Q5 from the expected document and got a disagreement report
#: rather than a refusal, because a shorter list compared fine against itself.
RESULT_GROUPS = ("Q1", "Q2", "Q3", "Q4", "Q5")


class _DeniedSocket:
    def __init__(self, *args, **kwargs):
        raise ReplayError(
            "the replay attempted a network connection. A replay that can "
            "reach the network can acquire a revised series and still appear "
            "to reproduce the capture, so the attempt is a failure, not a "
            "fallback.",
            "CAPTURE_REPLAY_NETWORK_ATTEMPTED")


def _denied(*args, **kwargs):
    raise ReplayError(
        "the replay attempted a network connection.",
        "CAPTURE_REPLAY_NETWORK_ATTEMPTED")


@contextmanager
def sealed_environment(workdir: Path):
    """Deny the network, remove the API key, and break the U-6 fallback."""
    # load_slack_for_spec imports fetch_slack_data INSIDE the function:
    #     from dmi_pipeline.agents.bls_api_client import fetch_slack_data
    # so replacing an attribute on scripts.compute_dmi_release would change
    # nothing — the name is looked up on the client module at call time. This
    # patches the client module, which is where the import resolves.
    import dmi_pipeline.agents.bls_api_client as client_module

    saved_socket = socket.socket
    saved_create = socket.create_connection
    saved_getaddrinfo = socket.getaddrinfo
    saved_env = {k: os.environ.get(k)
                 for k in ("BLS_API_KEY", "BLS_API_KEY_FILE", "DMI_BLS_API_KEY")}
    saved_fetch = getattr(client_module, "fetch_slack_data", None)
    saved_cwd = os.getcwd()

    socket.socket = _DeniedSocket
    socket.create_connection = _denied
    socket.getaddrinfo = _denied
    for key in saved_env:
        os.environ.pop(key, None)
    if saved_fetch is not None:
        def unreachable(*args, **kwargs):
            raise ReplayError(
                "load_slack_for_spec's live U-6 fetch-and-cache fallback was "
                "reached during a replay. Slack must come from the archived "
                "observations; a live fetch would substitute today's revised "
                "rate for the captured one.",
                "CAPTURE_REPLAY_FALLBACK_REACHED")
        client_module.fetch_slack_data = unreachable
    os.chdir(workdir)
    try:
        yield
    finally:
        os.chdir(saved_cwd)
        socket.socket = saved_socket
        socket.create_connection = saved_create
        socket.getaddrinfo = saved_getaddrinfo
        if saved_fetch is not None:
            client_module.fetch_slack_data = saved_fetch
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def compute(selection: dict, weights_rows: list, *, spec: str) -> dict:
    """Run the repository's own calculation on regenerated inputs."""
    import pandas as pd
    from scripts.compute_dmi import compute_dmi_for_period

    if spec not in SPECS:
        raise ReplayError(f"unknown specification {spec!r}", "CAPTURE_REPLAY_REFUSED")
    measure = SPEC_SLACK[spec]
    cpi_df = pd.DataFrame(selection["cpi_table"])
    weights_df = pd.DataFrame(weights_rows)
    slack_df = pd.DataFrame(selection["slack"][measure])
    return compute_dmi_for_period(
        cpi_df=cpi_df,
        weights_df=weights_df,
        slack_df=slack_df,
        reference_period=selection["reference_period"],
        spec=spec,
    )


def _flatten(results: dict, prefix: tuple = ()) -> dict:
    """Every comparable leaf, keyed by its structural path.

    The path is a **tuple** of steps -- dict keys as strings, list positions
    as integers -- not a rendered string. Rendering first made two different
    locations share one key: a dict key spelled
    ``inflation_contributions[0].contribution`` flattened to exactly the text
    that the real nested leaf flattens to, so one overwrote the other and the
    comparison agreed about a value it had never seen. The fifth independent
    review changed a baseline contribution to 99, put the old value under that
    literal key, and got exit 0 with ``agrees: true``.

    Tuples cannot collide: ``("inflation_contributions", 0, "contribution")``
    and ``("inflation_contributions[0].contribution",)`` are different paths
    whatever they look like printed.
    """
    out = {}
    if isinstance(results, dict):
        for key in sorted(results, key=str):
            out.update(_flatten(results[key], prefix + (str(key),)))
    elif isinstance(results, (list, tuple)):
        for index, item in enumerate(results):
            out.update(_flatten(item, prefix + (index,)))
    else:
        out[prefix] = results
    return out


def render_path(path) -> str:
    """A structural path, written the way a reader expects to see it.

    Display only. Two distinct paths may render alike -- that is the whole
    reason the comparison keys on the tuple -- so a rendered path is never
    used to look anything up.
    """
    if isinstance(path, str):
        return path
    text = ""
    for step in path:
        if isinstance(step, int):
            text += f"[{step}]"
        else:
            text += f".{step}" if text else str(step)
    return text

#: Fields that legitimately differ between two runs of the same inputs and are
#: therefore excluded from the comparison, by exact path suffix. Anything not
#: listed here is compared; a new nondeterministic field fails the replay
#: rather than being skipped.
VOLATILE_SUFFIXES = ("computed_at", "generated_at", "created_at")


#: The precision the DMI is published at, in the dashboard (``toFixed(2)``)
#: and in the calculator's own output (``:.2f``). Two results can agree to
#: within the numeric tolerance and still render differently here, and what
#: renders differently is what a reader sees.
DISPLAY_PRECISION = 2


def rendered(value) -> str:
    """What the published surface would print for this number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    return format(float(value), f".{DISPLAY_PRECISION}f")


def derived_view(spec: dict) -> dict:
    """The claims a reader draws from one specification's results.

    A leaf-by-leaf numeric comparison cannot see these, because every leaf
    can sit inside the tolerance while the conclusions invert. The quintiles
    are stored in fixed order, so comparing ``dmi_by_group[1].group_id``
    always matches: the ORDER the groups take once sorted by their value is
    nowhere in the leaves. Neither is whether two groups render as a tie.

    The third independent review built both cases at the 6.815 boundary. A
    Q2/Q3 reversal and a displayed tie becoming 6.82 against 6.81 both
    passed, on a largest difference of about 4e-13.
    """
    rows = spec.get("dmi_by_group")
    if not isinstance(rows, list):
        return {}
    usable = [r for r in rows
              if isinstance(r, dict) and isinstance(r.get("dmi"), (int, float))
              and not isinstance(r.get("dmi"), bool)]
    if len(usable) != len(rows):
        # Something is not a number; the leaf comparison will say so, and a
        # derived view built from it would be guesswork.
        return {}
    # Most pressured first, the order the dashboard and the commentary use.
    order = [r.get("group_id") for r in
             sorted(usable, key=lambda r: (-float(r["dmi"]), str(r.get("group_id"))))]
    shown = {str(r.get("group_id")): rendered(r["dmi"]) for r in usable}
    # Groups that print the same figure read as a tie, whatever the
    # underlying floats do.
    ties = {}
    for group, text in shown.items():
        ties.setdefault(text, []).append(group)
    tie_groups = sorted(sorted(g) for g in ties.values() if len(g) > 1)
    metrics = spec.get("summary_metrics")
    shown_metrics = {}
    if isinstance(metrics, dict):
        shown_metrics = {k: rendered(v) for k, v in sorted(metrics.items())}
    return {
        "ranking": order,
        "rendered_dmi": dict(sorted(shown.items())),
        "tie_groups": tie_groups,
        "rendered_summary_metrics": shown_metrics,
    }


def compare(left: dict, right: dict, *, tolerance: float = EXACT) -> dict:
    """Compare two result sets leaf by leaf and name every difference.

    Numbers are compared to ``tolerance``; the derived view a reader is shown
    -- ranking, rendered values and tie groups -- is compared exactly, because
    a difference there is a difference in what the series says.
    """
    flat_left = _flatten(left)
    flat_right = _flatten(right)
    ignored = sorted(
        (key for key in set(flat_left) | set(flat_right)
         if key and isinstance(key[-1], str)
         and any(key[-1].startswith(s) for s in VOLATILE_SUFFIXES)),
        key=render_path)
    for key in ignored:
        flat_left.pop(key, None)
        flat_right.pop(key, None)

    differences = []
    for key in sorted(set(flat_left) - set(flat_right), key=render_path):
        differences.append({"path": render_path(key), "left": flat_left[key],
                            "right": None, "kind": "missing_on_right"})
    for key in sorted(set(flat_right) - set(flat_left), key=render_path):
        differences.append({"path": render_path(key), "left": None,
                            "right": flat_right[key], "kind": "missing_on_left"})
    numeric_max = 0.0
    for key in sorted(set(flat_left) & set(flat_right), key=render_path):
        a, b = flat_left[key], flat_right[key]
        if isinstance(a, bool) or isinstance(b, bool):
            if a != b:
                differences.append({"path": render_path(key), "left": a, "right": b,
                                    "kind": "boolean"})
            continue
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            # Independently of whoever supplied these. The caller validates
            # its inputs, and this is the comparator saying it will not
            # arithmetic on a value that has no arithmetic: a NaN is not
            # greater than the tolerance, so `delta > tolerance` was false and
            # the pair was silently recorded as agreeing. One guard in the
            # caller is one guard; the fourth review's NaN reached exit 0 and
            # agrees=true through this line.
            if not (math.isfinite(a) and math.isfinite(b)):
                differences.append({"path": render_path(key), "left": a, "right": b,
                                    "kind": "nonfinite"})
                continue
            delta = abs(float(a) - float(b))
            numeric_max = max(numeric_max, delta)
            if delta > tolerance:
                differences.append({"path": render_path(key), "left": a, "right": b,
                                    "delta": delta, "kind": "numeric"})
            continue
        if a != b:
            differences.append({"path": render_path(key), "left": a, "right": b,
                                "kind": "value"})
    # The derived view, compared exactly and separately from the numbers.
    view_left, view_right = derived_view(left), derived_view(right)
    view_differences = []
    for field in sorted(set(view_left) | set(view_right)):
        a, b = view_left.get(field), view_right.get(field)
        if a != b:
            view_differences.append({"field": field, "left": a, "right": b,
                                     "kind": "derived_view"})
    differences.extend(view_differences)
    return {
        "identical": not differences,
        # Named separately, so a reader can tell "these disagree" from "one
        # of these is not a number". A valid disagreement is a finding; a
        # non-finite operand is a broken input.
        "nonfinite_paths": sorted(d["path"] for d in differences
                                  if d.get("kind") == "nonfinite"),
        "compared_leaves": len(set(flat_left) & set(flat_right)),
        "tolerance": tolerance,
        "max_numeric_difference": numeric_max,
        "ignored_volatile_paths": ignored,
        "differences": differences,
        "derived_view_identical": not view_differences,
        "derived_view_left": view_left,
        "derived_view_right": view_right,
        "display_precision": DISPLAY_PRECISION,
    }


def _check_dependency_lock(recorded: dict, current: dict,
                           root: Optional[Path]) -> dict:
    """Hold the replay to the dependency lock for ITS OWN interpreter.

    A verified archive and a verified execution environment are two different
    claims, and the code was making only the first while reporting nothing
    about the second. ``dependency_lock_sha256`` was sealed into every
    manifest and then left out of the comparison, so the independent review
    replaced the lock with invalid text, and then deleted it, and replay
    exited 0 both times with ``archive_verified: true``.

    The comparison is per interpreter, which is why ``dependency_locks``
    exists: replaying on 3.13 a capture sealed on 3.12 must check the 3.13
    lock against the 3.13 digest the manifest recorded, not against the 3.12
    one. Raises rather than returning for a mismatch or an absence, so no
    numbers are emitted first.
    """
    from dmi_capture.assemble import lock_key, lock_path

    key = lock_key()
    base = Path(root) if root is not None else Path(__file__).resolve().parent.parent
    path = lock_path(base, key)
    observed = current.get("dependency_locks", {}).get(key)
    recorded_locks = recorded.get("dependency_locks") or {}
    expected = recorded_locks.get(key)
    sealed_on = recorded.get("dependency_lock_key")

    if observed is None:
        raise ReplayError(
            f"the dependency lock for this interpreter is absent: "
            f"{path.relative_to(base).as_posix() if path.is_relative_to(base) else path} "
            "does not exist. A replay cannot report what it ran against when "
            "the lock it ran against is missing.",
            "CAPTURE_REPLAY_LOCK_ABSENT",
            detail={"interpreter": key, "expected_sha256": expected})

    if expected is None:
        # An older manifest sealed only the sealing interpreter's digest.
        if sealed_on is None and key == recorded.get("interpreter", {}).get(
                "lock_key", key) and recorded.get("dependency_lock_sha256"):
            expected = recorded["dependency_lock_sha256"]
        elif sealed_on == key:
            expected = recorded.get("dependency_lock_sha256")
        else:
            return {
                "verified": False,
                "interpreter": key,
                "basis": (
                    "this assembly predates per-interpreter lock digests and "
                    f"was sealed on {sealed_on or 'an unrecorded interpreter'}, "
                    f"so the lock for {key} cannot be compared. The archive "
                    "may still verify; the execution environment is "
                    "unverified."),
                "observed_sha256": observed,
                "expected_sha256": None,
            }

    if observed != expected:
        raise ReplayError(
            f"the dependency lock for {key} is not the one this capture was "
            f"sealed against: the archive records {expected}, this checkout "
            f"has {observed}. The numbers a replay produces depend on the "
            "versions it imports, so a changed lock is a changed experiment.",
            "CAPTURE_REPLAY_LOCK_CHANGED",
            detail={"interpreter": key, "expected_sha256": expected,
                    "observed_sha256": observed})

    return {
        "verified": True,
        "interpreter": key,
        "basis": f"the {key} lock matches the digest sealed into the assembly",
        "observed_sha256": observed,
        "expected_sha256": expected,
        "sealed_on": sealed_on,
        "cross_interpreter": bool(sealed_on and sealed_on != key),
    }


def _require_trusted_chain(archive, log, assembly_id: str,
                           manifest: dict) -> None:
    """Demand an exact trusted record for this assembly and everything under it.

    ``verify`` sweeps the whole archive, which is the broad guarantee. This is
    the narrow one, and it is the one that matters at the point of use: the
    object about to feed a calculation, each receipt it names, and each raw
    payload those receipts name, must each appear in the independently held
    log with the digest they actually have.

    An assembly written and then not recorded — the process died between the
    write and the log append — is internally consistent and selectable. Its own
    digest matches its own bytes, its members are all present, and every check
    that reads only the archive passes. Only the independent record knows the
    write was never committed, and until this check existed a replay of such an
    assembly reported ``archive_verified: true``.
    """
    # The same validated index every other decision uses. Keyed by
    # (kind, id), so a record naming a different object cannot stand in for
    # this one, and a log that disagrees with itself is reported whichever
    # contradicting line came first.
    from dmi_capture.select import canonical_identity, ledger_index
    index, contradictions = ledger_index(log, archive)
    if contradictions:
        raise ReplayError(
            "the trusted receipt log contradicts itself, so it cannot "
            "establish which bytes were committed: " + contradictions[0],
            "CAPTURE_REPLAY_TRUSTED_LOG_AMBIGUOUS",
            detail={"contradictions": contradictions,
                    "assembly": assembly_id})

    def require(relative: str, what: str) -> None:
        target = archive.root / Path(*PurePosixPath(relative).parts)
        if not target.exists():
            raise ReplayError(
                f"{what} is missing from the archive ({relative}).",
                "CAPTURE_REPLAY_INPUT_MISSING",
                detail={"relative_path": relative, "assembly": assembly_id})
        actual = sha256_file(target)
        identity = canonical_identity(archive, relative, digest=actual)
        if identity is None:
            raise ReplayError(
                f"{what} is not at an addressable archive path ({relative}).",
                "CAPTURE_REPLAY_INPUT_MISSING",
                detail={"relative_path": relative})
        kind, identifier = identity
        record = index.get(identity)
        if record is None:
            # Was it recorded at all, under some other identity? Saying which
            # is the difference between "never committed" and "the log names a
            # different object", and an operator needs to know which.
            elsewhere = sorted(
                f"{k} {i!r}" for (k, i), e in index.items()
                if e.get("relative_path") == relative)
            raise ReplayError(
                f"{what} is not recorded in the trusted receipt log as {kind} "
                f"{identifier!r}"
                + (f"; the log records {relative} as {elsewhere}, which is a "
                   "record of a different object" if elsewhere else
                   f" ({relative})")
                + ". An object that was written and never committed to the "
                "independent log cannot feed a calculation, however sound it "
                "looks from inside the archive.",
                "CAPTURE_REPLAY_NOT_IN_TRUSTED_LOG",
                detail={"relative_path": relative, "assembly": assembly_id,
                        "expected_kind": kind, "expected_id": identifier,
                        "recorded_as": elsewhere})
        if record.get("relative_path") != relative:
            raise ReplayError(
                f"the trusted log records {kind} {identifier!r} at "
                f"{record.get('relative_path')!r}, not at {relative!r}.",
                "CAPTURE_REPLAY_INPUT_CHANGED",
                detail={"relative_path": relative})
        if actual != record.get("sha256"):
            raise ReplayError(
                f"{what} hashes to {actual}, but the trusted log records "
                f"{record.get('sha256')!r}.",
                "CAPTURE_REPLAY_INPUT_CHANGED",
                detail={"relative_path": relative})

    require(str(archive.assembly_relpath(assembly_id)),
            f"assembly {assembly_id!r}")

    members = manifest.get("members") or []
    if not members:
        raise ReplayError(
            f"assembly {assembly_id!r} names no members",
            "CAPTURE_REPLAY_INPUT_MISSING")
    roles = [m.get("role") for m in members]
    if len(set(roles)) != len(roles):
        raise ReplayError(
            f"assembly {assembly_id!r} names a role more than once: {roles}",
            "CAPTURE_REPLAY_ASSEMBLY_INELIGIBLE")
    for member in members:
        receipt_id = member.get("receipt_id")
        if not receipt_id:
            raise ReplayError(
                f"assembly {assembly_id!r} names a member with no receipt id",
                "CAPTURE_REPLAY_ASSEMBLY_INELIGIBLE")
        require(str(archive.receipt_relpath(receipt_id)),
                f"receipt {receipt_id!r}, named by assembly {assembly_id!r}")
        # The receipt must still say what the assembly says it says.
        receipt = archive.receipt(receipt_id)
        for field in ("raw_relative_path", "sha256", "dataset"):
            if receipt.get(field) != member.get(field):
                raise ReplayError(
                    f"receipt {receipt_id!r} records {field}="
                    f"{receipt.get(field)!r}, but assembly {assembly_id!r} "
                    f"records {member.get(field)!r}.",
                    "CAPTURE_REPLAY_SELECTION_CHANGED",
                    detail={"receipt": receipt_id, "field": field})
        if receipt.get("outcome") != "complete":
            raise ReplayError(
                f"receipt {receipt_id!r} has outcome "
                f"{receipt.get('outcome')!r}, so it is not a usable input.",
                "CAPTURE_REPLAY_ASSEMBLY_INELIGIBLE")
        if receipt.get("reference_period") != manifest.get("reference_period"):
            raise ReplayError(
                f"receipt {receipt_id!r} is for period "
                f"{receipt.get('reference_period')!r}, but assembly "
                f"{assembly_id!r} is for "
                f"{manifest.get('reference_period')!r}.",
                "CAPTURE_REPLAY_SELECTION_CHANGED")
        require(member["raw_relative_path"],
                f"the payload for role {member.get('role')!r}")


def replay(
    *,
    archive: Archive,
    log: ReceiptLog,
    assembly_id: str,
    workdir: Path,
    expected: Optional[dict] = None,
    tolerance: float = EXACT,
    root: Optional[Path] = None,
) -> dict:
    """Regenerate both specifications from the archive, in a sealed workdir.

    ``expected`` is the private calculation to compare against; without it the
    replay still runs and reports its own results, marked uncompared.
    """
    from dmi_capture.archive import verify
    from dmi_capture.assemble import weights_binding
    from dmi_capture.select import select
    from scripts.weights_identity import assert_approved_weights

    workdir = Path(workdir)
    if any(workdir.iterdir()):
        raise ReplayError(
            f"{workdir} is not empty. A replay starts in a fresh directory so "
            "it cannot read a prior output or an ordinary staging file.",
            "CAPTURE_REPLAY_WORKDIR_DIRTY")

    integrity = verify(archive, log)
    if not integrity["ok"]:
        raise ReplayError(
            "the archive does not verify against its trusted receipt log, so "
            "there is no point replaying it: "
            + "; ".join(integrity["problems"][:3]),
            "CAPTURE_REPLAY_ARCHIVE_UNVERIFIED",
            detail={"problems": integrity["problems"]})

    manifest = archive.assembly(assembly_id)
    _require_trusted_chain(archive, log, assembly_id, manifest)
    if not manifest.get("eligible_for_replay"):
        raise ReplayError(
            f"assembly {assembly_id!r} is not eligible for replay "
            f"({manifest.get('incomplete_reason') or 'incomplete'}).",
            "CAPTURE_REPLAY_ASSEMBLY_INELIGIBLE")

    payloads = {}
    for member in manifest["members"]:
        raw = archive.read_raw(member["raw_relative_path"])
        found = sha256_bytes(raw)
        if found != member["sha256"]:
            raise ReplayError(
                f"{member['role']}: the archived payload hashes to {found}, "
                f"but the assembly records {member['sha256']}.",
                "CAPTURE_REPLAY_INPUT_CHANGED")
        payloads[member["role"]] = raw

    missing_roles = sorted({"cpi", "u3", "u6"} - set(payloads))
    if missing_roles:
        raise ReplayError(f"the assembly names no payload for {missing_roles}",
                          "CAPTURE_REPLAY_INPUT_MISSING")

    reference_period = manifest["reference_period"]
    # Regenerated from the raw bytes. Not read from the manifest's own
    # selection block: that would compare the manifest with itself.
    selection = select(
        reference_period=reference_period,
        cpi_payload=payloads["cpi"],
        u3_payload=payloads["u3"],
        u6_payload=payloads["u6"],
    )
    regenerated = sha256_bytes(canonical_json(
        {k: repr(v) for k, v in sorted(selection["values"].items())}))
    recorded = (manifest.get("selection") or {}).get("digest")
    if recorded and regenerated != recorded:
        raise ReplayError(
            f"the selection regenerated from the archived bytes digests to "
            f"{regenerated}, but the assembly records {recorded}. The inputs "
            "are not the ones that were sealed.",
            "CAPTURE_REPLAY_SELECTION_CHANGED")

    reconciliation_status = manifest.get("reconciliation") or {
        "status": "pending_no_reference",
        "note": "this assembly predates reconciliation status being recorded",
    }

    binding = weights_binding(root=root)
    recorded_binding = manifest.get("weights_binding") or {}
    binding_problems = [
        f"{field}: assembly records {recorded_binding.get(field)!r}, this "
        f"checkout has {binding.get(field)!r}"
        for field in ("approval_id", "numeric_digest", "canonical_digest",
                      "calculation_code_sha256", "series_catalog_sha256")
        if recorded_binding.get(field) != binding.get(field)
    ]
    if binding_problems:
        raise ReplayError(
            "the weights or the calculation code are not the ones the capture "
            "was sealed against: " + "; ".join(binding_problems),
            "CAPTURE_REPLAY_BINDING_CHANGED",
            detail={"problems": binding_problems})

    environment = _check_dependency_lock(recorded_binding, binding, root)

    verified = assert_approved_weights(
        2023,
        curated_dir=Path(root or Path(__file__).resolve().parent.parent) / "data/curated",
    )

    results = {}
    with sealed_environment(workdir):
        for spec in SPECS:
            results[spec] = compute(selection, verified["rows"], spec=spec)

    comparisons = {}
    if expected is not None:
        for spec in SPECS:
            if spec not in expected:
                comparisons[spec] = {"identical": False, "differences": [
                    {"path": spec, "kind": "missing_from_expected"}]}
            else:
                comparisons[spec] = compare(expected[spec], results[spec],
                                            tolerance=tolerance)

    member_modes = sorted({m.get("source_mode") for m in manifest.get("members", [])},
                          key=lambda v: (v is None, v))
    source_mode = (member_modes[0] if len(member_modes) == 1
                   else "mixed" if member_modes else "unrecorded")
    report = {
        # Origin, carried through from the manifest. A replay that says only
        # `archive_verified` is answering "are these the bytes that were
        # sealed?" and not "where did they come from?" — and the second
        # question is the one a number has to survive.
        "source_mode": source_mode,
        "member_source_modes": member_modes,
        # Per role, not only as a set. The review asked for the selected
        # receipt id and mode to travel through replay: a set of modes says
        # the assembly was all-live, and names no object to go and look at.
        "selected_receipts": {
            m.get("role"): {"receipt_id": m.get("receipt_id"),
                            "source_mode": m.get("source_mode"),
                            "sha256": m.get("sha256")}
            for m in manifest.get("members", []) if m.get("role")},
        # The archive's own label, carried through from the manifest.
        "simulated": bool(manifest.get("simulated")
                          or any(m.get("simulated")
                                 for m in manifest.get("members", []))),
        "eligible_for_publication": False,
        "eligibility_basis": (
            "the publication hold is in force; no replay output is eligible "
            "for publication while it stands"
            if source_mode == "live_api" else
            f"source_mode is {source_mode!r}: "
            + ("a mixture of origins is not a capture of anything"
               if source_mode == "mixed" else
               "a demonstration is not evidence about a published figure")),
        "environment_verified": environment["verified"],
        "environment": environment,
        "schema_version": "dmi.replay_report/1",
        "replayed_at_utc": utcnow(),
        "assembly_id": assembly_id,
        "reference_period": reference_period,
        "base_period": selection["base_period"],
        "workdir": str(workdir),
        "archive_root": str(archive.root),
        "receipt_log": str(log.path),
        "archive_verified": integrity["ok"],
        "archive_checked": integrity["checked"],
        "inputs": {role: {"sha256": sha256_bytes(raw), "byte_count": len(raw)}
                   for role, raw in sorted(payloads.items())},
        "selection_digest": regenerated,
        "selection_digest_matches_assembly": bool(recorded) and regenerated == recorded,
        "cell_count": selection["cell_count"],
        # Reproducible is not the same as confirmed. A replay that agrees to
        # the last bit still says nothing about whether the captured numbers
        # match what BLS published, and this is where that distinction is
        # visible to whoever reads the report.
        "reconciliation": reconciliation_status,
        # Agreement, independence and confirmation, kept apart. The third
        # independent review supplied the exercise's own selection back as
        # the reference: every cell agreed and this field read true, on a
        # comparison of the capture against itself. Exact agreement is what a
        # true match looks like and what a copy looks like alike, so the
        # reference has to say where its figures came from.
        "agrees_with_reference": bool(
            reconciliation_status.get("status") == "reconciled"),
        "reference_independent": bool(
            reconciliation_status.get("reference_establishes_independence")),
        "independence_basis": reconciliation_status.get("independence_basis"),
        "independently_confirmed": bool(
            reconciliation_status.get("status") == "reconciled"
            and reconciliation_status.get("reference_establishes_independence")
            and not any(m.get("simulated")
                        for m in manifest.get("members", []))),
        "weights_binding": binding,
        "network": "denied",
        "api_key": "removed from the environment for the duration",
        "u6_live_fallback": "replaced with a function that raises",
        "staging_tree": "absent; the workdir was created empty",
        "specifications": sorted(SPECS),
        "results": {spec: results[spec] for spec in SPECS},
        "comparisons": comparisons or None,
        "compared": bool(comparisons),
        "agrees": (all(c["identical"] for c in comparisons.values())
                   if comparisons else None),
        "tolerance": tolerance,
    }
    return report
