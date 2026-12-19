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

**What the evidence shows:** the display rule renders each value at two
decimals and compares the two strings — `toFixed(2)` in the dashboard and
`number_format_i18n($value, 2)` in the plugins. Applied that way, and reading
the unrounded scores rather than a rounded margin:

| month and specification | P, Q4 / Q5 | C, Q4 / Q5 | A, Q4 / Q5 |
|---|---|---|---|
| August 2026, baseline | 7.51 / 7.54 | **7.64 / 7.64** | **7.63 / 7.63** |
| August 2026, Slack Plus | 11.11 / 11.14 | **11.24 / 11.24** | **11.23 / 11.23** |
| September 2026, baseline | 7.91 / 7.96 | **8.14 / 8.14** | 8.13 / 8.12 |
| September 2026, Slack Plus | 11.31 / 11.36 | **11.54 / 11.54** | 11.53 / 11.52 |

So September 2026 **does** tie at the top — under **C only**. August 2026 ties
under **C and A**. Neither month ties under P, and no vector produces a
three-way tie. Both specifications agree in every case, because Slack Plus adds
the same national constant to all five groups.

The two margins that decide September are 0.000981 points under C and 0.002080
under A, and the difference between them is the whole finding: rounding either
margin to two decimals gives 0.00 and would call both a tie. A rounded margin
cannot establish a display tie — only rendering each value separately can. The
packet's `two_decimal_tie_at_top_*` column was computed the first way, which is
why it both missed August entirely and misreported September.

An earlier draft of this correction said September ties under no vector. That
was wrong in the same direction as the original: it also relied on reading A
alone. The generated `pr50_adjudication.proposed_correction` has been correct
throughout, and the replacement text below now matches it.

## Proposed replacement text

> Across 19 reviewed cases — five direct replays of published releases and
> fourteen contribution-based sensitivity cases — the 2023 CE weight correction
> (C) moves the DMI Median by at most 0.229040 points against the published
> vector P, in September 2026, identically under the baseline and Slack Plus
> specifications. The full five-group ranking changes in 14 of the 19 cases,
> spanning seven distinct months from March to September 2026, and the
> most-pressured group changes from Q5 to Q4 in May, August and September 2026
> — six cases. No case changes the sign of the income-pressure Tilt. The
> largest absolute Tilt movement is 0.037165 points, in January 2026.
>
> Under the published two-decimal display rule, applied by rendering each value
> and comparing, the top two groups render identically in **August 2026 under C
> and under A**, and in **September 2026 under C alone**. They do not render
> identically under P in either month, and no vector produces a three-way tie.
>
> The selected successor methodology (A) adds a separately selected coverage
> revision on top of C. Its movement against P is smaller than C's on Median
> (0.217280 points, September 2026) and its largest movement against C is
> 0.011760 points, in September 2026. A changes no ranking at all within these
> 19 cases. A remains inactive and unapproved for production.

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
