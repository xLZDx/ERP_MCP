"""Migration 042: the recovery quiescence barrier on the full chain, real PostgreSQL.

Calls under test run on the LOGIN connection of the writer bound to the base. The superuser arranges and reads.

The acknowledgement is registered through the real routine private_writer_register_barrier_ack_v1 with
synthetic TEST Ed25519 keys, but NOT through a runtime role: no role may execute it (asserted below). The
SUPERUSER grants EXECUTE for the one call, switches session authorization to private_writer_evidence_ingest (the
routine requires that session_user) and revokes it again. The signature itself is verified by the Python
service, not by this SQL, so signature verification is NOT proven here.

Where the expected codes come from:
  BARRIER_CONFLICT, STALE_EPOCH, MUTATION codes  S13_POSTGRES_ADMISSION_SCHEMA_DESIGN_2026-10-22.md:137 lists
        them; which one each mismatch returns is what the SQL does and has no contract source
  epoch + 1, RECOVERING, slot closed, accepted calls enumerated
        S13_WRITER_BOUNDARY_CLAIM_AND_RECOVERY_CONTRACT_2026-10-17.md:34-59
  BARRIER_FUNCTION_UNEXPECTED  the text of migration 042
"""
import asyncio
import hashlib
import json
import secrets
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from _pg_harness import MIGRATIONS
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_private_writer_barrier_ack import _acknowledgement
from test_s13_barrier_ack_verifier import _PROCESS_ATTESTATION_PREFIX
from test_s19_boundary_scope_sql import (
    CELLS,
    FP,
    M039_WRITER_HOST,
    L,
    _as,
    _m039_admission_identity,
    _permitted_cell,
    actor,
    keep_permits_live,
    migrate,
    org_of,
    owned_database,
    payload_of,
    pw_login,
    signer,
    world,  # noqa: F401 - fixture
)

from business_ai_gateway.phase2.change import canonical_json
from business_ai_gateway.phase2.change.evidence import canonical_json_bytes
from erp_mcp_private_writer.barrier_ack_protocol import (
    barrier_acknowledgement_ref,
    barrier_acknowledgement_signed_bytes,
)

pytestmark = pytest.mark.integration

ROLE = "business_ai_private_writer"
CELL = CELLS[0]
SCOPE = CELL[:2]
OTHER_SCOPE_CELL = CELLS[2]
CLOSE = ("SELECT to_jsonb(change_ledger.private_writer_close_and_advance_v1($1,"
         "ROW($2,$3)::change_ledger.private_writer_scope_v1,$4,$5,$6,$7))")
FINISH = ("SELECT to_jsonb(change_ledger.private_writer_finish_barrier_v1(jsonb_populate_record("
          "NULL::change_ledger.private_writer_barrier_snapshot_v1,$1::jsonb),$2,$3,$4))")
LOOKUP = "SELECT to_jsonb(change_ledger.private_writer_lookup_barrier_v1($1))"
ADMIT = ("SELECT to_jsonb(change_ledger.private_writer_admit_v1(jsonb_populate_record("
         "NULL::change_ledger.private_writer_identity_v1,$1::jsonb),$2::text,$3::bigint))")
KW = {"scope": SCOPE, "forged": SCOPE, "set_role": ROLE}
REGISTER = ("change_ledger.private_writer_register_barrier_ack_v1("
            "change_ledger.private_writer_barrier_ack_v1,text,bytea,bigint)")


async def _start(w, cell):
    instance = str(uuid.uuid4())
    state = json.loads(await w.run(
        pw_login(cell), "SELECT to_jsonb(change_ledger.private_writer_startup_recovery_state_v1($1))", instance,
        scope=cell[:2], forged=cell[:2], set_role=ROLE))
    return instance, int(state["service_epoch"])


async def _identity(w, v):
    identity = await _m039_admission_identity(L(w.db), v["cid"], v["call_id"])
    identity["change_id"], identity["call_id"] = str(identity["change_id"]), str(identity["call_id"])
    return json.dumps(identity)


