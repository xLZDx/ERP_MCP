# Sprint handoff — S17–S19

**Purpose:** preserve the approved S17–S19 scope and closeout evidence. S17, S18 and S19 are closed in bounded engineering scope, with their documented partial and runtime residuals carried forward. This planning artifact does not pass a formal gate or claim runtime evidence.

**Current program status — 2026-11-23:** S20-01 is also closed bounded and merged (PR #72). The registry snapshot of that date had 119 tasks: 115 project-document acceptances, one superseded task outside ERP_MCP scope, and 57 native-harness tasks in `done`. Update 2026-12-31: the remaining ERP_MCP obligation is FIN-S1.2 (deferred to final project verification). `S19-03` is `ACCEPTED_BOUNDED` since 2026-12-31, effective with the GPT-PM approval of its sprint head (one passing boundary assertion for each of I1-I15 at `fc66b494`, each with a stated limit; G8 stays `NOT_PASSED`). `S17-06` is `ACCEPTED_BOUNDED` since 2026-11-25 for its test-lane scope only (synthetic-generated sources, no production invoice claim). Statements below that call S17-06 `PARTIAL` describe the 2026-11-19 closeout. The older handoff text below preserves its original S17–S19 planning context; `PROJECT_PLAN.md` is authoritative for current status.

## Scope decision

The current operator direction authorizes continuing through the remaining stages within the
accepted scope (GO-1 through GO-4, as relayed in the current task). The repository's approved
planning baseline already defines S17–S19: `docs/phase2/PLAN_V2_CONTROLLED_CHANGE_2026-10-11.md`
revision 5, `docs/phase2/S14-S19_SPRINT_PLANS_AND_ACCEPTANCE_MAP_2026-10-17.md`, and the
canonical IDs in `docs/phase2/S11_OPERATION_RULES_AND_STORY_REGISTER_2026-10-12.md` §3.
Therefore no new scope approval or intermediate GPT-PM gate is needed to prepare or start work
inside those existing boundaries. The original finisher brief's S16-only scope bounded that
sprint; it does not cancel the later stages authorized by the current direction.

S17, S18 and S19 have closed as bounded engineering sprints. At their 2026-11-19 closeout S17-06 H3 and S19-03 were `PARTIAL`; S17-06 was accepted later in bounded test-lane scope, and S19-03 was accepted on 2026-12-31 in bounded scope. S19 received GPT-PM `APPROVE` for exact HEAD `1e359e3bc6e6d86f712123b1b83590e86da72ecb` (request `678c6012-e086-4bd9-9f26-36b48c1a634c`) and PR #71 merged at `74527f821548297b66b6407437b06e7f896d6aeb`. This does not advance the formal manifest or imply G8/C1 acceptance. S20 later closed as a bounded engineering slice; no S21 sprint is currently defined in the approved roadmap.

## Evidence snapshot and limits

| Item | State | Evidence | Remaining acceptance / dependency | Owner and next action |
|---|---|---|---|---|
| S12/S13/S15 formal acceptance | Not accepted by this artifact; reconcile from current gate evidence | `docs/phase2/S16_SPRINT_PLAN_2026-10-28.md` §§2–4 says upstream formal acceptance is absent/unknown; `CHANGE_RECORD_403.md` says SQL/source work is implemented but database/runtime evidence is `NOT_RUN` | Use current exact-head test and review evidence against `governance/GATE_MANIFEST.json`; do not infer acceptance from source | Codex: reconcile evidence at current sprint close |
| S16 code slice | Bounded sprint acceptance is recorded in `PROJECT_PLAN.md`; production/runtime evidence remains separate | `docs/phase2/CHANGE_RECORD_404.md`, `405.md`, and `406.md`; `src/erp_mcp_s16/` contains the isolated core, approval page, five tools, and inert ingress | No listener, production binding, or real 1C activity is evidenced; formal gates remain governed by the manifest | S19-04 carries this boundary forward without promoting formal gates from source records alone |
| Manifest sprint states | Stale relative to implementation records; not acceptance | `governance/GATE_MANIFEST.json` still labels S12 `IN_PROGRESS` and S13–S19 `NOT_STARTED` with null evidence; CR403–406 record later implementation work but explicitly do not claim acceptance | Keep formal manifest status unchanged until evidence is reconciled and any authorized manifest update is supported | Codex: preserve formal-gate `NOT_RUN`/`NOT_PASSED` boundaries; never promote from code records alone |
| S17–S19 implementation landscape | **S17, S18 and S19 are CLOSED_BOUNDED_SPRINT** | S17: five bounded tasks accepted; S17-06 H3 remains `PARTIAL`. S18: six bounded tasks accepted and PR #70 merged. S19: five of five tasks accepted in bounded scope (S19-03 on 2026-12-31); PR #71 merged after exact-head GPT-PM approval. | At the 2026-11-19 closeout exact S19 runtime results were `NOT_RUN`; since 2026-12-31 each of I1-I15 has one passing boundary assertion with a stated limit. Full two-lane S19 evidence, G8 and production readiness remain unproven; scenario/lane coverage is `NOT_ADJUDICATED`, G8 is `NOT_PASSED`, and production authorization is `NONE`. | No next sprint is currently defined in the approved roadmap. Derive it from the existing master plan and backlog, then record an ordered plan before implementation. |

`S16_SPRINT_PLAN` §5 explicitly excludes S17 from S16. That is a sprint boundary, not a
cancellation of S17's separately listed, approved scope. GO-1 through GO-4 are taken from the
current task direction; their underlying correlated records were not present in the cited
repository evidence, so this artifact does not claim to have independently verified those
responses.

| Sprint | Plain-language outcome | Planning state | Evidence / completed preparation | Remaining acceptance | Dependency or blocker | Recommended next action / owner |
|---|---|---|---|---|---|---|
| S17 | Uploaded-document intake and reviewed workbench | **CLOSED_BOUNDED_SPRINT (5/6 accepted; S17-06 PARTIAL)** | Exact-head GPT-PM approval and bounded closure are recorded in `PROJECT_PLAN.md`; S17-06 H3 remains a final-acceptance residual | No further S17 implementation is scheduled in this handoff; preserve the H3 denominator/receipt requirement for final acceptance | Bounded-only; no real-accountant UAT is inferred | Carry S17-06 into final-acceptance residuals; Codex |
| S18 | Queue reliability, recovery, alerts, measured service objectives, security and rights drift | **CLOSED_BOUNDED_SPRINT (6/6 ACCEPTED_BOUNDED; PR #70 merged)** | GPT-PM round 2 approved exact HEAD `e4894685a2700978e2f09ecaceab15ab54b22dfb`; PR #70 merged as `ae219852fc5ccae783223e239fe6aa2d9b2fd78e`. Named synthetic tests and bounded evidence are itemized in `PROJECT_PLAN.md`. | All nine unmeasured SLO objectives remain `NOT_RUN`; no production readiness, live 1C rights, OS process restart/COM or real human alert receipt is established | The completed acceptance is synthetic-only and bounded | S19-04 records these residuals; keep them separate from bounded acceptance |
| S19 | Release evidence, gate G8, engineering-complete C1 | **CLOSED_BOUNDED_SPRINT (5/5 accepted; S19-03 on 2026-12-31)** | GPT-PM approved exact HEAD `1e359e3bc6e6d86f712123b1b83590e86da72ecb`; PR #71 merged as `74527f821548297b66b6407437b06e7f896d6aeb`. | I1-I15 each have a passing boundary assertion at `fc66b494a17110ae4347b5f8c0476ebb8f4c4422` (2026-12-31, with stated limits); scenario/lane coverage is `NOT_ADJUDICATED`; G8 remains `NOT_PASSED`; production authorization remains `NONE`. | Not a runtime or production qualification; S20's separate bounded observability slice is closed. | No S21 sprint is in the approved roadmap; derive a future sprint from the master plan and backlog before adding tasks to the ledger. |

## Prioritized stories

Priority rule: protect existing security/accounting contracts first, then follow the approved
dependency order, then deliver release-evidence work last. The story IDs and themes below are
canonical; criteria operationalize the approved plans without adding a new feature.

### Sprint S17 — document intake and workbench

**Goal:** provide a bounded, reviewable path from uploaded XLSX/CSV or manual entry to a proposed
change, retaining source provenance and company scope. No Drive integration.

| Story | Trace and readiness | Numbered acceptance criteria (Given / When / Then) | Dependency / owner |
|---|---|---|---|
| V2-S17-01 — untrusted-file boundary | Ready from S17 map, CT11 and S11 test design | 1. Given an uploaded file over the configured size or decompression limit, when parsing is requested, then it is rejected before unbounded extraction. 2. Given a file containing formulas, external references, or an outbound-I/O trigger, when parsed, then no formula is evaluated, no external content is fetched, and no authority or target is changed. | Start after S16 code phase closes; Codex implements, test agents verify |
| V2-S17-02 — extraction | Ready; retain the frozen extraction cross-check cases | 1. Given supported XLSX/CSV input, when extracted, then each material value retains field-level source provenance. 2. Given totals whose lines plus VAT disagree with the stated total, when cross-checked, then the mismatch is surfaced for review and no unsupported proposal is emitted. 3. Given PDF/image input before H3 qualifies, when processed, then it is best-effort and cannot bypass review. | S17-01; Codex |
| V2-S17-03 — entity resolution | Ready; company scope and human confirmation are explicit | 1. Given same-named entities in different companies, when a user resolves a name, then candidates are restricted to the selected company. 2. Given an ambiguous or unmatched entity, when a proposal is prepared, then human confirmation is required and ambiguity is preserved. | S17-02; Codex |
| V2-S17-04 — hostile corpus | Ready; use E7/E27/E40 and S11 corpus | 1. Given each hostile corpus case, when ingestion runs, then it yields a safe rejection or a clean digest without prohibited I/O, privilege change, or unreviewed material-field approval. | S17-01/02; Codex implements, functional-test-reviewer and e2e-runner own tests |
| V2-S17-05 — workbench | Ready; limited to the approved upload/manual-entry workbench | 1. Given a parsed candidate, when the user reviews it, then provenance, material-field review, and unresolved items are visible before proposal. 2. Given a failed or retried item, when the user opens the change list, then current status and retry/rollback-proposal affordances reflect service state and do not approve or apply a change. | S16 service APIs; Codex; UX/a11y specialists for changed UI |
| V2-S17-06 — H3 measurement | Ready; frozen H3 definitions remain authoritative | 1. Given the fixed H3 evaluation set of N=30, when measured using the frozen counting rule, then the reported corrected-material-field rate is X≤10%. 2. Given any confidently wrong material field, when a result is evaluated, then it cannot pass without human review. | S17-02/04; Codex coordinates evidence; no acceptance from synthetic-only results where plan requires lane evidence |

**Sprint DoD:** required functional/E2E corpus and extraction cases on exact head; intake-specific
security review after implementation; UX/a11y review for workbench changes; H3 evidence reported
with the frozen denominator and counting rule. Real accountant/user UAT remains gate G5 evidence,
not an inferred pass.

#### S17 bounded closeout and residual

S17-01 through S17-05 are `ACCEPTED_BOUNDED` after GPT-PM round 2 approval of exact HEAD
`6b12a4603e0e2958a64e4c53bd1cd449481c8d4f`; the bounded scope covers file safety, extraction,
company-scoped resolution, hostile corpus handling and a review-required workbench. S17-06 remains
`PARTIAL`: the named tests use a deterministic verifier and do not provide the qualified external
verifier, fixed N=30 dataset, or authenticated lane receipt required for H3 acceptance. Host-wide
process/token telemetry also remains a separate residual. The accepted implementation criteria
remain below as the approved baseline; this is not an instruction to reopen completed S17 work.

### Sprint S18 — reliability and independent security verification

**Goal:** deliver bounded queueing, recovery, observability and independent review for the approved
test-lane architecture; preserve fail-closed behavior where writer/channel evidence is absent.

| Story | Trace and readiness | Numbered acceptance criteria (Given / When / Then) | Dependency / owner |
|---|---|---|---|
| V2-S18-01 — queue and parking | Ready from S18 map and CT15; target bound 20 | 1. Given 20 queued items for one base, when another is submitted, then overflow is refused safely. 2. Given call ownership is unresolved for a target, when new work arrives, then that target is parked without affecting other bases. 3. Given verification reads and writes compete, when scheduled, then verification-read priority and shutdown drain follow the approved policy. | S13–S16 contracts; Codex |
| V2-S18-02 — chaos and restarts | Ready as test-lane work; target-channel kill safety is conditional | 1. Given each approved crash window, when a component or lane is restarted, then persisted state recovers to the specified safe state or remains held. 2. Given CT14 has not measured safe termination for the exact channel/base, when a call is stuck, then force termination remains disabled and that branch is `NOT_RUN`. | S18-01; Codex prepares; functional/E2E agents own execution |
| V2-S18-03 — alerting and supervision | Ready from approved alert and supervisor scope | 1. Given a forced failure, when local logs are unavailable, then the independent alert delivery path reaches its configured recipient or reports delivery failure. 2. Given a supervised process exits, when the approved test-lane supervisor observes it, then the same component is restarted and the before/after evidence is recorded. | Codex implements; target-lane access is an evidence dependency only |
| V2-S18-04 — measured SLOs and failure table | Ready; no numeric SLO threshold invented here; evidence format in `docs/phase2/S18_SLO_AND_FAILURE_TABLE.md` | 1. Given measured approved-lane runs, when the failure table and SLOs are published, then every value names workload, environment, measurement, and limitation. 2. Given no lane measurement exists, when reporting, then the item remains `NOT_RUN`, not a pass. | S18-02/03; Codex |
| V2-S18-05 — independent security review | Ready after S17 intake boundary is implemented | 1. Given the implemented architecture and S11 threat model TM1–TM20, when reviewed, then findings identify reachable actor paths and evidence; valid BLOCKER/MAJOR findings are closed in one focused batch before acceptance. | S17-specific intake review follows S17; Codex coordinates review and fixes |
| V2-S18-06 — rights-matrix drift | Ready from approved periodic read | 1. Given the approved current rights matrix, when the periodic comparison runs, then drift is detected and reported without mutating grants or sources. | Read-only lane/metadata availability; Codex |

**Sprint DoD:** exact-head functional/E2E, measured lane evidence for SLO and alert receipt,
database/reliability/security reviews as applicable, R1 compatibility and migration rehearsal.
External lane unavailability leaves only its dependent evidence `NOT_RUN`; it does not suspend
independent code or documentation preparation.

The bounded S18 closure did not satisfy those runtime-measurement objectives: the nine unmeasured
SLO objectives and live alert receipt remain `NOT_RUN`. The sprint is closed only for the accepted
synthetic engineering slice, as detailed below.

#### S18 bounded closeout and residuals

S18-01 through S18-06 are accepted for the synthetic bounded scope. The named functional set at
`47fcf188` reported 38 passed; disposable-PostgreSQL recovery E2E at that head reported 2 passed;
the S18-06 named test at code HEAD `ce0ec626fff53d8726163b7271ce542fc9824c32` reported 28 passed.
GPT-PM approved exact final HEAD `e4894685a2700978e2f09ecaceab15ab54b22dfb` and PR #70 merged at
`ae219852fc5ccae783223e239fe6aa2d9b2fd78e`. S18-04's contract check preserves all nine unmeasured
objectives as `NOT_RUN`. This closeout does not establish production readiness, live 1C rights,
OS-level process restart or COM behavior, actual human alert receipt, or measured SLOs. These are
not silently converted to passes; S19-04 carries them as residuals where applicable.

### Sprint S19 — release candidate, gate G8 and engineering-complete C1

**Goal:** bind engineering evidence to exact revisions and validate the approved acceptance matrix;
prepare a canary recipe only for separate operator authorization.

| Story | Trace and readiness | Numbered acceptance criteria (Given / When / Then) | Dependency / owner |
|---|---|---|---|
| V2-S19-01 — exact-head manifest | Ready from manifest contract | 1. Given every sprint's evidence, when a manifest entry is prepared, then it binds the exact revision and evidence digest and is not advanced from a planning or implementation record alone. | S17/S18 and earlier evidence; Codex |
| V2-S19-02 — gate-closure validator | Ready from E46 | 1. Given a missing predecessor or invalid/unsigned waiver, when validation runs, then closure is refused. 2. Given a valid configuration with complete evidence, when validation runs, then only the contract-defined status is returned. | Codex; required test owner executes acceptance tests |
| V2-S19-03 — invariant matrix completeness | Ready from I1–I15 map and E47 | 1. Given invariants I1–I15 and active golden scenarios, when completeness is checked, then each invariant maps to at least one passing enforcement-boundary assertion. | Prior sprint evidence; Codex |
| V2-S19-04 — residual-risk record | Ready from accepted mutation-test replacement contract | 1. Given all review and test results, when residual risk is recorded, then every open, deferred, blocked, and `NOT_RUN` item retains its factual status and owner. | Exact-head evidence; Codex |
| V2-S19-05 — canary recipe | Ready as a preparation deliverable only | 1. Given engineering evidence is complete, when the recipe is prepared, then it names scope, safeguards, rollback, and required operator signature without executing the canary or implying production authorization. | S17/S18 and earlier gates; Codex prepares, operator alone owns production signature |

**Sprint DoD:** G8 evidence covers 46 active scenarios (E1–E47 except reserved E8), on required
lanes with exact-head tests/reviews and final GPT-PM approval for that head. C1 means
`ENGINEERING_COMPLETE`; it does not pass G1–G7 or authorize production. Unavailable lane evidence
remains explicitly `NOT_RUN`; no canary, production write, or real-money action is included.

#### Minimal S19 implementation queue from current source

- Keep and extend `scripts/validate_gate_manifest.mjs`: it already enforces schema 2, evidence
  digests, mandatory predecessor relationships/DAG and waiver validity. Do not rebuild this
  validator.
- Add exact-head revision binding for the sprint evidence and the S11 I1–I15 to passing
  enforcement-boundary assertion completeness result. `phase2/validation_coverage.py` is a
  capability-validation matrix and is not that invariant-to-boundary acceptance map.
- Reconcile existing manifest states against exact-head evidence; implementation records alone
  do not pass S12–S19 or G8. Preserve every unavailable lane item as `NOT_RUN`.

## Decisions, boundaries, and ordered next actions

- Keep Drive intake disabled; uploaded files and manual entry are S17's approved intake paths.
- Keep the v2.0 write catalogue limited to purchase-receipt draft/create, post, and unpost under
  existing contracts; no contract update, delete/mark-for-deletion, payments, bulk writes, staging,
  or production write is added.
- Keep the private writer `UNQUALIFIED` and disabled until its own evidence supports qualification.
- Do not treat source completion as story acceptance. Functional/E2E agents own required tests;
  Codex reviews coverage and reconciles exact-head outcomes; GPT-PM owns the final exact-head
  approval where required by the established workflow.
- Decisions reserved to the operator remain reserved: deletion, real-money commitments,
  production authorization and any production canary signature. No other routine scope decision is
  escalated by this artifact.

| Order | Action | Owner | Effect / dependency |
|---|---|---|---|
| 1 | Prepare S19-01 exact-head manifest against the approved evidence already recorded for closed bounded sprints | Codex | Bind exact revisions and digests; do not advance formal manifest states from plans or source alone |
| 2 | Implement and verify S19-02 closure-validator behavior on its named acceptance cases | Codex; assigned test owner | Refuse missing predecessors and invalid waivers; retain `NOT_RUN` for unavailable lane evidence |
| 3 | Complete S19-03 invariant-to-passing-boundary matrix and S19-04 residual-risk record | Codex; reviewers as routed | Include S17-06 H3 `PARTIAL` and S18's synthetic-only/runtime limits |
| 4 | Prepare S19-05 canary recipe without executing it; obtain exact-head GPT-PM approval for sprint delivery | Codex; GPT-PM | Recipe is not a production authorization or evidence that a canary ran |
| 5 | Keep production/go-live authorization and any production canary decision separate | Operator | No production action is part of bounded S19 engineering |

