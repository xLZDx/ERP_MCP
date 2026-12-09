# Remote qualification setup packages

There are two separate launch packages: one for a Windows workstation and one for a Linux server. Both use the same wizard, save progress locally, and are intended for an isolated qualification gateway, not the production 1C server. Build the archives from the reviewed ERP_MCP revision intended for the qualification host, then extract the selected archive on that host. Each archive includes the tracked ERP_MCP gateway Docker build context, pinned runtime requirements, migrations, license and upstream manifest. The builder and installer reject an individual runtime file over 64 MiB or a total runtime bundle over 512 MiB. After PostgreSQL/Redis setup, the wizard can optionally build the gateway image. A later explicit step can create restricted PostgreSQL roles and apply tracked migrations to that wizard-created database only. The gateway service still does not start automatically; external OIDC, source policy and approved 1C routing remain separate configuration and evidence stages.

Build downloadable archives from the repository root with `python scripts/remote/build_qualification_packages.py`. The generated Windows ZIP and Linux tarball are written under `dist/remote-qualification/`; `SHA256SUMS.txt` contains their digests. The builder refuses to overwrite existing artifacts; use `--output-dir dist/remote-qualification/<release-name>` for a new versioned output. They contain the shared wizard, the relevant OS launcher, this guide, and the tracked gateway Docker build inputs under `runtime/`. The container image includes only `scripts/migrate.py` from the repository's scripts tree; unrelated 1C utilities and test scripts are excluded. The build context includes `runtime/SOURCE_MANIFEST.sha256`, which lets the operator verify each included build input before a later gateway image build.

Both archives also include `install_tunnel_client.py`. Run it on the host that will reach the private MCP endpoint (it can be the gateway host or a separate private node):

```powershell
py -3 install_tunnel_client.py
```

```sh
python3 install_tunnel_client.py
```

The installer fetches OpenAI `tunnel-client` v0.0.21 for the detected Windows/Linux architecture, checks the archive against a SHA-256 digest pinned in the package, extracts it under the user's private qualification state directory, and runs only `--version`. It does not need an OpenAI key, create a tunnel, start the client, configure a service, or add a ChatGPT app. On a separate node, transfer the one installer file from the package and run it there; Python 3 is required. The OpenAI key, tunnel ID and gateway MCP address are entered later through the protected setup flow, never into the installer or journal.

### Connect the installed client to OpenAI

After the gateway is running at its final HTTPS MCP endpoint, start the bundled guided connector on the host that can reach it:

```powershell
py -3 start_tunnel_client.py
```

```sh
python3 start_tunnel_client.py
```

Have an OpenAI Platform tunnel already created and associated with the ChatGPT workspace. The wizard asks for its complete `tunnel_...` ID, the reachable ERP_MCP gateway HTTPS MCP URL ending in `/mcp` (never a 1C address), and a restricted runtime API key. Create that key with only Tunnels Read + Use for the selected tunnel; do not enter an organization admin key. The key is read with hidden terminal input, passed only as `CONTROL_PLANE_API_KEY` in the client process environment, redacted from displayed client output, and never written to the wizard journal or a config file. The child process receives only a small operating-system environment allowlist, not inherited credentials.

The gateway Compose service publishes only to host loopback at `127.0.0.1:${ERP_MCP_QUALIFICATION_GATEWAY_PORT:-8765}`. For a tunnel-client on that same host, enter `http://127.0.0.1:8765/mcp`; the launcher permits plain HTTP only for `localhost`/loopback. A tunnel-client on another machine must use a separately secured HTTPS route to the gateway. The launcher runs `tunnel-client doctor --explain` first and starts `tunnel-client run` in the foreground only when the doctor succeeds and the operator types `YES`. Ctrl+C stops the foreground process. It does not create a Platform tunnel or key, configure gateway OAuth, add/authorize the ChatGPT app, configure a Windows/Linux service, or test access to 1C. In ChatGPT, an authorized workspace user still needs to add the custom MCP app, set its OAuth details if required by the gateway, and test it with that user's own identity. Keep accountant and administrator identities separate and verify their allowed sources/scopes in the gateway.

| Package | Start command | Where the application services run |
|---|---|---|
| Windows | `scripts\\remote\\qualification-wizard\\windows\\install.ps1` | Linux containers through Docker Desktop + WSL 2 |
| Linux | `sh scripts/remote/qualification-wizard/linux/install.sh` | Docker Engine Linux containers |

