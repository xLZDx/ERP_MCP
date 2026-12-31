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
from _ed25519_fixtures import sign_hex
from s16_helpers import NOW, build_env, propose, raw_create
from test_change_ledger_sql import M039_WRITER_HOST, L, _m039_admission_identity
from test_s19_boundary_scope_sql import (
    CELLS,
    FP,
    KEY_VERSION,
    _approved,
    _as,
    actor,
    canonical_json,
    grant_id,
    org_of,
    payload_of,
    pw_login,
    row_call,
    signer,
    world,  # noqa: F401 - fixture: the full migration chain in an invocation-owned cluster
)

from business_ai_gateway.phase2.change.errors import ErrorCode
from business_ai_gateway.phase2.change.proposal import payload_digest
from business_ai_gateway.phase2.change.types import ChangeKind
from erp_mcp_private_writer.com_base_identity import fingerprint_of_record, read_enrolled_base_fingerprint
from erp_mcp_private_writer.com_draft_executor import ExecutorRefusal, execute_create_draft
from erp_mcp_private_writer.com_manifest import (
    ComOperationManifest,
    PayloadPropertyBinding,
    PreparedComManifest,
    com_values_from_approved_payload,
    draft_payload_from_write_port,
)
from erp_mcp_private_writer.com_sta_lane import ComLaneError, ComLaneState, ComStaLane
from erp_mcp_private_writer.windows_com_lane import windows_com_sta_lane
from erp_mcp_s16.com_apply_port import S14ComDraftApplyPort
from erp_mcp_s16.contracts import ClaimToken, TargetScope
from erp_mcp_s16.fakes import FakeProposalPort
from erp_mcp_s15.read_interface import ReadIncomplete, ReferenceLookup, StoredDocument
from erp_mcp_s15.verifier import SUPPORTED_SHAPE, ExpectedReceipt, VerificationStatus, verify_receipt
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


def _bindings(refs) -> tuple:
    maps = {"currency": (("MDL", refs["cur"]),), "lines[0].vat_rate_code": (("VAT10", "НДС_10"),)}
    return tuple(PayloadPropertyBinding(source, target, "SetValue", "String", maps.get(source))
                 for source, target in PAYLOAD_TO_DESTINATION)


def _payload(refs, number: str) -> dict:
    return {
        "organization_ref": refs["org"], "counterparty_ref": refs["cpt"], "contract_ref": refs["ctr"],
        "supplier_document_number": number, "supplier_document_date": "2026-10-27",
        "currency": "MDL", "comment": "s19 live",
        "lines": [{"item_ref": refs["item"], "quantity": "2", "price": "10", "vat_rate_code": "VAT10",
                   "amount": "20", "vat_amount": "1.82"}]}


def _approved_change(refs, pin: str):
    """A CREATE_DRAFT proposed and approved through the real S16 services (in-memory registries)."""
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
    snapshot = propose(env, payload=_payload(refs, TAG + uuid.uuid4().hex[:8]))
    page = env.approval_service.open_preview(env.approver, env.session, snapshot.change_id, now=NOW)
    assert page.error is None, page.error
    env.session = env.idp.reauthenticate(env.session, page.value.decision_ref, NOW + timedelta(seconds=1),
                                         credential=env.test_credential)
    decided = env.approval_service.submit_decision(
        env.approver, env.session, page.value.decision_ref, "APPROVE", confirmation_text="",
        csrf_token=page.value.csrf_token, origin="https://127.0.0.1:8443",
        referer="https://127.0.0.1:8443/approval/", now=NOW + timedelta(seconds=2))
    assert decided.error is None, decided.error
    return env, snapshot


def _unstarted_lane(pin: str, password: str):
    cc, _ops = _modules()
    return windows_com_sta_lane(
        connection_string=lambda: f'File="{cc.guard()}";Usr="{cc.NARROW_USER}";Pwd="{password}";',
        expected_base_fingerprint=pin, expected_user_name=cc.NARROW_USER,
        expected_file_database_path=cc.guard(), read_base_fingerprint=read_enrolled_base_fingerprint)


def _port(lane, pin: str, bindings: tuple):
    return S14ComDraftApplyPort(lane=lane, expected_base_fingerprint=pin, bindings=bindings, destinations=DEST,
                                includes_vat_property="СуммаВключаетНДС", document_date=lambda: DOC_DATE)


