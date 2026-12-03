"""The invoice buyer filter scopes all four tabs."""
from pathlib import Path
from unittest.mock import patch

from PyQt6.QtCore import QSettings

from app.db.dao_conn import get_conn
from app.db.dao_invoices import create_manual_invoice, create_or_update_invoice, mark_exported
from app.db.dao_kontrahenci import save_kontrahent
from app.db.dao_payments import record_manual_payment
from app.db.dao_services import add_company_extra_service
from app.invoices.faktury_ui import FakturyPage
from tests.base import DbTestCase
from tests.test_review_optimizations import wait_until


class InvoiceCompanyFilterTests(DbTestCase):
    def test_changing_buyer_filters_all_tabs_without_reopening_the_page(self):
        period = '2026-09'
        positions = [{'nazwa': 'Usługa', 'ilosc': 1, 'cena_netto': 100, 'vat': 23}]
        first = self.make_company('Pierwsza firma')
        second = self.make_company('Druga firma')
        contractor = save_kontrahent({'typ': 'firma', 'nazwa': 'Nabywca zewnętrzny'})
        with get_conn() as conn:
            service = conn.execute(
                "INSERT INTO uslugi_dodatkowe (nazwa, cena_netto, stawka_vat) VALUES ('Czynność', 10, '23') RETURNING id",
            ).fetchone()[0]
        invoices = {}
        for buyer in (first, second, -contractor):
            buyer_type = 'firma' if buyer > 0 else 'kontrahent'
            issued = create_manual_invoice(buyer_type, abs(buyer), positions,
                                           '2026-09-10', '2026-09-10', '2026-09-24', actor_id=1)
            mark_exported([issued], 1)
            record_manual_payment(issued, '2026-09-11', '123.00', 1)
            draft = (create_or_update_invoice(buyer, period, positions, 100, 123) if buyer > 0
                     else create_manual_invoice(buyer_type, abs(buyer), positions,
                                                '2026-09-11', '2026-09-11', '2026-09-25', actor_id=1))
            invoices[buyer] = (issued, draft)
            if buyer > 0:
                add_company_extra_service(buyer, period, service, 1, 10, True)

        settings = QSettings(str(Path(self._tmp) / 'invoice-filter.ini'), QSettings.Format.IniFormat)
        with patch('app.invoices.faktury_ui.QSettings', return_value=settings):
            page = FakturyPage(1)
        self.addCleanup(page.close)
        page.month_button.setCurrentText(period)
        page.firma_combo.setCurrentIndex(page.firma_combo.findData(first))
        page.tabs.setCurrentWidget(page.tab_dodatkowe)
        activities = page.extra_activities

        self.assertTrue(wait_until(lambda: not activities._reads._jobs))
        self.assertEqual([row['firma_id'] for row in activities.rows], [first])
        page.firma_combo.setCurrentIndex(page.firma_combo.findData(second))
        self.assertTrue(wait_until(lambda: not activities._reads._jobs))
        self.assertEqual([row['firma_id'] for row in activities.rows], [second])

        page.tabs.setCurrentWidget(page.tab_rozliczenia)
        for buyer, expected_name in ((second, 'Druga firma'), (first, 'Pierwsza firma'),
                                     (-contractor, 'Nabywca zewnętrzny'), (None, None)):
            page.firma_combo.setCurrentIndex(page.firma_combo.findData(buyer))
            self.assertTrue(wait_until(lambda: not page._invoice_reads._jobs and not page._settlement_reads._jobs))
            expected_count = 3 if buyer is None else 1
            self.assertEqual(page.issued_table.rowCount(), expected_count)
            self.assertEqual(page.draft_table.rowCount(), expected_count)
            self.assertEqual(page.settlement_table.rowCount(), expected_count)
            if buyer is not None:
                issued, draft = invoices[buyer]
                self.assertEqual(int(page.issued_table.item(0, 0).text()), issued)
                self.assertEqual(int(page.draft_table.item(0, 0).text()), draft)
                self.assertEqual(page.settlement_table.item(0, 4).text(), expected_name)

        self.assertTrue(wait_until(lambda: not activities._reads._jobs))
        self.assertEqual({row['firma_id'] for row in activities.rows}, {first, second})
        page.firma_combo.setCurrentIndex(page.firma_combo.findData(-contractor))
        page.tabs.setCurrentWidget(page.tab_dodatkowe)
        self.assertTrue(wait_until(lambda: not activities._reads._jobs and not page._invoice_reads._jobs))
        self.assertEqual(activities.table.rowCount(), 0)
