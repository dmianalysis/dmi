# Engineering standard: historical integrity, current-state reconciliation, forward compatibility

**Status:** permanent. Enforced by
`tests/test_forward_compatibility.py` and by the mandatory
`Forward compatibility — simulated future releases` step in
`.github/workflows/pr_ci.yml`.

The DMI publishes a new reference period every month. Almost everything
this repository asserts is therefore an assertion about a moving object,
and three consecutive repairs were needed because tests had quietly
stopped allowing for that:

| PR | What had been pinned | What moved |
| --- | --- | --- |
| #44 | that `releases.json` declares the writer's current schema version | the writer advanced to 3.1.0 and the backward-compatibility assertions became tautologies |
| #46 | that a calendar month absent from the series is a defect | October 2026 became a reviewed, approved absence |
| #47 | `940` observations, `188` months, `last_updated == "2026-12-16"`, "November 2026 is the isolated observation", "October 2025 is unclassified", `periods[0]` | January 2026 was restored, and then a simulated December release, a simulated second registry entry, and a simulated reviewed entry for the month that came next each broke the repairs themselves |

None of those was a methodological error. In every case the data were
right and a test had written down a fact that was only true in one
month. This standard exists so that the fourth one fails in CI instead of
in review.

---

## The three obligations

Every assertion in this repository belongs to exactly one of three
categories. Knowing which one you are writing is most of the work.

### Historical integrity

*A value that has been published never changes.*

Published observations, release artifacts, release notes, publication
dates and manifest entries are a public record. They are asserted
against **frozen fixtures** or against the committed artifacts
themselves, exactly, and those assertions must never be relaxed to
accommodate a change in the data. If such a test fails, the data are
wrong, not the test.

`tests/test_published_values_reproduce.py` recomputes every release
whose raw inputs are committed and compares to within a few ulps; it is
the strongest statement of this obligation and nothing here weakens it.
`tests/fixtures/pre_repair_tree` and the frozen 3.0.0 manifests are its
other form: real documents, taken verbatim from a named commit, never
regenerated.

`TestPublishedHistoryIsImmutable` in
`tests/test_forward_compatibility.py` compares every observation in that
frozen tree to the live series and requires them to be identical.
`TestEveryAssertionReadsTheRightTree` keeps that comparison honest in
both directions: `ROOT` is the tree the tests are running in, `CHECKOUT`
is the committed repository, and an assertion about committed content
that reads `ROOT` passes in a checkout and fails in a synthetic tree.
Three tests in that module made exactly that mistake, each caught by a
scenario rather than by a test, which is why the distinction is now
checked rather than remembered. It
exists because the `altered-historical-observation` negative control
below was the one control nothing caught: reconciliation deliberately
permits months that predate the release manifest — requiring a manifest
entry for every calendar month is precisely what PR #46 had to undo — so
until this test was added, a pre-manifest observation could be edited
and no test in the repository would notice. The series grows; it does
not change.

### Current-state reconciliation

*The published documents agree with each other, now.*

`scripts/reconcile_timeseries.py` compares the published time series,
the release manifest, the baseline release artifacts, the health
manifest and the reviewed unavailable-period registry, and reports any
discrepancy without repairing anything. It runs in PR CI, in deployment
verification, and inside release finalization.

This obligation is about the state as it stands. It says nothing about
whether the *tests* will still be right next month.

### Forward compatibility

*The suite still agrees with the published state after the calendar
moves.*

This is the obligation this document adds. A test satisfies it when
publishing the next release, approving the next month as unavailable, or
adding a second registry entry does not turn it red for a reason that
has nothing to do with correctness.

It is enforced by running the repository's own tests against published
states it has not reached yet.

---

## The runner

```
python -m scripts.verify_forward_compatibility
```

Useful flags:

| Flag | Effect |
| --- | --- |
| `--list` | print the scenarios and the negative controls; build nothing |
| `--scenario G` | one scenario (repeatable); negative controls off unless asked for |
| `--negative-controls` | also run the deliberate-failure controls |
| `--jobs N` | scenarios in parallel; default `min(4, CPUs)` |
| `--workspace DIR` | build in `DIR` and keep the trees, to inspect a failure |
| `--json PATH` | write the whole result as JSON |