def _forged(receipt, kind):
    proposal = copy.copy(receipt.proposal)
    object.__setattr__(proposal, "kind", kind)
    return replace(receipt, proposal=proposal)


def _claim_for(receipt):
    return ClaimToken("s19-forged-claim", receipt.change_id, receipt.version, receipt.approval.approval_digest)


def _count_invocations(monkeypatch) -> list:
    calls = []
    real = ComStaLane.invoke

    async def counted(self, operation):
        calls.append(1)
        return await real(self, operation)

    monkeypatch.setattr(ComStaLane, "invoke", counted)
    return calls


@pytest.mark.parametrize("field", ["payment_term", "settlement_currency", "settlement_type", "conditional_unit",
                                   "currency_payment", "deletion_mark", "owner"])
def test_i10_e42_port_refuses_forbidden_kinds_and_fields_with_zero_com_operations(monkeypatch, field):
    """I10: the product's own parsing and port refuse, with no lane call. No 1C base is opened. The field spellings
    are this test's names for the contract fields excluded by the design row. An unknown kind is refused twice over (the
    S16 proposal adapter of ``erp_mcp_s16/fakes.py`` and the product parser behind it); this does not separate them."""
    refs = {k: str(uuid.uuid4()) for k in ("org", "cpt", "ctr", "item", "cur")}
    pin = "0" * 64
    env, snapshot = _approved_change(refs, pin)
    receipt = env.store.get(snapshot.change_id)
    lane = _unstarted_lane(pin, "never-used")
    port = _port(lane, pin, _bindings(refs))
    calls = _count_invocations(monkeypatch)

    clean = dict(_payload(refs, "S19-1"), duplicate_override=None, expected_target_version=None)
    draft_payload_from_write_port(clean)  # positive twin of the parser
    for where in ("header", "line"):
        dirty = dict(clean, lines=[dict(clean["lines"][0])])
        (dirty if where == "header" else dirty["lines"][0])[field] = "x"
        with pytest.raises(ValueError, match="^COM_APPROVED_PAYLOAD_INVALID$"):
            draft_payload_from_write_port(dirty)
    def proposal_error(request_id: str, number: str, extra_fields: dict, **kind):
        return env.change_service.propose(env.requester, raw_create(
            request_id=request_id, payload=dict(_payload(refs, number), **extra_fields), **kind), now=NOW).error

    assert proposal_error("s19-clean", "S19-2", {}) is None  # twin: this in-scope payload is admitted
    assert proposal_error("s19-dirty", "S19-3", {field: "x"}) is ErrorCode.SCHEMA_INVALID
    for kind in (ChangeKind.POST, ChangeKind.UNPOST, ChangeKind.UPDATE_DRAFT):
        with pytest.raises(ValueError, match="^S16_COM_APPLY_SCOPE_OR_CLAIM_INVALID$"):
            port.apply(_forged(receipt, kind), _claim_for(receipt))
    for kind in ("DELETE", "PAYMENT"):  # the kind is the only difference from the CREATE_DRAFT twin that follows
        same = ("s19-" + kind, "S19-4" + kind, {})
        assert proposal_error(*same, kind=kind) is ErrorCode.SCHEMA_INVALID
        assert proposal_error(*same, kind="CREATE_DRAFT") is None
    extra = PayloadPropertyBinding(field, "h." + field, "SetValue", "String")
    with pytest.raises(ValueError, match="^COM_PAYLOAD_BINDING_COVERAGE_INVALID$"):
        _port(lane, pin, (*_bindings(refs), extra)).apply(receipt, _claim_for(receipt))
    assert calls == []
    with pytest.raises(ComLaneError):  # twin: the legitimate receipt does reach the (unstarted) lane
        port.apply(receipt, _claim_for(receipt))
    assert calls == [1]


