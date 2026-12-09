"""Recorded, person-specific facts used by the ZUS holiday mailing filter."""
from decimal import Decimal

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (QComboBox,QDialog,QDialogButtonBox,QFormLayout,QHBoxLayout,QLabel,QLineEdit,
                            QMessageBox,QPushButton,QSpinBox,QVBoxLayout)
from app.companies.holiday_eligibility import (
    CONDITIONS, EligibilityConflict, read_conditions, read_income_evidence, save_conditions,
)
from app.remote.state import client
from app.utils.background import TaskRunner,CommandRunner
from app.utils.month_names import MONTHS_PL


def month_label(month):
    year,number = month.split('-')
    return f'{MONTHS_PL[int(number)-1]} {year}'


class HolidayConditionsDialog(QDialog):
    def __init__(self,actor_id,company_id,month,parent=None,*,person_id=None):
        super().__init__(parent)
        self.actor_id,self.company_id,self.month = actor_id,company_id,month
        self.person_id = person_id
        self.reader,self.writer = TaskRunner(self),CommandRunner(self)
        self.people = []
        self.saving = False
        self.income_payload = None
        self.income_lookup = False
        self.income_busy = False
        self.setWindowTitle('Warunki wakacji ZUS — '+month_label(month))
        self.resize(780,650)
        layout = QVBoxLayout(self)
        self.status = QLabel('Odczytywanie warunków…')
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        form = QFormLayout()
        self.person = QComboBox()
        self.person.currentIndexChanged.connect(self.select_person)
        self.person.currentIndexChanged.connect(self._show_income)
        form.addRow('Osoba / indywidualny płatnik:',self.person)
        self.code = QLineEdit()
        self.code.setPlaceholderText('Np. 05 10 00 — kod bazowy, nie kod ulgi')
        form.addRow('Bazowy kod ubezpieczenia:',self.code)
        self.count = QSpinBox()
        self.count.setRange(-1,1000000)
        self.count.setSpecialValueText('Brak danych')
        self.count.setValue(-1)
        self.count.setToolTip('Unikalne osoby zgłoszone choć przez dzień w całym miesiącu odniesienia, wliczając przedsiębiorcę. '
                              'Dla wspólnika SC tylko jego indywidualne konto płatnika, bez pracowników spółki.')
        form.addRow('Liczba ubezpieczonych:',self.count)
        self.answers = {}
        for name,label in CONDITIONS.items():
            widget = QComboBox()
            for text,value in (('Brak danych',None),('Tak',True),('Nie',False)):
                widget.addItem(text,value)
            self.answers[name] = widget
            if name == 'income':
                income_row = QHBoxLayout()
                income_row.addWidget(widget, 1)
                self.income_button = QPushButton('Pobierz przychody z Enovy')
                self.income_button.setEnabled(False)
                self.income_button.clicked.connect(self._read_income)
                income_row.addWidget(self.income_button)
                form.addRow(label+':', income_row)
                self.income_note = QLabel()
                self.income_note.setWordWrap(True)
                self.income_note.setTextFormat(Qt.TextFormat.PlainText)
                self.income_note.hide()
                form.addRow('', self.income_note)
            else:
                form.addRow(label+':',widget)
        layout.addLayout(form)
        self.evidence = QLabel()
        self.evidence.setWordWrap(True)
        self.evidence.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.evidence)
        self.period = QLabel()
        self.period.setWordWrap(True)
        self.period.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.period)
        note = QLabel('Kod nie potwierdza wszystkich warunków. Przychód: brak przychodów w obu właściwych latach lub limit '
                      '2 mln EUR spełniony w co najmniej jednym. Limit de minimis musi wystarczyć na składki. '
                      'Niewykorzystanie potwierdź dla osoby za rok ulgi; brak RWS w Płatniku sam tego nie dowodzi. '
                      'Ubezpieczenia E/R/W — choć jeden dzień w miesiącu odniesienia, także dobrowolne. '
                      'Zawieszenie w miesiącu wniosku samo nie wyklucza ulgi. Potwierdź prowadzenie działalności w miesiącu zwolnienia.')
        note.setWordWrap(True)
        layout.addWidget(note)
        source = QLabel('<a href="https://www.zus.pl/-/zwolnienie-z-op%C5%82acania-sk%C5%82adek-zus-wakacje-sk%C5%82adkowe">Zasady wakacji składkowych — ZUS</a>')
        source.setOpenExternalLinks(True)
        layout.addWidget(source)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save|QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.save)
        self.buttons.rejected.connect(self.reject)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)
        layout.addWidget(self.buttons)
        self.reader.submit(lambda:read_conditions(actor_id,company_id,month),self.loaded,self.failed)

    def loaded(self,payload):
        self.people = [person for person in payload['people']
                       if self.person_id is None or person['id'] == self.person_id]
        self.person.blockSignals(True)
        self.person.clear()
        for person in self.people:
            self.person.addItem(person['name']+' — NIP '+(person['payer_nip'] or 'brak'),person['id'])
        self.person.blockSignals(False)
        period = payload['context']
        connection = client()
        if connection is not None and 'holiday_income_evidence' not in connection.server_features:
            self.income_button.setToolTip('Zaktualizuj usługę Biuro na serwerze, aby odczytać przychody Enovy.')
        else:
            self.income_lookup = period.get('income_lookup', False)
            if not self.income_lookup:
                self.income_button.setToolTip('Odczyt kwot z PIT wymaga dostępu do danych finansowych.')
        years = ' i '.join(map(str,period['income_years']))
        self.period.setText(f"Miesiąc ulgi: {month_label(self.month)}. Wniosek: {month_label(period['application_month'])}. "
                            f"Liczbę osób i E/R/W sprawdź za {month_label(period['reference_month'])}. "
                            f"Przychody: {years}; brak zakazanej współpracy z byłym pracodawcą: "
                            f"rok {int(period['application_month'][:4])-1} i rok wniosku do dnia jego złożenia.")
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(bool(self.people))
        self.select_person()

    def select_person(self,*_):
        person = next((p for p in self.people if p['id']==self.person.currentData()),None)
        self.income_button.setEnabled(bool(self.income_lookup and not self.saving and not self.income_busy
                                           and person and person['payer_nip'] and not person.get('entity_excluded')))
        if not person:
            self.status.setText('Wspólnik nie należy już do tej spółki.' if self.person_id else
                                'Brak osób. Uzupełnij wspólników spółki cywilnej w kartotece firmy.')
            self.evidence.hide()
            return
        values = person['values']
        self.code.setText(values.get('insurance_code') or person.get('suggested_code') or '')
        self.count.setValue(values.get('insured_count') if values.get('insured_count') is not None else -1)
        for name,widget in self.answers.items():
            index = next((i for i in range(widget.count()) if widget.itemData(i) is values.get(name)),0)
            widget.setCurrentIndex(index)
        evidence = person.get('platnik_evidence', {})
        hints = []
        if codes := person.get('reference_codes'):
            hints.append('Tytuły w rejestrze Płatnika za miesiąc odniesienia: ' + ', '.join(codes) + '.')
        if type(count := evidence.get('dra_insured_count')) is int:
            hints.append(f'Potwierdzona DRA wykazuje {count} ubezpieczonych. Zweryfikuj liczbę za cały miesiąc odniesienia.')
        if evidence.get('owner_social_reported') is True:
            hints.append('Potwierdzony imienny RCA wykazuje składki emerytalne, rentowe i wypadkowe.')
        if not evidence and (values.get('insured_count') is None or values.get('social') is None):
            hints.append('W zestawieniu Wakacje składkowe użyj „Pobierz z Płatnika”, aby odczytać DRA i RCA za miesiąc odniesienia.')
        self.evidence.setText(' '.join(hints))
        self.evidence.setVisible(bool(hints))
        self.status.setText('; '.join(person['reasons']) +
                            (f"\nWeryfikacja: pracownik #{values['actor_id']}, {values.get('updated_at','')}" if values.get('actor_id') else ''))

    def _read_income(self):
        self.income_busy = True
        self.income_button.setEnabled(False)
        self.income_note.setText('Odczytuję roczne przychody z Enovy…')
        self.income_note.show()
        actor_id, company_id, month = self.actor_id, self.company_id, self.month

        def finished(payload):
            self.income_busy = False
            self.income_payload = payload
            self.income_button.setEnabled(self.income_lookup and not self.saving)
            self._show_income()

        def failed(error):
            self.income_busy = False
            self.income_button.setEnabled(self.income_lookup and not self.saving)
            message = str(error) if isinstance(error, (ValueError, PermissionError)) else 'Nie udało się odczytać przychodów z Enovy.'
            self.income_note.setText(message)

        self.reader.submit(lambda: read_income_evidence(actor_id, company_id, month), finished, failed)

    def _show_income(self):
        if self.income_payload is None or self.income_busy:
            return
        evidence = self.income_payload['people'].get(self.person.currentData(), {})
        years = evidence.get('years', {})
        lines = []
        for year in self.income_payload['years']:
            reports = years.get(str(year), {})
            amounts = []
            for form, entry in sorted(reports.items()):
                if entry['amount'] is None:
                    amounts.append(f'{form} — do weryfikacji')
                else:
                    amount = f"{Decimal(entry['amount']):,.2f}".replace(',', ' ').replace('.', ',')
                    qualifiers = []
                    if entry.get('accounting_evidence'):
                        qualifiers.append('zweryfikuj zakres działalności')
                    elif not entry['complete']:
                        qualifiers.append('kwota do weryfikacji')
                    if entry.get('filing_evidence') is False:
                        qualifiers.append('zapis Enovy, wysyłka poza odczytem')
                    label = f"{form} {amount} zł"
                    amounts.append(f"{label} ({'; '.join(qualifiers)})" if qualifiers else label)
            lines.append(f'{year} · ' + (', '.join(amounts) or 'brak zapisanej kwoty przychodu w Enovie'))
        limit = self.income_payload['limit']
        rate_date = self.income_payload['rate_date']
        if limit is not None:
            amount = f"{Decimal(limit):,.2f}".replace(',', ' ').replace('.', ',')
            lines.append(f'Limit {amount} zł według kursu NBP z {rate_date}.')
        else:
            lines.append(f'Brak kursu NBP z {rate_date}.')
        suggestion = evidence.get('suggestion')
        if type(suggestion) is bool:
            widget = self.answers['income']
            if widget.currentData() is None and not self.saving:
                widget.setCurrentIndex(widget.findData(suggestion))
            lines.append('Sprawdź, czy zeznania obejmują całą działalność. Zachowaj sprawdzony warunek.')
        else:
            lines.append('Sprawdź kompletność kwot i uzupełnij warunek ręcznie.')
        self.income_note.setText('\n'.join(lines))
        self.income_note.show()

    def save(self):
        if self.saving or not self.people:
            return
        person = next(p for p in self.people if p['id']==self.person.currentData())
        values = {name:widget.currentData() for name,widget in self.answers.items()}
        values.update({'insurance_code':self.code.text(),'insured_count':None if self.count.value()<0 else self.count.value()})
        self.saving = True
        self.income_button.setEnabled(False)
        self.buttons.setEnabled(False)
        for control in (self.person,self.code,self.count,*self.answers.values()):
            control.setEnabled(False)
        self.writer.submit(lambda:save_conditions(self.actor_id,self.company_id,self.month,person['id'],values,person['revision']),
                           lambda _:self.accept(),self.failed)

    def failed(self,error):
        self.saving = False
        self.income_button.setEnabled(self.income_lookup and not self.income_busy and bool(self.people))
        self.buttons.setEnabled(True)
        for control in (self.person,self.code,self.count,*self.answers.values()):
            control.setEnabled(True)
        message = str(error) if isinstance(error,(ValueError,PermissionError,EligibilityConflict)) else 'Nie udało się odczytać lub zapisać warunków.'
        self.status.setText(message)
        QMessageBox.warning(self,'Wakacje ZUS',message)

    def reject(self):
        if not self.saving:
            self.reader.invalidate()
            super().reject()
