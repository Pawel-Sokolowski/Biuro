"""Full-page client vehicle register."""
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView, QComboBox, QCompleter, QDialog, QDialogButtonBox, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from app.companies.company_names import company_display_name
from app.companies.vehicle_records import delete_vehicle, list_vehicles, save_vehicle
from app.db.dao_companies import list_companies
from app.security.authorization import can
from app.utils.background import TaskRunner

FIELDS = (
    ('registration', 'Numer rejestracyjny'),
    ('vin', 'VIN'),
    ('vat_amount', 'Kwota VAT (PLN)'),
    ('deductible_cost', 'Koszt podatkowy (PLN)'),
    ('notes', 'Uwagi księgowe'),
)


class VehicleRecordsPage(QWidget):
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
        self.search.setPlaceholderText('Filtruj po rejestracji, VIN lub uwagach')
        self.search.textChanged.connect(self._render)
        filters.addWidget(self.search, 1)
        layout.addLayout(filters)

        layout.addWidget(QLabel('Pojazdy'))
        self.status = QLabel('Wybierz firmę, aby otworzyć jej kartotekę.')
        layout.addWidget(self.status)
        self.table = QTableWidget(0, len(FIELDS))
        self.table.setHorizontalHeaderLabels([label for _, label in FIELDS])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 155)
        self.table.setColumnWidth(1, 180)
        self.table.setColumnWidth(2, 135)
        self.table.setColumnWidth(3, 150)
        self.table.itemSelectionChanged.connect(self._update_actions)
        layout.addWidget(self.table, 1)

        actions = QHBoxLayout()
        self.add = QPushButton('Dodaj pojazd')
        self.edit = QPushButton('Edytuj')
        self.remove = QPushButton('Usuń')
        self.add.clicked.connect(lambda: self._edit())
        self.edit.clicked.connect(lambda: self._edit(self._selected()))
        self.remove.clicked.connect(self._delete)
        for button in (self.add, self.edit, self.remove):
            actions.addWidget(button)
        actions.addStretch()
        layout.addLayout(actions)
        self._update_actions()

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
        if company_id is None:
            return
        self.status.setText('Wczytywanie kartoteki…')
        self.records_reader.submit(
            lambda: list_vehicles(self.actor_id, company_id),
            self._load_records, lambda _: self.status.setText('Nie udało się odczytać kartoteki.'),
        )

    def _load_records(self, rows):
        self.rows = rows
        self.status.setText(f'Pojazdy w kartotece: {len(rows)}')
        self._render()

    def _render(self):
        query = self.search.text().casefold().split()
        rows = [row for row in self.rows if all(
            word in f"{row['registration']} {row['vin']} {row['notes']}".casefold() for word in query
        )]
        self.table.clearSelection()
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            for column, (key, _) in enumerate(FIELDS):
                item = QTableWidgetItem(row[key])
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
        dialog = QDialog(self)
        dialog.setWindowTitle('Edycja pojazdu' if row else 'Nowy pojazd')
        layout = QFormLayout(dialog)
        fields = {}
        for key, label in FIELDS:
            fields[key] = QLineEdit((row or {}).get(key, ''))
            layout.addRow(label, fields[key])
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        layout.addRow(buttons)

        def save():
            values = {key: field.text() for key, field in fields.items()}
            try:
                save_vehicle(self.actor_id, company_id, values, row['id'] if row else None)
            except ValueError as error:
                QMessageBox.warning(dialog, 'Kartoteka', str(error))
            except Exception:
                QMessageBox.warning(dialog, 'Kartoteka', 'Nie udało się zapisać pojazdu.')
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
        answer = QMessageBox.question(self, 'Kartoteka', f"Usunąć pojazd {row['registration']}?")
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            delete_vehicle(self.actor_id, company_id, row['id'])
        except Exception:
            QMessageBox.warning(self, 'Kartoteka', 'Nie udało się usunąć pojazdu.')
        else:
            self.refresh()
