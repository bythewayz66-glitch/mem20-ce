"""
Acceptance tests for mem20-ce Core Edition.

These must all pass before any release is called done.
"""

import json
import tempfile
from pathlib import Path

import pytest

from mem20_ce import MemoryEngine
from mem20_ce.engine import ContaminationError, PartitionError, PromotionError


@pytest.fixture
def engine(tmp_path):
    return MemoryEngine(store_path=tmp_path / "store")


def test_remember_is_grounded_only(engine):
    rid = engine.remember("deploy key rotates Monday", tags=["ops"])
    assert rid
    with pytest.raises(PartitionError):
        engine.remember("this is a hypothesis", origin="simulated")


def test_simulated_never_in_grounded_index(engine):
    engine.remember("real fact about production")
    engine.remember_simulated("hypothetical: production is down")

    res = engine.recall("production")
    for hit in res.hits:
        assert hit["record"]["origin"] == "grounded"
        assert "hypothetical" not in hit["record"]["content"].lower()

    # Direct filesystem check
    gdir = Path(engine.store_path) / "grounded"
    for p in gdir.glob("*.json"):
        data = json.loads(p.read_text())
        assert data["origin"] == "grounded"


def test_contamination_rate_zero_on_clean_store(engine):
    engine.remember("grounded A")
    engine.remember_simulated("simulated B")
    engine.remember("grounded C")
    report = engine.contamination()
    assert report.contamination_rate == 0.0
    assert report.healthy is True
    assert report.violations == []


def test_promotion_requires_evidence(engine):
    sid = engine.remember_simulated("maybe the key was rotated")
    with pytest.raises(PromotionError):
        engine.promote(sid, evidence={})
    with pytest.raises(PromotionError):
        engine.promote(sid, evidence={"note": ""})
    # A bare free-text note is refused — "trust me" is not evidence.
    with pytest.raises(PromotionError):
        engine.promote(sid, evidence={"note": "trust me"})
    # A bare boolean flag + attestation string is refused too.
    with pytest.raises(PromotionError):
        engine.promote(sid, evidence={"resolved_prediction": True, "attestation": "ops-bot"})

    # External confirmation promotes — stamped hypothesis, never "observed".
    new_id = engine.promote(sid, evidence={"confirmation": "ops-bot verified the rotation"})
    assert new_id
    res = engine.recall("key was rotated")
    hit = next(h for h in res.hits if h["record"]["id"] == new_id)
    assert hit["record"]["epistemic_status"] == "hypothesis"
    assert hit["record"]["promoted_from"] == sid


def test_promotion_prediction_error_evidence(engine):
    sid = engine.remember_simulated("maybe the key was rotated")
    # Structured prediction-error evidence works, but CE has no predictions
    # ledger to verify the ref against, so it still stamps hypothesis.
    new_id = engine.promote(sid, evidence={"prediction_error_evidence": {
        "prediction_ref": "pred-123", "observed_outcome": "key rotated Monday"}})
    assert new_id
    res = engine.recall("key was rotated")
    hit = next(h for h in res.hits if h["record"]["id"] == new_id)
    assert hit["record"]["epistemic_status"] == "hypothesis"
    # Incomplete prediction-error evidence is refused.
    sid2 = engine.remember_simulated("maybe the cache was flushed")
    with pytest.raises(PromotionError):
        engine.promote(sid2, evidence={"prediction_error_evidence": {
            "prediction_ref": "pred-124", "observed_outcome": ""}})


def test_double_promotion_refused(engine):
    sid = engine.remember_simulated("maybe the key was rotated")
    engine.promote(sid, evidence={"confirmation": "ops-bot verified"})
    with pytest.raises(PromotionError):
        engine.promote(sid, evidence={"confirmation": "ops-bot verified again"})


def test_epistemic_status_must_be_core_vocabulary(engine):
    # "fact" was the 0.1.x default and is NOT a core status.
    with pytest.raises(ValueError):
        engine.remember("grounded A", epistemic_status="fact")
    with pytest.raises(ValueError):
        engine.remember_simulated("simulated B", epistemic_status="fact")
    with pytest.raises(ValueError):
        engine.remember("grounded A", epistemic_status="unlabeled")
    # Grounded statuses accepted; imagined/hypothesis/agent_generated are
    # epistemically vetoed from grounded without evidence (6.0, #598).
    for status in ("observed", "inferred", "user_stated"):
        assert engine.remember(f"fact with status {status}",
                               epistemic_status=status)
    for status in ("imagined", "hypothesis", "agent_generated"):
        with pytest.raises(ValueError):
            engine.remember(f"fact with status {status}",
                            epistemic_status=status)
        assert engine.remember_simulated(f"sim with status {status}",
                                         epistemic_status=status)


def test_contamination_flags_invalid_epistemic_status(engine):
    # Simulate a 0.1.x store: a grounded file stamped with "fact".
    rid = engine.remember("grounded A")
    gfile = Path(engine.store_path) / "grounded" / f"{rid}.json"
    data = json.loads(gfile.read_text())
    data["epistemic_status"] = "fact"
    gfile.write_text(json.dumps(data))
    report = engine.contamination()
    assert report.healthy is False
    assert report.contamination_rate > 0.0
    assert any("invalid-epistemic-status" in v for v in report.violations)
    # Recall surfaces the mislabelled file instead of silently skipping it.
    res = engine.recall("grounded")
    assert res.healthy is False
    assert res.diagnostic["contamination_violations"]


def test_legacy_fact_records_read_as_unlabeled(engine):
    # 0.1.x records are read back as "unlabeled", not silently upgraded.
    from mem20_ce.engine import Record
    rec = Record.from_dict({"id": "x", "content": "old", "origin": "grounded",
                            "epistemic_status": "fact"})
    assert rec.epistemic_status == "unlabeled"


def test_reads_never_write_ledger(engine):
    engine.remember("stable fact")
    before = engine.ledger_path.read_text() if engine.ledger_path.exists() else ""
    engine.recall("stable")
    engine.contamination()
    engine.health()
    after = engine.ledger_path.read_text() if engine.ledger_path.exists() else ""
    assert before == after


def test_index_drift_is_detectable(engine):
    rid = engine.remember("fact for drift test")
    # Manually create drift: remove the grounded file but leave ledger entry
    gfile = Path(engine.store_path) / "grounded" / f"{rid}.json"
    assert gfile.exists()
    gfile.unlink()
    drift = engine._check_drift()
    assert drift["healthy"] is False
    assert rid in drift["missing_on_disk"]
    health = engine.health()
    assert health["healthy"] is False


def test_recall_healthy_flag(engine):
    engine.remember("alpha")
    res = engine.recall("alpha")
    assert res.healthy is True
    assert len(res.hits) >= 1
