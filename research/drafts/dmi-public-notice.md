# Draft — public notice: two input issues in the Distributional Misery Index

**Status: not posted.** This is a draft for human review under the publication
hold. No external communication has been made, no published figure has been
changed, and nothing here is authorized for release. Publishing it, and
deciding whether any restatement follows, is a decision for Thomas C. Williams.

---

## Notice

Two separate problems have been found in the inputs to the Distributional
Misery Index: one in the expenditure weights, one in a preserved price file.
Both affect the numbers the index reports. Neither has yet been corrected in
any published figure, and we are describing them before deciding what to do,
rather than after. A third matter — a decision about what the weights should
cover — came to light alongside the first and is described with it, because it
is a choice rather than a defect.

### 1. The 2023 expenditure weights counted some spending twice

The DMI weights each quintile's basket using Consumer Expenditure Survey shares
for 2023. Two faults in how the survey's rows were matched to the index's eight
categories caused some spending to be counted more than once.

**Totals were added together with the items inside them.** The survey reports
spending at several levels of detail: a total for *Food*, and then *Food at
home* and *Food away from home* within it, and smaller lines within those. The
matching rule treated a category name and a row name as the same thing if
either contained the other, so the entry for *Food* claimed the total **and**
each of its component rows, and all of them were added up. Ten child rows were
piled on top of their parents this way. (*Fish and seafood* was swept in too,
because the word "seafood" contains "food".) This is the larger of the two
faults, and it is why the lowest quintile's basket appears to put about **31 %**
on Food and beverages where the corrected share is about **16 %**.

**One item was moved without being taken away.** The index's definition puts
*Telephone services* into Education and communication rather than Housing. The
code added it to Education and communication but never removed it from Housing,
so that spending was counted in both places.

Nothing failed visibly, because the weights are rescaled to sum to one for each
quintile. Double counting changes the *mix* without breaking any total. The
symptom, had anything been checking, was that the amounts being included added
up to more than all of a quintile's spending — 123 % for the lowest quintile.

Correcting these two faults changes the reported index. Over the published
history, the median quintile's DMI moves by up to **0.75 points** in a single
month, the ranking of the five quintiles by pressure changes in **58 of 189
months**, and the direction of the month-to-month change reverses in **10 of
186 adjacent month pairs** — in those months the corrected series moves up
where the published one moved down, or the reverse.

#### A separate decision about what the weights should cover

The repair above does not change *which* spending the index counts, only how
the counting was done. A second and separately chosen change does alter the
coverage: **alcoholic beverages**.

The survey reports alcohol as its own top-level line. The index's existing
definition does not mention it, so it was dropped — silently, and from the
published weights as well as from the repaired ones. That is a gap in the
definition rather than a coding fault, and it matters because all three
versions price Food and beverages with the same Bureau of Labor Statistics
index, which *includes* alcohol. Pairing an alcohol-free share with an
alcohol-inclusive price is a mismatch. The selected version adds the alcohol
spending back once, into Food and beverages, and rescales the eight shares.

That coverage change is small beside the repair: it moves the lowest quintile's
Food and beverages share from about 16.4 % to about 16.9 %, the largest
single-month change it adds is about **0.034 points**, and it never reverses a
monthly direction. It is not, however, uniform in sign: it raises the median
quintile's reading in 96 months and lowers it in 93.

These are two separate things, and this notice keeps them apart: one is the
repair of a defect, the other is a decision about what the index should
measure.

### 2. One preserved CPI file carries the wrong series for one category

Separately, one of the preserved consumer price files carries the **All items**
index where the category called "Other goods and services" should be. Both
series are published by the U.S. Bureau of Labor Statistics; they are simply
different series, and the file has one where the registry specifies the other.

We could check the price category for **12 of the index's 189 published
months** — the months the attributed price reference covers at both ends. The
January to November 2024 figures reproduce using Other goods and services, the
intended series. December 2024 reproduces using All items. With the published
weights held fixed, using the intended series for December would raise the
median quintile's reading by about **0.017 points**; the largest increase for
any one quintile would be about 0.018 points, for the second quintile.

A separate November 2024 working file matches All items and disagrees with the
published figures. We retained it as contrary evidence rather than discarding
it. These comparisons tell us which series reproduce the published figures.
**They cannot identify the original files used to produce them.** The other 177
months remain unassessed for this category.

This is a smaller issue than the first, and it is a different kind of issue: a
wrong input in one file rather than a wrong method. We have not yet determined
how the substitution came about, and we are not speculating about it here.

### What has and has not been done

- Every figure published to date remains exactly as published, at its original
  URLs and dates. Nothing has been withdrawn, edited or recalculated in place.
