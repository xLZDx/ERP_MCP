"""S19-03 lane A-1C, apply boundaries: I6/E14, I3/E23 and I7/E25 on the guard clone (and a real ledger for I7).

On the guard clone every document write is inside a transaction that is always rolled back. Missing 1C or PostgreSQL
is a FAILURE. Persistent changes: the ``prepare_user`` reset, when absent one enrollment record on the guard clone, and
in the disposable restored copy only, the CT14_NARROW reset and one committed tagged draft per run.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
import secrets
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from s16_helpers import NOW, build_env, propose
from test_change_ledger_sql import L, _m039_admission_identity
from test_s19_boundary_scope_sql import (
    CELLS,
    FP,
    _approved,
    _as,
    _permitted_cell,
    actor,
    canonical_json,
    grant_id,
    org_of,
    payload_of,
    pw_login,
    row_call,
    world,  # noqa: F401 - fixture: the full migration chain in an invocation-owned cluster
)

from business_ai_gateway.phase2.change.types import ChangeKind
from erp_mcp_private_writer.com_base_identity import fingerprint_of_record, read_enrolled_base_fingerprint
from erp_mcp_private_writer.com_draft_executor import ExecutorRefusal
from erp_mcp_private_writer.com_manifest import PayloadPropertyBinding
from erp_mcp_private_writer.com_sta_lane import ComStaLane
from erp_mcp_private_writer.windows_com_lane import windows_com_sta_lane
from erp_mcp_s16.com_apply_port import S14ComDraftApplyPort
from erp_mcp_s16.contracts import ClaimToken, TargetScope
from erp_mcp_s16.fakes import FakeProposalPort
from erp_mcp_s16.registries import InMemoryTargetRegistry
from tests.phase2.test_s12_s13_com_clone_scenarios import (
    DEST,
    DOC_DATE,
    TAG,
    LostResponseConnection,
    _one_int,
    _xml,
    WriteCountingConnection,
    bracket,  # noqa: F401 - fixture
    count_receipts,
    draft_values,
    make_port,
    read_one,
    rolled_back_txn,
)
from tests.phase2.test_s16_private_gateway_integration import _approve_with_reauthentication
from tests.phase2.test_s19_boundary_onec_live import (
    PTU,
    _connect,
    _enroll,
    _load_record,
    _modules,
    _post,
    _q,
    _registrar_rows,
    _reset_narrow_in_copy,
    _restored_copy,
    onec,  # noqa: F401 - fixture
)

PAYLOAD_TO_DESTINATION = (
    ("organization_ref", "h.org"), ("counterparty_ref", "h.cpt"), ("contract_ref", "h.ctr"),
    ("supplier_document_number", "h.num"), ("supplier_document_date", "h.date"), ("currency", "h.cur"),
    ("comment", "h.com"), ("lines[0].item_ref", "l.item"), ("lines[0].quantity", "l.qty"),
    ("lines[0].price", "l.price"), ("lines[0].vat_rate_code", "l.vat"), ("lines[0].amount", "l.amount"),
    ("lines[0].vat_amount", "l.vatamt"),
)


def _ref_of(conn, marker: str):
    found = _q(conn, f"ВЫБРАТЬ Д.Ссылка КАК Р ИЗ Документ.{PTU} КАК Д ГДЕ Д.CT14ИдентификаторИзменения = &М", М=marker)
    assert found.Следующий()
    return found.Р


def _enrolled_pin(onec_session) -> str:
    cc, _ops = _modules()
    record = _load_record(onec_session.admin, cc.NARROW_USER) or _enroll(onec_session.admin, cc.NARROW_USER, 1)
    return fingerprint_of_record(record)


def test_i6_e14_live_draft_port_leaves_unposted_and_refuses_post_and_unpost_without_com(
        onec, bracket, monkeypatch):  # noqa: F811
    """I6/E14 through ``S14ComDraftApplyPort`` on a real lane, as CT14_NARROW, inside one rolled-back transaction of
    the lane's own connection. The S16 change and approval services are the real ones with in-memory registries and
    begin-apply evidence. The port has no POST path at all: the refusal is by operation kind, whatever approval the
    receipt carries. The forged receipts differ from the approved one ONLY in the kind."""
    cc, ops = _modules()
    pin = _enrolled_pin(onec)
    _admin, password = ops.prepare_user(ops.ROLES)
    refs = onec.refs
    bindings = tuple(PayloadPropertyBinding(
        source, target, "SetValue", "String",
        {"currency": (("MDL", refs["cur"]),), "lines[0].vat_rate_code": (("VAT10", "НДС_10"),)}.get(source))
        for source, target in PAYLOAD_TO_DESTINATION)

    env = build_env()
    old = env.requester.scope
    scope = TargetScope(old.tenant, old.company, refs["org"], pin, "TEST")
    env.requester = replace(env.requester, scope=scope)
    env.approver = replace(env.approver, scope=scope)
    env.session = env.idp.issue(env.approver, NOW, credential=env.test_credential)
    env.approver = env.session.principal
    target = env.targets.current(old)
    targets = InMemoryTargetRegistry((replace(
        target, scope=scope, qualified_currencies=frozenset({"MDL"}),
        in_scope_refs=frozenset({refs["org"], refs["cpt"], refs["ctr"], refs["item"]})),))
    env.targets = env.core.targets = targets
    env.change_service.proposal_port = FakeProposalPort(targets, env.principals)

    async def start():
        lane = windows_com_sta_lane(
            connection_string=lambda: f'File="{cc.guard()}";Usr="{cc.NARROW_USER}";Pwd="{password}";',
            expected_base_fingerprint=pin, expected_user_name=cc.NARROW_USER,
            expected_file_database_path=cc.guard(), read_base_fingerprint=read_enrolled_base_fingerprint)
        await lane.start()
        return lane

    lane = asyncio.run(start())
    port = S14ComDraftApplyPort(lane=lane, expected_base_fingerprint=pin, bindings=bindings, destinations=DEST,
                                includes_vat_property="СуммаВключаетНДС", document_date=lambda: DOC_DATE)
    env.core.apply_port = port
    payload = {
        "organization_ref": refs["org"], "counterparty_ref": refs["cpt"], "contract_ref": refs["ctr"],
        "supplier_document_number": TAG + uuid.uuid4().hex[:8], "supplier_document_date": "2026-10-27",
        "currency": "MDL", "comment": "s19 i6",
        "lines": [{"item_ref": refs["item"], "quantity": "2", "price": "10", "vat_rate_code": "VAT10",
                   "amount": "20", "vat_amount": "1.82"}]}
    snapshot = propose(env, payload=payload)
    assert _approve_with_reauthentication  # the approval below uses the real preview and decision services
    page = env.approval_service.open_preview(env.approver, env.session, snapshot.change_id, now=NOW)
    assert page.error is None, page.error
    env.session = env.idp.reauthenticate(env.session, page.value.decision_ref, NOW + timedelta(seconds=1),
                                         credential=env.test_credential)
    decided = env.approval_service.submit_decision(
        env.approver, env.session, page.value.decision_ref, "APPROVE", confirmation_text="",
        csrf_token=page.value.csrf_token, origin="https://127.0.0.1:8443",
        referer="https://127.0.0.1:8443/approval/", now=NOW + timedelta(seconds=2))
    assert decided.error is None, decided.error

    invocations = []
    real_invoke = ComStaLane.invoke

    async def counted(self, operation):
        invocations.append(1)
        return await real_invoke(self, operation)

    monkeypatch.setattr(ComStaLane, "invoke", counted)

    def on_lane(function):
        """Run on the COM thread; an exception is returned as text so the lane is not marked failed."""
        def operation(session):
            try:
                return ("ok", function(session.connection))
            except Exception as exc:  # noqa: BLE001 - reported to the test
                return ("error", f"{type(exc).__name__}: {str(exc)[:300]}")
        status, value = asyncio.run(real_invoke(lane._lane, operation))
        assert status == "ok", value
        return value

    def state(conn, marker):
        ref = _ref_of(conn, marker)
        rows = _registrar_rows(conn, ref)
        return json.dumps({"posted": bool(ref.Проведен), "registers": len(rows), "rows": sum(rows.values())})

    try:
        on_lane(lambda c: c.НачатьТранзакцию() or "begun")
        try:
            applied = env.change_service.apply(env.requester, snapshot.change_id, now=NOW + timedelta(seconds=3))
            assert applied.error is None, applied.error
            assert applied.value.status == "APPLIED" and len(invocations) == 1
            marker = str(snapshot.change_id)
            after_apply = json.loads(on_lane(lambda c: state(c, marker)))
            assert after_apply["posted"] is False and after_apply["rows"] == 0 and after_apply["registers"] > 10

            receipt = env.store.get(snapshot.change_id)
            claim = ClaimToken("s19-forged-claim", receipt.change_id, receipt.version,
                               receipt.approval.approval_digest)
            for kind in (ChangeKind.POST, ChangeKind.UNPOST):
                proposal = copy.copy(receipt.proposal)
                object.__setattr__(proposal, "kind", kind)
                with pytest.raises(ValueError, match="^S16_COM_APPLY_SCOPE_OR_CLAIM_INVALID$"):
                    port.apply(replace(receipt, proposal=proposal), claim)
            assert len(invocations) == 1, "a refused kind reached the COM lane"
            assert json.loads(on_lane(lambda c: state(c, marker))) == after_apply

            def posted_control(conn):
                source = _q(conn, f"ВЫБРАТЬ ПЕРВЫЕ 1 Д.Ссылка КАК Р ИЗ Документ.{PTU} КАК Д ГДЕ Д.Проведен "
                                  "И Д.Дата >= ДАТАВРЕМЯ(2026,8,1) И Д.Дата < ДАТАВРЕМЯ(2026,9,1) УПОРЯДОЧИТЬ ПО Д.Дата")
                assert source.Следующий()
                doc = source.Р.ПолучитьОбъект().Скопировать()
                doc.CT14ИдентификаторИзменения = str(uuid.uuid4())
                doc.CT14ХешИзменения = "0" * 64
                doc.Записать(conn.РежимЗаписиДокумента.Запись)
                return sum(_registrar_rows(conn, _post(conn, doc)).values())

            assert on_lane(posted_control) > 0, "positive control: the register scan sees nothing after a post"
        finally:
            on_lane(lambda c: c.ОтменитьТранзакцию() or "rolled back")
    finally:
        asyncio.run(lane.close_after_drain())


@pytest.mark.parametrize("edit", [True, False], ids=["other-writer-wins", "control-without-edit"])
def test_i3_e23_live_1c_refuses_a_write_from_a_stale_document_object(onec, bracket, edit):  # noqa: F811
    """The final value after a committed write is covered by the committed stale-write test below.

    I3/E23 at 1C itself: the platform's compare-and-write on the document data version. The product writer
    implements NO update of an existing document, so this proves the platform mechanism only; the approval half is
    proven by the PostgreSQL dispatch test. Both objects belong to one session and one rolled-back transaction."""
    narrow = onec.narrow
    values, digest = draft_values(onec, TAG + uuid.uuid4().hex[:8])
    marker = str(uuid.uuid4())
    with rolled_back_txn(narrow):
        make_port(narrow, values, digest, marker)()
        ref = _ref_of(narrow, marker)
        approved_version = read_one(narrow, marker)["version"]
        stale = ref.ПолучитьОбъект()
        assert str(stale.ВерсияДанных) == approved_version
        if edit:
            other = ref.ПолучитьОбъект()
            other.Комментарий = "writer B"
            other.Записать(narrow.РежимЗаписиДокумента.Запись)
            assert read_one(narrow, marker)["version"] != approved_version
        stale.Комментарий = "writer A"
        refusal = None
        try:
            stale.Записать(narrow.РежимЗаписиДокумента.Запись)
        except Exception as exc:  # noqa: BLE001 - judged below
            refusal = str(exc)
            description = (getattr(exc, "excepinfo", None) or (None, None, exc))[2]
        if edit:
            assert refusal is not None, "1C accepted the write of a stale object"
            lowered = refusal.lower()
            # the platform description only, with quoted names, digits and references removed
            described = re.sub(r"\{[^}]*\}|\"[^\"]*\"|[0-9]+", "#", str(description))[:300]
            print("\nI3_REFUSAL " + json.dumps(described, ensure_ascii=False))
            assert any(word in lowered for word in ("modified", "changed", "изменен", "версия")), lowered[-200:]
            # the refused write dooms the transaction: nothing of writer A can be committed, and the final value
            # cannot be read back here (the committed stale-write test covers it)
            with pytest.raises(Exception, match="(?i)errors occurred earlier in this transaction|уже происходили ошибки"):
                read_one(narrow, marker)
        else:
            assert refusal is None, refusal[-200:]
            assert read_one(narrow, marker)["header"]["com"] == "writer A"


# The only base in which this file commits anything. Exact path: no environment override, no guard clone, no p2diff.
COMMITTED_WRITE_BASE = r"D:\ERP_MCP_Testbed\1c\reference\working\818HA_s19_i12_restored_copy_20261231"
COMMITTED_TAG = "S19I3C-"


def _other_documents(admin, doc_types) -> tuple:
    """Every document except this test's tagged receipts: counts per type and a digest of receipt versions."""
    counts = {n: _one_int(admin, f"ВЫБРАТЬ КОЛИЧЕСТВО(*) КАК N ИЗ Документ.{n} КАК Д") for n in doc_types}
    counts[PTU] -= _one_int(admin, f"ВЫБРАТЬ КОЛИЧЕСТВО(*) КАК N ИЗ Документ.{PTU} КАК Д "
                                   "ГДЕ Д.НомерВходящегоДокумента ПОДОБНО &П", П=COMMITTED_TAG + "%")
    rows = _q(admin, f"ВЫБРАТЬ Д.Ссылка КАК Р, Д.ВерсияДанных КАК Версия, Д.Проведен КАК Провед, Д.ПометкаУдаления КАК Метка "
                     f"ИЗ Документ.{PTU} КАК Д ГДЕ НЕ Д.НомерВходящегоДокумента ПОДОБНО &П УПОРЯДОЧИТЬ ПО Д.Ссылка",
              П=COMMITTED_TAG + "%")
    digest = hashlib.sha256()
    while rows.Следующий():
        digest.update(f"{_xml(admin, rows.Р)}|{rows.Версия}|{bool(rows.Провед)}|{bool(rows.Метка)}\n".encode("utf-8"))
    return counts, digest.hexdigest()[:12]


