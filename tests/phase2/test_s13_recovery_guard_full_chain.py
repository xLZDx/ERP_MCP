"""Migration 040: the recovery-guarded lifecycle entries of 032-035 on the full chain, real PostgreSQL.

Contract: release_hold, retry_verify, release_claim and cancel_permit are reachable only through their guarded
entry; the guard refuses a transaction that is not clean (MUTATION_TRANSACTION_INVALID) and a scope whose
lifecycle is RECOVERING (LIFECYCLE_NOT_READY); the implementation behind it stays closed to every role but its
owner. Calls under test run on LOGIN connections of runtime roles; the superuser only arranges and reads.

retry_verify has no runtime entry at all (asserted below), so its success path is NOT proven here: the only
behavioral check is that a superuser call reaches the implementation's own state check.
"""
import asyncio
import hashlib
import json
import secrets
import uuid
from datetime import UTC, datetime

import asyncpg
import pytest
from _ed25519_fixtures import sign_hex
from _pg_harness import MIGRATIONS
from test_s19_boundary_scope_sql import (
    CELLS,
    FP,
    KEY_VERSION,
    M039_WRITER_HOST,
    _approved,
    _as,
    actor,
    call,
    grant_id,
    row_call,
    signer,
    world,  # noqa: F401 - fixture
)

from business_ai_gateway.phase2.change_ledger._common import Scope
from business_ai_gateway.phase2.change_ledger.sql_ledger import SqlChangeLedger

pytestmark = pytest.mark.integration

CELL, SIBLING = CELLS[0], CELLS[1]
SCOPE = CELL[:2]
RUNTIME_ROLES = ("requester_role", "approver_role", "operator_role", "writer_role", "worker_role",
                 "auditor_role", "checkpoint_role", "business_ai_private_writer", "private_writer_evidence_ingest")


async def _claimed(w):
    cid = await _approved(w, CELL)
    req = actor("req", SCOPE)
    token = json.loads(await _as(w, SCOPE, req, "claim", cid, None, grant_id(SCOPE), 1, False, False, row=True))
    return cid, uuid.UUID(token["token_id"]), int(token["generation"])


async def _checkpoint(w):
    chk, kid = actor("chk", SCOPE), signer(CELL)
    head = json.loads(await _as(w, SCOPE, chk, "ledger_head"))
    at = datetime.now(UTC)
    payload = await w.admin.fetchval("SELECT change_ledger.checkpoint_payload($1,$2,$3,$4,$5,$6,'REAL','sink-1')",
                                     *SCOPE, head["seq"], head["head_hash"], at, kid)
    await _as(w, SCOPE, chk, "record_checkpoint", head["seq"], head["head_hash"], "REAL", "sink-1", kid,
              sign_hex(kid, payload), at, True)


async def _permitted(w):
    cid, token, gen = await _claimed(w)
    req, wrk, kid = actor("req", SCOPE), actor("wrk", SCOPE), signer(CELL)
    await _as(w, SCOPE, actor("wri", SCOPE), "observe_target", token, FP[CELL], "CLONE")
    call_id = uuid.uuid4()
    await _as(w, SCOPE, req, "change_ledger_begin_apply_v1", token, call_id, M039_WRITER_HOST, "sess-1", row=True)
    intent = json.loads(await _as(w, SCOPE, wrk, "private_writer_dispatch_intent_for_call_v1", call_id, row=True))
    await _checkpoint(w)
    cp = await w.admin.fetchval("SELECT max(seq) FROM change_ledger.checkpoints")
    digest = hashlib.sha256(f"{cid}:{gen}:{cp}".encode()).hexdigest()
    await _as(w, SCOPE, wrk, "private_writer_issue_permit_v1", cid, gen, uuid.UUID(intent["dispatch_intent_id"]),
              uuid.uuid4(), kid, KEY_VERSION, sign_hex(kid, "change-ledger-permit|v1|" + digest), row=True)
    return cid, token, gen


