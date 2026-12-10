"""Tabs for singleton views already owned by the main window."""
from PyQt6.QtCore import QSignalBlocker, pyqtSignal
from PyQt6.QtWidgets import QTabBar


class WorkspaceTabs(QTabBar):
    view_selected = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAccessibleName('Otwarte widoki')
        self.setDocumentMode(True)
        self.setExpanding(False)
        self.setMovable(True)
        self.setUsesScrollButtons(True)
        self.setSelectionBehaviorOnRemove(QTabBar.SelectionBehavior.SelectPreviousTab)
        self.currentChanged.connect(self._select)
        self.tabCloseRequested.connect(self.close_view)

    def open_view(self, view, title):
        with QSignalBlocker(self):
            index = next((i for i in range(self.count()) if self.tabData(i) == view), -1)
            if index < 0:
                index = self.addTab(title)
                self.setTabData(index, view)
                self.setTabsClosable(self.count() > 1)
            self.setCurrentIndex(index)
        self._select(index)

    def close_view(self, index):
        if self.count() < 2 or not 0 <= index < self.count():
            return
        with QSignalBlocker(self):
            self.removeTab(index)
            self.setTabsClosable(self.count() > 1)
        self._select(self.currentIndex())

    def _select(self, index):
        if index >= 0:
            self.view_selected.emit(self.tabData(index))
