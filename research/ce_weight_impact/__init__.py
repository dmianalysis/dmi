"""Measure what the 2023 CE weight correction changes, and how far back.

Three 2023 quintile weight vectors are compared:

``P``
    The as-published weight set in ``data/curated/weights_by_group_2023.json``.
    It is the sole operationally recognized identity and is treated here as
    immutable: this package never writes it and never proposes a replacement.
``C``
    The technical correction under the reviewed written mapping: each CE
    expenditure counted once, and ``Telephone services`` transferred from
    Housing to Education and communication.
``A``
    The selected successor methodology. ``A`` starts from ``C``, includes CE
    ``Alcoholic beverages`` once alongside Food inside Food and beverages, and
    renormalizes all eight weights within each quintile.

``A`` is inactive. ``C`` is unapproved. The publication hold is in force. This
package is a measurement instrument, not an activation path: it reads
published artifacts and frozen fixtures, and writes research-only results into
a directory the caller names.
"""

from .vectors import (
    CATEGORY_IDS,
    GROUP_IDS,
    VECTOR_IDS,
    WeightVector,
    load_vectors,
)
from .snapshot import MixedSnapshotError, Snapshot, SnapshotError, load_snapshot
from .inversion import (
    InversionError,
    ImpliedRelatives,
    implied_log_relatives,
)
from .metrics import CaseScores, DisplayRule, Ranking, score_vector, summarize
from .artifacts import (
    ArtifactError,
    ReleaseArtifact,
    build_case_population,
    discover_artifacts,
)

__all__ = [
    "CATEGORY_IDS",
    "GROUP_IDS",
    "VECTOR_IDS",
    "WeightVector",
    "load_vectors",
    "MixedSnapshotError",
    "Snapshot",
    "SnapshotError",
    "load_snapshot",
    "InversionError",
    "ImpliedRelatives",
    "implied_log_relatives",
    "CaseScores",
    "DisplayRule",
    "Ranking",
    "score_vector",
    "summarize",
    "ArtifactError",
    "ReleaseArtifact",
    "build_case_population",
    "discover_artifacts",
]
