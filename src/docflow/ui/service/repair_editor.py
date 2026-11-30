"""Repair editor with explicit saves, immutable payment corrections and versioned documents."""
from pathlib import Path
import json
from uuid import uuid4
from PySide6.QtCore import QUrl,Qt
from PySide6.QtGui import QImageReader,QPixmap,QDesktopServices
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QHBoxLayout,QBoxLayout,QFormLayout,QLabel,QTabWidget,QLineEdit,QPlainTextEdit,QComboBox,QScrollArea,QWidget,QFileDialog,QInputDialog,QMessageBox,QCheckBox,QFrame,QSizePolicy,QMenu,QPushButton)
from ...service.validation import ServiceError, money, rub
from ...service.statuses import APPROVALS, STATUSES, TERMINAL
from ...service.documents import KINDS,generate_document
from ...service.attachments import add_attachment,attachment_path,remove_attachment,export_file,safe_path
from .forms import FieldsDialog,fit_dialog,DateField
from ..flow import ActionBar, FlowLayout
from ..widgets import section, text
from .navigation import RepairNavigation
from .widgets import Grid,button,confirm
from .document_actions import choose_document_copy, open_for_printing

BUSINESS_TEXT_FIELDS = ('complaint','accessories','condition','defects','plan','notes','approval_note','issued_accessories','handover')

def amount(c):return f'{c//100}.{c%100:02d}'

