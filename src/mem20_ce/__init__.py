"""mem20-ce — Core Edition memory substrate."""

from .engine import (
    EPISTEMIC_STATUSES,
    UNLABELED,
    ContaminationReport,
    EpistemicStatusError,
    MemoryEngine,
    RecallResult,
)

__version__ = "0.2.0"
__all__ = [
    "MemoryEngine",
    "ContaminationReport",
    "RecallResult",
    "EpistemicStatusError",
    "EPISTEMIC_STATUSES",
    "UNLABELED",
    "__version__",
]
