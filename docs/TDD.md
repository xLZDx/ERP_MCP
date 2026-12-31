# Technical Design Document — ERP_MCP 1C-first Production MVP

**Version:** 1.2
**Date:** 2026-10-23
**Status:** SCOPE-FROZEN FOR IMPLEMENTATION — see `SCOPE_FREEZE_BASELINE_2026-10-06.md`

## 1. Purpose

ERP_MCP provides a production-grade, read-only AI integration layer for many 1C information bases.
It presents a safe MCP surface to authorized AI clients while isolating authentication, policy,
source routing, secrets, audit and accounting semantics from the underlying 1C transport.

The first production scope is 1C. ERP and Ferma production adapters reuse the same control plane
later. Ferma is already part of the committed **test/assurance** scope as an independent synthetic
scenario/oracle source; this does not make Ferma a production data adapter.

The scope is frozen except for the explicit 2026-10-22 test-only private writer rebaseline and the
2026-11-28 remote L2 qualification installation wizard rebaseline recorded in
`SCOPE_FREEZE_BASELINE_2026-10-06.md` §§8.2–8.3 and ADR-0009. No production write, adapter family,
or general-purpose deployment capability is promoted.

## 2. Problem statement

One AI user may need access to tens or hundreds of 1C companies. Company access changes regularly,
different customers may run different 1C platform/configuration versions, and some bases expose
standard OData while others require an extension, HTTP service or local COM bridge.

The system must:
- add/revoke company access without code changes or application restart;
- never expose arbitrary target URLs or credentials to the model;
- remain read-only even when an upstream library contains write support;
- detect actual source capabilities instead of guessing from configuration names;
- provide accounting answers that can be reconciled against native 1C reports;
- reuse mature open-source 1C protocol implementations rather than creating a new protocol stack.

## 3. Goals

### G-01 Production-safe remote MCP

Expose a Streamable HTTP MCP resource protected by OAuth/OIDC, with per-request identity,
authorization and audit.

### G-02 Multi-company source control

Support at least 150 active 1C sources per operator/principal as the initial design target, with
source/grant changes effective without service restart.

### G-03 Version/configuration tolerance

Use behavior-first capability negotiation to route sources to the safest compatible read transport.

### G-04 Read-only accounting access

Provide metadata, bounded entity reads, entity lookup/count and register virtual-table queries,
then semantic accounting tools such as AR/AP, sales, purchases, cash, inventory, VAT and account
turnovers.

### G-05 Evidence-based correctness

No semantic accounting tool is production-approved until its representative outputs are reconciled
against native 1C reports/UI on a real test base.

### G-06 Reusable common control plane

Identity, ACL, source registry, audit, limits, secrets and observability must be reusable by future
ERP/Ferma adapters without weakening their native authorization boundaries.

### G-07 DAD business assurance

Implement the already accepted DAD read-only assurance scope above validated 1C primitives:

- accountant-selected month-close checks;
- invoice/e-factura reconciliation;
- versioned month-close rule packs;
- P&L / Cash Flow / Balance Sheet;
- bank/Z/terminal/customs/CCAC reconciliation;
- tax/payroll prechecks with explicit evidence dependencies and human review.

Missing required evidence must produce an explicit non-PASS state rather than model inference.

### G-08 Dual real/synthetic correctness

Use both:

- a private real-reference 1C test copy for real configuration/known-error/native-report validation;
- Ferma-controlled synthetic scenarios for deterministic edge cases, multi-company isolation, scale
  and an independent expected/oracle.

Neither path may contaminate the other into a correlated false green.

## 4. Non-goals for 1C MVP

The MVP does **not**:
- create/update/delete/post/unpost 1C objects;
- expose arbitrary 1C code execution;
- expose raw administrator credentials;
- emulate internal 1C SQL tables;
- build a new general-purpose OData v3 implementation when a licensed mature implementation exists;
- guarantee universal support for every private/custom 1C installation without capability evidence;
- persist a general-purpose copy/data lake of business transactions;
- act as a generic document-management/archive product beyond evidence required by frozen scenarios;
- add new business-rule families during the active scope freeze without operator rebaseline;
- promote historical test/write capability into the production MCP.

The separate private disposable-clone writer authorized by ADR-0009 is test/assurance infrastructure,
not a production 1C capability and not a model-facing tool.

## 5. Hard invariants