Neither package writes credentials into the terminal journal. After confirmation, each creates a unique Docker Compose project with private PostgreSQL 16 and Redis 7 containers. The generated owner, Redis and database-role passwords are kept in private files under the state directory and are never printed. Internal database URLs are assembled in memory from those files and the Compose service names. The database/cache network is internal, no ports are published, and data persists in a named Docker volume. Before creating the project, the journal records SHA-256 of the shared wizard, selected OS launcher, both Compose files and runtime source manifest. Resume refuses a different payload or a pre-fingerprint journal with an existing project, instead of silently continuing under changed installer code. The wizard verifies every runtime source file against its bundled manifest before any side effect. After dependencies are ready, it can optionally build the gateway image and verify its image ID and source-manifest label. On separate confirmation, it can create restricted runtime/admin/control/capability roles and apply the tracked migrations to only that new database volume. The optional source-secret directory is mounted read-only at `/run/secrets`; it excludes the database owner and Redis secrets. The gateway service is not started by these steps. After the handoff instructions, the wizard can record operator-confirmed IdP, tunnel, ChatGPT, accountant and Admin steps as `USER_REPORTED`; this is an unverified self-report, not connection or authorization evidence. A healthy database/cache or a built gateway image does not mean ERP_MCP or an external connection is ready.

## Gateway configuration required before starting the service

The image build is not a configured gateway. Before a later service start, provide the production configuration from a protected deployment environment. The current wizard does not create or store these values. When the image exists, it can run the actual gateway `Settings()` validator in a temporary, automatically removed container. This checks the explicit required settings and their production constraints without connecting to PostgreSQL, Redis, IdP, 1C, or OpenAI and without starting the gateway. It records `gateway_config=CONFIG_VALIDATED`; this does not prove credentials work or endpoints are reachable. If skipped or no image exists, the operator may save only `gateway_config=USER_REPORTED`. The gateway runtime remains `NOT_RUN` in either case.

Only the explicit `BAG_*` environment allowlist in the wizard and `compose.gateway.yml` is passed from the wizard process into the temporary container or a later gateway service. The validation container runs the immutable image ID on the existing internal network, with a read-only filesystem, no capabilities and automatic removal. Keep values in a protected deployment environment and out of terminal transcripts, journals and Git. The Compose file contains names only; it does not persist values in the package.

- HTTPS MCP/OAuth: `BAG_PUBLIC_MCP_URL`, `BAG_OAUTH_ENABLED=true`, `BAG_OAUTH_ISSUER`, `BAG_OAUTH_AUDIENCE` (must equal the public MCP URL), `BAG_OAUTH_JWKS_URL`, and the accountant-facing `BAG_OAUTH_REQUIRED_SCOPE` (default `onec:read`).
- Source network policy: exact `BAG_SOURCE_HOST_ALLOWLIST` entries and `BAG_SOURCE_EGRESS_CIDRS`. If using an OData sidecar, also configure `BAG_ODATA_SIDECAR_URL` and `BAG_SIDECAR_EGRESS_CIDRS`.
- Separate database roles and URLs: runtime `BAG_DATABASE_URL`, administrator `BAG_ADMIN_DATABASE_URL`, migration owner `BAG_MIGRATION_DATABASE_URL`, and `BAG_REDIS_URL`.
- Secret provider: `BAG_SECRET_PROVIDER=file` or `gcp`; production rejects `env`. The provider supplies configured source/sidecar credential references; it does not load database URLs. Inject DSNs and OIDC client secrets through a protected deployment environment mechanism supported by the deployment platform. Never paste them into this wizard, its journal, Git, or logs.
- Admin UI: `BAG_ADMIN_API_ENABLED=true`, `BAG_ADMIN_UI_ENABLED=true`, a distinct `BAG_ADMIN_OAUTH_AUDIENCE`, `BAG_ADMIN_OAUTH_REQUIRED_SCOPE` (default `erp_mcp:admin`), `BAG_ADMIN_OIDC_AUTHORIZATION_URL`, `BAG_ADMIN_OIDC_TOKEN_URL`, `BAG_ADMIN_OIDC_CLIENT_ID`, `BAG_ADMIN_OIDC_CLIENT_SECRET`, and `BAG_ADMIN_OIDC_REDIRECT_URI`. If enabling Admin mutations, also provision the separate `BAG_ADMIN_CONTROL_DATABASE_URL`. The Admin audience and scope must remain separate from MCP.

