from types import SimpleNamespace
import unittest

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QListWidget, QStackedWidget, QWidget

from app.main_ui import OfficeManagerApp
from app.utils.workspace_tabs import WorkspaceTabs
from tests.base import QT_APP


class WorkspaceTabsTests(unittest.TestCase):
    def test_sidebar_and_tabs_keep_the_same_views_open(self):
        self.assertIsNotNone(QT_APP)
        sidebar, pages, tabs = QListWidget(), QStackedWidget(), WorkspaceTabs()
        for widget in (sidebar, pages, tabs):
            self.addCleanup(widget.close)
        sidebar.addItems(['Pulpit', 'Klienci', 'Raporty', 'Ustawienia'])
        for index in range(sidebar.count()):
            item = sidebar.item(index)
            item.setData(Qt.ItemDataRole.UserRole, item.text())
            pages.addWidget(QWidget())
        sidebar.item(3).setHidden(True)
        window = SimpleNamespace(sidebar=sidebar, pages=pages, workspace_tabs=tabs)
        sidebar.currentRowChanged.connect(lambda index: OfficeManagerApp.zmien_zakladke(window, index))
        tabs.view_selected.connect(lambda index: OfficeManagerApp._select_workspace_view(window, index))

        sidebar.setCurrentRow(0)
        sidebar.setCurrentRow(1)
        clients = pages.currentWidget()
        clients.setProperty('search', 'aktywne')
        sidebar.setCurrentRow(2)
        self.assertEqual(tabs.count(), 3)
        self.assertEqual(pages.currentIndex(), 2)
        tabs.setCurrentIndex(1)
        self.assertIs(pages.currentWidget(), clients)
        self.assertEqual(clients.property('search'), 'aktywne')
        self.assertEqual(sidebar.currentRow(), 1)

        tabs.close_view(1)
        self.assertEqual(tabs.count(), 2)
        self.assertEqual(pages.currentIndex(), sidebar.currentRow())
        sidebar.setCurrentRow(1)
        self.assertEqual(tabs.count(), 3)
        self.assertIs(pages.currentWidget(), clients)
        OfficeManagerApp.zmien_zakladke(window, 3)
        self.assertEqual(tabs.count(), 3)
