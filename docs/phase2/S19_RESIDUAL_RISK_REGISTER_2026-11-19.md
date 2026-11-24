# S19 residual-risk register — 2026-11-19

Status: **working snapshot, not final acceptance evidence**. The history below preserves an earlier
snapshot; the current index refresh is recorded at the end of this register. This register reflects
the plan, formal gate manifest, task ledger, committed S19 candidate `e464d135e89eda9ca975231b4f51b43d8d019ab8`
and named sprint-end runs (2026-11-19). At that exact HEAD the two named Python files reported
`45 passed in 1436.42s (0:23:56)` and the E46 fixture runner reported 87/87 asserted fixtures
passed with two separate probes. The refreshed exact-head index was committed as `5f50fbe8`; it
records committed inputs from source HEAD `be938cd008b155fc72f032a0a371e1f83157fa81`, including
those run records and the explicit `NOT_RUN` runtime-boundary set. At this dated snapshot, the
fix-only code review was accepted and exact-head GPT-PM approval was pending. The later bounded
S19 candidate received GPT-PM `APPROVE` at exact HEAD
`1e359e3bc6e6d86f712123b1b83590e86da72ecb` and PR #71 merged at
`74527f821548297b66b6407437b06e7f896d6aeb`; this did not adjudicate I1-I15 runtime-boundary
results. G8/C1 are not passed by these synthetic runs.

The final S19 code review raised a MAJOR scope-clarity finding: per-invariant PASS claims could be
read as execution coverage for all scenarios and lanes. The checker change makes the scope
machine-readable (`I1-I15 only`), reports scenario/lane coverage as `NOT_ADJUDICATED`, and sets
`g8_evidence=false`. The assigned functional-test-reviewer ran only
`.venv\Scripts\python.exe -m pytest -q tests/phase2/test_s19_invariant_matrix.py` against the
working tree based on unchanged HEAD `37d094571181912bf5983170ac2e130db2a2dfd6`; exit 0,
`36 passed in 1422.09s (0:23:42)`. The output is retained at
`reports/evidence/sprints/S19_MATRIX_FIX_TEST_ff3779f9.txt`. Fix-only code review accepted
commit `ff3779f9c9dddad883c7e247dec76a8636f094ac` with zero findings. This is a pre-commit
named-file result, not exact-head I1-I15 lane evidence. The later bounded GPT-PM approval covers
the sprint's code/contract scope only; it does not change the formal G8 state or exact-head
runtime `NOT_RUN` status.

## Index snapshots

The previous working exact-head index was regenerated from committed source HEAD
`be2cbb32c52e08acd8ea8f2a10fd6a08884fd1e2` after adding the S19-03 scope-fix test output. It binds
that output at `reports/evidence/sprints/S19_MATRIX_FIX_TEST_ff3779f9.txt` (SHA-256
`4850a37b8681282e1104dfd7e9668cb9eb6f442240389b7b0bec48aad589dff0`). The index still records
I1-I15 runtime-boundary results as `NOT_RUN`, assessment `INDEX_ONLY_UNVERIFIED`, and authorization
`NONE`. Artifact hashes are recorded claims awaiting review; they do not adjudicate evidence
contents.

An interim index was generated from committed source HEAD
`1a607529d4f5f25409d2cfa001324a0c7eded415`; it binds the register snapshot from that commit and the
scope-fix output. Its file SHA-256 was
`5d63d8e2a5229fba544b78d7479df35584650d4dd0bbf07441ca355a17b87380`. This register revision is
newer than that selected snapshot, so the index must be rebuilt after this revision is committed.
The indexed runtime status remains `NOT_RUN`, assessment `INDEX_ONLY_UNVERIFIED`, and authorization
`NONE`. Exact-head GPT-PM review is pending; no G8/C1, release, or production status changes.

