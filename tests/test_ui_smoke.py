import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import traceback
import unittest
import faulthandler
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QSettings, Qt
from PyQt6.QtWidgets import QApplication

from app.db.dao_calendar import save_event
from app.db.dao_companies import set_pelnomocnictwa
from tests.base import DbTestCase

_app = QApplication.instance() or QApplication(["biuro-tests"])
faulthandler.dump_traceback_later(60,repeat=True)
unittest.addModuleCleanup(faulthandler.cancel_dump_traceback_later)

ENGLISH_MARKERS = {"Dashboard", "Save", "Cancel", "Delete", "Settings", "Password", "Login"}


class ServerLoginAddressTests(unittest.TestCase):
    def test_installer_default_only_fills_an_unconfigured_login(self):
        from app.remote.login_ui import ServerLoginDialog

        address = 'https://192.0.2.10:8443'
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'office-server.ini').write_text(f'[Office]\nServerUrl={address}\n', encoding='utf-8')
            preferences = QSettings(str(root / 'user.ini'), QSettings.Format.IniFormat)
            with (
                mock.patch('app.remote.login_ui.QSettings') as settings_type,
                mock.patch('app.remote.login_ui.QTimer.singleShot'),
                mock.patch.object(sys, 'frozen', True, create=True),
                mock.patch.object(sys, 'executable', str(root / 'Biuro.exe')),
                mock.patch.dict(os.environ, {'BIO_SERVER_URL': '', 'LOCALAPPDATA': ''}),
            ):
                settings_type.Format = QSettings.Format
                settings_type.side_effect = lambda org, app: preferences if org == 'Biuro' else QSettings(org, app)
                self.assertEqual(ServerLoginDialog().server.text(), address)
                os.environ['BIO_SERVER_URL'] = 'https://override.example:8443'
                self.assertEqual(ServerLoginDialog().server.text(), 'https://override.example:8443')
                preferences.setValue('office_server', 'https://saved.example:8443')
                self.assertEqual(ServerLoginDialog().server.text(), 'https://saved.example:8443')

    def test_server_address_and_http_choice_survive_a_fresh_install_profile(self):
        from app.remote.login_ui import ServerLoginDialog

        address = 'http://192.168.1.116:8443'
        with TemporaryDirectory() as directory:
            root = Path(directory)
            profiles = [QSettings(str(root / 'first.ini'), QSettings.Format.IniFormat)]
            with (
                mock.patch('app.remote.login_ui.QSettings') as settings_type,
                mock.patch('app.remote.login_ui.QTimer.singleShot'),
                mock.patch('app.remote.login_ui.configure'),
                mock.patch.object(sys, 'frozen', True, create=True),
                mock.patch.object(sys, 'executable', str(root / 'old' / 'Biuro.exe')),
                mock.patch.dict(os.environ, {'BIO_SERVER_URL': '', 'LOCALAPPDATA': directory}),
            ):
                settings_type.Format = QSettings.Format
                settings_type.side_effect = lambda org, app: profiles[-1] if org == 'Biuro' else QSettings(org, app)
                dialog = ServerLoginDialog()
                dialog.allow_http.setChecked(True)
                dialog.email.setText('pracownik@example.test')
                dialog.connected(mock.Mock(server=address, employee_id=1), store=False)

                profiles.append(QSettings(str(root / 'second.ini'), QSettings.Format.IniFormat))
                sys.executable = str(root / 'new' / 'Biuro.exe')
                updated = ServerLoginDialog()
                self.assertEqual(updated.server.text(), address)
                self.assertTrue(updated.allow_http.isChecked())
                updated.close()

            saved = QSettings(str(root / 'Biuro' / 'office-login.ini'), QSettings.Format.IniFormat)
            self.assertEqual(saved.allKeys(), ['Office/AllowPlainHttp', 'Office/ServerUrl'])

    def test_http_requires_and_uses_the_login_dialog_opt_in(self):
        from app.remote.login_ui import ServerLoginDialog

        with TemporaryDirectory() as directory:
            preferences = QSettings(str(Path(directory) / 'user.ini'), QSettings.Format.IniFormat)
            preferences.setValue('allow_plain_http', False)
            with (
                mock.patch('app.remote.login_ui.QSettings') as settings_type,
                mock.patch('app.remote.login_ui.QTimer.singleShot'),
                mock.patch('app.remote.login_ui.allow_plain_http', return_value=False),
                mock.patch.dict(os.environ, {'BIO_SERVER_URL': '', 'LOCALAPPDATA': ''}),
            ):
                settings_type.Format = QSettings.Format
                settings_type.side_effect = lambda org, app: preferences
                dialog = ServerLoginDialog()
                try:
                    with self.assertRaisesRegex(ValueError, 'parametrem --allow-plain-http'):
                        dialog._new_connection('http://192.168.1.116:8443')
                    dialog.allow_http.setChecked(True)
                    connection = dialog._new_connection('http://192.168.1.116:8443')
                    self.assertTrue(connection.plain_http)
                finally:
                    dialog.close()