async def _ready(w, cell, *, admit):
    """A permitted, payload-verified change on the cell and a started writer; optionally already admitted."""
    v = await _permitted_cell(w, cell)
    await _as(w, cell[:2], actor("wri", cell[:2]), "verify_dispatch_payload", v["cid"], v["gen"],
              canonical_json(payload_of(org_of(cell))))
    v["serving"] = await _start(w, cell)
    v["identity"] = await _identity(w, v)
    if admit:
        await keep_permits_live(w.admin)
        decision = json.loads(await w.run(pw_login(cell), ADMIT, v["identity"], *v["serving"], scope=cell[:2],
                                          forged=cell[:2], set_role=ROLE))
        assert decision["newly_admitted"] is True, decision
        v["cas"] = decision["dispatch_cas_id"]
    return v


async def _close(w, serving, barrier, epoch=1):
    return json.loads(await w.run(pw_login(CELL), CLOSE, FP[CELL], *SCOPE, epoch, barrier, *serving, **KW))


async def _state(w):
    one = w.admin.fetchrow
    return {
        "barriers": [dict(r) for r in await w.admin.fetch(
            "SELECT barrier_id,base_fingerprint,tenant_id,company_id,expected_current_epoch,epoch,"
            "barrier_origin_instance_id,barrier_origin_service_epoch,progress,acknowledgement_ref "
            "FROM change_ledger.writer_barriers")],
        "calls": [tuple(r) for r in await w.admin.fetch(
            "SELECT barrier_id,snapshot_ordinal,call_id::text,dispatch_cas_id::text "
            "FROM change_ledger.writer_barrier_calls ORDER BY snapshot_ordinal")],
        "lifecycle": tuple(await one("SELECT state,epoch FROM change_ledger.lifecycle_fences "
                                     "WHERE tenant_id=$1 AND company_id=$2", *SCOPE)),
        "slot": tuple(await one("SELECT admission_closed,open_barrier_id,active_dispatch_cas_id::text "
                                "FROM change_ledger.physical_base_slots WHERE base_fingerprint=$1", FP[CELL])),
    }


# ================================================================ open
@pytest.mark.parametrize("in_flight", [False, True], ids=["idle-base", "call-in-flight"])
async def test_open_fences_the_scope_closes_the_base_and_enumerates_accepted_calls(world, in_flight):  # noqa: F811
    w = world
    v = await _ready(w, CELL, admit=in_flight)
    other = await _ready(w, OTHER_SCOPE_CELL, admit=False)
    barrier = uuid.uuid4()
    calls = [str(v["call_id"])] if in_flight else []
    cas = v.get("cas")
    assert (await _state(w))["lifecycle"] == ("READY", 1)

    snapshot = await _close(w, v["serving"], barrier)

    assert snapshot == {
        "scope": {"tenant_id": SCOPE[0], "company_id": SCOPE[1]}, "base_fingerprint": FP[CELL],
        "barrier_id": str(barrier), "expected_current_epoch": 1, "epoch": 2,
        "barrier_origin_instance_id": v["serving"][0], "barrier_origin_service_epoch": v["serving"][1],
        "call_ids": calls, "progress": "CLOSED_WITH_HOLD", "acknowledgement_ref": None,
        "acknowledgement_digest": None, "quiesced_at": None, "unresolved_call_ids": calls}
    state = await _state(w)
    assert state["barriers"] == [{
        "barrier_id": barrier, "base_fingerprint": FP[CELL], "tenant_id": SCOPE[0], "company_id": SCOPE[1],
        "expected_current_epoch": 1, "epoch": 2, "barrier_origin_instance_id": v["serving"][0],
        "barrier_origin_service_epoch": v["serving"][1], "progress": "CLOSED_WITH_HOLD",
        "acknowledgement_ref": None}]
    assert state["calls"] == ([(barrier, 0, calls[0], cas)] if in_flight else [])
    assert state["lifecycle"] == ("RECOVERING", 2)
    assert state["slot"] == (True, barrier, cas)

    # replay with the same id: the same barrier, nothing changes
    before = await w.snapshot()
    assert await _close(w, v["serving"], barrier) == snapshot
    assert await w.snapshot() == before
    assert json.loads(await w.run(pw_login(CELL), LOOKUP, barrier, **KW)) == snapshot

    # no new admission on the closed base: an idle one gets a refusal decision, an admitted one only its replay
    await keep_permits_live(w.admin)
    before = await w.snapshot()
    decision = json.loads(await w.run(pw_login(CELL), ADMIT, v["identity"], *v["serving"], **KW))
    assert decision["newly_admitted"] is False, decision
    if not in_flight:
        assert (decision["state"], decision["refusal_code"]) == ("NOT_ACCEPTED", "STALE_EPOCH"), decision
    assert await w.snapshot() == before
    # another company's base is not fenced
    admitted = json.loads(await w.run(pw_login(OTHER_SCOPE_CELL), ADMIT, other["identity"], *other["serving"],
                                      scope=OTHER_SCOPE_CELL[:2], forged=OTHER_SCOPE_CELL[:2], set_role=ROLE))
    assert admitted["newly_admitted"] is True, admitted


