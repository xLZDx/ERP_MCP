# Remote 1C Qualification Wizard UI Specification

Status: requirements/design draft for sprint `REMOTE_QUALIFICATION_WIZARD`; not an installation or production-readiness claim.

## Goal and boundary

Guide an operator through preparing an isolated remote L2 qualification environment, connecting it to an authorized disposable 1C copy, setting up identity and least-privilege access, configuring the OpenAI Secure MCP Tunnel, and registering the MCP app in ChatGPT. The wizard must reuse existing pinned setup paths where possible and record evidence for each completed step.

This is an explicit operator rebaseline for installer/onboarding capability. It does not add a public 1C write operation, make the production gateway writable, or authorize production deployment. Never select an arbitrary customer/production 1C target through the qualification wizard. Existing synthetic Fake1C setup remains a distinct L1 option.

## Actors and journey

- **Infrastructure operator:** has approved access to the remote host, private network, OpenAI organization and identity provider.
- **1C owner:** approves a disposable test copy, OData publication/read account, permitted host/CIDR and test window.
- **Accountant/test user:** receives a named test identity and exact source/company read grants; cannot administer platform roles.
- **Platform administrator:** separately authenticates to the Admin Control Center and manages registry/grants within assigned platform role.

1. Operator starts the signed/pinned installer on the selected remote gateway host and chooses `Synthetic demo (L1)` or `Disposable real-1C qualification (L2)`. Production is not an option in this wizard.
2. Preflight checks OS, runtime/container engine, disk, required ports, DNS, outbound HTTPS, and whether the target is a fresh isolated deployment. Every failure shows a safe reason and a retry/exit action; preflight does not change 1C or production state.
3. Operator confirms topology: gateway host, database placement, Redis placement, optional Windows OData/COM sidecar, 1C publication host, Admin UI/IdP origin, and tunnel-client host. The default is a dedicated gateway VM in the organization’s private network; it need not be installed on the 1C server.
4. Wizard installs or connects PostgreSQL and Redis on private service addresses, deploys the gateway/Admin UI, configures separate runtime/admin/migration DB roles, and records secret-provider references. Database ports are never published to the public internet.
5. For L2, the operator supplies an out-of-band, owner-issued qualification-target attestation binding the disposable clone identity, the canonical full HTTPS publication URL including database alias/path, expected OData metadata fingerprint, source identity, environment class, owner, and expiry. The verifier checks its signature against a pinned trust key and deployment registry and compares the exact full URL before accepting credentials or making a request. It then permits only a bounded authenticated `$metadata` probe; the returned metadata SHA-256 and any configured clone marker must match the attested values before source registration, grant creation, or any business-data read. Unknown/mismatched/expired/production targets refuse before network access; post-probe identity/fingerprint mismatch refuses before further reads or grants. It reports `target-attested`, `metadata-fingerprint-matched`, `reachable`, `authenticated`, and `source-registered` separately.
6. Operator configures the real qualification IdP and distinct data-plane and Admin identities. The wizard helps register a named test principal, exact source/company allow grants, and verifies a denied out-of-scope request. No individual accountant permission is inferred from a platform-admin role.
7. Wizard guides the operator to create/select the OpenAI tunnel and runtime key, installs the pinned tunnel-client, accepts the tunnel ID and hidden process-only key, creates a minimal profile and starts the tunnel. It fetches the MCP protected-resource metadata through that live tunnel, validates the protected resource and exact authorization-server metadata values, compares the origins with the owner-approved deployment record, then updates the profile with exact OAuth trusted-origin and forwarding-origin flags and restarts it. Separate origins require tunnel-client v0.0.21 or newer. The key is never written to config, logs or evidence.
8. Wizard opens a ChatGPT checklist with copyable app name, tunnel selection/ID, MCP resource and OAuth expectations, and exact UI steps. The operator signs into ChatGPT, creates/enables the custom MCP app, scans tools, completes OAuth through the tunnel, verifies the expected test principal/source/company, and confirms the public tool inventory is read-only. App creation is manual unless a supported account API is separately verified. Tunnel health or tool discovery without OAuth does not qualify the real-data connection.
9. Wizard presents Admin Control Center URL separately from the MCP tunnel, opens it for admin sign-in, and guides creation/checking of admin roles, source grants, audit visibility, and role-denial cases.
10. A final report lists each stage as `NOT_STARTED`, `READY`, `CONNECTED`, `AUTHENTICATED`, `AUTHORIZED`, `QUALIFIED`, `FAILED`, or `NOT_RUN`, with timestamp, code/config fingerprint, safe diagnostics and evidence links. It never labels installation alone as accounting or production acceptance.

