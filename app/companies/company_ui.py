# app/companies/company_ui.py
import logging
from copy import deepcopy
from threading import Event, Lock
from time import monotonic
from typing import List, Dict, Any, Optional

from PyQt6.QtWidgets import (
    QAbstractItemView,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QComboBox,
    QHeaderView,
    QTabWidget,
    QMessageBox,
)
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QBrush, QColor

from app.companies.company_names import company_display_name
from app.config import get_database, get_schema
from app.utils.background import TaskRunner
from app.utils.item_table import ItemTable
from app.widgets.flow_layout import FlowLayout
from app.utils.table_records import TableRecord
from app.db.dao_companies import (
    get_companies_filtered,
    delete_company,
    set_company_status,
)
from app.companies.company_form import CompanyForm


class _BackupMetadataCache:
    """Short-lived metadata shared by searches, without caching company rows."""
    def __init__(self, ttl=30):
        self._ttl = ttl
        self._lock = Lock()
        self._revision = 0
        self._cached = None
        self._flights = {}

    def invalidate(self):
        with self._lock:
            self._revision += 1
            self._cached = None

    def read(self, scope, load):
        while True:
            with self._lock:
                if self._cached is not None:
                    cached_scope, expires, value = self._cached
                    if cached_scope == scope and monotonic() < expires:
                        return value
                key = (scope, self._revision)
                ready = self._flights.get(key)
                owner = ready is None
                if owner:
                    ready = self._flights[key] = Event()
            if not owner:
                ready.wait()
                continue
            try:
                value = load()
                with self._lock:
                    if self._revision == key[1]:
                        self._cached = (scope, monotonic() + self._ttl, value)
                return value
            finally:
                with self._lock:
                    self._flights.pop(key, None)
                    ready.set()


