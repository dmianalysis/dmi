# CE expenditure weights: the accounting defect and the two candidates

## Summary

The expenditure weights every published v0.1.12 release used were built by an
extractor that counted some spending more than once. The stored artifact is
exactly what the committed code produced from the correct source workbook —
nothing was tampered with — but the arithmetic was wrong, and renormalization
hid it.

This document records the defect, the repair, and the two weight candidates the
repair makes it possible to compute. **Neither candidate is active.** The
release path still resolves only the approved legacy artifacts.

## The source

Calendar-year 2023 BLS Consumer Expenditure published table, quintiles of
income before taxes (Table 1101), one worksheet, SHA-256
`ae0b61ad8e61b3b39466dad03d4e62fb39c13b155d9743a9adc1e15a5e791647`. The
workbook itself is not tracked (`data/raw/*.xlsx` is ignored); the cells the
recipe needs are frozen, with attribution, in
[`tests/fixtures/ce_2023_required_cells.json`](../../tests/fixtures/ce_2023_required_cells.json).

Each item's `Share` row gives that item's share of **that quintile's** total
expenditure, in percentage points, rounded by BLS to one decimal place.

## What went wrong

Two defects, which together reproduce the stored artifact to 0.000 percentage
points on all five quintiles.

### 1. Bidirectional substring matching counted parents with their children

The superseded matcher fell back to

```python
if ce_label.lower() in ce_item.lower() or ce_item.lower() in ce_label.lower():
```

so the mapping entry `Food` also claimed `Food at home`, `Food away from home`,
`Other food at home`, `Miscellaneous foods`, `Food prepared by consumer unit on
trips` — and `Fish and seafood`, because *seafood* contains *food*. Every
matched row was summed, so ten child rows piled on top of their parents.

This is the dominant cause: **+15.3 percentage points** on the Q1 food weight.

### 2. The telephone transfer never happened

`registry/policies/ce_weights_policy_v0_1.json` defines `CPI_HOUSING` as
Housing *minus* `Telephone services`, and `CPI_EDU_COMM` as Education *plus*
`Telephone services`. The code performed no subtraction anywhere: it added
Housing in full and also credited telephone to education and communication, so
the amount was counted twice. Worth about −0.4 points on Q1 housing.

### Why nothing failed

Weights are renormalized to sum to one per group, so double counting changes
the *mix* without breaking any sum. The observable symptom was that the
included amounts summed to 123.2, 116.7, 112.6, 107.1 and 99.2 points for
Q1–Q5 — above 100 for four of the five groups — and nothing compared them to
100.

### Two further findings, without computational effect

* The persisted `excluded_share` scalar was `weights_df['excluded_share'].iloc[0]`,
  the first row's value, so it described Q1 alone. Its magnitude also came from
  phantom rows: the label filter covered only `Mean`, `Share` and `SE`, so every
  `RSE` row was treated as an item label and captured the next item's `Share`
  row. `scripts/compute_dmi.py::load_weights` reads only `rows`, so the field
  never reached a calculation.
* `Alcoholic beverages` is top-level spending that the legacy mapping does not
  mention, so it was dropped without being reported. That is a policy gap, not
  a code defect, and it is what candidate A addresses.

## The repair

`dmi_pipeline/agents/ce_weights_builder.py` was rewritten. The new extractor:

* identifies the five income-group columns by the **meaning** of their header
  text, so a reordered table keeps its meaning and a leading
  `All consumer units` column is ignored rather than read as a quintile;
* reads the hierarchy from the **indentation** of the column A cell, which is
  where the BLS table encodes nesting — indent 0 is the
  `Average annual expenditures` total, indent 2 a top-level parent, deeper is
  subordinate detail;
* requires **every** indent-2 item inside the expenditure block to have a
  declared disposition, so new or promoted top-level spending stops the build
  instead of being silently dropped or silently added;
* matches labels **exactly** after case and whitespace normalization, with no
  substring fallback in either direction;
* resolves each required item once, at the correct level, taking the `Share`
  row immediately after that item's own `Mean` row, and never scanning past
  other content to find a `Share` row elsewhere;
* treats `Mean`, `Share`, `SE` and `RSE` as structural rows, never as item
  labels;
* applies **no row-number cap**, so a required item below row 600 is processed;
* rejects a missing cell rather than reading it as zero, and rejects suppressed
  values, text, booleans, out-of-range shares and unexpected precision, naming
  the sheet, row, group and rule;
* proves the budget identities in decimal arithmetic **before** normalizing, and
  refuses to route any other table family, vintage or grouping through these
  rules.

## The accounting identities

For each quintile, in source percentage points:

| symbol | meaning |
| --- | --- |
| `T` | observed sum of the 14 top-level parent shares |
| `X` | `Cash contributions` + `Personal insurance and pensions` |
| `B` | `Alcoholic beverages` |
| `I` | independently summed total of the eight mapped category amounts |

The build fails unless `I_C + X + B == T`, `I_A + X == T` and `I_A − I_C == B`
hold **exactly**. The excluded total is never inferred as `100 − I`.

`T − 100` is reported separately as the rounding residual and is allowed at most
±0.70 point, because each of the 14 parents is independently rounded to 0.1
(14 × 0.05). That tolerance applies to `T` versus 100 and to nothing else. The
parser also asserts that no required share carries more than one decimal place,
so the bound cannot be stretched by a precision change going unnoticed.