## Resume journal and concurrency contract

- A local journal is the authoritative wizard progress store. It lives outside the repository under an operator-selected private state directory with owner-only ACL/permissions. It contains stage IDs, non-secret resource identifiers, target-attestation digest, sanitized configuration fingerprints, operation IDs, timestamps and observed outcomes only. Credentials, tokens, DSNs, private keys and business data are forbidden.
- Before any external side effect, persist an `INTENT` record with a unique operation ID, stage, exact target binding and expected result. After the action, persist `OBSERVED` with safe result identifiers and fingerprints. Use server idempotency keys where supported.
- Acquire an exclusive OS-level lock for one wizard process per state directory. A second process exits with an actionable “setup already running” state and does not proceed. Stale-lock recovery verifies recorded PID plus process-start identity and reconciles the last operation before resume.
- After restart/retry, inspect the target resource and compare observed identity/configuration fingerprint with the pending intent before repeating an action. If state cannot be proven, stop safely; never rotate/replace credentials, recreate resources, or claim success by blind replay.
- Compensation is limited to stopping resources created by the current wizard run after verifying exact process/container identity. No automatic deletion, database reset, migration rollback, 1C write, or removal of pre-existing resources is permitted. Retain the journal for audit; redact secrets.

## Screens / prompts

| Screen | Prompt and fields | Primary action | Required refusal / recovery |
|---|---|---|---|
| Welcome and target class | Choose L1 synthetic or L2 disposable real-1C; affirm that L2 target is an approved disposable copy. | Continue to preflight | Refuse production, unknown target class, or unapproved live company data. |
| Host preflight | Show detected OS, versions, capacity, ports, network reachability and install path. | Run checks / retry | List each failed check; no partial service install before required checks pass. |
| Topology | Ask where gateway, PostgreSQL, Redis, sidecar, 1C, Admin UI/IdP and tunnel client reside. Show network arrows and required direction/ports. | Validate topology | Refuse public DB/Redis listeners, unrestricted sidecar egress or unsupported COM placement. |
| Infrastructure | Confirm isolated deployment name, internal addresses, certificate/secret-provider references and backup location. Never ask for raw database passwords in visible text. | Install / resume | Protected journal, exclusive lock, intent/result records and observed-state reconciliation; retry must not duplicate resources; show safe compensation boundary. |
| 1C target proof | Validate owner-issued attestation, exact canonical full publication URL including alias/path, clone identity, expected metadata fingerprint, source identity, environment class and expiry against pinned trust before credentials/network. | Verify binding | Unknown/mismatched/expired/production target refuses before network. After the bounded metadata request, reject fingerprint/clone-marker mismatch before registration, grants or further data reads. |
| 1C source | Ask exact approved OData publication, source label, host allowlist/CIDR, adapter choice and secret reference. | Test read-only connection | Refuse redirects/off-host routes, non-HTTPS remote targets, direct SQL, arbitrary code, or write credentials. |
| Identity and grants | Ask IdP issuer/audience/scopes, data-plane test subject, exact source/company grants, separate Admin identity/role. | Verify login and ACL | Explicitly show allowed and denied test cases; stop on identity/scope mismatch. |
| OpenAI tunnel/OAuth | Explain OpenAI permissions; create/select tunnel and install client; accept tunnel ID and hidden process-only runtime key; start minimal profile; discover/compare protected-resource and auth-server metadata origins; show exact trusted-origin and forwarding settings; restart final profile. | Configure, doctor, verify OAuth metadata | Require tunnel-client v0.0.21+ for separate origins; reject origin mismatch; never ask for an admin key or save a secret. |
| ChatGPT app | Copyable display name, tunnel selection/ID and resource/OAuth instructions; scan tools, inspect annotations, sign in through OAuth and verify test identity. | Open ChatGPT/checklist | Report manual completion only after OAuth identity/source/company check; tunnel health alone is insufficient. |
| Admin Control Center | Show separate HTTPS URL and role-specific sign-in; guide source/grant/audit checks. | Verify Admin access | Admin UI is not exposed through the public MCP tool catalog; fail closed on missing role or CSRF/session errors. |
| Results | Separate install, service health, 1C connection, IdP authentication, ACL, tunnel, ChatGPT discovery and admin verification. | Save safe report / retry failed stage | Redact credentials, DSNs, business values and raw tokens. State all unrun external steps. |

## Component and topology contract

