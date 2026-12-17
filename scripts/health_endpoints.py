"""Central source of truth for `web/health.json` endpoints (§8).

The health endpoint is the machine-readable "what does this site serve"
manifest at ``https://dmianalysis.org/health.json``. It is a small,
public contract, and every retired endpoint is a public regression
risk: consumers polling the retired URL will start receiving 404s, or
worse, will see fabricated data if a stale file is still on disk.

Historically the two writers (``scripts/compute_dmi.py::update_health_json``
and ``scripts/backfill_releases.py::update_health_json``) each read the
existing ``web/health.json`` from disk, updated a handful of specific
keys, and wrote the result back. Any key present in the on-disk file
that was NOT explicitly touched by the writer survived the round-trip.
That is exactly how the withdrawn ``latest_core`` endpoint kept
resurfacing after each release: an out-of-date checkout carried it,
the writer never popped it, and the next commit shipped it again.

This module centralises the endpoint contract:

- ``ALLOWED_ENDPOINT_KEYS`` is the frozenset of endpoint keys that are
  legitimately present under ``health["endpoints"]``.
- ``RETIRED_ENDPOINT_KEYS`` is the frozenset of keys that were
  legitimately present in prior versions and MUST NOT return. Kept as
  a named list so tests can assert they never resurface.
- ``sanitize_health_endpoints()`` strips every key that is not in the
  allow-list — retired keys, typos, unknown extensions — from the
  ``endpoints`` block of a health dict. Applied by every writer just
  before persisting.

Any new endpoint MUST be added to ``ALLOWED_ENDPOINT_KEYS`` here
first; retirements should move the key from ``ALLOWED`` to ``RETIRED``.
"""

from __future__ import annotations

import json
from typing import Optional


# Every endpoint key currently blessed for the public health manifest.
# The values themselves are per-release paths, computed by the writers;
# this set only governs which KEYS are legal.
#
# Round-3 §7: `latest_with_ci` has been moved to RETIRED. The v0.1.12
# published contract is Baseline + Slack-Plus only; the confidence-
# interval companion was never advertised in v0.1.12, and the writer
# that conditionally emitted it based on an on-disk file's presence
# was itself the defect (an unreviewed local artifact could flip the
# public endpoint surface).
ALLOWED_ENDPOINT_KEYS: frozenset[str] = frozenset({
    "dashboard",
    "latest",
    "latest_slack_plus",
    "releases",
    "specifications",
})


# Endpoint keys that were shipped by prior versions of the writer and
# have been retired. They must NEVER reappear under `health["endpoints"]`.
# Documented explicitly so regression tests can pin the retirement.
RETIRED_ENDPOINT_KEYS: frozenset[str] = frozenset({
    # Core spec was withdrawn (see docs/repair/CORE_WITHDRAWAL.md); the
    # `latest_core` URL served fabricated data and must never return.
    "latest_core",
    # `latest_u6` was a legacy alias for `latest_slack_plus`. The two-
    # spec (Baseline + Slack-Plus) v0.1.12 contract exposes only the
    # canonical `latest_slack_plus` name; the alias is retired.
    "latest_u6",
    # Historical v0.1.10 health.json advertised a bare timeseries URL
    # under this key; the current contract expects consumers to fetch
    # `/data/outputs/published/dmi_timeseries.json` directly. Removing
    # the alias avoids a two-URL contract for the same file.
    "timeseries",
    "dmi_timeseries",
    # Round-3 §7: retired. v0.1.12 does not advertise a confidence-
    # interval companion; any `dmi_release_YYYY-MM_with_ci.json` under
    # data/outputs/ is a pre-v0.1.12 legacy artifact (see §8 quarantine)
    # and must not be surfaced to consumers.
    "latest_with_ci",
})


def sanitize_health_endpoints(health: dict) -> dict:
    """Strip every endpoint key not in ``ALLOWED_ENDPOINT_KEYS``.

    Mutates and returns ``health`` for convenience. If
    ``health["endpoints"]`` is missing or not a dict, no action is
    taken (the writer will typically initialise it via ``setdefault``
    elsewhere; this function does not invent an empty dict).
    """
    endpoints = health.get("endpoints")
    if not isinstance(endpoints, dict):
        return health

    for key in list(endpoints.keys()):
        if key not in ALLOWED_ENDPOINT_KEYS:
            del endpoints[key]

    return health


# `web/health.json` advertises how many observations the published time
# series holds. The count is derived, never authored: the series is the
# only authority for it.
#
# It was previously recomputed inline inside
# `scripts.compute_dmi.update_health_json`, which is reached only through
# a release. That is the right path for a release and the wrong one for a
# repair: it also rewrites `latest_period`, `last_updated` and
# `build_timestamp`, so using it to correct a count would restate the
# publication date of a release that has not changed.
#
# So the recount lives here, beside the rest of the health contract, and
# both callers use it: the release writer, and any correction that
# changes the series without publishing anything.
TIMESERIES_RELATIVE_PATH = "data/outputs/published/dmi_timeseries.json"


def observation_count(timeseries_path) -> Optional[int]:
    """How many observations the published series holds, or None.

    None means the series is not readable, which is never a count of
    zero: the caller drops the field rather than publishing a number it
    cannot support.
    """
    from pathlib import Path

    path = Path(timeseries_path)
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    observations = doc.get("observations")
    if not isinstance(observations, list):
        return None
    return len(observations)


def sync_observation_count(health: dict, timeseries_path) -> dict:
    """Set ``health['observations_count']`` from the series on disk.

    Mutates and returns ``health``. An unreadable series removes the
    field: a stale count is a false public claim, and an invented one
    is worse. Nothing else in ``health`` is touched — in particular not
    ``latest_period``, ``last_updated`` or ``build_timestamp``, so a
    repair that changes only the series cannot restate when a release
    was published.
    """
    count = observation_count(timeseries_path)
    if count is None:
        health.pop("observations_count", None)
    else:
        health["observations_count"] = count
    return health
