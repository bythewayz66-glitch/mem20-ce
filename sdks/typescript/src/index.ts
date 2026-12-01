/**
 * mem20-ce TypeScript SDK (Apache-2.0).
 *
 * Talks to the Core Edition through the `mem20-ce` CLI, which must be on
 * PATH (`pip install mem20-ce`). Every method below runs a real CLI call
 * and returns its parsed result — nothing here is a stub.
 *
 *   const client = new Mem20CEClient();
 *   const id = await client.remember("the deploy key rotates Monday");
 *   await client.recall("deploy key");
 *   await client.contamination();
 */

import { spawnSync } from "node:child_process";

export interface ContaminationReport {
  contamination_rate: number;
  grounded_count: number;
  simulated_count: number;
  violations: string[];
  healthy: boolean;
}

export interface RecallHit {
  score: number;
  record: Record<string, unknown>;
}

export interface RecallResult {
  hits: RecallHit[];
  healthy: boolean;
  diagnostic: Record<string, unknown>;
}

export interface HealthReport {
  healthy: boolean;
  contamination_rate: number;
  grounded_count: number;
  simulated_count: number;
  drift: Record<string, unknown>;
}

export type EpistemicStatus =
  | "observed"
  | "inferred"
  | "imagined"
  | "user_stated"
  | "hypothesis"
  | "agent_generated";

export interface PromoteEvidence {
  confirmation?: string;
  predictionRef?: string;
  observedOutcome?: string;
}

export class Mem20CEClient {
  constructor(
    private storePath: string = "~/.mem20-ce/store",
    private cli = "mem20-ce",
  ) {}

  /** Store a grounded fact. Returns the record id. */
  async remember(
    content: string,
    tags: string[] = [],
    status: EpistemicStatus = "observed",
  ): Promise<string> {
    const args = ["remember", content, "--status", status];
    for (const tag of tags) args.push("--tag", tag);
    return this.run(args).trim();
  }

  /** Store a simulated hypothesis. Never reaches grounded indexes. */
  async rememberSimulated(
    content: string,
    status: EpistemicStatus = "hypothesis",
  ): Promise<string> {
    return this.run(["simulate", content, "--status", status]).trim();
  }

  /**
   * Promote a simulated record to grounded. Requires recognised evidence:
   * a confirmation string, or a prediction ref + observed outcome pair.
   * Returns the new grounded record id.
   */
  async promote(recordId: string, evidence: PromoteEvidence): Promise<string> {
    const args = ["promote", recordId];
    if (evidence.confirmation) args.push("--confirmation", evidence.confirmation);
    if (evidence.predictionRef) args.push("--prediction-ref", evidence.predictionRef);
    if (evidence.observedOutcome) args.push("--observed-outcome", evidence.observedOutcome);
    return this.run(args).trim();
  }

  /** Recall from the grounded partition only. */
  async recall(query: string, k = 5): Promise<RecallResult> {
    return JSON.parse(this.run(["recall", query, "-k", String(k)])) as RecallResult;
  }

  /** Contamination audit. */
  async contamination(): Promise<ContaminationReport> {
    return JSON.parse(this.run(["contamination"])) as ContaminationReport;
  }

  /** Combined health + contamination + drift. */
  async health(): Promise<HealthReport> {
    return JSON.parse(this.run(["health"])) as HealthReport;
  }

  private run(args: string[]): string {
    let result;
    try {
      result = spawnSync(this.cli, ["--store", this.storePath, ...args], {
        encoding: "utf-8",
      });
    } catch {
      throw new Error("mem20-ce CLI not found on PATH; install it with `pip install mem20-ce`");
    }
    if (result.error) {
      throw new Error("mem20-ce CLI not found on PATH; install it with `pip install mem20-ce`");
    }
    if (result.status !== 0) {
      throw new Error(`mem20-ce ${args[0]} failed: ${(result.stderr || "").trim()}`);
    }
    return result.stdout || "";
  }
}

export const VERSION = "0.2.0";