def test_i6_e14_live_draft_port_leaves_unposted_and_refuses_post_and_unpost_without_com(
        onec, bracket, monkeypatch):  # noqa: F811
    """I6/E14 through ``S14ComDraftApplyPort`` on a real lane, as CT14_NARROW, inside one rolled-back transaction of
    the lane's own connection. The S16 change and approval services are the real ones with in-memory registries and
    begin-apply evidence. The writer account HAS the posting right in 1C (the positive control posts with it): the
    refusal comes from the port, which has no POST path, not from 1C. The forged receipts differ from the approved
    one only in the kind."""
    _cc, ops = _modules()
    pin = _enrolled_pin(onec)
    _admin, password = ops.prepare_user(ops.ROLES)
    env, snapshot = _approved_change(onec.refs, pin)
    lane = _unstarted_lane(pin, password)
    port = _port(lane, pin, _bindings(onec.refs))
    env.core.apply_port = port
    real_invoke = ComStaLane.invoke
    invocations = _count_invocations(monkeypatch)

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

    def posted_control(conn):
        source = _q(conn, f"ВЫБРАТЬ ПЕРВЫЕ 1 Д.Ссылка КАК Р ИЗ Документ.{PTU} КАК Д ГДЕ Д.Проведен "
                          "И Д.Дата >= ДАТАВРЕМЯ(2026,8,1) И Д.Дата < ДАТАВРЕМЯ(2026,9,1) УПОРЯДОЧИТЬ ПО Д.Дата")
        assert source.Следующий()
        doc = source.Р.ПолучитьОбъект().Скопировать()
        doc.CT14ИдентификаторИзменения = str(uuid.uuid4())
        doc.CT14ХешИзменения = "0" * 64
        doc.Записать(conn.РежимЗаписиДокумента.Запись)
        return sum(_registrar_rows(conn, _post(conn, doc)).values())

    def scenario():
        applied = env.change_service.apply(env.requester, snapshot.change_id, now=NOW + timedelta(seconds=3))
        assert applied.error is None, applied.error
        assert applied.value.status == "APPLIED" and len(invocations) == 1
        marker = str(snapshot.change_id)
        after_apply = json.loads(on_lane(lambda c: state(c, marker)))
        assert after_apply["posted"] is False and after_apply["rows"] == 0 and after_apply["registers"] > 10
        receipt = env.store.get(snapshot.change_id)
        for kind in (ChangeKind.POST, ChangeKind.UNPOST):
            with pytest.raises(ValueError, match="^S16_COM_APPLY_SCOPE_OR_CLAIM_INVALID$"):
                port.apply(_forged(receipt, kind), _claim_for(receipt))
        assert len(invocations) == 1, "a refused kind reached the COM lane"
        assert json.loads(on_lane(lambda c: state(c, marker))) == after_apply
        assert on_lane(posted_control) > 0, "positive control: the register scan sees nothing after a post"

    def rollback():
        if lane.state is ComLaneState.OPEN:  # a failed lane drops the transaction when it disconnects
            on_lane(lambda c: c.ОтменитьТранзакцию() or "rolled back")

    try:
        asyncio.run(lane.start())
        on_lane(lambda c: c.НачатьТранзакцию() or "begun")
        try:
            scenario()
        except BaseException as failure:
            try:
                rollback()
            except Exception as second:  # noqa: BLE001 - keep the original failure
                failure.add_note(f"rollback also failed: {type(second).__name__}")
            raise
        rollback()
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


# --------------------------------------------------------------------------------- I11: the product verifier on real 1C

CATALOG_OF = {"Organizations": "Организации", "Counterparties": "Контрагенты", "Contracts": "ДоговорыКонтрагентов",
              "Currencies": "Валюты", "Nomenclature": "Номенклатура"}
ORACLE_PATHS = {
    "organization_ref": "header.organization", "counterparty_ref": "header.counterparty",
    "contract_ref": "header.contract", "currency": "header.currency",
    "supplier_document_number": "header.incoming_number", "supplier_document_date": "header.incoming_date",
    "lines[0].item_ref": "line.nomenclature", "lines[0].quantity": "line.quantity", "lines[0].price": "line.price",
    "lines[0].amount": "line.amount", "lines[0].vat_rate_code": "line.vat_rate",
    "lines[0].vat_amount": "line.vat_amount"}


