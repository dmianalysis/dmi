# Published Time-Series Calendar Gaps

**Status:** Diagnosed. One gap (2026-01) has a proposed remedy awaiting review;
one (2025-10) needs a reviewer decision; one (2026-10) is a reviewed exception
and is correct as it stands.
**Record date:** 2026-12-16
**Scope:** `data/outputs/published/dmi_timeseries.json` only. No published DMI
value, release manifest or calculation is implicated.
**Related:** `registry/unavailable_periods.json`,
`tests/test_dashboard_calendar.py`

---

## 1. Summary

The published quintile time series declares `start_period` 2011-01 and
`end_period` 2026-11 — a span of 191 calendar months — and holds 940
observations across 188 distinct months, 5 per month with no month
over- or under-filled.

Three calendar months in the span carry no observation:

| Month | Release published? | Registry entry? | Classification |
| --- | --- | --- | --- |
| 2025-10 | No | No | Absent, unclassified — needs review (§3) |
| 2026-01 | **Yes** | No | Dataset gap — remedy proposed (§2) |
| 2026-10 | No | **Yes** (`dmianalysis/dmi#40`) | Reviewed exception; correct |

These are three different things and the dashboard now labels them as three
different things. Only 2026-10 is an approved unavailable reference period.

---

## 2. Finding: January 2026 is published but missing from the series

### 2.1 What is true

`data/outputs/dmi_release_2026-01.json` exists, is complete and carries five
quintile observations. `2026-01` is a published entry in
`data/outputs/releases.json` and in the deployed copy. The release note
`data/outputs/releases/2026-01.html` is published. Nothing about the release
itself is missing or in doubt.

What is missing is only the five rows in
`data/outputs/published/dmi_timeseries.json`.

### 2.2 Cause

A seam between a one-off backfill and the start of automation. From the
repository history:

| Commit | Date | Series after | 2026-01 present |
| --- | --- | --- | --- |
| `102361b` | 2026-03-21 | 2011-01 → 2024-11, 835 obs | — (not yet in range) |
| `95adb67` | 2026-03-22 | 2011-01 → **2025-12**, 895 obs | no |
| `786338f` | 2026-03-23 | 2011-01 → 2026-02, 900 obs | **no** |
| `d081541` | 2026-03-28 | 2011-01 → 2026-03, 905 obs | no |

The three earliest releases were published on release branches before the
series was maintained automatically: 2025-12 on 2026-01-16 (`9b3e945`),
2026-01 on 2026-02-15 (`60d6a1c`), 2026-02 on 2026-03-15 (`beeb236`).

On 2026-03-22, commit `95adb67` backfilled the series in bulk, ending at
2025-12. On 2026-03-23, commit `786338f` added automatic updates
(`update_timeseries_json`, called from `scripts/finalize_release.py`) and
brought in 2026-02, the then-current release — a single five-observation
increment.

2026-01 falls in the seam: after the backfill's cut-off of 2025-12, and
before the first month the automation handled. No code path ever passed it
to the updater. `scripts/update_timeseries.py` only processes periods named
on its command line, and `update_timeseries_json` only ever runs for the
period being finalized, so neither would pick up a month already published.
Nothing has excluded 2026-01 since; it was simply never added.

The gap has therefore been present in every published series since
2026-03-23 and has survived nine subsequent releases, because no check
compared the series' calendar against the release manifest. That check now
exists (§5).

### 2.3 Recommended reconciliation

The release file is the authority for the observations, and the existing
updater already extracts exactly the fields the series holds. The remedy is
therefore an append, not a recomputation:

```
python -m scripts.update_timeseries 2026-01
```

Verified in an isolated copy of the tree, not committed:

- 940 → 945 observations; `observations_count` updated accordingly.
- Five observations for 2026-01, one per quintile.
- Every `dmi`, `inflation` and `slack` value exactly equal to
  `data/outputs/dmi_release_2026-01.json`; `weights_vintage` 2023, matching
  that file's `parameters.weights_year`.
- `start_period` and `end_period` unchanged (2011-01, 2026-11).
- Validates against `schemas/dmi_timeseries_schema.json`.
- Remaining gaps: 2025-10 and 2026-10 only.

