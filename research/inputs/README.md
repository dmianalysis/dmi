# `research/inputs/` — attributed external reference rows

**Research only.** Nothing here is published, approved, activated or deployed,
and nothing here changes a published DMI observation.

These are not project inputs. `data/staging/` holds the project's own preserved
CPI files; this directory holds the small, attributed external reference needed
to settle a question about them offline.

## Why this exists

The preserved CPI files disagree about the category labelled `CPI_OTHER`.
`data/staging/cpi_levels_2023_2024.json` carries one set of levels for it and
the two later files carry another. The repository's own
[`registry/series_catalog_v0_1.json`](../../registry/series_catalog_v0_1.json)
maps `CPI_OTHER` to **`CUUR0000SAG`, "Other goods and services"**, and
`CPI_ALL_ITEMS` to **`CUUR0000SA0`, "All items"**. Deciding which file matches
the intended category needs both published series at full precision. That is
all this file contains.

## Integrity and provenance

- [`bls_cpi_u_other_vs_all_items_2023_2024.csv`](bls_cpi_u_other_vs_all_items_2023_2024.csv)
  — 48 cells: two series × 24 months, 2023-01 to 2024-12, with the release URL
  and table for each.
- [`SHA256SUMS.txt`](SHA256SUMS.txt) — verify with `shasum -a 256 -c`.
- [`MANIFEST.json`](MANIFEST.json) — identifiers, units, coverage,
  transformation and attribution.

Nine of the 48 cells were read verbatim from the cited BLS release pages during
the PR #51 revision. The other 39 rest on the independent reviewer's
transcription, and every row says which it is in its
`independently_verified` column.

A **second** independent review has since checked all 48 cells against the
twelve linked releases, Tables 1 and 3, and confirmed the transcription. That
is a separate confirmation and is recorded as one: the
`independently_verified` column still says which nine *this* project read
directly, because relabelling the other 39 would claim a provenance this
project does not have. Two independent readings agreeing is stronger evidence
than either alone, and neither is a project retrieval.

**This is external review evidence.** It does not reconstruct how the project
originally retrieved its inputs, and it does not recover a missing original raw
file.

Levels are recorded exactly as printed, with no transformation. The study forms
the 12-month log relative where it is used.

## No network

Nothing under `research/` makes a request. These rows are why: the category
question is answered from committed bytes, in tests and in the normal command
alike.

## Credit

- U.S. Bureau of Labor Statistics, CPI-U news release archive —
  <https://www.bls.gov/bls/news-release/cpi.htm>, and the twelve specific
  releases cited row by row.
- Thomas C. Williams, *The Distributional Misery Index*, v0.4.6 —
  <https://zenodo.org/records/21881671>, especially §§8.3–8.4.
- The independent review of PR #51 at `204f7f5`, which transcribed the rows and
  established the category substitution.
