from __future__ import annotations

from datetime import date, datetime, timedelta
import logging

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFontMetrics, QPalette
from PyQt6.QtWidgets import (
    QApplication, QFrame, QGridLayout, QHBoxLayout, QLabel, QListWidget, QProgressBar, QPushButton, QScrollArea, QSizePolicy,
    QStyle, QStyledItemDelegate, QStyleOptionViewItem, QVBoxLayout, QWidget,
)

from app.remote.state import client
from app.security.authorization import allowed_tabs, is_administrator
from app.utils.tooltips import plain_tooltip
from app.utils.backup_mail import refresh_backup_log_from_mail
from app.utils.backup_status import get_backup_status
from app.db.dao_dashboard import format_duration, format_event_time, get_dashboard_data
from app.utils.background import CommandRunner, TaskRunner
from app.utils.month_names import MONTHS_PL
from app.utils.view_state import reconcile_list
from app.widgets.navigation_icons import navigation_icon

logger = logging.getLogger(__name__)

REFRESH_INTERVAL_MS = 60_000
BACKUP_MAIL_INTERVAL_MS = 15 * 60_000


class _AgendaDelegate(QStyledItemDelegate):
    """Keep the title and date readable without creating widgets per row."""

    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        title, _, detail = str(index.data()).partition("\n")
        if not detail:
            return super().paint(painter, option, index)
        opt.text = ""
        view = opt.widget
        view.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, view)
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        painter.save()
        font = opt.font
        rect = opt.rect.adjusted(8, 0, -8, 0)
        height = opt.fontMetrics.height()
        rect.setTop(rect.center().y() - height - 1)
        rect.setHeight(height)
        # Stylesheets can replace the view's placeholder color with translucent text.
        for text, color, bold in ((title, opt.palette.text(), True), (detail, QApplication.palette().placeholderText(), False)):
            font.setBold(bold)
            painter.setFont(font)
            painter.setPen((opt.palette.highlightedText() if selected else color).color())
            elided = QFontMetrics(font).elidedText(text, Qt.TextElideMode.ElideRight, rect.width())
            painter.drawText(rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided)
            rect.translate(0, height + 3)
        painter.restore()


SHORTCUTS = (
    ("firmy_aktywne", "Aktywne firmy", "Klienci", "Pokaż aktywne firmy"),
    ("maile_nieprzeczytane", "Nieprzeczytane e-maile", "E-mail", "Otwórz pocztę"),
    ("zadania_otwarte", "Moje otwarte zadania", "Zadania", "Pokaż moje nowe zadania i zadania w toku"),
)


def _panel():
    frame = QFrame()
    frame.setObjectName("dashboardPanel")
    return frame


def _heading(text):
    label = QLabel(text)
    label.setObjectName("sectionTitle")
    return label


