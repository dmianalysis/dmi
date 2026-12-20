# Private capture, sealing and offline replay

Collecting source data and reproducing a calculation are not publication. Both
are permitted while the [publication hold](PUBLICATION_HOLD.md) is in force, and
both happen **outside this repository**: outside the checkout, outside any
deployment tree, outside GitHub Actions.

```bash
export ARCHIVE=/Volumes/private/dmi-capture          # your private archive root
export LOG=/Volumes/custody/dmi-receipts.jsonl       # held somewhere else
python -m dmi_capture --archive "$ARCHIVE" --receipt-log "$LOG" due
```

Every command below is copy-and-paste runnable once those two are set. The
first capture into a new archive also needs `--create-archive`: an absent
destination is refused rather than invented, because the commonest way to lose
a month is to capture it into a directory you mistyped.

### What has and has not been exercised

This is a runbook, not a report of work done. **No live acquisition has been
performed.** Everything evidenced for this change ran on synthetic fixtures,
or on the operational code path with its transport replaced — which the archive
records as a simulation, and which `due` refuses to credit against the real
calendar.

So four claims stay separate, and only the first two are evidenced:

| claim | status |
| --- | --- |
| the proposed code is tested | evidenced, offline, on both interpreters |
| live publication is blocked | evidenced; the hold is in force |
| archive retention is enforced | **not** evidenced — see the custody note below |
| live acquisition is demonstrated | **not** evidenced — never attempted |

Running a command from this file against the real API is a decision for the
operator, on a date of their choosing. Nothing here says to do it now, and this
change does not do it.

## Why the pipeline cannot do this

`dmi_pipeline.agents.bls_api_client.fetch_cpi_data` parses first. It calls
`response.json()`, drops every observation whose value is `'-'` or empty, keeps
four fields per row, and hands on a DataFrame. By the time anything is written,
the original is gone: footnotes, preliminary flags, revision markers,
observations outside the window, and the exact reported precision of the
numbers that were kept. A staged file cannot be turned back into the response
it came from.

So capture happens one layer earlier, at a boundary stated in every receipt:

> the HTTP entity body, after `Content-Encoding` has been removed and before
> any character decoding, JSON parsing, filtering, pivoting or conversion.

Those are the bytes hashed, the bytes stored, and the bytes a replay re-parses.

## The archive root

There is no default. Not the working directory, not a staging cache, not an
Actions artifact — a default would eventually be the repository. The
destination is refused, before anything is written, when it is relative, a
system directory, inside the repository, a symlink, or carries a path segment
that marks a served, deployed or synchronized directory (`public_html`, `www`,
`deploy`, `Dropbox`, `OneDrive`, and others). The root and everything in it are
created `0700`/`0400`.

On Windows there are no POSIX mode bits. Restrict the root with an ACL instead:

```
icacls "D:\dmi-private" /inheritance:r /grant:r "%USERNAME%:(OI)(CI)F"
```

### The receipt log must live somewhere else

```
--receipt-log /Volumes/custody/dmi-receipts.jsonl   # NOT under --archive
```

An append-only JSON Lines file, one line per sealed object, holding the digest
it had when it was sealed. `verify` reads it first and treats it as the truth.
This is not ceremony: a digest stored beside its own payload proves nothing,
because rewriting both makes them agree. A payload and its own manifest
rewritten together is a case the suite exercises, and only the independent log
catches it. Passing a log path inside the archive is refused.

## The monthly sequence

Labor comes first every month, and it is captured on its own release day. The
monthly workflow fetched both sources in one job; that is what loses the first
labor vintage.

| | December 2026 | January 2027 |
| --- | --- | --- |
| Employment Situation (U-3, U-6) | Friday **8 January 2027**, 08:30 ET | Friday **5 February 2027**, 08:30 ET |
| Consumer Price Index | Wednesday **13 January 2027**, 08:30 ET | Thursday **11 February 2027**, 08:30 ET |

Confirmed against the BLS January and February 2027 calendars on 19 December
2026. Re-confirm before each run: BLS moves dates.

