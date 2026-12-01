"""
mem20-ce Memory Engine

Hard invariants enforced at the lowest write and index paths:

1. Grounded and simulated partitions never mix.
2. Vector / BM25 indexes are grounded-only; simulated content is refused.
3. remember() is grounded-only by default.
4. Promotion requires recognised evidence (external confirmation or
   structured prediction-error evidence); a bare note or boolean is refused.
5. contamination_rate is 0.0 on a clean store — and a store whose records
   carry a missing or invalid epistemic status is NOT a clean store.
6. Index drift is reported, never silently accepted.
7. Reads never write the ledger.
8. Every record carries a declared epistemic basis from the core vocabulary
   (memory_engine EPISTEMIC_STATUSES); the engine refuses an undeclared
   basis rather than defaulting it.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence


class ContaminationError(Exception):
    """Raised when simulated content would enter a grounded index."""


class PromotionError(Exception):
    """Raised when promotion is attempted without evidence."""


class PartitionError(Exception):
    """Raised on invalid origin/partition tags."""


# Epistemic vocabulary — mirrors the mem20 core
# (memory_engine/api.py EPISTEMIC_STATUSES). "fact" is NOT a core status:
# 0.1.x used it as the default; 0.2.0 reads legacy "fact" records as
# "unlabeled" so the audit flags them instead of silently upgrading them.
EPISTEMIC_STATUSES: tuple[str, ...] = (
    "observed",
    "inferred",
    "imagined",
    "user_stated",
    "hypothesis",
    "agent_generated",
)
UNLABELED = "unlabeled"


class EpistemicStatusError(ValueError):
    """Raised when a record is written with a status outside the vocabulary."""


def validate_epistemic_status(status: str) -> str:
    """Refuse an undeclared basis rather than defaulting it (core rule)."""
    if status not in EPISTEMIC_STATUSES:
        raise EpistemicStatusError(
            f"epistemic_status {status!r} is not in the core vocabulary "
            f"{list(EPISTEMIC_STATUSES)}"
        )
    return status


@dataclass
class Record:
    id: str
    content: str
    origin: str  # "grounded" | "simulated"
    tags: List[str] = field(default_factory=list)
    epistemic_status: str = "observed"  # one of EPISTEMIC_STATUSES
    created_at: float = field(default_factory=time.time)
    evidence: Optional[Dict[str, Any]] = None
    promoted_from: Optional[str] = None
    promoted_to: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Record":
        data = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        # 0.1.x wrote epistemic_status="fact", which was never a core status.
        # Read it as "unlabeled" so the contamination audit flags the record
        # honestly instead of silently upgrading an undeclared basis.
        if data.get("epistemic_status") == "fact":
            data["epistemic_status"] = UNLABELED
        return cls(**data)


@dataclass
class ContaminationReport:
    contamination_rate: float
    grounded_count: int
    simulated_count: int
    violations: List[str] = field(default_factory=list)
    healthy: bool = True


@dataclass
class RecallResult:
    hits: List[Dict[str, Any]]
    healthy: bool
    diagnostic: Dict[str, Any] = field(default_factory=dict)


class MemoryEngine:
    """
    Append-only ledger + grounded-only indexes.

    Store layout under store_path:
      ledger.jsonl
      grounded/
      simulated/
      index_meta.json
    """

    def __init__(self, store_path: str | Path = "~/.mem20-ce/store"):
        self.store_path = Path(os.path.expanduser(str(store_path))).resolve()
        self.store_path.mkdir(parents=True, exist_ok=True)
        (self.store_path / "grounded").mkdir(exist_ok=True)
        (self.store_path / "simulated").mkdir(exist_ok=True)
        self.ledger_path = self.store_path / "ledger.jsonl"
        self.index_meta_path = self.store_path / "index_meta.json"
        self._grounded_ids: set[str] = set()
        self._simulated_ids: set[str] = set()
        self._load_state()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _load_state(self) -> None:
        if not self.ledger_path.exists():
            return
        with open(self.ledger_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    origin = entry.get("origin")
                    rid = entry.get("id")
                    if origin == "grounded" and rid:
                        self._grounded_ids.add(rid)
                    elif origin == "simulated" and rid:
                        self._simulated_ids.add(rid)
                except json.JSONDecodeError:
                    continue

    def _assert_grounded(self, record: Record) -> None:
        if record.origin != "grounded":
            raise ContaminationError(
                f"Refused: record {record.id} has origin={record.origin!r}; "
                "only grounded records may enter grounded indexes."
            )

    def _validate_partition(self, origin: str) -> None:
        if origin not in ("grounded", "simulated"):
            raise PartitionError(f"Invalid origin {origin!r}; must be 'grounded' or 'simulated'")

    def _append_ledger(self, record: Record, op: str = "remember") -> None:
        entry = record.to_dict()
        entry["op"] = op
        entry["ts"] = time.time()
        with open(self.ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _write_record_file(self, record: Record) -> None:
        partition = "grounded" if record.origin == "grounded" else "simulated"
        path = self.store_path / partition / f"{record.id}.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(record.to_dict(), f, indent=2, ensure_ascii=False)

    def _simple_score(self, query: str, content: str) -> float:
        """Tiny keyword overlap scorer for CE (no external deps)."""
        q = set(query.lower().split())
        c = set(content.lower().split())
        if not q:
            return 0.0
        return len(q & c) / len(q)

    # ------------------------------------------------------------------
    # Public write API
    # ------------------------------------------------------------------

    def remember(
        self,
        content: str,
        *,
        tags: Optional[Sequence[str]] = None,
        origin: str = "grounded",
        epistemic_status: str = "observed",
        evidence: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Store a grounded fact. origin must be grounded (default).

        ``epistemic_status`` must be one of the core vocabulary
        (EPISTEMIC_STATUSES); the default "observed" covers a fact the
        caller directly observed. Pass the real basis when it is known.
        """
        self._validate_partition(origin)
        validate_epistemic_status(epistemic_status)
        if origin != "grounded":
            raise PartitionError(
                "remember() is grounded-only. Use remember_simulated() for hypotheses."
            )
        rid = str(uuid.uuid4())
        record = Record(
            id=rid,
            content=content,
            origin="grounded",
            tags=list(tags or []),
            epistemic_status=epistemic_status,
            evidence=evidence,
        )
        self._assert_grounded(record)
        self._append_ledger(record)
        self._write_record_file(record)
        self._grounded_ids.add(rid)
        return rid

    def remember_simulated(
        self,
        content: str,
        *,
        tags: Optional[Sequence[str]] = None,
        epistemic_status: str = "hypothesis",
    ) -> str:
        """Store a simulated / hypothetical record. Never indexed for grounded recall."""
        validate_epistemic_status(epistemic_status)
        rid = str(uuid.uuid4())
        record = Record(
            id=rid,
            content=content,
            origin="simulated",
            tags=list(tags or []),
            epistemic_status=epistemic_status,
        )
        self._append_ledger(record)
        self._write_record_file(record)
        self._simulated_ids.add(rid)
        return rid

    def promote(
        self,
        record_id: str,
        *,
        evidence: Dict[str, Any],
    ) -> str:
        """
        Promote a simulated record to grounded.

        Gate (mirrors the core's Step 7.4 gate, behaviour-level). ``evidence``
        must carry either:
        - ``confirmation``: a non-empty external attestation string, or
        - ``prediction_error_evidence``: a dict with non-empty
          ``prediction_ref`` and ``observed_outcome``.
        A bare boolean, a free-text ``note`` (e.g. {"note": "trust me"}), or
        any other free-form dict is refused. The promoted record is stamped
        ``hypothesis`` — never "observed": CE has no predictions ledger, so
        it cannot verify a prediction resolution the way the core does, and
        it does not upgrade an attested claim to an observed one.
        """
        if not evidence or not isinstance(evidence, dict):
            raise PromotionError("Promotion requires a non-empty evidence dict")
        confirmation = evidence.get("confirmation")
        pe_evidence = evidence.get("prediction_error_evidence")
        if isinstance(confirmation, str) and confirmation.strip():
            gate = "confirmation"
        elif (
            isinstance(pe_evidence, dict)
            and str(pe_evidence.get("prediction_ref", "")).strip()
            and str(pe_evidence.get("observed_outcome", "")).strip()
        ):
            gate = "prediction_error"
        else:
            raise PromotionError(
                "Promotion requires recognised evidence: a non-empty "
                "'confirmation' string (external attestation), or "
                "'prediction_error_evidence' with non-empty 'prediction_ref' "
                "and 'observed_outcome'. A bare note or boolean flag is refused."
            )

        sim_path = self.store_path / "simulated" / f"{record_id}.json"
        if not sim_path.exists():
            raise PromotionError(f"No simulated record {record_id}")

        with open(sim_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        old = Record.from_dict(data)
        if old.promoted_to:
            raise PromotionError(
                f"Simulated record {record_id} already promoted to {old.promoted_to}"
            )

        new_id = str(uuid.uuid4())
        promoted = Record(
            id=new_id,
            content=old.content,
            origin="grounded",
            tags=old.tags,
            epistemic_status="hypothesis",
            evidence={"gate": gate, **evidence},
            promoted_from=record_id,
        )
        self._assert_grounded(promoted)
        self._append_ledger(promoted, op="promote")
        self._write_record_file(promoted)
        self._grounded_ids.add(new_id)
        # Immutable link back from the simulated original (core behaviour).
        old.promoted_to = new_id
        self._write_record_file(old)
        return new_id

    # ------------------------------------------------------------------
    # Public read API (reads never write)
    # ------------------------------------------------------------------

    def recall(self, query: str, k: int = 5) -> RecallResult:
        """Recall from grounded partition only.

        Misplaced or mislabelled files in the grounded dir are excluded from
        hits but SURFACED in the diagnostic (never silently skipped): a
        caller that only reads ``hits`` must still be able to see the store
        is polluted.
        """
        hits: List[Dict[str, Any]] = []
        misplaced: List[str] = []
        grounded_dir = self.store_path / "grounded"
        if grounded_dir.exists():
            scored = []
            for p in grounded_dir.glob("*.json"):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        rec = json.load(f)
                    if rec.get("origin") != "grounded":
                        misplaced.append(f"{p.name}:origin-{rec.get('origin')!r}")
                        continue
                    if rec.get("epistemic_status") not in EPISTEMIC_STATUSES:
                        misplaced.append(
                            f"{p.name}:invalid-epistemic-status-{rec.get('epistemic_status')!r}"
                        )
                        continue
                    score = self._simple_score(query, rec.get("content", ""))
                    if score > 0:
                        scored.append((score, rec))
                except (json.JSONDecodeError, OSError):
                    misplaced.append(f"{p.name}:unreadable")
                    continue
            scored.sort(key=lambda x: x[0], reverse=True)
            for score, rec in scored[:k]:
                hits.append({"score": score, "record": rec})

        drift = self._check_drift()
        return RecallResult(
            hits=hits,
            healthy=drift["healthy"] and not misplaced,
            diagnostic={
                "drift": drift,
                "query": query,
                "contamination_violations": misplaced,
            },
        )

    def contamination(self) -> ContaminationReport:
        """Audit for simulated content inside grounded indexes / files, and
        for records whose epistemic basis is missing or outside the core
        vocabulary.

        A store of records all stamped with an invalid status (e.g. the
        0.1.x default "fact") is NOT clean: it reports violations, never
        0.0/CLEAN.
        """
        violations: List[str] = []
        for partition in ("grounded", "simulated"):
            pdir = self.store_path / partition
            if not pdir.exists():
                continue
            for p in sorted(pdir.glob("*.json")):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        rec = json.load(f)
                except (json.JSONDecodeError, OSError):
                    violations.append(f"{partition}/{p.name}:unreadable")
                    continue
                origin = rec.get("origin")
                if origin != partition:
                    violations.append(
                        f"{partition}/{p.name}:origin-{origin!r}-in-{partition}-dir"
                    )
                status = rec.get("epistemic_status")
                if status not in EPISTEMIC_STATUSES:
                    violations.append(
                        f"{partition}/{p.name}:invalid-epistemic-status-{status!r}"
                    )

        # Also scan ledger for consistent tagging
        if self.ledger_path.exists():
            with open(self.ledger_path, "r", encoding="utf-8") as f:
                for i, line in enumerate(f, 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                        origin = entry.get("origin")
                        if origin not in ("grounded", "simulated"):
                            violations.append(f"ledger-line-{i}:bad-origin")
                        status = entry.get("epistemic_status")
                        if status not in EPISTEMIC_STATUSES:
                            violations.append(
                                f"ledger-line-{i}:invalid-epistemic-status-{status!r}"
                            )
                    except json.JSONDecodeError:
                        violations.append(f"ledger-line-{i}:parse-error")

        rate = 0.0 if not violations else min(1.0, len(violations) / max(1, len(self._grounded_ids)))
        return ContaminationReport(
            contamination_rate=rate,
            grounded_count=len(self._grounded_ids),
            simulated_count=len(self._simulated_ids),
            violations=violations,
            healthy=rate == 0.0 and not violations,
        )

    def health(self) -> Dict[str, Any]:
        cont = self.contamination()
        drift = self._check_drift()
        return {
            "healthy": cont.healthy and drift["healthy"],
            "contamination_rate": cont.contamination_rate,
            "grounded_count": cont.grounded_count,
            "simulated_count": cont.simulated_count,
            "drift": drift,
        }

    def _check_drift(self) -> Dict[str, Any]:
        """Compare ledger IDs vs on-disk partition files."""
        ledger_grounded = set(self._grounded_ids)
        disk_grounded = set()
        gdir = self.store_path / "grounded"
        if gdir.exists():
            for p in gdir.glob("*.json"):
                disk_grounded.add(p.stem)
        missing_on_disk = ledger_grounded - disk_grounded
        extra_on_disk = disk_grounded - ledger_grounded
        healthy = not missing_on_disk and not extra_on_disk
        return {
            "healthy": healthy,
            "missing_on_disk": sorted(missing_on_disk),
            "extra_on_disk": sorted(extra_on_disk),
            "stale_pointers": len(missing_on_disk) + len(extra_on_disk),
        }
