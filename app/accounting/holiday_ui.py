"""Annual office worksheet with separate, read-only Płatnik evidence."""
from app.utils.frozen_table import FrozenFirstColumnTable
from datetime import datetime
from zoneinfo import ZoneInfo
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (QWidget,QVBoxLayout,QHBoxLayout,QLabel,QSpinBox,QLineEdit,QComboBox,
    QCheckBox,QPushButton,QAbstractItemView,
    QDialog,QDialogButtonBox,QPlainTextEdit,QMessageBox)
from app.integrations.platnik.holiday_tracking import read_tracking_year,save_field,WorksheetConflict
from app.companies.holiday_eligibility import default_relief_month, ELIGIBILITY_LABELS
from app.companies.company_names import (
    company_display_name, company_partner_label, resolve_report_company_names,
)
from app.remote.state import client
from app.utils.background import TaskRunner,CommandRunner
from app.utils.month_names import MONTHS_PL, display_months

WORKSHEET_COLUMNS = (
    ('moze_skorzystac', 'Może skorzystać ze zwolnienia'),
    ('wyslane_powiadomienie', 'Wysłane powiadomienie'),
    ('zlozone', 'Złożone'),
    ('miesiac', 'Miesiąc zwolnienia'),
    ('decyzja', 'Stan'),
)
from app.utils.table_sorting import SortableItem, apply_header_sort


def _rws_state(row, imported_at):
    labels = {'A': 'Aktualne zwolnienie (RWS)', 'N': 'Nieaktualny wpis RWS'}
    states = [labels.get(code, f'Do sprawdzenia (RWS {code})') for code in row.get('statuses', [])]
    return ' · '.join(states) or ('Brak wpisu RWS' if imported_at else 'Nie odczytano roku')


def _worksheet_state(row, imported_at):
    rca = row.get('rca_holidays', [])
    if not rca:
        return _rws_state(row, imported_at)
    sent = ', '.join(f"{item['code'][:2]} {item['code'][2:]}" for item in rca if item['sent'])
    status = f'Wysłano RCA ({sent})' if sent else 'RCA z kodem wakacyjnym – sprawdź wysyłkę'
    return f'{_rws_state(row, imported_at)} · {status}' if row.get('statuses') else status


