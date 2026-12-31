"""S19-03 ledger half of I11/E43 (success only with evidence) and I10/E15 (closed operation catalogue),
on the full migration chain.

Superuser arrangements (synthetic TEST keys only), stated so they are not read as runtime abilities:
- signer and verifier keys are inserted by the superuser;
- writer evidence goes through the real routine private_writer_register_evidence_v1 as
  SESSION AUTHORIZATION private_writer_evidence_ingest with a temporary GRANT EXECUTE (no runtime role has it).
  That routine does NOT verify signatures; signature verification of writer evidence is not proven here;
- "OWNER PATH" steps (complete -> APPLIED, verify_signed -> derive_verdict) run as superuser because no runtime
  role has EXECUTE on them. FIELD / MOVEMENT / VERSION records are recorded by the worker login through
  record_evidence, where the SQL does verify the Ed25519 signature.
"""
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import asyncpg
import pytest
import test_s19_boundary_scope_sql as scope_fixtures
from _ed25519_fixtures import pub_hex, sign_hex
from test_s13_recovery_barrier_full_chain import KW, _ready
from test_s19_boundary_scope_sql import (
    BUSINESS_KEY, CELLS, FP, KEY_VERSION, M039_WRITER_HOST, _approved, _as, actor, digest_of, grant_id,
    org_of, payload_of, pw_login, signer, world,  # noqa: F401
)

from business_ai_gateway.phase2.change import canonical_json, sha256_hex

pytestmark = pytest.mark.integration

KINDS = ("FIELD", "MOVEMENT", "VERSION")
RUNTIME_ROLES = ("requester_role", "approver_role", "operator_role", "writer_role", "worker_role", "auditor_role",
                 "checkpoint_role", "business_ai_private_writer", "private_writer_evidence_ingest")
IDENTITY = "pg_catalog.jsonb_populate_record(NULL::change_ledger.private_writer_identity_v1,$1::jsonb)"
MARK = f"SELECT change_ledger.private_writer_mark_invoking_v1({IDENTITY},$2::uuid,$3::text,$4::bigint)"
BEGIN_COM = f"SELECT change_ledger.private_writer_begin_com_entry_v1({IDENTITY},$2::uuid,$3::text,$4::bigint)"
VERIFIED = (f"SELECT change_ledger.private_writer_record_verified_success_v1({IDENTITY},$2::uuid,$3::text,"
            "$4::bigint,$5,$6,$7)")
REGISTER = "change_ledger.private_writer_register_evidence_v1(change_ledger.private_writer_evidence)"


async def _entered(w, cell):
    """Permitted, admitted, COM entry authorised: the call is in flight (APPLYING)."""
    v = await _ready(w, cell, admit=True)
    for sql in (MARK, BEGIN_COM):
        assert await w.run(pw_login(cell), sql, v["identity"], v["cas"], *v["serving"], **_kw(cell)) is not None
    return v


def _kw(cell):
    return {"scope": cell[:2], "forged": cell[:2], "set_role": KW["set_role"]}


async def _record(w, v):
    return tuple(await w.admin.fetchrow(
        "SELECT execution_state,verification_state FROM change_ledger.records WHERE change_id=$1", v["cid"]))


async def _halts(w, v):
    return await w.admin.fetchval(
        "SELECT count(*) FROM change_ledger.holds WHERE change_id=$1 AND cause='FAILED_VERIFY_HALT' "
        "AND released_at IS NULL", v["cid"])


# ============================================================ writer evidence (the runtime VERIFIED path)
async def _writer_keys(w, cell):
    service = await w.admin.fetchval(
        'SELECT writer_service_id FROM change_ledger.private_writer_service_bindings WHERE "session_user"=$1',
        pw_login(cell))
    for suffix, role in (("rcpt", "writer_receipt"), ("outc", "verification_worker")):
        kid = f"{signer(cell)}-{suffix}"
        if await w.admin.fetchval("SELECT EXISTS(SELECT 1 FROM change_ledger.private_writer_signer_key_versions "
                                  "WHERE key_id=$1)", kid):
            continue
        await w.admin.execute(
            "INSERT INTO change_ledger.private_writer_signer_key_versions(key_id,key_version,public_key,"
            "signer_role,service_id,host_id,valid_from,valid_until) "
            "VALUES($1,$2,$3,$4,$5,$6,'2000-01-01Z','2100-01-01Z') ON CONFLICT DO NOTHING",
            kid, KEY_VERSION, bytes.fromhex(pub_hex(kid)), role, service if suffix == "rcpt" else "svc-" + kid, M039_WRITER_HOST)
        await w.admin.execute(
            "INSERT INTO change_ledger.private_writer_signer_key_scopes(key_id,key_version,tenant_id,company_id,"
            "organization_ref,base_fingerprint) VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT DO NOTHING",
            kid, KEY_VERSION, cell[0], cell[1], org_of(cell), FP[cell])


