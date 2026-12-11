# app/admin/settings/companies_settings.py
from PyQt6.QtWidgets import (
    QAbstractItemView, QWidget, QVBoxLayout, QLabel, QTableView, QTableWidget, QTableWidgetItem,
    QPushButton, QHeaderView, QMessageBox, QHBoxLayout, QDialog,
    QVBoxLayout as QVBoxLayoutDialog, QFileDialog, QListWidget,
    QListWidgetItem, QLineEdit, QFormLayout, QProgressDialog, QComboBox, QDialogButtonBox
)
from PyQt6.QtGui import QFont
from PyQt6.QtCore import QThread, pyqtSignal, Qt

from app.admin.global_settings_logic import GlobalSettingsLogic
from app.companies.company_form import CompanyForm
from app.companies.company_names import company_display_name
from app.security.authorization import is_administrator
from app.utils.background import TaskRunner
from app.utils.saldeo_contractors_import import import_saldeo_contractors
from app.companies.registry_enrichment import enrich_all_companies
from app.utils.importers import (
    import_companies_from_excel_file_payloads,
    import_companies_fast_from_excel_file,
    import_tax_offices_from_excel,
)


# ============================================================
# WORKER — IMPORT PAYLOADÓW (NIE zapisuje do DB)
# ============================================================
class ImportWorker(QThread):
    finished_with_result = pyqtSignal(object, name="finished_with_result")
    error = pyqtSignal(str, name="error")

    def __init__(self, filepath: str):
        super().__init__()
        self.filepath = filepath

    def run(self):
        try:
            payloads, warnings = import_companies_from_excel_file_payloads(self.filepath)
            self.finished_with_result.emit((payloads, warnings))
        except Exception as e:
            self.error.emit(str(e))


class FastImportWorker(QThread):
    finished_with_result = pyqtSignal(object, name="finished_with_result")
    error = pyqtSignal(str, name="error")
    progress = pyqtSignal(str, name="progress")

    def __init__(self, filepath: str):
        super().__init__()
        self.filepath = filepath

    def run(self):
        try:
            self.finished_with_result.emit(
                import_companies_fast_from_excel_file(self.filepath, progress=self.progress.emit)
            )
        except Exception as e:
            self.error.emit(str(e))


class RegistryEnrichmentWorker(QThread):
    """Pobieranie danych sieciowych bez blokowania interfejsu."""
    finished_with_result = pyqtSignal(object)
    progress = pyqtSignal(int, int, str)
    error = pyqtSignal(str)

    def run(self):
        try:
            result = enrich_all_companies(
                progress=self.progress.emit,
                should_cancel=self.isInterruptionRequested,
            )
            self.finished_with_result.emit(result)
        except Exception as exc:
            self.error.emit(str(exc))