Observed for 2023:

| | Q1 | Q2 | Q3 | Q4 | Q5 |
| --- | --- | --- | --- | --- | --- |
| `T` | 100.1 | 99.9 | 100.0 | 100.0 | 99.8 |
| `X` | 4.3 | 8.3 | 11.9 | 16.2 | 21.3 |
| `B` | 0.6 | 0.7 | 0.7 | 0.9 | 0.9 |
| `Telephone services` | 2.4 | 2.4 | 2.2 | 1.9 | 1.3 |
| `I_C` | 95.2 | 90.9 | 87.4 | 82.9 | 77.6 |
| `I_A` | 95.8 | 91.6 | 88.1 | 83.8 | 78.5 |

## The three calculations

| | purpose | authority |
| --- | --- | --- |
| **P · as published** | the weight set every published release used | immutable comparison reference; the only approved identity |
| **C · corrected mapping** | repairs the duplicate counting and performs the telephone transfer, under the existing written recipe | primary technical correction for review. **Inactive.** |
| **A · alcohol-inclusive** | adds `Alcoholic beverages` once to C's food numerator and renormalizes | separate proposed methodology revision, opt-in for analysis. **Inactive.** |

`C − P` measures the implementation error. `A − C` measures the mapping
decision. A is **not** the technical fix.

Both variants are priced with the same combined CPI Food and Beverages index.
Neither is an alcohol-free price index, so C pairs an alcohol-free weight with
an alcohol-inclusive price relative.

The two candidates share one reviewed set of rules and differ only in the food
numerator. Both are defined in
[`registry/artifacts/ce_weight_candidates_v0_2.json`](../../registry/artifacts/ce_weight_candidates_v0_2.json),
with stable mapping identifiers:

* `C` → `ce_table_to_cpi_major_groups_corrected_v0_2`
* `A` → `ce_table_to_cpi_major_groups_alcohol_inclusive_v0_2`

## Building a candidate

There is no default output path, no default workbook, no default candidate and
no download:

```
python -m scripts.test_ce_pipeline \
    --workbook /path/to/cu-income-quintiles-before-taxes-2023.xlsx \
    --candidate C \
    --output-dir /path/outside/the/repository/candidate-C \
    --expect-workbook-sha256 ae0b61ad8e61b3b39466dad03d4e62fb39c13b155d9743a9adc1e15a5e791647
```

The writer refuses any destination that resolves inside `data/`, `deploy/`,
`web/`, `registry/` or `schemas/` — including through a symlink — refuses an
existing output file, and validates both documents before anything reaches
disk. Two clean builds agree once `created_at`, `git_sha` and the workbook path
are isolated.

Each build produces a weights document that validates against the intended
[`schemas/weights.schema.json`](../../schemas/weights.schema.json), with full
provenance and no `excluded_share` scalar, plus a per-quintile ledger validated
against [`schemas/ce_weight_ledger.schema.json`](../../schemas/ce_weight_ledger.schema.json)
recording every source coordinate, disposition, amount, denominator and
reconciliation figure.

## Numerical identity

A weight set's identity is the SHA-256 of its numbers, not of its file bytes:
one line per row, `<group_id>|<category_id>|<float.hex()>`, sorted by
`(group_id, category_id)`, joined with newlines and terminated by one. Duplicate
keys are rejected before hashing. `float.hex()` renders the IEEE-754 double
exactly and identically on every platform, so re-serializing the same numbers
with different JSON formatting is the same identity while changing one bit is
not. The serialized file hash is recorded separately, as provenance.

| weight set | numeric digest |
| --- | --- |
| P (legacy, approved) | `9396c89913bb6a54849bf1e194e3cab699244892ea8532de3784830b25fb8d42` |
| C (candidate) | `9ab2c305e1a0ffb7e27d493260b7c63d72f2f78c0d7829a0cfff3f042344042e` |
| A (candidate) | `ebe856f265430461f6bfce379f6d658eabd18e260be1d0a9f68b71c6bbf31105` |

## The release guard

`registry/policies/approved_weight_identities_v0_1.json` pins the weight sets a
release may use. `scripts/weights_identity.py` enforces it at the operational
boundary — in `scripts/compute_dmi_release.py`, where the weights file for a
requested `weights_year` is resolved, before any output is written. It reads
both files the operational path depends on, the alias the monthly workflow
takes `weights_year` from and the year file the calculator opens, and requires:

* both to exist and to be the same weight set;
* both to declare the vintage being computed;
* that weight set's numeric digest to appear in the committed pin;
* grouping, group ids, category ids and row count to match the approval.

The expected identity is read from the committed policy, never derived from the
documents being checked, and the policy is resolved relative to the code rather
than the working directory. Replacing the alias, the year file, or both together
under an already-published `weights_year` is therefore refused even when every
document is internally valid and every group still sums to one — including a
balanced mutation that a sum check cannot see.

The existing `vintage_change_policy` is unchanged and still gates a *year*
change. This guard covers the case it cannot: a same-year replacement.

Approving C or A is a separate human decision and needs its own entry in that
policy file. Listing their digests under `known_unapproved` records that they
exist and are refused; it does not authorize them.

## Deferred

This change does not reconstruct the 189-month history, restate any published
reading, revise the public ranking text or select an active weight series.
Those are separate reviews. See the PR for the measured impact of each
candidate on the existing releases.
