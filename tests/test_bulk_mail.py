import threading
import unittest
import csv
from datetime import datetime
import tempfile
from pathlib import Path
from unittest import mock

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QMessageBox

from app.email import bulk_mail
from app.email.bulk_mail import BulkMailPlan, BulkMailSender, client_addresses, filter_companies, send_bulk_batch
from app.email.bulk_mail_dialog import BulkMailDialog
from tests.base import DbTestCase
from tests.test_review_optimizations import wait_until

_app = QApplication.instance() or QApplication(['bulk-mail-tests'])
COMPANIES = [
    {'id': 1, 'nazwa': 'JDG', 'adres_email': 'first@example.com', 'forma_dzialalnosci': 'JDG',
     'forma_opodatkowania': 'Ryczałt', 'status': 'Aktywne'},
    {'id': 2, 'nazwa': 'Spółka', 'adres_email': 'second@example.com', 'forma_dzialalnosci': 'Spółka z o.o.',
     'forma_opodatkowania': 'CIT', 'status': 'Aktywne'},
    {'id': 3, 'nazwa': 'Bez maila', 'adres_email': '', 'forma_dzialalnosci': 'JDG', 'status': 'Aktywne'},
    {'id': 4, 'nazwa': 'Nieaktywna', 'adres_email': 'old@example.com', 'status': 'Zakończone'},
]


def plan(count=5, **kwargs):
    return BulkMailPlan(1, 10, 'office@example.com', 'Biuro zamknięte', 'Treść komunikatu',
                        tuple((i, (f'client{i}@example.com',)) for i in range(count)), **kwargs)


