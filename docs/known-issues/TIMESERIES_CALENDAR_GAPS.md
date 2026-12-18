# Published Time-Series Calendar Gaps

**Status:** 2026-01 **repaired** on 2026-12-17 (§2.4), with a standing
reconciliation control to prevent recurrence (§6); 2025-10 is a reviewed
exception under `dmianalysis/dmi#49`, effective on merge (§3); 2026-10 is
a reviewed exception under `dmianalysis/dmi#40` (§4).
**Record date:** 2026-12-16
**Repair date:** 2026-12-17
**2025-10 effective date:** on merge of `dmianalysis/dmi#49`
**Scope:** `data/outputs/published/dmi_timeseries.json` only. No published DMI
value, release manifest or calculation is implicated.
**Related:** `registry/unavailable_periods.json`,
`scripts/reconcile_timeseries.py`,
`tests/test_timeseries_reconciliation.py`,
`tests/test_dashboard_calendar.py`

---

## 1. Summary

The published quintile time series declares `start_period` 2011-01 and
`end_period` 2026-11 — a span of 191 calendar months. It held 940
observations across 188 distinct months; it now holds **945 across 189**,
5 per month with no month over- or under-filled.

Three calendar months in the span carried no observation. One was a defect
and has been repaired; two are not defects:

| Month | Release published? | Registry entry? | Classification |
| --- | --- | --- | --- |
| 2025-10 | No | **Yes** (`dmianalysis/dmi#49`, on merge) | Reviewed exception: required inputs were never published (§3) |
| 2026-01 | **Yes** | No | Dataset gap — **repaired 2026-12-17** (§2.4) |
| 2026-10 | No | **Yes** (`dmianalysis/dmi#40`) | Reviewed exception; correct |

Two calendar months remain absent, both correctly. Each is an approved
unavailable reference period with its own reason, sources and approving
pull request, and neither borrows the other's. Listing a month publishes
nothing: the series carries no observation for either.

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
exists (§6).

### 2.3 The remedy, as proposed

Recorded as it stood before the repair; §2.4 is what was done.

The release file is the authority for the observations, and the existing
updater already extracts exactly the fields the series holds. The remedy is
therefore an append, not a recomputation:

```
python -m scripts.update_timeseries 2026-01
```

Verified at the time in an isolated copy of the tree, not committed:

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

**This repair was deliberately not included in the dashboard correction.**
Appending to a published dataset changes a public artifact and belonged in
its own reviewed pull request, with its own provenance note and regression
tests. That is §2.4.

### 2.4 The repair, as performed

Performed 2026-12-17 on branch `fix/restore-2026-01-and-reconcile`.

**Provenance.** The sole economic source is
`data/outputs/dmi_release_2026-01.json`, published **2026-02-15** and
unchanged by this repair. (2026-01-16 is the December 2025 release's
publication date; §2.2 has the sequence.) Nothing was recalculated, retrieved, estimated or
substituted: `scripts/update_timeseries.py` copies `dmi`, `inflation` and
`slack` out of the release's `dmi_by_group` rows and takes the weights
vintage from its `parameters.weights_year`.

```
python -m scripts.update_timeseries 2026-01
```

**The five restored observations**, each equal to its source exactly:

| group | dmi | inflation | slack | weights_vintage |
| --- | --- | --- | --- | --- |
| Q1 | 6.860113040349798 | 2.5601130403497985 | 4.3 | 2023 |
| Q2 | 6.814249580758609 | 2.5142495807586096 | 4.3 | 2023 |
| Q3 | 6.68309620289141 | 2.3830962028914104 | 4.3 | 2023 |
| Q4 | 6.649030491430137 | 2.3490304914301374 | 4.3 | 2023 |
| Q5 | 6.564329411910726 | 2.264329411910726 | 4.3 | 2023 |

**Verification.**

