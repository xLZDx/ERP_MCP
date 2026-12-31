"""S19-03 boundary matrix, invariant I15 (immutable scope tuple), scenario E32, on a real PostgreSQL ledger.

Matrix: 2 tenants x 2 companies x 2 bases = 8 cells. Company ids, request id, target reference, supplier /
contract / document numbers and business-key hash are identical in all eight cells on purpose. The two bases of a
company belong to different organizations (org-1, org-2); the same pair repeats in every company.

Where the expected codes come from:
  SCOPE_NOT_GRANTED      S12_S13_DISPOSABLE_QUALIFICATION_PREREQUISITES_2026-10-23.md:325
  CHANGE_NOT_FOUND       CHANGE_RECORD_403.md:57 (stated for reads; applied here to mutations without a source)
  NOT_ENTITLED, APPROVER_NOT_INDEPENDENT, APPROVAL_NONCE_INVALID, DIGEST_MISMATCH, PERMIT_MISSING, BASE_HOLD,
  CHECKPOINT_UNAVAILABLE, TARGET_REJECTED, BUDGET_EXCEEDED
                         S12_INTERFACE_CONTRACT_DRAFT_2026-10-12.md:210 lists the codes; which code a given
                         cross-scope or organization mismatch must return is NOT specified there
  CALL_IDENTITY_CONFLICT S13_POSTGRES_ADMISSION_SCHEMA_DESIGN_2026-10-22.md:137
  GRANT_EXHAUSTED        CHANGE_RECORD_403.md:62
  SCOPE_MISMATCH         src/business_ai_gateway/phase2/change/proposal.py:490 (parse_proposal, organization);
                         listed in S12_INTERFACE_CONTRACT_DRAFT_2026-10-12.md:210
The base fingerprints are SYNTHETIC identifiers: no 1C base is read or written. This proves the database
boundary only, not the 1C port and not that a fingerprint identifies a real base.

All calls under test run on separate LOGIN connections of runtime roles (session_user is the actor, not a
superuser). The superuser connection only arranges fixtures and reads row snapshots. The full migration chain
(every numbered file in db/phase2) is applied to a throwaway database in an invocation-owned container.

Every ledger step runs in lockstep: first every off-diagonal caller tries the step for every cell while all
cells are in the state where that step would succeed, each refusal is checked for its code and for an
unchanged snapshot of every change_ledger table (both sides); only then the eight diagonal calls run.
"""
import asyncio
import hashlib
import json
import os
import secrets
import socket
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from _approval_envelope import FIXTURE_NULL_DIGEST, FIXTURE_PAYLOAD, envelope_dict
from _ed25519_fixtures import pub_hex, sign_hex
from _pg_harness import MIGRATIONS, apply_files, disposable_cluster, throwaway_db
from test_change_ledger_sql import M039_WRITER_HOST, L, _m039_admission_identity
from test_s17_hostile_corpus_e2e import REL, _xlsx

from business_ai_gateway.phase2.change import canonical_json, sha256_hex
from business_ai_gateway.phase2.safe_parser import Status, run_isolated

pytestmark = pytest.mark.integration

ORG = "org-1"
SCOPES = [("TA", "co-1"), ("TA", "co-2"), ("TB", "co-1"), ("TB", "co-2")]
BASE_NAMES = ("base-1", "base-2")
CELLS = [(t, c, b) for t, c in SCOPES for b in BASE_NAMES]
FP = {cell: hashlib.sha256("s19/{}/{}/{}".format(*cell).encode()).hexdigest() for cell in CELLS}
ORG_OF = {"base-1": "org-1", "base-2": "org-2"}


def org_of(cell):
    return ORG_OF.get(cell[2], ORG)


def payload_of(org):
    return dict(FIXTURE_PAYLOAD, organization_ref=org)


def digest_of(org):
    return sha256_hex(canonical_json({"payload": payload_of(org), "target_version": "v1"}))


BUSINESS_KEY = hashlib.sha256(b"supplier=cp-1|contract=ct-1|number=N-1").hexdigest()
ROLES = {"req": "requester_role", "apr": "approver_role", "wri": "writer_role", "wrk": "worker_role",
         "chk": "checkpoint_role", "aud": "auditor_role", "ops": "operator_role"}
KEY_VERSION = "s19-synthetic-v1"
LAST_MIGRATION = None     # None = every numbered migration; set only from outside to show an older chain


def actor(kind, scope):
    return f"s19_{kind}_{scope[0]}_{scope[1][-1]}".lower()


def pw_login(cell):
    return f"s19_pw_{CELLS.index(cell)}"


def signer(cell):
    return f"s19-chk-{CELLS.index(cell)}"


def grant_id(scope):
    return uuid.UUID(f"00000000-0000-4000-8000-0000000000{SCOPES.index(scope) + 1:02d}")


