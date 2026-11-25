"""CT14 measurements on the clone. One COM session at a time. Prints one JSON document; never prints credentials.

Phases: A = writer role (CT14Писатель + ЗапускВнешнегоСоединения), B = standard accounting roles, C = admin queries.
Nothing is deleted. Test drafts stay in the clone (operator decides on cleanup).
"""
import gc
import json
import sys
import uuid

import ct14_narrow_ops as ops
from ct14_common import connect, connect_admin, NARROW_USER, guard, no_1c_running

STANDARD = ["БазовыеПраваБСП", "ДобавлениеИзменениеДанныхБухгалтерии", "ЧтениеДанныхБухгалтерии",
            "ДобавлениеИзменениеОбщейБухгалтерскойНСИ", "ЧтениеОбщейБухгалтерскойНСИ", "ЗапускВнешнегоСоединения"]
PAYMENT_DOCS = ["ПлатежноеПоручение", "РасходныйКассовыйОрдер", "СписаниеСРасчетногоСчета", "ПриходныйКассовыйОрдер",
                "ПоступлениеНаРасчетныйСчет", "ПлатежноеТребование", "ОплатаПлатежнойКартой"]
R = {}


def probe(key, fn):
    try:
        R[key] = fn()
    except Exception as e:
        R[key] = "ERROR: " + str(e)[:350]


def by_marker_count(conn, marker):
    q = conn.NewObject("Запрос", "ВЫБРАТЬ КОЛИЧЕСТВО(*) КАК К ИЗ Документ.ПоступлениеТоваровУслуг КАК Д ГДЕ Д.CT14ИдентификаторИзменения = &М")
    q.УстановитьПараметр("М", marker)
    s = q.Выполнить().Выбрать(); s.Следующий()
    return int(s.К)


def comment_count(conn, text):
    q = conn.NewObject("Запрос", "ВЫБРАТЬ КОЛИЧЕСТВО(*) КАК К ИЗ Документ.ПоступлениеТоваровУслуг КАК Д ГДЕ ПОДСТРОКА(Д.Комментарий, 1, 100) = &М")
    q.УстановитьПараметр("М", text)
    s = q.Выполнить().Выбрать(); s.Следующий()
    return int(s.К)


def first_posted_source(n):
    q = n.NewObject("Запрос", "ВЫБРАТЬ ПЕРВЫЕ 1 Д.Ссылка КАК Ссылка ИЗ Документ.ПоступлениеТоваровУслуг КАК Д ГДЕ Д.Проведен И Д.Дата >= ДАТАВРЕМЯ(2026,8,1) И Д.Дата < ДАТАВРЕМЯ(2026,9,1) УПОРЯДОЧИТЬ ПО Д.Дата")
    s = q.Выполнить().Выбрать(); s.Следующий()
    return s.Ссылка