async def _register(w, record):
    admin = w.admin
    await admin.execute(f"GRANT EXECUTE ON FUNCTION {REGISTER} TO private_writer_evidence_ingest")
    await admin.execute("SET SESSION AUTHORIZATION private_writer_evidence_ingest")
    try:
        async with admin.transaction():
            return await admin.fetchval(
                "SELECT change_ledger.private_writer_register_evidence_v1(pg_catalog.jsonb_populate_record("
                "NULL::change_ledger.private_writer_evidence,$1::jsonb))", json.dumps(record, default=str))
    finally:
        await admin.execute("RESET SESSION AUTHORIZATION")
        await admin.execute(f"REVOKE EXECUTE ON FUNCTION {REGISTER} FROM private_writer_evidence_ingest")


async def _projections(w, cell, v, **outcome_overrides):
    """receipt / outcome / completion records for the attempt of `v`, all matching unless overridden."""
    await _writer_keys(w, cell)
    a = await w.admin.fetchrow("SELECT * FROM change_ledger.dispatch_attempts WHERE dispatch_cas_id=$1",
                               uuid.UUID(v["cas"]))
    revision = await w.admin.fetchval(
        "SELECT revision FROM change_ledger.private_writer_trust_registry_revision WHERE revision_id=1")
    now = datetime.now(UTC).isoformat()
    common = {key: a[key] for key in (
        "tenant_id", "company_id", "organization_ref", "base_fingerprint", "change_id", "claim_generation",
        "dispatch_generation", "call_id", "dispatch_cas_id", "dispatch_intent_id", "operation_kind",
        "approval_digest", "payload_digest", "permit_id", "permit_digest", "auth_epoch", "repair_authorization_id")}
    common.update(target_ref=a["expected_target_ref"], pre_version=a["expected_pre_version"],
                  signer_key_version=KEY_VERSION, signer_host_id=M039_WRITER_HOST, signed_at=now,
                  trust_registry_revision=revision, verified_at=now, validator_build_id="s19-synthetic",
                  process_instance_id=a["writer_process_instance_id"],
                  session_instance_id=a["onec_session_instance_id"])
    receipt_id = str(uuid.uuid4())

    def signed(record_type, suffix, role, **fields):
        body = f"s19-{record_type}-{uuid.uuid4()}".encode()
        kid = f"{signer(cell)}-{suffix}"
        # the writer's receipt / completion signer must be the attempt's own writer service
        service = a["writer_service_id"] if suffix == "rcpt" else "svc-" + kid
        return {**common, "record_type": record_type, "evidence_ref": f"s19-{uuid.uuid4()}",
                "signed_bytes": "\\x" + body.hex(), "signed_bytes_sha256": "\\x" + hashlib.sha256(body).hexdigest(),
                "record_digest": hashlib.sha256(body).hexdigest(), "signer_key_id": kid, "signer_role": role,
                "signer_service_id": service, **fields}

    outcome = {"outcome_evidence_version": 1, "outcome_dispatch_receipt_id": receipt_id,
               "outcome_target_ref": "doc1", "outcome_observed_version": "v2",
               "outcome_expected_effect_digest": "a" * 64, "outcome_observed_effect_digest": "a" * 64,
               "outcome_fields_match": True, "outcome_movements_match": True,
               "outcome_observation_complete": True, "outcome_reader_health": "HEALTHY",
               "outcome_effect_presence": "PRESENT", "outcome_effect_identity": "MATCH",
               "outcome_version_relation": "ADVANCED", "outcome_attribution_result": "PROVEN",
               "outcome_attribution_evidence_ref": f"s19-attr-{uuid.uuid4()}", "outcome_uncertainty_count": 0,
               "outcome_completion_proof_class": "WRITER_CALL_RETURNED"}
    outcome.update(outcome_overrides)
    return {
        "receipt": signed("DISPATCH_RECEIPT_V1", "rcpt", "writer_receipt", writer_receipt_id=receipt_id,
                          writer_invocation_stage="ENTERED", writer_result_class="CALL_RETURNED_SUCCESS",
                          writer_call_returned=True, writer_returned_at=now, writer_returned_target_ref="doc1",
                          writer_returned_version="v2"),
        "outcome": signed("OUTCOME_EVIDENCE_V1", "outc", "verification_worker", **outcome),
        "completion": signed("COMPLETION_PROOF_V1", "rcpt", "writer_receipt", completion_proof_id=str(uuid.uuid4()),
                             completion_proof_class="WRITER_CALL_RETURNED"),
    }


async def _evidence(w, cell, v, **overrides):
    return {name: await _register(w, record)
            for name, record in (await _projections(w, cell, v, **overrides)).items()}


