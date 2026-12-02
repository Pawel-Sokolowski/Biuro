"""Checking view for annual Enova tax declarations."""
from datetime import datetime
from zoneinfo import ZoneInfo

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QAbstractItemView, QComboBox, QHBoxLayout, QLabel, QSpinBox, QVBoxLayout, QWidget

from app.accounting.annual_tax import read_year
from app.accounting.refresh_ui import CheckingRefreshControls
from app.accounting.report_types import ANNUAL_TAX_FORMS
from app.companies.company_names import company_display_name
from app.integrations.enova.jpk import STATUSES
from app.remote.state import client
from app.utils.background import TaskRunner
from app.utils.frozen_table import FrozenFirstColumnTable
from app.utils.table_sorting import SortableItem, apply_header_sort


class AnnualTaxPanel(QWidget):
    def __init__(self, actor_id, department, selected, parent=None):
        super().__init__(parent)
        self.actor_id, self.department = actor_id, department
        self.reader = TaskRunner(self)
        self.rows = []
        self.query = ''
        layout = QVBoxLayout(self)
        filters = QHBoxLayout()
        filters.addWidget(QLabel('Rok rozliczenia:'))
        self.year = QSpinBox()
        self.year.setRange(2000, 2100)
        self.year.setValue(datetime.now(ZoneInfo('Europe/Warsaw')).year - 1)
        self.year.valueChanged.connect(self.refresh)
        filters.addWidget(self.year)
        self.form = QComboBox()
        self.form.addItem('Wszystkie formularze', '')
        for form in ANNUAL_TAX_FORMS[department]:
            self.form.addItem(form, form)
        self.form.currentIndexChanged.connect(self.render)
        filters.addWidget(self.form)
        filters.addStretch()
        layout.addLayout(filters)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.table = FrozenFirstColumnTable(0, 10)
        self.table.setHorizontalHeaderLabels([
            'Firma', 'NIP', 'Formularz', 'Koniec okresu\n(rok i miesiąc)', 'Dokument w Enovie',
            'Pracownik', 'Status', 'Data wysyłki', 'UPO', 'Data UPO',
        ])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table)
        self.controls = CheckingRefreshControls(actor_id, lambda: self.rows, selected,
                                                 lambda _: self.year.value(), self.refresh, self,
                                                 annual_only=True, year_sources=['enova'])
        self.import_button = self.controls.buttons['declaration_year']
        self.import_button.setText('Pobierz deklaracje za rok z Enovy…')
        self.import_button.hide()
        self.controls.status.setText('Wybierz firmy i pobierz deklaracje z Enovy.')
        layout.addWidget(self.controls)

    def set_search(self, text):
        self.query = text.casefold().split()
        if self.rows:
            self.render()

    def refresh(self, *_):
        self.rows = []
        self.table.setRowCount(0)
        self.import_button.hide()
        connection = client()
        if connection is not None and 'annual_tax_checking' not in connection.server_features:
            self.status.setText('Zaktualizuj usługę Biuro na serwerze i zaloguj się ponownie.')
            return
        year = self.year.value()
        self.status.setText('Wczytywanie zapisanych deklaracji…')

        def loaded(payload):
            self.rows = payload['companies']
            self.import_button.setVisible(bool(self.rows))
            self.render()

        def failed(_):
            self.status.setText('Nie udało się odczytać deklaracji rocznych.')

        self.reader.submit(lambda: read_year(self.actor_id, year, self.department), loaded, failed, key=year)

    def render(self, *_):
        records = []
        selected = self.form.currentData()
        for company in self.rows:
            name = company_display_name(company)
            entries = company['declarations']
            reported = {entry['form'] for entry in entries}
            expected = company['expected']
            missing = [{'form': form,
                        'status_text': ('Brak formularza w zapisanych odczytach' if company['checked']
                                        else 'Nie odczytano deklaracji za ten rok')}
                       for form in expected if form not in reported]
            for entry in entries + missing:
                if selected and entry['form'] != selected:
                    continue
                haystack = f"{name} {company.get('nazwa') or ''} {company['nip'] or ''} {entry.get('employee_name') or ''}".casefold()
                if not all(word in haystack for word in self.query):
                    continue
                document = entry.get('document_number')
                if not document and entry.get('source_id'):
                    document = f"ID {entry['source_id']}"
                employee = entry.get('employee_name')
                if entry['form'] == 'PIT-11' and entry.get('period') and not employee:
                    employee = 'Nie ustalono pracownika'
                values = [
                    name, company['nip'], entry['form'], entry.get('period'),
                    document, employee,
                    entry.get('status_text') or STATUSES.get(entry.get('status'), 'Nie sprawdzono'),
                    entry.get('sent_at'), entry.get('upo'), entry.get('upo_at'),
                ]
                records.append((company['id'], values, expected.get(entry['form'])))
        self.table.setRowCount(len(records))
        for row, (company_id, values, basis) in enumerate(records):
            for column, value in enumerate(values):
                text = str(value).replace('T', ' ')[:19] if value and column in (7, 9) else str(value or '—')
                item = SortableItem(text)
                if column == 0:
                    item.setData(Qt.ItemDataRole.UserRole, company_id)
                if column == 2 and basis:
                    item.setToolTip(basis)
                if column == 6 and not values[3] and basis:
                    item.setText(f'{text} ({basis.lower()})')
                self.table.setItem(row, column, item)
        self.table.resizeColumnsToContents()
        apply_header_sort(self.table)
        self.status.setText(f'Rok {self.year.value()} · pozycje: {len(records)}. '
                            'Sugestie z historii i ustawień firmy można zweryfikować w rozliczeniu rocznym.')

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def hideEvent(self, event):
        self.reader.invalidate()
        super().hideEvent(event)