For each scenario it copies the checkout into a temporary directory,
publishes synthetic future releases and reviewed unavailable periods into
the copy through `scripts/synthetic_release.py`, rebuilds `deploy/`
through the repository's own builder, makes a set of scenario-specific
checks, and then runs **the whole test suite** inside the copy.

### Scenarios

| Key | Scenario | What it establishes |
| --- | --- | --- |
| A | Pending reviewed unavailability | a pending run of at least two consecutive reviewed months immediately after the latest release, crossing a year boundary, counting any the base already held; the first eligible period derived three ways and agreeing; the pending state verified in full — dashboard freshness for the **whole run in one evaluation**, latest release unmoved, no observation for any month of it, clean reconciliation; then that month published and its comparison checked completely |
| B | Current published state | the starting point is valid and reconciled, and sets the skip baseline |
| C | Next consecutive monthly release | one legitimate publication: five observations, manifest, health metadata, deployment tree, chart |
| D | Multiple consecutive releases | four consecutive observations end the series, so a trend refused for want of a window becomes available, with the unchanged arithmetic |
| E | Calendar-year rollover | a December and the January after it, published consecutively and compared month over month |
| F | Registry expansion | several valid reviewed entries, written **out of order**, so nothing depends on the registry's size or the order of its array |
| G | Nonconsecutive publication | a release published across documented unavailable months: the gap derived from the calendar and from the whole registry rather than from the months the scenario itself approved, so an entry an eligible month had separated from the latest release is covered too; calendar positions kept, no interpolation, no bridging, isolated observations visible, comparison reference correct |
| H | Combined evolution | a release, registry growth and a calendar transition together |
| I | Supported schema compatibility | the accepted `releases.schema.json` versions, against the frozen 3.0.0 fixtures; no future version is invented |

Every month in every scenario is **derived from the tree in front of
it** — `scripts.unavailable_periods.next_eligible_period` for the next
publishable period, calendar arithmetic for the rest. Nothing is
anchored to November 2026, to 945 observations, or to a registry of one.

### A scenario must hold on a base it did not start from

The runner builds all nine from the same checkout, so passing one never
makes its result another's starting point. That leaves a gap the runner
cannot see by itself: a builder may hold on today's state and fail on
next year's, which is the very failure it exists to catch, one level up.

Two reviews found eight such failures. Scenario A approved zero months
whenever the next eligible period was already in a later year, and
reported a year transition it had not caused. D asserted that the trend
window was *already* incomplete, which is a statement about the base. E
expected a month-over-month comparison from a January whose December was
reviewed, where nonconsecutive is the correct answer. G took its
expected gap from the months it had itself approved, so a month already
pending on the base made it call a correct release wrong. G was wrong a
second way for the same reason: where the base reviewed a month that an
*eligible* month separated from the latest release — November latest
with January reviewed — the pending run began empty, and approving
December joined January on, so the run was three months where the
scenario expected the two it had written. Coverage is now derived from
the complete registry restricted to the actual calendar gap, and
contiguity is asserted against the calendar.

`TestEveryScenarioHoldsOnAnAdvancedBase` closes it: every builder
against every one of six derived bases — a December latest release,
four consecutive months, one reviewed month pending, two reviewed months
pending, a classified historical gap, and a reviewed month that an
eligible month separates from the latest release. Fifty-four cases,
about twenty-five seconds, no date named anywhere (`test_no_base_names_a_date` enforces
that), and no recursion: they exercise the *builders*, never the runner.

They run in the ordinary suite and are skipped inside a scenario tree,
where deriving bases on top of an advanced base would be nine times the
work for nothing. That is sound because scenario B — the skip baseline —
skips them too, so every scenario's count still matches and nothing has
quietly stopped running.

#### A derivation must advance, not agree

A derivation that returns the tree it was handed is worse than useless:
its forty-five cases keep passing while every assertion they make is
about the checkout rather than about an advanced state, and
`test_each_base_differs_from_the_checkout` fails without saying why.
That is not hypothetical — both publishing derivations were `while`
loops over a condition, so on a checkout whose latest release was
already a December, or whose last four months were already consecutive,
they published nothing at all.

Each derivation therefore **publishes or reviews at least once**, then
establishes what it was asked for, with a bound taken from the tree and
the next eligible month chosen by the production helper, and asserts its
own target property before returning.
`TestADerivationAdvancesEvenWhereItsPropertyHolds` starts each one from
a tree where its property already holds and requires the state to change
anyway.

