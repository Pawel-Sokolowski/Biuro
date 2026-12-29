"""Interaction and pending-search safety on the client list."""
import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox

from app.companies import company_ui

_app = QApplication.instance() or QApplication(["company-list-tests"])


class CompanyListTests(unittest.TestCase):
    def setUp(self):
        self.page = company_ui.CompanyUI(12, defer_load=True)
        self.addCleanup(self.page.close)
        self.rows = [
            {"id": 7, "nazwa": "Alfa & Beta", "nazwa_skrocona": "Alfa", "status": "Aktywne"},
            {"id": 8, "nazwa": "Delta", "status": "Archiwalne"},
        ]
        self.page._backup_metadata = mock.Mock(return_value=({}, {}))
        self.page._reads.submit = lambda read, done, failed, **_: done(read())

    def test_enter_submits_immediately_and_clear_resets_both_filters_in_one_read(self):
        page = self.page
        with mock.patch.object(company_ui, "get_companies_filtered", return_value=[]) as search:
            page.status_filter.setCurrentText("Aktywne")
            page.search_input.setText("  alfa  ")
            self.assertTrue(page._search_timer.isActive())
            QTest.keyClick(page.search_input, Qt.Key.Key_Return)
            self.assertFalse(page._search_timer.isActive())
            self.assertIn("wyczyść filtry", page.results_label.text())
            page.btn_clear.click()
            self.assertFalse(page._search_timer.isActive())
            self.assertFalse(page.btn_clear.isEnabled())
            self.assertEqual(page.results_label.text(), "Brak firm na liście.")
            page._backup_metadata.assert_not_called()
            self.assertEqual(search.call_args_list, [
                mock.call("", "Aktywne", None, 12),
                mock.call("alfa", "Aktywne", None, 12),
                mock.call("", "Wszystkie", None, 12),
            ])

    def test_find_select_and_edit_from_keyboard(self):
        page = self.page
        with mock.patch.object(company_ui, "get_companies_filtered", return_value=self.rows[:1]):
            page.search_input.setText("Alfa")
            page.refresh_async()
        page.show()
        page.activateWindow()
        _app.processEvents()
        page.table.setFocus()
        QTest.keyClick(page.table, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(page.search_input.selectedText(), "Alfa")
        QTest.keyClick(page.search_input, Qt.Key.Key_Down)
        self.assertTrue(page.table.hasFocus())
        self.assertTrue(page.btn_edit.isEnabled())
        with mock.patch.object(company_ui, "CompanyForm") as form:
            form.return_value.exec.return_value = False
            QTest.keyClick(page.table, Qt.Key.Key_Return)
            form.assert_called_once_with(7, page, actor_id=12, defer_load=True)
            form.return_value.deleteLater.assert_called_once_with()

    def test_dashboard_shortcut_returns_to_company_list_and_resets_the_previous_query(self):
        page = self.page
        page.tabs.setCurrentIndex(1)
        self.assertEqual(page.tabs.tabText(1), "Kartoteki")
        page.search_input.setText("Delta")
        with mock.patch.object(company_ui, "get_companies_filtered", return_value=self.rows[:1]) as search:
            page.show_companies("Aktywne")
        self.assertEqual(page.tabs.currentIndex(), 0)
        self.assertFalse(page._search_timer.isActive())
        search.assert_called_once_with("", "Aktywne", None, 12)

    def test_down_while_typing_waits_for_matching_results_and_respects_focus_changes(self):
        page = self.page
        page._reads.submit = mock.Mock()
        page.show()
        page.activateWindow()
        _app.processEvents()
        page.search_input.setFocus()
        for query in ("Al", "Alfa"):
            page.search_input.setText(query)
            QTest.keyClick(page.search_input, Qt.Key.Key_Down)
            self.assertFalse(page._search_timer.isActive())
            self.assertFalse(page.table.isEnabled())
            if query == "Al":
                page.btn_search.setFocus()
            page._reads.submit.call_args.args[1]((self.rows[:1], {}, {}))
            if query == "Al":
                self.assertTrue(page.btn_search.hasFocus())
                page.search_input.setFocus()
        self.assertTrue(page.table.hasFocus())
        self.assertTrue(page.btn_edit.isEnabled())
        self.assertEqual(page.table.currentRow(), 0)

    def test_selection_actions_and_default_decline_for_deleting_the_named_company(self):
        page = self.page
        self.rows[0]["nazwa"] = "Alfa & Beta <Warszawa>"
        page._load_table(self.rows, {}, {})
        self.assertIn("Alfa &amp; Beta &lt;Warszawa&gt;", page.table.item(0, 1).toolTip())
        self.assertFalse(page.btn_delete.isEnabled())
        page.table.selectRow(1)
        self.assertTrue(page.btn_restore.isEnabled())
        page.table.selectRow(0)
        self.assertFalse(page.btn_restore.isEnabled())
        self.assertTrue(page.btn_documents.isEnabled())
        with (mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as ask,
              mock.patch.object(company_ui, "delete_company") as delete):
            page.btn_delete.click()
            self.assertIn("Alfa &amp; Beta &lt;Warszawa&gt;", ask.call_args.args[2])
            self.assertEqual(ask.call_args.args[-1], QMessageBox.StandardButton.No)
            delete.assert_not_called()
        page.table.clearSelection()
        self.assertFalse(page.btn_edit.isEnabled())

    def test_denied_restore_keeps_the_current_company_and_status(self):
        page = self.page
        page._load_table(self.rows, {}, {})
        page.table.selectRow(1)
        with (mock.patch.object(company_ui, "set_company_status", side_effect=PermissionError),
              mock.patch.object(QMessageBox, "warning") as warn,
              mock.patch.object(page, "_force_refresh") as refresh):
            page.btn_restore.click()
            self.assertEqual(warn.call_args.args[1], "Brak uprawnień")
            refresh.assert_not_called()
        self.assertEqual(page.table.currentRow(), 1)
        self.assertEqual(page.table.item(1, 4).text(), "Archiwalne")

    def test_stale_and_failed_reads_keep_actions_disabled_until_fresh_results_arrive(self):
        page = self.page
        page._load_table(self.rows, {}, {})
        page.table.selectRow(0)
        page._reads.submit = mock.Mock()
        page.refresh_async()
        page.refresh_async()
        page._reads.submit.assert_called_once()
        old_done = page._reads.submit.call_args.args[1]
        page.search_input.setText("Delta")
        old_done((self.rows, {}, {}))
        self.assertFalse(page.btn_delete.isEnabled())
        page.refresh_async()
        with self.assertLogs(company_ui.__name__, level="WARNING"):
            page._reads.submit.call_args.args[2](OSError("offline"))
        self.assertIn("Odśwież", page.results_label.text())
        self.assertFalse(page.table.isEnabled())
        page.btn_refresh.click()
        page._reads.submit.call_args.args[1]((self.rows[1:], {}, {}))
        self.assertTrue(page.table.isEnabled())
        self.assertEqual(page.results_label.text(), "Liczba firm: 1")
        self.assertEqual(page.table.item(0, 1).text(), "Delta")
        self.assertFalse(page.btn_delete.isEnabled())


if __name__ == "__main__":
    unittest.main()