`NOT_RUN` means the required evidence has not been observed. It is not a pass or a claim that the
system failed. Synthetic checker/fixture tests do not constitute real 1C boundary evidence. A
bounded project-ledger acceptance is not a formal gate pass or production approval.

## Residuals

| ID | Area and factual status | Evidence boundary / missing evidence | Owner | Next action |
|---|---|---|---|---|
| R-S17-06 | `PARTIAL`: H3 invoice measurement remains open. | The frozen N=30 candidate has one isolated synthetic `fake1c-e2e` preview run: 30/30 HTTP 200, source hashes/cells matched, all outputs unclassified and `REVIEW_REQUIRED`, zero proposals. Evidence: `reports/evidence/sprints/S17_H3_PREVIEW_RUNTIME_20261124.json`. It does not establish authenticated receipt verification, material-field correction rate, human review, or native 1C behavior. | Codex coordinates the evidence contract; no human accountant/evaluation-set owner is assigned in the project records. | At final acceptance, obtain a qualified authenticated lane receipt bound to the frozen hashes and run IDs; classify and evaluate material fields under the frozen H3 rule and retain genuine human review. Until then keep `PARTIAL`. |
| R-S18-SLO | `NOT_RUN`: all nine measured SLO objectives in the S18 table remain unmeasured. | Contract targets and synthetic state-transition tests are not workload measurements. | Codex maintains the record; no operational workload owner is assigned. | Run each objective only on an approved named lane with exact head, run ID, workload, sample count and calculation; otherwise retain `NOT_RUN`. |
| R-S18-RESTART | `PARTIAL` evidence only: two disposable-PostgreSQL startup-recovery cases passed in their recorded runs; OS process restart, COM/1C continuity and other crash windows remain `NOT_RUN`. | The existing tests cover bounded database state transitions, not a Windows service/process restart or a live 1C session. | Codex and the designated test roles for synthetic lanes; no licensed runtime/host owner is assigned. | Keep forced termination disabled until CT14 qualifies the exact channel/base. Record OS/COM cases `NOT_RUN` until run on that lane. |
| R-S18-ALERT | `NOT_RUN`: independent human alert receipt and operational triage time are unmeasured. | A test sink or local log is not an independently acknowledged human alert. | No target operations owner or real recipient is assigned. | Assign and qualify an independent recipient and test lane before recording receipt or triage evidence. |
| R-S18-RIGHTS | `NOT_RUN`: no authenticated current 1C rights source or deployed periodic reader is evidenced. | The repository contains a comparison contract, not proof of current live rights, authenticated completeness, or scheduled execution. | Codex owns the contract; no human 1C rights-source owner is assigned. | Qualify the read-only source, identity, completeness/provenance and schedule; until then make no current-rights claim. |
| R-CT14 / S14 | `NOT_RUN` for production-class COM writer qualification, marker behavior and least-privilege account. | S14's synthetic SQL dispatch adapter is not an operational COM writer. The actual licensed channel and its owner are not recorded. | No licensed-clone/channel owner is assigned. | Preserve the local protocol boundary; require CT14-qualified licensed-lane evidence before any S14 production-class claim. |
| R-S16-04 | `PARTIAL` in the project ledger: production-class private-network ingress has not been independently established. | Local policy and synthetic tests do not prove deployed routing, proxy/redirect resistance, or production network isolation. | Codex owns implementation evidence; no deployment/network operator is assigned. | Capture exact deployed topology and negative ingress evidence on the authorized lane; otherwise retain `PARTIAL`. |
| R-FORMAL-S12-S13 | Formal gate manifest remains behind bounded project-task records: S12 is `IN_PROGRESS`; S13 is `NOT_STARTED`; neither state is promoted by source or bounded sprint closure alone. | Current `GATE_MANIFEST.json` is authoritative for formal gates and retains missing exact-head evidence. | Codex reconciles evidence; specialist/test owners provide lane evidence as assigned. | Reconcile each required artifact against the manifest contract. Do not change manifest status until exact-head evidence and required approval exist. |
| R-G1-G7 | G1–G7 are `NOT_PASSED`; external evidence is `OPEN`; production authorization is `NONE`. This includes accountant attestation, UAT, operational readiness, canary and release. G4 also remains `NOT_PASSED` even when Drive intake is disabled. | No S19 engineering artifact passes these independent gates. The canary recipe below is preparation only. | Gate-specific human owners are not assigned in the manifest; operator alone owns a production-canary signature and production authorization. | Keep every gate state unchanged until its own evidence and authority are supplied. Never infer G1–G7 from C1. |
| R-S19-VERIFY | At `e464d135`, the sprint-end command `.venv\Scripts\python.exe -m pytest -q tests/phase2/test_s19_exact_head_manifest.py tests/phase2/test_s19_invariant_matrix.py` returned `45 passed in 1436.42s (0:23:56)`, exit 0. At the same HEAD, `node tests/gate_manifest/run_fixtures.mjs` returned `Suite: PASS (87/87 asserted fixtures passed, 2 probes)`, exit 0. After the scope-clarity fix, the assigned functional-test-reviewer ran only `.venv\Scripts\python.exe -m pytest -q tests/phase2/test_s19_invariant_matrix.py` on the working tree based on unchanged HEAD `37d094571181912bf5983170ac2e130db2a2dfd6`: 36 passed in 1422.09s, exit 0; output is retained in `reports/evidence/sprints/S19_MATRIX_FIX_TEST_ff3779f9.txt`. Fix-only code review accepted commit `ff3779f9c9dddad883c7e247dec76a8636f094ac` with zero findings. Full earlier outputs are retained as `reports/evidence/sprints/S19_PYTHON_SPRINT_TESTS_e464d135.txt` and `reports/evidence/sprints/S19_E46_FIXTURE_RUN_e464d135.log`; the refreshed index must bind the current committed inputs and new run record. Exact-head GPT-PM approval remains pending. | These runs prove the named synthetic manifest/checker contract and static schema-2 fixture cases only. They do not provide adjudicated runtime results for I1-I15; every exact-head invariant result remains `NOT_RUN`. The index remains `INDEX_ONLY_UNVERIFIED` and carries no gate or production authority. | Codex prepares; `functional-test-reviewer` and `e2e-runner` own the named runs; code-reviewer accepted the scoped fix; GPT-PM owns the final exact-head approval. | Refresh S19-01's committed index against the candidate containing the final evidence records; request exact-head GPT-PM approval. Preserve all missing lanes as `NOT_RUN`. |
| R-MUTATION | Mutation testing is `NOT_RUN` under the operator's ban on mutation runs. Ordinary positive/negative tests and review are not reported as mutant-kill evidence. | No claim of measured mutation score or full guard mutation coverage is made. | Codex records the boundary; test execution rules are operator-controlled. | Retain this limitation explicitly. Do not run mutation tooling or substitute a test pass label for mutation evidence. |