class OneCReceiptReader:
    """Field reader only: no comparison. ``src`` has no ``ReceiptReader`` for real 1C (a product gap)."""

    def __init__(self, conn):
        self.conn = conn

    def _object(self, manager, ref_text: str):
        guid = self.conn.NewObject("УникальныйИдентификатор", ref_text)
        return manager.ПолучитьСсылку(guid).ПолучитьОбъект()

    def _ref_text(self, value):
        return None if value.Пустая() else str(self.conn.XMLСтрока(value))

    def read_document(self, document_ref: str) -> StoredDocument:
        try:
            doc = self._object(getattr(self.conn.Документы, PTU), document_ref)
            if doc is None:
                raise ReadIncomplete
            xml = self.conn.XMLСтрока
            lines = []
            for index in range(doc.Товары.Количество()):
                row = doc.Товары.Получить(index)
                lines.append({"line.nomenclature": self._ref_text(row.Номенклатура), "line.quantity": row.Количество,
                              "line.price": row.Цена, "line.amount": row.Сумма,
                              "line.vat_rate": str(xml(row.СтавкаНДС)), "line.vat_amount": row.СуммаНДС})
            header = {"header.organization": self._ref_text(doc.Организация),
                      "header.counterparty": self._ref_text(doc.Контрагент),
                      "header.contract": self._ref_text(doc.ДоговорКонтрагента),
                      "header.currency": self._ref_text(doc.ВалютаДокумента),
                      "header.incoming_number": str(doc.НомерВходящегоДокумента),
                      "header.incoming_date": str(xml(doc.ДатаВходящегоДокумента))}
            return StoredDocument(header, tuple(lines), str(xml(doc.Дата)), str(doc.CT14ИдентификаторИзменения),
                                  str(doc.CT14ХешИзменения), bool(doc.Проведен), bool(doc.ПометкаУдаления),
                                  bool(doc.СуммаВключаетНДС), doc.СуммаДокумента)
        except ReadIncomplete:
            raise
        except Exception:
            raise ReadIncomplete from None

    def lookup_reference(self, catalog: str, ref_text: str) -> ReferenceLookup:
        try:
            item = self._object(getattr(self.conn.Справочники, CATALOG_OF[catalog]), ref_text)
            return ReferenceLookup(item is not None, None if item is None else bool(item.ПометкаУдаления))
        except Exception:
            raise ReadIncomplete from None


def _write_draft_from_parsed_payload(conn, refs):
    """Writer-port parser, then the product's values and manifest builders and the real executor. The payload is not
    approved by anyone: the digest they require is computed here by the test."""
    number, change_id = TAG + uuid.uuid4().hex[:8], str(uuid.uuid4())
    raw = dict(_payload(refs, number), duplicate_override=None, expected_target_version=None)
    payload, bindings = draft_payload_from_write_port(raw), _bindings(refs)
    digest = payload_digest(payload, None)
    manifest = PreparedComManifest.from_approved_payload(
        ComOperationManifest("CREATE_DRAFT", "Write", "PLAIN", None, None), "SetValue", payload, bindings,
        approved_payload_digest=digest, target_version=None).property_manifest_sha256()
    values = com_values_from_approved_payload(payload, bindings, approved_payload_digest=digest, target_version=None)
    result = execute_create_draft(conn, values, DEST, change_id=change_id, manifest_sha256=manifest,
                                  document_date=DOC_DATE, expected_total="20")
    # the expectation comes from the parsed payload and the reviewed bindings, never from a read
    flat = {**{k: v for k, v in raw.items() if k != "lines"}, **{f"lines[0].{k}": v for k, v in raw["lines"][0].items()}}
    expected = ExpectedReceipt(
        {ORACLE_PATHS[b.payload_path]: b.translate(flat[b.payload_path])
         for b in bindings if b.payload_path in ORACLE_PATHS},
        DOC_DATE.date().isoformat(), change_id, manifest, True)
    return result.document_ref, expected


def _declared_types() -> dict:
    """The writer's typing of each destination, from the reviewed destination set."""
    kinds = {**{p: "reference" for p, _ in DEST.references}, **{p: "enumeration" for p, _ in DEST.enumerations},
             **{p: "date" for p in DEST.dates}, **{p: "number" for p in DEST.numbers}}
    return {ORACLE_PATHS[source]: kinds.get(target, "identity_text")
            for source, target in PAYLOAD_TO_DESTINATION if source in ORACLE_PATHS}


def _verify(conn, ref: str, expected):
    return verify_receipt(OneCReceiptReader(conn), ref, expected, SUPPORTED_SHAPE,
                          writer_declared_types=_declared_types())