async def test_a_rolled_back_open_changes_nothing(world):  # noqa: F811
    w = world
    v = await _ready(w, CELL, admit=True)
    before, state = await w.snapshot(), await _state(w)
    conn = w.conns[pw_login(CELL)]
    tx = conn.transaction()
    await tx.start()
    try:
        await conn.execute(f'SET LOCAL ROLE "{ROLE}"')
        opened = json.loads(await conn.fetchval(CLOSE, FP[CELL], *SCOPE, 1, uuid.uuid4(), *v["serving"]))
        assert opened["progress"] == "CLOSED_WITH_HOLD"
    finally:
        await tx.rollback()
    assert await w.snapshot() == before and await _state(w) == state


@asynccontextmanager
async def _writers(w, count):
    login, password = pw_login(CELL), secrets.token_hex(16)
    await w.admin.execute(f"ALTER ROLE {login} PASSWORD '{password}'")
    conns = [await asyncpg.connect(w.db.dsn, user=login, password=password, database=w.db.name)
             for _ in range(count)]
    try:
        yield login, conns
    finally:
        for conn in conns:
            conn.terminate()


@pytest.mark.parametrize("same_id", [True, False], ids=["same-id", "different-ids"])
async def test_two_simultaneous_opens_leave_one_barrier(world, same_id):  # noqa: F811
    """Both calls are in flight together: the superuser holds the lifecycle row until both backends wait."""
    w = world
    v = await _ready(w, CELL, admit=True)
    first = uuid.uuid4()
    ids = [first, first if same_id else uuid.uuid4()]

    async def open_(conn, barrier):
        async with conn.transaction():
            await conn.execute(f'SET LOCAL ROLE "{ROLE}"')
            return json.loads(await conn.fetchval(CLOSE, FP[CELL], *SCOPE, 1, barrier, *v["serving"]))

    async with _writers(w, 2) as (login, conns):
        watcher = await w.db.connect()
        try:
            gate = w.admin.transaction()
            await gate.start()
            await w.admin.execute("SELECT 1 FROM change_ledger.lifecycle_fences WHERE tenant_id=$1 AND "
                                  "company_id=$2 FOR UPDATE", *SCOPE)
            tasks = [asyncio.create_task(open_(conn, barrier)) for conn, barrier in zip(conns, ids)]
            blocked = 0
            for _ in range(600):
                blocked = await watcher.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname=$1 AND usename=$2 "
                    "AND wait_event_type='Lock'", w.db.name, login)
                if blocked == 2:
                    break
                await asyncio.sleep(0.05)
            await gate.commit()
            results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 60)
        finally:
            await watcher.close()
    assert blocked == 2, (blocked, results)
    state = await _state(w)
    assert len(state["barriers"]) == 1 and len(state["calls"]) == 1
    assert state["lifecycle"] == ("RECOVERING", 2)
    if same_id:
        assert results[0] == results[1] and results[0]["barrier_id"] == str(first), results
    else:
        won = [r for r in results if isinstance(r, dict)]
        lost = [r for r in results if not isinstance(r, dict)]
        assert len(won) == 1 and len(lost) == 1, results
        assert str(lost[0]) == "STALE_EPOCH", lost
        assert won[0]["barrier_id"] == str(state["barriers"][0]["barrier_id"])