The historical derivation needs a second path. It rehearses the shape
the registry takes once an interior month is classified, and it finds
that month by derivation: the only one the series is missing that the
registry does not list. Once that decision is actually taken there is no
such month, and the derivation used to raise `SkipTest` — taking all
nine of its builder cases with it, silently, on the day the registry
grew. So where the checkout still has an unclassified gap, classifying
it remains the rehearsal; where it has none, the same shape is built in
the synthetic future instead — review the next eligible month, publish
past it, and the reviewed month ends up interior. Either way the base is
asserted to hold an interior month that is reviewed, carries no
observation, and reconciles. Nothing is ever un-approved and no
observation is removed: a derivation that deleted published history
would be testing a state the repository must never reach.

`test_every_base_was_derived` and `test_the_whole_grid_is_present`
require all six bases and all fifty-four combinations to exist in the
ordinary suite, so coverage cannot quietly shrink to a green subset.

A derivation must also leave alone what it did not come for. The
separated-review base used to require the pending run to be **empty**
before it began, which is a checkout assumption of exactly the kind this
section exists to remove: a base whose latest release is followed by
reviewed months has a run, and demanding none of it fails on the
one-pending and two-pending bases. What is actually true is that the
separated review neither adds to that run nor takes from it, because the
eligible month in between is what breaks the run. So the derivation
captures the run first and requires it to be **identical** afterwards,
with the separated month outside it, and still requires the intervening
month to be eligible.

The separated-review base also carries its own class,
`TestScenarioGCoversASeparatedReview`, which states the outcome from the
tree G leaves behind rather than from G's own checks: the complete
ordered gap, agreement with `intervening_months`, the presence in it of
a month G never approved, the comparison metadata (the required delta
fields read from the schema, not listed again here), no observation for
any reviewed month, and reconciliation.

#### A bound counted in months cannot step over a year

Reaching a particular month of the year by publishing until the latest
release happens to match is a bound that is wrong as soon as that month
is reviewed unavailable: stepping over one December puts the next a
further twelve months out. With December 2027 reviewed, a bound of
eighteen releases gave up in the September before December 2028 — which
is legitimately reachable and reconciles three releases later.

So `eligible_december` and `eligible_year_boundary` **derive the
target** from the calendar and the registry, and `publish_to` walks to
it with a bound that is the distance itself. Scenario E uses the same
correction for the rollover pair, where a reviewed December *or* a
reviewed January moves it a whole year.
`test_a_reviewed_december_costs_a_whole_year`,
`test_several_reviewed_decembers_each_cost_a_year` and
`test_the_rollover_pair_is_derived_past_reviewed_years` hold it, each
deriving its Decembers from the tree and naming no year. A bound
expressed in months stays only where the distance is a month or two and
comes from the tree.

Those tests have a premise of their own: that the Decembers and
Januaries they are about to use are free to begin with. On a checkout
that already reviewed one of them they are not, and asserting "a year on
from the start" is then wrong about a tree that is perfectly valid —
with December 2027 inherited, the first eligible December is 2028's, not
2027's. Rather than clear the calendar ahead of them, each test derives
its expectation **independently from the complete registry**, inherited
exceptions included: `next_free_december(root, after)` walks the
calendar for the first December the registry does not list, and the
rollover test walks on to the first whose January is free too. The
expected value is captured **before** the controlled exception is
introduced, since marking it changes the answer. That keeps the
expectation independent of `eligible_december`, which is the
implementation under test, and leaves every inherited approval in
place.

### Negative controls

A simulation that cannot fail proves nothing — and neither does a
simulation that fails for the wrong reason. Each control runs its
selection **twice**: once on a state where the named assertion must
pass, and once after the break, where that exact test must fail and
nothing else may.

| Control | Kind | What is broken |
| --- | --- | --- |
| `assumes-latest-release` | brittle | a test asserting the latest release id, injected before the state advances |
| `assumes-observation-count` | brittle | a test asserting the observation count, likewise |
| `requires-the-baseline-registry-size` | brittle | a test pinned to however many entries the registry held that day |
| `requires-still-isolated` | brittle | an observation is deliberately isolated, pinned as isolated, and then its successor is published — the PR #47 failure, reproduced |
| `missing-published-month` | mutation | a published month's observations removed |
| `altered-historical-observation` | mutation | one historical `dmi` moved |
| `incorrect-comparison-reference` | mutation | one field — `comparison_release_id` — of a valid nonconsecutive release |
| `undocumented-intervening-gap` | mutation | a release published over an absence nobody reviewed |