1. **READ-ONLY HARD BOUNDARY:** no production tool can mutate 1C.
2. **FAIL-CLOSED:** production does not start without mandatory auth, state and secret dependencies.
3. AI requests address only a registered `source_id` / `company_id`, never an arbitrary host.
4. Source credentials never enter model-visible context, audit payloads or command-line arguments.
5. Runtime identity comes from a validated bearer token, not caller-supplied principal text.
6. Authorization is evaluated server-side for every source access.
7. Raw business payloads are not retained by default.
8. Audit is append-only from the runtime role.
9. Capability routing is based on observed endpoint behavior; version strings are evidence, not authority.
10. Direct access to internal 1C DB tables is prohibited.
11. Upstream/copyleft license constraints are enforced before source intake.
12. ERP/Ferma adapters must preserve their own tenant/org/oracle boundaries.
13. **SCOPE FREEZE:** implementation work must trace to an already frozen requirement/gate or explicit operator rebaseline.
14. External evidence is untrusted read-only input with provenance; missing evidence is never guessed into PASS.
15. Test-only seed/write credentials and code are isolated from the production read-only runtime.

## 6. Functional requirements

### FR-A Identity and access

- Validate token signature, issuer, audience, expiry and required scopes.
- Resolve subject, client and optional group claims.
- Support subject and group grants.
- Support immediate grant revocation without restart.
- Deny disabled/expired sources and grants.

### FR-B Source registry

Each source has:
- stable source ID;
- project/kind;
- display name;
- endpoint reference;
- secret references;
- enabled/read-only state;
- tags;
- entity allow/deny policy;
- optional platform hint;
- fallback adapter configuration.

No secret value is stored in the registry.

### FR-C Capability discovery

For a 1C source:
- fetch and fingerprint metadata when available;
- detect JSON/Atom behavior;
- detect safe register/query features as needed;
- record adapter profile and evidence;
- classify as `SUPPORTED`, `SUPPORTED_WITH_FALLBACK` or `UNSUPPORTED`.

### FR-D Data access

Normalized read operations must include:
- health;
- capability discovery;
- metadata search/describe;
- bounded query/list;
- entity by key;
- count;
- register virtual-table query;
- pagination/truncation evidence.

Native-query fallback is allowed only through an approved read-only adapter and constrained query
contract.

### FR-E Semantic accounting

Semantic tools must be transport-independent. Initial target domains:
- company snapshot;
- sales/purchases;
- cash/bank;
- inventory;
- receivables/payables and aging;
- account turnover/balance;
- document postings/trace;
- VAT/tax summary where the configuration supports a verified mapping;
- anomaly/reconciliation helpers.

Mappings are per semantic profile, not universal hard-coded account numbers.

#### FR-E SC08 duplicate-counterparty candidates (explicit operator rebaseline 2026-10-07)

Exactly one read-only tool, `counterparty_duplicate_candidates` (concept
`counterparty.duplicate_candidates`, permission `accounting.read`, no migration, no merge/write
capability, no tax-id matching, never native reconciliation). Detection semantics are frozen in
[SC08 contract](SC08_DUPLICATE_COUNTERPARTY_CONTRACT.md); this section only restates the acceptance
obligations (same mutation cases as contract §12). Record: `docs/SCOPE_FREEZE_BASELINE_2026-10-06.md` §8.1.
Each rule below MUST fail a test when broken independently:

- case, whitespace, NFKC and punctuation/underscore variants of one name group together; different
  names do not;
- blank and punctuation-only names are excluded;
- the same `Ref_Key` twice is `COUNTERPARTY_FACT_INVALID`;
- two- and three-member groups are produced;
- a catalog counterparty without company activity is not returned;
- company two does not see company one's pair;
- null-counterparty activity rows are ignored;
- activity truncation stops before the catalog read;
- catalog truncation is INCONCLUSIVE with no partial FINDING;
- shuffled input and duplicated activity rows give an identical result; `group_id` is stable;
- `merge_count` is 0 in every branch;
- no write verb reaches Fake1C or the sidecar;
- no counterparty name appears in audit rows or the gateway log;
- production/no-profile fails closed with zero upstream reads;
- `accounting.read` denial is audited with zero upstream reads.

### FR-F Audit

Record at minimum:
- event ID/time;
- principal subject;
- client ID;
- tool/operation;
- source/company;
- outcome;
- query fingerprint;
- row count;
- duration;
- adapter profile;
- policy/capability version or fingerprint where available;
- error/deny code.

Raw filters/payloads are excluded by default.

### FR-G DAD rule/evidence engine

The accepted DAD business-assurance layer must:

- execute versioned, applicability-aware rules over validated semantic operations;
- identify rule/profile/configuration/effective-date provenance;
- support `PASS|FINDING|INCONCLUSIVE|EVIDENCE_REQUIRED|CAPABILITY_UNSUPPORTED|ERROR`;
- never compile an unrestricted model-generated query into privileged 1C access;
- retain human-review requirements for tax/payroll/legal conclusions.

### FR-H External Evidence Plane

For already accepted DAD scenarios, ingest approved read-only evidence such as invoices, bank
statements, Z/terminal reports, customs/CCAC documents, filed tax forms/receipts and payroll source
documents.

Requirements:

- explicit source/document fingerprint and provenance;
- no model-supplied arbitrary URL fetch;
- bounded parsing/normalization;
- retention/minimization policy;
- private/customer artifacts excluded from public Git/CI;
- missing evidence -> `EVIDENCE_REQUIRED` or `INCONCLUSIVE`.

### FR-I Assurance/testbeds

The implementation must preserve three evidence classes:

- L1 Fake1C fast contract/security tests;
- L2-A Ferma-controlled real-1C synthetic scenarios with independent oracle;
- L2-B private real-reference 1C configuration/known-error/native-report regression;
- L3 controlled target/pilot evidence.

Evidence must state its level; L1/L2 cannot be relabelled L3.

### FR-J Balance by analytics (operator rebaseline 2026-10-07)

`accounting_balance_by_analytics(source_id, company_id, as_of)` returns balances of a profile-approved account set
split by up to three analytics slots. The route (OData `Balance` or the COM bridge) is selected before execution from
persisted capability evidence; any error of the selected route fails closed and never triggers the other route. Both
routes return the same canonical rows with `route` provenance. Required tests: route selection (AVAILABLE, UNSUPPORTED
with and without a binding, UNKNOWN), no runtime fallback, binding mismatch and company-not-in-binding denial, row
outside the account set fails closed, bridge never accepts caller text. See ADR-0008.

### FR-K Private disposable writer qualification (operator rebaseline 2026-10-22)

Provide a separate private service to qualify S12/S13/S14 change lifecycles only on marked disposable
1C clones, initially `818HA_p2diff` on the licensed Ivan lane. It must use the least-privilege
`CT14Писатель` identity; support only create-draft, read-back, post and unpost; and stay bound to
loopback/Tailscale. It is never registered on public/model-facing MCP and must refuse production,
real-company, immutable-reference and unknown base identities.
Its private ingress must authenticate the caller and enforce an explicit least-privilege ACL; the
disposable qualification must show unauthorized callers are refused before admission or COM.

The durable boundary must enforce globally non-reusable call IDs, stable idempotency, stale lifecycle
and process-serving epochs, authoritative outcome lookup, exact S12 signed-evidence recovery, T16
signer independence, and a complete quiescence barrier. PostgreSQL transactions are bounded and end
before COM invocation. Any call that may have entered COM remains unresolved until independent
evidence proves its outcome; timeout, restart or lease expiry never authorizes a retry. The database
and physical COM contracts require separate disposable qualification. Admission stays disabled and
readiness stays `NOT_READY` until both qualify. This requirement does not change production NFR-S3
or authorize a public write route. See ADR-0009 and the S12/S13/S14 phase-two contracts.

### FR-L Remote L2 qualification installation wizard (operator rebaseline 2026-11-28)

Provide a resumable, question-by-question installer for an isolated remote qualification host. It
ships separate Windows 10/11 and Linux launchers (Windows uses Docker Desktop in Linux-containers
mode; Linux uses Docker Engine/Compose) and guides the operator through private infrastructure placement, a disposable real-1C source using an
approved least-privilege adapter, separate IdP data/Admin identities and exact source/company ACLs,
OpenAI Secure MCP Tunnel setup, ChatGPT custom-app registration instructions, and Admin Control
Center verification. It reports installation, reachability, authentication, authorization, tool
discovery, and qualification as distinct evidence states. It must refuse production targets, keep
database services private, use the approved secret provider, and keep public MCP read-only. Creating
an OpenAI tunnel or ChatGPT custom app is a manual guided step unless a supported account API is
verified; local tunnel health is not evidence of app registration. L2 evidence is not production
approval. Before credentials/probes, verify owner-issued attestation for exact disposable clone
identity and canonical full HTTPS publication URL including alias/path, expected metadata fingerprint,
source identity, environment, owner and expiry against pinned trust. After a bounded metadata probe,
refuse fingerprint/clone-marker mismatch before registration, grants or business reads. Start a
minimal tunnel before OAuth metadata discovery, then validate exact origins, configure tunnel-client
v0.0.21+ forwarding flags for split origins, and complete ChatGPT OAuth as the expected principal.
Persist progress only in a private non-secret journal protected by an OS single-run lock; record
intent/result around side effects and reconcile observed state before retry or crash recovery. Never
blind-replay provisioning. See `docs/sdlc/REMOTE_QUALIFICATION_WIZARD_UI_SPEC.md` and sprint RQW-01–03.

