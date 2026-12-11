"""Accounting registers for the selected client."""
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView, QComboBox, QCompleter, QDialog, QDialogButtonBox, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea, QTableView,
    QVBoxLayout, QWidget,
)

from app.companies.accounting_records import (
    PERCENT_FIELDS, REGISTER_FIELDS, delete_record, list_registers, register_context, remember_register_company, save_record,
)
from app.companies.company_names import company_display_name
from app.companies.vehicle_records import delete_vehicle, save_vehicle
from app.integrations.enova.company_registers import import_registers
from app.remote.state import client
from app.utils.background import CommandRunner, TaskRunner
from app.utils.item_table import ItemTableModel
from app.utils.table_records import TableRecord

SECTIONS = {'depreciation': 'Środki trwałe i amortyzacja', 'vehicles': 'Pojazdy', 'premises': 'Lokale'}


def _table_records(kind, rows):
    fields = (*REGISTER_FIELDS[kind], ('source', 'Źródło'))
    records = []
    for index, row in enumerate(rows):
        cells = []
        for key, _ in fields:
            value = str(row.get(key) or ('Ręczny' if key == 'source' else ''))
            if value and key in PERCENT_FIELDS:
                if '.' in value:
                    value = value.rstrip('0').rstrip('.')
                value = value.replace('.', ',') + '%'
            elif key == 'remaining_amount':
                value = value.replace('.', ',')
            cells.append(value)
        key = ('local', row['id']) if 'id' in row else ('enova', row.get('source_id') or index)
        record = TableRecord(key, tuple(cells), {0: {Qt.ItemDataRole.UserRole: row}})
        records.append((record, ' '.join(cells).casefold()))
    return records