A **brittle** control injects a release-dependent test at the base state,
where it passes, and building the scenario must then expose it. That is
the real failure mode: a test written against today. A **mutation**
control builds a valid state where the assertion passes, then corrupts
it.

Each control requires all of:

* the named test **passed** before the break;
* pytest exited 1 — tests failed — and not 2, 3, 4 or 5, which are not
  verdicts about the code under test;
* the named test, **by JUnit node id**, failed;
* no other test failed or errored;
* the failure text says what it should;
* the same tests ran before and after, **by name**, and the same ones
  skipped.

Three of those exist because the earlier version lacked them. It
required only that *some* test in the right class failed, which
`incorrect-comparison-reference` satisfied with a prose test while the
comparison assertion it was named for could have stopped failing
unnoticed. It read the JUnit report without checking pytest's exit
status, so an internal error with a green report counted as a pass. And
four controls named their test with a file path where JUnit uses a
dotted module path, matching nothing at all.

#### Why identity *and* counts

Comparing how many tests ran and how many skipped accepts a
substitution: one test starts skipping while another stops, and every
total is unchanged. Comparing only the **sets of node ids** accepts the
opposite: two reports can name exactly the same tests while one
collected twelve and the other ten, because a node id that appears more
than once collapses in a dict of outcomes.

`suite_identity_problems` therefore compares the counts, the two sets,
and the **multiplicity** of each node id — `SuiteResult.occurrences`
records how many times each appeared — for collected and skipped alike.

For skips that multiplicity has to be **counted as the report is
parsed**, not derived from the outcome stored against the id. A node id
that ran twice keeps only its last outcome, so a test that skipped once
and passed once reads as `passed`: derive from that and the skip
disappears, and a skip that moved from one such id to another leaves
every total, every set and every outcome identical. `read_report`
therefore increments `SuiteResult.skip_occurrences` at each skipped
appearance.
`test_a_skip_that_moves_between_repeated_tests_is_rejected` builds that
exact state as real JUnit XML — X and Y each twice, four collected and
one skipped in both, both reading `passed` — and requires the
substitution to be reported; its pair covers the multiplicity rather
than the owner, the same skip counted once or twice against the same id.

It is applied in both places the question arises: across scenarios
against the baseline, and across a control's two phases. There is no
legitimate variation to allow for, because every scenario runs the same
selection over the same tree layout with no parametrised identifiers;
the suite's one guard-conditional skip is the advanced-base sweep, which
every scenario skips alike.

#### The verdict is a pure function

`control_checks(control, before, after)` holds the whole judgement and
touches nothing: no subprocess, no filesystem. `run_negative_control`
does the building, mutating and running and then calls it. That split is
what makes the case the mechanism rests on testable at all — **a break
that changes nothing must be rejected**. Both runs green, both exits 0,
the named assertion passing twice: the control must report `FAIL`, must
not be labelled `CAUGHT`, and must say that the assertion it named
still passed.
`TestTheRunnerCannotPassVacuously::test_a_break_that_changes_nothing_is_rejected`
pins exactly that, using the real `altered-historical-observation`
control and its real expected node id, with two independently built
results over the same collected tests and the same skip identities. Its
pair, `test_a_break_that_works_is_accepted`, requires the same control
to be accepted when the mutation does bite. Neither starts pytest.

Both runs write their JUnit report to a fresh directory **outside** the
tree, created for that invocation and removed afterwards. A fixed path
inside the tree could be read back from an earlier invocation if pytest
died before rewriting it, which would score one run from another's
outcomes — and with two runs per control there are now two invocations
in the same tree.

### Isolation, and what the fingerprint covers

A simulation writes only into a directory it created itself. Three rules
enforce that, and all three exist because the first version lacked them:

* **`materialise` refuses an existing destination** rather than deleting
  it. It used to `rmtree` whatever stood there — with `--workspace`
  pointed at a real directory, which is what that flag is for, a
  colliding scenario path would have taken somebody's data with it.
* **Cleanup removes only trees carrying this run's id.** The marker makes
  a directory writable; `created_by` makes it *this invocation's*, so a
  tree left by an earlier run in a shared workspace is never removed.
  Each invocation builds under its own `run-<id>` subdirectory, so
  repeated runs against one `--workspace` neither collide nor delete.
