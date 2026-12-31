"""Migration 040: the recovery-guarded lifecycle entries of 032-035 on the full chain, real PostgreSQL.

Contract: release_hold, retry_verify, release_claim and cancel_permit are reachable only through their guarded
entry; the guard refuses a transaction that is not clean (MUTATION_TRANSACTION_INVALID) and a scope whose
lifecycle is RECOVERING (LIFECYCLE_NOT_READY); the implementation behind it stays closed to every role but its
owner. Calls under test run on LOGIN connections of runtime roles; the superuser only arranges and reads.

Where the expected codes come from:
  MUTATION_TRANSACTION_INVALID  S13_POSTGRES_ADMISSION_SCHEMA_DESIGN_2026-10-22.md:137 (isolation, prior locks or
                                XID), S13_SCOPE_FENCE_IMPLEMENTATION_DESIGN_2026-10-22.md:239 (locks),
                                CHANGE_RECORD_192.md:15 (stronger relation lock outside change_ledger)
  LIFECYCLE_NOT_READY           CHANGE_RECORD_286.md:40; S13_SCOPE_FENCE_IMPLEMENTATION_DESIGN:375 (missing,
                                NOT_READY or RECOVERING refuses)
  42501 / NOT_ENTITLED          S13_POSTGRES_ADMISSION_SCHEMA_DESIGN_2026-10-22.md:137
  who may call                  S12_INTERFACE_CONTRACT_DRAFT_2026-10-12.md operations table (release_hold:
                                operator; release_claim: sweep or requester). cancel_permit is not in that table:
                                "worker or operator" is taken from sql_ledger.py:76, which is not a contract.
  hold release conditions       S12_INTERFACE_CONTRACT_DRAFT, section 4 (R-01) and the operations table
  cancel after dispatch         S12_INTERFACE_CONTRACT_DRAFT T6c: exactly one of cancel and dispatch succeeds
  RECOVERY_GUARD_*              the text of migration 040 itself

retry_verify has no runtime entry at all (asserted below), so its success path is NOT proven here: the only
behavioral check is that a superuser call reaches the implementation's own state check.
"""
import asyncio
import hashlib
import json
import re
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
    L,
    _approved,
    _as,
    _m039_admission_identity,
    actor,
    call,
    grant_id,
    migrate,
    org_of,
    owned_database,
    payload_of,
    pw_login,
    row_call,
    signer,
    world,  # noqa: F401 - fixture
)