async def _held(w):
    """An ANCHOR_GAP hold on the cell's base plus a retained checkpoint written after it was opened."""
    await _as(w, SCOPE, actor("wrk", SCOPE), "declare_anchor_gap", FP[CELL], json.dumps({"source": "s13-040"}))
    await _checkpoint(w)
    return await w.admin.fetchval("SELECT hold_id FROM change_ledger.holds WHERE released_at IS NULL "
                                  "AND base_fingerprint=$1", FP[CELL])


async def _events(w, kind):
    rows = await w.admin.fetch("SELECT payload FROM change_ledger.events WHERE event_type=$1 ORDER BY seq", kind)
    return [json.loads(r["payload"]) for r in rows]


async def _resources(w, cid):
    return dict(await w.admin.fetchrow(
        "SELECT (SELECT count(*) FROM change_ledger.target_locks WHERE owner_change_id=$1) AS target_locks,"
        "(SELECT count(*) FROM change_ledger.key_locks WHERE owner_change_id=$1) AS key_locks,"
        "(SELECT count(*) FROM change_ledger.writer_leases WHERE owner_change_id=$1) AS leases,"
        "(SELECT state FROM change_ledger.reservations WHERE change_id=$1) AS reservation", cid))


async def _record(w, cid):
    return tuple(await w.admin.fetchrow(
        "SELECT authorization_state,execution_state,dispatch_state FROM change_ledger.records WHERE change_id=$1",
        cid))


HELD = {"target_locks": 1, "key_locks": 1, "leases": 1, "reservation": "RESERVED"}
FREED = {"target_locks": 0, "key_locks": 0, "leases": 0, "reservation": "RELEASED"}


# ================================================================ success paths
async def test_release_claim_frees_every_resource_once(world):  # noqa: F811
    w = world
    cid, token, _gen = await _claimed(w)
    req = actor("req", SCOPE)
    assert await _resources(w, cid) == HELD
    assert await _as(w, SCOPE, req, "release_claim", token) == "SUPERSEDED"
    assert await _resources(w, cid) == FREED
    assert await _record(w, cid) == ("APPROVED", "NOT_STARTED", "NOT_PERMITTED")
    assert await w.admin.fetchval("SELECT state FROM change_ledger.claim_tokens WHERE token_id=$1", token) \
        == "SUPERSEDED"
    assert len(await _events(w, "CLAIM_RELEASED")) == 1
    before = await w.snapshot()
    assert await _as(w, SCOPE, req, "release_claim", token) == "SUPERSEDED"
    assert await w.snapshot() == before


@pytest.mark.parametrize("kind", ["wrk", "ops"])
async def test_cancel_permit_cancels_an_undispatched_permit_once(world, kind):  # noqa: F811
    w = world
    cid, token, gen = await _permitted(w)
    login = actor(kind, SCOPE)
    assert await _resources(w, cid) == HELD
    assert await _as(w, SCOPE, login, "cancel_permit", cid, gen) is True
    assert await _resources(w, cid) == FREED
    assert await _record(w, cid) == ("APPROVED", "NOT_STARTED", "CANCELLED_UNDISPATCHED")
    assert await w.admin.fetchval("SELECT state FROM change_ledger.dispatch_permits WHERE change_id=$1", cid) \
        == "CANCELLED_UNDISPATCHED"
    assert await w.admin.fetchval("SELECT state FROM change_ledger.claim_tokens WHERE token_id=$1", token) \
        == "SUPERSEDED"
    assert await _events(w, "PERMIT_CANCELLED") == [{"generation": gen}]
    assert await _events(w, "DISPATCHED") == []
    before = await w.snapshot()
    assert await _as(w, SCOPE, login, "cancel_permit", cid, gen) is False
    assert await w.snapshot() == before