These names come from the shipped gateway settings and `deploy/PRODUCTION.md`; this list is a preparation checklist, not a validator or proof that the values work. Do not start the gateway image until the protected configuration and least-privilege database roles exist.

## Windows package

Supported route: supported Windows 10/11 workstation, Python 3.12+, WSL 2, and Docker Desktop using Linux containers. Windows Server is not supported by Docker Desktop. PostgreSQL and Redis run in Linux containers; do not install the legacy Windows Redis bundle for this route. The launcher offers Python 3.12 installation through `winget`; it offers Docker Desktop installation separately and then asks the operator to start it and rerun the wizard. For commercial use, Docker Desktop requires a paid subscription when an organization has more than 250 employees **or** more than USD 10 million in annual revenue.

After extracting the Windows ZIP, open PowerShell in the package root and run as the account that will administer this qualification host. Do not run the wizard from a repository checkout: it requires the packaged `runtime/` source tree and verifies that tree before setup:

```powershell
.\scripts\remote\qualification-wizard\windows\install.ps1
```

The wizard stores its non-secret journal and a value-free `qualification-status.md` stage summary under `%LOCALAPPDATA%\ERP_MCP\qualification`. WSL 2 and supported Windows hardware/OS versions remain host prerequisites. Docker Desktop installation is interactive and may require a reboot.

## Linux package

Supported route: a dedicated Linux gateway with Python 3.12+, Docker Engine, the Docker Compose plugin, and at least 10 GiB free disk space. On Ubuntu 24.04 LTS, the launcher can offer Python/Docker package installation from Ubuntu and Docker's signed APT repository. It does not remove conflicting container packages or grant membership in the root-equivalent `docker` group. On another Linux distribution, Python 3.12 and Docker Compose must already be installed; if either is missing, the launcher stops and does not try a distro-specific package manager.

After extracting the Linux tarball, change to its package root and run:

```sh
sh scripts/remote/qualification-wizard/linux/install.sh
```

The wizard stores its non-secret journal and a value-free `qualification-status.md` stage summary under `~/.erp_mcp/qualification` with owner-only permissions.

## External account prerequisites