def test_i3_e23_live_committed_stale_write_leaves_exactly_the_other_writers_value(onec, bracket):  # noqa: F811
    """I3/E23 final state, with COMMITTED writes, only in the disposable restored copy of the guard clone.

    Writers A and B are two separate COM sessions of CT14_NARROW that hold the same draft at the same time; a third
    session reads the result. Proves the platform's compare-and-write on an unposted receipt draft. The product writer
    implements no update of an existing document. The tagged draft of each run stays in the copy."""
    cc, _ops = _modules()
    base = _restored_copy()
    assert str(base).casefold() == COMMITTED_WRITE_BASE.casefold() and str(base).casefold() != cc.guard().casefold()
    admin_user, admin_password = cc.admin_creds()
    admin = _connect(base, admin_user, admin_password)
    password = _reset_narrow_in_copy(admin, base)
    others_before = _other_documents(admin, onec.doc_types)

    def session():
        return _connect(base, cc.NARROW_USER, password)

    first, writer_a, writer_b = session(), session(), session()
    number, marker = COMMITTED_TAG + uuid.uuid4().hex[:8], str(uuid.uuid4())
    values, digest = draft_values(onec, number)
    make_port(first, values, digest, marker)()  # no explicit transaction: the draft is committed
    created = read_one(session(), marker)
    assert created["posted"] is False and created["header"]["num"] == number

    def write(conn, document, comment) -> None:
        document.Комментарий = comment
        document.Записать(conn.РежимЗаписиДокумента.Запись)
        assert not conn.ТранзакцияАктивна()

    # control: two sessions, no intermediate edit, so A's write commits
    write(writer_a, _ref_of(writer_a, marker).ПолучитьОбъект(), "writer A control")
    control = read_one(session(), marker)
    assert control["header"]["com"] == "writer A control" and control["version"] != created["version"]

    # both writers hold the object, then B commits first
    stale = _ref_of(writer_a, marker).ПолучитьОбъект()
    fresh = _ref_of(writer_b, marker).ПолучитьОбъект()
    assert str(stale.ВерсияДанных) == str(fresh.ВерсияДанных) == control["version"]
    write(writer_b, fresh, "writer B")
    by_b = read_one(writer_b, marker)
    assert by_b["header"]["com"] == "writer B" and by_b["version"] != control["version"]
    with pytest.raises(Exception) as refused:
        write(writer_a, stale, "writer A stale")
    description = str((getattr(refused.value, "excepinfo", None) or (None, None, refused.value))[2])
    print("\nI3C_REFUSAL " + json.dumps(re.sub(r"\{[^}]*\}|\"[^\"]*\"|[0-9]+", "#", description)[:300],
                                        ensure_ascii=False))
    assert any(word in description.lower() for word in ("version mismatch", "modified", "изменен", "версия"))
    assert not writer_a.ТранзакцияАктивна()

    reader = session()
    final = read_one(reader, marker)  # read_one also asserts that exactly one document has the marker
    assert final["header"]["com"] == "writer B" and final["version"] == by_b["version"]
    assert final["posted"] is False
    tagged = "ВЫБРАТЬ КОЛИЧЕСТВО(*) КАК N ИЗ Документ." + PTU + " КАК Д ГДЕ Д.НомерВходящегоДокумента "
    assert _one_int(admin, tagged + "= &Н", Н=number) == 1
    assert _other_documents(admin, onec.doc_types) == others_before
    print("\nI3C_STATE " + json.dumps({"tagged_drafts_in_copy": _one_int(admin, tagged + "ПОДОБНО &П",
                                                                          П=COMMITTED_TAG + "%"),
                                      "other_documents": sum(others_before[0].values()),
                                      "other_receipts_digest": others_before[1]}))