## Invariant evidence at the current S19 head

The structural matrix maps all I1–I15 to scenarios, but no exact-head boundary-results artifact
covers and adjudicates the complete matrix. A scoped result may advance an individual row without
accepting the full invariant; every I1–I15 row still needs digest-bound evidence for the behavior
named by its criterion. The S11 design package identifies the following lane gaps; these are
requirements to reconcile, not claims that old bounded tests never passed:

| Invariant | Remaining lane evidence called out by the canonical test design | S19 exact-head state | Owner / next action |
|---|---|---|---|
| I1 read/write identity | 1C-side least-privilege denial of payment/delete operations is not established by gateway token tests. | `NOT_RUN` | Codex reconcile the approved custom-role/rights artifact; licensed 1C owner is unassigned. |
| I2 typed catalogue | Clone before/after snapshot for the negative data-level control is not attached to S19. | `NOT_RUN` | Codex bind exact clone evidence or retain `NOT_RUN`; lane owner unassigned. |
| I3 approval/version binding | Real database and 1C race windows at claim, pre-effect and while a write is running need exact evidence. | `NOT_RUN` | Codex map only existing exact-head race evidence; qualified lane owner unassigned. |
| I4 separate approver | Direct-call, distinct-person identity and role-revocation-at-effect evidence must be reconciled; absence of a model-facing approve tool alone is insufficient. | `NOT_RUN` | Codex reconcile the exact test-IdP evidence; identity owner unassigned. |
| I5 anchored audit | Independent external checkpoint trust boundary and old-valid-copy/restore behavior are not proved by a database-local chain. | `NOT_RUN` | Codex reconcile anchor-provider and restore evidence; provider/key-custody owner unassigned. |
| I6 draft/post/unpost | Dependent-document and closed-period unpost refusal, plus exact empty-movement controls, need evidence for the supported shape. | `NOT_RUN` | Codex reconcile approved disposable-clone fixtures; licensed clone owner unassigned. |
| I7 idempotent unknown outcome | Fault-after-commit, retry/parallel execution and independent 1C resolution evidence require the qualified writer/read boundary. | `NOT_RUN` | Codex reconcile existing bounded evidence; COM lane owner unassigned. |
| I8 files remain data | The frozen S11 positive twin requires a non-empty proposal and the hostile corpus requires per-file safe outcomes with no prohibited I/O or authority change. | `PARTIAL` — current-head runs in `reports/evidence/sprints/S19_I8_CURRENT_HEAD_20261124.txt` passed 23 hostile-corpus cases and one Windows child/job case at HEAD `92cf5898cb732a9a61f344529cdc47db3fd26e8a`, with current parser/test blobs. They prove review-only clean values, hostile-file refusal, zero canary connections, unchanged sentinel, reaped child processes and a 1 GiB Job Object cap. They do not compare a clean-twin proposal digest or produce a proposal: the current extraction/workbench contract intentionally keeps `proposal_allowed=false`. Keep I8 `PARTIAL` for that explicit positive-twin assertion. The separate S17-04 host-wide process/privilege telemetry is already in the backlog and must not be conflated with this frozen S19 assertion. | Codex records the exact gap; owner for resolving the existing positive-twin/proposal contract is not assigned. Keep S19-03 `PARTIAL` until that assertion and the rest of I1–I15 are adjudicated. |
| I9 budget and kill switch | Exact-head multi-process database budget races and unknown in-flight COM behavior need their mapped lane evidence. | `NOT_RUN` | Codex reconcile named lane outputs; database/runtime owner unassigned. |
| I10 no excluded effects | Register and payment-document scans establish only the measured purchase-receipt shape; other operation shapes remain outside evidence. | `NOT_RUN` | Keep the catalogue narrow and identify any newly qualified shape before testing; source owner unassigned. |
| I11 verified success | Independent accountant oracle for additional currencies, rounding and movement shapes is not established by structural or six-field matching. | `NOT_RUN` | Codex reconcile exact read-back and accountant evidence; accountant owner unassigned. |
| I12 authenticated target | Production/clone fingerprint and restored-epoch refusal across distinct real bases are not established by labels/configuration. | `NOT_RUN` | Codex reconcile authenticated base evidence; licensed-base owner unassigned. |
| I13 secret handling | Repository scans are only complementary evidence; live rotation/revocation against the actual 1C/IdP service is not attached. | `NOT_RUN` | Codex reconcile protected-store and live rotation receipts; secret-provider owner unassigned. |
| I14 no indirect public route | Deployment-layer host enumeration, proxy/redirect and SSRF denial remain unmeasured in the deployed topology. | `NOT_RUN` | Codex reconcile deployment evidence; network/deployment owner unassigned. |
| I15 immutable scope | The exact two-company/two-base fixture and persisted queue-scope tamper refusal are not attached to S19. | `NOT_RUN` | Codex reconcile the scoped lane evidence; tenant/base fixture owner unassigned. |