class DashboardPage(QWidget):
    """Strona główna: liczniki, zadania, wydarzenia i postęp rozliczeń."""

    navigate = pyqtSignal(str, object)

    def __init__(self, pracownik_id: int, parent=None, *, defer_load=False):
        super().__init__(parent)
        self.pracownik_id = pracownik_id
        self.cards: dict[str, QLabel] = {}
        self.shortcuts = {}
        self._tabs = set()
        self._month = None
        self._refresh_jobs = TaskRunner(self)
        self._backup_reads = TaskRunner(self)
        self._backup_commands = CommandRunner(self)
        self._displayed_entries = {}
        self._backup_mail_notice = ""
        self._refreshing = False
        self._last_update = None
        self.is_admin = is_administrator(pracownik_id)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        container = QWidget()
        scroll.setWidget(container)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(18, 14, 18, 16)
        layout.setSpacing(14)
        layout.addLayout(self._build_header())
        layout.addLayout(self._build_shortcuts())
        layout.addWidget(self._build_summary())
        layout.addLayout(self._build_lists(), 1)
        self.hint = QLabel("Kliknij dwukrotnie pozycję na liście lub naciśnij Enter, aby ją otworzyć.")
        self.hint.setObjectName("secondaryText")
        self.hint.hide()
        layout.addWidget(self.hint)
        layout.addWidget(self._build_backup())

        self._timer = QTimer(self)
        self._timer.timeout.connect(lambda: self.refresh_async() if self.isVisible() else None)
        self._timer.start(REFRESH_INTERVAL_MS)
        self._mail_timer = QTimer(self)
        self._mail_timer.timeout.connect(self.refresh_backup_from_mail)
        if self.is_admin:
            self._mail_timer.start(BACKUP_MAIL_INTERVAL_MS)
        if not defer_load:
            self.set_available_tabs(allowed_tabs(pracownik_id))
            self.refresh_async() if client() is not None else self.refresh()

    def _build_header(self):
        header = QHBoxLayout()
        self.title = QLabel("Pulpit")
        self.title.setStyleSheet("font-size: 24px; font-weight: 700;")
        self.time_label = QLabel()
        self.time_label.setObjectName("secondaryText")
        self.load_status = QLabel()
        self.load_status.setObjectName("secondaryText")
        self.load_status.setWordWrap(True)
        self.refresh_btn = QPushButton(navigation_icon("Odśwież"), " Odśwież")
        self.refresh_btn.setObjectName("secondaryButton")
        self.refresh_btn.clicked.connect(self.refresh_async)
        header.addWidget(self.title)
        header.addSpacing(8)
        header.addWidget(self.time_label)
        header.addWidget(self.load_status, 1)
        self.load_status.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
        header.addSpacing(6)
        self.month_close = QPushButton("Wyjątki miesiąca…")
        self.month_close.setObjectName("secondaryButton")
        self.month_close.clicked.connect(self._open_month_close)
        self.month_close.hide()
        header.addWidget(self.month_close)
        header.addWidget(self.refresh_btn)
        return header

    def _build_shortcuts(self):
        shortcuts = QHBoxLayout()
        shortcuts.setSpacing(14)
        for key, caption, tab, hint in SHORTCUTS:
            button = QPushButton()
            button.setObjectName("dashboardShortcut")
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
            button.setToolTip(hint)
            button.setAccessibleName(caption)
            button.setEnabled(False)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda _, name=tab: self.navigate.emit(name, None))
            row = QGridLayout(button)
            row.setContentsMargins(16, 12, 16, 12)
            row.setHorizontalSpacing(10)
            row.setVerticalSpacing(3)
            icon = QLabel()
            icon.setPixmap(navigation_icon(tab, QPalette.ColorRole.HighlightedText).pixmap(24, 24))
            icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
            icon.setObjectName("shortcutIcon")
            icon.setFixedSize(44, 44)
            label = QLabel(caption)
            label.setWordWrap(True)
            label.setObjectName("secondaryText")
            value = QLabel("—")
            value.setStyleSheet("font-size: 24px; font-weight: 700;")
            row.addWidget(icon, 0, 0, 2, 1)
            row.addWidget(label, 0, 1, 1, 2)
            arrow = QLabel("›")
            arrow.setObjectName("shortcutArrow")
            row.addWidget(arrow, 0, 3, 2, 1)
            row.addWidget(value, 1, 1)
            row.setColumnStretch(1, 1)
            if tab == "Zadania":
                self.overdue = QLabel()
                self.overdue.setObjectName("warningText")
                row.addWidget(self.overdue, 1, 2)
            for child in button.findChildren(QLabel):
                child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self.cards[key] = value
            self.shortcuts[tab] = button
            shortcuts.addWidget(button, 1)
        return shortcuts

    def _build_lists(self):
        lists = QHBoxLayout()
        lists.setSpacing(14)
        self.tasks = QListWidget()
        self.events = QListWidget()
        self.missing = QListWidget()
        for view in (self.tasks, self.events):
            view.setItemDelegate(_AgendaDelegate(view))
        self._lists = {"Zadania": self.tasks, "Kalendarz": self.events, "Widok miesięczny": self.missing}
        for tab, caption in (("Zadania", "Najbliższe zadania"), ("Kalendarz", "Wydarzenia · 7 dni"),
                             ("Widok miesięczny", "Firmy bez dokumentów")):
            box = _panel()
            column = QVBoxLayout(box)
            column.setContentsMargins(8, 12, 8, 8)
            heading = _heading(caption)
            heading.setContentsMargins(6, 0, 6, 5)
            heading.setWordWrap(True)
            column.addWidget(heading)
            widget = self._lists[tab]
            widget.setObjectName("dashboardList")
            widget.setAccessibleName(caption)
            widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            widget.setMinimumHeight(98)
            widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
            widget.itemActivated.connect(lambda item, name=tab: self._activate(name, item))
            column.addWidget(widget, 1)
            lists.addWidget(box, 1)
        return lists

    def _build_backup(self):
        self.backup_box = _panel()
        backup_layout = QVBoxLayout(self.backup_box)
        backup_layout.setContentsMargins(14, 10, 14, 10)
        backup_header = QHBoxLayout()
        backup_header.setSpacing(14)
        backup_header.addWidget(_heading("Kopie zapasowe baz"))
        self.backup_label = QLabel()
        self.backup_label.setTextFormat(Qt.TextFormat.PlainText)
        self.backup_label.setWordWrap(True)
        self.backup_list = QListWidget()
        self.backup_list.setAccessibleName("Stan kopii zapasowych")
        self.backup_list.setMaximumHeight(108)
        self.backup_list.hide()
        self.backup_refresh_btn = QPushButton("Odśwież kopie z maila")
        self.backup_refresh_btn.setObjectName("secondaryButton")
        self.backup_refresh_btn.clicked.connect(lambda: self.refresh_backup_from_mail(force=True))
        backup_header.addWidget(self.backup_label, 1)
        backup_header.addWidget(self.backup_refresh_btn)
        backup_layout.addLayout(backup_header)
        backup_layout.addWidget(self.backup_list)
        self._mail_checked_once = False
        self.backup_box.setVisible(self.is_admin)
        return self.backup_box

    def _build_summary(self):
        panel = _panel()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(12)
        top = QHBoxLayout()
        self.period = _heading("Rozliczenie miesiąca")
        self.stages_label = QLabel()
        self.stages_label.setObjectName("secondaryText")
        self.stages_label.setWordWrap(True)
        self.stages_label.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
        self.stages_label.setToolTip("Firma może być na różnych etapach w księgowości i kadrach.")
        top.addWidget(self.period)
        top.addWidget(self.stages_label, 1)
        layout.addLayout(top)
        self.progress = QProgressBar()
        self.progress.setObjectName("deliveryProgress")
        self.progress.setAccessibleName("Firmy z kompletem dokumentów")
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(8)
        layout.addWidget(self.progress)
        counts = QHBoxLayout()
        for key, caption in (("dokumenty_dostarczone", "Komplet dokumentów"),
                             ("dokumenty_brak", "Brak dokumentów"), ("wyslane_wyniki", "Wysłane wyniki")):
            if counts.count():
                counts.addStretch()
            value = _heading("—")
            self.cards[key] = value
            counts.addWidget(QLabel(caption))
            counts.addWidget(value)
            if key == "dokumenty_dostarczone":
                self.delivery_total = QLabel()
                self.delivery_total.setObjectName("secondaryText")
                counts.addWidget(self.delivery_total)
        layout.addLayout(counts)
        return panel

    def set_available_tabs(self, tabs):
        self._tabs = set(tabs)
        self.month_close.setVisible(bool(self._tabs.intersection({"Widok miesięczny", "Sprawdzanie", "Faktury"})))
        for tab, button in self.shortcuts.items():
            button.setEnabled(tab in self._tabs)
            button.findChild(QLabel, "shortcutArrow").setVisible(tab in self._tabs)
        for tab, widget in self._lists.items():
            widget.setToolTip(f"Otwórz w module: {tab}" if tab in self._tabs else "")
        self.hint.setVisible(bool(self._tabs.intersection(self._lists)))

    def set_unread_count(self, count):
        # The mail tab already knows which local folders have been hidden.
        self.cards["maile_nieprzeczytane"].setText(str(count))
        self.shortcuts["E-mail"].setAccessibleDescription(str(count))

    def _activate(self, tab, item):
        key = item.data(Qt.ItemDataRole.UserRole)
        if tab not in self._tabs or key in (None, "empty"):
            return
        if tab == "Widok miesięczny":
            target = (self._month, key)
        elif tab == "Kalendarz":
            target = (key, item.data(Qt.ItemDataRole.UserRole + 1))
        else:
            target = key
        self.navigate.emit(tab, target)

    def _open_month_close(self):
        from app.dashboard.month_close_ui import MonthCloseDialog

        MonthCloseDialog(self.pracownik_id, self, self.window()._open_month_close_exception).exec()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_async()
        if not self._mail_checked_once:
            self._mail_checked_once = True
            self.refresh_backup_from_mail()

    def refresh_backup_from_mail(self, *, force=False):
        if not self.is_admin or not self.backup_refresh_btn.isEnabled():
            return
        self.backup_refresh_btn.setEnabled(False)
        self.backup_refresh_btn.setText("Sprawdzanie poczty…")
        self._backup_reads.invalidate()
        self._backup_commands.submit(
            lambda: refresh_backup_log_from_mail(force=force),
            lambda result: self._backup_mail_done(result, force), self._backup_failed,
        )

    def _backup_mail_done(self, result, manual):
        self.backup_refresh_btn.setText("Odśwież kopie z maila")
        self.backup_refresh_btn.setEnabled(True)
        self._backup_mail_notice = result.get("komunikat", "") if manual or not result.get("ok") else ""
        self._refresh_backup()

    def _backup_failed(self, error):
        logger.warning("Nie można odświeżyć statusu kopii: %s", error)
        self.backup_refresh_btn.setText("Odśwież kopie z maila")
        self.backup_refresh_btn.setEnabled(True)
        self.backup_label.setStyleSheet("")
        self.backup_label.setText("Nie udało się odświeżyć kopii. Spróbuj ponownie.")

    def _refresh_backup(self):
        if not self.is_admin or not self.backup_refresh_btn.isEnabled():
            return
        self._backup_reads.submit(get_backup_status, self._render_backup, self._backup_failed, key="backup-status")

    def _render_backup(self, status):
        colors = {"ok": "#1e8449", "nieaktualna": "#c0392b", "blad": "#c0392b"}
        self.backup_label.setText("\n".join(filter(None, (status["komunikat"], self._backup_mail_notice))))
        self.backup_label.setStyleSheet(f"color: {colors.get(status['stan'], 'palette(text)')};")
        entries = []
        for db in status["bazy"]:
            when = db["ostatnia_kopia"]
            stamp = when.strftime("%Y-%m-%d %H:%M") if when else "brak udanej kopii"
            if when and db.get("data_bazy"):
                stamp = f"baza z {db['data_bazy'].strftime('%Y-%m-%d')} (zapisano {stamp})"
            company_name = db.get("firma_wyswietlana") or db["firma"]
            label = db["nazwa"] + (f" ({company_name})" if company_name and company_name != db["nazwa"] else "")
            entries.append((db["nazwa"], f"{label} — {stamp}", db["stan"]))
        def render_backup(item, entry):
            item.setText(entry[1])
            item.setForeground(QColor("#c0392b") if entry[2] != "ok" else self.backup_list.palette().text())
        self.backup_list.setVisible(bool(entries))
        reconcile_list(self.backup_list, entries, lambda entry: entry[0], render_backup)

    def refresh(self):
        try:
            data = get_dashboard_data(self.pracownik_id)
        except Exception as error:
            self._load_failed(error)
            return
        self._render_data(data)

    def refresh_async(self):
        if self._refreshing:
            return
        self._refreshing = True
        self.refresh_btn.setEnabled(False)
        self.load_status.setText("Odświeżanie…")
        actor_id = self.pracownik_id
        self._refresh_jobs.submit(lambda: get_dashboard_data(actor_id), self._render_data, self._load_failed, key="dashboard")

    def _load_failed(self, error):
        self._refreshing = False
        self.refresh_btn.setEnabled(True)
        previous = f" Dane z {self._last_update}." if self._last_update else ""
        connection = client()
        if connection is not None and 'dashboard_date_counts' not in connection.server_features:
            self.load_status.setText("Zaktualizuj usługę Biuro na serwerze i zaloguj się ponownie.")
        else:
            self.load_status.setText(f"Nie udało się odświeżyć.{previous} Spróbuj ponownie.")
        logger.warning("Nie można odświeżyć pulpitu: %s", error)

    def _render_data(self, data):
        self._refreshing = False
        self.refresh_btn.setEnabled(True)
        self._last_update = datetime.now().strftime("%H:%M")
        self.load_status.setText(f"Odświeżono o {self._last_update}")
        self._month = data["miesiac"]
        year, month = self._month.split("-")
        self.period.setText(f"Rozliczenie · {MONTHS_PL[int(month) - 1]} {year}")
        for key, label in self.cards.items():
            if key != "maile_nieprzeczytane":
                label.setText(str(data.get(key, 0)))
        for key, _, tab, _ in SHORTCUTS:
            self.shortcuts[tab].setAccessibleDescription(self.cards[key].text())
        overdue = data.get("zadania_zalegle", 0)
        self.overdue.setText(f"Po terminie: {overdue}" if overdue else "")
        self.overdue.setVisible(bool(overdue))
        total = data["firmy_aktywne"]
        delivered = data["dokumenty_dostarczone"]
        self.delivery_total.setText(f"z {total}")
        self.progress.setRange(0, max(1, total))
        self.progress.setValue(delivered)
        self.progress.setToolTip(f"Komplet dokumentów w księgowości: {delivered} z {total} aktywnych firm")
        self.time_label.setText(f"Mój czas w tym miesiącu: {format_duration(data['sekundy_miesiac'])}")
        self.stages_label.setText("   ·   ".join(
            f"{'Bez etapu' if k == 'Brak' else k}: {v}" for k, v in data["etapy"].items() if k != "Wysłane wyniki"
        ))
        self._refresh_backup()

        tasks = []
        today = date.today()
        tomorrow = today + timedelta(days=1)
        for task in data["zadania"]:
            due = (task.get("termin") or "")[:10]
            detail = task.get("firma") or ""
            if due:
                try:
                    deadline = date.fromisoformat(due)
                    due = {today: "Dzisiaj", tomorrow: "Jutro"}.get(deadline, deadline.strftime("%d.%m.%Y"))
                    if deadline < today:
                        due = f"Po terminie · {due}"
                except ValueError:
                    pass
                detail = due + (f"  ·  {detail}" if detail else "")
            tasks.append((task["id"], task["tytul"] + (f"\n{detail}" if detail else "")))
        self._update_list(self.tasks, tasks, "Brak otwartych zadań")
        events = [(ev["id"], f"{ev['tytul']}\n{format_event_time(ev)}", ev["start"]) for ev in data["wydarzenia"]]
        self._update_list(self.events, events, "Brak wydarzeń w najbliższych 7 dniach")
        missing = [(company["id"], company["nazwa"] or "") for company in data["brak_dokumentow"]]
        self._update_list(self.missing, missing, "Wszystkie dokumenty dostarczone")

    def _update_list(self, view, entries, empty):
        if self._displayed_entries.get(view) == entries:
            return

        def render(item, entry):
            item.setText(entry[1])
            item.setToolTip(plain_tooltip(entry[1]))
            if len(entry) > 2:
                item.setData(Qt.ItemDataRole.UserRole + 1, entry[2])
            if entry[0] == "empty":
                item.setFlags(Qt.ItemFlag.NoItemFlags)

        reconcile_list(view, entries or [("empty", empty)], lambda entry: entry[0], render)
        self._displayed_entries[view] = entries