async def test_i7_e25_live_lost_reply_gives_one_document_and_no_second_permission(
        onec, bracket, world):  # noqa: F811
    """I7/E25 across the real ledger (full migration chain) and the real executor on the guard clone.

    NOT_RUN half: the ledger never records APPLY_UNKNOWN here; no runtime role reached that state.

    Stated limits: the 1C payload and the ledger payload are different fixtures, joined only by the change id used as
    the document marker; the ledger base fingerprint is synthetic; the record stays APPLYING after the lost reply and
    after the hard deadline (moved into the past by the superuser). The executor is invoked once by the test, and only while the ledger admission is new."""
    w, admin = world, world.admin
    cell = CELLS[0]
    scope = cell[:2]
    req, wri, ops_login = actor("req", scope), actor("wri", scope), actor("ops", scope)
    role = "business_ai_private_writer"
    v = await _permitted_cell(w, cell)
    cid = v["cid"]
    await _as(w, scope, wri, "verify_dispatch_payload", cid, v["gen"], canonical_json(payload_of(org_of(cell))))
    instance = str(uuid.uuid4())
    state = json.loads(await w.run(
        pw_login(cell), "SELECT to_jsonb(change_ledger.private_writer_startup_recovery_state_v1($1))", instance,
        scope=scope, forged=scope, set_role=role))
    serving = (instance, int(state["service_epoch"]))
    identity = await _m039_admission_identity(L(w.db), cid, v["call_id"])
    identity["change_id"], identity["call_id"] = str(identity["change_id"]), str(identity["call_id"])
    identity = json.dumps(identity)
    record = "jsonb_populate_record(NULL::change_ledger.private_writer_identity_v1,$1::jsonb)"
    admit = f"SELECT to_jsonb(change_ledger.private_writer_admit_v1({record},$2::text,$3::bigint))"
    decision = json.loads(await w.run(pw_login(cell), admit, identity, *serving, scope=scope, forged=scope,
                                      set_role=role))
    assert decision["newly_admitted"] is True, decision
    cas = uuid.UUID(decision["dispatch_cas_id"])
    for name in ("private_writer_mark_invoking_v1", "private_writer_begin_com_entry_v1"):
        await w.run(pw_login(cell), f"SELECT to_jsonb(change_ledger.{name}({record},$2::uuid,$3::text,$4::bigint))",
                    identity, cas, *serving, scope=scope, forged=scope, set_role=role)

    narrow = onec.narrow
    marker = str(cid)
    values, digest = draft_values(onec, TAG + uuid.uuid4().hex[:8])
    counting = WriteCountingConnection(LostResponseConnection(narrow))
    permits = "SELECT count(*) FROM change_ledger.dispatch_permits"
    attempts = "SELECT count(*) FROM change_ledger.dispatch_attempts"
    with rolled_back_txn(narrow):
        before = count_receipts(narrow)
        with pytest.raises(ExecutorRefusal) as lost:
            make_port(counting, values, digest, marker)()
        assert lost.value.outcome_unknown is True and counting.creates == 1
        counts = (await admin.fetchval(permits), await admin.fetchval(attempts))
        assert counts == (1, 1)

        password = secrets.token_hex(16)
        extra = []
        for login in (req, pw_login(cell)):
            await admin.execute(f"ALTER ROLE {login} PASSWORD '{password}'")
            for _ in range(2):
                extra.append(await asyncpg.connect(w.db.dsn, user=login, password=password, database=w.db.name))

        claim_sql = row_call("claim", 6)
        claim_args = (*scope, cid, None, grant_id(scope), 1, False, False)

        async def claim_on(conn):
            try:
                async with conn.transaction():
                    await conn.fetchval("SELECT change_ledger.set_scope($1,$2)", *scope)
                    return "PERMITTED:" + str(await conn.fetchval(claim_sql, *claim_args))[:40]
            except asyncpg.PostgresError as error:
                return str(error).splitlines()[0]

        async def admit_on(conn):
            try:
                async with conn.transaction():
                    await conn.execute(f'SET LOCAL ROLE "{role}"')
                    await conn.fetchval("SELECT set_config('change_ledger.tenant_id',$1,true),"
                                        "set_config('change_ledger.company_id',$2,true)", *scope)
                    answer = json.loads(await conn.fetchval(admit, identity, *serving))
                return "NEW_PERMISSION" if answer["newly_admitted"] else "replay:" + answer["state"]
            except asyncpg.PostgresError as error:
                return str(error).splitlines()[0]

        async def begin_again():
            try:
                await _as(w, scope, req, "change_ledger_begin_apply_v1", v["token"], uuid.uuid4(),
                          "s19-host", "sess-retry", row=True)
                return "PERMITTED"
            except asyncpg.PostgresError as error:
                return str(error).splitlines()[0]

        async def retry_round(label):
            seen = {"claim": set(), "admit": set(), "begin_apply": set()}
            for _ in range(3):
                seen["claim"].add(await claim_on(extra[0]))
                seen["admit"].add(await admit_on(extra[2]))
                seen["begin_apply"].add(await begin_again())
            seen["claim"].update(await asyncio.gather(claim_on(extra[0]), claim_on(extra[1])))
            seen["admit"].update(await asyncio.gather(admit_on(extra[2]), admit_on(extra[3])))
            answers = {k: sorted(x) for k, x in seen.items()}
            print(f"\nI7_RETRIES {label} {answers}")
            assert not [x for v_ in answers.values() for x in v_ if x.startswith(("PERMITTED", "NEW_PERMISSION"))]
            assert (await admin.fetchval(permits), await admin.fetchval(attempts)) == (1, 1)

        async def claim_answer(change):
            try:
                await _as(w, scope, req, "claim", change, None, grant_id(scope), 1, False, False, row=True)
                return "PERMITTED"
            except asyncpg.PostgresError as error:
                return str(error).splitlines()[0]

        record_state = "SELECT execution_state FROM change_ledger.records WHERE change_id=$1"
        try:
            await retry_round("after-the-lost-reply")
            assert await admin.fetchval(record_state, cid) == "APPLYING"
            assert counting.creates == 1
            assert count_receipts(narrow) == before + 1
            assert read_one(narrow, marker)["marker"] == marker  # independent lookup by marker: exactly one

            # a second, separately approved change on the same base, then the twin on a sibling base
            second = await _approved(w, cell, target="doc-second", key="c" * 64, request="req-second")
            answer = await claim_answer(second)
            print(f"\nI7_SECOND_CHANGE same_base={answer}")
            assert answer != "PERMITTED"
            sibling = await _approved(w, CELLS[1], target="doc-sibling", key="d" * 64, request="req-sibling")
            assert await claim_answer(sibling) == "PERMITTED"

            # Can a runtime role record the unknown outcome? The only granted path to the deadline sweep is
            # kill_switch OFF; with the deadline passed it refuses and rolls the sweep back.
            moved = await admin.execute("UPDATE change_ledger.call_deadlines SET hard_deadline_at="
                                        "clock_timestamp()-interval '1 second' WHERE change_id=$1", cid)
            assert moved == "UPDATE 1"
            await _as(w, scope, ops_login, "kill_switch", "STOP_ADMIT")
            with pytest.raises(asyncpg.PostgresError, match="^RECOVERY_NOT_READY"):
                await _as(w, scope, ops_login, "kill_switch", "OFF")
            assert await admin.fetchval(record_state, cid) == "APPLYING"
            await retry_round("after-the-deadline-under-STOP_ADMIT")
            assert counting.creates == 1 and count_receipts(narrow) == before + 1
        finally:
            for conn in extra:
                conn.terminate()