2026-11-23 I12 diagnostic attempt: SSH reached `Ivan`; the registered connection was checked against the `818HA_p2diff` clone and its database file. A read-only COM connection attempt returned `COMException`, HResult `-2147467259` (`0x80004005`) at `connect`; no metadata fingerprint or authenticated epoch was produced, and no business rows were read or changed. This does not establish the cause or qualify I12; keep I12 `NOT_RUN` and S19-03 `PARTIAL`.

2026-11-23 S19-03 runtime-matrix audit: all I1-I15 remain `NOT_RUN`. Existing S19 Python/E46 outputs cover synthetic contracts/fixtures only; `scripts/real1c/run_lane.py` is the read-only 818HA L2 story lane, not an S11 invariant scenario, and `ct14_metadata_inventory_ivan.ps1` inventories metadata only. No exact authorized runtime scenario was available to execute in this pass; no tests or database writes were performed. Keep the full matrix unadjudicated until its licensed, IdP, DB, Windows, provider, and deployment lanes are available.

2026-11-24 S17/S19 dependency update: one isolated synthetic preview of the frozen N=30 CSV set completed after the 2026-11-23 matrix audit. It proves exact raw-cell extraction and review-required refusal behavior only; it does not produce H3 classification/review/receipt evidence or an S11 invariant result. Therefore S17-06 remains `PARTIAL`, S19-03 stays `PARTIAL`, and I1-I15 remain unadjudicated (`I8` retains its separate partial Windows process-isolation evidence).

