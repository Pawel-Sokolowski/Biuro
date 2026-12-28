"""e-ZLA source reports and confirmations returned by the Enova importer."""
from app.utils.frozen_table import FrozenFirstColumnTable
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
                            QFileDialog, QAbstractItemView)
from app.utils.table_sorting import SortableItem, apply_header_sort
from app.utils.background import TaskRunner
from app.integrations.ezla.preview import preview_reports
from app.integrations.ezla.report import MAX_DOCUMENTS
from app.utils.months import month_bounds
from app.integrations.enova.accounting import decoded
from app.integrations.ezla.service import ServiceError
from app.companies.company_names import short_company_display_name


class EzlaPreviewPanel(QWidget):
    def __init__(self, actor_id, parent=None):
        super().__init__(parent)
        self.actor_id = actor_id
        self.runner = TaskRunner(self)
        self.companies, self.reports, self.remote_reports = {}, {}, {}
        self.remote_errors = []
        self.period, self.only_attention, self.errors = None, False, []
        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        self.open_button = QPushButton('Wczytaj raporty e-ZLA XML z ZUS')
        self.open_button.clicked.connect(self.open_report)
        controls.addWidget(self.open_button)
        clear_button = QPushButton('Wyczyść wczytane raporty')
        clear_button.clicked.connect(self.clear)
        controls.addWidget(clear_button)
        layout.addLayout(controls)
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.table = FrozenFirstColumnTable(0, 10)
        self.table.setHorizontalHeaderLabels(['Firma', 'Pracownik z XML', 'Identyfikator (ukryty)',
            'Dokument', 'Status ZUS', 'Data wystawienia', 'Od', 'Do', 'Import w enova', 'Uwagi'])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        layout.addWidget(self.table)
        note = QLabel('Zestawienie raportów pobranych przez worker ZUS oraz lokalnie wczytanych XML. '
                      'Biuro szyfruje raporty z ZUS w bazie. Lokalne pliki XML służą tylko do podglądu. '
                      'Import uruchamiasz ręcznie na liście pracowników w Enovie przez '
                      'Czynności → Biuro → e-ZLA — pobierz i sprawdź. '
                      'Dodatek wysyła potwierdzenia po imporcie z wyłączoną opcją „Tylko podgląd”. '
                      'Anulowania i korekty wymagają odrębnej obsługi.')
        note.setWordWrap(True)
        layout.addWidget(note)
        self.clear()

    def set_companies(self, rows, period, only_attention=False):
        self.companies = {row['id']: row for row in rows}
        self.period, self.only_attention = period, only_attention
        self._render()

    def set_remote(self, batch):
        remote = {}
        for result in batch['reports']:
            remote.setdefault(result['company']['id'], []).append(result)
        self.remote_reports, self.remote_errors = remote, batch.get('errors', [])

    def clear(self):
        self.runner.invalidate()
        self.reports, self.errors = {}, []
        self._render()

    def open_report(self):
        paths, _ = QFileDialog.getOpenFileNames(self, 'Raporty e-ZLA z ZUS', '', 'Raport XML (*.xml)')
        if not paths:
            return
        self.summary.setText('Odczytywanie raportów e-ZLA…')
        self.runner.submit(lambda: preview_reports(self.actor_id, paths), self.render_batch, self.failed)

    def failed(self, error):
        message = str(error) if isinstance(error, (ValueError, PermissionError)) else 'Nie udało się odczytać raportów e-ZLA.'
        self.summary.setText(message)

    def render(self, result):
        self.render_batch({'reports': [result], 'errors': []})

    def render_batch(self, batch):
        # Build the next state first: a rejected batch leaves the previous preview intact.
        next_reports = {company_id: dict(reports) for company_id, reports in self.reports.items()}
        for result in batch['reports']:
            report, company = result['report'], result['company']
            key = (report.generated_at, tuple((item.employee_name, item.employee_id, item.identifier_type,
                item.series, item.number, item.status, item.issued_at, item.start, item.end, tuple(item.issues))
                for item in report.certificates))
            next_reports.setdefault(company['id'], {})[key] = result
        if sum(len(result['report'].certificates) for reports in next_reports.values()
               for result in reports.values()) > MAX_DOCUMENTS:
            self.failed(ValueError('Zbyt wiele dokumentów w podglądzie. Wyczyść raporty przed wczytaniem kolejnych.'))
            return
        self.reports, self.errors = next_reports, batch.get('errors', [])
        self._render()

    def _render(self):
        records = []
        loaded = 0
        for company_id, company in sorted(
                self.companies.items(), key=lambda entry: short_company_display_name(entry[1]).casefold()):
            reports = list(self.remote_reports.get(company_id, [])) + list(self.reports.get(company_id, {}).values())
            sync = decoded(company.get('ezla_sync'))
            failed = sync.get('state') == 'failed'
            failure = str(ServiceError(sync.get('error_code'), http_status=sync.get('http_status'))) if failed else ''
            if not reports:
                status = 'Błąd pobierania ZUS' if failed else ('Brak raportów dla miesiąca' if sync.get('last_success') else 'Nie wczytano raportu XML')
                review = failure or ('Brak dokumentów w pobranych raportach; nie potwierdza kompletności ZUS' if sync.get('last_success') else 'Brak danych z ZUS')
                info = 'Ostatnie poprawne sprawdzenie: ' + str(sync.get('last_success') or '—')
                records.append((company, None, status, '—', review, info))
                continue
            loaded += 1
            report_notes = '; '.join(dict.fromkeys(note for result in reports for note in result['report'].issues))
            seen, visible = set(), []
            for result in sorted(reports, key=lambda report: (report['report'].generated_at,
                                                             report.get('fetched_at', '')), reverse=True):
                receipts = result.get('import_receipts', {})
                for index, certificate in enumerate(result['report'].certificates):
                    key = (certificate.employee_name, certificate.employee_id, certificate.identifier_type,
                           certificate.series, certificate.number, certificate.status, certificate.issued_at,
                           certificate.start, certificate.end, tuple(certificate.issues))
                    if key in seen:
                        continue
                    seen.add(key)
                    if self.period and not certificate.issues:
                        start, end = month_bounds(self.period)
                        if certificate.end < start or certificate.start >= end:
                            continue
                    visible.append((certificate, result, receipts.get(str(index), {})))
            if not visible:
                if not self.only_attention or report_notes:
                    stamp = max(result['report'].generated_at for result in reports)
                    records.append((company, None, 'Raport wymaga sprawdzenia' if report_notes else 'Brak pozycji w raporcie dla miesiąca',
                                    '—', report_notes or 'Nie oznacza potwierdzenia kompletności danych ZUS', f'Ostatni wczytany raport: {stamp}'))
                continue
            for certificate, result, receipt in visible:
                imported = receipt.get('state') == 'imported'
                attention = not imported or failed or certificate.issues or certificate.status != 'Wystawione' or report_notes
                if self.only_attention and not attention:
                    continue
                import_status = {'imported': 'Zaimportowano', 'review': 'Do sprawdzenia'}.get(receipt.get('state'), 'Brak potwierdzenia')
                database = result.get('database') or 'Dodatek wybiera bazę po NIP firmy'
                info = f"NIP {result['report'].nip} · Baza Enovy {database} · Raport {result['report'].generated_at}"
                if receipt.get('checked_at'):
                    info += f" · Status importu zapisano {receipt['checked_at']}"
                source_review = certificate.review if certificate.issues or certificate.status != 'Wystawione' else ''
                review = ' · '.join(filter(None, (source_review, report_notes, failure)))
                records.append((company, certificate, '', import_status, review or '—', info))
        self.table.setRowCount(len(records))
        for row, (company, certificate, status, import_status, review, info) in enumerate(records):
            company_name = short_company_display_name(company)
            if certificate:
                values = [company_name, certificate.employee_name,
                          certificate.identifier_type + ': ' + certificate.masked_identifier,
                          certificate.series + ' ' + certificate.number, certificate.status,
                          certificate.issued_at, certificate.start, certificate.end, import_status, review]
            else:
                values = [company_name, '—', '—', '—', status, '—', '—', '—', import_status, review]
            for column, value in enumerate(values):
                item = SortableItem(str(value))
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                item.setToolTip(info)
                if column==0:
                    item.setData(Qt.ItemDataRole.UserRole,company['id'])
                if ((column in (4, 9) and (not certificate or certificate.issues or certificate.status != 'Wystawione'))
                        or (column == 8 and certificate and import_status != 'Zaimportowano')):
                    item.setBackground(QColor('#fef3c7'))
                    item.setForeground(QColor('#92400e'))
                self.table.setItem(row, column, item)
        apply_header_sort(self.table)
        self.table.resizeColumnsToContents()
        message = (f'Firmy: {len(self.companies)}; z wczytanym raportem: {loaded}; bez raportu: {len(self.companies) - loaded}. '
                   'Wynik importu pochodzi z potwierdzenia dodatku enova.')
        errors = self.remote_errors + self.errors
        if errors:
            message += '\n' + '\n'.join(errors)
        self.summary.setText(message)