```bash
export ARCHIVE=/Volumes/private/dmi-capture
export LOG=/Volumes/custody/dmi-receipts.jsonl
export BLS_API_KEY_FILE=~/.config/dmi/bls_key     # or --api-key-file

# On labor release day
python -m dmi_capture --archive "$ARCHIVE" --receipt-log "$LOG" \
  capture-labor --period 2026-12 --api-key-file "$BLS_API_KEY_FILE" \
  --source-release-date 2027-01-08

# Record what exists so far, so "labor only" is a state rather than a gap.
# Note the id it prints: the complete assembly supersedes it.
python -m dmi_capture --archive "$ARCHIVE" --receipt-log "$LOG" \
  assemble --period 2026-12
PARTIAL=asm-2026-12-...            # the id printed by the line above

# Five days later, on CPI release day
python -m dmi_capture --archive "$ARCHIVE" --receipt-log "$LOG" \
  capture-prices --period 2026-12 --api-key-file "$BLS_API_KEY_FILE" \
  --source-release-date 2027-01-13

# Join them, and write the 18-cell reconciliation against an attributed
# reference you transcribed from the published release. Without --reference
# the report's status is `pending_no_reference`: eighteen cells and zero
# independent comparisons is not a reconciliation, and the report says so.
python -m dmi_capture --archive "$ARCHIVE" --receipt-log "$LOG" \
  assemble --period 2026-12 --supersedes "$PARTIAL" \
  --reference ~/private/reference-2026-12.json \
  --reconciliation ~/private/reconciliation-2026-12.json
ASSEMBLY=asm-2026-12-...           # the id printed by the line above

python -m dmi_capture --archive "$ARCHIVE" --receipt-log "$LOG" verify
python -m dmi_capture --archive "$ARCHIVE" --receipt-log "$LOG" \
  replay --assembly "$ASSEMBLY" --output ~/private/replay-2026-12.json
```

The **custody ledger** is held to the same rules, checked on every
construction rather than once at setup, so the first creation and every later
append are covered alike. It had no destination check at all: a path under a
directory named `public` was accepted and the ledger created there, while the
reconciliation report would have refused the identical destination. The ledger
names every captured object and its digest.

Report destinations are **create-only** and private: an existing file is never
truncated, and a path under `public`, `deploy`, `www`, a synchronised folder,
the repository or the archive itself is refused. The destination is checked
*before* anything is sealed, so a mistyped path cannot leave a sealed assembly
behind with no report and a failing exit code.

### The reference document

```json
{
  "source": "BLS CPI news release, Table 2",
  "source_url_or_citation": "https://www.bls.gov/news.release/cpi.t02.htm",
  "release_date": "2027-01-13",
  "vintage": "first release",
  "retrieved_at_utc": "2027-01-13T14:02:11Z",
  "precision": "as published, three decimals",
  "values": {
    "CPI_APPAREL@2026-12": 132.655,
    "U3@2026-12": 4.1
  }
}
```

All five attribution fields are required. An unattributed number is refused,
because "agrees" would then mean only that two unidentified numbers match. A
reference covering some cells reports `pending_incomplete_reference`; a
disagreement reports `disputed`, names the cell and records the difference.
The status travels into the assembly and into the replay report, so a replay
cannot present numbers as confirmed when nothing confirmed them.

### Corroboration can arrive later

You usually cannot reconcile on capture day: the release you compare against
may not be out. Capture first, then add the reference whenever you have it:

```bash
python -m dmi_capture --archive "$ARCHIVE" --receipt-log "$LOG" \
  assemble --period 2026-12 \
  --reference ~/private/reference-2026-12.json \
  --supersedes "$ASSEMBLY" \
  --reconciliation ~/private/reconciliation-2026-12.json
```

That seals a **distinct versioned successor**. The predecessor stays
byte-identical, the successor names it under `supersedes` and records
`revision_basis` in words, and both remain in the archive. An identical claim
re-offered is a retry: the stored object stands and nothing multiplies.

