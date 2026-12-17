"""Real-scores-only benchmark harness. No dataset -> NOT RUN, never faked."""
import argparse, json, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
from mem20_ce import MemoryEngine

BENCHMARKS = ["LoCoMo", "LongMemEval", "BEAM", "MemBench", "MemoryAgentBench"]

def synthetic_smoke():
    """Clearly-labelled synthetic retrieval smoke; not a benchmark score."""
    facts = [(f"fact number {i} about topic{i}", f"topic{i}") for i in range(50)]
    with tempfile.TemporaryDirectory() as d:
        eng = MemoryEngine(store_path=d)
        for content, _ in facts: eng.remember(content)
        hits = sum(1 for content, q in facts
                   if eng.recall(q, k=10).hits and
                   eng.recall(q, k=10).hits[0]["record"]["content"] == content)
    return {"synthetic_smoke_hit_at_1": hits / len(facts), "n": len(facts),
            "note": "synthetic smoke only; counts toward no benchmark"}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", action="append", default=[],
                    help="NAME=path.jsonl with {content, query, answer} rows")
    args = ap.parse_args()
    provided = dict(x.split("=", 1) for x in args.dataset)
    results = {}
    for name in BENCHMARKS:
        if name not in provided:
            results[name] = {"status": "NOT RUN", "reason": "no dataset provided; real scores only, never faked"}
            continue
        rows = [json.loads(l) for l in Path(provided[name]).read_text().splitlines() if l.strip()]
        with tempfile.TemporaryDirectory() as d:
            eng = MemoryEngine(store_path=d)
            for r in rows: eng.remember(r["content"])
            hit = sum(1 for r in rows if any(r["answer"] in h["record"]["content"]
                      for h in eng.recall(r["query"], k=10).hits))
        results[name] = {"status": "retrieval-only", "hit_at_10": hit / max(1, len(rows)), "n": len(rows)}
    results["synthetic"] = synthetic_smoke()
    print(json.dumps(results, indent=2))

if __name__ == "__main__":
    main()