## 7. Non-functional requirements

### Security

- HTTPS externally and for production 1C endpoints unless an approved private adapter terminates the
  transport safely.
- DNS-rebinding/SSRF protections.
- no redirect following to arbitrary hosts;
- least-privilege DB roles;
- secret provider boundary;
- dependency/license audit;
- non-root containers;
- bounded request/response sizes and query complexity.

### Reliability

- database and Redis readiness checks;
- one unhealthy 1C source must not make the whole gateway globally unavailable;
- safe retry only for idempotent reads and retryable status classes;
- request cancellation/timeouts;
- source-specific circuit breaking in the data-plane implementation.

### Capacity target

Design target, not yet a measured guarantee:
- >=150 concurrently registered/active client companies for an operator use case;
- horizontal gateway replicas sharing PostgreSQL/Redis;
- bounded per-source and per-principal concurrency;
- no unbounded fan-out across all companies in a single request.

Load-test evidence is required before production GO.

### Privacy/data minimization

- no production credentials in logs;
- no raw accounting data in audit by default;
- optional redaction/anonymization before model return where policy requires;
- no production customer data in public CI/test fixtures.

## 8. Canonical request lifecycle

1. MCP request arrives over HTTPS.
2. OAuth token is validated.
3. Principal/client/groups are established.
4. Tool arguments are schema-validated.
5. Source/company is resolved from server-side registry.
6. ACL and policy are evaluated.
7. Rate/query/fan-out budget is checked.
8. Capability router selects an approved adapter.
9. Secret reference is resolved server-side.
10. Adapter performs bounded read.
11. Response is normalized with provenance/truncation metadata.
12. Audit event is appended.
13. Model receives only the permitted normalized result.

## 9. Primary transport decisions

- Modern OData: reuse `@1c-odata/client` / `@1c-odata/metadata` behavior from the pinned MIT upstream.
- Accounting register semantics: reuse/read-port approved logic/tests from `aprovodka`.
- Local/unpublished/native-query 8.3: reuse isolated `mcp-rsv-data` bridge/extension behavior.
- 8.2.13+: optional isolated GPL service; never copy GPL source into core.
- 7.7: no MVP commitment; reference-only until a real requirement exists.

See adapter census/intake documents.

## 10. Release acceptance summary

Production GO requires all DoD gates, including:
- security and CI green;
- live capability evidence;
- multi-company ACL evidence;
- accounting reconciliation on real 1C;
- load/limit evidence;
- operational runbook and rollback;
- current documentation and provenance.

Implementation completeness without accounting and operational evidence is **not production GO**.

The active scope freeze is not released merely because current code is green. The complete committed
scope defined in `SCOPE_FREEZE_BASELINE_2026-10-06.md` must reach its declared acceptance level
before new product scope is admitted.

## Current implementation and evidence status — 2026-11-23

The 2026-10-23 frozen design above remains the normative product boundary. Later bounded engineering slices are tracked separately in `PROJECT_PLAN.md`; they do not amend the read-only production boundary or imply runtime qualification. As of 2026-11-23, `REBASELINE_FOLLOWUP` and S20 are closed; the registry snapshot of that date (before S17-06 was accepted on 2026-11-25) had 115/119 project-document acceptances, one superseded task outside ERP_MCP scope, and 57/119 native harness-done tasks. At that snapshot the original 112-task project baseline stood at 107 accepted and 55 harness-done. One product obligation remains: `FIN-S1.2` is deferred to final verification. `S19-03` is `ACCEPTED_BOUNDED` since 2026-12-31, effective with the GPT-PM approval of its sprint head (one passing boundary assertion for each of I1-I15 at `fc66b494`, each with a stated limit; G8 stays `NOT_PASSED`). `S17-06` is `ACCEPTED_BOUNDED` since 2026-11-25 for its test-lane scope only (synthetic-generated sources, no production invoice claim).

Release 2 remains `NO_GO`; production authorization remains `NONE`; G8 is not passed. In particular, do not infer 1C period closure from synthetic data, writer deployment from fake/private-ingress tests, H3 N=30 acceptance from deterministic verifier tests, or I1–I15 runtime coverage from the synthetic contract checker. The dated project plan and linked sprint evidence are the acceptance source for those slices.
