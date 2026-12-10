"""Recurring filing selection beside the company's annual checklist."""
from datetime import date
from PyQt6.QtCore import QDate
from PyQt6.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QDateEdit, QComboBox, QCheckBox, QScrollArea
from app.companies.cennik_keys import company_accounting_type
from app.companies.checking_obligations import (MONTHLY_FORMS, VAT_PERIODS, default_forms, load,
                                                profile, save)
from app.integrations.enova.document_types import DEFAULT_SYMBOLS, KNOWN_SYMBOLS, SYMBOL_LABELS, SYMBOL_MODE, legacy_group, selection


class MonthlySetup(QWidget):
    def __init__(self, company_id, parent=None, company=None, *, defer_load=False):
        super().__init__(parent)
        self.company = company or {}
        self.saved = {} if defer_load else load(company_id)
        self.edits = {}
        self.loading = True
        box = QVBoxLayout(self)
        row = QHBoxLayout()
        row.addWidget(QLabel('Obowiązuje od miesiąca:'))
        self.month = QDateEdit(QDate(date.today().year, date.today().month, 1))
        self.month.setDisplayFormat('yyyy-MM')
        self.month.setCalendarPopup(True)
        row.addWidget(self.month)
        row.addWidget(QLabel('Rozliczenie VAT:'))
        self.vat = QComboBox()
        for key, label in VAT_PERIODS:
            self.vat.addItem(label, key)
        row.addWidget(self.vat)
        box.addLayout(row)
        self.checks, self.cadences = {}, {}
        grid = QGridLayout()
        for index, (key, label) in enumerate(MONTHLY_FORMS):
            check = QCheckBox(label)
            self.checks[key] = check
            grid.addWidget(check, index // 2, (index % 2) * 2)
            if key in ('PIT', 'CIT'):
                cadence = QComboBox()
                cadence.addItem('Miesięcznie', 'monthly')
                cadence.addItem('Kwartalnie', 'quarterly')
                self.cadences[key] = cadence
                grid.addWidget(cadence, index // 2, (index % 2) * 2 + 1)
                cadence.currentIndexChanged.connect(self.changed)
            check.toggled.connect(self.changed)
        box.addLayout(grid)
        # Rodzaje dokumentów z Enovy wliczane do liczby dokumentów za miesiąc.
        types_box = QWidget()
        types_layout = QVBoxLayout(types_box)
        types_layout.addWidget(QLabel('Dokumenty z Enovy wliczane do liczby dokumentów za miesiąc:'))
        self.type_checks = {}
        self.types_all = QCheckBox('Wszystkie rodzaje (domyślnie)')
        self.types_all.setToolTip('Odznaczenie pozwala wybrać tylko wybrane rodzaje. Ustawienie działa od wybranego miesiąca.')
        self.types_all.toggled.connect(self._types_all_changed)
        types_layout.addWidget(self.types_all)
        types_list = QWidget()
        self.types_grid = QGridLayout(types_list)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(types_list)
        scroll.setMinimumHeight(180)
        types_layout.addWidget(scroll)
        box.addWidget(types_box)
        note = QLabel('Zaznacz raporty dotyczące firmy. Tylko DRA: zaznacz DRA, odznacz RCA/RSA/RPA/RZA. '
                      'Ustawienia obowiązują od wybranego miesiąca do kolejnej zmiany. '
                      'Przy VAT kwartalnym ewidencja JPK pozostaje miesięczna, część deklaracyjna jest kwartalna. '
                      'Zgłoszenia ZUA/ZZA/ZWUA/ZIUA/ZCNA są zdarzeniami, nie obowiązkiem tworzenia dokumentu co miesiąc. '
                      'Firma bez VAT nie pojawi się w JPK VAT. Ustawienia nie usuwają pobranych dokumentów.')
        note.setWordWrap(True)
        box.addWidget(note)
        self.import_note = QLabel()
        self.import_note.setWordWrap(True)
        box.addWidget(self.import_note)
        self.vat.currentIndexChanged.connect(self.changed)
        self.month.dateChanged.connect(self.show_month)
        self.show_month()

    def period(self):
        return self.month.date().toString('yyyy-MM')

    def set_accounting_form(self, form):
        self.company['forma_opodatkowania'] = form
        self.show_month()

    def show_month(self, *_):
        self.loading = True
        settings = {**self.saved, 'periods': {**self.saved.get('periods', {}), **self.edits}}
        value = profile(settings, self.period())
        imported = value.get('_imported',{})
        detected = ', '.join(dict(MONTHLY_FORMS).get(key,key) for key in imported.get('forms',{}))
        if detected:
            self.import_note.setText('Wykryto w imporcie: '+detected+'. Brak dokumentu nie wyłącza pozostałych obowiązków; ręczne ustawienia mają pierwszeństwo.')
        elif value.get('_configured') or value.get('_imported'):
            self.import_note.setText('Brak wykrytych deklaracji za wybrany miesiąc.')
        else:
            self.import_note.setText('Firma nie ma jeszcze ustawień — poniżej zakres domyślny z danych rejestrowych '
                                     '(status VAT, forma opodatkowania). Zaznacz i zapisz, aby go potwierdzić.')
        self.vat.setCurrentIndex(max(0, self.vat.findData(value['vat_period'])))
        fallback = value['forms'] if (value.get('_configured') or value.get('_imported')) else {
            **default_forms(self.company)['forms'], **value['forms']}
        for key, check in self.checks.items():
            cadence = fallback.get(key, 'none')
            check.setChecked(cadence != 'none')
            if key in self.cadences:
                self.cadences[key].setCurrentIndex(max(0, self.cadences[key].findData(cadence)))
        chosen, exact = selection(settings, self.period())
        kind = company_accounting_type(self.company)
        self.default_types = DEFAULT_SYMBOLS.get(kind)
        self._add_type_options(settings, legacy_selection=chosen is not None and not exact)
        using_default = chosen is None
        ledger = {'KPIR': 'KPiR', 'KH': 'KH'}.get(kind)
        self.types_all.setText(f'Domyślne rodzaje dla {ledger}' if ledger else 'Wszystkie rodzaje (domyślnie)')
        self.types_all.setChecked(using_default)
        for key, check in self.type_checks.items():
            check.setChecked((self.default_types is None or key in self.default_types) if using_default
                             else (key if exact else legacy_group(key)) in chosen)
            check.setEnabled(not using_default)
        self.loading = False

    def _add_type_options(self, settings, *, legacy_selection):
        saved_codes = {code for entry in settings['periods'].values()
                       if entry.get('document_types_mode') == SYMBOL_MODE
                       for code in entry.get('document_types') or ()}
        if self.default_types is None or legacy_selection:
            symbols = KNOWN_SYMBOLS | set(settings.get('_enova_symbols', ())) | saved_codes
        else:
            symbols = self.default_types | saved_codes
        for key in self.type_checks.keys() - symbols:
            check = self.type_checks.pop(key)
            self.types_grid.removeWidget(check)
            check.hide()
            check.deleteLater()
        names = {**SYMBOL_LABELS, **{key: label for key, label in settings.get('_enova_symbol_names', {}).items() if label}}
        for index, key in enumerate(sorted(symbols)):
            check = self.type_checks.get(key)
            if check is None:
                check = QCheckBox()
                check.toggled.connect(self._type_changed)
                self.type_checks[key] = check
            label = names.get(key, 'Opis niedostępny w Enovie')
            check.setText(f'{key} — {label}'.replace('&', '&&'))
            check.setToolTip(label)
            self.types_grid.addWidget(check, index // 2, index % 2)

    def _types_all_changed(self, checked):
        for key, check in self.type_checks.items():
            check.setEnabled(not checked)
            if checked:
                check.blockSignals(True)
                check.setChecked(self.default_types is None or key in self.default_types)
                check.blockSignals(False)
        self._type_changed()

    def _type_changed(self, *_):
        if self.loading:
            return
        self.changed()
        self.edits[self.period()].update(
            document_types=None if self.types_all.isChecked() else
            [key for key, check in self.type_checks.items() if check.isChecked()],
            document_types_mode=SYMBOL_MODE,
        )

    def changed(self, *_):
        if self.loading:
            return
        month = self.period()
        previous = self.edits.get(month) or self.saved.get('periods', {}).get(month) or {}
        self.edits[month] = {
            **{key: previous[key] for key in ('document_types', 'document_types_mode') if key in previous},
            'vat_period': self.vat.currentData(),
            'forms': {key: (self.cadences[key].currentData() if key in self.cadences else 'monthly')
                      if check.isChecked() else 'none' for key, check in self.checks.items()},
        }

    def persist(self, company_id, actor_id):
        if self.edits:
            save(company_id, self.edits, actor_id)
