"""Regresja: raporty księgowości liczą dokumenty niezależnie od limitu firmy."""
import unittest
from unittest.mock import Mock, patch

from app.db.dao_conn import get_conn
from app.db.dao_monthly import save_month_status
from app.reports.reports_logic import annual_document_limit_check, build_report, build_yearly_report
from tests.base import DbTestCase, QT_APP


class AnnualDocumentLimitReportTests(unittest.TestCase):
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
                SELECT %s, '2026-0' || m || '-10' FROM generate_series(1,4) m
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


if __name__ == "__main__":
    unittest.main()
