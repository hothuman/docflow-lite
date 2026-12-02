"""Owner acceptance regressions on separate, synthetic schema-6 projects."""
from hashlib import sha256

import pytest
from PySide6.QtCore import Qt

from docflow.service.backup import create_backup, restore_backup
from docflow.service.documents import generate_document
from docflow.service.estimates import (freeze_estimate, get_estimate, preview_estimate_transfer,
                                       record_event, save_draft, transfer_estimate_items)
from docflow.service.repository import ServiceStore
from docflow.service.validation import ServiceError
from test_stage1_document_actions import idle
from test_stage10_rc18_hotfix import journal


def approved_quote(store, key):
    rows = [
        {'id':'diagnostics','kind':'work','name':'Диагностика','price':'500'},
        {'id':'replacement','kind':'work','name':'Замена уплотнителей','price':'1500'},
        {'id':'seals','kind':'part','name':'Комплект уплотнителей','price':'1200'},
    ]
    save_draft(store,key,rows)
    estimate = freeze_estimate(store,key,'preliminary','Учебный оператор')
    return estimate,rows


def test_owner_flow_distinguishes_approval_and_transfers_selected_lines_atomically(tmp_path):
    store = ServiceStore(tmp_path/'project')
    key = store.intake(client={'name':'ООО «Тест-Сервис»'},
                       equipment={'number':'TEST-2026-001','model':'Мойка Kärcher K5'},
                       complaint='Не набирает давление')
    store.save_repair(key,{'defects':'Износ уплотнителей насоса','approval':'Согласовано',
                           'accessories':'Аппарат, шланг, пистолет'})
    estimate,rows = approved_quote(store,key)
    with store.db.connection() as connection:
        quote = get_estimate(connection,estimate)
        assert quote['state']=='prepared'
    assert store.snapshot(key)['repair']['approval']=='Согласовано'
    with pytest.raises(ServiceError,match='согласованную'):
        preview_estimate_transfer(store,key,estimate)
    record_event(store,estimate,'approved','Учебный оператор','Подтверждение в синтетическом сценарии')
    preview = preview_estimate_transfer(store,key,estimate)
    assert store.snapshot(key)['totals']['total']==0
    assert transfer_estimate_items(store,key,estimate,['replacement'],preview['revision'])==1
    assert store.snapshot(key)['totals']['total']==150000
    latest = preview_estimate_transfer(store,key,estimate)
    with pytest.raises(ServiceError):
        transfer_estimate_items(store,key,estimate,['diagnostics','replacement'],latest['revision'])
    assert store.snapshot(key)['totals']['total']==150000
    assert transfer_estimate_items(store,key,estimate,['diagnostics','seals'],latest['revision'])==2
    store.add_payment(key,'2000')
    snapshot=store.snapshot(key)
    assert [snapshot['totals'][v] for v in ('total','paid','balance')]==[320000,200000,120000]
    assert snapshot['repair']['status']=='accepted'
    assert len(snapshot['repair_status_history'])==1
    assert next(q for q in snapshot['estimates'] if q['id']==estimate)['payload_sha256']==quote['payload_sha256']
    save_draft(store,key,rows)
    duplicate=freeze_estimate(store,key,'preliminary','Учебный оператор','Учебная редакция')
    record_event(store,duplicate,'approved','Учебный оператор','Повтор той же спецификации')
    assert not preview_estimate_transfer(store,key,duplicate)['lines']
    final=freeze_estimate(store,key,'final','Учебный оператор','Проверка итоговых позиций')
    record_event(store,final,'approved','Учебный оператор','Тестовый ответ по итогу')
    with pytest.raises(ServiceError,match='уже отражает'):
        preview_estimate_transfer(store,key,final)
    document=generate_document(store,key,'handover')
    original=sha256(document.read_bytes()).hexdigest()
    target=restore_backup(create_backup(store,tmp_path/'copy.zip'),tmp_path/'restored')
    restored=ServiceStore(target)
    assert restored.snapshot(key)['totals']['balance']==120000
    assert not preview_estimate_transfer(restored,key,estimate)['lines']
    assert sha256((target/document.relative_to(store.root)).read_bytes()).hexdigest()==original
    assert sha256(document.read_bytes()).hexdigest()==original


