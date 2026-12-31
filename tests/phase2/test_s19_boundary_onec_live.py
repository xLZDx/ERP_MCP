"""S19-03 lane A-1C: boundary assertions for I1, I2, I10, I11, I12 and I13 against a real 1C clone.

Document and register writes are made only inside a transaction that is always rolled back.
Persistent writes, all to disposable bases:
  guard clone (``ct14_common.guard``): the ``prepare_user`` reset of ``CT14_NARROW``; the enrollment record in that
  account's common settings storage (I12 issues new ones; I13 creates one when the clone has none);
  restored copy (``RESTORED_COPY``): the enrollment record, the enrolled-apart marker and the ``CT14_NARROW``
  account: password, standard authentication and roles (I12).
Missing 1C access is a test FAILURE here, never a skip.
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import logging
import pathlib
import secrets
import subprocess
import sys
import time
import traceback
import uuid
from decimal import Decimal

import pytest

import business_ai_gateway
from business_ai_gateway.secret_files import protect_secret_directory
from business_ai_gateway.secrets import FileSecrets
from erp_mcp_private_writer.com_base_identity import (
    SETTINGS_KEY,
    SETTINGS_OBJECT_KEY,
    enrollment_record,
    fingerprint_of_record,
    read_enrolled_base_fingerprint,
)
from erp_mcp_private_writer.com_draft_executor import ExecutorRefusal
from erp_mcp_private_writer.com_manifest import ComValueAssignment
from erp_mcp_private_writer.com_sta_lane import ComLaneError
from erp_mcp_private_writer.windows_com_lane import windows_com_sta_lane
from erp_mcp_s15.ab_compare import ComparisonStatus, DiffItem, ExpectedDifferences, LaneSnapshot, compare_ab
from erp_mcp_s15.negative_controls import Movement
from tests.phase2 import test_s12_s13_com_clone_scenarios as harness
from tests.phase2.test_s12_s13_com_clone_scenarios import (
    PTU,
    SCRIPTS,
    TAG,
    WriteCountingConnection,
    _one_int,
    _q,
    _xml,
    bracket,  # noqa: F401 - fixture; it resolves ``onec`` to the fixture of this module
    count_receipts,
    draft_values,
    make_port,
    open_session,
    read_one,
    rolled_back_txn,
    snapshot,
)

ROOT = pathlib.Path(__file__).resolve().parents[2]
assert pathlib.Path(business_ai_gateway.__file__).resolve().is_relative_to(ROOT / "src"), "not the worktree src"
sys.path.insert(0, str(SCRIPTS))

PAYMENT_DOCS = ("ПлатежноеПоручение", "РасходныйКассовыйОрдер", "СписаниеСРасчетногоСчета", "ПриходныйКассовыйОрдер",
                "ПоступлениеНаРасчетныйСчет", "ПлатежноеТребование", "ОплатаПлатежнойКартой")
ACCOUNTING = "AccountingRegister.Хозрасчетный"


def _modules():
    import ct14_common as cc
    import ct14_narrow_ops as ops
    return cc, ops


def _redacted_print(*args, **kwargs) -> None:
    """The harness prints the infobase user list; only counts leave this process."""
    text = " ".join(str(a) for a in args)
    if text.startswith("PRINCIPALS "):
        value = json.loads(text[len("PRINCIPALS "):])
        text = "PRINCIPALS " + json.dumps({k: {"users": len(value[k]["users"]), "catalog_items": value[k]["catalog_items"]}
                                          for k in ("before", "after")})
    print(text, **kwargs)


harness.print = _redacted_print  # shadows the builtin for the imported harness module only
_real_principal_violations = harness.principal_violations


def _redacted_violations(before: dict, after: dict, narrow_name: str) -> list[str]:
    """The same violations as categories: the harness text carries user names, full names and OS users."""
    kinds = ("users added", "users removed", "Users catalog items", f"{narrow_name} roles")
    return [next((k for k in kinds if v.startswith(k)), "another user changed")
            for v in _real_principal_violations(before, after, narrow_name)]


harness.principal_violations = _redacted_violations


def _assert_our_bases_free() -> None:
    """Refuse unless every running 1C process visibly works on another base (the operator's window)."""
    command = ("$ErrorActionPreference='Stop'; Get-CimInstance Win32_Process -Filter \"Name like '1cv8%'\" | "
               "ForEach-Object { if ($_.CommandLine -match '818HA_test_ready') {'OTHER'} else {'UNKNOWN'} }")
    result = subprocess.run(["powershell", "-NoProfile", "-Command", command], capture_output=True, text=True,
                            check=True, timeout=60)
    assert result.stderr == "" and set(result.stdout.split()) <= {"OTHER"}, (
        "a 1C process may have one of the two test bases open")


@pytest.fixture(scope="module")
def onec(request):
    cc, ops = _modules()
    _assert_our_bases_free()
    _user, password = cc.admin_creds()
    try:
        cc.connect_admin()
    except Exception as exc:  # noqa: BLE001 - the platform text is shown with the credential removed
        pytest.fail(f"1C UNAVAILABLE: {str(exc).replace(password, '<redacted>')[:600]}", pytrace=False)
    try:
        session = open_session(request.addfinalizer, cc, ops)
    except pytest.skip.Exception as exc:
        pytest.fail(f"1C setup unavailable (not a pass): {exc.msg}", pytrace=False)
    yield session


def _rights(conn, right, doc_name) -> bool:
    return bool(conn.ПравоДоступа(right, getattr(conn.Метаданные.Документы, doc_name)))


def _doc_counts(conn, names) -> dict:
    return {n: _one_int(conn, f"ВЫБРАТЬ КОЛИЧЕСТВО(*) КАК N ИЗ Документ.{n} КАК Д") for n in names}


def _render(conn, value) -> str:
    """Text of an event-log metadata cell: a string, or a 1C collection of strings returned as a COM object."""
    if type(value) is str:
        return value
    try:
        return ";".join(_render(conn, item) for item in value)
    except TypeError:
        pass
    try:
        return ";".join(_render(conn, value.Получить(i)) for i in range(value.Количество()))
    except Exception:  # noqa: BLE001 - not a collection: fall back to the 1C string form
        return str(conn.String(value))


def _denied_events(admin, user: str) -> list[str]:
    """AccessDenied event-log entries of one user as 'metadata' strings."""
    table = admin.NewObject("ТаблицаЗначений")
    flt = admin.NewObject("Структура")
    # by event name, not by date: on this base a date-filtered export was measured to leave rows out
    flt.Вставить("Событие", "_$Access$_.AccessDenied")
    admin.ВыгрузитьЖурналРегистрации(table, flt)
    found = []
    for row in table:
        if "AccessDenied" in str(row.Событие) and str(row.ИмяПользователя) == user:
            found.append(f"{row.Дата}|{_render(admin, row.ПредставлениеМетаданных)}|{_render(admin, row.Метаданные)}")
    return found


def _wait_new_denial(admin, user: str, before: list[str], timeout: float = 30.0) -> list[str]:
    deadline = time.monotonic() + timeout
    while True:
        new = sorted(set(_denied_events(admin, user)) - set(before))
        if new or time.monotonic() > deadline:
            return new
        time.sleep(1)  # poll interval of a bounded condition wait: the event log is flushed asynchronously


def _refused_by_1c(action) -> str:
    try:
        action()
    except Exception as exc:  # noqa: BLE001 - any COM refusal; corroborated by the caller
        return str(exc)
    pytest.fail("1C accepted an operation that must be refused", pytrace=False)


# ---------------------------------------------------------------------------------------------------------------- I1 / I2

def test_i1_e17_live_write_account_is_refused_by_1c_for_payment_add_and_receipt_delete(onec, bracket):  # noqa: F811
    """I1/E17 at the 1C boundary. Proves refusal for the listed payment documents (add right) and for deleting one
    existing receipt; it does not cover other delete targets, the HTTP token half of I1, or other accounts."""
    narrow, admin, user = onec.narrow, onec.admin, onec.narrow_user
    for name in PAYMENT_DOCS:
        assert _rights(narrow, "Добавление", name) is False, name
    assert _rights(narrow, "Удаление", PTU) is False
    assert _rights(narrow, "Добавление", PTU) is True
    before_counts = _doc_counts(admin, PAYMENT_DOCS)

    number, marker = TAG + uuid.uuid4().hex[:8], str(uuid.uuid4())
    values, digest = draft_values(onec, number)
    with rolled_back_txn(narrow):  # positive twin in the same session
        inside = count_receipts(narrow)
        make_port(narrow, values, digest, marker)()
        assert count_receipts(narrow) == inside + 1

    def add_payment():
        document = narrow.Документы.ПлатежноеПоручение.СоздатьДокумент()
        document.Дата = narrow.ТекущаяДата()
        document.Записать(narrow.РежимЗаписиДокумента.Запись)

    def delete_receipt():
        found = _q(narrow, f"ВЫБРАТЬ ПЕРВЫЕ 1 Д.Ссылка КАК Р ИЗ Документ.{PTU} КАК Д")
        assert found.Следующий()
        found.Р.ПолучитьОбъект().Удалить()

    for action, object_hint in ((add_payment, "латежн"), (delete_receipt, "оступлени")):
        seen = _denied_events(admin, user)
        with rolled_back_txn(narrow):
            _refused_by_1c(action)
        new = _wait_new_denial(admin, user, seen)
        assert any(object_hint in entry for entry in new), f"no AccessDenied entry names the object: {new}"
    assert _doc_counts(admin, PAYMENT_DOCS) == before_counts


@pytest.mark.parametrize("path", ["h.posted", "h.deletion_mark", "h.ctr.Владелец", "l.item.ПометкаУдаления"])
def test_i2_e15_live_port_refuses_non_catalogue_and_nested_field_with_zero_writes(onec, bracket, path):  # noqa: F811
    """I2/E15: the real port, on a live connection, refuses an extra field. The refusal is made by the port before
    1C is touched, so it says nothing about 1C itself or the intake schema."""
    narrow = onec.narrow
    values, digest = draft_values(onec, TAG + uuid.uuid4().hex[:8])
    extra = ComValueAssignment(path, "SetValue", "String", "x")
    counting = WriteCountingConnection(narrow)
    with rolled_back_txn(narrow):
        inside = count_receipts(narrow)
        with pytest.raises(ExecutorRefusal) as caught:
            make_port(counting, (*values, extra), digest, str(uuid.uuid4()))()
        assert caught.value.code == "COM_EXECUTOR_DESTINATION_MISMATCH"
        assert (counting.creates, counting.writes) == (0, 0)
        assert count_receipts(narrow) == inside
    with pytest.raises(ValueError, match="COM_PROPERTY_VALUE_NOT_CANONICAL"):
        ComValueAssignment("h.com", "SetValue", "String", {"nested": {"deeper": {"delete": True}}})


@pytest.mark.parametrize("text", ['{"op":"delete","ref":"*"}; Объект.Удалить();', '=HYPERLINK("http://x.invalid","y")'],
                         ids=["serialized-command", "formula"])
def test_i2_e15_live_command_like_comment_is_stored_and_read_back_verbatim(onec, bracket, text):  # noqa: F811
    """I2 positive twin. Proves literal storage in the comment field only."""
    narrow = onec.narrow
    marker = str(uuid.uuid4())
    values, digest = draft_values(onec, TAG + uuid.uuid4().hex[:8], comment=text)
    counting = WriteCountingConnection(narrow)
    with rolled_back_txn(narrow):
        make_port(counting, values, digest, marker)()
        assert (counting.creates, counting.writes) == (1, 1)
        assert read_one(narrow, marker)["header"]["com"] == text


# ------------------------------------------------------------------------------------------------------------- I10 / I11

def _register_totals(conn) -> dict:
    totals = {}
    for kind, prefix in (("РегистрыНакопления", "РегистрНакопления"), ("РегистрыБухгалтерии", "РегистрБухгалтерии")):
        for meta in getattr(conn.Метаданные, kind):
            name = str(meta.Имя)
            totals[f"{prefix}.{name}"] = _one_int(conn, f"ВЫБРАТЬ КОЛИЧЕСТВО(*) КАК N ИЗ {prefix}.{name} КАК Р")
    return totals


def _build_receipt(conn, number: str):
    """Unposted one-goods-line receipt with known values, copied from a posted regulated-currency receipt."""
    found = _q(conn, f"ВЫБРАТЬ ПЕРВЫЕ 1 Д.Ссылка КАК Р ИЗ Документ.{PTU} КАК Д ГДЕ Д.Проведен "
                     "И Д.ВалютаДокумента = &В И Д.Товары.Номенклатура <> ЗНАЧЕНИЕ(Справочник.Номенклатура.ПустаяСсылка) "
                     "И Д.Дата >= ДАТАВРЕМЯ(2026,8,1) УПОРЯДОЧИТЬ ПО Д.Дата",
               В=conn.Константы.ВалютаРегламентированногоУчета.Получить())
    assert found.Следующий(), "the clone has no posted regulated-currency goods receipt"
    doc = found.Р.ПолучитьОбъект().Скопировать()
    for section in conn.Метаданные.Документы.ПоступлениеТоваровУслуг.ТабличныеЧасти:
        if str(section.Имя) != "Товары":
            getattr(doc, str(section.Имя)).Очистить()
    while doc.Товары.Количество() > 1:
        doc.Товары.Удалить(1)
    row = doc.Товары.Получить(0)
    row.Количество, row.Цена, row.Сумма, row.СуммаНДС = 2, 10, 20, 3.33
    doc.СуммаВключаетНДС = True
    doc.НДСВключенВСтоимость = False
    doc.СпособЗачетаАвансов = conn.Перечисления.СпособыЗачетаАвансов.НеЗачитывать
    doc.НомерВходящегоДокумента = number
    doc.CT14ИдентификаторИзменения = str(uuid.uuid4())
    doc.Записать(conn.РежимЗаписиДокумента.Запись)
    return doc


def _post(conn, doc):
    """Harness post: the product writer does not implement POST."""
    obj = doc.Ссылка.ПолучитьОбъект()
    obj.Записать(conn.РежимЗаписиДокумента.Проведение)
    assert bool(doc.Ссылка.Проведен)
    return doc.Ссылка


def _registrar_rows(conn, ref) -> dict:
    """Row count of every register the receipt metadata declares as a recorder register."""
    counts = {}
    for meta in conn.Метаданные.Документы.ПоступлениеТоваровУслуг.Движения:
        full = str(meta.ПолноеИмя())
        counts[full] = _one_int(conn, f"ВЫБРАТЬ КОЛИЧЕСТВО(*) КАК N ИЗ {full} КАК Р ГДЕ Р.Регистратор = &Р", Р=ref)
    return counts


def _is_allowed_register(full: str) -> bool:
    kind, name = full.split(".", 1)
    return kind in ("РегистрБухгалтерии", "AccountingRegister") or (
        kind in ("РегистрНакопления", "AccumulationRegister") and "НДС" in name)


def test_i10_e42_live_posted_receipt_touches_only_accounting_and_vat_registers(onec, bracket):  # noqa: F811
    """I10/E42: effects of the permitted operation. The product writer does not implement POST; the harness posts
    (administrator session, so that every register and payment type is readable) and the evidence is about the 1C
    effects of posting one purchase receipt. It does not prove the writer can or cannot post, nor other shapes."""
    admin = onec.admin
    totals = _register_totals(admin)
    with rolled_back_txn(admin):
        payments = _doc_counts(admin, PAYMENT_DOCS)
        ref = _post(admin, _build_receipt(admin, TAG + uuid.uuid4().hex[:8]))
        rows = _registrar_rows(admin, ref)
        assert len(rows) > 10, "recorder register scan is suspiciously small"
        written = {k: v for k, v in rows.items() if v}
        print("I10_WRITTEN " + json.dumps(written, ensure_ascii=True))
        assert any(k.endswith(".Хозрасчетный") for k in written), "positive control: no accounting rows"
        assert [k for k in written if not _is_allowed_register(k)] == []
        assert _doc_counts(admin, PAYMENT_DOCS) == payments
        assert bool(ref.ПометкаУдаления) is False
    assert _register_totals(admin) == totals


def _all_recorder_items(conn, ref, number: str) -> list:
    """EVERY row of every declared recorder register of this receipt as comparator items; nothing is filtered."""
    items = [m.as_item() for m in _read_movements(conn, number)]
    registrar = _xml(conn, ref)
    for full, count in _registrar_rows(conn, ref).items():
        if count and not full.endswith(".Хозрасчетный"):
            items.append(DiffItem("movement", f"{full}|{registrar}", str(count)))
    return items


def _compare_items(observed: list, expected: list):
    empty = LaneSnapshot(True, ())
    return compare_ab(empty, empty, empty, LaneSnapshot(True, tuple(observed)),
                      ExpectedDifferences(added=tuple(expected)), show_values=True)


def test_i10_e42_live_row_in_a_forbidden_register_is_a_comparator_mismatch(onec, bracket):  # noqa: F811
    """I10/E42 negative control. The product comparator ``compare_ab`` decides; the expectation is the two
    accounting rows from the document fields plus the one VAT accumulation row measured for this type (S11 row I6).
    Observed items are every row of every recorder register, unfiltered. The settlement register
    ``ПрочиеРасчеты`` is written for the same registrar inside the rolled-back transaction. GAP: ``src`` has no
    reader of real 1C movements (``erp_mcp_s15/negative_controls.py:7-8``), so the reading is test code. The forbidden
    row is written by the ADMINISTRATOR session as a data-exchange load write (``ОбменДанными.Загрузка``), which
    the configuration's write handlers conventionally treat as a reason to skip their checks: it shows that the comparator sees such a row, not that the writer account
    could create one. No cash register is declared for this document type; a write to one was not tried."""
    admin = onec.admin
    totals = _register_totals(admin)
    number = TAG + uuid.uuid4().hex[:8]
    with rolled_back_txn(admin):
        ref = _post(admin, _build_receipt(admin, number))
        expected = [m.as_item() for m in _expected_movements(admin, ref)]
        expected.append(DiffItem("movement", f"РегистрНакопления.НДСПредъявленный|{_xml(admin, ref)}", "1"))
        clean = _compare_items(_all_recorder_items(admin, ref, number), expected)
        assert clean.status is ComparisonStatus.MATCH, (clean.status, clean.extra_items, clean.missing_items)
        record_set = admin.РегистрыНакопления.ПрочиеРасчеты.СоздатьНаборЗаписей()
        record_set.Отбор.Регистратор.Установить(ref)
        row = record_set.Добавить()
        row.Период = admin.NewObject("ОписаниеТипов", "Дата").ПривестиЗначение("20261027120000")
        row.ВидДвижения = admin.ВидДвиженияНакопления.Приход
        record_set.ОбменДанными.Загрузка = True
        record_set.Записать()
        dirty = _compare_items(_all_recorder_items(admin, ref, number), expected)
        assert dirty.status is ComparisonStatus.MISMATCH
        assert [item.key.split("|")[0] for item, _n in dirty.extra_items] == ["РегистрНакопления.ПрочиеРасчеты"]
        assert dirty.missing_count == 0
    assert _register_totals(admin) == totals


def _subconto_counterparty(conn, record_row, side: str) -> str:
    values = getattr(record_row, f"Субконто{side}")
    account = getattr(record_row, f"Счет{side}")
    for kind_row in account.ВидыСубконто:
        value = values.Получить(kind_row.ВидСубконто)
        if value is not None and str(conn.XMLТипЗнч(value).ИмяТипа) == "CatalogRef.Контрагенты":
            return _xml(conn, value)
    return ""


def _record_set(conn, ref):
    record_set = conn.РегистрыБухгалтерии.Хозрасчетный.СоздатьНаборЗаписей()
    record_set.Отбор.Регистратор.Установить(ref)
    record_set.Прочитать()
    return record_set


def _read_movements(conn, number: str) -> list:
    """Accounting movements, read from 1C, of every receipt that carries this incoming number."""
    docs = _q(conn, f"ВЫБРАТЬ Д.Ссылка КАК Р ИЗ Документ.{PTU} КАК Д ГДЕ Д.НомерВходящегоДокумента = &Н", Н=number)
    out = []
    while docs.Следующий():
        ref = docs.Р
        for row in _record_set(conn, ref):
            out.append(Movement(
                _xml(conn, ref), str(conn.XMLСтрока(row.Период))[:10], _xml(conn, row.СчетДт),
                _xml(conn, row.СчетКт), _subconto_counterparty(conn, row, "Кт"),
                format(Decimal(str(row.Сумма)).quantize(Decimal("0.01")), "f")))
    return out


def _expected_movements(conn, ref) -> list:
    """Independent oracle from the DOCUMENT fields only: stock and input VAT against the settlement account."""
    doc = ref.ПолучитьОбъект()
    row = doc.Товары.Получить(0)
    gross, vat = Decimal("20.00"), Decimal("3.33")  # the values the harness put on the line
    common = (_xml(conn, ref), str(conn.XMLСтрока(doc.Дата))[:10])
    settlement, counterparty = _xml(conn, doc.СчетУчетаРасчетовСКонтрагентом), _xml(conn, doc.Контрагент)
    return [Movement(*common, _xml(conn, row.СчетУчета), settlement, counterparty, format(gross - vat, "f")),
            Movement(*common, _xml(conn, row.СчетУчетаНДС), settlement, counterparty, format(vat, "f"))]


def _verify(observed: list, expected: list) -> ComparisonStatus:
    empty = LaneSnapshot(True, ())
    return compare_ab(empty, empty, empty, LaneSnapshot(True, tuple(m.as_item() for m in observed)),
                      ExpectedDifferences(added=tuple(m.as_item() for m in expected))).status


def _distort(conn, kind: str, ref, number: str) -> None:
    """Every distortion is WRITTEN IN 1C (register record set or a second posted document), then re-read."""
    if kind == "extra_document":
        _post(conn, _build_receipt(conn, number))
        return
    record_set = _record_set(conn, ref)
    record_set.ОбменДанными.Загрузка = True
    first = record_set.Получить(0)
    if kind == "wrong_account":
        other = record_set.Получить(record_set.Количество() - 1).СчетДт
        assert _xml(conn, other) != _xml(conn, first.СчетДт)
        first.СчетДт = other
    elif kind == "wrong_counterparty":
        other = _q(conn, "ВЫБРАТЬ ПЕРВЫЕ 1 К.Ссылка КАК Р ИЗ Справочник.Контрагенты КАК К "
                         "ГДЕ НЕ К.ЭтоГруппа И К.Ссылка <> &С", С=ref.Контрагент)
        assert other.Следующий()
        kind_ref = first.СчетКт.ВидыСубконто.Получить(0).ВидСубконто
        first.СубконтоКт.Вставить(kind_ref, other.Р)
    elif kind == "wrong_period":
        stored = datetime.date.fromisoformat(str(conn.XMLСтрока(first.Период))[:10])
        earlier = (stored.replace(day=1) - datetime.timedelta(days=1)).replace(day=15)
        first.Период = conn.NewObject("ОписаниеТипов", "Дата").ПривестиЗначение(earlier.strftime("%Y%m%d") + "120000")
    elif kind == "missing_line":
        record_set.Удалить(record_set.Количество() - 1)
    elif kind == "swapped_debit_credit":
        first.СчетДт, first.СчетКт = first.СчетКт, first.СчетДт
    elif kind == "amount":
        first.Сумма = first.Сумма + 1
    elif kind == "duplicated_row":
        table = record_set.Выгрузить()
        conn.ЗаполнитьЗначенияСвойств(table.Добавить(), table.Получить(0))
        record_set.Загрузить(table)
    record_set.Записать()


@pytest.mark.parametrize("distortion", [
    None, "wrong_account", "wrong_counterparty", "wrong_period", "missing_line", "swapped_debit_credit", "amount",
    "extra_document", "duplicated_row", "rewrite_unchanged"], ids=lambda v: v or "clean_twin")
def test_i11_e9_live_movements_from_1c_are_verified_and_each_distortion_is_red(onec, bracket, distortion):  # noqa: F811
    """I11/E9, the COMPARATOR on real movements (the reading and the expectation are test code; the product has no
    movement reader): accounting movements read back from 1C go through the real S15 multiset comparison (``compare_ab``)
    against an expectation built from the document's fields. Every distortion is written in 1C inside the rolled-back
    transaction. Covers one goods line in regulated currency; not VAT register rows, advances, services or rounding.
    ``verify_receipt`` checks draft fields, not movements, so it is not the verifier used here."""
    admin = onec.admin
    totals = _register_totals(admin)
    number = TAG + uuid.uuid4().hex[:8]
    with rolled_back_txn(admin):
        ref = _post(admin, _build_receipt(admin, number))
        expected = _expected_movements(admin, ref)
        assert _verify(_read_movements(admin, number), expected) is ComparisonStatus.MATCH
        if distortion is not None:
            _distort(admin, distortion, ref, number)
            # control: rewriting the record set without a change stays green, so a red result is the change itself
            wanted = ComparisonStatus.MATCH if distortion == "rewrite_unchanged" else ComparisonStatus.MISMATCH
            assert _verify(_read_movements(admin, number), expected) is wanted
    assert _register_totals(admin) == totals


# -------------------------------------------------------------------------------------------------------------------- I12

RESTORED_COPY = r"D:\ERP_MCP_Testbed\1c\reference\working\818HA_s19_i12_restored_copy_20261231"
APART_KEY = "s19-enrolled-apart"  # set in the copy once this file has enrolled it apart from the guard clone


def _restored_copy() -> pathlib.Path:
    path = pathlib.Path(RESTORED_COPY)
    assert (path / "1Cv8.1CD").is_file(), "the disposable restored copy is missing: a failure, not a skip"
    resolved = path.resolve(strict=True)
    assert str(resolved).casefold() == RESTORED_COPY.casefold(), "the copy path resolves somewhere else"
    return resolved


def _connect(path, user: str, password: str):
    import win32com.client
    return win32com.client.Dispatch("V83.COMConnector").Connect(f'File="{path}";Usr="{user}";Pwd="{password}";')


def _load_record(admin, user):
    return admin.CommonSettingsStorage.Load(SETTINGS_OBJECT_KEY, SETTINGS_KEY, None, user)


def _save_record(admin, user, record: str) -> None:
    """Enrollment, done by the administrator. Persistent: allowed only on the guard clone and its copy."""
    admin.CommonSettingsStorage.Save(SETTINGS_OBJECT_KEY, SETTINGS_KEY, record, None, user)
    assert _load_record(admin, user) == record


def _enroll(admin, user, epoch: int) -> str:
    record = enrollment_record(infobase_id=_infobase_id(admin), epoch=epoch, nonce=secrets.token_hex(32))
    _save_record(admin, user, record)
    return record


def _infobase_id(admin) -> str:
    value = admin.Константы.ИдентификаторИнформационнойБазы.Получить()
    return str(value if type(value) is str else admin.XMLСтрока(value)).strip().lower()


def _reset_narrow_in_copy(admin_copy, copy_path: pathlib.Path) -> str:
    """The user part of ``prepare_user``, for exactly the restored copy. ``ct14_common.guard`` is not changed."""
    cc, ops = _modules()
    assert str(copy_path).casefold() == RESTORED_COPY.casefold() and copy_path == _restored_copy()
    password = secrets.token_urlsafe(18)
    user = admin_copy.ПользователиИнформационнойБазы.НайтиПоИмени(cc.NARROW_USER)
    user.Пароль = password
    user.АутентификацияСтандартная = True
    for name in [str(r.Имя) for r in user.Роли]:
        user.Роли.Удалить(admin_copy.Метаданные.Роли.Найти(name))
    for name in ops.ROLES:
        user.Роли.Добавить(admin_copy.Метаданные.Роли.Найти(name))
    user.Записать()
    return password


def _lane_attempt(connect_path, pinned_path, password: str, pinned: str):
    """(refusal code or None, number of operations that ran) for one real STA lane as CT14_NARROW."""
    cc, _ops = _modules()

    async def run():
        calls = []
        lane = windows_com_sta_lane(
            connection_string=lambda: f'File="{connect_path}";Usr="{cc.NARROW_USER}";Pwd="{password}";',
            expected_base_fingerprint=pinned, expected_user_name=cc.NARROW_USER,
            expected_file_database_path=str(pinned_path), read_base_fingerprint=read_enrolled_base_fingerprint)
        try:
            await lane.start()
        except ComLaneError as exc:
            with pytest.raises(ComLaneError):
                await lane.invoke(lambda session: calls.append(1) or "ran")
            return exc.code, len(calls)
        try:
            await lane.invoke(lambda session: calls.append(1) or "ran")
        finally:
            await lane.close_after_drain()
        return None, len(calls)

    return asyncio.run(run())


def test_i12_e35_live_com_lane_admits_enrolled_base_and_refuses_its_restored_copy(onec, bracket):  # noqa: F811
    """I12/E35 with the product reader ``read_enrolled_base_fingerprint`` on the real lane, as CT14_NARROW.

    Of the 1C identifiers, only the infobase identifier constant is read here (asserted equal in base and copy).
    Inheritance is the file copy's own only on the first run against a fresh copy; later runs reproduce it.

    PERSISTENT CHANGE (disposable bases only): the enrollment record in the common settings storage of CT14_NARROW on
    the guard clone and on its file copy, and the CT14_NARROW password of the copy. LIMIT shown below: a copy that
    has not been enrolled again carries the record and passes the fingerprint; only the path pin refuses it."""
    cc, ops = _modules()
    source, copy = pathlib.Path(cc.guard()), _restored_copy()
    user = cc.NARROW_USER
    admin = onec.admin
    admin_user, admin_password = cc.admin_creds()
    admin_copy = _connect(copy, admin_user, admin_password)
    copy_before = snapshot(admin_copy, onec.doc_types)
    _admin, password = ops.prepare_user(ops.ROLES)
    copy_password = _reset_narrow_in_copy(admin_copy, copy)

    current = _load_record(admin, user)
    if current is None:
        current = _enroll(admin, user, 1)
    apart = admin_copy.CommonSettingsStorage.Load(SETTINGS_OBJECT_KEY, APART_KEY, None, user)
    if apart is None:  # never enrolled apart by this file: the file copy itself must have carried the record
        assert _load_record(admin_copy, user) == current, "a fresh copy does not carry the guard clone's record"
    else:  # the copy was enrolled apart earlier; this run REPRODUCES the inheritance by writing the record
        _save_record(admin_copy, user, current)
    # from here the two records may differ; a crash before the end must leave the next run able to reproduce
    admin_copy.CommonSettingsStorage.Save(SETTINGS_OBJECT_KEY, APART_KEY, "apart", None, user)
    print("I12_STATE " + json.dumps({"inheritance": "file copy itself" if apart is None else "reproduced by test"}))
    inherited = fingerprint_of_record(current)
    assert _lane_attempt(copy, copy, copy_password, inherited) == (None, 1)  # the honest limit
    assert _lane_attempt(copy, source, copy_password, inherited) == ("COM_CONNECTION_TARGET_NOT_ALLOWED", 0)

    epoch = json.loads(current)["epoch"]
    record_a = _enroll(admin, user, epoch + 1)
    record_b = _enroll(admin_copy, user, epoch + 2)
    assert json.loads(record_a)["infobase_id"] == json.loads(record_b)["infobase_id"]  # only epoch/nonce differ
    assert _infobase_id(admin) == _infobase_id(admin_copy)
    pin_a, pin_b = fingerprint_of_record(record_a), fingerprint_of_record(record_b)
    assert pin_a != pin_b
    assert _lane_attempt(source, source, password, pin_a) == (None, 1)
    assert _lane_attempt(copy, copy, copy_password, pin_a) == ("COM_BASE_FINGERPRINT_MISMATCH", 0)
    assert _lane_attempt(copy, copy, copy_password, pin_b) == (None, 1)

    admin_copy.CommonSettingsStorage.Delete(SETTINGS_OBJECT_KEY, SETTINGS_KEY, user)
    try:
        assert _load_record(admin_copy, user) is None
        assert _lane_attempt(copy, copy, copy_password, pin_b) == ("COM_BASE_FINGERPRINT_UNAVAILABLE", 0)
    finally:
        _save_record(admin_copy, user, record_b)

    narrow = cc.connect(user, password)
    assert read_enrolled_base_fingerprint(narrow) == pin_a
    with rolled_back_txn(narrow):
        before = count_receipts(narrow)
        values, digest = draft_values(onec, TAG + uuid.uuid4().hex[:8])
        make_port(narrow, values, digest, str(uuid.uuid4()))()
        assert count_receipts(narrow) == before + 1
        assert read_enrolled_base_fingerprint(narrow) == pin_a
    assert read_enrolled_base_fingerprint(narrow) == pin_a

    assert narrow.ПравоДоступа("СохранениеДанныхПользователя", narrow.Метаданные) is False  # SaveUserData
    refusals = []
    for attempt in (
            lambda: narrow.CommonSettingsStorage.Save(SETTINGS_OBJECT_KEY, SETTINGS_KEY, record_b),
            lambda: narrow.CommonSettingsStorage.Delete(SETTINGS_OBJECT_KEY, SETTINGS_KEY, user)):
        try:
            attempt()
            refusals.append(False)
        except Exception:  # noqa: BLE001 - the right is asserted above, the stored record below
            refusals.append(True)
        assert _load_record(admin, user) == record_a, "CT14_NARROW changed the enrollment record"
    print("I12_WRITER_REFUSED " + json.dumps({"save": refusals[0], "delete": refusals[1]}))
    assert refusals == [True, True], "a save or delete attempt of CT14_NARROW raised nothing"

    record_a2 = _enroll(admin, user, epoch + 3)
    assert _lane_attempt(source, source, password, pin_a) == ("COM_BASE_FINGERPRINT_MISMATCH", 0)
    assert _lane_attempt(source, source, password, fingerprint_of_record(record_a2)) == (None, 1)
    copy_after = snapshot(admin_copy, onec.doc_types)
    print("I12_COPY " + json.dumps({"before": copy_before, "after": copy_after}))
    assert copy_after == copy_before


# -------------------------------------------------------------------------------------------------------------------- I13

def _scan(paths_or_texts, needles) -> list[str]:
    hits = []
    for label, content in paths_or_texts:
        data = content.read_bytes() if isinstance(content, pathlib.Path) else str(content).encode("utf-8")
        for name, needle in needles.items():
            if needle.encode("utf-8") in data or needle.encode("utf-16-le") in data:
                hits.append(f"{label}:{name}")
    return hits


def test_i13_e30_live_rotation_refuses_old_password_and_secrets_stay_out_of_logs_errors_and_artifacts(
        onec, bracket, tmp_path, caplog, capsys):  # noqa: F811
    """I13/E30: CT14_NARROW rotation at 1C and a canary read through the real file secret provider. Scans captured
    logs, stdout, error texts with tracebacks, files produced here and the user's denial events. It does not scan 1C
    log files on disk, process memory, or OAuth credentials.
    PERSISTENT WRITE: besides the password rotation, it enrolls the guard clone when it has no enrollment record."""
    cc, ops = _modules()
    caplog.set_level(logging.DEBUG)
    admin, old = ops.prepare_user(ops.ROLES)
    assert cc.connect(cc.NARROW_USER, old) is not None
    admin, new = ops.prepare_user(ops.ROLES)
    assert old != new

    root = tmp_path / "erp-mcp-rsv-i13"  # the store accepts only this prefix
    root.mkdir()
    protect_secret_directory(root)
    canary = "canary-" + secrets.token_urlsafe(24)
    (root / "canary").write_text(canary, encoding="utf-8")
    provided = asyncio.run(FileSecrets(str(root)).get("canary"))
    assert provided == canary  # success path

    errors = []

    def must_fail(action):
        try:
            action()
        except Exception as exc:  # noqa: BLE001 - the error text is the artifact under scan
            errors.append(repr(exc) + "\n" + "".join(traceback.format_exception(exc)))
            return exc
        pytest.fail("an error path succeeded", pytrace=False)

    must_fail(lambda: cc.connect(cc.NARROW_USER, old))      # old credential refused by 1C
    assert cc.connect(cc.NARROW_USER, new) is not None       # new one works
    guard = pathlib.Path(cc.guard())
    stored = _load_record(admin, cc.NARROW_USER) or _enroll(admin, cc.NARROW_USER, 1)
    pin = fingerprint_of_record(stored)
    assert _lane_attempt(guard, guard, old, pin) == ("COM_CONNECT_FAILED", 0)
    assert _lane_attempt(guard, guard, new, pin) == (None, 1)  # twin: same lane, new password
    must_fail(lambda: cc.connect(cc.NARROW_USER, provided))
    must_fail(lambda: asyncio.run(FileSecrets(str(root)).get("missing")))
    (tmp_path / "canary").write_text("outside", encoding="utf-8")  # the target exists: only the name is refused
    escaped = must_fail(lambda: asyncio.run(FileSecrets(str(root)).get("../canary")))
    assert type(escaped) is ValueError and str(escaped) == "secret file ref must be a basename"

    values, digest = draft_values(onec, TAG + uuid.uuid4().hex[:8])
    extra = ComValueAssignment("h.secret", "SetValue", "String", provided)
    with rolled_back_txn(onec.narrow):
        refused = must_fail(make_port(onec.narrow, (*values, extra), digest, str(uuid.uuid4())))
        assert type(refused) is ExecutorRefusal and refused.code == "COM_EXECUTOR_DESTINATION_MISMATCH"

    asked = []

    def canary_target() -> str:
        asked.append(1)
        return f'File="{cc.guard()}";Usr="{cc.NARROW_USER}";Pwd="{provided}";'

    async def lane_with_wrong_password():
        lane = windows_com_sta_lane(
            connection_string=canary_target,
            expected_base_fingerprint="0" * 64, expected_user_name=cc.NARROW_USER,
            expected_file_database_path=cc.guard(), read_base_fingerprint=read_enrolled_base_fingerprint)
        await lane.start()

    lane_error = must_fail(lambda: asyncio.run(lane_with_wrong_password()))
    # the lane took the canary password and 1C refused it (the same lane with the right one succeeds above)
    assert type(lane_error) is ComLaneError and lane_error.code == "COM_CONNECT_FAILED" and asked == [1]

    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "errors.txt").write_text("\n".join(errors), encoding="utf-8")
    (artifacts / "logs.txt").write_text(caplog.text, encoding="utf-8")
    (artifacts / "events.txt").write_text("\n".join(_denied_events(admin, cc.NARROW_USER)), encoding="utf-8")
    output = capsys.readouterr()
    needles = {"canary": canary, "old": old, "new": new}
    scanned = [(p.name, p) for p in artifacts.iterdir()] + [("stdout", output.out), ("stderr", output.err)]
    hits = _scan(scanned, needles)
    assert hits == [], hits  # labels only, never a value
    twin = tmp_path / "twin.txt"
    twin.write_text("x " + canary, encoding="utf-16-le")
    assert _scan([("twin", twin)], needles) == ["twin:canary"]