class RepairEditor:
    embedded = False

    def __init__(self,workspace,snapshot):
        super().__init__(workspace);self.workspace=workspace;self.store=workspace.store;self.snapshot=snapshot;self.key=snapshot['repair']['id'];self.dirty=False;self.fields={};self.grids={}
        self.setWindowTitle(('Ремонт № ' if self.embedded else 'Ремонт ')+snapshot['repair']['number'])
        if not self.embedded:fit_dialog(self,1060,740)
        root_layout=QVBoxLayout(self);scroller=QScrollArea();self.body_scroll=scroller;scroller.setWidgetResizable(True);content=QWidget();scroller.setWidget(content);root_layout.addWidget(scroller,1);outer=QVBoxLayout(content);outer.setContentsMargins(0,0,0,0);outer.setSpacing(10)
        if self.embedded:root_layout.setContentsMargins(0,0,0,0);root_layout.setSpacing(6)
        self.overview=QWidget();self.overview_layout=QVBoxLayout(self.overview);self.overview_layout.setContentsMargins(0,0,0,0);self.overview_layout.setSpacing(7)
        outer.addWidget(self.overview)
        passport,passport_layout=section(role='serviceContext' if self.embedded else 'card')
        passport_layout.setContentsMargins(12,8,12,8)
        passport_layout.setSpacing(5)
        self.identity=QLabel();self.identity.setWordWrap(True);self.heading=text('','section');passport_layout.addWidget(self.heading);passport_layout.addWidget(self.identity)
        if self.embedded:
            self.heading.hide()
            self.compact_status=text('','repairStatus')
            passport_layout.addWidget(self.compact_status)
        self.number_actions=ActionBar();passport_layout.addWidget(self.number_actions)
        number_bar=self.number_actions
        self.short_identity=text('','coreMeta')
        passport_layout.insertWidget(1,self.short_identity)
        self.short_identity.hide()

        self.repair_number=QLineEdit();self.repair_number.setReadOnly(True);self.repair_number.setAccessibleName('№ ремонта');self.repair_number.setMaximumWidth(160);self.repair_number.hide()
        if not self.embedded:button(number_bar,'Документы',lambda:self.tabs.show_section('Документы'))
        if not self.embedded:
            button(number_bar,'Фото / файлы',lambda:self.tabs.show_section('Вложения'))
        if not self.embedded:button(number_bar,'Оплаты',lambda:self.tabs.show_section('Финансы'))
        button(number_bar,'История аппарата',self.equipment_history)
        more=QPushButton('Дополнительно');menu=QMenu(more);menu.addAction('Изменить № ремонта',lambda:self.with_saved(self.change_number));menu.addAction('Первоисточник',self.show_source);more.setMenu(menu);number_bar.addWidget(more)
        if self.embedded:
            menu.addAction('Документы ремонта',lambda:self.tabs.show_section('Документы'))
            menu.addAction('Финансы и оплаты',lambda:self.tabs.show_section('Финансы'))
            menu.addAction('История статусов',self.show_status_history)
            self.show_checklist=menu.addAction('Что уже заполнено')
            self.show_checklist.setCheckable(True)
            self.show_checklist.toggled.connect(self.toggle_checklist)
        self.summary=QLabel();self.summary.setWordWrap(True);self.summary.setObjectName('muted');passport_layout.insertWidget(2,self.summary);self.overview_layout.addWidget(passport)
        self.finance_strip=QWidget()
        self.finance_strip.setObjectName('repairFinance')
        finance=FlowLayout(spacing=16)
        self.finance_strip.setLayout(finance)
        self.finance_values={}
        self.finance_titles={'total':'Стоимость','paid':'Оплачено','balance':'Остаток'}
        for key,title in self.finance_titles.items():
            value=text(title+' —','section')
            value.setObjectName('repairAmount')
            value.setWordWrap(False)
            value.setSizePolicy(QSizePolicy.Policy.Preferred,QSizePolicy.Policy.Preferred)
            finance.addWidget(value)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.finance_values[key]=value
        passport_layout.addWidget(self.finance_strip)
        self.state_frame=QFrame();self.state_frame.setObjectName('serviceRepairHint' if self.embedded else 'repairState');state_layout=QVBoxLayout(self.state_frame);state_layout.setContentsMargins(12,4,12,4)
        self.status_value=text('','section');self.status_value.setObjectName('repairStatus');state_layout.addWidget(self.status_value)
        if self.embedded:self.status_value.hide()
        self.state_hint=text('','repairNext');self.state_hint.setAccessibleName('Что сделать дальше');state_layout.addWidget(self.state_hint)
        status_actions=FlowLayout();state_layout.addLayout(status_actions)
        self.status_action=button(number_bar if self.embedded else status_actions,'Изменить статус',self.open_status)
        self.overview_layout.addWidget(self.state_frame)
        self.tabs=RepairNavigation(self,embedded=self.embedded);self.tabs.setSizePolicy(QSizePolicy.Policy.Expanding,QSizePolicy.Policy.Preferred);self.tabs.setMinimumHeight(0);root_layout.insertWidget(0,self.tabs.stage_bar)
        if self.embedded:
            checklist=QFrame();checklist.setObjectName('card');steps=QVBoxLayout(checklist);steps.addWidget(text('Что уже заполнено','section'));choices=FlowLayout();steps.addLayout(choices)
            self.checklist=checklist
            self.checks={}
            for area,name in (('Приёмка','Приёмка'),('Дефектовка','Диагностика'),('Согласование','Согласование'),('Сметы','Смета'),('Работы','Работы'),('Документы','Документы'),('Статус и история','Выдача')):
                self.checks[area]=(name,button(choices,name,lambda _,area=area:self.tabs.show_section(area)))
            outer.addWidget(checklist)
            self.tabs.sectionChanged.connect(self.update_breadcrumb)
        outer.addWidget(self.tabs,1)
        sections=[('Приёмка',[('received_at','Дата приёмки','date'),('complaint','Что сломалось?','long'),('accessories','Что принесли вместе с аппаратом?','long'),('condition','Внешнее состояние','long'),('notes','Примечания','long')]),('Дефектовка',[('defects','Что нашли при проверке?','long'),('plan','Что нужно сделать?','long')]),('Согласование',[('approval','Ответ заказчика',[(v,v) for v in APPROVALS]),('approval_note','На каком основании согласовано?','long')])]
        for title,fields in sections:
            scroll=QScrollArea();scroll.setWidgetResizable(True);body=QWidget();body_layout=QVBoxLayout(body);body_layout.setContentsMargins(0,0,0,0);form=QFormLayout();body_layout.addLayout(form);body_layout.addStretch(1);form.setFormAlignment(Qt.AlignmentFlag.AlignTop);form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow);form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows);scroll.setWidget(body)
            if self.embedded and title=='Согласование':agreement_page=scroll
            else:self.tabs.addTab(scroll,title)
            for key,label,kind in fields:self.add_field(form,key,label,kind)
            if title=='Дефектовка':
                self.source_works=QPlainTextEdit();self.source_works.setReadOnly(True);self.source_works.setMaximumHeight(110);self.source_works.setMaximumWidth(760);self.source_works.setAccessibleName('Работы из источника')
                form.addRow('Работы из источника',self.source_works);self._source_works_form=form
        if self.embedded:
            metric_panel, metrics = section(role='serviceContext')
            self.agreement_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight)
            self.agreement_layout.setSpacing(8)
            metrics.addLayout(self.agreement_layout)
            self.agreement_metrics = []
            for title in ('Сумма сметы', 'Ответ по версии', 'Следующий шаг'):
                tile, body = section(role='coreCount')
                body.addWidget(text(title, 'coreCountCaption'))
                value = text('—', 'coreSectionTitle')
                value.setAccessibleName(title)
                body.addWidget(value)
                self.agreement_metrics.append(value)
                self.agreement_layout.addWidget(tile,1)
            body = agreement_page.widget().layout()
            body.insertWidget(0, metric_panel)
            body.insertWidget(1, text('Общий ответ по ремонту', 'section'))
            body.insertWidget(2, text('Эта запись хранится в карточке ремонта. Ответ по конкретной смете внесите в историю её версии.', 'muted'))
            self.agreement_version = text('', 'coreMeta')
            controls = ActionBar()
            self.record_version_response = button(controls, 'Записать ответ по версии', self.record_quote_response, primary=True)
            button(controls, 'Назад к составу сметы', lambda:self.tabs.show_section('Сметы'))
            body.insertWidget(body.count()-1,self.agreement_version)
            body.insertWidget(body.count()-1,controls)
            self.build_items_page()
        else:
            for group,title in [('work','Работы'),('part','Запчасти'),('delivery','Доставка'),('other','Прочие расходы')]:
                p=QWidget();layout=QVBoxLayout(p);bar=FlowLayout();layout.addLayout(bar)
                grid=Grid([('name','Наименование'),('description','Описание'),('quantity','Количество'),('unit','Ед.'),('price','Цена'),('total','Сумма')]);grid.setMaximumHeight(230);self.grids[group]=grid;layout.addWidget(grid);self.tabs.addTab(p,title)
                button(bar,'Добавить',lambda _,g=group:self.with_saved(lambda:self.item(g)));button(bar,'Изменить',lambda _,g=group:self.with_saved(lambda:self.item(g,True)));button(bar,'Удалить',lambda _,g=group:self.with_saved(lambda:self.delete_item(g)),danger=True)
        p=QWidget();layout=QVBoxLayout(p);form=QFormLayout();layout.addLayout(form);self.add_field(form,'discount','Скидка, ₽','text')
        label=QLabel('Только внутренние записи. Программа не проводит платежи и не выдаёт чеки. Ошибочная запись исправляется аннулированием с причиной и новой корректной записью.');label.setWordWrap(True);layout.addWidget(label)
        self.payment_summary=text('','coreSectionTitle' if self.embedded else 'section');layout.insertWidget(0,self.payment_summary)
        bar=FlowLayout();layout.addLayout(bar)
        if self.embedded:
            button(bar,'Учесть оплату',lambda:self.with_saved(lambda:self.payment('payment')),primary=True)
            payment_more=QPushButton('Другие действия с оплатами')
            payment_menu=QMenu(payment_more)
            payment_menu.addAction('Учесть возврат',lambda:self.with_saved(lambda:self.payment('refund')))
            payment_menu.addAction('Исправить запись',lambda:self.with_saved(self.void_payment))
            payment_menu.addAction('Сверить полноту истории',lambda:self.with_saved(self.financial_evidence))
            payment_more.setMenu(payment_menu)
            bar.addWidget(payment_more)
        else:
            button(bar,'Учесть оплату / возврат',lambda:self.with_saved(self.payment))
            button(bar,'Исправить запись',lambda:self.with_saved(self.void_payment))
            button(bar,'Сверить полноту истории',lambda:self.with_saved(self.financial_evidence))
        self.grids['payments']=Grid([('occurred_at','Дата'),('kind','Вид'),('amount','Сумма'),('method','Способ'),('voided','Состояние'),('void_reason','Причина'),('comment','Комментарий')],settings_key='repair/payments' if self.embedded else None,stretch_column='comment');layout.addWidget(self.grids['payments'])
        if self.embedded:
            self.grids['payments'].setObjectName('serviceLedger')
            self.grids['payments'].setShowGrid(False)
        if self.embedded:layout.addStretch(1)
        self.tabs.addTab(p,'Финансы')
        from .estimates import EstimatesPanel
        self.estimates=EstimatesPanel(self);self.tabs.addTab(self.estimates,'Сметы')
        if self.embedded:self.tabs.addTab(agreement_page,'Согласование')
        p=QWidget();layout=QVBoxLayout(p);bar=FlowLayout();layout.addLayout(bar)
        button(bar,'Прикрепить файл',lambda:self.with_saved(self.add_file),primary=self.embedded)
        self.open_file_button=button(bar,'Открыть файл',self.open_attachment)
        self.preview_file_button=button(bar,'Предпросмотр фото',self.preview_image)
        self.remove_file_button=button(bar,'Удалить вложение',self.delete_attachment,danger=True)
        self.attachment_hint=text('', 'muted')
        layout.addWidget(self.attachment_hint)
        self.grids['attachments']=Grid([('name','Имя файла'),('kind','Тип'),('size','Байт'),('comment','Подпись')],stretch_column='name')
        layout.addWidget(self.grids['attachments'])
        self.image=QLabel();self.image.setAlignment(Qt.AlignmentFlag.AlignCenter);layout.addWidget(self.image)
        self.grids['attachments'].selectionModel().currentRowChanged.connect(self.update_attachment_actions)
        self.tabs.addTab(p,'Вложения')
        if not self.embedded:self.build_documents_page()
        scroll=QScrollArea();scroll.setWidgetResizable(True);p=QWidget();form=QFormLayout(p);form.setFormAlignment(Qt.AlignmentFlag.AlignTop);form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows);scroll.setWidget(p)
        if self.embedded:
            self.handover_readiness=text('','repairReadiness')
            form.addRow(text('Готовность к выдаче','coreSectionTitle'))
            form.addRow(self.handover_readiness)
            self.handover_debt=text('','documentWarning')
            form.addRow(self.handover_debt)
            act=ActionBar()
            self.handover_document_button=button(act,'Подготовить акт передачи',self.prepare_handover_document)
            form.addRow(act)
            status_form=QFormLayout(QWidget(self))
        else:status_form=form
        self.add_field(status_form,'status','Фактический статус ремонта',[(k,v[0]) for k,v in STATUSES.items()])
        if self.embedded:status_form.parentWidget().hide()
        handover_fields = [('issued_at','Дата выдачи','date'),
                           ('handover','Кому передано и на каком основании','long'),
                           ('issued_accessories','Комплектация при выдаче','long')]
        timing_fields = [('started_at','Начало работ','date'),('completed_at','Завершение работ','date')]
        for key,label,kind in (handover_fields if self.embedded else timing_fields+handover_fields):
            self.add_field(form,key,label,kind)
        self.add_field(status_form,'status_note','Причина изменения статуса','text')
        self.grids['history']=Grid([('changed_at','Когда'),('old_status','Было'),('new_status','Стало'),('note','Причина'),('source','Источник')])
        if not self.embedded:form.addRow(self.grids['history'])
        if self.embedded:
            equipment_actions=ActionBar()
            button(equipment_actions,'Перенести комплектацию из приёмки',self.copy_accessories)
            form.addRow(equipment_actions)
            advanced=QWidget()
            advanced_fields=QFormLayout(advanced)
            advanced_fields.setContentsMargins(0,0,0,0)
            for key,label,kind in timing_fields:
                self.add_field(advanced_fields,key,label,kind)
            from .repair_steps import Disclosure
            form.addRow(Disclosure('Дополнительные даты работ',advanced))
        self.issue_button=button(form,'Выдать оборудование',self.issue)
        if self.embedded:self.issue_button.hide()
        self.tabs.addTab(scroll,'Статус и история')
        if self.embedded:
            self.build_documents_page()
            self.tabs.show_section('Приёмка')
        self.dirty_label=text('','muted');bar=FlowLayout()
        if not self.embedded:root_layout.addWidget(self.dirty_label)
        else:
            self.save_error=text('','formError');self.save_error.setAccessibleName('Ошибка сохранения ремонта')
            self.save_error.hide();root_layout.addWidget(self.save_error)
        root_layout.addLayout(bar);self.next_button=button(bar,'Далее',self.next_step,primary=True)
        if not self.embedded:self.quick_document_button=button(bar,'Сформировать акт',lambda:self.with_saved(self.quick_document))
        self.save_button=button(bar,'Сохранить',self.save)
        if self.embedded:
            self.cancel_edits=button(bar,'Отменить правки',lambda:self.install(self.snapshot))
            self.dirty_label.setWordWrap(False)
            bar.addWidget(self.dirty_label)
        else:button(bar,'Закрыть',self.close)
        self.tabs.currentChanged.connect(self.update_step_actions)
        for label in self.findChildren(QLabel):
            label.setTextFormat(Qt.TextFormat.PlainText)
            if label.wordWrap():
                # Paths and long organization names must wrap to the viewport.
                label.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Preferred)
        from PySide6.QtGui import QShortcut,QKeySequence
        self.save_shortcut=QShortcut(QKeySequence.StandardKey.Save,self);self.save_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut);self.save_shortcut.activated.connect(lambda:self.save() if self.dirty else None)
        self.install(snapshot)

    def build_documents_page(self):
        if self.embedded:
            from .document_actions import ServiceDocumentWizard
            wizard=ServiceDocumentWizard(self);self.document_wizard=wizard
            for name in ('doc_kind','template_path','profile_banner','document_status','generate_button','images','image_choices'):
                setattr(self,name,getattr(wizard,name))
            self.grids['documents']=wizard.grid;self.tabs.addTab(wizard,'Документы')
            return
        p=QWidget();layout=QVBoxLayout(p);bar=FlowLayout();layout.addLayout(bar);self.doc_kind=QComboBox()
        for k,title in KINDS.items():self.doc_kind.addItem(title,k)
        self.doc_kind.setAccessibleName('Форма документа');bar.addWidget(self.doc_kind)
        button(bar,'Проверить форму',self.check_document)
        self.generate_button=button(bar,'Создать документ',lambda:self.with_saved(self.generate));self.images=QCheckBox('Добавить выбранные фотографии (до 10)');self.image_choices=[];layout.addWidget(self.images)
        self.profile_banner=QLabel();self.profile_banner.setWordWrap(True);self.profile_banner.setTextFormat(Qt.TextFormat.PlainText);self.profile_banner.setAccessibleName('Проверка исполнителя перед документом');layout.insertWidget(0,self.profile_banner);button(bar,'Настроить организацию',lambda:self.with_saved(self.setup_organization))
        self.document_status=QLabel('Выберите акт, смету, гарантийную форму или другой документ. Данные берутся из текущего ремонта.');self.document_status.setWordWrap(True);self.document_status.setTextFormat(Qt.TextFormat.PlainText);layout.addWidget(self.document_status)
        custom=QHBoxLayout();layout.addLayout(custom);self.template_path=QLineEdit();self.template_path.setPlaceholderText('Без своего DOCX: форма профиля или встроенная');self.template_path.setReadOnly(True);custom.addWidget(self.template_path);button(custom,'Свой DOCX',self.pick_template);button(custom,'Сбросить',self.template_path.clear)
        self.doc_kind.currentIndexChanged.connect(self.refresh_document_profile);self.template_path.textChanged.connect(self.refresh_document_profile)
        self.grids['documents']=Grid([('kind','Тип'),('version','Версия'),('created_at','Создано'),('path','Путь')]);layout.addWidget(self.grids['documents']);bar2=FlowLayout();layout.addLayout(bar2);button(bar2,'Открыть в редакторе',self.open_document);button(bar2,'Показать в папке',self.show_document_folder);button(bar2,'Сохранить копию',self.export_document);self.tabs.addTab(p,'Документы')
    def next_step(self):
        stage=self.tabs.currentIndex()
        if self.embedded:
            status = self.snapshot['repair']['status']
            if status in TERMINAL:
                self.tabs.show_section('Документы')
            elif stage == 4:
                self.issue()
            elif status == 'ready':
                self.tabs.show_section('Статус и история')
            else:
                self.tabs.show_section(('Дефектовка','Сметы','Работы','Статус и история')[stage])
            return
        if stage==4:
            if self.snapshot['repair']['status'] in ('issued','closed','cancelled','historical'):self.tabs.show_section('Документы')
            else:self.issue()
        else:self.tabs.show_section(('Дефектовка','Сметы','Работы','Документы')[stage])
    def update_step_actions(self,*args):
        if not hasattr(self,'next_button'):return
        stage = self.tabs.currentIndex()
        status = self.snapshot['repair']['status']
        terminal = status in TERMINAL
        label=('Диагностика →','Смета →','Работы →','К выдаче →','Документы' if terminal else 'Выдать аппарат')[stage]
        if self.embedded:
            overview=stage==0
            documents=self.tabs.is_section('Документы')
            self.overview.setVisible(not documents)
            self.next_button.setVisible(not documents)
            self._sync_draft_actions()
            detailed = overview or self.tabs.is_section('Статус и история')
            self.identity.setVisible(detailed)
            self.short_identity.setVisible(not detailed)
            self.number_actions.setVisible(detailed)
            self.finance_strip.setVisible(detailed or self.tabs.is_section('Финансы') or self.tabs.is_section('Работы') or self.tabs.is_section('Сметы'))
            if self.tabs.is_section('Согласование'):
                self.update_agreement()
            self.compact_status.show()
            self.state_frame.setVisible(stage < 4 and not self.tabs.is_section('Согласование'))
            stage_hint = (
                'Дальше · Заполните сведения о приёмке и откройте диагностику.',
                'Дальше · Запишите причину и план, затем откройте смету.',
                'Дальше · Сохраните версию и зафиксируйте ответ заказчика по ней.',
                'Дальше · Запишите фактические позиции и оплаты, затем проверьте выдачу.',
            )[stage] if stage < 4 else ''
            if terminal:
                outcome = {'issued': 'Оборудование уже выдано.', 'closed': 'Ремонт закрыт.',
                           'cancelled': 'Обращение отменено.', 'historical': 'Архивная запись.'}
                stage_hint = outcome[status] + ' Сохранённые сведения и документы доступны.'
            elif status == 'ready':
                stage_hint = 'Ремонт готов. Перед передачей проверьте расчёты и сведения о выдаче.'
            self.state_hint.setText(stage_hint)
            self.checklist.setVisible(overview and self.show_checklist.isChecked())
            label=('Продолжить · Диагностика','Продолжить · Смета','Продолжить · Работы','Продолжить · Выдача',
                   'Оборудование передано' if self.snapshot['repair']['status'] == 'issued' else
                   'Выдать оборудование')[stage]
            quote=self.selected_quote_for_response() if self.tabs.is_section('Согласование') else None
            if terminal:
                label = 'К документам ремонта'
            elif status == 'ready' and stage < 4:
                label = 'К выдаче'
            contextual = not terminal and (status == 'ready' or stage in (0,1,4)
                                           or bool(quote and quote['state']=='approved'))
            style = 'primary' if contextual else ''
            if self.next_button.objectName()!=style:
                self.next_button.setObjectName(style)
                self.next_button.style().unpolish(self.next_button)
                self.next_button.style().polish(self.next_button)
        self.next_button.setText(label);self.next_button.setAccessibleName(label)
        self.next_button.setProperty('stage',stage)
        self.next_button.setEnabled(True)
        help_text = ('Открывает документы этого ремонта.' if terminal and (self.embedded or stage == 4)
                     else 'Открывает сведения о выдаче.' if self.embedded and status == 'ready' and stage < 4
                     else 'Открывает следующий этап карточки.' if stage < 4
                     else 'Проверяет данные и запрашивает подтверждение выдачи.')
        self.next_button.setToolTip(help_text);self.next_button.setAccessibleDescription(help_text)
    def toggle_checklist(self, visible):
        if visible:
            self.tabs.show_section('Приёмка')
        self.update_step_actions()

    def equipment_history(self):
        if self.embedded:
            equipment=self.snapshot['equipment'];owner=self.snapshot.get('owner',self.snapshot['client'])
            self.workspace.show_history({**equipment,'owner':owner['name']})
            return
        equipment=dict(self.snapshot['equipment']);store=self.store
        def show(owner):
            from .history import HistoryDialog
            self.workspace.modal(HistoryDialog(self.workspace,{**equipment,'owner':owner['name']}))
        self.workspace.run(lambda:store.get('clients',equipment['owner_id']),show,'Открываю историю аппарата…')
    def selected_quote_for_response(self):
        estimates = self.snapshot['estimates']
        selected = self.estimates.grid.selected()
        return next((q for q in estimates if selected and q['id']==selected['id']), None) or next(
            (q for q in estimates if q['kind']=='preliminary'), None)

    def update_agreement(self):
        if not hasattr(self,'agreement_metrics'):
            return
        from .estimates import KINDS_DISPLAY,STATES
        quote=self.selected_quote_for_response()
        ready=quote and quote['state']=='approved'
        values=(rub(quote['total']) if quote else 'Нет версии',
                STATES[quote['state']] if quote else 'Ответ не записан',
                'Документы ремонта' if self.snapshot['repair']['status'] in TERMINAL
                else 'Выдача' if self.snapshot['repair']['status'] == 'ready'
                else 'Фактические работы' if ready else 'Записать ответ' if quote else 'Сохранить смету')
        for label,value in zip(self.agreement_metrics,values):
            label.setText(value)
        self.record_version_response.setEnabled(quote is not None)
        primary=bool(quote and quote['state']!='approved')
        self.record_version_response.setObjectName('primary' if primary else '')
        self.record_version_response.style().unpolish(self.record_version_response)
        self.record_version_response.style().polish(self.record_version_response)
        details = (f"{KINDS_DISPLAY[quote['kind']]} · версия №{quote['version']} · Подготовил: {quote['prepared_by']}"
                   if quote else 'Сохранённая версия появится здесь после подготовки сметы.')
        self.agreement_version.setText(details)

    def record_quote_response(self):
        quote=self.selected_quote_for_response()
        if quote:
            self.with_saved(lambda:self.estimates.manual_event(quote))

    def copy_accessories(self):
        source=self.fields['accessories'].toPlainText().strip()
        target=self.fields['issued_accessories']
        if source and (not target.toPlainText().strip() or confirm(self,
            'Заменить введённую комплектацию при выдаче перечнем из приёмки?', 'Перенести комплектацию')):
            target.setPlainText(source)
            target.setFocus()

    def prepare_handover_document(self):
        self.tabs.show_section('Документы')
        self.document_wizard.start('handover')

    def handover_document_status(self):
        latest=max((row for row in self.snapshot['generated_documents'] if row['kind']=='handover'),
                   key=lambda row:row['version'],default=None)
        if latest is None:
            return 'missing'
        try:
            if not safe_path(self.store.root,latest['path']).is_file():
                return 'unavailable'
        except (OSError,ServiceError):
            return 'unavailable'
        try:
            revision=json.loads(latest.get('metadata_json') or '{}').get('repair_revision')
        except (AttributeError,ValueError):
            revision=None
        repair=self.snapshot['repair']
        if revision!=repair['revision'] or not repair.get('issued_at') or not repair.get('handover','').strip():
            return 'check'
        current=self.values()
        if any(current.get(field,'')!=repair.get(field,'') for field in ('issued_at','issued_accessories','handover')):
            return 'check'
        return 'present'

    def update_handover_readiness(self):
        if not self.embedded or not hasattr(self,'handover_readiness'):
            return
        snapshot=self.snapshot
        issued=snapshot['repair']['status'] in ('issued','closed') and bool(snapshot['repair'].get('issued_at'))
        balance=snapshot['totals']['balance']
        document_text={'missing':'Не создан','unavailable':'Сохранённый файл недоступен',
                       'check':'Есть версия, сверьте данные',
                       'present':'Есть сохранённая версия'}
        self.handover_readiness.setText('\n'.join((
            'Работы · '+('Записаны' if snapshot['repair_items'] else 'Не записаны'),
            'Сведения · '+('Дата и получатель указаны' if self.fields['issued_at'].text().strip() and
                            self.fields['handover'].toPlainText().strip() else 'Проверьте дату и получателя'),
            'Акт передачи · '+document_text[self.handover_document_status()],
            'Оборудование · '+('Передано' if issued else 'Передача не подтверждена'),
        )))
        self.handover_debt.setText('Расчёты · '+(
            'Задолженность не определена' if balance is None else 'Задолженность '+rub(balance) if balance>0 else 'Задолженности нет'))
        self.handover_debt.setVisible(balance is None or balance>0)

    def issue(self):
        from datetime import date
        if self.embedded:
            if self.snapshot['repair']['status'] in ('issued','closed','cancelled','historical'):return
            if self.fields['discount'].text()!=amount(self.snapshot['repair']['discount_cents']):
                self.show_save_error('Сохраните или отмените изменение скидки. Затем вернитесь к выдаче и проверьте остаток.','discount')
                return
            balance=self.snapshot['totals']['balance']
            warnings=[]
            if balance is None:
                warnings.append('Задолженность не установлена.')
            elif balance>0:
                warnings.append(f'Задолженность {rub(balance)} останется в карточке.')
            document=self.handover_document_status()
            if document=='missing':
                warnings.append('Акт передачи ещё не создан.')
            elif document=='unavailable':
                warnings.append('Файл акта передачи недоступен.')
            elif document=='check':
                warnings.append('Сверьте сохранённый акт с актуальными сведениями о передаче.')
            if not self.fields['handover'].toPlainText().strip():
                warnings.append('Получатель оборудования не указан.')
            if not confirm(self,'Отметить, что оборудование передано?\n\n'+'\n'.join(warnings)+
                           '\nВыдача не подтверждает оплату и не подписывает документы.',
                           'Выдать с предупреждениями' if warnings else 'Подтвердить выдачу',cancel='Вернуться'):return
            if not self.fields['issued_at'].text():self.fields['issued_at'].set_date(date.today().isoformat())
            self.save(status_change=('issued','Оператор подтвердил фактическую передачу'))
            return
        if not confirm(self,'Отметить фактическую выдачу оборудования? Оплата учитывается отдельно. Остаток: '+rub(self.snapshot['totals']['balance']),'Подтвердить выдачу'):return
        self.tabs.show_section('Статус и история')
        self.fields['status'].setCurrentIndex(self.fields['status'].findData('issued'))
        if not self.fields['issued_at'].text():self.fields['issued_at'].set_date(date.today().isoformat())
        self.save()
    def open_status(self):
        if self.embedded:
            self.with_saved(self.edit_status)
            return
        self.tabs.show_section('Статус и история');self.fields['status'].setFocus();self.body_scroll.ensureWidgetVisible(self.fields['status'])

    def update_breadcrumb(self,label):
        self.body_scroll.verticalScrollBar().setValue(0)
        previous_stage=getattr(self,'_last_document_context_stage',0)
        self._last_document_context_stage=self.tabs.currentIndex()
        in_wizard=hasattr(self,'document_wizard') and self.tabs.is_section('Документы')
        if in_wizard and not getattr(self,'_was_in_document_wizard',False):
            self.document_wizard.suggest_kind('handover' if previous_stage==4 else 'intake')
        self._was_in_document_wizard=in_wizard
        self.route_detail=label
        if self.workspace.current_page is self:
            self.workspace.pages.update_heading()
        self.update_step_actions()

    def build_items_page(self):
        from ...service.finance import ITEM_KINDS
        page=QWidget();layout=QVBoxLayout(page)
        self.items_totals=text('','section');layout.addWidget(self.items_totals)
        bar=FlowLayout();layout.addLayout(bar)
        self.add_item_button=QPushButton('Добавить')
        self.add_item_button.setObjectName('primary')
        self.add_item_button.setAccessibleName('Добавить фактическую позицию')
        categories=QMenu(self.add_item_button)
        for kind,title in ITEM_KINDS.items():
            categories.addAction(title,lambda checked=False,kind=kind:self.with_saved(lambda:self.item(kind)))
        categories.addSeparator()
        self.transfer_menu_action=categories.addAction('Из согласованной сметы',lambda:self.with_saved(self.open_transfer))
        self.transfer_button=button(bar,'Перенести из сметы',lambda:self.with_saved(self.open_transfer),primary=True)
        self.add_item_button.setMenu(categories)
        bar.addWidget(self.add_item_button)
        self.item_filter=QComboBox();self.item_filter.setAccessibleName('Тип фактических расходов')
        self.item_filter.addItem('Все позиции','')
        for key,label in ITEM_KINDS.items():self.item_filter.addItem(label,key)
        layout.addWidget(self.item_filter)
        columns=[('kind','Тип'),('name','Наименование'),('description','Описание'),('quantity','Кол-во'),('unit','Ед.'),('price','Цена'),('total','Сумма')]
        self.items_grid=Grid(columns,settings_key='repair/items')
        self.items_grid.setAccessibleName('Фактические работы и расходы');layout.addWidget(self.items_grid)
        self.items_empty=text('Пока расходов нет. Добавьте выполненную работу или использованную запчасть.','muted');layout.addWidget(self.items_empty)
        self.item_detail=text('','muted');self.item_detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse);layout.addWidget(self.item_detail)
        self.items_grid.selectionModel().currentRowChanged.connect(self.show_item_detail)
        actions=FlowLayout();layout.addLayout(actions)
        button(actions,'Изменить позицию',lambda:self.with_saved(lambda:self.item('',True)))
        button(actions,'Удалить позицию',lambda:self.with_saved(lambda:self.delete_item('')),danger=True)
        self.item_filter.currentIndexChanged.connect(self.install_items)
        layout.addStretch(1)
        self.tabs.addTab(page,'Работы')

    def install_items(self,*_):
        from ...service.record_text import readable_field
        selected=self.item_filter.currentData()
        rows=[{**item,**{field:readable_field(item.get(field,''),field).text for field in ('name','description','notes')},
               'price':item['price_cents'] if item.get('price_known',True) else None,
               'total':item['total_cents'] if item.get('price_known',True) else None}
              for item in self.snapshot['repair_items'] if not selected or selected==item['kind']]
        self.items_grid.install(rows)
        self.items_grid.fit_few_rows()
        self.items_grid.setVisible(bool(rows))
        self.items_grid.setFixedHeight(min(310,max(90,52+38*len(rows))))
        self.items_empty.setVisible(not rows)
        approved=any(q['kind']=='preliminary' and q['state']=='approved' and q['payload']['lines']
                     for q in self.snapshot['estimates'])
        offer_transfer=approved and not self.snapshot['repair_items']
        self.transfer_menu_action.setEnabled(approved)
        self.transfer_button.setVisible(approved)
        for control,style in ((self.transfer_button,'primary' if offer_transfer else ''),
                              (self.add_item_button,'' if offer_transfer else 'primary')):
            control.setObjectName(style)
            control.style().unpolish(control)
            control.style().polish(control)
        self.show_item_detail()
        totals=self.snapshot['totals']
        self.items_totals.setText('Фактическая стоимость '+rub(totals['total'])+'\nРаботы '+rub(totals['work'])+' · Запчасти '+rub(totals['parts'])+
                                  ' · Доставка '+rub(totals['delivery'])+' · Прочие '+rub(totals['other']))

    def open_transfer(self):
        from .estimate_transfer import EstimateTransferPage
        page=EstimateTransferPage(self)
        self.workspace.push_page(page,'Из согласованной сметы')

    def show_item_detail(self,*_):
        row=self.items_grid.selected()
        self.item_detail.setText('\n'.join(value for value in (row['description'],row['notes']) if value) if row else '')

    def edit_status(self):
        old=self.snapshot['repair']['status']
        choices=[(key,value[0]) for key,value in STATUSES.items() if key!='issued' or key==old]
        form=FieldsDialog('Изменить производственный статус',[
            ('status','Новый статус',choices),('reason','Причина или пояснение','long')],{'status':old},self)
        form.save_button.setText('Применить статус')

        def check(data):
            from ...service.statuses import TERMINAL
            status=data['status'];reason=data['reason'].strip()
            if status==old:return True
            risky=old in TERMINAL or status in TERMINAL
            if risky and not reason:
                form.show_error('Укажите причину изменения закрытого, архивного или выданного статуса.','reason')
                return False
            return not risky or confirm(self,f'{STATUSES[old][0]} → {STATUSES[status][0]}\nПричина: {reason}',
                                         'Изменить статус',cancel='Вернуться')

        form.check_values=check
        self.workspace.embed_form(form,lambda data:self.save(status_change=(data['status'],data['reason'])))

    def show_status_history(self):
        from .presentation import date_text
        page=QWidget();layout=QVBoxLayout(page)
        layout.addWidget(text('История статусов','section'))
        viewer=QPlainTextEdit();viewer.setReadOnly(True);viewer.setAccessibleName('Хронология статусов')
        sources={'manual':'Действие сотрудника','create':'Приёмка','import':'Импорт','historical_import':'Импорт журнала'}
        entries=[]
        for row in self.snapshot['repair_status_history']:
            old=STATUSES.get(row['old_status'],('Новая запись',))[0]
            new=STATUSES.get(row['new_status'],('Не установлен',))[0]
            entries.append(f"{date_text(row['changed_at'])} · {sources.get(row['source'],'Запись журнала')}\n"
                           f"{old} → {new}\nПричина: {row['note'] or 'Не указана'}")
        viewer.setPlainText('\n\n'.join(entries) or 'Изменений статуса пока нет.')
        layout.addWidget(viewer,1)
        self.workspace.push_page(page,'История статусов')
    def add_field(self,form,key,label,kind):
        if isinstance(kind,list):
            w=QComboBox()
            for value,name in kind:w.addItem(name,value)
            w.currentIndexChanged.connect(self.changed)
        elif kind=='long':w=QPlainTextEdit();w.setMinimumHeight(64);w.setMaximumHeight(110);w.textChanged.connect(self.changed)
        elif kind=='date':w=DateField();w.textChanged.connect(self.changed)
        else:w=QLineEdit();w.textChanged.connect(self.changed)
        w.setAccessibleName(label);w.setMinimumWidth(0)
        if self.embedded:w.setMaximumWidth({'date':180,'text':300}.get(kind,760) if isinstance(kind,str) else 480)
        form.addRow(label,w);self.fields[key]=w
        form.labelForField(w).setBuddy(w)
        signal = w.currentIndexChanged if isinstance(w, QComboBox) else w.textChanged
        signal.connect(lambda *_: self.clear_save_error(w))
    def _sync_draft_actions(self):
        if self.embedded:
            visible = self.dirty or not self.tabs.is_section('Документы')
            self.save_button.setVisible(visible)
            self.cancel_edits.setVisible(visible)
            self.dirty_label.setVisible(visible)

    def changed(self,*args):
        self.dirty=True
        if hasattr(self,'dirty_label'):self.dirty_label.setText('Есть несохранённые изменения')
        if 'handover' in self.fields:self.update_handover_readiness()
        if hasattr(self,'save_button'):self.save_button.setEnabled(True)
        if hasattr(self,'cancel_edits'):
            self.cancel_edits.setEnabled(True)
            self._sync_draft_actions()
    def install(self,s):
        self.snapshot=s;r=s['repair'];self.revision=r['revision']
        from ...service.record_text import repair_display
        presented=repair_display(r);self._display_values={}
        for k,w in self.fields.items():
            value=amount(r['discount_cents']) if k=='discount' else presented.get(k,r.get(k,''))
            if k in BUSINESS_TEXT_FIELDS:self._display_values[k]=str(value)
            w.blockSignals(True)
            if isinstance(w,DateField):w.set_date(value)
            elif isinstance(w,QComboBox):w.setCurrentIndex(max(0,w.findData(value)))
            elif isinstance(w,QPlainTextEdit):w.setPlainText(str(value))
            else:w.setText(str(value))
            w.blockSignals(False)
        number_gap=' ' if self.embedded else ''
        self.heading.setText('Ремонт №'+number_gap+r['number']);self.identity.setText(f"Аппарат №{number_gap}{s['equipment']['number']} · {s['equipment']['model']}\nЗаказчик ремонта: {s['client']['name']} · Собственник: {s.get('owner',s['client'])['name']}")
        self.short_identity.setText(f"Аппарат № {s['equipment']['number']} · {s['equipment']['model']}\nЗаказчик: {s['client']['name']}")
        self.identity.setMinimumHeight(self.identity.fontMetrics().lineSpacing()*2+4)
        self.repair_number.setText(r['number']);self.setWindowTitle(('Ремонт № ' if self.embedded else 'Ремонт ')+r['number'])
        source_works=presented.get('source_works','');self.source_works.setPlainText(source_works);self._source_works_form.setRowVisible(self.source_works,bool(source_works))
        t=s['totals']
        for key,label in self.finance_values.items():
            value=rub(t[key]) if t[key] is not None or not self.embedded else 'Не установлено'
            title=self.finance_titles[key]
            if self.embedded and key=='balance':
                if (t[key] or 0)>0:
                    value+=' · Долг'
                elif t['overpaid']:
                    title='Переплата'
                    value=rub(t['overpaid'])
            label.setText(f'{title}: {value}' if self.embedded else value)
            label.setProperty('debt',self.embedded and key=='balance' and (t[key] or 0)>0)
            label.style().unpolish(label);label.style().polish(label)
        self.finance_strip.setVisible(self.embedded)
        self.summary.setText('Статус: '+s['profile']['status_labels'].get(r['status'],STATUSES[r['status']][0])+f"\nРасчёты: {t['financial_status']} · Стоимость {rub(t['total'])} · Учтено {rub(t['paid'])} · Остаток {rub(t['balance'])}")
        self.summary.setVisible(not self.embedded)
        hints={'accepted':'Зафиксируйте жалобу и комплектацию в разделе «Приёмка».','diagnostics':'Опишите неисправности и план работ в разделе «Диагностика».','approval':'Откройте «Сметы» и внесите только фактическую отметку согласования.','parts':'Уточните запчасти и план работ. Этап меняется вручную.','repair':'Запишите выполненные работы и фактическую стоимость.','ready':'Проверьте документы, комплектацию и внутренние расчёты перед выдачей.','issued':'Сведения о выдаче и история доступны в разделе «Статус и история».','closed':'Обращение закрыто. История и документы сохранены.','cancelled':'Отказ или отмена: причина сохраняется в истории.'}
        status=s['profile']['status_labels'].get(r['status'],STATUSES[r['status']][0])
        self.status_value.setText('Статус · '+status);self.status_value.setAccessibleName('Производственный статус: '+status)
        if self.embedded:
            self.compact_status.setText(self.status_value.text())
            self.compact_status.setAccessibleName(self.status_value.accessibleName())
            self.compact_status.setProperty('tone','done' if r['status'] in ('ready','issued','closed') else
                                            'attention' if r['status'] in ('cancelled','parts','approval') else 'normal')
            self.compact_status.style().unpolish(self.compact_status)
            self.compact_status.style().polish(self.compact_status)
        hint=hints.get(r['status'],'')
        self.state_hint.setText(hint if self.embedded else f'{status} · {hint}')
        if not self.embedded:self.state_frame.hide()
        self.payment_summary.setText('Расчёты · '+t['financial_status'] if self.embedded else
                                     'Итого '+rub(t['total'])+' · Учтено '+rub(t['paid'])+' · Остаток '+rub(t['balance'])+' · '+t['financial_status'])
        self.update_step_actions()
        self.issue_button.setEnabled(r['status'] not in ('issued','closed','cancelled') and (not self.embedded or r['status']!='historical'))
        facts=[bool(presented.get('complaint')),bool(presented.get('defects')),bool(s['estimates']),bool(s['repair_items']),bool(r.get('issued_at'))]
        for i,present in enumerate(facts):
            note='Есть данные' if present else 'Ещё не заполнено — можно перейти в любом порядке'
            self.tabs.setTabToolTip(i,note);self.tabs.status_labels[i].setText(note)
        self.estimates.install(s)
        from ...service.record_text import readable_field
        if self.embedded:
            self.install_items()
            completed=[facts[0],facts[1],r['approval']=='Согласовано',facts[2],facts[3],bool(s['generated_documents']),r['status']=='issued' and bool(r['issued_at'])]
            for index,((name,action),ready) in enumerate(zip(self.checks.values(),completed)):
                state='Готово' if ready else 'Требует проверки' if index==6 and (bool(r['issued_at']) or t['balance'] is None) else 'Не заполнено'
                action.setText(name+' · '+state);action.setAccessibleName(name+': '+state)
            self.update_handover_readiness()
            self.update_agreement()
            self.document_wizard.install(s);self.cancel_edits.setEnabled(False)
            self.save_error.hide()
            for field in self.fields.values():
                if field.property('validationIssue'):self.mark_invalid(field,False)
            self.workspace.pages.update_heading()
        else:
            for group in ('work','part','delivery','other'):
                rows=[{**x,**{field:readable_field(x.get(field,''),field).text for field in ('name','description','notes')},'price':rub(x['price_cents'] if x.get('price_known',True) else None),'total':x['total_cents'] if x.get('price_known',True) else None} for x in s['repair_items'] if x['kind']==group];self.grids[group].install(rows);self.grids[group].setFixedHeight(min(230,max(100,self.grids[group].horizontalHeader().height()+len(rows)*self.grids[group].verticalHeader().defaultSectionSize()+8)))
            self.grids['documents'].install(s['generated_documents']);self.refresh_document_profile()
        self.grids['payments'].install([{**x,'amount':x['amount_cents']} for x in s['payments']]);
        if self.embedded:self.grids['payments'].fit_few_rows()
        self.grids['attachments'].install(s['attachments']);self.update_attachment_actions();self.grids['history'].install(s['repair_status_history']);self.dirty=False;self.dirty_label.setText('Сохранено');self.save_button.setEnabled(False)
        self._sync_draft_actions()
    def refresh_document_profile(self,*args):
        from ...service.document_readiness import assess
        check=assess(self.snapshot,self.doc_kind.currentData(),self.template_path.text());profile=check['profile']
        message='Исполнитель: '+(profile['organization_name'] or 'не указан — нейтральная форма')
        if check['missing']:message+='\nПроверьте данные: '+', '.join(check['missing'])+'. Для фирменной формы настройте организацию.'
        if check['required_missing']:message+='\nОбязательные поля шаблона не заполнены: '+', '.join(check['required_missing'])+'. Заполните данные ремонта или настройки формы.'
        if check['quote_snapshot']:message+='\nРеквизиты взяты из сохранённой версии сметы. Изменения профиля её не переписывают.'
        message+='\nЛоготип: '+('выбран; проверяется при формировании' if profile.get('logo_path') else 'не выбран (можно без него)')
        if check['blocked']:message+='\nФирменный шаблон не будет сформирован с неполными данными исполнителя.'
        self.profile_banner.setText(message);self.generate_button.setText('Создать нейтральную форму' if check['neutral'] else 'Создать документ')
    def setup_organization(self):
        from .organization_setup import OrganizationWizard
        wizard=OrganizationWizard(self.workspace,self)
        if self.embedded:self.workspace.embed_form(wizard)
        else:self.workspace.modal(wizard)
    def values(self):
        from ...service.record_text import preserve_field_edit
        values={k:(w.storage_text() if isinstance(w,DateField) else w.currentData() if isinstance(w,QComboBox) else w.toPlainText() if isinstance(w,QPlainTextEdit) else w.text()) for k,w in self.fields.items()}
        for key in BUSINESS_TEXT_FIELDS:
            if key in values:values[key]=preserve_field_edit(self.snapshot['repair'].get(key,''),self._display_values.get(key,''),values[key],key)
        return values

    def show_source(self):
        from ...service.record_text import readable_field
        dialog=QDialog(self);dialog.setWindowTitle('Первоисточник записи');fit_dialog(dialog,800,620)
        box=QVBoxLayout(dialog);hint=QLabel('Исходные значения сохранены без преобразований. Это окно только для чтения; служебные сведения импорта находятся здесь, а не в деловых полях.');hint.setWordWrap(True);box.addWidget(hint)
        viewer=QPlainTextEdit();viewer.setReadOnly(True);viewer.setAccessibleName('Исходные значения и происхождение')
        labels={'complaint':'Жалоба','accessories':'Комплектация','condition':'Внешнее состояние','defects':'Диагностика','plan':'План работ','notes':'Примечания','approval_note':'Согласование','issued_accessories':'Комплектация при выдаче','handover':'Передача'}
        chunks=[]
        for key in BUSINESS_TEXT_FIELDS:
            raw=self.snapshot['repair'].get(key,'');shown=readable_field(raw,key)
            if raw:
                chunks.append(labels[key]+'\n'+str(raw))
                if shown.warning:chunks.append('Пояснение: '+shown.warning)
        for item in self.snapshot['repair_items']:
            chunks.append('Позиция '+str(item.get('position',0)+1)+'\n'+'\n'.join(str(item.get(key,'')) for key in ('name','description','notes') if item.get(key)))
        viewer.setPlainText('\n\n'.join(chunks) or 'В этой записи исходные текстовые поля пусты.');box.addWidget(viewer)
        if self.embedded:self.workspace.embed_form(dialog)
        else:button(box,'Закрыть',dialog.accept);dialog.exec()

    def change_number(self):
        old=self.snapshot['repair']['number']
        number,ok=QInputDialog.getText(self,'№ ремонта','Новый деловой номер ремонта:',text=old)
        if not ok or number.strip()==old:return
        if not confirm(self,f'Изменить № ремонта «{old}» на «{number.strip()}»? Номер аппарата и ранее выданные документы останутся прежними.'):return
        key=self.key;revision=self.revision;store=self.store
        self.mutate(lambda:store.rename_repair(key,number,reason='Изменение номера оператором',expected_revision=revision))
    def save(self,after=None,*,status_change=None):
        # clicked(bool) is not a callback.
        if not callable(after):after=None
        v=self.values();revision=self.revision;s=self.store;key=self.key
        discount_changed=v['discount']!=amount(self.snapshot['repair']['discount_cents'])
        if discount_changed and not self.confirm_financial_change():
            return
        if discount_changed and self.snapshot['estimate_comparison']['approved_estimate_id']:
            reason,ok=QInputDialog.getText(self,'Изменение согласованной стоимости','Причина изменения скидки *')
            if not ok:return
            v['change_reason']=reason
        # Historical source fragments are preserved exactly on unrelated edits.
        original=self.snapshot['repair']
        v={k:value for k,value in v.items() if value!=(amount(original['discount_cents']) if k=='discount' else original.get(k,''))}
        if self.embedded:
            v.pop('status',None);v.pop('status_note',None)
            from ...service.validation import day,ServiceError
            for key_name in ('received_at','started_at','completed_at','issued_at'):
                if key_name not in v:continue
                try:day(v[key_name])
                except ServiceError as error:
                    self.show_save_error(str(error),key_name)
                    return
        if status_change and status_change[0]!=original['status']:
            v['status'],v['status_note']=status_change
        def work():s.save_repair(key,v,revision);return s.snapshot(key)
        def done(snapshot):
            self.install(snapshot)
            if after:after()
        self.dirty_label.setText('Сохранение…')
        self.workspace.run(work,done,'Сохраняю ремонт…',on_error=self.show_save_error,inline_error=self.embedded)

    def clear_save_error(self, field):
        if self.embedded and field.property('validationIssue'):
            self.mark_invalid(field, False)
            self.save_error.hide()

    @staticmethod
    def mark_invalid(field, invalid):
        field.setProperty('validationIssue',invalid)
        field.style().unpolish(field);field.style().polish(field)

    def show_save_error(self,error,field_name=None):
        if not self.embedded:
            self.dirty_label.setText('Не сохранено. '+error)
            return
        self.dirty_label.setText('Не сохранено')
        self.save_error.setText('Ошибка · '+error);self.save_error.show()
        normalized=error.casefold()
        if field_name:
            key=field_name
            section={'received_at':'Приёмка','discount':'Финансы'}.get(field_name,'Статус и история')
        elif 'скидк' in normalized:key,section='discount','Финансы'
        elif 'дата приёмки' in normalized:key,section='received_at','Приёмка'
        else:return
        self.tabs.show_section(section)
        field=self.fields[key]
        self.mark_invalid(field,True);field.setFocus();self.body_scroll.ensureWidgetVisible(field)
    def with_saved(self,fn):
        if self.dirty:self.save(fn)
        else:fn()
    def mutate(self,fn):
        s=self.store;key=self.key
        self.workspace.run(lambda:(fn(),s.snapshot(key))[1],self.install)
    def selected(self,key):
        r=(self.items_grid if self.embedded and not key else self.grids[key]).selected()
        if not r:QMessageBox.information(self,'Service','Выберите строку')
        return r
    def financial_change_notice(self):
        repair=self.snapshot['repair']
        if repair['status']=='issued' or repair.get('issued_at'):
            return ('Оборудование уже выдано. Изменение может повлиять на расчёты и задолженность. '
                    'Ранее созданные документы сохранятся без изменений.')
        return ''

    def confirm_financial_change(self):
        notice=self.financial_change_notice()
        return not notice or confirm(self,notice,'Подтвердить изменение',cancel='Вернуться')

    def item(self,kind,edit=False):
        row=self.selected(kind) if edit else None
        if edit and not row:return
        if row and not kind:kind=row['kind']
        fields=[('name','Наименование *','text'),('description','Описание','long'),('quantity','Количество (до 4 знаков)','text'),('unit','Единица','text'),('price','Цена за единицу, ₽','text'),('notes','Примечание','long')]
        if self.snapshot['estimate_comparison']['approved_estimate_id']:fields.append(('change_reason','Причина изменения согласованного объёма *','long'))
        values={**row,'price':amount(row['price_cents']) if row.get('price_known',True) else ''} if row else {'quantity':'1','unit':'шт.','price':'0'}
        original=next((item for item in self.snapshot['repair_items'] if row and item['id']==row['id']),None)
        from ...service.finance import ITEM_KINDS
        d=FieldsDialog(ITEM_KINDS[kind],fields,values,self)
        if self.embedded:
            from ...service.validation import quantity,line_total
            line_sum=text('','coreMeta')
            d.layout().insertWidget(1,line_sum)
            def show_total():
                try:
                    total=line_total(quantity(d.fields['quantity'].text()),money(d.fields['price'].text()))
                    line_sum.setText('Сумма позиции · '+rub(total))
                except ServiceError:
                    line_sum.setText('Сумма позиции появится после проверки количества и цены.')
            for key in ('quantity','price'):
                d.fields[key].textChanged.connect(show_total)
            show_total()
        initial=d.values()
        d.check_values=lambda values: (edit and all(values[k]==initial[k] for k in ('quantity','price'))
                                       or self.confirm_financial_change())
        def persist(data):
            v={**data,'kind':kind}
            if original:
                from ...service.record_text import preserve_field_edit
                for field in ('name','description','notes'):v[field]=preserve_field_edit(original.get(field,''),values.get(field,''),v[field],field)
            key=row['id'] if row else None;s=self.store;r=self.key
            return s.save_item(r,v,key)
        if self.embedded:return self.persist_form(d,persist)
        if d.exec()==QDialog.DialogCode.Accepted:
            values=d.values()
            self.mutate(lambda:persist(values))
    def delete_item(self,kind):
        row=self.selected(kind)
        if row and confirm(self,'Удалить позицию? '+self.financial_change_notice()):
            reason=''
            if self.snapshot['estimate_comparison']['approved_estimate_id']:
                reason,ok=QInputDialog.getText(self,'Изменение согласованного объёма','Причина удаления *')
                if not ok:return
            s=self.store;self.mutate(lambda:s.remove_item(row['id'],reason))
    def payment(self,kind=None):
        fields=[('kind','Операция',[('payment','Оплата'),('refund','Возврат')]),('amount','Сумма, ₽','text'),('occurred_at','Дата ГГГГ-ММ-ДД (пусто — сегодня)','text'),('method','Способ (внутренняя запись)','text'),('comment','Примечание','long')]
        if kind:fields=fields[1:]
        title='Учесть оплату' if kind=='payment' else 'Учесть возврат' if kind=='refund' else 'Учёт расчётов — не проведение платежа'
        d=FieldsDialog(title,fields,{'method':'Перевод — запись вручную'},self)
        if self.embedded:
            d.layout().insertWidget(0,text('Запись меняет внутренний расчёт. Банковские операции выполняются отдельно.','muted'))
            d.save_button.setText('Проверить и подтвердить')
            d.save_button.setAccessibleName(d.save_button.text())
            d.check_values=lambda values:self.review_payment(d, kind or values['kind'], values['amount'])
        else:
            d.check_values=lambda _:self.confirm_financial_change()
        request=uuid4().hex;s=self.store;r=self.key
        def persist(v):return s.add_payment(r,v['amount'],kind or v['kind'],v['method'],v['occurred_at'],v['comment'],request)
        if self.embedded:return self.persist_form(d,persist)
        if d.exec()==QDialog.DialogCode.Accepted:
            values=d.values()
            self.mutate(lambda:persist(values))

    def review_payment(self, form, kind, raw_amount):
        try:
            cents = money(raw_amount)
            if cents <= 0:
                raise ServiceError('укажите сумму больше нуля')
        except ServiceError as error:
            form.show_error('Сумма, ₽: ' + str(error).removeprefix('Сумма: '))
            return False
        verb = 'Учесть возврат' if kind == 'refund' else 'Учесть оплату'
        message = (f'{verb} {rub(cents)} по ремонту № {self.snapshot["repair"]["number"]}? '
                   'Будет добавлена запись во внутренний расчёт.')
        if notice := self.financial_change_notice():
            message += ' ' + notice
        return confirm(self, message, 'Подтвердить запись', cancel='Вернуться')
    def financial_evidence(self):
        t=self.snapshot['totals']
        d=FieldsDialog('Полнота исторических расчётов',[
            ('cost','Стоимость',[('unknown','Неизвестна / неполная'),('known','Проверена полностью')]),
            ('paid','История оплат',[('unknown','Неизвестна / неполная'),('known','Проверена полностью')]),
            ('reason','Кто сверил и на каком основании *','long')],
            {'cost':'known' if t.get('cost_known',True) else 'unknown',
             'paid':'known' if t.get('payments_known',True) else 'unknown'},self)
        revision=self.revision
        def persist(v):return self.store.set_financial_evidence(self.key,v['cost']=='known',v['paid']=='known',v['reason'],expected_revision=revision)
        if self.embedded:return self.persist_form(d,persist)
        if d.exec()==QDialog.DialogCode.Accepted:
            values=d.values()
            self.mutate(lambda:persist(values))

    def persist_form(self,form,write):
        result=[]
        def perform(values):
            write(values)
            result.append(self.store.snapshot(self.key))
        form.persist_with(self.workspace,perform)
        return self.workspace.embed_form(form,lambda _:self.install(result[0]))

    def void_payment(self):
        row=self.selected('payments')
        if not row or row['voided']:return
        reason,ok=QInputDialog.getText(self,'Исправление','Причина аннулирования (реальная банковская операция не отменяется):')
        if ok and confirm(self,'Исключить эту запись из внутреннего расчёта? История сохранится. '+self.financial_change_notice()):
            s=self.store;self.mutate(lambda:s.void_payment(row['id'],reason))
    def update_attachment_actions(self,*_):
        grid=self.grids['attachments']
        row=grid.selected()
        any_rows=bool(grid.records.rows)
        self.attachment_hint.setText('Выберите файл для просмотра или открытия.' if any_rows else
                                    'Вложений пока нет. Прикрепите фото, видео MP4 или DOCX к этому ремонту.')
        self.open_file_button.setEnabled(row is not None)
        self.remove_file_button.setEnabled(row is not None)
        self.preview_file_button.setEnabled(bool(row and row['kind']=='image'))
        self.image.clear()
        if row:
            from .presentation import display
            self.attachment_hint.setText(f"{row['name']} · {display('kind',row)} · {row['size']:,} Б".replace(',',' '))

    def add_file(self):
        path,_=QFileDialog.getOpenFileName(self,'Локальное вложение','','Вложения (*.png *.jpg *.jpeg *.mp4 *.docx)')
        if not path:return
        caption,ok=QInputDialog.getText(self,'Подпись','Подпись / примечание (необязательно):')
        if ok:
            s=self.store;r=self.key;self.mutate(lambda:add_attachment(s,r,path,caption))
    def delete_attachment(self):
        row=self.selected('attachments')
        if row and confirm(self,'Удалить вложение этого ремонта? Ранее созданные DOCX и резервные копии не меняются.'):
            s=self.store;self.mutate(lambda:remove_attachment(s,row['id']))
    def open_attachment(self):
        row=self.selected('attachments')
        if row:
            s=self.store;self.workspace.run(lambda:attachment_path(s,row['id']),self.workspace.open_local)
    def preview_image(self):
        row=self.selected('attachments')
        if not row or row['kind']!='image':return
        s=self.store
        def read():
            path=attachment_path(s,row['id']);reader=QImageReader(str(path));reader.setAllocationLimit(128);image=reader.read()
            if image.isNull():
                from ...service.validation import ServiceError
                raise ServiceError('Не удалось прочитать изображение. Проверьте файл или восстановите резервную копию.')
            return image
        def show(image):
            current=self.selected('attachments')
            if current and current['id']==row['id']:
                width=max(180,min(720,self.body_scroll.viewport().width()-24))
                self.image.setPixmap(QPixmap.fromImage(image).scaled(width,300,Qt.AspectRatioMode.KeepAspectRatio,Qt.TransformationMode.SmoothTransformation))
                self.body_scroll.ensureWidgetVisible(self.image,8,8)
        self.workspace.run(read,show,'Загружаю изображение…')
    def pick_template(self):
        p,_=QFileDialog.getOpenFileName(self,'Свой шаблон Service','','Word (*.docx)')
        if not p:return
        from ...templates import Template
        def checked(template):
            self.template_path.setText(p)
            messages=[f'DOCX проверен. Полей: {len(template.fields)}.']
            messages.extend(f.message for f in template.diagnostics)
            messages.append('Сопоставление полей ремонта проверяется при создании. Оформление проверьте в Word.')
            self.document_status.setText('\n'.join(messages))
        self.workspace.run(lambda:Template.load(p),checked,'Проверяю шаблон…',on_error=lambda error:self.document_status.setText(str(error)))
    def quick_document(self):
        choices=[KINDS[key] for key in ('intake','completion','handover')]
        from ...service.document_readiness import assess
        check=assess(self.snapshot,'intake');prompt='Какой документ сформировать из этого ремонта?'
        if check['missing']:prompt='Выберите акт. Реквизиты неполны — форма будет нейтральной.'
        selected,ok=QInputDialog.getItem(self,'Документы и печать',prompt,choices,0,False)
        if not ok:return
        kind=next(key for key,value in KINDS.items() if value==selected)
        self.doc_kind.setCurrentIndex(self.doc_kind.findData(kind));self.tabs.show_section('Документы')
        self.generate(open_after=True)

    def check_document(self):
        from ...service.document_readiness import assess
        check=assess(self.snapshot,self.doc_kind.currentData(),self.template_path.text())
        self.refresh_document_profile()
        if check['blocked']:
            fields=', '.join(check['required_missing'] or check['missing'])
            message='Нужно заполнить перед созданием: '+fields
        elif check['neutral']:
            message='Будет использована нейтральная форма. Для документа с реквизитами заполните профиль организации.'
        else:
            message='Данные исполнителя заполнены. После формирования проверьте документ в Word.'
        self.document_status.setText(message)
        self.body_scroll.ensureWidgetVisible(self.document_status)

    def generate(self,open_after=False):
        s=self.store;key=self.key;kind=self.doc_kind.currentData();path=self.template_path.text() or None
        from ...service.document_readiness import assess
        check=assess(self.snapshot,kind,path or '');self.refresh_document_profile()
        if check['blocked']:self.document_status.setText('Документ не создан. Проверьте данные исполнителя и обязательные поля: '+', '.join(check['required_missing'] or check['missing']));return
        choices=[]
        if self.images.isChecked():
            from .images import ImagesDialog
            dialog=ImagesDialog(self.snapshot['attachments'],self,self.image_choices)
            if dialog.exec()!=QDialog.DialogCode.Accepted:return
            choices=dialog.values();self.image_choices=choices
        def work():
            result=generate_document(s,key,kind,path,image_choices=choices)
            return s.snapshot(key),result
        def done(result):
            snapshot,generated=result;self.install(snapshot)
            self._last_document=Path(generated)
            grid=self.grids['documents']
            for index,row in enumerate(grid.records.rows):
                if Path(row['path']).name==self._last_document.name:
                    proxy=grid.proxy.mapFromSource(grid.records.index(index,0))
                    if proxy.isValid():grid.selectRow(proxy.row())
                    break
            self.document_status.setText('DOCX сохранён. Нажмите «Открыть для печати»; в Word или LibreOffice выберите «Печать» / Ctrl+P. Файл: '+str(generated))
            if open_after:self.open_print_path(generated)
        def failed(error):
            self.document_status.setText('Документ не создан. Проверьте поля и форму профиля / «Свой DOCX», доступ к папке проекта. '+error)
        self.document_status.setText('Формирую новую версию DOCX…')
        self.workspace.run(work,done,'Формирую документ из карточки ремонта…',on_error=failed)

    def open_print_path(self,path):
        if open_for_printing(self,path):
            self.document_status.setText('Файл передан системной программе. Проверьте документ и выберите «Печать» / Ctrl+P. Отправка на принтер приложением не выполнялась. Файл: '+str(path))
        else:
            self.document_status.setText('Документ сохранён. Не удалось открыть редактор; воспользуйтесь «Показать папку документа». Файл: '+str(path))

    def open_document(self):
        row=self.selected('documents')
        if row:
            s=self.store;self.workspace.run(lambda:attachment_path(s,row['id'],True),self.open_print_path)

    def show_document_folder(self):
        row=self.selected('documents')
        if row:
            store=self.store
            self.workspace.run(lambda:attachment_path(store,row['id'],True),lambda path:self.workspace.open_local(Path(path).parent))
    def export_document(self):
        row=self.selected('documents')
        if not row:return
        path = choose_document_copy(self, row, self.snapshot['repair']['number'])
        if not path:return
        s=self.store
        self.workspace.run(lambda:export_file(s,row['id'],path,True),lambda _:QMessageBox.information(self,'Документ','Копия сохранена'))
    def reject(self):self.close()
    def closeEvent(self,event):
        if self.workspace.worker:event.ignore();return
        if self.dirty:
            choice=QMessageBox.question(self,'Черновик','Сохранить изменения перед закрытием?',QMessageBox.StandardButton.Save|QMessageBox.StandardButton.Discard|QMessageBox.StandardButton.Cancel)
            if choice==QMessageBox.StandardButton.Cancel:event.ignore();return
            if choice==QMessageBox.StandardButton.Save:event.ignore();self.save(self.accept);return
        event.accept()

    def resizeEvent(self,event):
        super().resizeEvent(event)
        if hasattr(self,'identity'):self.identity.setMinimumHeight(self.identity.fontMetrics().lineSpacing()*2+4)
        if self.embedded and hasattr(self,'overview'):
            if hasattr(self,'agreement_layout'):
                direction=(QBoxLayout.Direction.LeftToRight if event.size().width()>=640
                           else QBoxLayout.Direction.TopToBottom)
                self.agreement_layout.setDirection(direction)
            pinned=event.size().height()>=650
            visible=not self.overview.isHidden()
            if pinned and self.overview.parentWidget() is not self:
                self.layout().insertWidget(0,self.overview);self.overview.setVisible(visible)
            elif not pinned and self.overview.parentWidget() is self:
                self.body_scroll.widget().layout().insertWidget(0,self.overview);self.overview.setVisible(visible)
        elif hasattr(self,'finance_strip'):
            self.finance_strip.hide();self.state_frame.hide()


class RepairPage(RepairEditor,QWidget):
    embedded = True

    def request_exit(self, proceed):
        if self.workspace.worker:return
        if not self.dirty:
            proceed()
            return
        prompt=QMessageBox(QMessageBox.Icon.Question,'Несохранённые изменения',
                           'Сохранить правки ремонта перед уходом?',
                           QMessageBox.StandardButton.Save|QMessageBox.StandardButton.Discard|QMessageBox.StandardButton.Cancel,self)
        for kind,label in ((QMessageBox.StandardButton.Save,'Сохранить'),(QMessageBox.StandardButton.Discard,'Уйти без сохранения'),(QMessageBox.StandardButton.Cancel,'Остаться')):
            prompt.button(kind).setText(label)
        prompt.setDefaultButton(QMessageBox.StandardButton.Cancel)
        prompt.setEscapeButton(QMessageBox.StandardButton.Cancel)
        result=prompt.exec()
        if result==QMessageBox.StandardButton.Save:self.save(proceed)
        elif result==QMessageBox.StandardButton.Discard:proceed()


class RepairDialog(RepairEditor,QDialog):
    """Compatibility entry for frozen diagnostics and isolated widget tests."""