async def test_release_hold_releases_one_hold_and_the_base_admits_again(world):  # noqa: F811
    w = world
    cid = await _approved(w, CELL)
    hold = await _held(w)
    await _as(w, SCOPE, actor("wrk", SCOPE), "declare_anchor_gap", FP[SIBLING], json.dumps({"source": "other"}))
    req, ops = actor("req", SCOPE), actor("ops", SCOPE)
    claim = (row_call("claim", 6), *SCOPE, cid, None, grant_id(SCOPE), 1, False, False)
    await w.refused("BASE_HOLD", "claim while held", req, *claim, scope=SCOPE)

    released = await _as(w, SCOPE, ops, "release_hold", hold, json.dumps({"store_accepted": True}))
    row = await w.admin.fetchrow("SELECT released_at,release_evidence FROM change_ledger.holds WHERE hold_id=$1", hold)
    assert released is not None and row["released_at"] == released
    assert json.loads(row["release_evidence"]) == {"store_accepted": True}
    assert await _events(w, "HOLD_RELEASED") == [
        {"hold_id": str(hold), "cause": "ANCHOR_GAP", "two_person": False}]
    assert await w.admin.fetchval("SELECT count(*) FROM change_ledger.holds WHERE base_fingerprint=$1 "
                                  "AND released_at IS NULL", FP[SIBLING]) == 1
    before = await w.snapshot()
    assert await _as(w, SCOPE, ops, "release_hold", hold, json.dumps({"store_accepted": True})) == released
    assert await w.snapshot() == before
    assert json.loads(await _as(w, SCOPE, req, "claim", cid, None, grant_id(SCOPE), 1, False, False,
                                row=True))["generation"] == 1