`--supersedes` must name an assembly that exists in this archive and is for
the same period. It was previously recorded verbatim with nothing checked, so
a predecessor from another month — or one that did not exist at all — was
accepted and sealed into the manifest as history.

### One assembly, one origin

Members must share a `source_mode`. Fixture labor joined to live prices is not
a capture of anything, and integrity cannot notice: a fixture payload hashes
exactly as well as a live one. `assemble` refuses the mixture with
`CAPTURE_MIXED_SOURCE_MODES` and names each member's mode. An all-fixture
assembly stays valid — that is what the demonstration is — and `due` discounts
it against the real calendar for a different reason. `--allow-mixed-origins`
exists for labelled diagnostic output and marks the result ineligible.

Every member records its mode, and `replay` reports `source_mode`,
`member_source_modes` and `eligible_for_publication` with the reason.

### Two captures that disagree

If two complete receipts for the same dataset and period carry different
bytes, `assemble` stops and names both, with their sealing times, release
dates and vintages. Sealing order is when bytes arrived here; it is not
evidence about what was published, so it cannot settle which is right. Choose
with `--use-cpi`, `--use-u3` or `--use-u6`, and name the earlier assembly
under `--supersedes`. Nothing is deleted either way. An identical retry is not
a disagreement and needs no decision.

### What `due` actually checks

Not "is there a receipt". A role counts as captured only when **all** of:

- the trusted ledger records its receipt — not just the archive;
- the raw payload the receipt names is present;
- those bytes still hash to what was sealed;
- the observations inside are usable: one value per required cell, not a
  placeholder, not a contradictory duplicate;
- both CPI endpoints are there, for prices;
- the capture was live, not a fixture.

Anything else is reported under `unusable`, keyed by role, with the reason —
`not_in_trusted_log`, `raw_payload_absent`, `raw_payload_changed`,
`receipt_partial`, `competing_vintages`, `synthetic_only` — and `due` exits
non-zero. Counting receipt files instead let a second independent review
delete the custody ledger, and separately a raw response, and be told the
period was complete while `verify` exited 3 on the same archive. A checklist
that says complete while the evidence is gone is the thing that loses a
vintage.

`assemble`, `due` and the capture summary share one function, so they cannot
disagree about what complete means.

A refused capture is **kept**: the bytes land under `incomplete/` with a
partial receipt recording why they cannot be used. `due` reports that role as
`receipt_partial` rather than absent, because something was captured and
something is wrong with it, and that is actionable.

Technical completeness does **not** require a reference. Whether the figures
match a published release is a separate question, asked by `--reference`.

`due` says what is outstanding:

```bash
python -m dmi_capture --archive "$ARCHIVE" --receipt-log "$LOG" due
```

It exits non-zero when something is overdue. It reads the private archive, so
**GitHub Actions cannot see it** — which is why a held month's acquisition
status is reported in Actions as unknown rather than as captured or missed.

## The eighteen cells

Eight weighted CPI categories — the nine in `registry/series_catalog_v0_1.json`
minus `CPI_ALL_ITEMS`, which carries no expenditure weight — at two month ends,
plus two labor rates for the reference month:

| | cells |
| --- | ---: |
| CPI, reference month | 8 |
| CPI, same month a year earlier | 8 |
| U-3 `LNS14000000`, reference month | 1 |
| U-6 `LNS13327709`, reference month | 1 |
| **total** | **18** |

**U-6 is required.** The catalog marks it `"optional": true`. It is not
optional for a released period: both specifications are published, and
`load_slack_for_spec` has a live fetch-and-cache fallback that must never run
during a reproduction.

Each of these is refused with its own diagnostic, before any number reaches a
calculation:

| fault | why it matters |
| --- | --- |
| `CUUR0000SA0` where `CUUR0000SAG` belongs | All items standing in for Other goods and services produces a wrong figure that looks entirely right |
| a swapped or unrequested series id | the response was built from a different request than the one recorded |
| a missing endpoint | a comparison that drops a cell compares two different baskets |
| a duplicate month | the response was assembled from more than one result |
| two different values for one cell | there is no rule for choosing between them |
| `M13` / `S01` (annual, semiannual) | a different statistic, not a monthly index level |
| `-`, `""`, `NA` | the existing client drops these silently; a dropped cell is a missing cell |
| non-finite, non-positive CPI | the method takes a log change, so this is undefined |
| a rate outside 0–100 | not a possible unemployment rate (0.0 **is** accepted) |
| `REQUEST_NOT_PROCESSED` inside HTTP 200 | the failure a status code alone does not catch |
| no `Results.series` | truncated or incomplete |

## Credentials

The BLS v2 API takes its key in the request body. So the recorded request is
**built** from an allowlist of named fields — never a payload copied and pruned
— and the key is not among them. Headers, cookies and credentialed URLs are
excluded for the same reason, and exception text is length-capped and withheld
entirely when it mentions anything key-shaped.

If a response echoes a credential, **the body is not archived**. A rejected
attempt is recorded, operator review is required, and nothing is redacted: a
redacted payload is not the original, and storing one as if it were would make
every later integrity check untrue.

## Replay

```bash
python -m dmi_capture --archive "$ARCHIVE" --receipt-log "$LOG" \
  replay --assembly "$ASSEMBLY" --expected ~/private/private-calculation.json
```

A replay runs in a fresh temporary directory with the network denied, the API
key removed from the environment, no staging tree, and `fetch_slack_data`
replaced by a function that raises — so the U-6 fallback is demonstrably
unreachable rather than merely unused. Inputs are regenerated from the archived
bytes, not read from the manifest's own selection block, and the archive must
verify against the receipt log before the replay starts.

Comparison is exact by default, across both specifications, all five quintiles,
inflation, slack, every category contribution, DMI, Median, Stress, Spread,
Tilt and the full ranking. Only across two interpreters or two CPUs does a
tolerance apply — `1e-12`, because contributions legitimately differ by one or
two units in the last place.

Try it without touching BLS:

```bash
python -m dmi_capture --archive /tmp/throwaway/archive \
  --receipt-log /tmp/throwaway-receipts.jsonl demo
```

### Replay checks the environment, not only the archive

A verified archive and a verified execution environment are two claims.
`replay` compares the approval, the weight digests, the calculation code and
the series catalog — and now the **dependency lock for the interpreter it is
running on**, which was sealed into every manifest and left out of the
comparison. The review replaced the lock with invalid text, then deleted it,
and replay exited 0 with `archive_verified: true` both times.

Each manifest seals the digest of *every* supported lock, which is what lets a
replay on 3.13 check a capture sealed on 3.12 against the right one.
A changed lock is `CAPTURE_REPLAY_LOCK_CHANGED` and an absent one
`CAPTURE_REPLAY_LOCK_ABSENT`; both refuse before any numbers are printed,
because the versions a replay imports are part of the experiment. The report
carries `environment_verified` beside `archive_verified`.

## What this does not prove

The archive demonstrates **create-only writes and tamper detection locally**.
It does not provide write-once retention: nothing here stops someone with
filesystem access from deleting the tree. `verify` reports
`production_write_once_retention: unverified`, and will keep doing so until an
owner-controlled backend enforces retention independently. File permissions are
not proof — the owner can change them back — and neither is Git, which is
rewritable and does not hold the archive anyway.

**Independent custody is likewise unverified, and used to be overstated.** The
receipt log living outside the archive root is reported as
`receipt_log_outside_archive: observed`, which is a fact about paths. It was
previously reported as `independent_receipt_custody: demonstrated`, which it
is not: two sibling directories under one account, writable with one set of
credentials, are not independent custody however far apart their paths are —
this very process writes both. Custody stays `unverified` until the log sits
on a backend whose write access is held separately, with routine-writer
replacement and deletion shown to be refused and one restoration exercised.

What the separation *does* buy, today, is the tamper check: the suite rewrites
a payload together with its own manifest, and only the independently held log
notices. That is real and it is not retention.

### This requirement is open, and no local test can close it