| Check | Result |
| --- | --- |
| Observations | 940 → 945 |
| Distinct months | 188 → 189 |
| `observations_count` | 945, equal to the actual count |
| New observations | exactly 5, one per quintile, all `period` 2026-01 |
| Value agreement with the release file | exact, every field |
| Weights vintage | 2023, from `parameters.weights_year` |
| `start_period` / `end_period` | 2011-01 / 2026-11, unchanged |
| The 940 pre-existing observations | byte-identical; SHA-256 of the sorted set unchanged at `81a47cd4…00b8cd50` |
| Duplicate `period`/`group_id` keys | none |
| Schema | validates against `schemas/dmi_timeseries_schema.json` |
| Idempotence | a second run leaves the file byte-identical |
| Remaining gaps | 2025-10 and 2026-10 only |

**`web/health.json`.** `observations_count` 940 → 945 and nothing else.
`latest_period` (2026-11), `last_updated` (2026-12-16) and
`build_timestamp` are untouched: this is a repair to the series, not a new
monthly release, and restating November's publication date would say
otherwise. The recount runs through
`scripts.health_endpoints.sync_observation_count`, which the release writer
in `scripts.compute_dmi.update_health_json` now also calls, so there is one
implementation rather than two.

**The deployment tree** was regenerated only through the canonical builder,
`python -m scripts.prepare_deployment --output-dir deploy --verify`.

**The dashboard**, rebuilt and loaded in a browser: 189 monthly Q1
observations, Q1 vs Q1 average −0.58, Q1 percentile 53rd, November DMI
median 7.68 unchanged, January 2026 drawn as an ordinary connected point
and gone from the missing-month notes, October 2025 and October 2026 still
listed with their existing classifications, and November's three-month
trend still unavailable because October 2026 breaks the window.

---

## 3. Finding: October 2025 is absent, and why

No `dmi_release_2025-10.json` has ever existed in the repository, so the
2026-03-22 backfill had nothing to add for that month; the 60 observations
it added cover the 12 months of 2024-12 → 2025-12 excluding 2025-10.

October 2025 predates the release manifest, whose earliest entry is
2025-12. **Its absence from the manifest therefore establishes nothing
about why it is absent** — fourteen years of legitimate history sit
outside the manifest too (§6.2). The cause has to be established from the
inputs the calculation requires and from the authorities that publish
them.

### 3.1 What the calculation requires

`registry/series_catalog_v0_1.json` lists **nine** national CPI-U series,
but the DMI weights **eight**. `CPI_ALL_ITEMS` (`CUUR0000SA0`) is
reference-only, and `registry/category_registry_v0_1.json` says so in its
own words: *"Included for reference/validation; not part of the v0.1
group-weighted inflation category universe."* The eight weighted major
groups are the required inputs:

| Input | Series | Where it is required |
| --- | --- | --- |
| Eight CPI-U national category **index levels**, not seasonally adjusted — Food and beverages, Housing, Apparel, Transportation, Medical care, Recreation, Education and communication, Other goods and services | `CUUR0000SAF`, `SAH`, `SAA`, `SAT`, `SAM`, `SAR`, `SAE`, `SAG` | `data/curated/weights_by_group_2023.json` |
| The official **U-3** unemployment rate | `LNS14000000` | `registry/series_catalog_v0_1.json` → `slack.national_series` |
| U-6, for the `slack_plus` specification only | `LNS13327709` | same, marked `optional` |

Four places in the repository agree on the eight:

- `data/curated/weights_by_group_2023.json` holds 40 rows — five
  quintiles × **eight** `category_id`s, each quintile's weights summing
  to 1.0. `CPI_ALL_ITEMS` appears in none of them.
- `scripts/test_bls_api.py` builds `required_categories` *after*
  dropping it: `[cat for cat in catalog[...]["categories"] if
  cat["category_id"] != "CPI_ALL_ITEMS"]`.
- `scripts/backfill_historical.py` excludes the same id when choosing
  which series to fetch.
- `data/staging/cpi_levels_2025_2026.json` carries eight category
  columns and no All Items column.