- **Gateway:** deployment target is a dedicated host/VM with private routes to its dependencies and the approved 1C connector. It may be on the same network as 1C but does not need to share the 1C operating-system host.
- **PostgreSQL:** private service; authoritative source registry, grants and audit. Runtime, admin and migration credentials are distinct.
- **Redis:** private service for bounded/rate-limit state; not the authority for grants or audit.
- **Admin UI/API:** separate control plane, exposed only through approved HTTPS plus the real Admin IdP; never registered as an MCP tool.
- **1C adapter/sidecar:** private and least-privilege; OData uses the approved HTTPS publication. Windows-only COM remains on an approved Windows host and does not move to Linux.
- **ChatGPT Secure MCP Tunnel:** tunnel-client makes outbound HTTPS from a host that can reach the gateway; inbound public ports to the gateway are not required by that tunnel path. The tunnel does not replace end-user OAuth/OIDC or source/company authorization.
- **ChatGPT custom app:** user/workspace action in ChatGPT, separate from installing the server/tunnel. The wizard must show exact values/instructions and record a user-reported completion separately from technical tunnel health.

## Security, privacy, and accessibility

- Only a human operator may supply deployment targets. Model/chat requests cannot choose hosts, URLs, SQL, credentials, source IDs, companies, or executable adapter code.
- Remote 1C endpoints must match the exact operator-approved host allowlist and egress CIDRs; resolve/redirect checks fail closed. Never probe arbitrary Internet hosts.
- Credentials are entered through hidden prompts or an approved secret-provider flow and stored outside Git. Reports contain references/status only, never values.
- Qualification is read-only. Admin control-plane mutations (for example registering a source or grant) are distinct from 1C business writes and require their own authenticated role and audit.
- Every prompt has a label, help text, keyboard operation, visible focus, readable contrast, and a safe error summary; terminal prompts have equivalent accessible text and do not depend on color alone.
- The wizard distinguishes `NOT_RUN` from failure and never changes evidence status based on operator assertion alone.

## Acceptance mapping

| Acceptance | Evidence required | State |
|---|---|---|
| L2 installation journey | Named isolated remote host; resumable stage-by-stage install; exact deployment fingerprint. | Design only; implementation NOT_RUN. |
| Dependency topology | Private PostgreSQL/Redis, gateway/admin and adapter placement; no public DB/Redis; approved paths to 1C. | Design only; runtime NOT_RUN. |
| 1C connection | Exact authorized disposable base; HTTPS OData/approved adapter; read-only credential; independent metadata/health result. | Design only; external remote host and source required. |
| Identity and permissions | Real test IdP; valid/invalid identity; exact source/company allow and deny; distinct Admin role/session. | Design only; runtime qualification NOT_RUN. |
| Tunnel and ChatGPT | Pinned tunnel client, valid runtime tunnel, ChatGPT app discovers exact public read-only tools. | Design only; OpenAI organization and ChatGPT actions NOT_RUN. |
| Admin Control Center | HTTPS admin access; authenticated role checks, source/grant lifecycle and audit path. | Design only; remote deployment/UAT NOT_RUN. |
| Safety | Wrong-host, expired/revoked grant, missing scope, dependency outage, restart/retry and secret-redaction results. | Design only; named acceptance NOT_RUN. |
| Target identity | Mismatched/expired/production-like attestation refused before credentials/network; wrong metadata fingerprint or clone marker refused after the bounded metadata probe but before registration, grants or business reads. | Design only; attestation issuer/registry qualification NOT_RUN. |
| OAuth through tunnel | Minimal tunnel is live before metadata discovery; final profile binds exact origins and pinned v0.0.21+ flags; ChatGPT OAuth resolves the expected test principal with exact grants. | Design only; ChatGPT/OAuth end-to-end NOT_RUN. |
| Resume safety | Concurrent wizard processes, repeated retry, crash after intent and crash after side effect reconcile without duplicate provisioning, secret rotation, or false completion. | Design only; journal/lock implementation NOT_RUN. |
| Production distinction | Report explicitly states L2 qualification does not equal production GO; public 1C surface remains read-only. | Required by design; code review and release gate remain open. |

## Open implementation inputs

The operator selects the actual remote host/OS, disposable 1C copy, supported publication/adapter, approved IdP and secret provider during the guided run. The qualification environment must provide a trusted owner-issued target-attestation source and pinned trust key before source credential exchange; without that authority, qualification is blocked rather than based on self-attestation. The signed binding includes the canonical full publication URL and expected metadata fingerprint. The installer must discover capabilities and validate them; it must not assume values or embed customer-specific defaults. ChatGPT account/workspace entitlement and custom-app controls are checked during manual OpenAI/ChatGPT stages.
