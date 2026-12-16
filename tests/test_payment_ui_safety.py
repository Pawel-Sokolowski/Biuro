"""Bezpieczne potwierdzanie rozliczeń i wybór właściwego wiersza w GUI."""
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog, QLineEdit, QMessageBox

from app.db.dao_conn import get_conn
from app.db.dao_invoices import create_or_update_invoice, get_invoice_by_id, mark_exported
from app.db.dao_payments import record_cash_payment
from app.invoices.payments_ui import BankPaymentReview, record_cash_in_dialog
from app.invoices.faktury_ui import KsefUnmatchedDialog
from tests.base import DbTestCase


class BankReviewSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["payment-safety-tests"])

    def setUp(self):
        self.invoices = [{"id": 11, "numer": "FV/1/2026", "buyer": "Klient", "balance": Decimal("40.00")}]
        self.transfers = [
            {"id": 1, "data_operacji": "2026-09-07", "kwota": Decimal("123"), "remaining": Decimal("123"), "tytul": "FV/1/2026"},
            {"id": 2, "data_operacji": "2026-09-08", "kwota": Decimal("123"), "remaining": Decimal("123"), "tytul": "FV/1/2026"},
        ]
        self.choices_patch = patch("app.invoices.payments_ui.list_invoice_choices", return_value=self.invoices)
        self.transfers_patch = patch("app.invoices.payments_ui.list_unsettled_transfers", return_value=self.transfers)
        companies_patch = patch("app.invoices.payments_ui.list_company_choices", return_value=[])
        companies_patch.start()
        self.addCleanup(companies_patch.stop)
        summary_patch = patch("app.invoices.payments_ui.bank_import_summary", return_value={"total": 2, "database": "test", "schema": "public"})
        summary_patch.start()
        self.addCleanup(summary_patch.stop)
        self.choices_patch.start()
        self.transfers_patch.start()
        self.addCleanup(self.choices_patch.stop)
        self.addCleanup(self.transfers_patch.stop)
        self.dialog = BankPaymentReview(1)
        self.addCleanup(self.dialog.close)

    def test_non_pln_import_is_visible_without_offering_settlement(self):
        self.transfers[0]["waluta"] = "EUR"
        self.dialog.all_imports.setChecked(True)
        self.assertTrue(self.dialog.all_imports.isChecked())
        self.assertEqual(self.dialog.table.rowCount(), 2)
        self.assertFalse(self.dialog.table.cellWidget(0, self.dialog.COL_INVOICE).isEnabled())
        self.assertIsNone(self.dialog.table.cellWidget(0, self.dialog.COL_INVOICE).currentData())
        self.dialog.table.selectRow(0)
        with patch("app.invoices.payments_ui.confirm_bank_payment") as confirm, patch.object(QMessageBox, "warning"):
            self.dialog._confirm()
        confirm.assert_not_called()

    def test_default_queue_requests_only_unsettled_transfers_and_history_is_optional(self):
        with patch('app.invoices.payments_ui.list_unsettled_transfers',return_value=[]) as read:
            self.dialog.refresh()
            self.assertFalse(self.dialog.all_imports.isChecked())
            read.assert_called_once_with(1,include_all=False,limit=100)
            self.dialog.all_imports.setChecked(True)
            self.assertTrue(read.call_args.kwargs['include_all'])

    def test_editing_invoice_selects_its_transfer_and_caps_split_amount(self):
        self.dialog.table.cellWidget(1, 5).setCurrentIndex(0)
        self.dialog.table.cellWidget(1, 5).setCurrentIndex(1)
        self.assertEqual(self.dialog.table.currentRow(), 1)
        self.assertEqual(self.dialog.table.cellWidget(1, 6).text(), "40.00")
        with patch("app.invoices.payments_ui.confirm_bank_payment") as confirm, \
             patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
             patch.object(QMessageBox, "information"):
            self.dialog._confirm()
        confirm.assert_called_once_with(2, 11, Decimal("40.00"), 1)

    def test_editing_amount_selects_its_transfer(self):
        self.dialog.table.setCurrentCell(0, 0)
        editor = self.dialog.table.cellWidget(1, 6)
        editor.clear()
        QTest.keyClicks(editor, "20")
        self.assertEqual(self.dialog.table.currentRow(), 1)

    def test_bank_sender_is_shown_before_title_and_technical_id_is_hidden(self):
        self.transfers[0].update(kontrahent="NADAWCA Z BANKU", tytul="TYTUŁ PRZELEWU")
        self.dialog.refresh()
        self.assertTrue(self.dialog.table.isColumnHidden(0))
        self.assertEqual(self.dialog.table.horizontalHeaderItem(3).text(), "Nadawca z wyciągu")
        self.assertEqual(self.dialog.table.item(0, 3).text(), "NADAWCA Z BANKU")
        self.assertEqual(self.dialog.table.item(0, 4).text(), "TYTUŁ PRZELEWU")
        self.assertEqual(self.dialog.table.horizontalHeaderItem(7).text(), "Wybrany kontrahent")

    def test_explicit_encoding_is_remembered_and_passed_to_import(self):
        self.dialog.settings = Mock()
        self.dialog.encoding.blockSignals(True)
        self.dialog.encoding.setCurrentIndex(0)
        self.dialog.encoding.blockSignals(False)
        self.dialog.encoding.setCurrentIndex(self.dialog.encoding.findData("iso8859_2"))
        gui_processed_events = Event()

        def import_after_gui_event(*args, **kwargs):
            if not gui_processed_events.wait(3):
                raise RuntimeError('Interfejs nie obsłużył zdarzenia podczas importu.')
            return {"all": 1, "new": 1, "duplicates": 0}

        with patch("app.invoices.payments_ui.QFileDialog.getOpenFileName", return_value=("statement.sta", "")), \
             patch("app.invoices.payments_ui.import_mt940_file", side_effect=import_after_gui_event) as importer, \
             patch.object(QMessageBox, "exec") as error, \
             patch.object(QMessageBox, "information") as success:
            self.dialog._import_file()
            self.assertFalse(self.dialog.btn_import.isEnabled())
            QTimer.singleShot(0, gui_processed_events.set)
            self.wait_for_import()
            error.assert_not_called()
            success.assert_called_once()
        self.assertTrue(self.dialog.btn_import.isEnabled())
        importer.assert_called_once_with("statement.sta", 1, encoding="iso8859_2")
        self.dialog.settings.setValue.assert_called_with("mt940/encoding", "iso8859_2")

    def test_unexpected_import_error_is_available_in_dialog_details(self):
        details = []

        def inspect_error(dialog):
            details.append(dialog.detailedText())
            self.assertEqual(dialog.text(), "Nie udało się zaimportować wyciągu.")
            return 0

        with patch("app.invoices.payments_ui.QFileDialog.getOpenFileName", return_value=("statement.sta", "")), \
             patch("app.invoices.payments_ui.import_mt940_file", side_effect=RuntimeError("missing bank column")), \
             patch.object(QMessageBox, "exec", inspect_error), \
             patch.object(QMessageBox, "information") as success, \
             patch.object(self.dialog, "refresh") as refresh, \
             self.assertLogs("app.invoices.payments_ui", level="ERROR"):
            self.dialog._import_file()
            self.wait_for_import()
        self.assertEqual(len(details), 1)
        self.assertIn("RuntimeError: missing bank column", details[0])
        success.assert_not_called()
        refresh.assert_not_called()

    def wait_for_import(self):
        for _ in range(200):
            if self.dialog._import_thread is None:
                break
            QTest.qWait(10)
        self.assertIsNone(self.dialog._import_thread)

    def test_choices_survive_refresh_after_another_transfer_is_settled(self):
        self.dialog.table.cellWidget(1, 5).setCurrentIndex(1)
        self.dialog.table.cellWidget(1, 6).setText("15.00")
        self.dialog.refresh()
        self.assertEqual(self.dialog.table.cellWidget(1, 5).currentData(), 11)
        self.assertEqual(self.dialog.table.cellWidget(1, 6).text(), "15.00")
        self.assertEqual(self.dialog.table.cellWidget(0, 5).currentData(), 11)

    def test_remembered_amount_is_capped_to_invoice_balance_after_refresh(self):
        self.dialog.table.cellWidget(1, 5).setCurrentIndex(1)
        self.dialog.table.cellWidget(1, 6).setText("30.00")
        self.invoices[0]["balance"] = Decimal("10.00")
        self.dialog.refresh()
        self.assertEqual(self.dialog.table.cellWidget(1, 6).text(), "10.00")

    def test_unselected_invoice_and_declined_confirmation_never_write(self):
        self.dialog.table.cellWidget(0, 5).setCurrentIndex(0)
        with patch("app.invoices.payments_ui.confirm_bank_payment") as confirm, \
             patch.object(QMessageBox, "warning"):
            self.dialog._confirm()
            confirm.assert_not_called()
        self.dialog.table.cellWidget(0, 5).setCurrentIndex(1)
        with patch("app.invoices.payments_ui.confirm_bank_payment") as confirm, \
             patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            self.dialog._confirm()
            confirm.assert_not_called()

    def test_invalid_amounts_are_rejected_before_confirmation(self):
        self.dialog.table.cellWidget(0, 5).setCurrentIndex(1)
        for amount in ("NaN", "Infinity", "0", "-1", "1.001", "41.00"):
            with self.subTest(amount=amount):
                self.dialog.table.cellWidget(0, 6).setText(amount)
                with patch("app.invoices.payments_ui.confirm_bank_payment") as confirm, \
                     patch.object(QMessageBox, "question") as question, \
                     patch.object(QMessageBox, "warning") as warning:
                    self.dialog._confirm()
                confirm.assert_not_called()
                question.assert_not_called()
                warning.assert_called_once()

    def test_contractor_filter_is_per_transfer_and_has_manual_override(self):
        self.invoices[0].update(firma_id=101, buyer="Klient A", nip="1111111111")
        self.invoices.extend([
            {"id": 12, "firma_id": 202, "numer": "FV/2/2026", "buyer": "Klient B", "nip": "2222222222", "balance": Decimal("40")},
            {"id": 13, "firma_id": 101, "numer": "FV/OLD/2025", "buyer": "Klient A", "nip": "1111111111", "balance": Decimal("50")},
        ])
        self.transfers[1]["tytul"] = "FV/2/2026"
        self.dialog.refresh()
        first, second = (self.dialog.table.cellWidget(row, 5) for row in (0, 1))
        self.assertEqual({first.itemData(i) for i in range(1, first.count())}, {11, 13})
        self.assertEqual({second.itemData(i) for i in range(1, second.count())}, {12})
        self.assertEqual(first.currentData(), 11)
        override = self.dialog.table.cellWidget(0, 8)
        self.assertFalse(override.isChecked())
        override.setChecked(True)
        self.assertEqual({first.itemData(i) for i in range(1, first.count())}, {11, 12, 13})
        first.setCurrentIndex(first.findData(12))
        override.setChecked(False)
        self.assertIsNone(first.currentData())
        contractor = self.dialog.table.cellWidget(0, 7)
        self.assertTrue(contractor.isEditable())
        contractor.setCurrentIndex(contractor.findData("firma:202"))
        self.assertEqual({first.itemData(i) for i in range(1, first.count())}, {12})
        self.assertEqual(contractor.currentText(), "Klient B")

    def test_bulk_confirmation_cannot_overallocate_same_invoice(self):
        self.dialog.table.cellWidget(0, 5).setCurrentIndex(1)
        self.dialog.table.cellWidget(1, 5).setCurrentIndex(1)
        with patch("app.invoices.payments_ui.confirm_bank_payment") as confirm, \
             patch.object(QMessageBox, "question") as question, \
             patch.object(QMessageBox, "warning"):
            self.dialog._confirm_all()
        confirm.assert_not_called()
        question.assert_not_called()

    def test_ambiguous_contractor_keeps_manual_invoice_choice_available(self):
        self.invoices[0].update(firma_id=101)
        self.invoices.append({"id": 12, "firma_id": 202, "numer": "FV/2/2026", "buyer": "Klient", "balance": Decimal("40")})
        self.transfers[0].update(tytul="Zapłata", kontrahent="Klient")
        self.dialog.refresh()
        override = self.dialog.table.cellWidget(0, 8)
        combo = self.dialog.table.cellWidget(0, 5)
        self.assertTrue(override.isChecked())
        self.assertTrue(override.isEnabled())
        self.assertEqual({combo.itemData(i) for i in range(1, combo.count())}, {11, 12})
        self.assertIsNone(combo.currentData())

    def test_deleting_transfer_requires_confirmation(self):
        with patch("app.invoices.payments_ui.delete_bank_transaction") as delete, \
             patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            self.dialog._delete_selected()
        delete.assert_not_called()
        with patch("app.invoices.payments_ui.delete_bank_transaction") as delete, \
             patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
             patch.object(QMessageBox, "information"):
            self.dialog._delete_selected()
        delete.assert_called_once_with(1, 1, preserve_payments=True)

    def test_october_transfer_filters_september_invoice_despite_different_payer_name(self):
        self.invoices[0].update(
            firma_id=101, numer="FV/0091/09/2026", buyer="FIRMA SP.J.", miesiac="2026-09", balance=Decimal("1279.20"),
        )
        self.invoices.append({
            "id": 12, "firma_id": 202, "numer": "FV/INNA/10/2026", "buyer": "IMIE NAZWISKO",
            "miesiac": "2026-10", "balance": Decimal("1279.20"),
        })
        self.transfers[0].update(
            data_operacji="2026-10-13", kwota=Decimal("1279.20"), remaining=Decimal("1279.20"),
            tytul="FV/0091/09/2026 FIRMA SP.J.", kontrahent="IMIE NAZWISKO",
        )
        self.dialog.refresh()
        combo = self.dialog.table.cellWidget(0, 5)
        self.assertEqual({combo.itemData(i) for i in range(1, combo.count())}, {11})
        self.assertIn("FV/0091/09/2026", combo.itemText(1))
        self.assertEqual(self.dialog.table.cellWidget(0, 7).currentText(), "FIRMA SP.J.")
        self.assertEqual(combo.currentData(), 11)
        self.assertEqual(self.dialog.table.cellWidget(0, 6).text(), "1279.20")

    def test_starred_suggestion_is_preselected_but_never_settled_without_confirmation(self):
        self.invoices[0].update(numer="FV/0091/09/2026", balance=Decimal("1279.20"))
        self.transfers[0].update(kwota=Decimal("1279.20"), remaining=Decimal("1279.20"),
                                 tytul="FV/0091/09/2026")
        self.dialog.refresh()
        combo = self.dialog.table.cellWidget(0, 5)
        self.assertTrue(combo.itemText(1).startswith("★"))
        self.assertEqual(combo.currentIndex(), 1)
        with patch("app.invoices.payments_ui.confirm_bank_payment") as confirm, \
             patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            self.dialog._confirm()
        confirm.assert_not_called()

    def test_bulk_confirmation_lists_invoice_allocations_before_saving(self):
        for row in (0, 1):
            self.dialog.table.cellWidget(row, 5).setCurrentIndex(1)
            self.dialog.table.cellWidget(row, 6).setText("20.00")
        with patch("app.invoices.payments_ui.confirm_bank_payment") as confirm, \
             patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as question:
            self.dialog._confirm_all()
        confirm.assert_not_called()
        text = question.call_args.args[2]
        self.assertIn("Przelew #1", text)
        self.assertIn("Przelew #2", text)
        self.assertIn("FV/1/2026", text)