**The coverage validator does not decide what is required.**
`dmi_pipeline/agents/bls_api_client.py::validate_category_coverage`
checks the categories it is *passed*, for the reference period and for
its 12-month lookback. The filter above is what determines that list; the
validator only enforces it. A reading that made the validator the
authority would put All Items among the required inputs, which the
weights contradict.

The lookback is named by `scripts/reference_period.py::year_over_year_base`:
for 2026-10 it is 2025-10. So a missing October 2025 index level blocks
October 2025 directly, as a current-month input, and blocks October 2026
separately, as the base of its 12-month comparison. These are two
distinct failures with one cause, and the repository already treats them
separately — `scripts/monthly_release_watchdog.py::base_month` exists to
recognise the second kind.

### 3.2 What the sources establish

**CPI.** BLS states that it could not collect October 2025 survey data
during the lapse in appropriations, that it issued no October 2025 CPI
news release, and that "the October 2025 index levels were not
published" (FAQ Q7); for most series, "October 2025 indexes were not
published" (Q10). In the November 2025 release, Table 1 carries the
column headings `Relative importance Oct. 2025`, `Unadjusted indexes
Nov. 2024 / Oct. 2025 / Nov. 2025`, and separate percent-change columns.
The **unadjusted index column is distinct** from relative importance and
from every percent change, and it is that column which is empty. A dash
there is an unavailable observation, not a zero and not an unchanged
index:

| BLS row | DMI category | Series | Nov 2024 | **Oct 2025** | Nov 2025 |
| --- | --- | --- | --- | --- | --- |
| Table 1, Apparel | `CPI_APPAREL` | `CUUR0000SAA` | 129.542 | **—** | 129.763 |
| Table 3, Housing | `CPI_HOUSING` | `CUUR0000SAH` | 338.048 | **—** | 349.973 |

Both rows are weighted DMI inputs, one from each table, and the same dash
runs through the October 2025 index column for the other six weighted
groups. Two of the eight are enough to establish the constraint: the
index the calculation needs does not exist for that month.

**Not a blanket outage.** BLS "was able to retroactively acquire most of
the nonsurvey data for October" and published October 2025 values for
those series with the November data. Table 1 shows October 2025 index
levels for Gasoline (277.021), New vehicles (178.723) and Used cars and
trucks (186.962). Some October 2025 CPI data therefore exist. What is
missing is the set of **category index levels the DMI aggregates**, and
that is the constraint — not that CPI was wholly unpublished.

**Unemployment.** CPS collection was suspended from 2025-10-01 through
2025-11-12. BLS states that CPS data "were not collected for October 2025
due to the lapse in appropriations and were not collected retroactively",
that "There are no CPS estimates for October 2025", and that it issued no
October 2025 Employment Situation release. In the November 2025
Employment Situation, Table A-15 (alternative measures of labor
underutilization) shows a dash in the October 2025 column, including the
U-3 row; the tables carry the note "Data for October 2025 were not
collected due to the federal government shutdown." September 2025 U-3 is
4.4 and November 2025 is published either side of it. No October 2025 U-3
rate exists to be used, and none will.

### 3.3 What the repository itself shows

| Check | Result |
| --- | --- |
| Staged CPI index levels, `data/staging/cpi_levels_2025_2026.json` | 2025-09 and 2025-11 carry all **eight weighted** categories; **2025-10 is absent entirely** |
| Staged U-3, `data/staging/slack_u3_2025_2026.json` (the baseline input) | 2025-09 = 4.4, 2025-11 = 4.5; **2025-10 absent** |
| Staged U-6, `data/staging/slack_u6_2025_2026.json` (optional, `slack_plus` only) | 2025-09 = 8.1, 2025-11 = **8.7**, 2025-12 = 8.4; **2025-10 absent** |
| Release artifacts | `dmi_release_2025-09.json` and `dmi_release_2025-11.json` exist; no 2025-10 artifact anywhere |
| Published series | the only two absent months in the whole 191-month span are 2025-10 and 2026-10 |

The gap has data on both sides at every layer. That is what distinguishes
a source outage from a truncated program: the backfill reached 2025-09
and 2025-11 and produced five observations for each.