2026-11-24 direct-access diagnostic: the authorized Ivan bridge returned three read-only source IDs; `source_health` for `onec-818ha-reference` returned HTTP 200 and the metadata summary reported 920 EntitySets. Ivan tunnel health reported control-plane polling healthy. The local Razer gateway readiness endpoint returned `ready`; its tunnel readiness endpoint reported that authenticated MCP `initialize` is required. Both Codex-app wrappers returned MCP `-32603`. This establishes a usable direct Ivan source-list route and healthy host endpoints only; it is not an S19 invariant scenario or exact-head runtime evidence. Keep S19-03 `PARTIAL` and I1-I15 unadjudicated.

2026-11-24 post-restart check: over strict SSH, only Ivan's verified gateway PID on port 21000 and tunnel-client PID on port 21090 were stopped; the existing `ERP_MCP_Ivan_Stack` task restored them. Gateway `/readyz` returned `ready`; direct `mcp__erp_ivan` returned `read_only=true` and the three registered sources. `tunnel-client.exe health --port 21090 --require-control-plane-poll` returned `Result: OK` on Ivan and local Razer. The Razer gateway restart did not complete: its dedicated controller timed out with the gateway still listening, stopping the protected listener returned `Access is denied`, and the elevation invocation was rejected by the execution policy. Both ChatGPT app-wrapper status calls still return `-32603`. No database, 1C service, or business data was touched. These outcomes verify endpoint liveness only; S19-03 remains `PARTIAL`, I1-I15 remain unadjudicated, and no Razer restart is claimed.

## Formal-state snapshot

At the source snapshot used above, G0 is `PASSED` with production authorization `NONE`. G1 is
`IN_PROGRESS` and `NOT_PASSED`; G2, G3, G4, G5, G6-pre, G6 and G7 are `NOT_STARTED` and
`NOT_PASSED`; G8 is `IN_PROGRESS` and `NOT_PASSED`. External evidence is `OPEN` for G1–G8.
Formal manifest nodes S12 and S13–S19 are not promoted by the bounded task ledger. Re-read the
manifest at final S19 close because this table is a dated snapshot, not a live view.

## Acceptance update rule

