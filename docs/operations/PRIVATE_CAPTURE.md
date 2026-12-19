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