def phase_a():
    c, pw = ops.prepare_user(ops.ROLES)
    del c
    gc.collect()
    n = connect(NARROW_USER, pw)
    md = n.Метаданные
    R["A_roles"] = ops.ROLES
    marker = "CT14M-" + uuid.uuid4().hex[:16]
    hsh = uuid.uuid4().hex + uuid.uuid4().hex
    R["A_marker"] = marker
    # A1 create draft with marker in the same write
    o = first_posted_source(n).ПолучитьОбъект().Скопировать()
    o.CT14ИдентификаторИзменения = marker
    o.CT14ХешИзменения = hsh
    o.Комментарий = "CT14 measurement draft"
    o.Записать(n.РежимЗаписиДокумента.Запись)
    ref = o.Ссылка
    R["A1_draft_written_with_marker_same_write"] = True
    R["A1_draft_not_posted"] = not bool(ref.Проведен)
    ro = ref.ПолучитьОбъект()
    R["A1_readback_marker_equal"] = (str(ro.CT14ИдентификаторИзменения) == marker and str(ro.CT14ХешИзменения) == hsh)
    R["A2_equality_query_count_as_writer"] = by_marker_count(n, marker)
    # A3 post / movements / unpost
    v0 = str(ro.ВерсияДанных)
    ro.Записать(n.РежимЗаписиДокумента.Проведение)
    R["A3_posted"] = bool(ref.Проведен)
    mv = {}
    for m in md.Документы.ПоступлениеТоваровУслуг.Движения:
        full = str(m.ПолноеИмя())
        q = n.NewObject("Запрос", "ВЫБРАТЬ КОЛИЧЕСТВО(*) КАК К ИЗ " + full + " КАК Р ГДЕ Р.Регистратор = &Р")
        q.УстановитьПараметр("Р", ref)
        s = q.Выполнить().Выбрать(); s.Следующий()
        mv[full] = int(s.К)
    R["A3_movement_registers_read"] = len(mv)
    R["A3_movement_registers_nonzero"] = {k: v for k, v in mv.items() if v}
    lines = ref.ПолучитьОбъект()
    R["A3_lines_read"] = {"Товары": int(lines.Товары.Количество()), "Услуги": int(lines.Услуги.Количество())}
    R["A3_marker_intact_after_post"] = by_marker_count(n, marker) == 1
    # A4 stale version: second writer changes the draft, the first snapshot's version is now stale
    o_u = ref.ПолучитьОбъект()
    o_u.Записать(n.РежимЗаписиДокумента.ОтменаПроведения)
    R["A3_unposted"] = not bool(ref.Проведен)
    snap1 = ref.ПолучитьОбъект(); snap2 = ref.ПолучитьОбъект()
    v_before = str(snap1.ВерсияДанных)
    snap1.Комментарий = "writer 1"; snap1.Записать(n.РежимЗаписиДокумента.Запись)
    v_after = str(ref.ПолучитьОбъект().ВерсияДанных)
    R["A4_version_changes_on_write"] = v_before != v_after
    R["A4_stale_snapshot_detected_by_version_compare"] = str(snap2.ВерсияДанных) != v_after
    try:
        snap2.Комментарий = "writer 2 (stale)"; snap2.Записать(n.РежимЗаписиДокумента.Запись)
        R["A4_platform_rejects_stale_write"] = False
    except Exception as e:
        R["A4_platform_rejects_stale_write"] = "REJECTED: " + str(e)[:200]
    # A5 rights
    d = md.Документы.ПоступлениеТоваровУслуг
    rights = {}
    for nm, right in (("Добавление", "Добавление"), ("Изменение", "Изменение"), ("Чтение", "Чтение"), ("Проведение", "Проведение"),
                      ("ОтменаПроведения", "ОтменаПроведения"), ("Удаление", "Удаление"),
                      ("ИнтерактивноеУдаление", "ИнтерактивноеУдаление"),
                      ("ИнтерактивнаяПометкаУдаления", "ИнтерактивнаяПометкаУдаления"),
                      ("ИнтерактивноеУдалениеПомеченных", "ИнтерактивноеУдалениеПомеченных")):
        try:
            rights["receipt_" + nm] = bool(n.ПравоДоступа(right, d))
        except Exception as e:
            rights["receipt_" + nm] = "ERROR: " + str(e)[:80]
    for pd in PAYMENT_DOCS:
        for right in ("Добавление", "Изменение", "Удаление"):
            try:
                rights["%s_%s" % (pd, right)] = bool(n.ПравоДоступа(right, getattr(md.Документы, pd)))
            except Exception as e:
                rights["%s_%s" % (pd, right)] = "ERROR: " + str(e)[:80]
    for catalog in ("ДоговорыКонтрагентов", "Склады", "Контрагенты", "Номенклатура"):
        try:
            rights["catalog_%s_Изменение" % catalog] = bool(n.ПравоДоступа("Изменение", getattr(md.Справочники, catalog)))
        except Exception as e:
            rights["catalog_%s_Изменение" % catalog] = "ERROR: " + str(e)[:80]
    for attr in ("CT14ИдентификаторИзменения", "CT14ХешИзменения"):
        a = d.Реквизиты.Найти(attr)
        for right in ("Просмотр", "Редактирование"):
            try:
                rights["attr_%s_%s" % (attr, right)] = bool(n.ПравоДоступа(right, a))
            except Exception as e:
                rights["attr_%s_%s" % (attr, right)] = "ERROR: " + str(e)[:80]
    for right in ("Администрирование", "АдминистрированиеДанных", "ОбновлениеКонфигурацииБазыДанных", "ИнтерактивноеОткрытиеВнешнихОтчетовИОбработок", "ТонкийКлиент", "ВебКлиент", "ТолстыйКлиент", "МобильныйКлиент"):
        try:
            rights["config_" + right] = bool(n.ПравоДоступа(right, md))
        except Exception as e:
            rights["config_" + right] = "ERROR: " + str(e)[:80]
    R["A5_rights"] = rights
    # A6 add a payment document is denied by 1C
    for pd in ("ПлатежноеПоручение", "РасходныйКассовыйОрдер"):
        def add_payment(pd=pd):
            doc = getattr(n.Документы, pd).СоздатьДокумент()
            doc.Дата = n.ТекущаяДата()
            doc.Записать(n.РежимЗаписиДокумента.Запись)
            return "WRITTEN (unexpected)"
        probe("A6_add_" + pd, add_payment)
    # A7 delete denied (right is false, so the call is refused by the platform; never run when the right is true)
    if not bool(n.ПравоДоступа("Удаление", d)):
        def try_delete():
            ref.ПолучитьОбъект().Удалить()
            return "DELETED (unexpected)"
        probe("A7_delete_receipt", try_delete)
    else:
        R["A7_delete_receipt"] = "SKIPPED: delete right is true"
    R["A8_final_marker_count_equality"] = by_marker_count(n, marker)
    del n
    gc.collect()
    return marker