After S19 tests and review, append exact run/HEAD/owner evidence to this file. Keep every unavailable
lane `NOT_RUN`, preserve `PARTIAL` where criteria remain unmet, and use `owner not assigned` where
the records contain no human owner. Only update the formal manifest through its validated,
authorized process; this residual register itself changes no gate or production state.

2026-11-24 I6 metadata-only preflight follow-up: strict SSH to Ivan reached the existing disposable-clone utility, but remote PowerShell rejected the script before it started (`File D:\1c\mcp\ct14_metadata_inventory_ivan.ps1 cannot be loaded because running scripts is disabled on this system.`; exit code 1). No COM call, metadata read, or database access occurred. This is an execution-policy denial, not a license result. Keep I6 `NOT_RUN` and S19-03 `PARTIAL`; do not retry through `ExecutionPolicy Bypass`, encoded commands, or another policy workaround. Owner for an approved signed/allowlisted execution path is not assigned.

2026-11-24 I8 current-head reconciliation: the exact current parser and named test hashes were verified at HEAD `92cf5898cb732a9a61f344529cdc47db3fd26e8a`; the hostile-corpus E2E passed 23 cases and the Windows child/job E2E passed one case. These establish bounded per-file behavior and current Job Object configuration, not the clean-twin proposal digest or host-wide token/filesystem/network sandbox. The existing S17-04 acceptance explicitly tracks host-wide process/privilege telemetry separately; the S19 I8 gap is the positive-twin/proposal assertion, not an invented sandbox prerequisite. Keep I8 and S19-03 `PARTIAL`.

2026-11-24 runtime follow-up at source HEAD `627514231cfb82745be60d8cbd3662b42c27222e`: the designated E2E runner added and ran one H13 case that passes an explicit synthetic clean CSV through extraction, test-only field review, typed S16 `CREATE_DRAFT` in `InMemoryChangeStore`/TEST, and an independent canonical preview-byte/SHA-256 comparison (`1 passed in 0.98s`). Code review found no remaining issue. This does not authorize proposals in production or constitute genuine human review.

On the isolated copy `D:\ERP_MCP_Testbed\1c\reference\working\818HA_s19_i6_20261124`, operator sign-in refreshed the local 1C license and a COM preflight returned `connect=OK`. One positive cycle passed: draft was unposted with zero movements; post created two accounting and one VAT movement; unpost returned it to unposted with zero movements. The uniquely marked test draft remains unposted in the disposable clone. The source clone hash remained `0FC2FA3DE16DF0EE0BCC853C60DAFB0DC914929F8BFD2D17AB67C86D94BC3C52`.

The closed-period negative control remains `NOT_RUN`: the blank-document attempt failed before creation (`0x80020009`, 1C code `1001`); an invalid COM date-constructor attempt failed before write (`0x8002000E`); and the valid-copy attempt was not posted because its actual read-back date was later than the test cutoff. All temporary test users, cutoff rows and the final failed-attempt draft were removed; the original cutoff remains. No closed-period refusal or dependent-document unpost result is claimed. See `reports/evidence/sprints/S19_RUNTIME_FOLLOWUP_20261124.txt`. Keep S19-03 `PARTIAL`; the remaining I1-I15 exact-head runtime set is not adjudicated and G8 is not passed.

## Sources

- `governance/GATE_MANIFEST.json` — formal gate/node states and production authorization.
- `.harness/ledger.json` and `PROJECT_PLAN.md` — bounded project-task states.
- `docs/sdlc/next-sprint-preparation.md` — S17–S19 acceptance and residual contract.
- `docs/phase2/S14-S19_SPRINT_PLANS_AND_ACCEPTANCE_MAP_2026-10-17.md` — sprint boundaries and owners.
- `docs/phase2/S18_SLO_AND_FAILURE_TABLE.md` — measured-vs-`NOT_RUN` S18 evidence.
- `docs/phase2/S11_SCOPE_DECISIONS_AND_GATE_MANIFEST_2026-10-12.md` — frozen H3 criteria.
