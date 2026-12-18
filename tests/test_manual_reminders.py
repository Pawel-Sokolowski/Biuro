from copy import deepcopy
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tests.base import DbTestCase
from app.db.dao_conn import get_conn
from app.services.manual_reminders import prepare,send
from app.services.email_reminders import DEFAULTS,save_settings,run_reminders


class ManualReminderTests(DbTestCase):
    def setUp(self):
        super().setUp()
        from app.email.signature import set_default_sender_id

        with get_conn() as conn:
            conn.execute("INSERT INTO konta_email (id, email, aktywne, systemowe) VALUES (99, 'office@example.com', 1, 0)")
        set_default_sender_id(99)
        with get_conn() as conn:
            self.admin = conn.execute('SELECT id FROM pracownicy WHERE is_admin=1').fetchone()[0]
        self.company = self.make_company(adres_email='client@example.com',email_faktury='billing@example.com',ksiegowa_id=self.admin)
        self.clock = datetime(2026,11,12,10,tzinfo=ZoneInfo('Europe/Warsaw'))
        clock = patch('app.services.manual_reminders.datetime')
        clock.start().now.return_value = self.clock
        self.addCleanup(clock.stop)
        accounts = patch('app.services.manual_reminders.get_email_accounts_for_employee',return_value=[{'id':99,'email':'office@example.com'}])
        self.accounts = accounts.start()
        self.addCleanup(accounts.stop)
        sender = patch('app.email.email_actions.send_email_smtp_outcome',return_value=('sent','OK'))
        self.sender = sender.start()
        self.addCleanup(sender.stop)

    def message(self,plan):
        return {'account_id':99,'to':plan['recipients'],'subject':plan['subject'],'body':plan['body']}

    def invoice(self):
        with get_conn() as conn:
            return conn.execute('''INSERT INTO faktury(firma_id,reczna,miesiac,kwota_netto,kwota_brutto,
                pozycje_json,status,numer,termin_platnosci)
                VALUES (%s,1,'2026-10',100,123,'[]','wystawiona','FV/test','2026-11-09') RETURNING id''',
                (self.company,)).fetchone()[0]

    def test_documents_use_saved_contact_table_even_when_legacy_email_is_empty_or_stale(self):
        from app.db.dao_companies import save_contact
        save_contact(self.company,{'email':'my-address@example.com','imie':'Kontakt'})
        for legacy in ('', 'stale@example.com'):
            with get_conn() as conn:
                conn.execute('UPDATE firmy SET adres_email=%s WHERE id=%s',(legacy,self.company))
            plan = prepare('documents',self.company,self.admin,'2026-10')
            self.assertEqual(plan['recipients'],['my-address@example.com'])
        self.assertTrue(send(plan,self.admin,self.message(plan))['ok'])
        self.assertEqual(self.sender.call_args.args[1], [])
        self.assertEqual(self.sender.call_args.kwargs['bcc'], ['my-address@example.com'])

    def test_payment_prefers_current_billing_email_over_old_invoice_snapshot_and_ignores_blank_spaces(self):
        invoice = self.invoice()
        with get_conn() as conn:
            conn.execute("UPDATE faktury SET nabywca_email='old@example.com' WHERE id=%s",(invoice,))
        self.assertEqual(prepare('payments',invoice,self.admin)['recipients'],['billing@example.com'])
        with get_conn() as conn:
            conn.execute("UPDATE faktury SET nabywca_email='  ' WHERE id=%s",(invoice,))
            conn.execute("UPDATE firmy SET email_faktury='  ' WHERE id=%s",(self.company,))
        self.assertEqual(prepare('payments',invoice,self.admin)['recipients'],['client@example.com'])

    def test_document_reminder_uses_one_email_with_all_company_contacts_in_bcc(self):
        from app.db.dao_companies import save_contact
        with get_conn() as conn:
            conn.execute("UPDATE firmy SET adres_email='' WHERE id=%s",(self.company,))
        for email in ('first@example.com','second@example.com'):
            save_contact(self.company,{'email':email})
        plan = prepare('documents',self.company,self.admin,'2026-10')
        self.assertEqual(plan['recipients'], ['first@example.com', 'second@example.com'])
        message = {**self.message(plan), 'to': [], 'bcc': plan['recipients']}
        self.assertTrue(send(plan,self.admin,message)['ok'])
        self.assertEqual(self.sender.call_args.args[1], [])
        self.assertEqual(self.sender.call_args.kwargs['bcc'], plan['recipients'])
        self.sender.assert_called_once()

    def test_changed_contact_table_after_review_stops_sending(self):
        from app.db.dao_companies import save_contact
        save_contact(self.company,{'email':'current@example.com'})
        plan = prepare('documents',self.company,self.admin,'2026-10')
        with get_conn() as conn:
            conn.execute("UPDATE company_contacts SET email='changed@example.com' WHERE firma_id=%s",(self.company,))
        with self.assertRaisesRegex(ValueError,'zmieniły się'):
            send(plan,self.admin,self.message(plan))
        self.sender.assert_not_called()

    def test_documents_use_selected_month_and_manual_send_does_not_require_enabled_schedule(self):
        with get_conn() as conn:
            conn.execute('UPDATE firmy SET dzien_dostarczania_dokumentow=15 WHERE id=%s', (self.company,))
        plan = prepare('documents',self.company,self.admin,'2025-02')
        self.assertEqual(plan['context']['miesiac'],'2025-02')
        self.assertEqual(plan['context']['termin'],'2025-03-15')
        self.assertEqual(plan['recipients'],['client@example.com'])
        self.assertTrue(send(plan,self.admin,self.message(plan))['ok'])
        self.assertTrue(self.sender.call_args.kwargs['save_copy'])
        with get_conn() as conn:
            row = conn.execute('SELECT kind,target,status FROM email_reminder_log').fetchone()
            self.assertEqual(tuple(row),('manual_documents',f'{self.company}:2025-02','sent'))
            self.assertEqual(conn.execute("SELECT uzytkownik_id FROM audit_log WHERE akcja='manual_send'").fetchone()[0],self.admin)

    def test_completion_after_preview_blocks_send(self):
        plan = prepare('documents',self.company,self.admin,'2026-10')
        with get_conn() as conn:
            conn.execute('INSERT INTO statusy_miesieczne(firma_id,miesiac,dokumenty_dostarczone) VALUES (%s,%s,1)',(self.company,'2026-10'))
        with self.assertRaises(ValueError):
            send(plan,self.admin,self.message(plan))
        self.sender.assert_not_called()

    def test_disabling_document_reminders_blocks_an_existing_preview(self):
        from app.db.dao_companies import save_company

        plan = prepare('documents', self.company, self.admin, '2026-10')
        save_company({'id': self.company, 'bez_przypomnien_o_dokumentach': 1})
        with self.assertRaisesRegex(ValueError, 'są wyłączone'):
            send(plan, self.admin, self.message(plan))
        with self.assertRaisesRegex(ValueError, 'są wyłączone'):
            prepare('documents', self.company, self.admin, '2026-10')
        self.sender.assert_not_called()

    def test_completion_while_waiting_for_send_lock_blocks_smtp(self):
        from app.services.manual_reminders import lock_day

        plan = prepare('documents', self.company, self.admin, '2026-10')

        def lock_and_complete(conn, kind, target, today):
            lock_day(conn, kind, target, today)
            with get_conn() as update:
                update.execute("""
                    INSERT INTO statusy_miesieczne(firma_id, miesiac, dokumenty_dostarczone)
                    VALUES (%s, '2026-10', 1)
                """, (self.company,))

        with patch('app.services.manual_reminders.lock_day', side_effect=lock_and_complete):
            with self.assertRaisesRegex(ValueError, 'Komplet dokumentów'):
                send(plan, self.admin, self.message(plan))
        self.sender.assert_not_called()

    def test_manual_send_rechecks_both_kinds_of_recipients_after_the_lock(self):
        from app.db.dao_app_settings import set_setting
        from app.db.dao_payments import PREVIOUS_DAY_STATEMENT_IMPORT_DAY
        from app.services.manual_reminders import lock_day

        set_setting(PREVIOUS_DAY_STATEMENT_IMPORT_DAY, self.clock.date().isoformat())
        cases = (('documents', self.company, '2026-10', 'adres_email'),
                 ('payments', self.invoice(), None, 'email_faktury'))
        for kind, target, month, field in cases:
            with self.subTest(kind=kind):
                plan = prepare(kind, target, self.admin, month)

                def change_recipient(conn, kind, target, today):
                    lock_day(conn, kind, target, today)
                    with get_conn() as update:
                        update.execute(f"UPDATE firmy SET {field} = 'nowy@example.com' WHERE id = %s",
                                       (self.company,))

                with patch('app.services.manual_reminders.lock_day', side_effect=change_recipient):
                    with self.assertRaisesRegex(ValueError, 'zmieniły się'):
                        send(plan, self.admin, self.message(plan))
                self.sender.assert_not_called()

    def test_request_cache_does_not_allow_send_after_access_is_revoked(self):
        from app.services.manual_reminders import lock_day
        from app.utils.request_cache import request_scope

        plan = prepare('documents', self.company, self.admin, '2026-10')

        def lock_and_disable(conn, kind, target, today):
            lock_day(conn, kind, target, today)
            with get_conn() as update:
                update.execute('UPDATE pracownicy SET aktywny = 0 WHERE id = %s', (self.admin,))

        with request_scope(), patch('app.services.manual_reminders.lock_day', side_effect=lock_and_disable):
            result = send(plan, self.admin, self.message(plan))
        self.assertFalse(result['ok'])
        self.assertIn('Brak dostępu', result['info'])
        self.sender.assert_not_called()

    def test_request_cache_does_not_keep_using_the_previous_main_sender(self):
        from app.email.signature import DEFAULT_SENDER_KEY
        from app.services.manual_reminders import lock_day
        from app.utils.request_cache import request_scope

        plan = prepare('documents', self.company, self.admin, '2026-10')

        def lock_and_change_sender(conn, kind, target, today):
            lock_day(conn, kind, target, today)
            with get_conn() as update:
                update.execute('UPDATE app_settings SET wartosc = %s WHERE klucz = %s', ('100', DEFAULT_SENDER_KEY))

        with request_scope(), patch('app.services.manual_reminders.lock_day', side_effect=lock_and_change_sender):
            result = send(plan, self.admin, self.message(plan))
        self.assertFalse(result['ok'])
        self.assertIn('aktualnego głównego konta', result['info'])
        self.sender.assert_not_called()

    def test_payment_waiting_for_lock_across_midnight_requires_a_current_statement(self):
        from datetime import timedelta
        from app.db.dao_app_settings import set_setting
        from app.db.dao_payments import PREVIOUS_DAY_STATEMENT_IMPORT_DAY
        from app.services.manual_reminders import lock_day

        plan = prepare('payments', self.invoice(), self.admin)
        set_setting(PREVIOUS_DAY_STATEMENT_IMPORT_DAY, self.clock.date().isoformat())

        def lock_after_midnight(conn, kind, target, today):
            lock_day(conn, kind, target, today)
            clock.now.return_value = self.clock + timedelta(days=1)

        with (patch('app.services.manual_reminders.datetime') as clock,
              patch('app.services.manual_reminders.lock_day', side_effect=lock_after_midnight)):
            clock.now.return_value = self.clock
            with self.assertRaisesRegex(ValueError, 'dzień wysyłki'):
                send(plan, self.admin, self.message(plan))
        self.sender.assert_not_called()

    def test_payment_reserved_before_midnight_is_not_sent_the_next_day(self):
        from datetime import timedelta
        from app.db.dao_app_settings import set_setting
        from app.db.dao_payments import PREVIOUS_DAY_STATEMENT_IMPORT_DAY
        from app.services.manual_reminders import claim_manual_reminder

        plan = prepare('payments', self.invoice(), self.admin)
        set_setting(PREVIOUS_DAY_STATEMENT_IMPORT_DAY, self.clock.date().isoformat())

        def reserve_before_midnight(*args):
            claim = claim_manual_reminder(*args)
            clock.now.return_value = self.clock + timedelta(days=1)
            return claim

        with (patch('app.services.manual_reminders.datetime') as clock,
              patch('app.services.manual_reminders.claim_manual_reminder', side_effect=reserve_before_midnight)):
            clock.now.return_value = self.clock
            result = send(plan, self.admin, self.message(plan))
        self.assertFalse(result['ok'])
        self.assertIn('dzień wysyłki', result['info'])
        self.sender.assert_not_called()
        with get_conn() as conn:
            row = conn.execute('SELECT status, retryable FROM email_reminder_log').fetchone()
            self.assertEqual(tuple(row), ('failed', True))

    def test_payment_preview_uses_balance_and_rechecks_changes_before_send(self):
        invoice = self.invoice()
        with get_conn() as conn:
            conn.execute("INSERT INTO faktury_platnosci(faktura_id,kwota,sposob,data_zaplaty) VALUES (%s,23,'bank','2026-11-10')",(invoice,))
        plan = prepare('payments',invoice,self.admin)
        self.assertEqual(plan['context']['pozostalo'],'100.00')
        self.assertEqual(plan['recipients'],['billing@example.com'])
        with get_conn() as conn:
            conn.execute("INSERT INTO faktury_platnosci(faktura_id,kwota,sposob,data_zaplaty) VALUES (%s,10,'bank','2026-11-11')",(invoice,))
        with self.assertRaises(ValueError):
            send(plan,self.admin,self.message(plan))
        self.sender.assert_not_called()

    def test_manual_send_requires_current_statement_covering_yesterday(self):
        from app.db.dao_app_settings import set_setting
        from app.db.dao_payments import LAST_BANK_STATEMENT_IMPORT_DAY, PREVIOUS_DAY_STATEMENT_IMPORT_DAY

        plan = prepare('payments', self.invoice(), self.admin)
        set_setting(LAST_BANK_STATEMENT_IMPORT_DAY, '2026-11-12')
        set_setting(PREVIOUS_DAY_STATEMENT_IMPORT_DAY, '2026-11-11')
        with self.assertRaisesRegex(ValueError, 'Zaimportuj dziś wyciąg'):
            send(plan, self.admin, self.message(plan))
        self.sender.assert_not_called()

        set_setting(PREVIOUS_DAY_STATEMENT_IMPORT_DAY, '2026-11-12')
        self.assertTrue(send(plan, self.admin, self.message(plan))['ok'])

    def test_due_date_extended_after_review_prevents_payment_send(self):
        from app.db.dao_app_settings import set_setting
        from app.db.dao_payments import PREVIOUS_DAY_STATEMENT_IMPORT_DAY

        invoice_id = self.invoice()
        plan = prepare('payments', invoice_id, self.admin)
        set_setting(PREVIOUS_DAY_STATEMENT_IMPORT_DAY, self.clock.date().isoformat())
        with get_conn() as conn:
            conn.execute('UPDATE faktury SET termin_platnosci = %s WHERE id = %s',
                         (self.clock.date().isoformat(), invoice_id))
        with self.assertRaisesRegex(ValueError, 'po terminie płatności'):
            send(plan, self.admin, self.message(plan))
        self.sender.assert_not_called()

    def test_current_manual_bank_receipt_allows_payment_reminder_without_statement(self):
        from datetime import timedelta
        from app.db.dao_payments import record_manual_payment

        invoice_id = self.invoice()
        with get_conn() as conn:
            conn.execute('UPDATE faktury SET eksportowana = 1 WHERE id = %s', (invoice_id,))
        record_manual_payment(invoice_id, (self.clock.date() - timedelta(days=1)).isoformat(), '23', self.admin)
        with get_conn() as conn:
            conn.execute('UPDATE faktury_platnosci SET created_at = %s::timestamp WHERE faktura_id = %s',
                         (self.clock, invoice_id))
        plan = prepare('payments', invoice_id, self.admin)
        self.assertTrue(send(plan, self.admin, self.message(plan))['ok'])
        self.assertIn('100.00 PLN', self.sender.call_args.args[3])

    def test_lost_module_or_sender_access_and_changed_contact_prevent_delivery(self):
        with patch('app.services.manual_reminders.allowed_tabs',return_value=[]),self.assertRaises(PermissionError):
            prepare('documents',self.company,self.admin,'2026-10')
        with patch('app.services.manual_reminders.can_manage_invoices',return_value=False),self.assertRaises(PermissionError):
            prepare('payments',self.invoice(),self.admin)
        plan = prepare('documents',self.company,self.admin,'2026-10')
        self.accounts.return_value = []
        with self.assertRaises(PermissionError):
            send(plan,self.admin,self.message(plan))
        self.accounts.return_value = [{'id':99}]
        with get_conn() as conn:
            conn.execute("UPDATE firmy SET adres_email='changed@example.com' WHERE id=%s",(self.company,))
        with self.assertRaises(ValueError):
            send(plan,self.admin,self.message(plan))
        self.sender.assert_not_called()

    def test_reminder_rejects_another_assigned_sender(self):
        plan = prepare('documents', self.company, self.admin, '2026-10')
        self.accounts.return_value = [{'id': 99}, {'id': 100}]
        with self.assertRaises(PermissionError):
            send(plan, self.admin, {**self.message(plan), 'account_id': 100})
        self.sender.assert_not_called()

    def test_failed_delivery_is_not_retried_and_worker_skips_manual_attempt_today(self):
        settings = deepcopy(DEFAULTS)
        settings['documents']['enabled'] = True
        save_settings(settings)
        plan = prepare('documents',self.company,self.admin,'2026-10')
        self.sender.return_value = 'uncertain','Wynik SMTP nieznany'
        self.assertFalse(send(plan,self.admin,self.message(plan))['ok'])
        with self.assertRaises(ValueError):
            send(plan,self.admin,self.message(plan))
        self.assertEqual(run_reminders(self.clock),0)
        self.assertEqual(self.sender.call_count,1)
        with get_conn() as conn:
            self.assertEqual(conn.execute('SELECT status FROM email_reminder_log').fetchone()[0],'failed')

    def test_confirmed_pre_delivery_failure_allows_another_manual_attempt(self):
        plan = prepare('documents', self.company, self.admin, '2026-10')
        self.sender.side_effect = [('failed_before_send', 'Authentication failed'), ('sent', 'OK')]
        self.assertFalse(send(plan, self.admin, self.message(plan))['ok'])
        self.assertTrue(send(plan, self.admin, self.message(plan))['ok'])
        with self.assertRaises(ValueError):
            send(plan, self.admin, self.message(plan))
        self.assertEqual(self.sender.call_count, 2)

    def test_parallel_workstations_claim_only_one_manual_send(self):
        from concurrent.futures import ThreadPoolExecutor
        from app.config import get_schema,schema_context
        plan = prepare('documents',self.company,self.admin,'2026-10')
        schema = get_schema()
        def attempt():
            with schema_context(schema):
                try:
                    return send(plan,self.admin,self.message(plan))['ok']
                except ValueError:
                    return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(attempt),pool.submit(attempt)]
            results = [future.result(timeout=20) for future in futures]
        self.assertEqual(sorted(results),[False,True])
        self.assertEqual(self.sender.call_count,1)