def phase_b(marker):
    c, pw = ops.prepare_user(STANDARD)
    del c
    gc.collect()
    n = connect(NARROW_USER, pw)
    d = n.Метаданные.Документы.ПоступлениеТоваровУслуг
    R["B_roles"] = STANDARD
    for attr in ("CT14ИдентификаторИзменения", "CT14ХешИзменения"):
        a = d.Реквизиты.Найти(attr)
        for right in ("Просмотр", "Редактирование"):
            probe("B_attr_%s_%s" % (attr, right), lambda a=a, right=right: bool(n.ПравоДоступа(right, a)))
    probe("B_receipt_Изменение", lambda: bool(n.ПравоДоступа("Изменение", d)))
    # B1 reading receipts with standard roles (earlier problem: record-level restriction)
    def read_by_marker():
        q = n.NewObject("Запрос", "ВЫБРАТЬ ПЕРВЫЕ 1 Д.Ссылка КАК Ссылка ИЗ Документ.ПоступлениеТоваровУслуг КАК Д ГДЕ Д.CT14ИдентификаторИзменения = &М")
        q.УстановитьПараметр("М", marker)
        s = q.Выполнить().Выбрать()
        if not s.Следующий():
            return "NOT VISIBLE to this user"
        return s.Ссылка
    r = None
    try:
        r = read_by_marker()
        R["B1_read_by_marker"] = "visible" if not isinstance(r, str) else r
    except Exception as e:
        R["B1_read_by_marker"] = "ERROR: " + str(e)[:300]
    if r is not None and not isinstance(r, str):
        def edit_comment():
            o = r.ПолучитьОбъект(); o.Комментарий = "edited by a standard-role user"; o.Записать(n.РежимЗаписиДокумента.Запись)
            return "comment edit written"
        probe("B2_standard_user_edits_comment", edit_comment)
        R["B2_marker_survives_comment_edit"] = by_marker_count(n, marker) == 1
        def change_marker():
            o = r.ПолучитьОбъект(); o.CT14ИдентификаторИзменения = "TAMPERED"; o.Записать(n.РежимЗаписиДокумента.Запись)
            return "marker change WRITTEN by non-writer"
        probe("B3_standard_user_changes_marker_programmatically", change_marker)
        def restore():
            return None
        R["B3_marker_now"] = None
    del n
    gc.collect()


def phase_c(marker):
    c = connect_admin()
    q = c.NewObject("Запрос", "ВЫБРАТЬ ПЕРВЫЕ 1 Д.Ссылка КАК Ссылка, Д.CT14ИдентификаторИзменения КАК М, Д.Комментарий КАК К ИЗ Документ.ПоступлениеТоваровУслуг КАК Д ГДЕ Д.CT14ИдентификаторИзменения = &М ИЛИ Д.CT14ИдентификаторИзменения = &Т")
    q.УстановитьПараметр("М", marker)
    q.УстановитьПараметр("Т", "TAMPERED")
    s = q.Выполнить().Выбрать()
    if s.Следующий():
        R["C_marker_value_now_is_tampered"] = str(s.М) == "TAMPERED"
        R["C_comment_now"] = str(s.К)
        # restore the marker (admin has all rights) so the draft stays findable
        o = s.Ссылка.ПолучитьОбъект()
        o.CT14ИдентификаторИзменения = marker
        o.Записать(c.РежимЗаписиДокумента.Запись)
    R["C_equality_count_after_restore"] = by_marker_count(c, marker)
    R["C_comment_search_for_old_comment_text"] = comment_count(c, "CT14 measurement draft")
    del c
    gc.collect()