# ================================================================ retry_verify has no runtime entry
async def test_no_runtime_role_can_reach_retry_verify(world):  # noqa: F811
    w = world
    signature = "(text,text,uuid,uuid,uuid,uuid)"
    for name in ("retry_verify", "retry_verify_v1", "retry_verify_pre_recovery_guard_v1"):
        for role in (*RUNTIME_ROLES, "public"):
            assert await w.admin.fetchval("SELECT has_function_privilege($1,$2,'EXECUTE')", role,
                                          f"change_ledger.{name}{signature}") is False, (role, name)
    # no other definer function reaches it: the only body that calls any of the three is the guard wrapper
    callers = [r[0] for r in await w.admin.fetch(
        "SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='change_ledger' "
        "AND p.prosrc ~ 'change_ledger\\.retry_verify(_v1|_pre_recovery_guard_v1)?\\s*\\(' ORDER BY 1")]
    assert callers == ["retry_verify_v1"], callers
    # the Python adapter's S13 route (retry_verify_s13 -> retry_verify_v1) therefore cannot succeed
    wrk = actor("wrk", SCOPE)
    adapter = SqlChangeLedger(w.conns[wrk], actors={"worker": wrk}, private_writer_schema_enabled=True)
    with pytest.raises(Exception) as refusal:
        await adapter.retry_verify(Scope(*SCOPE), uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    print(f"\nS13 040 retry_verify adapter refusal: {type(refusal.value).__name__}: {refusal.value}")
    for conn_call in ("retry_verify_v1", "retry_verify"):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await _as(w, SCOPE, wrk, conn_call, uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4())


async def test_retry_verify_superuser_probe_reaches_the_state_check(world):  # noqa: F811
    """Not a runtime path: shows only that the guarded body is no longer stopped by the repeated assertion."""
    w = world
    cid = await _approved(w, CELL)
    async with w.admin.transaction():
        await w.admin.execute("SAVEPOINT probe")
        await w.admin.fetchval("SELECT change_ledger.set_scope($1,$2)", *SCOPE)
        with pytest.raises(asyncpg.PostgresError, match="FORBIDDEN_TRANSITION"):
            await w.admin.fetchval(call("retry_verify_v1", 4), *SCOPE, cid, None, None, None)
        await w.admin.execute("ROLLBACK TO SAVEPOINT probe")


# ================================================================ what must stay closed
async def test_no_role_can_execute_a_pre_recovery_guard_implementation(world):  # noqa: F811
    w = world
    inner = await w.admin.fetch(
        "SELECT p.oid, p.proname, p.pronargs FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
        "WHERE n.nspname='change_ledger' AND p.proname LIKE '%\\_pre\\_recovery\\_guard\\_v1' ORDER BY 2")
    assert {r["proname"] for r in inner} >= {
        f"{n}_pre_recovery_guard_v1" for n in ("cancel_permit", "release_claim", "release_hold", "retry_verify")}
    logins = [actor(k, SCOPE) for k in ("req", "apr", "wri", "wrk", "chk", "aud", "ops")]
    for row in inner:
        for role in (*RUNTIME_ROLES, *logins, "public"):
            assert await w.admin.fetchval("SELECT has_function_privilege($1,$2::oid,'EXECUTE')",
                                          role, row["oid"]) is False, (role, row["proname"])
        nulls = ",".join("NULL" for _ in range(row["pronargs"]))
        for login in logins:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await w.conns[login].fetchval(f"SELECT change_ledger.{row['proname']}({nulls})")


async def _entry(w, name):
    """A state in which the named call succeeds, and the call itself."""
    if name == "release_claim":
        _cid, token, _gen = await _claimed(w)
        return actor("req", SCOPE), call(name, 1), (token,), "SUPERSEDED"
    if name == "cancel_permit":
        cid, _token, gen = await _permitted(w)
        return actor("wrk", SCOPE), call(name, 2), (cid, gen), True
    hold = await _held(w)
    return actor("ops", SCOPE), call(name, 2), (hold, json.dumps({"store_accepted": True})), None


DIRTY = {"xact advisory lock": "SELECT pg_advisory_xact_lock(1)",
         "session advisory lock": "SELECT pg_advisory_lock(2)",
         "assigned transaction id": "SELECT pg_current_xact_id()"}


@pytest.mark.parametrize("name", ["release_claim", "cancel_permit", "release_hold"])
async def test_entry_refuses_dirty_transaction_and_recovering_scope_then_succeeds(world, name):  # noqa: F811
    w = world
    login, sql, args, expected = await _entry(w, name)
    conn = w.conns[login]
    before = await w.snapshot()
    for label, dirty in DIRTY.items():
        with pytest.raises(asyncpg.PostgresError) as refusal:
            async with conn.transaction():
                await conn.fetchval("SELECT change_ledger.set_scope($1,$2)", *SCOPE)
                await conn.fetchval(dirty)
                await conn.fetchval(sql, *SCOPE, *args)
        await conn.execute("SELECT pg_advisory_unlock_all()")
        assert str(refusal.value) == "MUTATION_TRANSACTION_INVALID", (label, str(refusal.value))
        assert await w.snapshot() == before, label
    state = "UPDATE change_ledger.lifecycle_fences SET state=$3 WHERE tenant_id=$1 AND company_id=$2"
    await w.admin.execute(state, *SCOPE, "RECOVERING")
    await w.refused("LIFECYCLE_NOT_READY", f"{name} while recovering", login, sql, *SCOPE, *args, scope=SCOPE)
    await w.admin.execute(state, *SCOPE, "READY")
    got = await w.run(login, sql, *SCOPE, *args, scope=SCOPE)       # positive twin on the same state
    assert got == expected if expected is not None else got is not None


async def test_retry_verify_wrapper_still_refuses_dirty_and_recovering(world):  # noqa: F811
    w = world
    cid = await _approved(w, CELL)
    args = (*SCOPE, cid, None, None, None)
    admin = w.admin

    async def refused(code, dirty=None):
        with pytest.raises(asyncpg.PostgresError) as refusal:
            async with admin.transaction():
                await admin.fetchval("SELECT change_ledger.set_scope($1,$2)", *SCOPE)
                if dirty:
                    await admin.fetchval(dirty)
                await admin.fetchval(call("retry_verify_v1", 4), *args)
        await admin.execute("SELECT pg_advisory_unlock_all()")
        assert str(refusal.value) == code

    for dirty in DIRTY.values():
        await refused("MUTATION_TRANSACTION_INVALID", dirty)
    state = "UPDATE change_ledger.lifecycle_fences SET state=$3 WHERE tenant_id=$1 AND company_id=$2"
    await admin.execute(state, *SCOPE, "RECOVERING")
    await refused("LIFECYCLE_NOT_READY")


# ================================================================ concurrency, rollback, reapplication
async def test_two_concurrent_releases_give_one_release_and_one_replay(world):  # noqa: F811
    w = world
    cid, token, _gen = await _claimed(w)
    req = actor("req", SCOPE)
    password = secrets.token_hex(16)
    await w.admin.execute(f"ALTER ROLE {req} PASSWORD '{password}'")
    conns = [await asyncpg.connect(w.db.dsn, user=req, password=password, database=w.db.name) for _ in range(2)]

    async def release(conn):
        async with conn.transaction():
            await conn.fetchval("SELECT change_ledger.set_scope($1,$2)", *SCOPE)
            return await conn.fetchval(call("release_claim", 1), *SCOPE, token)

    watcher = await w.db.connect()
    try:
        gate = w.admin.transaction()
        await gate.start()
        await w.admin.execute("SELECT 1 FROM change_ledger.records WHERE change_id=$1 FOR UPDATE", cid)
        tasks = [asyncio.create_task(release(conn)) for conn in conns]
        blocked = 0
        for _ in range(600):
            blocked = await watcher.fetchval(
                "SELECT count(*) FROM pg_stat_activity WHERE datname=$1 AND usename=$2 AND wait_event_type='Lock'",
                w.db.name, req)
            if blocked == 2:
                break
            await asyncio.sleep(0.05)
        await gate.commit()
        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 60)
    finally:
        await watcher.close()
        for conn in conns:
            conn.terminate()
    assert blocked == 2, (blocked, results)
    assert results == ["SUPERSEDED", "SUPERSEDED"], results
    assert len(await _events(w, "CLAIM_RELEASED")) == 1
    assert await _resources(w, cid) == FREED


