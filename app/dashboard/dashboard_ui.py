from __future__ import annotations

from PyQt6.QtCore import QThread, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QGridLayout, QGroupBox, QHBoxLayout, QLabel, QListWidget, QPushButton,
    QVBoxLayout, QWidget,
)

from app.remote.state import client
from app.security.authorization import allowed_tabs, is_administrator
from app.utils.backup_mail import refresh_backup_log_from_mail
from app.utils.backup_status import get_backup_status
from app.db.dao_dashboard import format_duration, format_event_time, get_dashboard_data
from app.utils.background import TaskRunner
from app.utils.view_state import reconcile_list
import logging

logger = logging.getLogger(__name__)

REFRESH_INTERVAL_MS = 60_000
BACKUP_MAIL_INTERVAL_MS = 15 * 60_000


class BackupMailWorker(QThread):
    """Pobiera log kopii z maila poza wątkiem interfejsu."""

    done = pyqtSignal(dict)

    def __init__(self, parent, *, force=False):
        super().__init__(parent)
        self.force = force

    def run(self):
        try:
            result = refresh_backup_log_from_mail(force=self.force)
        except Exception:
            logger.warning("Nie udało się odczytać logu kopii z poczty.", exc_info=True)
            result = {"ok": False, "komunikat": "Nie udało się odczytać logu kopii z poczty."}
        self.done.emit(result)

CARDS = (
    ("firmy_aktywne", "Aktywne firmy"),
    ("maile_nieprzeczytane", "Nieprzeczytane e-maile"),
    ("zadania_otwarte", "Moje zadania"),
    ("dokumenty_brak", "Brak dokumentów"),
    ("wyslane_wyniki", "Wysłane wyniki"),
    ("dokumenty_dostarczone", "Komplet dokumentów"),
)

CARD_HINTS = {
    "firmy_aktywne": "Firmy o statusie Aktywne.",
    "maile_nieprzeczytane": "Nieprzeczytane wiadomości w skrzynkach.",
    "zadania_otwarte": "Twoje zadania w statusie Nowe lub W toku.",
    "dokumenty_brak": "Aktywne firmy bez dokumentów za rozliczany miesiąc.",
    "wyslane_wyniki": "Firmy, którym wysłano już wyniki za rozliczany miesiąc.",
    "dokumenty_dostarczone": "Aktywne firmy z zaznaczonym kompletem dokumentów w księgowości.",
}


