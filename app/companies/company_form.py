# app/companies/company_form.py
import re
import json
from datetime import date
from typing import Dict, Any, Optional

from PyQt6.QtWidgets import (
    QDialog, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
    QSpinBox, QDoubleSpinBox, QComboBox, QTextEdit, QPushButton,
    QCheckBox, QTabWidget, QTableWidget, QTableWidgetItem, QHeaderView,
    QScrollArea, QMessageBox, QGridLayout, QSizePolicy, QGroupBox
)
from PyQt6.QtCore import QDate, Qt
from PyQt6.QtWidgets import QCompleter

from app.db.dao_companies import (
    get_company, save_company, get_contacts, save_contact, list_company_people,
    delete_contact, get_pricing_kadry, get_ksiegowosc_options,
    get_partners, save_partner, delete_partner,
    get_company_field_options, get_tax_offices,
    get_employees_list, get_pelnomocnictwa, update_pelnomocnictwa,
)
from app.db.dao_notes import (
    get_notes_for_company, save_company_note)
from app.db.dao_app_settings import get_setting_bool
from app.companies.company_logic import ceidg_fetch
from app.email.email_storage import (
    get_all_email_accounts,
    get_known_sender_addresses,
    get_email_filters_for_company,
    add_email_filter,
    delete_email_filter_for_company,
    ensure_contact_email_filters,
)
import logging
from app.companies.constants import (
    FORMA_DZIALALNOSCI, FORMA_OPODATKOWANIA, SPOSOB_ZAPLATY,
    STATUS_PODATKOWY, MIESIACE_FAKTUROWANIE, FORMY_OSOBY_FIZYCZNEJ,
    ROZLICZENIE_ROCZNE, ROZLICZENIE_ROCZNE_OPIS,
)
from app.companies.company_lookup import lookup_company_by_nip
from app.companies.annual_declarations import ANNUAL_DECLARATIONS, DECLARATION_DETAILS
from app.companies.form_data import CASH_DEFAULT_KEYS
from app.utils.background import TaskRunner
from app.companies.cennik_keys import (
    filter_cennik_keys, parse_cennik_key, typ_from_forma, vat_flag_from_status,
)
from PyQt6.QtCore import QEvent, QObject
from PyQt6.QtWidgets import QAbstractSpinBox, QApplication


ADDR_PREFIXES = [
    ("Adres działalności", "dz"),
    ("Adres korespondencyjny", "ko"),
    ("Adres zamieszkania", "zam"),
]
ADDR_FIELDS = ["miasto", "kod", "ulica", "budynek", "lokal",
               "wojewodztwo", "powiat", "gmina", "kraj"]


def _merged_options(field: str, defaults, available=None) -> list:
    """Wartości domyślne + te, które już występują w bazie."""
    values = list(defaults)
    for value in get_company_field_options(field) if available is None else available[field]:
        if value not in values:
            values.append(value)
    return values


class _NoWheelFilter(QObject):
    """Spinboxy i listy nie przechwytują kółka myszy, nigdy;
    zdarzenie trafia zawsze do przewijanego formularza."""

    def __init__(self, scroll: QScrollArea):
        super().__init__(scroll)
        self._scroll = scroll

    def eventFilter(self, obj, event):
        if event.type() != QEvent.Type.Wheel:
            return False
        parent = obj.parentWidget() if hasattr(obj, "parentWidget") else None
        while parent is not None and not isinstance(parent, QScrollArea):
            parent = parent.parentWidget()
        if parent is None:
            return False
        QApplication.sendEvent(parent.viewport(), event)
        return True


