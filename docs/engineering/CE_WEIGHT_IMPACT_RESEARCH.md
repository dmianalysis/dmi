# The 2023 CE weight correction: measured impact and historical reach

**Research only. Nothing in this document is published, approved, activated or
deployed.** P remains the sole operationally recognized weight identity. C is
unapproved. A is the selected successor methodology and is inactive pending
separate authorization. The publication hold is in force, and no published DMI
observation is restated here.

Thomas C. Williams has selected **A** as the intended successor methodology.
That decision sets the direction of this research; it is not an authorization
to publish, and this document does not assign a production version or request
one.

| date | snapshot | study |
| --- | --- | --- |
| 2026-12-19 | `fc4e39f5d1c913f5ed51844492c13d7abb7f975a` | [`research/results/2026-12-19-fc4e39f/`](../../research/results/2026-12-19-fc4e39f/) |

The snapshot is the **merge** of
[dmianalysis/dmi#50](https://github.com/dmianalysis/dmi/pull/50) into `main`,
not that pull request's branch head (`becf094ccfc3b318f24ad166c8f326ee3d020799`).
Nothing landed on `main` between the merge and this study, so the comparison
snapshot and the development base are the same commit.

## Credit and sources

- Thomas C. Williams, *The Distributional Misery Index*, v0.4.6,
  <https://zenodo.org/records/21881671>, especially §4 and §§8.3–8.4.
- U.S. Bureau of Labor Statistics, Consumer Expenditure Surveys, 2023,
  Table 1101, *Quintiles of income before taxes: Annual expenditure means,
  shares, standard errors, and relative standard errors* —
  [CE tables](https://www.bls.gov/opub/reports/consumer-expenditures/2023/home.htm).
- U.S. Bureau of Labor Statistics, CPI relative importance, 2023 —
  [CPI classification](https://www.bls.gov/cpi/tables/relative-importance/2023.htm).
- U.S. Bureau of Labor Statistics, Consumer Price Index for All Urban
  Consumers, news release archive —
  [CPI releases](https://www.bls.gov/bls/news-release/cpi.htm). The twelve
  releases cited row by row in
  [`research/inputs/`](../../research/inputs/) settle which series each
  preserved CPI file carries.
- The independent review of this pull request at
  `204f7f5536a276cf71ca935454e85fd0383266ca`, which established the category
  substitution, transcribed the attributed source rows and raised the eight
  evidence controls. Its findings were reproduced before anything here was
  changed.

**C and A use the same combined price series as P**: the eight weighted CPI-U
major-group indexes. A changes expenditure *coverage*. It does not estimate
separate quintile-specific alcohol price changes, and no alcohol-specific index
appears anywhere in this study.

That is what makes the coverage question more than bookkeeping. The price
relative applied to Food and beverages is the CPI's combined index, which
**includes** alcoholic beverages; no alcohol-free variant of it exists in this
pipeline. P and C both leave CE `Alcoholic beverages` out of the numerator, so
each pairs an alcohol-free weight with an alcohol-inclusive price relative —
the registry artifact states this of C in its own `price_index_note`. A puts
the expenditure back in once, which is the only one of the three that matches
the weight's coverage to the index's. The correction and the coverage change
are therefore separable but not independent: C fixes the double-count and
leaves the mismatch, A fixes both.

## The three vectors

| vector | role | numeric digest |
| --- | --- | --- |
| **P** | as-published reference; the sole currently recognized operational identity; immutable here | `9396c899…fb8d42` |
| **C** | technical correction under the reviewed written mapping: each CE expenditure counted once, `Telephone services` transferred from Housing to Education and communication | `9ab2c305…44042e` |
| **A** | selected successor: starts from C, includes CE `Alcoholic beverages` once alongside Food inside Food and beverages, renormalizes all eight weights within each quintile | `ebe856f2…bbf311` |

All three digests were verified under the repository's own convention
(`sha256/group|category|float.hex`). C and A were rebuilt from a byte-preserving
copy of the pinned workbook
(SHA-256 `ae0b61ad…e5a791647`) through the reviewed PR #50 CLI, into separate
external directories, and compared with
`tests/fixtures/ce_2023_required_cells.json` cell by cell: **40 amounts,
5 denominators and 40 weights each, zero mismatches**, both with
`authorized_for_publication: false` and `source_trust: pinned`. The active
year file and its alias both still carry `aa00bf5e…acfad3f9357`.

The largest single weight change is Food and beverages. For Q1 it falls from
0.3109 under P to 0.1639 under C — P counted the Food total *and* its two
components.

## Question 1 — the 19 cases in PR #50

### The population

Nineteen cases, taken from the release manifest `data/outputs/releases.json`,
crossed with the specifications each release declares and joined to its
artifact on release id, reference period and specification:

- eleven baseline cases — December 2025, January to September 2026, November 2026;
- eight Slack Plus cases — March to September 2026, November 2026;
- 11 distinct months, 95 quintile scores.

The three earliest baseline artifacts (2025-12, 2026-01, 2026-02) predate
methodology v0.1.12 and carry no `spec_id`. They are read as baseline by the
historical convention — before v0.1.12 the only published specification was the
baseline U-3 series — and the inference is recorded on each case rather than
asserted as a field.

**The population is the manifest, never a filename glob.** At this snapshot a
glob over `data/outputs` matches 31 release files, of which 12 were never
manifest releases: 2024-11, and 2024-12 through 2025-11. A glob lists what is
on disk; the manifest records what was published.

### Evidence basis

| basis | cases | what it permits |
| --- | --- | --- |
| direct replay | 5 — 2025-12, 2026-01, 2026-02, 2026-03 baseline and 2026-03 Slack Plus | matched CPI levels reproduce published P; documented input provenance |
| contribution inversion | 14 — 2026-04 to 2026-09 and 2026-11, both specifications | weight sensitivity on implied price relatives; **no** claim to have recovered the raw CPI vintage |

Worst P recovery error across all 19: **1.33 × 10⁻¹⁴ points**, against a
tolerance of 1 × 10⁻¹⁰ absolute with zero relative tolerance.

The inversion is exact, not approximate. `dmi_calculator.core` scales each
category's contribution by `π / Σ(100·w·ln rel)`, so with the artifact's own
published inflation supplying `L = log1p(π/100)`:

```
ln(rel_c) = k(g,c) · L_g / (w_P(g,c) · π_g)        when π_g ≠ 0
ln(rel_c) = k(g,c) / (100 · w_P(g,c))              when π_g = 0
```

Each category is therefore estimated five times from independent numbers, and
the five must agree because `ln(rel_c)` does not depend on the quintile. Worst
agreement spread across every published artifact at this snapshot:
**4.5 × 10⁻¹⁴** in log space. That function has not changed since the initial
commit, so one formula covers all three artifact generations.

### Measured impact — maximum absolute change, in points

| metric | C − P | A − C | A − P |
| --- | ---: | ---: | ---: |
| Median | **0.229040** (2026-09, both specs) | 0.011760 (2026-09) | 0.217280 (2026-09) |
| Stress | **0.229142** (2026-05, both specs) | 0.016599 (2026-05) | 0.212543 (2026-05) |
| Spread | **0.054642** (2026-05, both specs) | 0.009498 (2026-05) | 0.045144 (2026-05) |
| Tilt | **0.037165** (2026-01) | 0.010029 (2026-09) | 0.031484 (2026-01) |

`(C − P) + (A − C) = (A − P)` holds for every scalar on every case; worst
residual **5.6 × 10⁻¹⁷ points**.

For a given month the Median, Stress, Spread and Tilt *movement* between any
two vectors is identical under both specifications. National slack shifts all
five quintiles equally, so it cancels in every difference. Verified on all
eight published pairs: worst difference **3.6 × 10⁻¹⁵ points**.

### Ordering — five distinct questions, answered separately

| question | C vs P | A vs C | A vs P |
| --- | --- | --- | --- |
| full five-group ranking changes | **14 of 19 cases, 7 months** (2026-03 … 2026-09) | none | 14 cases, 7 months |
| most-pressured group changes | **6 cases: Q5 → Q4 in 2026-05, 2026-08, 2026-09** | none | same 6 |
| median quintile changes | 8 cases (2026-03, -04, -06, -07) | none | 8 cases |
| Tilt changes numerically | all 19 | **all 19** | all 19 |
| Tilt sign changes | none | none | none |

The Q5 → Q4 reversals under C are narrow: margins of 0.0628 points in May,
0.0068 in August and **0.00098** in September. September's is a numerically
real reversal that a reader of the published surface could not see.

### The September 2026 display tie

The published surfaces render DMI to two decimals, rounding half away from
zero: `toFixed(2)` in `web/dashboard.html` and the release notes,
`number_format_i18n($value, 2)` in the WordPress plugins. Applying that rule to
each value and comparing the rendered strings:

| vector | Q4 | Q5 | rendered | margin | display tie |
| --- | ---: | ---: | --- | ---: | :--: |
| P | 7.906075798809907 | 7.958948294211512 | 7.91 / 7.96 | 0.052872 | no |
| C | 8.141983375502633 | 8.141002076059834 | 8.14 / 8.14 | 0.000981 | **yes** |
| A | 8.125532322663304 | 8.123451823440533 | 8.13 / 8.12 | 0.002080 | no |

**The tie holds under C only.** Under A the margin is small but the two values
fall either side of a rounding boundary. A separate, genuine two-decimal tie
appears in **August 2026** under both C and A (7.64/7.64 and 7.63/7.63), where
P shows none.

No value anywhere in this study sits exactly on a half-way point, so
round-half-to-even and round-half-away-from-zero would render every figure here
identically. That is checked and reported rather than assumed.

### Adjudication against the reviewer reference

The reviewer file `DMI_PR51_Reference_19_Cases.csv`
(SHA-256 `af9489a6…097a44ce`, verified before it was opened) was compared
against results sealed before it was read. **874 cells compared across all 19
keys — every DMI, summary scalar, difference, rank string and median
year-over-year inflation. Zero discrepancies. Worst absolute difference
2.8 × 10⁻¹⁴ points.** Every cell of the brief's claim table reproduced.

The first-pass code and unrounded results were hashed into the private evidence
packet before the CSV was opened, and the comparison reads the sealed
`results.json` rather than the live code.

### A dated, proposed correction to PR #50

The merged pull request is left intact. Three statements in its Results section
are not supported, and all three are contradicted by the evidence packet that
pull request itself produced.

| statement | verdict | what is true |
| --- | --- | --- |
| "C against P: no ordering change" | **not supported** | the full ranking changes in 14 of 19 cases across 7 months, and the most-pressured group changes from Q5 to Q4 in May, August and September 2026. What *is* true is the Tilt-sign claim: no sign changes in any of the 19 cases |
| "largest median move 0.0372" | **not supported as stated** | 0.0372 is the largest *Tilt* movement under C − P, in January 2026. The largest *Median* movement is 0.2290, in September 2026 |
| "The September 2026 display tie survives under all three weight sets" | **not supported** | it holds under C only; see the table above |

**Cause — verified, not inferred.** PR #50's own
`impact/impact_by_case.csv` reports `d_median_C_minus_P` peaking at 0.229040 in
2026-09 and `d_tilt_C_minus_P` at 0.037165 in 2026-01, and its
`ordering_changes_C` column is `True` in 14 of 19 cases with
`max_group_flips_C` `True` in 6. The analysis was right; the prose transposed
the Tilt maximum into a sentence about the median, and stated the opposite of
its own ordering column.

The September claim has a second, independent cause. That packet's
`two_decimal_tie_at_top_*` column was computed by rounding the *margin* to two
decimals and asking whether it is zero, rather than by rendering each value and
comparing. That rule reads a tie under A in September, where the values render
8.13 and 8.12, and misses the real August ties under C and A entirely. It is
wrong in both directions, and neither rule supports extending the tie to P,
whose margin is 0.0529.

This is **metric confusion and a display-rule error in the description**. It is
not a population difference, not a vintage difference and not an implementation
error: no recomputation was needed to find it, only a reading of the artifacts
the pull request produced. The proposed replacement text is in
`results.json` under `pr50_adjudication.proposed_correction`.

## Question 2 — how far back the analysis is supported

### Calendar

Derived from `data/outputs/published/dmi_timeseries.json`: **191 calendar
months** from January 2011 to November 2026, **189 observed**, **945 baseline
rows**, five quintiles in every observed month, and two gaps —
**October 2025** and **October 2026** — each with its own reviewed reason in
`registry/unavailable_periods.json`. January 2026 is present, restored by
PR #47. The gaps are left empty: no observation, no comparison, no synthetic
value under any vector.

Every row declares `weights_vintage: 2023`, and in every observed month that
declaration is *verified* rather than taken on trust: recomputing with P
reproduces the published inflation and DMI. Worst error across all 945
published quintile scores: **6.8 × 10⁻¹⁴ points**.

### Coverage by evidence basis

| basis | months | share |
| --- | ---: | --- |
| direct replay | 15 | 2024-12 and 2025-01 … 2026-03, from `cpi_levels_2023_2024.json`, `cpi_levels_2024_2025.json` and `cpi_levels_2025_2026.json` |
| contribution inversion | 174 | 2011-01 … 2024-11 and the rest |
| separate vintage | 0 as a primary basis | but see below |
| insufficient | 0 | — |
| artifact unavailable | 0 | — |
| calendar gap | 2 | 2025-10, 2026-10 |
| **total** | **191** | |

`artifact_unavailable` is zero here too, and is likewise not decorative: it is
what a published month with **no release document at all** classifies as.
Removing the January 2011 artifact used to raise an uncaught `StudyError`.
It now preserves the five published P values exactly as published, leaves C, A
and every difference null rather than estimated, keeps the calendar slot and
drops out of every aggregate so the denominators adjust by themselves.

It is not what a *present* document classifies as. An artifact that exists and
does not reconcile, and two artifacts that both reconcile, are both
contradictory evidence rather than absent evidence, and each is refused with
its own diagnostic — see [why 14 of 14 was not
enough](#why-14-of-14-was-not-enough). Choosing between two authorities is not
this study's to decide, and calling a file that is present missing is not a
finding it is entitled to make.

`insufficient` is zero on this snapshot, but the classification is not
decorative. The inversion requires the five per-quintile estimates of each
category's price relative to agree, and a *simulated* release does not satisfy
that: its contributions are not generated from one common relative per
category. Running the repository's forward-compatibility scenarios, which
publish simulated future releases, puts those months in `insufficient` with a
spread around 7 × 10⁻⁷ in log space — the study refuses to score a fabricated
month rather than inventing relatives for it. That is checked by a regression
test, not assumed.

Two things are recorded beside the primary classification rather than inside it.

**A substituted CPI series, not two vintages in conflict.** The first version
of this study read the disagreement between the preserved CPI files as two
input vintages contradicting each other. That was wrong, and the independent
review of `204f7f5` established what it is.

The repository's own
[`registry/series_catalog_v0_1.json`](../../registry/series_catalog_v0_1.json)
maps `CPI_OTHER` to **`CUUR0000SAG`, "Other goods and services"**, and
`CPI_ALL_ITEMS` to **`CUUR0000SA0`, "All items"**. Checked against the
published BLS levels for both series:

| preserved file | periods | what its `CPI_OTHER` cells are |
| --- | --- | --- |
| `cpi_levels_2023_2024.json` | 2023-01 … 2024-12 | **All items**, 24 of 24 cells exact; 0 of 24 match Other goods and services |
| `cpi_levels_2024_2025.json` | 2024-01 … 2025-09 | Other goods and services, 12 of 12 overlapping cells exact; 0 of 12 match All items |
| `cpi_levels_2025_2026.json` | 2024-01 … 2026-03 | Other goods and services, 12 of 12 overlapping cells exact; 0 of 12 match All items |

The two later files agree with each other on all 21 periods they share, with
no differing cell. A revision to one series does not reproduce a *different*
series to the last printed digit two dozen times. This is a category
substitution in one file, and the earlier description of it as a vintage
conflict is withdrawn.

What the files contain is established. Which process or person produced them
is not, and is not inferred here.

The attributed source rows are committed under
[`research/inputs/`](../../research/inputs/) with a checksum, so the question
is settled from bytes in the repository and no test or normal run makes a
network request. Nine of the 48 cells were re-read verbatim from the cited BLS
releases during the revision; the other 39 rest on the independent reviewer's
transcription, and every row says which it is. A second independent review has
since checked **all 48** against the twelve linked releases and confirmed the
transcription — recorded here as a second confirmation, not as a relabelling:
the column still marks the nine this project read directly, because the other
39 remain someone else's reading however many times it is corroborated.

**Two judgments, kept apart.** The distinction this forces is the central
correction to the first version of this study:

| judgment | what it asks | answer here |
| --- | --- | --- |
| computation reproducible | does recomputing from the inputs the document was built on reproduce its published numbers? | 189 of 189 observed months |
| input category verified | are those inputs the series the registry maps the category to? | 11 verified, 1 substituted, 177 not assessable from the committed reference rows |

A document can pass the first and fail the second, and a reproduction under a
substituted series is evidence of *what happened*. It does not certify the
intended input. The first version reported 15 direct replays as 15 months with
matched inputs; that is three claims run together, and they are now counted
separately:

| of the 15 direct replays | count |
| --- | ---: |
| price inputs reproduce the published figures | 15 |
| slack corroborated by every preserved reading | 11 |
| slack reading agrees in one file and disagrees in another | 4 — 2025-02, 2025-05, 2025-07, 2025-11 |
| **fully matched input replays** | **11** |
| of those 11, price category verified against the reference | 0 |
| of those 11, price category *substituted* | 1 — 2024-12 |
| of those 11, no category verdict available at all | 10 |

That last row is the one most easily misread. Ten of the eleven fully matched
replays fall in 2025 and 2026, outside the two years the attributed reference
covers, so the study has nothing to say about their price category in either
direction. **An absent category verdict is an evidence gap, not a failed
check**, and it is reported as `not_assessed` rather than folded into either
column. The only direct replay with a category verdict is December 2024, and
that verdict is negative.

The four mixed months keep the published slack and keep their comparison; the
conflict is reported rather than absorbed. Slack cannot move any difference
this study reports, because national slack shifts all five quintiles equally
and cancels out of every comparison between vectors. What it can tell us is
whether a document was built from the inputs the snapshot preserves, and for
those four months the answer is: not from all of them.

**The December 2024 exception.** Of the 12 published months whose price
category could be assessed at all, December 2024 is the only one that
reproduces under All items; January to November 2024 reproduce under Other
goods and services. The other 177 months are unassessed, so this is uniqueness
within the assessed twelve and not across the published series. The root
artifact `dmi_release_2024-12.json` reproduces under All items to 1.2 × 10⁻¹⁴
points and reconciles with the published series, so the published December
figure reproduces under the substituted category; which file produced it is not
established. Its direct replay drew both endpoints from the one file that
carries the substitution, which is why it reproduced at all.

December is also not a month free of cross-file disagreement. The snapshot
records two differences for December 2024 — 315.605 against 564.600, once
against each of the two overlapping files. Neither of those files reaches back
to the December 2023 base, so neither covers the replay window, and the
mixed-source check never compares them against the file that does. The claim
that every disagreement falls on a contribution-only month was false: December
is a direct-replay month and carries two of the differences itself.

For January to November 2024 the historical backfill files reproduce under
**Other goods and services**, to a worst residual of 1.1 × 10⁻¹⁴ points across
all 55 scores. Under All items they do not reproduce at all, missing by 0.0246
to 0.1255 points. Those eleven months are the `verified` row of the table
above.

The effect of the substitution, under fixed P and reported entirely apart from
every weight comparison, signed as the registry's series minus the substituted
one:

| 2024-12, fixed P | Q1 | Q2 | Q3 | Q4 | Q5 |
| --- | ---: | ---: | ---: | ---: | ---: |
| points | +0.015585 | **+0.018033** | +0.017366 | +0.017564 | +0.016721 |

Median **+0.017366** (Q3, the group that supplies the median), largest
absolute change **+0.018033** at **Q2**. This is an input effect and it is kept
out of `C − P`, `A − C`, `A − P` and every aggregate built from them. It is
also distinct from the P*/C*/A* vintage residual, which measures something
else: a preserved file that covers a month and does not reproduce it.

No published observation is changed by any of this.

**A duplicate 2024-11 artifact.** `data/outputs/dmi_release_2024-11.json`
disagrees with the published series and with the backfill file. The first
version of this study reported **0.032504 points** as if it applied to every
quintile. It does not — that is the maximum:

| 2024-11 duplicate, minus the published series | Q1 | Q2 | Q3 | Q4 | Q5 |
| --- | ---: | ---: | ---: | ---: | ---: |
| points | −0.028097 | **−0.032504** | −0.031294 | −0.031647 | −0.030128 |

The range is 0.028097 to 0.032504 and the maximum is at **Q2**. The duplicate
reproduces under All items; the backfill file under `published/historical/`
reproduces under Other goods and services and is the one that reconciles. The
duplicate is recorded as a separate-vintage artifact, neither preferred nor
discarded. Neither is a manifest release — a backfill file is not proof that a
monthly release was published.

**Which file *this* replay read.** The table below records which snapshot file
each replay in this study drew its endpoints from. It does **not** record which
file produced the published figure in the first place: that lineage is not
established for any month, and a replay reproducing a figure does not identify
the file originally used, since more than one file can carry the same levels.

| replay | base | source | this replay's window |
| --- | --- | --- | --- |
| 2024-12 | 2023-12 | `cpi_levels_2023_2024.json` | **substituted at both endpoints** |
| 2025-01 … 2025-09 | 2024-01 … 2024-09 | `cpi_levels_2024_2025.json` | not substituted; category not assessed |
| 2025-11 … 2026-03 | 2024-11 … 2025-03 | `cpi_levels_2025_2026.json` | not substituted; category not assessed |

"Not substituted" in that last column means only that the file this replay read
is not the one carrying All items where `CPI_OTHER` belongs. It is not a
category verdict: the attributed reference covers 2023 and 2024 only, so for
every row but the first the category is simply unassessed. Earlier drafts
labelled these windows "clean", which invited the stronger reading.

The eleven inverted months 2024-01 to 2024-11 disagree with the one staging
file that covers them, in `CPI_OTHER` and no other category. No additional
affected period was found. The provenance of the substitution itself — how the
wrong series came to be written into that file — is unresolved and is recorded
as unresolved; repairing production inputs is outside this pull request.

### Slack Plus coverage, reported separately

Eight published Slack Plus cases, March 2026 to November 2026, against 189
observed baseline months. No U-6 history is reconstructed. The preserved
`slack_u6_2025_2026.json` carries readings for January 2025 to July 2026, and
thirteen of those months have no published `slack_plus` release — January to
September 2025, November and December 2025, January and February 2026. They are
listed as *U-6 inputs without a published release*, and nothing is computed
from them.
Computing a Slack Plus score for a month with no published artifact would
invent an observation.

This costs nothing analytically: because slack cancels in every vector
difference, the Slack Plus weight impact for a month is provably identical to
the baseline impact for that month.

### Historical impact — 189 comparable baseline months

Signed changes in points. The 19-case window and this table are reported
separately; the baseline months are not counted twice.

| comparison | metric | signed mean | median | mean abs | largest | at | ↑ / ↓ |
| --- | --- | ---: | ---: | ---: | ---: | --- | --- |
| **C − P** | Median | −0.0438 | −0.0076 | 0.1915 | **−0.7465** | 2020-05 | 90 / 99 |
| | Stress | −0.0163 | +0.0265 | 0.1787 | −0.6468 | 2022-12 | 105 / 84 |
| | Spread | +0.0329 | +0.0223 | 0.0411 | +0.2191 | 2022-03 | **154 / 35** |
| | Tilt | +0.0011 | +0.0122 | 0.0323 | −0.1035 | 2022-07 | 122 / 67 |
| **A − C** | Median | +0.0015 | +0.0004 | 0.0095 | +0.0345 | 2020-05 | 96 / 93 |
| | Stress | −0.0010 | −0.0007 | 0.0087 | −0.0448 | 2021-06 | 86 / 103 |
| | Spread | −0.0059 | −0.0038 | 0.0071 | −0.0300 | 2020-05 | 41 / 148 |
| | Tilt | −0.0019 | −0.0014 | 0.0076 | −0.0300 | 2020-05 | 80 / 109 |
| **A − P** | Median | −0.0423 | −0.0072 | 0.1820 | −0.7120 | 2020-05 | 91 / 98 |
| | Stress | −0.0172 | +0.0239 | 0.1701 | −0.6249 | 2022-12 | 105 / 84 |
| | Spread | +0.0270 | +0.0191 | 0.0412 | +0.2081 | 2022-03 | 147 / 42 |
| | Tilt | −0.0008 | +0.0110 | 0.0341 | −0.1118 | 2022-08 | 117 / 72 |

Categorical transitions, over the same 189 months:

| | C vs P | A vs C | A vs P |
| --- | ---: | ---: | ---: |
| full ranking changes | **58** | 6 | 60 |
| most-pressured group changes | **29** | 3 | 29 |
| Tilt sign changes | 4 — 2012-04, 2013-07, 2017-04, 2022-10 | 2 — 2017-10, 2017-12 | 6 |

Per quintile, C − P moves every fifth by a similar average amount (signed mean
−0.039 to −0.041 points), but Q4 moves most in absolute terms (mean absolute
0.1996, largest 0.7873) and Q5 least (0.1615, 0.6342).

**Do not read the recent window as representative.** The 19-case maximum
Median movement under C − P is 0.2290 points. Over the full record it reaches
0.7465 points, more than three times as large, and the yearly means swing from
−0.40 (2020) to +0.24 (2021). The correction's effect depends on which
categories are moving in price: it is large whenever Food and beverages
diverges sharply from Transportation and Housing, which is why 2020 and 2021
dominate.

What does **not** change anywhere in the record: P is reproduced exactly in all
189 months, the additive identity holds on every case, and A stays close to C —
the largest A − C Median movement in sixteen years is 0.0345 points.

### September to November 2026, baseline

October 2026 is a reviewed unavailable period, so this is a **two-month**
change, not a monthly one. The October gap is preserved; nothing is
interpolated. Both endpoints are scored on the same vector before differencing.

| | P | C | A |
| --- | ---: | ---: | ---: |
| DMI Median, 2026-09 | 7.861946 | 8.090986 | 8.079226 |
| DMI Median, 2026-11 | 7.676127 | 7.736838 | 7.732902 |
| **change** | **−0.185819** | **−0.354148** | **−0.346323** |
| median YoY inflation, 2026-09 | 3.661946 % | 3.890986 % | 3.879226 % |
| median YoY inflation, 2026-11 | 3.676127 % | 3.736838 % | 3.732902 % |
| **change** | **+0.014181 pp** | **−0.154148 pp** | **−0.146323 pp** |
| national U-3 | 4.2 % → 4.0 % | 4.2 % → 4.0 % | 4.2 % → 4.0 % |

The reviewer's finding is confirmed on all four counts: median DMI fell under
all three vectors, and the median inflation *rate* rose slightly under P while
declining under C and A.

**Why the rate moves in opposite directions.** The median is supplied by **Q3**
at all six endpoints — under P, C and A, in September and in November — so Q3's
weights are the ones that explain it. An earlier version of this section
reached for Q1's weights, which are not the median group's, and described the
movement as Food outweighing Transportation. Neither is right.

Decomposing the two-month change into its eight terms,
`100 × w(Q3,c) × [ln rel_c(Nov) − ln rel_c(Sep)]`:

| category | P | C | A |
| --- | ---: | ---: | ---: |
| Transportation | −0.384622 | −0.464869 | −0.461175 |
| Food and beverages | +0.236214 | +0.125201 | +0.130553 |
| Housing | +0.085570 | +0.103232 | +0.102412 |
| Recreation | +0.059318 | +0.067064 | +0.066531 |
| Medical care | +0.008714 | +0.011226 | +0.011137 |
| Apparel | +0.007913 | +0.010194 | +0.010113 |
| Other goods and services | +0.003268 | +0.002940 | +0.002916 |
| Education and communication | −0.002696 | −0.003473 | −0.003446 |
| **eight-term total, log units** | **+0.013679** | **−0.148485** | **−0.140959** |
| rate change, percentage points | **+0.014181** | **−0.154148** | **−0.146323** |

**Food alone does not offset Transportation under any vector.** Under P the two
together come to **−0.148407**, already negative. What tips P's total positive
is the *other six* combined, **+0.162087** — chiefly Housing and Recreation.
Under C and A the same six contribute more (+0.191183 and +0.189664) but
Transportation's term is larger still, and the total stays negative. The story
is Transportation's weight: Q3 carries 17.2 % of it under P against 20.8 %
under C, and that difference is what reverses the sign.

Each endpoint is converted to a rate separately — `100 × expm1(Σ w · ln rel)` —
and only then subtracted. The log-space total and the percentage-point change
are therefore close but not equal: the gap is the nonlinear conversion, +5.0 ×
10⁻⁴ pp under P and about −5.5 × 10⁻³ under C and A. Treating the log total as
a percentage-point difference would discard exactly that.

**A declining inflation rate is not a falling price level.** All six endpoint
figures are positive: prices were rising at both ends under every vector, more
slowly in November under C and A. No vector changes that reading, and nothing
in this study describes a fall in the price level.

### How the individual weight changes account for it

Exact and additive in weighted log space:
`L(after) − L(before) = Σ_c [w_after(g,c) − w_before(g,c)] · ln(rel_c)`. The
step to points is the nonlinear image of that total and is reported
separately rather than summed across the exponential. For Q3, the median
quintile, C − P in September 2026:

| category | Δw | log-space term |
| --- | ---: | ---: |
| Food and beverages | −0.138987 | −0.00332521 |
| Transportation | +0.035947 | +0.00271998 |
| Housing | +0.063427 | +0.00207272 |
| Medical care | +0.022534 | +0.00033626 |
| Education and communication | +0.009730 | +0.00022188 |
| Apparel | +0.006402 | +0.00021470 |
| Other | −0.004735 | −0.00019237 |
| Recreation | +0.005682 | +0.00015909 |
| **total** | | **+0.00220705** |

which maps to **+0.229040** points of inflation, reconciling with the observed
change to 3.6 × 10⁻¹⁵ points. In November the same weight deltas meet a
different price pattern and give **+0.060711** points — the weight change is
fixed, its effect is not.

### The historical extrema, decomposed

The first version of this study ran the eight-term decomposition over the 19
manifest cases only, which left the largest movements in the study — all of
them historical, several times anything in the manifest window — without one.
It now runs over every comparable observed month, selecting every case that
holds a distinct extremum of Median, Stress, Spread or Tilt under any of the
three contrasts, ties included, plus September and November 2026.

| contrast | metric | largest \|Δ\|, points | month | median/max group |
| --- | --- | ---: | --- | --- |
| C − P | Median | 0.746497 | 2020-05 | Q3 → Q3 |
| C − P | Stress | 0.646783 | 2022-12 | Q1 → Q1 |
| C − P | Spread | 0.219112 | 2022-03 | — |
| C − P | Tilt | 0.103543 | 2022-07 | — |
| A − C | Median | 0.034484 | 2020-05 | Q3 → Q3 |
| A − C | Stress | 0.044801 | 2021-06 | Q1 → Q1 |
| A − C | Spread | 0.029981 | 2020-05 | — |
| A − C | Tilt | 0.029981 | 2020-05 | — |
| A − P | Median | 0.712013 | 2020-05 | Q3 → Q3 |
| A − P | Stress | 0.624852 | 2022-12 | Q1 → Q1 |
| A − P | Spread | 0.208145 | 2022-03 | — |
| A − P | Tilt | 0.111799 | 2022-08 | — |

No extremum is tied on this snapshot; ties would be listed in full rather than
resolved to the first case found. For every selected case and every quintile
the eight log terms sum to the log-space total with a residual under
10⁻¹² and reconcile to the observed points change under 10⁻¹⁰, so the
decomposition is exact and the nonlinear step is accounted for separately.

The **A − P maximum is its own figure**, not the C − P one. Median peaks at
0.712013 under A − P against 0.746497 under C − P, and Tilt peaks in a
different month entirely — August 2022 under A − P, July 2022 under C − P.
Transition risk is a question about A against P, so it is the A − P column
that bears on it.

### A changed group is not a changed group's value

Median and Stress are order statistics over the five quintiles, so each is some
group's value, and *which* group can differ between two weight vectors.
Explaining a movement by decomposing a fixed quintile is only right when the
same quintile supplies the value under both. Where it does not, part of the
reported change is a change in which number is being read.

September 2026 is such a case. Under C − P the Stress maximum **switches from
Q5 to Q4**: of the +0.183035 points, +0.235908 is Q4's own movement and the
remainder is the switch. Under A − P it switches the same way, +0.166584 total
against +0.219457 within Q4. The Median group does not switch in any selected
case, so median movements there are entirely Q3's own — but that is a finding,
not an assumption, and the decomposition is keyed to the group that actually
supplies the value.

### Signed monthly direction reversals

A reversal is an adjacent observed calendar pair where the month-over-month
change in the Median moves one way under the first vector and the other way
under the second. Gap months and observed months the evidence could not score
are excluded, so September to November 2026 stays a two-month change and is
never counted here.

| contrast | reversals | of adjacent pairs | exact-zero pairs |
| --- | ---: | ---: | ---: |
| C − P | **10** | 186 | 0 |
| A − C | **0** | 186 | 0 |
| A − P | **10** | 186 | 0 |

The ten C − P pairs are 2012-08→09, 2013-06→07, 2013-10→11, 2014-03→04,
2014-06→07, 2019-03→04, 2020-02→03, 2023-06→07, 2025-01→02 and 2026-07→08.
A − P reverses on the same ten pairs. **None touches the December 2024 input
exception**; the two adjacent pairs that do — 2024-11→2024-12 and
2024-12→2025-01 — are flagged in the output whether or not they reverse. No
pair has an exactly zero change under either vector, so none had to be
excluded on that ground.

That A − C never reverses while A − P reverses ten times is the expected shape:
A and C differ only in the coverage revision, which is small beside the
correction itself.

A pair whose two months rest on different evidence sources is flagged as such.
A different evidence source is **not** a different methodology: all three
artifact generations compute the same formula on the same 2023 vintage, and the
basis records how the inputs were recovered, not how the number was produced.

### The eight controls

Each of the following was a case where the study accepted something it should
have refused. The table is before and after, at the actual command line, on a
copy of the input inventory; nothing in the checkout is touched.

| control | before `204f7f5` | after |
| --- | --- | --- |
| one series row's `weights_vintage` set to 2024 | exit 0, month still reported `verified` | exit 1, names the row and the year, no output written |
| Slack Plus release declaring `weights_year` 2024 | exit 0, reported as 2024 and `supported` | exit 1, the year is never coerced; the gate applies to every specification |
| duplicate contribution row | exit 0, inversion reported it, direct replay carried the case | exit 1 at read time, before any evidence path is chosen, in both artifact formats |
| staged U-6 of 18.0 against published 8.0 | exit 0, `agrees_with_published: false` yet `supported` | direct replay refused as `contradicted`; the case falls to the contribution path, published slack and P kept |
| U-6 file removed | exit 0, `slack_inputs: []` yet `supported` | explicit `uncorroborated`, `matched_input_replay: false`, Slack Plus observation kept, no substitution of U-3 |
| U-3 files removed | not tested | same logic, no invented reading |
| September 2026 removed from the manifest | exit 0, 17 cases, still printed a result "across 19 reviewed cases" | 17 cases, dated correction and its external evidence claims withheld |
| same-count manifest substitution | refused | refused; the population check is identity, not arithmetic |
| January 2011 artifact removed | **exit 1, uncaught `StudyError`** | exit 0, P preserved, C/A null, slot kept, denominators adjusted |
| 2026-01 release labelled `slack_plus` | exit 0, label ignored, inferred `baseline` | exit 1, the explicit specification is read and the contradiction with the filename refused |

Three positive controls run beside them: an unmutated inventory, which is the
verified study and produces the dated adjudication; a shuffled inventory, where
every reported number is byte-identical and only the shuffled file's own
digest differs; and a well-formed later release, which is studied as a
twentieth case rather than refused, with the dated adjudication withheld
because the population is no longer the reviewed one.

The driver's own exit code proves nothing: each control carries its own verdict
and the harness counts them. At the reviewed head 1 of 14 passes; here 14 of 14.

#### Why 14 of 14 was not enough

A second independent review found that verdict too weak, and reproducing it
confirmed the complaint. The refusal checks above were written as "nonzero exit
**and** no results **and** this phrase in stderr" — which an *uncaught
exception* satisfies, because the traceback carries the message. Six of the
eleven refusals were passing on tracebacks. A stricter driver, supplied with
that review, re-runs the same fourteen mutations with the refusal verdict
tightened — no traceback, no argument-parser error, no file written, inputs
unchanged, and every required fragment of the diagnostic present — and adds
three cases the fourteen never covered. On the reviewed head it scores **9 of
17** with **seven tracebacks and one wrong success**; here it scores **17 of
17 with none**, on both interpreters.

| the three added cases | at `54ca867` | here |
| --- | --- | --- |
| January 2011 artifact present but its Q1 score changed to 99 | **exit 0, four files written, and a note saying no artifact "is present in the snapshot"** | exit 2, naming the period, the path, the digest, `Q1.dmi`, both values and the tolerance; nothing written |
| the November 2024 alternate copied over the root artifact, so two authorities reconcile | exit 1, uncaught `StudyError` | exit 2, the same refusal delivered as a diagnostic |
| January 2026 swapped for November 2025 in the manifest, whose artifact exists | 19 cases, correction withheld — already right | preserved, and now a permanent regression |

The first of those is the substantive finding, not a reporting detail. A record
that is present and disagrees with the published series is **contradictory
evidence**, and saying it is absent is a false statement about a file that is
right there. The study now distinguishes four states where it distinguished
two:

| candidates for an observed month | what happens |
| --- | --- |
| none at all | `artifact_unavailable`: P preserved from the published rows, C, A and every difference null, calendar slot kept, comparable months reduced by one |
| one or more, none reconciling | refused, naming period, path, digest, the worst-disagreeing field and both values |
| exactly one reconciling | used; any alternate is retained as contrary evidence with its digest and its distance from the series |
| more than one reconciling | refused as ambiguous authority, naming the period and both paths — identical bytes do not resolve it |

The third case is not hypothetical: November 2024 is exactly it, and the
alternate that is kept is the artifact carrying the substituted CPI series.

The sixth failure mode was the same in every instance and had one cause: the
command let `StudyError`, `ArtifactError` and `SeriesIdentityError` propagate,
while `SnapshotError` and `VectorError` were already handled. All five are
statements about the *inputs*, so all five now take the same concise-stderr,
exit-2 path. `VALIDATION_ERRORS` names exactly those five; anything outside it
is a fault in this code and still raises with its traceback intact, which a
regression asserts.

Twelve further regressions drive the real command against a disposable copy of
the repository's own inventory, covering the four states above and the six
refusals. Nine of the twelve fail at `54ca867`; the three that pass are the
behaviours this revision had to preserve rather than change.

Both drivers are kept and both are run. The earlier one still reports 14 of 14
with no partial output, so none of its substantive success-path coverage was
lost. Two details of what it prints did change: six refusals now exit 2 rather
than 1, because they take the command's documented validation path instead of
dying, and their diagnostic now reads `✗ StudyError: …` rather than
`research.ce_weight_impact.study.StudyError: …`, because it comes from the
command rather than from a traceback's last line. The message itself is
unchanged, which is why the older driver's substring checks still match it.
That its wording moved at all is the finding: a traceback and a refusal were
indistinguishable to it.

### Verified study, or diagnostic run

A dated correction and the external evidence claims that go with it belong to
the verified study and to no other run. Two gates now decide that.

The **population check** compares this run's cases, by case id and artifact
sha256, against the nineteen the finding was established on. Identity, not
count: a substitution that preserves the count disqualifies the finding as
surely as a removal.

The **snapshot mode** compares the hashed inventory, after the study has read
and hashed all 214 files, against the one digest the verified study ran on. A
changed, added or removed byte makes the run *diagnostic*, and so does a
declared override such as `--allow-mixed-snapshot`. A diagnostic run computes
and reports everything it can from the inputs actually present, says loudly
that it is one, and emits no dated correction text. An altered root does not
inherit the original adjudication, and no recomputation on it restores the
inheritance.

The default mixed-source refusal is unchanged, and it is narrower than
"any disagreement". `coherent_cpi_sources` first keeps only the files that
cover **both** endpoints of the replay window, then compares those against each
other; it stops the command when two of them disagree at either endpoint. A
file that differs at one endpoint but does not span the window is not a
competing vintage for that replay and does not trigger it. December 2024 is
exactly that case: two recorded differences, and no refusal.

## Transition assessment

**Earliest defensible A coverage: January 2011**, with one qualification that
matters more than the date.

A is computable on every one of the 189 observed months, and on every one of
them P is reproduced exactly first. But 174 of those months rest on
*contribution inversion*: implied price relatives recovered from the published
artifacts, not raw CPI vintages re-fetched and re-run. That is strong enough to
measure a weight change — the relatives are exactly determined and
over-identified five ways — and it is **not** strong enough to call a published
figure restated.

**Five populations, five different questions.** Most of the overclaiming in
earlier drafts came from carrying a count from one of these rows into a
sentence about another. Several of them are nested — the 11 with unanimous
slack sit inside the 15 direct replays, which sit inside the 189 observed
months — but these counts answer different questions and are not
interchangeable:

| population | what the records establish |
| --- | --- |
| **189 observed months** | 15 direct price replays and 174 reconstructions from published contributions. The two October gaps stay empty. |
| **the 15 direct replays** | All 15 reproduce the prices. In 11 of them every preserved slack reading agrees. Readings conflict in February, May, July and November 2025. |
| **the 11 with unanimous slack** | December 2024 matches the substituted category. The other ten carry no category assessment. |
| **category, across all 189** | January–November 2024 match the intended series; December 2024 matches All items; the other 177 are unassessed. |
| **the separate PR #50 audit** | 19 cases — five direct and fourteen contribution-based. This is a valid "fourteen", and so is the count of control mutations in the evidence-handling section; neither has anything to do with replay months. |

One crossing of those rows is worth stating outright, because it is easy to
read the other way. The eleven months with a verified category are **all
reached by contribution inversion** — January to November 2024. Of the fifteen
direct replays, fourteen carry no category verdict at all, and the one that
does is December 2024, the substituted month. So the category evidence and the
price-replay evidence do not overlap anywhere except in December:

| basis | intended category | All items | unassessed | total |
| --- | ---: | ---: | ---: | ---: |
| direct replay | 0 | 1 | 14 | 15 |
| contribution inversion | 11 | 0 | 163 | 174 |
| **total** | **11** | **1** | **177** | **189** |

The reassessment forced by the category finding **lowers** the evidential
grade of the fifteen replay months, and raises it for eleven others:

- Of the 15 direct replays, **11** match both prices and slack against
  preserved inputs. Four (2025-02, 2025-05, 2025-07, 2025-11) have a preserved
  labour reading in one file that disagrees with the published slack.
- Of those 15, **one — December 2024 — reproduces only under the substituted
  CPI series**, and this study's replay of it read that series at both
  endpoints. Its arithmetic reproduces exactly and the series it reproduces
  under is not the category the registry intends, so it is a reproduction, not
  a verified input. Which file produced the published figure in the first place
  is not established, here or anywhere in this report.
  Subtracting it from 15 does not leave fourteen validated months. The
  subtraction removes the one month known to carry the wrong category; it says
  nothing about the ten whose category was never assessed at all, and a
  category verdict is only one of the three things a replay would have to
  settle. Of the 15, all 15 reproduce the prices, 11 have preserved slack
  readings that agree, and the category is known for just one of those 11.
  **No month in this study is validated end to end**, and none of these counts
  should be labelled "clean".
- For **January to November 2024** the position improves: those eleven months
  reproduce under the registry's own series to 1.1 × 10⁻¹⁴ points, so their
  implied relatives are now corroborated by an attributed external source,
  which no other inverted month has. They remain inversions, but better
  evidenced ones.

Interruptions to flag: the two reviewed calendar gaps (October 2025, October
2026), which stay empty under any methodology; the December 2024 input
exception, the only one of the 12 assessed months that reproduces under the
substituted series;
and the unresolved provenance of the substitution itself, which this pull
request records rather than repairs.

**Full restatement of the series is not supportable on this evidence.** Not
because A is wrong — on the contrary, A is close to C throughout and both are
defensible corrections of a real double-count — but because restating sixteen
years of published figures would require re-running the chain from raw CPI
vintages for every month, and **this study holds a raw CPI vintage for no month
at all**. What it holds is the snapshot's own preserved inputs, which is a
different thing: a replay from those inputs shows that the published arithmetic
reproduces, not that the prices it was given were the right ones. Nor does
"fifteen replays less December 2024" identify a set of validated months — see
the replay table above, where ten of the eleven slack-corroborated months carry
no category verdict. A restatement built on implied relatives would be a
derived series presented as a recomputed one.

**Why A rather than C, on the evidence here.** A is the only one of the three
whose Food and beverages weight covers what its price relative prices. The
difference it makes is small — the largest A − C Median movement in sixteen
years is 0.0345 points, it changes no ranking in the 19 cases and only 6 in 189
months, and it narrows the Spread in 148 of those months — so adopting it is a
coherence repair, not a change of answer. Its *size* is consistent; its
direction is not, and an earlier draft of this section wrongly said it was:
A raises the Median in 96 of the 189 observed months and lowers it in 93. That is
also the argument against stopping at C: C's numbers are closer to A's than to
P's, and it retains a mismatch that is simple to state and awkward to defend in
public.

**Recommendation for the next decision.** A shorter consistent series with a
disclosed methodological break is the supportable option:

1. Keep P exactly as published, at its original URLs and dates. Nothing is
   withdrawn or rewritten.
2. If A is activated, start it at a reference period the owner chooses and
   publish it as a distinct series, with the break disclosed and dated.
3. Require same-method comparators: a month-over-month or year-over-year change
   must compare A to A, never A to P. Mixing them inside one comparison would
   show a methodology change as an economic one, and the historical table above
   gives the size of that artefact for the selected methodology — up to 0.71
   points on Median (0.712013, May 2020). The 0.75 figure (0.746497, also May
   2020) is C − P, the repair on its own, and belongs only where the repair is
   what is being described. Neither maximum predicts the effect of an actual
   changeover, which depends on when it happens.
4. Retain C as a reconciliation reference. It is the pure correction, with no
   coverage change, and it is what separates "the double-count was fixed" from
   "alcohol was added".
5. Before any restatement is considered, recover and pin the raw CPI vintage for
   each month to be restated. That, not more analysis of the existing
   artifacts, is the missing input.
6. Treat the `CPI_OTHER` mapping in `cpi_levels_2023_2024.json` as a separate
   question from the weight vectors. It is an input defect in one preserved
   file, its measured effect on December 2024 is about +0.017 points on the
   median, and whether to correct the file, the published December figure,
   both or neither is a production decision that does not follow from anything
   here. No such repair is attempted in this pull request.

Draft public correction language, for review only, is in `results.json` under
`pr50_adjudication.proposed_correction`, and two longer drafts — a correction
to the PR #50 Results section and a public-facing DMI notice — are in
[`research/drafts/`](../../research/drafts/). **Neither is to be posted.**
Nothing has been edited, posted or published, P remains the sole operationally
recognized identity, C and A remain inactive and unapproved, and the
publication hold is in force.

## Limitations

- 174 of 189 months rest on implied relatives, not recovered raw vintages.
- 2024-01 to 2024-11 disagree with the one preserved file that covers them, in
  `CPI_OTHER` and no other category, because that file carries All items where
  the registry maps the category to Other goods and services. The eleven
  months reproduce under the registry's series; the file is not corrected here.
- December 2024's published observation rests on the substituted series. The
  effect is quantified under fixed P and reported apart from every weight
  comparison; the observation itself is unchanged.
- 39 of the 48 attributed reference cells rest on the independent reviewer's
  transcription rather than a verbatim re-read, and every row says which it is.
  The packet is external review evidence. It does not reconstruct how the
  project originally retrieved its inputs and it does not recover a missing
  original raw file.
- How the substituted series came to be written into that file is unresolved.
  It is recorded as unresolved and not attributed to any process or person.
- Slack Plus exists for eight months only. No U-6 history was reconstructed.
- The October 2025 and October 2026 gaps are unestimable under every vector.
- The cause analysis of PR #50's description rests on that pull request's own
  committed artifacts and private evidence packet. The script that produced the
  packet's tie-flag column was read from its output, not re-executed.
- A month the evidence cannot score is reported, excluded from every
  aggregate and named in the pairing; it is never bridged silently. No such
  month exists on this snapshot.
- A's expenditure coverage change is measured, and the coverage mismatch it
  removes is documented in the registry rather than inferred here. Whether that
  makes A the right methodology overall is still a judgment this study does not
  make; the owner has made it.
- No alcohol-free CPI Food and beverages index exists in this pipeline, so the
  alternative repair — keeping C's weight and finding a matching price series —
  was not evaluated. It would need an input this snapshot does not contain.

## Reproducing this

```
python -m research.ce_weight_impact \
    --snapshot-root /path/to/a/checkout/of/fc4e39f \
    --out-dir /path/to/a/new/empty/directory
```

Offline, deterministic, no network and no workbook. The focused regressions are
in [`tests/test_ce_weight_impact.py`](../../tests/test_ce_weight_impact.py).