Staged values are this repository's own vintage and need not match the
figure a BLS release first printed. November 2025 U-3 is staged at 4.5,
the revised value; the November 2025 Employment Situation first published
4.6. Neither is wrong — they are different vintages of the same series,
and the staged copy is what the calculation would have used.

### 3.4 Two inferences, kept apart

What the sources above document is an **input constraint**: the October
2025 index levels for the eight weighted CPI-U categories and the
official U-3 rate were never published, so the month cannot be computed
from official data, then or now.

What they do not document is the historical program's own reasoning. No
contemporaneous record in this repository states why the 2026-03-22
backfill skipped 2025-10 — only that no release artifact existed for it
to add. That the omission was *caused by* the input constraint is a sound
inference, and it is not the same thing as a documented decision. This
record asserts the first and not the second.

### 3.5 October 2025 classification

The classification of October 2025 as a reviewed unavailable reference
period takes effect upon merge of `dmianalysis/dmi#49`. Both October gaps
remain unestimated. October 2026 retains its separate approval under
`dmianalysis/dmi#40`.

The **reference period** is 2025-10 — the month the DMI could not be
computed for. The **effective date** is the merge of
`dmianalysis/dmi#49`, which is when the registry begins to carry the
entry. They are different dates and neither stands for the other.

| Field | Value |
| --- | --- |
| `release_id` | `2025-10` |
| `reason` | required October 2025 CPI-U category indexes and the official U-3 unemployment rate are unavailable |
| `detail` | During the 2025 lapse in federal appropriations, BLS could not collect October CPI survey data or conduct the Current Population Survey. The published CPI-U data lack required category indexes, and no October U-3 unemployment rate was produced. DMI therefore leaves October 2025 unestimated. |
| `sources` | the four BLS objects in §3.6 |
| `approved_in` | `dmianalysis/dmi#49` |

Nothing is estimated, interpolated or backfilled. Listing a period
publishes nothing. The entry is added by hand, in a reviewed pull
request, as `#40` was for 2026-10 — the registry stays reviewer-owned.

### 3.6 Sources

1. BLS, *2025 federal government shutdown impact on the Consumer Price
   Index* —
   `https://www.bls.gov/cpi/additional-resources/2025-federal-government-shutdown-impact-cpi-faq.htm`
   (October 2025 collection, index levels not published, and Q16 on
   October 2026 12-month changes)
2. BLS, *2025 federal government shutdown impact on the Current
   Population Survey* —
   `https://www.bls.gov/cps/methods/2025-federal-government-shutdown-impact-cps.htm`
   (no CPS estimates for October 2025, not collected retroactively)
3. BLS, *Consumer Price Index — November 2025*, USDL-25-1584, Table 1
   and Table 3 —
   `https://www.bls.gov/news.release/archives/cpi_12182025.htm`
   (the October 2025 unadjusted index column)
4. BLS, *The Employment Situation — November 2025*, USDL-25-1581, Table
   A-15 — `https://www.bls.gov/news.release/archives/empsit_12162025.htm`
   (the U-3 row, October 2025)

Within the first source, the questions carrying each claim are: **Q2**,
that October 2025 was affected and survey data could not be collected;
**Q3**, how the absence is shown in BLS products; **Q10**, that October
2025 indexes were not published for most series; and **Q16**, that BLS
will not publish October 2026 12-month percent changes where October 2025
data are unavailable.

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

That is all presentation. The control that would have caught the January
omission itself is §6.

---

## 6. The reconciliation control

`scripts/reconcile_timeseries.py`. Offline, deterministic, and it never
writes: it reports discrepancies and fails closed. Repairing published data
is a human decision, as §2.4 was, and `--help` offers no fix-it flag
because there is none to offer.

### 6.1 What it requires

Both authorities must be there and be usable:

- `data/outputs/releases.json` exists, parses, and **publishes at least
  one release**;
- `registry/unavailable_periods.json` exists and **validates** against
  the contract in `scripts/unavailable_periods.py`.

For every release named in the manifest:

