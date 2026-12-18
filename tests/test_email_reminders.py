from copy import deepcopy
from datetime import date, datetime, timedelta
from threading import Event
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app.services.email_reminders import DEFAULTS, polish_holiday, scheduled_slot, run_reminders, save_settings
from app.db.dao_app_settings import set_setting
from app.db.dao_conn import get_conn
from app.email.signature import set_default_sender_id
from tests.base import DbTestCase


def at(day, hour=9):
    return datetime.fromisoformat(f'{day}T{hour:02d}:00:00').replace(tzinfo=ZoneInfo('Europe/Warsaw'))


class ReminderScheduleTests(TestCase):
    def setUp(self):
        self.rule = deepcopy(DEFAULTS['payments'])

    def test_due_date_followups_and_repeat(self):
        due = date(2026, 11, 9)
        for today, expected in [('2026-11-09', '2026-11-09'), ('2026-11-10', '2026-11-09'),
                                ('2026-11-12', '2026-11-12'), ('2026-11-16', '2026-11-16')]:
            self.assertEqual(scheduled_slot(due, self.rule, at(today)).isoformat(), expected)
        self.assertIsNone(scheduled_slot(due, self.rule, at('2026-11-09', 8)))

    def test_holidays_and_weekends_never_send_even_for_old_slots(self):
        due = date(2026, 11, 9)
        for today in ('2026-11-11', '2026-11-14', '2026-11-15'):
            self.assertIsNone(scheduled_slot(due, self.rule, at(today)))
        self.assertIsNone(scheduled_slot(due, self.rule, at('2026-11-16', 8)))
        self.rule['holidays'] = True
        self.assertEqual(scheduled_slot(due, self.rule, at('2026-11-11')), date(2026, 11, 11))

    def test_shift_merges_slots_and_catches_up_once(self):
        self.rule.update(offsets=[0, 1], repeat=0)
        due = date(2026, 11, 14)
        self.assertEqual(scheduled_slot(due, self.rule, at('2026-11-16')), date(2026, 11, 16))
        self.assertEqual(scheduled_slot(due, self.rule, at('2026-11-20')), date(2026, 11, 16))

    def test_polish_movable_holidays_and_christmas_eve(self):
        for day in ('2026-04-05', '2026-04-06', '2026-05-24', '2026-06-04', '2026-12-24'):
            self.assertTrue(polish_holiday(date.fromisoformat(day)), day)
        self.assertFalse(polish_holiday(date(2024, 12, 24)))
        self.assertFalse(polish_holiday(date(2026, 11, 9)))


