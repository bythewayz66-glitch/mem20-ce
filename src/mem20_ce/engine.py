"""
mem20-ce 6.0 Core Edition Memory Engine. Memory engine only.

Invariants: grounded/simulated never mix; declared epistemic basis only
(unlabeled refused; imagined/hypothesis/agent_generated vetoed from
grounded without evidence, #598); PII guard refusing SSN/payment-card
unredacted (#598); one store for ledger/files/dedupe/consolidate/export/
import (#596); bitemporal valid+recorded time queryable (#597); honest
errors with stable codes (#599); fsync before ack, atomic record writes;
reads never write; no phantom backends (#574).
"""
from __future__ import annotations
import hashlib, json, math, os, re, time, uuid
from collections import Counter
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

__version__ = "6.0.0"
AVAILABLE_BACKENDS = ("jsonl",)

class Mem20Error(Exception):
    code = "mem20_error"
    def __init__(self, message, *, code=None):
        super().__init__(message)
        if code: self.code = code
    def to_dict(self): return {"error": str(self), "code": self.code, "is_error": True}
class ContaminationError(Mem20Error): code = "contamination"
class PromotionError(Mem20Error): code = "promotion_refused"
class PartitionError(Mem20Error, ValueError): code = "partition"
class PIIError(Mem20Error, ValueError): code = "pii_refused"
class EpistemicVetoError(Mem20Error, ValueError): code = "epistemic_veto"
class NotFoundError(Mem20Error, KeyError): code = "not_found"
class BackendError(Mem20Error, ValueError): code = "backend_unavailable"
class EpistemicStatusError(Mem20Error, ValueError): code = "epistemic_status"

EPISTEMIC_STATUSES = ("observed","inferred","imagined","user_stated","hypothesis","agent_generated")
UNLABELED = "unlabeled"
GROUNDED_VETO_STATUSES = ("imagined","hypothesis","agent_generated")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_CARD_RE = re.compile(r"\b(?:\d[ -]?){13,16}\d\b")
_ENTITY_RE = re.compile(r"\b[A-Z][a-zA-Z0-9]+(?: [A-Z][a-zA-Z0-9]+)*\b")
_TOKEN_RE = re.compile(r"[a-z0-9]+")

def _luhn_ok(digits):
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt: d = d*2-9 if d*2 > 9 else d*2
        total += d; alt = not alt
    return total % 10 == 0

def detect_pii(content):
    kinds = []
    if _SSN_RE.search(content): kinds.append("ssn")
    for m in _CARD_RE.finditer(content):
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            kinds.append("payment_card"); break
    return kinds

def validate_epistemic_status(status):
    if status not in EPISTEMIC_STATUSES:
        raise EpistemicStatusError(f"epistemic_status {status!r} is not in the core vocabulary {list(EPISTEMIC_STATUSES)}; undeclared basis refused, not defaulted")
    return status

def _content_hash(content, namespace, origin):
    return hashlib.sha256(f"{origin}\0{namespace}\0{content}".encode()).hexdigest()

def extract_entities(content):
    seen, out = set(), []
    for m in _ENTITY_RE.finditer(content):
        e = m.group(0).strip()
        if e.lower() not in seen and len(e) > 2:
            seen.add(e.lower()); out.append(e)
    return out

def _tokens(text): return _TOKEN_RE.findall(text.lower())

