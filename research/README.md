# `research/` — bounded research code and results

Nothing in this directory is published, approved, activated or deployed.

- No workflow in `.github/` deploys it. `deploy_production.yml` triggers on
  `data/outputs/**`, `web/**`, `deploy/**` and three named scripts; `research/`
  matches none of them.
- `scripts/prepare_deployment.py` discovers what to stage from the manifests in
  `data/outputs/`, not from a directory walk of the repository, so nothing here
  can reach the staged site.
- Every artifact these packages write carries `"research_only": true` and a
  notice stating the publication hold.

Research code reads published artifacts and frozen fixtures. It never writes
into `data/`, `deploy/`, `web/`, `registry/` or `schemas/`, and it refuses to
overwrite any file that already exists in a directory it is pointed at.

Nothing under `research/` makes a network request, in a test or in a normal
run. Where an external reference is needed it is committed, attributed and
checksummed under [`inputs/`](inputs/).

| directory | what it holds |
| --- | --- |
| [`ce_weight_impact/`](ce_weight_impact/) | the study package |
| [`inputs/`](inputs/) | attributed external reference rows, with a checksum |
| [`results/`](results/) | dated outputs for a frozen snapshot |
| [`drafts/`](drafts/) | drafts for human review. **None is posted or authorized** |

## `ce_weight_impact`

Measures what the 2023 CE expenditure-weight correction changes, over the 19
cases discussed in [dmianalysis/dmi#50](https://github.com/dmianalysis/dmi/pull/50)
and over the whole published calendar.

```
python -m research.ce_weight_impact --snapshot-root . --out-dir /path/to/new/dir
```

Offline, deterministic, and reads only files under the snapshot root. Two runs
on one snapshot produce byte-identical `results.json`, `history_months.json`,
`evidence_inventory.json` and `data_dictionary.json`; timestamps and machine
detail go to `run_metadata.json`, which is written only with
`--with-run-metadata`.

The findings are in
[`docs/engineering/CE_WEIGHT_IMPACT_RESEARCH.md`](../docs/engineering/CE_WEIGHT_IMPACT_RESEARCH.md).
The results for the frozen snapshot are in
[`results/2026-12-19-fc4e39f/`](results/2026-12-19-fc4e39f/).

A run is either the **verified study** or a **diagnostic run**, and it says
which. Verified means the hashed inventory of all 214 inputs matches, to the
byte, the one the study was verified on, with no declared override. Anything
else is diagnostic: it reports everything it can from the inputs actually
present and emits no dated correction text, because a dated finding belongs to
the population and inputs it was established on and an altered root does not
inherit it.
