# app/companies/company_ui.py
import logging
from copy import deepcopy
from html import escape
from threading import Event, Lock
from time import monotonic
from typing import List, Dict, Any, Optional

from PyQt6.QtWidgets import (
    QAbstractItemView,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QComboBox,
    QHeaderView,
    QTabWidget,
    QMessageBox,
)
from PyQt6.QtCore import QSignalBlocker, Qt, QTimer
from PyQt6.QtGui import QBrush, QColor, QKeySequence, QShortcut

from app.companies.company_names import company_display_name
from app.config import get_database, get_schema
from app.utils.background import TaskRunner
from app.utils.item_table import ItemTable
from app.utils.table_records import TableRecord
from app.widgets.flow_layout import FlowLayout
from app.widgets.navigation_icons import navigation_icon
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
        self._pending_request = None
        self._focus_first_result = False
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self.refresh_async)
        self.setWindowTitle("Firmy")
        self.resize(1100, 700)

        from app.companies.accounting_records_ui import AccountingRecordsPage

        self.tabs = QTabWidget(self)
        QVBoxLayout(self).addWidget(self.tabs)
        companies = QWidget()
        self.tabs.addTab(companies, 'Firmy')
        self.tabs.addTab(AccountingRecordsPage(pracownik_id), 'Kartoteki')
        layout = QVBoxLayout(companies)
        layout.setContentsMargins(18, 14, 18, 16)
        layout.setSpacing(12)

        heading = QHBoxLayout()
        title = QLabel("Klienci")
        title.setStyleSheet("font-size: 24px; font-weight: 700;")
        self.results_label = QLabel()
        self.results_label.setWordWrap(True)
        self.results_label.setObjectName("secondaryText")
        self.btn_refresh = QPushButton(navigation_icon("Odśwież"), " Odśwież")
        self.btn_refresh.setObjectName("secondaryButton")
        heading.addWidget(title)
        heading.addSpacing(8)
        heading.addWidget(self.results_label, 1)
        heading.addWidget(self.btn_refresh)
        layout.addLayout(heading)

        # -------------------------
        # FILTRY
        # -------------------------
        filter_layout = QHBoxLayout()

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Nazwa firmy lub NIP (Ctrl+F)")
        self.search_input.setAccessibleName("Nazwa firmy lub NIP")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setToolTip("Ctrl+F — szukaj firmy. Strzałka w dół — przejdź do wyników.")
        self.find_shortcut = QShortcut(QKeySequence.StandardKey.Find, companies)
        self.find_shortcut.activated.connect(self._focus_search)
        self.results_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Down), self.search_input)
        self.results_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        self.results_shortcut.activated.connect(self._focus_results)

        self.status_filter = QComboBox()
        self.status_filter.addItems(["Wszystkie", "Aktywne", "Zawieszone", "Archiwalne"])
        self.status_filter.setAccessibleName("Status firmy")

        self.btn_search = QPushButton("Szukaj")
        self.btn_clear = QPushButton("Wyczyść filtry")
        self.btn_clear.setObjectName("secondaryButton")

        filter_layout.addWidget(self.search_input, 1)
        filter_layout.addWidget(QLabel("Status"))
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
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        # Size once, without scanning the rows or undoing manual resizing on each search.
        widths = (260, 110, 110, 108, 175, 75, 135, 135, 96, 145, 55, 55, 130)
        for column, width in enumerate(widths, start=1):
            self.table.setColumnWidth(column, max(width, header.sectionSizeHint(column)))
        header.setStretchLastSection(True)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setWordWrap(False)
        self.table.setColumnHidden(0, True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAccessibleName("Lista klientów")

        layout.addWidget(self.table)

        # -------------------------
        # PRZYCISKI
        # -------------------------
        btn_layout = FlowLayout()

        self.btn_add = QPushButton("Dodaj firmę")
        self.btn_edit = QPushButton("Edytuj firmę")
        self.btn_delete = QPushButton("Usuń firmę")
        self.btn_restore = QPushButton("Przywróć do aktywnych")
        self.btn_documents = QPushButton("Komplet dokumentów…")
        self.btn_edit.setToolTip("Kliknij dwukrotnie firmę na liście lub naciśnij Enter.")

        for button in (self.btn_documents, self.btn_restore):
            button.setObjectName("secondaryButton")
        self.btn_delete.setObjectName("deleteAction")
        btn_layout.addWidget(self.btn_add)
        btn_layout.addWidget(self.btn_edit)
        btn_layout.addWidget(self.btn_documents)
        btn_layout.addWidget(self.btn_restore)
        btn_layout.addWidget(self.btn_delete)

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
        self.search_input.returnPressed.connect(self.refresh_async)
        self.table.selectionModel().selectionChanged.connect(self._update_actions)
        self.table.activated.connect(self._open_row)

        self._show_loading()
        if not defer_load:
            QTimer.singleShot(0, self.refresh_async)

    # ============================================================
    #  LOAD TABLE
    # ============================================================
    def _force_refresh(self):
        self._backup_metadata_cache.invalidate()
        self._reads.invalidate()
        self._pending_request = None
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
        # Compare and copy only metadata for the matching firms, not the entire office.
        data = [
            (row, backups.get(row.get("id")) or backups.get(row.get("nazwa")), stored.get(row.get("id")))
            for row in rows
        ]
        if self._last_table_data != data or self.table.rowCount() != len(rows):
            records = [self._company_record(*entry) for entry in data]
            with preserve_table_view(self.table):
                self.table.set_records(records)
            self._last_table_data = deepcopy(data)
        self.table.setEnabled(True)
        self._update_actions()
        if rows:
            self.results_label.setText(f"Liczba firm: {len(rows)}")
        elif self._has_filters():
            self.results_label.setText("Nie znaleziono firm. Zmień lub wyczyść filtry.")
        else:
            self.results_label.setText("Brak firm na liście.")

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
        name = row.get("nazwa") or ""
        tooltip = f"<qt>{escape(name)}</qt>" if "<" in name else name
        roles = {
            1: {Qt.ItemDataRole.ToolTipRole: tooltip, Qt.ItemDataRole.UserRole: name},
            13: backup_roles,
        }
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
        try:
            firma_id = int(self.table.item(row, 0).text())
            set_company_status(firma_id, 'Aktywne')
        except PermissionError:
            QMessageBox.warning(self, "Brak uprawnień", "Nie masz uprawnień do przywracania firm.")
            return
        except Exception:
            logging.getLogger(__name__).exception("Nie udało się przywrócić firmy")
            QMessageBox.warning(self, "Firma", "Nie udało się przywrócić firmy. Odśwież listę i sprawdź status.")
            return
        self._force_refresh()

    # ============================================================
    #  FILTERS
    # ============================================================
    def _focus_search(self):
        self._focus_first_result = False
        self.search_input.setFocus()
        self.search_input.selectAll()

    def _focus_results(self):
        if self._search_timer.isActive():
            self.refresh_async()
        if self._pending_request is not None:
            self._focus_first_result = True
            return
        if self.table.isEnabled() and self.table.rowCount():
            self.table.setFocus()
            self.table.setCurrentCell(0, 1)

    def _has_filters(self):
        return bool(self.search_input.text() or self.status_filter.currentIndex())

    def _show_loading(self):
        self._focus_first_result = False
        self.btn_clear.setEnabled(self._has_filters())
        self.results_label.setText("Wczytywanie firm…")
        self.table.setEnabled(False)
        self._update_actions()

    def _update_actions(self):
        row = self.table.currentRow()
        selected = self.table.isEnabled() and row >= 0 and self.table.selectionModel().isRowSelected(row)
        for button in (self.btn_edit, self.btn_delete, self.btn_documents):
            button.setEnabled(selected)
        self.btn_restore.setEnabled(selected and self.table.item(row, 4).text() in ("Zawieszone", "Archiwalne"))

    def _open_row(self, index):
        if self.table.isEnabled() and index.isValid():
            self.table.selectRow(index.row())
            self._edit_company()

    def _queue_search(self):
        self._reads.invalidate()
        self._pending_request = None
        self._show_loading()
        self._search_timer.start()

    def refresh_async(self):
        self._search_timer.stop()
        request = (self.search_input.text().strip(), self.status_filter.currentText())
        if request == self._pending_request:
            return
        self._pending_request = request
        self._show_loading()
        actor = self.pracownik_id

        def read():
            rows = get_companies_filtered(*request, None, actor)
            if not rows:
                return rows, {}, {}
            return rows, *self._backup_metadata()

        def loaded(result):
            if request == self._pending_request:
                self._pending_request = None
                self._load_table(*result)
                if self._focus_first_result and self.search_input.hasFocus():
                    self._focus_results()
                self._focus_first_result = False

        def failed(exc):
            logging.getLogger(__name__).warning('company_read failed: %s', exc)
            if request == self._pending_request:
                self._pending_request = None
                self.results_label.setText("Nie udało się wczytać firm. Kliknij „Odśwież”, aby spróbować ponownie.")

        self._reads.submit(read, loaded, failed, key=request)

    def show_companies(self, status="Wszystkie"):
        self.tabs.setCurrentIndex(0)
        self.search_input.clear()
        with QSignalBlocker(self.status_filter):
            self.status_filter.setCurrentText(status)
        self.refresh_async()

    def _clear_filters(self):
        self.show_companies()
        self.search_input.setFocus()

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

        name_cell = self.table.item(row, 1)
        name = name_cell.data(Qt.ItemDataRole.UserRole) or name_cell.text()
        confirm = QMessageBox.question(
            self,
            "Usuń firmę",
            f"Czy na pewno chcesz usunąć firmę <b>{escape(name)}</b> (ID {firma_id})?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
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
