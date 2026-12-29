"""Worker-to-inbox checks using synthetic ZUS reports and isolated PostgreSQL schemas."""
import os
from datetime import date, datetime, timedelta
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet

from tests.base import DbTestCase
from tests.test_ezla_report import certificate, report
from app.db.checking_storage import read_snapshot
from app.db.dao_companies import save_partner
from app.db.dao_conn import get_conn
from app.integrations.ezla.service import Download
from app.integrations.ezla.settings import save_settings
from app.integrations.ezla.sync import NOTIFICATION_SOURCE, run_sync
from app.notifications import NotificationCenter, list_user_notifications


DAY = date(2026, 12, 2)


def download(*rows, generated=DAY):
    xml = report(*rows).replace(b'2018-08-01', generated.isoformat().encode()).replace(b'2018-04', b'2026-11')
    return Download(generated.isoformat(), xml)


class EzlaNotificationTests(DbTestCase):
    def setUp(self):
        super().setUp()
        key = patch.dict(os.environ, {'BIO_ENCRYPTION_KEY': Fernet.generate_key().decode()})
        key.start()
        self.addCleanup(key.stop)
        self.payroll = self.make_employee()
        self.accountant = self.make_employee('accountant@example.org')
        self.firm = self.make_company('Pełna nazwa', nazwa_skrocona='Alfa', nip='1112223344',
                                      kadrowa_id=self.payroll, ksiegowa_id=self.accountant)
        save_settings({'enabled': True, 'login': 'service@example.test', 'companies': [self.firm]},
                      actor_id=1, password='synthetic', zip_password='synthetic')

    def sync(self, *reports):
        with patch('app.integrations.ezla.sync.fetch_reports', return_value=list(reports)):
            return run_sync(today=DAY)

    def inbox(self, employee, today=DAY):
        with patch('app.notifications.datetime') as clock:
            clock.now.return_value = datetime.combine(today, datetime.min.time(), ZoneInfo('Europe/Warsaw'))
            return [entry for entry in list_user_notifications(employee) if entry['kind'] == 'ezla']

    def test_only_current_active_payroll_assignee_with_checking_access_sees_the_notice(self):
        # A duplicate short name must not make the inbox disclose civil partners.
        self.make_company('Inna firma', nazwa_skrocona='Alfa')
        with get_conn() as conn:
            conn.execute("UPDATE firmy SET forma_dzialalnosci='s.c.' WHERE id=%s", (self.firm,))
        save_partner(self.firm, {'imie_pierwsze': 'Iga', 'nazwisko': 'Testowa'})
        self.sync(download(certificate()))
        expected = [{
            'kind': 'ezla', 'key': f'ezla:{self.firm}:2026-12-02', 'title': 'Ezla - Alfa - 02.12.2026',
            'target': {'kind': 'ezla', 'company_id': self.firm, 'month': '2026-11', 'company': 'Alfa'},
        }]
        with patch('app.integrations.ezla.sync.decrypt_password', side_effect=AssertionError('XML read')):
            self.assertEqual(self.inbox(self.payroll), expected)
            self.assertEqual(self.inbox(self.accountant), [])
            self.assertEqual(self.inbox(1), [])  # No administrator exception.
        with patch('app.notifications.allowed_tabs', return_value=['Widok miesięczny']):
            self.assertEqual(self.inbox(self.payroll), [])
        with get_conn() as conn:
            conn.execute('UPDATE firmy SET kadrowa_id=%s WHERE id=%s', (self.accountant, self.firm))
        self.assertEqual(self.inbox(self.payroll), [])
        self.assertEqual(self.inbox(self.accountant), expected)
        with get_conn() as conn:
            conn.execute('UPDATE pracownicy SET aktywny=0 WHERE id=%s', (self.accountant,))
        with patch('app.notifications.allowed_tabs', return_value=['Sprawdzanie']):
            self.assertEqual(self.inbox(self.accountant), [])

    def test_repeated_sync_and_multiple_reports_per_day_do_not_duplicate_or_erase_notices(self):
        original = download(certificate(), certificate(number='2'))
        self.sync(original, original, download(certificate(number='3')))
        self.sync(original)
        self.sync()
        self.assertEqual(len(self.inbox(self.payroll)), 1)
        self.sync(download(certificate(), generated=DAY - timedelta(days=1)))
        self.assertEqual([entry['title'] for entry in self.inbox(self.payroll)],
                         ['Ezla - Alfa - 02.12.2026', 'Ezla - Alfa - 01.12.2026'])
        with get_conn() as conn:
            self.assertEqual(read_snapshot(conn, NOTIFICATION_SOURCE, self.firm),
                             {'2026-12-02': '2026-11', '2026-12-01': '2026-11'})
        self.assertEqual(self.inbox(self.payroll, DAY + timedelta(days=31)), [])

    def test_empty_historical_and_rolled_back_reports_do_not_generate_alerts(self):
        self.sync(download(), download(certificate(), generated=DAY - timedelta(days=31)))
        self.assertEqual(self.inbox(self.payroll), [])
        failed = self.sync(download(certificate()), Download(DAY.isoformat(), b'<not-a-report/>'))
        self.assertEqual(failed['failed'], 1)
        self.assertEqual(self.inbox(self.payroll), [])
        self.sync(download(certificate()))
        self.assertEqual(len(self.inbox(self.payroll)), 1)


class EzlaMenuTests(TestCase):
    def test_long_name_preserves_the_date_and_failed_poll_removes_private_entries(self):
        navigate = Mock(return_value=True)
        settings = Mock()
        settings.value.return_value = []
        with (patch('app.notifications.QSettings', return_value=settings),
              patch.object(NotificationCenter, 'refresh')):
            center = NotificationCenter(7, navigate)
            center.timer.stop()
            self.addCleanup(center.close)
            name = '<Firma> & ' + 'A' * 120
            target = {'kind': 'ezla', 'company_id': 9, 'company': name, 'month': '2026-11'}
            entry = {'key': 'ezla:9:2026-12-02', 'kind': 'ezla', 'target': target,
                     'title': f'Ezla - {name} - 02.12.2026'}
            tasks = [{'key': f'task:{i}', 'kind': 'task', 'title': str(i)} for i in range(40)]
            center._loaded([*tasks, entry], '')
            action = center._more.actions()[0]
            self.assertTrue(action.text().endswith(' - 02.12.2026'))
            self.assertIn('&lt;Firma&gt;', action.toolTip())
            action.trigger()
            navigate.assert_called_once_with(target)
            settings.setValue.assert_called_once_with('users/7/notifications/seen', [entry['key']])
            center._loaded([], 'offline')
            self.assertEqual(center.entries, tasks)