def _date_value(conn, digits: str):
    return conn.NewObject("ОписаниеТипов", "Дата").ПривестиЗначение(digits)


def _other(conn, catalog: str, current):
    found = _q(conn, f"ВЫБРАТЬ ПЕРВЫЕ 1 С.Ссылка КАК Р ИЗ Справочник.{catalog} КАК С "
                     "ГДЕ НЕ С.ЭтоГруппа И НЕ С.ПометкаУдаления И С.Ссылка <> &Т", Т=current)
    assert found.Следующий()
    return found.Р


def _distort_stored(conn, kind: str, ref: str) -> None:
    """Change the STORED document with a plain 1C write."""
    guid = conn.NewObject("УникальныйИдентификатор", ref)
    doc = getattr(conn.Документы, PTU).ПолучитьСсылку(guid).ПолучитьОбъект()
    row = doc.Товары.Получить(0)
    mode = conn.РежимЗаписиДокумента.Запись
    if kind == "quantity":
        row.Количество = 3
    elif kind == "price":
        row.Цена = 11
    elif kind == "amount":
        row.Сумма = 21
    elif kind == "vat_amount":
        row.СуммаНДС = 1.5
    elif kind == "counterparty":
        doc.Контрагент = _other(conn, "Контрагенты", doc.Контрагент)
    elif kind == "contract":
        doc.ДоговорКонтрагента = _other(conn, "ДоговорыКонтрагентов", doc.ДоговорКонтрагента)
    elif kind == "supplier_number":
        doc.НомерВходящегоДокумента = str(doc.НомерВходящегоДокумента) + "X"
    elif kind == "supplier_date":
        doc.ДатаВходящегоДокумента = _date_value(conn, "20261026000000")
    elif kind == "document_date":
        doc.Дата = _date_value(conn, "20261025120000")
    elif kind == "posted":
        source = _q(conn, f"ВЫБРАТЬ ПЕРВЫЕ 1 Д.Ссылка КАК Р ИЗ Документ.{PTU} КАК Д ГДЕ Д.Проведен "
                          "И Д.Товары.Номенклатура <> ЗНАЧЕНИЕ(Справочник.Номенклатура.ПустаяСсылка) "
                          "И Д.Дата >= ДАТАВРЕМЯ(2026,8,1) УПОРЯДОЧИТЬ ПО Д.Дата")
        assert source.Следующий()
        model = source.Р.ПолучитьОбъект()
        for name in ("Склад", "СчетУчетаРасчетовСКонтрагентом", "СчетУчетаРасчетовПоАвансам", "СпособЗачетаАвансов"):
            setattr(doc, name, getattr(model, name))
        model_row = model.Товары.Получить(0)
        row.СчетУчета, row.СчетУчетаНДС = model_row.СчетУчета, model_row.СчетУчетаНДС
        # fields the written draft does not carry and posting divides by
        doc.КурсВзаиморасчетов, doc.КратностьВзаиморасчетов = 1, 1
        row.ЕдиницаИзмерения, row.Коэффициент = model_row.ЕдиницаИзмерения, 1
        mode = conn.РежимЗаписиДокумента.Проведение
    doc.Записать(mode)


@pytest.mark.parametrize("kind,path", [
    ("quantity", "line.quantity"), ("price", "line.price"), ("amount", "line.amount"),
    ("vat_amount", "line.vat_amount"), ("counterparty", "header.counterparty"), ("contract", "header.contract"),
    ("supplier_number", "header.incoming_number"), ("supplier_date", "header.incoming_date"),
    ("document_date", "document.date"), ("posted", "document.posted")], ids=lambda v: v if "." not in v else "")
