"""Annual view of companies exceeding their monthly document limits."""
from datetime import datetime
from zoneinfo import ZoneInfo

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QLabel, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from app.companies.company_names import company_display_name
from app.reports.reports_logic import annual_document_limit_check
from app.utils.background import TaskRunner
from app.utils.frozen_table import FrozenFirstColumnTable
from app.utils.table_sorting import SortableItem, apply_header_sort


class AnnualDocumentLimitPanel(QWidget):
    def __init__(self, actor_id, parent=None):
        super().__init__(parent)
        self.actor_id = actor_id
        self.reader = TaskRunner(self)
        self.rows = []
        self.query = []

        layout = QVBoxLayout(self)
        filters = QHBoxLayout()
        filters.addWidget(QLabel('Rok kalendarzowy:'))
        self.year = QSpinBox()
        self.year.setRange(2000, 2100)
        self.year.setValue(datetime.now(ZoneInfo('Europe/Warsaw')).year)
        self.year.valueChanged.connect(self.refresh)
        filters.addWidget(self.year)
        refresh = QPushButton('Odśwież')
        refresh.clicked.connect(self.refresh)
        filters.addWidget(refresh)
        filters.addStretch()
        layout.addLayout(filters)

        note = QLabel(
            'Limit jest miesięczny. Nadwyżka roczna to suma dokumentów ponad limit z poszczególnych '
            'miesięcy; liczby dokumentów są zgodne z raportem księgowości.'
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        self.table = FrozenFirstColumnTable(0, 6)
        self.table.setHorizontalHeaderLabels([
            'Firma', 'NIP', 'Limit miesięczny', 'Dokumenty w roku',
            'Miesiące ponad limit', 'Nadwyżka roczna\n(suma miesięcznych nadwyżek)',
        ])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table)

    def set_search(self, text):
        self.query = text.casefold().split()
        if self.rows:
            self.render()

    def refresh(self, *_):
        year = self.year.value()
        self.rows = []
        self.table.setRowCount(0)
        self.status.setText(f'Wczytywanie danych za {year}…')

        def loaded(payload):
            self.rows = payload['companies']
            self.render()

        def failed(_):
            self.status.setText('Nie udało się odczytać rocznego sprawdzenia limitu dokumentów.')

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
            records.append((company, [
                name,
                company.get('nip') or '—',
                str(limit) if limit else 'Brak limitu',
                str(company['dokumenty']),
                str(company['miesiace_ponad_limit']),
                str(company['dokumenty_ponad_limit']),
            ]))

        self.table.setRowCount(len(records))
        for row, (company, values) in enumerate(records):
            for column, value in enumerate(values):
                item = SortableItem(value)
                if column == 0:
                    item.setData(Qt.ItemDataRole.UserRole, company['id'])
                self.table.setItem(row, column, item)
        self.table.resizeColumnsToContents()
        apply_header_sort(self.table)
        over_limit = sum(bool(company['dokumenty_ponad_limit']) for company, _ in records)
        self.status.setText(
            f"Rok {self.year.value()} · firmy: {len(records)} · ponad limit: {over_limit}."
        )

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def hideEvent(self, event):
        self.reader.invalidate()
        super().hideEvent(event)