from business_ai_gateway.phase2.change import canonical_json
from business_ai_gateway.phase2.change_ledger._common import LedgerError, Scope
from business_ai_gateway.phase2.change_ledger.sql_ledger import _PRIVATE_WRITER_SPEC, SPEC, SqlChangeLedger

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
@pytest.mark.parametrize("caller", ["req", "wrk"])          # wrk is the sweep caller (S12 draft, operations table)
async def test_release_claim_frees_every_resource_once(world, caller):  # noqa: F811
    w = world
    cid, token, _gen = await _claimed(w)
    req = actor(caller, SCOPE)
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
    with pytest.raises(LedgerError) as refusal:
        await adapter.retry_verify(Scope(*SCOPE), uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    assert refusal.value.code == "NOT_ENTITLED", refusal.value.code           # permission denied, 42501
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


# label -> (transaction options, statement run before the entry)
DIRTY = {"xact advisory lock": ({}, "SELECT pg_advisory_xact_lock(1)"),
         "session advisory lock": ({}, "SELECT pg_advisory_lock(2)"),
         "assigned transaction id": ({}, "SELECT pg_current_xact_id()"),
         "serializable isolation": ({"isolation": "serializable"}, None),
         "repeatable read isolation": ({"isolation": "repeatable_read"}, None),
         "read-only transaction": ({"readonly": True}, None),
         "stronger table lock": ({}, "LOCK TABLE public.s19_probe IN SHARE MODE")}
SET_STATE = "UPDATE change_ledger.lifecycle_fences SET state=$3 WHERE tenant_id=$1 AND company_id=$2"


async def _probe_table(w, login=None):
    await w.admin.execute("CREATE TABLE public.s19_probe(x int)")
    if login:
        await w.admin.execute(f"GRANT UPDATE ON public.s19_probe TO {login}")


async def _lifecycle_refusals(w, refuse):
    """RECOVERING, NOT_READY and a missing row; the row is restored afterwards."""
    for state in ("RECOVERING", "NOT_READY"):
        await w.admin.execute(SET_STATE, *SCOPE, state)
        await refuse(state)
    row = await w.admin.fetchval(
        "SELECT to_jsonb(f) FROM change_ledger.lifecycle_fences f WHERE tenant_id=$1 AND company_id=$2", *SCOPE)
    await w.admin.execute("DELETE FROM change_ledger.lifecycle_fences WHERE tenant_id=$1 AND company_id=$2", *SCOPE)
    await refuse("missing row")
    await w.admin.execute("INSERT INTO change_ledger.lifecycle_fences SELECT * FROM "
                          "jsonb_populate_record(NULL::change_ledger.lifecycle_fences,$1::jsonb)", row)
    await w.admin.execute(SET_STATE, *SCOPE, "READY")


@pytest.mark.parametrize("name", ["release_claim", "cancel_permit", "release_hold"])
async def test_entry_refuses_dirty_transaction_and_recovering_scope_then_succeeds(world, name):  # noqa: F811
    w = world
    login, sql, args, expected = await _entry(w, name)
    await _probe_table(w, login)
    conn = w.conns[login]
    before = await w.snapshot()
    for label, (options, dirty) in DIRTY.items():
        with pytest.raises(asyncpg.PostgresError) as refusal:
            async with conn.transaction(**options):
                await conn.fetchval("SELECT change_ledger.set_scope($1,$2)", *SCOPE)
                if dirty:
                    await conn.execute(dirty)
                await conn.fetchval(sql, *SCOPE, *args)
        await conn.execute("SELECT pg_advisory_unlock_all()")
        assert str(refusal.value) == "MUTATION_TRANSACTION_INVALID", (label, str(refusal.value))
        assert await w.snapshot() == before, label

    async def refuse(label):
        await w.refused("LIFECYCLE_NOT_READY", f"{name} {label}", login, sql, *SCOPE, *args, scope=SCOPE)

    await _lifecycle_refusals(w, refuse)
    got = await w.run(login, sql, *SCOPE, *args, scope=SCOPE)       # positive twin on the same state
    assert got == expected if expected is not None else got is not None


async def test_retry_verify_wrapper_still_refuses_dirty_and_recovering(world):  # noqa: F811
    w = world
    cid = await _approved(w, CELL)
    args = (*SCOPE, cid, None, None, None)
    admin = w.admin
    await _probe_table(w)

    async def refused(code, label, options, dirty):
        with pytest.raises(asyncpg.PostgresError) as refusal:
            async with admin.transaction(**options):
                await admin.fetchval("SELECT change_ledger.set_scope($1,$2)", *SCOPE)
                if dirty:
                    await admin.execute(dirty)
                await admin.fetchval(call("retry_verify_v1", 4), *args)
        await admin.execute("SELECT pg_advisory_unlock_all()")
        assert str(refusal.value) == code, (label, str(refusal.value))

    for label, (options, dirty) in DIRTY.items():
        await refused("MUTATION_TRANSACTION_INVALID", label, options, dirty)
    await _lifecycle_refusals(w, lambda label: refused("LIFECYCLE_NOT_READY", label, {}, None))


# ================================================================ wrong caller, same company
@pytest.mark.parametrize("name", ["release_hold", "cancel_permit", "release_claim"])
async def test_wrong_caller_is_refused_and_changes_nothing(world, name):  # noqa: F811
    w = world
    _login, sql, args, _expected = await _entry(w, name)
    before = await w.snapshot()
    if name == "release_claim":          # another requester of the same company
        other = "s19_req_second"
        password = secrets.token_hex(16)
        await w.admin.execute(f"CREATE ROLE {other} LOGIN PASSWORD '{password}'")
        await w.admin.execute(f"GRANT requester_role TO {other}")
        await w.admin.execute("SELECT change_ledger.add_role_scope($1,$2,$3)", other, *SCOPE)
        await w.admin.execute(
            "INSERT INTO change_ledger.principals(tenant_id,company_id,principal,person_id,capabilities) "
            "VALUES($1,$2,$3,'person-second',ARRAY['requester'])", *SCOPE, other)
        w.conns[other] = await asyncpg.connect(w.db.dsn, user=other, password=password, database=w.db.name)
        before = await w.snapshot()
        await w.refused("NOT_ENTITLED", "release_claim by another requester", other, sql, *SCOPE, *args, scope=SCOPE)
    else:                                # the requester has no EXECUTE on an operator or worker entry
        with pytest.raises(asyncpg.InsufficientPrivilegeError) as refusal:
            await w.run(actor("req", SCOPE), sql, *SCOPE, *args, scope=SCOPE)
        assert (refusal.value.sqlstate, str(refusal.value)) == ("42501", f"permission denied for function {name}")
    assert await w.snapshot() == before


# ================================================================ who may execute the repaired entries
# 004_change_ledger.sql grants: release_claim to requester_role (:1422) and worker_role (:1448); release_hold to
# operator_role (:1430); cancel_permit to worker_role (:1449) and operator_role (:1452). 027 replaces the bodies
# with CREATE OR REPLACE, which keeps those grants.
GRANTED = {"release_claim": ("text,text,uuid", {"requester_role", "worker_role"}),
           "release_hold": ("text,text,uuid,jsonb", {"operator_role"}),
           "cancel_permit": ("text,text,uuid,bigint", {"worker_role", "operator_role"})}
ADAPTER_ROLE = {"requester": "requester_role", "worker": "worker_role", "operator": "operator_role"}


async def test_exactly_the_migrated_roles_may_execute_each_repaired_entry(world):  # noqa: F811
    w = world
    for name, (args, roles) in GRANTED.items():
        signature = f"change_ledger.{name}({args})"
        grantees = {r[0] for r in await w.admin.fetch(
            "SELECT CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END FROM pg_proc p "
            "CROSS JOIN LATERAL aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a "
            "WHERE p.oid=$1::regprocedure AND a.privilege_type='EXECUTE' AND a.grantee<>p.proowner", signature)}
        assert grantees == roles, (name, grantees)
        effective = {role for role in (*RUNTIME_ROLES, "public") if await w.admin.fetchval(
            "SELECT has_function_privilege($1,$2,'EXECUTE')", role, signature)}
        assert effective == roles, (name, effective)
        for key, spec in ((name, SPEC[name]), (name + "_s13", _PRIVATE_WRITER_SPEC[name + "_s13"])):
            assert {ADAPTER_ROLE[c] for c in spec.classes} == roles, key


# ================================================================ cancel against dispatch admission
@pytest.mark.parametrize("first", ["cancel", "admit"])
async def test_cancel_permit_and_dispatch_admission_race_has_exactly_one_winner(world, first):  # noqa: F811
    """S12 draft T6c: exactly one of the cancel and the dispatch succeeds. Both calls are in flight together: the
    superuser holds the change record row, the first call is started and seen blocked, then the second."""
    w = world
    cid, _token, gen = await _permitted(w)
    await _as(w, SCOPE, actor("wri", SCOPE), "verify_dispatch_payload", cid, gen,
              canonical_json(payload_of(org_of(CELL))))
    writer, canceller, instance = pw_login(CELL), actor("wrk", SCOPE), str(uuid.uuid4())
    role = "business_ai_private_writer"
    state = json.loads(await w.run(
        writer, "SELECT to_jsonb(change_ledger.private_writer_startup_recovery_state_v1($1))", instance,
        scope=SCOPE, forged=SCOPE, set_role=role))
    call_id = await w.admin.fetchval("SELECT call_id FROM change_ledger.dispatch_permits WHERE change_id=$1", cid)
    identity = await _m039_admission_identity(L(w.db), cid, call_id)
    identity["change_id"], identity["call_id"] = str(identity["change_id"]), str(identity["call_id"])

    async def cancel():
        return await w.run(canceller, call("cancel_permit", 2), *SCOPE, cid, gen, scope=SCOPE)

    async def admit():
        return json.loads(await w.run(
            writer, "SELECT to_jsonb(change_ledger.private_writer_admit_v1("
            "jsonb_populate_record(NULL::change_ledger.private_writer_identity_v1,$1::jsonb),$2::text,$3::bigint))",
            json.dumps(identity), instance, int(state["service_epoch"]), scope=SCOPE, forged=SCOPE, set_role=role))

    order = [("cancel", cancel), ("admit", admit)] if first == "cancel" else [("admit", admit), ("cancel", cancel)]
    watcher = await w.db.connect()
    tasks = {}
    try:
        gate = w.admin.transaction()
        await gate.start()
        await w.admin.execute("SELECT 1 FROM change_ledger.records WHERE change_id=$1 FOR UPDATE", cid)
        for count, (label, function) in enumerate(order, start=1):
            tasks[label] = asyncio.create_task(function())
            for _ in range(600):
                blocked = await watcher.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname=$1 AND usename=ANY($2::text[]) "
                    "AND wait_event_type='Lock'", w.db.name, [writer, canceller])
                if blocked == count:
                    break
                await asyncio.sleep(0.05)
            assert blocked == count, (label, blocked)
        await gate.commit()
        results = dict(zip(tasks, await asyncio.wait_for(
            asyncio.gather(*tasks.values(), return_exceptions=True), 60)))
    finally:
        await watcher.close()
    cancelled = results["cancel"] is True
    admitted = isinstance(results["admit"], dict) and results["admit"]["newly_admitted"] is True
    print(f"\nS13 040 race first={first}: cancel={results['cancel']!r} admitted={admitted}")
    assert cancelled != admitted, results
    attempts = await w.admin.fetchval("SELECT count(*) FROM change_ledger.dispatch_attempts")
    if cancelled:
        assert attempts == 0 and await _events(w, "DISPATCHED") == []
        assert await _record(w, cid) == ("APPROVED", "NOT_STARTED", "CANCELLED_UNDISPATCHED")
        assert await _resources(w, cid) == FREED
    else:
        assert results["cancel"] is False or isinstance(results["cancel"], asyncpg.PostgresError), results
        assert attempts == 1 and await _events(w, "PERMIT_CANCELLED") == []
        assert await _record(w, cid) == ("CLAIMED", "APPLYING", "DISPATCHED")
        assert await _resources(w, cid) == HELD