* **Overlap with the checkout is refused in both directions**, and a
  symlinked destination leaf is refused, so neither the copy nor the
  cleanup can follow a link out of the workspace.

The before/after fingerprint covers every file under `data`, `deploy`,
`web`, `registry`, `schemas`, `scripts`, `tests` and `.github` — 519 in
a developer checkout, 513 on a runner. The six-file difference is
gitignored local files: five `.DS_Store` and the downloaded CE workbook
under `data/raw/`. It is a content hash per path, so it detects a
changed byte, a new file and a deleted one, and it is taken even when a
scenario raises: `run_scenario` reports an exception as a failed result
rather than propagating it, so the after-hash and the cleanup always
happen.

It does **not** cover `.git` itself, `venv/`, build caches, or anything
outside those eight directories. A simulation has no reason to touch
them, and hashing a 23 MB object store on every run would cost more than
it proves.

### What a synthetic release does *not* simulate

A synthetic release is internally consistent as far as the contracts
reach, and no further. Three things are deliberately shallow, and a test
that relied on any of them would be relying on a placeholder:

* **The CSV and Parquet exports are byte copies of the previous
  release's.** They exist, they are named for the new period, and the
  deployment closure finds everything it requires — but their numbers
  are the earlier month's, not the synthetic JSON's. Nothing in the
  suite cross-checks export contents against the release JSON today; if
  something ever does, this is where it will fail first, and the fix is
  to generate the exports rather than to relax the test.
* **The QA reports carry the new `reference_period` and the old
  statistics**, for the same reason.
* **The DMI values are arithmetic placeholders** — a small deterministic
  per-quintile shift off the previous release. The
  `slack_plus − baseline == U6 − U3` identity is preserved, because the
  contract tests depend on it, so `slack` is copied untouched. Nothing
  here says anything about methodology; that is
  `test_published_values_reproduce.py`'s job, against real committed
  inputs.

### The source must be a real checkout

The runner copies `REPO_ROOT`. It is not built to run against a source
that is *itself* a simulation's output, and three tests say so by
failing: `test_the_committed_registry_carries_no_synthetic_entry`,
`test_the_published_documents_carry_no_simulation_marker` and
`test_the_entry_borrows_nothing_from_the_real_registry`. Those tests ask
whether the **committed** registry carries a synthetic entry, and in a
tree copied from a simulation's output it does.

That is the tests working, not a gap. A checkout whose registry has
genuinely grown — because a reviewer added a real entry in a real pull
request — carries real entries, and they pass. It matters only when
building an advanced base by hand to test the control itself: such a
base must carry entries written the way a reviewer would write them, not
`approve_unavailable`'s deliberately synthetic ones. Nesting a
simulation inside a simulation is not a supported configuration, and
the recursion guard exists so that it cannot happen by accident.

### Simulated evidence

A reviewed unavailable-period entry needs a reason, a detail, at least
one cited source and the approving pull request. A simulated entry is
written out explicitly, is marked synthetic in every text field, and
cites `https://example.invalid/...` — a domain reserved not to resolve.

The first version copied `periods[0]` and overwrote some of its fields,
which carried that entry's real BLS citations onto an invented month.
It hurt nobody in a throwaway tree, but a generator that puts borrowed
evidence behind a fabricated claim is not one to keep, and copying
whichever entry happened to be first also made the result depend on the
registry's contents. Every simulated entry is now validated against
`check_registry` before it is written, and a month that is already
reviewed is refused rather than duplicated.

### Cost

One scenario is one full run of the suite inside a throwaway copy of the
checkout, so the cost is the suite's own runtime multiplied by nine and
divided by the number of jobs. Measured on this repository at 1 353
collected tests:

| | |
| --- | --- |
| materialise one tree (with `.git`) | ≈1.0 s |
| materialise one builder-only tree (no `.git`) | ≈0.2 s |
| publish one synthetic release into it | ≈0.2 s |
| rebuild its deployment tree | ≈0.2 s |
| one scenario, suite included | ≈55–69 s |
| nine scenarios + eight controls, `--jobs 4` | **≈3 min 5 s wall**, ≈10 min of work |
| the advanced-base sweep, in the ordinary suite | ≈21 s |