def visible_texts(widget):
    from PyQt6.QtWidgets import QAbstractButton, QGroupBox, QLabel, QTabWidget
    texts = []
    for child in widget.findChildren(QAbstractButton):
        texts.append(child.text())
    for child in widget.findChildren(QLabel):
        texts.append(child.text())
    for child in widget.findChildren(QGroupBox):
        texts.append(child.title())
    for tabs in widget.findChildren(QTabWidget):
        texts.extend(tabs.tabText(i) for i in range(tabs.count()))
    return [t.replace("&", "").strip() for t in texts if t]


class UiSmokeTests(DbTestCase):
    def setUp(self):
        super().setUp()
        from unittest import mock
        from PyQt6.QtWidgets import QMessageBox
        for name in ("warning", "information", "critical", "question"):
            patcher = mock.patch.object(QMessageBox, name, return_value=QMessageBox.StandardButton.Yes)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.emp = self.make_employee()
        self.firma = self.make_company("Alfa")

    def test_monthly_numbering_tracks_filters_and_client_number_stays_with_company(self):
        from app.db.dao_monthly import save_month_status
        from app.monthly_view.monthly_view_ui import MonthlyViewPage
        from tests.test_review_optimizations import wait_until

        first = self.make_company('Delta', numer_klienta='5-S', ksiegowa_id=self.emp)
        second = self.make_company('Echo', numer_klienta='07-K', ksiegowa_id=self.emp)
        page = MonthlyViewPage(self.emp)
        self.addCleanup(page.close)
        self.assertTrue(wait_until(lambda: not page._monthly_reads._jobs))
        month = page.month_combo.monthText()
        save_month_status(second, month, {'etap': 'Zaksięgowane'})
        page._reload_rows()
        self.assertTrue(wait_until(lambda: not page._monthly_reads._jobs))

        model = page.model_ks
        header = page.table_ks.horizontalHeader()
        captions = [model.headerData(header.logicalIndex(index), Qt.Orientation.Horizontal) for index in range(5)]
        self.assertEqual(captions, ['LP.', 'Firma', 'Nr klienta', 'VAT', 'EU'])
        self.assertEqual(page.company_count_label.text(), 'Firmy: 2')
        self.assertEqual([model.index(row, model.COL_POSITION).data() for row in range(2)], [1, 2])
        header.sectionDoubleClicked.emit(0)
        header.sectionDoubleClicked.emit(0)
        self.assertEqual([model.get_row(row)['id'] for row in range(2)], [second, first])
        self.assertEqual([model.index(row, model.COL_CLIENT_NUMBER).data() for row in range(2)], ['07-K', '5-S'])
        self.assertEqual([model.index(row, model.COL_POSITION).data() for row in range(2)], [1, 2])
        header.sectionDoubleClicked.emit(model.COL_POSITION)
        self.assertEqual(header.sortIndicatorSection(), 0)

        page.stage_combo.setCurrentText('Zaksięgowane')
        self.assertEqual(page.company_count_label.text(), 'Firmy: 1')
        self.assertEqual(model.get_row(0)['id'], second)
        self.assertEqual(model.index(0, model.COL_POSITION).data(), 1)

    def test_dashboard_shows_live_data(self):
        from app.dashboard.dashboard_ui import DashboardPage
        page = DashboardPage(self.emp)
        self.assertEqual(page.cards["firmy_aktywne"].text(), "2")
        self.make_company("Beta")
        page.refresh()
        self.assertEqual(page.cards["firmy_aktywne"].text(), "3")
        self.assertFalse(ENGLISH_MARKERS & set(visible_texts(page)))

    def test_backup_box_only_for_admin(self):
        from app.dashboard.dashboard_ui import DashboardPage
        admin = DashboardPage(1)
        user = DashboardPage(self.emp)
        self.assertTrue(admin.is_admin)
        self.assertFalse(admin.backup_box.isHidden())
        self.assertFalse(user.is_admin)
        self.assertTrue(user.backup_box.isHidden())

    def test_calendar_page_and_event_dialog(self):
        from PyQt6.QtCore import QDate
        from app.kalendarz.calendar_ui import CalendarPage, EventDialog
        other = self.make_employee("o@x.pl", "Olga", "Inna")
        page = CalendarPage(self.emp)
        dlg = EventDialog(self.emp, QDate(2026, 3, 5))
        names = [dlg.access.item(i).text() for i in range(dlg.access.count())]
        self.assertIn("Olga Inna", names)
        self.assertNotIn("Jan Kowalski", names)
        row = names.index("Olga Inna")
        dlg.access.item(row).setCheckState(Qt.CheckState.Checked)
        self.assertEqual(dlg.access_ids(), [other])
        self.assertFalse(ENGLISH_MARKERS & set(visible_texts(page)))

    def test_company_form_partner_delete_works(self):
        from app.companies.company_form import CompanyForm
        from app.db.dao_companies import get_partners
        form = CompanyForm(self.firma)
        form.partner_imie1.setText("Jan")
        form.partner_nazwisko.setText("Nowak")
        form.partner_procent.setValue(50)
        form._add_partner()
        self.assertEqual(len(get_partners(self.firma)), 1)
        form.partners_table.selectRow(0)
        form._delete_partner()
        self.assertEqual(get_partners(self.firma), [])

    def test_direct_company_editor_loads_secondary_data_when_opening_the_tab(self):
        from threading import get_ident
        from app.companies import form_data
        from app.companies.company_form import CompanyForm
        from tests.test_review_optimizations import wait_until

        threads = []
        original = form_data.read_section

        def read(*args, **kwargs):
            threads.append(get_ident())
            return original(*args, **kwargs)

        with mock.patch.object(form_data, 'read_section', side_effect=read) as sections:
            form = CompanyForm(self.firma, actor_id=1, defer_load=True, year=2025)
            self.addCleanup(form.close)
            self.assertTrue(wait_until(lambda: 'nazwa' in form.inputs))
            self.assertEqual(form.inputs['nazwa'].text(), 'Alfa')
            self.assertEqual(form.annual_year.value(), 2025)
            self.assertEqual([call.args[2] for call in sections.call_args_list], ['basic'])
            form.section_tabs.setCurrentWidget(form.section_pages['Notatki'])
            self.assertTrue(wait_until(lambda: 'Notatki' in form._card_tabs))
            self.assertEqual([call.args[2] for call in sections.call_args_list], ['basic', 'notes'])
            self.assertTrue(all(thread != get_ident() for thread in threads))

    def test_company_form_saves_pelnomocnictwa_table(self):
        from app.companies.company_form import CompanyForm
        from app.db.dao_companies import get_pelnomocnictwa
        form = CompanyForm(self.firma)
        rows = [form.pel_table.item(r, 0).data(Qt.ItemDataRole.UserRole) for r in range(form.pel_table.rowCount())]
        row = rows.index(self.emp)
        form.pel_table.item(row, 1).setCheckState(Qt.CheckState.Checked)
        form._save_pelnomocnictwa()
        self.assertEqual(get_pelnomocnictwa(self.firma), {"PEL": [self.emp], "UPL": []})

    def test_company_form_preserves_hidden_and_concurrently_added_authorizations(self):
        from app.companies.company_form import CompanyForm
        from app.db.dao_companies import get_pelnomocnictwa, update_pelnomocnictwa
        from app.db.dao_employees import set_employee_active
        inactive = self.make_employee("inactive@x.pl")
        other = self.make_employee("other@x.pl")
        set_pelnomocnictwa(self.firma, "PEL", [inactive])
        set_employee_active(inactive, False)
        form = CompanyForm(self.firma)
        update_pelnomocnictwa(self.firma, [("UPL", other, True)])
        rows = [form.pel_table.item(r, 0).data(Qt.ItemDataRole.UserRole) for r in range(form.pel_table.rowCount())]
        self.assertNotIn(inactive, rows)
        form.pel_table.item(rows.index(self.emp), 2).setCheckState(Qt.CheckState.Checked)
        form._save_pelnomocnictwa()
        authorizations = get_pelnomocnictwa(self.firma)
        self.assertEqual(authorizations["PEL"], [inactive])
        self.assertCountEqual(authorizations["UPL"], [other, self.emp])

    def test_company_form_full_save_succeeds(self):
        from unittest import mock
        from app.companies.company_form import CompanyForm
        from app.db.dao_companies import save_contact
        save_contact(self.firma, {"imie": "Jan", "nazwisko": "K", "email": "jan@x.pl"})
        form = CompanyForm(self.firma)
        form.inputs["pesel"].setText("44051401359")
        with mock.patch.object(form, "accept") as accept, mock.patch("app.companies.company_form.logger.exception", side_effect=lambda *a, **k: traceback.print_exc()):
            form._on_save()
        self.assertTrue(accept.called)

    def test_ceidg_addresses_survive_save_and_reopening_company_form(self):
        from app.companies.company_form import CompanyForm
        from app.companies.company_logic import ceidg_apply
        from app.db.dao_companies import get_company

        form = CompanyForm(self.firma)
        form.inputs["pesel"].setText("44051401359")
        addresses = {
            "dz": {
                "miasto": "Szczecin", "kod": "70-001", "ulica": "Kwiatowa",
                "budynek": "4", "lokal": "12", "wojewodztwo": "zachodniopomorskie",
                "powiat": "Szczecin", "gmina": "Szczecin", "kraj": "Polska",
            },
            "ko": {
                "miasto": "Police", "kod": "72-010", "ulica": "Szkolna",
                "budynek": "2", "lokal": "3", "wojewodztwo": "zachodniopomorskie",
                "powiat": "policki", "gmina": "Police", "kraj": "Polska",
            },
            "zam": {
                "miasto": "Gryfino", "kod": "74-100", "ulica": "Ogrodowa",
                "budynek": "15", "lokal": "7", "wojewodztwo": "zachodniopomorskie",
                "powiat": "gryfinski", "gmina": "Gryfino", "kraj": "Polska",
            },
        }

        def ceidg_address(values):
            return {("kodPocztowy" if key == "kod" else key): value
                    for key, value in values.items()}

        ceidg_apply(form, {
            "nazwa": "Alfa",
            "adresDzialalnosci": ceidg_address(addresses["dz"]),
            "adresKorespondencyjny": ceidg_address(addresses["ko"]),
        })
        # Adres zamieszkania jest edytowalny w formularzu, ale nie jest
        # obecnie automatycznie wypełniany w ceidg_apply.
        for key, value in addresses["zam"].items():
            form.inputs[f"zam_{key}"].setText(value)

        form._on_save()

        def database_field(prefix, field):
            if prefix == "dz":
                return {"kod": "kod_pocztowy", "budynek": "adres_budynek",
                        "lokal": "adres_lokal"}.get(field, field)
            suffix = "kod_pocztowy" if field == "kod" else field
            return f"adres_{'koresp' if prefix == 'ko' else 'zam'}_{suffix}"

        def assert_addresses_in_database_and_form(company_form):
            stored = get_company(self.firma)
            for prefix, values in addresses.items():
                for key, expected in values.items():
                    with self.subTest(address=prefix, field=key):
                        db_key = database_field(prefix, key)
                        self.assertEqual(stored[db_key], expected)
                        self.assertEqual(
                            company_form.inputs[f"{prefix}_{key}"].text(), expected
                        )

        # Wszystkie 9 pól każdego z 3 adresów w bazie i po ponownym otwarciu.
        reopened = CompanyForm(self.firma)
        assert_addresses_in_database_and_form(reopened)

        # Ponowny zapis bez zmian nie może wyczyścić żadnego z 27 pól.
        reopened._on_save()
        reopened_again = CompanyForm(self.firma)
        assert_addresses_in_database_and_form(reopened_again)

    def test_company_form_passes_selected_civil_type_to_lookup(self):
        from unittest import mock
        from app.companies.company_form import CompanyForm

        form = CompanyForm(self.firma)
        form.inputs["forma_dzialalnosci"].setCurrentText("Spółka cywilna")
        with mock.patch("app.companies.company_form.ceidg_fetch") as fetch:
            form._on_ceidg()
        fetch.assert_called_once()
        selected_lookup = fetch.call_args.kwargs["fetch"]
        with mock.patch(
            "app.companies.company_form.lookup_company_by_nip",
            return_value={"nip": "9240000010"},
        ) as lookup:
            selected_lookup("9240000010")
        lookup.assert_called_once_with(
            "9240000010", forma_dzialalnosci="Spółka cywilna"
        )

    def test_month_picker_switches_year_and_month(self):
        from app.monthly_view.month_picker import MonthPicker
        from app.reports.import_dao import _prev_month
        picker = MonthPicker("2026-10")
        got = []
        picker.monthChanged.connect(got.append)
        picker._shift_year(-1)
        picker._choose(8)
        self.assertEqual((picker.currentText(), got), ("2025-08", ["2025-08"]))
        self.assertEqual((_prev_month("2026-09"), _prev_month("2026-01")), ("2026-08", "2025-12"))

    def test_monthly_view_has_delivered_column(self):
        from app.monthly_view.monthly_view_ui import MonthlyViewPage
        from tests.test_review_optimizations import wait_until

        page = MonthlyViewPage(self.emp)
        self.assertTrue(wait_until(lambda: not page._monthly_reads._jobs))
        self.assertTrue(any("Komplet" in t for t in visible_headers(page)))

    def test_main_window_uses_one_polish_module_tab_bar_above_content(self):
        from PyQt6.QtCore import QCoreApplication, QEvent
        from app.main_ui import OfficeManagerApp
        from app.notifications import NotificationCenter
        from app.utils.background import CommandRunner, TaskRunner

        # This checks the navigation shell. Startup reads from its other views
        # must not keep using the test schema while tearDown drops it.
        with (
            mock.patch.object(TaskRunner, 'submit'),
            mock.patch.object(CommandRunner, 'submit'),
            mock.patch.object(NotificationCenter, 'refresh'),
            mock.patch.object(OfficeManagerApp, '_start_email_reminders'),
            mock.patch.object(OfficeManagerApp, '_start_saldeo_push_watcher'),
        ):
            win = OfficeManagerApp(self.emp)
            try:
                tabs = win.workspace_tabs
                items = [tabs.tabText(i) for i in range(tabs.count())]
                layout = win.centralWidget().layout()
                self.assertIs(layout.itemAt(1).widget(), tabs)
                self.assertIs(layout.itemAt(2).widget(), win.pages)
            finally:
                win.close()
                win.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertIn("Pulpit", items)
        self.assertIn("Kalendarz", items)
        self.assertEqual(items[1:3], ["Księgowość", "Kadry"])
        self.assertNotIn("Widok miesięczny", items)
        self.assertNotIn("Sprawdzanie", items)
        self.assertNotIn("Dashboard", items)

    def test_monthly_tabs_split_by_role_and_activity_sum(self):
        from app.db.dao_companies import save_company
        from app.monthly_view.monthly_view_ui import MonthlyViewPage
        from tests.test_review_optimizations import wait_until

        kadrowa = self.make_employee("kadry@example.com", "Ola", "Kadrowa")
        save_company({"nazwa": "Tylko Kadry", "kadrowa_id": kadrowa})
        save_company({"nazwa": "Tylko Ksiegowosc", "ksiegowa_id": kadrowa})
        page = MonthlyViewPage(kadrowa)
        self.assertTrue(wait_until(lambda: not page._monthly_reads._jobs))
        self.assertEqual(page.employee_combo.currentData(), kadrowa)
        self.assertEqual([page.model_kadry.get_row(i)["nazwa"] for i in range(page.model_kadry.rowCount())],
                         ["Tylko Kadry"])
        self.assertEqual([page.model_ks.get_row(i)["nazwa"] for i in range(page.model_ks.rowCount())],
                         ["Tylko Ksiegowosc"])
        self.assertTrue(page.activity_label.text().startswith("Aktywność pracownika:"))

    def test_polish_translations_load(self):
        from app.utils.i18n import install_polish_translations
        self.assertTrue(install_polish_translations(_app))


def visible_headers(page):
    from PyQt6.QtWidgets import QTableView
    headers = []
    for table in page.findChildren(QTableView):
        model = table.model()
        if model is None:
            continue
        for col in range(model.columnCount()):
            headers.append(str(model.headerData(col, Qt.Orientation.Horizontal) or ""))
    return headers


if __name__ == "__main__":
    unittest.main()