OWN_BYTES = {"evidence_ref", "signed_bytes", "signed_bytes_sha256", "record_digest"}


def _clone(record, **changes):
    """The same record with its own reference and signed bytes (they must be unique), plus `changes`."""
    body = f"s19-clone-{uuid.uuid4()}".encode()
    return {**record, "evidence_ref": f"s19-{uuid.uuid4()}", "signed_bytes": "\\x" + body.hex(),
            "signed_bytes_sha256": "\\x" + hashlib.sha256(body).hexdigest(),
            "record_digest": hashlib.sha256(body).hexdigest(), **changes}


async def _differing(w, first, second):
    """Columns in which two STORED evidence rows differ, apart from their own bytes and the ingest clock."""
    a, b = [json.loads(await w.admin.fetchval(
        "SELECT to_jsonb(e) FROM change_ledger.private_writer_evidence e WHERE evidence_ref=$1", ref))
        for ref in (first, second)]
    return {key for key in a if a[key] != b[key]} - OWN_BYTES - {"verified_at"}


async def _accepted_then_rolled_back(w, cell, v, refs):
    """The positive twin in exactly the current state: the call succeeds and is rolled back."""
    conn = w.conns[pw_login(cell)]
    before = await w.snapshot()
    tx = conn.transaction()
    await tx.start()
    try:
        await conn.execute(f'SET LOCAL ROLE "{KW["set_role"]}"')
        await conn.fetchval("SELECT set_config('change_ledger.tenant_id',$1,true),"
                            "set_config('change_ledger.company_id',$2,true)", *cell[:2])
        got = await conn.fetchval(VERIFIED, v["identity"], v["cas"], *v["serving"], *refs)
    finally:
        await tx.rollback()
    assert got == refs[1] and await w.snapshot() == before


def _create_without_target(monkeypatch):
    """The success finalizer accepts CREATE_DRAFT only when the attempt carries no target ref / pre-version, while
    the shared S19 fixtures propose every draft with ('doc1', 'v1'). Propose them without a target here."""
    original = scope_fixtures._as

    async def patched(w, scope, login, name, *args, **kw):
        if name == "propose":
            args = list(args)
            args[6] = sha256_hex(canonical_json({"payload": payload_of(args[3]), "target_version": None}))
            args[7] = args[8] = None
        return await original(w, scope, login, name, *args, **kw)

    monkeypatch.setattr(scope_fixtures, "_as", patched)