async def test_two_bases_opening_the_same_barrier_id_leave_one_snapshot_and_one_conflict(world):  # noqa: F811
    """Two writers, two bases in two different companies, one barrier id. The companies differ on purpose: base and
    scope fences are then distinct and the only lock the two calls share is the global fence of the barrier id.

    How the overlap is forced: before the calls start, a superuser session takes exactly that advisory lock
    (namespace 6, hashtext('barrier-id:v1:<id>')) and releases it only when pg_locks shows BOTH backends waiting
    for it. Both are then past everything that precedes the global fences. With 042 the prior-barrier read comes
    after the fence, so the second caller sees the first one's committed row and gets BARRIER_CONFLICT. If the
    read were above the fences, both would already have read "no barrier" and the second would run into the
    primary key instead (a unique violation), which this test rejects. That variant was reasoned, not run."""
    w = world
    cells = (CELL, OTHER_SCOPE_CELL)
    serving = {cell: await _start(w, cell) for cell in cells}
    barrier = uuid.uuid4()

    async def open_(cell):
        conn = w.conns[pw_login(cell)]
        async with conn.transaction():
            await conn.execute(f'SET LOCAL ROLE "{ROLE}"')
            return json.loads(await conn.fetchval(CLOSE, FP[cell], *cell[:2], 1, barrier, *serving[cell]))

    key = f"barrier-id:v1:{barrier}"
    holder, watcher = await w.db.connect(), await w.db.connect()
    try:
        await holder.execute("SELECT pg_advisory_lock(6, hashtext($1))", key)
        tasks = [asyncio.create_task(open_(cell)) for cell in cells]
        waiting = 0
        for _ in range(600):
            waiting = await watcher.fetchval(
                "SELECT count(DISTINCT a.usename) FROM pg_locks l JOIN pg_stat_activity a ON a.pid=l.pid "
                "WHERE l.locktype='advisory' AND NOT l.granted AND l.classid=6 AND a.datname=$1 "
                "AND a.usename=ANY($2::text[])", w.db.name, [pw_login(cell) for cell in cells])
            if waiting == 2:
                break
            await asyncio.sleep(0.05)
        await holder.execute("SELECT pg_advisory_unlock(6, hashtext($1))", key)
        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 60)
    finally:
        await holder.close()
        await watcher.close()

    assert waiting == 2, (waiting, results)
    won = [(cell, r) for cell, r in zip(cells, results) if isinstance(r, dict)]
    lost = [(cell, r) for cell, r in zip(cells, results) if not isinstance(r, dict)]
    assert len(won) == 1 and len(lost) == 1, results
    assert isinstance(lost[0][1], asyncpg.RaiseError) and str(lost[0][1]) == "BARRIER_CONFLICT", repr(lost[0][1])
    winner, loser = won[0][0], lost[0][0]
    rows = await w.admin.fetch("SELECT barrier_id,base_fingerprint FROM change_ledger.writer_barriers")
    assert [tuple(r) for r in rows] == [(barrier, FP[winner])]
    fence = "SELECT state,epoch FROM change_ledger.lifecycle_fences WHERE tenant_id=$1 AND company_id=$2"
    assert tuple(await w.admin.fetchrow(fence, *winner[:2])) == ("RECOVERING", 2)
    assert tuple(await w.admin.fetchrow(fence, *loser[:2])) == ("READY", 1)
    assert tuple(await w.admin.fetchrow(
        "SELECT admission_closed,open_barrier_id FROM change_ledger.physical_base_slots WHERE base_fingerprint=$1",
        FP[loser])) == (False, None)