Proving independent custody needs a backend whose write access is held by
someone other than the process under test: routine-writer replacement refused,
deletion refused, one restoration exercised. No such backend is available to
this work, so the requirement is recorded **open** rather than approximated.

A test that sets permissions and then observes them is not the proof. Whatever
this process can set, it can unset. Two directories under one account,
writable with one set of credentials, demonstrate the *shape* of custody and
none of its substance — **same-account permissions prove only simulation**. A
local test that passed would be measuring its own setup.

So `verify` reports `independent_receipt_custody: unverified` and
`production_write_once_retention: unverified`, and will keep reporting both
until an owner provisions the backend. Neither is a defect in this change, and
neither is closed by it.

One provenance limitation is recorded in every assembly rather than papered
over: `data/raw/` in this repository holds only `.gitkeep`, so the CE workbook
behind the approved 2023 weights is not present. The manifest records the
digest the approval record states and marks the workbook
`not_in_repository`. Provenance back to the workbook is **asserted by the
approval, not verified here**.

To verify it, place the workbook privately at that path and run:

```bash
python -m dmi_capture --archive "$ARCHIVE" --receipt-log "$LOG" \
  verify --check-workbook
```

That hashes the file and compares it with the digest the approval states. It
reports one of three things, and a file merely being present is not one of
them: `verified_in_repository` when the digest matches,
`present_but_does_not_match_the_approval` when a file is there and is not the
workbook — provenance refused, not merely unverified — and `not_in_repository`
when it is absent. Without the workbook the command fails, which is the
honest answer rather than a silent pass.

An earlier version reported `verified_in_repository` on the strength of
`exists()` alone, so any file at that path was reported as verified
provenance. The independent review demonstrated it with a file containing the
bytes `not a CE workbook`.

## One rule set for what a number may be

The value rules — placeholder, numeral, finiteness, CPI positivity, the
0–100 labor range — live in one function, `value_fault`, and are asked two
ways: `_parse_value` raises from it at assembly, `observation_faults`
collects from it at capture. Neither holds a copy.

They used to be written twice, and the capture copy stopped after
finiteness. A U-3 of −1 per cent, a U-6 of 101 per cent, a CPI level of zero
and a year-earlier level of −1 all captured clean and were refused days
later, which on a release day is too late to re-request. Both CPI endpoints
are checked, not only the current one. A genuine zero unemployment rate is
valid: zero is a number, not a fault.

## Every decision asks the ledger

`verify`, `due`, `assemble` and `replay` answer the same custody question
from the same function, because they once answered it four different ways.

A ledger record vouches for an object only if it is the right **kind**, names
the **path** the object is actually at, and carries the **digest** its bytes
hash to. Membership is not custody: the lookup once stopped at "this id is in
the log", so a receipt edited after sealing kept its id and its payload and
the month still read complete.

A raw payload needs **its own** ledger line. A receipt that names it is not
enough: the receipt lives inside the archive and cannot vouch for the
archive. Only the independently held ledger records that a write completed,
which is the whole reason it is held somewhere else.

The index is keyed by `(kind, id)`, not by id — a replay report is logged
under the id of the assembly it describes, so keying by id alone made an
assembly lookup find a `replay_report`.

### Two captures of the same cell

Identical bytes are a retry. Identical bytes under **different source modes**
are not: a live capture outranks a fixture, which is the rule `due` already
applies, so the checklist and the assembly name the same receipt.
`--use-<role>` overrides it, and the chosen receipt id and mode are reported
by `due` and by `replay`, per role.

## A demonstration says so

`--simulated` creates an archive as a demonstration. The label goes into the
archive marker and into every receipt, member and manifest, so it survives
the archive being copied somewhere else.

This is about the **run**, not the fetch. `scripts/capture_exercise.py`
drives the live code path with the transport replaced, so its receipts
record `live_api` — correctly, because that is the path that ran. Without a
separate label a restored copy of that archive is indistinguishable from a
real capture, and `due` credited the operational calendar from one.

`due` refuses to credit a simulated archive. `replay` reports it. An archive
not created as a simulation cannot be relabelled as one afterwards.

