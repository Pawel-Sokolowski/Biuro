"""Desktop shortcuts, privacy and refresh behavior without a network connection."""
from datetime import date
import os
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication
from app.dashboard.dashboard_ui import DashboardPage
from app.kalendarz.calendar_ui import CalendarPage

_app = QApplication.instance() or QApplication(["dashboard-navigation"])


def snapshot():
    return {
        "miesiac": "2026-03", "firmy_aktywne": 10, "maile_nieprzeczytane": 23,
        "dokumenty_dostarczone": 9, "dokumenty_brak": 1, "sekundy_miesiac": 1800,
        "etapy": {"Zatwierdzone": 2}, "zadania_zalegle": 1, "zadania_otwarte": 1,
        "zadania": [{"id": 8, "tytul": "Raport", "termin": "2025-01-03"}],
        "wydarzenia": [{"id": 5, "tytul": "Spotkanie", "start": "2026-04-04T10:00"}],
        "brak_dokumentow": [{"id": 21, "nazwa": "Alfa"}],
    }


class DashboardLinksTests(unittest.TestCase):
    def setUp(self):
        with patch("app.dashboard.dashboard_ui.is_administrator", return_value=False), \
                patch("app.dashboard.dashboard_ui.allowed_tabs", return_value=[]):
            self.page = DashboardPage(3, defer_load=True)
        self.addCleanup(self.page.close)
        self.page.set_available_tabs(["Klienci", "Zadania", "Kalendarz", "Widok miesięczny", "E-mail"])
        self.navigate = Mock()
        self.page.navigate.connect(self.navigate)
        self.submit = self.page._refresh_jobs.submit = Mock()
        self.page.show()
        _app.processEvents()

    def test_enter_opens_correct_record_and_empty_or_restricted_rows_are_inert(self):
        page = self.page
        page._render_data(snapshot())
        for view, tab, target in (
            (page.tasks, "Zadania", 8),
            (page.events, "Kalendarz", (5, "2026-04-04T10:00")),
            (page.missing, "Widok miesięczny", ("2026-03", 21)),
        ):
            view.setCurrentRow(0)
            QTest.keyClick(view, Qt.Key.Key_Return)
            self.navigate.assert_called_once_with(tab, target)
            self.navigate.reset_mock()
        page.set_available_tabs(["Zadania", "Sprawdzanie"])
        page.shortcuts["Klienci"].click()
        page.missing.itemActivated.emit(page.missing.item(0))
        page._render_data(dict(snapshot(), zadania=[]))
        page.tasks.itemActivated.emit(page.tasks.item(0))
        self.navigate.assert_not_called()
        page.shortcuts["Zadania"].click()
        self.navigate.assert_called_once_with("Zadania", None)

    def test_unchanged_lists_are_skipped_when_counters_change(self):
        page = self.page
        page._render_data(snapshot())
        page.tasks.setCurrentRow(0)
        with patch("app.dashboard.dashboard_ui.reconcile_list") as reconcile:
            page._render_data(dict(snapshot(), sekundy_miesiac=3600))
            reconcile.assert_not_called()
        self.assertIn("1 h", page.time_label.text())
        self.assertEqual(page.tasks.currentRow(), 0)

    def test_one_in_flight_read_preserves_the_visible_mail_count_and_last_good_data(self):
        page = self.page
        page.refresh_async()
        self.submit.assert_called_once()
        self.assertFalse(page.refresh_btn.isEnabled())
        page.set_unread_count(2)
        self.submit.call_args.args[1](snapshot())
        self.assertEqual(page.cards["maile_nieprzeczytane"].text(), "2")
        self.assertEqual((page.progress.value(), page.progress.maximum()), (9, 10))
        self.assertIn("marzec 2026", page.period.text())
        self.assertIn("Po terminie", page.overdue.text())
        page.refresh_btn.click()
        with self.assertLogs("app.dashboard.dashboard_ui", level="WARNING"):
            self.submit.call_args.args[2](OSError("offline"))
        self.assertTrue(page.refresh_btn.isEnabled())
        self.assertIn("Spróbuj ponownie", page.load_status.text())
        self.assertEqual(page.cards["firmy_aktywne"].text(), "10")
        self.assertEqual(page.missing.item(0).text(), "Alfa")
        page.refresh_btn.click()
        self.submit.call_args.args[1](dict(snapshot(), firmy_aktywne=0, dokumenty_dostarczone=0))
        self.assertNotIn("Spróbuj ponownie", page.load_status.text())
        self.assertEqual((page.progress.value(), page.progress.maximum()), (0, 1))


class CalendarShortcutTests(unittest.TestCase):
    def test_selects_after_snapshot_and_clears_previous_event_on_failure_or_filtered_result(self):
        self.enterContext(patch("app.remote.state.client", return_value=object()))
        with patch.object(QTimer, "singleShot"), patch.object(CalendarPage, "_rebuild"):
            page = CalendarPage(1)
        self.addCleanup(page.close)
        read = page._snapshot_reads.submit = Mock()
        event = {"id": 4, "tytul": "Spotkanie", "start": "2026-04-04T10:00",
                 "koniec": "2026-04-04T10:30", "caly_dzien": False}
        data = {"events": [event], "sources": [("Lokalne", "lokalne")]}
        page.show_event(event["id"], event["start"])
        self.assertIsNone(page._current_event())
        read.call_args.args[1](data)
        self.assertEqual(page.anchor, date(2026, 4, 4))
        self.assertEqual(page._current_event()["id"], 4)
        page.show_event(12, "2026-05-01T10:00")
        self.assertIsNone(page._current_event())
        with self.assertLogs("app.kalendarz.calendar_ui", level="WARNING"):
            read.call_args.args[2](OSError("offline"))
        self.assertIsNone(page._current_event())
        page.show_event(4, event["start"])
        page.search.setText("unrelated")
        read.call_args.args[1](data)
        self.assertIsNone(page._current_event())
        self.assertIn("Sprawdź filtry", page.status.text())
        page.search.clear()
        self.assertEqual(page.status.text(), "")