- its authoritative baseline release artifact
  (`data/outputs/dmi_release_{id}.json`) exists and parses;
- that artifact's `reference_period` is the release id;
- that artifact holds **exactly one well-formed entry for each of
  Q1–Q5 and no other group**: no duplicate, no missing group, no
  unexpected group, and a numeric `dmi`, `inflation` and `slack` in
  each;
- the series holds exactly one observation for each of Q1–Q5;
- every observation equals the baseline artifact on `dmi`, `inflation`,
  `slack` and the applicable weights vintage;
- no observation is duplicated.

And across the documents:

- the series' declared `observations_count` equals its actual count, and
  `health.json` advertises the same number;
- no month listed in `registry/unavailable_periods.json` is also a
  published release or carries observations.

Values are compared **exactly**. The series is a verbatim copy of the
release artifact — nothing in the control recomputes a DMI — so any
difference at all means the copy diverged from its source, and a tolerance
would hide precisely the corruption this is looking for.

**Nothing is resolved by position.** A group with more than one entry in
a baseline artifact has no authoritative value: both entries are
reported and neither is used. Taking the first occurrence made the
outcome depend on the order the entries happened to appear in — a
conflicting duplicate Q1 was caught when the wrong row came first and
*accepted* when the right one did. Reversing two lines must not decide
whether a discrepancy is found.

**An empty authority is not a clean bill of health.** Every check above
is driven by the releases the manifest names, so a manifest publishing
none would reconcile anything at all; and without the registry nothing
can show that no published month is also a reviewed exception.
`scripts.unavailable_periods.load_registry` treats a missing file as an
empty registry, which is right for a repository that has never needed
one and is left unchanged for its other callers — the requirement that
it exist belongs to the reconciliation context, and lives there.

### 6.2 What it deliberately does not require

**Observations may legitimately predate the manifest.** The series starts
at 2011-01; the manifest starts at 2025-12. 890 of the 945 observations
have no manifest entry and are correct. Requiring one would condemn
fourteen years of legitimate history. (Those two figures are this
record's, not a test's: the manifest-era share grows with every
release.)

**An absent calendar month is not a defect.** Both October 2025 and
October 2026 are absent and both are approved unavailable periods. Neither
is an error and the control infers nothing from a gap — it did not infer
one when October 2025 was unclassified, and classifying it changes nothing
the control checks. What it checks is the inverse: a month the manifest
says was *published* must be in the series.

The control also does not require a reviewed month to predate or postdate
the manifest. October 2025 sits before the manifest's first release and
October 2026 within it; both are legitimate, and an entry is never read as
evidence about publication (§5.1).

### 6.3 Where it runs

| Path | How it is reached |
| --- | --- |
| PR CI | an explicit `python -m scripts.reconcile_timeseries` step in `pr_ci.yml`, mandatory |
| Deployment verification | `prepare_deployment.verify_deployment`, which every `--verify` invocation already calls — including `deploy_production.yml`, `deploy_web_dashboard.yml` and `monthly_dmi.yml`, before any upload |
| Release finalization | step 8, `verify_published()`, through the same `verify_deployment` |

Deployment verification reconciles the **staged** tree, so it validates the
candidate that is about to be uploaded rather than the sources it came
from. Byte-identity with the repository proves the copy is faithful; it
cannot prove the repository is self-consistent, and for nine releases it
faithfully copied an inconsistent set.

### 6.4 Why it is not a release gate

The gates in `finalize_release.run_gates` judge *this* release's candidate
artifacts before anything is written. Reconciliation judges the published
set as a whole, and before publication the release being finalized is in
neither the manifest nor the series — so run as a gate it would answer a
different question, and would block a new month because of a historical
defect elsewhere that the release has nothing to do with.

Run at step 8 it checks the tree that would actually be uploaded, after the
series and the manifest have both been written. A discrepancy raises inside
the publication try-block, so `finalize` restores every snapshotted path
and the public tree is left byte-identical to its pre-run state. No
publication authority, rollback behaviour or human-review requirement
changes: a failure means nothing is published.

