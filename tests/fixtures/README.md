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

## Frozen time-series fixture

- `dmi_timeseries_2026_gap.json`

The published quintile observations for June–September and November 2026,
copied verbatim from `data/outputs/published/dmi_timeseries.json`. October
2026 is absent, exactly as it is in the published series.

It is **frozen**, and every value in it is byte-equal to the published
series (`tests/test_dashboard_calendar.py` re-checks the live series against
the same invariants).

It exists so the dashboard's calendar tests have a stable six-month window
spanning a real gap. Asserting "the axis runs 2026-06 to 2026-11 with October
missing" against the live series would break on the next release, which
extends `end_period`; the properties that *are* asserted against the live
series are the ones that stay true as it grows — that every month in the span
gets a slot, that a month with no observation is `null` for every quintile,
and that no published value is altered.

## Frozen pre-repair tree

- `pre_repair_tree/`

The repository's genuine published documents as they stood immediately
before January 2026 was restored to the series, taken verbatim from commit
`7ccdd07`:

```
pre_repair_tree/
  data/outputs/published/dmi_timeseries.json   940 observations, 188 months
  data/outputs/releases.json                   11 releases, 2025-12 … 2026-11
  data/outputs/dmi_release_{id}.json           the 11 baseline artifacts
  registry/unavailable_periods.json
  web/health.json                              observations_count 940
```

January 2026 is published in the manifest and absent from the series: the
defect itself, as it was served.

It is **frozen**. Do not regenerate it from `data/outputs/`, and do not
edit a value in it.

It exists because `tests/test_timeseries_reconciliation.py` has to assert
particular figures — 940 observations, 188 months, January alone missing,
`last_updated` 2026-12-16 — and the published series grows every month.
Asserting them against `data/outputs/` would mean rewriting the record of
the defect after every release, and the figures would stop being the ones
the defect actually had.

`TestThePreRepairTree` reconciles this tree and requires exactly one
discrepancy, naming 2026-01; runs the CLI against it and requires exit
status 1 with nothing written; and replays the repair against an isolated
copy with `scripts.update_timeseries`, asserting the restored counts, the
five values against the frozen January release artifact, idempotence, and
that `latest_period` and `last_updated` do not move. The tree itself is
never written.

What is asserted against the *live* published documents in that module is
only what stays true as they grow: that they reconcile, that every release
the manifest publishes has five observations equal to its baseline
artifact, that the declared and advertised counts agree, that pre-manifest
history is present and unreported, and that every month the registry
covers is absent from the series and unpublished.

## Registry and calendar fixtures, built in the tests

`tests/test_dashboard_calendar.py` builds its registry and gap scenarios
from `VALID_ENTRY` rather than reading
`registry/unavailable_periods.json`, through `registry_fixture()` and
`gap_fixture()`. They use hypothetical months — never a month the
published series is missing — because a test fixture must not read as a
classification of a real gap, and whether October 2025 is ever classified
is a reviewer's decision, not a test's.

That lets the suite cover registries holding zero, one and several valid
entries, and spans holding an approved gap, a published-but-absent month
and an uncovered absence at once, without depending on which months the
published series happens to be missing today. The live registry and the
live series are still checked directly, for the properties that stay true
as reviewers add entries and releases are published.

## Synthetic releases, built in the tests

`tests/test_timeseries_reconciliation.py` grows an isolated copy of a
tree with `publish_another_month()`. The month it publishes comes from
`next_release_id()`, which derives the next *eligible* reference period
from `scripts.unavailable_periods` — the first month after the newest
release that the reviewed registry does not list — rather than taking
the next calendar month. The months stepped over are exactly those a
reviewer has approved as unavailable, which is what makes stepping over
them legitimate; `test_the_derivation_agrees_with_the_gate` holds the
derivation and `gap_problems()` together.

Each synthetic release carries its own comparison reference, generated
by `scripts.compute_dmi.build_release_summary` against the most recent
earlier published release and the tree's own reviewed reasons, so an
entry published across reviewed unavailable months names them in
`unavailable_release_ids` as `schemas/releases.schema.json` requires.

Reviewed entries are added with `add_reviewed_entry()`, modelled on the
registry's own first entry so they are valid by the registry's real
contract. Nothing here writes the repository's registry, and nothing
here classifies a real month: `TestTheNextEligibleReferencePeriod`
builds each scenario from the tree in front of it, and only ever
approves months *after* that tree's latest published release.