- The repaired weights, and the version that also changes the alcohol
  coverage, exist as research only. Neither is active in the production
  pipeline. The price-series problem has not been corrected anywhere.
- The corrected weight vectors have been recomputed against the published
  series for every month of the index's history, and in every case the
  published figure is reproduced before any corrected figure is reported. For
  15 of those 189 months the reproduction starts from preserved price files.
  For the other 174 it is arithmetic: the price movements are recovered from
  the published figures themselves and then re-used, which confirms the
  published arithmetic but cannot check the prices it was given, because those
  prices are what was worked backwards from. The arithmetic behind the
  published numbers is sound; which inputs it was given is the open question,
  and for 177 months we have not been able to check.

### What has not been decided

**Whether to restate the published series is open, and we do not want to
pretend otherwise.**

Restating sixteen years of figures would require re-running the whole chain
from the original monthly price data. For most of the index's history those
original inputs are not currently recoverable from our own records — the
analysis above works backwards from the published outputs instead, which is
enough to measure what a weight change does but not enough to call a figure
re-computed. Of 189 published months, **15** can be recomputed from preserved
price inputs rather than worked backwards. Of those 15, **11** also have a
preserved unemployment reading that agrees with the published one; four
(February, May, July and November 2025) have conflicting readings on file. One
of the 11, December 2024, is the month affected by the price-series problem
described above. For the remaining ten we have no evidence either way about
the price category, because the reference we checked covers only 2023 and
2024.

The options under consideration are a shorter corrected series published
alongside the original with the break disclosed and dated, or a full
restatement once the original inputs are recovered, or no change. We have not
chosen. We will say which, and why, before anything changes.

In the meantime: if you are comparing DMI values across time, compare figures
computed the same way. A comparison that crosses a methodology change will show
that change as though it were an economic one. For the version that has been
selected, the largest such artefact on the median quintile is about **0.71
points** — the difference between the two methods in the same month, not a
month-to-month movement and not a forecast of what any actual changeover would
show. That depends on when a changeover happens.

### Sources

The expenditure shares come from the U.S. Bureau of Labor Statistics Consumer
Expenditure Survey for 2023, Table 1101, *Quintiles of income before taxes*.
The price series are the BLS Consumer Price Index for All Urban Consumers
(CPI-U), unadjusted U.S. city average: *All items* (`CUUR0000SA0`) and *Other
goods and services* (`CUUR0000SAG`), read from the monthly news releases. The
methodology is described in Thomas C. Williams, *The Distributional Misery
Index*, v0.4.6, <https://zenodo.org/records/21881671>, in particular sections
8.3 and 8.4.

---

## Notes for the reviewer, not for publication

- **Resolved.** The notice now uses each figure where it belongs. The repair
  on its own, C − P, has a Median maximum of 0.746497 points, quoted as 0.75
  where the text describes correcting the two faults. The selected methodology,
  A − P, has a maximum of 0.712013 points, quoted as 0.71 in the guidance about
  comparing across a changeover, which is the number a reader of a future
  transition would need. A − C, the coverage change alone, is 0.034484. All
  three maxima fall in May 2020, and the A − P difference is signed negative.
  None of them is a month-to-month change or a prediction of an actual break.
- The ranking-change counts are now stated: 58 of 189 months for C − P, 60 for
  A − P and 6 for A − C. The earlier "a minority of months" is gone.
- The December 2024 figure of about 0.017 points is the median change (Q3). The
  largest quintile change is 0.018033 points, at Q2.
- The earlier phrasing, "14 clean end-to-end replays", has been retired. It
  subtracted December 2024 from the fifteen direct replays as though the other
  fourteen were fully validated, which conflates two separate judgments: 15
  months reproduce from preserved prices, 11 of those have unanimous preserved
  slack evidence (December 2024 among them), and only 12 months in the whole
  history have both category endpoints covered by the attributed reference at
  all. A missing category verdict is an evidence gap, not a failed check.
- **Resolved.** The notice no longer says which files the published figures
  "were computed from". A reproduction tells us which series reproduces a
  figure; it cannot tell us which file was originally read, because more than
  one file can carry the same levels and the production lineage is not
  established for any month. The January–November 2024 sentence now says the
  figures *reproduce using* the intended series, which is what was tested.
- **Resolved.** The notice no longer calls the whole-history recomputation
  "independent". For 15 of 189 months it starts from preserved price files;
  for the other 174 the price movements are recovered from the published
  figures and then re-used, so that check confirms the arithmetic and cannot
  check the inputs. The two are now described separately, with the counts.
- This notice does not name any individual or process as responsible for
  either defect, and should not be amended to do so without evidence that does
  not currently exist.
- Posting this is an external communication. It is outside the scope of the
  pull request that produced it.
