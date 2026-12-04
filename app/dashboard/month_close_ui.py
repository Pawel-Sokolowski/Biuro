"""Filter and open month-close exceptions from the dashboard."""

from PyQt6.QtCore import QSignalBlocker
from PyQt6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel,
    QHeaderView, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from app.dashboard.month_close import exceptions
from app.monthly_view.month_picker import MonthPicker
from app.utils.background import TaskRunner
from app.utils.months import default_month_for_monthly_view


class MonthCloseDialog(QDialog):
    def __init__(self, actor_id, parent, open_exception):
        super().__init__(parent)
        self.setWindowTitle('Wyjątki zamknięcia miesiąca')
        self.resize(1020, 545)
        self.actor_id = actor_id
        self.open_exception = open_exception
        self.reader = TaskRunner(self)
        self.rows = []
        self.visible = []
        layout = QVBoxLayout(self)
        filters = QHBoxLayout()
        self.month = MonthPicker(default_month_for_monthly_view())
        self.owner = QComboBox()
        self.owner.addItem('Wszyscy opiekunowie', None)
        refresh = QPushButton('Odśwież')
        filters.addWidget(QLabel('Miesiąc'))
        filters.addWidget(self.month)
        filters.addWidget(self.owner)
        filters.addStretch()
        filters.addWidget(refresh)
        layout.addLayout(filters)
        self.status = QLabel()
        layout.addWidget(self.status)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(['Firma', 'Opiekun', 'Sprawa', 'Szczegóły'])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        self.open_button = buttons.addButton('Otwórz sprawę', QDialogButtonBox.ButtonRole.ActionRole)
        self.open_button.setEnabled(False)
        layout.addWidget(buttons)
        self.table.itemSelectionChanged.connect(
            lambda: self.open_button.setEnabled(self.table.currentRow() in range(len(self.visible)))
        )
        self.table.cellDoubleClicked.connect(self._open_selected)
        self.open_button.clicked.connect(self._open_selected)
        self.month.monthChanged.connect(self._load)
        self.owner.currentIndexChanged.connect(self._render)
        refresh.clicked.connect(self._load)
        self._load()

    def _load(self, *_):
        self.rows = []
        self._render()
        self.owner.setEnabled(False)
        self.status.setText('Wczytywanie wyjątków…')
        month = self.month.monthText()
        self.reader.submit(lambda: exceptions(self.actor_id, month), self._loaded, self._failed, key=month)

    def _loaded(self, rows):
        self.rows = rows
        selected = self.owner.currentData()
        with QSignalBlocker(self.owner):
            self.owner.clear()
            self.owner.addItem('Wszyscy opiekunowie', None)
            for name in sorted({row['owner'] for row in rows}, key=str.casefold):
                self.owner.addItem(name or 'Bez opiekuna', name)
            self.owner.setCurrentIndex(max(0, self.owner.findData(selected)))
        self.owner.setEnabled(True)
        self._render()

    def _failed(self, error):
        self.status.setText('Nie udało się odczytać wyjątków.')
        self.status.setToolTip(str(error))

    def _render(self, *_):
        owner = self.owner.currentData()
        self.visible = [row for row in self.rows if owner is None or row['owner'] == owner]
        self.open_button.setEnabled(False)
        self.table.clearSelection()
        self.table.setRowCount(len(self.visible))
        for index, row in enumerate(self.visible):
            for column, value in enumerate((row['company'], row['owner'] or '—', row['kind'], row['detail'])):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.table.setItem(index, column, item)
        self.status.setToolTip('')
        self.status.setText(f'Sprawy do weryfikacji: {len(self.visible)}' if self.visible else 'Brak wyjątków.')

    def _open_selected(self, *_):
        row = self.table.currentRow()
        if row in range(len(self.visible)):
            selected = self.visible[row]
            month = self.month.monthText()
            self.accept()
            self.open_exception(month, selected)