# ================================================================ finish
async def _register_ack(w, snapshot, *, call_ids=()):
    """See the module docstring: the real routine, synthetic TEST keys, superuser-arranged grant and session."""
    admin, cell = w.admin, CELL
    writer_key, supervisor_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    service, instance, boot = "svc-" + signer(cell), str(uuid.uuid4()), str(uuid.uuid4())
    now = datetime.now(UTC)
    created, signed_at = now - timedelta(minutes=1), (now - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    unsigned = replace(
        _acknowledgement(), base_fingerprint=snapshot["base_fingerprint"], tenant_id=snapshot["scope"]["tenant_id"],
        company_id=snapshot["scope"]["company_id"], lifecycle_epoch=snapshot["epoch"],
        barrier_id=uuid.UUID(snapshot["barrier_id"]),
        barrier_origin_instance_id=snapshot["barrier_origin_instance_id"],
        barrier_origin_service_epoch=snapshot["barrier_origin_service_epoch"], call_ids=tuple(call_ids),
        key_id="s19-ack-writer", writer_service_id=service, writer_host_id=M039_WRITER_HOST, host_boot_id=boot,
        writer_process_instance_id=instance, process_attestation_ref=instance, signed_at=signed_at)
    ack = replace(unsigned, signature=writer_key.sign(unsigned.signature_preimage()))
    for key_id, key_service, role, key in (("s19-ack-writer", service, "writer_receipt", writer_key),
                                           ("s19-ack-super", "s19-supervisor", "completion_supervisor",
                                            supervisor_key)):
        raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        await admin.execute(
            "INSERT INTO change_ledger.private_writer_signer_key_versions(key_id,key_version,public_key,signer_role,"
            "service_id,host_id,valid_from,valid_until) VALUES($1,'1',$2,$3,$4,$5,'2000-01-01Z','2100-01-01Z')",
            key_id, raw, role, key_service, M039_WRITER_HOST)
        await admin.execute(
            "INSERT INTO change_ledger.private_writer_signer_key_scopes(key_id,key_version,tenant_id,company_id,"
            "organization_ref,base_fingerprint) VALUES($1,'1',$2,$3,$4,$5)", key_id, *SCOPE, org_of(cell), FP[cell])
    attestation = supervisor_key.sign(_PROCESS_ATTESTATION_PREFIX + canonical_json_bytes({
        "attestation_version": "1", "process_instance_id": instance, "host_boot_id": boot, "service_id": service,
        "host_id": M039_WRITER_HOST, "os_pid": 321, "process_created_at": created.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "supervisor_key_id": "s19-ack-super", "supervisor_key_version": "1"}))
    await admin.execute(
        "INSERT INTO change_ledger.private_writer_process_attestations(process_instance_id,host_boot_id,service_id,"
        "host_id,os_pid,process_created_at,supervisor_key_id,supervisor_key_version,signature) "
        "VALUES($1,$2,$3,$4,321,$5,'s19-ack-super','1',$6)",
        uuid.UUID(instance), uuid.UUID(boot), service, M039_WRITER_HOST, created, attestation)
    revision = await admin.fetchval(
        "SELECT revision FROM change_ledger.private_writer_trust_registry_revision WHERE revision_id=1")
    reference = barrier_acknowledgement_ref(ack)
    await admin.execute(f"GRANT EXECUTE ON FUNCTION {REGISTER} TO private_writer_evidence_ingest")
    await admin.execute("SET SESSION AUTHORIZATION private_writer_evidence_ingest")
    try:
        async with admin.transaction():
            got = await admin.fetchval(
                "SELECT change_ledger.private_writer_register_barrier_ack_v1(ROW($1::text,"
                "ROW($2::text,$3::text)::change_ledger.private_writer_scope_v1,$4::bigint,$5::uuid,$6::text,"
                "$7::bigint,$8::uuid[],$9::text,$10::text,$11::text,$12::text,$13::text,$14::text,$15::text,"
                "$16::bigint,$17::boolean,$18::text,$19::bytea)::change_ledger.private_writer_barrier_ack_v1,"
                "$20::text,$21::bytea,$22::bigint)",
                ack.base_fingerprint, ack.tenant_id, ack.company_id, ack.lifecycle_epoch, ack.barrier_id,
                ack.barrier_origin_instance_id, ack.barrier_origin_service_epoch, list(ack.call_ids), ack.key_id,
                ack.key_version, ack.writer_service_id, ack.writer_host_id, ack.host_boot_id,
                ack.writer_process_instance_id, ack.process_attestation_ref, ack.writer_queue_epoch,
                ack.local_queue_closed, ack.signed_at, ack.signature, reference,
                barrier_acknowledgement_signed_bytes(ack), revision)
    finally:
        await admin.execute("RESET SESSION AUTHORIZATION")
        await admin.execute(f"REVOKE EXECUTE ON FUNCTION {REGISTER} FROM private_writer_evidence_ingest")
    assert got == reference
    return reference


async def test_no_role_may_register_an_acknowledgement(world):  # noqa: F811
    for role in ("requester_role", "approver_role", "operator_role", "writer_role", "worker_role", "auditor_role",
                 "checkpoint_role", ROLE, "private_writer_evidence_ingest", "public"):
        assert await world.admin.fetchval("SELECT has_function_privilege($1,$2,'EXECUTE')", role, REGISTER) is False, \
            role


async def test_finish_refuses_then_quiesces_and_reopens_then_replays(world):  # noqa: F811
    w = world
    serving = await _start(w, CELL)
    writer = pw_login(CELL)
    snapshot = await _close(w, serving, uuid.uuid4())
    reference = await _register_ack(w, snapshot)

    async def refused(code, label, changed=snapshot, ref=reference, identity=serving):
        await w.refused(code, label, writer, FINISH, json.dumps(changed), ref, *identity, **KW)

    await refused("BARRIER_CONFLICT", "unknown barrier id", dict(snapshot, barrier_id=str(uuid.uuid4())))
    for field, value in (("epoch", 3), ("expected_current_epoch", 0), ("base_fingerprint", FP[CELLS[1]]),
                         ("barrier_origin_instance_id", str(uuid.uuid4())), ("barrier_origin_service_epoch", 99),
                         ("call_ids", [str(uuid.uuid4())]), ("progress", "QUIESCED")):
        await refused("BARRIER_CONFLICT", f"wrong {field}", dict(snapshot, **{field: value}))
    await refused("BARRIER_CONFLICT", "acknowledgement never registered", ref="barrier-ack:v1:" + "0" * 64)
    await refused("STALE_EPOCH", "another writer instance", identity=(str(uuid.uuid4()), serving[1]))

    done = json.loads(await w.run(writer, FINISH, json.dumps(snapshot), reference, *serving, **KW))

    digest = await w.admin.fetchval("SELECT '\\x'||encode(signed_bytes_sha256,'hex') FROM "
                                    "change_ledger.writer_barrier_acknowledgements")
    assert (done["progress"], done["acknowledgement_ref"], done["acknowledgement_digest"]) \
        == ("QUIESCED", reference, digest)
    assert done["quiesced_at"] is not None and done["unresolved_call_ids"] == []
    state = await _state(w)
    assert [(b["progress"], b["acknowledgement_ref"]) for b in state["barriers"]] == [("QUIESCED", reference)]
    assert state["slot"] == (False, None, None)
    assert state["lifecycle"] == ("RECOVERING", 2)          # quiescence reopens the base, not the scope

    before = await w.snapshot()
    assert json.loads(await w.run(writer, FINISH, json.dumps(snapshot), reference, *serving, **KW)) == done
    assert await w.snapshot() == before


async def test_finish_refuses_while_an_accepted_call_is_unresolved(world):  # noqa: F811
    w = world
    v = await _ready(w, CELL, admit=True)
    snapshot = await _close(w, v["serving"], uuid.uuid4())
    reference = await _register_ack(w, snapshot, call_ids=snapshot["call_ids"])
    await w.refused("BARRIER_CONFLICT", "unresolved call", pw_login(CELL), FINISH, json.dumps(snapshot), reference,
                    *v["serving"], **KW)
    state = await _state(w)
    assert state["slot"][0] is True and state["barriers"][0]["progress"] == "CLOSED_WITH_HOLD"


# ================================================================ migration 042 itself
async def test_042_refuses_an_altered_body_keeps_attributes_and_reapplies_as_a_no_op(monkeypatch):
    names = ("private_writer_close_and_advance_v1", "private_writer_finish_barrier_v1")
    attributes = ("SELECT p.proname, p.proowner::regrole::text, p.prosecdef, p.proconfig::text, p.proacl::text "
                  "FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='change_ledger' "
                  "AND p.proname=ANY($1::text[]) ORDER BY 1")
    functions = ("SELECT string_agg(p.oid::regprocedure::text||p.prosrc||coalesce(p.proacl::text,''), E'\\n' "
                 "ORDER BY p.oid::regprocedure::text) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
                 "WHERE n.nspname='change_ledger'")
    records = ("SELECT coalesce(string_agg(to_jsonb(m)::text, ',' ORDER BY m.version),'') "
               "FROM living.schema_migrations m")
    recorded = "SELECT count(*) FROM living.schema_migrations WHERE version='042'"
    raw = next(MIGRATIONS.glob("042_*.sql")).read_bytes()
    checksum = "SELECT set_config('living.migration_checksum',$1,false)"
    async with owned_database(monkeypatch) as db:
        conn = db.conn
        await migrate(conn, 41)
        for name in names:
            definition = await conn.fetchval(
                "SELECT pg_get_functiondef(p.oid) FROM pg_proc p WHERE p.pronamespace='change_ledger'::regnamespace "
                "AND p.proname=$1", name)
            altered = definition.replace("BEGIN", "BEGIN\n -- altered by the test\n", 1)
            assert altered != definition
            await conn.execute(altered)
            tampered = await conn.fetchval(functions)
            await conn.execute(checksum, hashlib.sha256(raw).hexdigest())
            with pytest.raises(asyncpg.RaiseError) as refusal:
                await conn.execute(raw.decode("utf-8"))
            await conn.execute("ROLLBACK")
            assert str(refusal.value) == f"BARRIER_FUNCTION_UNEXPECTED: {name}"
            assert await conn.fetchval(functions) == tampered and await conn.fetchval(recorded) == 0
            await conn.execute(definition)
        before = [tuple(r) for r in await conn.fetch(attributes, list(names))]
        await conn.execute(checksum, hashlib.sha256(raw).hexdigest())
        await conn.execute(raw.decode("utf-8"))
        assert await conn.fetchval(recorded) == 1
        after = [tuple(r) for r in await conn.fetch(attributes, list(names))]
        print(f"\nS13 042 attributes: {after}")
        assert len(before) == 2 and after == before
        assert all(row[2] is True and "search_path=pg_catalog" in row[3] for row in after)
        applied, ledger = await conn.fetchval(functions), await conn.fetchval(records)
        await conn.execute(checksum, hashlib.sha256(raw).hexdigest())
        await conn.execute(raw.decode("utf-8"))
        assert await conn.fetchval(functions) == applied and await conn.fetchval(records) == ledger
