"""Full-page accounting registers for one client at a time."""
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView, QComboBox, QCompleter, QDialog, QDialogButtonBox, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QTabBar, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from app.companies.accounting_records import (
    DEPRECIATION_FIELDS, PREMISES_FIELDS, delete_record, list_records, save_record,
)
from app.companies.company_names import company_display_name
from app.companies.vehicle_records import delete_vehicle, list_vehicles, save_vehicle
from app.db.dao_companies import list_companies
from app.security.authorization import can
from app.utils.background import TaskRunner

VEHICLE_FIELDS = (
    ('registration', 'Numer rejestracyjny'),
    ('vin', 'VIN'),
    ('vat_amount', 'Kwota VAT (PLN)'),
    ('deductible_cost', 'Koszt podatkowy (PLN)'),
    ('notes', 'Uwagi księgowe'),
)


SECTIONS = (
    ('vehicles', 'Pojazdy', VEHICLE_FIELDS),
    ('premises', 'Lokale', PREMISES_FIELDS),
    ('depreciation', 'Amortyzacja', DEPRECIATION_FIELDS),
)


class AccountingRecordsPage(QWidget):
    def __init__(self, actor_id, parent=None):
        super().__init__(parent)
        self.actor_id = actor_id
        self.companies_reader = TaskRunner(self)
        self.records_reader = TaskRunner(self)
        self.rows = []
        self.editable = False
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
        self.company.activated.connect(self.refresh)
        filters.addWidget(self.company, 2)
        self.search = QLineEdit()
        self.search.setPlaceholderText('Filtruj wpisy w kartotece')
        self.search.textChanged.connect(self._render)
        filters.addWidget(self.search, 1)
        layout.addLayout(filters)

        self.tabs = QTabBar()
        self.tabs.setExpanding(False)
        for _, name, _ in SECTIONS:
            self.tabs.addTab(name)
        layout.addWidget(self.tabs)
        self.status = QLabel('Wybierz firmę, aby otworzyć jej kartotekę.')
        layout.addWidget(self.status)
        self.table = QTableWidget()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._update_actions)
        layout.addWidget(self.table, 1)

        actions = QHBoxLayout()
        self.add = QPushButton('Dodaj wpis')
        self.edit = QPushButton('Edytuj')
        self.remove = QPushButton('Usuń')
        self.add.clicked.connect(lambda: self._edit())
        self.edit.clicked.connect(lambda: self._edit(self._selected()))
        self.remove.clicked.connect(self._delete)
        for button in (self.add, self.edit, self.remove):
            actions.addWidget(button)
        actions.addStretch()
        layout.addLayout(actions)
        self.tabs.currentChanged.connect(self.refresh)
        self.refresh()

    def showEvent(self, event):
        super().showEvent(event)
        self.companies_reader.submit(
            lambda: (list_companies(self.actor_id), can(self.actor_id, 'can_edit_companies')),
            self._load_companies, lambda _: self.status.setText('Nie udało się odczytać listy firm.'),
        )

    def _company_id(self):
        if self.company.currentText() == self.company.itemText(self.company.currentIndex()):
            return self.company.currentData()
        return None

    def _load_companies(self, result):
        companies, self.editable = result
        company_id = self._company_id()
        self.company.blockSignals(True)
        self.company.clear()
        for company in companies:
            name = company_display_name(company)
            nip = company.get('nip')
            self.company.addItem(f'{name} · {nip}' if nip else name, company['id'])
        self.company.setCurrentIndex(self.company.findData(company_id) if company_id else -1)
        self.company.blockSignals(False)
        self.refresh()

    def _clear_records(self, *_):
        self.records_reader.invalidate()
        self.rows = []
        self._render()
        self.status.setText('Wybierz firmę z listy wyników.')

    def refresh(self, *_):
        self._clear_records()
        company_id = self._company_id()
        kind, _, fields = SECTIONS[self.tabs.currentIndex()]
        self.table.setColumnCount(len(fields))
        self.table.setHorizontalHeaderLabels([label for _, label in fields])
        for column, (_, title) in enumerate(fields[:-1]):
            self.table.setColumnWidth(column, max(120, self.fontMetrics().horizontalAdvance(title) + 32))
        if company_id is None:
            return

        def load():
            if kind == 'vehicles':
                return list_vehicles(self.actor_id, company_id)
            return list_records(self.actor_id, company_id, kind)

        self.status.setText('Wczytywanie kartoteki…')
        self.records_reader.submit(
            load,
            self._load_records, lambda _: self.status.setText('Nie udało się odczytać kartoteki.'),
        )

    def _load_records(self, rows):
        self.rows = rows
        self.status.setText(f'Wpisy w kartotece: {len(rows)}')
        self._render()

    def _render(self):
        query = self.search.text().casefold().split()
        _, _, fields = SECTIONS[self.tabs.currentIndex()]
        rows = []
        for row in self.rows:
            text = ' '.join(row.get(key) or '' for key, _ in fields).casefold()
            if all(word in text for word in query):
                rows.append(row)
        self.table.clearSelection()
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            for column, (key, _) in enumerate(fields):
                item = QTableWidgetItem(row.get(key) or '')
                if column == 0:
                    item.setData(Qt.ItemDataRole.UserRole, row)
                self.table.setItem(index, column, item)
        self._update_actions()

    def _selected(self):
        selected = self.table.selectionModel().selectedRows()
        if selected:
            return self.table.item(selected[0].row(), 0).data(Qt.ItemDataRole.UserRole)
        return None

    def _update_actions(self):
        enabled = self.editable and self._company_id() is not None
        self.add.setEnabled(enabled)
        self.edit.setEnabled(enabled and self._selected() is not None)
        self.remove.setEnabled(self.edit.isEnabled())

    def _edit(self, row=None):
        company_id = self._company_id()
        if company_id is None:
            return
        kind, section, columns = SECTIONS[self.tabs.currentIndex()]
        dialog = QDialog(self)
        dialog.setWindowTitle(f'{section} · ' + ('Edycja wpisu' if row else 'Nowy wpis'))
        layout = QFormLayout(dialog)
        fields = {}
        for key, label in columns:
            fields[key] = QLineEdit((row or {}).get(key) or '')
            if key == 'start_date':
                fields[key].setPlaceholderText('RRRR-MM-DD')
            if key == 'deducted_amount' and row is None:
                fields[key].setText('0')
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

    def _delete(self):
        row = self._selected()
        company_id = self._company_id()
        if row is None or company_id is None:
            return
        kind, _, _ = SECTIONS[self.tabs.currentIndex()]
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
