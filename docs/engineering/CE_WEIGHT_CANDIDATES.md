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

These hold exactly, at source precision, with no tolerance. The only tolerance
anywhere is the ±0.70 point bound on the parent total `T` against 100, which
exists because the published shares carry one decimal place.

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
    --output-dir /path/outside/the/repository/candidate-C
```

### The source is pinned, not requested

The workbook's bytes must hash to
`ae0b61ad8e61b3b39466dad03d4e62fb39c13b155d9743a9adc1e15a5e791647`, the digest
the reviewed rules were written against. That is enforced by default;
`--expect-workbook-sha256` adds a further check and cannot relax it. The title
must be the reviewed table title and must name the declared period, so a table
of another year under the same heading is refused rather than relabelled. The
file is read once and both worksheet views are parsed from that one byte
snapshot, so the digest, the values and the indentation always describe the same
input.

The offline tests parse generated and deliberately corrupted workbooks through
the real parser by passing `source_trust="test-only-unverified"`. Such a build
is stamped as test-only in both documents and is not a candidate export; the
command line offers no way to ask for it.

### The candidate label is bound to its reviewed recipe

`common_rules.reviewed_variants` is the authority for what `C` and `A` mean. A
build resolves a label there, not in `variants`, and refuses to proceed when the
two disagree on the mapping identifier, the food numerator, the canonical digest
of the shared rules or the artifact version. Changing any recipe, transfer or
reconciliation rule therefore invalidates every candidate label until the change
is reviewed and re-pinned. There is deliberately no option to supply another
rules file: a build is not entitled to redefine what `C` means.

### The output is a complete pair or nothing

The destination directory must not already exist. Both documents are written
into a private staging directory on the same filesystem, re-read from those
bytes, validated again as a serialized pair, and only then moved into place in
one rename. A failure anywhere — including a short write — leaves no
destination and touches nothing outside the staging directory. Any path
resolving inside `data/`, `deploy/`, `web/`, `registry/` or `schemas/` is
refused, including through a symlink. Two clean builds agree once `created_at`,
`git_sha` and the workbook path are isolated.

### Internal validation and source verification are different checks

**Internal validation** (`validate_candidate_documents`) proves a pair is
coherent. Schema validation shows each document is shaped correctly; the
cross-document pass adds what a schema cannot see — that one document belongs to
a different build than the other, that a weight was edited, or that a
reconciliation total no longer follows from the cells. It checks that the
candidate, mapping, rules digest, run identity, vintage and source agree across
both documents; that the declared numerical identity is the digest of the rows
present; that the key set is exactly the reviewed 5 x 8; and that every group's
arithmetic follows from the ledger's own source cells.

The expected group and category sets come from the reviewed contract, never from
the pair being inspected. Inferring them from the documents would make a pair
that consistently dropped or renamed a group self-consistent, and so acceptable.

It also enforces everything else it can establish without the workbook, and
that is more than it first appears. The declared candidate resolves to a
reviewed mapping and a reviewed food rule; the artifact version, policy
revision, calculation revision, builder revision, rules fingerprint, year,
grouping and table are compared against the trusted definition; and — most of
the work — the entire calculation is **recomputed from the cells the ledger
itself states**, through the same `build_candidate_weights` the build uses. A
relabelled candidate, a swapped amount, a swapped source share, a re-labelled
exclusion, a false rules fingerprint and a `pinned` claim recording the wrong
checksum are all contradictions in the document, and all are refused here.

An earlier revision of this document claimed internal validation could not see
those. That was too generous to the mutations: it reads the ledger's own
numbers, but the reviewed recipe is enough to say what those numbers should be.

**What internal validation genuinely cannot do** is authenticate the bytes. If
the cells and every figure derived from them move together — a different
workbook parsed end to end — the pair is coherent and recomputes correctly, and
only the bytes can show it is not the reviewed source. A `pinned` claim whose
recorded checksum *matches* the reviewed digest is a consistency check, not
authentication; only the writer, which holds the bytes, can establish that they
hash to it.

**Source verification** (`verify_candidate_against_source`) answers the other
question: does this candidate follow from the reviewed source and the reviewed
recipe? It needs evidence the documents do not contain, so the ledger carries
the exact bytes that were hashed and parsed. At the export boundary those bytes
are re-hashed, re-parsed through the same parser, and the entire calculation is
rebuilt from the result using the definitions read from the checkout. The
supplied object, both in-memory documents and the actual serialized pair are
then compared against that reconstruction — every group, every category,
including the ones nothing was expected to touch.

A frozen dataclass still holds mutable dictionaries, and a caller can build a
replacement instance, so `source_trust` and `workbook_sha256` are treated as
claims and checked against the bytes. A candidate carrying no bytes is refused:
absent evidence is never a pass. A real export must complete both checks.

A correct sum is never accepted as evidence. Swapping two categories, or two
parent shares, leaves every total intact; only a comparison against
independently derived amounts sees it.

### Where authority comes from

The reviewed workbook pin, mapping, recipe, group and category sets, schemas
and protected paths are resolved from the checkout **the running code belongs
to**, derived from the module's own location. A caller-supplied `repo_root` is
descriptive — it says where an operation is working — and never selects the
definitions.

That distinction is not academic. When the artifact was read from the caller's
root, copying the definitions elsewhere and changing one field,
`applies_to.workbook_sha256`, made a substituted workbook its own authority: a
different workbook was parsed, both documents were labelled `pinned`, and the
pair was accepted. A caller that can choose the definitions can define its own
source as trusted.

Because the root follows the code, a legitimate worktree or
forward-compatibility copy works unchanged, and nothing depends on the current
directory, an environment variable, a user-specific path, a Git invocation or
the network. The code additionally holds the reviewed workbook digest and a
canonical digest of the *whole* definition, so a substituted or edited artifact
in the checkout itself fails closed. `rules_fingerprint` covers only
`common_rules` minus the reviewed variants, so it cannot see a changed workbook
pin — hence the second, wider digest.

Protected paths are checked against the running code's checkout as well as the
supplied root, so an alternate root cannot authorize a write into the real
checkout. `data` is protected whole rather than by its known children, which had
left `data/<anything-else>` writable.

The parser is covered by the same rule, which it was not at first. Two channels
still let a caller choose the definitions for a *pinned* parse:

* the default was `load_candidates_artifact(DEFAULT_CANDIDATES_PATH)` on a
  **relative** path, resolved against the current working directory, so running
  from a directory that happened to contain
  `registry/artifacts/ce_weight_candidates_v0_2.json` made that file the
  authority;
* a supplied `candidates=` dictionary was taken at face value.

Either way a workbook that is not the reviewed one was parsed and the resulting
ledger was labelled `pinned`. `extract_ce_ledger` now resolves its definitions
through `reviewed_contract()`, compares any supplied dictionary against the
complete reviewed definition — the workbook pin included — and refuses a
conflict before returning a ledger. The pin it compares against is the module
constant, so no dictionary reachable from a caller can move it. The
`candidates_path` parameter is gone from both `extract_ce_ledger` and
`build_candidate_weights`: a path is not an authority channel, and nothing
passed one.

Explicit `test-only-unverified` parsing is unaffected, which is what keeps the
offline tests able to generate and deliberately corrupt workbooks. A pinned
request is never silently downgraded to it; it fails, and says what it expected.

### Provenance is derived, not asserted

`source_release_id` follows from the verified year and table
(`BLS_CE_2023_TABLE_1101`); `policy_revision` and the artifact version follow
from the reviewed definitions (`0.3.0`); `calculation_revision` and
`builder_revision` are properties of this code. The command line and the library
take all of them from one helper, and a contradictory claim is refused rather
than written or silently corrected. Only `build_run_id`, `created_at` and
`git_sha` remain the caller's.

`policy_revision` here is the revision of the *candidate* rules. It is
deliberately unrelated to the operational approval policy version in
`registry/policies/approved_weight_identities_v0_1.json`; a candidate export
does not touch that policy.

Three further fields are fixed by the definition or by this code rather than by
a build, and were previously written without being compared with anything:
`source_dataset_id` (`BLS_CE_TABLES`, from the reviewed definition),
`numeric_digest_algorithm` (`sha256/group|category|float.hex`, which is how the
digest is actually computed) and the ledger's `ledger_version` (`0.2.0`, the
document format — deliberately distinct from the candidate artifact version
`0.3.0`, since the shape of the document and the reviewed rules move
independently). A construction fault that rewrote one of them after the figures
were computed travelled all the way to disk. They are now part of the trusted
expectations, so they are checked in standalone validation, on the in-memory
pair before staging, and again on the parsed staged pair before the rename. The
digest computation itself is unchanged, and no version was bumped.

### The raw arrays are checked before anything projects them

Everything downstream keys items by label and shares by group id. A dictionary
comprehension is therefore the last moment at which a renamed item, an extra
parent, a sixth share or a missing nested item is still visible, and five
mutations survived precisely because the checks ran after it:

| mutation | why projection hid it |
| --- | --- |
| `Cash contributions` renamed to `Unreviewed expense` | the set of labels was still complete and every figure still reconciled |
| a fifteenth, zero-valued top-level item | it changed no total |
| the Q1 and Q5 headers exchanged | the set of headers was unchanged; only each header's own meaning moved |
| `Share` placed on the `Mean` row | no row relationship was enforced |
| a `Q6` share on an excluded item | the group loop never looked it up |
| `Telephone services` removed | the transfer dereferenced it and raised a bare `KeyError` |

`_ledger_structure_problems` now compares the raw `groups` and `items` arrays
against the reviewed item and group definitions before any of that: exactly the
fourteen reviewed top-level items and the one required nested item, each
appearing once, with the reviewed disposition, nesting and indentation; each
`Q1`–`Q5` header normalized by the parser's own normalization and matched
against *its own* reviewed meaning, so exchanging two of them fails while a
legitimate column reordering stays valid; the reviewed row relationships, which
are relationships rather than workbook row numbers — the label precedes `Mean`,
with any gap allowed, and `Share` immediately follows `Mean`; and exactly the
five reviewed group ids on every item's shares, excluded items included.

The telephone transfer also checks for its item before dereferencing it and
raises a `CandidateError` naming the item, the parent it belongs under and the
category it is credited to. Substituting zero or skipping the transfer would
change the arithmetic silently, so neither is acceptable.

None of these checks needs the workbook bytes, and none depends on array order.

### What the writer requires

A real export must satisfy, in order: the rules fingerprint recomputed from the
reviewed rules; the reviewed artifact version; the requested label resolved
against the reviewed variants; the source bytes present and hashing to what the
ledger claims; the reviewed workbook digest when the trust level is `pinned`;
a re-parse of those bytes agreeing with the ledger on every coordinate,
disposition and cell; the reviewed group and category sets; a rebuilt
calculation agreeing on every amount, denominator, weight, reconciliation figure
and the numerical digest; and `I_A - I_C = B` for every group, which no single
candidate can establish alone. The output filename comes from the verified
identity, so a relabelled object cannot choose its own name.

Key sets are compared in both directions. Iterating only over the derived keys
silently discarded anything extra a caller supplied — a `Q6` denominator or a
`CPI_X` amount was simply never looked at, and the export succeeded without it.

Both documents are then checked in memory *and* re-read from the staged bytes,
each time against the verified calculation and against a ledger reparsed from
the verified source. The second comparison is what catches a construction fault
introduced after verification: an altered `share_row` leaves the arithmetic
reconciling and the document round-tripping perfectly, so only the reparsed
source disagrees with it.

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

* both to exist, to be valid UTF-8 JSON objects, and each to be read and parsed
  exactly once;
* both to carry the same `numeric_digest` as each other;
* both to carry the same `canonical_digest` as each other, so an alias that
  misdescribes itself is refused even when the numbers agree;
* the year file to declare the vintage being computed;
* that `numeric_digest` to appear in the committed pin, and the
  `canonical_digest` to match that same record;
* for both documents: `weights_year`, `grouping`, `row_count`, `group_ids`,
  `category_ids`, `metadata.source_checksum` and `metadata.source_file` to equal
  the approval, and neither to declare any key in
  `metadata_must_not_declare`;
* the reviewed mapping artifact and the CE weights policy artifact named by the
  approval to hash to the pinned values.

### Two digests, and why the second one matters

The `numeric_digest` covers the numbers alone, so reformatting a file is still
the same weight set and changing one bit is not. The `canonical_digest` covers
the *whole document*, serialized with sorted keys and no insignificant
whitespace: the declared `weights_year`, the `grouping`, the recorded source and
the metadata are all bound. Approving a digest is approving a described
artifact, not forty anonymous floats.

Without the second digest, the same forty approved numbers passed while the
document misdescribed itself — relabelled as a later vintage, carrying an
all-zero source checksum, or declaring candidate metadata. None of those changes
a weight, and all of them are now refused, each by the specific rule it breaks.

An approval record missing any required field, or sharing an `approval_id` or
`canonical_digest` with another, is refused as ambiguous rather than
interpreted. `numeric_digest` may repeat across records, because the same
numbers can be approved for more than one document; the canonical digest tells
those apart.

### The verified rows are used once

The guard returns the rows it verified, and `compute_dmi_release` computes from
that snapshot. It does not reopen the file. Re-reading would reopen the gap the
guard closes: anything substituted between the check and the read would be used,
and the approval printed in the log would describe weights that were never used.
Both specifications take the same path.

The expected identity is read from the committed policy, never derived from the
documents being checked, and the policy is resolved relative to the code rather
than the working directory. Replacing the alias, the year file, or both together
under an already-published `weights_year` is therefore refused even when every
document is internally valid and every group still sums to one — including a
balanced mutation that a sum check cannot see.

### This is not the vintage policy

`vintage_change_policy` in
[`registry/policies/ce_weights_policy_v0_1.json`](../../registry/policies/ce_weights_policy_v0_1.json)
reacts to `on_weights_year_change`: it gates a change of *year*. It does not
react to a change of numbers within a year, and a weights correction is exactly
that — so a same-year replacement passes it untouched. The approval guard is a
separate and independent gate keyed on the identity of the weights themselves.
Neither substitutes for the other: a same-year replacement is refused only by
the guard, and a vintage change is refused by both.

Approving C or A is a separate human decision and needs its own entry in that
policy file. Listing their digests under `known_unapproved` records that they
exist and are refused; it does not authorize them.

## Deferred

This change does not reconstruct the 189-month history, restate any published
reading, revise the public ranking text or select an active weight series.
Those are separate reviews. See the PR for the measured impact of each
candidate on the existing releases.
