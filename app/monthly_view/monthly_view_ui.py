from __future__ import annotations

import os
import datetime
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import Qt, QModelIndex, QSignalBlocker, QTimer, QEvent, QDate, QRect
from PyQt6.QtGui import (
    QAction,
    QCursor,
    QIcon,
    QColor,
    QPainter,
    QFontMetrics,
)
from PyQt6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QComboBox,
    QPushButton,
    QTabWidget,
    QTableView,
    QHeaderView,
    QAbstractItemView,
    QLineEdit,
    QDoubleSpinBox,
    QMenu,
    QDialog,
    QTextEdit,
    QFormLayout,
    QMessageBox,
    QCheckBox,
    QStyledItemDelegate, QStyle, QTableWidget, QTableWidgetItem,
    QCalendarWidget, QDialogButtonBox, QStyleOptionViewItem,
)

from app.monthly_view.monthly_view_logic import MonthlyViewLogic
from app.admin.global_settings_logic import GlobalSettingsLogic
from app.companies.company_names import company_display_name, resolve_report_company_names
from app.db.dao_global_settings import get_extra_services
from app.db.dao_services import record_monthly_extra_service
from app.db.dao_tasks import list_tasks_for_timer
from app.utils.timer import TimerUtils
from app.utils.view_state import preserve_view_state
from app.utils.table_sorting import enable_header_sort
from app.widgets.flow_layout import FlowLayout
from app.utils.background import TaskRunner
from app.monthly_view.monthly_view_model import MonthlyViewModel
from app.monthly_view.month_picker import MonthPicker
from app.monthly_view.notes_window import NotesWindow

COMPANY_STATUS_FILTER = ["Aktywne", "Zawieszone", "Archiwalne", "Wszystkie"]
ETAP_CHOICES = ["Brak", "Zatwierdzone", "Zaksięgowane", "Wysłane wyniki"]
DELIVERY_FILTER = ["Wszystkie", "Dostarczone", "Niedostarczone"]
STAGE_FILTER = ["Wszystkie"] + ETAP_CHOICES


class SubstitutionDialog(QDialog):
    """Wybór pracownika zastępującego księgową/kadrową w danej firmie."""

    def __init__(self, row: Dict[str, Any], employees: List, parent=None):
        super().__init__(parent)
        self.row = row
        self.setWindowTitle(f"Zastępstwo — {company_display_name(row)}")
        layout = QFormLayout(self)
        self.role = QComboBox()
        self.role.addItem("Księgowość", "ksiegowosc")
        self.role.addItem("Kadry", "kadry")
        layout.addRow("Dział:", self.role)
        self.substitute = QComboBox()
        self.substitute.addItem("— brak zastępstwa —", None)
        for emp_id, label in employees:
            if emp_id:
                self.substitute.addItem(label, emp_id)
        layout.addRow("Zastępuje:", self.substitute)
        self.until_check = QCheckBox("Do dnia:")
        self.until = QCalendarWidget()
        self.until.setSelectedDate(QDate.currentDate())
        layout.addRow(self.until_check, self.until)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel, self
        )
        self.btn_delete = buttons.addButton("Usuń zastępstwo", QDialogButtonBox.ButtonRole.DestructiveRole)
        self.btn_delete.clicked.connect(self._delete)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)
        self.role.currentIndexChanged.connect(self._load_current)
        self._load_current()

    def _owner_id(self) -> Optional[int]:
        return self.row.get("ksiegowa_id" if self.role.currentData() == "ksiegowosc" else "kadrowa_id")

    def _load_current(self):
        from app.db.dao_monthly import list_active_substitutions
        current = list_active_substitutions().get((self.row["id"], self.role.currentData()))
        idx = self.substitute.findData(current["zastepca_id"]) if current else 0
        self.substitute.setCurrentIndex(max(idx, 0))
        until = (current or {}).get("do_dnia")
        self.until_check.setChecked(bool(until))
        if until:
            self.until.setSelectedDate(QDate.fromString(until, "yyyy-MM-dd"))
        self.btn_delete.setEnabled(current is not None)

    def _delete(self):
        from app.db.dao_monthly import clear_substitution
        clear_substitution(self.row["id"], self.role.currentData())
        self.accept()

    def _save(self):
        from app.db.dao_monthly import clear_substitution, set_substitution
        role = self.role.currentData()
        substitute = self.substitute.currentData()
        try:
            if substitute is None:
                clear_substitution(self.row["id"], role)
            else:
                until = self.until.selectedDate().toString("yyyy-MM-dd") if self.until_check.isChecked() else None
                set_substitution(self.row["id"], role, int(substitute), self._owner_id(), until)
        except ValueError as exc:
            QMessageBox.warning(self, "Zastępstwo", str(exc))
            return
        self.accept()


class EtapComboDelegate(QStyledItemDelegate):
    def createEditor(self, parent, option, index):
        combo = QComboBox(parent)
        combo.addItems(ETAP_CHOICES)
        return combo

    def setEditorData(self, editor, index):
        value = index.data(Qt.ItemDataRole.EditRole) or "Brak"
        pos = editor.findText(value)
        editor.setCurrentIndex(pos if pos >= 0 else 0)

    def setModelData(self, editor, model, index):
        model.setData(index, editor.currentText(), Qt.ItemDataRole.EditRole)


class DeliveredDateDelegate(QStyledItemDelegate):
    """Checkbox z datą dostarczenia; kliknięcie w datę pozwala ją zmienić."""

    def editorEvent(self, event, model, option, index):
        if (
            event.type() == QEvent.Type.MouseButtonRelease
            and event.button() == Qt.MouseButton.LeftButton
            and index.data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked
        ):
            opt = QStyleOptionViewItem(option)
            self.initStyleOption(opt, index)
            style = opt.widget.style() if opt.widget else None
            check_rect = (
                style.subElementRect(QStyle.SubElement.SE_ItemViewItemCheckIndicator, opt, opt.widget)
                if style else None
            )
            if check_rect is not None and not check_rect.contains(event.position().toPoint()):
                self.choose_date(model, index, opt.widget)
                return True
        return super().editorEvent(event, model, option, index)

    @staticmethod
    def choose_date(model, index, parent=None) -> None:
        row = model.get_row(index.row()) or {}
        try:
            current = datetime.date.fromisoformat(str(row.get("data_dostarczenia") or "")[:10])
        except ValueError:
            current = datetime.date.today()
        dlg = QDialog(parent)
        dlg.setWindowTitle("Data dostarczenia dokumentów")
        lay = QVBoxLayout(dlg)
        cal = QCalendarWidget(dlg)
        cal.setSelectedDate(QDate(current.year, current.month, current.day))
        lay.addWidget(cal)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        box.accepted.connect(dlg.accept)
        box.rejected.connect(dlg.reject)
        lay.addWidget(box)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            model.setData(index, cal.selectedDate().toString("yyyy-MM-dd"), model.DATE_ROLE)