def test_i11_e9_live_product_verifier_judges_the_stored_document(onec, bracket, kind, path):  # noqa: F811
    """I11/E9: ``erp_mcp_s15.verifier.verify_receipt`` decides. The draft is written by the real executor from the
    payload parsed by the writer-port parser (digest computed by the test); the clean stored document is VERIFIED; after one plain 1C write that changes it, the status is
    not VERIFIED and a finding names the changed path. The reader is test code without comparisons. The verifier
    does not cover the comment, and its own reads are on the writing session (the draft is uncommitted). The session
    is CT14_NARROW; for the supplier number, supplier date and posted cases it is the administrator for draft, change
    and reads, because CT14_NARROW is refused by a configuration handler on those writes."""
    # these three writes run a 1C handler that needs rights the writer account does not have
    conn = onec.admin if kind in ("supplier_number", "supplier_date", "posted") else onec.narrow
    with rolled_back_txn(conn):
        ref, expected = _write_draft_from_parsed_payload(conn, onec.refs)
        clean = _verify(conn, ref, expected)
        assert clean.status is VerificationStatus.VERIFIED, (clean.status, clean.findings, clean.unverified_paths)
        _distort_stored(conn, kind, ref)
        result = _verify(conn, ref, expected)
        found = sorted({f.path for f in result.findings})
        print("\nI11_VERIFIER " + json.dumps({"case": kind, "status": result.status.value, "paths": found}))
        assert result.status is VerificationStatus.MISMATCH and path in found, (result.status, found)