class InvoicePaymentActionSafetyTests(DbTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["payment-safety-tests"])

    def setUp(self):
        super().setUp()
        self._pages = []
        self.company_id = self.make_company("Klient UI")
        positions = [{"nazwa": "Księgowość", "ilosc": 1, "netto": 100, "brutto": 123, "vat": 23}]
        self.invoice_id = create_or_update_invoice(self.company_id, "2026-09", positions, 100, 123)
        conn = get_conn()
        try:
            conn.execute("UPDATE faktury SET numer = 'FV/001/09/2026' WHERE id = %s", (self.invoice_id,))
            conn.commit()
        finally:
            conn.close()
        mark_exported([self.invoice_id], 1)

    def tearDown(self):
        from tests.test_review_optimizations import wait_until

        try:
            for page in self._pages:
                page.close()
                page._invoice_reads.invalidate()
                page._settlement_reads.invalidate()
                self.assertTrue(wait_until(lambda: not (page._invoice_reads._jobs or page._settlement_reads._jobs
                                                        or page._invoice_commands._jobs)))
        finally:
            super().tearDown()

    def test_manual_payment_dialog_defaults_amount_and_accepts_date_before_issuance(self):
        from PyQt6.QtWidgets import QDateEdit
        from PyQt6.QtCore import QDate
        from app.invoices.payments_ui import record_payment_in_dialog
        from app.db.dao_payments import get_invoice_payment_summary
        captured = []
        def accept(form):
            amount = form.findChild(QLineEdit)
            captured.append(amount.text())
            calendar = form.findChild(QDateEdit)
            self.assertTrue(calendar.calendarPopup())
            self.assertTrue(calendar.calendarWidget().isNavigationBarVisible())
            calendar.calendarWidget().setCurrentPage(2026, 8)
            calendar.calendarWidget().showPreviousMonth()
            self.assertEqual(calendar.calendarWidget().monthShown(), 7)
            calendar.setDate(QDate(2026, 8, 5))
            amount.setText("45,67")
            return QDialog.DialogCode.Accepted
        with patch.object(QDialog, "exec", accept), patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.assertTrue(record_payment_in_dialog(get_invoice_by_id(self.invoice_id), 1))
        self.assertEqual(captured, ["123.00"])
        summary = get_invoice_payment_summary(self.invoice_id, 1)
        self.assertEqual(summary["paid"], Decimal("45.67"))
        self.assertEqual(summary["balance"], Decimal("77.33"))
        self.assertEqual(str(summary["payments"][0]["data_zaplaty"]), "2026-08-05")
        self.assertIsNone(summary["payments"][0]["transakcja_id"])

    def test_invoice_paid_filter_includes_manual_and_cash_payments(self):
        from app.db.dao_payments import record_manual_payment
        page = self.page()
        def count(state):
            page.payment_filter.setCurrentIndex(page.payment_filter.findData(state))
            page.refresh()
            return page.issued_table.rowCount()
        self.assertEqual(count("unpaid"), 1)
        self.assertEqual(count("paid"), 0)
        record_manual_payment(self.invoice_id, "2026-08-01", "23.00", 1)
        self.assertEqual(count("partial"), 1)
        self.assertEqual(count("unpaid"), 1)
        record_cash_payment(self.invoice_id, "2026-08-02", "100.00", 1)
        self.assertEqual(count("paid"), 1)
        self.assertEqual(page.issued_table.item(0, 8).text(), "123.00")
        self.assertEqual(count("unpaid"), 0)
        self.assertEqual(count("partial"), 0)
        self.assertEqual(count("all"), 1)

    def test_invoice_paid_filter_includes_invoices_paid_in_ksef(self):
        with get_conn() as conn:
            conn.execute("UPDATE faktury SET ksef_paid_in_full = true WHERE id = %s", (self.invoice_id,))
        page = self.page()
        page.payment_filter.setCurrentIndex(page.payment_filter.findData("unpaid"))
        page.refresh()
        self.assertEqual(page.issued_table.rowCount(), 0)
        page.payment_filter.setCurrentIndex(page.payment_filter.findData("paid"))
        page.refresh()
        self.assertEqual(page.issued_table.rowCount(), 1)
        self.assertEqual(page.issued_table.item(0, 8).text(), "0.00")
        self.assertEqual(page.issued_table.item(0, 9).text(), "0.00")
        self.assertEqual(page.issued_table.item(0, page.ISSUED_PAID_COLUMN).text(), "wg KSeF")

    def test_payment_read_failure_does_not_classify_all_invoices_as_unpaid(self):
        page = self.page()
        with patch("app.invoices.faktury_ui.payments_for_invoices", side_effect=RuntimeError("read failed")):
            page.refresh()
        self.assertEqual(page.issued_table.rowCount(), 0)
        self.assertIn("Nie udało się", page.payment_filter_status.text())
        page.refresh()
        self.assertEqual(page.issued_table.rowCount(), 1)
        self.assertEqual(page.payment_filter_status.text(), "")

    def test_manual_payment_keeps_overpayment_and_permission_guards(self):
        from app.db.dao_payments import record_manual_payment, PaymentError
        record_manual_payment(self.invoice_id, "2026-08-01", "123.00", 1)
        with self.assertRaises(PaymentError):
            record_manual_payment(self.invoice_id, "2026-08-02", "1.00", 1)
        employee = self.make_employee("no-finance@example.com")
        with self.assertRaises(PermissionError):
            record_manual_payment(self.invoice_id, "2026-08-01", "1.00", employee)

    def test_unmatched_ksef_invoice_can_be_assigned_from_searchable_company_list(self):
        item = {
            "invoice_number": "FV/KSEF/1", "buyer_nip": "9999999999",
            "buyer_name": "Nabywca z KSeF", "reason": "brak firmy o NIP-ie nabywcy",
            "ksef_number": "KSEF-1", "data": {"number": "FV/KSEF/1"},
        }
        dialog = KsefUnmatchedDialog([item], 1)
        self.addCleanup(dialog.close)
        company = dialog.table.cellWidget(0, 4)
        self.assertTrue(company.isEditable())
        index = next(i for i in range(company.count()) if company.itemData(i) == ("firma", self.company_id))
        company.setCurrentIndex(index)
        with patch("app.invoices.faktury_ui.assign_downloaded_invoice", return_value=("utworzone", 99)) as assign:
            dialog._assign(0)
        assign.assert_called_once_with(
            item["data"], "KSEF-1", company_id=self.company_id, contractor_id=None)
        self.assertFalse(company.isEnabled())

    def page(self):
        from app.invoices.faktury_ui import FakturyPage
        page = FakturyPage(1)
        self._pages.append(page)
        page.month_button.setCurrentText("2026-09")
        page.refresh()
        page.issued_table.selectRow(0)
        return page

    def test_issued_and_draft_toolbars_have_requested_buttons_in_order(self):
        from PyQt6.QtWidgets import QPushButton
        page = self.page()

        def texts(tab):
            layout = tab.layout().itemAt(0).layout()
            return [layout.itemAt(i).widget().text() for i in range(layout.count())
                    if isinstance(layout.itemAt(i).widget(), QPushButton) and layout.itemAt(i).widget().isVisibleTo(tab)]

        self.assertEqual(texts(page.tab_wystawione), [
            "Podgląd faktury", "JPK_V7M", "Wystaw korektę", "Anuluj fakturę", "Pobierz z KSeF",
            "Pobierz fakturę z KSeF", "Wyślij zaznaczone do KSeF", "Status wysyłki KSeF", "Rozlicz MT940", "Zapłacono",
            "Wyślij pdf e-mailem", "Historia wysyłki…", "Przypomnij o płatności…", "Przenieś do kosza", "Kosz…"])
        drafts = texts(page.tab_robocze)
        self.assertEqual(drafts[:2], ["Edytuj pozycje poniżej", "Dane faktury..."])
        self.assertNotIn("Generuj faktury", drafts)
        # Tworzenie i wystawianie jest na jednym pasku akcji nad zakładkami.
        actions = [page.btn_new_draft.text(), page.btn_issue.text(), page.btn_issue_ksef.text(),
                   page.btn_generate_all.text(), page.btn_contractors.text(), page.btn_refresh.text()]
        self.assertEqual(actions, ["Nowa robocza", "Wystaw zaznaczone", "Wystaw i wyślij do KSeF",
                                   "Generuj faktury", "Kontrahenci", "Odśwież"])
        self.assertIs(page.btn_issue, page.btn_export)

    def test_cash_dialog_defaults_to_remaining_balance(self):
        record_cash_payment(self.invoice_id, "2026-09-06", "23.00", 1)
        captured = []

        def cancel(form):
            captured.append(form.findChild(QLineEdit).text())
            return QDialog.DialogCode.Rejected

        with patch.object(QDialog, "exec", cancel):
            self.assertFalse(record_cash_in_dialog(get_invoice_by_id(self.invoice_id), 1))
        self.assertEqual(captured, ["100.00"])

    def test_fully_paid_invoice_does_not_open_cash_form(self):
        record_cash_payment(self.invoice_id, "2026-09-07", "123.00", 1)
        with patch.object(QDialog, "exec") as show_form, patch.object(QMessageBox, "information"):
            self.assertFalse(record_cash_in_dialog(get_invoice_by_id(self.invoice_id), 1))
        show_form.assert_not_called()

    def test_issued_is_default_and_correction_opens_drafts_by_widget(self):
        from app.monthly_view.month_picker import MonthPicker
        page = self.page()
        self.assertIsInstance(page.month_button, MonthPicker)
        self.assertEqual(page.month_button.currentText(), "2026-09")
        self.assertIs(page.tabs.currentWidget(), page.tab_wystawione)
        self.assertEqual(page.issued_table.horizontalHeaderItem(5).text(), "Podgląd")
        self.assertTrue(page.issued_table.isColumnHidden(0))
        self.assertTrue(page.draft_table.isColumnHidden(0))
        self.assertIsNone(page.issued_table.cellWidget(0, 5))
        from app.invoices.list_table import PreviewDelegate
        self.assertIsInstance(page.issued_table.itemDelegateForColumn(5), PreviewDelegate)
        self.assertEqual(page.issued_table.columnWidth(3), 72)
        self.assertEqual(page.issued_table.columnWidth(6), 78)
        self.assertEqual(page.issued_table.columnWidth(7), 78)
        self.assertGreaterEqual(page.issued_table.columnWidth(2), 240)
        self.assertEqual(page.issued_table.columnWidth(13), 100)
        self.assertEqual(page.issued_table.columnWidth(14), 100)
        headers = [page.issued_table.horizontalHeaderItem(i).text() for i in range(page.issued_table.columnCount())]
        self.assertEqual(headers[6:8], ["Netto", "Brutto"])
        self.assertEqual(headers[page.ISSUED_PAID_AMOUNT_COLUMN], "Rozliczono")
        self.assertEqual(headers[page.ISSUED_REMAINING_COLUMN], "Pozostało")
        brutto = Decimal(page.issued_table.item(0, 7).text())
        paid = Decimal(page.issued_table.item(0, page.ISSUED_PAID_AMOUNT_COLUMN).text())
        remaining = Decimal(page.issued_table.item(0, page.ISSUED_REMAINING_COLUMN).text())
        self.assertEqual(paid + remaining, brutto)
        with patch("app.invoices.faktury_ui.QInputDialog.getText", return_value=("Korekta", True)), \
             patch.object(page, "_open_editor") as open_editor:
            page._create_correction()
        self.assertIs(page.tabs.currentWidget(), page.tab_robocze)
        open_editor.assert_called_once()

    def test_invoice_number_opens_local_pdf_preview(self):
        page = self.page()
        with patch("app.invoices.faktury_ui.InvoicePreviewDialog") as preview:
            page._on_issued_cell_clicked(0, page.ISSUED_NUMBER_COLUMN)
        preview.assert_called_once()
        self.assertEqual(preview.call_args.args[0]["id"], self.invoice_id)
        preview.return_value.exec.assert_called_once()

    def test_invoice_preview_saves_a_real_pdf(self):
        from app.db.dao_app_settings import set_setting
        from app.invoices.invoice_preview import InvoicePreviewDialog, invoice_html
        set_setting("faktury_sprzedawca_nazwa", "Biuro Pełne Dane sp. z o.o.")
        set_setting("faktury_sprzedawca_nip", "1234567890")
        set_setting("faktury_sprzedawca_adres", "Testowa 1")
        conn = get_conn()
        conn.execute(
            "UPDATE faktury SET ksef_numer=%s, ksef_nip_wysylki=%s, ksef_hash_faktury=%s WHERE id=%s",
            ("1234567890-20260907-AAAAAA-AA", "1234567890", "QUJDRA==", self.invoice_id),
        )
        conn.commit()
        conn.close()
        invoice = get_invoice_by_id(self.invoice_id)
        # Model the identity captured when this fixture invoice was issued.
        invoice['seller_snapshot'] = {'sprzedawca_nazwa': 'Biuro Pełne Dane sp. z o.o.', 'sprzedawca_nip': '1234567890', 'sprzedawca_adres': 'Testowa 1'}
        rendered = invoice_html(invoice, [{"nazwa": "Usługa", "ilosc": 1, "cena_netto": 100,
                                           "vat": 23, "netto": 100, "brutto": 123}])
        self.assertIn("Biuro Pełne Dane sp. z o.o.", rendered)
        self.assertIn("data:image/png;base64,", rendered)  # kod QR
        self.assertIn('<table width="100%"', rendered)
        self.assertIn("Razem do zapłaty", rendered)
        dialog = InvoicePreviewDialog(invoice)
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.invoice["nabywca_pelna"], "Klient UI")
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "faktura.pdf"
            with patch("app.invoices.invoice_preview.QFileDialog.getSaveFileName",
                       return_value=(str(destination), "PDF (*.pdf)")), \
                 patch("app.invoices.invoice_preview.QMessageBox.information"):
                dialog._save_pdf()
            self.assertTrue(destination.read_bytes().startswith(b"%PDF"))

    def test_stale_draft_selection_cannot_trigger_cash_action(self):
        page = self.page()
        from app.db.dao_invoices import get_invoice_by_id
        draft_snapshot = dict(get_invoice_by_id(self.invoice_id), eksportowana=0)
        with patch("app.invoices.faktury_ui.get_invoice_by_id", return_value=draft_snapshot), patch("app.invoices.faktury_ui.record_cash_in_dialog") as cash, patch.object(QMessageBox, "warning"):
            page._mark_cash_payment()
        cash.assert_not_called()

    def test_financial_permission_is_required_before_opening_cash_dialog(self):
        page = self.page()
        with patch("app.invoices.faktury_ui.is_administrator", return_value=False), \
             patch("app.invoices.faktury_ui.can", return_value=False), \
             patch("app.invoices.faktury_ui.record_cash_in_dialog") as cash, \
             patch.object(QMessageBox, "warning"):
            page._mark_cash_payment()
        cash.assert_not_called()

    def test_ksef_transmission_starts_automatic_batch_without_xml_file(self):
        page = self.page()
        with patch("app.invoices.faktury_ui.ksef_configured", return_value=True), \
             patch("app.invoices.faktury_ui.QFileDialog.getOpenFileName") as picker, \
             patch.object(page, "_start_ksef_batch") as start, \
             patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            page._send_selected_to_ksef()
        start.assert_called_once_with([self.invoice_id], send=True)
        picker.assert_not_called()


class KsefSyncStateTests(unittest.TestCase):
    def _page(self, thread):
        from types import SimpleNamespace
        return SimpleNamespace(_ksef_thread=thread, _cleanup_ksef_sync=Mock())

    def test_sync_running_reflects_thread_state_and_cleans_finished_one(self):
        from app.invoices.faktury_ui import FakturyPage
        self.assertFalse(FakturyPage._sync_running(self._page(None)))
        running = self._page(Mock(isRunning=Mock(return_value=True)))
        self.assertTrue(FakturyPage._sync_running(running))
        running._cleanup_ksef_sync.assert_not_called()
        finished = self._page(Mock(isRunning=Mock(return_value=False)))
        self.assertFalse(FakturyPage._sync_running(finished))
        finished._cleanup_ksef_sync.assert_called_once()

    def test_deleted_qt_thread_is_treated_as_finished(self):
        from app.invoices.faktury_ui import FakturyPage
        page = self._page(Mock(isRunning=Mock(side_effect=RuntimeError("deleted"))))
        self.assertFalse(FakturyPage._sync_running(page))
        page._cleanup_ksef_sync.assert_called_once()


if __name__ == "__main__":
    unittest.main()
