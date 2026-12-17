# Changelog

## 6.0.0 — 2026-12-17

Real 6.0 Core Edition (Jesse order Dec 17, 2026; Dreamz proposal
dreamz-714b1772, captain job J-3038). Memory engine only.

- One store: ledger, files, dedupe/consolidate, export/import share the
  same records; imported records are recallable (#596).
- Epistemic veto + PII guard enforcing at write time (#598): unlabeled
  refused; imagined/hypothesis/agent_generated vetoed from grounded
  without evidence; SSN/payment-card refused unredacted.
- Bitemporal valid/recorded time, as-of recall (#597). Graph entities/
  links + traversal. Hybrid BM25+ngram ranking, verbatim exact first.
- Text search implemented (#578), safe filter_expr (#576), no phantom
  backends (#574), honest error codes (#599), forget/delete tombstones,
  namespaces, fsync-before-ack lossless writes.
- MCP server in the wheel (stdio + authenticated loopback HTTP, #458/
  #547/#457 in ce scope), expanded CLI. PyPI upload parked for Jesse.

## 0.2.0 — 2026-11-30

Behaviour-level sync against the mem20 4.0.0 core. ce stays a minimal
engine (~400 lines); nothing here claims the full 4.0.0 estate.

- **Epistemic vocabulary aligned with the core.** Records now carry one of
  `observed, inferred, imagined, user_stated, hypothesis, agent_generated`
  (core `memory_engine` vocabulary). The 0.1.x default `"fact"` was never a
  core status: `remember()` now defaults to `"observed"` and refuses any
  status outside the vocabulary instead of defaulting it. Legacy `"fact"`
  records on disk are read back as `"unlabeled"`, so the audit flags them
  honestly rather than silently upgrading an undeclared basis.
- **Promotion gate tightened to the core's Step 7.4 rule.** Evidence must
  carry a non-empty `confirmation` string (external attestation) or
  structured `prediction_error_evidence` with `prediction_ref` +
  `observed_outcome`. A bare note (`{"note": "trust me"}`) or a bare
  boolean flag is refused. Promoted records are stamped `hypothesis`,
  never `"observed"`: ce has no predictions ledger, so it cannot verify a
  prediction resolution the way the core does. Double promotion is
  refused; the simulated original keeps an immutable `promoted_to` link.
- **Contamination audit reports honestly.** It now flags records with a
  missing or invalid epistemic status (both partitions and the ledger),
  unreadable files, and origin/partition mismatches. A store of
  `"fact"`-stamped records no longer reports 0.0/CLEAN. `recall()`
  surfaces mislabelled files in its diagnostic instead of silently
  skipping them.
- **Ruby, Perl and TypeScript SDKs are real clients now**, implemented
  over the `mem20-ce` CLI (which must be on PATH). No more throwing
  skeletons. All three bumped to 0.2.0.
- **CLI:** `remember`/`simulate` take `--status`; new `promote` command
  (`--confirmation` / `--prediction-ref` + `--observed-outcome`).
- **Version story:** 0.2.0 is a step toward 4.0. No PyPI release until ce
  reaches 4.0 — the milestone that marks the huge changes. This release
  stays local-only. Scope rule (Jesse, 30 Nov 2026): ce contains only the
  memory engine and the files that support shipping and using it. Nothing
  else.

## 0.1.1 — 2026-11-07

- PyPI release. README updates; acceptance-test workflow on push/PR.
