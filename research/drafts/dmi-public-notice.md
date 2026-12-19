# Draft — public notice: two input issues in the Distributional Misery Index

**Status: not posted.** This is a draft for human review under the publication
hold. No external communication has been made, no published figure has been
changed, and nothing here is authorized for release. Publishing it, and
deciding whether any restatement follows, is a decision for Thomas C. Williams.

---

## Notice

Two separate problems have been found in the inputs to the Distributional
Misery Index. Both affect the numbers the index reports. Neither has yet been
corrected in any published figure, and we are describing them before deciding
what to do, rather than after.

### 1. The 2023 expenditure weights double-counted one category

The DMI weights each quintile's basket using Consumer Expenditure Survey shares
for 2023. The published weight vector overstates the Food and beverages share
because alcoholic beverages were counted twice — once inside the Food and
beverages aggregate and once again as a separate line. The effect is largest
for the lowest quintile, whose basket the published vector puts about 31 % on
Food and beverages where the corrected share is about 16 %.

Correcting the double-count changes the reported index. Over the published
history, the median quintile's DMI moves by up to **0.75 points** in a single
month, and the ranking of the five quintiles by pressure changes in a minority
of months. The direction of the month-to-month change reverses in **10 of 186
adjacent month pairs** — that is, in those months the corrected series moves up
where the published one moved down, or the reverse.

A second, smaller revision to the expenditure coverage has been selected
alongside the correction. Its effect is consistently much smaller: the largest
single-month change it adds is about 0.034 points, and it never reverses a
monthly direction.

### 2. One preserved CPI file carries the wrong series for one category

Separately, one of the preserved consumer price files carries the **All items**
index where the category called "Other goods and services" should be. Both
series are published by the U.S. Bureau of Labor Statistics; they are simply
different series, and the file has one where the registry specifies the other.

This affects a single published month, **December 2024**, whose figure was
computed from that file. Using the intended series would raise the median
quintile's December 2024 reading by about **0.017 points**. For January to
November 2024, which are computed from other files, the intended series is the
one that was used and those months are unaffected.

This is a smaller issue than the first, and it is a different kind of issue: a
wrong input in one file rather than a wrong method. We have not yet determined
how the substitution came about, and we are not speculating about it here.

### What has and has not been done

- Every figure published to date remains exactly as published, at its original
  URLs and dates. Nothing has been withdrawn, edited or recalculated in place.
- Both corrections exist as research only. Neither is active in the production
  pipeline.
- The corrected weight vectors have been independently recomputed against the
  published series for every month of the index's history, and in every case
  the published figures reproduce from their own recorded inputs first. The
  arithmetic behind the published numbers is sound; the question is which
  inputs it was given.

### What has not been decided

**Whether to restate the published series is open, and we do not want to
pretend otherwise.**

Restating sixteen years of figures would require re-running the whole chain
from the original monthly price data. For most of the index's history those
original inputs are not currently recoverable from our own records — the
analysis above works backwards from the published outputs instead, which is
enough to measure what a weight change does but not enough to call a figure
re-computed. Of 189 published months, fourteen can presently be reproduced
end to end from preserved inputs.

The options under consideration are a shorter corrected series published
alongside the original with the break disclosed and dated, or a full
restatement once the original inputs are recovered, or no change. We have not
chosen. We will say which, and why, before anything changes.

In the meantime: if you are comparing DMI values across time, compare figures
computed the same way. A comparison that crosses a methodology change will show
that change as though it were an economic one, and for this correction the size
of that artefact reaches 0.75 points on the median.

### Sources

The expenditure shares come from the Bureau of Labor Statistics Consumer
Expenditure Survey for 2023; the price series from the BLS Consumer Price Index
for All Urban Consumers. The methodology is described in Thomas C. Williams,
*The Distributional Misery Index*, v0.4.6,
<https://zenodo.org/records/21881671>, in particular sections 8.3 and 8.4.

---

## Notes for the reviewer, not for publication

- The 0.75-point figure is the C − P Median maximum, 0.746497 points in
  May 2020. The A − P maximum is 0.712013 points, also May 2020. If the notice
  is about the methodology actually selected, **A − P is the right figure**,
  and the text above uses the rounder C − P number. Decide which.
- "A minority of months" for ranking changes is deliberately vague; the exact
  counts are in the research document and can be substituted.
- The December 2024 figure of about 0.017 points is the median change (Q3). The
  largest quintile change is 0.018033 points, at Q2.
- The claim that 14 of 189 months reproduce end to end counts the fifteen
  direct replays less December 2024, which reproduces from the substituted
  series. Of those fifteen, eleven also have their unemployment input
  corroborated by a preserved reading.
- This notice does not name any individual or process as responsible for
  either defect, and should not be amended to do so without evidence that does
  not currently exist.
- Posting this is an external communication. It is outside the scope of the
  pull request that produced it.