# ============================================================
# COMPANIES SETTINGS — PANEL ADMINA
# ============================================================
class CompaniesSettings(QWidget):
    _saldeo_email_progress = pyqtSignal(int, int)

    def __init__(self, parent=None, pracownik_id=None):
        super().__init__(parent)
        self.logic = GlobalSettingsLogic()
        self.pracownik_id = pracownik_id
        self._saldeo_email_jobs = TaskRunner(self)
        self._saldeo_email_progress.connect(self._update_saldeo_email_progress)

        layout = QVBoxLayout(self)

        title = QLabel("Firmy")
        title.setFont(QFont("Arial", 12, QFont.Weight.Bold))
        layout.addWidget(title)

        # Tabela firm
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["ID", "Nazwa", "NIP", "Miasto"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table)

        # Przyciski
        btn_row = QHBoxLayout()

        btn_refresh = QPushButton("Odśwież")
        btn_refresh.clicked.connect(self._refresh)
        btn_row.addWidget(btn_refresh)

        btn_add = QPushButton("Dodaj nową")
        btn_add.clicked.connect(self._add_company)
        btn_row.addWidget(btn_add)

        btn_edit = QPushButton("Edytuj wybraną")
        btn_edit.clicked.connect(self._edit_selected)
        btn_row.addWidget(btn_edit)

        btn_delete = QPushButton("Usuń wybraną")
        btn_delete.clicked.connect(self._delete_selected)
        btn_row.addWidget(btn_delete)

        btn_import = QPushButton("Importuj z pliku (weryfikacja)")
        btn_import.clicked.connect(self._import_from_file)
        btn_row.addWidget(btn_import)

        btn_fast_import = QPushButton("Importuj bez weryfikacji")
        btn_fast_import.clicked.connect(self._import_without_verification)
        btn_row.addWidget(btn_fast_import)

        if is_administrator(self.pracownik_id):
            btn_saldeo = QPushButton("Importuj nazwy Saldeo (CSV/XLSX)")
            btn_saldeo.setToolTip("Tylko Typ K/D, dopasowanie po NIP; nie nadpisuje nazw rejestrowych")
            btn_saldeo.clicked.connect(self._import_saldeo_contractors)
            btn_row.addWidget(btn_saldeo)

            btn_saldeo_names = QPushButton("Importuj nazwy firm Saldeo (maile)")
            btn_saldeo_names.setToolTip("Kolumny: Nazwa firmy, Nazwa skrócona, Login (demo-NIP)")
            btn_saldeo_names.clicked.connect(self._import_saldeo_company_names)
            btn_row.addWidget(btn_saldeo_names)

            btn_saldeo_rescan = QPushButton("Sprawdź maile Saldeo (bieżący miesiąc)")
            btn_saldeo_rescan.setToolTip("Jednorazowo przegląda maile z rozliczeniami i uzupełnia „Wysłane wyniki”")
            btn_saldeo_rescan.clicked.connect(self._rescan_saldeo_emails)
            btn_row.addWidget(btn_saldeo_rescan)
            self._saldeo_email_button = QPushButton("Uzupełnij e-maile z Saldeo")
            self._saldeo_email_button.clicked.connect(self._preview_saldeo_client_emails)
        btn_roles = QPushButton("Importuj przypisania księgowych/kadrowych")
        btn_roles.clicked.connect(self._import_role_assignments)
        btn_row.addWidget(btn_roles)

        btn_tax_offices = QPushButton("Importuj urzędy skarbowe")
        btn_tax_offices.clicked.connect(self._import_tax_offices)
        btn_row.addWidget(btn_tax_offices)

        btn_row.addStretch()
        layout.addLayout(btn_row)
        if hasattr(self, "_saldeo_email_button"):
            layout.addWidget(self._saldeo_email_button, alignment=Qt.AlignmentFlag.AlignLeft)

        # Osobna akcja dla istniejących klientów, nie jest importem Excel.
        registry_row = QHBoxLayout()
        self.btn_fill_registry = QPushButton("Uzupełnij brakujące dane wszystkich firm z rejestrów")
        self.btn_fill_registry.clicked.connect(self._enrich_all_from_registries)
        registry_row.addWidget(self.btn_fill_registry)
        if is_administrator(self.pracownik_id):
            import_register = QPushButton("Importuj rejestr umów z Excela…")
            import_register.clicked.connect(self._import_contract_register)
            registry_row.addWidget(import_register)
        registry_row.addStretch()
        layout.addLayout(registry_row)
        self._registry_worker = None
        self._registry_progress = None

        self._refresh()

        self._current_worker = None
        self._progress_dialog = None

    def _enrich_all_from_registries(self):
        if self._registry_worker is not None and self._registry_worker.isRunning():
            return
        answer = QMessageBox.question(
            self,
            "Uzupełnianie danych z rejestrów",
            "Sprawdzić wszystkie firmy z poprawnym NIP w CEIDG, GUS, KRS i Białej Liście?\n\n"
            "Uzupełnione zostaną tylko brakujące dane rejestrowe. "
            "Istniejące dane, adresy, cenniki i ilości umów nie zostaną nadpisane.\n"
            "Operację można przerwać po zakończeniu bieżącej firmy.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        worker = RegistryEnrichmentWorker(self)
        dialog = QProgressDialog("Rozpoczynanie...", "Przerwij", 0, 0, self)
        dialog.setWindowTitle("Uzupełnianie danych firm z rejestrów")
        dialog.setWindowModality(Qt.WindowModality.NonModal)
        dialog.setMinimumWidth(500)
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)

        self._registry_worker = worker
        self._registry_progress = dialog
        self.btn_fill_registry.setEnabled(False)
        worker.progress.connect(self._on_registry_enrichment_progress)
        worker.finished_with_result.connect(self._on_registry_enrichment_finished)
        worker.error.connect(self._on_registry_enrichment_error)
        dialog.canceled.connect(worker.requestInterruption)
        worker.start()
        dialog.show()

    def _on_registry_enrichment_progress(self, done: int, total: int, name: str):
        dialog = self._registry_progress
        if dialog is None:
            return
        dialog.setMaximum(max(total, 1))
        dialog.setValue(done)
        dialog.setLabelText(f"Firma {done}/{total}: {name}")

    def _finish_registry_enrichment_ui(self):
        if self._registry_progress is not None:
            self._registry_progress.close()
            self._registry_progress = None
        self.btn_fill_registry.setEnabled(True)
        self._refresh()

    def _on_registry_enrichment_finished(self, result):
        self._finish_registry_enrichment_ui()
        lines = [
            f"Sprawdzono: {result['processed']} / {result['total']}",
            f"Uzupełniono firm: {result['updated']}",
            f"Uzupełniono pól: {result['updated_fields']}",
            f"Uzupełniono wspólników: {result.get('updated_partners', 0)}",
            f"Bez zmian: {result['unchanged']}",
            f"Pominięto (brak poprawnego NIP): {result['skipped']}",
            f"Błędy: {len(result['errors'])}",
        ]
        if result.get("cancelled"):
            lines.insert(0, "Operację przerwano na żądanie użytkownika.")
        if result["errors"]:
            lines.append("Przykładowe błędy:\n" + "\n".join(result["errors"][:15]))
        QMessageBox.information(self, "Uzupełnianie danych zakończone", "\n".join(lines))

    def _on_registry_enrichment_error(self, message: str):
        self._finish_registry_enrichment_ui()
        QMessageBox.critical(self, "Błąd uzupełniania danych", message)

    # ============================================================
    # TABELA — ODSWIEŻANIE
    # ============================================================
    def _refresh(self):
        rows = self.logic.get_companies()
        self.table.setRowCount(0)

        for f in rows:
            row = self.table.rowCount()
            self.table.insertRow(row)

            def get_field(obj, key, default=""):
                if isinstance(obj, dict):
                    return obj.get(key, default)
                try:
                    return obj[key]
                except Exception:
                    return default

            fid = get_field(f, "id", "")
            nazwa = company_display_name({key: get_field(f, key) for key in ("nazwa_wyswietlana", "nazwa_skrocona", "nazwa")})
            nip = get_field(f, "nip", "")
            miasto = get_field(f, "miasto", "")

            self.table.setItem(row, 0, QTableWidgetItem(str(fid)))
            self.table.setItem(row, 1, QTableWidgetItem(nazwa))
            self.table.setItem(row, 2, QTableWidgetItem(nip))
            self.table.setItem(row, 3, QTableWidgetItem(miasto))

    # ============================================================
    # POBIERANIE ID ZAZNACZONEJ FIRMY
    # ============================================================
    def _get_selected_id(self):
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 0)
        if not item:
            return None
        try:
            return int(item.text())
        except Exception:
            return None

    # ============================================================
    # DODAWANIE FIRMY
    # ============================================================
    def _add_company(self):
        CompanyForm(None, self, actor_id=self.pracownik_id).exec()
        self._refresh()

    # ============================================================
    # EDYCJA FIRMY
    # ============================================================
    def _edit_selected(self):
        fid = self._get_selected_id()
        if fid is None:
            QMessageBox.information(self, "Firmy", "Wybierz firmę.")
            return

        dialog = CompanyForm(fid, self, actor_id=self.pracownik_id, defer_load=True)
        dialog.exec()
        dialog.deleteLater()
        self._refresh()

    # ============================================================
    # USUWANIE FIRMY
    # ============================================================
    def _delete_selected(self):
        fid = self._get_selected_id()
        if fid is None:
            QMessageBox.information(self, "Firmy", "Wybierz firmę.")
            return

        ret = QMessageBox.question(
            self,
            "Usuń firmę",
            f"Czy na pewno chcesz usunąć firmę ID={fid}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if ret != QMessageBox.StandardButton.Yes:
            return

        try:
            self.logic.delete_company(fid)
            self._refresh()
            QMessageBox.information(self, "OK", "Usunięto firmę.")
        except Exception as e:
            QMessageBox.critical(self, "Błąd", f"Nie udało się usunąć firmy: {e}")

    # ============================================================
    # IMPORT — URUCHOMIENIE WORKERA
    # ============================================================
    def _import_from_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Wybierz plik do importu",
            "",
            "Excel (*.xlsx);;CSV (*.csv);;Wszystkie pliki (*)"
        )
        if not path:
            return

        worker = ImportWorker(path)
        worker.finished_with_result.connect(self._on_import_finished)
        worker.error.connect(self._on_import_error)
        worker.start()

        self._current_worker = worker

    def _import_saldeo_contractors(self):
        if not is_administrator(self.pracownik_id):
            QMessageBox.warning(self, "Saldeo", "Ta funkcja wymaga uprawnień administratora.")
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "Wybierz eksport kontrahentów Saldeo", "",
            "Pliki Saldeo (*.csv *.xlsx)",
        )
        if not path:
            return
        confirm = QMessageBox.question(
            self, "Import Saldeo",
            "Dopasować firmy po NIP tylko dla typu K/D?\n"
            "Zmieniona zostanie nazwa Saldeo, a pusty adres e-mail może zostać uzupełniony.\n"
            "Nazwy firm używane w rejestrach pozostaną bez zmian.",
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        try:
            result = import_saldeo_contractors(path, actor_id=self.pracownik_id)
        except Exception as exc:
            QMessageBox.critical(self, "Błąd importu Saldeo", str(exc))
            return
        summary = (
            f"Wiersze: {result['total']}\n"
            f"Typ K/D: {result['eligible']}\n"
            f"Zaktualizowano nazwy Saldeo: {result['updated_names']}\n"
            f"Uzupełniono e-maile: {result['filled_emails']}\n"
            f"Nie znaleziono NIP: {result['missing_company']}\n"
            f"Niejednoznaczne NIP: {result['ambiguous']}\n"
            f"Pominięto inne typy: {result['skipped_type']}\n"
            f"Nieprawidłowe NIP: {result['invalid_nip']}\n"
            f"Duplikaty w pliku: {result['duplicates']}"
        )
        if result["warnings"]:
            summary += "\n\nOstrzeżenia:\n" + "\n".join(result["warnings"][:15])
        QMessageBox.information(self, "Import Saldeo", summary)
        self._refresh()

    def _import_saldeo_company_names(self):
        from app.utils.saldeo_contractors_import import import_saldeo_company_names

        if not is_administrator(self.pracownik_id):
            QMessageBox.warning(self, "Saldeo", "Ta funkcja wymaga uprawnień administratora.")
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "Wybierz plik z nazwami firm w Saldeo", "", "Pliki (*.xlsx *.csv)")
        if not path:
            return
        try:
            result = import_saldeo_company_names(path, actor_id=self.pracownik_id)
        except Exception as exc:
            QMessageBox.critical(self, "Błąd importu Saldeo", str(exc))
            return
        summary = (
            f"Wiersze: {result['total']}\n"
            f"Zaktualizowano: {result['updated']}\n"
            f"Bez zmian: {result['unchanged']}\n"
            f"Nie znaleziono firmy o NIP z loginu: {result['missing_company']}\n"
            f"Niejednoznaczne: {result['ambiguous']}\n"
            f"Login bez NIP: {result['invalid_login']}\n"
            f"Puste nazwy: {result['empty_name']}"
        )
        if result["warnings"]:
            summary += "\n\nOstrzeżenia:\n" + "\n".join(result["warnings"][:15])
        QMessageBox.information(self, "Import Saldeo", summary)
        self._refresh()

    def _preview_saldeo_client_emails(self):
        from app.remote.saldeo_client_emails import preview_client_emails

        self._saldeo_email_button.setEnabled(False)
        self._saldeo_email_button.setText("Odczytywanie wiadomości Saldeo…")
        actor_id = self.pracownik_id
        self._saldeo_email_jobs.submit(lambda: preview_client_emails(actor_id, on_progress=self._saldeo_email_progress.emit),
                                       self._show_saldeo_client_emails, self._saldeo_email_error)

    def _update_saldeo_email_progress(self, current, total):
        self._saldeo_email_button.setText(f"Odczytywanie wiadomości Saldeo… {current}/{total}")

    def _reset_saldeo_email_button(self):
        self._saldeo_email_button.setText("Uzupełnij e-maile z Saldeo")
        self._saldeo_email_button.setEnabled(True)

    def _saldeo_email_error(self, error):
        self._reset_saldeo_email_button()
        QMessageBox.warning(self, "Adresy z Saldeo", str(error))

    def _show_saldeo_client_emails(self, result):
        from app.remote.saldeo_client_emails import apply_client_emails

        self._reset_saldeo_email_button()
        rows = result["rows"]
        unreadable = result["unreadable"]
        note = f" Wiadomości bez dostępnych nagłówków: {unreadable}." if unreadable else ""
        if not rows:
            QMessageBox.information(self, "Adresy z Saldeo", "Brak adresów do uzupełnienia." + note)
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Uzupełnij e-maile z Saldeo")
        dialog.resize(700, 460)
        layout = QVBoxLayout(dialog)
        label = QLabel("Zapis uzupełnia puste adresy kontaktowe. Faktury użyją ich, jeśli firma "
                       "nie ma osobnego adresu do faktur." + note)
        label.setWordWrap(True)
        layout.addWidget(label)
        table = QTableWidget(len(rows), 2)
        table.setHorizontalHeaderLabels(["Firma", "Adres kontaktowy"])
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        layout.addWidget(table)
        address_boxes = []
        for index, row in enumerate(rows):
            table.setItem(index, 0, QTableWidgetItem(row["name"]))
            box = QComboBox()
            box.addItem("Pomiń", None)
            for address in row["addresses"]:
                box.addItem(address, address)
            if len(row["addresses"]) == 1:
                box.setCurrentIndex(1)
            table.setCellWidget(index, 1, box)
            address_boxes.append(box)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        selections = [
            {"company_id": row["company_id"], "saldeo_name": row["saldeo_name"], "address": box.currentData()}
            for row, box in zip(rows, address_boxes) if box.currentData()
        ]
        if selections:
            self._saldeo_email_button.setEnabled(False)
            actor_id = self.pracownik_id
            self._saldeo_email_jobs.submit(lambda: apply_client_emails(selections, actor_id),
                                           self._saldeo_emails_saved, self._saldeo_email_error)

    def _saldeo_emails_saved(self, updated):
        self._reset_saldeo_email_button()
        self._refresh()
        QMessageBox.information(self, "Adresy z Saldeo", f"Uzupełniono adresy firm: {updated}.")

    def _rescan_saldeo_emails(self):
        from app.utils.saldeo_status import rescan_saldeo_emails

        if not is_administrator(self.pracownik_id):
            QMessageBox.warning(self, "Saldeo", "Ta funkcja wymaga uprawnień administratora.")
            return
        try:
            result = rescan_saldeo_emails()
        except Exception as exc:
            QMessageBox.critical(self, "Błąd sprawdzania maili Saldeo", str(exc))
            return
        QMessageBox.information(
            self, "Maile Saldeo",
            f"Sprawdzone maile z rozliczeniami: {result['checked']}\n"
            f"Dopasowane do firm: {result['matched']}\n"
            f"Nieznana nazwa firmy w Saldeo: {result['unknown_company']}\n"
            f"Nazwa Saldeo przypisana do kilku firm: {result.get('ambiguous_company', 0)}\n"
            f"Uzupełnione statusy: {result['changed']}")

    def _import_role_assignments(self):
        from app.utils.import_assignments import import_role_assignments_from_file

        path, _ = QFileDialog.getOpenFileName(
            self,
            "Wybierz plik z przypisaniami pracowników",
            "",
            "Excel (*.xlsx);;CSV (*.csv);;Wszystkie pliki (*)",
        )
        if not path:
            return
        try:
            result = import_role_assignments_from_file(path)
        except Exception as exc:
            QMessageBox.critical(self, "Błąd importu", str(exc))
            return
        if result["warnings"]:
            QMessageBox.warning(self, "Ostrzeżenia importu", "\n".join(result["warnings"][:40]))
        QMessageBox.information(self, "Import zakończony", f"Zaktualizowano firm: {result['updated']}")
        self._refresh()

    def _import_tax_offices(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Wybierz plik urzędów skarbowych",
            "",
            "Excel (*.xlsx);;CSV (*.csv);;Wszystkie pliki (*)",
        )
        if not path:
            return
        try:
            count = import_tax_offices_from_excel(path)
            QMessageBox.information(
                self,
                "Import urzędów",
                f"Zaimportowano lub zaktualizowano {count} urzędów skarbowych.",
            )
        except Exception as exc:
            QMessageBox.critical(self, "Błąd importu urzędów", str(exc))

    def _import_contract_register(self):
        from app.companies.contract_register_import import import_contract_register
        from app.utils.import_progress import run_import
        from app.utils.item_table import ItemTableModel
        from app.utils.table_records import TableRecord
        from app.remote.state import client

        connection = client()
        if connection is not None and 'contract_register_authorizations' not in connection.server_features:
            QMessageBox.information(self, 'Import rejestru umów',
                                    'Zaktualizuj serwer Biuro i zaloguj się ponownie, aby importować pełnomocnictwa UPL i PEL.')
            return

        path, _ = QFileDialog.getOpenFileName(self, "Wybierz rejestr umów", "", "Excel (*.xlsx *.xlsm)")
        if not path:
            return
        title = "Import rejestru umów"
        try:
            report = run_import(lambda _: import_contract_register(path, self.pracownik_id), self)
            dialog = QDialog(self)
            dialog.setWindowTitle(title)
            dialog.resize(1100, 620)
            layout = QVBoxLayoutDialog(dialog)
            summary = QLabel(
                f"Dopasowane firmy: {report['companies']} · Do uzupełnienia: {report['updated']} "
                f"· Pełnomocnictwa PEL/UPL: {report.get('authorizations', 0)} "
                f"· Nowe notatki: {report['notes']} · Pominięte wiersze: {report['skipped']}"
            )
            layout.addWidget(summary)
            entries = sorted(report['rows'], key=lambda row: row['outcome'] == 'Dopasowano')
            columns = ('location', 'name', 'company', 'status', 'outcome', 'changes')
            table = QTableView()
            model = ItemTableModel(table, display_tooltips=True)
            model.headers = ['Arkusz i wiersz', 'Nazwa z Excela', 'Firma w Biuro', 'Status',
                             'Dopasowanie', 'Zmiany i uwagi do importu']
            model.reset_records(TableRecord(index, tuple(row.get(key) or '' for key in columns))
                                for index, row in enumerate(entries))
            table.setModel(model)
            table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            table.horizontalHeader().setStretchLastSection(True)
            for index, width in enumerate((125, 225, 225, 90, 160)):
                table.setColumnWidth(index, width)
            layout.addWidget(table)
            buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
            buttons.rejected.connect(dialog.reject)
            if report['updated']:
                apply = buttons.addButton("Zapisz dopasowane wpisy", QDialogButtonBox.ButtonRole.AcceptRole)
                apply.clicked.connect(dialog.accept)
            layout.addWidget(buttons)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            result = run_import(
                lambda _: import_contract_register(path, self.pracownik_id, confirmation=report['confirmation']), self,
            )
        except Exception as error:
            QMessageBox.warning(self, title, str(error) if isinstance(error, (ValueError, PermissionError))
                                else "Nie udało się odczytać lub zapisać rejestru umów.")
            return
        self._refresh()
        QMessageBox.information(
            self, title, f"Uzupełniono firm: {result['updated']}. Dodano notatek: {result['notes']}. "
            f"Dodano pełnomocnictw PEL/UPL: {result.get('authorizations', 0)}. Pominięto wierszy: {result['skipped']}.",
        )

    def _import_without_verification(self):
        if getattr(self, '_company_import_active', False) or (self._current_worker and self._current_worker.isRunning()):
            return
        self._company_import_active = True
        try:
            path, _ = QFileDialog.getOpenFileName(self, 'Wybierz plik do szybkiego importu', '',
                'Excel (*.xlsx);;CSV (*.csv);;Wszystkie pliki (*)')
            if not path:
                return
            from app.utils.import_progress import run_import, confirm_company_import
            prepared = confirm_company_import(path, self)
            if prepared is None:
                return
            try:
                result = run_import(lambda progress: import_companies_fast_from_excel_file(path, progress=progress, prepared=prepared), self)
            finally:
                prepared.close()
            self._on_fast_import_finished(result)
        except Exception as exc:
            self._on_import_error(str(exc))
        finally:
            self._company_import_active = False

    def _on_fast_import_finished(self, result):
        if result.get("warnings"):
            QMessageBox.warning(self, "Ostrzeżenia importu", "\n".join(result["warnings"]))
        QMessageBox.information(
            self,
            "Import zakończony",
            f"Utworzono: {result.get('created', 0)}\n"
            f"Zaktualizowano: {result.get('updated', 0)}",
        )
        self._refresh()

    def _on_import_error(self, msg):
        QMessageBox.critical(self, "Błąd importu", msg)

    # ============================================================
    # IMPORT — ZAKOŃCZENIE
    # ============================================================
    def _on_import_finished(self, result):
        payloads, warnings = result
        if warnings:
            QMessageBox.information(self, "Ostrzeżenia importu", "\n".join(warnings))
        self._run_import_wizard(payloads)
    # ============================================================
    # WIZARD — URUCHOMIENIE
    # ============================================================
    def _run_import_wizard(self, payloads):
        from app.utils.import_wizard import ImportWizard

        wizard = ImportWizard(payloads, self, actor_id=self.pracownik_id)
        wizard.exec()

        self._refresh()

    # ============================================================
    # OSTRZEŻENIA — WYCIĄGANIE NIERZOPZNANYCH PRACOWNIKÓW
    # ============================================================
    def _extract_unresolved_from_warnings(self, warnings):
        unresolved = []
        for w in warnings:
            try:
                if "nie znaleziono pracowników" in w:
                    parts = w.split(":", 1)
                    tail = parts[1] if len(parts) > 1 else w
                    idx = tail.find("nie znaleziono pracowników")
                    if idx != -1:
                        names_part = tail[idx + len("nie znaleziono pracowników"):].strip(" .:")
                        names = [n.strip() for n in names_part.split(",") if n.strip()]
                        for n in names:
                            if n not in unresolved:
                                unresolved.append(n)
            except Exception:
                continue
        return unresolved

    # ============================================================
    # DIALOG DODAWANIA NIEROZPOZNANYCH PRACOWNIKÓW
    # ============================================================
    def _handle_unresolved_employees(self, unresolved):
        dlg = QDialog(self)
        dlg.setWindowTitle("Nierozpoznani pracownicy")
        lay = QVBoxLayoutDialog(dlg)

        info = QLabel("Nie znaleziono następujących pracowników. Zaznacz tych, których chcesz dodać do systemu:")
        lay.addWidget(info)

        list_widget = QListWidget()
        for name in unresolved:
            item = QListWidgetItem(name)
            item.setSelected(True)
            list_widget.addItem(item)
        lay.addWidget(list_widget)

        btn_row = QHBoxLayout()
        btn_add_selected = QPushButton("Dodaj zaznaczonych")
        btn_cancel = QPushButton("Anuluj")
        btn_row.addWidget(btn_add_selected)
        btn_row.addWidget(btn_cancel)
        lay.addLayout(btn_row)

        def on_cancel():
            dlg.reject()

        def on_add_selected():
            selected = [list_widget.item(i).text() for i in range(list_widget.count()) if list_widget.item(i).isSelected()]
            if not selected:
                QMessageBox.information(self, "Dodawanie pracowników", "Nie wybrano żadnego pracownika.")
                return

            added = []
            failed = []
            if hasattr(self.logic, "add_employee"):
                for name in selected:
                    try:
                        res = self.logic.add_employee(name)
                        added.append(name)
                    except Exception as e:
                        failed.append(f"{name} ({e})")
            else:
                self._manual_add_employees(selected)
                dlg.accept()
                return

            summary = []
            if added:
                summary.append("Dodano: " + ", ".join(added))
            if failed:
                summary.append("Nie udało się dodać: " + ", ".join(failed))
            QMessageBox.information(self, "Wynik dodawania", "\n".join(summary))
            dlg.accept()

        btn_cancel.clicked.connect(on_cancel)
        btn_add_selected.clicked.connect(on_add_selected)

        dlg.exec()

    # ============================================================
    # RĘCZNE DODAWANIE PRACOWNIKÓw
    # ============================================================
    def _manual_add_employees(self, names):
        dlg = QDialog(self)
        dlg.setWindowTitle("Ręczne dodawanie pracowników")
        lay = QVBoxLayoutDialog(dlg)

        info = QLabel("Twoja logika nie udostępnia metody add_employee.\nWprowadź dane ręcznie i zapisz, a następnie dodaj pracowników w module pracowników.")
        lay.addWidget(info)

        form_layout = QFormLayout()
        name_edit = QLineEdit()
        email_edit = QLineEdit()
        form_layout.addRow("Imię i nazwisko", name_edit)
        form_layout.addRow("Email (opcjonalnie)", email_edit)
        lay.addLayout(form_layout)

        if names:
            name_edit.setText(names[0])

        btn_row = QHBoxLayout()
        btn_save = QPushButton("Zapisz (tylko lokalnie)")
        btn_close = QPushButton("Zamknij")
        btn_row.addWidget(btn_save)
        btn_row.addWidget(btn_close)
        lay.addLayout(btn_row)

        def on_close():
            dlg.reject()

        def on_save():
            n = name_edit.text().strip()
            e = email_edit.text().strip()
            if not n:
                QMessageBox.information(self, "Brak danych", "Wprowadź imię i nazwisko pracownika.")
                return
            QMessageBox.information(self, "Dane pracownika",
                                    f"Pracownik do dodania:\nImię i nazwisko: {n}\nEmail: {e}\n\n"
                                    "Aby dodać go do systemu, użyj modułu pracowników lub zaimplementuj metodę add_employee w GlobalSettingsLogic.")
            dlg.accept()

        btn_close.clicked.connect(on_close)
        btn_save.clicked.connect(on_save)

        dlg.exec()