class BulkMailTests(DbTestCase):
    def setUp(self):
        super().setUp()
        from app.db.dao_conn import get_conn
        from app.email.signature import set_default_sender_id
        with get_conn() as conn:
            conn.execute("INSERT INTO konta_email(id,email) VALUES (10,'office@example.com')")
            conn.execute('INSERT INTO pracownik_konto_email(pracownik_id,konto_id) VALUES (1,10)')
        set_default_sender_id(10)

    def test_addresses_validate_and_deduplicate(self):
        self.assertEqual(client_addresses('Jan <a@example.com>; A@example.com, b@example.com'),
                         ('a@example.com', 'b@example.com'))
        for value in ('', 'bad', 'a@example.com, bad', 'a@example.com\r\nBcc: x@example.com'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                client_addresses(value)

    def test_company_filters_combine_activity_tax_and_status(self):
        rows = filter_companies(COMPANIES, activity='JDG', tax='Ryczałt', query='FIRST@')
        self.assertEqual([row['id'] for row in rows], [1])
        self.assertEqual([row['id'] for row in filter_companies(COMPANIES, activity='Spółka z o.o.')], [2])
        self.assertEqual(len(filter_companies(COMPANIES, active_only=False)), 4)

    def test_plan_deduplicates_shared_addresses_and_excludes_sender(self):
        value = BulkMailPlan(1, 10, 'office@example.com', 'Subject', 'Body',
                            ((1, ('a@example.com', 'office@example.com')), (2, ('A@example.com',))))
        self.assertEqual(value.recipients, ('a@example.com',))
        for kwargs in ({'batch_size': 0}, {'pause_seconds': 0}, {'batch_size': 51}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                plan(**kwargs)

    def test_batch_sends_separate_messages_and_rechecks_the_confirmed_company_contacts(self):
        value = plan(2)
        rows = [{'id': i, 'adres_email': f'client{i}@example.com'} for i in range(2)]
        with mock.patch.object(bulk_mail, 'allowed_tabs', return_value=['E-mail']), \
                mock.patch.object(bulk_mail.email_storage, 'get_email_accounts_for_employee', return_value=[{'id': 10, 'email': value.sender}]), \
                mock.patch.object(bulk_mail, 'list_mailing_companies', return_value=rows), \
                mock.patch.object(bulk_mail, 'choose_copy_folder', side_effect=['Klient', None]), \
                mock.patch.object(bulk_mail, 'send_email_smtp', return_value=(True, 'OK')) as smtp:
            self.assertTrue(send_bulk_batch(value, value.recipients)['ok'])
            self.assertEqual(smtp.call_args_list, [
                mock.call(10, [value.recipients[0]], value.subject, value.body,
                          save_copy=True, attachments=[], copy_folder='Klient'),
                mock.call(10, [value.recipients[1]], value.subject, value.body, save_copy=True, attachments=[]),
            ])
            rows[0]['adres_email'] = 'changed@example.com'
            self.assertTrue(send_bulk_batch(value, value.recipients)['blocked'])
            self.assertEqual(smtp.call_count, 2)

    def test_signed_campaign_preserves_html_and_does_not_duplicate_a_manual_signature(self):
        from app.remote.codec import decode, encode

        body = 'Komunikat <dla klientów>'
        with mock.patch('app.email.signature.get_employee_signature',
                        return_value=('Jan Kowalski', '<p><b>Jan Kowalski</b></p>')) as signature:
            plain, html = bulk_mail.signed_bulk_body(1, body)
            signature.assert_called_once_with(1)
            self.assertIn('&lt;dla klientów&gt;', html)
            self.assertEqual(plain, body + '\n\nJan Kowalski')
            self.assertEqual(bulk_mail.signed_bulk_body(1, plain), (plain, None))
        from dataclasses import replace
        value = decode(encode(replace(plan(1), body=plain, html_body=html)))
        with (
            mock.patch.object(bulk_mail, 'allowed_tabs', return_value=['E-mail']),
            mock.patch.object(bulk_mail.email_storage, 'get_email_accounts_for_employee',
                              return_value=[{'id': 10, 'email': value.sender}]),
            mock.patch.object(bulk_mail, 'list_mailing_companies',
                              return_value=[{'id': 0, 'adres_email': 'client0@example.com'}]),
            mock.patch.object(bulk_mail, 'send_email_smtp', return_value=(True, 'OK')) as smtp,
        ):
            self.assertTrue(send_bulk_batch(value, value.recipients)['ok'])
            self.assertEqual(smtp.call_args.kwargs['html_body'], html)
        self.assertNotIn('html_body', encode(plan(1))['fields'])

    def test_lost_account_access_blocks_smtp(self):
        with mock.patch.object(bulk_mail, 'allowed_tabs', return_value=['E-mail']), \
                mock.patch.object(bulk_mail.email_storage, 'get_email_accounts_for_employee', return_value=[]), \
                mock.patch.object(bulk_mail, 'send_email_smtp') as smtp:
            result = send_bulk_batch(plan(), ('client0@example.com',))
        self.assertTrue(result['blocked'])
        smtp.assert_not_called()

    def test_client_addresses_are_not_exposed_in_the_message_headers(self):
        from app.email.email_actions import prepare_message
        message = prepare_message('office@example.com', 'Biuro', [],
                                   'Subject', 'Body', bcc=['private@example.com'])
        self.assertFalse(str(message['To']))
        self.assertIsNone(message['Bcc'])
        self.assertNotIn('private@example.com', message.as_string())

    def sender(self):
        sender = BulkMailSender()
        self.addCleanup(sender.cancel)
        return sender

    def test_batches_are_paced_and_successful_recipients_are_not_resent(self):
        sender = self.sender()
        result = []
        sender.finished.connect(result.append)
        with mock.patch.object(sender._jobs, 'submit', side_effect=lambda work, done, fail: done(work())), \
                mock.patch.object(bulk_mail, 'send_bulk_batch', return_value={'ok': True, 'blocked': False, 'info': 'OK'}) as send:
            sender.start(plan(batch_size=2))
            self.assertEqual([call.args[1] for call in send.call_args_list],
                             [('client0@example.com',), ('client1@example.com',)])
            self.assertGreater(sender._timer.remainingTime(), 59000)
            sender._timer.stop()
            sender._next()
            self.assertEqual([call.args[1] for call in send.call_args_list[-2:]],
                             [('client2@example.com',), ('client3@example.com',)])
            sender._timer.stop()
            sender._next()
        self.assertEqual(send.call_count, 5)
        self.assertFalse(sender.running)
        self.assertFalse(sender._timer.isActive())
        self.assertEqual(result[0]['remaining'], 0)

    def test_uncertain_result_stops_without_automatic_retry(self):
        from app.services.bulk_mail_log import history, send_campaign_batch

        sender = self.sender()
        result = []
        campaign = plan(batch_size=3)
        sender.finished.connect(result.append)
        with mock.patch.object(sender._jobs, 'submit', side_effect=lambda work, done, fail: done(work())), \
                mock.patch.object(bulk_mail, 'send_bulk_batch', side_effect=[
                    {'ok': True, 'blocked': False, 'info': 'OK'},
                    {'ok': False, 'blocked': False, 'info': 'Connection lost'},
                ]) as send:
            sender.start(campaign)
            sender._next()
            run = history()[0]
            replay = send_campaign_batch(run['id'], campaign, 0, message_no=1)
            self.assertFalse(replay['ok'])
            legacy_replay = send_campaign_batch(run['id'], campaign, 0)
            self.assertFalse(legacy_replay['ok'])
            self.assertFalse(legacy_replay['blocked'])
            self.assertIn('Potwierdzono 1 z 3 wysyłek', legacy_replay['info'])
            with self.assertRaises(ValueError):
                send_campaign_batch(run['id'], campaign, 0, message_no=2)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(run['remaining'], 3)
        self.assertEqual([entry['status'] for entry in run['batches']], ['sent', 'uncertain'])
        self.assertEqual(result[0]['remaining'], 3)
        self.assertEqual([(entry['recipients'], entry['status']) for entry in result[0]['entries']],
                         [(('client0@example.com',), 'sent'), (('client1@example.com',), 'uncertain')])
        self.assertFalse(sender._timer.isActive())

    def test_cancel_between_batches_stops_the_timer_and_keeps_unsent_recipients(self):
        sender = self.sender()
        results = []
        sender.finished.connect(results.append)
        with mock.patch.object(sender._jobs, 'submit', side_effect=lambda work, done, fail: done(work())), \
                mock.patch.object(bulk_mail, 'send_bulk_batch', return_value={'ok': True, 'blocked': False, 'info': 'OK'}) as send:
            sender.start(plan(batch_size=2))
            sender.cancel()
            sender._next()
        self.assertEqual(send.call_count, 2)
        self.assertEqual(results[0]['remaining'], 3)
        self.assertFalse(sender._timer.isActive())

    def test_cancel_waits_for_inflight_write_and_skips_remaining_messages(self):
        sender = self.sender()
        entered, release = threading.Event(), threading.Event()
        result, threads = [], []
        self.addCleanup(release.set)
        sender.finished.connect(result.append)
        def send(*_args):
            threads.append(threading.get_ident())
            entered.set()
            release.wait(3)
            return {'ok': True, 'blocked': False, 'info': 'OK'}
        with mock.patch.object(bulk_mail, 'send_bulk_batch', side_effect=send) as send_mock:
            sender.start(plan(batch_size=2))
            self.assertTrue(wait_until(entered.is_set))
            sender.cancel()
            self.assertTrue(sender.running)
            release.set()
            self.assertTrue(wait_until(lambda: not sender.running))
        self.assertNotEqual(threads[0], threading.get_ident())
        self.assertEqual(send_mock.call_count, 1)
        self.assertEqual(result[0]['remaining'], 4)
        self.assertTrue(result[0]['stopped'])

    def dialog(self):
        with mock.patch('app.email.bulk_mail_dialog.list_mailing_companies', return_value=COMPANIES):
            dialog = BulkMailDialog(1, [{'id': 10, 'email': 'office@example.com'}], 10)
        self.addCleanup(dialog.close)
        return dialog

    def test_dialog_filters_drop_hidden_selections_and_exclude_missing_addresses(self):
        dialog = self.dialog()
        self.assertFalse(hasattr(dialog,'settlement'))
        self.assertEqual(dialog.table.horizontalHeaderItem(4).text(),'Opodatkowanie')
        self.assertEqual(dialog.table.item(0,4).text(),'Ryczałt')
        dialog._select_visible()
        self.assertEqual(dialog._selected, {1, 2})
        dialog.activity.setCurrentIndex(dialog.activity.findData('Spółka z o.o.'))
        self.assertEqual(dialog._selected, {2})
        self.assertEqual(dialog.table.rowCount(), 1)
        dialog.tax.setCurrentIndex(dialog.tax.findData('Ryczałt'))
        self.assertEqual(dialog._selected, set())
        self.assertEqual(dialog.table.rowCount(), 0)

    def test_holiday_filter_prunes_selection_and_freezes_person_specific_addresses(self):
        from app.companies.holiday_eligibility import context
        dialog = self.dialog()
        dialog._select_visible()
        dialog.holiday_year.setValue(2026)
        dialog.holiday_month.setCurrentIndex(11)
        rows = [
            {**COMPANIES[0], 'holiday_people':[{'name':'Owner','status':'eligible','reasons':['Potwierdzone']},
                                             {'name':'Other owner','status':'review','reasons':['Brak kodu']}],
             'holiday_addresses':{'eligible':'owner@example.com','review':'other@example.com'}},
            {**COMPANIES[1], 'holiday_people':[{'name':'Partner','status':'review','reasons':['Brak kodu']}],
             'holiday_addresses':{'eligible':'','review':'partner@example.com'}},
        ]
        with mock.patch.object(dialog.holiday_reader,'submit') as submit:
            dialog.holiday_filter.setChecked(True)
            self.assertEqual(dialog._selected,set())
            self.assertEqual(dialog.table.rowCount(),0)
            submit.call_args.args[1]({'context':context('2026-12'),'companies':rows})
        self.assertEqual(dialog.table.rowCount(),1)
        dialog._select_visible()
        self.assertEqual(dialog._addresses[1],('owner@example.com',))
        dialog.holiday_mode.setCurrentIndex(1)
        self.assertEqual(dialog._selected,set())
        dialog._select_visible()
        dialog.subject.setText('Informacja')
        dialog.body.setPlainText('Prosimy o sprawdzenie warunków')
        with mock.patch.object(QMessageBox,'exec',return_value=QMessageBox.StandardButton.Yes), \
                mock.patch.object(dialog.sender,'start') as start:
            dialog._review_send()
        accepted = start.call_args.args[0]
        self.assertEqual(accepted.holiday_month,'2026-12')
        self.assertEqual(accepted.holiday_mode,'review')
        self.assertEqual(accepted.recipients,('other@example.com','partner@example.com'))
        self.assertFalse(dialog.holiday_filter.isEnabled())

    def test_overdue_filter_uses_company_deadlines_for_selected_month_and_rechecks_before_send(self):
        from app.db.dao_conn import get_conn
        from app.remote.codec import decode, encode

        overdue = self.make_company('Zaległa', status='Aktywne', adres_email='late@example.com')
        on_time = self.make_company('Inny termin', status='Aktywne',
                                    adres_email='later@example.com', dzien_dostarczania_dokumentow=15)
        delivered = self.make_company('Komplet', status='Aktywne', adres_email='delivered@example.com')
        started_later = self.make_company('Nowa', status='Aktywne', adres_email='new@example.com',
                                         data_rozpoczecia_obslugi='2027-01-01')
        with get_conn() as conn:
            conn.execute("UPDATE firmy SET data_rozpoczecia_obslugi='2027-01-01' WHERE nazwa='Domyślna firma'")
            conn.execute("INSERT INTO statusy_miesieczne(firma_id,miesiac,dokumenty_dostarczone) VALUES (%s,'2026-12',1)",
                         (delivered,))
        dialog = BulkMailDialog(1, [{'id': 10, 'email': 'office@example.com'},
                                    {'id': 11, 'email': 'other@example.com'}], 11)
        self.addCleanup(dialog.close)
        self.assertTrue(dialog.windowState() & Qt.WindowState.WindowMaximized)
        dialog._select_visible()
        self.assertEqual(dialog._selected, {overdue, on_time, delivered, started_later})
        dialog.document_month.setCurrentText('2026-12')
        with mock.patch.object(bulk_mail, 'datetime') as clock:
            clock.now.return_value = datetime(2027, 1, 8)
            self.assertEqual(bulk_mail.overdue_documents(1, '2026-12'), {overdue: '2027-01-07'})
            dialog.document_filter.setChecked(True)
            self.assertEqual(dialog.account.currentData()['id'], 10)
            self.assertFalse(dialog.account.isEnabled())
            self.assertTrue(wait_until(lambda: dialog.table.rowCount() == 1))
            self.assertEqual(dialog.table.item(0, 6).text(), '2027-01-07')
            dialog._select_visible()
            self.assertEqual(dialog._selected, {overdue})
            dialog.subject.setText('Dokumenty')
            dialog.body.setPlainText('Prosimy o dokumenty')
            with mock.patch.object(QMessageBox, 'exec', return_value=QMessageBox.StandardButton.Yes), \
                    mock.patch.object(dialog.sender, 'start') as start:
                dialog._review_send()
            campaign = decode(encode(start.call_args.args[0]))
            self.assertEqual(campaign.document_month, '2026-12')
            self.assertTrue(campaign.document_bcc)
            self.assertEqual(campaign.recipients, ('late@example.com',))
            self.assertNotIn('document_month', encode(plan())['fields'])
            with get_conn() as conn:
                conn.execute("INSERT INTO statusy_miesieczne(firma_id,miesiac,dokumenty_dostarczone) VALUES (%s,'2026-12',1)",
                             (overdue,))
            with mock.patch.object(bulk_mail, 'send_email_smtp') as smtp:
                result = send_bulk_batch(campaign, campaign.recipients)
            self.assertTrue(result['blocked'])
            smtp.assert_not_called()

    def test_document_campaign_sends_one_bcc_message_across_companies_and_records_one_attempt(self):
        import json
        from app.db.dao_companies import save_contact
        from app.services.bulk_mail_log import history, send_campaign_batch

        first = self.make_company('Termin 7', adres_email='old@example.com')
        second = self.make_company('Termin 15', adres_email='second@example.com', dzien_dostarczania_dokumentow=15)
        for address in ('one@example.com', 'shared@example.com'):
            save_contact(first, {'email': address})
        save_contact(second, {'email': 'SHARED@example.com'})
        save_contact(second, {'email': 'two@example.com'})
        campaign = BulkMailPlan(1, 10, 'office@example.com', 'Dokumenty', 'Prosimy o dokumenty',
                                ((first, ('one@example.com', 'shared@example.com')),
                                 (second, ('SHARED@example.com', 'two@example.com'))),
                                batch_size=1, document_month='2026-12', document_bcc=True)
        sender = self.sender()
        results = []
        sender.finished.connect(results.append)
        with mock.patch.object(bulk_mail, 'datetime') as clock, \
                mock.patch.object(sender._jobs, 'submit', side_effect=lambda work, done, _fail: done(work())), \
                mock.patch.object(bulk_mail, 'send_email_smtp_outcome', return_value=('sent', 'OK')) as smtp:
            clock.now.return_value = datetime(2027, 1, 16)
            self.assertTrue(send_bulk_batch(campaign, campaign.recipients[:1])['blocked'])
            sender.start(campaign)
            run = history()[0]
            self.assertTrue(send_campaign_batch(run['id'], campaign, 0, message_no=0)['ok'])
        smtp.assert_called_once_with(10, [], campaign.subject, campaign.body,
                                     bcc=['one@example.com', 'shared@example.com', 'two@example.com'],
                                     save_copy=True, attachments=[])
        self.assertEqual(run['remaining'], 0)
        self.assertEqual(len(run['batches']), 1)
        self.assertEqual(json.loads(run['batches'][0]['recipients']), list(campaign.recipients))
        self.assertEqual(results[0]['entries'][0]['recipients'], campaign.recipients)

    def test_bulk_reminders_share_daily_send_state_and_allow_confirmed_failure_retry(self):
        from app.db.dao_conn import get_conn
        from app.services.bulk_mail_log import send_campaign_batch, start_run
        from app.services.manual_reminders import sent_manually_today

        company = self.make_company('Zaległa', adres_email='client@example.com')
        campaign = BulkMailPlan(1, 10, 'office@example.com', 'Dokumenty', 'Prosimy o dokumenty',
                                ((company, ('client@example.com',)),), document_month='2026-12', document_bcc=True)
        today = datetime(2027, 1, 16, 9)
        with get_conn() as conn:
            sent_id, = conn.execute("""
                INSERT INTO email_reminder_log(kind,target,scheduled_date,recipient,subject,body,created_at,status)
                VALUES ('documents',%s,'2027-01-08','client@example.com','Dokumenty','Treść','2027-01-16 08:00+01','sent')
                RETURNING id""", (f'{company}:2026-12',)).fetchone()
        with (
            mock.patch.object(bulk_mail, 'datetime') as clock,
            mock.patch.object(bulk_mail, 'send_email_smtp_outcome',
                              side_effect=[('failed_before_send', 'SMTP login'), ('sent', 'OK')]) as smtp,
        ):
            clock.now.return_value = today
            self.assertTrue(send_campaign_batch(start_run(campaign), campaign, 0)['blocked'])
            smtp.assert_not_called()
            with get_conn() as conn:
                conn.execute('DELETE FROM email_reminder_log WHERE id = %s', (sent_id,))
            self.assertTrue(send_campaign_batch(start_run(campaign), campaign, 0)['blocked'])
            self.assertTrue(send_campaign_batch(start_run(campaign), campaign, 0)['ok'])
            self.assertTrue(send_campaign_batch(start_run(campaign), campaign, 0)['blocked'])
            self.assertEqual(smtp.call_count, 2)
        with get_conn() as conn:
            self.assertTrue(sent_manually_today(conn, 'documents', f'{company}:2026-12', today.date()))

    def test_document_campaign_rejects_another_accessible_sender(self):
        from app.db.dao_conn import get_conn

        with get_conn() as conn:
            conn.execute("INSERT INTO konta_email(id,email) VALUES (11,'other@example.com')")
            conn.execute('INSERT INTO pracownik_konto_email(pracownik_id,konto_id) VALUES (1,11)')
        company = self.make_company('Klient', adres_email='client@example.com')
        campaign = BulkMailPlan(1, 11, 'other@example.com', 'Dokumenty', 'Prosimy o dokumenty',
                                ((company, ('client@example.com',)),), document_month='2026-11', document_bcc=True)
        with mock.patch.object(bulk_mail, 'overdue_documents', return_value={company: '2026-12-07'}), \
             mock.patch.object(bulk_mail, 'send_email_smtp') as smtp:
            result = send_bulk_batch(campaign, campaign.recipients)
        self.assertTrue(result['blocked'])
        self.assertIn('głównego konta', result['info'])
        smtp.assert_not_called()

    def test_test_send_uses_only_the_confirmed_address_and_leaves_campaign_ready(self):
        dialog = self.dialog()
        dialog._select_visible()
        dialog.subject.setText('Informacja')
        dialog.body.setPlainText('Treść próbna')
        dialog.attachments = ['notice.pdf']
        with mock.patch('app.email.bulk_mail_dialog.QInputDialog.getText',
                        return_value=('tester@example.com', True)), \
                mock.patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes), \
                mock.patch('app.email.signature.get_employee_signature',
                           return_value=('Jan Kowalski', '<p><b>Jan Kowalski</b></p>')), \
                mock.patch('app.email.bulk_mail_dialog.send_email_smtp', return_value=(True, 'OK')) as send, \
                mock.patch.object(dialog.sender, 'start') as start:
            dialog.test_button.click()
            self.assertTrue(wait_until(lambda: not dialog._test_busy))
            send.assert_called_once()
            self.assertEqual(send.call_args.args,
                             (10, ['tester@example.com'], '[TEST] Informacja', 'Treść próbna\n\nJan Kowalski'))
            self.assertIn('<b>Jan Kowalski</b>', send.call_args.kwargs['html_body'])
            self.assertEqual(send.call_args.kwargs['attachments'], ['notice.pdf'])
            self.assertTrue(send.call_args.kwargs['require_attachments'])
            start.assert_not_called()
        self.assertEqual(dialog._selected, {1, 2})
        self.assertTrue(dialog.send_button.isEnabled())
        self.assertIsNone(dialog._result)

    def test_test_send_rejects_multiple_addresses_and_honors_cancel(self):
        dialog = self.dialog()
        dialog.subject.setText('Temat')
        dialog.body.setPlainText('Treść')
        with mock.patch('app.email.bulk_mail_dialog.QInputDialog.getText') as prompt, \
                mock.patch.object(QMessageBox, 'warning') as warning, \
                mock.patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Cancel), \
                mock.patch.object(dialog._test_jobs, 'submit') as submit:
            prompt.return_value = ('a@example.com; b@example.com', True)
            dialog.test_button.click()
            warning.assert_called_once()
            prompt.return_value = ('tester@example.com', True)
            dialog.test_button.click()
            submit.assert_not_called()
        self.assertFalse(dialog._test_busy)

    def test_dialog_requires_confirmation_and_freezes_the_accepted_plan(self):
        dialog = self.dialog()
        dialog._select_visible()
        dialog.subject.setText('Notice')
        dialog.body.setPlainText('Biuro zamknięte')
        with mock.patch.object(QMessageBox, 'exec', return_value=QMessageBox.StandardButton.Cancel), \
                mock.patch.object(dialog.sender, 'start') as start:
            dialog._review_send()
            start.assert_not_called()
        with mock.patch.object(QMessageBox, 'exec', return_value=QMessageBox.StandardButton.Yes), \
                mock.patch.object(dialog.sender, 'start') as start:
            dialog._review_send()
        accepted = start.call_args.args[0]
        self.assertEqual(accepted.recipients, ('first@example.com', 'second@example.com'))
        self.assertFalse(dialog.body.isEnabled())
        self.assertFalse(dialog.send_button.isEnabled())

    def test_csv_report_distinguishes_uncertain_and_unsent_addresses(self):
        dialog = self.dialog()
        dialog.sender.plan = plan()
        dialog._finished({'entries': [{'recipients': ('client0@example.com',), 'status': 'uncertain', 'info': '=2+2'}],
                          'remaining': 4, 'total': 5, 'stopped': False})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'report.csv'
            with mock.patch('app.email.bulk_mail_dialog.QFileDialog.getSaveFileName', return_value=(str(path), 'CSV')):
                dialog._export_report()
            with path.open(encoding='utf-8-sig', newline='') as stream:
                rows = list(csv.reader(stream, delimiter=';'))
        self.assertEqual(rows[1], ['client0@example.com', 'Wynik niepotwierdzony', "'=2+2"])
        self.assertEqual(rows[-1][1], 'Niewysłano')