class DashboardPage(QWidget):
    """Strona główna: liczniki, zadania, wydarzenia i postęp bieżącego miesiąca."""

    def __init__(self, pracownik_id: int, parent=None, *, defer_load=False):
        super().__init__(parent)
        self.pracownik_id = pracownik_id
        self.cards: dict[str, QLabel] = {}
        self._refresh_jobs = TaskRunner(self)
        self._backup_reads = TaskRunner(self)
        self._backup_mail_notice = ""

        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        self.title = QLabel("Pulpit")
        self.title.setStyleSheet("font-size: 20px; font-weight: bold;")
        refresh = QPushButton("Odśwież")
        refresh.clicked.connect(self.refresh_async)
        header.addWidget(self.title)
        header.addStretch()
        self.month_close = QPushButton("Wyjątki miesiąca…")
        self.month_close.clicked.connect(self._open_month_close)
        self.month_close.setVisible(bool(set(allowed_tabs(pracownik_id)) & {'Widok miesięczny', 'Sprawdzanie', 'Faktury'}))
        header.addWidget(self.month_close)
        header.addWidget(refresh)
        layout.addLayout(header)
        self.load_status = QLabel()
        self.load_status.setWordWrap(True)
        self.load_status.hide()
        layout.addWidget(self.load_status)

        grid = QGridLayout()
        layout.addLayout(grid)
        for index, (key, caption) in enumerate(CARDS):
            box = QGroupBox(caption)
            box_layout = QVBoxLayout(box)
            value = QLabel("—")
            value.setStyleSheet("font-size: 26px; font-weight: bold;")
            value.setAlignment(Qt.AlignmentFlag.AlignCenter)
            box_layout.addWidget(value)
            hint = QLabel(CARD_HINTS.get(key, ""))
            hint.setWordWrap(True)
            hint.setStyleSheet("color: gray; font-size: 11px;")
            hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
            box_layout.addWidget(hint)
            box.setToolTip(CARD_HINTS.get(key, ""))
            self.cards[key] = value
            grid.addWidget(box, index // 3, index % 3)

        self.is_admin = is_administrator(pracownik_id)
        self.backup_box = QGroupBox("Kopie zapasowe baz")
        backup_layout = QVBoxLayout(self.backup_box)
        self.backup_label = QLabel()
        self.backup_label.setWordWrap(True)
        self.backup_list = QListWidget()
        self.backup_list.setMaximumHeight(140)
        self.backup_refresh_btn = QPushButton("Odśwież kopie z maila")
        self.backup_refresh_btn.clicked.connect(lambda: self.refresh_backup_from_mail(force=True))
        backup_layout.addWidget(self.backup_label)
        backup_layout.addWidget(self.backup_list)
        backup_layout.addWidget(self.backup_refresh_btn)
        self._backup_worker = None
        self._mail_checked_once = False
        self.backup_box.setVisible(self.is_admin)
        layout.addWidget(self.backup_box)

        self.time_label = QLabel()
        self.stages_label = QLabel()
        summary = QHBoxLayout()
        summary.addWidget(self.time_label)
        summary.addStretch()
        summary.addWidget(self.stages_label)
        layout.addLayout(summary)

        self.tasks = QListWidget()
        self.events = QListWidget()
        self.missing = QListWidget()
        lists = QHBoxLayout()
        for caption, widget in (
            ("Najbliższe zadania", self.tasks),
            ("Wydarzenia (7 dni)", self.events),
            ("Firmy bez dostarczonych dokumentów", self.missing),
        ):
            box = QGroupBox(caption)
            QVBoxLayout(box).addWidget(widget)
            lists.addWidget(box)
        layout.addLayout(lists, 1)

        self._timer = QTimer(self)
        self._timer.timeout.connect(lambda: self.refresh_async() if self.isVisible() else None)
        self._timer.start(REFRESH_INTERVAL_MS)
        self._mail_timer = QTimer(self)
        self._mail_timer.timeout.connect(self.refresh_backup_from_mail)
        self._mail_timer.start(BACKUP_MAIL_INTERVAL_MS)
        if not defer_load:
            self.refresh_async() if client() is not None else self.refresh()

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
        if not self.is_admin or (self._backup_worker and self._backup_worker.isRunning()):
            return
        self.backup_refresh_btn.setEnabled(False)
        self._backup_worker = BackupMailWorker(self, force=force)
        self._backup_worker.done.connect(self._backup_mail_done)
        self._backup_worker.start()

    def _backup_mail_done(self, result):
        self.backup_refresh_btn.setEnabled(True)
        manual = self._backup_worker is not None and self._backup_worker.force
        self._backup_mail_notice = result.get('komunikat', '') if manual or not result.get('ok') else ''
        self._refresh_backup()

    def _refresh_backup(self):
        if not self.is_admin:
            return
        if client() is not None:
            self._backup_reads.submit(get_backup_status,self._render_backup,
                lambda exc: logger.warning('Nie można odświeżyć statusu kopii: %s',exc),key='backup-status')
            return
        self._render_backup(get_backup_status())

    def _render_backup(self,status):
        colors = {"ok": "#1e8449", "nieaktualna": "#c0392b", "blad": "#c0392b"}
        self.backup_label.setText("\n".join(filter(None, (status["komunikat"], self._backup_mail_notice))))
        self.backup_label.setStyleSheet(f"font-weight: bold; color: {colors.get(status['stan'], '#7f8c8d')};")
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
        reconcile_list(self.backup_list, entries, lambda entry: entry[0], render_backup)

    def refresh(self):
        try:
            data = get_dashboard_data(self.pracownik_id)
        except Exception as error:
            self._load_failed(error)
            return
        self._render_data(data)

    def refresh_async(self):
        actor_id = self.pracownik_id
        self._refresh_jobs.submit(lambda: get_dashboard_data(actor_id), self._render_data, self._load_failed,
                                  key='dashboard')

    def _load_failed(self, error):
        logger.warning("Nie można odświeżyć pulpitu: %s", error)
        connection = client()
        detail = (' Zaktualizuj usługę Biuro na serwerze i zaloguj się ponownie.'
                  if connection is not None and 'dashboard_date_counts' not in connection.server_features else '')
        self.load_status.setText('Nie udało się odczytać danych Pulpitu.' + detail)
        self.load_status.show()

    def _render_data(self, data):
        self.load_status.hide()
        self.title.setText(f"Pulpit — rozliczany miesiąc {data['miesiac']}")
        for key, label in self.cards.items():
            label.setText(str(data.get(key, 0)))
        self.cards["dokumenty_brak"].setStyleSheet(
            "font-size: 26px; font-weight: bold;"
            + (" color: #c0392b;" if data.get("dokumenty_brak") else "")
        )
        self.time_label.setText(f"Mój czas pracy w tym miesiącu: {format_duration(data['sekundy_miesiac'])}")
        self.stages_label.setText(
            f"Etapy miesiąca {data['miesiac']}: " + ", ".join(f"{k}: {v}" for k, v in data["etapy"].items())
        )

        self._refresh_backup()

        entries = []
        for task in data["zadania"]:
            text = f"{task['tytul']}"
            if task.get("firma"):
                text += f" [{task['firma']}]"
            if task.get("termin"):
                text += f" — termin {task['termin'][:10]}"
            entries.append((task["id"], text))
        if not data["zadania"]:
            entries.append(("empty", "Brak otwartych zadań"))
        reconcile_list(self.tasks, entries, lambda entry: entry[0], lambda item, entry: item.setText(entry[1]))

        entries = [(ev["id"], f"{format_event_time(ev)}  {ev['tytul']}") for ev in data["wydarzenia"]]
        reconcile_list(self.events, entries or [("empty", "Brak wydarzeń w najbliższych 7 dniach")],
                       lambda entry: entry[0], lambda item, entry: item.setText(entry[1]))

        entries = [(company["id"], company["nazwa"] or "") for company in data["brak_dokumentow"]]
        reconcile_list(self.missing, entries or [("empty", "Wszystkie dokumenty dostarczone")],
                       lambda entry: entry[0], lambda item, entry: item.setText(entry[1]))
