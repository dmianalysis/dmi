# Private capture, sealing and offline replay

Collecting source data and reproducing a calculation are not publication. Both
are permitted while the [publication hold](PUBLICATION_HOLD.md) is in force, and
both happen **outside this repository**: outside the checkout, outside any
deployment tree, outside GitHub Actions.

```
python -m dmi_capture <command> --archive <private root> --receipt-log <path outside it>
```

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

# Record what exists so far, so "labor only" is a state rather than a gap
python -m dmi_capture --archive "$ARCHIVE" --receipt-log "$LOG" \
  assemble --period 2026-12

# Five days later, on CPI release day
python -m dmi_capture --archive "$ARCHIVE" --receipt-log "$LOG" \
  capture-prices --period 2026-12 --api-key-file "$BLS_API_KEY_FILE" \
  --source-release-date 2027-01-13

# Join them, and write the independent 18-cell reconciliation
python -m dmi_capture --archive "$ARCHIVE" --receipt-log "$LOG" \
  assemble --period 2026-12 --supersedes <partial id> \
  --reconciliation ~/private/reconciliation-2026-12.json

python -m dmi_capture --archive "$ARCHIVE" --receipt-log "$LOG" verify
python -m dmi_capture --archive "$ARCHIVE" --receipt-log "$LOG" \
  replay --assembly <assembly id> --output ~/private/replay-2026-12.json
```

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
  replay --assembly <id> --expected ~/private/private-calculation.json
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

## What this does not prove

The archive demonstrates **create-only writes and tamper detection locally**.
It does not provide write-once retention: nothing here stops someone with
filesystem access from deleting the tree. `verify` reports
`production_write_once_retention: unverified`, and will keep doing so until an
owner-controlled backend enforces retention independently. File permissions are
not proof — the owner can change them back — and neither is Git, which is
rewritable and does not hold the archive anyway.

One provenance limitation is recorded in every assembly rather than papered
over: `data/raw/` in this repository holds only `.gitkeep`, so the CE workbook
behind the approved 2023 weights is not present. The manifest records the
digest the approval record states and marks the workbook
`not_in_repository`. Provenance back to the workbook is **asserted by the
approval, not verified here**. To verify it, place the workbook privately at
that path and re-run `verify`.