async def test_i11_writer_entry_records_verified_only_with_every_matching_evidence(world, monkeypatch):  # noqa: F811
    w = world
    _create_without_target(monkeypatch)
    cell, neighbour, foreign = CELLS[0], CELLS[1], CELLS[2]   # same scope other base; other company
    assert neighbour[:2] == cell[:2] and foreign[:2] != cell[:2]
    for each in (cell, neighbour, foreign):
        await _writer_keys(w, each)
    v = await _entered(w, cell)
    records = await _projections(w, cell, v)
    good = {name: await _register(w, record) for name, record in records.items()}
    other_v = await _entered(w, neighbour)
    other_records = await _projections(w, neighbour, other_v)
    other = {name: await _register(w, record) for name, record in other_records.items()}
    far = await _evidence(w, foreign, await _entered(w, foreign))
    login, kw = pw_login(cell), _kw(cell)

    async def refused(code, label, receipt, outcome, completion):
        await w.refused(code, label, login, VERIFIED, v["identity"], v["cas"], *v["serving"],
                        receipt, outcome, completion, **kw)
        assert await _record(w, v) == ("APPLYING", "NOT_VERIFIED"), label
        print(f"REFUSED writer-path {label}: {code}")

    # the neighbour's outcome re-bound to THIS receipt, so the receipt link is not a second reason to refuse it:
    # what is left is that it was recorded for another attempt
    rebound = await _register(w, _clone(other_records["outcome"], outcome_dispatch_receipt_id=records["receipt"][
        "writer_receipt_id"]))
    await refused("TERMINAL_EVIDENCE_REJECTED", "other change same scope outcome",
                  good["receipt"], rebound, good["completion"])
    # a foreign receipt or completion differs in several attempt columns AND in process / session ids, and a foreign
    # receipt also breaks the outcome link: these two show the refusal, not which of those clauses made it
    for name in ("receipt", "completion"):
        await refused("TERMINAL_EVIDENCE_REJECTED", f"other change same scope {name}",
                      *{**good, name: other[name]}.values())
    for name in good:
        refs = {**good, name: "s19-never-registered"}
        await refused("RECOVERY_EVIDENCE_REJECTED", f"missing {name}", *refs.values())
        await refused("RECOVERY_EVIDENCE_REJECTED", f"foreign scope {name}", *{**good, name: far[name]}.values())
    # a record of another type has none of the required columns (table CHECKs), so the record_type clause itself
    # cannot be isolated; these two only show that such a substitution is refused
    await refused("TERMINAL_EVIDENCE_REJECTED", "wrong kind: completion offered as outcome",
                  good["receipt"], good["completion"], good["completion"])
    await refused("TERMINAL_EVIDENCE_REJECTED", "wrong kind: receipt offered as completion",
                  good["receipt"], good["outcome"], good["receipt"])

    # one field at a time: every bad outcome is the accepted outcome with exactly one column changed
    clean = await _register(w, _clone(records["outcome"]))
    assert await _differing(w, good["outcome"], clean) == set()
    await _accepted_then_rolled_back(w, cell, v, (good["receipt"], clean, good["completion"]))
    for column, value in (
            ("outcome_dispatch_receipt_id", str(uuid.uuid4())), ("outcome_observed_version", "v3"),
            ("outcome_observation_complete", False), ("outcome_fields_match", False),
            ("outcome_movements_match", False), ("outcome_reader_health", "DEGRADED"),
            ("outcome_effect_presence", "ABSENT"), ("outcome_effect_identity", "UNKNOWN"),
            ("outcome_attribution_result", "UNKNOWN"), ("outcome_observed_effect_digest", "b" * 64),
            ("outcome_uncertainty_count", 1),
            ("outcome_completion_proof_class", "INDEPENDENT_SESSION_AND_PROCESS_CLOSED")):
        bad = await _register(w, _clone(records["outcome"], **{column: value}))
        assert await _differing(w, clean, bad) == {column}
        await refused("TERMINAL_EVIDENCE_REJECTED", f"only {column}={value}",
                      good["receipt"], bad, good["completion"])
        assert await _halts(w, v) == 0

    # ingest refusals, each one field away from an accepted record. Ingest verifies no signature
    for label, patch, expected in (
            ("unknown signer key", {"signer_key_id": "s19-nobody"}, "EVIDENCE_IDENTITY_CONFLICT"),
            ("another claim generation", {"claim_generation": records["outcome"]["claim_generation"] + 1},
             "EVIDENCE_IDENTITY_CONFLICT"),
            ("stale trust revision", {"trust_registry_revision": 10_000}, "EVIDENCE_TRUST_REVISION_STALE")):
        revision = await w.admin.fetchval(
            "SELECT revision FROM change_ledger.private_writer_trust_registry_revision WHERE revision_id=1")
        twin = _clone(records["outcome"], trust_registry_revision=revision)
        assert await _register(w, twin) == twin["evidence_ref"]
        record = _clone(twin, **patch)
        assert {k for k in twin if twin[k] != record[k]} - OWN_BYTES == set(patch)
        before = await w.snapshot()
        with pytest.raises(asyncpg.PostgresError) as caught:
            await _register(w, record)
        print(f"REFUSED ingest {label}: {str(caught.value).splitlines()[0]}")
        assert str(caught.value).splitlines()[0] == expected, label
        assert await w.snapshot() == before

    for role in RUNTIME_ROLES:
        assert await w.admin.fetchval("SELECT has_function_privilege($1,$2,'EXECUTE')", role, REGISTER) is False

    # acknowledgement alone: the terminal receipt is accepted and the change stays unverified
    assert await w.run(
        login, f"SELECT change_ledger.private_writer_record_terminal_v1({IDENTITY},$2::uuid,$3::text,$4::text)",
        v["identity"], v["cas"], v["serving"][0], good["receipt"], **kw) == good["receipt"]
    assert (await _record(w, v))[1] == "NOT_VERIFIED"

    # positive twin
    assert await w.run(login, VERIFIED, v["identity"], v["cas"], *v["serving"], *good.values(),
                       **kw) == good["outcome"]
    assert await _record(w, v) == ("APPLIED", "VERIFIED")
    assert await _halts(w, v) == 0
    # and without a hold the next change on the base can be claimed (twin of the halt test below)
    nxt = await _approved(w, cell, target="doc2", key="e" * len(BUSINESS_KEY), request="req-2")
    assert await _as(w, cell[:2], actor("req", cell[:2]), "claim", nxt, None, grant_id(cell[:2]), 1, False, False,
                     row=True)


# ================================================== FIELD / MOVEMENT / VERSION and derive_verdict
def _worker_key(cell):
    return f"s19-wrk-{cell[0]}-{cell[1]}".lower()