class MailingCompanyQueryTests(DbTestCase):
    def test_excel_contact_address_is_available_for_bulk_mail(self):
        from openpyxl import Workbook
        from app.utils.importers import import_companies_from_excel_file
        from app.db.dao_companies import list_mailing_companies
        from app.db.dao_conn import get_conn
        workbook = Workbook()
        workbook.active.append(['NIP', 'Nazwa Firmy', 'Nazwa skrócona', 'Adres email', 'Osoba kontaktowa',
                                 'Forma działalności', 'Forma opodatkowania'])
        workbook.active.append(['9240000010', 'Imported company', 'Imported', 'client@example.com', 'Jan Kowalski',
                                 'Spółka z o.o.', 'CIT'])
        path = str(Path(self._tmp) / 'contacts.xlsx')
        workbook.save(path)
        result = import_companies_from_excel_file(path)
        self.assertEqual(result['created'], 1)
        row = next(row for row in list_mailing_companies(1) if row['nazwa'] == 'Imported company')
        self.assertEqual(row['adres_email'], 'client@example.com')
        with get_conn() as connection:
            contact = connection.execute('SELECT email FROM company_contacts WHERE firma_id = %s', (row['id'],)).fetchone()
        self.assertEqual(contact['email'], 'client@example.com')

    def test_company_card_contacts_are_used_when_the_company_has_no_main_address(self):
        from app.db.dao_companies import list_mailing_companies, save_contact
        company = self.make_company('Klient z kontaktami', forma_dzialalnosci='Spółka z o.o.')
        preferred = self.make_company('Klient z adresem głównym', adres_email='office@example.com')
        for address in ('one@example.com', 'two@example.com', 'three@example.com', 'ONE@example.com', 'błędny adres'):
            save_contact(company, {'email': address})
        save_contact(preferred, {'email': 'personal@example.com'})

        rows = {row['id']: row for row in list_mailing_companies(1)}
        self.assertEqual(client_addresses(rows[company]['adres_email']),
                         ('one@example.com', 'two@example.com', 'three@example.com'))
        self.assertEqual(rows[preferred]['adres_email'], 'office@example.com')
        dialog = BulkMailDialog(1, [{'id': 10, 'email': 'office@example.com'}])
        self.addCleanup(dialog.close)
        dialog.search.setText('two@example.com')
        dialog._select_visible()
        self.assertEqual(dialog._selected, {company})
        self.assertIn('Unikalne adresy: 3', dialog.count.text())

    def test_contact_query_returns_activity_and_tax_fields_and_no_anonymous_rows(self):
        from app.db.dao_companies import list_mailing_companies
        company = self.make_company('Spółka', adres_email='office@example.com', forma_dzialalnosci='Spółka z o.o.',
                                    forma_opodatkowania='CIT')
        row = next(row for row in list_mailing_companies(1) if row['id'] == company)
        self.assertEqual(row['adres_email'], 'office@example.com')
        self.assertEqual(row['forma_dzialalnosci'], 'Spółka z o.o.')
        self.assertNotIn('typ_rozliczenia', row)
        self.assertEqual(list_mailing_companies(None), [])