Nothing is estimated, interpolated or recomputed: the numbers already exist
in a published artifact and are copied verbatim.

**This repair is deliberately not included in the dashboard correction.**
Appending to a published dataset changes a public artifact and belongs in
its own reviewed pull request, with its own provenance note and regression
tests — including a test that the appended values equal the release file and
a standing test that every release id in `releases.json` has observations in
the series. Until that happens the dashboard reports January 2026 as a
dataset gap under review, which is what it is.

---

## 3. Finding: October 2025 is absent and unclassified

No `dmi_release_2025-10.json` has ever existed in the repository, so the
2026-03-22 backfill had nothing to add for that month; the 60 observations
it added cover the 12 months of 2024-12 → 2025-12 excluding 2025-10.

The reviewed entry for 2026-10 states the underlying fact:

> BLS did not publish October 2025 CPI because of the 2025 lapse in federal
> government appropriations.

October 2025 CPI is both October 2025's own inflation input and October
2026's 12-month comparison base, so the same BLS non-publication plausibly
explains both absences. **That inference is not recorded anywhere and is not
asserted by this change.** The dashboard reports 2025-10 as absent and not
yet classified, with no reason attached.

**Recommended:** a reviewer determines whether October 2025 meets the
registry's standard and, if so, adds an entry in its own pull request with
its own reason, sources and approval, exactly as `#40` did for 2026-10. This
change does not add one, does not pre-write one, and treats the registry as
reviewer-owned.

---

## 4. Non-finding: October 2026

Correct as it stands. A reviewed entry exists, the gap is intentional, and
the November 2026 release documents it in its summary. No action.

---

## 5. What now prevents a recurrence

The dashboard correction does not repair any data. What it changes is that a
gap can no longer pass unnoticed or be silently smoothed over:

- The chart axis is a continuous monthly calendar, so a missing month is
  visible as a break rather than being closed up.
- An observation whose neighbouring months are both absent is drawn with a
  point marker. A break on each side leaves no line segment to draw, so
  without one the reading would be invisible — November 2026 is exactly
  that case today. Continuous stretches keep no markers, and no marker ever
  bridges a missing month.
- Every missing month is named in text beneath the chart with its status.
- A month that is absent with no approved reason is reported as exactly
  that, and an approved reason is never applied to a month it was not
  approved for.
- The three-month trend refuses to compute across a gap instead of
  averaging over it.
- The historical comparison cards identify Q1 by `group_id`. The order of
  `dmi_by_group` is not a contract, and a reordered release would otherwise
  have measured another quintile's level against Q1's history without
  changing a number on the page.

### 5.1 What the status of a gap may rest on

A month's status comes from one of two authorities, each with its own
validity:

| Authority | Establishes |
| --- | --- |
| `registry/unavailable_periods.json` | that a month is a reviewed exception |
| `data/outputs/releases.json` | that a release was, or was not, published |

Neither is inferred from the other, and neither is inferred from the
absence itself.

**A month absent from the time series is not thereby a month for which no
release was published.** January 2026 is the standing proof: its release is
published and its observations are not in the series. A release manifest
that is missing, unreachable or malformed is evidence of nothing — it must
never be read as evidence that a release was never published. Where
publication status cannot be established the dashboard says the month is
absent from the series and that its status could not be verified, and
asserts nothing further.

A classification that one readable authority establishes on its own is
preserved when the other fails: a reviewed exception still shows its reason
and sources when the manifest is unreadable, and a published-but-absent
month is still named a dataset gap when the registry is unreadable.

The dashboard applies the full registry contract from
`scripts/unavailable_periods.py` at display time — a valid period, a
substantive reason and detail that do not read as placeholders, an
approving pull request as `owner/repo#N`, at least one titled https source,
exactly the expected fields, and no duplicate month. An entry that the
finalization gate would reject cannot be shown as a reviewed exception, so
a hand-edited or truncated published copy cannot excuse a month on the
strength of two fields. `tests/test_dashboard_calendar.py` asserts the two
implementations agree, so strengthening one without the other fails there.

A standing test that every published release id appears in the time series
belongs with the January repair in §2.3, where its failure would be
actionable.
