# Test fixtures

## Frozen releases-manifest fixtures

- `releases_v3_0_0_through_2026-09.json`
- `latest_v3_0_0_through_2026-09.json`

These are the repository's genuine published manifests as they stood
immediately before the November 2026 release (PR #43), taken verbatim from
commit `419f0ac` (`data/outputs/releases.json` and `data/outputs/latest.json`).
They declare releases schema **3.0.0** and contain only consecutive
month-over-month entries, ending at 2026-09, plus the first-ever release
(2025-12, `overall_direction: no_prior`).

They are **frozen**. Do not regenerate them from `data/outputs/`, and do not
edit their values or their `schema_version`.

They exist because the published manifests in `data/outputs/` advance with
every monthly release: their schema version, their newest entry and whether
that entry is a consecutive or a nonconsecutive comparison all change over
time. Tests that need a *stable* v3.0.0 document — backward-compatibility
checks, the 3.0.0 to 3.1.0 migration path, and the consecutive-month entry
used to prove that monthly entries reject nonconsecutive-comparison fields —
read these fixtures instead, so that publishing a release cannot silently
turn an assertion into a tautology.

Current published manifests are still checked directly, in
`tests/test_unavailable_periods_gate.py` and `tests/test_schema_validation.py`,
but only for properties that stay true across releases: that they declare a
supported schema version and that they validate.
