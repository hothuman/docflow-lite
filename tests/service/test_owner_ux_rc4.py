from datetime import date

import pytest
from docx import Document
from PySide6.QtCore import QDate, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QCalendarWidget, QFileDialog, QLineEdit, QSpinBox, QTableView, QToolButton

from docflow.service.attachments import attachment_path, export_file
from docflow.service.backup import create_backup, restore_backup
from docflow.service.documents import document_filename, generate_document
from docflow.service.estimates import freeze_estimate, preview_estimate_transfer, record_event, save_draft, transfer_estimate_items
from docflow.service.repository import ServiceStore
from docflow.service.validation import ServiceError
from docflow.ui.service.document_actions import choose_document_copy
from docflow.ui.service.forms import DateField, FieldsDialog
from test_stage1_document_actions import idle
from test_stage10_rc18_hotfix import journal


MANUAL = {'kind': 'work', 'name': 'Замена Ротора', 'unit': 'ШТ.', 'quantity': '1.00', 'price': '2500'}
ROTOR = {**MANUAL, 'id': 'rotor', 'name': '  замена   ротора ', 'unit': 'шт.', 'quantity': '1'}


def new_repair(root):
    store = ServiceStore(root)
    key = store.intake(client={'name': 'Учебный клиент'}, equipment={'number': 'RC4-01', 'model': 'Учебный насос'})
    return store, key


def approve(store, key, rows):
    save_draft(store, key, rows)
    quote = freeze_estimate(store, key, 'preliminary', 'Учебный оператор')
    record_event(store, quote, 'approved', 'Учебный оператор', 'Учебное согласование')
    return quote


def test_manual_duplicate_consent_and_finances_are_atomic(tmp_path):
    store, key = new_repair(tmp_path / 'job')
    manual = store.save_item(key, MANUAL)
    variants = [{'id': 'qty', 'quantity': '2'}, {'id': 'type', 'kind': 'part'},
                {'id': 'unit', 'unit': 'час'}, {'id': 'price', 'price': '2501'}]
    quote = approve(store, key, [ROTOR, *[{**ROTOR, **value} for value in variants]])
    payment = store.add_payment(key, '1000')
    plan = preview_estimate_transfer(store, key, quote)
    assert set(plan['matches']) == {'rotor'}
    assert plan['matches']['rotor'][0]['id'] == manual
    original = store.snapshot(key)
    with pytest.raises(ServiceError, match='совпадения'):
        transfer_estimate_items(store, key, quote, ['rotor', 'price'], plan['revision'])
    assert store.snapshot(key)['totals'] == original['totals']
    assert store.snapshot(key)['repair_items'] == original['repair_items']

    refund = store.add_payment(key, '200', kind='refund')
    with pytest.raises(ServiceError, match='изменилась'):
        transfer_estimate_items(store, key, quote, ['rotor'], plan['revision'], confirmed_duplicates=['rotor'])
    latest = preview_estimate_transfer(store, key, quote)
    assert transfer_estimate_items(store, key, quote, ['rotor'], latest['revision'],
                                   confirmed_duplicates=['rotor']) == 1
    totals = store.snapshot(key)['totals']
    assert [totals[field] for field in ('total', 'paid', 'balance')] == [500000, 80000, 420000]
    assert store.get('repair_items', manual) == original['repair_items'][0]
    latest = preview_estimate_transfer(store, key, quote)
    with pytest.raises(ServiceError, match='уже перенесена'):
        transfer_estimate_items(store, key, quote, ['rotor'], latest['revision'], confirmed_duplicates=['rotor'])
    store.void_payment(refund, 'Исправление тестового возврата')
    assert store.snapshot(key)['totals']['balance'] == 400000
    assert store.get('payments', payment)['voided'] == 0
    with store.db.connection() as connection:
        assert connection.execute("SELECT count(*) FROM operations WHERE action='confirmed_separate_item'").fetchone()[0] == 1


