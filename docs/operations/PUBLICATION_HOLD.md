# The publication hold

A publication hold is in force. This document says what that means
mechanically, what it does **not** cover, and how to operate the repository
while it lasts.

The policy itself is [`policy/publication_hold.json`](../../policy/publication_hold.json),
validated by [`schemas/publication_hold.schema.json`](../../schemas/publication_hold.schema.json)
and enforced by [`scripts/publication_hold.py`](../../scripts/publication_hold.py).

## What it replaced

Publication authority used to come from an event.

| Workflow | Before | Now |
| --- | --- | --- |
| `monthly_dmi.yml` | a `schedule` event resolved `mode=prepare_release, data_source=live` unconditionally: live BLS fetch, `finalize_release` rewriting `data/outputs/**`, `web/health.json` and `deploy/`, and a release PR | the `hold` job decides first. The scheduled cycle asks for `prepare_release`, which the policy holds, so `prepare-dmi` never starts |
| `deploy_production.yml` | any `push` to `main` matching the deployment paths meant `production=true` | the gate runs inside `authorize`, before any credential exists, and withholds authorization |
| `deploy_web_dashboard.yml`, `deploy_wp_plugins.yml` | a caller's `production` input, or an operator's dispatch | each asks the policy itself, because each is independently dispatchable |
| `release_gate_reminder.yml` | commented daily on open release PRs: "either merge it or close it" | the `remind` job does not start; the gate job lists open release PRs without inviting a merge |

Nothing in that table was deleted. The superseded branches are still in the
workflows, marked `SUPERSEDED`, and still pinned by tests — so the contract a
future lift restores stays reviewed rather than rewritten from memory.

## The decision

One command, consulted identically everywhere:

```bash
python3 -m scripts.publication_hold decide \
  --action prepare_release --requested-by schedule --period 2026-12 \
  --require-reviewed-source
```

| Exit | Decision | Meaning |
| ---: | --- | --- |
| 0 | `held` | An automatic event (`schedule`, `push`) asked for a held action. Recorded with a receipt; the run continues only to work the hold permits. |
| 0 | `permitted` | An offline action the hold allows. Confers no publication authority. |
| 2 | `refused` | Somebody asked explicitly for a held action, or asked for something the gate cannot interpret. **Fails.** A forbidden request must not finish looking like a successful publication. |
| 3 | `policy_error` | The policy is absent, unreadable, malformed, ambiguous or unsupported. Refuses, with its own diagnostic, so a configuration fault is never mistaken for a decision — in either direction. |

Held: `deploy_dashboard`, `deploy_production`, `deploy_wp_plugins`,
`prepare_release`. Permitted: `build_staging`, `capture`, `monitor`, `replay`,
`validate`.

The gate runs on the runner image's own `python3`, before `actions/setup-python`
and before any `pip install`. That is deliberate twice over: a held job must not
reach dependency installation, and the gate must still answer when that setup is
itself what has broken — which is exactly what happened to the 2026-11-15 run.

### There is no unlock path

`publication_permitted` is assigned once, to `False`, and never reassigned. No
action, request kind, policy field, repository variable, environment default,
branch name, event or flag produces any other value, and a test sweeps the whole
argument space to show it. The policy supports exactly one `state`, `"held"`;
any other value — and any key this version does not recognise, such as an added
`expires_at` or `override` — is a configuration error that **still refuses**.

A key declared **twice** is also a configuration error, and used not to be.
`json.loads` keeps the last of a repeated key and discards the rest, so
`{"state": "unknown", "state": "held"}` read as an ordinary hold: a file that
said two things had been silently resolved to one of them. The independent
review of `0e791f8` found it. A policy that contradicts itself now refuses
under `HOLD_POLICY_AMBIGUOUS`, at any depth in the document.

Lifting the hold is therefore not a policy edit. It needs a separate, separately
reviewed change to `scripts/publication_hold.py`, under separate owner
authorization.

### A dispatch cannot bring its own gate

`workflow_dispatch` runs the workflow, scripts and policy of whichever ref the
operator selected. So before deciding anything, the gate hashes
`policy/publication_hold.json` and `scripts/publication_hold.py` in its own
checkout and compares both with the same paths on the default branch. A
mismatch is `HOLD_SOURCE_NOT_REVIEWED`; a comparison that cannot be made at all
is `HOLD_SOURCE_UNVERIFIED`. Both refuse. An unverified gate has proved nothing.

### Whose decision it was

The gate decision belongs to exactly one job, named exactly
`Publication hold`, and the receipt's workflow identity is compared component
by component: repository, path, ref.

