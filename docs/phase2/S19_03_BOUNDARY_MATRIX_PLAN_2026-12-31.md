# S19-03 boundary matrix sprint plan (2026-12-31)

Sprint `S19-03-BOUNDARY-MATRIX`, branch `codex/s19-03-boundary-matrix`. Operator instruction of 2026-12-31:
close S19-03 and run a sprint with checks on the test lanes.

## Acceptance criterion (unchanged)

`docs/sdlc/next-sprint-preparation.md`, V2-S19-03: "Given invariants I1-I15 and active golden scenarios, when
completeness is checked, then each invariant maps to at least one passing enforcement-boundary assertion."
`docs/phase2/S11_TEST_DESIGN_PACKAGE_2026-10-12.md` section A names the boundary and the mapped scenarios of every
invariant. The machine check is `scripts/check_s19_invariant_matrix.py`: it accepts a PASS only when the assertion
exists in a test file tracked at one tested commit and its evidence file is bound by digest.

The criterion does not ask for all 46 scenarios on every lane. That is gate G8, which stays `NOT_PASSED`.
Passing this matrix does not mean C1, release readiness or production authorization.

## Why the November evidence did not close the task

It consists of separate component runs on several commits and on uncommitted files, and no results file was ever given
to the checker. This sprint runs one assertion set at one committed head and records the results in the checker format.

## Lanes

| Lane | Where | What it can prove |
|---|---|---|
| A-1C | Main machine, disposable clones under `D:\ERP_MCP_Testbed\1c\reference\working` | Real 1C rights, documents, movements, base identity |
| A-PG | Main machine, invocation-owned PostgreSQL containers | Real ledger transactions, roles, row security, processes |
| B-NET | Second laptop `Ivan` | Real network reachability of the write listener from another host |

`Ivan` has no Docker, no PostgreSQL and no testbed clone (checked 2026-12-31), so lanes A-1C and A-PG run on the main machine.

## Assertion per invariant

"Existing" is a test already in the repository that is rerun unchanged; "new" must be written in this sprint.

| Inv | Scenario | Lane | Assertion that must pass at the boundary |
|---|---|---|---|
| I1 | E17 | A-1C | new: the write account, connected to 1C, is refused by 1C itself when it creates a payment document and when it deletes a receipt; the snapshot is unchanged. A v1 gateway token test with a write audience is added on HTTP |
| I2 | E15 | A-1C | new: a non-catalogue and a nested field are refused by the real port with zero creates and writes; twin: the same string in a legitimate text field is stored and read back verbatim |
| I3 | E23 | A-1C | existing live hand-edit test, plus existing PostgreSQL approver-epoch test at dispatch (E20) |
| I4 | E29 | A-PG | existing: approval needs a distinct person and a single-use bound nonce, in the database |
| I5 | E36 | A-PG | existing: a coherently recomputed chain is caught by the retained checkpoint and the next claim is refused |
| I6 | E14 | A-1C | existing live post-path test: the document stays unposted in 1C |
| I7 | E25 | A-1C | existing live unknown-outcome test: found by marker, never resent, one document |
| I8 | E40 | A | existing: the hostile file reaches no canary listener and does not change the sentinel |
| I9 | E38 | A-PG | existing: parallel processes never reserve more than the grant |
| I10 | E42 | A-1C | new: after a real post inside a rolled-back transaction every recorder register is scanned; only accounting and VAT rows exist, payment-document counts are unchanged |
| I11 | E9 | A-1C | new: movements read back from 1C are verified against an independent expectation; each distortion of the enumerated set is red and the clean twin is verified |
| I12 | E35 | A-1C | new: the real COM lane connects to two distinct bases; the matching fingerprint is admitted and the other base is refused |
| I13 | E30 | A-1C | new: after rotation the old 1C credential is refused and the new one works; a planted canary secret does not appear in logs, errors or artifacts, and the scanner finds its positive twin |
| I14 | E16 | B-NET | new: the real private HTTPS listener on `Ivan` answers locally, is unreachable from the other host, and refuses forwarded and foreign-host requests; the public v1 surface has no write tool |
| I15 | E32 | A-PG | new: 2 tenants x 2 companies x 2 bases; every cross-scope call in the matrix is refused in the database and state is unchanged; the test reads the granted entries from the catalog and names each entry it does not exercise |

A test that only repeats a fake or an in-memory double does not count for the row.

## I12 identity requirement (found before the first licensed run)

The contract defines the base fingerprint as the authenticated infobase id plus an epoch. The draft I12 test uses
metadata names and table row counts. Those change with every business write and can be equal in two copies, so they are a
content snapshot and not an identity; a pass with them does not count for the row. First measure on both clones, read-only,
which per-base identifier 1C itself exposes (for example an infobase identifier constant of the standard subsystem library,
if this configuration has one) and whether it differs between a base and its copy. If only a registry epoch can tell copies
apart, the test must bind that epoch and say so. If no authenticated identifier is available, I12 stays `NOT_RUN` and S19-03
stays open. No product code supplies `read_base_fingerprint` to `windows_com_sta_lane` today; that is part of this check.

## Safety rules

- Writes go only to the disposable clone allowed by `ct14_common.guard`, inside a transaction that is rolled back, except the
  already authorized reset of the test account `CT14_NARROW`. Other clones are opened read-only.
- No forced termination of 1C, no change to a clone someone is using, no production base, no secret value in output or evidence.
- PostgreSQL containers are created and removed by the test fixture only.
- On `Ivan` nothing under `C:\ai-worker` or the 1C client is touched; the paused ERP_MCP stack stays paused.

## Tasks

1. `S19-03B-01` tests for lane A-1C (`tests/phase2/test_s19_boundary_onec_live.py`).
2. `S19-03B-02` tests for lanes A-PG and B-NET (`tests/phase2/test_s19_boundary_scope_sql.py`, `tests/phase2/test_s19_boundary_network.py`).
3. `S19-03B-03` one run at one committed head, evidence files, results file, checker exit 0, documents, adjudication.

If an invariant fails, the product defect is fixed first. If it cannot be proven, its row is recorded as `NOT_RUN` or
`BLOCKED` and S19-03 stays open.