- Secure MCP Tunnel requires a Platform organization with tunnel access. A person who creates or edits a tunnel needs `Tunnels Read` and `Tunnels Manage`; the runtime key used by `tunnel-client` needs `Tunnels Read` and `Tunnels Use`. The runtime key is not an admin key.
- Associate the tunnel with both the Platform organization that owns it and the ChatGPT workspace that should discover it. Platform organization roles and ChatGPT workspace permissions are separate controls.
- Custom MCP server connections are available in ChatGPT Business and Enterprise/Edu on the web, subject to workspace policy. Business creation is limited to admins/owners; Enterprise/Edu can grant connection-creation by RBAC, while publishing remains an admin/owner action. Do not assume these controls are enabled for a particular account.
- ChatGPT app creation and OAuth are completed by an authorized person in ChatGPT. The current wizard does not perform those account actions.
- See the [OpenAI custom MCP connection guide](https://developers.openai.com/api/docs/guides/custom-mcp-server), [Secure MCP Tunnel guide](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels), and the upstream [`tunnel-client` onboarding guide](https://github.com/openai/tunnel-client/blob/master/docs/onboarding.md).
- See the [Docker Desktop Windows requirements and license](https://docs.docker.com/desktop/setup/install/windows-install/) and [official Ubuntu Docker Engine installation guide](https://docs.docker.com/engine/install/ubuntu/).

## Later: connect the isolated gateway to OpenAI and ChatGPT

Do these steps only after the ERP_MCP gateway is running and OAuth has been configured. PostgreSQL/Redis readiness alone is not enough to create a working ChatGPT connection. A tunnel-client on the same host uses the loopback URL `http://127.0.0.1:8765/mcp`; a client on another host needs a reachable HTTPS gateway route.

1. In OpenAI Platform, an authorized person creates or selects the tunnel. Give the tunnel both the Platform organization and ChatGPT workspace that need to use it. Tunnel creation/editing requires `Tunnels Read` + `Tunnels Manage`; the runtime identity needs `Tunnels Read` + `Tunnels Use`.
2. On a host that can reach the private gateway, run `install_tunnel_client.py`, then `start_tunnel_client.py`. The launcher walks through Platform tunnel selection/association, tunnel ID, gateway MCP URL, hidden runtime-key entry, `doctor --explain`, and foreground `run`. The runtime key is not saved or printed. Keep this process running for ChatGPT discovery and tool calls.
3. In ChatGPT on the web, go to **Plugins → + → Add custom MCP server**. Choose **Tunnel**, then select the same tunnel or paste its `tunnel_id`; do not paste the private ERP_MCP MCP URL. Configure the gateway's OAuth if requested, review the risk warning, and create the plugin. The tunnel carries MCP traffic; it does not replace the gateway's OAuth or source/company authorization.
4. Sign in through OAuth as the named accountant test identity. Review the discovered tools and confirm that they expose read-only 1C operations.
5. As the accountant, first call `system_status` and `sources_list`, then check only `source_health` for the exact approved test source. Do not query business rows until its identity and grants are approved. Separately sign into the Admin Control Center with the named admin identity to confirm admin access; do not use that admin identity as the accountant test.

If the wizard topology selects the gateway host for `tunnel-client`, it offers to install the pinned binary there and records `INSTALLED` only after its version command succeeds. For a separate host, the operator runs the same bundled installer and launcher there; a `USER_REPORTED` marker is not remote verification. The launcher does not create the Platform tunnel or key, configure OAuth/IdP, add the ChatGPT app, or prove either identity's permissions. If OAuth is used, the authorization server itself must be reachable by the browser and by any component that needs to call its endpoints; the tunnel only forwards MCP traffic and does not automatically tunnel the authorization server.

## What happens when you launch either package

1. Install or check the local prerequisites: Python 3.12; Docker Desktop on Windows or Docker Engine on Ubuntu 24.04; Docker Compose.
2. Choose an L2 qualification setup. This package prepares private PostgreSQL/Redis, can build the gateway image, create restricted database roles and apply migrations, validate the production settings shape, and optionally start the gateway after a separate confirmation. The Admin UI is served by the gateway; the wizard does not provision an IdP or 1C target. Choosing L1 stops before Docker services start because the synthetic stack is not included in these archives. For the existing Windows repository L1 route, use `scripts/e2e/up.ps1`; this is a separate setup and is not included in the Linux archive. Confirm that the selected host is assigned for the isolated setup; this confirmation does not prove that an approved 1C test copy exists. The wizard records where PostgreSQL/Redis, the 1C access route, Admin/IdP and OpenAI tunnel-client will sit. These are placement categories only: it does not accept arbitrary 1C URLs or credentials, and the exact OData publication must be taken from the verified owner attestation. The non-secret progress journal stays outside the checkout.
3. Check that Docker is running with Linux containers and that there is at least 10 GiB free.
4. After a separate confirmation, create private secret files and start PostgreSQL and Redis in a new isolated Docker project. The database/cache ports are not published on the host. The wizard records only the project identifier and stage status.
5. Optionally build the gateway image from the verified bundled source manifest. The image stays stopped.
6. After another explicit confirmation, create restricted database roles and apply the tracked migrations only to that package's new PostgreSQL volume. A retry reuses the same private password files and the migration runner's history.
7. Optionally pass external production settings through the protected launch environment for the real `Settings()` shape check. The wizard combines them with generated internal database URLs; the check does not verify credentials or reachability.
8. After migrations and `CONFIG_VALIDATED`, optionally start the exact manifest-bound gateway image. The wizard records `INSTALLED` only after Docker reports the exact image running. The gateway binds to host loopback; this does not prove readiness, OAuth, Admin sign-in, 1C access, tunnel connectivity, ChatGPT discovery or accountant permissions.

The wizard exits with code `3` while qualification is incomplete. A value-free `qualification-status.md` lists completed and not-yet-run stages. Admin/OIDC account setup, 1C connection, OpenAI tunnel, ChatGPT app and accountant permissions remain separate steps. An owner-signed attestation for the exact disposable 1C copy is required before a 1C credential or network step; this package does not ask the operator to self-certify that proof. Release-specific paths and hashes are recorded in the `SHA256SUMS.txt` file produced beside each archive. Building or copying a package does not establish runtime readiness; this payload has not been extracted or run.

Use the Linux package on Windows Server; Docker Desktop does not support Windows Server. Named volumes and credentials are intentionally left in place; the wizard never purges them. Never point the qualification wizard at production 1C. The remaining staged flow and acceptance evidence are tracked in `docs/sdlc/REMOTE_QUALIFICATION_WIZARD_UI_SPEC.md` and tasks RQW-02/RQW-03. This is not yet the complete installation package requested for a live remote connection.

