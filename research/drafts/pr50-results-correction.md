# Draft — correction to the Results section of dmianalysis/dmi#50

**Status: not posted.** PR #50 is merged and is left intact and unedited. This
is a dated, proposed replacement for its Results prose, for human review.

- Pull request: [dmianalysis/dmi#50](https://github.com/dmianalysis/dmi/pull/50), merged as `fc4e39f5d1c913f5ed51844492c13d7abb7f975a`
- Head reviewed: `becf094ccfc3b318f24ad166c8f326ee3d020799`
- Description sha256 at review: `012cfe89e45fdcdefefe31f092fbda53673fac209da5a36b9b44fdd79957c6de`
- Evidence: [`research/results/2026-12-19-fc4e39f/results.json`](../results/2026-12-19-fc4e39f/results.json), key `pr50_adjudication`
- Date of this draft: 2026-12-19

## What is wrong

Three statements in the Results section are not supported by the pull
request's own analysis. In each case the committed artifacts carry the correct
numbers, so these are misstatements in the prose rather than calculation
errors — no recomputation was needed to find them, only a reading of what the
pull request itself produced.

### 1. Ordering

**As published:** the correction changes no group ordering.

**What the evidence shows:** the full five-group ranking changes in **14 of the
19 cases**, and the most-pressured group changes in **6**. PR #50's own
`impact_by_case.csv` records exactly this, with `ordering_changes_C` true in 14
rows and `max_group_flips_C` true in 6. The description states the opposite of
its own analysis.

**What is true:** no Tilt sign changes in any of the 19 cases. That is the part
of the statement the evidence supports, and it is worth keeping.

### 2. The 0.0372 figure

**As published:** attached to the word "median".

**What the evidence shows:** 0.037165 is the largest absolute **Tilt** movement
under C − P, in January 2026. The largest **Median** movement under C − P in
the 19 cases is **0.229040 points**, in September 2026, identical under both
specifications. The figure is right; the metric label is wrong.

### 3. The September 2026 tie

**As published:** a two-decimal tie at the top under all three vectors.

**What the evidence shows:** under the published display rule — render each
value at two decimals and compare, which is `toFixed(2)` in the dashboard and
`number_format_i18n($value, 2)` in the plugins — September 2026 renders 8.13
and 8.12 under A, which is not a tie. The genuine two-decimal ties at the top
are in **August 2026**, under C and under A, and the packet's
`two_decimal_tie_at_top_*` column misses them because it was computed by
rounding the *margin* to two decimals rather than by rendering each value and
comparing. Neither rule supports extending any tie to P.

## Proposed replacement text

> Across the 19 reviewed cases, the 2023 CE weight correction (C) moves the DMI
> Median by at most 0.229040 points against the published vector P, in
> September 2026, identically under the baseline and Slack Plus
> specifications. The full five-group ranking changes in 14 of the 19 cases and
> the most-pressured group changes in 6; no case changes the sign of the
> income-pressure Tilt. The largest absolute Tilt movement is 0.037165 points,
> in January 2026. Under the published two-decimal display rule the top two
> groups render identically in August 2026 under C and under A; they do not do
> so in September 2026 under any vector, and no vector produces a three-way
> tie.
>
> The selected successor methodology (A) adds a separately selected coverage
> revision on top of C. Its movement against P is smaller than C's on Median
> (0.217280 points, September 2026) and its largest movement against C is
> 0.011760 points. A remains inactive and unapproved for production.

## Scope of this correction

This corrects prose about the 19 manifest cases. It does not restate any
published DMI observation, does not activate C or A, and does not bear on the
separate CPI input-category question described in the companion draft. The
merged pull request's commits, artifacts and evidence packet are unchanged.

## Caveat on the population

This finding was established on a specific population: the nineteen cases
listed in `pr50_adjudication.population_check`, identified by case id and
artifact sha256. The study withholds this correction text entirely on any run
whose population differs, by substitution as well as by removal, and on any
diagnostic run. If the figures above are ever re-derived, check that gate
first.