## Agreeing, independence, and confirmation

Three claims, reported separately, because they were one field:

- `agrees_with_reference` — the figures match.
- `reference_independent` — the reference is independent of this capture.
- `independently_confirmed` — both, and no member is simulated.

Content cannot establish independence. Exact agreement is what a true match
looks like **and** what a copy looks like, so the reference document declares
its `provenance`:

| provenance | establishes independence |
| --- | --- |
| `published_release` | yes — transcribed from an attributed release |
| `synthetic` | no — agreement shows the comparison works |
| `derived_from_capture` | no — the capture agreeing with itself |
| `unstated` | no — it does not say where the figures came from |

Anything else is refused rather than assumed. A reconciled comparison against
a reference copied out of the assembly's own selection reported independent
confirmation of a capture against itself; it now reports agreement with the
reason independence was not established.

## A successor is checked before it is written

`--supersedes` verifies the predecessor's own ledger record **and** every
member it rests on, before anything is sealed. A successor to a record that
cannot be verified carries that uncertainty forward without recording it.

The assembly identity covers the period, the member digests, the receipts
selected, the predecessor, and the full reference content — not a summary of
the comparison. Correcting a reference figure from 987 to 988 while the
comparison stayed disputed once produced the same id and was refused as a
rewrite; a correction to the thing being compared against is exactly the case
a succession record exists for.

`revision_basis` is derived from the actual differences: which roles were
added or replaced, which receipt replaced which, which values moved and from
what to what, and separately what became of the corroboration. It used to be
chosen from whether a reconciliation existed at all, so a U-6 revision from
8.1 to 8.2 was recorded as "the members are unchanged", with a reference it
had not been given.

## Verifying a sealed packet

`scripts/verify_capture_packet.py <packet.zip> --python … --python …` checks a
packet from a fresh extraction: the manifest and every digest, the matrix CSV
against this checkout's pinned case list, the protected-path digest pairs, a
restoration of the archive and the **backup** ledger into a location of its
own, a replay of every complete assembly and both specifications on every
interpreter given, the tamper controls, and the simulation, agreement,
independence, confirmation and eligibility verdicts **stated explicitly**. A
successful exit proves no verdict; the verdicts are in the report.

It is the documented adapter for the third review's `packet_check.py`, which
is retained unchanged and is pinned by construction to one ZIP digest and to
the case list as it stood at `6253dbc` — so re-pinning the matrix invalidates
it, and its outcome at that revision is preserved in the packet instead.

Each stage reports its own failure rather than raising, because a packet with
one corrupted payload fails several stages and the list is the finding.

## One validated ledger index, for all five decisions

`verify`, `due`, `assemble`, `--supersedes` and `replay` consult
`select.ledger_index`. They used to consult four different things, and one
archive gave five different answers.

A record vouches for an object only if it **names that object**: the right
kind, the id the object's location and content oblige it to carry, the path it
is actually at, and the digest its bytes hash to. `canonical_identity` derives
that identity from where the object sits — a raw object's id is its own
digest, a file under `receipts/` is a receipt, one under `incomplete/` is an
attempt — so a log line naming a *different* object cannot stand in for this
one however well its path and digest match.

### A log that disagrees with itself

A repeated `(kind, id)` is examined, not overwritten:

| the two lines | result |
| --- | --- |
| same path, same digest | an identical retry; kept |
| anything else disagrees | a contradiction; the key resolves to **nothing** |

Keeping the last line made the **order** decide: a conflicting digest placed
before the valid record left the month reading complete, and the same line
after it refused. Neither line is trustworthy, so no decision gets to settle
it by picking a side. A contradictory ledger is its own disposition in `due`,
separate from an unreadable one — they are different faults and send an
operator looking in different places.

## Structure is checked before anything is credited

Capture runs `observations()`, the parser assembly runs, rather than a second
copy of its rules.