async def _record_evidence(w, cell, v, kind, matches=True, *, key=None, signature=None, signed_by=None, generation=None):
    kid = _worker_key(cell)
    await w.admin.execute(
        "INSERT INTO change_ledger.verifier_keys(tenant_id,company_id,key_id,role_name,key_algorithm,key_material,"
        "status) VALUES($1,$2,$3,'worker_role','ED25519',$4,'ACTIVE') ON CONFLICT DO NOTHING",
        cell[0], cell[1], kid, pub_hex(kid))
    content = json.dumps({"matches": matches, "n": str(uuid.uuid4())})
    content_hash = await w.admin.fetchval("SELECT change_ledger.canonical_content_hash($1::jsonb)", content)
    at, gen = datetime.now(UTC), v["gen"] if generation is None else generation
    binding = await w.admin.fetchval("SELECT change_ledger.evidence_binding($1,$2,$3,$4,$5,$6)",
                                     v["cid"], kind, content_hash, at, gen, v["call_id"])
    return await _as(w, cell[:2], actor("wrk", cell[:2]), "record_evidence", v["cid"], kind, content_hash, at,
                     content, key or kid, binding, signature or sign_hex(signed_by or kid, binding), gen, v["call_id"])


async def _applied(w, cell):
    """OWNER PATH: the completed call (acknowledgement) without any verdict. No runtime role can call complete."""
    v = await _entered(w, cell)
    async with w.admin.transaction():
        await w.admin.execute("SELECT set_config('change_ledger.tenant_id',$1,true),"
                              "set_config('change_ledger.company_id',$2,true)", *cell[:2])
        got = await w.admin.fetchval("SELECT change_ledger.complete($1,$2,$3,$4,'SUCCESS',$5::jsonb,NULL)",
                                     *cell[:2], v["cid"], v["gen"], '{"ack":true}')
    assert got == "APPLIED" and await _record(w, v) == ("APPLIED", "NOT_VERIFIED")
    return v


async def _verdict(w, cell, v, ids):
    """OWNER PATH into verify_signed -> derive_verdict."""
    async with w.admin.transaction():
        await w.admin.execute("SELECT set_config('change_ledger.tenant_id',$1,true),"
                              "set_config('change_ledger.company_id',$2,true)", *cell[:2])
        return await w.admin.fetchval("SELECT change_ledger.verify_signed($1,$2,$3,$4,$5,$6)",
                                      *cell[:2], v["cid"], *[ids.get(k) for k in KINDS])


async def _verdict_refused(w, cell, v, ids, code, label):
    before = await w.snapshot()
    with pytest.raises(asyncpg.PostgresError) as caught:
        await _verdict(w, cell, v, ids)
    assert str(caught.value).splitlines()[0] == code, (label, str(caught.value))
    assert await w.snapshot() == before, label
    assert await _record(w, v) == ("APPLIED", "NOT_VERIFIED"), label
    print(f"REFUSED derive_verdict {label}: {code}")


async def test_i11_decision_function_refuses_incomplete_foreign_unsigned_and_stale_evidence(world):  # noqa: F811
    w = world
    cell, neighbour, foreign = CELLS[0], CELLS[1], CELLS[2]
    v = await _applied(w, cell)
    good = {k: await _record_evidence(w, cell, v, k) for k in KINDS}
    n = await _applied(w, neighbour)
    other = {k: await _record_evidence(w, neighbour, n, k) for k in KINDS}
    f = await _applied(w, foreign)
    far = {k: await _record_evidence(w, foreign, f, k) for k in KINDS}

    for i, kind in enumerate(KINDS):
        await _verdict_refused(w, cell, v, {k: x for k, x in good.items() if k != kind},
                               "EVIDENCE_UNSIGNED", f"missing {kind}")
        await _verdict_refused(w, cell, v, {**good, kind: other[kind]}, "EVIDENCE_UNSIGNED", f"other change {kind}")
        await _verdict_refused(w, cell, v, {**good, kind: far[kind]}, "EVIDENCE_UNSIGNED", f"foreign scope {kind}")
        await _verdict_refused(w, cell, v, {**good, kind: good[KINDS[(i + 1) % 3]]}, "EVIDENCE_UNSIGNED",
                               f"wrong kind as {kind}")
    await _verdict_refused(w, cell, v, {}, "EVIDENCE_UNSIGNED", "acknowledgement alone")

    # refused at the worker's real entry (record_evidence), signature verified in SQL
    for label, kwargs, code in (
            ("unsigned", {"signature": "0" * 128}, "EVIDENCE_UNSIGNED"),
            ("signed by another key", {"signed_by": "s19-intruder"}, "EVIDENCE_UNSIGNED"),
            ("unregistered key", {"key": "s19-nobody"}, "EVIDENCE_UNSIGNED"),
            ("another generation", {"generation": v["gen"] + 1}, "TICKET_SUPERSEDED")):
        before = await w.snapshot()
        with pytest.raises(asyncpg.PostgresError) as caught:
            await _record_evidence(w, cell, v, "FIELD", **kwargs)
        assert str(caught.value).splitlines()[0] == code, (label, str(caught.value))
        assert await w.snapshot() == before, label
        print(f"REFUSED record_evidence {label}: {code}")

    # a record of the previous generation at verdict time (superuser advances the generation, rolled back)
    tx = w.admin.transaction()
    await tx.start()
    try:
        await w.admin.execute("UPDATE change_ledger.records SET claim_generation=claim_generation+1 "
                              "WHERE change_id=$1", v["cid"])
        await w.admin.execute("SELECT set_config('change_ledger.tenant_id',$1,true),"
                              "set_config('change_ledger.company_id',$2,true)", *cell[:2])
        with pytest.raises(asyncpg.PostgresError, match="TICKET_SUPERSEDED"):
            await w.admin.fetchval("SELECT change_ledger.verify_signed($1,$2,$3,$4,$5,$6)",
                                   *cell[:2], v["cid"], *[good[k] for k in KINDS])
    finally:
        await tx.rollback()

    assert await _verdict(w, cell, v, good) == "VERIFIED"
    assert await _record(w, v) == ("APPLIED", "VERIFIED") and await _halts(w, v) == 0


