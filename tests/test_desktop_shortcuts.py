"""Access checks and failure handling on desktop navigation."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PyQt6.QtWidgets import QStackedWidget
from app.main_ui import OfficeManagerApp
from app.tasks.tasks_ui import TasksPage
from tests.base import QT_APP


@unittest.skipUnless(QT_APP, "Requires Qt")
class ShortcutTests(unittest.TestCase):
    def setUp(self):
        self.window = SimpleNamespace(pracownik_id=3, workspace_tabs=Mock(), pages=QStackedWidget(), page_kadry=Mock())
        self.addCleanup(self.window.pages.close)
        self.warning = self.enterContext(patch('app.main_ui.QMessageBox.warning'))
        self.allowed = self.enterContext(patch('app.security.authorization.allowed_tabs', return_value=['Sprawdzanie']))

    def test_ezla_rechecks_current_assignee_and_access_before_opening_payroll(self):
        window = self.window
        target = {'kind': 'ezla', 'company_id': 17, 'month': '2026-03', 'company': 'Alfa'}
        with patch('app.main_ui.get_company') as read:
            self.allowed.return_value = ['Widok miesięczny']
            self.assertFalse(OfficeManagerApp._open_ezla_notification(window, target))
            read.assert_not_called()
            self.allowed.return_value = ['Sprawdzanie']
            for row in (None, {'kadrowa_id': 4}, {'kadrowa_id': 3, 'status': 'Archiwalne'}):
                read.return_value = row
                self.assertFalse(OfficeManagerApp._open_ezla_notification(window, target))
            window.workspace_tabs.select_view.assert_not_called()
            window.page_kadry.show_ezla.assert_not_called()
            read.return_value = {'id': 17, 'kadrowa_id': 3, 'nazwa': 'Nowa nazwa'}
            window.page_kadry.show_ezla.return_value = True
            self.assertTrue(OfficeManagerApp._open_ezla_notification(window, target))
            window.workspace_tabs.select_view.assert_called_once_with('Kadry')
            window.page_kadry.show_ezla.assert_called_once_with('2026-03', read.return_value)

    def test_denied_dashboard_command_never_selects_a_tab(self):
        OfficeManagerApp._open_dashboard_target(self.window, 'Widok miesięczny', ('2026-03', 17))
        self.window.workspace_tabs.select_view.assert_not_called()
        self.warning.assert_called_once()

    def test_failed_local_session_cleanup_still_closes_logged_out_window(self):
        window = self.window
        window.page_monthly, window.close = Mock(), Mock()
        with patch('app.remote.state.client') as client, patch('app.remote.credential_store.delete', side_effect=OSError):
            OfficeManagerApp._logout_server(window)
            client.return_value.logout.assert_called_once()
            self.warning.assert_called_once()
            window.close.assert_called_once()

    def test_open_tasks_load_once_and_stale_tasks_are_not_selected(self):
        page = TasksPage(3, defer_load=True)
        self.addCleanup(page.close)
        task = {'id': 34, 'tytul': 'Kontrola <test>', 'status': 'Nowe'}
        with patch.object(page._task_reads, 'submit') as submit, patch.object(page._reference_reads, 'submit'):
            page.show_my_open_tasks(34)
            submit.assert_called_once()
            self.assertEqual(submit.call_args.kwargs['key'], (('Nowe', 'W toku'), 3))
            submit.call_args.args[1]([task])
            self.assertEqual(page._selected_id(), 34)
            self.assertIn('&lt;test&gt;', page.table.item(0, 0).toolTip())
            page.show_my_open_tasks(45)
            self.assertIsNone(page._selected_id())
            submit.call_args.args[1]([task])
            self.assertIsNone(page._selected_id())
            self.assertIn('nie ma już', page._load_status.text())