Both were looser. The step was found by name across every job in the run, so
renaming the emitting job to anything at all left the watchdog reporting
`PUBLICATION_HELD` with no alert. And the workflow identity was checked with a
substring test, so `monthly_dmi.yml.backup` contains `monthly_dmi.yml` and
passed — as would `.old`, `-copy.yml` or any other suffix, which is why the
answer is equality rather than a longer list of suffixes to exclude. Two jobs
of the right name are ambiguous and refused rather than resolved.

Neither hole demonstrated a deployment. Both suppressed the monitoring that
would have reported one, which is the same thing one step removed.

### What a receipt has to say to count

A held month is classified from the run's own evidence, and the receipt must
be about *this* cycle. Every held action gets a receipt and they all look
alike, so the watchdog checks what was held (`prepare_release`), who asked
(the schedule), which workflow decided (`monthly_dmi.yml` on the default
branch) and against which ref — not only the period, run, attempt, status and
policy digest.

Without those four, a `deploy_production` receipt landing in the same job log
excused a scheduled run that had prepared nothing, and so did a receipt naming
an unrelated ref. Both returned `PUBLICATION_HELD` with no alert until the
independent review of `0e791f8` tried them. A receipt that fails any
requirement leaves the run to the ordinary rules, where a successful scheduled
run with no release PR is `RUN_SUCCEEDED_NO_RELEASE_PR` — an alert.

## Monitoring

The missing-release watchdog gained two dispositions.

**`PUBLICATION_HELD`** — not an alert. It is reached only from evidence the run
itself recorded: a scheduled run, on the default branch, whose gate step
succeeded and whose job log carries exactly one receipt naming this cycle's
period, this run, this attempt, `status=complete`, and a policy digest equal to
the reviewed policy on `main`, with no release PR opened. Remove any one of
those and the month is classified by the ordinary rules — a successful
scheduled run with no release PR and no verified receipt stays
`RUN_SUCCEEDED_NO_RELEASE_PR`, which **is** an alert.

Two consequences worth stating plainly:

* **Today's policy excuses nothing in the past.** A hold declared now does not
  retroactively explain a release that went missing last month.
* **A receipt pasted into a workflow script is not evidence.** Only lines the
  gate printed are read, never the script it was handed.

**`UNEXPECTED_RELEASE_DURING_HOLD`** — always an alert, and it outranks every
quieter verdict including `RELEASE_MERGED`. A release existing for a month the
hold denied means something reached the public path from outside the gate.

### What a held month is not

A held month is **not** missing official data and **not** a new unavailable
period. Nothing about a hold licenses an entry in
`registry/unavailable_periods.json`. The October 2025 and October 2026 gaps and
the January 2026 restoration are unaffected, and the issue #42 behaviour is
unchanged: a failure during Python setup, before CPI retrieval, is still a
scheduled-run failure even for an approved gap.

### Acquisition is reported separately

A held cycle makes no BLS request and writes no staging file, so it is evidence
neither that the month was captured nor that it was missed. The run says so, in
as many words, in its own step summary. Capture happens privately, outside
Actions; completeness is checked with `dmi-capture due`, which Actions cannot
see. Treat the acquisition status of a held month as unknown from a run alone.

## What the hold does not cover

Reviewed code cannot protect what reviewed code does not run.

* **Today's `main`.** An unmerged pull request protects nothing.
* **Older workflow revisions.** A dispatch against a ref that predates the hold
  runs that ref's workflow. The reviewed-source check refuses when the *gate* on
  that ref differs — but a ref with no gate at all has nothing to refuse.
* **GitHub's workflow registry.** It outlives the file:
  `.github/workflows/diag_fp_origin.yml` is still *registered* though it exists
  on no ref. Registration and enablement are separate — see the observation
  below.
* **Administrators, and anyone who can push to `main`.**
* **The live host**, to whatever extent its credential remains usable. That is
  not observable from this repository; see below.

Each of those needs an independent control — disabling the workflow, a ruleset
on `main`, moving the `IFASTNET_*` secrets behind a required reviewer, or
revoking the key at the host. See the owner containment checklist in the private
evidence packet. **An unverified external block is a merge blocker**, not a
residual note.

### What was shown, and when

Two different things, kept apart, because an earlier revision of this file
stated the first as though it were the second.

**Dated owner evidence.** On 2026-12-19 the owner's containment checklist was
completed for the identified routes and **passed**. That is a record of a check
made on that date, by someone with the access to make it. It is not a
continuing guarantee, and nothing in this repository re-establishes it.