class World:
    def __init__(self, db, conns):
        self.db, self.conns = db, conns
        self.admin = db.conn
        self.refusals = 0
        self.snapshot_sql = None

    async def snapshot(self):
        if self.snapshot_sql is None:
            names = [r[0] for r in await self.admin.fetch(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname='change_ledger' AND c.relkind IN ('r','p') ORDER BY c.relname")]
            assert {"records", "events", "claim_tokens", "dispatch_permits", "approvals", "reservations",
                    "writer_leases", "target_locks", "key_locks", "dispatch_attempts"} <= set(names)
            parts = ",".join(
                f"(SELECT coalesce(string_agg(to_jsonb(x)::text,E'\\n' ORDER BY to_jsonb(x)::text),'') "
                f'FROM change_ledger."{n}" x) AS "{n}"' for n in names)
            self.snapshot_sql = "SELECT " + parts
        return dict(await self.admin.fetchrow(self.snapshot_sql))

    async def run(self, login, sql, *args, scope, forged=None, set_role=None):
        """One transaction on the actor's own connection. `forged` writes the scope settings directly, the way a
        hostile caller would, instead of going through set_scope (which would refuse first)."""
        conn = self.conns[login]
        async with conn.transaction():
            if set_role:
                await conn.execute(f'SET LOCAL ROLE "{set_role}"')
            if forged:
                await conn.fetchval("SELECT set_config('change_ledger.tenant_id',$1,true),"
                                    "set_config('change_ledger.company_id',$2,true)", *forged)
            else:
                await conn.fetchval("SELECT change_ledger.set_scope($1,$2)", *scope)
            return await conn.fetchval(sql, *args)

    async def would_return(self, login, sql, *args, scope):
        """Result of the call in exactly the current state; the transaction is rolled back."""
        conn = self.conns[login]
        before = await self.snapshot()
        tx = conn.transaction()
        await tx.start()
        try:
            await conn.fetchval("SELECT change_ledger.set_scope($1,$2)", *scope)
            return await conn.fetchval(sql, *args)
        finally:
            await tx.rollback()
            assert await self.snapshot() == before

    async def refused(self, code, label, login, sql, *args, scope, forged=None, set_role=None):
        before = await self.snapshot()
        try:
            got = await self.run(login, sql, *args, scope=scope, forged=forged, set_role=set_role)
        except asyncpg.PostgresError as error:
            assert str(error).splitlines()[0] == code, (label, str(error))
        else:
            raise AssertionError(f"{label}: expected {code}, the call succeeded and returned {got!r}")
        assert await self.snapshot() == before, (label, "a refused call changed rows")
        self.refusals += 1

    async def cross_scope(self, label, kind, victim, sql, args, own_code):
        """Every other (tenant, company) actor of the same role against `victim`: once with the victim scope
        written into the session settings, once inside its own scope while naming the victim's object."""
        vscope = victim[:2]
        for other in SCOPES:
            if other == vscope:
                continue
            login = actor(kind, other)
            await self.refused("SCOPE_NOT_GRANTED", f"{label} forged-scope {other}->{victim}", login, sql,
                               *vscope, *args, scope=other, forged=vscope)
            if own_code:
                await self.refused(own_code, f"{label} own-scope {other}->{victim}", login, sql,
                                   *other, *args, scope=other)


async def migrate(conn, last):
    """001-018 through the shared harness, then every later numbered file, up to `last` when it is given."""
    await apply_files(conn)
    later = sorted(p for p in MIGRATIONS.glob("*.sql") if p.name[:3].isdigit() and int(p.name[:3]) >= 19
                   and (last is None or int(p.name[:3]) <= last))
    numbers = [int(p.name[:3]) for p in later]
    assert numbers == list(range(19, numbers[-1] + 1)) and numbers[-1] >= (last or 40), numbers
    for path in later:
        raw = path.read_bytes()
        await conn.execute("SELECT set_config('living.migration_checksum',$1,false)",
                           hashlib.sha256(raw).hexdigest())
        await conn.execute(raw.decode("utf-8"))


async def _arrange(db, password):
    conn = db.conn
    await migrate(conn, LAST_MIGRATION)
    logins = []
    for scope in SCOPES:
        t, c = scope
        await conn.execute(
            "INSERT INTO change_ledger.lifecycle_fences(tenant_id,company_id,state,epoch,reason) "
            "VALUES($1,$2,'READY',1,'SYNTHETIC_TEST_FIXTURE') ON CONFLICT(tenant_id,company_id) "
            "DO UPDATE SET state='READY',epoch=1", t, c)
        for kind, group in ROLES.items():
            name = actor(kind, scope)
            logins.append(name)
            await conn.execute(f"CREATE ROLE {name} LOGIN PASSWORD '{password}'")
            await conn.execute(f"GRANT {group} TO {name}")
            await conn.execute("SELECT change_ledger.add_role_scope($1,$2,$3)", name, t, c)
        for kind, cap in (("req", "requester"), ("apr", "approver"), ("ops", "operator")):
            await conn.execute(
                "INSERT INTO change_ledger.principals(tenant_id,company_id,principal,person_id,capabilities) "
                "VALUES($1,$2,$3,$4,$5)", t, c, actor(kind, scope), "person-" + actor(kind, scope), [cap])
        await conn.execute(
            "INSERT INTO change_ledger.grants(grant_id,tenant_id,company_id,currency,amount_limit,count_limit,"
            "post_count_limit,window_start,window_end) VALUES($1,$2,$3,'EUR',1000,100,100,"
            "now()-interval '1 day',now()+interval '30 days')", grant_id(scope), t, c)
        await conn.execute(
            "INSERT INTO change_ledger.role_scope(role_name,tenant_id,company_id) "
            "VALUES('business_ai_private_writer',$1,$2) ON CONFLICT DO NOTHING", t, c)
    for cell in CELLS:
        t, c, _ = cell
        await conn.execute(
            "INSERT INTO change_ledger.targets(tenant_id,company_id,base_fingerprint,organization_ref,"
            "target_class,epoch) VALUES($1,$2,$3,$4,'DISPOSABLE_CLONE',1)", t, c, FP[cell], org_of(cell))
        kid = signer(cell)
        await conn.execute(
            "INSERT INTO change_ledger.verifier_keys(tenant_id,company_id,key_id,role_name,key_algorithm,"
            "key_material,status) VALUES($1,$2,$3,'checkpoint_role','ED25519',$4,'ACTIVE')",
            t, c, kid, pub_hex(kid))
        await conn.execute(
            "INSERT INTO change_ledger.private_writer_signer_key_versions(key_id,key_version,public_key,"
            "signer_role,service_id,host_id,valid_from,valid_until) "
            "VALUES($1,$2,$3,'checkpoint_signer',$4,$5,'2000-01-01Z','2100-01-01Z')",
            kid, KEY_VERSION, bytes.fromhex(pub_hex(kid)), "svc-" + kid, M039_WRITER_HOST)
        await conn.execute(
            "INSERT INTO change_ledger.private_writer_signer_key_scopes(key_id,key_version,tenant_id,company_id,"
            "organization_ref,base_fingerprint) VALUES($1,$2,$3,$4,$5,$6)", kid, KEY_VERSION, t, c, org_of(cell), FP[cell])
        login = pw_login(cell)
        logins.append(login)
        await conn.execute(f"CREATE ROLE {login} LOGIN PASSWORD '{password}'")
        await conn.execute(f"GRANT business_ai_private_writer TO {login}")
        await conn.execute("INSERT INTO change_ledger.physical_base_slots(base_fingerprint) VALUES($1)", FP[cell])
        await conn.execute(
            'INSERT INTO change_ledger.private_writer_service_bindings("session_user",base_fingerprint,'
            "writer_service_id,writer_host_id) VALUES($1,$2,$3,$4)",
            login, FP[cell], "svc-" + signer(cell), M039_WRITER_HOST)
    return logins


@asynccontextmanager
async def owned_database(monkeypatch):
    """A connected empty database in an invocation-owned container. A cluster that cannot be provided is a
    FAILURE: the harness skips instead unless ERP_PHASE2_REQUIRE_PG=1, so that is forced here."""
    monkeypatch.setenv("ERP_PHASE2_REQUIRE_PG", "1")
    if (os.environ.get("ERP_PHASE2_CHANGE_LEDGER_DISPOSABLE") != "1"
            or os.environ.get("ERP_PHASE2_ENABLE_G1_CLUSTER_TESTS") != "1"):
        pytest.fail("NOT_RUN: needs ERP_PHASE2_CHANGE_LEDGER_DISPOSABLE=1 and ERP_PHASE2_ENABLE_G1_CLUSTER_TESTS=1")
    if os.environ.get("ERP_PHASE2_TEST_DSN"):
        pytest.fail("owned disposable mode refuses inherited ERP_PHASE2_TEST_DSN")
    async with disposable_cluster() as (dsn, _name, _token):
        async with throwaway_db(dsn, migrate=False, seed=False) as db:
            db.conn = await db.connect()
            yield db


@pytest.fixture
async def world(monkeypatch):
    async with owned_database(monkeypatch) as db:
        password = secrets.token_hex(16)
        logins = await _arrange(db, password)
        conns = {}
        try:
            for login in logins:
                conns[login] = await asyncpg.connect(db.dsn, user=login, password=password, database=db.name)
            yield World(db, conns)
        finally:
            for conn in conns.values():
                conn.terminate()


async def keep_permits_live(admin):
    """A permit lives 60 seconds; a long matrix run would expire it, and an expired permit is refused at admission
    with CALL_IDENTITY_CONFLICT, the same code as a wrong identity. The SUPERUSER moves the expiry forward so that
    the identity is the only thing under test."""
    await admin.execute("UPDATE change_ledger.dispatch_permits SET expires_at=clock_timestamp()+interval '10 minutes' "
                        "WHERE state='PERMITTED'")


def call(name, count):
    marks = ",".join(f"${i + 1}" for i in range(count + 2))
    return f"SELECT change_ledger.{name}({marks})"


def row_call(name, count):
    marks = ",".join(f"${i + 1}" for i in range(count + 2))
    return f"SELECT to_jsonb(change_ledger.{name}({marks}))"


async def test_i15_every_off_diagonal_call_is_refused_and_the_diagonal_succeeds(world):
    w = world
    admin = w.admin
    st = {cell: {"cid": uuid.uuid4(), "call_id": uuid.uuid4()} for cell in CELLS}
    expires = datetime.now(UTC) + timedelta(hours=1)
    for cell in CELLS:          # a fixture mistake must not look like a refusal
        assert await w.run(actor("req", cell[:2]), "SELECT session_user::text", scope=cell[:2]) \
            == actor("req", cell[:2])

    async def step(name, kind, sql_of, args_of, own_code="CHANGE_NOT_FOUND"):
        for cell in CELLS:
            await w.cross_scope(name, kind, cell, sql_of, args_of(cell), own_code)
        out = {}
        for cell in CELLS:
            out[cell] = await w.run(actor(kind, cell[:2]), sql_of, *cell[:2], *args_of(cell), scope=cell[:2])
        return out

    # ------------------------------------------------------------------ propose
    def propose_args(cell, base=None):
        return (st[cell]["cid"], "CREATE_DRAFT", base or FP[cell], org_of(cell), actor("req", cell[:2]), "req-1",
                digest_of(org_of(cell)), "doc1", "v1", None, expires, None)

    propose = call("propose", 12)
    for victim in CELLS:
        for other in SCOPES:
            if other == victim[:2]:
                continue
            login = actor("req", other)
            forged_args = list(propose_args(victim))
            forged_args[0], forged_args[4] = uuid.uuid4(), login      # attacker's own identity and change id
            await w.refused("SCOPE_NOT_GRANTED", f"propose forged {other}->{victim}", login, propose,
                            *victim[:2], *forged_args, scope=other, forged=victim[:2])
            await w.refused("TARGET_REJECTED", f"propose foreign base {other}->{victim}", login, propose,
                            *other, *forged_args, scope=other)
    for cell in CELLS:        # own base, the other organization of the same company: propose is where it binds first
        login = actor("req", cell[:2])
        wrong = list(propose_args(cell))
        wrong[0], wrong[3] = uuid.uuid4(), ORG_OF["base-2" if cell[2] == "base-1" else "base-1"]
        await w.refused("TARGET_REJECTED", f"propose other organization {cell}", login, propose, *cell[:2], *wrong,
                        scope=cell[:2])
    for cell in CELLS:
        assert await w.run(actor("req", cell[:2]), propose, *cell[:2], *propose_args(cell), scope=cell[:2]) \
            == st[cell]["cid"]

    # ------------------------------------------------------------------ declarations and validate
    await step("declare_business_key", "req", call("declare_business_key", 4),
               lambda x: (st[x]["cid"], BUSINESS_KEY, None, None))
    await step("declare_target_class", "req", call("declare_target_class", 2),
               lambda x: (st[x]["cid"], "CLONE"))
    budget = call("declare_budget", 6)
    for cell in CELLS:        # own change, another scope's grant
        for other in SCOPES:
            if other != cell[:2]:
                await w.refused("BUDGET_EXCEEDED", f"foreign grant {cell}<-{other}", actor("req", cell[:2]), budget,
                                *cell[:2], st[cell]["cid"], grant_id(other), "EUR", 1, False, False, scope=cell[:2])
    await step("declare_budget", "req", budget,
               lambda x: (st[x]["cid"], grant_id(x[:2]), "EUR", 1, False, False))
    validated = await step("validate", "req", call("validate", 1), lambda x: (st[x]["cid"],))
    assert set(validated.values()) == {"VALIDATED"}, "identical numbers across cells must not collide"

    # ------------------------------------------------------------------ approval
    nonces = await step("issue_approval_nonce", "apr", call("issue_approval_nonce", 1), lambda x: (st[x]["cid"],))
    for cell in CELLS:
        st[cell]["nonce"] = nonces[cell]
        st[cell]["text"] = canonical_json(
            await envelope_dict(admin, st[cell]["cid"], nonces[cell], payload=payload_of(org_of(cell))))
    await step("store_approval_text", "req", call("store_approval_text", 3),
               lambda x: (st[x]["cid"], st[x]["nonce"], st[x]["text"]))
    for cell in CELLS:
        st[cell]["digest"] = await admin.fetchval("SELECT change_ledger.approval_digest($1)", st[cell]["cid"])
        for other in SCOPES:
            if other != cell[:2]:
                await w.refused("CHANGE_NOT_FOUND", f"reject {other}->{cell}", actor("apr", other),
                                call("reject", 2), *other, st[cell]["cid"], st[cell]["nonce"], scope=other)
        assert await w.would_return(actor("apr", cell[:2]), call("reject", 2), *cell[:2], st[cell]["cid"],
                                    st[cell]["nonce"], scope=cell[:2]) == "REJECTED"
    await step("approve", "apr", call("approve", 3),
               lambda x: (st[x]["cid"], st[x]["nonce"], st[x]["digest"]))

    # ------------------------------------------------------------------ claim
    claimed = await step("claim", "req", row_call("claim", 6),
                         lambda x: (st[x]["cid"], None, grant_id(x[:2]), 1, False, False))
    for cell in CELLS:
        token = json.loads(claimed[cell])
        st[cell]["token"], st[cell]["gen"] = uuid.UUID(token["token_id"]), int(token["generation"])
        assert token["change_id"] == str(st[cell]["cid"])
    observe = call("observe_target", 3)
    for cell in CELLS:        # the writer of the right company observing any other of the seven bases
        for other in CELLS:
            if other != cell:
                await w.refused("TARGET_REJECTED", f"observe {other} base for {cell}", actor("wri", cell[:2]),
                                observe, *cell[:2], st[cell]["token"], FP[other], "CLONE", scope=cell[:2])
    await step("observe_target", "wri", observe, lambda x: (st[x]["token"], FP[x], "CLONE"))

    release = call("release_claim", 1)
    for cell in CELLS:
        await w.cross_scope("release_claim", "req", cell, release, (st[cell]["token"],), "CHANGE_NOT_FOUND")
    for cell in CELLS:
        assert await w.would_return(actor("req", cell[:2]), release, *cell[:2], st[cell]["token"],
                                    scope=cell[:2]) == "SUPERSEDED"

    # ------------------------------------------------------------------ begin, checkpoint, permit
    await step("begin_apply", "req", row_call("change_ledger_begin_apply_v1", 4),
               lambda x: (st[x]["token"], st[x]["call_id"], M039_WRITER_HOST, "sess-" + str(CELLS.index(x))))
    for scope in SCOPES:
        cell = (*scope, BASE_NAMES[0])
        kid = signer(cell)
        head = json.loads(await w.run(actor("chk", scope), call("ledger_head", 0), *scope, scope=scope))
        signed_at = datetime.now(UTC)
        payload = await admin.fetchval("SELECT change_ledger.checkpoint_payload($1,$2,$3,$4,$5,$6,'REAL','sink-1')",
                                       *scope, head["seq"], head["head_hash"], signed_at, kid)
        args = (head["seq"], head["head_hash"], "REAL", "sink-1", kid, sign_hex(kid, payload), signed_at, True)
        record = call("record_checkpoint", 8)
        await w.cross_scope("record_checkpoint", "chk", cell, record, args, "CHECKPOINT_UNAVAILABLE")
        await w.run(actor("chk", scope), record, *scope, *args, scope=scope)

    intents = await step("dispatch_intent", "wrk", row_call("private_writer_dispatch_intent_for_call_v1", 1),
                         lambda x: (st[x]["call_id"],), own_code="NOT_ENTITLED")
    for cell in CELLS:
        intent = json.loads(intents[cell])
        assert (intent["tenant_id"], intent["company_id"], intent["base_fingerprint"]) == (*cell[:2], FP[cell])
        st[cell]["intent"] = uuid.UUID(intent["dispatch_intent_id"])
        st[cell]["permit_id"] = uuid.uuid4()

    async def permit_args(cell, key_cell=None, intent_cell=None):
        applying = await admin.fetchval(
            "SELECT max(seq) FROM change_ledger.events WHERE change_id=$1 AND event_type='APPLYING'", st[cell]["cid"])
        cp = await admin.fetchval(
            "SELECT seq FROM change_ledger.checkpoints WHERE tenant_id=$1 AND company_id=$2 AND sink_kind='REAL' "
            "AND ledger_seq>=$3 ORDER BY seq DESC LIMIT 1", *cell[:2], applying)
        digest = hashlib.sha256(f"{st[cell]['cid']}:{st[cell]['gen']}:{cp}".encode()).hexdigest()
        kid = signer(key_cell or cell)
        return (st[cell]["cid"], st[cell]["gen"], st[intent_cell or cell]["intent"], st[cell]["permit_id"], kid,
                KEY_VERSION, sign_hex(kid, "change-ledger-permit|v1|" + digest))

    permit = row_call("private_writer_issue_permit_v1", 7)
    valid = {cell: await permit_args(cell) for cell in CELLS}
    for cell in CELLS:
        await w.cross_scope("issue_permit", "wrk", cell, permit, valid[cell], "PERMIT_MISSING")
        for other in CELLS:
            if other == cell:
                continue
            await w.refused("CHECKPOINT_UNAVAILABLE", f"permit signer of {other} for {cell}", actor("wrk", cell[:2]),
                            permit, *cell[:2], *await permit_args(cell, key_cell=other), scope=cell[:2])
            await w.refused("PERMIT_MISSING", f"permit intent of {other} for {cell}", actor("wrk", cell[:2]),
                            permit, *cell[:2], *await permit_args(cell, intent_cell=other), scope=cell[:2])
    for cell in CELLS:
        binding = json.loads(await w.run(actor("wrk", cell[:2]), permit, *cell[:2], *valid[cell], scope=cell[:2]))
        assert binding["permit_id"] == str(st[cell]["permit_id"])

    cancel = call("cancel_permit", 2)
    for cell in CELLS:
        await w.cross_scope("cancel_permit", "wrk", cell, cancel, (st[cell]["cid"], st[cell]["gen"]),
                            "CHANGE_NOT_FOUND")
    for cell in CELLS:
        assert await w.would_return(actor("wrk", cell[:2]), cancel, *cell[:2], st[cell]["cid"], st[cell]["gen"],
                                    scope=cell[:2]) is True

    # ------------------------------------------------------------------ dispatch
    await step("verify_dispatch_payload", "wri", call("verify_dispatch_payload", 3),
               lambda x: (st[x]["cid"], st[x]["gen"], canonical_json(payload_of(org_of(x)))))

    serving = {}
    for cell in CELLS:
        instance = str(uuid.uuid4())
        state = json.loads(await w.run(
            pw_login(cell), "SELECT to_jsonb(change_ledger.private_writer_startup_recovery_state_v1($1))", instance,
            scope=cell[:2], forged=cell[:2], set_role="business_ai_private_writer"))
        assert state["readiness_ref"]
        serving[cell] = (instance, int(state["service_epoch"]))
        identity = await _m039_admission_identity(L(w.db), st[cell]["cid"], st[cell]["call_id"])
        identity["change_id"], identity["call_id"] = str(identity["change_id"]), str(identity["call_id"])
        assert identity["base_fingerprint"] == FP[cell]
        st[cell]["identity"] = identity

    admit = ("SELECT to_jsonb(change_ledger.private_writer_admit_v1("
             "jsonb_populate_record(NULL::change_ledger.private_writer_identity_v1,$1::jsonb),$2::text,$3::bigint))")
    writer_role = {"set_role": "business_ai_private_writer"}

    async def admit_refused_by_decision(label, login_cell, identity, code, scope):
        before = await w.snapshot()
        decision = json.loads(await w.run(pw_login(login_cell), admit, json.dumps(identity), *serving[login_cell],
                                          scope=scope, forged=scope, **writer_role))
        assert (decision["state"], decision["newly_admitted"], decision["refusal_code"], decision["dispatch_cas_id"]) \
            == ("NOT_ACCEPTED", False, code, None), (label, decision)
        assert await w.snapshot() == before, (label, "a refused admission changed rows")
        w.refusals += 1

    await keep_permits_live(admin)
    for victim in CELLS:
        identity = st[victim]["identity"]
        for other in CELLS:
            if other == victim:
                continue
            # the writer of another base presents the victim's exact identity
            await w.refused("NOT_ENTITLED", f"admit writer {other} for {victim}", pw_login(other), admit,
                            json.dumps(identity), *serving[other], scope=victim[:2], forged=victim[:2], **writer_role)
            # the same writer relabels the victim's change as its own base and host
            relabelled = dict(identity, base_fingerprint=FP[other], tenant_id=other[0], company_id=other[1])
            await admit_refused_by_decision(f"admit relabelled {victim} as {other}", other, relabelled,
                                            "CALL_IDENTITY_CONFLICT", other[:2])
        await admit_refused_by_decision(
            f"admit other organization {victim}", victim,
            dict(identity, organization_ref=ORG_OF["base-2" if victim[2] == "base-1" else "base-1"]),
            "CALL_IDENTITY_CONFLICT", victim[:2])
        for scope in SCOPES:      # the right writer, the right base, a foreign tenant/company in the identity
            if scope != victim[:2]:
                await admit_refused_by_decision(
                    f"admit {victim} under scope {scope}", victim,
                    dict(identity, tenant_id=scope[0], company_id=scope[1]), "CALL_IDENTITY_CONFLICT", scope)

    # positive twin: the diagonal is admitted, one dispatch per cell, inside its own scope and budget
    for cell in CELLS:
        decision = json.loads(await w.run(pw_login(cell), admit, json.dumps(st[cell]["identity"]), *serving[cell],
                                          scope=cell[:2], forged=cell[:2], **writer_role))
        assert (decision["state"], decision["newly_admitted"], decision["refusal_code"]) \
            == ("ACCEPTED_NOT_INVOKED", True, None), (cell, decision)
    rows = await admin.fetch("SELECT change_id,tenant_id,company_id,base_fingerprint,dispatch_state "
                             "FROM change_ledger.records")
    assert {r["change_id"]: tuple(r)[1:] for r in rows} == {
        st[x]["cid"]: (x[0], x[1], FP[x], "DISPATCHED") for x in CELLS}
    assert await admin.fetchval("SELECT count(*) FROM change_ledger.dispatch_attempts") == len(CELLS)
    spent = await admin.fetch("SELECT grant_id, sum(amount) AS total, count(*) AS n "
                              "FROM change_ledger.reservations GROUP BY grant_id")
    assert {r["grant_id"]: (r["total"], r["n"]) for r in spent} == {grant_id(s): (2, 2) for s in SCOPES}

    # ------------------------------------------------------------------ reads do not leak
    visible = "SELECT coalesce(array_agg(change_id ORDER BY change_id),'{}') FROM change_ledger.records"
    status = call("read_status", 1)
    for scope in SCOPES:
        mine = sorted(st[x]["cid"] for x in CELLS if x[:2] == scope)
        login = actor("aud", scope)
        assert await w.run(login, visible, scope=scope) == mine
        for other in SCOPES:
            if other == scope:
                continue
            assert await w.run(login, visible, scope=scope, forged=other) == []
            for victim in (x for x in CELLS if x[:2] == other):
                await w.refused("CHANGE_NOT_FOUND", f"read_status {scope}->{victim}", login, status,
                                *scope, st[victim]["cid"], scope=scope)
                await w.refused("SCOPE_NOT_GRANTED", f"read_status forged {scope}->{victim}", login, status,
                                *other, st[victim]["cid"], scope=scope, forged=other)
    for cell in CELLS:        # read_status twin: the owner reads exactly its own change
        got = json.loads(await w.run(actor("aud", cell[:2]), status, *cell[:2], st[cell]["cid"], scope=cell[:2]))
        assert got["change_id"] == str(st[cell]["cid"]), (cell, got)

    # ------------------------------------------------------------------ operator and audit entries
    anchor_gap = call("declare_anchor_gap", 2)
    detail = json.dumps({"source": "s19"})
    for cell in CELLS:
        # own scope naming another scope's base: TARGET_REJECTED (027:7158; no contract source)
        await w.cross_scope("declare_anchor_gap", "wrk", cell, anchor_gap, (FP[cell], detail), "TARGET_REJECTED")
    for cell in CELLS:
        assert await w.run(actor("wrk", cell[:2]), anchor_gap, *cell[:2], FP[cell], detail, scope=cell[:2]) == 1
    heads = {}
    for scope in SCOPES:      # a retained checkpoint written after the holds: release_hold requires it
        cell, chk = (*scope, BASE_NAMES[0]), actor("chk", scope)
        await w.cross_scope("ledger_head", "chk", cell, call("ledger_head", 0), (), None)
        head = json.loads(await w.run(chk, call("ledger_head", 0), *scope, scope=scope))
        signed_at = datetime.now(UTC)
        kid = signer(cell)
        payload = await admin.fetchval("SELECT change_ledger.checkpoint_payload($1,$2,$3,$4,$5,$6,'REAL','sink-1')",
                                       *scope, head["seq"], head["head_hash"], signed_at, kid)
        await w.run(chk, call("record_checkpoint", 8), *scope, head["seq"], head["head_hash"], "REAL", "sink-1", kid,
                    sign_hex(kid, payload), signed_at, True, scope=scope)
        heads[scope] = head
    holds = {cell: await admin.fetchval(
        "SELECT hold_id FROM change_ledger.holds WHERE base_fingerprint=$1 AND released_at IS NULL", FP[cell])
        for cell in CELLS}
    release_hold, evidence = call("release_hold", 2), json.dumps({"store_accepted": True})
    for cell in CELLS:
        # own scope naming a foreign hold id: BASE_HOLD (027 release_hold_v1; no contract source)
        await w.cross_scope("release_hold", "ops", cell, release_hold, (holds[cell], evidence), "BASE_HOLD")
    for cell in CELLS:
        assert await w.run(actor("ops", cell[:2]), release_hold, *cell[:2], holds[cell], evidence,
                           scope=cell[:2]) is not None
    assert await admin.fetchval("SELECT count(*) FROM change_ledger.holds WHERE released_at IS NULL") == 0
    for scope in SCOPES:
        cell, head = (*scope, BASE_NAMES[0]), heads[scope]
        check = call("check_anchor", 2)
        await w.cross_scope("check_anchor", "wrk", cell, check, (head["seq"], head["head_hash"]), None)
        assert json.loads(await w.run(actor("wrk", scope), check, *scope, head["seq"], head["head_hash"],
                                      scope=scope)) == {"ok": True, "holds_opened": 0}
        await w.cross_scope("verify_chain", "aud", cell, call("verify_chain", 0), (), None)
        assert json.loads(await w.run(actor("aud", scope), call("verify_chain", 0), *scope, scope=scope))["ok"] is True

    # ------------------------------------------------------------------ nothing was skipped
    n, s_, o, b = len(CELLS), len(SCOPES), len(SCOPES) - 1, len(BASE_NAMES)
    lockstep_steps = 17       # both variants (forged scope, own scope) for every cell and every other scope
    expected = (n * o * 2 + n                        # propose: forged and foreign base, plus other organization
                + lockstep_steps * n * o * 2
                + n * o + n * o                      # foreign grant, foreign reject
                + n * (n - 1)                        # observe any other base
                + s_ * o * 2                         # record_checkpoint
                + n * (n - 1) * 2                    # permit with another cell's signer / intent
                + n * (n - 1) * 2 + n * o + n        # admission: writer and relabel, scope, organization
                + s_ * o * b * 2                     # read_status
                + 3 * s_ * o)                        # ledger_head, check_anchor, verify_chain: forged scope only
    assert w.refusals == expected, (w.refusals, expected)
    print(f"\nS19 I15 refusals checked with unchanged snapshots: {w.refusals}")


# ================================================================ single-cell twins on the FULL migration chain
# The existing nodes for approval (E29), external anchor (E36), permit checkpoint and budget races (E38) apply only
# migrations 001-018, while 027 and later redefine approve, claim, check_anchor and issue_permit. The nodes below
# assert the same rows against the function bodies of the current chain.
async def _as(w, scope, login, name, *args, row=False):
    sql = (row_call if row else call)(name, len(args))
    return await w.run(login, sql, *scope, *args, scope=scope)


async def _validated(w, cell, target="doc1", key=BUSINESS_KEY, request="req-1", amount=1):
    scope, req, cid = cell[:2], actor("req", cell[:2]), uuid.uuid4()
    base = FP.get(cell) or cell[2]
    org = org_of(cell)
    await _as(w, scope, req, "propose", cid, "CREATE_DRAFT", base, org, req, request, digest_of(org), target, "v1",
              None, datetime.now(UTC) + timedelta(hours=1), None)
    await _as(w, scope, req, "declare_business_key", cid, key, None, None)
    await _as(w, scope, req, "declare_target_class", cid, "CLONE")
    await _as(w, scope, req, "declare_budget", cid, grant_id(scope), "EUR", amount, False, False)
    assert await _as(w, scope, req, "validate", cid) == "VALIDATED"
    return cid


async def _nonce(w, scope, cid, approver=None):
    nonce = await _as(w, scope, approver or actor("apr", scope), "issue_approval_nonce", cid)
    org = await w.admin.fetchval("SELECT organization_ref FROM change_ledger.records WHERE change_id=$1", cid)
    text = canonical_json(await envelope_dict(w.admin, cid, nonce, payload=payload_of(org)))
    await _as(w, scope, actor("req", scope), "store_approval_text", cid, nonce, text)
    return nonce, await w.admin.fetchval("SELECT change_ledger.approval_digest($1)", cid)


async def _approved(w, cell, **kw):
    cid = await _validated(w, cell, **kw)
    nonce, digest = await _nonce(w, cell[:2], cid)
    await _as(w, cell[:2], actor("apr", cell[:2]), "approve", cid, nonce, digest)
    return cid


async def test_i4_approval_needs_another_person_and_a_single_use_bound_nonce_on_the_full_chain(world):
    w = world
    cell, sibling = CELLS[0], CELLS[1]
    scope = cell[:2]
    req, apr, second = actor("req", scope), actor("apr", scope), actor("wrk", scope)
    # the author also holds the approver role and capability, so only independence can stop it
    await w.admin.execute(f"GRANT approver_role TO {req}")
    await w.admin.execute("UPDATE change_ledger.principals SET capabilities=ARRAY['requester','approver'] "
                          "WHERE principal=$1", req)
    await w.admin.execute(f"GRANT approver_role TO {second}")
    await w.admin.execute("INSERT INTO change_ledger.principals(tenant_id,company_id,principal,person_id,capabilities) "
                          "VALUES($1,$2,$3,'person-second',ARRAY['approver'])", *scope, second)
    cid = await _validated(w, cell)
    other = await _validated(w, sibling)

    async def refuse(code, login, name, *args):
        await w.refused(code, f"{name} by {login}", login, call(name, len(args)), *scope, *args, scope=scope)

    await refuse("APPROVER_NOT_INDEPENDENT", req, "issue_approval_nonce", cid)
    nonce, digest = await _nonce(w, scope, cid)
    other_nonce, other_digest = await _nonce(w, scope, other)
    await refuse("APPROVER_NOT_INDEPENDENT", req, "approve", cid, nonce, digest)
    # two accounts of one person
    person = "UPDATE change_ledger.principals SET person_id=$2 WHERE principal=$1"
    await w.admin.execute(person, apr, "person-" + req)
    await refuse("APPROVER_NOT_INDEPENDENT", apr, "approve", cid, nonce, digest)
    await w.admin.execute(person, apr, "person-" + apr)
    # binding: another approver, a made-up nonce, another change's nonce, another digest
    await refuse("APPROVAL_NONCE_INVALID", second, "approve", cid, nonce, digest)
    await refuse("APPROVAL_NONCE_INVALID", apr, "approve", cid, "0" * 64, digest)       # well formed, never issued
    await refuse("APPROVAL_NONCE_INVALID", apr, "approve", cid, other_nonce, digest)
    await refuse("DIGEST_MISMATCH", apr, "approve", cid, nonce, "d" * 64)
    assert await _as(w, scope, apr, "approve", cid, nonce, digest)
    state = "SELECT authorization_state FROM change_ledger.records WHERE change_id=$1"
    assert await w.admin.fetchval(state, cid) == "APPROVED"
    # single use: even with the authorization reset by hand the consumed nonce cannot approve again
    await w.admin.execute("UPDATE change_ledger.records SET authorization_state='NONE' WHERE change_id=$1", cid)
    await refuse("APPROVAL_NONCE_INVALID", apr, "approve", cid, nonce, digest)
    assert await w.admin.fetchval(state, other) == "NONE"
    assert await w.admin.fetchval("SELECT count(*) FROM change_ledger.approvals") == 1


async def test_i5_recomputed_chain_is_caught_by_the_retained_head_and_blocks_claim_on_the_full_chain(world):
    w = world
    cell = CELLS[0]
    scope = cell[:2]
    wrk, aud, chk, req = (actor(k, scope) for k in ("wrk", "aud", "chk", "req"))
    cid = await _approved(w, cell)
    anchor = json.loads(await _as(w, scope, chk, "ledger_head"))
    clean = json.loads(await _as(w, scope, wrk, "check_anchor", anchor["seq"], anchor["head_hash"]))
    assert clean == {"ok": True, "holds_opened": 0}

    admin = w.admin
    first = await admin.fetchval("SELECT min(seq) FROM change_ledger.events WHERE tenant_id=$1 AND company_id=$2",
                                 *scope)
    await admin.execute("ALTER TABLE change_ledger.events DISABLE TRIGGER events_immutable")
    await admin.execute("UPDATE change_ledger.events SET payload='{\"coherent_forgery\":true}'::jsonb WHERE seq=$1",
                        first)
    prior = None
    for row in await admin.fetch(
            "SELECT seq,tenant_id,company_id,event_id,change_id,event_type,payload,recorded_at FROM "
            "change_ledger.events WHERE tenant_id=$1 AND company_id=$2 ORDER BY seq", *scope):
        digest = await admin.fetchval("SELECT change_ledger.event_hash_v2($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9)",
                                      prior, row["seq"], row["tenant_id"], row["company_id"], row["event_id"],
                                      row["change_id"], row["event_type"], row["payload"], row["recorded_at"])
        await admin.execute("UPDATE change_ledger.events SET prev_hash=$1, hash=$2, hash_version=2 WHERE seq=$3",
                            prior, digest, row["seq"])
        prior = digest
    await admin.execute("ALTER TABLE change_ledger.events ENABLE TRIGGER events_immutable")

    chain = json.loads(await _as(w, scope, aud, "verify_chain"))
    assert chain["ok"] is True, "the local chain alone must look clean, otherwise the forgery is not coherent"
    caught = json.loads(await _as(w, scope, wrk, "check_anchor", anchor["seq"], anchor["head_hash"]))
    assert caught == {"ok": False, "holds_opened": 2}            # one hold per registered base of the company
    await w.refused("BASE_HOLD", "claim after anchor gap", req, row_call("claim", 6), *scope, cid, None,
                    grant_id(scope), 1, False, False, scope=scope)


async def test_permit_needs_a_real_checkpoint_covering_the_head_on_the_full_chain(world):
    w = world
    cell = CELLS[0]
    scope = cell[:2]
    req, wrk, wri, chk = (actor(k, scope) for k in ("req", "wrk", "wri", "chk"))
    admin, kid = w.admin, signer(cell)
    cid = await _approved(w, cell)
    token = json.loads(await _as(w, scope, req, "claim", cid, None, grant_id(scope), 1, False, False, row=True))
    await _as(w, scope, wri, "observe_target", uuid.UUID(token["token_id"]), FP[cell], "CLONE")
    call_id, permit_id = uuid.uuid4(), uuid.uuid4()
    await _as(w, scope, req, "change_ledger_begin_apply_v1", uuid.UUID(token["token_id"]), call_id,
              M039_WRITER_HOST, "sess-1", row=True)
    intent = json.loads(await _as(w, scope, wrk, "private_writer_dispatch_intent_for_call_v1", call_id, row=True))

    async def checkpoint(seq, head_hash, kind):
        at = datetime.now(UTC)
        payload = await admin.fetchval("SELECT change_ledger.checkpoint_payload($1,$2,$3,$4,$5,$6,$7,'sink-1')",
                                       *scope, seq, head_hash, at, kid, kind)
        await _as(w, scope, chk, "record_checkpoint", seq, head_hash, kind, "sink-1", kid, sign_hex(kid, payload),
                  at, True)

    async def permit_args():
        cp = await admin.fetchval("SELECT max(seq) FROM change_ledger.checkpoints")
        digest = hashlib.sha256(f"{cid}:{token['generation']}:{cp}".encode()).hexdigest()
        return (cid, int(token["generation"]), uuid.UUID(intent["dispatch_intent_id"]), permit_id, kid, KEY_VERSION,
                sign_hex(kid, "change-ledger-permit|v1|" + digest))

    async def refused(label):
        await w.refused("CHECKPOINT_UNAVAILABLE", label, wrk, row_call("private_writer_issue_permit_v1", 7),
                        *scope, *await permit_args(), scope=scope)

    await refused("no checkpoint")
    head = json.loads(await _as(w, scope, chk, "ledger_head"))
    await checkpoint(head["seq"], head["head_hash"], "TEST")
    await refused("test sink")
    await checkpoint(head["seq"], "f" * 64, "REAL")
    await refused("wrong head hash")
    old = await admin.fetchrow("SELECT seq, hash FROM change_ledger.events WHERE event_type='CLAIMED'")
    await checkpoint(old["seq"], old["hash"], "REAL")
    await refused("head before APPLYING")
    await checkpoint(head["seq"], head["head_hash"], "REAL")
    binding = json.loads(await _as(w, scope, wrk, "private_writer_issue_permit_v1", *await permit_args(), row=True))
    assert binding["permit_id"] == str(permit_id)


@pytest.mark.parametrize("limit,k", [(49, 4), (50, 5), (51, 5)], ids=["limit-minus-one", "exact", "limit-plus-one"])
async def test_i9_parallel_claims_never_reserve_more_than_the_grant_on_the_full_chain(world, limit, k):
    """Proves the COMBINED serialization of claim (the per-scope advisory lock and the grant row lock): the eight
    calls are in flight together and the grant is never over-reserved. It does not show that the row lock alone
    would suffice."""
    w = world
    scope = CELLS[0][:2]
    req, admin = actor("req", scope), w.admin
    await admin.execute("UPDATE change_ledger.grants SET amount_limit=$2 WHERE grant_id=$1", grant_id(scope), limit)
    cids = []
    for i in range(8):                       # one writer lease per base: eight bases so only the budget can refuse
        base = hashlib.sha256(f"s19/race/{i}".encode()).hexdigest()
        await admin.execute(
            "INSERT INTO change_ledger.targets(tenant_id,company_id,base_fingerprint,organization_ref,target_class,"
            "epoch) VALUES($1,$2,$3,$4,'DISPOSABLE_CLONE',1)", *scope, base, ORG)
        cids.append(await _approved(w, (*scope, base), target=f"doc-{i}",
                                    key=hashlib.sha256(f"key-{i}".encode()).hexdigest(), request=f"race-{i}",
                                    amount=10))
    password = secrets.token_hex(16)
    await admin.execute(f"ALTER ROLE {req} PASSWORD '{password}'")
    dsn = w.db.dsn
    racers = [await asyncpg.connect(dsn, user=req, password=password, database=w.db.name) for _ in cids]

    async def claim(conn, cid):
        try:
            async with conn.transaction():
                await conn.fetchval("SELECT change_ledger.set_scope($1,$2)", *scope)
                await conn.fetchval(row_call("claim", 6), *scope, cid, None, grant_id(scope), 10, False, False)
            return "claimed"
        except asyncpg.PostgresError as error:
            return str(error).splitlines()[0]

    try:
        gate = admin.transaction()          # hold the grant row so that all eight backends are in flight together
        await gate.start()
        await admin.execute("SELECT 1 FROM change_ledger.grants WHERE grant_id=$1 FOR UPDATE", grant_id(scope))
        tasks = [asyncio.create_task(claim(conn, cid)) for conn, cid in zip(racers, cids)]
        blocked = 0
        watcher = await w.db.connect()
        try:
            for _ in range(600):
                blocked = await watcher.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname=$1 AND usename=$2 "
                    "AND wait_event_type='Lock'", w.db.name, req)
                if blocked == len(cids):
                    break
                await asyncio.sleep(0.05)
        finally:
            await watcher.close()
        await gate.commit()
        results = await asyncio.wait_for(asyncio.gather(*tasks), 60)
        assert blocked == len(cids), (blocked, results)
    finally:
        for conn in racers:
            conn.terminate()
    print(f"\nS19 I9 limit={limit} outcomes: {sorted(results)}")
    assert results.count("claimed") == k, results
    # CR-403 contract: a positive request against a zero remainder is GRANT_EXHAUSTED, one that exceeds a
    # non-zero remainder is BUDGET_EXCEEDED
    refusal = "GRANT_EXHAUSTED" if limit % 10 == 0 else "BUDGET_EXCEEDED"
    assert set(results) == {"claimed", refusal}, results
    total = await admin.fetchval("SELECT sum(amount) FROM change_ledger.reservations WHERE state='RESERVED'")
    assert total == 10 * k <= limit


def test_i8_hostile_links_reach_no_canary_and_leave_the_linked_sentinel_unchanged(tmp_path):
    """E40, stronger than H12: the sentinel is actually referenced by the hostile file, the canary listener is
    shown to detect a connection, and the clean twin yields rows. Parser process boundary only; not an operating
    system sandbox and not proof that no child process was ever started."""
    sentinel = tmp_path / "sentinel.txt"
    original = b"unchanged S19 sentinel\n"
    sentinel.write_bytes(original)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        listener.settimeout(5)
        port = listener.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            listener.accept()[0].close()                     # positive control: a connection is visible
        for target in (f"http://127.0.0.1:{port}/canary", sentinel.as_uri()):
            link = (f'<Relationship Id="rId2" Type="{REL}/hyperlink" Target="{target}" TargetMode="External"/>')
            result = run_isolated(_xlsx(relationship=link), timeout_s=30.0)
            assert (result.status, result.code, result.sheets) == (Status.DENIED, "EXTERNAL_LINK", ()), target
        listener.settimeout(1)
        with pytest.raises(TimeoutError):
            listener.accept()
    finally:
        listener.close()
    assert sentinel.read_bytes() == original
    clean = run_isolated(_xlsx(), timeout_s=30.0)
    assert clean.status is Status.OK and clean.sheets and clean.sheets[0].rows


# ================================================================ I15: the organization inside the payload (041)
async def test_i15_payload_organization_must_match_the_record(world):
    """The payload is what reaches 1C, so its organization_ref must be the one the change record carries."""
    w = world
    cell = CELLS[0]
    scope, org = cell[:2], org_of(cell)
    req, apr = actor("req", scope), actor("apr", scope)
    good = payload_of(org)
    bad = {"other organization": payload_of(ORG_OF["base-2"]),
           "missing organization_ref": {k: v for k, v in good.items() if k != "organization_ref"},
           "null organization_ref": dict(good, organization_ref=None)}

    async def pending(label, kind, payload):
        """A validated change whose stored digest really is the digest of `payload`, with an issued nonce."""
        cid = uuid.uuid4()
        digest = FIXTURE_NULL_DIGEST if payload is None else sha256_hex(
            canonical_json({"payload": payload, "target_version": "v1"}))
        await _as(w, scope, req, "propose", cid, kind, FP[cell], org, req, label, digest, "doc-" + label, "v1",
                  None, datetime.now(UTC) + timedelta(hours=1), None)
        if kind in ("CREATE_DRAFT", "UPDATE_DRAFT"):
            await _as(w, scope, req, "declare_business_key", cid, hashlib.sha256(label.encode()).hexdigest(),
                      None, None)
        await _as(w, scope, req, "declare_target_class", cid, "CLONE")
        await _as(w, scope, req, "declare_budget", cid, grant_id(scope), "EUR", 1, False, False)
        assert await _as(w, scope, req, "validate", cid) == "VALIDATED"
        nonce = await _as(w, scope, apr, "issue_approval_nonce", cid)
        return cid, nonce, canonical_json(await envelope_dict(w.admin, cid, nonce, payload=payload))

    store = call("store_approval_text", 3)
    approve = call("approve", 3)
    state = "SELECT authorization_state FROM change_ledger.records WHERE change_id=$1"
    digest_of_stored = "SELECT change_ledger.approval_digest($1)"
    drafts = ("CREATE_DRAFT", "UPDATE_DRAFT")
    for label, payload in bad.items():
        for kind in drafts:
            cid, nonce, text = await pending(f"{kind} {label}", kind, payload)
            await w.refused("SCOPE_MISMATCH", f"store {kind} {label}", req, store, *scope, cid, nonce, text, scope=scope)

    async def arrange_as_superuser(cid, nonce, text):
        """No runtime call can store a mismatched envelope any more, so the SUPERUSER inserts the row, to show
        that approve runs the same check on whatever is already stored."""
        await w.admin.execute(
            "INSERT INTO change_ledger.approval_envelopes(envelope_id,change_id,tenant_id,company_id,"
            "approval_nonce,digest_version,canonical_text,stored_by) VALUES($1,$2,$3,$4,$5,'S12-APPROVAL-2',$6,$7)",
            uuid.uuid4(), cid, *scope, nonce, text, req)
        return await w.admin.fetchval(digest_of_stored, cid)

    for label, payload in bad.items():
        cid, nonce, text = await pending("stored " + label, "CREATE_DRAFT", payload)
        digest = await arrange_as_superuser(cid, nonce, text)
        await w.refused("SCOPE_MISMATCH", f"approve {label}", apr, approve, *scope, cid, nonce, digest, scope=scope)
        assert await w.admin.fetchval(state, cid) == "NONE"

    # positive twin of that arrangement: a matching envelope inserted the same way is approved
    cid, nonce, text = await pending("stored match", "CREATE_DRAFT", good)
    await _as(w, scope, apr, "approve", cid, nonce, await arrange_as_superuser(cid, nonce, text))
    assert await w.admin.fetchval(state, cid) == "APPROVED"

    # positive twins on the runtime path: a matching draft, and the kinds that carry no payload
    for label, kind, payload in (("match", "CREATE_DRAFT", good), ("update", "UPDATE_DRAFT", good),
                                 ("post", "POST", None),
                                 ("unpost", "UNPOST", None)):
        cid, nonce, text = await pending(label, kind, payload)
        await _as(w, scope, req, "store_approval_text", cid, nonce, text)
        await _as(w, scope, apr, "approve", cid, nonce, await w.admin.fetchval(digest_of_stored, cid))
        assert await w.admin.fetchval(state, cid) == "APPROVED", label


async def test_041_changes_only_the_body_of_envelope_check_and_reapplies_as_a_no_op(monkeypatch):
    attributes = ("SELECT p.proowner::regrole::text AS owner, p.prosecdef, p.proconfig::text AS config, "
                  "p.proacl::text AS acl, p.provolatile::text AS volatility, p.prorettype::regtype::text AS returns "
                  "FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
                  "WHERE n.nspname='change_ledger' AND p.proname='envelope_check'")
    body = ("SELECT p.prosrc FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
            "WHERE n.nspname='change_ledger' AND p.proname='envelope_check'")
    records = ("SELECT coalesce(string_agg(to_jsonb(m)::text, ',' ORDER BY m.version),'') "
               "FROM living.schema_migrations m")
    raw = next(MIGRATIONS.glob("041_*.sql")).read_bytes()
    async with owned_database(monkeypatch) as db:
        conn = db.conn
        await migrate(conn, 40)
        before = [dict(r) for r in await conn.fetch(attributes)]
        old_body = await conn.fetchval(body)
        assert len(before) == 1 and "SCOPE_MISMATCH" not in old_body
        await conn.execute("SELECT set_config('living.migration_checksum',$1,false)",
                           hashlib.sha256(raw).hexdigest())
        await conn.execute(raw.decode("utf-8"))
        after = [dict(r) for r in await conn.fetch(attributes)]
        new_body, recorded = await conn.fetchval(body), await conn.fetchval(records)
        print(f"\nS19 041 envelope_check attributes: {after[0]}")
        assert after == before, (before, after)
        assert after[0]["prosecdef"] is True and "search_path=pg_catalog" in after[0]["config"]
        # exactly the 009 body plus the one block: nothing else moved
        source = next(MIGRATIONS.glob("009_*.sql")).read_text(encoding="utf-8").replace("\r", "")
        start = source.index("FUNCTION change_ledger.envelope_check(")
        body_009 = source[source.index("$fn$", start) + 4:source.index("$fn$", source.index("$fn$", start) + 4)]
        added = (" -- The payload is what reaches 1C, so its organization must be the one that was proposed and "
                 "approved (I15).\n"
                 " IF jsonb_typeof(p_env->'payload')='object'\n"
                 "    AND p_env->'payload'->'organization_ref' IS DISTINCT FROM to_jsonb(p_rec.organization_ref) THEN\n"
                 "  RAISE EXCEPTION 'SCOPE_MISMATCH' USING ERRCODE='P0001';\n"
                 " END IF;\n")
        old, new = old_body.replace("\r", ""), new_body.replace("\r", "")
        assert old == body_009
        cut = body_009.rindex("END ")
        assert new == body_009[:cut] + added + body_009[cut:]
        await conn.execute("SELECT set_config('living.migration_checksum',$1,false)",     # consumed by each run
                           hashlib.sha256(raw).hexdigest())
        await conn.execute(raw.decode("utf-8"))
        assert [dict(r) for r in await conn.fetch(attributes)] == after
        assert await conn.fetchval(body) == new_body and await conn.fetchval(records) == recorded


# ================================================================ I15: every entry the catalog grants
RUNTIME_ROLES = ["requester_role", "approver_role", "operator_role", "writer_role", "worker_role", "auditor_role",
                 "checkpoint_role", "business_ai_private_writer", "private_writer_evidence_ingest"]

# Granted entries that are NOT probed across scopes, each with the reason.
NOT_IN_MATRIX = {
    "caller_role": "takes no argument; returns the session's own role name (004:61)",
    "canonical_content_hash": "pure digest of its own argument; takes no scope and reads no table (007 grant)",
    "checkpoint_payload": "pure text builder over its arguments; reads no table (014/015 signature payload)",
    "event_hash_v2": "pure hash over its arguments; reads no table (011)",
    "keyed_signature": "pure keyed hash over its arguments; reads no table (007)",
    "private_writer_startup_recovery_state_v1": "takes no scope or object id; acts only on the service binding of "
                                                "session_user (027:2335-2339)",
    "t16_database_identity_v1": "takes no argument; identity of the database, global by design (031)",
}

# Probed across scopes, but the legitimate twin is NOT shown anywhere in this file, with the reason.
TWIN_NOT_PROVEN = {
    "anchor_gap_cosign": "needs a hold that carries an external head from a failed anchor check",
    "approve_registry_change": "needs a second registered operator for the two-person change",
    "attach_permit_signature": "needs a permit signature in the pre-S13 form",
    "add_epoch_dependency": "no legitimate call was arranged for this legacy entry",
    "claim_with_id_v1": "no legitimate call was arranged for the adapter's preallocated-token bridge",
    "bind_duplicate_override": "needs a parked duplicate with a requested override",
    "private_writer_attach_recovered_receipt_v1": "needs ingested writer evidence; no role may ingest it",
    "private_writer_record_recovered_not_invoked_v1": "needs ingested writer evidence; cross-scope refusal does "
                                                      "not reach the binding check",
    "private_writer_record_recovered_terminal_v1": "needs ingested writer evidence",
    "private_writer_record_terminal_v1": "needs ingested writer evidence",
    "private_writer_record_verified_success_v1": "needs ingested writer evidence",
    "record_dispatch_receipt": "needs a signed writer receipt",
    "record_evidence": "needs a signed evidence record bound to a dispatched call",
    "register_principal": "a single operator may not widen the registry (010); needs the two-person route",
    "register_target": "same two-person rule (010)",
    "register_verifier_key": "same two-person rule (010)",
    "verify_inconclusive_v1": "needs an APPLIED change with a signed observation",
    "witness_cosign_signed": "needs a signed completion proof of a dispatched change",
}


# entries of the catalog test whose legitimate twin is run by the lockstep test above
# legitimate twins shown in test_s13_recovery_barrier_full_chain.py
BARRIER_FILE_TWINS = {"private_writer_close_and_advance_v1", "private_writer_finish_barrier_v1"}
LOCKSTEP_TWINS = {"approve", "claim", "declare_budget", "declare_business_key", "declare_target_class",
                  "issue_approval_nonce", "observe_target", "propose", "record_checkpoint", "reject", "release_claim",
                  "release_hold", "store_approval_text", "validate"}


async def granted_entries(admin):
    rows = await admin.fetch(
        "SELECT DISTINCT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace, unnest($1::text[]) r "
        "WHERE n.nspname='change_ledger' AND has_function_privilege(r,p.oid,'EXECUTE')", RUNTIME_ROLES)
    return {r[0] for r in rows}


async def _permitted_cell(w, cell):
    """A claimed, begun and permitted (not yet dispatched) change with its ids."""
    scope = cell[:2]
    req, wrk, chk, kid = actor("req", scope), actor("wrk", scope), actor("chk", scope), signer(cell)
    v = {"cell": cell, "cid": await _approved(w, cell), "call_id": uuid.uuid4(), "permit_id": uuid.uuid4()}
    token = json.loads(await _as(w, scope, req, "claim", v["cid"], None, grant_id(scope), 1, False, False, row=True))
    v["token"], v["gen"] = uuid.UUID(token["token_id"]), int(token["generation"])
    await _as(w, scope, actor("wri", scope), "observe_target", v["token"], FP[cell], "CLONE")
    await _as(w, scope, req, "change_ledger_begin_apply_v1", v["token"], v["call_id"], M039_WRITER_HOST, "sess",
              row=True)
    intent = json.loads(await _as(w, scope, wrk, "private_writer_dispatch_intent_for_call_v1", v["call_id"],
                                  row=True))
    v["intent"] = uuid.UUID(intent["dispatch_intent_id"])
    head = json.loads(await _as(w, scope, chk, "ledger_head"))
    at = datetime.now(UTC)
    payload = await w.admin.fetchval("SELECT change_ledger.checkpoint_payload($1,$2,$3,$4,$5,$6,'REAL','sink-1')",
                                     *scope, head["seq"], head["head_hash"], at, kid)
    await _as(w, scope, chk, "record_checkpoint", head["seq"], head["head_hash"], "REAL", "sink-1", kid,
              sign_hex(kid, payload), at, True)
    v["head"] = head
    cp = await w.admin.fetchval("SELECT max(seq) FROM change_ledger.checkpoints WHERE tenant_id=$1 AND company_id=$2",
                                *scope)
    digest = hashlib.sha256(f"{v['cid']}:{v['gen']}:{cp}".encode()).hexdigest()
    v["permit_sig"] = sign_hex(kid, "change-ledger-permit|v1|" + digest)
    await _as(w, scope, wrk, "private_writer_issue_permit_v1", v["cid"], v["gen"], v["intent"], v["permit_id"], kid,
              KEY_VERSION, v["permit_sig"], row=True)
    return v


# own-scope answer of an entry that reports "nothing there" instead of raising: NULL and no row changed
EMPTY = "<empty>"
# the writer's identity entries that look the evidence up before the service binding (027:3392-3404), so a foreign
# writer is refused there: the refusal does NOT show that the binding guard would have stopped it
EVIDENCE_FIRST = {"private_writer_attach_recovered_receipt_v1", "private_writer_record_terminal_v1",
                  "private_writer_record_recovered_not_invoked_v1", "private_writer_record_verified_success_v1"}


def _entries():
    """(function, argument count after tenant/company, caller, arguments(victim), own-scope expectation, twin).

    own-scope expectation: a refusal code for a call inside the caller's own scope that names the victim's object,
    or None when the entry takes no object id. twin: True = run here in a rolled-back transaction."""
    soon = lambda: datetime.now(UTC) + timedelta(hours=1)           # noqa: E731
    past = lambda: datetime.now(UTC) - timedelta(hours=1)           # noqa: E731
    h, sig = "a" * 64, "0" * 128
    payload = lambda v: canonical_json(payload_of(org_of(v["cell"])))  # noqa: E731
    nf = "CHANGE_NOT_FOUND"
    return [
        ("add_epoch_dependency", 2, "req", lambda v: (v["cid"], "s19-key"), nf, False),
        ("amount_consumed", 2, "ops", lambda v: ("doc1", grant_id(v["cell"][:2])), None, True),
        ("anchor_gap_cosign", 2, "ops", lambda v: (v["hold"], "{}"), "BASE_HOLD", False),
        ("approve", 3, "apr", lambda v: (v["pending"], v["nonce"], h), nf, False),
        ("approve_registry_change", 2, "ops", lambda v: (v["registry"], h), nf, False),
        ("attach_permit_signature", 4, "chk", lambda v: (v["cid"], v["gen"], signer(v["cell"]), sig), nf, False),
        ("bind_duplicate_override", 2, "apr", lambda v: (v["pending"], h), nf, False),
        ("budget_admin", 7, "ops", lambda v: (grant_id(v["cell"][:2]), "EUR", 1, 1, 1, past(), soon()),
         "SCOPE_NOT_GRANTED", True),
        ("budget_revoke", 1, "ops", lambda v: (grant_id(v["cell"][:2]),), "SCOPE_NOT_GRANTED", True),
        ("budget_snapshot", 3, "ops", lambda v: (grant_id(v["cell"][:2]), 1, "EUR"), "BUDGET_EXCEEDED", True),
        ("bump_epoch", 1, "ops", lambda v: ("s19-epoch",), None, True),
        ("cancel_permit", 2, "wrk", lambda v: (v["cid"], v["gen"]), nf, True),
        ("change_ledger_begin_apply_v1", 4, "req", lambda v: (v["token"], v["call_id"], M039_WRITER_HOST, "sess"),
         nf, True),
        ("check_anchor", 2, "wrk", lambda v: (v["head"]["seq"], v["head"]["head_hash"]), None, True),
        ("claim", 6, "req", lambda v: (v["cid"], None, grant_id(v["cell"][:2]), 1, False, False), nf, False),
        ("claim_with_id_v1", 7, "req",
         lambda v: (v["cid"], None, grant_id(v["cell"][:2]), 1, False, False, uuid.uuid4()), nf, False),
        ("declare_anchor_gap", 2, "wrk", lambda v: (FP[v["cell"]], "{}"), "TARGET_REJECTED", True),
        ("declare_budget", 6, "req", lambda v: (v["cid"], grant_id(v["cell"][:2]), "EUR", 1, False, False), nf, False),
        ("declare_business_key", 4, "req", lambda v: (v["cid"], h, None, None), nf, False),
        ("declare_target_class", 2, "req", lambda v: (v["cid"], "CLONE"), nf, False),
        ("declare_unclean_restart", 2, "wrk", lambda v: (FP[v["cell"]], "{}"), "TARGET_REJECTED", True),
        ("enforce_registry", 0, "ops", lambda v: (), None, True),
        ("issue_approval_nonce", 1, "apr", lambda v: (v["pending"],), nf, False),
        ("kill_switch", 1, "ops", lambda v: ("STOP_ADMIT",), None, True),
        ("ledger_head", 0, "chk", lambda v: (), None, True),
        ("lifecycle_checkpoint_suffix", 3, "aud", lambda v: (v["head"]["seq"], v["head"]["head_hash"], 10),
         None, True),
        ("lifecycle_permit_epoch", 2, "wrk", lambda v: (v["cid"], v["gen"]), EMPTY, True),
        ("lifecycle_status", 0, "aud", lambda v: (), None, True),
        ("list_inflight", 2, "aud", lambda v: (10, 0), None, True),
        ("observe_target", 3, "wri", lambda v: (v["token"], FP[v["cell"]], "CLONE"), nf, False),
        ("operator_status", 1, "aud", lambda v: (v["cid"],), nf, True),
        ("private_writer_dispatch_intent_for_call_v1", 1, "wrk", lambda v: (v["call_id"],), "NOT_ENTITLED", True),
        ("private_writer_issue_permit_v1", 7, "wrk",
         lambda v: (v["cid"], v["gen"], v["intent"], v["permit_id"], signer(v["cell"]), KEY_VERSION, v["permit_sig"]),
         "PERMIT_MISSING", True),
        ("private_writer_permit_binding_for_intent_v1", 1, "wrk", lambda v: (v["intent"],), EMPTY, True),
        ("propose", 12, "req", lambda v: (uuid.uuid4(), "CREATE_DRAFT", FP[v["cell"]], org_of(v["cell"]),
                                          "{caller}", "s19-cat", h, "doc-cat", "v1", None, soon(), None),
         "TARGET_REJECTED", False),
        ("propose_registry_change", 2, "ops", lambda v: ("PRINCIPAL", v["registry_params"]), None, True),
        ("read_approval_text", 1, "apr", lambda v: (v["cid"],), nf, True),
        ("read_evidence", 1, "aud", lambda v: (v["cid"],), nf, True),
        ("read_status", 1, "aud", lambda v: (v["cid"],), nf, True),
        ("record_checkpoint", 8, "chk",
         lambda v: (v["head"]["seq"], v["head"]["head_hash"], "REAL", "sink-1", signer(v["cell"]), sig,
                    datetime.now(UTC), True), "CHECKPOINT_UNAVAILABLE", False),
        ("record_dispatch_receipt", 6, "wri",
         lambda v: (v["cid"], v["gen"], signer(v["cell"]), h, "v2", sig), nf, False),
        ("record_dispatch_receipt", 7, "wri",
         lambda v: (v["cid"], v["gen"], signer(v["cell"]), h, "v2", sig, uuid.uuid4()), nf, False),
        ("record_evidence", 10, "wri",
         lambda v: (v["cid"], "OBSERVATION", h, datetime.now(UTC), "{}", signer(v["cell"]), h, sig, v["gen"],
                    v["call_id"]), "NOT_ENTITLED", False),
        ("register_principal", 4, "ops", lambda v: ("s19-new", "s19-person", ["requester"], True), None, False),
        ("register_target", 5, "ops", lambda v: (h, "org-1", "DISPOSABLE_CLONE", "ACTIVE", None), None, False),
        ("register_verifier_key", 3, "ops", lambda v: ("s19-new-key", "checkpoint_role", h), None, False),
        ("reject", 2, "apr", lambda v: (v["pending"], v["nonce"]), nf, False),
        ("release_claim", 1, "req", lambda v: (v["token"],), nf, False),
        ("release_hold", 2, "ops", lambda v: (v["hold"], '{"store_accepted": true}'), "BASE_HOLD", False),
        ("renew_writer_lease", 3, "wri", lambda v: (v["cid"], v["gen"], 300), nf, True),
        ("require_dispatch_receipt", 2, "wri", lambda v: (v["cid"], v["gen"]), nf, True),
        ("revoke_change", 2, "ops", lambda v: (v["cid"], "SESSION_REVOKED"), nf, True),
        ("revoke_verifier_key", 1, "ops", lambda v: (signer(v["cell"]),), EMPTY, True),
        ("set_scope", 0, "aud", lambda v: (), None, True),
        ("set_sweep_policy", 1, "ops", lambda v: ("{}",), None, True),
        ("store_approval_text", 3, "req", lambda v: (v["pending"], v["nonce"], "{}"), nf, False),
        ("validate", 1, "req", lambda v: (v["pending"],), nf, False),
        ("verify_chain", 0, "aud", lambda v: (), None, True),
        ("verify_dispatch_payload", 3, "wri", lambda v: (v["cid"], v["gen"], payload(v)), nf, True),
        ("verify_dispatch_payload", 4, "wri", lambda v: (v["cid"], v["gen"], payload(v), uuid.uuid4()), nf, True),
        ("verify_inconclusive_v1", 2, "wrk", lambda v: (v["cid"], uuid.uuid4()), nf, False),
        ("witness_cosign_signed", 2, "ops", lambda v: (v["cid"], uuid.uuid4()), nf, False),
    ]


WRITER_IDENTITY = {        # function -> (extra argument placeholders after the identity, extra arguments)
    "private_writer_admit_v1": ("$2::text,$3::bigint", lambda x: x["serving"]),
    "private_writer_lookup_v1": ("", lambda x: ()),
    "private_writer_mark_invoking_v1": ("$2::uuid,$3::text,$4::bigint", lambda x: (x["cas"], *x["serving"])),
    "private_writer_begin_com_entry_v1": ("$2::uuid,$3::text,$4::bigint", lambda x: (x["cas"], *x["serving"])),
    "private_writer_record_terminal_v1": ("$2::uuid,$3::text,$4::text",
                                          lambda x: (x["cas"], x["serving"][0], "ref")),
    "private_writer_attach_recovered_receipt_v1": (
        "$2::uuid,$3::text,$4::bigint,$5::text,$6::text",
        lambda x: (x["cas"], *x["serving"], x["serving"][0], "ref")),
    "private_writer_record_verified_success_v1": (
        "$2::uuid,$3::text,$4::bigint,$5::text,$6::text,$7::text",
        lambda x: (x["cas"], *x["serving"], "r", "o", "c")),
    "private_writer_record_recovered_not_invoked_v1": (
        "$2::uuid,$3::text,$4::bigint,$5::text", lambda x: (x["cas"], *x["serving"], "r")),
    "private_writer_record_recovered_terminal_v1": (
        "$2::uuid,$3::text,$4::bigint,$5::text,$6::text,$7::text,$8::text,$9::uuid",
        lambda x: (x["cas"], *x["serving"], "o", "c", "h", "a", uuid.uuid4())),
}
# other private-writer entries probed below
WRITER_OTHER = {"private_writer_close_and_advance_v1", "private_writer_finish_barrier_v1",
                "private_writer_lookup_barrier_v1"}
SPECIAL = {"row_in_scope", "requested_by_caller"}
# argument counts of the granted functions that are not described by _entries or WRITER_IDENTITY
OTHER_ARITY = {
    "private_writer_close_and_advance_v1": 6, "private_writer_finish_barrier_v1": 4,
    "private_writer_lookup_barrier_v1": 1, "row_in_scope": 2, "requested_by_caller": 1, "caller_role": 0,
    "canonical_content_hash": 1, "checkpoint_payload": 8, "event_hash_v2": 9, "keyed_signature": 2,
    "private_writer_startup_recovery_state_v1": 1, "t16_database_identity_v1": 0,
}


async def test_i15_every_granted_entry_is_refused_across_scopes(world):
    """Coverage comes from the live catalog: a newly granted change_ledger function fails this test until it is
    probed here or listed in NOT_IN_MATRIX. Forged scope is tried for every entry that takes a scope; entries that
    take an object id are also called inside the caller's own scope naming the victim's object. Victims: one
    company of each tenant and company id (base-1 of each scope).

    Own-scope refusal codes: CHANGE_NOT_FOUND follows CHANGE_RECORD_403.md:57; the others are what the SQL does
    and have NO contract source. Legitimate twins: True entries here (rolled back), the others in the lockstep
    test above, except those listed in TWIN_NOT_PROVEN."""
    w, admin = world, world.admin
    entries = _entries()
    covered = {e[0] for e in entries} | set(WRITER_IDENTITY) | WRITER_OTHER | SPECIAL
    granted = await granted_entries(admin)
    without_twin = {e[0] for e in entries if not e[5]} | {"private_writer_close_and_advance_v1"} | EVIDENCE_FIRST \
        | {"private_writer_record_recovered_terminal_v1"}
    elsewhere = LOCKSTEP_TWINS | BARRIER_FILE_TWINS
    assert without_twin - elsewhere == set(TWIN_NOT_PROVEN), sorted((without_twin - elsewhere) ^ set(TWIN_NOT_PROVEN))
    assert not covered & set(NOT_IN_MATRIX)
    assert granted == covered | set(NOT_IN_MATRIX), {"granted but not listed": sorted(granted - covered
                                                     - set(NOT_IN_MATRIX)),
                                                     "listed but not granted": sorted((covered | set(NOT_IN_MATRIX))
                                                                                      - granted)}
    # every overload of every granted name, probed or exempted, with the argument count this file knows
    expected_overloads = {(e[0], e[1] + 2) for e in entries}
    expected_overloads |= {(n, 1 + (len(marks.split(",")) if marks else 0))
                           for n, (marks, _extra) in WRITER_IDENTITY.items()}
    expected_overloads |= set(OTHER_ARITY.items())
    overloads = await admin.fetch(
        "SELECT p.proname, p.pronargs, count(*) AS n FROM pg_proc p JOIN pg_namespace s ON s.oid=p.pronamespace "
        "WHERE s.nspname='change_ledger' AND EXISTS(SELECT 1 FROM unnest($1::text[]) r "
        "WHERE has_function_privilege(r,p.oid,'EXECUTE')) GROUP BY 1,2", RUNTIME_ROLES)
    actual_overloads = {(r["proname"], r["pronargs"]) for r in overloads}
    assert actual_overloads == expected_overloads, {"unknown": sorted(actual_overloads - expected_overloads),
                                                    "missing": sorted(expected_overloads - actual_overloads)}
    assert all(r["n"] == 1 for r in overloads), [tuple(r) for r in overloads if r["n"] != 1]

    victims = {}
    for scope in SCOPES:
        cell, sibling = (*scope, BASE_NAMES[0]), (*scope, BASE_NAMES[1])
        v = await _permitted_cell(w, cell)
        v["pending"] = await _validated(w, sibling, request="req-pending", target="doc-pending",
                                        key=hashlib.sha256(b"pending").hexdigest())
        v["nonce"] = await _as(w, scope, actor("apr", scope), "issue_approval_nonce", v["pending"])
        v["approved"] = await _approved(w, sibling, request="req-revoke", target="doc-revoke",
                                        key=hashlib.sha256(b"revoke").hexdigest())
        await _as(w, scope, actor("wrk", scope), "declare_anchor_gap", FP[sibling], "{}")
        v["hold"] = await admin.fetchval(
            "SELECT hold_id FROM change_ledger.holds WHERE base_fingerprint=$1 AND released_at IS NULL", FP[sibling])
        v["registry_params"] = json.dumps({"principal": actor("chk", scope), "person_id": "s19-added-person",
                                           "capabilities": ["requester"], "active": True})
        v["registry"] = await _as(w, scope, actor("ops", scope), "propose_registry_change", "PRINCIPAL",
                                  v["registry_params"])
        victims[scope] = v

    wrong = []
    empty = 0

    async def probe(code, label, login, sql, *args, scope, forged=None, set_role=None):
        try:
            await w.refused(code, label, login, sql, *args, scope=scope, forged=forged, set_role=set_role)
        except AssertionError as error:
            wrong.append(f"{label}: wanted {code}: {str(error)[:220]}")

    for name, nargs, kind, args_of, own_code, twin in entries:
        sql = (f"SELECT change_ledger.{name}($1,$2)" if nargs == 0 else call(name, nargs))
        if name == "set_scope":
            sql = "SELECT change_ledger.set_scope($1,$2)"
        for vscope, v in victims.items():
            for other in SCOPES:
                if other == vscope:
                    continue
                login = actor(kind, other)
                args = [login if a == "{caller}" else a for a in args_of(v)]
                await probe("SCOPE_NOT_GRANTED", f"{name}/{nargs} forged {other}->{vscope}", login, sql, *vscope,
                            *args, scope=other, forged=vscope)
                if own_code == EMPTY:
                    before = await w.snapshot()
                    got = await w.run(login, sql, *other, *args, scope=other)
                    if got is not None or await w.snapshot() != before:
                        wrong.append(f"{name}/{nargs} own {other}->{vscope}: wanted empty: returned {got!r}")
                    empty += 1
                elif own_code:
                    await probe(own_code, f"{name}/{nargs} own {other}->{vscope}", login, sql, *other, *args,
                                scope=other)
        if twin:
            vscope, v = next(iter(victims.items()))
            login = actor(kind, vscope)
            args = [login if a == "{caller}" else a for a in args_of(v)]
            if name == "revoke_change":          # 008:1023: only APPROVED or CLAIMED, not started
                args[0] = v["approved"]
            try:
                got = await w.would_return(login, sql, *vscope, *args, scope=vscope)
            except asyncpg.PostgresError as error:
                wrong.append(f"{name}/{nargs} twin: {error}")
            else:            # the two entries that answer NULL for a foreign id must answer the owner
                if name == "lifecycle_permit_epoch":
                    assert got == 1, got                                     # the fixture's lifecycle epoch
                elif name == "private_writer_permit_binding_for_intent_v1":
                    assert got is not None and got["permit_id"] == v["permit_id"], got

    for vscope, v in victims.items():
        for other in SCOPES:
            if other == vscope:
                continue
            assert await w.run(actor("aud", other), "SELECT change_ledger.row_in_scope($1,$2)", *vscope,
                               scope=other, forged=vscope) is False
            assert await w.run(actor("req", other), "SELECT change_ledger.requested_by_caller($1)", v["cid"],
                               scope=other) is False
        assert await w.run(actor("aud", vscope), "SELECT change_ledger.row_in_scope($1,$2)", *vscope,
                           scope=vscope) is True
        assert await w.run(actor("req", vscope), "SELECT change_ledger.requested_by_caller($1)", v["cid"],
                           scope=vscope) is True

    # amount_consumed: a consumed POST amount per victim. No runtime call can consume a reservation here (that
    # needs ingested writer evidence), so the SUPERUSER inserts the CONSUMED row for a proposed POST change.
    posted = {}
    for vscope in SCOPES:
        cell, req, cid = (*vscope, BASE_NAMES[1]), actor("req", vscope), uuid.uuid4()
        await _as(w, vscope, req, "propose", cid, "POST", FP[cell], org_of(cell), req, "req-posted",
                  FIXTURE_NULL_DIGEST, "doc-posted", "v1", None, datetime.now(UTC) + timedelta(hours=1), None)
        await admin.execute(
            "INSERT INTO change_ledger.reservations(change_id,grant_id,amount,counts_create_update,counts_post,state) "
            "VALUES($1,$2,7,false,true,'CONSUMED')", cid, grant_id(vscope))
        posted[vscope] = grant_id(vscope)
    consumed = call("amount_consumed", 2)
    for vscope, grant in posted.items():
        assert await w.run(actor("ops", vscope), consumed, *vscope, "doc-posted", grant, scope=vscope) == 7
        for other in SCOPES:
            if other != vscope:
                before = await w.snapshot()
                got = await w.run(actor("ops", other), consumed, *other, "doc-posted", grant, scope=other)
                assert got == 0, (other, vscope, got)
                assert await w.snapshot() == before

    # revoke_verifier_key, committed: the owner's call revokes the row (the unused key of the second base)
    vscope = SCOPES[0]
    key = signer((*vscope, BASE_NAMES[1]))
    status = "SELECT status FROM change_ledger.verifier_keys WHERE tenant_id=$1 AND company_id=$2 AND key_id=$3"
    assert await admin.fetchval(status, *vscope, key) == "ACTIVE"
    await _as(w, vscope, actor("ops", vscope), "revoke_verifier_key", key)
    assert await admin.fetchval(status, *vscope, key) == "REVOKED"

    # ------------------------------------------------ private writer: the victim's call is admitted, then probed
    role = "business_ai_private_writer"
    await keep_permits_live(admin)
    for vscope, v in victims.items():
        cell = v["cell"]
        await _as(w, vscope, actor("wri", vscope), "verify_dispatch_payload", v["cid"], v["gen"],
                  canonical_json(payload_of(org_of(cell))))
    serving = {}
    for cell in CELLS:
        instance = str(uuid.uuid4())
        state = json.loads(await w.run(
            pw_login(cell), "SELECT to_jsonb(change_ledger.private_writer_startup_recovery_state_v1($1))", instance,
            scope=cell[:2], forged=cell[:2], set_role=role))
        serving[cell] = (instance, int(state["service_epoch"]))

    def writer_sql(name):
        marks = WRITER_IDENTITY[name][0]
        identity = "jsonb_populate_record(NULL::change_ledger.private_writer_identity_v1,$1::jsonb)"
        return f"SELECT to_jsonb(change_ledger.{name}({identity}{',' + marks if marks else ''}))"

    for vscope, v in victims.items():
        cell = v["cell"]
        identity = await _m039_admission_identity(L(w.db), v["cid"], v["call_id"])
        identity["change_id"], identity["call_id"] = str(identity["change_id"]), str(identity["call_id"])
        v["identity"] = json.dumps(identity)
        mine = {"serving": serving[cell], "cas": None}
        await keep_permits_live(admin)
        decision = json.loads(await w.run(pw_login(cell), writer_sql("private_writer_admit_v1"), v["identity"],
                                          *serving[cell], scope=vscope, forged=vscope, set_role=role))
        assert decision["newly_admitted"] is True, decision
        mine["cas"] = uuid.UUID(decision["dispatch_cas_id"])
        for other in CELLS:
            if other == cell:
                continue
            theirs = {"serving": serving[other], "cas": mine["cas"]}
            for name, (_marks, extra) in WRITER_IDENTITY.items():
                code = "RECOVERY_EVIDENCE_REJECTED" if name in EVIDENCE_FIRST else "NOT_ENTITLED"
                await probe(code, f"{name} writer {other}->{cell}", pw_login(other), writer_sql(name),
                            v["identity"], *extra(theirs), scope=vscope, forged=vscope, set_role=role)
        async def twin(name):                  # positive twin in a transaction that is rolled back
            conn = w.conns[pw_login(cell)]
            tx = conn.transaction()
            await tx.start()
            try:
                await conn.execute(f'SET LOCAL ROLE "{role}"')
                await conn.fetchval("SELECT set_config('change_ledger.tenant_id',$1,true),"
                                    "set_config('change_ledger.company_id',$2,true)", *vscope)
                return await conn.fetchval(writer_sql(name), v["identity"], *WRITER_IDENTITY[name][1](mine))
            finally:
                await tx.rollback()

        assert await twin("private_writer_lookup_v1") is not None
        assert json.loads(await twin("private_writer_mark_invoking_v1")) is True
        # one mutation per transaction: the mark is committed before the COM-entry twin
        await w.run(pw_login(cell), writer_sql("private_writer_mark_invoking_v1"), v["identity"],
                    *WRITER_IDENTITY["private_writer_mark_invoking_v1"][1](mine), scope=vscope, forged=vscope,
                    set_role=role)
        assert await twin("private_writer_begin_com_entry_v1") is not None

    # barrier entries last: closing a base fences its scope. Each victim's own writer opens the barrier after the
    # foreign writers were refused; a foreign barrier id must look exactly like an unknown one (027:2302)
    close = ("SELECT to_jsonb(change_ledger.private_writer_close_and_advance_v1($1,"
             "ROW($2,$3)::change_ledger.private_writer_scope_v1,$4,$5,$6,$7))")
    finish = ("SELECT to_jsonb(change_ledger.private_writer_finish_barrier_v1("
              "jsonb_populate_record(NULL::change_ledger.private_writer_barrier_snapshot_v1,$1::jsonb),$2,$3,$4))")
    lookup = "SELECT to_jsonb(change_ledger.private_writer_lookup_barrier_v1($1))"
    for vscope, v in victims.items():
        cell, barrier = v["cell"], uuid.uuid4()
        for other in CELLS:
            if other != cell:
                await probe("NOT_ENTITLED", f"close_and_advance writer {other}->{cell}", pw_login(other), close,
                            FP[cell], *vscope, 1, barrier, *serving[other], scope=vscope, forged=vscope,
                            set_role=role)
        opened = await w.run(pw_login(cell), close, FP[cell], *vscope, 1, barrier, *serving[cell], scope=vscope,
                             forged=vscope, set_role=role)
        for other in CELLS:
            if other == cell:
                continue
            await probe("NOT_ENTITLED", f"finish_barrier writer {other}->{cell}", pw_login(other), finish, opened,
                        "ack", *serving[other], scope=vscope, forged=vscope, set_role=role)
            before = await w.snapshot()
            for barrier_id in (barrier, uuid.uuid4()):
                got = await w.run(pw_login(other), lookup, barrier_id, scope=vscope, forged=vscope, set_role=role)
                if got is not None:
                    wrong.append(f"lookup_barrier writer {other}->{cell}: wanted empty: {got!r}")
            assert await w.snapshot() == before
            empty += 1
        mine = await w.run(pw_login(cell), lookup, barrier, scope=vscope, forged=vscope, set_role=role)
        assert mine == opened, (cell, mine)

    summary = {}
    for item in wrong:
        label, _, rest = item.partition(": wanted ")
        key = (label.split(" forged ")[0].split(" own ")[0].split(" writer ")[0],
               "forged" if " forged " in label else "own" if " own " in label else "other",
               rest.split("', ")[-1][:110] if rest else "")
        summary.setdefault(key, []).append(item)
    assert not wrong, f"{len(wrong)} unexpected results:\n" + "\n".join(
        f"{len(items)}x {k[0]} | {k[1]} | {items[0].split(': wanted ')[-1][:12]} got {k[2]}"
        for k, items in sorted(summary.items()))
    print(f"\nS19 I15 catalog: {len(granted)} granted entries, {w.refusals} refusals with unchanged snapshots, "
          f"{empty} empty answers; "
          f"NOT_IN_MATRIX={sorted(NOT_IN_MATRIX)}")