def _grid_row(parent_layout, labels, widgets):
    """Wiersz etykiet + pól o równych szerokościach kolumn (siatka 12-kolumnowa)."""
    n = max(len(labels), len(widgets), 1)
    span = max(12 // n, 1)
    grid = QGridLayout()
    grid.setContentsMargins(0, 0, 0, 0)
    grid.setHorizontalSpacing(8)
    grid.setVerticalSpacing(2)
    for c in range(12):
        grid.setColumnStretch(c, 1)
        grid.setColumnMinimumWidth(c, 0)
    for i, text in enumerate(labels):
        if text:
            grid.addWidget(QLabel(text), 0, i * span, 1, span)
    for i, w in enumerate(widgets):
        if isinstance(w, QHBoxLayout):
            wrapper = QWidget()
            w.setContentsMargins(0, 0, 0, 0)
            wrapper.setLayout(w)
            w = wrapper
        if not isinstance(w, QCheckBox):
            w.setSizePolicy(QSizePolicy.Policy.Ignored, w.sizePolicy().verticalPolicy())
        grid.addWidget(w, 1, i * span, 1, span)
    parent_layout.addLayout(grid)


logger = logging.getLogger(__name__)


class CompanyForm(QDialog):
    _DEFAULT_CHECKED = {"fakturowac"}
    # pole firmy -> klucze ustawień globalnych (domyślna wartość dla nowych firm)
    _GLOBAL_DEFAULTS = {
        "metoda_kasowa": CASH_DEFAULT_KEYS,
    }

    @classmethod
    def _checkbox_default(cls, key: str) -> bool:
        if key in cls._DEFAULT_CHECKED:
            return True
        keys = cls._GLOBAL_DEFAULTS.get(key)
        return get_setting_bool(keys, default=False) if keys else False

    def __init__(
        self,
        firma_id: Optional[int] = None,
        parent: Optional[QWidget] = None,
        actor_id: Optional[int] = None,
        *,
        defer_load: bool = False,
        year: Optional[int] = None,
    ):
        super().__init__(parent)

        self.firma_id = firma_id
        self.actor_id = actor_id
        self._initial_year = year if year is not None else date.today().year
        self.inputs: Dict[str, Any] = {}

        self.setWindowTitle("Firma")
        self.resize(1200, 900)
        from app.remote.state import client
        self._deferred_card = defer_load or client() is not None
        if not self._deferred_card:
            self._build(None)
            return

        self._card_reads = {}
        self._card_data = {}
        self._card_pending = {}
        self._card_tabs = set()
        self.finished.connect(self._cancel_card_reads)
        layout = QVBoxLayout(self)
        waiting = QLabel('Wczytywanie karty firmy…')
        layout.addWidget(waiting)
        retry = QPushButton('Ponów odczyt')
        retry.hide()
        retry.clicked.connect(lambda: self._read_section('basic', loaded, failed))
        layout.addWidget(retry)
        cancel = QPushButton('Anuluj')
        cancel.clicked.connect(self.reject)
        layout.addWidget(cancel)

        def loaded(snapshot):
            for widget in (waiting, retry, cancel):
                layout.removeWidget(widget)
                widget.deleteLater()
            self._build(snapshot)
            if hasattr(self, '_pending_import_payload'):
                self._load_company_from_payload(self._pending_import_payload)
                del self._pending_import_payload

        def failed(error):
            waiting.setText(f'Nie udało się wczytać karty firmy. {error}')
            retry.show()

        self._read_section('basic', loaded, failed)

    def _cancel_card_reads(self):
        for runner in self._card_reads.values():
            runner.invalidate()
        self._card_pending.clear()

    def _build(self, snapshot):
        options = snapshot['options'] if snapshot is not None else None
        employees = snapshot['employees'] if snapshot is not None else get_employees_list()
        cash_default = snapshot['cash_default'] if snapshot is not None else self._checkbox_default('metoda_kasowa')
        self._cash_default = cash_default
        if snapshot is not None:
            self._cennik_cache = {row['klucz']: row for row in snapshot['accounting_prices']}
        content = QWidget()
        main_layout = QVBoxLayout(content)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setWidget(content)
        root_layout = self.layout()
        if root_layout is None:
            root_layout = QVBoxLayout(self)
        root_layout.addWidget(scroll)

        # SEKCJA: DANE FIRMY
        dane_box = QWidget()
        dane_layout = QVBoxLayout(dane_box)

        def add_row(labels, widgets):
            _grid_row(dane_layout, labels, widgets)

        def make_searchable(combo: QComboBox):
            combo.setEditable(True)
            combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
            completer = QCompleter(combo.model(), combo)
            completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
            completer.setFilterMode(Qt.MatchFlag.MatchContains)
            combo.setCompleter(completer)
            combo.lineEdit().setPlaceholderText("Wpisz, aby wyszukać...")
            return combo


        nazwa = QLineEdit()
        nazwa_skrocona = QLineEdit()
        numer_klienta = QLineEdit()

        add_row(
            ["Nazwa:", "Nazwa skrócona:", "Numer klienta:"],
            [nazwa, nazwa_skrocona, numer_klienta]
        )

        from app.security.authorization import is_administrator

        if is_administrator(self.actor_id):
            nazwa_saldeo = QLineEdit()
            nazwa_saldeo.setPlaceholderText("Nazwa kontrahenta z eksportu Saldeo")
            nazwa_saldeo_firmy = QLineEdit()
            nazwa_saldeo_firmy.setPlaceholderText("Np. DEMOCO.")
            nazwa_saldeo_firmy.setToolTip("Skrót z Listy operacji i wiadomości Saldeo. Zachowaj kropki ze skrótu.")
            add_row(["Kontrahent Saldeo (faktury):", "Skrót firmy w Saldeo:"],
                    [nazwa_saldeo, nazwa_saldeo_firmy])
            self.inputs["nazwa_saldeo"] = nazwa_saldeo
            self.inputs["nazwa_saldeo_firmy"] = nazwa_saldeo_firmy

        numer_umowy = QLineEdit()
        start_of_service = QLineEdit()
        start_of_service.setPlaceholderText("RRRR-MM-DD")

        nip_box = QHBoxLayout()
        nip = QLineEdit()
        self.btn_ceidg = QPushButton("Pobierz dane")
        self.btn_ceidg.clicked.connect(self._on_ceidg)

        nip_box.addWidget(nip)
        nip_box.addWidget(self.btn_ceidg)

        regon = QLineEdit()

        add_row(
            ["Numer umowy:", "Początek obsługi:", "NIP:", "REGON:"],
            [numer_umowy, start_of_service, nip_box, regon]
        )

        krs = QLineEdit()
        pesel = QLineEdit()
        forma_dzialalnosci = QComboBox()
        forma_dzialalnosci.addItems(_merged_options("forma_dzialalnosci", FORMA_DZIALALNOSCI, options))
        make_searchable(forma_dzialalnosci)
        forma_dzialalnosci.setToolTip('Decyduje m.in. o tym, czy firma ma wspólników (sekcja Wspólnicy).')

        add_row(
            ["KRS:", "PESEL:", "Forma działalności:"],
            [krs, pesel, forma_dzialalnosci]
        )


        status_vat = QComboBox()
        status_vat.addItems(["Czynny", "Zwolniony", "Brak danych"])

        urzad_skarbowy = QComboBox()
        urzad_skarbowy.addItem("", None)
        for office in snapshot['tax_offices'] if snapshot is not None else get_tax_offices():
            urzad_skarbowy.addItem(office["nazwa"], office["nazwa"])
        make_searchable(urzad_skarbowy)
        forma_opodatkowania = QComboBox()
        forma_opodatkowania.addItems(_merged_options("forma_opodatkowania", FORMA_OPODATKOWANIA, options))
        make_searchable(forma_opodatkowania)
        # Bez tej pozycji import Enovy nie ma jak wyliczyć rodzaju księgowości
        # (Ryczałt/KPiR/Księgi rachunkowe/Karta podatkowa) i pomija firmę.
        from app.companies.cennik_keys import supported_forma_labels
        forma_opodatkowania.setToolTip(
            'Wymagane do importu Enovy. Obsługiwane: ' + ', '.join(supported_forma_labels()) + '.')

        add_row(
            ["Status VAT:", "Urząd skarbowy:", "Forma opodatkowania:"],
            [status_vat, urzad_skarbowy, forma_opodatkowania]
        )

        monthly_group = QGroupBox('Rozliczenia miesięczne i kwartalne')
        from app.companies.monthly_setup import MonthlySetup
        # Zakres domyślny liczy się z pól formularza, także dla nowej firmy bez id.
        self.monthly_setup = MonthlySetup(self.firma_id, monthly_group, {
            'status_vat': status_vat.currentText(),
            'forma_opodatkowania': forma_opodatkowania.currentText(),
            'forma_dzialalnosci': forma_dzialalnosci.currentText(),
        }, defer_load=self._deferred_card)
        forma_opodatkowania.currentTextChanged.connect(self.monthly_setup.set_accounting_form)
        monthly_box = QVBoxLayout(monthly_group)
        monthly_box.addWidget(self.monthly_setup)

        annual_group = QGroupBox("Roczne rozliczenie")
        annual_box = QVBoxLayout(annual_group)
        year_row = QHBoxLayout()
        year_row.addWidget(QLabel("Rok:"))
        self.annual_year = QSpinBox()
        self.annual_year.setRange(2000, 2100)
        self.annual_year.setValue(self._initial_year)
        year_row.addWidget(self.annual_year)
        year_row.addWidget(QLabel("Rozliczenie dla:"))
        self.annual_owner = QComboBox()
        self.annual_owner.addItem("Firma", 0)
        year_row.addWidget(self.annual_owner)
        year_row.addStretch()
        annual_box.addLayout(year_row)
        self.annual_layout = QGridLayout()
        annual_box.addLayout(self.annual_layout)
        self.declaration_checks = {}
        self._annual_edits = {}
        self._owner_annual_edits = {}
        self._annual_codes = {}
        self._annual_displayed_year = self.annual_year.value()
        self._annual_loading = False
        self._annual_next_row = 0
        for group, rows in ANNUAL_DECLARATIONS:
            heading = QLabel(group)
            heading.setStyleSheet("font-weight: bold; margin-top: 6px;")
            self.annual_layout.addWidget(heading, self._annual_next_row, 0, 1, 3)
            self._annual_next_row += 1
            for index, (code, label, description) in enumerate(rows):
                self._add_declaration_checkbox(code, row=self._annual_next_row + index // 3, column=index % 3)
            self._annual_next_row += (len(rows) + 2) // 3
        self.annual_year.valueChanged.connect(self._annual_year_changed)
        self.annual_owner.currentIndexChanged.connect(lambda *_: self._annual_year_changed(self.annual_year.value()))

        analityka_fk = QLineEdit()
        kody_pkd = QLineEdit()

        status = QComboBox()
        status.addItems(["Aktywne", "Zawieszone", "Archiwalne"])

        add_row(
            ["Analityka FK:", "Kody PKD:", "Status:"],
            [analityka_fk, kody_pkd, status]
        )

        uslugi_zawieszone = QCheckBox("Biuro wstrzymało wykonywanie usług (np. brak płatności)")
        add_row(["Zawieszone usługi:"], [uslugi_zawieszone])

        konto_bankowe = QLineEdit()
        seria_fv = QLineEdit()
        seria_kfv = QLineEdit()

        add_row(
            ["Konto bankowe:", "Seria FV:", "Seria KFV:"],
            [konto_bankowe, seria_fv, seria_kfv]
        )

        sposob_zaplaty = QComboBox()
        sposob_zaplaty.addItems(_merged_options("sposob_zaplaty", SPOSOB_ZAPLATY, options))
        make_searchable(sposob_zaplaty)
        status_podatkowy = QComboBox()
        status_podatkowy.addItems(_merged_options("status_podatkowy", STATUS_PODATKOWY, options))
        make_searchable(status_podatkowy)
        kategoria_domyslna = QLineEdit()

        add_row(
            ["Sposób zapłaty:", "Status podatkowy:", "Kategoria domyślna:"],
            [sposob_zaplaty, status_podatkowy, kategoria_domyslna]
        )

        miesiac_dok_fakturowanie = QComboBox()
        miesiac_dok_fakturowanie.addItems(MIESIACE_FAKTUROWANIE)
        miesiac_prac_fakturowanie = QComboBox()
        miesiac_prac_fakturowanie.addItems(MIESIACE_FAKTUROWANIE)

        dzien_dostarczania_dokumentow = QSpinBox()
        dzien_dostarczania_dokumentow.setRange(1, 31)
        dzien_dostarczania_dokumentow.setValue(7)

        add_row(
            ["Miesiąc dok. fakturowanie:", "Miesiąc prac. fakturowanie:", "Dzień dostarczania dokumentów:"],
            [miesiac_dok_fakturowanie, miesiac_prac_fakturowanie, dzien_dostarczania_dokumentow]
        )
        bez_przypomnien_o_dokumentach = QCheckBox("Wyłącz przypomnienia o dostarczeniu dokumentów")
        add_row(["Przypomnienia:"], [bez_przypomnien_o_dokumentach])

        ksiegowa_id = QComboBox()
        kadrowa_id = QComboBox()
        for combo in (ksiegowa_id, kadrowa_id):
            combo.addItem("— brak —", 0)
            for emp in employees:
                combo.addItem(f"{emp['imie']} {emp['nazwisko']}", emp["id"])
            make_searchable(combo)

        add_row(
            ["Księgowa:", "Kadrowa:"],
            [ksiegowa_id, kadrowa_id]
        )

        uwagi_label = QLabel("Uwagi:")
        uwagi = QTextEdit()
        uwagi.setMinimumHeight(120)

        dane_layout.addWidget(uwagi_label)
        dane_layout.addWidget(uwagi)

        # Rejestracja pól formularza (jedno miejsce dla całej sekcji).
        # (MonthlySetup czyta status VAT i formę opodatkowania).
        self.inputs.update({
            "nazwa": nazwa,
            "nazwa_skrocona": nazwa_skrocona,
            "numer_klienta": numer_klienta,
            "numer_umowy": numer_umowy,
            "data_rozpoczecia_obslugi": start_of_service,
            "nip": nip,
            "regon": regon,
            "krs": krs,
            "pesel": pesel,
            "forma_dzialalnosci": forma_dzialalnosci,
            "status_vat": status_vat,
            "urzad_skarbowy": urzad_skarbowy,
            "forma_opodatkowania": forma_opodatkowania,
            "kody_pkd": kody_pkd,
            "status": status,
            "uslugi_zawieszone": uslugi_zawieszone,
            "seria_fv": seria_fv,
            "seria_kfv": seria_kfv,
            "sposob_zaplaty": sposob_zaplaty,
            "status_podatkowy": status_podatkowy,
            "kategoria_domyslna": kategoria_domyslna,
            "miesiac_dok_fakturowanie": miesiac_dok_fakturowanie,
            "miesiac_prac_fakturowanie": miesiac_prac_fakturowanie,
            "dzien_dostarczania_dokumentow": dzien_dostarczania_dokumentow,
            "bez_przypomnien_o_dokumentach": bez_przypomnien_o_dokumentach,
            "ksiegowa_id": ksiegowa_id,
            "kadrowa_id": kadrowa_id,
            "uwagi": uwagi,
        })


        main_layout.addWidget(dane_box)

        adresy_box = QWidget()
        adresy_layout = QVBoxLayout(adresy_box)


        tabs = QTabWidget()
        adresy_layout.addWidget(tabs)

        def add_addr_row(parent_layout, labels, widgets):
            _grid_row(parent_layout, labels, widgets)

        # ADRES DZIAŁALNOŚCI
        dz_widget = QWidget()
        dz_layout = QVBoxLayout(dz_widget)

        dz_miasto = QLineEdit()
        dz_kod = QLineEdit()
        dz_ulica = QLineEdit()
        add_addr_row(dz_layout, ["Miasto:", "Kod pocztowy:", "Ulica:"], [dz_miasto, dz_kod, dz_ulica])

        dz_budynek = QLineEdit()
        dz_lokal = QLineEdit()
        dz_wojewodztwo = QLineEdit()
        add_addr_row(dz_layout, ["Budynek:", "Lokal:", "Województwo:"], [dz_budynek, dz_lokal, dz_wojewodztwo])

        dz_powiat = QLineEdit()
        dz_gmina = QLineEdit()
        dz_kraj = QLineEdit()
        add_addr_row(dz_layout, ["Powiat:", "Gmina:", "Kraj:"], [dz_powiat, dz_gmina, dz_kraj])

        tabs.addTab(dz_widget, "Adres działalności")

        # ADRES KORESPONDENCYJNY
        ko_widget = QWidget()
        ko_layout = QVBoxLayout(ko_widget)

        ko_miasto = QLineEdit()
        ko_kod = QLineEdit()
        ko_ulica = QLineEdit()
        add_addr_row(ko_layout, ["Miasto:", "Kod pocztowy:", "Ulica:"], [ko_miasto, ko_kod, ko_ulica])

        ko_budynek = QLineEdit()
        ko_lokal = QLineEdit()
        ko_wojewodztwo = QLineEdit()
        add_addr_row(ko_layout, ["Budynek:", "Lokal:", "Województwo:"], [ko_budynek, ko_lokal, ko_wojewodztwo])

        ko_powiat = QLineEdit()
        ko_gmina = QLineEdit()
        ko_kraj = QLineEdit()
        add_addr_row(ko_layout, ["Powiat:", "Gmina:", "Kraj:"], [ko_powiat, ko_gmina, ko_kraj])

        tabs.addTab(ko_widget, "Adres korespondencyjny")

        # ADRES ZAMIESZKANIA
        zam_widget = QWidget()
        zam_layout = QVBoxLayout(zam_widget)

        zam_miasto = QLineEdit()
        zam_kod = QLineEdit()
        zam_ulica = QLineEdit()
        add_addr_row(zam_layout, ["Miasto:", "Kod pocztowy:", "Ulica:"], [zam_miasto, zam_kod, zam_ulica])

        zam_budynek = QLineEdit()
        zam_lokal = QLineEdit()
        zam_wojewodztwo = QLineEdit()
        add_addr_row(zam_layout, ["Budynek:", "Lokal:", "Województwo:"], [zam_budynek, zam_lokal, zam_wojewodztwo])

        zam_powiat = QLineEdit()
        zam_gmina = QLineEdit()
        zam_kraj = QLineEdit()
        add_addr_row(zam_layout, ["Powiat:", "Gmina:", "Kraj:"], [zam_powiat, zam_gmina, zam_kraj])

        tabs.addTab(zam_widget, "Adres zamieszkania")

        # Rejestracja pól
        self.inputs.update({
            "dz_miasto": dz_miasto,
            "dz_kod": dz_kod,
            "dz_ulica": dz_ulica,
            "dz_budynek": dz_budynek,
            "dz_lokal": dz_lokal,
            "dz_wojewodztwo": dz_wojewodztwo,
            "dz_powiat": dz_powiat,
            "dz_gmina": dz_gmina,
            "dz_kraj": dz_kraj,

            "ko_miasto": ko_miasto,
            "ko_kod": ko_kod,
            "ko_ulica": ko_ulica,
            "ko_budynek": ko_budynek,
            "ko_lokal": ko_lokal,
            "ko_wojewodztwo": ko_wojewodztwo,
            "ko_powiat": ko_powiat,
            "ko_gmina": ko_gmina,
            "ko_kraj": ko_kraj,

            "zam_miasto": zam_miasto,
            "zam_kod": zam_kod,
            "zam_ulica": zam_ulica,
            "zam_budynek": zam_budynek,
            "zam_lokal": zam_lokal,
            "zam_wojewodztwo": zam_wojewodztwo,
            "zam_powiat": zam_powiat,
            "zam_gmina": zam_gmina,
            "zam_kraj": zam_kraj,
        })

        copy_row = QHBoxLayout()
        copy_row.addWidget(QLabel("Kopiuj adres z:"))
        self.addr_copy_from = QComboBox()
        self.addr_copy_to = QComboBox()
        for combo in (self.addr_copy_from, self.addr_copy_to):
            for label, prefix in ADDR_PREFIXES:
                combo.addItem(label, prefix)
        self.addr_copy_to.setCurrentIndex(1)
        btn_copy_addr = QPushButton("Kopiuj")
        btn_copy_addr.clicked.connect(self._copy_address)
        copy_row.addWidget(self.addr_copy_from)
        copy_row.addWidget(QLabel("do:"))
        copy_row.addWidget(self.addr_copy_to)
        copy_row.addWidget(btn_copy_addr)
        copy_row.addStretch()
        adresy_layout.addLayout(copy_row)

        main_layout.addWidget(adresy_box)

        # SEKCJA: CENNIKI
        cenniki_box = QWidget()
        cenniki_layout = QVBoxLayout(cenniki_box)


        def add_cennik_row(labels, widgets):
            _grid_row(cenniki_layout, labels, widgets)

        glowny_cennik = QComboBox()
        glowny_cennik.addItem("", "")
        make_searchable(glowny_cennik)

        cena_netto_ksiegowosc = QDoubleSpinBox()
        cena_netto_ksiegowosc.setRange(0, 1000000)
        cena_netto_ksiegowosc.setDecimals(2)

        limit_dokumentow = QSpinBox()
        limit_dokumentow.setRange(0, 100000)

        cena_ponad_limit = QDoubleSpinBox()
        cena_ponad_limit.setRange(0, 100000)
        cena_ponad_limit.setDecimals(2)

        zdrowotna = QDoubleSpinBox()
        zdrowotna.setRange(0, 100000)
        zdrowotna.setDecimals(2)

        add_cennik_row(
            ["Główny cennik:", "Cena netto:", "Zdrowotna:"],
            [glowny_cennik, cena_netto_ksiegowosc, zdrowotna]
        )
        add_cennik_row(
            ["Limit dokumentów:", "Cena ponad limit:"],
            [limit_dokumentow, cena_ponad_limit]
        )

        wysylac_do_ksef = QCheckBox()
        wysylac_do_kontrahenta = QCheckBox()
        metoda_kasowa = QCheckBox()
        metoda_kasowa.setChecked(cash_default)
        wliczac_zdrowotna = QCheckBox()
        wliczac_zdrowotna.setToolTip("Zaznaczone: zdrowotna jest już w cenie usługi księgowej — bez osobnej pozycji i bez dopłaty.")

        add_cennik_row(
            ["Wysyłać do KSeF:", "Wysyłać do kontrahenta:", "Metoda kasowa:", "Zdrowotna wliczona do ceny:"],
            [wysylac_do_ksef, wysylac_do_kontrahenta, metoda_kasowa, wliczac_zdrowotna]
        )

        fakturowac = QCheckBox()
        fakturowac.setChecked(True)
        add_cennik_row(["Fakturować:"], [fakturowac])

        stala_kwota_ksiegowosc = QDoubleSpinBox()
        stala_kwota_ksiegowosc.setRange(0, 1000000)
        stala_kwota_ksiegowosc.setDecimals(2)
        stala_kwota_ksiegowosc.setSpecialValueText("brak")
        stala_kwota_kadry = QDoubleSpinBox()
        stala_kwota_kadry.setRange(0, 1000000)
        stala_kwota_kadry.setDecimals(2)
        stala_kwota_kadry.setSpecialValueText("brak")
        add_cennik_row(
            ["Stała kwota netto - księgowość:", "Stała kwota netto - kadry:"],
            [stala_kwota_ksiegowosc, stala_kwota_kadry],
        )

        self.inputs.update({
            "stala_kwota_ksiegowosc": stala_kwota_ksiegowosc,
            "stala_kwota_kadry": stala_kwota_kadry,
        })

        self.inputs.update({
            "glowny_cennik": glowny_cennik,
            "cena_netto_ksiegowosc": cena_netto_ksiegowosc,
            "limit_dokumentow": limit_dokumentow,
            "cena_ponad_limit": cena_ponad_limit,
            "zdrowotna": zdrowotna,
            "wysylac_do_ksef": wysylac_do_ksef,
            "wysylac_do_kontrahenta": wysylac_do_kontrahenta,
            "metoda_kasowa": metoda_kasowa,
            "wliczac_zdrowotna": wliczac_zdrowotna,
            "fakturowac": fakturowac,
        })

        main_layout.addWidget(cenniki_box)
        # ============================================================
        # SEKCJA: KADRY
        # ============================================================
        kadry_box = QWidget()
        kadry_layout = QVBoxLayout(kadry_box)


        def add_kadry_row(labels, widgets):
            _grid_row(kadry_layout, labels, widgets)

        kadry_opts = snapshot['payroll_prices'] if snapshot is not None else get_pricing_kadry()

        def add_kadry_cennik_options(combo: QComboBox, typ: str) -> None:
            """Pokaż nazwę usługi z cennika, zapisując techniczny klucz."""
            combo.addItem("", "")
            nazwy = {
                "uop": ("UoP", "umowa o pracę"),
                "uz": ("UZ", "umowa zlecenie"),
                "uod": ("UoD", "umowa o dzieło"),
            }
            skrot, pelna = nazwy[typ]
            for pozycja in kadry_opts:
                klucz = str(pozycja.get("klucz") or "").strip()
                opis = str(pozycja.get("opis") or "").strip()
                tekst = f"{klucz} {opis}".casefold()
                if not (
                    re.search(rf"(?<![a-z]){skrot.casefold()}(?![a-z])", tekst)
                    or pelna in tekst
                ):
                    continue
                nazwa = opis or f"Usługa kadrowo-płacowa - {skrot}"
                cena = float(pozycja.get("cena_netto_kadry") or 0)
                combo.addItem(f"{nazwa} — {cena:.2f} zł netto ({klucz})", klucz)
            make_searchable(combo)

        # -----------------------------
        # RZĄD 1
        # -----------------------------
        uop_ilosc = QSpinBox()
        uop_ilosc.setRange(0, 10000)

        uop_cennik = QComboBox()
        add_kadry_cennik_options(uop_cennik, "uop")

        add_kadry_row(["UoP ilość:", "UoP cennik:"], [uop_ilosc, uop_cennik])

        uz_ilosc = QSpinBox()
        uz_ilosc.setRange(0, 10000)

        uz_cennik = QComboBox()
        add_kadry_cennik_options(uz_cennik, "uz")

        add_kadry_row(["UZ ilość:", "UZ cennik:"], [uz_ilosc, uz_cennik])

        uod_ilosc = QSpinBox()
        uod_ilosc.setRange(0, 10000)

        uod_cennik = QComboBox()
        add_kadry_cennik_options(uod_cennik, "uod")

        add_kadry_row(["UoD ilość:", "UoD cennik:"], [uod_ilosc, uod_cennik])

        self.inputs.update({
            "uop_ilosc": uop_ilosc,
            "uop_cennik": uop_cennik,
            "uz_ilosc": uz_ilosc,
            "uz_cennik": uz_cennik,
            "uod_ilosc": uod_ilosc,
            "uod_cennik": uod_cennik,
        })

        main_layout.addWidget(kadry_box)

        # ============================================================
        # SEKCJA: KONTAKTY
        # ============================================================
        kontakty_box = QWidget()
        kontakty_layout = QVBoxLayout(kontakty_box)


        self.contacts_table = QTableWidget(0, 5)
        self.contacts_table.setHorizontalHeaderLabels(["Imię", "Nazwisko", "E-mail", "Telefon", "Rola"])
        self.contacts_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.contacts_table.setMinimumHeight(200)
        kontakty_layout.addWidget(self.contacts_table)

        kont_form = QGridLayout()
        kont_form.setHorizontalSpacing(8)
        kont_form.setVerticalSpacing(2)
        kont_form.setColumnStretch(0, 1)
        kont_form.setColumnStretch(1, 1)

        kont_imie = QLineEdit()
        kont_nazwisko = QLineEdit()
        kont_email = QLineEdit()
        kont_tel = QLineEdit()
        kont_rola = QLineEdit()

        for r, (lbl, widget, col) in enumerate([
            ("Imię:", kont_imie, 0),
            ("Nazwisko:", kont_nazwisko, 0),
            ("E-mail:", kont_email, 1),
            ("Telefon:", kont_tel, 1),
            ("Rola:", kont_rola, 1),
        ]):
            row = (r if col == 0 else r - 2) * 2
            kont_form.addWidget(QLabel(lbl), row, col)
            kont_form.addWidget(widget, row + 1, col)

        kontakty_layout.addLayout(kont_form)

        btn_add_contact = QPushButton("Dodaj kontakt")
        btn_del_contact = QPushButton("Usuń kontakt")
        btn_save_contact = QPushButton("Zapisz zaznaczony")

        btn_row = QHBoxLayout()
        btn_row.addWidget(btn_add_contact)
        btn_row.addWidget(btn_del_contact)
        btn_row.addWidget(btn_save_contact)
        kontakty_layout.addLayout(btn_row)

        self.inputs.update({
            "kont_imie": kont_imie,
            "kont_nazwisko": kont_nazwisko,
            "kont_email": kont_email,
            "kont_tel": kont_tel,
            "kont_rola": kont_rola,
        })

        main_layout.addWidget(kontakty_box)

        # ============================================================
        # SEKCJA: PEŁNOMOCNICTWA (PEL) / UPOWAŻNIENIA (UPL)
        # ============================================================
        pel_box = QWidget()
        pel_layout = QVBoxLayout(pel_box)

        self.pel_table = QTableWidget(0, 3)
        self.pel_table.setHorizontalHeaderLabels(["Pracownik", "PEL", "UPL"])
        self.pel_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
        )
        self.pel_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.pel_table.setMinimumHeight(180)
        pel_layout.addWidget(self.pel_table)
        main_layout.addWidget(pel_box)
        self._populate_pelnomocnictwa(employees, snapshot['authorizations'] if snapshot is not None else None)
        # ============================================================
        # FILTRY EMAIL FIRMY
        # ============================================================
        email_box = QWidget()
        email_layout = QVBoxLayout(email_box)
        email_layout.addWidget(QLabel("Filtry email firmy"))
        self.email_filters_table = QTableWidget(0, 3)
        self.email_filters_table.setHorizontalHeaderLabels(
            ["Adres/nadawca zawiera", "Konto", "Folder docelowy"]
        )
        self.email_filters_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
        )
        email_layout.addWidget(self.email_filters_table)

        filter_form = QHBoxLayout()
        self.filter_account = QComboBox()
        for account in [] if self._deferred_card else get_all_email_accounts():
            self.filter_account.addItem(account["email"], account["id"])
        self.filter_sender = QComboBox()
        self.filter_sender.setEditable(True)
        self.filter_sender.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.filter_sender.lineEdit().setPlaceholderText("Wybierz nadawcę ze skrzynki lub wpisz adres")
        sender_completer = QCompleter(self.filter_sender.model(), self.filter_sender)
        sender_completer.setFilterMode(Qt.MatchFlag.MatchContains)
        sender_completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.filter_sender.setCompleter(sender_completer)
        if not self._deferred_card:
            self.filter_account.currentIndexChanged.connect(lambda _: self._reload_filter_senders())
            self._reload_filter_senders()
        self.filter_folder = QComboBox()
        self.filter_folder.setEditable(True)
        self.filter_folder.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.filter_folder.lineEdit().setPlaceholderText("Wybierz folder lub wpisz nowy")
        folder_completer = QCompleter(self.filter_folder.model(), self.filter_folder)
        folder_completer.setFilterMode(Qt.MatchFlag.MatchContains)
        folder_completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.filter_folder.setCompleter(folder_completer)
        if self._deferred_card:
            self.filter_account.currentIndexChanged.connect(self._load_mail_choices)
        else:
            self.filter_account.currentIndexChanged.connect(lambda _: self._reload_filter_folders())
            self._reload_filter_folders()
        btn_add_filter = QPushButton("Dodaj filtr")
        btn_delete_filter = QPushButton("Usuń zaznaczony")
        btn_add_filter.clicked.connect(self._add_company_email_filter)
        btn_delete_filter.clicked.connect(self._delete_company_email_filter)
        filter_form.addWidget(self.filter_account)
        filter_form.addWidget(self.filter_sender)
        filter_form.addWidget(self.filter_folder)
        filter_form.addWidget(btn_add_filter)
        filter_form.addWidget(btn_delete_filter)
        email_layout.addLayout(filter_form)
        main_layout.addWidget(email_box)

        # ============================================================
        # SEKCJA: WSPÓLNICY
        # ============================================================
        wsp_box = QWidget()
        wsp_layout = QVBoxLayout(wsp_box)


        self.partners_table = QTableWidget(0, 4)
        self.partners_table.setHorizontalHeaderLabels(["Imię pierwsze", "Imię drugie", "Nazwisko", "Procent"])
        self.partners_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.partners_table.setMinimumHeight(200)
        wsp_layout.addWidget(self.partners_table)

        wsp_form = QHBoxLayout()
        wsp_left = QVBoxLayout()
        wsp_right = QVBoxLayout()

        self.partner_imie1 = QLineEdit()
        self.partner_imie2 = QLineEdit()
        self.partner_nazwisko = QLineEdit()

        self.partner_procent = QDoubleSpinBox()
        self.partner_procent.setRange(0, 100)
        self.partner_procent.setDecimals(2)

        self.edited_partner_id = None

        for lbl, widget in [
            ("Imię pierwsze:", self.partner_imie1),
            ("Imię drugie:", self.partner_imie2),
        ]:
            lab = QLabel(lbl)
            wsp_left.addWidget(lab)
            wsp_left.addWidget(widget)

        for lbl, widget in [
            ("Nazwisko:", self.partner_nazwisko),
            ("Procent:", self.partner_procent),
        ]:
            lab = QLabel(lbl)
            wsp_right.addWidget(lab)
            wsp_right.addWidget(widget)

        wsp_form.addLayout(wsp_left)
        wsp_form.addLayout(wsp_right)
        wsp_layout.addLayout(wsp_form)
        self.partner_details = {}
        for key, label in (('nip', 'Indywidualny NIP wspólnika (nie NIP spółki)'), ('pesel', 'PESEL'),
                           ('email', 'E-mail wspólnika'), ('telefon', 'Telefon'), ('data_urodzenia', 'Data urodzenia (RRRR-MM-DD)'),
                           ('ulica', 'Ulica'), ('nr_domu', 'Numer domu'), ('nr_mieszkania', 'Numer lokalu'),
                           ('kod_pocztowy', 'Kod pocztowy'), ('miejscowosc', 'Miejscowość'), ('panstwo', 'Kraj (np. PL)')):
            widget = QLineEdit()
            self.partner_details[key] = widget
            wsp_layout.addWidget(QLabel(label))
            wsp_layout.addWidget(widget)


        btn_add_partner = QPushButton("Dodaj wspólnika")
        btn_del_partner = QPushButton("Usuń wspólnika")
        btn_save_partner = QPushButton("Zapisz zaznaczonego")

        wsp_btn_row = QHBoxLayout()
        wsp_btn_row.addWidget(btn_add_partner)
        wsp_btn_row.addWidget(btn_del_partner)
        wsp_btn_row.addWidget(btn_save_partner)
        wsp_layout.addLayout(wsp_btn_row)

        main_layout.addWidget(wsp_box)

        # ============================================================
        # SEKCJA: NOTATKI
        # ============================================================
        not_box = QWidget()
        not_layout = QVBoxLayout(not_box)


        self.notes_table = QTableWidget(0, 3)
        self.notes_table.setHorizontalHeaderLabels(["Treść", "Autor", "Data"])
        self.notes_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.notes_table.setMinimumHeight(200)
        not_layout.addWidget(self.notes_table)

        self.note_edit = QTextEdit()
        self.note_edit.setMinimumHeight(120)
        not_layout.addWidget(QLabel("Nowa notatka:"))
        not_layout.addWidget(self.note_edit)

        btn_add_note = QPushButton("Dodaj notatkę")
        not_layout.addWidget(btn_add_note)

        main_layout.addWidget(not_box)

        # SEKCJA: CZASOMIERZ (zapisana firma, zalogowany pracownik)
        timers_box = None
        if self.firma_id and self.actor_id:
            timers_box = QWidget()
            timers_layout = QVBoxLayout(timers_box)
            self._timer_reads = TaskRunner(self)
            self._timer_rows = None
            self._timer_loading = False
            self.timers_table = QTableWidget(0, 7)
            self.timers_table.setHorizontalHeaderLabels(
                ["Źródło", "Miesiąc", "Początek", "Koniec", "Pracownik", "Dział / opis", "Czas"])
            self.timers_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
            self.timers_table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
            self.timers_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            self.timers_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
            self.timers_table.horizontalHeader().setStretchLastSection(True)
            self.timers_table.setMinimumHeight(350)
            timers_layout.addWidget(self.timers_table)
            self.timers_total = QLabel("")
            timers_layout.addWidget(self.timers_total)
            timers_buttons = QHBoxLayout()
            self._btn_timers_delete = QPushButton("Usuń zaznaczone rekordy")
            self._btn_timers_delete.setEnabled(False)
            btn_timers_refresh = QPushButton("Odśwież")
            timers_buttons.addWidget(self._btn_timers_delete)
            timers_buttons.addWidget(btn_timers_refresh)
            timers_buttons.addStretch()
            timers_layout.addLayout(timers_buttons)
            self._btn_timers_delete.clicked.connect(self._delete_timers)
            btn_timers_refresh.clicked.connect(self._load_timers)
            main_layout.addWidget(timers_box)

        # ============================================================
        # PRZYCISKI ZAPISZ / ANULUJ
        # ============================================================
        btn_save = QPushButton("Zapisz")
        btn_cancel = QPushButton("Anuluj")

        btn_bottom = QHBoxLayout()
        btn_bottom.addStretch()
        btn_bottom.addWidget(btn_save)
        btn_bottom.addWidget(btn_cancel)

        # Each section has its own scroll position; Save/Cancel remain visible.
        self.section_tabs = QTabWidget(self)
        self.section_tabs.setUsesScrollButtons(True)
        root_layout.removeWidget(scroll)
        root_layout.addWidget(self.section_tabs)
        settlements_box = QWidget()
        settlements_layout = QVBoxLayout(settlements_box)
        settlements_layout.addWidget(monthly_group)
        settlements_layout.addWidget(annual_group)
        reset_row = QHBoxLayout()
        self.reset_declarations = QPushButton('Wyzeruj deklaracje (jednorazowo)')
        self.reset_declarations.setToolTip('Usuwa ustawiony zakres rozliczeń miesięcznych i rocznych wszystkich firm. '
                                           'Wymaga potwierdzenia; po wykonaniu pokazuje, ile wpisów usunięto.')
        self.reset_declarations.clicked.connect(self._reset_declarations)
        reset_row.addWidget(self.reset_declarations)
        reset_row.addStretch()
        settlements_layout.addLayout(reset_row)
        billing_box = QWidget()
        billing_layout = QVBoxLayout(billing_box)
        billing_layout.addWidget(QLabel("Adres e-mail do wysyłki faktur"))
        self.inputs["email_faktury"] = QLineEdit()
        self.inputs["email_faktury"].setPlaceholderText("np. invoices@firma.com")
        self.inputs["email_faktury"].setToolTip("Adresy wyłącznie do faktur; kilka adresów oddziel przecinkiem. Dla spółki cywilnej adres do faktur ma pierwszeństwo. Adresy wspólników służą jako zapasowe, gdy spółka nie ma własnego adresu.")
        billing_layout.addWidget(self.inputs["email_faktury"])
        sections_list = [
            # Dane podstawowe: firma, adresy, a na końcu pełnomocnictwa.
            ("Dane podstawowe", [dane_box, adresy_box, pel_box]),
            ("Rozliczenia i deklaracje", [settlements_box]),
            ("Faktury i ceny", [billing_box, cenniki_box, kadry_box]),
            ("Kontakty", [kontakty_box, email_box]),
            ("Wspólnicy", [wsp_box]), ("Notatki", [not_box]),
        ]
        if timers_box is not None:
            sections_list.append(("Czasomierz", [timers_box]))
        self.section_pages = {}
        for label, sections in sections_list:
            page = QWidget()
            page_layout = QVBoxLayout(page)
            for section in sections:
                main_layout.removeWidget(section)
                page_layout.addWidget(section)
            page_layout.addStretch()
            area = QScrollArea()
            area.setWidgetResizable(True)
            area.setFrameShape(QScrollArea.Shape.NoFrame)
            area.setWidget(page)
            self.section_tabs.addTab(area, label)
            self.section_pages[label] = area
        if timers_box is not None:
            self.section_tabs.currentChanged.connect(self._load_timer_tab)
        if "forma_dzialalnosci" in self.inputs:
            self.inputs["forma_dzialalnosci"].currentIndexChanged.connect(
                lambda *_: self._update_partners_visibility())
        self._update_partners_visibility()
        scroll.takeWidget()
        content.deleteLater()
        scroll.deleteLater()
        root_layout.addLayout(btn_bottom)

        # ============================================================
        # LOGIKA PRZYCISKÓW
        # ============================================================
        btn_save.clicked.connect(self._on_save)
        btn_cancel.clicked.connect(self.reject)

        btn_add_contact.clicked.connect(self._add_contact)
        btn_del_contact.clicked.connect(self._delete_contact)
        btn_save_contact.clicked.connect(self._save_selected_contact)

        btn_add_partner.clicked.connect(self._add_partner)
        btn_del_partner.clicked.connect(self._delete_partner)
        btn_save_partner.clicked.connect(self._save_selected_partner)
        self.partners_table.itemSelectionChanged.connect(self._partner_selected)

        btn_add_note.clicked.connect(self._add_note)

        # Kółko myszy przewija formularz, a nie zmienia wartości pól
        self._wheel_filter = _NoWheelFilter(self)
        for widget in self.findChildren((QAbstractSpinBox, QComboBox)):
            widget.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            widget.installEventFilter(self._wheel_filter)

        self.inputs["pesel"].setPlaceholderText("Wymagany dla osoby fizycznej / JDG")

        # ============================================================
        # ŁADOWANIE DANYCH FIRMY
        # ============================================================
        if self.firma_id:
            self._load_company(snapshot['company'] if snapshot is not None else None)
            if not self._deferred_card:
                self._load_contacts()
                self._load_email_filters()
                self._load_partners()
                self._load_notes()
        if self._deferred_card:
            self._card_status = QLabel()
            self._card_status.setWordWrap(True)
            root_layout.insertWidget(root_layout.indexOf(self.section_tabs) + 1, self._card_status)
            self.section_tabs.currentChanged.connect(self._load_secondary_tab)

        for name in ("forma_opodatkowania", "status_vat"):
            self.inputs[name].currentTextChanged.connect(lambda _t: self._refresh_cennik_options())
        self.inputs["glowny_cennik"].activated.connect(lambda _i: self._on_cennik_chosen())

    def _read_section(self, section, done, failed):
        from app.remote.view_reads import company_form_section

        if section in self._card_data:
            done(self._card_data[section])
            return
        if section in self._card_pending:
            self._card_pending[section].append((done, failed))
            return
        self._card_pending[section] = [(done, failed)]
        if section not in self._card_reads:
            self._card_reads[section] = TaskRunner(self)
        company_id, actor_id = self.firma_id, self.actor_id
        options = {'year': self.annual_year.value()} if section == 'filings' else {}

        def loaded(value):
            self._card_data[section] = value
            for callback, _ in self._card_pending.pop(section):
                callback(value)

        def rejected(error):
            for _, callback in self._card_pending.pop(section):
                callback(error)

        self._card_reads[section].submit(lambda: company_form_section(company_id, actor_id, section, **options),
                                         loaded, rejected)

    def _load_secondary_tab(self, index):
        label = self.section_tabs.tabText(index)
        self._card_status.clear()
        if label in self._card_tabs:
            return
        sections = {
            'Kontakty': ('people', 'mail'),
            'Wspólnicy': ('people',),
            'Rozliczenia i deklaracje': ('people', 'filings'),
            'Notatki': ('notes',),
        }.get(label)
        if sections is None:
            return
        page = self.section_pages[label]
        page.setEnabled(False)
        self._card_status.setText('Wczytywanie danych zakładki…')
        pending = set(sections)

        def completed(section, value):
            pending.discard(section)
            if pending or label in self._card_tabs:
                return
            self._card_tabs.add(label)
            if label == 'Kontakty':
                people = self._card_data['people']
                mail = self._card_data['mail']
                self._load_contacts(people['contacts'], people['partners'])
                self.filter_account.blockSignals(True)
                for account in mail['accounts']:
                    self.filter_account.addItem(account['email'], account['id'])
                self.filter_account.blockSignals(False)
                self._load_email_filters(mail['filters'])
                self._show_mail_choices(mail['choices'])
            elif label == 'Wspólnicy':
                self._load_partners(self._card_data['people']['partners'])
            elif label == 'Rozliczenia i deklaracje':
                filings = self._card_data['filings']
                self.monthly_setup.saved = filings['monthly']
                self.monthly_setup.show_month()
                self._annual_codes[(filings['year'], 0)] = filings['annual']
                self._load_partners(self._card_data['people']['partners'])
                self._annual_year_changed(self.annual_year.value())
            else:
                self._load_notes(value)
            page.setEnabled(True)
            if self.section_tabs.currentWidget() is page:
                self._card_status.clear()

        def failed(error):
            if self.section_tabs.currentWidget() is page:
                self._card_status.setText(f'Nie udało się wczytać danych. Otwórz zakładkę ponownie. {error}')

        for section in sections:
            self._read_section(section, lambda value, name=section: completed(name, value), failed)

    # ============================================================
    # CENNIK GŁÓWNY: filtr, sortowanie, autowypełnianie
    # ============================================================
    def _cennik_options(self) -> Dict[str, Dict[str, Any]]:
        if not hasattr(self, "_cennik_cache"):
            self._cennik_cache = {o["klucz"]: o for o in get_ksiegowosc_options()}
        return self._cennik_cache

    def _refresh_cennik_options(self):
        combo = self.inputs["glowny_cennik"]
        current = combo.currentText().strip()
        typ = typ_from_forma(self.inputs["forma_opodatkowania"].currentText())
        vat = vat_flag_from_status(self.inputs["status_vat"].currentText())
        keys = filter_cennik_keys(self._cennik_options().keys(), typ, vat)
        if current and current not in keys:
            keys.insert(0, current)
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("", "")
        for key in keys:
            combo.addItem(key, key)
        combo.setCurrentIndex(max(combo.findText(current), 0))
        combo.blockSignals(False)

    def _fill_prices_from_cennik(self, only_missing: bool):
        option = self._cennik_options().get(self.inputs["glowny_cennik"].currentText().strip())
        if not option:
            return
        info = parse_cennik_key(option["klucz"])
        values = {
            "cena_netto_ksiegowosc": option["netto"],
            "zdrowotna": option["zdrowotna"],
            "cena_ponad_limit": option["ponad_limit"],
        }
        for name, value in values.items():
            widget = self.inputs[name]
            if not only_missing or not widget.value():
                widget.setValue(float(value or 0))
        limit_widget = self.inputs["limit_dokumentow"]
        if info["limit"] is not None and (not only_missing or not limit_widget.value()):
            limit_widget.setValue(info["limit"])

    def _on_cennik_chosen(self):
        self._fill_prices_from_cennik(only_missing=False)

    # ============================================================
    # CEIDG / GUS
    # ============================================================
    def _on_ceidg(self):
        try:
            form = self.inputs["forma_dzialalnosci"].currentText()
            ceidg_fetch(
                self,
                fetch=lambda nip: lookup_company_by_nip(nip, forma_dzialalnosci=form),
                label="Pobierz dane",
                title="Dane firmy",
            )
        except Exception as e:
            logger.warning("Błąd pobierania danych firmy: %s", e)
            QMessageBox.warning(self, "Dane firmy", f"Błąd pobierania danych: {e}")

    def _copy_address(self):
        src = self.addr_copy_from.currentData()
        dst = self.addr_copy_to.currentData()
        if src == dst:
            QMessageBox.information(self, "Adres", "Wybierz dwa różne adresy.")
            return
        for field in ADDR_FIELDS:
            self.inputs[f"{dst}_{field}"].setText(self.inputs[f"{src}_{field}"].text())

    def _is_natural_person(self) -> bool:
        forma = self.inputs["forma_dzialalnosci"].currentText().strip().lower()
        return any(forma.startswith(f.lower()) for f in FORMY_OSOBY_FIZYCZNEJ)

    def _validate(self) -> Optional[str]:
        contract_start = self.inputs["data_rozpoczecia_obslugi"]
        if contract_start.isModified() and (value := contract_start.text().strip()):
            parsed = QDate.fromString(value, "yyyy-MM-dd")
            if not parsed.isValid():
                return "Podaj początek obsługi w formacie RRRR-MM-DD."
        invoice_email = self.inputs["email_faktury"].text().strip()
        if invoice_email:
            from app.invoices.invoice_delivery import parse_recipients
            try:
                parse_recipients(invoice_email)
            except ValueError as exc:
                return str(exc)
        if not self.inputs["nazwa"].text().strip():
            return "Podaj nazwę firmy."
        if self._is_natural_person():
            pesel = self.inputs["pesel"].text().strip()
            if not pesel:
                return "PESEL jest wymagany dla jednoosobowej działalności gospodarczej."
            if not (pesel.isdigit() and len(pesel) == 11):
                return "PESEL musi składać się z 11 cyfr."
        return None

    # ============================================================
    # ZBIERANIE PAYLOADU
    # ============================================================
    def _collect_payload(self) -> Dict[str, Any]:
        self._annual_selection_changed()
        payload = {}

        if self.firma_id:
            payload["id"] = self.firma_id

        for key, widget in self.inputs.items():
            if isinstance(widget, QLineEdit):
                payload[key] = widget.text().strip()
            elif isinstance(widget, QTextEdit):
                payload[key] = widget.toPlainText().strip()
            elif isinstance(widget, QSpinBox):
                payload[key] = widget.value()
            elif isinstance(widget, QDoubleSpinBox):
                payload[key] = widget.value()
            elif isinstance(widget, QComboBox):
                if key in ("ksiegowa_id", "kadrowa_id"):
                    payload[key] = int(widget.currentData() or 0)
                elif key in ("uop_cennik", "uz_cennik", "uod_cennik"):
                    payload[key] = widget.currentData() or ""
                else:
                    payload[key] = widget.currentText()
            elif isinstance(widget, QCheckBox):
                if key in self._GLOBAL_DEFAULTS:
                    # zgodne z ustawieniem globalnym = brak nadpisania (NULL)
                    checked = widget.isChecked()
                    payload[key] = None if checked == self._checkbox_default(key) else int(checked)
                else:
                    payload[key] = 1 if widget.isChecked() else 0
        # Only current-year selections update defaults; other years are stored separately.
        if date.today().year in self._annual_edits:
            selected = self._annual_edits[date.today().year]
            payload["roczne_deklaracje"] = json.dumps(selected, ensure_ascii=False)
            payload["rozliczenie_roczne"] = next((c for c in selected if c in ROZLICZENIE_ROCZNE), "")
            payload["deklaracje_dodatkowe"] = ", ".join(c for c in selected if c != payload["rozliczenie_roczne"])
        registry = getattr(self, "_last_ceidg_raw", {})
        if registry.get("wspolnicy_ceidg"):
            from app.utils.nip import normalize_nip
            try:
                if normalize_nip(payload.get("nip")) == normalize_nip(registry["nip"]):
                    payload["wspolnicy_ceidg"] = registry["wspolnicy_ceidg"]
            except ValueError:
                pass
        return payload

    def _add_declaration_checkbox(self, code, row=None, column=0):
        label, description = DECLARATION_DETAILS.get(code, (code, "Wcześniej zapisana deklaracja firmy."))
        check = QCheckBox(label)
        check.setToolTip(description)
        if row is None:
            row = self._annual_next_row
            self._annual_next_row += 1
        self.annual_layout.addWidget(check, row, column)
        self.declaration_checks[code] = check
        check.toggled.connect(self._annual_selection_changed)

    def _annual_selection_changed(self, *_):
        if not self._annual_loading:
            selected = [code for code, check in self.declaration_checks.items() if check.isChecked()]
            owner_id = self.annual_owner.currentData() or 0
            if owner_id:
                self._owner_annual_edits[(self._annual_displayed_year, owner_id)] = selected
            else:
                self._annual_edits[self._annual_displayed_year] = selected

    def _annual_year_changed(self, year):
        self._annual_displayed_year = year
        from app.db.dao_year_end import get_company_year_declarations
        owner_id = self.annual_owner.currentData() or 0
        from app.db.dao_year_end import get_owner_year_declarations
        selected = self._owner_annual_edits.get((year, owner_id)) if owner_id else self._annual_edits.get(year)
        if selected is None:
            selected = self._annual_codes.get((year, owner_id))
        if selected is not None or not self.firma_id:
            if hasattr(self, '_annual_reads'):
                self._annual_reads.invalidate()
            self._show_annual_selection(selected or [])
            for check in self.declaration_checks.values():
                check.setEnabled(True)
            return
        company_id = self.firma_id

        def read():
            return (get_owner_year_declarations(company_id, year, owner_id) if owner_id
                    else get_company_year_declarations(company_id, year))

        if not self._deferred_card:
            self._show_annual_selection(read())
            return
        if not hasattr(self, '_annual_reads'):
            self._annual_reads = TaskRunner(self)
        for check in self.declaration_checks.values():
            check.setEnabled(False)

        def loaded(codes):
            self._annual_codes[(year, owner_id)] = codes
            self._show_annual_selection(codes)
            for check in self.declaration_checks.values():
                check.setEnabled(True)

        self._annual_reads.submit(read, loaded, lambda error: self._card_status.setText(
            f'Nie udało się wczytać deklaracji rocznych. {error}'))

    def _show_annual_selection(self, selected):
        self._annual_loading = True
        try:
            for code in selected:
                if code not in self.declaration_checks:
                    self._add_declaration_checkbox(code)
            for code, check in self.declaration_checks.items():
                check.setChecked(code in selected)
        finally:
            self._annual_loading = False

    def _load_declaration_checkboxes(self, data):
        self._annual_year_changed(self.annual_year.value())

    def _load_email_filters(self, rows=None):
        if rows is None:
            rows = get_email_filters_for_company(self.firma_id)
        self.email_filters_table.setRowCount(0)
        for rule in rows:
            row = self.email_filters_table.rowCount()
            self.email_filters_table.insertRow(row)
            self.email_filters_table.setItem(row, 0, QTableWidgetItem(rule.get("od") or rule.get("nadawca_zawiera") or ""))
            self.email_filters_table.setItem(row, 1, QTableWidgetItem(rule.get("konto_email", "")))
            from app.email.email_helpers import friendly_folder_name
            self.email_filters_table.setItem(row, 2, QTableWidgetItem(friendly_folder_name(rule.get("folder_docelowy", ""))))
            self.email_filters_table.item(row, 0).setData(Qt.ItemDataRole.UserRole, rule["id"])

    def _reload_filter_folders(self, folders=None):
        from app.email.email_helpers import friendly_folder_name
        from app.email.email_sync import selectable_folder_names
        account_id = self.filter_account.currentData()
        if folders is None:
            folders = selectable_folder_names(int(account_id)) if account_id is not None else []
        names = sorted({friendly_folder_name(name) for name in folders} - {''}, key=str.casefold)
        self.filter_folder.clear()
        self.filter_folder.addItems(names)
        self.filter_folder.setCurrentIndex(-1)
        self.filter_folder.setEditText("")

    def _reload_filter_senders(self, available=None, contacts=None):
        current = self.filter_sender.currentText()
        addresses = set(get_known_sender_addresses(self.filter_account.currentData()) if available is None else available)
        if self.firma_id:
            for contact in get_contacts(self.firma_id) if contacts is None else contacts:
                email = (contact.get("email") or "").strip().lower()
                if "@" in email:
                    addresses.add(email)
        self.filter_sender.clear()
        self.filter_sender.addItems(sorted(addresses))
        self.filter_sender.setEditText(current)

    def _load_mail_choices(self, *_):
        from app.remote.view_reads import company_form_section
        if not hasattr(self, '_mail_choice_reads'):
            self._mail_choice_reads = TaskRunner(self)
        account = self.filter_account.currentData()
        self._mail_choice_reads.invalidate()
        if account is None:
            self._show_mail_choices({'senders': [], 'folders': []})
        else:
            self._reload_filter_folders([])
            company_id, actor_id = self.firma_id, self.actor_id
            self._mail_choice_reads.submit(
                lambda: company_form_section(company_id, actor_id, 'mail_choices', account_id=account),
                self._show_mail_choices,
                lambda error: self._card_status.setText(f'Nie udało się wczytać folderów lub nadawców. {error}'))

    def _show_mail_choices(self, value):
        contacts = self._card_data.get('people', {}).get('contacts', [])
        self._reload_filter_senders(value['senders'], contacts)
        self._reload_filter_folders(value['folders'])

    def _ensure_company_saved(self) -> bool:
        """Nowa firma musi istnieć w bazie, zanim dodamy do niej wspólników, kontakty i filtry."""
        if self.firma_id:
            return True
        error = self._validate()
        if error:
            QMessageBox.warning(
                self, "Firma", f"Aby dodać pozycję, najpierw uzupełnij dane firmy.\n{error}"
            )
            return False
        try:
            self.firma_id = save_company(self._collect_payload(), actor_id=self.actor_id)
        except Exception as e:
            logger.exception("Błąd zapisu firmy")
            QMessageBox.critical(self, "Firma", f"Nie udało się zapisać firmy: {e}")
            return False
        return True

    def _add_company_email_filter(self):
        if not self._ensure_company_saved():
            return
        sender = self.filter_sender.currentText().strip()
        folder = self.filter_folder.currentText().strip()
        if not folder and "@" in sender:
            folder = sender.rsplit("@", 1)[1].strip().lower()
        if not folder:
            folder = self.inputs["nazwa_skrocona"].text().strip()
        account_id = self.filter_account.currentData()
        if not sender or account_id is None or not folder:
            QMessageBox.information(
                self, "Filtr email", "Wybierz konto i nadawcę oraz podaj folder docelowy."
            )
            return
        add_email_filter(
            int(account_id), self.firma_id, sender, None, None, None, None,
            folder, 0, 0, 1,
        )
        self.filter_sender.setEditText("")
        self.filter_folder.setCurrentIndex(-1)
        self.filter_folder.setEditText("")

    def _delete_company_email_filter(self):
        row = self.email_filters_table.currentRow()
        if row < 0 or not self.firma_id:
            return
        item = self.email_filters_table.item(row, 0)
        filter_id = item.data(Qt.ItemDataRole.UserRole) if item else None
        if filter_id:
            delete_email_filter_for_company(int(filter_id), self.firma_id)
            self._load_email_filters()

    # ============================================================
    # ZAPIS
    # ============================================================
    # ============================================================
    # PEL / UPL
    # ============================================================
    def _populate_pelnomocnictwa(self, employees, granted=None):
        if granted is None:
            granted = get_pelnomocnictwa(self.firma_id) if self.firma_id else {}
        self._original_authorizations = {typ: set(granted.get(typ, [])) for typ in ("PEL", "UPL")}
        self.pel_table.setRowCount(len(employees))
        for row, emp in enumerate(employees):
            name_item = QTableWidgetItem(f"{emp['imie']} {emp['nazwisko']}")
            name_item.setData(Qt.ItemDataRole.UserRole, emp["id"])
            self.pel_table.setItem(row, 0, name_item)
            for col, typ in ((1, "PEL"), (2, "UPL")):
                item = QTableWidgetItem()
                item.setFlags(
                    Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable
                )
                item.setCheckState(
                    Qt.CheckState.Checked
                    if emp["id"] in granted.get(typ, [])
                    else Qt.CheckState.Unchecked
                )
                self.pel_table.setItem(row, col, item)

    def _save_pelnomocnictwa(self):
        changes = []
        for row in range(self.pel_table.rowCount()):
            emp_id = self.pel_table.item(row, 0).data(Qt.ItemDataRole.UserRole)
            for col, typ in ((1, "PEL"), (2, "UPL")):
                checked = self.pel_table.item(row, col).checkState() == Qt.CheckState.Checked
                if checked != (emp_id in self._original_authorizations[typ]):
                    changes.append((typ, emp_id, checked))
        if changes:
            update_pelnomocnictwa(self.firma_id, changes)
            for typ, employee_id, checked in changes:
                current = self._original_authorizations[typ]
                if checked:
                    current.add(employee_id)
                else:
                    current.discard(employee_id)

    def _on_save(self):
        error = self._validate()
        if error:
            QMessageBox.warning(self, "Firma", error)
            return
        payload = self._collect_payload()
        try:
            self.firma_id = save_company(payload, actor_id=self.actor_id)
            self.monthly_setup.persist(self.firma_id, self.actor_id)
            from app.db.dao_year_end import save_company_year_declarations
            save_company_year_declarations(self.firma_id, self._annual_edits, self.actor_id)
            from app.db.dao_year_end import save_owner_year_declarations
            save_owner_year_declarations(self.firma_id, self._owner_annual_edits, self.actor_id)
            self._save_pelnomocnictwa()
            self._sync_contact_email_filters()
            self.accept()
        except Exception as e:
            logger.exception("Błąd zapisu firmy")
            QMessageBox.critical(self, "Firma", f"Nie udało się zapisać firmy: {e}")

    @staticmethod
    def _set_combo_value(key: str, widget: QComboBox, val) -> None:
        if val is None:
            return
        if key in ("ksiegowa_id", "kadrowa_id"):
            idx = widget.findData(int(val or 0))
            widget.setCurrentIndex(max(idx, 0))
            return
        text = str(val)
        if key in ("uop_cennik", "uz_cennik", "uod_cennik"):
            idx = widget.findData(text)
            if idx < 0:
                widget.addItem(text, text)  # Zachowaj historyczny klucz spoza cennika
                idx = widget.findData(text)
        else:
            if text and widget.findText(text) < 0:
                widget.addItem(text, text)
            idx = widget.findText(text)
        if idx >= 0:
            widget.setCurrentIndex(idx)

    # ============================================================
    # ŁADOWANIE DANYCH
    # ============================================================
    def _load_company(self, data=None):
        data = get_company(self.firma_id) if data is None else data
        if not data:
            return

        # Kolumny DB (miasto, adres_koresp_..., adres_zam_...) mają
        # inne nazwy niż pola formularza (dz_..., ko_..., zam_...).
        # Bez mapowania ponowne otwarcie pokazuje puste adresy, a kolejny
        # zapis formularza może nadpisać istniejące adresy pustymi danymi.
        data = self._payload_to_form_keys(data)
        if not self._deferred_card:
            self._load_declaration_checkboxes(data)

        for key, widget in self.inputs.items():
            val = data.get(key)
            if isinstance(widget, QLineEdit):
                widget.setText(str(val or ""))
            elif isinstance(widget, QTextEdit):
                widget.setPlainText(str(val or ""))
            elif isinstance(widget, QSpinBox):
                widget.setValue(int(val or (7 if key == "dzien_dostarczania_dokumentow" else 0)))
            elif isinstance(widget, QDoubleSpinBox):
                widget.setValue(float(val or 0))
            elif isinstance(widget, QComboBox):
                self._set_combo_value(key, widget, val)
            elif isinstance(widget, QCheckBox):
                default = self._cash_default if key == 'metoda_kasowa' else self._checkbox_default(key)
                widget.setChecked(bool(val) if val is not None else default)
        self._refresh_cennik_options()
        self._fill_prices_from_cennik(only_missing=True)

    @staticmethod
    def _payload_to_form_keys(payload: Dict[str, Any]) -> Dict[str, Any]:
        """Klucze z importu (kolumny bazy) -> klucze pól formularza."""
        out = dict(payload)
        address_map = {
            "dz": {"miasto": "miasto", "kod": "kod_pocztowy", "ulica": "ulica",
                   "budynek": "adres_budynek", "lokal": "adres_lokal",
                   "wojewodztwo": "wojewodztwo", "powiat": "powiat",
                   "gmina": "gmina", "kraj": "kraj"},
            "ko": {f: f"adres_koresp_{c}" for f, c in (
                ("miasto", "miasto"), ("kod", "kod_pocztowy"), ("ulica", "ulica"),
                ("budynek", "budynek"), ("lokal", "lokal"), ("wojewodztwo", "wojewodztwo"),
                ("powiat", "powiat"), ("gmina", "gmina"), ("kraj", "kraj"))},
            "zam": {f: f"adres_zam_{c}" for f, c in (
                ("miasto", "miasto"), ("kod", "kod_pocztowy"), ("ulica", "ulica"),
                ("budynek", "budynek"), ("lokal", "lokal"), ("wojewodztwo", "wojewodztwo"),
                ("powiat", "powiat"), ("gmina", "gmina"), ("kraj", "kraj"))},
        }
        for prefix, fields in address_map.items():
            for field, source in fields.items():
                if payload.get(source) not in (None, ""):
                    out.setdefault(f"{prefix}_{field}", payload[source])
        person = str(payload.get("osoba_kontaktowa") or "").strip()
        first, _, last = person.partition(" ")
        out.setdefault("kont_imie", first)
        out.setdefault("kont_nazwisko", last.strip())
        out.setdefault("kont_email", payload.get("adres_email") or "")
        out.setdefault("kont_tel", payload.get("nr_telefonu") or "")
        return out

    # ============================================================
    # ŁADOWANIE DANYCH Z PAYLOADU (IMPORT WIZARD)
    # ============================================================
    def _load_company_from_payload(self, payload: Dict[str, Any]):
        if not self.inputs:
            self._pending_import_payload = dict(payload)
            return
        """
        Ładuje dane z payloadu wygenerowanego przez importer.
        Payload zawiera tylko podstawowe pola — reszta zostaje pusta.
        """
        payload = self._payload_to_form_keys(payload)
        for key, widget in self.inputs.items():
            val = payload.get(key)

            if isinstance(widget, QLineEdit):
                widget.setText(str(val or ""))

            elif isinstance(widget, QTextEdit):
                widget.setPlainText(str(val or ""))

            elif isinstance(widget, QSpinBox):
                try:
                    widget.setValue(int(val or (7 if key == "dzien_dostarczania_dokumentow" else 0)))
                except Exception:
                    widget.setValue(7 if key == "dzien_dostarczania_dokumentow" else 0)

            elif isinstance(widget, QDoubleSpinBox):
                try:
                    widget.setValue(float(val or 0))
                except Exception:
                    widget.setValue(0.0)

            elif isinstance(widget, QComboBox):
                self._set_combo_value(key, widget, val)


            elif isinstance(widget, QCheckBox):
                widget.setChecked(bool(val) if val is not None else self._checkbox_default(key))

        self._refresh_cennik_options()
        self._fill_prices_from_cennik(only_missing=True)

    # ============================================================
    def _load_contacts(self, contacts=None, partners=None):
        if not self.firma_id:
            return
        # Kontakty i wspólnicy to jedna lista osób; wiersz wspólnika jest tylko do odczytu tutaj.
        from app.db.dao_companies import get_partners, partner_contacts
        contacts = get_contacts(self.firma_id) if contacts is None else contacts
        partners = get_partners(self.firma_id) if partners is None else partners
        if self._deferred_card:
            self._card_data['people'] = {'contacts': contacts, 'partners': partners}
        rows = contacts + partner_contacts(self.firma_id, contacts, partners)
        self.contacts_table.setRowCount(0)
        for r in rows:
            row = self.contacts_table.rowCount()
            self.contacts_table.insertRow(row)
            for col, key in enumerate(["imie", "nazwisko", "email", "telefon", "rola"]):
                self.contacts_table.setItem(row, col, QTableWidgetItem(str(r.get(key) or "")))
            item = self.contacts_table.item(row, 0)
            item.setData(Qt.ItemDataRole.UserRole, r.get("id"))
            item.setData(Qt.ItemDataRole.UserRole + 1, r.get("partner_id"))
            if r.get("from_partner"):
                item.setToolTip("Wspólnik — dane osobowe edytuj w zakładce Wspólnicy.")

    def _add_contact(self):
        if not self._ensure_company_saved():
            return
        payload = {
            "firma_id": self.firma_id,
            "imie": self.inputs["kont_imie"].text().strip(),
            "nazwisko": self.inputs["kont_nazwisko"].text().strip(),
            "email": self.inputs["kont_email"].text().strip(),
            "telefon": self.inputs["kont_tel"].text().strip(),
            "rola": self.inputs["kont_rola"].text().strip(),
        }
        if not any(payload[k] for k in ("imie", "nazwisko", "email", "telefon")):
            QMessageBox.information(self, "Kontakty", "Wpisz dane kontaktu.")
            return
        save_contact(self.firma_id, payload)
        for key in ("kont_imie", "kont_nazwisko", "kont_email", "kont_tel", "kont_rola"):
            self.inputs[key].clear()
        self._sync_contact_email_filters()
        self._load_contacts()
        self._load_email_filters()
        self._reload_filter_senders()

    def _delete_contact(self):
        row = self.contacts_table.currentRow()
        if row < 0:
            return
        cell = self.contacts_table.item(row, 0)
        contact_id = cell.data(Qt.ItemDataRole.UserRole)
        partner_id = cell.data(Qt.ItemDataRole.UserRole + 1)
        if partner_id:
            if QMessageBox.question(
                    self, "Kontakty",
                    "Ten wiersz to wspólnik. Usunąć tylko jego e-mail i telefon? "
                    "Wspólnik pozostanie w zakładce Wspólnicy.",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
            from app.db.dao_companies import delete_people_contact
            delete_people_contact(self.firma_id, partner_id=int(partner_id))
        elif contact_id:
            delete_contact(int(contact_id))
        self._load_contacts()

    def _save_selected_contact(self):
        row = self.contacts_table.currentRow()
        if row < 0:
            return
        cell = self.contacts_table.item(row, 0)
        payload = {
            "firma_id": self.firma_id,
            "imie": self.contacts_table.item(row, 0).text(),
            "nazwisko": self.contacts_table.item(row, 1).text(),
            "email": self.contacts_table.item(row, 2).text(),
            "telefon": self.contacts_table.item(row, 3).text(),
            "rola": self.contacts_table.item(row, 4).text(),
        }
        contact_id = cell.data(Qt.ItemDataRole.UserRole)
        partner_id = cell.data(Qt.ItemDataRole.UserRole + 1)
        if partner_id:
            # Wspólnik: imię i nazwisko są edytowane w swoim formularzu, tu tylko dane kontaktowe.
            payload["partner_id"] = int(partner_id)
            payload.pop("imie", None)
            payload.pop("nazwisko", None)
            from app.db.dao_companies import save_people_contact
            try:
                save_people_contact(self.firma_id, payload)
            except ValueError as error:
                QMessageBox.warning(self, "Kontakty", str(error))
                return
            self._load_partners()
        elif contact_id:
            payload["id"] = int(contact_id)
            save_contact(self.firma_id, payload)
        else:
            save_contact(self.firma_id, payload)
        self._sync_contact_email_filters()
        self._load_contacts()

    def _sync_contact_email_filters(self):
        company = get_company(self.firma_id) or {}
        folder_name = (
            company.get("nazwa_skrocona")
            or self.inputs["nazwa_skrocona"].text().strip()
            or company.get("nazwa")
            or self.inputs["nazwa"].text().strip()
            or str(self.firma_id)
        )
        ensure_contact_email_filters(self.firma_id, folder_name)

    # ============================================================
    # WSPÓLNICY
    # ============================================================
    def _reset_declarations(self):
        """Jednorazowe wyzerowanie zakresu rozliczeń: miesięcznego i rocznego."""
        if not QMessageBox.question(
                self, 'Wyzerowanie deklaracji',
                'Usunąć ustawiony zakres rozliczeń miesięcznych i deklaracji rocznych '
                'WSZYSTKICH firm?\n\nDokumenty, faktury, kontakty i dane firm zostają bez zmian. '
                'Tej operacji nie można cofnąć.') == QMessageBox.StandardButton.Yes:
            return
        from app.companies.checking_obligations import reset_obligations
        from app.db.dao_year_end import reset_annual_declarations
        try:
            monthly = reset_obligations(self.actor_id)
            annual = reset_annual_declarations(self.actor_id)
        except Exception as error:  # pokazujemy powód zamiast cichego braku zmiany
            QMessageBox.critical(self, 'Wyzerowanie deklaracji', f'Nie udało się wyzerować: {error}')
            return
        QMessageBox.information(
            self, 'Wyzerowane',
            'Wyzerowanie zakończone.\n\n'
            f'Zakres miesięczny: {monthly} firm (usunięte ręczne ustawienia).\n'
            f'Deklaracje roczne: {annual["zlozenia"]} złożeń, {annual["upo"]} numerów UPO, '
            f'{annual["wybor_firm"]} wyborów firmy, {annual["wybor_wspolnikow"]} wyborów wspólników.\n\n'
            'Zakres domyślny policzy się ponownie z danych rejestrowych firmy.')
        try:
            self.monthly_setup.saved = {}
            self.monthly_setup.edits = {}
            self.monthly_setup.show_month()
            self._annual_edits.clear()
            self._owner_annual_edits.clear()
            self._annual_codes.clear()
            self._annual_year_changed(self.annual_year.value())
        except Exception:
            pass

    def _update_partners_visibility(self):
        """Wspólnicy tylko tam, gdzie prawo ich przewiduje: spółki, nie JDG."""
        from app.companies.identities import has_partners
        page = getattr(self, 'section_pages', {}).get('Wspólnicy')
        if page is None:
            return
        forma = (self.inputs["forma_dzialalnosci"].currentText() if "forma_dzialalnosci" in self.inputs
                 else '')
        visible = has_partners({'forma_dzialalnosci': forma})
        index = self.section_tabs.indexOf(page)
        if index >= 0:
            self.section_tabs.setTabVisible(index, visible)

    def _load_partners(self, rows=None):
        self._update_partners_visibility()
        if not self.firma_id:
            return

        rows = get_partners(self.firma_id) if rows is None else rows
        if self._deferred_card and 'people' in self._card_data:
            self._card_data['people']['partners'] = rows
        selected_owner = self.annual_owner.currentData()
        owner_ids = {owner["id"] for owner in rows}
        self._owner_annual_edits = {
            key: value for key, value in self._owner_annual_edits.items()
            if key[1] in owner_ids
        }
        self.annual_owner.blockSignals(True)
        self.annual_owner.clear()
        self.annual_owner.addItem("Firma", 0)
        for owner in rows:
            name = " ".join(filter(None, (owner.get("imie_pierwsze"), owner.get("nazwisko")))) or f"Wspólnik #{owner['id']}"
            self.annual_owner.addItem(name, owner["id"])
        self.annual_owner.setCurrentIndex(max(0, self.annual_owner.findData(selected_owner)))
        self.annual_owner.blockSignals(False)
        if self.annual_owner.currentData() != selected_owner:
            self._annual_year_changed(self.annual_year.value())
        self.partners_table.setRowCount(0)

        for r in rows:
            row = self.partners_table.rowCount()
            self.partners_table.insertRow(row)
            for col, key in enumerate(
                    ["imie_pierwsze", "imie_drugie", "nazwisko", "procent"]
            ):
                self.partners_table.setItem(
                    row,
                    col,
                    QTableWidgetItem(
                        str(r.get(key) or "")))

            self.partners_table.item(row,0).setData(Qt.ItemDataRole.UserRole, r.get("id"))

    def _add_partner(self):

        if not self._ensure_company_saved():
            return

        if not self._validate_partner_percent():
            return

        payload = {
            "imie_pierwsze": self.partner_imie1.text().strip(),
            "imie_drugie": self.partner_imie2.text().strip(),
            "nazwisko": self.partner_nazwisko.text().strip(),
            "procent": self.partner_procent.value(),
        }
        if not payload["imie_pierwsze"] and not payload["nazwisko"]:
            QMessageBox.information(self, "Wspólnicy", "Podaj imię lub nazwisko wspólnika.")
            return

        payload.update({key: w.text().strip() for key, w in self.partner_details.items()})
        try:
            self._validate_partner_identity(payload)
        except ValueError as error:
            QMessageBox.warning(self, 'Wspólnik', str(error))
            return
        save_partner(self.firma_id, payload)

        self.partner_imie1.clear()
        self.partner_imie2.clear()
        self.partner_nazwisko.clear()
        self.partner_procent.setValue(0)
        for widget in self.partner_details.values():
            widget.clear()

        self._load_partners()

    def _delete_partner(self):
        row = self.partners_table.currentRow()
        if row < 0:
            return
        partner_id = self.partners_table.item(row, 0).data(Qt.ItemDataRole.UserRole)
        if partner_id is not None:
            delete_partner(partner_id)
        self.edited_partner_id = None
        self._load_partners()

    def _save_selected_partner(self):

        if not self.firma_id:
            return

        if self.edited_partner_id is None:
            QMessageBox.information(
                self,
                "Wspólnicy",
                "Wybierz wspólnika z listy."
            )
            return

        if not self._validate_partner_percent(
                self.edited_partner_id
        ):
            return

        payload = {
            "id": self.edited_partner_id,
            "imie_pierwsze": self.partner_imie1.text().strip(),
            "imie_drugie": self.partner_imie2.text().strip(),
            "nazwisko": self.partner_nazwisko.text().strip(),
            "procent": self.partner_procent.value(),
        }

        payload.update({key: w.text().strip() for key, w in self.partner_details.items()})
        try:
            self._validate_partner_identity(payload)
        except ValueError as error:
            QMessageBox.warning(self, 'Wspólnik', str(error))
            return
        save_partner(self.firma_id, payload)

        self._load_partners()

    def _partner_selected(self):

        row = self.partners_table.currentRow()

        if row < 0:
            return

        self.edited_partner_id = self.partners_table.item(row,0).data(Qt.ItemDataRole.UserRole)
        person = next((p for p in get_partners(self.firma_id) if p['id'] == self.edited_partner_id), {})
        for key, widget in self.partner_details.items():
            widget.setText(str(person.get(key) or ''))


        self.partner_imie1.setText(
            self.partners_table.item(row,0).text())

        self.partner_imie2.setText(
            self.partners_table.item(row,1).text())

        self.partner_nazwisko.setText(
            self.partners_table.item(row,2).text())

        try:
            self.partner_procent.setValue(
                float(self.partners_table.item(row,3).text()))
        except Exception:
            self.partner_procent.setValue(0)

    def _validate_partner_identity(self, payload):
        from app.companies.identities import is_civil
        from app.db.dao_companies import get_company
        import re
        civil = is_civil(get_company(self.firma_id) or {})
        for key, size in (('nip', 10), ('pesel', 11)):
            value = re.sub(r'[-\s]', '', str(payload.get(key) or ''))
            if (civil or value) and not re.fullmatch('[0-9]{' + str(size) + '}', value):
                raise ValueError(f'Uzupełnij {key.upper()} wspólnika ({size} cyfr).')
            payload[key] = value

    def _validate_partner_percent(
            self,
            current_partner_id=None,
    ):

        total = 0.0

        rows = get_partners(self.firma_id)

        for row in rows:

            rid = row.get("id")

            if (
                    current_partner_id is not None
                    and rid == current_partner_id
            ):
                continue

            try:
                total += float(
                    row.get("procent") or 0
                )
            except Exception:
                logger.warning("Zignorowany błąd", exc_info=True)

        total += self.partner_procent.value()

        if total > 100:
            QMessageBox.warning(
                self,
                "Wspólnicy",
                (
                    f"Suma udziałów przekracza 100%.\n"
                    f"Obecnie byłoby: {total:.2f}%"
                ),
            )
            return False

        return True

    # ============================================================
    # CZASOMIERZ
    # ============================================================
    @staticmethod
    def _format_duration(seconds: int) -> str:
        hours, rest = divmod(max(0, int(seconds)), 3600)
        return f"{hours}:{rest // 60:02d}:{rest % 60:02d}"

    def _load_timer_tab(self, index):
        if (self.section_tabs.widget(index) is self.section_pages["Czasomierz"]
                and self._timer_rows is None and not self._timer_loading):
            self._load_timers()

    def _load_timers(self):
        from app.db.dao_timers import list_company_timers
        company_id = self.firma_id
        self._timer_loading = True
        self._btn_timers_delete.setEnabled(False)
        self.timers_total.setText("Wczytywanie zapisów czasu…")
        self.timers_total.setToolTip("")
        self._timer_reads.submit(lambda: list_company_timers(company_id), self._render_timers, self._timer_read_failed)

    def _timer_read_failed(self, exc):
        self._timer_loading = False
        self.timers_total.setText("Nie udało się wczytać zapisów czasu.")
        self.timers_total.setToolTip(str(exc))

    def _render_timers(self, rows):
        from app.db.dao_timers import SOURCE_IMPORT
        self._timer_loading = False
        self._timer_rows = rows
        self.timers_table.setRowCount(0)
        self.timers_table.setRowCount(len(rows))
        for row, entry in enumerate(rows):
            source = "Import" if entry["zrodlo"] == SOURCE_IMPORT else "Stoper"
            description = " — ".join(filter(None, [entry["dzial"], entry["opis"]]))
            for col, text in enumerate([source, entry["miesiac"], entry["start"], entry["koniec"],
                                        entry["pracownik"], description, self._format_duration(entry["sekundy"])]):
                self.timers_table.setItem(row, col, QTableWidgetItem(str(text)))
        total = sum(entry["sekundy"] for entry in rows)
        self.timers_total.setText(f"Rekordów: {len(rows)}, łączny czas: {self._format_duration(total)}")
        self._btn_timers_delete.setEnabled(bool(rows))

    def _delete_timers(self):
        from app.db.dao_timers import delete_company_timers
        if not self._btn_timers_delete.isEnabled():
            return
        selected = sorted({index.row() for index in self.timers_table.selectedIndexes()})
        if not selected:
            QMessageBox.information(self, "Czasomierz", "Zaznacz rekordy do usunięcia.")
            return
        items = [(self._timer_rows[row]["zrodlo"], self._timer_rows[row]["id"]) for row in selected]
        seconds = sum(self._timer_rows[row]["sekundy"] for row in selected)
        answer = QMessageBox.question(
            self, "Usuń rekordy czasu",
            f"Usunąć zaznaczone rekordy ({len(items)}, łącznie {self._format_duration(seconds)})?\n\n"
            "Czas stopera zostanie odjęty od sumy w widoku miesięcznym. "
            "Pozycji faktur dodanych ze stopera ta operacja nie zmienia.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            delete_company_timers(self.firma_id, items, self.actor_id)
        except Exception as exc:
            QMessageBox.critical(self, "Czasomierz", f"Nie udało się usunąć rekordów: {exc}")
            return
        self._load_timers()

    # ============================================================
    # NOTATKI
    # ============================================================
    def _load_notes(self, rows=None):
        if not self.firma_id:
            return
        rows = get_notes_for_company(self.firma_id) if rows is None else rows
        self.notes_table.setRowCount(0)
        for r in rows:
            row = self.notes_table.rowCount()
            self.notes_table.insertRow(row)
            for col, key in enumerate(["tresc", "autor_nazwa", "data_utworzenia"]):
                self.notes_table.setItem(row, col, QTableWidgetItem(str(r.get(key) or "")))
        self.notes_table.resizeRowsToContents()

    def _add_note(self):
        text = self.note_edit.toPlainText().strip()
        if not text:
            return
        if not self.firma_id:
            QMessageBox.information(
                self, "Notatki", "Zapisz firmę, aby móc dodawać notatki.")
            return
        save_company_note(self.firma_id, text, self.actor_id)
        self.note_edit.clear()
        self._load_notes()