async def test_i11_one_mismatch_of_each_kind_is_failed_verify_and_halts_the_base(world):  # noqa: F811
    w = world
    for cell, kind, alone in ((CELLS[0], "FIELD", False), (CELLS[1], "MOVEMENT", False),
                              (CELLS[2], "VERSION", False), (CELLS[3], "FIELD", True)):
        scope = cell[:2]
        v = await _applied(w, cell)
        kinds = (kind,) if alone else KINDS
        ids = {k: await _record_evidence(w, cell, v, k, matches=k != kind) for k in kinds}
        assert await _verdict(w, cell, v, ids) == "FAILED_VERIFY", (kind, alone)
        assert await _record(w, v) == ("APPLIED", "FAILED_VERIFY")
        assert await _halts(w, v) == 1
        assert [r["cause"] for r in await w.admin.fetch(
            "SELECT cause FROM change_ledger.holds WHERE tenant_id=$1 AND company_id=$2 AND base_fingerprint=$3 "
            "AND released_at IS NULL", *scope, FP[cell])] == ["FAILED_VERIFY_HALT"]
        # a later set of matching records cannot turn it into VERIFIED
        later = {k: await _record_evidence(w, cell, v, k) for k in KINDS}
        with pytest.raises(asyncpg.PostgresError, match="FORBIDDEN_TRANSITION"):
            await _verdict(w, cell, v, later)
        assert await _record(w, v) == ("APPLIED", "FAILED_VERIFY")
        nxt = await _approved(w, cell, target="doc2", key="e" * len(BUSINESS_KEY), request="req-2")
        before = await w.snapshot()
        with pytest.raises(asyncpg.PostgresError) as caught:
            await _as(w, scope, actor("req", scope), "claim", nxt, None, grant_id(scope), 1, False, False, row=True)
        code = str(caught.value).splitlines()[0]
        print(f"HALT {kind} alone={alone}: next claim on {cell} refused with {code}")
        assert code == "BASE_HOLD", code   # the open FAILED_VERIFY_HALT hold
        assert await w.snapshot() == before


async def test_i11_runtime_verdict_grants_and_no_direct_write_of_a_verdict(world):  # noqa: F811
    w = world
    rows = await w.admin.fetch(
        "SELECT p.proname,r.role FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
        "CROSS JOIN unnest($1::text[]) r(role) WHERE n.nspname='change_ledger' AND "
        "(p.proname ~ 'verif|derive_verdict|^complete') AND has_function_privilege(r.role,p.oid,'EXECUTE') "
        "ORDER BY 1,2", list(RUNTIME_ROLES))
    granted = sorted({(r["proname"], r["role"]) for r in rows})
    print("GRANTS verdict-related:", granted)
    names = {name for name, _ in granted}
    assert not names & {"verify", "verify_signed", "derive_verdict", "complete", "complete_signed", "retry_verify",
                        "retry_verify_v1"}, granted
    assert ("private_writer_record_verified_success_v1", "business_ai_private_writer") in granted

    cell = CELLS[0]
    v = await _applied(w, cell)
    logins = [actor(k, cell[:2]) for k in ("req", "apr", "wri", "wrk", "chk", "aud", "ops")] + [pw_login(cell)]
    before = await w.snapshot()
    # no WHERE: the statement needs the UPDATE privilege only, so a missing SELECT cannot be what refuses it
    sql = "UPDATE change_ledger.records SET verification_state='VERIFIED'"
    for login in logins:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await w.run(login, sql, scope=cell[:2], forged=cell[:2])
    for role in RUNTIME_ROLES:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with w.admin.transaction():
                await w.admin.execute(f'SET LOCAL ROLE "{role}"')
                await w.admin.execute(sql)
    assert await w.snapshot() == before
    for who in (*logins, *RUNTIME_ROLES):
        assert await w.admin.fetchval(
            "SELECT has_column_privilege($1,'change_ledger.records','verification_state','UPDATE')", who) is False, who


