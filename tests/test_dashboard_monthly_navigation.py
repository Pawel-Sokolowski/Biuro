import unittest
from unittest.mock import Mock, patch

from PyQt6.QtWidgets import QApplication, QWidget

from app.accounting.department_ui import DepartmentPage
from app.monthly_view import monthly_view_ui


_app = QApplication.instance() or QApplication(['dashboard-monthly'])


class DashboardMonthlyNavigationTests(unittest.TestCase):
    def setUp(self):
        self.permissions = self.enterContext(patch(
            'app.accounting.department_ui.allowed_tabs', return_value=['Widok miesięczny', 'Sprawdzanie'],
        ))
        logic = Mock(pracownik_id=7)
        logic.get_employee_filter_list.return_value = [(0, 'Wszyscy'), (7, 'Jan')]
        logic.format_seconds.return_value = '00:00:00'
        with (
            patch.object(monthly_view_ui, 'MonthlyViewLogic', return_value=logic),
            patch('app.preferences.department.default_department', return_value='payroll'),
            patch.object(monthly_view_ui.MonthlyViewPage, '_setup_timer'),
            patch.object(monthly_view_ui.MonthlyViewPage, '_reload_rows'),
        ):
            self.editor = monthly_view_ui.MonthlyViewPage(7)
        self.addCleanup(self.editor.close)
        self.read = self.editor._monthly_reads.submit = Mock()
        checking = QWidget()
        checking.refresh_async = Mock()
        self.page = DepartmentPage(7, 'accounting', self.editor, checking_factory=lambda *_: checking)
        self.addCleanup(self.page.close)

    def test_from_checking_opens_accounting_once_and_selects_missing_company_by_id(self):
        editor = self.editor
        self.page.tabs.setCurrentIndex(1)
        editor.status_combo.setCurrentText('Zawieszone')
        editor.delivery_combo.setCurrentText('Dostarczone')
        editor.stage_combo.setCurrentText('Wysłane wyniki')
        editor.month_combo.setCurrentText('2025')
        self.read.reset_mock()
        self.assertTrue(self.page.show_missing_documents('2026-03', 17))
        self.assertEqual(self.page.tabs.currentIndex(), 0)
        self.assertIs(editor.parentWidget(), self.page.tabs.currentWidget())
        self.assertIs(editor.tabs.currentWidget(), editor.table_ks)
        self.assertFalse(editor.month_combo.isWholeYear())
        self.assertEqual(editor.delivery_combo.currentText(), 'Niedostarczone')
        self.assertEqual(editor.stage_combo.currentText(), 'Wszystkie')
        self.read.assert_called_once()
        self.assertEqual(self.read.call_args.kwargs['key'], ('2026-03', 0, 'Aktywne'))
        self.read.call_args.args[1]([
            {'id': 5, 'nazwa': 'A', 'dokumenty_dostarczone': 1},
            {'id': 8, 'nazwa': 'B'}, {'id': 17, 'nazwa': 'B', 'ksiegowa_id': 9},
        ])
        self.assertEqual(editor.model_ks.rowCount(), 2)
        self.assertEqual([i.row() for i in editor.table_ks.selectionModel().selectedRows()], [1])

    def test_now_delivered_company_does_not_leave_another_row_selected(self):
        self.page.show_missing_documents('2026-03', 8)
        self.read.call_args.args[1]([{'id': 8, 'nazwa': 'A'}])
        self.page.show_missing_documents('2026-03', 17)
        self.assertFalse(self.editor.table_ks.selectionModel().hasSelection())
        self.read.call_args.args[1]([{'id': 8, 'nazwa': 'A'}, {'id': 17, 'dokumenty_dostarczone': 1}])
        self.assertFalse(self.editor.table_ks.selectionModel().hasSelection())
        self.assertIn('nie ma już', self.editor.activity_label.text())

    def test_user_filter_change_cancels_pending_selection(self):
        self.page.show_missing_documents('2026-03', 8)
        self.editor.stage_combo.setCurrentText('Brak')
        self.read.call_args.args[1]([{'id': 8, 'nazwa': 'A'}])
        self.assertFalse(self.editor.table_ks.selectionModel().hasSelection())

    def test_lost_monthly_permission_blocks_link_even_if_accounting_is_visible(self):
        self.permissions.return_value = ['Sprawdzanie']
        self.assertFalse(self.page.show_missing_documents('2026-03', 17))
        self.assertIsNone(self.editor.parentWidget())
        self.read.assert_not_called()