The per-month check asks whether the months the capture was *for* hold one
usable value each. A numeric target year, an `M13` annual average, an invalid
`M14` period and a contradictory duplicate of an earlier month all sit outside
those months, so it never looked at any of them: four captures exited 0, `due`
called the period complete, and only assembly refused — days after the window
to re-request had closed. The rules were not missing; they were asked too late
to act on.

A refused capture still archives the bytes as evidence, logs a partial receipt
as an `attempt` under `incomplete/`, credits nothing, and `due` names the
vintage problem in both the table and the JSON with the instruction to
re-request.

## Succession verifies every ancestor

`--supersedes` walks the whole chain and verifies each generation's own ledger
record and every member it rests on, before anything is written. Verifying
only the immediate predecessor let a third version seal over a grandparent
whose record had been removed, while `verify` exited 3 both before and after.
A cycle, a generation missing from the archive, and an ancestor belonging to
another month each get their own named refusal.

`revision_basis` is generated from the same `provenance` the confirmation
fields use. It said "an attributed published reference" whatever the reference
was, so one manifest described a published reference while its own structured
provenance recorded `derived_from_capture` — two readers, opposite
conclusions, depending which they trusted.

## An expected-results file is validated before anything runs

Parsing is not validating. A null specification let the comparator reach into
it and the process died with an `AttributeError` traceback and exit 1; a NaN
in one inflation contribution is not greater than the tolerance, so the pair
was recorded as agreeing — exit 0, `agrees: true`, and a written report.

Every specification must be a non-empty object and every nested numeric field
finite, checked before any calculation or write, with a named diagnostic and
exit 2. The comparator **independently** refuses non-finite operands and
reports them as `nonfinite` differences with their paths, because one guard in
the caller is one guard.

An invalid input and a genuine disagreement stay distinguishable: a refusal is
exit 2 and writes nothing; a disagreement is exit 3 and writes its report.

## An external report has its own identity

An archive object is written once, so a second record under its identity is a
contradiction and stays fatal in either order. An **external report is not an
archive object**: a replay may legitimately be saved more than once for one
assembly — an ordinary report and a cross-interpreter one, or the same report
copied to a second destination — and each is another true statement about that
assembly, not a competing claim about one immutable thing.

Round five keyed every kind by `(kind, id)`, and a report was logged under the
id of the assembly it describes. The cost needed no corrupted input: on a clean
restored archive, saving one further legitimate report made `verify` exit 3,
`replay` exit 2 and `due` exit 2, and a valid month lost its calendar credit.

A report is now logged as `<assembly>#<digest>`, with `assembly_id` in its own
field, and the index keys external reports by content:

| | |
| --- | --- |
| two different reports of one assembly | two records |
| the same bytes recorded twice | one record, an identical retry |
| a record written before the identity existed | keyed the same way, meaning preserved |

No ledger line is ever removed to make an archive verify. The diagnostic for a
real disagreement now reads `path` as well as `relative_path`, because an
external report carries the former and both sides used to print as `None`.

## A damaged ledger refuses, in every consumer's voice

Shape is checked **at the reader**, once, so `verify`, `due`, `assemble`,
`--supersedes` and `replay` all refuse the same way and all name the damaged
line. Valid JSON is not yet a record: a bare `null` parses cleanly and used to
travel as far as `.get()`, where each consumer died with an `AttributeError`.

A read failure is handled **before** contradictions are consulted: a ledger
that could not be read has no index to disagree with itself, and reporting a
disagreement would describe a comparison that never happened. Round five bound
`contradictions` only inside the `try`, so a truncated final line exited 1 with
an `UnboundLocalError` where it had previously given a controlled refusal.

Assembly stops too. Its receipt scan caught every ledger exception and carried
on with an empty index — asking the filesystem a question only the ledger can
answer, which is the defect that scan exists to close — so a record missing its
fields was refused by `verify` and `due` and sealed by `assemble`.

## The comparison keys on structure, not on how a path prints

Flattened paths are **tuples** of steps: dict keys as strings, list positions
as integers. Rendering happens on the way out, for the reader, never on the way
in.

