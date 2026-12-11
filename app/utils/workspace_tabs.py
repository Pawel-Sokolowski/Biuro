"""Primary navigation for the views already owned by the main window."""
from PyQt6.QtCore import QSignalBlocker, Qt, pyqtSignal
from PyQt6.QtWidgets import QTabBar


class WorkspaceTabs(QTabBar):
    view_selected = pyqtSignal(int)

    def __init__(self, titles, parent=None):
        super().__init__(parent)
        self._indexes = {title: index for index, title in enumerate(titles)}
        self.setObjectName('workspaceTabs')
        self.setAccessibleName('Moduły Biuro')
        self.setDocumentMode(True)
        self.setExpanding(False)
        self.setUsesScrollButtons(True)
        self.setElideMode(Qt.TextElideMode.ElideNone)
        for title in self._indexes:
            self.addTab(title)
        self.currentChanged.connect(self.view_selected)

    def set_allowed(self, allowed):
        indexes = [index for title, index in self._indexes.items() if title in allowed]
        current = self.currentIndex()
        selected = current if current in indexes else next(iter(indexes), -1)
        with QSignalBlocker(self):
            for index in range(self.count()):
                self.setTabVisible(index, index in indexes)
            self.setCurrentIndex(selected)
        self.view_selected.emit(selected)

    def select_view(self, title):
        index = self._indexes.get(title)
        if index is None or not self.isTabVisible(index):
            return False
        self.setCurrentIndex(index)
        return True

    def set_badge(self, title, count):
        index = self._indexes.get(title)
        if index is not None:
            badge = '99+' if count > 99 else str(count)
            self.setTabText(index, f'{title} ({badge})' if count > 0 else title)