# ============================================================ I10/E15 closed catalogue
def _propose_args(cell, kind, cid, request):
    org = org_of(cell)
    return (cid, kind, FP[cell], org, actor("req", cell[:2]), request, digest_of(org), "doc1", "v1", None,
            datetime.now(UTC) + timedelta(hours=1), None)


async def test_i10_catalogue_is_closed_at_propose_and_at_the_tables(world):  # noqa: F811
    w = world
    cell = CELLS[0]
    scope, req = cell[:2], actor("req", cell[:2])
    bad = ["DELETE", "DELETE_DOCUMENTS", "SET_DELETION_MARK", "PAY", "PAY_INVOICE", "TRANSFER_FUNDS",
           "create_draft", "post", "Unpost", " CREATE_DRAFT", "POST ", "UNPOST\n", "CREATE_DRAFT;DELETE", "", None]
    for kind in bad:
        before = await w.snapshot()
        with pytest.raises(asyncpg.PostgresError) as caught:
            await _as(w, scope, req, "propose", *_propose_args(cell, kind, uuid.uuid4(), "req-bad"))
        error = caught.value
        if kind is None:
            assert str(error).splitlines()[0] == "SCHEMA_INVALID", str(error)
        else:
            assert (error.sqlstate, error.constraint_name) == ("23514", "records_kind_check"), str(error)
        assert await w.snapshot() == before, kind
        print(f"REFUSED propose {kind!r}: {error.sqlstate} {getattr(error, 'constraint_name', None) or error}")
    for index, kind in enumerate(("CREATE_DRAFT", "UPDATE_DRAFT", "POST", "UNPOST")):
        cid = uuid.uuid4()
        await _as(w, scope, req, "propose", *_propose_args(cell, kind, cid, f"req-ok-{index}"))
        assert await w.admin.fetchval("SELECT kind FROM change_ledger.records WHERE change_id=$1", cid) == kind
    before = await w.snapshot()
    logins = [actor(k, scope) for k in ("req", "apr", "wri", "wrk", "chk", "aud", "ops")] + [pw_login(cell)]
    tables = list(before)
    # one server-side block per caller: every statement must fail with insufficient_privilege (42501)
    column = dict(await w.admin.fetch(
        "SELECT c.relname,a.attname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum=1 WHERE n.nspname='change_ledger'"))
    # UPDATE .. = DEFAULT reads no column, so it needs the UPDATE privilege only
    statements = ", ".join(
        f"'{sql}'" for table in tables for sql in (
            f"DELETE FROM change_ledger.{table}", f"INSERT INTO change_ledger.{table} DEFAULT VALUES",
            f'UPDATE change_ledger.{table} SET "{column[table]}"=DEFAULT', f"TRUNCATE change_ledger.{table}"))
    block = f"""DO $block$
    DECLARE statement text; refused int:=0;
    BEGIN
     FOREACH statement IN ARRAY ARRAY[{statements}] LOOP
      BEGIN
       EXECUTE statement;
       RAISE EXCEPTION 'DIRECT_WRITE_ALLOWED %', statement;
      EXCEPTION WHEN insufficient_privilege THEN refused:=refused+1;
      END;
     END LOOP;
     IF refused<>{4 * len(tables)} THEN RAISE EXCEPTION 'MISSING_REFUSALS %', refused; END IF;
    END $block$"""
    for login in logins:
        await w.conns[login].execute(block)
    for role in RUNTIME_ROLES:
        async with w.admin.transaction():
            await w.admin.execute(f'SET LOCAL ROLE "{role}"')
            await w.admin.execute(block)
    assert len(tables) > 20 and await w.snapshot() == before
    # a role without schema USAGE is refused for that alone, so also read the table and column grants themselves
    writable = await w.admin.fetch(
        "SELECT w.who,c.relname FROM unnest($1::text[]) w(who) CROSS JOIN pg_class c "
        "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='change_ledger' AND c.relkind IN ('r','p') "
        "AND (has_table_privilege(w.who,c.oid,'DELETE,TRUNCATE') "
        "OR has_any_column_privilege(w.who,c.oid,'INSERT,UPDATE'))", [*logins, *RUNTIME_ROLES])
    assert writable == [], writable
    print(f"DIRECT DML refused on {len(tables)} tables for {len(logins)} logins and {len(RUNTIME_ROLES)} roles")


# ============================================================ forbidden keys nested in an approved payload
def _with_key(payload, where, key):
    out = json.loads(json.dumps(payload))
    (out if where == "top" else out["lines"][0])[key] = "x"
    return out


def _writer_valid(org):
    """The CREATE_DRAFT shape the writer accepts: the ledger fixture payload minus the UPDATE-only key."""
    return {k: v for k, v in payload_of(org).items() if k != "expected_target_version"}