CI runs it once per `verify` matrix leg, after the ordinary suite. The
ordinary suite is deliberately first: if the suite is simply broken, it
says so in under a minute rather than nine times over.

The advanced-base sweep is paid once per leg, not nine times, because it
is skipped inside scenario trees — see above.

If this ever becomes the dominant cost of a pull request, reduce it by
making the *suite* faster, not by dropping scenarios. A scenario removed
is a month that nobody will simulate until it arrives.

---

## Appropriate use of frozen historical fixtures

Use a frozen fixture when the assertion needs a **particular** month,
count, date, schema version or shape.

* Take it verbatim from a named commit and record the commit in
  `tests/fixtures/README.md`.
* Never regenerate it from `data/outputs/`. Regenerating is how a
  fixture silently becomes a copy of the present and the test becomes a
  tautology.
* Never edit its values or its `schema_version` to make a test pass.
* Prefer the genuine document over a reconstruction:
  `tests/fixtures/pre_repair_tree` is the real pre-repair state, which is
  why the repair can be *replayed* against it with the real updater.
* Where a fixture stands in for a classification, use **hypothetical
  months**, never a month the published series is actually missing — a
  fixture must not read as a decision about a real gap.

## Appropriate use of dynamically derived expectations

Use a derived expectation when the assertion is about a **rule** rather
than a value.

Derive from the applicable contract and the authoritative artifact, not
from the implementation under test:

| Question | Authority |
| --- | --- |
| which months are published? | `data/outputs/releases.json` |
| which months are reviewed absences? | `registry/unavailable_periods.json`, through `unavailable_periods.load_registry` |
| which month may be published next? | `unavailable_periods.next_eligible_period` |
| may this month be published at all? | `unavailable_periods.gap_problems` |
| how many observations are there? | the series, and `observations_count` must agree with it |
| which schema versions are accepted? | `scripts/schema_versions.py` |

**Deriving an expectation is not the same as computing it with the code
under test.** `self.assertEqual(result, implementation(input))` asserts
nothing. Spell the rule out independently — "an observation with no
neighbour on either side" — and apply it to whatever the artifact holds.

---

## Adding a release-dependent test

1. Decide which obligation it belongs to. If the answer is "historical
   integrity", freeze a fixture and assert exactly. If it is "current
   state" or "forward compatibility", derive.
2. Never write down a month, an observation count, a publication date, a
   registry size, an array index into `periods`, or "the latest release
   is X". Read them.
3. Index the registry and the manifest **by `release_id`**, never by
   position. A second entry can sort ahead of the first.
4. If the test is about a chart endpoint or an isolated observation,
   remember that publishing the next month changes both. State the rule,
   not the picture.
5. Run the simulation before opening the PR:

   ```
   python -m scripts.verify_forward_compatibility --jobs 4
   ```

6. If a scenario needs assertions that only make sense inside it, add
   them to that scenario's `required_tests` in
   `scripts/verify_forward_compatibility.py`, so the run fails if they
   ever stop being collected.

### How coverage is selected, and how it stays selected

Each scenario runs **the whole suite**. There is deliberately no curated
list of "tests that depend on the published state": such a list drifts
the moment someone writes a new test.

`SUITE_EXCLUSIONS` in `scripts/verify_forward_compatibility.py` is the
only escape hatch, it is empty, and
`TestForwardCoverageIsComplete` requires every entry in it to name an
existing module and give a substantive reason. The same test fails if
the selection is narrowed from `tests/`.

The one real boundary is **historical reproducibility**:
`tests/test_published_values_reproduce.py` recomputes only those releases
whose raw inputs are committed under `data/staging/` and
`data/curated/`. A synthetic release has no such inputs, so that test
narrows itself and keeps asserting exactly what it asserted before,
against real data. It needs no exclusion and must not be given one. If a
future test genuinely cannot run against a synthetic release, keep it
against its real or frozen fixture, add it to `SUITE_EXCLUSIONS` with the
reason, and say so in the pull request.

---

## Reproducing a forward-compatibility failure locally