**Current observation, from this repository, read-only.** As observed on
2026-12-20, the workflow registry reports six workflows `disabled_manually` —
`deploy_production.yml`, `deploy_web_dashboard.yml`, `deploy_wp_plugins.yml`,
`diag_fp_origin.yml`, `inventory_withdrawn_core.yml` and `monthly_dmi.yml` —
and four `active`: `monthly_release_watchdog.yml`, `pr_ci.yml`,
`release_gate_reminder.yml` and `verify_core_withdrawal_public.yml`.

Three consequences, stated plainly because earlier revisions of this file got
them wrong:

* The floating-point diagnostic is **not** enabled. An earlier revision said it
  was registered `active`; it is registered and disabled.
* Merging this pull request does **not** deploy anything. All three deployment
  workflows are disabled at the registry, so a merge reaches no host. An earlier
  revision described deployment as following from a merge.
* Whether the host credential is still usable is **not** observable from here.
  An earlier revision asserted that it works. The dated checklist above is the
  evidence for the routes it covered, on the date it was run; this file makes no
  present-tense claim about the key.

Workflow states are owner-changeable at any moment and carry no review. Before
the merge decision, repeat the read-only registry check above and compare it
with this list. A disabled workflow is a setting, not a property of the code,
and re-enabling one is a single click that leaves no trace in the diff.

Nothing here authorizes changing a workflow's state, enabling a workflow, or
contacting the host.

## Operating while held

Everything offline still works, unchanged:

```bash
# Offline validation of the release path against committed artifacts
python -m scripts.finalize_release <period> --dry-run

# Build and verify a deployment candidate locally; nothing is uploaded
python -m scripts.prepare_deployment --output-dir "$TMPDIR/candidate" --verify

# Manual validate run in Actions (mode=validate, data_source=fixture)
#   -> the gate decides `validate`, which is permitted
```

Private capture and offline replay are described in
[`docs/operations/PRIVATE_CAPTURE.md`](PRIVATE_CAPTURE.md).

Asking for a held action is not an error on your part and will not break
anything — you will get a specific, recorded refusal naming the policy and the
reason. That is the intended way to find out.

## A hold needs a job that finished, on the right workflow

A gate **step** records that a decision was reached. The **job** records
whether it stood, and the **run** records which workflow file and which
revision produced it. The watchdog read only the step and the receipt, so
four different contradictions each produced `PUBLICATION_HELD` with no
alert: a cancelled gate job, two gate steps with conflicting conclusions, a
job whose revision differed from its run's, and a run of
`monthly_dmi.yml.backup`.

It now requires exactly one job named exactly `Publication hold`, completed
and successful, declaring exactly one gate step, at the same revision as its
run, started from exactly `monthly_dmi.yml`. Steps are counted before they
are indexed by name, because a mapping keeps only the last step of a given
name and a second, skipped gate step simply disappeared.

With monthly preparation disabled, the watchdog may report a missing
schedule. That is a true statement about the schedule and must not be read as
a fault in the hold; the private capture calendar is kept separately.

## Positive evidence of which revision, run and attempt decided

Four more contradictions produced `PUBLICATION_HELD` with no alert.

* **No job revision at all.** The comparison fired only when both sides were
  present and differed, so an absent job `head_sha` read as agreement. Absence
  of evidence is not evidence of agreement, and a positive revision is now
  required.
* **A job naming another run,** and **a job from another attempt.** A job's own
  account of which execution it belongs to was not read. A re-run is a
  different execution: the earlier attempt's gate says nothing about this one.
* **A second job named `Publication hold` with no gate step.** The collection
  recorded only jobs that *declared* the step, so an impostor without one was
  invisible to the count. Jobs are counted **by name, before any step
  filtering**; two jobs wearing the gate's name is ambiguous evidence whether
  or not the second declares the step.

A job that omits the run metadata entirely is not penalised — GitHub always
sends it, and inventing an alert from a field the API did not send would make
the watchdog cry wolf. The revision, which says what ran, is still required.

### The bytes of the revision that decided

The policy and the gate workflow are read at the **immutable commit the run
recorded**, with no fallback to the branch. `main` moves: reading from it
answers what the policy says now, when the question a receipt raises is what
it said when the decision was taken. If no run records a revision, that
absence is reported rather than papered over.

## The receipt names a commit

A hold receipt is **v2**, and carries `revision`: the immutable commit the gate
ran at. `workflow` ends at a branch ref and `ref` is a branch name, so between
them a v1 receipt said which file on which branch and never which bytes. The
format changed, so the version changed with it — one version covering two
shapes is the ambiguity this record exists to avoid. A v1 receipt still parses,
and is still refused, for the stated reason: it genuinely lacks the evidence.