@dataclass
class Record:
    id: str
    content: str
    origin: str
    tags: List[str] = field(default_factory=list)
    epistemic_status: str = "observed"
    created_at: float = field(default_factory=time.time)
    evidence: Optional[Dict[str, Any]] = None
    promoted_from: Optional[str] = None
    promoted_to: Optional[str] = None
    namespace: str = "default"
    valid_from: Optional[float] = None
    valid_to: Optional[float] = None
    recorded_at: float = field(default_factory=time.time)
    entities: List[str] = field(default_factory=list)
    links: List[str] = field(default_factory=list)
    content_hash: str = ""
    deleted: bool = False
    def to_dict(self): return asdict(self)
    @classmethod
    def from_dict(cls, d):
        data = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        if data.get("epistemic_status") == "fact": data["epistemic_status"] = UNLABELED
        rec = cls(**data)
        if not rec.content_hash: rec.content_hash = _content_hash(rec.content, rec.namespace, rec.origin)
        if not rec.entities: rec.entities = extract_entities(rec.content)
        return rec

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
    def __init__(self, store_path="~/.mem20-ce/store", *, backend="jsonl"):
        if backend not in AVAILABLE_BACKENDS:
            raise BackendError(f"backend {backend!r} does not exist in mem20-ce 6.0; available backends: {list(AVAILABLE_BACKENDS)} (no phantom backends, #574)")
        self.backend = backend
        self.store_path = Path(os.path.expanduser(str(store_path))).resolve()
        self.store_path.mkdir(parents=True, exist_ok=True)
        (self.store_path / "grounded").mkdir(exist_ok=True)
        (self.store_path / "simulated").mkdir(exist_ok=True)
        self.ledger_path = self.store_path / "ledger.jsonl"
        self.index_meta_path = self.store_path / "index_meta.json"
        self._grounded_ids, self._simulated_ids, self._deleted_ids = set(), set(), set()
        self._hash_index = {}
        self._load_state()

    @staticmethod
    def _fsync_dir(path):
        try:
            fd = os.open(path, os.O_RDONLY)
            try: os.fsync(fd)
            finally: os.close(fd)
        except OSError: pass

    def _load_state(self):
        if not self.ledger_path.exists(): return
        for line in self.ledger_path.read_text(encoding="utf-8").splitlines():
            if not line.strip(): continue
            try: entry = json.loads(line)
            except json.JSONDecodeError: continue
            rid, origin, op = entry.get("id"), entry.get("origin"), entry.get("op")
            if not rid: continue
            if op == "forget":
                self._deleted_ids.add(rid); self._grounded_ids.discard(rid); self._simulated_ids.discard(rid); continue
            if origin == "grounded": self._grounded_ids.add(rid)
            elif origin == "simulated": self._simulated_ids.add(rid)
            h = entry.get("content_hash") or _content_hash(entry.get("content",""), entry.get("namespace","default"), origin or "")
            self._hash_index.setdefault(h, rid)

    def _assert_grounded(self, record):
        if record.origin != "grounded":
            raise ContaminationError(f"Refused: record {record.id} has origin={record.origin!r}; only grounded records may enter grounded indexes.")
    def _validate_partition(self, origin):
        if origin not in ("grounded","simulated"):
            raise PartitionError(f"Invalid origin {origin!r}; must be 'grounded' or 'simulated'")
    def _append_ledger(self, record, op="remember"):
        entry = record.to_dict(); entry["op"] = op; entry["ts"] = time.time()
        with open(self.ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n"); f.flush(); os.fsync(f.fileno())
    def _write_record_file(self, record):
        partition = "grounded" if record.origin == "grounded" else "simulated"
        path = self.store_path / partition / f"{record.id}.json"
        tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(record.to_dict(), f, indent=2, ensure_ascii=False); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path); self._fsync_dir(path.parent)
    def _guard_write(self, content, *, allow_pii, evidence):
        kinds = detect_pii(content)
        if kinds and not (allow_pii and evidence):
            raise PIIError(f"PII guard: content contains {kinds}; refused unredacted. Pass allow_pii=True with evidence to store deliberately (#598).")
    def _store(self, record, op="remember"):
        self._append_ledger(record, op=op); self._write_record_file(record)
        (self._grounded_ids if record.origin == "grounded" else self._simulated_ids).add(record.id)
        self._hash_index.setdefault(record.content_hash, record.id)
        return record.id

    def remember(self, content, *, tags=None, origin="grounded", epistemic_status="observed",
                 evidence=None, namespace="default", valid_from=None, valid_to=None,
                 entities=None, links=None, allow_pii=False, dedupe=True):
        self._validate_partition(origin); validate_epistemic_status(epistemic_status)
        if origin != "grounded":
            raise PartitionError("remember() is grounded-only. Use remember_simulated() for hypotheses.")
        if epistemic_status in GROUNDED_VETO_STATUSES and not evidence:
            raise EpistemicVetoError(f"epistemic veto: {epistemic_status!r} content may not enter grounded without evidence; use remember_simulated() then promote() (#598).")
        self._guard_write(content, allow_pii=allow_pii, evidence=evidence)
        h = _content_hash(content, namespace, "grounded")
        if dedupe and h in self._hash_index:
            existing = self._hash_index[h]
            if existing in self._grounded_ids and existing not in self._deleted_ids: return existing
        now = time.time()
        record = Record(id=str(uuid.uuid4()), content=content, origin="grounded", tags=list(tags or []),
            epistemic_status=epistemic_status, evidence=evidence, namespace=namespace,
            valid_from=valid_from if valid_from is not None else now, valid_to=valid_to, recorded_at=now,
            entities=list(entities) if entities is not None else extract_entities(content),
            links=list(links or []), content_hash=h)
        self._assert_grounded(record)
        return self._store(record)

    def remember_simulated(self, content, *, tags=None, epistemic_status="hypothesis",
                           namespace="default", valid_from=None, valid_to=None, entities=None,
                           links=None, allow_pii=False, evidence=None):
        validate_epistemic_status(epistemic_status)
        self._guard_write(content, allow_pii=allow_pii, evidence=evidence)
        now = time.time()
        record = Record(id=str(uuid.uuid4()), content=content, origin="simulated", tags=list(tags or []),
            epistemic_status=epistemic_status, namespace=namespace,
            valid_from=valid_from if valid_from is not None else now, valid_to=valid_to, recorded_at=now,
            entities=list(entities) if entities is not None else extract_entities(content),
            links=list(links or []), content_hash=_content_hash(content, namespace, "simulated"))
        return self._store(record)

    def promote(self, record_id, *, evidence):
        if not evidence or not isinstance(evidence, dict):
            raise PromotionError("Promotion requires a non-empty evidence dict")
        confirmation, pe = evidence.get("confirmation"), evidence.get("prediction_error_evidence")
        if isinstance(confirmation, str) and confirmation.strip(): gate = "confirmation"
        elif isinstance(pe, dict) and str(pe.get("prediction_ref","")).strip() and str(pe.get("observed_outcome","")).strip(): gate = "prediction_error"
        else: raise PromotionError("Promotion requires recognised evidence: non-empty 'confirmation', or 'prediction_error_evidence' with 'prediction_ref' and 'observed_outcome'. A bare note or boolean is refused.")
        sim_path = self.store_path / "simulated" / f"{record_id}.json"
        if not sim_path.exists(): raise PromotionError(f"No simulated record {record_id}")
        old = Record.from_dict(json.loads(sim_path.read_text(encoding="utf-8")))
        if old.promoted_to: raise PromotionError(f"Simulated record {record_id} already promoted to {old.promoted_to}")
        promoted = Record(id=str(uuid.uuid4()), content=old.content, origin="grounded", tags=old.tags,
            epistemic_status="hypothesis", evidence={"gate": gate, **evidence}, promoted_from=record_id,
            namespace=old.namespace, valid_from=old.valid_from, valid_to=old.valid_to, recorded_at=time.time(),
            entities=old.entities, links=old.links, content_hash=_content_hash(old.content, old.namespace, "grounded"))
        self._assert_grounded(promoted); self._store(promoted, op="promote")
        old.promoted_to = promoted.id; self._write_record_file(old)
        return promoted.id

    def forget(self, record_id, *, reason=""):
        for partition in ("grounded","simulated"):
            path = self.store_path / partition / f"{record_id}.json"
            if path.exists():
                rec = Record.from_dict(json.loads(path.read_text(encoding="utf-8"))); rec.deleted = True
                self._append_ledger(rec, op="forget"); path.unlink(); self._fsync_dir(path.parent)
                self._grounded_ids.discard(record_id); self._simulated_ids.discard(record_id)
                self._deleted_ids.add(record_id); self._hash_index.pop(rec.content_hash, None)
                return {"forgotten": record_id, "partition": partition, "reason": reason, "is_error": False}
        raise NotFoundError(f"No record {record_id} to forget")
    delete = forget

    def _all_records(self, partition):
        out, pdir = [], self.store_path / partition
        if pdir.exists():
            for p in sorted(pdir.glob("*.json")):
                try: rec = json.loads(p.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError): continue
                if rec.get("id") in self._deleted_ids or rec.get("deleted"): continue
                out.append(rec)
        return out

    def get(self, record_id):
        for partition in ("grounded","simulated"):
            path = self.store_path / partition / f"{record_id}.json"
            if path.exists(): return json.loads(path.read_text(encoding="utf-8"))
        raise NotFoundError(f"No record {record_id}")

    def _hybrid_score(self, query, content, corpus):
        q_tokens, c_tokens = _tokens(query), _tokens(content)
        if not q_tokens or not c_tokens: return 0.0
        if query.strip().lower() == content.strip().lower(): return 100.0
        exact = 2.0 if query.strip().lower() in content.lower() else 0.0
        tf, n, bm25 = Counter(c_tokens), max(1, len(corpus)), 0.0
        for t in set(q_tokens):
            if t not in tf: continue
            df = sum(1 for doc in corpus if t in _tokens(doc))
            idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
            bm25 += idf * (tf[t] * 2.2) / (tf[t] + 1.2)
        def ngrams(s):
            s = s.lower(); return Counter(s[i:i+3] for i in range(max(0, len(s)-2)))
        qg, cg = ngrams(query), ngrams(content)
        dot = sum(qg[g] * cg[g] for g in qg)
        norm = math.sqrt(sum(v*v for v in qg.values())) * math.sqrt(sum(v*v for v in cg.values()))
        return bm25 + (dot/norm if norm else 0.0) + exact

    @staticmethod
    def _parse_filter(filter_expr):
        out = {}
        if not filter_expr: return out
        allowed = {"tag","namespace","status","origin","entity"}
        for part in re.split(r"\s+AND\s+", filter_expr.strip()):
            m = re.match(r"^(\w+)=(.+)$", part.strip())
            if not m or m.group(1) not in allowed:
                raise Mem20Error(f"invalid filter_expr term {part!r}; allowed keys {sorted(allowed)} as key=value ANDed (#576)", code="filter_expr")
            out[m.group(1)] = m.group(2).strip().strip("'\"")
        return out

    @staticmethod
    def _matches(rec, filt):
        if "tag" in filt and filt["tag"] not in rec.get("tags", []): return False
        if "namespace" in filt and rec.get("namespace","default") != filt["namespace"]: return False
        if "status" in filt and rec.get("epistemic_status") != filt["status"]: return False
        if "origin" in filt and rec.get("origin") != filt["origin"]: return False
        if "entity" in filt and filt["entity"] not in rec.get("entities", []): return False
        return True

    def recall(self, query, k=5, *, namespace=None, as_of=None, recorded_as_of=None, filter_expr=None):
        filt = self._parse_filter(filter_expr)
        if namespace: filt["namespace"] = namespace
        records, misplaced = [], []
        for rec in self._all_records("grounded"):
            if rec.get("origin") != "grounded":
                misplaced.append(f"{rec.get('id')}:origin-{rec.get('origin')!r}"); continue
            if rec.get("epistemic_status") not in EPISTEMIC_STATUSES:
                misplaced.append(f"{rec.get('id')}:invalid-epistemic-status-{rec.get('epistemic_status')!r}"); continue
            if not self._matches(rec, filt): continue
            if as_of is not None:
                vf, vt = rec.get("valid_from"), rec.get("valid_to")
                if vf is not None and as_of < vf: continue
                if vt is not None and as_of > vt: continue
            if recorded_as_of is not None and rec.get("recorded_at", 0) > recorded_as_of: continue
            records.append(rec)
        corpus = [r.get("content","") for r in records]
        scored = [(self._hybrid_score(query, r.get("content",""), corpus), r) for r in records]
        scored = sorted([(s,r) for s,r in scored if s > 0], key=lambda x: x[0], reverse=True)
        drift = self._check_drift()
        return RecallResult(hits=[{"score": s, "record": r} for s,r in scored[:k]],
            healthy=drift["healthy"] and not misplaced,
            diagnostic={"drift": drift, "query": query, "contamination_violations": misplaced,
                        "as_of": as_of, "recorded_as_of": recorded_as_of, "filter": filt})

    def search_text(self, query, k=10, *, filter_expr=None, namespace=None):
        return self.recall(query, k=k, namespace=namespace, filter_expr=filter_expr)

    def graph_neighbors(self, entity, *, depth=1):
        records = self._all_records("grounded")
        by_entity = {}
        for r in records:
            for e in r.get("entities", []): by_entity.setdefault(e, []).append(r["id"])
        seen, frontier, found = set(), {entity}, set()
        for _ in range(max(1, depth)):
            nxt = set()
            for e in frontier:
                if e in seen: continue
                seen.add(e)
                for rid in by_entity.get(e, []):
                    found.add(rid)
                    rec = next(r for r in records if r["id"] == rid)
                    nxt.update(rec.get("entities", [])); found.update(rec.get("links", []))
            frontier = nxt - seen
        return {"entity": entity, "depth": depth, "entities": sorted(seen),
                "record_ids": sorted(found), "records": [r for r in records if r["id"] in found]}
    traverse = graph_neighbors

    def dedupe(self):
        seen, duplicates = {}, []
        for partition in ("grounded","simulated"):
            for rec in self._all_records(partition):
                h = rec.get("content_hash") or _content_hash(rec.get("content",""), rec.get("namespace","default"), partition)
                if h in seen: duplicates.append({"id": rec["id"], "duplicate_of": seen[h]})
                else: seen[h] = rec["id"]
        return {"unique": len(seen), "duplicates": duplicates, "duplicate_count": len(duplicates)}

    def consolidate(self):
        report, removed = self.dedupe(), []
        for dup in report["duplicates"]:
            try:
                self.forget(dup["id"], reason=f"consolidate: duplicate of {dup['duplicate_of']}"); removed.append(dup["id"])
            except NotFoundError: pass
        return {"removed": removed, "removed_count": len(removed), "unique_remaining": report["unique"]}

    def export_records(self, path):
        records = self._all_records("grounded") + self._all_records("simulated")
        path = Path(os.path.expanduser(str(path))); path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            for rec in records: f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush(); os.fsync(f.fileno())
        return {"exported": len(records), "path": str(path)}
    export = export_records

    def import_records(self, path):
        path = Path(os.path.expanduser(str(path)))
        if not path.exists(): raise NotFoundError(f"No import file {path}")
        imported = skipped = 0
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip(): continue
            try: data = json.loads(line)
            except json.JSONDecodeError: skipped += 1; continue
            rec = Record.from_dict(data)
            if rec.id in self._grounded_ids or rec.id in self._simulated_ids: skipped += 1; continue
            if rec.epistemic_status not in EPISTEMIC_STATUSES: skipped += 1; continue
            self._store(rec, op="import"); imported += 1
        return {"imported": imported, "skipped": skipped}
    import_ = import_records

    def namespaces(self):
        return sorted({r.get("namespace","default") for r in self._all_records("grounded") + self._all_records("simulated")})

    def contamination(self):
        violations = []
        for partition in ("grounded","simulated"):
            pdir = self.store_path / partition
            if not pdir.exists(): continue
            for p in sorted(pdir.glob("*.json")):
                try: rec = json.loads(p.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    violations.append(f"{partition}/{p.name}:unreadable"); continue
                if rec.get("id") in self._deleted_ids: continue
                if rec.get("origin") != partition:
                    violations.append(f"{partition}/{p.name}:origin-{rec.get('origin')!r}-in-{partition}-dir")
                if rec.get("epistemic_status") not in EPISTEMIC_STATUSES:
                    violations.append(f"{partition}/{p.name}:invalid-epistemic-status-{rec.get('epistemic_status')!r}")
        if self.ledger_path.exists():
            for i, line in enumerate(self.ledger_path.read_text(encoding="utf-8").splitlines(), 1):
                if not line.strip(): continue
                try: entry = json.loads(line)
                except json.JSONDecodeError:
                    violations.append(f"ledger-line-{i}:parse-error"); continue
                if entry.get("op") == "forget": continue
                if entry.get("origin") not in ("grounded","simulated"):
                    violations.append(f"ledger-line-{i}:bad-origin")
                if entry.get("epistemic_status") not in EPISTEMIC_STATUSES:
                    violations.append(f"ledger-line-{i}:invalid-epistemic-status-{entry.get('epistemic_status')!r}")
        rate = 0.0 if not violations else min(1.0, len(violations) / max(1, len(self._grounded_ids)))
        return ContaminationReport(contamination_rate=rate, grounded_count=len(self._grounded_ids),
            simulated_count=len(self._simulated_ids), violations=violations,
            healthy=rate == 0.0 and not violations)

    def health(self):
        cont, drift = self.contamination(), self._check_drift()
        return {"healthy": cont.healthy and drift["healthy"], "version": __version__, "backend": self.backend,
                "contamination_rate": cont.contamination_rate, "grounded_count": cont.grounded_count,
                "simulated_count": cont.simulated_count, "namespaces": self.namespaces(), "drift": drift}

    def _check_drift(self):
        gdir = self.store_path / "grounded"
        disk = {p.stem for p in gdir.glob("*.json")} if gdir.exists() else set()
        missing, extra = self._grounded_ids - disk, disk - self._grounded_ids - self._deleted_ids
        return {"healthy": not missing and not extra, "missing_on_disk": sorted(missing),
                "extra_on_disk": sorted(extra), "stale_pointers": len(missing) + len(extra)}