async def test_a_rolled_back_release_changes_nothing(world):  # noqa: F811
    w = world
    cid, token, _gen = await _claimed(w)
    req = actor("req", SCOPE)
    before = await w.snapshot()
    assert await w.would_return(req, call("release_claim", 1), *SCOPE, token, scope=SCOPE) == "SUPERSEDED"
    assert await w.snapshot() == before
    assert await _resources(w, cid) == HELD
    assert await _as(w, SCOPE, req, "release_claim", token) == "SUPERSEDED"


async def test_applying_040_again_changes_nothing(world):  # noqa: F811
    w = world
    functions = ("SELECT string_agg(p.oid::regprocedure::text||pg_get_functiondef(p.oid)||coalesce(p.proacl::text,'')"
                 "||p.proowner::text, E'\\n' ORDER BY p.oid::regprocedure::text) FROM pg_proc p "
                 "JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='change_ledger' AND p.prokind='f'")
    path = next(MIGRATIONS.glob("040_*.sql"))
    raw = path.read_bytes()
    before_functions, before_rows = await w.admin.fetchval(functions), await w.snapshot()
    ledger = "SELECT coalesce(string_agg(to_jsonb(m)::text, E'\\n' ORDER BY to_jsonb(m)::text),'') FROM {}"
    table = await w.admin.fetchval(
        "SELECT format('%I.%I',table_schema,table_name) FROM information_schema.tables "
        "WHERE table_schema='living' AND table_name LIKE '%migration%'")
    before_migrations = await w.admin.fetchval(ledger.format(table + " m"))
    await w.admin.execute("SELECT set_config('living.migration_checksum',$1,false)", hashlib.sha256(raw).hexdigest())
    await w.admin.execute(raw.decode("utf-8"))
    assert await w.admin.fetchval(functions) == before_functions
    assert await w.snapshot() == before_rows
    assert await w.admin.fetchval(ledger.format(table + " m")) == before_migrations
