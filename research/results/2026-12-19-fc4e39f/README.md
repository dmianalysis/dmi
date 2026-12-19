# `ce_weight_impact` at `fc4e39f` — 2026-12-19, first revision

**Research only.** Nothing here is published, approved, activated or deployed.
P remains the sole operationally recognized weight identity; C is unapproved;
A is the selected successor methodology and is inactive pending separate
authorization; the publication hold is in force. These numbers do not restate
any published DMI observation.

Snapshot: `fc4e39f5d1c913f5ed51844492c13d7abb7f975a`, the merge of
[dmianalysis/dmi#50](https://github.com/dmianalysis/dmi/pull/50) into `main`.
The pull request's branch head was `becf094ccfc3b318f24ad166c8f326ee3d020799`;
the merge is the comparison snapshot, not the head.

| file | what it holds |
| --- | --- |
| `results.json` | the whole study except the per-month history: the 19-case audit, the PR #50 adjudication, the display-rule study, the September-to-November endpoints, the historical coverage and impact aggregates, the input-category comparison, the history-wide category attribution, the snapshot inventory and mode, and the three weight vectors |
| `history_months.json` | one record per observed calendar month, all three vectors and all three comparisons |
| `evidence_inventory.json` | one flat row per calendar month: what supports it, from where, and how exactly P was recovered. Gap months included |
| `data_dictionary.json` | every key, metric, legacy field, evidence basis and tolerance, defined |

Regenerate with:

```
python -m research.ce_weight_impact \
    --snapshot-root /path/to/a/checkout/of/fc4e39f \
    --out-dir /path/to/a/new/empty/directory
```

The four files above are deterministic: a second run on the same snapshot
produces them byte for byte. The command refuses to write over a file that is
already there.

These files were regenerated for the first revision of
[dmianalysis/dmi#51](https://github.com/dmianalysis/dmi/pull/51). The snapshot
is the same commit; what changed is the study, under `schema_version` 1.1.0:

- two judgments per month, kept apart — whether the computation reproduces, and
  whether its inputs are the series the registry maps the category to
- `input_category_comparison`: the `CPI_OTHER` substitution measured under
  fixed P, reported apart from every weight comparison
- `category_attribution` over the whole calendar rather than the 19 manifest
  cases, with group-identity analysis
- `signed_median_direction_reversals` under all three contrasts
- `snapshot.mode`: verified study or diagnostic run, and
  `pr50_adjudication.population_check`, which together gate the dated
  correction text
- `artifact_unavailable` as an evidence basis
- the `weights_vintage_verified` verdict is a stable token; its residual moved
  to `weights_vintage_verification_detail`, so the file no longer depends on
  the machine that produced it

The findings are in
[`../../../docs/engineering/CE_WEIGHT_IMPACT_RESEARCH.md`](../../../docs/engineering/CE_WEIGHT_IMPACT_RESEARCH.md).
