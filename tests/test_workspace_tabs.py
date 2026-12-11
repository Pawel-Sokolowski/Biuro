from types import SimpleNamespace
import unittest

from PyQt6.QtWidgets import QStackedWidget, QWidget

from app.main_ui import OfficeManagerApp
from app.utils.workspace_tabs import WorkspaceTabs
from tests.base import QT_APP


class WorkspaceTabsTests(unittest.TestCase):
    def test_primary_tabs_keep_existing_views_and_respect_permissions(self):
        self.assertIsNotNone(QT_APP)
        titles = ['Pulpit', 'Klienci', 'Czat', 'Ustawienia']
        pages, tabs = QStackedWidget(), WorkspaceTabs(titles)
        for widget in (pages, tabs):
            self.addCleanup(widget.close)
        for _ in titles:
            pages.addWidget(QWidget())
        no_access = pages.addWidget(QWidget())
        window = SimpleNamespace(pages=pages, _no_access_page=no_access)
        tabs.view_selected.connect(lambda index: OfficeManagerApp._select_workspace_view(window, index))

        tabs.set_allowed({'Klienci', 'Czat'})
        clients = pages.currentWidget()
        clients.setProperty('search', 'aktywne')
        self.assertEqual(pages.currentIndex(), 1)

        tabs.set_badge('Czat', 104)
        self.assertEqual(tabs.tabText(2), 'Czat (99+)')
        self.assertTrue(tabs.select_view('Czat'))
        self.assertEqual(pages.currentIndex(), 2)
        tabs.setCurrentIndex(1)
        self.assertIs(pages.currentWidget(), clients)
        self.assertEqual(clients.property('search'), 'aktywne')
        self.assertFalse(tabs.select_view('Ustawienia'))
        self.assertIs(pages.currentWidget(), clients)

        tabs.set_allowed(set())
        self.assertEqual(pages.currentIndex(), no_access)
        self.assertFalse(any(tabs.isTabVisible(index) for index in range(tabs.count())))