class AccountingRecordsPage(QWidget):
    def __init__(self, actor_id, parent=None):
        super().__init__(parent)
        self.actor_id = actor_id
        self.companies_reader = TaskRunner(self)
        self.records_reader = TaskRunner(self)
        self.preferences_writer = CommandRunner(self)
        self.importer = CommandRunner(self)
        self.importing = False
        self.records = {}
        self.editable = False
        self.tables = {}
        self.actions = {}

        layout = QVBoxLayout(self)
        filters = QHBoxLayout()
        filters.addWidget(QLabel('Firma'))
        self.company = QComboBox()
        self.company.setEditable(True)
        self.company.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.company.lineEdit().setPlaceholderText('Wpisz nazwę lub NIP firmy')
        self.company.lineEdit().textEdited.connect(self._clear_records)
        self.company.completer().setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self.company.completer().setFilterMode(Qt.MatchFlag.MatchContains)
        self.company.activated.connect(self._company_selected)
        filters.addWidget(self.company, 2)
        self.search = QLineEdit()
        self.search.setPlaceholderText('Filtruj wpisy w kartotece')
        self.search.textChanged.connect(self._render)
        filters.addWidget(self.search, 1)
        self.import_button = QPushButton('Pobierz z Enovy')
        self.import_button.clicked.connect(self._import_enova)
        filters.addWidget(self.import_button)
        layout.addLayout(filters)

        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        contents = QWidget()
        sections = QVBoxLayout(contents)
        for kind, title in SECTIONS.items():
            self._add_section(sections, kind, title)
        sections.addStretch()
        scroll.setWidget(contents)
        layout.addWidget(scroll, 1)
        self._clear_records()

    def _add_section(self, layout, kind, title):
        heading = QHBoxLayout()
        label = QLabel(title)
        font = label.font()
        font.setBold(True)
        label.setFont(font)
        heading.addWidget(label)
        heading.addStretch()
        add = QPushButton('Dodaj wpis')
        edit = QPushButton('Edytuj')
        remove = QPushButton('Usuń')
        add.clicked.connect(lambda: self._edit(kind))
        edit.clicked.connect(lambda: self._edit(kind, self._selected(kind)))
        remove.clicked.connect(lambda: self._delete(kind))
        for button in (add, edit, remove):
            heading.addWidget(button)
        self.actions[kind] = (add, edit, remove)
        layout.addLayout(heading)

        fields = REGISTER_FIELDS[kind]
        table = QTableView()
        model = ItemTableModel(table)
        model.headers = [label for _, label in fields] + ['Źródło']
        table.setModel(model)
        for column, (_, title) in enumerate(fields):
            table.setColumnWidth(column, max(120, self.fontMetrics().horizontalAdvance(title) + 32))
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.horizontalHeader().setStretchLastSection(True)
        table.selectionModel().selectionChanged.connect(lambda: self._update_actions(kind))
        self.tables[kind] = table
        layout.addWidget(table)

    def showEvent(self, event):
        super().showEvent(event)
        connection = client()
        if connection is not None and 'company_registers' not in connection.server_features:
            self.status.setText('Zaktualizuj usługę Biuro (worker/API) na serwerze i zaloguj się ponownie.')
            return
        self.companies_reader.submit(
            lambda: register_context(self.actor_id),
            self._load_companies, lambda _: self.status.setText('Nie udało się odczytać listy firm.'),
            key=self.actor_id,
        )

    def _company_id(self):
        if self.company.currentText() == self.company.itemText(self.company.currentIndex()):
            return self.company.currentData()
        return None

    def _company_selected(self, *_):
        company_id = self._company_id()
        if company_id is not None:
            self.preferences_writer.submit(
                lambda: remember_register_company(self.actor_id, company_id),
                error=lambda _: self.status.setToolTip('Nie udało się zapamiętać ostatnio wybranej firmy.'),
            )
        self.refresh()

    def _load_companies(self, context):
        self.editable = context['editable']
        previous_company = self._company_id()
        search_text = self.company.currentText() if previous_company is None else ''
        company_id = previous_company or context['last_company']
        self.company.blockSignals(True)
        self.company.clear()
        for company in context['companies']:
            name = company_display_name(company)
            nip = company.get('nip')
            self.company.addItem(f'{name} · {nip}' if nip else name, company['id'])
        self.company.setCurrentIndex(self.company.findData(company_id) if company_id and not search_text else -1)
        if search_text:
            self.company.setEditText(search_text)
        self.company.blockSignals(False)
        self.refresh(keep_view=previous_company is not None and previous_company == self._company_id())

    def _clear_records(self, *_):
        self.records_reader.invalidate()
        self.records = {}
        self._render()
        self.status.setText('Wybierz firmę z listy wyników.')

    def refresh(self, *, keep_view=False):
        if not keep_view:
            self._clear_records()
        company_id = self._company_id()
        if company_id is None:
            return
        if not self.records:
            self.status.setText('Wczytywanie kartoteki…')
        self.records_reader.submit(
            lambda: list_registers(self.actor_id, company_id),
            self._load_records, lambda _: self.status.setText('Nie udało się odczytać kartoteki.'),
            key=company_id,
        )

    def _load_records(self, result):
        rows_by_kind = result['registers']
        self.records = {kind: _table_records(kind, rows) for kind, rows in rows_by_kind.items()}
        count = sum(map(len, rows_by_kind.values()))
        status = f'Wpisy w kartotece: {count}.'
        if imported_at := result.get('enova_imported_at'):
            status += f' Ostatni odczyt Enovy: {imported_at[:16].replace("T", " ")}.'
            if any(row.get('source') == 'Enova' and not row.get(key)
                   for kind, rows in rows_by_kind.items() for row in rows
                   for key, _ in REGISTER_FIELDS[kind] if key in PERCENT_FIELDS or key == 'remaining_amount'):
                status += ' Puste pola odliczeń lub amortyzacji wymagają danych w źródle Enovy.'
        self.status.setText(status)
        self._render()

    def _render(self):
        query = self.search.text().casefold().split()
        for kind, table in self.tables.items():
            rows = [record for record, text in self.records.get(kind, ()) if all(word in text for word in query)]
            table.model().replace(rows)
            visible_rows = min(max(len(rows), 3), 7)
            table.setFixedHeight(
                table.horizontalHeader().sizeHint().height()
                + visible_rows * table.verticalHeader().defaultSectionSize()
                + table.horizontalScrollBar().sizeHint().height() + 2 * table.frameWidth()
            )
            self._update_actions(kind)
        self.import_button.setEnabled(self.editable and self._company_id() is not None and not self.importing)

    def _selected(self, kind):
        table = self.tables[kind]
        selected = table.selectionModel().selectedRows()
        if selected:
            return selected[0].data(Qt.ItemDataRole.UserRole)
        return None

    def _update_actions(self, kind):
        add, edit, remove = self.actions[kind]
        enabled = self.editable and self._company_id() is not None
        row = self._selected(kind)
        add.setEnabled(enabled)
        edit.setEnabled(enabled and row is not None and 'id' in row)
        remove.setEnabled(edit.isEnabled())

    def _import_enova(self):
        company_id = self._company_id()
        if company_id is None or self.importing:
            return
        self.importing = True
        self.import_button.setEnabled(False)
        self.import_button.setText('Pobieranie z Enovy…')

        def finished(error=None):
            self.importing = False
            self.import_button.setText('Pobierz z Enovy')
            self.import_button.setEnabled(self.editable and self._company_id() is not None)
            if self._company_id() == company_id:
                if error is None:
                    self.refresh()
                else:
                    self.status.setText(str(error) if isinstance(error, (ValueError, PermissionError))
                                        else 'Nie udało się pobrać kartoteki z Enovy.')

        try:
            self.importer.submit(lambda: import_registers(self.actor_id, company_id),
                                 lambda _: finished(), finished)
        except RuntimeError as error:
            finished(error)

    def _edit(self, kind, row=None):
        company_id = self._company_id()
        if company_id is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f'{SECTIONS[kind]} · ' + ('Edycja wpisu' if row else 'Nowy wpis'))
        layout = QFormLayout(dialog)
        fields = {}
        for key, label in REGISTER_FIELDS[kind]:
            fields[key] = QLineEdit((row or {}).get(key) or '')
            if key == 'start_date':
                fields[key].setPlaceholderText('RRRR-MM-DD')
            elif key == 'vat_percent':
                fields[key].setPlaceholderText('np. 50%')
            elif key == 'cost_percent':
                fields[key].setPlaceholderText('np. 75%')
            layout.addRow(label, fields[key])
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        layout.addRow(buttons)

        def save():
            values = {key: field.text() for key, field in fields.items()}
            try:
                record_id = row['id'] if row else None
                if kind == 'vehicles':
                    save_vehicle(self.actor_id, company_id, values, record_id)
                else:
                    save_record(self.actor_id, company_id, kind, values, record_id)
            except ValueError as error:
                QMessageBox.warning(dialog, 'Kartoteka', str(error))
            except Exception:
                QMessageBox.warning(dialog, 'Kartoteka', 'Nie udało się zapisać wpisu.')
            else:
                dialog.accept()

        buttons.accepted.connect(save)
        buttons.rejected.connect(dialog.reject)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.refresh()

    def _delete(self, kind):
        row = self._selected(kind)
        company_id = self._company_id()
        if row is None or company_id is None:
            return
        name = row['registration'] if kind == 'vehicles' else row['name']
        answer = QMessageBox.question(self, 'Kartoteka', f'Usunąć wpis „{name}”?')
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            if kind == 'vehicles':
                delete_vehicle(self.actor_id, company_id, row['id'])
            else:
                delete_record(self.actor_id, company_id, kind, row['id'])
        except Exception:
            QMessageBox.warning(self, 'Kartoteka', 'Nie udało się usunąć wpisu.')
        else:
            self.refresh()