# ================================================================ state guards that must survive 040
async def _dispatched(w):
    cid, token, gen = await _permitted(w)
    await _as(w, SCOPE, actor("wri", SCOPE), "verify_dispatch_payload", cid, gen,
              canonical_json(payload_of(org_of(CELL))))
    writer, instance = pw_login(CELL), str(uuid.uuid4())
    role = {"scope": SCOPE, "forged": SCOPE, "set_role": "business_ai_private_writer"}
    state = json.loads(await w.run(
        writer, "SELECT to_jsonb(change_ledger.private_writer_startup_recovery_state_v1($1))", instance, **role))
    call_id = await w.admin.fetchval("SELECT call_id FROM change_ledger.dispatch_permits WHERE change_id=$1", cid)
    identity = await _m039_admission_identity(L(w.db), cid, call_id)
    identity["change_id"], identity["call_id"] = str(identity["change_id"]), str(identity["call_id"])
    decision = json.loads(await w.run(
        writer, "SELECT to_jsonb(change_ledger.private_writer_admit_v1("
        "jsonb_populate_record(NULL::change_ledger.private_writer_identity_v1,$1::jsonb),$2::text,$3::bigint))",
        json.dumps(identity), instance, int(state["service_epoch"]), **role))
    assert decision["newly_admitted"] is True, decision
    return cid, token, gen


