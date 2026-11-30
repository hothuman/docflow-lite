from dataclasses import replace
from pathlib import Path

from openpyxl import Workbook
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication

from docflow.cli import demo_profile
from docflow.profile import Profile
from docflow.release_check import wait_idle
from docflow.ui.window import MainWindow
from test_stage9_core import write_workbook


def test_in_window_report_and_second_run_preserve_previous_package(tmp_path, monkeypatch):
    source = tmp_path / 'clients.xlsx'
    write_workbook(source, last_service=None)
    profile = Profile.load(demo_profile())
    # Two templates already prefixed in order, as frequently supplied by users.
    templates = [tmp_path / f'{index:02d}_Форма.docx' for index in (1,2)]
    for template, original in zip(templates, profile.templates):
        template.write_bytes(original.read_bytes())
    profile = replace(profile, data_file=source, templates=templates, sheet='Clients')
    window = MainWindow(service_root=tmp_path / 'job')
    window.resize(560, 320)
    window.show()
    try:
        window.apply_profile(profile)
        wait_idle(window)
        window.navigate(3)
        assert 'Пример файла: 01_Форма.docx' in window.folder_preview.text()
        window.output_path.setText(str(tmp_path/'output'))
        window.start_generation()
        wait_idle(window)
        first = window.last_result
        assert (first.accepted, first.rejected, first.documents) == (2,1,4)
        assert {Path(path).name for path in first.files} == {'01_Форма.docx','02_Форма.docx'}
        previous = {p.relative_to(first.directory):p.read_bytes() for p in first.directory.rglob('*') if p.is_file()}
        external = []
        monkeypatch.setattr(QDesktopServices,'openUrl',lambda url: external.append(url.toLocalFile()) or True)
        window.report_btn.click()
        QApplication.processEvents()
        assert window.result_report_area.isVisible() and not external
        report = window.result_report.toPlainText()
        assert 'Создано DOCX: 4' in report and 'Пропущено строк: 1' in report
        assert 'Строка 4 · Сумма (amount): Введите число не меньше 0' in report
        assert 'Услуга (service): Обязательное поле пусто' in report
        window.result_report_btn.click()
        assert window.result_report_area.isHidden()
        window.name_selector.setCurrentText('Клиент')
        window.new_run_btn.click()
        assert window.name_selector.currentText() == 'Клиент' and window.progress.value() == 0
        window.result_open_btn.click()
        assert Path(external[-1]) == first.directory
        window.reload_data()
        wait_idle(window)
        assert window.name_selector.currentText() == 'Клиент'
        window.start_generation()
        wait_idle(window)
        assert window.last_result.directory != first.directory
        assert all((first.directory/path).read_bytes() == value for path,value in previous.items())

        other = tmp_path/'other.xlsx'
        book = Workbook()
        sheet = book.active
        sheet.title = 'Clients'
        sheet.append(['Номер','Заказчик','Услуга','Сумма','Дата','Email'])
        sheet.append(['0001','Учебное имя','Диагностика',10,'2026-12-01','example@example.invalid'])
        book.save(other)
        window._load_data(other)
        wait_idle(window)
        assert window.name_selector.currentText() == ''
        assert 'Столбец «Клиент» отсутствует' in window.status.text()
        assert window.last_result.documents == 4
    finally:
        wait_idle(window)
        window.close()


def test_duplicate_names_remain_deterministic_and_rules_fit(tmp_path):
    from docflow.batch import document_filename
    assert document_filename(1,'01_request')=='01_request.docx'
    assert document_filename(2,'01_request')=='02_01_request.docx'
    assert document_filename(1,'CON')=='01__CON.docx'
    window=MainWindow(service_root=tmp_path/'job')
    window.resize(560,320)
    window.show()
    try:
        window.load_demo()
        wait_idle(window)
        choices=window.mapping_table.cellWidget(0,2)
        assert all(choices.itemText(index) in {'Текст','Дата','Число от 0','Эл. почта'} for index in range(choices.count()))
        index=choices.findData('date')
        choices.setCurrentIndex(index)
        assert 'ГГГГ-ММ-ДД' in choices.accessibleDescription()
        required=max(choices.fontMetrics().horizontalAdvance(choices.itemText(i)) for i in range(choices.count()))
        assert window.mapping_table.columnWidth(2)>=required+44
    finally:
        wait_idle(window)
        window.close()