def icon_path(name: str) -> str:
    return os.path.join(os.path.dirname(__file__), "..", "icons", name)

class IconButtonDelegate(QStyledItemDelegate):
    def __init__(self, parent, icon_name: str, role: str):
        super().__init__(parent)
        self.icon = QIcon(icon_path(icon_name))
        self.role = role

    def paint(self, painter, option, index):
        painter.save()

        rect = option.rect.adjusted(4, 4, -4, -4)
        # stały rozmiar przycisku, także w wyższych wierszach (kilka faktur)
        size = min(rect.height(), 24)
        rect = QRect(rect.center().x() - 22, rect.center().y() - size // 2, 44, size)
        bg = QColor("#d0d0d0") if option.state & QStyle.StateFlag.State_MouseOver else QColor("#ececec")

        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(bg)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(rect, 4, 4)

        self.icon.paint(
            painter,
            rect,
            Qt.AlignmentFlag.AlignCenter,
        )

        painter.restore()

    def editorEvent(self, event, model, option, index):
        return False

class ScrollableNotesDelegate(QStyledItemDelegate):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._offsets: Dict[tuple, int] = {}

    def paint(self, painter, option, index):
        painter.save()
        text = index.data(Qt.ItemDataRole.DisplayRole) or ""
        rect = option.rect.adjusted(4, 4, -4, -4)
        key = self._key(index)
        line_height = painter.fontMetrics().lineSpacing()
        content_height = painter.fontMetrics().boundingRect(
            rect.width(),
            0,
            rect.width(),
            100000,
            Qt.TextFlag.TextWordWrap,
            text,
        ).height()
        max_offset = max(0, content_height - rect.height() + line_height)
        offset = min(self._offsets.get(key, 0), max_offset)
        self._offsets[key] = offset

        painter.setClipRect(rect)
        painter.translate(0, -offset)
        painter.drawText(
            rect.x(),
            rect.y(),
            rect.width(),
            content_height,
            Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignLeft,
            text,
        )
        painter.restore()

    def _key(self, index: QModelIndex) -> tuple:
        row = index.model().data(index, Qt.ItemDataRole.UserRole) or {}
        return id(index.model()), row.get("id", index.row())

    def scroll(self, index: QModelIndex, delta: int, width: int, height: int) -> bool:
        text = index.data(Qt.ItemDataRole.DisplayRole) or ""
        rect_width = max(1, width - 8)
        rect_height = max(1, height - 8)
        content_height = QFontMetrics(index.model().parent().font()).boundingRect(
            rect_width,
            0,
            rect_width,
            100000,
            Qt.TextFlag.TextWordWrap,
            text,
        ).height()
        line_height = QFontMetrics(index.model().parent().font()).lineSpacing()
        max_offset = max(0, content_height - rect_height)
        if max_offset > 0:
            max_offset += line_height
        if max_offset == 0:
            return False

        key = self._key(index)
        old_offset = self._offsets.get(key, 0)
        new_offset = max(0, min(max_offset, old_offset - delta))
        if new_offset == old_offset:
            return False
        self._offsets[key] = new_offset
        return True

    def editorEvent(self, event, model, option, index):
        return False


class HoverScrollTextEdit(QTextEdit):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setMinimumHeight(40)
        self.setMaximumHeight(120)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setStyleSheet("QTextEdit { background: palette(base); }")

    def set_text(self, text: str):
        self.setPlainText(text or "")


class ActivityDialog(QDialog):
    """Lista zarejestrowanych czasów pracy firmy w danym miesiącu."""

    def __init__(self, firma_id: int, miesiac: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Aktywności — {miesiac}")
        self.resize(760, 420)
        layout = QVBoxLayout(self)
        table = QTableWidget(0, 5)
        table.setHorizontalHeaderLabels(["Pracownik", "Typ", "Początek", "Koniec", "Czas"])
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(table)
        for row in self._load(firma_id, miesiac):
            r = table.rowCount()
            table.insertRow(r)
            secs = int(row["sekundy"] or 0)
            values = [
                row["pracownik"] or "", row["typ"] or "",
                row["rozpoczecie"] or "", row["zakonczenie"] or "",
                f"{secs // 3600:02d}:{secs % 3600 // 60:02d}:{secs % 60:02d}",
            ]
            for col, value in enumerate(values):
                table.setItem(r, col, QTableWidgetItem(value))
        btn = QPushButton("Zamknij")
        btn.clicked.connect(self.accept)
        layout.addWidget(btn)

    @staticmethod
    def _load(firma_id: int, miesiac: str):
        from app.remote.screen_data import activity_rows
        return activity_rows(firma_id,miesiac)


class ActivitySelectionDialog(QDialog):
    def __init__(
        self,
        mode: str,
        firma_id: int,
        pracownik_id: int,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Wybór czynności")
        self.resize(500, 300)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.cb_typ = QComboBox()
        self.cb_typ.addItems(
            ["Księgowość", "Usługi dodatkowe"]
            if mode == "ksiegowosc"
            else ["Kadry", "Usługi dodatkowe"]
        )

        self.cb_usluga = QComboBox()
        self._load_extra_services()

        self.cb_task = QComboBox()
        self.cb_task.addItem("Brak zadania", None)
        for task in list_tasks_for_timer(pracownik_id, firma_id):
            self.cb_task.addItem(task["tytul"], task["id"])

        self.input_cena = QLineEdit()
        self.input_cena.setPlaceholderText("Cena netto")
        self.input_cena.setEnabled(True)

        self.chk_fakturowac = QCheckBox("Fakturować?")

        form.addRow("Typ pracy:", self.cb_typ)
        form.addRow("Usługa dodatkowa:", self.cb_usluga)
        form.addRow("Zadanie:", self.cb_task)
        form.addRow("Cena domyślna netto:", self.input_cena)
        form.addRow(self.chk_fakturowac)

        layout.addLayout(form)

        btns = QHBoxLayout()
        btn_start = QPushButton("Start")
        btn_cancel = QPushButton("Anuluj")
        btn_start.clicked.connect(self.accept)
        btn_cancel.clicked.connect(self.reject)
        btns.addStretch()
        btns.addWidget(btn_start)
        btns.addWidget(btn_cancel)
        layout.addLayout(btns)

        self.cb_usluga.currentIndexChanged.connect(self._on_service_changed)
        self.cb_typ.currentIndexChanged.connect(self._update_visibility)
        self._update_visibility()


    def _load_extra_services(self):
        logic = GlobalSettingsLogic()
        rows = logic.get_extra_services()
        self.cb_usluga.clear()
        for r in rows:
            self.cb_usluga.addItem(r["nazwa"], r["id"])

    def _update_visibility(self):
        typ = self.cb_typ.currentText()
        is_extra = typ == "Usługi dodatkowe"

        self.cb_usluga.setVisible(is_extra)
        self.input_cena.setVisible(is_extra)
        self.chk_fakturowac.setVisible(is_extra)

        if not is_extra:
            self.input_cena.clear()



    def _on_service_changed(self, idx: int):
        logic = GlobalSettingsLogic()
        rows = logic.get_extra_services()
        if idx < 0 or idx >= len(rows):
            self.input_cena.setText("")
            return
        cena = rows[idx]["cena_netto"]
        try:
            cena = float(cena)
        except:
            cena = 0.0
        self.input_cena.setText(str(cena))

    def get_payload(self) -> Dict[str, Any]:
        typ_txt = self.cb_typ.currentText()
        if typ_txt == "Księgowość":
            typ = "ksiegowosc"
        elif typ_txt == "Kadry":
            typ = "kadry"
        else:
            typ = "extra"

        usluga_id = self.cb_usluga.currentData() if typ == "extra" else None
        return {
            "typ_czynnosci": typ,
            "usluga_id": usluga_id,
            "fakturowac": self.chk_fakturowac.isChecked(),
            "task_id": self.cb_task.currentData(),
            "task_title": self.cb_task.currentText() if self.cb_task.currentData() else None,
        }


class InlineExtraServiceWindow(QDialog):
    def __init__(self, firma_id: int, miesiac: str, actor_id: int, parent=None):
        super().__init__(parent)
        self.firma_id = firma_id
        self.miesiac = miesiac
        self.actor_id = actor_id

        self.setWindowTitle("Usługi dodatkowe")
        self.resize(500, 250)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.cb_usluga = QComboBox()
        self._prices = {}
        for service in get_extra_services():
            self.cb_usluga.addItem(service["nazwa"], service["id"])
            self._prices[service["id"]] = float(service["cena_netto"] or 0)

        self.cb_jednostka = QComboBox()
        self.cb_jednostka.addItems(["godz.", "szt.", "usługa"])

        self.input_ilosc = QDoubleSpinBox()
        self.input_ilosc.setRange(0.01, 9999)
        self.input_ilosc.setValue(1)

        self.input_cena = QDoubleSpinBox()
        self.input_cena.setRange(0, 999999999.99)

        self._update_price()

        self.chk_fakturowac = QCheckBox("Fakturować?")

        form.addRow("Usługa:", self.cb_usluga)
        form.addRow("Jednostka:", self.cb_jednostka)
        form.addRow("Ilość:", self.input_ilosc)
        form.addRow("Cena netto:", self.input_cena)
        form.addRow(self.chk_fakturowac)

        layout.addLayout(form)

        btn_layout = QHBoxLayout()
        self.btn_add = QPushButton("Dodaj")
        self.btn_cancel = QPushButton("Anuluj")
        btn_layout.addStretch()
        btn_layout.addWidget(self.btn_add)
        btn_layout.addWidget(self.btn_cancel)
        layout.addLayout(btn_layout)

        self.btn_add.clicked.connect(self._on_add)
        self.btn_add.setEnabled(bool(self._prices))
        self.btn_cancel.clicked.connect(self.reject)

        self.cb_usluga.currentIndexChanged.connect(self._update_price)

    def _update_price(self):
        self.input_cena.setValue(self._prices.get(self.cb_usluga.currentData(), 0))

    def _on_add(self):
        usluga_id = self.cb_usluga.currentData()
        if not usluga_id:
            QMessageBox.warning(self, "Błąd", "Wybierz usługę.")
            return
        billable = self.chk_fakturowac.isChecked()
        try:
            on_invoice = record_monthly_extra_service(
                self.firma_id, self.miesiac, usluga_id, self.input_ilosc.value(), self.input_cena.value(),
                billable, self.cb_jednostka.currentText(), self.actor_id,
            )
        except Exception as exc:
            QMessageBox.warning(self, "Usługi dodatkowe", f"Nie udało się zapisać usługi. {exc}")
            return
        if on_invoice:
            QMessageBox.information(self, "Usługi dodatkowe", "Zapisano usługę i dodano ją do faktury roboczej.")
        elif billable:
            QMessageBox.information(self, "Usługi dodatkowe", "Zapisano usługę w ewidencji do fakturowania.")
        self.accept()


class MonthlyViewPage(QWidget):
    NOTE_COL_KS = 8
    NOTE_COL_KADRY = 8

    def __init__(self, pracownik_id: int, parent=None):
        super().__init__(parent)
        self.pracownik_id = pracownik_id
        self.logic = MonthlyViewLogic(pracownik_id)
        from app.utils.months import default_month_for_department
        self._months_by_tab = {
            0: default_month_for_department('accounting'),
            1: default_month_for_department('payroll'),
        }

        self._rows: List[Dict[str, Any]] = []
        self._monthly_reads = TaskRunner(self)
        self._loaded_context = None
        self._requested_context = None
        self._company_focus = None

        self.model_ks = MonthlyViewModel([], "ksiegowosc", self)
        self.model_kadry = MonthlyViewModel([], "kadry", self)
        for model in (self.model_ks, self.model_kadry):
            model.save_failed.connect(self._show_save_error, Qt.ConnectionType.QueuedConnection)

        self._build_ui()
        self._load_initial_data()
        self.apply_department_default()
        self._setup_timer()

    def _show_save_error(self, message):
        QMessageBox.warning(self, "Widok miesięczny", f"Nie udało się zapisać zmiany. {message}")

    def apply_department_default(self):
        from app.preferences.department import default_department
        department = getattr(self, '_fixed_department', None) or default_department(self.pracownik_id)
        self.tabs.setCurrentIndex(1 if department == 'payroll' else 0)

    def set_department(self, department):
        if department not in ('accounting', 'payroll'):
            raise ValueError('Nieprawidłowy dział.')
        self._fixed_department = department
        index = 1 if department == 'payroll' else 0
        changed = self.tabs.currentIndex() != index
        self.tabs.setCurrentIndex(index)
        self.tabs.tabBar().hide()
        return changed

    def _build_ui(self):
        main_layout = QVBoxLayout(self)

        filters_layout = FlowLayout()

        self.month_combo = MonthPicker(self._months_by_tab[0], allow_year=True)
        filters_layout.addWidget(QLabel("Miesiąc:"))
        filters_layout.addWidget(self.month_combo)

        self.employee_combo = QComboBox()
        filters_layout.addWidget(QLabel("Pracownik:"))
        filters_layout.addWidget(self.employee_combo)

        self.status_combo = QComboBox()
        self.status_combo.addItems(COMPANY_STATUS_FILTER)
        filters_layout.addWidget(QLabel("Status:"))
        filters_layout.addWidget(self.status_combo)

        self.btn_refresh = QPushButton("Odśwież")
        filters_layout.addWidget(self.btn_refresh)
        self.btn_remind_documents = QPushButton('Przypomnij o dokumentach…')
        self.btn_remind_documents.setToolTip('Zaznacz jedną firmę. Sprawdź adres i treść przed wysłaniem przypomnienia za wybrany miesiąc.')
        self.btn_remind_documents.clicked.connect(self._remind_documents)
        filters_layout.addWidget(self.btn_remind_documents)
        from app.email.reminder_ui import ManualReminderController
        self._document_reminders = ManualReminderController(self,self.pracownik_id,self.btn_remind_documents)
        recover = QPushButton('Odzyskaj stoper…')
        recover.clicked.connect(self._recover_timer)
        filters_layout.addWidget(recover)

        main_layout.addLayout(filters_layout)

        progress_filters = FlowLayout()
        self.delivery_combo = QComboBox()
        self.delivery_combo.addItems(DELIVERY_FILTER)
        progress_filters.addWidget(QLabel('Dokumenty:'))
        progress_filters.addWidget(self.delivery_combo)
        self.stage_combo = QComboBox()
        self.stage_combo.addItems(STAGE_FILTER)
        progress_filters.addWidget(QLabel('Etap:'))
        progress_filters.addWidget(self.stage_combo)
        main_layout.addLayout(progress_filters)

        self.activity_label = QLabel("Aktywność pracownika: 0")
        font = self.activity_label.font()
        font.setBold(True)
        self.activity_label.setFont(font)
        counters = QHBoxLayout()
        counters.addWidget(self.activity_label)
        self.company_count_label = QLabel('Firmy: 0')
        counters.addWidget(self.company_count_label)
        counters.addStretch()
        main_layout.addLayout(counters)

        self.tabs = QTabWidget()
        main_layout.addWidget(self.tabs)

        from app.year_end.year_end_ui import YearEndPage
        self.year_end_page = YearEndPage(self.pracownik_id, self, embedded=True)
        self.year_end_page.setVisible(False)
        main_layout.addWidget(self.year_end_page)

        self.table_ks = QTableView()
        self.table_ks.setModel(self.model_ks)
        self.table_ks.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table_ks.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.SelectedClicked
        )
        self.table_ks.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.tabs.addTab(self.table_ks, "Księgowość")

        self.table_kadry = QTableView()
        self.table_kadry.setModel(self.model_kadry)
        self.table_kadry.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table_kadry.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.SelectedClicked
        )
        self.table_kadry.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.tabs.addTab(self.table_kadry, "Kadry")
        for table in (self.table_ks, self.table_kadry):
            table.verticalHeader().hide()
            enable_header_sort(table, exclude_columns=(table.model().COL_POSITION,))
        self.model_ks.layoutChanged.connect(self._resize_accounting_rows)

        self.table_ks.setItemDelegateForColumn(7, IconButtonDelegate(self.table_ks, "start.png", "stoper_ks"))
        self.table_ks.setItemDelegateForColumn(9, IconButtonDelegate(self.table_ks, "add.png", "extra_ks"))
        self.table_ks.setItemDelegateForColumn(10, IconButtonDelegate(self.table_ks, "edit.png", "edit_ks"))
        self.table_ks.setItemDelegateForColumn(11, IconButtonDelegate(self.table_ks, "more.png", "more_ks"))
        self.notes_delegate_ks = ScrollableNotesDelegate(self.table_ks)
        self.table_ks.setItemDelegateForColumn(self.NOTE_COL_KS, self.notes_delegate_ks)

        self.table_kadry.setItemDelegateForColumn(7, IconButtonDelegate(self.table_kadry, "start.png", "stoper_kadry"))
        self.table_kadry.setItemDelegateForColumn(9, IconButtonDelegate(self.table_kadry, "add.png", "extra_kadry"))
        self.table_kadry.setItemDelegateForColumn(10, IconButtonDelegate(self.table_kadry, "edit.png", "edit_kadry"))
        self.notes_delegate_kadry = ScrollableNotesDelegate(self.table_kadry)
        self.table_kadry.setItemDelegateForColumn(self.NOTE_COL_KADRY, self.notes_delegate_kadry)
        self.docs_delegate_ks = DeliveredDateDelegate(self.table_ks)
        self.docs_delegate_kadry = DeliveredDateDelegate(self.table_kadry)
        self.table_ks.setItemDelegateForColumn(3, self.docs_delegate_ks)
        self.table_kadry.setItemDelegateForColumn(1, self.docs_delegate_kadry)
        self.etap_delegate_ks = EtapComboDelegate(self.table_ks)
        self.etap_delegate_kadry = EtapComboDelegate(self.table_kadry)
        self.table_ks.setItemDelegateForColumn(4, self.etap_delegate_ks)
        self.table_kadry.setItemDelegateForColumn(2, self.etap_delegate_kadry)

        self.table_ks.viewport().installEventFilter(self)
        self.table_kadry.viewport().installEventFilter(self)
        self.table_ks.doubleClicked.connect(self._on_table_double_click)
        self.table_kadry.doubleClicked.connect(self._on_table_double_click)

        self._setup_column_widths()

        self.month_combo.monthChanged.connect(self._on_filters_changed)
        self.tabs.currentChanged.connect(self._on_month_tab_changed)
        self.employee_combo.currentIndexChanged.connect(self._on_filters_changed)
        self.status_combo.currentIndexChanged.connect(self._on_filters_changed)
        self.stage_combo.currentIndexChanged.connect(self._on_progress_changed)
        self.delivery_combo.currentIndexChanged.connect(self._on_progress_changed)
        self.btn_refresh.clicked.connect(self._reload_rows)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Wheel:
            table = self.table_ks if obj is self.table_ks.viewport() else self.table_kadry
            index = table.indexAt(event.position().toPoint())
            note_col = self.NOTE_COL_KS if table is self.table_ks else self.NOTE_COL_KADRY
            if index.isValid() and index.column() == note_col:
                delegate = (
                    self.notes_delegate_ks
                    if table is self.table_ks
                    else self.notes_delegate_kadry
                )
                line = QFontMetrics(table.font()).lineSpacing()
                delta = event.pixelDelta().y() or round(event.angleDelta().y() / 120 * line)
                if delegate.scroll(
                    index,
                    delta,
                    table.columnWidth(note_col),
                    table.rowHeight(index.row()),
                ):
                    table.viewport().update(table.visualRect(index))
                    event.accept()
                    return True
        if event.type() == QEvent.Type.MouseButtonRelease:
            if obj in (self.table_ks.viewport(), self.table_kadry.viewport()):
                table = self.table_ks if obj is self.table_ks.viewport() else self.table_kadry
                index = table.indexAt(event.pos())
                if not index.isValid():
                    return super().eventFilter(obj, event)
                delegate = table.itemDelegateForColumn(index.column())
                if not hasattr(delegate, "role"):
                    return super().eventFilter(obj, event)

                self.handle_button_click(index, delegate.role)
                return True
        return super().eventFilter(obj, event)

    def _on_table_double_click(self, index: QModelIndex):
        table = self.sender()
        note_col = self.NOTE_COL_KS if table is self.table_ks else self.NOTE_COL_KADRY
        if index.column() == note_col:
            row = index.model().get_row(index.row())
            if row:
                self._open_notes(row["id"])

    def _setup_column_widths(self):
        for table, note_col in (
            (self.table_ks, self.NOTE_COL_KS),
            (self.table_kadry, self.NOTE_COL_KADRY),
        ):
            header = table.horizontalHeader()
            for col in range(table.model().columnCount()):
                header.setSectionResizeMode(
                    col,
                    QHeaderView.ResizeMode.Stretch
                    if col in (0, note_col)
                    else QHeaderView.ResizeMode.ResizeToContents,
                )
            etap_col = table.model()._etap_col()
            icon_cols = (9, 10, 11) if table is self.table_ks else (9, 10)
            for col in icon_cols:
                header.setSectionResizeMode(col, QHeaderView.ResizeMode.Fixed)
                table.setColumnWidth(col, 56)
            metrics = header.fontMetrics()
            etap_width = max(metrics.horizontalAdvance(text) for text in ETAP_CHOICES) + 40
            header.setSectionResizeMode(etap_col, QHeaderView.ResizeMode.Fixed)
            table.setColumnWidth(etap_col, etap_width)
            model = table.model()
            first_columns = (model.COL_POSITION, 0, model.COL_CLIENT_NUMBER, *model._vat_cols())
            for position, column in enumerate(first_columns):
                header.moveSection(header.visualIndex(column), position)

    def _load_initial_data(self):
        try:
            self._load_employee_filter()
        except PermissionError as exc:
            self.activity_label.setText('Widok miesięczny jest niedostępny dla tego konta.')
            self.activity_label.setToolTip(str(exc))
            self.employee_combo.clear()
            self._rows = []
            self._render_tables()
            return
        self._reload_rows()

    def _setup_timer(self):
        from app.utils.background import CommandRunner
        self._checkpoint_jobs = CommandRunner(self)
        self._checkpoint_timer = QTimer(self)
        self._checkpoint_timer.setInterval(15000)
        self._checkpoint_timer.timeout.connect(self._checkpoint_timers)
        self._checkpoint_timer.start()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._update_running_timer)
        self._timer.start(1000)

    def _checkpoint_timers(self):
        from app.db.dao_active_timers import checkpoint
        snapshots = self.logic.timer_checkpoints()
        if snapshots:
            self._checkpoint_jobs.submit(lambda: checkpoint(snapshots), error=lambda exc: self.setToolTip('Nie zapisano punktu kontrolnego stopera: ' + str(exc)))

    def _recover_timer(self):
        from app.db.dao_active_timers import recoverable
        from PyQt6.QtWidgets import QInputDialog
        rows = recoverable(self.logic.pracownik_id)
        if not rows:
            QMessageBox.information(self, 'Odzyskiwanie stopera', 'Brak przerwanych stoperów. Po awarii odczekaj 90 sekund; stopery aktywne na innym komputerze nie podlegają odzyskaniu.')
            return
        labels = [f"{row['company']} · {row['miesiac']} · {row['typ']} · {self.logic.format_seconds(row['elapsed_seconds'])}" for row in rows]
        label, accepted = QInputDialog.getItem(self, 'Odzyskaj stoper', 'Wybierz przerwany stoper. Czas wyłączenia aplikacji nie zostanie doliczony.', labels, 0, False)
        if not accepted:
            return
        try:
            row = rows[labels.index(label)]
            self.month_combo.setCurrentText(row['miesiac'])
            self.logic.resume_timer(str(row['session_id']))
            self._reload_rows()
        except Exception as exc:
            QMessageBox.warning(self, 'Odzyskiwanie stopera', str(exc))

    def _load_employee_filter(self):
        blocked = self.employee_combo.blockSignals(True)
        try:
            self.employee_combo.clear()
            employees = self.logic.get_employee_filter_list()
            for emp_id, label in employees:
                self.employee_combo.addItem(label, emp_id)
            own = self.employee_combo.findData(self.logic.pracownik_id)
            if own >= 0:
                self.employee_combo.setCurrentIndex(own)
        finally:
            self.employee_combo.blockSignals(blocked)

    def focus_company(self, month, company_id, *, missing_only=False):
        with (QSignalBlocker(self.month_combo), QSignalBlocker(self.employee_combo),
              QSignalBlocker(self.delivery_combo), QSignalBlocker(self.stage_combo), QSignalBlocker(self.status_combo)):
            self.employee_combo.setCurrentIndex(self.employee_combo.findData(0))
            if missing_only:
                self.delivery_combo.setCurrentText("Niedostarczone")
            else:
                self.delivery_combo.setCurrentIndex(0)
            self.stage_combo.setCurrentIndex(0)
            self.status_combo.setCurrentText("Aktywne")
            self.month_combo.setCurrentText(month)
        self._requested_context = None
        self._on_filters_changed(focus=(month, company_id, missing_only))

    def _current_month(self) -> str:
        return self.month_combo.monthText()

    def _remind_documents(self):
        if self.month_combo.isWholeYear():
            return
        table = self.table_kadry if self.tabs.currentIndex()==1 else self.table_ks
        indexes = table.selectionModel().selectedRows()
        if len(indexes)!=1:
            QMessageBox.information(self,'Przypomnienie','Zaznacz jedną firmę w widoku miesięcznym.')
            return
        row = table.model().get_row(indexes[0].row())
        if row:
            self._document_reminders.open('documents',row['id'],self._current_month())

    def _apply_year_mode(self) -> bool:
        """Cały rok = widok zakończenia roku zamiast tabeli miesięcznej."""
        whole = self.month_combo.isWholeYear()
        self.btn_remind_documents.setVisible(not whole)
        self.tabs.setVisible(not whole)
        self.activity_label.setVisible(not whole)
        self.company_count_label.setVisible(not whole)
        self.year_end_page.setVisible(whole)
        if whole:
            self._monthly_reads.invalidate()
            self._requested_context = None
            self.year_end_page.set_year(int(self.month_combo.currentText()))
        return whole

    def _current_employee_id(self) -> Optional[int]:
        idx = self.employee_combo.currentIndex()
        if idx < 0:
            return None
        val = self.employee_combo.itemData(idx)
        return int(val) if val is not None else None

    def _current_status_filter(self) -> str:
        return self.status_combo.currentText() or "Wszystkie"

    def _on_month_tab_changed(self, index: int):
        self._company_focus = None
        fixed = getattr(self, '_fixed_department', None)
        if fixed and index != (1 if fixed == 'payroll' else 0):
            self.tabs.setCurrentIndex(1 if fixed == 'payroll' else 0)
            return
        if index not in self._months_by_tab:
            return
        self._show_company_count()
        month = self._months_by_tab[index]
        if self.month_combo.currentText() != month and not self.month_combo.isWholeYear():
            self.month_combo.setCurrentText(month)
        self.logic.set_month(month)
        self._reload_rows()

    def _on_progress_changed(self):
        self._company_focus = None
        self._render_tables()

    def _on_filters_changed(self, *, focus=None):
        self._company_focus = focus
        if self._apply_year_mode():
            return
        month = self._current_month()
        self._months_by_tab[self.tabs.currentIndex()] = month
        self.logic.set_month(month)
        self._reload_rows()

    def refresh_background(self):
        timer = getattr(self, '_background_refresh_timer', None)
        if any(table.state() == QAbstractItemView.State.EditingState for table in (self.table_ks, self.table_kadry)):
            if timer is None:
                timer = self._background_refresh_timer = QTimer(self)
                timer.setSingleShot(True)
                timer.setInterval(250)
                timer.timeout.connect(self.refresh_background)
            if not timer.isActive():
                timer.start()
            return
        if timer is not None:
            timer.stop()
        self._reload_rows()

    def _reload_rows(self):
        if self.month_combo.isWholeYear():
            self._monthly_reads.invalidate()
            self._requested_context = None
            self.year_end_page.refresh()
            return
        request = (self._current_month(), self._current_employee_id(), self._current_status_filter())
        if request != self._requested_context:
            # A new scope must not leave rows from the old month/employee
            # actionable while the background query is pending or fails.
            self._rows = []
            self._render_tables()
        self._requested_context = request
        if any(table.state() == QAbstractItemView.State.EditingState for table in (self.table_ks, self.table_kadry)):
            self.refresh_background()
            return
        logic = self.logic

        def current():
            return not self.month_combo.isWholeYear() and request == (
                self._current_month(), self._current_employee_id(), self._current_status_filter(),
            )

        def loaded(rows):
            if not current():
                return
            if any(table.state() == QAbstractItemView.State.EditingState for table in (self.table_ks, self.table_kadry)):
                self.refresh_background()
                return
            self._rows = rows
            self._loaded_context = request
            self.activity_label.setToolTip('')
            self._render_tables()
            focus = self._company_focus
            self._company_focus = None
            if focus and focus[0] == request[0]:
                table = self.table_ks
                for index in range(table.model().rowCount()):
                    cell = table.model().index(index, 0)
                    if (cell.data(Qt.ItemDataRole.UserRole) or {}).get('id') == focus[1]:
                        table.selectRow(index)
                        table.scrollTo(cell)
                        table.setFocus()
                        break
                else:
                    if focus[2]:
                        self.activity_label.setText("Firmy nie ma już na liście oczekujących na dokumenty.")

        def failed(exc):
            if current():
                self._company_focus = None
                self.activity_label.setText('Nie udało się odświeżyć widoku miesięcznego.')
                self.activity_label.setToolTip(str(exc))

        self._monthly_reads.submit(
            lambda: resolve_report_company_names(logic.get_monthly_rows(*request), self.pracownik_id),
            loaded, failed, key=request,
        )

    def _render_tables(self):
        rows_prepared: List[Dict[str, Any]] = []
        for r in self._rows:
            rr = dict(r)
            sekundy_ks = rr.get("sekundy_ksiegowosc", 0)
            sekundy_kadry = rr.get("sekundy_kadry", 0)
            rr["czas_ks_str"] = self.logic.format_seconds(
                self.logic.get_timer_total_seconds(rr["id"], "ksiegowosc", sekundy_ks)
            )
            rr["czas_kadry_str"] = self.logic.format_seconds(
                self.logic.get_timer_total_seconds(rr["id"], "kadry", sekundy_kadry)
            )
            rr.setdefault("uop", 0)
            rr.setdefault("uz", 0)
            rr.setdefault("uod", 0)
            rows_prepared.append(rr)

        ks_rows = [self._mark_substitution(r, "ksiegowosc") for r in rows_prepared
                   if self._row_in_tab(r, "ksiegowa_id") and self._delivery_matches(r) and self._stage_matches(r, "etap")]
        kadry_rows = [self._mark_substitution(r, "kadry") for r in rows_prepared
                      if self._row_in_tab(r, "kadrowa_id") and self._delivery_matches(r) and self._stage_matches(r, "etap_kadry")]
        key = lambda index: (index.data(Qt.ItemDataRole.UserRole) or {}).get("id")
        with preserve_view_state(self.table_ks, key), preserve_view_state(self.table_kadry, key):
            self.model_ks.set_rows(ks_rows)
            self.model_kadry.set_rows(kadry_rows)
            self._resize_accounting_rows()
        total = sum(int(r.get("ilosc_dok") or 0) for r in ks_rows)
        self.activity_label.setText(f"Aktywność pracownika: {total}")
        self._show_company_count()

    def _show_company_count(self):
        model = self.model_kadry if self.tabs.currentIndex() == 1 else self.model_ks
        self.company_count_label.setText(f'Firmy: {model.rowCount()}')

    def _stage_matches(self, row: Dict[str, Any], stage_field: str) -> bool:
        choice = self.stage_combo.currentText()
        return choice == 'Wszystkie' or (row.get(stage_field) or 'Brak') == choice

    def _resize_accounting_rows(self):
        line_height = self.table_ks.fontMetrics().lineSpacing()
        for index in range(self.model_ks.rowCount()):
            row = self.model_ks.get_row(index)
            lines = max(1, len(row.get("invoice_payments", [])))
            self.table_ks.setRowHeight(index, max(32, lines * line_height + 8))

    def _delivery_matches(self, row: Dict[str, Any]) -> bool:
        choice = self.delivery_combo.currentText()
        if choice == "Dostarczone":
            return bool(row.get("dokumenty_dostarczone"))
        if choice == "Niedostarczone":
            return not row.get("dokumenty_dostarczone")
        return True

    _SUBSTITUTION_FIELDS = {
        "ksiegowa_id": ("zast_ks_id", "zast_ks_za", "ksiegowosc"),
        "kadrowa_id": ("zast_kadry_id", "zast_kadry_za", "kadry"),
    }

    def _row_in_tab(self, row: Dict[str, Any], role_field: str) -> bool:
        emp_id = self._current_employee_id()
        if not emp_id:
            return True
        substitute = row.get(self._SUBSTITUTION_FIELDS[role_field][0])
        if substitute:
            return substitute == emp_id
        return row.get(role_field) == emp_id

    def _mark_substitution(self, row: Dict[str, Any], role: str) -> Dict[str, Any]:
        field = "zast_ks" if role == "ksiegowosc" else "zast_kadry"
        if not row.get(f"{field}_id"):
            return row
        marked = dict(row)
        marked["zastepstwo"] = True
        marked["zastepstwo_za"] = row.get(f"{field}_za") or ""
        return marked

    def _update_running_timer(self):
        if self.logic.aktywna_firma_stoper_ks and self.logic.czas_start_ks:
            fid = self.logic.aktywna_firma_stoper_ks
            for row_idx in range(self.model_ks.rowCount()):
                row = self.model_ks.get_row(row_idx)
                if row and row.get("id") == fid:
                    delta = self.logic.get_timer_total_seconds(
                        fid, "ksiegowosc", row.get("sekundy_ksiegowosc", 0)
                    )
                    row["czas_ks_str"] = TimerUtils.format_seconds(delta)
                    idx = self.model_ks.index(row_idx, 6)
                    self.model_ks.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DisplayRole])
                    break

        if self.logic.aktywna_firma_stoper_kadry and self.logic.czas_start_kadry:
            fid = self.logic.aktywna_firma_stoper_kadry
            for row_idx in range(self.model_kadry.rowCount()):
                row = self.model_kadry.get_row(row_idx)
                if row and row.get("id") == fid:
                    delta = self.logic.get_timer_total_seconds(
                        fid, "kadry", row.get("sekundy_kadry", 0)
                    )
                    row["czas_kadry_str"] = TimerUtils.format_seconds(delta)
                    idx = self.model_kadry.index(row_idx, 6)
                    self.model_kadry.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DisplayRole])
                    break

    def handle_button_click(self, index: QModelIndex, role: str):
        row = index.model().get_row(index.row())
        if not row:
            return
        firma_id = row["id"]

        if role == "stoper_ks":
            self._on_toggle_stoper_ks(firma_id)
        elif role == "stoper_kadry":
            self._on_toggle_stoper_kadry(firma_id)
        elif role in ("extra_ks", "extra_kadry"):
            self._on_extra_service(firma_id)
        elif role in ("edit_ks", "edit_kadry"):
            self._on_edit_company(firma_id)
        elif role == "more_ks":
            self._on_more_menu(firma_id)

    def handle_notes_dblclick(self, index: QModelIndex):
        row = index.model().get_row(index.row())
        if not row:
            return
        firma_id = row["id"]
        self._open_notes(firma_id)

    def _open_notes(self, firma_id: int):
        dlg = NotesWindow(firma_id, self.pracownik_id, parent=self)
        dlg.exec()
        self._reload_rows()

    def _on_etap_changed(self, firma_id: int):
        self.logic.schedule_status_autosave(firma_id)

    def _on_docs_changed(self, firma_id: int):
        self.logic.schedule_status_autosave(firma_id)

    def _on_kadry_changed(self, firma_id: int):
        self.logic.schedule_status_autosave(firma_id)

    def _on_toggle_stoper_ks(self, firma_id: int):
        if self.logic.aktywna_firma_stoper_ks == firma_id:
            self.logic.toggle_stoper(
                firma_id,
                "ksiegowosc",
                None,
            )
        else:
            dlg = ActivitySelectionDialog(
                "ksiegowosc",
                firma_id,
                self.pracownik_id,
                self,
            )

            if dlg.exec() != QDialog.DialogCode.Accepted:
                return

            payload = dlg.get_payload()

            self.logic.toggle_stoper(
                firma_id,
                "ksiegowosc",
                payload,
            )

        self._reload_rows()
        self.table_ks.viewport().update()

    def _on_toggle_stoper_kadry(self, firma_id: int):
        if self.logic.aktywna_firma_stoper_kadry == firma_id:
            self.logic.toggle_stoper(
                firma_id,
                "kadry",
                None,
            )
        else:
            dlg = ActivitySelectionDialog(
                "kadry",
                firma_id,
                self.pracownik_id,
                self,
            )

            if dlg.exec() != QDialog.DialogCode.Accepted:
                return

            payload = dlg.get_payload()

            self.logic.toggle_stoper(
                firma_id,
                "kadry",
                payload,
            )

        self._reload_rows()
        self.table_kadry.viewport().update()

    def _on_extra_service(self, firma_id: int):
        try:
            dlg = InlineExtraServiceWindow(firma_id, self._current_month(), self.pracownik_id, parent=self)
        except Exception as exc:
            QMessageBox.warning(self, "Usługi dodatkowe", f"Nie udało się pobrać listy usług. {exc}")
            return
        dlg.exec()

    def _on_edit_company(self, firma_id: int):
        # zatrzymaj timer aby UI nie odświeżał się co sekundę
        if hasattr(self, "_timer"):
            self._timer.stop()

        try:
            self.logic.open_company_edit_window(firma_id)
        except PermissionError as exc:
            QMessageBox.warning(self, "Brak uprawnień", str(exc))

        # po zamknięciu okna edycji wznów timer
        if hasattr(self, "_timer"):
            self._timer.start(1000)

        self._reload_rows()

    def _on_more_menu(self, firma_id: int):
        menu = QMenu(self)

        from app.db.dao_companies import get_company
        firma = get_company(firma_id) or {}
        services_off = bool(firma.get("uslugi_zawieszone"))
        act_suspend = QAction("Wznów wykonywanie usług" if services_off else "Zawieś wykonywanie usług", self)
        act_archive = QAction("Przenieś do archiwum", self)
        act_activity = QAction("Czasomierz klienta…", self)

        menu.addAction(act_suspend)
        menu.addAction(act_archive)
        act_restore = QAction("Przywróć do aktywnych", self)
        menu.addAction(act_restore)
        act_restore.triggered.connect(lambda: self._on_restore_active(firma_id))
        menu.addSeparator()
        act_vat = QAction("Sprawdź status VAT", self)
        act_ceidg = QAction("Zawieszenie firmy", self)
        menu.addAction(act_vat)
        menu.addAction(act_ceidg)
        act_vat.triggered.connect(lambda: self._on_check_vat(firma_id))
        act_ceidg.triggered.connect(lambda: self._on_check_ceidg(firma_id))
        menu.addSeparator()
        act_substitute = QAction("Zastępstwa…", self)
        act_substitute.triggered.connect(lambda: self._on_set_substitution(firma_id))
        menu.addAction(act_substitute)
        menu.addSeparator()
        menu.addAction(act_activity)

        act_suspend.triggered.connect(lambda: self._on_toggle_services(firma_id, not services_off))
        act_archive.triggered.connect(lambda: self._on_move_archive(firma_id))
        act_activity.triggered.connect(lambda: self._on_show_activity(firma_id))

        menu.exec(QCursor.pos())

    def _on_set_substitution(self, firma_id: int):
        row = next((r for r in self._rows if r["id"] == firma_id), None)
        if row is None:
            return
        dlg = SubstitutionDialog(row, self.logic.get_employee_filter_list(), self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._reload_rows()

    def _on_check_vat(self, firma_id: int):
        try:
            res = self.logic.check_vat_status(firma_id)
        except PermissionError as exc:
            QMessageBox.warning(self, "Brak uprawnień", str(exc))
            return
        names = {"czynny": "czynny", "zwolniony": "nieaktywny", "nieznany": "nieznany status", None: "bez zmian"}
        text = f"VAT (Biała Lista): {names[res['vat']]}\nVAT UE (VIES): {names[res['vat_ue']]}"
        if res["errors"]:
            text += "\n\n" + "\n".join(res["errors"])
        QMessageBox.information(self, "Status VAT", text)
        self._reload_rows()

    def _on_check_ceidg(self, firma_id: int):
        try:
            res = self.logic.check_ceidg_suspension(firma_id)
        except PermissionError as exc:
            QMessageBox.warning(self, "Brak uprawnień", str(exc))
            return
        if res["error"]:
            QMessageBox.warning(self, "Zawieszenie firmy", res["error"])
            return
        text = "CEIDG: działalność " + res["state"] + "."
        if res["change"] == "suspended":
            text += "\nFirma przeniesiona do zawieszonych, pracownicy dostali powiadomienie."
        elif res["change"] == "resumed":
            text += "\nFirma przywrócona do aktywnych, pracownicy dostali powiadomienie."
        QMessageBox.information(self, "Zawieszenie firmy", text)
        self._reload_rows()

    def _on_toggle_services(self, firma_id: int, suspended: bool):
        try:
            self.logic.toggle_services_suspended(firma_id, suspended)
        except PermissionError as exc:
            QMessageBox.warning(self, "Brak uprawnień", str(exc))
            return
        QMessageBox.information(
            self,
            "Usługi",
            "Usługi zawieszone. Pracownicy dostali powiadomienie." if suspended
            else "Usługi wznowione. Pracownicy dostali powiadomienie.",
        )
        self._reload_rows()

    def _on_move_archive(self, firma_id: int):
        try:
            self.logic.move_company_to_archive(firma_id)
        except PermissionError as exc:
            QMessageBox.warning(self, "Brak uprawnień", str(exc))
            return
        QMessageBox.information(self, "Archiwum", "Firma przeniesiona do archiwum.")
        self._reload_rows()

    def _on_restore_active(self, firma_id: int):
        from app.db.dao_companies import set_company_status
        set_company_status(firma_id, "Aktywne")
        self._reload_rows()

    def _on_show_activity(self, firma_id: int):
        from app.monthly_view.timer_records_dialog import TimerRecordsDialog
        dlg = TimerRecordsDialog(firma_id, self.pracownik_id, parent=self)
        dlg.exec()
