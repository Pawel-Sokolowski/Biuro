"""Tables, editing and Excel rows for the financial modes of Raporty."""
from datetime import date

from PyQt6.QtCore import QDate, QSignalBlocker, Qt
from PyQt6.QtWidgets import (
    QAbstractItemView, QDateEdit, QDialog, QDialogButtonBox, QLabel,
    QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from app.reports.financial_reports import AGING_BUCKETS, save_promised_payment_date
from app.reports.import_parse import SEKCJA_LABELS
from app.utils.background import CommandRunner
from app.utils.table_sorting import SortableItem, apply_header_sort

RECEIVABLES_MODE = 'Należności'
PRICING_MODE = 'Przegląd cen klientów'
FINANCIAL_MODES = (RECEIVABLES_MODE, PRICING_MODE)
RECEIVABLE_HEADERS = ['Klient', 'Do zapłaty (PLN)', *(label for _, label in AGING_BUCKETS), 'Ostatnie przypomnienie']
INVOICE_HEADERS = ['Nr faktury', 'Do zapłaty (PLN)', 'Termin płatności', 'Obiecana wpłata',
                   'Ostatnie przypomnienie', 'Przedział']
PRICING_HEADERS = ['Klient', 'Dział', 'Czas pracy', 'W tym dodatkowy', 'Stała cena netto (PLN)',
                   'Sprzedaż netto (PLN)', 'Ujęty koszt pracy (PLN)', 'Dokumenty', 'Mies. z liczbą dok.',
                   'Limit mies.', 'Powód przeglądu']
BUCKET_LABELS = dict(AGING_BUCKETS)


def _receivable_values(row):
    return [row['buyer'], row['total'], *(row['balances'][key] for key, _ in AGING_BUCKETS), row['last_reminder']]


def _invoice_values(invoice):
    return [invoice['number'], invoice['balance'], invoice['due'], invoice['promised_payment_date'],
            invoice['last_reminder'], BUCKET_LABELS[invoice['bucket']]]


def _pricing_values(row, format_hours):
    return [row['buyer'], SEKCJA_LABELS[row['section']], format_hours(row['seconds']),
            format_hours(row['extra_seconds']), row['fixed_fee'], row['revenue'], row['cost'],
            row['document_count'], row['document_months'] if row['document_count'] is not None else None,
            row['limit'], ', '.join(row['reasons'])]


def _fill_table(table, rows):
    with QSignalBlocker(table):
        table.setSortingEnabled(False)
        table.clearContents()
        table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            for column, value in enumerate(row):
                cell = SortableItem(str(value) if value is not None else '—')
                if column == 0:
                    cell.setData(Qt.ItemDataRole.UserRole, index)
                table.setItem(index, column, cell)
        apply_header_sort(table)


def financial_export(result, mode, format_hours):
    if mode == PRICING_MODE:
        period = f"{result['months'][0]} – {result['months'][-1]}"
        values = (_pricing_values(row, format_hours) for row in result['rows'])
        rows = ([buyer, period, *rest] for buyer, *rest in values)
        return [PRICING_HEADERS[0], 'Okres', *PRICING_HEADERS[1:]], rows, ()
    clients = result['clients']
    totals = {'buyer': 'Razem', 'total': result['total'], 'balances': result['totals'], 'last_reminder': None}
    rows = ([*_receivable_values(row), result['date'], result['statement_date']] for row in [totals, *clients])
    details = ([client['buyer'], *_invoice_values(invoice)] for client in clients for invoice in client['invoices'])
    return ([*RECEIVABLE_HEADERS, 'Stan na dzień', 'Ostatni import wyciągu'], _excel_dates(rows),
            (('Faktury', ['Klient', *INVOICE_HEADERS], _excel_dates(details)),))


def _excel_dates(rows):
    for row in rows:
        yield [value.isoformat() if isinstance(value, date) else value for value in row]


class FinancialReportView(QWidget):
    def __init__(self, make_table, actor_id, refreshed, format_hours):
        super().__init__()
        self._actor_id = actor_id
        self._refresh = refreshed
        self._format_hours = format_hours
        self._save_jobs = CommandRunner(self)
        self._saving = False
        self._clients = []
        self._invoices = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.receivables = make_table(RECEIVABLE_HEADERS, stretch_last=False)
        self.receivables.setMinimumHeight(155)
        self.invoice_label = QLabel('Faktury wybranego klienta')
        self.invoice_label.setTextFormat(Qt.TextFormat.PlainText)
        self.invoices = make_table(INVOICE_HEADERS)
        self.invoices.setMinimumHeight(155)
        self.edit = QPushButton('Ustaw datę obiecanej wpłaty…')
        self.edit.setEnabled(False)
        self.edit.clicked.connect(self._edit_promise)
        for table in (self.receivables, self.invoices):
            table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
            table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.receivables.itemSelectionChanged.connect(self._show_invoices)
        self.invoices.itemSelectionChanged.connect(self._update_edit)
        self.prices = make_table(PRICING_HEADERS)
        self.prices.setMinimumHeight(210)
        for widget in (self.receivables, self.invoice_label, self.invoices, self.edit, self.prices):
            layout.addWidget(widget)

    def set_mode(self, mode):
        self.hide()
        for widget in (self.receivables, self.invoice_label, self.invoices, self.edit):
            widget.setVisible(mode == RECEIVABLES_MODE)
        self.prices.setVisible(mode == PRICING_MODE)

    def render(self, mode, result):
        self.set_mode(mode)
        if mode == RECEIVABLES_MODE:
            self._clients = result['clients']
            _fill_table(self.receivables, [_receivable_values(row) for row in self._clients])
            if self._clients:
                self.receivables.selectRow(0)
            self._show_invoices()
            statement_date = result['statement_date'] or 'brak danych'
            status = (f"Stan na {result['date']} · Klienci: {len(self._clients)} · "
                      f"Do zapłaty: {result['total']:.2f} zł · Ostatni import wyciągu: {statement_date}")
        else:
            rows = result['rows']
            _fill_table(self.prices, [_pricing_values(row, self._format_hours) for row in rows])
            status = (f"{result['months'][0]} – {result['months'][-1]} · Do przeglądu: {len(rows)} "
                      "(klient i dział)")
            if result['foreign_currency_clients']:
                status += f" · Sprzedaż w walucie obcej: {result['foreign_currency_clients']} firm bez porównania cen"
        self.show()
        return status

    @staticmethod
    def _selected_index(table):
        selected = table.selectionModel().selectedRows(0)
        return selected[0].data(Qt.ItemDataRole.UserRole) if selected else None

    def _show_invoices(self):
        index = self._selected_index(self.receivables)
        self._invoices = self._clients[index]['invoices'] if index is not None else []
        self.invoice_label.setText(
            f"Faktury · {self._clients[index]['buyer']}" if index is not None else 'Faktury wybranego klienta')
        _fill_table(self.invoices, [_invoice_values(invoice) for invoice in self._invoices])
        self._update_edit()

    def _update_edit(self):
        self.edit.setEnabled(not self._saving and self._selected_index(self.invoices) is not None)

    def _edit_promise(self):
        index = self._selected_index(self.invoices)
        if index is None or self._saving:
            return
        invoice = self._invoices[index]
        old = invoice['promised_payment_date']
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Obiecana wpłata · {invoice['number']}")
        layout = QVBoxLayout(dialog)
        field = QDateEdit(QDate(old.year, old.month, old.day) if old else QDate.currentDate())
        field.setDisplayFormat('yyyy-MM-dd')
        field.setCalendarPopup(True)
        layout.addWidget(field)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        clear = box.addButton('Usuń datę', QDialogButtonBox.ButtonRole.ActionRole)
        clear.setEnabled(old is not None)
        clear.clicked.connect(lambda: dialog.done(2))
        box.accepted.connect(dialog.accept)
        box.rejected.connect(dialog.reject)
        layout.addWidget(box)
        decision = dialog.exec()
        if decision == QDialog.DialogCode.Rejected:
            return
        new = None if decision == 2 else field.date().toPyDate()
        if new == old:
            return
        self._saving = True
        self._update_edit()

        def finished(_):
            self._saving = False
            self._update_edit()
            self._refresh()

        def failed(exc):
            self._saving = False
            self._update_edit()
            QMessageBox.warning(self, 'Obiecana wpłata', str(exc))

        self._save_jobs.submit(
            lambda: save_promised_payment_date(invoice['id'], old, new, self._actor_id), finished, failed)