async def test_cancel_permit_after_dispatch_cancels_nothing(world):  # noqa: F811
    w = world
    cid, _token, gen = await _dispatched(w)
    before = await w.snapshot()
    for kind in ("wrk", "ops"):
        assert await _as(w, SCOPE, actor(kind, SCOPE), "cancel_permit", cid, gen) is False
        assert await w.snapshot() == before
    assert await _record(w, cid) == ("CLAIMED", "APPLYING", "DISPATCHED")
    assert await _resources(w, cid) == HELD


async def test_release_claim_after_apply_began_releases_nothing(world):  # noqa: F811
    """T5x is from CLAIMED only. The function reports the token state instead of raising (027 release_claim_v1:
    'IF tok.state<>ISSUED THEN RETURN tok.state'); no contract document gives that return value."""
    w = world
    cid, token, _gen = await _permitted(w)
    before = await w.snapshot()
    assert await _as(w, SCOPE, actor("req", SCOPE), "release_claim", token) == "CONSUMED"
    assert await w.snapshot() == before
    assert await _resources(w, cid) == HELD


async def test_release_hold_needs_its_checkpoint_or_completion_proof(world):  # noqa: F811
    w = world
    ops, wrk = actor("ops", SCOPE), actor("wrk", SCOPE)
    accepted = json.dumps({"store_accepted": True})
    hold_of = "SELECT hold_id FROM change_ledger.holds WHERE cause=$1 AND released_at IS NULL"
    release = call("release_hold", 2)

    async def refused(code, label, hold, evidence):
        await w.refused(code, label, ops, release, *SCOPE, hold, evidence, scope=SCOPE)

    await _approved(w, CELL)                               # the ledger needs a head before it can be retained
    await _checkpoint(w)                                   # a checkpoint OLDER than the hold must not count
    await _as(w, SCOPE, wrk, "declare_anchor_gap", FP[CELL], json.dumps({"source": "guard"}))
    gap = await w.admin.fetchval(hold_of, "ANCHOR_GAP")
    await refused("COMPLETION_PROOF_MISSING", "anchor gap without evidence", gap, None)
    await refused("CHECKPOINT_UNAVAILABLE", "anchor gap, store not accepted", gap, json.dumps({}))
    await refused("CHECKPOINT_UNAVAILABLE", "anchor gap, no checkpoint since the hold", gap, accepted)

    await _as(w, SCOPE, wrk, "declare_unclean_restart", FP[SIBLING], json.dumps({"source": "guard"}))
    unclean = await w.admin.fetchval(hold_of, "RLC_UNCLEAN")
    await refused("COMPLETION_PROOF_MISSING", "unclean restart without resume proof", unclean, accepted)

    ownership = uuid.uuid4()             # arranged directly: no runtime call opens this cause without a dispatch
    await w.admin.execute("INSERT INTO change_ledger.holds(hold_id,tenant_id,company_id,base_fingerprint,cause) "
                          "VALUES($1,$2,$3,$4,'CALL_OWNERSHIP')", ownership, *SCOPE, FP[CELL])
    await refused("COMPLETION_PROOF_MISSING", "call ownership", ownership, accepted)

    await _checkpoint(w)                                   # positive twin for the checkpoint condition
    assert await _as(w, SCOPE, ops, "release_hold", gap, accepted) is not None