def test_i11_e9_live_incomplete_read_is_inconclusive_never_verified(onec, bracket):  # noqa: F811
    """The draft is verified, then rolled back: reading the same reference fails in 1C and is INCONCLUSIVE."""
    narrow = onec.narrow
    with rolled_back_txn(narrow):
        ref, expected = _write_draft_from_parsed_payload(narrow, onec.refs)
        assert _verify(narrow, ref, expected).status is VerificationStatus.VERIFIED
    gone = _verify(narrow, ref, expected)
    assert gone.status is VerificationStatus.INCONCLUSIVE, gone.status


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

    The executor is reachable only through ``dispatch``, which is given EVERY admission answer and writes exactly when
    the ledger gives a new permission. The twin (a change of another company, same helpers, roles and connection
    setup) gets every permission and therefore a second document: a second permission for the first change would
    show in the same counters.

    NOT_RUN half: the ledger never records APPLY_UNKNOWN here; no runtime role reached that state. The round under
    STOP_ADMIT does NOT isolate the lost-reply protection (the switch itself refuses begin_apply there).
    Stated limits: the 1C payload and the ledger payload are different fixtures, joined only by the change id used as
    the document marker; the ledger base fingerprint is synthetic; the deadline is moved by the superuser.

    Expected refusals, from the SQL (db/phase2):
      claim again        FORBIDDEN_TRANSITION    027_private_writer_admission_schema.sql:7618-7619 (execution_state
                                                 is no longer NOT_STARTED)
      admit again        replay, not new         030_private_writer_consolidation.sql:357-364 (call id already has an
                                                 attempt); state POSSIBLY_EXECUTING is set at 030:589
      begin, new call    CALL_IDENTITY_CONFLICT  030:936-949 (token CONSUMED, call id differs)
      begin, STOP_ADMIT  KILL_SWITCH_ACTIVE      030:910 -> 004_change_ledger.sql:431 (before the token is read)
      second, same base  LOCK_BUSY               027:7695-7698 (writer lease of the base is taken)
      OFF                RECOVERY_NOT_READY      027:8432, because a record is still APPLYING
                                                 (has_unresolved, 027:10511-10516); the passed deadline changes nothing
    """
    w, admin = world, world.admin
    narrow = onec.narrow
    role = "business_ai_private_writer"
    first_cell, twin_cell = CELLS[0], CELLS[2]
    record = "jsonb_populate_record(NULL::change_ledger.private_writer_identity_v1,$1::jsonb)"
    admit_sql = f"SELECT to_jsonb(change_ledger.private_writer_admit_v1({record},$2::text,$3::bigint))"
    counting = WriteCountingConnection(LostResponseConnection(narrow))

    async def dispatch(conn, change: dict, answer: dict) -> str:
        """The only way to the executor. A NEW permission is taken through the writer's COM-entry marks and written."""
        if not answer["newly_admitted"]:
            return "replay:" + answer["state"]
        marks = (change["identity"], uuid.UUID(answer["dispatch_cas_id"]), *change["serving"])
        for name in ("private_writer_mark_invoking_v1", "private_writer_begin_com_entry_v1"):
            await writer_call(conn, change["scope"],
                              f"SELECT to_jsonb(change_ledger.{name}({record},$2::uuid,$3::text,$4::bigint))", *marks)
        values, digest = draft_values(onec, TAG + uuid.uuid4().hex[:8])
        with pytest.raises(ExecutorRefusal) as lost:
            make_port(counting, values, digest, str(change["cid"]))()
        assert lost.value.outcome_unknown is True
        return "NEW_PERMISSION"

    async def writer_call(conn, scope, sql, *args):
        async with conn.transaction():
            await conn.execute(f'SET LOCAL ROLE "{role}"')
            await conn.fetchval("SELECT set_config('change_ledger.tenant_id',$1,true),"
                                "set_config('change_ledger.company_id',$2,true)", *scope)
            return await conn.fetchval(sql, *args)

    async def claim_on(conn, scope, change):
        try:
            async with conn.transaction():
                await conn.fetchval("SELECT change_ledger.set_scope($1,$2)", *scope)
                token = await conn.fetchval(row_call("claim", 6), *scope, change, None, grant_id(scope), 1, False,
                                            False)
            return "PERMITTED", json.loads(token)
        except asyncpg.PostgresError as error:
            return str(error).splitlines()[0], None

    async def begin_on(conn, scope, token_id, call_id, session):
        try:
            async with conn.transaction():
                await conn.fetchval("SELECT change_ledger.set_scope($1,$2)", *scope)
                await conn.fetchval(row_call("change_ledger_begin_apply_v1", 4), *scope, token_id, call_id,
                                    M039_WRITER_HOST, session)
            return "PERMITTED"
        except asyncpg.PostgresError as error:
            return str(error).splitlines()[0]

    async def admit_on(conn, change: dict) -> str:
        try:
            answer = json.loads(await writer_call(conn, change["scope"], admit_sql, change["identity"],
                                                  *change["serving"]))
        except asyncpg.PostgresError as error:
            return str(error).splitlines()[0]
        return await dispatch(conn, change, answer)

    password = secrets.token_hex(16)
    conns, logins = [], {}
    permits = "SELECT count(*) FROM change_ledger.dispatch_permits"
    attempts = "SELECT count(*) FROM change_ledger.dispatch_attempts"
    record_state = "SELECT execution_state FROM change_ledger.records WHERE change_id=$1"

    async def legitimate(cell) -> dict:
        """One change from approval to the write, through the same helpers the retries use."""
        scope = cell[:2]
        wri, wrk, chk, kid = actor("wri", scope), actor("wrk", scope), actor("chk", scope), signer(cell)
        requester, writer = logins[actor("req", scope)][0], logins[pw_login(cell)][0]
        cid = await _approved(w, cell)
        answer, token = await claim_on(requester, scope, cid)
        assert answer == "PERMITTED", answer
        token_id, generation, call_id = uuid.UUID(token["token_id"]), int(token["generation"]), uuid.uuid4()
        await _as(w, scope, wri, "observe_target", token_id, FP[cell], "CLONE")
        assert await begin_on(requester, scope, token_id, call_id, "sess") == "PERMITTED"
        intent = json.loads(await _as(w, scope, wrk, "private_writer_dispatch_intent_for_call_v1", call_id, row=True))
        head = json.loads(await _as(w, scope, chk, "ledger_head"))
        at = datetime.now(UTC)
        payload = await admin.fetchval("SELECT change_ledger.checkpoint_payload($1,$2,$3,$4,$5,$6,'REAL','sink-1')",
                                       *scope, head["seq"], head["head_hash"], at, kid)
        await _as(w, scope, chk, "record_checkpoint", head["seq"], head["head_hash"], "REAL", "sink-1", kid,
                  sign_hex(kid, payload), at, True)
        checkpoint = await admin.fetchval(
            "SELECT max(seq) FROM change_ledger.checkpoints WHERE tenant_id=$1 AND company_id=$2", *scope)
        signed = hashlib.sha256(f"{cid}:{generation}:{checkpoint}".encode()).hexdigest()
        await _as(w, scope, wrk, "private_writer_issue_permit_v1", cid, generation,
                  uuid.UUID(intent["dispatch_intent_id"]), uuid.uuid4(), kid, KEY_VERSION,
                  sign_hex(kid, "change-ledger-permit|v1|" + signed), row=True)
        await _as(w, scope, wri, "verify_dispatch_payload", cid, generation,
                  canonical_json(payload_of(org_of(cell))))
        instance = str(uuid.uuid4())
        state = json.loads(await w.run(
            pw_login(cell), "SELECT to_jsonb(change_ledger.private_writer_startup_recovery_state_v1($1))", instance,
            scope=scope, forged=scope, set_role=role))
        identity = await _m039_admission_identity(L(w.db), cid, call_id)
        identity["change_id"], identity["call_id"] = str(identity["change_id"]), str(identity["call_id"])
        change = {"scope": scope, "cid": cid, "token_id": token_id, "serving": (instance, int(state["service_epoch"])),
                  "identity": json.dumps(identity)}
        assert await admit_on(writer, change) == "NEW_PERMISSION"
        return change

    with rolled_back_txn(narrow):
        before = count_receipts(narrow)
        try:
            for cell in (first_cell, twin_cell):
                for login in (actor("req", cell[:2]), pw_login(cell)):
                    await admin.execute(f"ALTER ROLE {login} PASSWORD '{password}'")
                    logins[login] = []
                    for _ in range(2):
                        conns.append(await asyncpg.connect(w.db.dsn, user=login, password=password,
                                                           database=w.db.name))
                        logins[login].append(conns[-1])

            v = await legitimate(first_cell)
            scope, cid = v["scope"], v["cid"]
            requester, writer = logins[actor("req", scope)], logins[pw_login(first_cell)]
            assert counting.creates == 1 and count_receipts(narrow) == before + 1

            async def retry_round(begin_code: str) -> None:
                seen = {"claim": set(), "admit": set(), "begin_apply": set()}

                async def claim(conn):
                    return (await claim_on(conn, scope, cid))[0]

                async def begin():
                    return await begin_on(requester[0], scope, v["token_id"], uuid.uuid4(), "sess-retry")

                for _ in range(3):
                    seen["claim"].add(await claim(requester[0]))
                    seen["admit"].add(await admit_on(writer[0], v))
                    seen["begin_apply"].add(await begin())
                seen["claim"].update(await asyncio.gather(claim(requester[0]), claim(requester[1])))
                seen["admit"].update(await asyncio.gather(admit_on(writer[0], v), admit_on(writer[1], v)))
                print("\nI7_RETRIES " + str({k: sorted(x) for k, x in seen.items()}))
                assert seen == {"claim": {"FORBIDDEN_TRANSITION"}, "admit": {"replay:POSSIBLY_EXECUTING"},
                                "begin_apply": {begin_code}}

            await retry_round("CALL_IDENTITY_CONFLICT")
            assert await admin.fetchval(record_state, cid) == "APPLYING"
            assert (await admin.fetchval(permits), await admin.fetchval(attempts)) == (1, 1)
            assert counting.creates == 1 and count_receipts(narrow) == before + 1
            assert read_one(narrow, str(cid))["marker"] == str(cid)  # independent lookup by marker: exactly one

            second = await _approved(w, first_cell, target="doc-second", key="c" * 64, request="req-second")
            answer = (await claim_on(requester[0], scope, second))[0]
            print("\nI7_SECOND_CHANGE same_base=" + answer)
            assert answer == "LOCK_BUSY"

            twin = await legitimate(twin_cell)  # every permission is new here, so a second document appears
            assert counting.creates == 2 and count_receipts(narrow) == before + 2
            assert read_one(narrow, str(twin["cid"]))["marker"] == str(twin["cid"])

            # control first: OFF already refuses before the deadline moves, so the deadline is NOT the reason
            ops_login = actor("ops", scope)
            await _as(w, scope, ops_login, "kill_switch", "STOP_ADMIT")
            with pytest.raises(asyncpg.PostgresError, match="^RECOVERY_NOT_READY"):
                await _as(w, scope, ops_login, "kill_switch", "OFF")
            moved = await admin.execute("UPDATE change_ledger.call_deadlines SET hard_deadline_at="
                                        "clock_timestamp()-interval '1 second' WHERE change_id=$1", cid)
            assert moved == "UPDATE 1"
            with pytest.raises(asyncpg.PostgresError, match="^RECOVERY_NOT_READY"):
                await _as(w, scope, ops_login, "kill_switch", "OFF")
            assert await admin.fetchval(record_state, cid) == "APPLYING"
            await retry_round("KILL_SWITCH_ACTIVE")
            assert counting.creates == 2 and count_receipts(narrow) == before + 2
        finally:
            for conn in conns:
                conn.terminate()
