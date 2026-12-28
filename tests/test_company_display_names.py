from unittest.mock import patch

from PyQt6.QtCore import QDate, Qt
from PyQt6.QtWidgets import QApplication

from app.companies.company_names import company_display_name
from app.db.dao_companies import get_companies_filtered, list_companies, save_partner
from app.db.dao_conn import get_conn
from app.db.dao_invoices import create_manual_invoice, get_invoice_by_id
from app.db.dao_tasks import list_tasks, list_tasks_for_timer, save_task
from tests.base import DbTestCase

_app = QApplication.instance() or QApplication(['company-display-names'])


class CompanyDisplayNamesTests(DbTestCase):
    def setUp(self):
        super().setUp()
        self.full = 'PPHU Usługi Handlowe Jan Kowalski'
        self.short = 'Kowalski Jan'
        self.company_id = self.make_company(self.full, nazwa_skrocona=self.short)

    def test_lists_keep_legal_name_but_sort_and_search_by_short_name(self):
        other = self.make_company('AAAA Pełna', nazwa_skrocona='Żak Adam')
        rows = [r for r in list_companies(1) if r['id'] in {self.company_id, other}]
        self.assertEqual([r['id'] for r in rows], [self.company_id, other])
        self.assertEqual((rows[0]['nazwa'], rows[0]['nazwa_skrocona']), (self.full, self.short))
        self.assertIn(self.company_id, {r['id'] for r in get_companies_filtered('Kowalski Jan', 'Wszystkie', None, 1)})
        self.assertEqual(company_display_name({'nazwa': 'Full', 'nazwa_skrocona': '  '}), 'Full')

    def test_pasted_nip_matches_across_formats_and_keeps_the_status_filter(self):
        company = self.make_company("Przykład", nip="1234563218")
        for query in ("PL 123-456-32-18", "123 456 32 18", "123456"):
            self.assertEqual([row["id"] for row in get_companies_filtered(query, "Aktywne", None, 1)], [company])
        self.assertEqual(get_companies_filtered("PL 123-456-32-18", "Archiwalne", None, 1), [])
        with get_conn() as conn:
            conn.execute("UPDATE firmy SET nip='PL 123-456-32-18' WHERE id=%s", (company,))
        self.assertEqual([row["id"] for row in get_companies_filtered("1234563218", "Wszystkie", None, 1)], [company])

    def test_task_picker_and_task_timer_labels_use_short_name(self):
        from app.tasks.tasks_ui import TaskDialog
        task_id = save_task('Test', firma_id=self.company_id, pracownik_id=1, actor_id=1)
        task = next(t for t in list_tasks(viewer_id=1) if t['id'] == task_id)
        self.assertEqual(task['firma_nazwa'], self.short)
        timer_task = next(t for t in list_tasks_for_timer(1, self.company_id) if t['id'] == task_id)
        self.assertEqual(timer_task['firma_nazwa'], self.short)
        dialog = TaskDialog(None, 1, list_companies(1), [], task)
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.company.currentText(), self.short)
        self.assertEqual(dialog.company.currentData(), self.company_id)

    def test_only_civil_companies_with_a_shared_short_name_include_partners(self):
        overlapping = self.make_company('Nazwa wspólna s.c.', nazwa_skrocona=self.short.lower(), forma_dzialalnosci='s.c.')
        unique = self.make_company('Wyjątkowa s.c.', forma_dzialalnosci='s.c.')
        for company in (overlapping, unique):
            save_partner(company, {'imie_pierwsze': 'Iga', 'nazwisko': 'Testowa'})
        labels = {row['id']: company_display_name(row) for row in list_companies(1)}
        self.assertEqual(labels[self.company_id], self.short)
        self.assertEqual(labels[overlapping], f'{self.short.lower()} — Iga Testowa')
        self.assertEqual(labels[unique], 'Wyjątkowa s.c.')

    def test_calendar_picker_uses_short_name(self):
        from app.kalendarz.calendar_ui import EventDialog
        with patch('app.kalendarz.calendar_ui.google_sync.calendars_for', return_value=[]):
            dialog = EventDialog(1, QDate(2026, 11, 6))
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.company.itemText(dialog.company.findData(self.company_id)), self.short)

    def test_year_end_rows_use_the_current_short_name_for_an_existing_snapshot(self):
        from app.db.dao_year_end import list_year_end

        list_year_end(2025)
        with get_conn() as conn:
            conn.execute("UPDATE firmy SET nazwa_skrocona=%s WHERE id=%s", ('Nowy skrót', self.company_id))
        company = next(row for row in list_year_end(2025) if row['id'] == self.company_id)
        self.assertEqual(company_display_name(company), 'Nowy skrót')
        self.assertEqual(company['nazwa'], self.full)

    def test_rws_worksheet_resolves_company_names_from_an_older_service(self):
        from app.accounting.holiday_ui import ContributionHolidays

        company = {'id': self.company_id, 'nazwa': self.full}
        row = {'firma_id': self.company_id, 'firma': self.full, 'statuses': []}
        payload = {'companies': [company], 'rows': [row], 'source_rows': [row], 'configured': True}
        view = ContributionHolidays(1)
        self.addCleanup(view.close)
        with patch('app.accounting.holiday_ui.read_tracking_year', return_value=payload), \
             patch('app.remote.state.client', return_value=object()), \
             patch('app.db.dao_companies.list_companies', return_value=[
                 {**company, 'nazwa_skrocona': self.short},
             ]) as lookup:
            view.loaded(view._read_year((2026,)))
        lookup.assert_called_once_with(1)
        self.assertEqual(view.table.item(0, 0).text(), self.short)
        self.assertEqual(view.payload['source_rows'][0]['firma'], self.short)
        view.set_company_filter(self.full)
        self.assertEqual(view.table.rowCount(), 1)

    def test_invoice_search_uses_short_name_but_document_keeps_legal_name(self):
        from app.invoices.manual_invoice_dialog import ManualInvoiceDialog
        dialog = ManualInvoiceDialog()
        self.addCleanup(dialog.close)
        dialog._search_buyers('Kowalski Jan')
        item = next(dialog.results.item(i) for i in range(dialog.results.count())
                    if dialog.results.item(i).data(Qt.ItemDataRole.UserRole) == {'typ': 'firma', 'id': self.company_id})
        self.assertIn(self.short, item.text())
        self.assertNotIn('PPHU', item.text())
        invoice_id = create_manual_invoice('firma', self.company_id,
            [{'nazwa': 'Usługa', 'ilosc': 1, 'jednostka': 'szt.', 'cena_netto': 100, 'vat': 23}],
            '2026-11-06', '2026-11-06', '2026-11-13')
        self.assertEqual(get_invoice_by_id(invoice_id)['nabywca_pelna'], self.full)