# ================================================================ migration 040 refuses what it did not expect
async def test_040_refuses_altered_bodies_and_exposed_implementations_without_any_change(monkeypatch):
    entries = {"release_hold": "text,text,uuid,jsonb", "retry_verify": "text,text,uuid,uuid,uuid,uuid",
               "release_claim": "text,text,uuid", "cancel_permit": "text,text,uuid,bigint"}
    functions = ("SELECT string_agg(p.oid::regprocedure::text||p.prosrc||coalesce(p.proacl::text,'')||p.proowner::text,"
                 " E'\\n' ORDER BY p.oid::regprocedure::text) FROM pg_proc p JOIN pg_namespace n "
                 "ON n.oid=p.pronamespace WHERE n.nspname='change_ledger'")
    recorded = "SELECT count(*) FROM living.schema_migrations WHERE version='040'"
    raw = next(MIGRATIONS.glob("040_*.sql")).read_bytes()
    async with owned_database(monkeypatch) as db:
        conn = db.conn
        await migrate(conn, 39)
        await conn.execute("SELECT set_config('living.migration_checksum',$1,false)",
                           hashlib.sha256(raw).hexdigest())
        clean = await conn.fetchval(functions)

        async def refused(error, tamper, restore):
            await conn.execute(tamper)
            tampered = await conn.fetchval(functions)
            assert tampered != clean, tamper[:80]
            with pytest.raises(asyncpg.RaiseError) as refusal:
                await conn.execute(raw.decode("utf-8"))
            await conn.execute("ROLLBACK")                  # the file opens its own transaction
            assert str(refusal.value) == error
            assert await conn.fetchval(functions) == tampered, error
            assert await conn.fetchval(recorded) == 0, error
            await conn.execute(restore)

        # cancel_permit is the LAST entry of 040, so its refusal must also roll back the three edits before it
        for name, args in entries.items():
            for suffix, code in (("_pre_recovery_guard_v1", "RECOVERY_GUARD_IMPLEMENTATION_UNEXPECTED"),
                                 ("_v1", "RECOVERY_GUARD_WRAPPER_UNEXPECTED")):
                definition = await conn.fetchval(
                    "SELECT pg_get_functiondef($1::regprocedure)", f"change_ledger.{name}{suffix}({args})")
                altered, edits = re.subn(r"\bBEGIN\b", "BEGIN\n -- altered by the test\n", definition, count=1)
                assert edits == 1, (name, suffix)
                await refused(f"{code}: {name}", altered, definition)
            inner = f"change_ledger.{name}_pre_recovery_guard_v1({args})"
            await refused(f"RECOVERY_GUARD_IMPLEMENTATION_EXPOSED: {name}",
                          f"GRANT EXECUTE ON FUNCTION {inner} TO operator_role",
                          f"REVOKE EXECUTE ON FUNCTION {inner} FROM operator_role")
        for name, args in entries.items():
            for suffix in ("_pre_recovery_guard_v1", "_v1"):
                gone = f"change_ledger.{name}{suffix}"
                await refused(f"RECOVERY_GUARD_FUNCTION_MISSING: {name}",
                              f"ALTER FUNCTION {gone}({args}) RENAME TO s19_hidden",
                              f"ALTER FUNCTION change_ledger.s19_hidden({args}) RENAME TO {name}{suffix}")
        # positive control: with every tamper undone the same file applies and is recorded
        await conn.execute(raw.decode("utf-8"))
        assert await conn.fetchval(recorded) == 1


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