Rendering first made two locations share one key. A dict key spelled
`inflation_contributions[0].contribution` produces exactly the text the real
nested leaf produces, so one overwrote the other, and a baseline contribution
changed to 99 with the old value under that literal key gave **exit 0 with
`agrees: true`** — agreement about a number the comparison never looked at.
`("inflation_contributions", 0, "contribution")` and
`("inflation_contributions[0].contribution",)` are different paths whatever
they look like printed.

### The whole document is validated before anything runs

| refused, exit 2, nothing written | why |
| --- | --- |
| a missing or unexpected specification | a comparison against half a document is not a comparison |
| a specification that is not a result set | the fault is in the question, not the results |
| a leaf that carries no number | `None` is not a value to compare |
| a non-finite value, or an integer with no float | `10**400` is finite as an integer and died inside `float()` |
| a field name that reads as a path elsewhere | two printed paths cannot mean two things each |

A genuine disagreement stays distinct: **exit 3** with its report, against a
refusal's **exit 2** with nothing written at all.

## No value offered to the reader is discarded

`json.loads` resolves a repeated key by keeping the last entry. That is the
documented behaviour of the decoder and it is the right behaviour for
configuration. It is the wrong behaviour for evidence, because a document can
then offer two values for one field and be read as offering one, with nothing
in the result to show that anything was dropped.

Every document this tool treats as evidence — the custody ledger and the
expected-results file — is decoded through `dmi_capture.strictjson`, which
refuses a repeated key at any depth and names the field.

A duplicate key is never a recoverable reading. Both values were written, only
one can be meant, and picking either is exactly the silent repair the custody
log exists to prevent. The refusals are `CAPTURE_LOG_CORRUPT` for a ledger
line and `CAPTURE_EXPECTED_DUPLICATE_FIELD` for a comparison, both at exit 2,
and both before anything is credited or written.

The decoder names the field and not the location. The caller knows where it
is reading — a ledger names the damaged line, a comparison names the file —
and a path reported by a function that cannot determine it would be a guess
dressed as evidence.

## A malformed question is not a finding about the results

An exit 3 says the archive disagrees with an expectation. A document that is
missing a quintile, missing its summary metrics, or carrying a null where a
number or an identifier belongs supports no statement about the archive at
all, and recording one as a disagreement puts a finding in the custody log
that no evidence backs.

Before any calculation runs, an expected-results document must have:

* both specifications present and named;
* each specification holding `dmi_by_group`, `inflation_contributions` and a
  non-empty `summary_metrics`;
* every row carrying every leaf the comparison, the ranking and the displayed
  view read;
* numbers where numbers belong and non-empty strings where identifiers belong;
* the five quintiles of `RESULT_GROUPS`, in order, and contributions covering
  exactly those groups.

Cardinality is checked because self-consistency cannot catch a dropped
quintile: a shorter list compares equal to itself perfectly well.
`RESULT_GROUPS` records what the calculator produces, and a test asserts the
tuple against a real replay, so the constant cannot drift stale while looking
authoritative.

## A record that contradicts itself is not credit

A new report record carries three statements about its own subject: the
`assembly_id` field, and both halves of its `<assembly_id>#<sha256>` identity.
The index keys external reports by digest alone, so a record changed in only
one of those places used to verify cleanly.

All three must agree, checked against the record itself with nothing read from
outside the ledger, reported against the line that holds it, and before the
record grants credit or anything is written. Identities written before the
convention existed carry no `#` and are untouched, as are raw objects,
receipts, attempts and assemblies.

## A damaged record is read, not run into

The ledger is read as bytes and decoded here, so a damaged byte arrives as an
`IntegrityError` naming the log rather than escaping as a `UnicodeDecodeError`
from under whichever consumer touched the file first. A `relative_path` or
`path` that is not a string is refused at the reader: a record whose location
is not a path cannot name what it vouches for, which is the whole content of
the record.

`verify`'s sweep reads the raw lines rather than the validated index, because
it must notice a line the index dropped. It must not then *use* one. A record
the shape check rejected is reported through the contradictions it already
raised and then skipped, rather than reported twice or indexed as though it
were sound.