## Bytes that are actually the gate

A digest proves bytes were fetched, not that they are the gate. The watchdog
computed one and then asked only whether it existed, so **empty bytes** and an
**unrelated workflow** both produced a clean hold. The gate's identity is what
it declares, so that is what is checked: the job the receipt is attributed to,
the step that takes the decision, and the schedule that makes it run
unprompted.

A revision that is not a 40-character commit is refused **before any lookup**.
Both revision fields set to `main` led to a fetch at that moving reference and
a silent hold; bytes read at a branch answer what the workflow says now, not
what it said when the decision was taken.

A gate step reporting `success` while still `in_progress` is a contradiction,
not a decision.

## No exemption for missing identifiers

Round four reasoned that GitHub always sends `run_id` and `run_attempt`, so an
alert invented from an unsent field would make the watchdog cry wolf. That
reasoning was wrong. "The API always sends it" is an assumption about the
source, and a watchdog whose whole job is to notice that the evidence does not
add up cannot extend the source the benefit of the doubt about the very fields
the evidence rests on. An absent `run_id` is not a contradicting `run_id` — it
is no evidence at all, and a hold asserted on no evidence is the thing being
watched for.

Each identifier is now required separately, with its own sentence, and a run
that records no attempt of its own is refused rather than defaulted to 1 —
defaulting manufactured the evidence the comparison then relied on.

## The gate is authenticated as wiring, not as a set of labels

A workflow was accepted as the publication gate when its text contained the
job name, the step name and the word `schedule:`. All three can be true of a
workflow that decides nothing. A comment is not wiring, and a label is not an
invocation.

What is required now is structure the runner would act on: the job exists and
is named, the step exists inside that job, the step's `run` body invokes
`scripts.publication_hold decide`, and the workflow is scheduled. Comments are
stripped first, including inside the shell body, because a command commented
out there has not run either.

### Containing the command is not running it

The first form of that check asked whether the `run` body *contained*
`scripts.publication_hold` and `decide`. The seventh independent review
answered it with

```yaml
run: echo python3 -m scripts.publication_hold decide --revision ...
```

— every string present, a receipt that agreed about the commit, and nothing
deciding anything. The watchdog stayed quiet. Printing a command and running
it are indistinguishable to a substring search, so the body is now read as
commands and each is matched against the reviewed invocation token for token:

- the executable and module path: `python3 -m scripts.publication_hold decide`,
  in that order, at the front of the command;
- every reviewed option bound, with `--period-from previous-month` and
  `--revision "${{ github.sha }}"` pinned to those values and
  `--require-reviewed-source` present;
- no argument the reviewed invocation does not take, and no second command in
  the step.

The three operator inputs — `--action`, `--requested-by`, `--period` — are
required to be bound but not to any particular value, because they are the
request and the gate module itself discards anything that is not a period.
The two pinned bindings are the two that fix what the gate is permitted to
believe: the cycle comes from the calendar rather than from the caller, and
the revision is the run's own immutable commit rather than a reference that
can point somewhere else tomorrow.

Formatting is not wiring. Extra whitespace, line continuations, single or
double quotes, reordered options and whitespace inside a `${{ }}` expression
are all accepted; a different binding, a different interpreter, a different
module and an unrecognized command are all refused. Splitting the body into
commands joins trailing backslashes and nothing else — this is not a shell
parser, and a body that chains or redirects is refused by the token match
rather than understood.

`scripts/workflow_shape.py` does the reading with the standard library alone.
The watchdog must be able to answer when dependency installation is exactly
what has broken, so it cannot import PyYAML, and
`tests/test_python_runtime_policy.py` enforces that. The module is therefore
not a YAML parser and does not claim to be: it answers a fixed set of
structural questions about workflow files, and its tests check every answer
against PyYAML for every workflow in the repository, so the narrower reader
cannot drift from the real one unnoticed.

## One commit, across the receipt, the run, its job and the bytes

The receipt's revision was checked for being shaped like a commit, and never
for being this one. A receipt naming a different valid commit, while the run,
its job and the byte lookup agreed on another, held quietly.

The receipt, the run, the job that produced the receipt, and the revision the
gate's bytes were read at must now be a single commit. A receipt pointing at
other bytes is evidence about some other decision, whatever it says about this
one, and the watchdog alerts rather than treating it as cover.

The gate writes its receipt at the `GITHUB_SHA` of the run executing it, so
the four cannot disagree by accident. A fixture that makes them disagree is
describing a state the gate cannot produce, which is why the test double's
unpinned receipt follows its run: a test that wants a disagreement pins the
revision deliberately.
