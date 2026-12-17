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
frozen tree to the live series and requires them to be identical. It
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
| A | Pending reviewed unavailability | consecutive reviewed months immediately after the latest release, nothing published after them; the next eligible period steps over them; the calendar year turns; nothing is observed for an approved month; the dashboard calls it a reviewed exception and not a delay; the next eligible release then publishes and reconciles |
| B | Current published state | the starting point is valid and reconciled, and sets the skip baseline |
| C | Next consecutive monthly release | one legitimate publication: five observations, manifest, health metadata, deployment tree, chart |
| D | Multiple consecutive releases | four consecutive observations end the series, so a trend refused for want of a window becomes available, with the unchanged arithmetic |
| E | Calendar-year rollover | a December and the January after it, published consecutively and compared month over month |
| F | Registry expansion | several valid reviewed entries, written **out of order**, so nothing depends on the registry's size or the order of its array |
| G | Nonconsecutive publication | a release published across documented unavailable months: calendar positions kept, no interpolation, no bridging, isolated observations visible, comparison reference correct |
| H | Combined evolution | a release, registry growth and a calendar transition together |
| I | Supported schema compatibility | the accepted `releases.schema.json` versions, against the frozen 3.0.0 fixtures; no future version is invented |

Every month in every scenario is **derived from the tree in front of
it** — `scripts.unavailable_periods.next_eligible_period` for the next
publishable period, calendar arithmetic for the rest. Nothing is
anchored to November 2026, to 945 observations, or to a registry of one.

### Negative controls

A simulation that cannot fail proves nothing. `--negative-controls`
breaks an isolated tree on purpose and requires the run to fail, and to
fail for the stated reason:

| Control | What is broken |
| --- | --- |
| `assumes-latest-release` | an injected test asserting the original latest release id |
| `assumes-observation-count` | an injected test asserting the original observation count |
| `requires-one-registry-entry` | an injected test requiring exactly one registry entry |
| `requires-still-isolated` | an injected chart assertion requiring a formerly isolated observation to stay isolated after its successor is published — the PR #47 failure, reproduced deliberately |
| `missing-published-month` | a published month's observations removed |
| `altered-historical-observation` | one historical `dmi` moved |
| `incorrect-comparison-reference` | a release naming the wrong comparison |
| `undocumented-intervening-gap` | a release published over an absence nobody reviewed |

Each control also requires that nothing was *skipped* instead of
failing, and that the suite collected something.

### Cost

One scenario is one full run of the suite inside a throwaway copy of the
checkout, so the cost is the suite's own runtime multiplied by nine and
divided by the number of jobs. Measured on this repository at 1 353
collected tests:

| | |
| --- | --- |
| materialise one tree (with `.git`) | ≈1.0 s |
| publish one synthetic release into it | ≈0.2 s |
| rebuild its deployment tree | ≈0.2 s |
| one scenario, suite included | ≈50–62 s |
| nine scenarios + eight controls, `--jobs 4` | **≈2 min 50 s wall**, ≈9 min of work |

CI runs it once per `verify` matrix leg, after the ordinary suite. The
ordinary suite is deliberately first: if the suite is simply broken, it
says so in under a minute rather than nine times over.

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

# then work inside the tree exactly as CI did
cd /tmp/fc/scenario-G
python -m pytest tests/test_dashboard_calendar.py -q
python -m scripts.reconcile_timeseries
cat .dmi-synthetic-tree        # what the scenario did, and the baseline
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