class ReminderDeliveryTests(DbTestCase):
    def setUp(self):
        super().setUp()
        self.settings = deepcopy(DEFAULTS)
        self.enterContext(patch('app.services.email_reminders.payment_data_ready_on', return_value=True))
        self.company = self.make_company(adres_email='company@example.com', email_faktury='billing@example.com', ksiegowa_id=1)
        self.sender_patch = patch('app.email.email_actions.send_email_smtp_outcome', return_value=('sent', 'OK'))
        self.sender = self.sender_patch.start()
        self.addCleanup(self.sender_patch.stop)
        with get_conn() as conn:
            conn.execute("INSERT INTO konta_email (id, email, aktywne, systemowe) "
                         "VALUES (999, 'office@example.com', 1, 0), (998, 'system@example.com', 1, 1)")
        set_default_sender_id(999)
        set_setting('password_reset_account_id', '998')

    def enable(self, kind):
        self.settings[kind]['enabled'] = True
        save_settings(self.settings)

    def invoice(self, **overrides):
        values = {'firma_id': self.company, 'reczna': 1, 'miesiac': '2026-10', 'kwota_netto': 100,
                  'kwota_brutto': 123, 'pozycje_json': '[]', 'status': 'wystawiona', 'numer': 'FV/test',
                  'termin_platnosci': '2026-11-08'}
        values.update(overrides)
        with get_conn() as conn:
            keys = ','.join(values)
            placeholders = ','.join(['%s'] * len(values))
            return conn.execute(f'INSERT INTO faktury ({keys}) VALUES ({placeholders}) RETURNING id', tuple(values.values())).fetchone()[0]

    def test_documents_missing_status_are_reminded_once_and_complete_stops_followups(self):
        self.enable('documents')
        self.assertEqual(run_reminders(at('2026-11-12')), 1)
        self.assertEqual(run_reminders(at('2026-11-12', 10)), 0)
        with get_conn() as conn:
            conn.execute('INSERT INTO statusy_miesieczne (firma_id, miesiac, dokumenty_dostarczone) VALUES (%s, %s, 1)', (self.company, '2026-10'))
        self.assertEqual(run_reminders(at('2026-11-16')), 0)
        self.assertEqual(self.sender.call_count, 1)
        self.assertEqual(self.sender.call_args.args[0], 999)

    def test_document_reminder_uses_service_dates_in_the_accounting_month(self):
        self.enable('documents')
        with get_conn() as conn:
            conn.execute("UPDATE firmy SET data_zakonczenia_obslugi = '2026-10-15' WHERE id = %s", (self.company,))
        self.make_company("Zakończona wcześniej", ksiegowa_id=1, adres_email='outside@example.com',
                          data_zakonczenia_obslugi='2026-09-30')
        self.make_company("Rozpoczęta później", ksiegowa_id=1, adres_email='future@example.com',
                          data_rozpoczecia_obslugi='2026-11-01')
        self.assertEqual(run_reminders(at('2026-11-12')), 1)
        self.assertIn('company@example.com', str(self.sender.call_args))

    def test_missing_or_unusable_main_account_does_not_send_from_system_mailbox(self):
        self.enable('documents')
        for account_id in (None, 998):
            set_default_sender_id(account_id)
            self.assertEqual(run_reminders(at('2026-11-12')), 0)
        self.sender.assert_not_called()
        set_default_sender_id(999)
        self.assertEqual(run_reminders(at('2026-11-12')), 1)
        self.assertEqual(self.sender.call_args.args[0], 999)

    def test_failed_smtp_is_reported_and_the_same_reminder_is_not_retried(self):
        from app.services.email_reminders import run_reminder_batch

        self.enable('documents')
        self.sender.return_value = 'uncertain', 'SMTP niedostępny'
        outcome = run_reminder_batch(at('2026-11-12'))
        self.assertEqual(outcome, {'sent': 0, 'failed': 1, 'mode': 'failed'})
        self.assertEqual(run_reminders(at('2026-11-12', 10)), 0)
        self.sender.assert_called_once()

    def test_confirmed_smtp_authentication_failure_can_retry_after_recovery(self):
        from app.services.email_reminders import run_reminder_batch

        self.enable('documents')
        self.sender.side_effect = [('failed_before_send', 'Authentication failed'), ('sent', 'OK')]
        self.assertEqual(run_reminder_batch(at('2026-11-12'))['failed'], 1)
        with get_conn() as conn:
            row = conn.execute('SELECT status, retryable FROM email_reminder_log').fetchone()
            self.assertEqual(tuple(row), ('failed', True))
        self.assertEqual(run_reminder_batch(at('2026-11-12', 10))['sent'], 1)
        self.assertEqual(run_reminder_batch(at('2026-11-12', 11))['sent'], 0)
        self.assertEqual(self.sender.call_count, 2)
        with get_conn() as conn:
            rows = conn.execute('SELECT status, retryable FROM email_reminder_log').fetchall()
            self.assertEqual([tuple(row) for row in rows], [('sent', False)])

    def test_payment_uses_remaining_amount_and_stops_after_settlement(self):
        invoice = self.invoice()
        with get_conn() as conn:
            conn.execute("INSERT INTO faktury_platnosci (faktura_id, kwota, data_zaplaty, sposob) VALUES (%s, 23, '2026-11-08', 'gotowka')", (invoice,))
        self.enable('payments')
        self.assertEqual(run_reminders(at('2026-11-09')), 1)
        self.assertIn('100.00 PLN', self.sender.call_args.args[3])
        self.assertEqual(run_reminders(at('2026-11-09', 10)), 0)
        with get_conn() as conn:
            conn.execute("INSERT INTO faktury_platnosci (faktura_id, kwota, data_zaplaty, sposob) VALUES (%s, 100, '2026-11-10', 'gotowka')", (invoice,))
        self.assertEqual(run_reminders(at('2026-11-12')), 0)

    def test_only_statement_covering_yesterday_allows_payment_reminders(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from app.db.dao_payments import PaymentError, payment_data_ready_on, import_mt940_file

        today = datetime.now(ZoneInfo('Europe/Warsaw')).date()
        yesterday = today - timedelta(days=1)
        self.invoice(termin_platnosci=yesterday.isoformat())
        self.settings['payments'].update(time='00:00', weekdays=list(range(7)), holidays=True, offsets=[0, 1])
        self.enable('payments')
        now = at(today.isoformat(), 12)
        with patch('app.services.email_reminders.payment_data_ready_on', wraps=payment_data_ready_on):
            self.assertEqual(run_reminders(now), 0)
            self.sender.assert_not_called()
            with TemporaryDirectory() as folder:
                statement = Path(folder) / 'wyciag.sta'
                statement.write_text('Nieprawidłowy plik', encoding='utf-8')
                with self.assertRaises(PaymentError):
                    import_mt940_file(statement, 1)
                self.assertEqual(run_reminders(now), 0)

                empty_statement = (':20:STATEMENT1\n:25:PL44105000997603123456789123\n:28C:1/1\n'
                                   ':60F:C{day}PLN100,00\n:62F:C{day}PLN100,00\n')
                older = (yesterday - timedelta(days=1)).strftime('%y%m%d')
                statement.write_text(empty_statement.format(day=older), encoding='ascii')
                self.assertEqual(import_mt940_file(statement, 1)['new'], 0)
                self.assertEqual(run_reminders(now), 0)

                statement.write_text(empty_statement.format(day=yesterday.strftime('%y%m%d')), encoding='ascii')
                self.assertEqual(import_mt940_file(statement, 1)['new'], 0)
            self.assertEqual(run_reminders(now), 1)
            self.assertEqual(run_reminders(now + timedelta(days=1)), 0)
        self.sender.assert_called_once()

    def test_statement_with_yesterday_booking_and_today_closing_allows_reminders(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from app.db.dao_payments import import_mt940_file, payment_data_ready_on

        today = datetime.now(ZoneInfo('Europe/Warsaw')).date()
        yesterday = today - timedelta(days=1)
        with TemporaryDirectory() as folder:
            statement = Path(folder) / 'wyciag.sta'
            statement.write_text(
                ':20:STATEMENT1\n:25:PL44105000997603123456789123\n:28C:1/1\n'
                f':60F:C{yesterday:%y%m%d}PLN0,00\n'
                f':61:{yesterday:%y%m%d%m%d}C100,00NTRFREF\n:86:Przelew\n'
                f':62F:C{today:%y%m%d}PLN100,00\n',
                encoding='ascii',
            )
            self.assertEqual(import_mt940_file(statement, 1)['new'], 1)
        with get_conn() as conn:
            self.assertTrue(payment_data_ready_on(conn, today))

    def test_manual_bank_receipt_for_yesterday_allows_only_overdue_unpaid_invoices(self):
        from app.db.dao_payments import payment_data_ready_on, record_cash_payment, record_manual_payment

        today = datetime.now(ZoneInfo('Europe/Warsaw')).date()
        yesterday = today - timedelta(days=1)
        now = at(today.isoformat(), 12)
        paid = self.invoice(termin_platnosci=yesterday.isoformat(), numer='FV/paid', eksportowana=1)
        unpaid = self.invoice(termin_platnosci=yesterday.isoformat(), numer='FV/open', eksportowana=1)
        self.invoice(termin_platnosci=today.isoformat(), numer='FV/today')
        self.invoice(termin_platnosci=(today + timedelta(days=1)).isoformat(), numer='FV/tomorrow')
        self.settings['payments'].update(time='00:00', weekdays=list(range(7)), holidays=True, offsets=[0, 1])
        self.enable('payments')
        record_cash_payment(unpaid, yesterday.isoformat(), '23', 1)
        record_manual_payment(paid, (yesterday - timedelta(days=1)).isoformat(), '10', 1)
        with patch('app.services.email_reminders.payment_data_ready_on', wraps=payment_data_ready_on):
            self.assertEqual(run_reminders(now), 0)
            record_manual_payment(paid, yesterday.isoformat(), '113', 1)
            with get_conn() as conn:
                conn.execute("""
                    UPDATE faktury_platnosci SET created_at = %s::timestamp
                    WHERE faktura_id = %s AND data_zaplaty = %s
                """, (at(today.isoformat(), 0) - timedelta(seconds=1), paid, yesterday))
            self.assertEqual(run_reminders(now), 0)
            self.sender.assert_not_called()

            with get_conn() as conn:
                conn.execute("""
                    UPDATE faktury_platnosci SET created_at = %s::timestamp
                    WHERE faktura_id = %s AND data_zaplaty = %s
                """, (at(today.isoformat(), 0), paid, yesterday))
            self.assertEqual(run_reminders(now), 1)
            self.assertEqual(run_reminders(now + timedelta(days=1)), 0)
        self.sender.assert_called_once()
        self.assertIn('FV/open', self.sender.call_args.args[2])
        self.assertIn('100.00 PLN', self.sender.call_args.args[3])

    def test_due_date_extended_during_reservation_prevents_payment_reminder(self):
        from app.services.manual_reminders import lock_day

        invoice_id = self.invoice()
        self.enable('payments')

        def lock_and_extend(conn, kind, target, today):
            lock_day(conn, kind, target, today)
            with get_conn() as update:
                update.execute('UPDATE faktury SET termin_platnosci = %s WHERE id = %s',
                               (today.isoformat(), invoice_id))

        with patch('app.services.manual_reminders.lock_day', side_effect=lock_and_extend):
            self.assertEqual(run_reminders(at('2026-11-09')), 0)
        self.sender.assert_not_called()
        with get_conn() as conn:
            self.assertIsNone(conn.execute('SELECT id FROM email_reminder_log').fetchone())

    def test_removing_payment_readiness_before_smtp_releases_claim(self):
        self.invoice()
        self.enable('payments')
        with patch('app.services.email_reminders.payment_data_ready_on', side_effect=[True, False]):
            self.assertEqual(run_reminders(at('2026-11-09')), 0)
        self.sender.assert_not_called()
        with get_conn() as conn:
            self.assertIsNone(conn.execute('SELECT id FROM email_reminder_log').fetchone())

    def test_issued_final_invoice_uses_source_payment_for_automatic_reminders(self):
        source = self.invoice(rodzaj='zaliczkowa', numer='FZ/test')
        final = self.invoice(dokument_zrodlowy_id=source)
        with get_conn() as conn:
            conn.execute("INSERT INTO faktury_platnosci (faktura_id, kwota, data_zaplaty, sposob) "
                         "VALUES (%s, 123, '2026-11-08', 'gotowka')", (source,))
        self.enable('payments')
        self.assertEqual(run_reminders(at('2026-11-09')), 0)
        self.sender.assert_not_called()
        with get_conn() as conn:
            conn.execute("UPDATE faktury_platnosci SET kwota = 100 WHERE faktura_id = %s", (source,))
        self.assertEqual(run_reminders(at('2026-11-12')), 1)
        self.assertIn('23.00 PLN', self.sender.call_args.args[3])
        with get_conn() as conn:
            self.assertEqual(conn.execute("SELECT target FROM email_reminder_log").fetchone()[0], str(final))

    def test_ksef_paid_invoice_is_excluded_from_all_payment_reminders(self):
        from unittest.mock import Mock

        from app.invoices import ksef_sync
        from app.services.manual_reminders import prepare
        from tests.test_ksef import FA3_XML

        with get_conn() as conn:
            conn.execute("UPDATE firmy SET nip='5252525252' WHERE id=%s", (self.company,))
        xml = (FA3_XML.replace('<TerminPlatnosci>',
                               '<Platnosc><Zaplacono>1</Zaplacono><DataZaplaty>2026-10-15</DataZaplaty><TerminPlatnosci>')
               .replace('</TerminPlatnosci>', '</TerminPlatnosci></Platnosc>'))
        number = '1234567890-20261015-AAAAAA-BB'
        client = Mock()
        client.query_invoices.return_value = [{'ksefNumber': number, 'invoiceNumber': '7/10/2026'}]
        client.download_invoice_bytes.return_value = xml.encode()
        self.assertEqual(ksef_sync.sync_month('2026-10', client=client)['utworzone'], [number])
        with get_conn() as conn:
            invoice_id, = conn.execute('SELECT id FROM faktury WHERE ksef_numer = %s', (number,)).fetchone()
            conn.execute('UPDATE faktury SET ksef_paid_in_full = NULL WHERE id = %s', (invoice_id,))
        self.assertEqual(ksef_sync.sync_month('2026-10', client=client)['zaktualizowane'], [number])
        self.enable('payments')
        self.assertEqual(run_reminders(at('2026-10-29')), 0)
        self.sender.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'kwotą do zapłaty'):
            prepare('payments', invoice_id, 1)

    def test_before_send_window_and_after_claim_skip_detailed_reads(self):
        self.invoice()
        self.enable('documents')
        self.enable('payments')
        with patch('app.services.email_reminders.get_conn') as connect:
            self.assertEqual(run_reminders(at('2026-11-12', 8)), 0)
            self.assertEqual(run_reminders(at('2026-11-14', 10)), 0)
            connect.assert_not_called()
        self.assertEqual(run_reminders(at('2026-11-12')), 2)
        with patch('app.services.email_reminders._candidates') as check:
            self.assertEqual(run_reminders(at('2026-11-12', 10)), 0)
            check.assert_not_called()
        self.assertEqual(self.sender.call_count, 2)

    def test_completion_and_payment_during_reservation_prevent_smtp(self):
        from app.services.manual_reminders import lock_day

        invoice = self.invoice()
        self.enable('documents')
        self.enable('payments')

        def lock_and_refresh(conn, kind, target, today):
            lock_day(conn, kind, target, today)
            with get_conn() as update:
                if kind == 'documents':
                    update.execute("""
                        INSERT INTO statusy_miesieczne(firma_id, miesiac, dokumenty_dostarczone)
                        VALUES (%s, '2026-10', 1)
                    """, (self.company,))
                else:
                    update.execute("""
                        INSERT INTO faktury_platnosci(faktura_id, kwota, data_zaplaty, sposob)
                        VALUES (%s, 123, '2026-11-12', 'bank')
                    """, (invoice,))

        with patch('app.services.manual_reminders.lock_day', side_effect=lock_and_refresh):
            self.assertEqual(run_reminders(at('2026-11-12')), 0)
        self.sender.assert_not_called()
        with get_conn() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM email_reminder_log').fetchone()[0], 0)

    def test_candidate_preview_is_read_only_and_independent_of_send_window(self):
        from app.remote.screen_data import reminder_preview_jobs

        invoice_id = self.invoice()
        jobs = reminder_preview_jobs(self.settings, 1)
        self.assertEqual([row['target'] for row in jobs['payments']], [str(invoice_id)])
        self.assertEqual(len(jobs['documents']), 1)
        self.sender.assert_not_called()

    def test_batch_stops_at_midnight_and_catches_up_on_next_allowed_day(self):
        self.invoice(termin_platnosci='2026-11-19', numer='FV/1')
        self.invoice(termin_platnosci='2026-11-19', numer='FV/2')
        self.settings['payments'].update(time='23:59', offsets=[0], repeat=0)
        self.enable('payments')
        friday = at('2026-11-20', 23).replace(minute=59)
        saturday = at('2026-11-21', 0).replace(minute=1)
        with patch('app.services.email_reminders.datetime', wraps=datetime) as clock:
            clock.now.return_value = friday

            def send(*args, **kwargs):
                clock.now.return_value = saturday
                return 'sent', 'OK'

            self.sender.side_effect = send
            self.assertEqual(run_reminders(), 1)
        self.assertEqual(self.sender.call_count, 1)
        self.sender.side_effect = None
        monday = at('2026-11-23', 23).replace(minute=59)
        self.assertEqual(run_reminders(monday), 1)
        self.assertEqual(run_reminders(monday), 0)
        self.assertEqual(self.sender.call_count, 2)

    def test_batch_checks_the_day_after_the_final_eligibility_read(self):
        from app.services.email_reminders import _candidates

        self.invoice(termin_platnosci='2026-11-19')
        self.settings['payments'].update(time='23:59', offsets=[0], repeat=0)
        self.enable('payments')
        friday = at('2026-11-20', 23).replace(minute=59)
        saturday = at('2026-11-21', 0)

        with patch('app.services.email_reminders.datetime', wraps=datetime) as clock:
            clock.now.return_value = friday

            def recheck(*args):
                candidate = next(_candidates(*args))
                if candidates.call_count == 2:
                    clock.now.return_value = saturday
                return iter([candidate])

            with patch('app.services.email_reminders._candidates', side_effect=recheck) as candidates:
                self.assertEqual(run_reminders(), 0)
                self.assertEqual(candidates.call_count, 2)

        self.sender.assert_not_called()
        self.assertEqual(run_reminders(at('2026-11-23', 23).replace(minute=59)), 1)

    def test_worker_resumes_after_stopping_between_deliveries(self):
        from app.worker import run_job

        self.invoice(numer='FV/1')
        self.invoice(numer='FV/2')
        self.enable('payments')
        stop = Event()

        def send(*args, **kwargs):
            stop.set()
            return 'sent', 'OK'

        self.sender.side_effect = send
        clock = at('2026-11-09')
        with patch('app.services.email_reminders.datetime', wraps=datetime) as current:
            current.now.return_value = clock
            self.assertEqual(run_job('reminders', stop), {'sent': 1, 'failed': 0, 'mode': 'cancelled'})
            stop.clear()
            self.assertEqual(run_job('reminders', stop), {'sent': 1, 'failed': 0, 'mode': 'cancelled'})
            stop.clear()
            self.assertEqual(run_job('reminders', stop), {'sent': 0, 'failed': 0, 'mode': 'completed'})
        self.assertEqual(self.sender.call_count, 2)
        self.assertNotEqual(self.sender.call_args_list[0].args[2], self.sender.call_args_list[1].args[2])

    def test_drafts_cancelled_proformas_credits_and_invalid_due_dates_are_skipped(self):
        self.invoice(status='robocza')
        self.invoice(cancelled_at=at('2026-11-08'))
        self.invoice(rodzaj='proforma')
        self.invoice(rodzaj='korekta', kwota_brutto=-20)
        self.invoice(termin_platnosci='bad date')
        self.enable('payments')
        self.assertEqual(run_reminders(at('2026-11-09')), 0)
        self.sender.assert_not_called()

    def test_failure_is_recorded_and_not_retried_for_same_slot(self):
        self.invoice()
        self.enable('payments')
        self.sender.return_value = 'uncertain', 'SMTP timeout'
        self.assertEqual(run_reminders(at('2026-11-09')), 0)
        self.assertEqual(run_reminders(at('2026-11-09', 10)), 0)
        self.assertEqual(self.sender.call_count, 1)
        with get_conn() as conn:
            row = conn.execute('SELECT status, error FROM email_reminder_log').fetchone()
        self.assertEqual(tuple(row), ('failed', 'SMTP timeout'))

    def test_disabled_defaults_do_not_send(self):
        self.invoice()
        self.assertEqual(run_reminders(at('2026-11-09')), 0)
        self.sender.assert_not_called()

    def test_worker_documents_send_one_blind_copy_to_all_saved_contacts(self):
        from app.db.dao_companies import save_contact
        save_contact(self.company,{'email':'current@example.com'})
        save_contact(self.company,{'email':'other@example.com'})
        self.enable('documents')
        self.assertEqual(run_reminders(at('2026-11-12')),1)
        self.assertEqual(self.sender.call_args.args[1], [])
        self.assertEqual(self.sender.call_args.kwargs['bcc'], ['current@example.com', 'other@example.com'])
        self.sender.assert_called_once()

    def test_worker_applies_each_company_deadline_to_eligibility_and_message(self):
        self.make_company('Termin 15', adres_email='later@example.com',
                          ksiegowa_id=1, dzien_dostarczania_dokumentow=15)
        self.settings['documents'].update(repeat=0, day=10)
        self.enable('documents')
        self.assertEqual(run_reminders(at('2026-11-09')), 1)
        self.assertEqual(self.sender.call_args.kwargs['bcc'], ['company@example.com'])
        self.assertIn('2026-11-07', self.sender.call_args.args[3])
        self.assertEqual(run_reminders(at('2026-11-13')), 0)
        self.assertEqual(run_reminders(at('2026-11-16')), 1)
        self.assertEqual(self.sender.call_args.kwargs['bcc'], ['later@example.com'])
        self.assertIn('2026-11-15', self.sender.call_args.args[3])

    def test_unpaid_invoice_followups_use_selected_template(self):
        self.invoice()
        self.settings['templates'].append({'name': 'Custom', 'subject': 'Prosimy o płatność {numer}', 'body': '{firma} — {pozostalo}'})
        self.settings['payments']['template'] = 'Custom'
        self.enable('payments')
        for day in ('2026-11-09', '2026-11-12', '2026-11-16'):
            self.assertEqual(run_reminders(at(day)), 1)
            self.assertEqual(run_reminders(at(day, 10)), 0)
        self.assertEqual(self.sender.call_count, 3)
        self.assertEqual(self.sender.call_args.args[2], 'Prosimy o płatność FV/test')

    def test_settings_editor_saves_template_and_schedule(self):
        from app.admin.settings.reminder_settings import ReminderSettings
        from app.services.email_reminders import load_settings
        page = ReminderSettings()
        self.addCleanup(page.close)
        rule = page.rules['payments']
        rule.offsets.setText('0, 3')
        rule.repeat.setValue(7)
        page.templates.widget(1).subject.setText('Zapłata za {numer}')
        with patch('app.admin.settings.reminder_settings.QMessageBox.information'):
            page._save()
        saved = load_settings()
        self.assertEqual(saved['payments']['offsets'], [0, 3])
        self.assertEqual(saved['payments']['repeat'], 7)
        self.assertEqual(saved['templates'][1]['subject'], 'Zapłata za {numer}')

    def test_invalid_template_or_empty_weekdays_cannot_be_saved(self):
        self.settings['templates'][0]['body'] = '{unsupported}'
        with self.assertRaises(ValueError):
            save_settings(self.settings)
        self.settings = deepcopy(DEFAULTS)
        self.settings['payments']['weekdays'] = []
        with self.assertRaises(ValueError):
            save_settings(self.settings)

    def test_concurrent_workstations_claim_only_one_delivery(self):
        from concurrent.futures import ThreadPoolExecutor
        from app.config import schema_context
        self.invoice()
        self.enable('payments')
        started, release = Event(), Event()
        def send(*args, **kwargs):
            started.set()
            self.assertTrue(release.wait(5))
            return 'sent', 'OK'
        def run():
            with schema_context(self.schema_name):
                return run_reminders(at('2026-11-09'))
        self.sender.side_effect = send
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(run)
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(pool.submit(run).result(timeout=5), 0)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5), 1)
        self.assertEqual(self.sender.call_count, 1)

    def test_alembic_upgrade_is_repeatable_and_current(self):
        from app.db.schema import upgrade_database, schema_is_current
        upgrade_database()
        upgrade_database()
        self.assertTrue(schema_is_current())

    def test_reminder_migration_keeps_older_failed_attempts_nonretryable(self):
        from pathlib import Path
        from alembic import command
        from alembic.config import Config
        from app.db.schema import upgrade_database

        upgrade_database()
        config = Config()
        config.set_main_option('script_location', str(Path(__file__).resolve().parents[1] / 'app/db/migrations'))
        command.downgrade(config, '20261211_02')
        with get_conn() as conn:
            conn.execute("""INSERT INTO email_reminder_log (kind, target, scheduled_date, recipient, subject, body, status)
                VALUES ('documents', 'legacy', '2026-11-12', 'client@example.com', 'Temat', 'Treść', 'failed')""")
        upgrade_database()
        with get_conn() as conn:
            row = conn.execute("SELECT status, retryable FROM email_reminder_log WHERE target='legacy'").fetchone()
        self.assertEqual(tuple(row), ('failed', False))

    def test_document_reminders_skip_payroll_only_and_unassigned_companies(self):
        self.make_company('Kadry only', adres_email='payroll@example.com', kadrowa_id=1)
        self.make_company('Unassigned', adres_email='unassigned@example.com')
        self.enable('documents')
        self.assertEqual(run_reminders(at('2026-11-12')), 1)
        self.assertEqual(self.sender.call_args.kwargs['bcc'], ['company@example.com'])

    def test_accounting_and_payroll_client_still_receives_accounting_reminder(self):
        with get_conn() as conn:
            conn.execute('UPDATE firmy SET kadrowa_id=1 WHERE id=%s', (self.company,))
        self.enable('documents')
        self.assertEqual(run_reminders(at('2026-11-12')), 1)
        self.assertEqual(self.sender.call_args.kwargs['bcc'], ['company@example.com'])

    def test_company_can_pause_document_reminders_and_still_receive_payment_reminders(self):
        from app.db.dao_companies import save_company

        self.make_company('Other accounting', adres_email='other@example.com', ksiegowa_id=1)
        save_company({'id': self.company, 'bez_przypomnien_o_dokumentach': 1})
        self.invoice()
        self.enable('payments')
        self.assertEqual(run_reminders(at('2026-11-09')), 1)
        self.assertEqual(self.sender.call_args.args[1], ['billing@example.com'])
        self.settings['payments']['enabled'] = False
        self.enable('documents')
        self.assertEqual(run_reminders(at('2026-11-12')), 1)
        self.assertEqual(self.sender.call_args.kwargs['bcc'], ['other@example.com'])

        save_company({'id': self.company, 'bez_przypomnien_o_dokumentach': 0})
        self.assertEqual(run_reminders(at('2026-11-12', 10)), 1)
        self.assertEqual(self.sender.call_args.kwargs['bcc'], ['company@example.com'])

    def test_payment_reminders_still_include_payroll_only_client_invoices(self):
        with get_conn() as conn:
            conn.execute('UPDATE firmy SET ksiegowa_id=NULL,kadrowa_id=1 WHERE id=%s', (self.company,))
        self.invoice()
        self.enable('payments')
        self.assertEqual(run_reminders(at('2026-11-09')), 1)

    def test_accounting_assignment_removed_mid_batch_is_rechecked_before_sending(self):
        self.make_company('Second accounting', adres_email='second@example.com', ksiegowa_id=1)
        self.enable('documents')
        def send(*args, **kwargs):
            with get_conn() as conn:
                conn.execute('UPDATE firmy SET ksiegowa_id=NULL WHERE adres_email<>%s', (kwargs['bcc'][0],))
            return 'sent', 'OK'
        self.sender.side_effect = send
        self.assertEqual(run_reminders(at('2026-11-12')), 1)
        self.assertEqual(self.sender.call_count, 1)
