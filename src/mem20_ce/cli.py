"""Minimal CLI for mem20-ce."""

import argparse
import json
import sys

from .engine import MemoryEngine, PromotionError


def main() -> None:
    parser = argparse.ArgumentParser(prog="mem20-ce", description="mem20 Core Edition")
    parser.add_argument("--store", default="~/.mem20-ce/store", help="Store path")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rem = sub.add_parser("remember", help="Store a grounded fact")
    p_rem.add_argument("content")
    p_rem.add_argument("--tag", action="append", default=[])
    p_rem.add_argument("--status", default="observed",
                       help="Epistemic basis: observed, inferred, imagined, "
                            "user_stated, hypothesis, agent_generated")

    p_sim = sub.add_parser("simulate", help="Store a simulated hypothesis")
    p_sim.add_argument("content")
    p_sim.add_argument("--status", default="hypothesis",
                       help="Epistemic basis (default: hypothesis)")

    p_rec = sub.add_parser("recall", help="Recall grounded memory")
    p_rec.add_argument("query")
    p_rec.add_argument("-k", type=int, default=5)

    p_prom = sub.add_parser("promote", help="Promote a simulated record to grounded")
    p_prom.add_argument("record_id")
    p_prom.add_argument("--confirmation", default=None,
                        help="External attestation string")
    p_prom.add_argument("--prediction-ref", default=None,
                        help="Recorded prior prediction this resolves")
    p_prom.add_argument("--observed-outcome", default=None,
                        help="Real-world outcome observed")

    sub.add_parser("health", help="Store health + contamination")
    sub.add_parser("contamination", help="Contamination report")

    args = parser.parse_args()
    eng = MemoryEngine(store_path=args.store)

    try:
        if args.cmd == "remember":
            rid = eng.remember(args.content, tags=args.tag,
                               epistemic_status=args.status)
            print(rid)
        elif args.cmd == "simulate":
            rid = eng.remember_simulated(args.content,
                                         epistemic_status=args.status)
            print(rid)
        elif args.cmd == "recall":
            res = eng.recall(args.query, k=args.k)
            print(json.dumps({"hits": res.hits, "healthy": res.healthy,
                              "diagnostic": res.diagnostic}, indent=2))
        elif args.cmd == "promote":
            evidence: dict = {}
            if args.confirmation:
                evidence["confirmation"] = args.confirmation
            if args.prediction_ref or args.observed_outcome:
                evidence["prediction_error_evidence"] = {
                    "prediction_ref": args.prediction_ref or "",
                    "observed_outcome": args.observed_outcome or "",
                }
            rid = eng.promote(args.record_id, evidence=evidence)
            print(rid)
        elif args.cmd == "health":
            print(json.dumps(eng.health(), indent=2))
        elif args.cmd == "contamination":
            c = eng.contamination()
            print(json.dumps({
                "contamination_rate": c.contamination_rate,
                "grounded_count": c.grounded_count,
                "simulated_count": c.simulated_count,
                "violations": c.violations,
                "healthy": c.healthy,
            }, indent=2))
    except (PromotionError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