FORBIDDEN = [(where, key) for where in ("top", "line")
             for key in ("payment", "bank_details", "deletion_mark", "payment_terms")]


async def _approve_payload(w, cell, payload):
    """propose .. approve .. claim .. begin_apply .. verify_dispatch_payload with exactly this payload."""
    from _approval_envelope import envelope_dict
    scope, req = cell[:2], actor("req", cell[:2])
    cid, call_id = uuid.uuid4(), uuid.uuid4()
    digest = sha256_hex(canonical_json({"payload": payload, "target_version": "v1"}))
    args = list(_propose_args(cell, "CREATE_DRAFT", cid, "req-payload"))
    args[6] = digest
    await _as(w, scope, req, "propose", *args)
    await _as(w, scope, req, "declare_business_key", cid, BUSINESS_KEY, None, None)
    await _as(w, scope, req, "declare_target_class", cid, "CLONE")
    await _as(w, scope, req, "declare_budget", cid, grant_id(scope), "EUR", 1, False, False)
    assert await _as(w, scope, req, "validate", cid) == "VALIDATED"
    nonce = await _as(w, scope, actor("apr", scope), "issue_approval_nonce", cid)
    text = canonical_json(await envelope_dict(w.admin, cid, nonce, payload=payload))
    await _as(w, scope, req, "store_approval_text", cid, nonce, text)
    approval = await w.admin.fetchval("SELECT change_ledger.approval_digest($1)", cid)
    await _as(w, scope, actor("apr", scope), "approve", cid, nonce, approval)
    token = json.loads(await _as(w, scope, req, "claim", cid, None, grant_id(scope), 1, False, False, row=True))
    await _as(w, scope, actor("wri", scope), "observe_target", uuid.UUID(token["token_id"]), FP[cell], "CLONE")
    await _as(w, scope, req, "change_ledger_begin_apply_v1", uuid.UUID(token["token_id"]), call_id,
              M039_WRITER_HOST, "sess", row=True)
    verified = await _as(w, scope, actor("wri", scope), "verify_dispatch_payload", cid,
                         int(token["generation"]), canonical_json(payload))
    return verified, digest


async def test_i10_ledger_approves_and_dispatch_verifies_a_payload_with_a_forbidden_key(world):  # noqa: F811
    """Records the CURRENT ledger behaviour (finding): the ledger has no payload key allow-list."""
    w = world
    for cell, (where, key) in zip(CELLS, FORBIDDEN, strict=True):
        payload = _with_key(_writer_valid(org_of(cell)), where, key)
        verified, digest = await _approve_payload(w, cell, payload)
        assert verified is True, (where, key, verified)
        print(f"ACCEPTED by ledger (propose, store_approval_text, approve, verify_dispatch_payload): "
              f"{where}.{key} digest={digest[:12]}")


@pytest.mark.parametrize(("where", "key"), FORBIDDEN)
async def test_i10_writer_dispatch_refuses_a_forbidden_payload_key(where, key):
    """The refusing component: PrivateWriterService._dispatch_once -> parse_writer_payload. The real method body
    runs; its collaborators are stubs, so a started service is not exercised here."""
    from erp_mcp_private_writer.service import PrivateWriterService, ServiceError

    from business_ai_gateway.phase2.change import ChangeKind, Scope
    from business_ai_gateway.phase2.change.proposal import parse_writer_payload, payload_digest

    reached = []

    class Writer:
        async def verify_ticket(self, ticket):
            reached.append(ticket)
            raise RuntimeError("stop after payload parsing")

    clean = _writer_valid("org-1")
    identity = SimpleNamespace(operation="CREATE_DRAFT", tenant_id="TA", company_id="co-1",
                               organization_ref="org-1", base_fingerprint=FP[CELLS[0]], target_version=None)

    model = parse_writer_payload(clean, ChangeKind.CREATE_DRAFT, Scope("TA", "co-1", "org-1", FP[CELLS[0]]))
    digest = payload_digest(model, None)

    async def dispatch(payload):
        identity.payload_digest = digest
        stub = SimpleNamespace(_writer_receipt_verifier=object(), _outcome_evidence_provider=object(),
                               _service_epoch=1, ready=True, _identity=lambda t, p: identity, _writer=Writer())
        await PrivateWriterService._dispatch_once(stub, object(), object(), payload)

    with pytest.raises(ServiceError) as caught:
        await dispatch(_with_key(clean, where, key))
    assert str(caught.value.args[0]) == "PAYLOAD_INVALID" and not reached, caught.value
    # positive twin: the same payload without the key passes parsing and reaches the writer
    with pytest.raises(ServiceError) as passed:
        await dispatch(clean)
    assert str(passed.value.args[0]) == "WRITER_PRECHECK_FAILED" and len(reached) == 1, passed.value
