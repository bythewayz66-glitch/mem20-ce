"""mem20-ce — Core Edition memory substrate."""

from .engine import (
    EPISTEMIC_STATUSES,
    UNLABELED,
    ContaminationReport,
    EpistemicStatusError,
    MemoryEngine,
    RecallResult,
    Mem20Error,
    PIIError,
    EpistemicVetoError,
    NotFoundError,
    BackendError,
    detect_pii,
)

__version__ = "6.0.0"
__all__ = [
    "MemoryEngine",
    "ContaminationReport",
    "RecallResult",
    "EpistemicStatusError",
    "EPISTEMIC_STATUSES",
    "UNLABELED",
    "Mem20Error",
    "PIIError",
    "EpistemicVetoError",
    "NotFoundError",
    "BackendError",
    "detect_pii",
    "__version__",
]