```
# the whole thing, as CI runs it
python -m scripts.verify_forward_compatibility --summary --negative-controls

# one scenario, keeping the tree to look at
python -m scripts.verify_forward_compatibility \
    --scenario G --workspace /tmp/fc

# then work inside the tree exactly as CI did. --workspace builds under
# a fresh run-<id> subdirectory, so repeated runs neither collide nor
# delete; `ls /tmp/fc` to find this run's.
cd /tmp/fc/run-*/scenario-G
python -m pytest tests/test_dashboard_calendar.py -q
python -m scripts.reconcile_timeseries
cat .dmi-synthetic-tree        # what the scenario did, and the baseline

# just the builders, against bases the repository has not reached:
# forty-five cases, about twenty seconds, no tree kept
python -m pytest tests/test_forward_compatibility.py \
    -k AdvancedBase -q
```

`.dmi-synthetic-tree` records the scenario, the baseline state and every
month approved or published, so a failing assertion can be read against
what actually changed. The tree is a complete checkout: the suite, the
builders and the validators all behave there as they do at home.

Run the reproduction **from the tree**, never from your checkout. The
runner refuses to start if `DMI_FORWARD_COMPATIBILITY` is set, which is
how a scenario's own suite is prevented from starting scenarios of its
own.

---

## A methodological change is not test brittleness

Both show up as a red test after the data change. They are opposites,
and treating one as the other is how a published number gets quietly
edited.

Ask: **would the assertion have been wrong last month too?**

* **Test brittleness** — the assertion was *right when written* and the
  published state has legitimately moved past it. "188 months", "the
  latest release is 2026-11", "the registry has one entry". The data are
  correct. Fix the test: derive the expectation, or move the scenario to
  a frozen fixture.
* **A methodological change** — the assertion is still a correct
  statement of the method and the new data disagree with it. A DMI
  formula, a weighting rule, a threshold, a schema contract, a
  publication policy. Fix the data, the code, or the published
  method — and never by loosening the assertion.
* **A defect** — the assertion is correct, the method is unchanged, and
  the data are wrong. January 2026. Repair the data in a reviewed change
  and add the control that would have caught it.

Two rules follow:

1. **Never relax a historical-integrity assertion to make a build
   green.** If `test_published_values_reproduce` fails after a dependency
   refresh, revert the refresh; do not update the published files.
2. **Never pin a derived assertion to make a forward scenario green.**
   If scenario C fails because a test assumed the old latest release,
   derive it. Pinning it harder is the `requires-still-isolated`
   negative control, and it is there because that mistake has already
   been made once.

---

## Simulation is not publication

The two must never be confused, and the repository enforces the
distinction rather than asking for care.

| | Synthetic release simulation | Actual economic publication |
| --- | --- | --- |
| Entry point | `scripts/verify_forward_compatibility.py` | `scripts/compute_dmi_release.py`, then `scripts/finalize_release.py` |
| Source data | none; values are deterministic offsets from the last published pair | official BLS CPI and labour-market series |
| Where it writes | a temporary directory carrying `.dmi-synthetic-tree` | `data/outputs/`, `web/`, and after review `deploy/` |
| Authority | none. No credentials, no network, no deployment, no workflow dispatch | reviewed pull request, then `deploy_production.yml` post-merge |
| Registry entries | synthetic, marked as such in their own text, in a copy | added by hand, with sources and an approving pull request |
| Lifetime | deleted when the run ends | permanent public record |

The guarantees behind that table:

* `scripts.synthetic_release.require_synthetic` refuses to write to any
  directory that is the repository or lacks the marker, and every
  mutator calls it as its first act — asserted from the AST by
  `test_the_simulator_can_only_write_a_synthetic_tree`.
* The marker is in `.gitignore` and
  `TestNoSyntheticArtifactIsCommitted` fails if it is ever tracked, or if
  the words `synthetic`, `simulation` or `forward-compatibility` appear
  in a published document or the reviewed registry.
* The runner is checked for network calls, credential names, workflow
  dispatch and live-data preparation, and for reading the clock.
* Every run hashes the checkout before and afterwards, including when a
  scenario fails, and the run fails if a single byte moved.
* The simulation never computes a DMI. It reuses
  `build_release_summary`, `generate_release_note_html`,
  `build_spec_urls`, `sync_observation_count`, `next_eligible_period` and
  `scripts.prepare_deployment` — asserted by
  `TestTheSyntheticBuilderMatchesTheRealOne`, which also fails if it ever
  imports numpy, pandas or the calculator.

A synthetic observation is test data. It never enters a committed
dataset, a deployment artifact or a release manifest, and no decision
about the published DMI is ever taken from one.
