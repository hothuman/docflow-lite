"""Qt Widgets workspace. File loading and preview never execute in the UI thread."""
import copy
import time
from pathlib import Path

from PySide6.QtCore import QThread, QTimer, QUrl, Qt, Signal, Slot, QSize, QByteArray
from PySide6.QtGui import QDesktopServices, QColor, QIcon
from PySide6.QtWidgets import (
    QApplication, QBoxLayout, QCheckBox, QComboBox, QFileDialog, QFrame,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMainWindow, QMessageBox, QProgressBar, QPushButton, QScrollArea,
    QSizePolicy, QStackedWidget, QTabWidget, QTableWidget, QTableWidgetItem,
    QTextBrowser, QVBoxLayout, QWidget,
)
from shiboken6 import isValid
from .. import __version__
from ..versioning import stage_label
from ..batch import BatchResult, Prepared, generate, prepare
from ..cli import demo_profile
from ..data import Record, Table, load_table
from ..errors import DocFlowError, GenerationCancelled
from ..profile import Profile
from ..templates import Template
from ..validation import Rule, values_for, validate_mapping
from .diagnostics import record_exception,friendly_error
from .theme import COLORS
from .flow import FlowLayout
from .core_workflow import ColumnChoice
from .widgets import card, icon, section, text
from .mode_switch import ModeSwitch
from .settings import preferences

KINDS = {
    'text': ('Текст', 'Использовать значение как текст'),
    'number': ('Число от 0', 'Число не меньше 0'),
    'email': ('Эл. почта', 'Адрес электронной почты, например mail@example.org'),
    'date': ('Дата', 'Дата в формате ГГГГ-ММ-ДД, например 2026-11-30'),
}


class TaskWorker(QThread):
    completed=Signal(object)
    failed=Signal(str)

    def __init__(self, function, parent=None):
        super().__init__(parent);self.function=function

    def run(self):
        try:self.completed.emit(self.function())
        except (DocFlowError,OSError) as exc:record_exception('Core operation',exc);self.failed.emit(friendly_error(exc))
        except Exception as exc:record_exception('Core task',exc);self.failed.emit(friendly_error(exc))
        finally:self.function=None


class GenerationWorker(QThread):
    advanced=Signal(int,int)
    validated=Signal(object)
    completed=Signal(object)
    failed=Signal(str)
    cancelled=Signal()

    def __init__(self, prepared:Prepared, output:Path, parent=None):
        super().__init__(parent);self.prepared=prepared;self.output=output

    def run(self):
        last=0.0
        def progress(current,total):
            nonlocal last
            now=time.monotonic()
            if current==total or now-last>=.05:
                self.advanced.emit(current,total);last=now
        try:
            issues=[]
            for record in self.prepared.table.records:
                if self.isInterruptionRequested():raise GenerationCancelled()
                issues.extend(values_for(record,self.prepared.profile.mapping,self.prepared.profile.rules)[1])
            self.validated.emit(issues)
            self.completed.emit(generate(self.prepared,self.output,progress,cancelled=self.isInterruptionRequested))
        except GenerationCancelled:self.cancelled.emit()
        except (DocFlowError, OSError) as exc:
            record_exception('Core operation', exc)
            cause = exc.__cause__ if isinstance(exc, DocFlowError) else exc
            if isinstance(cause, (FileExistsError, NotADirectoryError)):
                message = 'Не удалось создать папку для комплекта. Выберите другую папку результатов.'
            elif isinstance(cause, PermissionError):
                message = 'Нет доступа к папке результатов. Проверьте права или выберите другую папку.'
            elif isinstance(cause, OSError):
                message = 'Не удалось сохранить комплект. Проверьте папку результатов и свободное место.'
            else:
                message = friendly_error(exc)
            self.failed.emit(message)
        except Exception as exc:record_exception('Core generation',exc);self.failed.emit(friendly_error(exc))


