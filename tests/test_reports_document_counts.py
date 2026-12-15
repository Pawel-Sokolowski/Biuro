"""Regresja: raporty księgowości liczą dokumenty niezależnie od limitu firmy."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

from app.config import schema_context
from app.db.dao_conn import get_conn
from app.db.dao_monthly import save_month_status
from app.reports.reports_logic import (
    annual_document_limit_check, build_report, build_yearly_report, generate_annual_document_limit_activities,
)
from tests.base import DbTestCase, QT_APP


class AnnualDocumentLimitReportTests(unittest.TestCase):
    @unittest.skipUnless(QT_APP, "Requires Qt")
    def test_generate_button_uses_the_report_year_and_selected_billing_month(self):
        from app.accounting.annual_document_limit_ui import AnnualDocumentLimitPanel

        panel = AnnualDocumentLimitPanel(42)
        self.addCleanup(panel.close)
        with patch.object(panel.reader, 'submit'):
            panel.year.setValue(2025)
        self.assertEqual(panel.billing_month.monthText(), '2026-01')
        panel.billing_month.setCurrentText('2026-02')
        response = {'created': 1, 'existing': 0, 'missing_prices': ['Bez stawki']}
        with patch('app.accounting.annual_document_limit_ui.generate_annual_document_limit_activities',
                   return_value=response) as generate, patch.object(panel.writer, 'submit') as submit:
            panel.generate_button.click()
            work, done, _ = submit.call_args.args
            self.assertFalse(panel.generate_button.isEnabled())
            done(work())
        generate.assert_called_once_with(42, 2025, '2026-02')
        self.assertTrue(panel.generate_button.isEnabled())
        self.assertIn('Bez stawki', panel.generation_status.text())

    @unittest.skipUnless(QT_APP, "Requires Qt")
    def test_panel_shows_yearly_allowance_with_older_server_payload(self):
        from app.accounting.annual_document_limit_ui import AnnualDocumentLimitPanel

        panel = AnnualDocumentLimitPanel(42)
        self.addCleanup(panel.close)
        panel.rows = [{
            "id": 1, "nazwa": "Firma", "nip": "1112223344", "limit_dokumentow": 100,
            "dokumenty": 1200, "miesiace_ponad_limit": 1, "dokumenty_ponad_limit": 20,
        }]
        panel.render()
        self.assertEqual([panel.table.item(0, column).text() for column in (3, 4, 5)], ["1200", "1200", "0"])
        self.assertIn("ponad limit roczny: 0", panel.status.text())

    @unittest.skipUnless(QT_APP, "Requires Qt")
    def test_panel_explains_a_failed_read_on_a_server_without_the_feature_flag(self):
        from app.accounting.annual_document_limit_ui import AnnualDocumentLimitPanel

        panel = AnnualDocumentLimitPanel(42)
        self.addCleanup(panel.close)
        with patch("app.accounting.annual_document_limit_ui.client", return_value=Mock(server_features=set())), \
                patch.object(panel.reader, "submit") as submit:
            panel.refresh()
            submit.call_args.args[2](PermissionError("Brak uprawnień do tej operacji."))
        self.assertIn("zaktualizuj", panel.status.text())
        self.assertIn("worker/API", panel.status.text())


class AccountingDocumentReportsTests(DbTestCase):
    def setUp(self):
        super().setUp()
        self.firma_bez_limitu = self.make_company("Bez limitu", limit_dokumentow=0)
        self.firma_z_limitem = self.make_company("Z limitem", limit_dokumentow=5)

    def _status(self, firma_id, month, documents, seconds=0):
        save_month_status(
            firma_id, month,
            {"ilosc_dok": documents, "sekundy_ksiegowosc": seconds},
        )

    def _record_remaining_months(self, company_id):
        for month in range(2, 13):
            save_month_status(company_id, f'2026-{month:02d}', {'ilosc_dok': 0, '_manual_document_count': True})

    def test_without_limit_monthly_view_count_is_in_accounting_report(self):
        self._status(self.firma_bez_limitu, "2026-01", 13, 7200)
        row = build_report([self.firma_bez_limitu], ["2026-01"])[self.firma_bez_limitu]["2026-01"]
        self.assertEqual(row["dokumenty"], 13)
        self.assertEqual(row["godziny_ksiegowosc"], 7200)

    def test_with_limit_show_total_documents_not_limit_or_overage(self):
        self._status(self.firma_z_limitem, "2026-02", 12)
        row = build_report([self.firma_z_limitem], ["2026-02"])[self.firma_z_limitem]["2026-02"]
        self.assertEqual(row["dokumenty"], 12)  # nie 5 i nie 7

    def test_annual_overage_agrees_with_monthly_view_and_billing_when_counts_disagree(self):
        from app.invoices.faktury_logic import FakturyLogic
        from app.monthly_view.monthly_view_logic import MonthlyViewLogic

        self._status(self.firma_z_limitem, "2026-01", 55)
        self._status(self.firma_z_limitem, "2026-03", 8)
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO dokumenty (firma_id, data_wyst) VALUES (%s, '2026-03-10'), (%s, '2026-03-11')",
                (self.firma_z_limitem, self.firma_z_limitem),
            )
            admin = conn.execute('SELECT id FROM pracownicy WHERE is_admin = 1').fetchone()[0]
        report = annual_document_limit_check(admin, 2026)
        annual = next(row for row in report['companies'] if row['id'] == self.firma_z_limitem)
        month = next(row for row in MonthlyViewLogic(admin).get_monthly_rows('2026-03', 0, 'Wszystkie')
                     if row['id'] == self.firma_z_limitem)
        billed = FakturyLogic()._get_document_count_for_invoice(self.firma_z_limitem, '2026-04', 0)
        self.assertEqual((annual['dokumenty'], annual['dokumenty_ponad_limit'], month['ilosc_dok'], billed), (63, 3, 8, 8))

    def test_counts_are_separate_by_company_and_month(self):
        self._status(self.firma_bez_limitu, "2026-04", 3)
        self._status(self.firma_z_limitem, "2026-04", 7)
        self._status(self.firma_bez_limitu, "2026-05", 4)

        data = build_report(
            [self.firma_bez_limitu, self.firma_z_limitem],
            ["2026-04", "2026-05"],
        )
        self.assertEqual(data[self.firma_bez_limitu]["2026-04"]["dokumenty"], 3)
        self.assertEqual(data[self.firma_bez_limitu]["2026-05"]["dokumenty"], 4)
        self.assertEqual(data[self.firma_z_limitem]["2026-04"]["dokumenty"], 7)
        self.assertEqual(data[self.firma_z_limitem]["2026-05"]["dokumenty"], 0)

    def test_annual_report_contains_monthly_view_counts(self):
        self._status(self.firma_bez_limitu, "2026-07", 33)
        report = build_yearly_report(self.firma_bez_limitu, 2026)
        self.assertEqual(len(report), 12)
        self.assertEqual(report["2026-07"]["dokumenty"], 33)
        self.assertEqual(report["2026-08"]["dokumenty"], 0)

    def test_annual_limit_check_compares_full_year_counts_for_all_companies(self):
        for month, documents in enumerate((8, 4, 6) + (5,) * 9, start=1):
            self._status(self.firma_z_limitem, f"2026-{month:02d}", documents)
        self._status(self.firma_bez_limitu, "2026-01", 15)
        with get_conn() as conn:
            admin_id = conn.execute("SELECT id FROM pracownicy WHERE is_admin=1").fetchone()[0]
            expected_company_ids = {row[0] for row in conn.execute("SELECT id FROM firmy")}

        result = annual_document_limit_check(admin_id, 2026)
        companies = {row["id"]: row for row in result["companies"]}

        self.assertEqual(result["year"], 2026)
        self.assertEqual(set(companies), expected_company_ids)
        limited = companies[self.firma_z_limitem]
        self.assertEqual(limited["limit_roczny"], 60)
        self.assertEqual(limited["dokumenty"], 63)
        self.assertEqual(limited["dokumenty_ponad_limit"], 3)
        unmetered = companies[self.firma_bez_limitu]
        self.assertEqual(unmetered["dokumenty"], 15)
        self.assertEqual(unmetered["dokumenty_ponad_limit"], 0)

    def test_annual_limit_check_balances_uneven_months(self):
        company = self.make_company("Limit 100", limit_dokumentow=100)
        for month, documents in enumerate((120, 80) + (100,) * 10, start=1):
            self._status(company, f"2026-{month:02d}", documents)
        with get_conn() as conn:
            admin = conn.execute("SELECT id FROM pracownicy WHERE is_admin = 1").fetchone()[0]

        report = annual_document_limit_check(admin, 2026)
        row = next(item for item in report["companies"] if item["id"] == company)
        self.assertEqual((row["limit_roczny"], row["dokumenty"], row["dokumenty_ponad_limit"]), (1200, 1200, 0))

    def test_annual_report_respects_manual_and_imported_zero_counts(self):
        company = self.firma_z_limitem
        for month in ('2026-01', '2026-02', '2026-04'):
            self._status(company, month, 0)
        with get_conn() as conn:
            conn.execute("""
                INSERT INTO dokumenty(firma_id, data_wyst)
                SELECT %s, make_date(2026, m, 10) FROM generate_series(1,4) m
            """, (company,))
            conn.execute("""
                INSERT INTO monthly_document_imports(firma_id, miesiac, source_name)
                SELECT %s, month, 'synthetic' FROM unnest(ARRAY['2026-02','2026-03']) month
            """, (company,))
            conn.execute("INSERT INTO app_settings(klucz, wartosc) VALUES (%s, '1')",
                         (f'manual_document_count_{company}_2026-01',))
        monthly = build_yearly_report(company, 2026)
        self.assertEqual([monthly[month]['dokumenty'] for month in ('2026-01', '2026-02', '2026-03', '2026-04')],
                         [0, 0, 1, 1])
        report = annual_document_limit_check(1, 2026)
        row = next(item for item in report['companies'] if item['id'] == company)
        self.assertEqual(row['dokumenty'], 2)

    def test_annual_overage_creates_only_billable_prepaid_activities_once(self):
        from app.db.dao_invoices import get_invoice_for_company_month, get_invoice_positions
        from app.db.dao_services import list_extra_activities
        from app.invoices.faktury_logic import FakturyLogic

        with get_conn() as conn:
            conn.execute("INSERT INTO cenniki(klucz, cena_netto_ksiegowosc, cena_za_dokument_ponad_limit) "
                         "VALUES ('Roczny', 450, 3.25)")
            actor = conn.execute('SELECT id FROM pracownicy WHERE is_admin = 1').fetchone()[0]
        prepaid = self.make_company('Opłacona z góry', fakturowac=0, limit_dokumentow=100,
                                    cena_ponad_limit=2.5, glowny_cennik='Roczny')
        from_catalogue = self.make_company('Stawka z cennika', fakturowac=0, limit_dokumentow=100,
                                           glowny_cennik='Roczny')
        regular = self.make_company('Miesięczne faktury', fakturowac=1, limit_dokumentow=100,
                                    glowny_cennik='Roczny')
        within_limit = self.make_company('W limicie', fakturowac=0, limit_dokumentow=100, cena_ponad_limit=5)
        without_rate = self.make_company('Bez stawki', fakturowac=0, limit_dokumentow=100)
        for company in (prepaid, from_catalogue, regular, without_rate):
            self._status(company, '2026-01', 1208)
        self._status(within_limit, '2026-01', 1200)
        self._status(self.firma_bez_limitu, '2026-01', 1400)
        for company in (prepaid, from_catalogue, within_limit, without_rate):
            self._record_remaining_months(company)

        billing_month = '2027-01'
        result = generate_annual_document_limit_activities(actor, 2026, billing_month)
        self.assertEqual((result['created'], result['existing'], result['missing_prices']), (2, 0, ['Bez stawki']))
        self.assertFalse(result['incomplete'])
        activities = {item['firma_id']: item for item in list_extra_activities(actor)}
        self.assertEqual(set(activities), {prepaid, from_catalogue})
        for company, price in ((prepaid, 2.5), (from_catalogue, 3.25)):
            item = activities[company]
            self.assertEqual(item['nazwa'], 'Roczne rozliczenie limitu dokumentów')
            self.assertEqual((item['miesiac'], item['ilosc'], item['cena_netto'], item['fakturowac'], item['state']),
                             (billing_month, 8, price, 1, 'done'))
        self.assertIsNone(get_invoice_for_company_month(prepaid, billing_month))

        logic = FakturyLogic()
        invoices = logic.generate_and_save_invoices_for_month(billing_month, firma_id=prepaid)
        self.assertEqual((invoices['created'], invoices['errors']), (1, []))
        invoice = get_invoice_for_company_month(prepaid, billing_month)
        positions = get_invoice_positions(invoice['id'])
        self.assertEqual([(line['extra_service_row_id'], line['netto']) for line in positions],
                         [(activities[prepaid]['id'], 20.0)])
        monthly = logic.generate_invoice_positions(regular, '2026-02')
        self.assertEqual([line['ilosc'] for line in monthly if line['nazwa'].startswith('Cena ponad limit')], [1108])

        repeated = generate_annual_document_limit_activities(actor, 2026, '2027-02')
        self.assertEqual((repeated['created'], repeated['existing'], repeated['missing_prices']), (0, 2, ['Bez stawki']))
        self.assertEqual(len(list_extra_activities(actor)), 2)

    def test_issued_annual_charge_stays_allocated_in_the_trash(self):
        from app.db.dao_invoices import get_invoice_for_company_month, list_trashed_invoices, mark_exported
        from app.db.dao_invoices import restore_trashed_invoice, trash_invoice
        from app.db.dao_services import list_extra_activities
        from app.invoices.faktury_logic import FakturyLogic

        company = self.make_company('Roczna dopłata', fakturowac=0, limit_dokumentow=100, cena_ponad_limit=2.5)
        self._status(company, '2026-01', 1208)
        self._record_remaining_months(company)
        month = '2027-01'
        self.assertEqual(generate_annual_document_limit_activities(1, 2026, month)['created'], 1)
        logic = FakturyLogic()
        self.assertEqual(logic.generate_and_save_invoices_for_month(month, firma_id=company)['created'], 1)
        invoice_id = get_invoice_for_company_month(company, month)['id']
        mark_exported([invoice_id], 1)
        trash_invoice(invoice_id, 1)
        trash, = list_trashed_invoices(1)
        activity, = list_extra_activities(1)
        self.assertTrue(activity['invoice_in_trash'])
        self.assertTrue(activity['invoice_issued'])
        self.assertEqual(logic.generate_and_save_invoices_for_month(month, firma_id=company)['created'], 0)
        self._status(company, '2026-02', 1)
        self.assertEqual(generate_annual_document_limit_activities(1, 2026, month)['issued_conflicts'], ['Roczna dopłata'])
        # Older releases dropped this reservation when the original was trashed.
        with get_conn() as conn:
            conn.execute('DELETE FROM faktury_uslugi_dodatkowe WHERE trash_id = %s', (trash['id'],))
        self.assertEqual(logic.generate_and_save_invoices_for_month(month, firma_id=company)['created'], 1)
        duplicate = get_invoice_for_company_month(company, month)['id']
        from app.db.invoice_recovery_schema import apply
        with get_conn() as conn:
            apply(conn)
        with self.assertRaisesRegex(ValueError, 'wystawionej fakturze w koszu'):
            mark_exported([duplicate], 1)
        from app.db.dao_invoices import delete_draft_invoice
        delete_draft_invoice(duplicate)
        restore_trashed_invoice(trash['id'], 1)
        activity, = list_extra_activities(1)
        self.assertEqual(activity['invoice_id'], invoice_id)
        self.assertFalse(activity['invoice_in_trash'])

    def test_concurrent_generation_with_different_billing_months_creates_one_activity(self):
        company = self.make_company('Rozliczenie równoległe', fakturowac=0, limit_dokumentow=100, cena_ponad_limit=2)
        self._status(company, '2026-01', 1201)
        self._record_remaining_months(company)
        with get_conn() as conn:
            actor = conn.execute('SELECT id FROM pracownicy WHERE is_admin = 1').fetchone()[0]
        ready = Barrier(2, timeout=10)

        def generate(month):
            with schema_context(self.schema_name):
                ready.wait()
                return generate_annual_document_limit_activities(actor, 2026, month)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(generate, ['2027-01', '2027-02']))
        self.assertCountEqual([(result['created'], result['existing']) for result in results], [(1, 0), (0, 1)])
        with get_conn() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM zadania WHERE firma_id = %s', (company,)).fetchone()[0], 1)

    def test_missing_counts_block_generation_until_explicit_zero_counts_are_recorded(self):
        company = self.make_company('Brak danych rocznych', fakturowac=0, limit_dokumentow=100, cena_ponad_limit=2.5)
        self._status(company, '2026-01', 1208)
        self._status(company, '2026-02', 0)
        result = generate_annual_document_limit_activities(1, 2026, '2027-01')
        self.assertEqual((result['created'], result['incomplete']), (0, ['Brak danych rocznych']))
        report = annual_document_limit_check(1, 2026)
        row = next(item for item in report['companies'] if item['id'] == company)
        self.assertEqual(row['missing_months'], [f'2026-{month:02d}' for month in range(2, 13)])

        self._record_remaining_months(company)
        result = generate_annual_document_limit_activities(1, 2026, '2027-01')
        self.assertEqual((result['created'], result['incomplete']), (1, []))

    def test_corrected_counts_update_activity_and_draft_then_flag_an_issued_invoice(self):
        from app.db.dao_invoices import get_invoice_for_company_month, get_invoice_positions, mark_exported
        from app.db.dao_services import list_extra_activities
        from app.invoices.faktury_logic import FakturyLogic

        company = self.make_company('Korygowany limit', fakturowac=0, limit_dokumentow=100, cena_ponad_limit=2.5)
        self._status(company, '2026-01', 1208)
        self._record_remaining_months(company)
        month = '2027-01'
        generate_annual_document_limit_activities(1, 2026, month)
        self._status(company, '2026-02', 10)
        result = generate_annual_document_limit_activities(1, 2026, month)
        self.assertEqual(result['updated'], 1)
        self.assertEqual(list_extra_activities(1)[0]['ilosc'], 18)
        self.assertEqual(FakturyLogic().generate_and_save_invoices_for_month(month, firma_id=company)['created'], 1)
        draft = get_invoice_for_company_month(company, month)
        self.assertEqual(get_invoice_positions(draft['id'])[0]['netto'], 45)

        self._status(company, '2026-02', 12)
        with self.assertRaisesRegex(ValueError, 'roczny limit dokumentów'):
            mark_exported([draft['id']], 1)
        result = generate_annual_document_limit_activities(1, 2026, month)
        self.assertEqual(result['updated'], 1)
        self.assertEqual(get_invoice_positions(draft['id'])[0]['netto'], 50)
        mark_exported([draft['id']], 1)

        self._status(company, '2026-02', 0)
        result = generate_annual_document_limit_activities(1, 2026, month)
        self.assertEqual(result['issued_conflicts'], ['Korygowany limit'])
        self.assertEqual(get_invoice_positions(draft['id'])[0]['netto'], 50)
        self.assertEqual(list_extra_activities(1)[0]['ilosc'], 20)


if __name__ == "__main__":
    unittest.main()