def test_bulk_select_skips_matches_and_manual_selection_requires_confirmation(journal, monkeypatch):
    app, window, workspace, key = journal
    store = workspace.store
    store.save_item(key, MANUAL)
    approve(store, key, [ROTOR, {**ROTOR, 'id':'seal', 'name':'Уплотнение', 'price':'100'}])
    workspace.open_repair(key, 'Работы')
    idle(app, workspace)
    editor = workspace.current_page
    editor.transfer_button.click()
    idle(app, workspace)
    page = workspace.current_page
    assert 'В ремонте уже есть: Замена Ротора' in page.lines.item(0).text()
    window.resize(560, 320)
    app.processEvents()
    assert page.scroll.verticalScrollBar().maximum() > 0
    assert page.lines.height() >= 90
    page.scroll.ensureWidgetVisible(page.apply)
    pos = page.apply.mapToGlobal(page.apply.rect().center())
    assert page.scroll.viewport().rect().contains(page.scroll.viewport().mapFromGlobal(pos))
    page.all.click()
    assert page.checked_ids() == ['seal']
    assert '100,00 ₽' in page.total.text()
    page.lines.item(0).setCheckState(Qt.CheckState.Checked)
    prompts = []
    monkeypatch.setattr('docflow.ui.service.estimate_transfer.confirm',
                        lambda *args, **kwargs: prompts.append(args) and False)
    page.apply_selection()
    assert 'отдельные фактически выполненные' in prompts[0][1]
    assert prompts[0][2] == 'Записать как отдельные позиции'
    assert store.snapshot(key)['totals']['total'] == 250000
    monkeypatch.setattr('docflow.ui.service.estimate_transfer.confirm', lambda *args, **kwargs: True)
    page.apply_selection()
    idle(app, workspace)
    assert store.snapshot(key)['totals']['total'] == 510000


def test_new_docx_names_copy_and_old_document_integrity(tmp_path, monkeypatch):
    store, key = new_repair(tmp_path / 'job')
    monkeypatch.setattr('docflow.service.documents.now', lambda: '2026-11-30T12:00:00+03:00')
    doc = generate_document(store, key, 'handover')
    first = store.documents()[0]
    assert doc.name == f"Акт передачи — Ремонт №{first['number']} — 30.11.2026 — v01.docx"
    # Model an unchanged document path as stored by earlier versions.
    legacy = doc.with_name('handover-v001-0d6b2a0e.docx')
    doc.rename(legacy)
    with store.db.connection(True) as connection:
        connection.execute('UPDATE generated_documents SET path=? WHERE id=?',
                           (legacy.relative_to(store.root).as_posix(), first['id']))
    data = legacy.read_bytes()
    assert attachment_path(store, first['id'], True) == legacy
    assert Document(legacy).paragraphs
    name_v2 = doc.with_name(doc.name.replace('v01.docx','v02.docx'))
    name_v2.write_bytes(b'prior file at intended path')
    second = generate_document(store, key, 'handover')
    assert second.name.endswith('v02 (2).docx')
    assert name_v2.read_bytes() == b'prior file at intended path'
    reports = []
    monkeypatch.setattr(QFileDialog, 'getSaveFileName',
                        lambda *args, **options: (reports.append(args[2]) or str(tmp_path/'копия'), 'Word'))
    chosen = choose_document_copy(None, store.documents()[-1], first['number'])
    assert chosen and reports[0] == doc.name
    exported = export_file(store, first['id'], chosen, True)
    assert exported.name == 'копия.docx' and exported.read_bytes() == data
    with pytest.raises(FileExistsError):
        export_file(store, first['id'], exported, True)
    for name, expected in [('CON.docx','Недопустимое'), ('фи?л.docx','Недопустимое'),
                           ('другой.txt','расширением'), ('а'*255+'.docx','длинный')]:
        with pytest.raises(ServiceError, match=expected):
            export_file(store, first['id'], tmp_path/name, True)
    assert exported.read_bytes() == data
    # Untracked files stay outside the backup inventory.
    restored = ServiceStore(restore_backup(create_backup(store, tmp_path/'test.zip'), tmp_path/'recovered'))
    assert attachment_path(restored, first['id'], True).read_bytes() == data
    assert legacy.read_bytes() == data
    assert document_filename('estimate_final', '№/12', first['created_at'], 3).endswith('30.11.2026 — v03.docx')


