"""Calendar-year document counts and allowances for companies."""
from datetime import datetime
from zoneinfo import ZoneInfo

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QLabel, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from app.companies.company_names import company_display_name
from app.monthly_view.month_picker import MonthPicker
from app.remote.state import client
from app.reports.reports_logic import (
    annual_document_limit_check, annual_document_limit_totals, generate_annual_document_limit_activities,
)
from app.utils.background import TaskRunner
from app.utils.frozen_table import FrozenFirstColumnTable
from app.utils.table_sorting import SortableItem, apply_header_sort


class AnnualDocumentLimitPanel(QWidget):
    def __init__(self, actor_id, parent=None):
        super().__init__(parent)
        self.actor_id = actor_id
        self.reader = TaskRunner(self)
        self.writer = TaskRunner(self)
        self.rows = []
        self.query = []

        layout = QVBoxLayout(self)
        filters = QHBoxLayout()
        filters.addWidget(QLabel('Rok kalendarzowy:'))
        self.year = QSpinBox()
        self.year.setRange(2000, 2100)
        self.year.setValue(datetime.now(ZoneInfo('Europe/Warsaw')).year)
        filters.addWidget(self.year)
        refresh = QPushButton('Odśwież')
        refresh.clicked.connect(self.refresh)
        filters.addWidget(refresh)
        filters.addStretch()
        layout.addLayout(filters)

        layout.addWidget(QLabel('Limit roczny to 12 × limit miesięczny.'))
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        self.table = FrozenFirstColumnTable(0, 6)
        self.table.setHorizontalHeaderLabels([
            'Firma', 'NIP', 'Limit miesięczny', 'Limit roczny', 'Dokumenty w roku', 'Ponad limit roczny',
        ])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table)

        actions = QHBoxLayout()
        actions.addWidget(QLabel('Miesiąc fakturowania:'))
        self.billing_month = MonthPicker(f'{self.year.value() + 1}-01')
        actions.addWidget(self.billing_month)
        self.generate_button = QPushButton('Wygeneruj roczne dopłaty')
        self.generate_button.setToolTip('Obejmuje wszystkie firmy z wyłączoną opcją „Fakturować” i przekroczonym limitem rocznym.')
        self.generate_button.clicked.connect(self._generate)
        actions.addWidget(self.generate_button)
        actions.addStretch()
        layout.addLayout(actions)
        self.generation_status = QLabel()
        self.generation_status.setTextFormat(Qt.TextFormat.PlainText)
        self.generation_status.setWordWrap(True)
        layout.addWidget(self.generation_status)
        self.year.valueChanged.connect(self._year_changed)

    def _year_changed(self, year):
        self.billing_month.setCurrentText(f'{year + 1}-01')
        self.refresh()

    def _generate(self):
        connection = client()
        if connection is not None and 'annual_document_limit_activities' not in connection.server_features:
            self.generation_status.setText('Aby generować dopłaty, zaktualizuj usługę Biuro (worker/API) i zaloguj się ponownie.')
            return
        year, month = self.year.value(), self.billing_month.monthText()
        self.generate_button.setEnabled(False)
        self.generation_status.setText(f'Generowanie dopłat za {year}…')

        def loaded(payload):
            message = (f"Rozliczenie za {year} w miesiącu {month}. "
                       f"Utworzono: {payload['created']}. Już utworzone: {payload['existing']}.")
            if updated := payload.get('updated'):
                message += f' Zaktualizowano {updated}.'
            for key, label in (
                ('missing_prices', 'Brak dodatniej stawki za dokument ponad limit'),
                ('incomplete', 'Brak liczby dokumentów za część miesięcy'),
                ('draft_conflicts', 'Sprawdź pozycję dopłaty w szkicu faktury'),
                ('issued_conflicts', 'Zmiana dopłaty na wystawionej fakturze wymaga sprawdzenia'),
            ):
                if companies := payload.get(key):
                    message += f' {label} — {", ".join(companies)}.'
            self.generation_status.setText(message)
            self.generate_button.setEnabled(True)

        def failed(error):
            message = f'Nie udało się wygenerować dopłat za {year}.'
            if isinstance(error, (ValueError, PermissionError)) and str(error):
                message += f' {error}'
            self.generation_status.setText(message)
            self.generate_button.setEnabled(True)

        self.writer.submit(lambda: generate_annual_document_limit_activities(self.actor_id, year, month), loaded, failed)

    def set_search(self, text):
        self.query = text.casefold().split()
        if self.rows:
            self.render()

    def refresh(self, *_):
        year = self.year.value()
        self.rows = []
        self.table.setRowCount(0)
        connection = client()
        self.status.setText(f'Wczytywanie danych za {year}…')

        def loaded(payload):
            self.rows = payload['companies']
            self.render()

        def failed(error):
            message = 'Nie udało się odczytać rocznego sprawdzenia limitu dokumentów.'
            if isinstance(error, (ValueError, PermissionError)) and str(error):
                message += f' {error}'
            if connection is not None and 'annual_document_limit_check' not in connection.server_features:
                message += ' Jeśli serwer działa na starszej wersji, zaktualizuj usługę Biuro (worker/API) i zaloguj się ponownie.'
            self.status.setText(message)

        self.reader.submit(
            lambda: annual_document_limit_check(self.actor_id, year),
            loaded, failed, key=year,
        )

    def render(self):
        records = []
        for company in self.rows:
            name = company_display_name(company)
            haystack = f"{name} {company.get('nazwa') or ''} {company.get('nip') or ''}".casefold()
            if not all(word in haystack for word in self.query):
                continue
            limit = company['limit_dokumentow']
            documents = company['dokumenty']
            if 'limit_roczny' in company:
                annual_limit, over_limit = company['limit_roczny'], company['dokumenty_ponad_limit']
            else:
                annual_limit, over_limit = annual_document_limit_totals(limit, documents)
            records.append((company['id'], over_limit, company.get('missing_months', []), [
                name,
                company.get('nip') or '—',
                str(limit) if limit > 0 else 'Brak limitu',
                str(annual_limit) if annual_limit else 'Brak limitu',
                str(documents),
                str(over_limit),
            ]))

        self.table.setRowCount(len(records))
        for row, (company_id, _, missing_months, values) in enumerate(records):
            for column, value in enumerate(values):
                item = SortableItem(value)
                if column == 0:
                    item.setData(Qt.ItemDataRole.UserRole, company_id)
                if column in (4, 5) and missing_months:
                    item.setToolTip('Brak liczby dokumentów za miesiące ' + ', '.join(missing_months))
                self.table.setItem(row, column, item)
        self.table.resizeColumnsToContents()
        apply_header_sort(self.table)
        over_limit = sum(excess > 0 for _, excess, _, _ in records)
        incomplete = sum(bool(missing) for _, _, missing, _ in records)
        message = f"Rok {self.year.value()} · firmy: {len(records)} · ponad limit roczny: {over_limit}."
        if incomplete:
            message += f' Firmy z niepełną liczbą dokumentów: {incomplete}.'
        self.status.setText(message)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def hideEvent(self, event):
        self.reader.invalidate()
        super().hideEvent(event)
