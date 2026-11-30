from datetime import datetime, timedelta
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo
from PyQt6.QtWidgets import QApplication
from app.admin.settings.worker_monitor import WorkerMonitor
from app.integrations.ezla.sync import wait_between
import threading

_app = QApplication.instance() or QApplication(['worker-monitor'])


class WorkerMonitorTests(TestCase):
    def test_worker_settings_opens_with_an_older_server_response(self):
        from app.admin.settings.worker_settings import WorkerSettings
        from app.services.worker_settings import DEFAULTS

        older_settings = {key: value for key, value in DEFAULTS.items() if not key.startswith('enova_weekly')}
        with patch('app.security.authorization.is_administrator', return_value=True), \
             patch('app.admin.settings.worker_settings.load_settings', return_value=older_settings):
            panel = WorkerSettings(1)
            try:
                panel.reload_saved()
                self.assertEqual(panel.enova_weekly.isChecked(), DEFAULTS['enova_weekly'])
                self.assertEqual(panel.enova_weekly_time.time().toString('HH:mm'), DEFAULTS['enova_weekly_time'])
            finally:
                panel.close()

    def test_panel_shows_status_log_progress_pause_and_company_error(self):
        now = datetime.now(ZoneInfo('Europe/Warsaw'))
        with patch('app.security.authorization.is_administrator', return_value=True):
            panel = WorkerMonitor(1)
        try:
            self.assertEqual([panel.tabs.tabText(i) for i in range(panel.tabs.count())], ['Status', 'e-ZLA', 'Import do Enovy', 'Odczyt z Enovy', 'Poczta', 'Faktury i przypomnienia', 'KSeF', 'Płatnik', 'Saldeo', 'Logi'])
            panel.render({'heartbeat': {'checked_at': now.isoformat(), 'enabled': True, 'jobs': {
                'ezla': {'state': 'running', 'started_at': now.isoformat()}},
                'instance':{'id':'active-worker','host':'ENOVA','pid':1234,'version':'1.4.5',
                            'executable':r'C:\Biuro\Biuro.exe','config_file':r'C:\Users\worker\Biuro\worker.env',
                            'started_at':now.isoformat()},'settings_checked_at':now.isoformat()},
                'events': [{'at': now.isoformat(), 'job': 'ezla', 'state': 'started'}],
                'progress': {'stage': 'Przerwa między firmami', 'company_id': 1, 'position': 1, 'total': 2,
                             'resume_at': (now + timedelta(seconds=30)).isoformat()},
                'ezla_enabled': True, 'ezla_companies': [1],
                'companies': [{'id': 1, 'nazwa': 'Firma Test', 'nip': '1112223344',
                               'sync': {'state': 'failed', 'error_code': '101'}}]})
            self.assertIn('Worker aktywny', panel.summary.text())
            self.assertIn('ENOVA, PID 1234, wersja 1.4.5',panel.instance_info.text())
            self.assertIn(r'C:\Biuro\Biuro.exe',panel.instance_info.text())
            self.assertIn('Przerwa między firmami', panel.progress.text())
            self.assertIn('Firma Test', panel.progress.text())
            self.assertIn('wznowienie za', panel.progress.text())
            self.assertEqual(panel.logs.rowCount(), 1)
            self.assertEqual(panel.ezla.item(0, 3).text(), 'Błąd')
            self.assertIn('login', panel.ezla.item(0, 7).text())
            self.assertFalse(panel.timer.isActive())  # A hidden panel does not poll.
        finally:
            panel.close()

    def test_live_log_resolves_company_filters_and_follows_new_progress(self):
        now = datetime.now(ZoneInfo('Europe/Warsaw')).isoformat()
        with patch('app.security.authorization.is_administrator', return_value=True):
            panel = WorkerMonitor(1)
        try:
            data = {'heartbeat': {'checked_at': now, 'enabled': True}, 'progress': {},
                    'ezla_enabled': True, 'ezla_companies': [7],
                    'companies': [{'id': 7, 'nazwa': 'Firma X', 'nip': '', 'sync': {}}],
                    'events': [{'at': now, 'job': 'ezla', 'stage': 'downloading', 'company_id': 7},
                               {'at': now, 'job': 'enova', 'stage': 'reading', 'company_id': 7}]}
            panel.render(data)
            self.assertEqual(panel.logs.rowCount(), 2)
            self.assertEqual(panel.logs.item(0, 2).text(), 'Firma X')
            self.assertEqual(panel.logs.item(0, 3).text(), 'Pobieranie e-ZLA')
            panel.log_filter.setCurrentIndex(panel.log_filter.findData('ezla'))
            self.assertEqual(panel.logs.rowCount(), 1)
            data['events'].append({'at': now, 'job': 'ezla', 'stage': 'downloaded', 'company_id': 7, 'count': 0})
            panel.render(data)
            self.assertEqual(panel.logs.rowCount(), 2)
            self.assertIn('Pobrano e-ZLA', panel.logs.item(1, 3).text())
            self.assertIn('0', panel.logs.item(1, 3).text())
            self.assertEqual(panel.timer.interval(), 2000)
            self.assertTrue(panel.follow_logs.isChecked())
            from app.admin.settings.worker_monitor import state_label
            self.assertEqual(state_label({'state': 'skipped', 'result': {'mode': 'disabled'}}), 'Wyłączono w ustawieniach usługi')
        finally:
            panel.close()

    def test_stale_heartbeat_is_not_reported_as_a_running_worker(self):
        with patch('app.security.authorization.is_administrator', return_value=True):
            panel = WorkerMonitor(1)
        try:
            panel.render({'heartbeat': {'checked_at': '2000-01-01T00:00:00+01:00', 'enabled': True},
                          'events': [], 'progress': {}, 'ezla_enabled': False, 'ezla_companies': [], 'companies': []})
            self.assertIn('Brak aktualnego sygnału', panel.summary.text())
            self.assertIn('ostatni zapisany stan', panel.progress.text())
        finally:
            panel.close()

    def test_corrupt_snapshot_values_do_not_blank_the_panel(self):
        from app.services.worker_monitor import _setting
        self.assertEqual(_setting('{broken', {}), {})
        self.assertEqual(_setting('', []), [])
        self.assertEqual(_setting('{"unexpected": true}', []), [])
        self.assertEqual(_setting('[{}, "bad"]', []), [])

    def test_full_status_refresh_shows_every_worker_job_and_safe_result_counts(self):
        from app.admin.settings.worker_monitor import JOB_LABELS
        now = datetime.now(ZoneInfo('Europe/Warsaw')).isoformat()
        with patch('app.security.authorization.is_administrator', return_value=True):
            panel = WorkerMonitor(1)
        try:
            panel.render({'heartbeat': {'checked_at': now, 'enabled': True, 'jobs': {
                'mail': {'state': 'ok', 'result': {'accounts': 2, 'sent': 3}},
            }}, 'events': [], 'progress': {}, 'ezla_enabled': True, 'ezla_companies': [], 'companies': []})
            self.assertEqual(panel.jobs.rowCount(), len(JOB_LABELS))
            names = [panel.jobs.item(row, 0).text() for row in range(panel.jobs.rowCount())]
            mail_row = names.index('Poczta')
            self.assertEqual(panel.jobs.item(mail_row, 2).text(), 'konta: 2; wysłano: 3')
            platnik_row = names.index('Płatnik GUI — sprawdzanie wysyłki')
            self.assertEqual(panel.jobs.item(platnik_row, 1).text(), 'Brak raportu z workera')
            self.assertIn('nie uruchamia ich ponownie', panel.refresh_button.toolTip())
        finally:
            panel.close()

    def test_leftover_ezla_progress_is_reported_as_stale(self):
        now = datetime.now(ZoneInfo('Europe/Warsaw')).isoformat()
        with patch('app.security.authorization.is_administrator', return_value=True):
            panel = WorkerMonitor(1)
        try:
            panel.render({'heartbeat': {'checked_at': now, 'enabled': True,
                                        'jobs': {'ezla': {'state': 'skipped'}}},
                          'events': [], 'progress': {'stage': 'Przerwa między firmami', 'stale': True},
                          'ezla_enabled': True, 'ezla_companies': [], 'companies': []})
            self.assertIn('zapis sprzed przerwanego przebiegu', panel.progress.text())
        finally:
            panel.close()

    def test_monitor_requires_admin_and_shutdown_interrupts_a_pause(self):
        with patch('app.security.authorization.is_administrator', return_value=False), self.assertRaises(PermissionError):
            WorkerMonitor(1)
        stop = threading.Event()
        stop.set()
        self.assertTrue(wait_between(600, stop))