def test_calendar_keyboard_labels_navigation_and_date_entry(journal):
    app, window, workspace, key = journal
    field = DateField('2026-11-30', window)
    field.show()
    try:
        QTest.keyClick(field, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
        app.processEvents()
        calendar = field.findChild(QCalendarWidget)
        assert calendar is not None and calendar.isVisible()
        assert calendar.selectedDate() == QDate(2026, 11, 30)
        grid = calendar.findChild(QTableView)
        assert grid.textElideMode() == Qt.TextElideMode.ElideNone
        assert grid.viewport().width() >= 7 * (calendar.fontMetrics().horizontalAdvance('30') + 10)
        next_month = calendar.findChild(QToolButton, 'qt_calendar_nextmonth')
        assert next_month.accessibleName() == 'Следующий месяц'
        assert next_month.text() == '›'
        next_month.click()
        assert calendar.monthShown() == 12
        year_button = calendar.findChild(QToolButton, 'qt_calendar_yearbutton')
        assert year_button.accessibleName() == 'Указать год'
        year_button.click()
        year = calendar.findChild(QSpinBox, 'qt_calendar_yearedit')
        year_input = year.findChild(QLineEdit)
        assert year.isVisible()
        year_input.selectAll()
        QTest.keyClicks(year_input, '2028')
        QTest.keyClick(year_input, Qt.Key.Key_Return)
        assert calendar.isVisible() and calendar.yearShown() == 2028
        assert field.storage_text() == '2026-11-30'
        calendar.activated.emit(QDate(2028, 12, 1))
        assert field.text() == '01.12.2028' and field.storage_text() == '2028-12-01'
        field.setText('03.12.2026')
        assert field.storage_text() == '2026-12-03'
    finally:
        field.close()


def test_backup_notice_is_dismissible_and_scoped_to_screen(journal):
    app, window, workspace, key = journal
    root = workspace.store.root
    workspace.show_backup_location(root)
    assert workspace.backup_result_panel.isVisible()
    workspace.dismiss_backup_result.click()
    assert workspace.backup_result_panel.isHidden()
    workspace.show_backup_location(root)
    workspace.go_to_section(1)
    assert workspace.backup_result_panel.isHidden()
    assert workspace.store.root == root
    workspace.show_backup_location(root)
    workspace.open_repair(key)
    idle(app, workspace)
    assert workspace.backup_result_panel.isHidden()


def test_field_errors_clear_after_relevant_edit_and_completed_repair_offers_documents(journal):
    app, window, workspace, key = journal
    store = workspace.store
    store.save_repair(key, {'issued_at': date.today().isoformat(), 'status': 'issued', 'status_note': 'Синтетическая выдача'})
    workspace.open_repair(key, 'Приёмка')
    idle(app, workspace)
    editor = workspace.current_page
    assert 'уже выдано' in editor.state_hint.text()
    assert editor.next_button.text() == 'К документам ремонта'
    editor.show_checklist.setChecked(True)
    assert editor.checklist.isVisible()
    editor.next_button.click()
    assert editor.tabs.is_section('Документы')
    editor.tabs.show_section('Работы')
    form = FieldsDialog('Учебная позиция', [('name','Наименование *','text'),
                                             ('price','Цена, ₽','text')], parent=editor)
    form.show()
    try:
        form.show_error('Цена, ₽: введите значение', 'price')
        assert form.errors['price'].isVisible()
        form.fields['name'].setText('Проверка')
        assert form.errors['price'].isVisible()
        form.fields['price'].setText('1 500')
        assert form.errors['price'].isHidden()
        assert form.error.isHidden()
    finally:
        form.close()

    store.save_repair(key, {'status': 'closed', 'issued_at':'', 'status_note':'Синтетическое закрытие'})
    editor.install(store.snapshot(key))
    editor.tabs.show_section('Приёмка')
    assert 'Ремонт закрыт' in editor.state_hint.text()
    assert 'уже выдано' not in editor.state_hint.text()

    store.save_repair(key, {'status': 'ready', 'status_note':'Готовность учебного ремонта'})
    editor.install(store.snapshot(key))
    assert editor.next_button.text() == 'К выдаче'
    assert 'проверьте расчёты' in editor.state_hint.text()
    editor.next_button.click()
    assert editor.tabs.is_section('Статус и история')
    assert store.snapshot(key)['repair']['status'] == 'ready'
