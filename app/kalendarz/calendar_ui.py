from __future__ import annotations

import calendar
from copy import deepcopy
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlparse

from PyQt6.QtCore import QDate, QDateTime, QLocale, QTime, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QTextCharFormat, QFont
from PyQt6.QtWidgets import (
    QCalendarWidget, QCheckBox, QComboBox, QDateTimeEdit, QDialog,
    QDialogButtonBox, QFormLayout, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
    QFileDialog, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QScrollArea, QTextEdit,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from app.companies.company_names import company_display_name
from app.db import dao_calendar
from app.db.dao_companies import get_employees_list, list_companies
from app.kalendarz import caldav_sync, google_sync, ics_import
from app.kalendarz.caldav_identity import split_remote_key
from app.utils.background import CommandRunner,TaskRunner
from app.utils.view_state import preserve_view_state, reconcile_list

EVENT_UNAVAILABLE = "Nie widać wydarzenia. Sprawdź filtry lub odśwież kalendarz."
DT_FORMAT = "yyyy-MM-ddTHH:mm"



class EventDialog(QDialog):
    def __init__(self, pracownik_id: int, day: QDate, event: Optional[Dict[str, Any]] = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Wydarzenie")
        self.pracownik_id = pracownik_id
        self.event = event or {}

        self.title = QLineEdit(self.event.get("tytul", ""))
        self.all_day = QCheckBox("Cały dzień")
        self.start = QDateTimeEdit()
        self.end = QDateTimeEdit()
        for widget in (self.start, self.end):
            widget.setCalendarPopup(True)
            widget.setDisplayFormat("yyyy-MM-dd HH:mm")
        if event:
            self.start.setDateTime(self._parse(event["start"]))
            self.end.setDateTime(self._parse(event["koniec"]))
            self.all_day.setChecked(bool(event.get("caly_dzien")))
        else:
            start = QDateTime(day, QTime(9, 0))
            self.start.setDateTime(start)
            self.end.setDateTime(start.addSecs(3600))

        self.company = QComboBox()
        self.company.addItem("— brak —", None)
        for c in list_companies(pracownik_id):
            self.company.addItem(company_display_name(c), c["id"])
        idx = self.company.findData(self.event.get("firma_id"))
        self.company.setCurrentIndex(max(idx, 0))

        self.gcal = QComboBox()
        for cal in google_sync.calendars_for(pracownik_id):
            self.gcal.addItem(cal["nazwa"], cal["id"])
        if self.gcal.count() == 0:
            self.gcal.addItem("— brak kalendarza Google —", None)
        elif self.event.get("id") and not self.event.get("google_calendar_id"):
            self.gcal.insertItem(0, "— lokalny / CalDAV —", None)
        current_cal = self.event.get("google_calendar_id")
        if current_cal and self.gcal.findData(current_cal) < 0:
            self.gcal.addItem(current_cal, current_cal)
        self.gcal.setCurrentIndex(max(self.gcal.findData(current_cal), 0))
        if self.event.get("google_event_id"):
            self.gcal.setEnabled(False)

        self.access = QListWidget()
        self.access.setMaximumHeight(110)
        granted = set(dao_calendar.get_event_access(self.event['id'])) if self.event.get('id') else set()
        for emp in get_employees_list():
            if emp['id'] == pracownik_id:
                continue
            item = QListWidgetItem(f"{emp['imie']} {emp['nazwisko']}")
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if emp['id'] in granted else Qt.CheckState.Unchecked)
            item.setData(Qt.ItemDataRole.UserRole, emp['id'])
            self.access.addItem(item)
        if self.access.count() == 0:
            hint = QListWidgetItem('Brak innych pracowników - dodaj ich w Ustawienia -> Użytkownicy')
            hint.setFlags(Qt.ItemFlag.NoItemFlags)
            self.access.addItem(hint)

        self.location = QLineEdit(self.event.get("lokalizacja") or "")
        self.description = QTextEdit(self.event.get("opis") or "")

        form = QFormLayout()
        form.addRow("Tytuł:", self.title)
        form.addRow("", self.all_day)
        form.addRow("Początek:", self.start)
        form.addRow("Koniec:", self.end)
        form.addRow("Firma:", self.company)
        form.addRow("Kalendarz Google:", self.gcal)
        form.addRow("Miejsce:", self.location)
        form.addRow("Opis:", self.description)
        form.addRow("Dostęp dla pracowników:", self.access)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        if split_remote_key(self.event.get("caldav_uid") or "")[1]:
            layout.addWidget(QLabel("Zmiany dotyczą tylko tego wystąpienia wydarzenia cyklicznego."))
        layout.addLayout(form)
        layout.addWidget(buttons)

    @staticmethod
    def _parse(value: str) -> QDateTime:
        return QDateTime.fromString(value if "T" in value else value + "T00:00", DT_FORMAT)

    def _accept(self):
        if not self.title.text().strip():
            QMessageBox.warning(self, "Błąd", "Podaj tytuł wydarzenia.")
            return
        if self.end.dateTime() < self.start.dateTime():
            QMessageBox.warning(self, "Błąd", "Koniec nie może być przed początkiem.")
            return
        self.accept()

    def access_ids(self) -> list[int]:
        return [
            self.access.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(self.access.count())
            if self.access.item(i).data(Qt.ItemDataRole.UserRole) is not None
            and self.access.item(i).checkState() == Qt.CheckState.Checked
        ]

    def payload(self) -> Dict[str, Any]:
        all_day = self.all_day.isChecked()
        fmt = "yyyy-MM-dd" if all_day else DT_FORMAT
        data = {
            "id": self.event.get("id"),
            "tytul": self.title.text().strip(),
            "opis": self.description.toPlainText().strip(),
            "lokalizacja": self.location.text().strip(),
            "start": self.start.dateTime().toString(fmt),
            "koniec": self.end.dateTime().toString(fmt),
            "caly_dzien": 1 if all_day else 0,
            "firma_id": self.company.currentData(),
            "google_event_id": self.event.get("google_event_id"),
            "google_calendar_id": self.gcal.currentData(),
            "caldav_uid": self.event.get("caldav_uid"),
            "caldav_calendar_id": self.event.get("caldav_calendar_id"),
            "zrodlo": self.event.get("zrodlo") or "lokalne",
        }
        return data


MONTHS_PL = (
    "styczeń", "luty", "marzec", "kwiecień", "maj", "czerwiec",
    "lipiec", "sierpień", "wrzesień", "październik", "listopad", "grudzień",
)
WEEKDAYS_PL = ("pon.", "wt.", "śr.", "czw.", "pt.", "sob.", "niedz.")
VIEWS = ("Dzień", "Tydzień", "Wiele tygodni", "Miesiąc")
SOURCE_COLORS = {"lokalne": "#1976d2", "caldav": "#2e7d32", "google": "#d84315"}
MAX_CHIPS = 3
AUTO_SYNC_MS = 120_000


def _monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


class _Chip(QLabel):
    clicked = pyqtSignal(object)
    double_clicked = pyqtSignal(object)

    def __init__(self, ev: Dict[str, Any], parent=None):
        when = "" if ev["caly_dzien"] else ev["start"][11:16] + " "
        super().__init__(f"{when}{ev['tytul']}", parent)
        self.setWordWrap(True)
        self.setMinimumWidth(10)
        self.ev = ev
        self._color = SOURCE_COLORS.get(ev.get("zrodlo") or "lokalne", SOURCE_COLORS["lokalne"])
        if ev.get("udostepnione"):
            self._color = "#8e24aa"
        self.set_selected(False)
        self.setToolTip(f"{ev['tytul']}\n{ev['start'].replace('T', ' ')} – {ev['koniec'].replace('T', ' ')}")

    def set_selected(self, selected: bool):
        border = "3px solid #111" if selected else "3px solid transparent"
        weight = "bold" if selected else "normal"
        self.setStyleSheet(
            f"background:{self._color}; color:white; border-radius:4px; border:{border}; "
            f"padding:1px 4px; font-size:14px; font-weight:{weight};"
        )

    def mousePressEvent(self, e):
        self.clicked.emit(self.ev)

    def mouseDoubleClickEvent(self, e):
        self.double_clicked.emit(self.ev)


class _DayCell(QFrame):
    day_clicked = pyqtSignal(object)
    day_double_clicked = pyqtSignal(object)
    event_clicked = pyqtSignal(object)
    event_double_clicked = pyqtSignal(object)

    def __init__(self, day: date, events: list, dimmed: bool, today: bool, selected: bool = False,
                 parent=None):
        super().__init__(parent)
        self.day = day
        self._dimmed, self._today = dimmed, today
        self.chips: list[_Chip] = []
        self.setMinimumHeight(100)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self._apply_style(selected)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.setSpacing(2)
        num = QLabel(str(day.day) if day.day != 1 else f"1 {MONTHS_PL[day.month - 1][:3]}")
        num.setStyleSheet(
            f"font-size:15px; font-weight:{'bold' if today else 'normal'}; "
            + ("color: palette(mid);" if dimmed else "")
        )
        num.setAlignment(Qt.AlignmentFlag.AlignRight)
        lay.addWidget(num)
        for ev in events[:MAX_CHIPS]:
            chip = _Chip(ev)
            chip.clicked.connect(self._chip_clicked)
            chip.double_clicked.connect(self.event_double_clicked)
            self.chips.append(chip)
            lay.addWidget(chip)
        if len(events) > MAX_CHIPS:
            more = QLabel(f"+{len(events) - MAX_CHIPS} więcej")
            more.setStyleSheet("font-size:13px;")
            lay.addWidget(more)
        lay.addStretch()

    def _apply_style(self, selected: bool):
        self.setProperty("dimmed", self._dimmed)
        self.setProperty("today", self._today)
        self.setProperty("selectedDay", selected)
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

    def set_selected_day(self, selected: bool):
        self._apply_style(selected)

    def _chip_clicked(self, ev):
        self.day_clicked.emit(self.day)
        self.event_clicked.emit(ev)

    def set_selected_event(self, event_id):
        for chip in self.chips:
            chip.set_selected(event_id is not None and chip.ev["id"] == event_id)

    def mousePressEvent(self, e):
        self.day_clicked.emit(self.day)

    def mouseDoubleClickEvent(self, e):
        self.day_double_clicked.emit(self.day)


class CalendarPage(QWidget):
    def __init__(self, pracownik_id: int, parent=None):
        super().__init__(parent)
        self.pracownik_id = pracownik_id
        self._commands = CommandRunner(self)
        self._snapshot_reads = TaskRunner(self)
        self._snapshot_key = None
        self._pending_snapshot_key = None
        self._pending_event = None
        self._snapshot_events = []
        self._source_entries = [('Lokalne (import ICS)','lokalne')]
        self.anchor = date.today()
        self._auto_timer = QTimer(self)
        self._auto_timer.timeout.connect(self._auto_sync)
        self._auto_timer.start(AUTO_SYNC_MS)
        QTimer.singleShot(1500, self._auto_sync)

        # --- pasek narzędzi ---
        self.btn_sync = QPushButton("Synchronizuj")
        self.btn_import = QPushButton("Importuj .ics")
        self.btn_task = QPushButton("Zadanie")
        self.btn_edit = QPushButton("Edytuj")
        self.btn_delete = QPushButton("Usuń")
        self.btn_new = QPushButton("Nowe wydarzenie")
        self.btn_sync.clicked.connect(lambda: self._sync())
        self.btn_import.clicked.connect(self._import_ics)
        self.btn_new.clicked.connect(self._add)
        self.btn_task.clicked.connect(self._add_task)
        self.btn_edit.clicked.connect(self._edit)
        self.btn_delete.clicked.connect(self._delete)
        toolbar = QHBoxLayout()
        toolbar.setSpacing(6)
        for b in (self.btn_new, self.btn_task, self.btn_edit, self.btn_delete):
            toolbar.addWidget(b)

        # --- panel boczny ---
        self.calendar = QCalendarWidget()
        self.calendar.setLocale(QLocale(QLocale.Language.Polish, QLocale.Country.Poland))
        self.calendar.setFirstDayOfWeek(Qt.DayOfWeek.Monday)
        self.calendar.setGridVisible(False)
        self.calendar.setVerticalHeaderFormat(QCalendarWidget.VerticalHeaderFormat.NoVerticalHeader)
        self.calendar.selectionChanged.connect(self._mini_selected)
        self.calendar.currentPageChanged.connect(self._mark_days)

        self.calendars = QListWidget()
        self.calendars.setMaximumHeight(110)
        self.calendars.itemChanged.connect(lambda _: self._rebuild())
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setStyleSheet("color:palette(text);")
        side = QVBoxLayout()
        side.setSpacing(6)
        side.addWidget(self.calendar)
        side.addWidget(QLabel("<b>Kalendarze</b>"))
        side.addWidget(self.calendars)
        side.addWidget(self.status)
        side.addStretch(1)
        side_w = QWidget()
        side_w.setLayout(side)
        side_w.setFixedWidth(280)

        # --- nawigacja, szukanie i widoki w jednym wierszu ---
        self.btn_prev = QPushButton("◀")
        self.btn_today = QPushButton("Dzisiaj")
        self.btn_next = QPushButton("▶")
        self.btn_prev.clicked.connect(lambda: self._shift(-1))
        self.btn_next.clicked.connect(lambda: self._shift(1))
        self.btn_today.clicked.connect(self._go_today)
        self.period_label = QLabel()
        self.period_label.setMinimumWidth(150)
        self.period_label.setStyleSheet("font-weight:bold; font-size:16px; padding:0 8px;")
        self.search = QLineEdit()
        self.search.setPlaceholderText("Szukaj w wydarzeniach…")
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(140)
        self.search.setMaximumWidth(320)
        self.search.textChanged.connect(lambda _: self._rebuild())

        self.view_buttons: list[QPushButton] = []
        nav = toolbar
        nav.addSpacing(16)
        for w in (self.btn_prev, self.btn_today, self.btn_next, self.period_label):
            nav.addWidget(w)
        nav.addStretch()
        nav.addWidget(self.search, 1)
        nav.addStretch()
        for i, name in enumerate(VIEWS):
            b = QPushButton(name)
            b.setCheckable(True)
            b.clicked.connect(lambda _=False, idx=i: self._set_view(idx))
            self.view_buttons.append(b)
            nav.addWidget(b)
        nav.addSpacing(16)
        for b in (self.btn_sync, self.btn_import):
            nav.addWidget(b)
        self.view = 3
        self.view_buttons[3].setChecked(True)

        # --- lista wydarzeń wybranego dnia ---
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Nazwa", "Początek", "Koniec", "Kategoria"])
        self.tree.setRootIsDecorated(False)
        self.tree.setMaximumHeight(120)
        self.tree.itemDoubleClicked.connect(lambda *_: self._edit())
        self.tree.currentItemChanged.connect(self._tree_current_changed)
        self.tree.setStyleSheet("font-size:14px;")
        self.calendars.setStyleSheet("font-size:14px;")
        self.events = self.tree

        self.grid_host = QWidget()
        self.grid = QGridLayout(self.grid_host)
        self.grid.setSpacing(0)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid_scroll = QScrollArea()
        self.grid_scroll.setWidgetResizable(True)
        self.grid_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.grid_scroll.setWidget(self.grid_host)

        main = self._main = QVBoxLayout()
        main.setSpacing(6)
        main.addWidget(self.tree)
        main.addWidget(self.grid_scroll, 1)

        body = QHBoxLayout()
        body.setSpacing(10)
        body.addWidget(side_w)
        body.addLayout(main, 1)
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        bar = QWidget()
        bar.setLayout(toolbar)
        toolbar.setContentsMargins(0, 0, 0, 0)
        bar_scroll = QScrollArea()
        bar_scroll.setWidgetResizable(True)
        bar_scroll.setFrameShape(QFrame.Shape.NoFrame)
        bar_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        bar_scroll.setWidget(bar)
        bar_scroll.setFixedHeight(bar.sizeHint().height() + 18)
        layout.addWidget(bar_scroll)
        layout.addLayout(body, 1)

        self._fill_calendar_list()
        self._rebuild()

    # ---------- kalendarze ----------
    def _fill_calendar_list(self,entries=None):
        checks = getattr(self, "_source_checks", {})
        checks.update({self.calendars.item(i).data(Qt.ItemDataRole.UserRole): self.calendars.item(i).checkState()
                       for i in range(self.calendars.count())})
        self._source_checks = checks
        if entries is None:
            from app.remote.state import client
            entries = list(self._source_entries) if client() is not None else [('Lokalne (import ICS)','lokalne')]
            if client() is None:
                if google_sync.is_connected(self.pracownik_id):
                    entries.append(('Google Calendar','google'))
                if caldav_sync.is_configured():
                    host = urlparse(caldav_sync.get_config()['url']).hostname or 'CalDAV'
                    entries.append((f'CalDAV: {host}','caldav'))
        def render_source(item, entry):
            name, key = entry
            item.setText(name)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(checks.get(key, Qt.CheckState.Checked))
            item.setForeground(QColor(SOURCE_COLORS[key]))
        blocked = self.calendars.blockSignals(True)
        try:
            reconcile_list(self.calendars, entries, lambda entry: entry[1], render_source)
        finally:
            self.calendars.blockSignals(blocked)

    def _enabled_sources(self) -> set:
        return {
            self.calendars.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(self.calendars.count())
            if self.calendars.item(i).checkState() == Qt.CheckState.Checked
        }

    # ---------- nawigacja ----------
    def _selected_day(self) -> date:
        return self.anchor

    def _set_view(self, idx: int):
        self.view = idx
        for i, b in enumerate(self.view_buttons):
            b.setChecked(i == idx)
        self._rebuild()

    def _shift(self, direction: int):
        a = self.anchor
        if self.view == 0:
            a += timedelta(days=direction)
        elif self.view == 1:
            a += timedelta(weeks=direction)
        elif self.view == 2:
            a += timedelta(weeks=4 * direction)
        else:
            m = a.month - 1 + direction
            y, m = a.year + m // 12, m % 12 + 1
            a = date(y, m, min(a.day, calendar.monthrange(y, m)[1]))
        self._goto(a)

    def _go_today(self):
        self._goto(date.today())

    def show_event(self, event_id: int, start: str):
        """Select after the day has loaded, without opening an editor or changing filters."""
        day = date.fromisoformat(start[:10])
        self.tree.setCurrentItem(None)
        self._pending_event = (day, event_id)
        self._snapshot_key = None
        self._goto(day)

    def _goto(self, d: date):
        self.anchor = d
        self.calendar.blockSignals(True)
        self.calendar.setSelectedDate(QDate(d.year, d.month, d.day))
        self.calendar.blockSignals(False)
        self._rebuild()

    def _mini_selected(self):
        self._goto(self.calendar.selectedDate().toPyDate())

    def _range(self):
        """(pierwszy dzień, dzień po ostatnim, liczba tygodni w siatce)."""
        a = self.anchor
        if self.view == 0:
            return a, a + timedelta(days=1), 0
        if self.view == 1:
            m = _monday(a)
            return m, m + timedelta(days=7), 1
        if self.view == 2:
            m = _monday(a)
            return m, m + timedelta(days=28), 4
        first = date(a.year, a.month, 1)
        last = date(a.year, a.month, calendar.monthrange(a.year, a.month)[1])
        m = _monday(first)
        weeks = ((_monday(last) - m).days // 7) + 1
        return m, m + timedelta(days=7 * weeks), weeks

    # ---------- dane ----------
    def _visible_events(self, first: date, last: date) -> list:
        sources = self._enabled_sources()
        needle = self.search.text().strip().lower()
        from app.remote.state import client
        rows = (self._snapshot_events if client() is not None else
                dao_calendar.list_events(self.pracownik_id, first.isoformat(), last.isoformat()))
        out = []
        for ev in rows:
            if ev['start'][:10]>=last.isoformat() or ev['koniec'][:10]<first.isoformat():
                continue
            source = ev.get("zrodlo") or "lokalne"
            if source not in SOURCE_COLORS or source not in sources:
                continue
            hay = f"{ev['tytul']} {ev.get('opis') or ''} {ev.get('lokalizacja') or ''} {ev.get('firma_nazwa') or ''}"
            if needle and needle not in hay.lower():
                continue
            out.append(ev)
        return out

    def _snapshot_range(self):
        first,last,_ = self._range()
        year,month = self.calendar.yearShown(),self.calendar.monthShown()
        mini_first = date(year,month,1)
        mini_last = date(year+(month==12),month%12+1,1)
        return min(first,mini_first).isoformat(),max(last,mini_last).isoformat()

    def refresh_async(self):
        self._snapshot_key = None
        self._rebuild()

    def _rebuild(self):
        from app.remote.state import client
        if client() is None:
            self._render_calendar()
            return
        key = self._snapshot_range()
        if key == self._snapshot_key:
            self._render_calendar()
            return
        if key == self._pending_snapshot_key:
            return
        self._pending_snapshot_key = key
        # Powłoka (pasek, panel boczny, widok) zostaje; podmienia się tylko treść:
        # lista dnia, siatka i status. Inaczej przełączanie widoku migało pustką.
        self.status.setText('Wczytywanie kalendarza…')
        from app.remote.view_reads import calendar_view_snapshot
        actor = self.pracownik_id
        def loaded(snapshot):
            self._pending_snapshot_key = None
            if key != self._snapshot_range():
                return
            self._snapshot_key = key
            self._snapshot_events = snapshot['events']
            self._source_entries = snapshot['sources']
            self._fill_calendar_list(entries=self._source_entries)
            self.status.setText('')
            self._render_calendar()
        def failed(error):
            self._pending_event = None
            self._pending_snapshot_key = None
            from app.remote.secrets import safe_error
            import logging
            message = safe_error(error)
            self.status.setText('Nie udało się wczytać kalendarza: '+message)
            logging.getLogger(__name__).warning('calendar_snapshot_failed error_type=%s message=%s',type(error).__name__,message)
        # Terminy stałe w powłoce (pasek, panel kalendarzy, przełącznik widoków) są
        # gotowe od razu — tu wczytuje się wyłącznie treść (wydarzenia) i status.
        self._snapshot_reads.submit(lambda:calendar_view_snapshot(actor,*key),loaded,failed,key=key)

    def _render_calendar(self):
        first, last, weeks = self._range()
        a = self.anchor
        if self.view == 0:
            self.period_label.setText(f"{a.day} {MONTHS_PL[a.month - 1]} {a.year}")
        elif self.view == 3:
            self.period_label.setText(f"{MONTHS_PL[a.month - 1]} {a.year}")
        else:
            end = last - timedelta(days=1)
            self.period_label.setText(f"{first.strftime('%d.%m')} – {end.strftime('%d.%m.%Y')}")
        self._events = self._visible_events(first, last)
        self._fill_tree(self._day_events(self._events, a))
        self.grid_scroll.setVisible(weeks > 0)
        self.tree.setMaximumHeight(120 if weeks else 16777215)
        self._main.setStretchFactor(self.tree, 0 if weeks else 1)
        if weeks:
            self._fill_grid(first, weeks, self._events)
        self._mark_days()
        if self.status.text() == EVENT_UNAVAILABLE:
            self.status.clear()
        if self._pending_event is not None:
            day, event_id = self._pending_event
            self._pending_event = None
            if day == a:
                if not self._select_event({"id": event_id}):
                    self.tree.setCurrentItem(None)
                    self.status.setText(EVENT_UNAVAILABLE)
                else:
                    self.tree.setFocus()

    @staticmethod
    def _day_events(events: list, day: date) -> list:
        out = []
        for ev in events:
            start = date.fromisoformat(ev["start"][:10])
            end = date.fromisoformat(ev["koniec"][:10])
            if not ev["caly_dzien"] and ev["koniec"][11:16] == "00:00" and end > start:
                end -= timedelta(days=1)
            if start <= day <= end:
                out.append(ev)
        return out

    def _fill_tree(self, events: list):
        rendered = []
        for ev in events:
            if ev["caly_dzien"]:
                s, e = ev["start"][:10], ev["koniec"][:10]
            else:
                s, e = ev["start"].replace("T", " "), ev["koniec"].replace("T", " ")
            if ev.get("firma_nazwa"):
                cat = ev["firma_nazwa"]
            else:
                cat = {
                    "caldav": "CalDAV",
                    "google": "Google",
                }.get(ev.get("zrodlo"), "Lokalne")
            title = ev["tytul"]
            if ev.get("udostepnione"):
                title += f"  (udostępnił: {ev['wlasciciel']})"
            elif ev.get("ma_udostepnienia"):
                title += "  (udostępnione)"
            rendered.append((ev, [title, s, e, cat]))
        if rendered == getattr(self, "_tree_rows", None):
            return
        had_rows = self.tree.topLevelItemCount() > 0
        with preserve_view_state(self.tree, lambda index: (index.data(Qt.ItemDataRole.UserRole) or {}).get("id")):
            self.tree.clear()
            for ev, texts in rendered:
                item = QTreeWidgetItem(texts)
                item.setData(0, Qt.ItemDataRole.UserRole, ev)
                self.tree.addTopLevelItem(item)
            if not had_rows:
                for c in range(4):
                    self.tree.resizeColumnToContents(c)
        self._tree_rows = deepcopy(rendered)
        self._tree_current_changed(self.tree.currentItem(), None)

    def _fill_grid(self, first: date, weeks: int, events: list):
        signature = (first, weeks, self.view, self.anchor, date.today(), events)
        if signature == getattr(self, "_grid_signature", None):
            return
        scroll = self.grid_scroll.verticalScrollBar().value()
        while self.grid.count():
            w = self.grid.takeAt(0).widget()
            if w:
                w.deleteLater()
        by_day: Dict[date, list] = {}
        for ev in events:
            d = date.fromisoformat(ev["start"][:10])
            end = date.fromisoformat(ev["koniec"][:10])
            if not ev["caly_dzien"] and ev["koniec"][11:16] == "00:00" and end > d:
                end -= timedelta(days=1)
            while d <= end:
                by_day.setdefault(d, []).append(ev)
                d += timedelta(days=1)
        corner = QLabel("")
        self.grid.addWidget(corner, 0, 0)
        for c, name in enumerate(WEEKDAYS_PL):
            h = QLabel(name)
            h.setAlignment(Qt.AlignmentFlag.AlignCenter)
            h.setStyleSheet("font-weight:bold; background:palette(alternate-base); padding:2px; font-size:14px;")
            self.grid.addWidget(h, 0, c + 1)
        today = date.today()
        for r in range(weeks):
            monday = first + timedelta(weeks=r)
            wk = QLabel(f"{monday.isocalendar()[1]}. tydz.")
            wk.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
            wk.setStyleSheet("color:palette(text); background:palette(alternate-base); padding:2px; font-size:13px;")
            wk.setFixedWidth(62)
            self.grid.addWidget(wk, r + 1, 0)
            for c in range(7):
                d = monday + timedelta(days=c)
                dimmed = self.view == 3 and d.month != self.anchor.month
                cell = _DayCell(d, by_day.get(d, []), dimmed, d == today, d == self.anchor)
                cell.day_clicked.connect(self._cell_clicked)
                cell.day_double_clicked.connect(self._cell_double_clicked)
                cell.event_clicked.connect(self._select_event)
                cell.event_double_clicked.connect(lambda ev: (self._select_event(ev), self._edit()))
                self.grid.addWidget(cell, r + 1, c + 1)
            self.grid.setRowStretch(r + 1, 1)
        for c in range(1, 8):
            self.grid.setColumnStretch(c, 1)
        self._apply_event_selection()
        self._grid_signature = deepcopy(signature)
        self.grid.activate()
        self.grid_scroll.verticalScrollBar().setValue(scroll)

    def _apply_event_selection(self):
        sel = getattr(self, "_sel_id", None)
        for i in range(self.grid.count()):
            w = self.grid.itemAt(i).widget()
            if isinstance(w, _DayCell):
                w.set_selected_event(sel)

    def _tree_current_changed(self, current, _previous):
        self._sel_id = current.data(0, Qt.ItemDataRole.UserRole)["id"] if current else None
        self._apply_event_selection()

    def _cell_clicked(self, d: date):
        self.anchor = d
        self.calendar.blockSignals(True)
        self.calendar.setSelectedDate(QDate(d.year, d.month, d.day))
        self.calendar.blockSignals(False)
        self._fill_tree(self._day_events(getattr(self, "_events", []), d))
        for i in range(self.grid.count()):
            w = self.grid.itemAt(i).widget()
            if isinstance(w, _DayCell):
                w.set_selected_day(w.day == d)

    def _cell_double_clicked(self, d: date):
        self._cell_clicked(d)
        self._add()

    def _select_event(self, ev: Dict[str, Any]) -> bool:
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            if item.data(0, Qt.ItemDataRole.UserRole)["id"] == ev["id"]:
                self.tree.setCurrentItem(item)
                return True
        return False

    def _mark_days(self, *_):
        fmt = QTextCharFormat()
        fmt.setFontWeight(QFont.Weight.Bold)
        fmt.setBackground(QColor("#bbdefb"))
        self.calendar.setDateTextFormat(QDate(), QTextCharFormat())
        year, month = self.calendar.yearShown(), self.calendar.monthShown()
        first = date(year, month, 1)
        nxt = date(year + (month == 12), month % 12 + 1, 1)
        from app.remote.state import client
        if client() is not None:
            if self._snapshot_key != self._snapshot_range():
                self._rebuild()
                return
            rows = self._snapshot_events
        else:
            rows = dao_calendar.list_events(self.pracownik_id,first.isoformat(),nxt.isoformat())
        for ev in rows:
            try:
                d = max(first,date.fromisoformat(ev["start"][:10]))
                end = date.fromisoformat(ev["koniec"][:10])
            except (TypeError, ValueError):
                continue
            while d <= end and d < nxt:
                if d >= first:
                    self.calendar.setDateTextFormat(QDate(d.year, d.month, d.day), fmt)
                d += timedelta(days=1)

    def _current_event(self) -> Optional[Dict[str, Any]]:
        item = self.tree.currentItem()
        return item.data(0, Qt.ItemDataRole.UserRole) if item else None

    # ---------- CRUD ----------
    def _add(self):
        self._open_dialog(None)

    def _add_task(self):
        self._open_dialog(None, task=True)

    def _edit(self):
        ev = self._current_event()
        if ev and self._owned(ev):
            self._open_dialog(ev)

    def _open_dialog(self, event: Optional[Dict[str, Any]], task: bool = False):
        d = self.anchor
        dlg = EventDialog(self.pracownik_id, QDate(d.year, d.month, d.day), event, self)
        if task:
            dlg.title.setText("Zadanie: ")
            dlg.all_day.setChecked(True)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        data = dlg.payload()
        try:
            data["id"] = dao_calendar.save_event(self.pracownik_id, data)
            dao_calendar.set_event_access(data["id"], dlg.access_ids())
        except Exception as exc:
            QMessageBox.critical(self, "Błąd", str(exc))
            return
        self._refresh_all()
        if (data.get("google_calendar_id") and google_sync.is_connected(self.pracownik_id)):
            saved = dao_calendar.get_event(data["id"])
            self._run(lambda: google_sync.push_event(self.pracownik_id, saved), refresh=True)
        elif caldav_sync.is_configured() and data.get("zrodlo") != "google":
            saved = dao_calendar.get_event(data["id"])
            self._run(lambda: caldav_sync.push_event(self.pracownik_id, saved), refresh=True)

    def _owned(self, ev) -> bool:
        if ev.get('udostepnione'):
            QMessageBox.information(self, 'Kalendarz', 'Wydarzenie jest udostępnione tylko do podglądu. Edytować może je wyłącznie właściciel.')
            return False
        return True

    def _delete(self):
        ev = self._current_event()
        if not ev or not self._owned(ev):
            return
        occurrence = split_remote_key(ev.get("caldav_uid") or "")[1]
        question = (f"Usunąć tylko to wystąpienie wydarzenia „{ev['tytul']}”?" if occurrence
                    else f"Usunąć wydarzenie „{ev['tytul']}”?")
        if QMessageBox.question(self, "Usuń", question) != (
            QMessageBox.StandardButton.Yes
        ):
            return
        google_event_id = ev.get("google_event_id")
        google_calendar_id = ev.get("google_calendar_id")
        dao_calendar.delete_event(ev["id"], self.pracownik_id)
        self._refresh_all()
        if (google_event_id and google_calendar_id
                and google_sync.has_calendar_access(self.pracownik_id, google_calendar_id)
                and google_sync.is_account_connected()):
            self._run(lambda: google_sync.delete_remote(
                self.pracownik_id, google_calendar_id, google_event_id))
        elif ev.get("caldav_uid") and caldav_sync.is_configured():
            self._run(lambda: caldav_sync.delete_remote(self.pracownik_id, ev["caldav_uid"], calendar_id=ev.get("caldav_calendar_id")))

    def _refresh_all(self):
        from app.remote.state import client
        if client() is not None:
            self.refresh_async()
            return
        self._fill_calendar_list()
        self._rebuild()

    # ---------- import .ics ----------
    def _import_ics(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Importuj kalendarz", "", "Plik programu iCalendar (*.ics);;Wszystkie pliki (*)"
        )
        if not path:
            return
        try:
            stats = ics_import.import_ics(self.pracownik_id, path)
        except Exception as exc:
            QMessageBox.warning(self, "Import kalendarza", f"Nie udało się wczytać pliku: {exc}")
            return
        self.status.setText(
            f"Zaimportowano: {stats['zaimportowane']}, pominięto duplikaty: {stats['pominiete']}"
        )
        self._refresh_all()

    # ---------- synchronizacja zewnętrzna ----------
    def _auto_sync(self):
        self._sync(silent=True)

    def _sync(self, silent: bool = False):
        if not self.btn_sync.isEnabled():
            return
        actor = self.pracownik_id
        def sync():
            if google_sync.is_connected(actor):
                return google_sync.sync(actor)
            if caldav_sync.is_configured():
                return caldav_sync.sync(actor)
            return None
        self.btn_sync.setEnabled(False)
        self.status.setText("Synchronizacja…")

        def done(stats):
            if stats is None:
                self.status.setText('Brak skonfigurowanego kalendarza Google lub CalDAV.')
                return
            self.status.setText(
                f"Wysłano: {stats['wyslane']}, pobrano: {stats['pobrane']}, usunięto: {stats['usuniete']}"
            )
            self._refresh_all()

        self._run(
            sync,
            on_done=done,
            on_fail=lambda: self.status.setText("Synchronizacja nie powiodła się."),
            always=lambda: self.btn_sync.setEnabled(True),
            silent=silent,
        )

    def _run(self, func, refresh: bool = False, on_done=None, on_fail=None, always=None,
             silent: bool = False):
        def ok(result):
            try:
                if on_done:
                    on_done(result)
                if refresh:
                    self._refresh_all()
            finally:
                if always:
                    always()

        def fail(exc):
            try:
                if not silent:
                    QMessageBox.warning(self, "Kalendarz", caldav_sync.friendly_error(exc))
                if on_fail:
                    on_fail()
            finally:
                if always:
                    always()

        try:
            self._commands.submit(func, ok, fail)
        except Exception as exc:
            fail(exc)
