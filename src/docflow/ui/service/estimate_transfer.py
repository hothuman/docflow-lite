"""Review an approved estimate before recording confirmed actual positions."""
from PySide6.QtCore import Qt, QSignalBlocker
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QComboBox, QListWidget, QListWidgetItem, QScrollArea, QVBoxLayout, QWidget

from ...service.estimates import preview_estimate_transfer, transfer_estimate_items
from ...service.finance import ITEM_KINDS
from ...service.validation import rub
from ..flow import ActionBar
from ..theme import COLORS
from ..widgets import text
from .presentation import date_text
from .widgets import button, confirm


class EstimateTransferPage(QWidget):
    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor
        self.workspace = editor.workspace
        self.preview = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setAccessibleName('Перенос фактических позиций')
        body = QWidget()
        layout = QVBoxLayout(body)
        self.scroll.setWidget(body)
        outer.addWidget(self.scroll)
        layout.addWidget(text('Отметьте только фактически выполненные работы и использованные материалы.', 'coreSectionTitle'))
        layout.addWidget(text('Подтверждённые позиции войдут в фактическую стоимость и расчёт остатка. Смета, скидка, оплаты и статус сохранятся.', 'muted'))
        self.versions = QComboBox()
        self.versions.setAccessibleName('Согласованная версия сметы')
        for quote in editor.snapshot['estimates']:
            if quote['kind']=='preliminary' and quote['state']=='approved' and quote['payload']['lines']:
                self.versions.addItem(f"Предварительная №{quote['version']} · {rub(quote['total'])} · {date_text(quote['created_at'])}", quote['id'])
        layout.addWidget(self.versions)
        self.note = text('', 'coreMeta')
        layout.addWidget(self.note)
        self.lines = QListWidget()
        self.lines.setAccessibleName('Позиции для переноса')
        self.lines.setWordWrap(True)
        self.lines.setMinimumHeight(90)
        layout.addWidget(self.lines, 1)
        bar = ActionBar()
        self.all = button(bar,'Выбрать без совпадений',lambda:self.mark_all(True))
        self.none = button(bar,'Снять отметки',lambda:self.mark_all(False))
        layout.addWidget(bar)
        self.total = text('', 'section')
        layout.addWidget(self.total)
        bar = ActionBar()
        self.apply = button(bar,'Подтвердить фактические позиции',self.apply_selection,primary=True)
        button(bar,'Вернуться к работам',self.workspace.back_page)
        layout.addWidget(bar)
        layout.addStretch(1)
        self.versions.currentIndexChanged.connect(self.load)
        self.lines.itemChanged.connect(self.sync)
        self.load()

    def load(self):
        self.preview = None
        self.lines.clear()
        self.sync()
        version = self.versions.currentData()
        if not version:
            self.note.setText('Сохраните смету и запишите согласование по её версии.')
            return
        def install(data):
            if version != self.versions.currentData():
                return
            self.preview = data
            with QSignalBlocker(self.lines):
                for line in data['lines']:
                    description = (f"{ITEM_KINDS[line['kind']]} · {line['name']} — "
                                   f"{line['quantity']} {line['unit']} × {rub(line['price_cents'])} = {rub(line['total_cents'])}")
                    known = data['matches'].get(line['id'], ())
                    if known:
                        match = known[0]
                        suffix = f" (совпадений: {len(known)})" if len(known) > 1 else ''
                        description += (f"\nВ ремонте уже есть: {match['name']} — "
                                        f"{match['quantity']} {match['unit']} × {rub(match['price_cents'])}{suffix}")
                    item = QListWidgetItem(description)
                    if known:
                        item.setForeground(QColor(COLORS['warning']))
                    item.setToolTip(description + ('\n'+line['description'] if line['description'] else ''))
                    item.setData(Qt.ItemDataRole.UserRole, line['id'])
                    item.setCheckState(Qt.CheckState.Unchecked)
                    self.lines.addItem(item)
            matches = len(data['matches'])
            self.lines.setMaximumHeight(min(380,max(94,45*len(data['lines'])+24*matches+12)))
            self.note.setText(f"Доступно: {len(data['lines'])}. Уже перенесены или требуют цены: {data['unavailable']}."
                              + (f" Совпадений: {matches}. Отметьте вручную только отдельные работы." if matches else ''))
            self.sync()
        self.workspace.run(lambda:preview_estimate_transfer(self.editor.store,self.editor.key,version),
                           install,'Читаю сохранённую смету…',on_error=self.note.setText,inline_error=True)

    def mark_all(self, value):
        matches = self.preview['matches'] if self.preview else {}
        with QSignalBlocker(self.lines):
            for i in range(self.lines.count()):
                item = self.lines.item(i)
                safe = item.data(Qt.ItemDataRole.UserRole) not in matches
                item.setCheckState(Qt.CheckState.Checked if value and safe else Qt.CheckState.Unchecked)
        self.sync()

    def checked_ids(self):
        return [self.lines.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.lines.count())
                if self.lines.item(i).checkState()==Qt.CheckState.Checked]

    def sync(self,*_):
        ids = set(self.checked_ids())
        lines = self.preview['lines'] if self.preview else []
        total = sum(line['total_cents'] for line in lines if line['id'] in ids)
        self.total.setText(f'Отмечено {len(ids)} · Сумма позиций {rub(total)}')
        self.all.setEnabled(bool(self.preview and len(lines) > len(self.preview['matches'])))
        self.none.setEnabled(bool(ids))
        self.apply.setEnabled(bool(ids))

    def apply_selection(self):
        ids=self.checked_ids()
        if not ids or not self.preview:
            return
        duplicates = [key for key in ids if key in self.preview['matches']]
        note = '\nПроверьте список. Запись изменит сумму ремонта.'
        button_text = 'Записать позиции'
        if duplicates:
            note = (f'\nСовпадений с уже внесёнными позициями: {len(duplicates)}. '
                    'Подтвердите, что отмеченные совпадения — отдельные фактически выполненные работы или расходы. '
                    'Существующие записи останутся в ремонте.')
            button_text = 'Записать как отдельные позиции'
        if not confirm(self, 'Записать отмеченное как фактические позиции? '+self.total.text()+note,
                       button_text, cancel='Вернуться'):
            return
        editor=self.editor
        version=self.versions.currentData()
        revision=self.preview['revision']
        def work():
            count=transfer_estimate_items(editor.store,editor.key,version,ids,revision,
                                          confirmed_duplicates=duplicates)
            return count,editor.store.snapshot(editor.key)
        def done(result):
            count,snapshot=result
            self.workspace.back_page()
            editor.install(snapshot)
            self.workspace.message.setText(f'Записано фактических позиций: {count}.')
        self.workspace.run(work,done,'Записываю фактические позиции…',on_error=self.note.setText,inline_error=True)