def phase_a6_single_sbras():
    """Probe one additional payment-document constructor only after its effective Add right is false.

    The object name is deliberately fixed; this mode never writes or posts a document. It is separate
    from the existing broad phase A/B runner so the historical default invocation is unchanged.
    """
    document_name = "СписаниеСРасчетногоСчета"
    result = {
        "scenario": "I1_A6_SINGLE_PAYMENT_DOCUMENT_CONSTRUCTOR_DENIAL",
        "document": document_name,
        "roles": ops.ROLES,
        "setup": "reset CT14_NARROW roles on the guarded clone",
        "document_write_calls": 0,
        "posting_attempted": False,
        "count_readback": "separate admin COM sessions",
    }

    try:
        result["clone_path"] = guard()
    except Exception as exc:
        result["status"] = "REFUSED_CLONE_GUARD"
        result["error_class"] = type(exc).__name__
        return result

    if not no_1c_running():
        result["status"] = "REFUSED_1C_PROCESS_STATE_UNVERIFIED_OR_ACTIVE"
        return result

    admin, pw = ops.prepare_user(ops.ROLES)
    del admin
    gc.collect()

    # Independent admin sessions bracket the in-memory constructor attempt. The query is fixed
    # to the predeclared document type and cannot be influenced by caller input.
    before_conn = connect_admin()
    before_query = before_conn.NewObject(
        "Запрос",
        "ВЫБРАТЬ КОЛИЧЕСТВО(*) КАК К ИЗ Документ.СписаниеСРасчетногоСчета КАК Д",
    )
    before_row = before_query.Выполнить().Выбрать()
    before_row.Следующий()
    before_count = int(before_row.К)
    del before_query, before_row, before_conn
    gc.collect()

    narrow = connect(NARROW_USER, pw)
    metadata = narrow.Метаданные.Документы.СписаниеСРасчетногоСчета
    add_right = bool(narrow.ПравоДоступа("Добавление", metadata))
    result["effective_add_right"] = add_right

    if add_right:
        result["status"] = "SKIPPED_EFFECTIVE_ADD_RIGHT_TRUE"
    else:
        try:
            candidate = narrow.Документы.СписаниеСРасчетногоСчета.СоздатьДокумент()
            # A returned in-memory object is an unexpected authorization result. Never populate,
            # write, post, or otherwise persist it.
            del candidate
            result["constructor_result"] = "OBJECT_RETURNED_NOT_WRITTEN"
            result["status"] = "UNEXPECTED_CONSTRUCTOR_OBJECT"
        except Exception as exc:
            result["error_class"] = type(exc).__name__
            result["constructor_result"] = "EXCEPTION_UNCLASSIFIED"
            result["status"] = "CONSTRUCTOR_EXCEPTION_UNCLASSIFIED"
    del narrow, pw
    gc.collect()

    after_conn = connect_admin()
    after_query = after_conn.NewObject(
        "Запрос",
        "ВЫБРАТЬ КОЛИЧЕСТВО(*) КАК К ИЗ Документ.СписаниеСРасчетногоСчета КАК Д",
    )
    after_row = after_query.Выполнить().Выбрать()
    after_row.Следующий()
    after_count = int(after_row.К)
    del after_query, after_row, after_conn
    gc.collect()

    result["document_count_before"] = before_count
    result["document_count_after"] = after_count
    result["document_count_unchanged"] = before_count == after_count
    if before_count != after_count:
        result["status"] = "FAIL_DOCUMENT_COUNT_CHANGED"
    if not no_1c_running():
        result["final_1c_process_state"] = "ACTIVE_OR_UNVERIFIABLE"
        if result["status"] == "CONSTRUCTOR_EXCEPTION_UNCLASSIFIED":
            result["status"] = "INCOMPLETE_1C_PROCESS_STATE"
    else:
        result["final_1c_process_state"] = "NO_1C_PROCESSES"
    return result


if __name__ == "__main__":
    if sys.argv[1:] == ["--a6-single-sbras"]:
        try:
            single_result = phase_a6_single_sbras()
        except Exception as exc:
            # Do not print COM messages: they can contain business data or implementation details.
            single_result = {
                "scenario": "I1_A6_SINGLE_PAYMENT_DOCUMENT_CONSTRUCTOR_DENIAL",
                "status": "INCOMPLETE_EXCEPTION",
                "error_class": type(exc).__name__,
            }
        print(json.dumps(single_result, ensure_ascii=False, indent=1))
    elif sys.argv[1:]:
        print(json.dumps({
            "scenario": "I1_A6_SINGLE_PAYMENT_DOCUMENT_CONSTRUCTOR_DENIAL",
            "status": "REFUSED_UNSUPPORTED_ARGUMENTS",
        }, ensure_ascii=False, indent=1))
        sys.exit(2)
    else:
        mk = None
        try:
            mk = phase_a()
        except Exception as e:
            R["A_FATAL"] = str(e)[:500]
        if mk:
            try:
                phase_b(mk)
            except Exception as e:
                R["B_FATAL"] = str(e)[:500]
            try:
                phase_c(mk)
            except Exception as e:
                R["C_FATAL"] = str(e)[:500]
        print(json.dumps(R, ensure_ascii=False, indent=1))
