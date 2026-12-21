import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from app.db.dao_conn import get_conn
from app.db.dao_payments import LAST_BANK_STATEMENT_IMPORT_DAY
from app.reports.financial_reports import client_pricing_report, receivables_report, save_promised_payment_date
from tests.base import DbTestCase


class FinancialReportsTests(DbTestCase):
    today = date(2026, 12, 16)

    def setUp(self):
        super().setUp()
        now = patch('app.reports.financial_reports.warsaw_today', return_value=self.today)
        now.start()
        self.addCleanup(now.stop)
        self.company = self.make_company('Klient testowy', status='Aktywne')

    def make_invoice(self, number, days, *, amount=100, kind='faktura', company=True, source=None,
                     paid_in_full=False, status='wystawiona', month='2026-11', positions=()):
        with get_conn() as conn:
            return conn.execute("""
                INSERT INTO faktury(firma_id, miesiac, numer, termin_platnosci, rodzaj, kwota_netto, kwota_brutto,
                                    pozycje_json, status, eksportowana, dokument_zrodlowy_id, ksef_paid_in_full,
                                    nabywca_pelna, reczna)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'Nabywca ręczny', 1) RETURNING id
            """, (self.company if company else None, month, number,
                  (self.today + timedelta(days=days)).isoformat() if days is not None else None,
                  kind, amount, amount, json.dumps(positions), status, int(status == 'wystawiona'),
                  source, paid_in_full)).fetchone()[0]

    def test_receivables_use_open_positive_balances_and_all_aging_buckets(self):
        due_now = self.make_invoice('FV/001', 0)
        self.make_invoice('FV/002', 7)
        self.make_invoice('FV/003', 8)
        self.make_invoice('FV/004', -1)
        self.make_invoice('FV/005', -7)
        self.make_invoice('FV/006', -8)
        self.make_invoice('FV/007', -30)
        self.make_invoice('FV/008', -31)
        self.make_invoice('FV/009', None)
        self.make_invoice('FV/010', 0, paid_in_full=True)
        self.make_invoice('FK/011', 0, amount=-100, kind='korekta')
        self.make_invoice('PF/012', 0, kind='proforma')
        self.make_invoice('FV/013', 0, status='robocza')
        self.make_invoice('FV/014', 0, company=False)
        canceled = self.make_invoice('FV/015', 0)
        with get_conn() as conn:
            conn.execute('UPDATE faktury SET cancelled_at = now() WHERE id = %s', (canceled,))
            conn.execute("""
                INSERT INTO faktury_platnosci(faktura_id, data_zaplaty, kwota, sposob)
                VALUES (%s, %s, 24.31, 'bank')
            """, (due_now, self.today))
        report = receivables_report([self.company], 1)
        self.assertEqual(report['totals'], {
            'due_soon': Decimal('175.69'), 'later': 100, 'overdue_1_7': 200, 'overdue_8_30': 200,
            'overdue_31_plus': 100, 'no_due_date': 100,
        })
        self.assertEqual(report['total'], Decimal('875.69'))
        clients = receivables_report([], 1)['clients']
        self.assertEqual([(row['buyer'], row['total']) for row in clients],
                         [('Klient testowy', Decimal('875.69')), ('Nabywca ręczny', Decimal('100.00'))])

    def test_final_invoice_and_reminders_with_promise_edit(self):
        source = self.make_invoice('ZA/001', -45, amount=80, kind='zaliczkowa')
        final = self.make_invoice('FV/001', -10, source=source)
        with get_conn() as conn:
            conn.execute("""
                INSERT INTO faktury_platnosci(faktura_id, data_zaplaty, kwota, sposob)
                VALUES (%s, '2026-11-20', 70, 'gotowka'), (%s, '2026-12-10', 10, 'bank')
            """, (source, final))
            conn.execute("""
                INSERT INTO email_reminder_log(kind, target, scheduled_date, recipient, subject, body, status, sent_at)
                VALUES ('payments', %s, '2026-12-08', 'test@example.com', '', '', 'sent', '2026-12-08 23:30+00'),
                       ('payments', %s, '2026-12-10', 'test@example.com', '', '', 'failed', NULL)
            """, (str(final), str(final)))
            conn.execute('INSERT INTO app_settings(klucz, wartosc) VALUES (%s, %s)',
                         (LAST_BANK_STATEMENT_IMPORT_DAY, '2026-12-15'))
        promised = date(2026, 12, 22)
        save_promised_payment_date(final, None, promised, 1)
        report = receivables_report([], 1)
        self.assertEqual(report['statement_date'], date(2026, 12, 15))
        self.assertEqual(report['total'], 20)
        client, = report['clients']
        invoice, = client['invoices']
        self.assertEqual(client['last_reminder'], date(2026, 12, 9))
        self.assertEqual(invoice['promised_payment_date'], promised)
        self.assertEqual(invoice['due'], date(2026, 12, 6))
        with self.assertRaisesRegex(ValueError, 'Dane faktury zmieniły się'):
            save_promised_payment_date(final, None, self.today, 1)
        save_promised_payment_date(final, promised, None, 1)
        self.assertIsNone(receivables_report([], 1)['clients'][0]['invoices'][0]['promised_payment_date'])

    def test_pricing_uses_issued_fees_time_and_document_counts_once(self):
        months = ('2026-09', '2026-10', '2026-11')
        employee = self.make_employee()
        with get_conn() as conn:
            conn.execute("""
                UPDATE firmy SET stala_kwota_ksiegowosc = 100, fakturowac = 1, limit_dokumentow = 10
                WHERE id = %s
            """, (self.company,))
            conn.execute('UPDATE pracownicy SET stawka_godzinowa = 80 WHERE id = ANY(%s)', ([1, employee],))
            for month in months:
                conn.execute("""
                    INSERT INTO import_czas_pracy(firma_id, data, miesiac, pracownik_id, dzial, sekundy, hash)
                    VALUES (%s, %s, %s, 1, 'ksiegowosc', 7200, %s),
                           (%s, %s, %s, %s, 'inne_ksiegowosc', 3600, %s)
                """, (self.company, month + '-01', month, month + ':main',
                      self.company, month + '-01', month, employee, month + ':extra'))
                conn.execute('INSERT INTO statusy_miesieczne(firma_id, miesiac, ilosc_dok) VALUES (%s, %s, 11)',
                             (self.company, month))
        for month in months:
            self.make_invoice(f'FV/{month}', 0, month=month,
                              positions=[{'nazwa': 'Usługa księgowa', 'netto': 100}])
            self.make_invoice(None, 0, month=month, status='robocza',
                              positions=[{'nazwa': 'Inna usługa', 'netto': 999}])
        row, = client_pricing_report([], '2026-11', 1)['rows']
        self.assertEqual(len(row['reasons']), 3)
        self.assertEqual((row['revenue'], row['cost'], row['seconds'], row['extra_seconds']), (300, 720, 32400, 10800))
        self.assertEqual((row['document_count'], row['document_months']), (33, 3))
        with get_conn() as conn:
            conn.execute('UPDATE firmy SET fakturowac = 0 WHERE id = %s', (self.company,))
        row, = client_pricing_report([self.company], '2026-11', 1)['rows']
        self.assertEqual(len(row['reasons']), 2)
        with get_conn() as conn:
            conn.execute("""
                INSERT INTO import_faktury_pozycje(hash, firma_id, miesiac, rodzaj, wartosc_netto, waluta)
                VALUES ('eur', %s, '2026-11', 'ksiegowosc', 500, 'EUR')
            """, (self.company,))
        foreign = client_pricing_report([self.company], '2026-11', 1)
        self.assertEqual(foreign['foreign_currency_clients'], 1)
        self.assertEqual(foreign['rows'], [])

    def test_financial_operations_require_finance_access(self):
        actor = self.make_employee()
        invoice = self.make_invoice('FV/001', 0)
        for action, args in (
            (receivables_report, ([],)), (client_pricing_report, ([], '2026-11')),
            (save_promised_payment_date, (invoice, None, self.today)),
        ):
            with self.subTest(operation=action.__name__), self.assertRaises(PermissionError):
                action(*args, actor)

    def test_reports_ui_shows_invoice_details_and_exports_numeric_balances(self):
        from openpyxl import load_workbook
        from PyQt6.QtWidgets import QFileDialog, QMessageBox
        from app.reports.reports_ui import PRICING_MODE, RECEIVABLES_MODE, ReportsPage

        self.make_invoice('FV/001', -31, amount=125.50)
        self.make_invoice('FV/002', 1, amount=12.50, company=False)
        page = ReportsPage(1)
        self.addCleanup(page.deleteLater)
        page.mode_combo.setCurrentText(RECEIVABLES_MODE)
        page._generate_report()
        view = page.financial_report
        self.assertEqual(view.receivables.rowCount(), 2)
        self.assertEqual(view.invoices.item(0, 0).text(), 'FV/001')
        view.receivables.selectRow(1)
        view.invoices.selectRow(0)
        self.assertEqual(view.invoices.item(0, 0).text(), 'FV/002')
        self.assertTrue(view.edit.isEnabled())
        path = Path(self._tmp) / 'naleznosci.xlsx'
        with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(path), '')), \
                patch.object(QMessageBox, 'information'), patch.object(QMessageBox, 'critical') as error:
            page._export_to_excel()
            error.assert_not_called()
        workbook = load_workbook(path)
        self.addCleanup(workbook.close)
        self.assertEqual(workbook['Należności']['B2'].value, 138)
        self.assertEqual((workbook['Faktury']['B2'].value, workbook['Faktury']['C2'].value), ('FV/001', 125.5))
        self.assertEqual(workbook['Faktury']['D2'].value, '2026-11-15')
        page.mode_combo.setCurrentText(PRICING_MODE)
        page.pricing_end.setCurrentText('2026-11')
        page._generate_report()
        self.assertTrue(view.receivables.isHidden())
        self.assertFalse(view.prices.isHidden())
        self.assertIn('2026-09 – 2026-11', page.report_status.text())