class ContributionHolidays(QWidget):
    def __init__(self,actor_id,parent=None):
        super().__init__(parent)
        self.actor_id = actor_id
        self.reader = TaskRunner(self)
        self.writer = CommandRunner(self)
        self.saving = False
        self.displayed_rows = []
        self.payload = {}
        self.company_query = ''
        self.loaded_year = None
        self.loaded_month = None
        layout = QVBoxLayout(self)
        bar = QHBoxLayout()
        bar.addWidget(QLabel('Rok wakacji składkowych:'))
        self.year = QSpinBox()
        self.year.setRange(2024,2100)
        self.year.setValue(datetime.now(ZoneInfo('Europe/Warsaw')).year)
        self.year.valueChanged.connect(self.change_year)
        bar.addWidget(self.year)
        connection = client()
        features = getattr(connection, 'server_features', ())
        features = features if isinstance(features, (set, frozenset, list, tuple)) else ()
        self.has_eligibility = connection is None or 'holiday_worksheet_eligibility' in features
        self.split_partners = connection is None or 'holiday_partner_rows' in features
        month_label = QLabel('Miesiąc oceny:')
        self.eligibility_month = QComboBox()
        self.eligibility_month.addItems(MONTHS_PL)
        self.eligibility_month.setCurrentIndex(int(default_relief_month(self.year.value())[-2:]) - 1)
        self.eligibility_month.currentIndexChanged.connect(self.refresh)
        month_label.setVisible(self.has_eligibility)
        self.eligibility_month.setVisible(self.has_eligibility)
        bar.addWidget(month_label)
        bar.addWidget(self.eligibility_month)
        self.search = QLineEdit()
        self.search.setPlaceholderText('Szukaj firmy, wspólnika, NIP-u lub stanu')
        self.search.textChanged.connect(self.filter_rows)
        bar.addWidget(self.search)
        self.active = QCheckBox('Tylko aktualne zwolnienia')
        self.active.toggled.connect(self.filter_rows)
        bar.addWidget(self.active)
        self.refresh_button = QPushButton('Odśwież zapisany odczyt')
        self.refresh_button.clicked.connect(self.refresh)
        bar.addWidget(self.refresh_button)
        details = QPushButton('Wpisy źródłowe…')
        details.clicked.connect(self.show_sources)
        bar.addWidget(details)
        layout.addLayout(bar)
        self.note = QLabel('Dwuklik w ocenie otwiera warunki dla wybranego miesiąca. Stan pokazuje odpowiedź ZUS zapisaną przez biuro lub dane RWS i RCA.')
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        self.table = FrozenFirstColumnTable(0, 1 + len(WORKSHEET_COLUMNS))
        self.table.setHorizontalHeaderLabels(['Firma / wspólnik', *[label for _, label in WORKSHEET_COLUMNS]])
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.cellDoubleClicked.connect(self.edit_cell)
        layout.addWidget(self.table)

    def showEvent(self,event):
        super().showEvent(event)
        self.refresh()

    def hideEvent(self,event):
        self.reader.invalidate()
        super().hideEvent(event)

    def change_year(self, year):
        self.eligibility_month.blockSignals(True)
        self.eligibility_month.setCurrentIndex(int(default_relief_month(year)[-2:]) - 1)
        self.eligibility_month.blockSignals(False)
        self.refresh()

    def assessment_month(self):
        return f'{self.year.value()}-{self.eligibility_month.currentIndex() + 1:02d}'

    def refresh(self,*_):
        if self.saving:
            return
        year = self.year.value()
        month = self.assessment_month() if self.has_eligibility else None
        if self.loaded_year != year or self.loaded_month != month:
            self.payload = {}
            self.table.setRowCount(0)
        self.status.setText(f'Odczytywanie zapisu za rok {year}…')
        args = (year, month) if self.has_eligibility else (year,)
        self.reader.submit(lambda: self._read_year(args), self.loaded, self.failed)

    def _read_year(self, args):
        options = {'split_partners': True} if self.split_partners else {}
        payload = read_tracking_year(self.actor_id, *args, **options)
        companies = resolve_report_company_names(payload.get('companies', []), self.actor_id)
        return {**payload, 'companies': companies}

    def loaded(self,payload):
        names = {company['id']: company_display_name(company) for company in payload.get('companies', [])}
        self.payload = {**payload}
        for key in ('rows', 'source_rows'):
            self.payload[key] = [
                {**row, 'firma': company_partner_label(names[row['firma_id']], row.get('partner_name'))
                 if row.get('firma_id') in names else row.get('firma')}
                for row in payload.get(key, [])
            ]
        self.loaded_year = self.year.value()
        self.loaded_month = payload.get('eligibility_month')
        self.filter_rows()

    def failed(self,_):
        # Keep previous rows on read/decryption failure, explicitly mark them stale.
        self.status.setText('Nie udało się odczytać zestawienia. Widoczne dane mogą być nieaktualne. Sprawdź bazę i wspólny klucz.')

    def set_company_filter(self,query):
        self.company_query = query.casefold()
        self.filter_rows()

    def _worksheet_value(self, row, field):
        value = row.get(field)
        if field == 'miesiac':
            return display_months(value)
        if value is None and field == 'decyzja':
            return _worksheet_state(row, self.payload.get('imported_at'))
        if value is None and field == 'moze_skorzystac':
            return 'Do sprawdzenia'
        return value

    def filter_rows(self,*_):
        rows = list(self.payload.get('rows',[]))
        query = self.search.text().strip().casefold()
        full_names = {company['id']: company.get('nazwa_pelna') or company.get('nazwa') or ''
                      for company in self.payload.get('companies', [])}
        only_active = self.active.isChecked()

        def matches(row):
            company = f"{row.get('firma', '')} {row.get('nip', '')} {full_names.get(row.get('firma_id'), '')}".casefold()
            values = ' '.join(str(self._worksheet_value(row, field) or '') for field, _ in WORKSHEET_COLUMNS)
            return (self.company_query in company and query in f'{company} {values.casefold()}'
                    and (not only_active or 'A' in row.get('statuses', [])))

        rows = [row for row in rows if matches(row)]
        self.displayed_rows = rows
        self.table.setRowCount(len(rows))
        for index,row in enumerate(rows):
            values = [row.get('firma'), *[self._worksheet_value(row, field) for field, _ in WORKSHEET_COLUMNS]]
            info = f"NIP płatnika: {row.get('nip') or '—'}\n"
            for item in row.get('rca_holidays', []):
                confirmation = 'wysyłka potwierdzona w źródle' if item['sent'] else 'wysyłka do sprawdzenia'
                info += f"RCA {item['code']}: {display_months(item['month'])}, {confirmation}.\n"
            for source in row.get('sources',[]):
                amounts = ', '.join(key.removeprefix('skladka_').upper()+': '+str(source.get(key) or '—')
                                   for key in ('skladka_em','skladka_ren','skladka_wyp','skladka_chor','skladka_fpfs'))
                info += (f"Wpis RWS #{source.get('source_id')}: {source.get('imiona_nazwiska') or 'brak nazwiska'}; "
                         f"miesiąc: {display_months(source.get('miesiac')) or '—'}; status: {source.get('status_zrodlowy') or '—'}; "
                         f"kod ulgi: {source.get('kod_ulgi') or '—'}.\nKwoty RWS (nie dowód zapłaty): {amounts}\n")
                info += '; '.join(source.get('issues',[]))+'\n'
            for column,value in enumerate(values):
                item = SortableItem(str(value) if value not in (None,'') else 'Brak danych')
                if column==0:
                    item.setData(Qt.ItemDataRole.UserRole,row.get('firma_id'))
                    item.setData(Qt.ItemDataRole.UserRole + 1, index)
                detail = info
                if column:
                    field, _ = WORKSHEET_COLUMNS[column-1]
                    metadata = row.get('notes',{}).get(field,{})
                    if field == 'moze_skorzystac' and row.get('eligibility'):
                        for person in row['eligibility']:
                            detail += f"\n{person['name']} — {ELIGIBILITY_LABELS[person['status']]}\n"
                            detail += '\n'.join(person['reasons'])
                        if metadata.get('value') is not None:
                            detail += f"\nWcześniejszy wpis biura: {metadata['value']}"
                    elif metadata.get('value') is not None:
                        detail += f"\nWpis biura: {metadata.get('actor_name','—')}, {metadata.get('updated_at','—')}."
                        item.setBackground(QColor('#e8f3ff'))
                        item.setForeground(QColor('#172b4d'))
                    else:
                        detail += '\nDane źródłowe / brak wpisu biura.'
                    shared_value = (row.get('shared_notes') or {}).get(field, {}).get('value')
                    if shared_value is not None:
                        detail += f'\nWcześniejszy wspólny wpis spółki: {shared_value}'
                item.setToolTip(detail)
                if column==len(values)-1 and row.get('decyzja') is None and row.get('statuses')==['N']:
                    item.setForeground(QColor('#7c7c7c'))
                self.table.setItem(index,column,item)
        apply_header_sort(self.table)
        self.table.resizeColumnsToContents()
        stamp = self.payload.get('imported_at')
        message = f'Rok {self.year.value()}; wierszy: {len(rows)}. Ostatni poprawny odczyt: {stamp or "jeszcze nie wykonano"}.'
        if self.payload.get('scope_nips') is not None:
            message += f" Ostatni odczyt obejmował wybrane firmy ({len(self.payload['scope_nips'])}), pozostałe zachowują poprzednie dane."
        message += f" Wpisy RWS dostępne w szczegółach: {self.payload.get('source_count',0)}."
        if not self.payload.get('configured'):
            message += ' Połączenie Płatnika nie jest włączone w ustawieniach workera.'
        if self.payload.get('status',{}).get('state')=='failed':
            message += ' Ostatnia próba importu nie powiodła się — pokazano poprzedni zapis.'
        if self.payload.get('unassigned'):
            message += f" Wpisy źródłowe bez jednoznacznego przypisania firmy: {self.payload['unassigned']}."
        self.status.setText(message)

    def show_sources(self):
        dialog = QDialog(self)
        dialog.setWindowTitle(f'Płatnik — wpisy RWS ({self.loaded_year or self.year.value()})')
        dialog.resize(1100,550)
        layout = QVBoxLayout(dialog)
        rows = self.payload.get('source_rows',[])
        fields = ('firma','nip','imiona_nazwiska','bazowy_kod_ubezpieczenia','kod_ulgi','rok','miesiac','status_zrodlowy','source_id')
        table = FrozenFirstColumnTable(len(rows),len(fields))
        table.setHorizontalHeaderLabels(['Firma / wspólnik','NIP','Imię i nazwisko','Kod bazowy','Kod ulgi','Rok','Miesiąc','Status RWS','ID RWS'])
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        for index,row in enumerate(rows):
            for column,field in enumerate(fields):
                value = display_months(row.get(field)) if field=='miesiac' else row.get(field)
                item = SortableItem(str(value or '—'))
                item.setToolTip('; '.join(row.get('issues',[])))
                table.setItem(index,column,item)
        table.resizeColumnsToContents()
        layout.addWidget(table)
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(dialog.reject)
        layout.addWidget(close)
        dialog.exec()

    def edit_cell(self,index,column):
        if self.saving or not 1<=column<=len(WORKSHEET_COLUMNS) or not 0<=index<len(self.displayed_rows):
            return
        item = self.table.item(index, 0)
        source_index = item.data(Qt.ItemDataRole.UserRole + 1) if item else None
        if source_index is None:
            return
        row = self.displayed_rows[source_index]
        field, label_text = WORKSHEET_COLUMNS[column-1]
        year = self.loaded_year
        if field == 'moze_skorzystac' and self.loaded_month:
            from app.email.holiday_conditions_dialog import HolidayConditionsDialog
            dialog = HolidayConditionsDialog(self.actor_id, row['firma_id'], self.loaded_month, self,
                                             person_id=row.get('person_id'))
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self.refresh()
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"{label_text} — {row['firma']} ({year})")
        layout = QVBoxLayout(dialog)
        source = row.get('source_values',{}).get(field)
        if field=='miesiac':
            source = display_months(source)
        if field=='decyzja':
            source = _worksheet_state(row, self.payload.get('imported_at'))
        label = QLabel('Płatnik: '+str(source or 'Brak danych'))
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        layout.addWidget(label)
        shared_value = (row.get('shared_notes') or {}).get(field, {}).get('value')
        if shared_value is not None:
            shared = QLabel(f'Wcześniejszy wspólny wpis spółki: {shared_value}')
            shared.setTextFormat(Qt.TextFormat.PlainText)
            shared.setWordWrap(True)
            layout.addWidget(shared)
        value = display_months(row.get(field)) if field=='miesiac' else row.get(field)
        edit = QPlainTextEdit(str(value or ''))
        layout.addWidget(edit)
        reset = QCheckBox('Przywróć dane źródłowe / usuń wpis biura')
        reset.toggled.connect(lambda checked: edit.setEnabled(not checked))
        layout.addWidget(reset)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save|QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec()!=QDialog.DialogCode.Accepted:
            return
        value = None if reset.isChecked() else edit.toPlainText()
        if value is not None and len(value)>2000:
            QMessageBox.warning(self,'Zestawienie','Maksymalnie 2000 znaków w komórce.')
            return
        revision = row.get('notes',{}).get(field,{}).get('revision',0)
        company_id = row['firma_id']
        self.reader.invalidate()
        self.set_saving(True)
        try:
            options = {'person_id': row['person_id']} if row.get('person_id') else {}
            self.writer.submit(lambda: save_field(self.actor_id,year,company_id,field,value,revision,**options),
                               self.saved,self.save_failed)
        except Exception as error:
            self.save_failed(error)

    def set_saving(self,saving):
        self.saving = saving
        for widget in (self.table,self.year,self.eligibility_month,self.refresh_button,self.search,self.active):
            widget.setEnabled(not saving)
        if saving:
            self.status.setText('Zapisywanie wpisu biura…')

    def saved(self,_):
        self.set_saving(False)
        self.refresh()

    def save_failed(self,error):
        self.set_saving(False)
        message = str(error) if isinstance(error,(WorksheetConflict,PermissionError)) else 'Nie zapisano zmiany. Sprawdź połączenie i wspólny klucz; ponów edycję.'
        QMessageBox.warning(self,'Zestawienie',message)
        self.refresh()