def test_owner_ui_transfer_handover_and_three_document_steps(journal,monkeypatch):
    app,window,workspace,key=journal
    store=workspace.store
    estimate,_=approved_quote(store,key)
    record_event(store,estimate,'approved','Учебный оператор','Решение учебного заказчика')
    workspace.open_repair(key,'Согласование')
    idle(app,workspace)
    editor=workspace.current_page
    try:
        assert 'Согласована' in editor.agreement_metrics[1].text()
        assert '№1' in editor.agreement_version.text()
        editor.tabs.show_section('Работы')
        editor.transfer_button.click()
        idle(app,workspace)
        page=workspace.current_page
        assert not page.apply.isEnabled()
        page.lines.item(0).setCheckState(Qt.CheckState.Checked)
        assert '500,00' in page.total.text()
        decisions=[]
        monkeypatch.setattr('docflow.ui.service.estimate_transfer.confirm',lambda *a,**k:False)
        page.apply_selection()
        assert store.snapshot(key)['totals']['total']==0
        page.mark_all(True)
        monkeypatch.setattr('docflow.ui.service.estimate_transfer.confirm',lambda *a,**k:True)
        page.apply_selection()
        idle(app,workspace)
        store.add_payment(key,'2000')
        editor.install(store.snapshot(key))
        editor.tabs.show_section('Статус и история')
        editor.fields['accessories'].setPlainText('Аппарат, шланг, пистолет')
        editor.copy_accessories()
        assert 'шланг' in editor.fields['issued_accessories'].toPlainText()
        editor.fields['handover'].setPlainText('Учебный получатель')
        editor.fields['discount'].setText('1200')
        editor.next_button.click()
        assert editor.tabs.is_section('Финансы')
        assert 'изменение скидки' in editor.save_error.text()
        assert store.snapshot(key)['totals']['balance']==120000
        editor.fields['discount'].setText('0.00')
        editor.tabs.show_section('Статус и история')
        monkeypatch.setattr('docflow.ui.service.repair_editor.confirm',lambda parent,note,*a,**k:decisions.append(note) and False)
        editor.next_button.click()
        assert '1 200,00' in decisions[-1] and 'Акт передачи ещё не создан' in decisions[-1]
        assert store.snapshot(key)['repair']['status']=='accepted'
        monkeypatch.setattr('docflow.ui.service.repair_editor.confirm',lambda *a,**k:True)
        editor.next_button.click()
        idle(app,workspace)
        assert store.snapshot(key)['repair']['status']=='issued'
        assert store.snapshot(key)['totals']['balance']==120000
        editor.handover_document_button.click()
        wizard=editor.document_wizard
        assert wizard.doc_kind.currentData()=='handover' and 'из 3' in wizard.step.text()
        wizard.check_document(render=True)
        idle(app,workspace)
        assert wizard.prepared and wizard.pages.currentIndex()==1
        assert not workspace.store.documents()
        wizard.zoom(1)
        assert wizard.zoom_steps==1
        wizard.create()
        idle(app,workspace)
        assert wizard.pages.currentIndex()==2 and 'Версия 1' in wizard.result_info.text()
        saved=wizard._last_document
        wizard.template_path.setText(str(saved))
        wizard.start('completion')
        assert not wizard.template_path.text()
        assert editor.handover_document_status()=='present'
        editor.fields['handover'].setPlainText('Другой учебный получатель')
        assert editor.handover_document_status()=='check'
        editor.fields['handover'].setPlainText('Учебный получатель')
        saved.rename(saved.with_suffix('.saved'))
        wizard.back_to_repair()
        assert editor.tabs.is_section('Статус и история')
        assert editor.handover_document_status()=='unavailable'
    finally:
        # Leave the synthetic editor clean so the fixture can close it offscreen.
        editor.install(store.snapshot(key))