### 6.5 Coverage

`tests/test_timeseries_reconciliation.py` — 117 cases. Positive coverage
that the repository, the committed deploy tree and a freshly staged tree
all reconcile; deliberate mutations, each in an isolated copy of a tree,
for an entire published month removed, one missing quintile, a duplicate
quintile, altered `dmi`/`inflation`/`slack` (down to one ULP), an incorrect
weights vintage, a missing or unreadable baseline artifact, an incorrect
reference period, incorrect declared and advertised counts, observations
for an approved unavailable period, a published approved period, a
missing or invalid registry, an empty or malformed manifest, and every
way a baseline artifact's `dmi_by_group` can fail to hold exactly one
well-formed row per quintile. And the other direction: pre-manifest
history, a further legitimate backfill, both calendar gaps, an absent
month with no manifest entry, and reordered source groups must all pass.

### 6.6 Fixtures, and what is asserted against live data

The published series grows every month and reviewers may add registry
entries at any time. A test that pins either — a month name, an
observation count, a release date, "October 2026 is the only reviewed
entry" — turns a correct change to the data into a failure. That is not
hypothetical: it is how the January repair itself broke ten tests.

So a scenario that needs *particular* months, counts or dates runs
against a frozen fixture with documented provenance, and what is
asserted against the live documents is only what stays true as they
grow. `tests/fixtures/README.md` records each fixture and where it came
from.

`tests/fixtures/pre_repair_tree` is the repository's genuine published
documents as they stood immediately before this change, at commit
`7ccdd07`. `TestThePreRepairTree` asserts the figures of the defect
there — 940 observations across 188 months, January published and
absent — reconciles that tree and gets **exactly one** discrepancy
naming 2026-01, checks the CLI exits 1 on it without writing to it, and
then replays the repair against it with the canonical updater and
asserts the restored state, the five values against the frozen release
artifact, idempotence, and that `latest_period` and `last_updated` do
not move.

Against the live documents, the tests assert only that they reconcile,
that every release the manifest publishes has five observations equal to
its baseline artifact, that the declared and advertised counts agree,
that pre-manifest history is present and unreported, and that every
month the registry covers is absent from the series and unpublished.
Separate classes add a correct further release, and further valid
reviewed registry entries, to an isolated copy and require that both
still reconcile — and that removing a month, or corrupting a value,
is still caught afterwards.

Which month such a copy may publish next is derived, not named. The
publication-eligibility contract is `scripts.unavailable_periods`: a
month the reviewed registry lists cannot be finalized, and every month
between a release and the most recent earlier one must be listed. So
the next eligible reference period is the first month after the newest
release that the registry does not list, and the months stepped over on
the way are exactly the reviewed ones that make stepping over them
legitimate. Taking the next calendar month instead made four tests fail
as soon as a simulation approved that month as unavailable — a
correct registry, a correct validator, and a helper reading the
calendar where it should have read the contract.
`TestTheNextEligibleReferencePeriod` covers no intervening reviewed
month, one, several consecutive, a gap crossing a calendar-year
boundary, and a reviewed month immediately after the latest release
with nothing published since; each scenario is built on the isolated
tree in front of it rather than written down as a date.
`test_the_derivation_agrees_with_the_gate` holds the derivation and
`gap_problems` together, so a change to the publication policy fails
loudly instead of leaving the two to disagree. The same derivation is
shared with `tests/test_release_finalization.py`, which finalizes a real
next period and was reading the calendar the same way. The negative case is
unchanged: naming the reviewed month anyway is still refused by the
gate and still reported by reconciliation.

A synthetic release carries its own comparison reference, generated by
`scripts.compute_dmi.build_release_summary` against the most recent
earlier published release and the tree's own reviewed reasons. When
reviewed unavailable months intervene it is nonconsecutive, naming
`comparison_release_id`, `comparison_months_elapsed` and every
intervening month, as `schemas/releases.schema.json` requires; when
none intervene it is month-over-month. A copied summary would keep
naming whichever release the previous entry was compared against.