class CompanyUI(QWidget):
    def __init__(self, pracownik_id: int, parent=None, *, defer_load=False):
        super().__init__(parent)
        self.pracownik_id = pracownik_id
        self._reads = TaskRunner(self)
        self._backup_metadata_cache = _BackupMetadataCache()
        self._last_table_data = None
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self.refresh_async)
        self.setWindowTitle("Firmy")
        self.resize(1100, 700)

        from app.companies.accounting_records_ui import AccountingRecordsPage

        tabs = QTabWidget(self)
        QVBoxLayout(self).addWidget(tabs)
        companies = QWidget()
        tabs.addTab(companies, 'Firmy')
        tabs.addTab(AccountingRecordsPage(pracownik_id), 'Kartoteki')
        layout = QVBoxLayout(companies)

        # -------------------------
        # FILTRY
        # -------------------------
        filter_layout = QHBoxLayout()

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Szukaj po nazwie lub NIP...")

        self.status_filter = QComboBox()
        self.status_filter.addItems(["Wszystkie", "Aktywne", "Zawieszone", "Archiwalne"])

        self.btn_search = QPushButton("Szukaj")
        self.btn_clear = QPushButton("Wyczyść")

        filter_layout.addWidget(self.search_input)
        filter_layout.addWidget(self.status_filter)
        filter_layout.addWidget(self.btn_search)
        filter_layout.addWidget(self.btn_clear)

        layout.addLayout(filter_layout)

        self.table = ItemTable([
            "ID", "Nazwa", "NIP", "Miasto", "Status",
            "Forma opodatkowania", "VAT",
            "Księgowa", "Kadrowa",
            "Cennik", "Limit dokumentów", "PEL", "UPL", "Ostatni backup"
        ])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setColumnHidden(0, True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)

        layout.addWidget(self.table)

        # -------------------------
        # PRZYCISKI
        # -------------------------
        btn_layout = FlowLayout()

        self.btn_add = QPushButton("Dodaj firmę")
        self.btn_edit = QPushButton("Edytuj firmę")
        self.btn_delete = QPushButton("Usuń firmę")
        self.btn_restore = QPushButton("Przywróć do aktywnych")
        self.btn_refresh = QPushButton("Odśwież")
        self.btn_documents = QPushButton("Komplet dokumentów…")

        btn_layout.addWidget(self.btn_add)
        btn_layout.addWidget(self.btn_edit)
        btn_layout.addWidget(self.btn_delete)
        btn_layout.addWidget(self.btn_restore)
        btn_layout.addWidget(self.btn_documents)
        btn_layout.addWidget(self.btn_refresh)

        layout.addLayout(btn_layout)

        # -------------------------
        # SYGNAŁY
        # -------------------------
        self.btn_search.clicked.connect(self.refresh_async)
        self.btn_clear.clicked.connect(self._clear_filters)
        self.btn_add.clicked.connect(self._add_company)
        self.btn_edit.clicked.connect(self._edit_company)
        self.btn_delete.clicked.connect(self._delete_company)
        self.btn_restore.clicked.connect(self._restore_company)
        self.btn_refresh.clicked.connect(self._force_refresh)
        self.btn_documents.clicked.connect(self._generate_documents)
        self.status_filter.currentIndexChanged.connect(self.refresh_async)
        self.search_input.textChanged.connect(self._queue_search)

        if not defer_load:
            QTimer.singleShot(0, self.refresh_async)

    # ============================================================
    #  LOAD TABLE
    # ============================================================
    def _force_refresh(self):
        self._backup_metadata_cache.invalidate()
        self._reads.invalidate()
        self.refresh_async()

    def _backup_metadata(self):
        from app.utils.backup_status import stored_backup_dates
        return self._backup_metadata_cache.read(
            (get_database(), get_schema()), lambda: (self._backup_by_company(), stored_backup_dates()),
        )

    @staticmethod
    def _backup_by_company() -> Dict[int | str, Dict[str, Any]]:
        try:
            from app.utils.backup_status import get_backup_status
            return {b.get('firma_id') or b['firma']: b for b in get_backup_status()['bazy'] if b.get('firma')}
        except Exception:
            logging.getLogger(__name__).exception("Nie udało się odczytać statusu backupu")
            return {}

    def _load_table(self, rows: List[Dict[str, Any]], backups=None, stored=None):
        from app.invoices.table_state import preserve_table_view
        if backups is None or stored is None:
            cached_backups, cached_stored = self._backup_metadata()
            backups = cached_backups if backups is None else backups
            stored = cached_stored if stored is None else stored
        data = (rows, backups, stored)
        if self._last_table_data == data and self.table.rowCount() == len(rows):
            return
        records = [self._company_record(row, backups.get(row.get("id")) or backups.get(row.get("nazwa")),
                                        stored.get(row.get("id")))
                   for row in rows]
        with preserve_table_view(self.table):
            self.table.set_records(records)
        self._last_table_data = deepcopy(data)

    @staticmethod
    def _company_record(row, backup, stored):
        backup_date, backup_roles = CompanyUI._backup_cell(backup, stored)
        company_id = str(row.get("id", ""))
        values = (
            company_id, company_display_name(row), row.get("nip") or "", row.get("miasto") or "",
            row.get("status") or "", row.get("forma_opodatkowania") or "",
            "czynny" if row.get("vat_czynny") else "—", row.get("ksiegowa") or "",
            row.get("kadrowa") or "", row.get("glowny_cennik") or "",
            str(row.get("limit_dokumentow") or ""), row.get("pel") or "", row.get("upl") or "", backup_date,
        )
        roles = {1: {Qt.ItemDataRole.ToolTipRole: row.get("nazwa") or ""}, 13: backup_roles}
        if row.get("uslugi_zawieszone"):
            suspended = {Qt.ItemDataRole.BackgroundRole: QBrush(QColor("#f4a6a6")),
                         Qt.ItemDataRole.ForegroundRole: QBrush(QColor("#000000"))}
            for column in range(len(values)):
                roles.setdefault(column, {}).update(suspended)
        return TableRecord(company_id, values, roles)

    @staticmethod
    def _backup_cell(info, stored):
        if not info or not info.get('ostatnia_kopia'):
            if stored:
                return stored[0], {Qt.ItemDataRole.ToolTipRole: f"Kopia zapisana: {stored[1] or '?'} (z ostatniego maila)"}
            return '—', {}
        saved = info['ostatnia_kopia']
        file_date = info.get('data_bazy')
        day = (file_date or saved.date()).isoformat()
        timestamp = saved.strftime('%Y-%m-%d %H:%M')
        if stored and (stored[0], stored[1] or '') > (day, timestamp):
            return stored[0], {Qt.ItemDataRole.ToolTipRole: f"Kopia zapisana: {stored[1] or '?'} (z ostatniego maila)"}
        roles = {Qt.ItemDataRole.ToolTipRole: f"Kopia zapisana: {timestamp}"}
        if info.get('stan') != 'ok':
            roles[Qt.ItemDataRole.ForegroundRole] = QBrush(QColor('#c0392b'))
        return day if file_date else timestamp, roles

    def _restore_company(self):
        row = self.table.currentRow()
        if row < 0:
            QMessageBox.information(self, 'Firma', 'Wybierz firmę do przywrócenia.')
            return
        firma_id = int(self.table.item(row, 0).text())
        set_company_status(firma_id, 'Aktywne')
        self._force_refresh()

    # ============================================================
    #  FILTERS
    # ============================================================
    def _queue_search(self):
        self._reads.invalidate()
        self._search_timer.start()

    def refresh_async(self):
        self._search_timer.stop()
        request = (self.search_input.text().strip(), self.status_filter.currentText())
        actor = self.pracownik_id

        def read():
            rows = get_companies_filtered(*request, None, actor)
            return rows, *self._backup_metadata()

        def loaded(result):
            if request == (self.search_input.text().strip(), self.status_filter.currentText()):
                self._load_table(*result)

        self._reads.submit(read, loaded, lambda exc: logging.getLogger(__name__).warning('company_read failed: %s', exc),
                           key=request)

    def _clear_filters(self):
        self.search_input.clear()
        if self.status_filter.currentIndex():
            self.status_filter.setCurrentIndex(0)
        else:
            self.refresh_async()

    # ============================================================
    #  CRUD
    # ============================================================
    def _add_company(self):
        dlg = CompanyForm(None, self, actor_id=self.pracownik_id)
        if dlg.exec():
            self._force_refresh()

    def _generate_documents(self):
        row = self.table.currentRow()
        if row < 0:
            QMessageBox.information(self, 'Komplet dokumentów', 'Wybierz klienta.')
            return
        company_id = int(self.table.item(row, 0).text())
        from app.documents.contract_pack_ui import ContractPackDialog
        try:
            dialog = ContractPackDialog(company_id, self.pracownik_id, self)
            dialog.exec()
        except (PermissionError, ValueError) as error:
            QMessageBox.warning(self, 'Komplet dokumentów', str(error))

    def _edit_company(self):
        row = self.table.currentRow()
        if row < 0:
            QMessageBox.information(self, "Firma", "Wybierz firmę do edycji.")
            return
        try:
            firma_id = int(self.table.item(row, 0).text())
        except Exception:
            QMessageBox.warning(self, "Firma", "Nie można odczytać ID firmy.")
            return

        dlg = CompanyForm(firma_id, self, actor_id=self.pracownik_id, defer_load=True)
        saved = dlg.exec()
        dlg.deleteLater()
        if saved:
            self._force_refresh()

    def _delete_company(self):
        row = self.table.currentRow()
        if row < 0:
            QMessageBox.information(self, "Firma", "Wybierz firmę do usunięcia.")
            return
        try:
            firma_id = int(self.table.item(row, 0).text())
        except Exception:
            QMessageBox.warning(self, "Firma", "Nie można odczytać ID firmy.")
            return

        confirm = QMessageBox.question(
            self,
            "Usuń firmę",
            f"Czy na pewno chcesz usunąć firmę ID {firma_id}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return

        try:
            delete_company(firma_id, actor_id=self.pracownik_id)
            self._force_refresh()
        except PermissionError as exc:
            QMessageBox.warning(self, "Brak uprawnień", str(exc))
        except Exception as e:
            QMessageBox.critical(self, "Błąd", str(e))