class MainWindow(QMainWindow):
    PAGE_NAMES=('Выберите таблицу','Шаблоны Word','Проверка данных','Создание документов','О программе','Обзор мастерской')
    NAV_NAMES=('Начало','Шаблоны Word','Поля и проверка','Создание','О программе','Мастерская')

    def __init__(self,service_root=None):
        super().__init__()
        self._service_root=service_root;self.service_workspace=None;self._full_check=None
        settings=preferences()
        def page_setting(key,maximum):
            value=settings.value('workspace/v2/'+key, settings.value('workspace/'+key, 0))
            try:return max(0,min(maximum,int(value)))
            except (TypeError,ValueError):return 0
        self._saved_mode=page_setting('mode',1);self._last_core_page=page_setting('documents',3);self._last_service_page=page_setting('workshop',7)
        self.setWindowTitle(f'DocFlow Lite {__version__}')
        self.setWindowIcon(QIcon(str(Path(__file__).with_name('app.ico'))))
        self.resize(1400,860);self.setMinimumSize(560,320)
        geometry=settings.value('workspace/v2/geometry')
        if isinstance(geometry,QByteArray):self.restoreGeometry(geometry)
        self.table=None;self._demo_table=None;self.templates=[];self.worker=None;self.task_worker=None;self.preview_worker=None
        self.last_result=None;self.encoding='auto';self.sheet=None;self._busy=False
        self._mapping_cache={};self._rules_cache={};self._active_paths=set()
        self._preview_revision=0;self._pending_preview=None;self._preview_job=None
        self._preview_timer=QTimer(self);self._preview_timer.setSingleShot(True)
        self._preview_timer.timeout.connect(self._start_preview)
        from .theme import apply_theme
        apply_theme()
        root=QWidget();root.setObjectName('root');self.setCentralWidget(root)
        outer=QHBoxLayout(root);outer.setContentsMargins(0,0,0,0);outer.setSpacing(0)
        self.rail=QFrame();self.rail.setObjectName('rail');self.rail.setFixedWidth(224)
        nav=QVBoxLayout(self.rail);nav.setContentsMargins(14,22,14,18);nav.setSpacing(8)
        self.brand=text('d/ DocFlow','brand');nav.addWidget(self.brand)
        self.version_label=text(f'{__version__} · {stage_label(__version__)}','version');nav.addWidget(self.version_label)
        self.mode_picker=ModeSwitch();self.mode_picker.setAccessibleName('Документы или Мастерская')
        self.mode_picker.currentIndexChanged.connect(lambda i:self.navigate(5 if i else self.resume_core_page()))
        self.nav_caption=text('ДОКУМЕНТЫ','eyebrow');nav.addWidget(self.nav_caption)
        nav.addSpacing(8);self.nav_buttons=[]
        for index,kind in enumerate(('document','templates','fields','check','info','templates')):
            button=QPushButton(self.NAV_NAMES[index]);button.setObjectName('nav')
            button.setCheckable(True);button.setIcon(icon(kind));button.setIconSize(QSize(21,21))
            button.setToolTip(self.NAV_NAMES[index]);button.setAccessibleName(self.NAV_NAMES[index])
            button.clicked.connect(lambda checked=False,i=index:self.navigate(i))
            nav.addWidget(button);self.nav_buttons.append(button)
        self.service_nav=[]
        for i,(label,kind) in enumerate(zip(('Обзор','Оборудование','Ремонты','Клиенты','Финансы','Журнал актов','Сметы','Настройки'),('check','tool','history','people','money','document','document','gear'))):
            button=QPushButton(label);button.setObjectName('nav');button.setCheckable(True);button.setIcon(icon(kind));button.setToolTip(label);button.setAccessibleName(label if i!=5 else 'Документы мастерской')
            button.clicked.connect(lambda checked=False,index=i:self._navigate_service(index))
            button.hide();self.service_nav.append(button)
        for i in (0,2,1,3,5):nav.addWidget(self.service_nav[i])
        self.account_caption=text('УЧЁТ И НАСТРОЙКИ','eyebrow');self.account_caption.setContentsMargins(0,12,0,0);self.account_caption.hide();nav.addWidget(self.account_caption)
        for i in (4,6):nav.addWidget(self.service_nav[i])
        ordered=[self.service_nav[i] for i in (0,2,1,3,5,4,6,7)]
        nav.addStretch();nav.addWidget(self.service_nav[7])
        for a,b in zip(ordered,ordered[1:]):QWidget.setTabOrder(a,b)
        self.local_note=text('Локальная обработка\nБез сети и телеметрии','muted');nav.addWidget(self.local_note)
        outer.addWidget(self.rail)
        self.work=QWidget();self.work.setObjectName('work');outer.addWidget(self.work,1)
        work=QVBoxLayout(self.work);work.setContentsMargins(22,20,22,12);work.setSpacing(10)
        mode_row=QHBoxLayout();mode_row.addWidget(self.mode_picker);mode_row.addStretch(1);self.about_button=self.button('О программе',lambda:self.navigate(4));mode_row.addWidget(self.about_button);work.addLayout(mode_row)
        header=QHBoxLayout();titles=QVBoxLayout();titles.setSpacing(5)
        self.breadcrumb=text('CORE / LITE · ДОКУМЕНТЫ','eyebrow');titles.addWidget(self.breadcrumb)
        self.title=text(self.PAGE_NAMES[0],'title');titles.addWidget(self.title)
        self.subtitle=text('Таблица → ваши шаблоны Word → комплект документов','muted');titles.addWidget(self.subtitle)
        header.addLayout(titles,1)
        self.demo_btn=self.button('Открыть учебный пример',self.load_demo);self.demo_btn.setToolTip('Открыть встроенные вымышленные данные и два DOCX-шаблона')
        self.folder_btn=self.button('Открыть папку',self.open_result,'folder');self.folder_btn.setEnabled(False)
        self.folder_btn.hide();work.addLayout(header)
        self.operation_notice=text('','operationNotice');self.operation_notice.setAccessibleName('Сообщение о действии');self.operation_notice.setMaximumHeight(64);self.operation_notice.hide();work.addWidget(self.operation_notice)
        self.core_route=QFrame();self.core_route.setObjectName('coreJourney');route=FlowLayout(self.core_route);self.route_buttons=[]
        for i,label in enumerate(('1  Таблица','2  Шаблоны','3  Проверка','4  Создание')):
            b=self.button(label,lambda checked=False,index=i:self.navigate(index));b.setObjectName('journey');b.setCheckable(True);route.addWidget(b);self.route_buttons.append(b)
        work.addWidget(self.core_route)
        self.pages=QStackedWidget();work.addWidget(self.pages,1)
        self._build_create();self._build_templates();self._build_mapping();self._build_result();self._build_about();self.pages.addWidget(QWidget())
        self.status=text('Откройте демопример или выберите свои файлы','status');self.status.setAccessibleName('Текущий статус')
        self.footer_layout=QHBoxLayout();self.footer_layout.setSpacing(8)
        self.core_back=self.button('← Назад',self._core_previous_step)
        self.core_back.setAccessibleName('Назад на предыдущий шаг')
        self.footer_layout.addWidget(self.core_back)
        self.footer_layout.addWidget(self.status,1)
        self.footer_layout.addStretch()
        self.cancel_btn=self.button('Отменить генерацию',self.cancel_generation)
        self.cancel_btn.setToolTip('Дождаться текущего документа и удалить незавершённый новый пакет')
        self.cancel_btn.hide();self.footer_layout.addWidget(self.cancel_btn)
        self.core_next=self.button('Выбрать таблицу',self.core_next_step,primary=True);self.footer_layout.addWidget(self.core_next)
        self.footer_layout.addWidget(self.result_file_btn)
        self._pinned_action=None;work.addLayout(self.footer_layout)
        self.compact_settings=self.button('Настройки',lambda:self._navigate_service(7),'gear')
        self.compact_settings.setAccessibleName('Настройки мастерской')
        self.compact_settings.setObjectName('compactSettings')
        work.addWidget(self.compact_settings,0,Qt.AlignmentFlag.AlignLeft)
        self.navigate(5 if self._saved_mode else self.resume_core_page());self._responsive();self.update_readiness()
        from PySide6.QtGui import QShortcut,QKeySequence
        self.settings_shortcut=QShortcut(QKeySequence('Ctrl+,'),self)
        self.settings_shortcut.activated.connect(lambda:self._navigate_service(7) if self.pages.currentIndex()==5 else None)
        self.profile_shortcut=QShortcut(QKeySequence.StandardKey.Save,self);self.profile_shortcut.activated.connect(lambda:self.save_profile(background=True) if self.pages.currentIndex()<4 and self.table and not self._busy else None)

    def button(self,title,callback,kind=None,primary=False):
        button=QPushButton(title)
        if kind:button.setIcon(icon(kind,COLORS['accentText'] if primary else COLORS['muted']))
        if primary:button.setObjectName('primary')
        button.clicked.connect(callback);button.setAccessibleName(title)
        return button

    def page(self):
        scroll=QScrollArea();scroll.setWidgetResizable(True)
        scroll.setObjectName('corePageScroll')
        scroll.setAccessibleName(self.PAGE_NAMES[self.pages.count()])
        page=QWidget();page.setObjectName('page');scroll.setWidget(page)
        self.pages.addWidget(scroll);layout=QVBoxLayout(page);layout.setContentsMargins(0,0,2,0);layout.setSpacing(10)
        return page,layout

    def _build_create(self):
        from .core_workflow import build_create
        build_create(self)

    def _build_templates(self):
        _, layout = self.page()
        self.template_columns = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.template_columns.setSpacing(12)
        layout.addLayout(self.template_columns)
        library, body = section()
        self.template_columns.addWidget(library, 3)
        body.addWidget(self.template_summary)
        self.templates_empty = text(
            'Добавьте один или несколько файлов DOCX. DocFlow заполнит отмеченные шаблоны для каждой подходящей строки.',
            'coreLead')
        body.addWidget(self.templates_empty)
        self.template_list = QListWidget()
        self.template_list.setObjectName('coreTemplates')
        self.template_list.setMinimumHeight(180)
        self.template_list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.template_list.setAccessibleName('Шаблоны для текущего комплекта')
        self.template_list.setAccessibleDescription('Нажмите пробел, чтобы включить или исключить выбранный шаблон.')
        self.template_list.itemChanged.connect(self._template_toggled)
        self.template_list.currentRowChanged.connect(self._template_detail)
        body.addWidget(self.template_list, 1)
        actions = FlowLayout()
        self.template_add_btn = self.button('Добавить DOCX', self.select_templates, 'plus')
        self.add_btn = self.template_add_btn
        self.remove_btn = self.button('Убрать из списка', self.remove_template)
        actions.addWidget(self.template_add_btn)
        actions.addWidget(self.remove_btn)
        body.addLayout(actions)
        body.addWidget(text('Файл на диске сохраняется, если убрать шаблон из списка.', 'muted'))

        self.template_detail, details = section('Выбранный шаблон', role='coreSubsection')
        self.template_columns.addWidget(self.template_detail, 2)
        self.template_name = text('', 'coreMeta')
        details.addWidget(self.template_name)
        self.template_fields = QTextBrowser()
        self.template_fields.setObjectName('corePlainDetails')
        self.template_fields.setAccessibleName('Поля выбранного шаблона Word')
        self.template_fields.setMinimumHeight(94)
        self.template_fields.setMaximumHeight(178)
        details.addWidget(self.template_fields)
        details.addWidget(text('На следующем шаге укажите, из каких столбцов брать значения для этих полей.', 'muted'))
        details.addStretch()
        layout.addStretch()

    def _template_detail(self, row):
        exists = 0 <= row < len(self.templates)
        self.template_detail.setVisible(exists)
        self.remove_btn.setEnabled(exists and not self._busy)
        if exists:
            template = self.templates[row]
            self.template_name.setText(template.path.name)
            self.template_name.setToolTip(str(template.path))
            self.template_fields.setPlainText(
                '\n'.join('{{' + name + '}}' for name in sorted(template.fields))
                or 'В этом файле нет полей для заполнения.')

    def _build_mapping(self):
        from .configuration import propose, restore
        from .core_workflow import ValidationPanel, add_preview_selectors, paper
        _, layout = self.page()
        self.validation_panel = ValidationPanel(self)
        layout.addWidget(self.validation_panel)
        self.validation_report = self.validation_panel.report
        self.check_columns = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        self.check_columns.setSpacing(12)
        layout.addLayout(self.check_columns)

        box, body = section('Поля Word и столбцы таблицы')
        self.check_columns.addWidget(box, 4)
        self.config_message = text('Выберите столбец для каждого поля.', 'muted')
        body.addWidget(self.config_message)
        self.preview_jump = self.button('К текстовому примеру', self._focus_preview, 'document')
        body.addWidget(self.preview_jump, alignment=Qt.AlignmentFlag.AlignLeft)
        self.mapping_table = QTableWidget(0, 4)
        self.mapping_table.setMinimumHeight(272)
        self.mapping_table.setObjectName('coreFieldMapping')
        self.mapping_table.setAccessibleName('Связи переменных со столбцами таблицы')
        self.mapping_table.setAlternatingRowColors(True)
        self.mapping_table.setShowGrid(False)
        self.mapping_table.setHorizontalHeaderLabels(['Поле Word', 'Столбец таблицы', 'Правило', 'Обязательное'])
        header = self.mapping_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setMinimumSectionSize(62)
        rule_width = max(self.fontMetrics().horizontalAdvance(label) for label, _ in KINDS.values()) + 52
        for column, width in ((0, 158), (2, max(140, rule_width)), (3, 112)):
            header.resizeSection(column, width)
        self.mapping_table.verticalHeader().hide()
        body.addWidget(self.mapping_table, 1)
        self.mapping_feedback = text('', 'muted')

        assistance = FlowLayout()
        self.suggest_config_btn = self.button('Предложить связи', lambda: propose(self), 'fields')
        self.restore_config_btn = self.button('Вернуть прежние настройки', lambda: restore(self), 'history')
        self.restore_config_btn.setEnabled(False)
        self.restore_config_btn.setToolTip('Возвращает предыдущие связи, правила, таблицу и шаблоны в текущем сеансе.')
        self.diagnose_templates_btn = self.button('Диагностика шаблонов', self.diagnose_templates)
        for control in (self.suggest_config_btn, self.restore_config_btn, self.diagnose_templates_btn):
            assistance.addWidget(control)
        body.addLayout(assistance)
        self.template_diagnostics = QTextBrowser()
        self.template_diagnostics.setAccessibleName('Диагностика шаблонов и выбранной записи')
        self.template_diagnostics.setMinimumHeight(100)
        self.template_diagnostics.setMaximumHeight(200)
        self.template_diagnostics.hide()
        body.addWidget(self.template_diagnostics)
        profile = FlowLayout()
        self.open_profile_btn = self.button('Открыть профиль', self.open_profile, 'folder')
        self.save_profile_btn = self.button('Сохранить профиль', lambda: self.save_profile(background=True))
        profile.addWidget(self.open_profile_btn)
        profile.addWidget(self.save_profile_btn)
        body.addLayout(profile)

        preview_box, preview_body = section('Текстовый предпросмотр', role='corePreviewWell')
        self.check_columns.addWidget(preview_box, 2)
        self.config_row = QComboBox()
        self.config_row.setModel(self.record_model)
        self.config_template = QComboBox()
        self.config_template.setModel(self.template_selector.model())
        for mirror, original in ((self.config_row, self.row_selector), (self.config_template, self.template_selector)):
            mirror.currentIndexChanged.connect(original.setCurrentIndex)
            original.currentIndexChanged.connect(mirror.setCurrentIndex)
        add_preview_selectors(preview_body, self.config_row, self.config_template)
        preview_body.addWidget(text('Показывает подставленный текст. Оформление проверьте в Word.', 'muted'))
        self.config_preview = paper('Текстовый пример настройки')
        self.config_preview.setMinimumHeight(170)
        preview_body.addWidget(self.config_preview, 1)
        self.preview_text.textChanged.connect(lambda: self.config_preview.setPlainText(self.preview_text.toPlainText()))
        layout.addStretch()

    def _focus_preview(self):
        self.config_row.setFocus(Qt.FocusReason.OtherFocusReason)
        self.pages.widget(2).ensureWidgetVisible(self.config_row, 5, 6)

    def _build_result(self):
        from .core_workflow import build_result
        build_result(self)

    def _build_about(self):
        page,layout=self.page()
        box,body=section('DocFlow Lite', f'Версия {__version__} · {stage_label(__version__)}')
        layout.addWidget(box)
        body.addWidget(text('Документы: заполнение шаблонов Word по таблице Excel или CSV.'))
        body.addWidget(text('Мастерская: ремонты, сметы, документы и резервные копии локального проекта.'))
        body.addWidget(text('Данные и шаблоны обрабатываются на этом компьютере.', 'muted'))
        body.addWidget(text('До 5 000 записей, 100 столбцов и 20 DOCX-шаблонов за запуск. Исходники не перезаписываются.'))
        body.addWidget(text('Поддерживаются простые переменные {{поле}}. В Core нет PDF-экспорта, циклов и истории. Service отдельно ведёт ремонты и поддерживает ограниченное повторение строк. Текстовый предпросмотр не заменяет проверку оформления в Word/LibreOffice.','muted'))
        body.addWidget(text('© 2026 Гапоненко Ростислав Дмитриевич. Бесплатное личное и деловое использование по условиям поставки.'))
        body.addWidget(text('Используются Qt / PySide6 / Shiboken под LGPLv3 и другие сторонние библиотеки. Их лицензии сохраняются; совместимая замена LGPL-библиотек допускается.','muted'))
        from pathlib import Path
        license_path=Path(__file__).resolve().parents[1]/'resources'/'LICENSE.txt'
        license_button=QPushButton('Условия использования')
        license_button.clicked.connect(lambda:QDesktopServices.openUrl(QUrl.fromLocalFile(str(license_path))))
        body.addWidget(license_button)
        layout.addStretch()

    def resume_core_page(self):
        if not self.table:
            return 0
        if not self.active_templates():
            return min(1, self._last_core_page)
        if self._last_core_page == 3:
            try:
                self.snapshot()
            except DocFlowError:
                return 2
        return self._last_core_page

    def navigate(self,index,*,internal=False):
        previous=self.pages.currentIndex()
        if not internal and index!=previous:
            busy=self._busy or (self.service_workspace and self.service_workspace.worker)
            dirty=self.service_workspace and any(getattr(d,'dirty',False) for d in (
                *self.service_workspace.dialogs, *(r.widget for r in self.service_workspace.pages.routes)))
            if busy or dirty:
                message='Дождитесь завершения операции перед переходом.' if busy else 'Сначала сохраните или закройте открытую форму ремонта.'
                self.status.setText(message)
                self.operation_notice.setText(message);self.operation_notice.show()
                self._sync_footer_status()
                self.mode_picker.blockSignals(True);self.mode_picker.setCurrentIndex(1 if previous==5 else 0);self.mode_picker.blockSignals(False);return
        if index==5 and self.service_workspace is None:
            from .service.workspace import ServiceWorkspace
            self.service_workspace=ServiceWorkspace(self,self._service_root,shell_navigation=True)
            self.service_workspace.tabs.currentChanged.connect(self._service_section_changed)
            self.service_workspace.page_changed.connect(self._service_page_changed)
            old=self.pages.widget(5);self.pages.removeWidget(old);old.deleteLater();self.pages.addWidget(self.service_workspace)
            self.service_workspace.tabs.setCurrentIndex(self._last_service_page)
        if (index==5)!=(previous==5):self._clear_notice()
        self.pages.setCurrentIndex(index)
        self.title.setText('Результаты создания' if index==3 and self.last_result else self.PAGE_NAMES[index])
        if index < 4:
            self.pages.currentWidget().setAccessibleName(self.title.text())
        if index<4:self._last_core_page=index
        self.mode_picker.blockSignals(True);self.mode_picker.setCurrentIndex(1 if index==5 else 0);self.mode_picker.blockSignals(False)
        self.nav_caption.setText('РАБОЧИЕ РАЗДЕЛЫ' if index==5 else 'ДОКУМЕНТЫ')
        self.breadcrumb.setText('МАСТЕРСКАЯ' if index==5 else 'ДОКУМЕНТЫ')
        for i,b in enumerate(self.nav_buttons):b.setVisible(index!=5 and i in (0,4))
        for b in self.service_nav:b.setVisible(index==5)
        if index==5:self._service_section_changed(self.service_workspace.tabs.currentIndex())
        self.folder_btn.hide()
        self.generate_btn.setVisible(index==3 and self.cancel_btn.isHidden())
        if index==5:
            if not hasattr(self,'_core_status'):self._core_status=self.status.text()
            self.status.setText('Найдите аппарат или начните новый ремонт')
        elif hasattr(self,'_core_status'):
            self.status.setText(self._core_status);del self._core_status
        if index != 5:
            subtitles = (
                '',
                'Выберите, какие документы создавать для каждой готовой строки.',
                '',
                '',
                '',
            )
            self.subtitle.setText(subtitles[index])
        for i,button in enumerate(self.nav_buttons):button.setChecked(i==index or i==0 and index<4)
        self._responsive();self.update_readiness();self.remember_location()

    def remember_location(self):
        settings=preferences()
        settings.setValue('workspace/v2/mode',1 if self.pages.currentIndex()==5 else 0)
        settings.setValue('workspace/v2/documents',self._last_core_page)
        settings.setValue('workspace/v2/workshop',self._last_service_page)
        settings.sync()

    def _navigate_service(self,index):
        self.service_workspace.go_to_section(index)

    def _service_page_changed(self):
        self._service_section_changed(self.service_workspace.tabs.currentIndex())

    def _service_subtitle(self,index):
        return ('Всё, что нужно для работы мастерской','Каждый аппарат и вся история обращений','Текущие обращения и этапы выполнения','Контакты и история работы с заказчиками','Стоимость, учтённые оплаты и остатки','Созданные формы и версии документов','Предварительные и окончательные расчёты','Проект, импорт и сохранность данных')[index]

    def _service_section_changed(self,index):
        self._last_service_page=index
        for i,b in enumerate(self.service_nav):b.setChecked(i==index)
        if self.pages.currentIndex()==5:
            titles=self.service_workspace.pages.titles
            section=('Обзор мастерской','Оборудование','Журнал ремонтов','Клиенты','Финансы','Журнал актов','Сметы','Настройки мастерской')[index]
            project_start = index == 0 and self.service_workspace.store is None and not titles
            self.title.setText(titles[-1] if titles else 'Откройте проект мастерской' if project_start else section)
            self.subtitle.setText('' if titles else self._service_subtitle(index))
            self._responsive()
            self.remember_location()

    def resizeEvent(self,event):
        super().resizeEvent(event)
        if hasattr(self,'core_route'):self._responsive()

    def _responsive(self):
        service=self.pages.currentIndex()==5
        fm=self.fontMetrics()
        compact=self.width()<max(800,fm.horizontalAdvance('Настройки мастерской')*6) or self.height()<max(590,fm.height()*27)
        self.rail.setVisible(not compact);self.rail.setFixedWidth(204)
        self.version_label.setVisible(self.height()>=650);self.local_note.setVisible(self.height()>=700)
        self.breadcrumb.hide();self.subtitle.setVisible(self.height()>=600)
        short_journal=service and self._last_service_page==2 and self.height()<490
        detail=bool(service and self.service_workspace and self.service_workspace.current_page is not None)
        short_detail=detail and self.height()<530
        short_settings = (service and not detail and self.height() < 490
                          and self.service_workspace.tabs.currentWidget() is self.service_workspace.settings_page)
        core_start = self.pages.currentIndex() == 0 and not self.table
        short_core = self.pages.currentIndex() < 4 and self.height() < 430
        short_content = short_journal or short_detail or short_settings or short_core
        self.title.setVisible(not (short_detail or short_settings or core_start or short_core))
        self.source_heading.setVisible(not short_core)
        self.work.layout().setSpacing(5 if short_content else 10)
        vertical_margin=6 if short_content else 10
        self.work.layout().setContentsMargins(12 if compact else 22,vertical_margin,12 if compact else 22,vertical_margin)
        if self.service_workspace:
            self.service_workspace.set_compact_layout(short_journal or short_detail or short_settings, settings=short_settings)
            detail=self.service_workspace.current_page is not None
            self.service_workspace.section_picker.setVisible(service and compact and not detail)
            if service:self.subtitle.hide()
        self.account_caption.setVisible(service and self.height()>=600)
        self.nav_caption.setVisible(service and self.height()>=600)
        self.core_route.setVisible(self.pages.currentIndex() < 4 and not core_start)
        self._sync_footer_status()
        if not service:
            self.subtitle.setVisible(self.height() >= 600 and bool(self.subtitle.text()))
        work_width = self.width() - (24 if compact else 248)
        check_direction = (QBoxLayout.Direction.LeftToRight if work_width >= 1010
                           else QBoxLayout.Direction.TopToBottom)
        if self.check_columns.direction() != check_direction:
            self.check_columns.setDirection(check_direction)
        self.preview_jump.setVisible(check_direction == QBoxLayout.Direction.TopToBottom)
        template_direction = (QBoxLayout.Direction.LeftToRight if work_width >= 710
                              else QBoxLayout.Direction.TopToBottom)
        if self.template_columns.direction() != template_direction:
            self.template_columns.setDirection(template_direction)
        self.about_button.setVisible(compact)
        self.compact_settings.setVisible(compact and service and not (short_detail or short_settings))
        if hasattr(self,'core_next'):
            if self._pinned_action is None:self.footer_layout.addWidget(self.generate_btn);self._pinned_action=True

    def _sync_footer_status(self):
        page = self.pages.currentIndex()
        reviewed = page == 2 and self.validation_panel.mode == 'rows'
        visible = (self.height() >= 500 and page < 4 and self.operation_notice.isHidden()
                   and not reviewed and (page != 3 or not self.last_result))
        self.status.setVisible(visible)

    def active_templates(self):return [t for t in self.templates if t.path in self._active_paths]

    def error(self,message):
        self.status.setText('Ошибка: '+str(message))
        self.report_text.setPlainText(str(message))
        if not self.last_result:
            self.result_report.setPlainText(str(message))
        self._set_notice_error(True)
        self.operation_notice.setText('Ошибка: '+str(message));self.operation_notice.setToolTip(str(message));self.operation_notice.show()
        self.validation_panel.set_error(str(message),self.validation_signature())
        self.tabs.setCurrentIndex(2)
        self._sync_footer_status()
    def _clear_notice(self):
        self.operation_notice.hide();self.operation_notice.clear();self.operation_notice.setToolTip('')
        self._set_notice_error(False)
        self._sync_footer_status()

    def _set_notice_error(self, is_error):
        self.operation_notice.setProperty('isError', is_error)
        self.operation_notice.style().unpolish(self.operation_notice)
        self.operation_notice.style().polish(self.operation_notice)

    def _task(self,function,success,message):
        if self._busy:return
        previous_focus = self.focusWidget()
        self._task_focus = previous_focus if previous_focus and self.isAncestorOf(previous_focus) else None
        self._clear_notice()
        self._task_success=success;self.set_busy(True);self.status.setText(message)
        self.operation_notice.setText(message);self.operation_notice.show()
        self._sync_footer_status()
        self.task_worker=TaskWorker(function,self)
        self.task_worker.completed.connect(self._task_result);self.task_worker.failed.connect(self.error)
        self.task_worker.finished.connect(self._task_finished);self.task_worker.start()

    @Slot(object)
    def _task_result(self,value):
        try:self._task_success(value)
        except (DocFlowError,OSError) as exc:self.error(exc)

    @Slot()
    def _task_finished(self):
        self.task_worker.deleteLater();self.task_worker=None;self._task_success=None
        self.set_busy(False)
        if not self.status.text().startswith('Ошибка:'):self.operation_notice.hide()
        self._sync_footer_status()
        previous_focus, self._task_focus = self._task_focus, None
        if previous_focus and self.isActiveWindow():
            if self.pages.currentIndex() == 2 and previous_focus is self.core_next and self.validation_panel.first.isVisible():
                self.validation_panel.first.setFocus(Qt.FocusReason.OtherFocusReason)
            elif isValid(previous_focus) and previous_focus.isVisible() and previous_focus.isEnabled():
                previous_focus.setFocus(Qt.FocusReason.OtherFocusReason)
            else:
                self._focus_core_action()

    def load_demo(self):
        def install_demo(prepared):
            self._demo_table=prepared.table
            self._install_prepared(prepared)
        self._task(lambda:prepare(Profile.load(demo_profile())),install_demo,'Загружаю встроенный демопример…')

    def apply_profile(self,profile):
        """Synchronous installation API for tests/tools; interactive actions use _task."""
        try:self._install_prepared(prepare(profile))
        except (DocFlowError,OSError) as exc:self.error(exc)

    def _install_prepared(self,prepared):
        from .configuration import checkpoint
        checkpoint(self,internal=True)
        self.table=prepared.table;self.templates=list(prepared.templates);self._active_paths={t.path for t in self.templates}
        self.encoding=prepared.profile.encoding;self.sheet=prepared.profile.sheet
        self.encoding_selector.setCurrentIndex(self.encoding_selector.findData(self.encoding))
        self.sheet_input.setText(self.sheet or '')
        self._mapping_cache={};self._rules_cache={}
        self.refresh(prepared.profile.mapping,prepared.profile.rules,prepared.profile.name_column)
        self.status.setText('Файлы загружены. Проверьте данные и предпросмотр перед генерацией')

    def select_data(self):
        if self._busy:return
        path,_=QFileDialog.getOpenFileName(self,'Открыть таблицу','','Таблицы (*.xlsx *.csv)')
        if path:self._load_data(path)

    def reload_data(self):
        if self.table:self._load_data(self.table.source)
        else:self.error('Сначала выберите таблицу')

    def _load_data(self,path):
        encoding = self.encoding_selector.currentData() or 'auto'
        sheet = self.sheet_input.text().strip() or None
        def install(table):
            from .configuration import checkpoint
            checkpoint(self,internal=True)
            folder_column = self.name_selector.currentText()
            mapping,rules=self.mapping();self.table=table;self.encoding=encoding;self.sheet=sheet
            self.refresh(mapping,rules,folder_column)
            message = f'Таблица загружена: {len(table.records)} записей'
            if folder_column and folder_column not in table.headers:
                message += f'. Столбец «{folder_column}» отсутствует. Выберите столбец для названий папок.'
            self.status.setText(message)
        self._task(lambda:load_table(path,encoding=encoding,sheet=sheet),install,'Читаю и проверяю таблицу…')

    def select_templates(self):
        if self._busy:return
        paths,_=QFileDialog.getOpenFileNames(self,'DOCX с переменными {{поле}}','','Word (*.docx)')
        if not paths:return
        if len(set([t.path for t in self.templates]+[Path(p).resolve() for p in paths]))>20:
            self.error('Не более 20 шаблонов');return
        def install(added):
            from .configuration import checkpoint
            checkpoint(self,internal=True)
            mapping,rules=self.mapping()
            self.templates=list({t.path:t for t in self.templates+added}.values())
            self._active_paths.update(t.path for t in added);self.refresh(mapping,rules)
            self.status.setText(f'Загружено шаблонов: {len(self.templates)}')
        self._task(lambda:[Template.load(path) for path in paths],install,'Проверяю шаблоны Word…')

    def remove_template(self):
        if self._busy:return
        index=self.template_list.currentRow()
        if index>=0:
            from .configuration import checkpoint
            checkpoint(self)
            mapping,rules=self.mapping();self._active_paths.discard(self.templates[index].path)
            del self.templates[index];self.refresh(mapping,rules)

    def _template_toggled(self,item):
        if self._busy:return
        from .configuration import checkpoint
        checkpoint(self)
        path=Path(item.data(Qt.ItemDataRole.UserRole))
        if item.checkState()==Qt.CheckState.Checked:self._active_paths.add(path)
        else:self._active_paths.discard(path)
        mapping,rules=self.mapping();self.refresh(mapping,rules)

    def mapping(self):
        mapping,rules={},{}
        for row in range(self.mapping_table.rowCount()):
            field=self.mapping_table.item(row,0).text();column=self.mapping_table.cellWidget(row,1).currentText()
            if column:
                mapping[field]=column;rules[field]=Rule(self.mapping_table.cellWidget(row,3).isChecked(),self.mapping_table.cellWidget(row,2).currentData())
        return mapping,rules

    def refresh(self,saved=None,rules=None,name_column=None):
        saved,rules=saved or {},rules or {}
        self._mapping_cache.update(saved);self._rules_cache.update(rules)
        name_column=self.name_selector.currentText() if name_column is None else name_column
        previous_row=self.row_selector.currentIndex();previous_template=self.template_selector.currentData()
        selected=self.template_list.currentItem()
        selected_path=selected.data(Qt.ItemDataRole.UserRole) if selected else None
        selectors=(self.row_selector,self.template_selector,self.template_list,self.config_row,self.config_template)
        for widget in selectors:widget.blockSignals(True)
        self.template_list.clear();self.template_selector.clear();self.name_selector.clear()
        active=self.active_templates()
        for template in self.templates:
            item=QListWidgetItem(icon('document',COLORS['accent']),template.path.name+'\n'+f'{len(template.raw)/1024:.1f} КБ · полей: {len(template.fields)}')
            item.setFlags(item.flags()|Qt.ItemFlag.ItemIsUserCheckable)
            item.setData(Qt.ItemDataRole.UserRole,str(template.path));item.setToolTip(str(template.path)+'\nПоля: '+', '.join(sorted(template.fields)))
            item.setCheckState(Qt.CheckState.Checked if template.path in self._active_paths else Qt.CheckState.Unchecked);self.template_list.addItem(item)
            if str(template.path)==selected_path:self.template_list.setCurrentItem(item)
        if self.template_list.currentRow()<0 and self.templates:self.template_list.setCurrentRow(0)
        names=[t.path.name for t in active]
        for template in active:
            label=template.path.name
            if names.count(label)>1:label+=' — '+str(template.path.parent)
            self.template_selector.addItem(label,str(template.path))
            self.template_selector.setItemData(self.template_selector.count()-1,str(template.path),Qt.ItemDataRole.ToolTipRole)
        previous_index=self.template_selector.findData(previous_template)
        if previous_index>=0:self.template_selector.setCurrentIndex(previous_index)
        fields=sorted(set().union(*(t.fields for t in active)));headers=self.table.headers if self.table else ()
        self.mapping_table.setRowCount(0);self.mapping_table.setRowCount(len(fields))
        for row,field in enumerate(fields):
            item=QTableWidgetItem(field);item.setFlags(item.flags()&~Qt.ItemFlag.ItemIsEditable);item.setToolTip('{{'+field+'}}');self.mapping_table.setItem(row,0,item)
            column=ColumnChoice()
            column.addItem('');column.setItemData(0,'Без столбца',Qt.ItemDataRole.ToolTipRole)
            column.addItems(list(headers));column.setAccessibleName('Столбец для '+field)
            column.setMinimumContentsLength(11)
            column.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            from ..matching import suggestions
            proposed,_=suggestions((field,),headers)
            candidate=self._mapping_cache.get(field,proposed.get(field,''))
            column.setCurrentText(candidate if candidate in headers else '')
            kind = QComboBox()
            kind.setAccessibleName('Правило для ' + field)
            for value, (title, description) in KINDS.items():
                kind.addItem(title, value)
                kind.setItemData(kind.count() - 1, description, Qt.ItemDataRole.ToolTipRole)
            def describe_rule(index, choice=kind):
                description = choice.itemData(index, Qt.ItemDataRole.ToolTipRole) or ''
                choice.setToolTip(description)
                choice.setAccessibleDescription(description)
            kind.currentIndexChanged.connect(describe_rule)
            rule=self._rules_cache.get(field,Rule());kind.setCurrentIndex(kind.findData(rule.kind))
            describe_rule(kind.currentIndex())
            required=QCheckBox();required.setAccessibleName('Обязательное поле '+field);required.setChecked(rule.required)
            for col,widget in enumerate((column,kind,required),1):self.mapping_table.setCellWidget(row,col,widget)
            self.mapping_table.setRowHeight(row,46)
            from .configuration import edited
            column.currentTextChanged.connect(lambda *args:edited(self));kind.currentIndexChanged.connect(lambda *args:edited(self));required.stateChanged.connect(lambda *args:edited(self))
        if self.data_model.table is not self.table:
            self.data_model.set_table(self.table)
            self.tabs.setCurrentIndex(0)
            self.report_text.clear()
            from .core_workflow import restore_source_columns
            restore_source_columns(self)
        self.record_model.set_table(self.table)
        self.name_selector.addItem('');self.name_selector.addItems(list(headers))
        if name_column in headers:self.name_selector.setCurrentText(name_column)
        if self.table:
            self.data_path.setText(self.table.source.name);self.data_path.setToolTip(str(self.table.source))
            self.row_selector.setCurrentIndex(max(0,min(previous_row,len(self.table.records)-1)))
            prefix='Учебный пример · ' if self.table is self._demo_table else ''
            source_format = 'Excel' if self.table.source.suffix.lower() == '.xlsx' else 'CSV'
            self.stats.setText(f'{prefix}{source_format} · Строк: {len(self.table.records)} · Столбцов: {len(headers)}')
        else:self.data_path.clear();self.stats.setText('Данные ещё не загружены')
        self.template_summary.setText(f'В комплекте {len(active)} из {len(self.templates)} шаблонов')
        self._template_detail(self.template_list.currentRow())
        self.template_summary.setToolTip('\n'.join(str(t.path) for t in active))
        for widget in selectors:widget.blockSignals(False)
        # Model resets affect both combo boxes, but the original selectors were
        # signal-blocked while restoring their previous selection above.
        for mirror,original in ((self.config_row,self.row_selector),(self.config_template,self.template_selector)):
            mirror.blockSignals(True);mirror.setCurrentIndex(original.currentIndex());mirror.blockSignals(False)
        self._responsive()
        self.update_preview()

    def profile(self):
        active=self.active_templates()
        if not self.table or not active:raise DocFlowError('Сначала выберите таблицу и DOCX-шаблоны')
        mapping,rules=self.mapping()
        return Profile(self.table.source,[t.path for t in active],mapping,rules,self.name_selector.currentText(),self.encoding,self.sheet)

    def snapshot(self):
        profile=copy.deepcopy(self.profile());active=self.active_templates()
        fields=set().union(*(t.fields for t in active));validate_mapping(self.table,fields,profile.mapping,profile.rules)
        if profile.name_column and profile.name_column not in self.table.headers:raise DocFlowError('Не найден столбец для имени папки')
        # Values are validated immutable strings. Copy only mutable row dictionaries;
        # sharing paths/header tuples/strings is safe and avoids generic deepcopy overhead.
        table=Table(self.table.source,self.table.headers,
                    tuple(Record(r.row_number,r.values.copy()) for r in self.table.records))
        return Prepared(profile,table,tuple(active))

    def update_readiness(self):
        if hasattr(self,'diagnose_templates_btn'):
            self.diagnose_templates_btn.setEnabled(not self._busy)
            if self.template_diagnostics.isVisible() and not self._busy:self.diagnose_templates()
        if hasattr(self,'config_message'):
            from .configuration import explain
            explain(self)
        valid=False
        try:
            profile=self.profile();validate_mapping(self.table,set().union(*(t.fields for t in self.active_templates())),profile.mapping,profile.rules)
            valid=True;message='Готово к генерации'
        except DocFlowError as exc:message=str(exc)
        self.readiness.setText(message);self.readiness.setObjectName('ready' if valid else 'muted')
        self.readiness.style().unpolish(self.readiness);self.readiness.style().polish(self.readiness)
        self.mapping_feedback.setText('Поля связаны; все строки ещё не проверены' if valid else message)
        self.ready_details.setText(f'Таблица: {len(self.table.records) if self.table else 0} записей\nШаблоны: {len(self.active_templates())} выбрано\nФормат: DOCX\nОтчёты: JSON и CSV')
        self.generate_btn.setEnabled(valid and not self._busy)
        states=[bool(self.table),bool(self.active_templates()),valid,bool(self.last_result)]
        for b,complete in zip(self.route_buttons,states):
            b.setProperty('complete',complete);b.setEnabled(not self._busy);b.style().unpolish(b);b.style().polish(b)
        next_step='Выберите таблицу XLSX или CSV.' if not self.table else 'Добавьте шаблон DOCX.' if not self.active_templates() else 'Откройте «Поля и проверки» и сопоставьте переменные.' if not valid else 'Проверьте записи, затем нажмите «Сгенерировать документы».'
        self.readiness.setToolTip(next_step)
        self.ready_details.setText(next_step+'\n'+self.ready_details.text())
        for row in range(self.mapping_table.rowCount()):
            column=self.mapping_table.cellWidget(row,1)
            missing=bool(self.table) and not column.currentText()
            field_item=self.mapping_table.item(row,0)
            field_item.setForeground(QColor(COLORS['error'] if missing else COLORS['text']))
            field_item.setToolTip(('Не выбран столбец для ' if missing else '')+'{{'+field_item.text()+'}}')
            if column.property('validationIssue') != missing:
                column.setProperty('validationIssue',missing)
                column.setAccessibleDescription('Ошибка. Выберите столбец таблицы.' if missing else '')
                column.style().unpolish(column);column.style().polish(column)
        self.validation_panel.sync_context(self.validation_signature(),valid,message)
        if hasattr(self,'core_next'):
            from .core_workflow import readiness
            readiness(self,valid,message)

    def diagnose_templates(self):
        if self._busy:return
        from ..template_diagnostics import configuration_messages
        self.template_diagnostics.setPlainText('\n\n'.join(configuration_messages(self)))
        self.template_diagnostics.show()

    def core_next_step(self):
        from .core_workflow import next_step
        previous = self.pages.currentIndex()
        next_step(self)
        if not self._busy and self.pages.currentIndex() != previous:
            self._focus_core_action()

    def _core_previous_step(self):
        page = self.pages.currentIndex()
        if 0 < page < 4:
            self.navigate(page - 1)
            if self.pages.currentIndex() != page:
                self._focus_core_action()

    def _focus_core_action(self):
        for button in (self.result_file_btn, self.generate_btn, self.core_next, self.select_first_table):
            if button.isVisible() and button.isEnabled():
                button.setFocus(Qt.FocusReason.OtherFocusReason)
                return

    def validation_signature(self):
        try:
            mapping,rules=self.mapping()
            return (id(self.table),tuple(id(t) for t in self.active_templates()),tuple(sorted(mapping.items())),tuple(sorted((k,v.required,v.kind) for k,v in rules.items())))
        except (AttributeError,TypeError):return None

    def _table_row_changed(self,current,previous):
        if current.isValid():self.row_selector.setCurrentIndex(current.row())
        self.update_source_issue()

    def update_source_issue(self):
        from .core_workflow import issue_summary
        row=self.source_table.currentIndex().row()
        issues=self.data_model.issues_for(row)
        message=issue_summary(issues,self.validation_panel.mapping,limit=3)
        self.source_issue.setText('⚠ '+message if issues else '')
        self.source_issue.setAccessibleDescription(message)
        self.source_issue.setVisible(bool(issues))

    def go_to_source_issue(self,issue,mapping):
        if self._busy:return
        index=self.data_model.index_for_issue(issue,mapping)
        if not index.isValid():return
        self.navigate(0)
        self.tabs.setCurrentIndex(0)
        self.source_table.setCurrentIndex(index)
        self.source_table.scrollTo(index)
        self.source_table.setFocus(Qt.FocusReason.OtherFocusReason)
        self.pages.widget(0).ensureWidgetVisible(self.source_table,6,6)

    def update_preview(self,*_):
        # Remember explicit blank mappings as well as configured fields when templates toggle.
        for row in range(self.mapping_table.rowCount()):
            field=self.mapping_table.item(row,0).text()
            self._mapping_cache[field]=self.mapping_table.cellWidget(row,1).currentText()
            self._rules_cache[field]=Rule(self.mapping_table.cellWidget(row,3).isChecked(),self.mapping_table.cellWidget(row,2).currentData())
        self._preview_revision+=1;revision=self._preview_revision
        self._preview_timer.stop();self._pending_preview=None;self.update_readiness()
        if not self.table or not self.active_templates() or self.row_selector.currentIndex()<0:
            self.preview_text.setPlainText('Загрузите таблицу и выберите шаблон для текстового предпросмотра');return
        try:
            profile=self.profile();active=self.active_templates()
            validate_mapping(self.table,set().union(*(t.fields for t in active)),profile.mapping,profile.rules)
            record=self.table.records[self.row_selector.currentIndex()];values,issues=values_for(record,profile.mapping,profile.rules)
            if issues:
                from .core_workflow import issue_summary
                self.preview_text.setPlainText('Запись будет пропущена:\n\n'+issue_summary(issues,profile.mapping));return
            template=active[max(0,self.template_selector.currentIndex())]
            self._pending_preview=(revision,template,values);self.preview_text.setPlainText('Подготавливаю текстовый предпросмотр…');self._preview_timer.start(60)
        except (DocFlowError,OSError) as exc:self.preview_text.setPlainText(str(exc))

    def _start_preview(self):
        if self.preview_worker and self.preview_worker.isRunning():return
        if not self._pending_preview:return
        revision,template,values=self._pending_preview;self._pending_preview=None
        def render():
            try:return revision,template.preview(values)
            except (DocFlowError,OSError) as exc:return revision,str(exc)
            except Exception:return revision,'Не удалось создать текстовый предпросмотр'
        self.preview_worker=TaskWorker(render,self);self.preview_worker.completed.connect(self._preview_result)
        self.preview_worker.finished.connect(self._preview_finished);self.preview_worker.start()

    @Slot(object)
    def _preview_result(self,result):
        revision,message=result
        if revision==self._preview_revision:self.preview_text.setPlainText(message)

    @Slot()
    def _preview_finished(self):
        self.preview_worker.deleteLater();self.preview_worker=None
        if self._pending_preview:self._preview_timer.start(0)

    def check_all(self):
        if self._busy:return
        try:
            prepared=self.snapshot()
            signature=self.validation_signature()
            def validate():return [x for record in prepared.table.records for x in values_for(record,prepared.profile.mapping,prepared.profile.rules)[1]]
            def show(issues):
                from .core_workflow import issue_summary
                rejected=len({x.row for x in issues});total=len(prepared.table.records)
                self._full_check=(signature,rejected,total)
                self.status.setText('Проверка данных завершена')
                self._responsive()
                mapping=prepared.profile.mapping
                message=issue_summary(issues,mapping) or 'Ошибок данных не обнаружено'
                self.report_text.setPlainText(message)
                self.validation_panel.set_results(signature,issues,mapping,total,rejected)
                self.navigate(2,internal=True)
                self.pages.widget(2).ensureWidgetVisible(self.validation_panel,8,8)
            self._task(validate,show,'Проверяю все записи…')
        except (DocFlowError,OSError) as exc:self.error(exc)

    def open_profile(self):
        if self._busy:return
        path,_=QFileDialog.getOpenFileName(self,'Открыть настройки','','Настройки (*.json)')
        if path:self._task(lambda:prepare(Profile.load(path)),self._install_prepared,'Читаю JSON-профиль и файлы…')

    def save_profile(self,background=False):
        if self._busy:return
        try:
            profile=self.snapshot().profile
            path,_=QFileDialog.getSaveFileName(self,'Сохранить настройки','docflow-profile.json','Настройки (*.json)')
            if path:
                if background:
                    self._task(lambda:profile.save(path),lambda _:self.status.setText('JSON-профиль сохранён'),'Сохраняю JSON-профиль…')
                else:
                    # Keep the synchronous automation API; interactive buttons use a worker.
                    profile.save(path);self.status.setText('JSON-профиль сохранён')
        except (DocFlowError,OSError) as exc:self.error(exc)

    def select_output(self):
        if self._busy:return
        path=QFileDialog.getExistingDirectory(self,'Папка результата',self.output_path.text())
        if path:self.output_path.setText(path);self.output_path.setToolTip(path)

    def start_generation(self):
        if self._busy or (self.worker and self.worker.isRunning()):return
        try:self._begin_generation(self.snapshot())
        except (DocFlowError,OSError) as exc:self.error(exc)

    def _preflight_results(self,issues,signature,total):
        rejected=len({x.row for x in issues});self._full_check=(signature,rejected,total)
        self.validation_panel.set_results(signature,issues,self.mapping()[0],total,rejected)
        self.progress_label.setText(f'Проверено {total} строк. Будут пропущены строки с ошибками: {rejected}.')
        self.update_readiness()

    def _begin_generation(self,prepared):
        try:
            if not self.output_path.text().strip():raise DocFlowError('Выберите папку результата')
            self._clear_notice()
            self.set_busy(True);self.progress.setValue(0);self.progress_label.setText('Подготовка пакета…')
            self.status.setText('Создаю документы из загруженного снимка данных…')
            if self.worker:self.worker.deleteLater()
            self.worker=GenerationWorker(prepared,Path(self.output_path.text()),self)
            signature=self.validation_signature()
            self.worker.validated.connect(lambda issues:self._preflight_results(issues,signature,len(prepared.table.records)))
            self.worker.advanced.connect(self._progress);self.worker.completed.connect(self.on_result)
            self.worker.failed.connect(self.error);self.worker.cancelled.connect(self._generation_cancelled)
            self.worker.finished.connect(self._generation_finished)
            self.generate_btn.hide();self.cancel_btn.setEnabled(True);self.cancel_btn.show();self.worker.start()
        except (DocFlowError,OSError) as exc:self.error(exc)

    @Slot()
    def cancel_generation(self):
        if self.worker and self.worker.isRunning():
            self.worker.requestInterruption();self.cancel_btn.setEnabled(False)
            self.progress_label.setText('Отмена после текущего документа…')
            self.status.setText('Отменяю генерацию и очищаю временный пакет…')

    @Slot()
    def _generation_cancelled(self):
        self.progress.setValue(0)
        self.progress_label.setText('Генерация отменена')
        self.status.setText('Генерация отменена. Измените настройки или запустите снова.')


    @Slot(int,int)
    def _progress(self,current,total):
        if self.worker and self.worker.isInterruptionRequested():return
        self.progress.setValue(round(current/total*100) if total else 0)
        self.progress_label.setText(f'Обработано записей: {current} / {total}')
        self.status.setText(f'Генерация: {current} / {total} записей')

    @Slot()
    def _generation_finished(self):
        self.worker.prepared=None
        self.cancel_btn.hide();self.generate_btn.setVisible(self.pages.currentIndex()==3)
        self.set_busy(False)
        if self.pages.currentIndex() == 3:
            if self.operation_notice.property('isError') and self.output_path.isVisible():
                from .core_workflow import toggle_new_run
                if self.last_result:
                    self.new_run_btn.setChecked(True)
                    toggle_new_run(self, True)
                else:
                    self.output_path.setFocus(Qt.FocusReason.OtherFocusReason)
            else:
                self._focus_core_action()

    def set_busy(self,busy):
        self._busy=busy
        self.mode_picker.setEnabled(not busy);self.core_next.setEnabled(not busy)
        for widget in (self.demo_btn,self.load_btn,self.add_btn,self.remove_btn,self.open_profile_btn,self.save_profile_btn,
                       self.mapping_table,self.validation_panel,self.name_selector,self.check_btn,self.output_btn,self.output_path,self.template_list,
                       self.reload_btn,self.encoding_selector,self.sheet_input,self.open_after,self.template_add_btn):widget.setEnabled(not busy)
        self.update_readiness()
        self._template_detail(self.template_list.currentRow())

    @Slot(object)
    def on_result(self,result:BatchResult):
        from .core_workflow import show_report_page
        self._clear_notice()
        self.last_result=result;self.folder_btn.setEnabled(True);self.result_open_btn.setEnabled(True);self.report_btn.setEnabled(True)
        self.new_run_btn.setChecked(False)
        self.result_report_area.hide()
        self.result_report_mapping = self.mapping()[0]
        self.result_report_offset = 0
        self.result_counts.update_counts(result.documents, result.accepted, result.rejected)
        self.progress.setValue(100);self.progress_label.setText(f'Завершено: {result.total} / {result.total} записей')
        summary=f'Готово: {result.documents} DOCX · {result.accepted} записей обработано · {result.rejected} пропущено'
        self.status.setText(summary);self.result_summary.setText(summary)
        self.result_path.setText(result.directory.name);self.result_path.setToolTip(str(result.directory))
        self.result_files_model.setStringList(list(getattr(result,'files',())))
        file_count = self.result_files_model.rowCount()
        self.result_files.setVisible(bool(file_count))
        if file_count:
            self.result_files.setCurrentIndex(self.result_files_model.index(0,0))
            rows_height = min(file_count, 8) * self.result_files.sizeHintForRow(0)
            self.result_files.setMaximumHeight(max(100, rows_height + 8))
        show_report_page(self)
        self.report_text.setPlainText(self.result_report.toPlainText())
        self.tabs.setCurrentIndex(2);self.navigate(3,internal=True)
        self.pages.widget(3).verticalScrollBar().setValue(0)
        if self.open_after.isChecked():self.open_result()

    def open_result_file(self):
        index=self.result_files.currentIndex()
        if not self.last_result or not index.isValid():
            return
        root=self.last_result.directory.resolve()
        path=(root / index.data(Qt.ItemDataRole.UserRole)).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            self.error('Документ недоступен. Проверьте папку результатов.')
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.error('Система не смогла открыть документ Word.')

    def open_result(self):
        if self.last_result and not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.last_result.directory))):self.error('Система не смогла открыть папку. Скопируйте путь из раздела «Результат»')

    def open_report(self):
        if not self.last_result:
            return
        from .core_workflow import show_report_page
        self.navigate(3, internal=True)
        show_report_page(self)
        self.result_report_area.show()
        self.result_report.setFocus(Qt.FocusReason.OtherFocusReason)
        page = self.pages.widget(3)
        report = self.result_report
        QTimer.singleShot(0, page, lambda: page.ensureWidgetVisible(report, 8, 8)
                          if report.hasFocus() else None)

    def closeEvent(self,event):
        # Native Windows normally blocks an owner while its modal is active.
        # Programmatic close() and other Qt platforms must preserve that guard
        # too: hiding the owner here would also release the project lock.
        if self.service_workspace and self.service_workspace.history_window and not self.service_workspace.worker:
            self.service_workspace.history_window.close()
        modal=QApplication.activeModalWidget()
        tracked=self.service_workspace.dialogs if self.service_workspace else ()
        dialog=next((d for d in tracked if d.isVisible()),None)
        if dialog is None and modal is not self and modal is not None and self.isAncestorOf(modal):dialog=modal
        if dialog is not None:
            event.ignore();dialog.raise_();dialog.activateWindow();return
        if (self.service_workspace and self.service_workspace.worker) or self._busy or any(w and w.isRunning() for w in (self.worker,self.task_worker,self.preview_worker)):
            QMessageBox.information(self,'Обработка продолжается','Дождитесь завершения текущей операции перед закрытием')
            event.ignore()
        else:
            if self.service_workspace and self.service_workspace.current_page is not None:
                event.ignore()
                self.service_workspace.pages.clear(lambda:QTimer.singleShot(0,self,self.close))
                return
            if self.service_workspace:
                self.service_workspace.journal.persist_context()
                if self.service_workspace.project_lock:self.service_workspace.project_lock.unlock()
            settings=preferences()
            settings.setValue('workspace/v2/geometry',self.saveGeometry())
            settings.sync()
            self._preview_timer.stop();event.accept()
