"""PostgreSQL checks for delivery reservations, notification links and first sync."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta
from io import BytesIO
import json
from pathlib import Path
from smtplib import SMTPServerDisconnected
import tempfile
import threading
from unittest.mock import Mock, patch
from pypdf import PdfReader, PdfWriter
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QDialog, QMessageBox, QTableWidget
from app.db.dao_conn import get_conn
from app.db.dao_app_settings import get_setting, set_setting
from app.db.dao_employees import add_email_account_for_employee
from app.db.dao_invoices import create_manual_invoice, get_invoice_by_id, mark_exported, update_invoice_draft
from app.db.dao_kontrahenci import save_kontrahent
from app.email.email_storage import (save_folder,save_message_headers,get_folder_id,get_cached_messages,
    load_raw_message,set_employee_assignment,count_unread_assigned_by_employee,resolve_assigned_message,mark_deleted)
from app.email import email_sync
from app.invoices.invoice_delivery import delivery_history, delivery_plan, queue_deliveries, deliver_if_queued, recover_confirmed_deliveries, review_delivery
from app.notifications import list_user_notifications
from tests.base import DbTestCase


class DeliveryAndSyncDbTests(DbTestCase):
    def setUp(self):
        super().setUp()
        self.company=self.make_company('Client',email_faktury='invoices@client.com',adres_email='owner@client.com')
        self.account=add_email_account_for_employee(1,'office@example.com','imap.invalid',993,'smtp.invalid',465,'test-only')
        conn=get_conn()
        try:
            conn.execute('INSERT INTO pracownik_konto_email(pracownik_id,konto_id) VALUES (%s,%s)',(1,self.account))
            conn.commit()
        finally:conn.close()
        self.pdf = Path(self._tmp) / 'invoice.pdf'
        writer = PdfWriter()
        writer.add_blank_page(width=210, height=297)
        writer.write(self.pdf)
        self.positions=[{'nazwa':'Usługa','ilosc':1,'cena_netto':100,'vat':23}]
        self.invoice=create_manual_invoice('firma',self.company,self.positions,'2026-11-01','2026-11-01','2026-11-10')
        update_invoice_draft(self.invoice,self.positions,numer='FV/1',data_wystawienia='2026-11-01')
        mark_exported([self.invoice],1)
        conn=get_conn()
        try:
            conn.execute("UPDATE faktury SET ksef_status='przyjeta',ksef_numer='KSEF-ACCEPTED' WHERE id=%s",(self.invoice,))
            conn.commit()
        finally:conn.close()

    def test_invoice_recipient_persists_and_delivery_reservation_allows_only_one_smtp_call(self):
        plans=delivery_plan([self.invoice],1)
        self.assertEqual(plans[0]['recipients'],['invoices@client.com'])
        queue_deliveries(plans,1,self.account)
        queue_deliveries(plans,1,self.account)  # idempotent queueing
        barrier=threading.Barrier(2)
        def render(*args):
            barrier.wait(5)
            return str(self.pdf)
        with patch('app.email.email_actions.get_smtp_config_for_account',return_value={'host':'smtp.invalid','user':'office@example.com'}), \
             patch('app.invoices.invoice_delivery.official_pdf',side_effect=render), \
             patch('app.email.email_actions._send_smtp_message',return_value=('sent','OK')) as smtp:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results=list(pool.map(lambda _:deliver_if_queued(self.invoice,1,'/test/invoice.xml'),range(2)))
        smtp.assert_called_once()
        attachment, = smtp.call_args.args[2].iter_attachments()
        self.assertEqual(attachment.get_content_type(), 'application/pdf')
        self.assertEqual(attachment.get_payload(decode=True), self.pdf.read_bytes())
        self.assertEqual(get_invoice_by_id(self.invoice)['invoice_email_status'],'sent')
        self.assertTrue(any(result['status']=='sent' for result in results))
        entry, = delivery_history(self.invoice, 1)
        self.assertEqual(entry['status'], 'sent')
        self.assertEqual(entry['recipients'], ['invoices@client.com'])
        self.assertEqual(entry['mail_target']['message_id'], str(smtp.call_args.args[2]['Message-ID']))
        with get_conn() as conn:
            conn.execute("UPDATE faktury SET invoice_email_status='sending' WHERE id=%s", (self.invoice,))
            conn.execute("UPDATE invoice_email_history SET status='sending', accepted_at=NULL WHERE invoice_id=%s",
                         (self.invoice,))
            recover_confirmed_deliveries(conn)
        self.assertEqual(get_invoice_by_id(self.invoice)['invoice_email_status'], 'sending')
        with get_conn() as conn:
            conn.execute("UPDATE invoice_email_history SET accepted_at=now()-interval '10 minutes' WHERE invoice_id=%s",
                         (self.invoice,))
            recover_confirmed_deliveries(conn)
        self.assertEqual(get_invoice_by_id(self.invoice)['invoice_email_status'], 'sent')
        self.assertEqual(delivery_history(self.invoice, 1)[0]['status'], 'sent')

        with self.assertRaises(ValueError):queue_deliveries(plans,1,self.account)

    def test_month_close_reports_only_open_exceptions_for_selected_month(self):
        from app.dashboard.month_close import exceptions
        from app.db.checking_storage import save_snapshot
        from app.monthly_view.monthly_view_ui import MonthlyViewPage
        from app.services.checking_refresh import _write, stamp
        from tests.test_review_optimizations import wait_until

        owner = self.make_employee()
        period = '2026-11'
        with get_conn() as conn:
            conn.execute("UPDATE firmy SET email_faktury='incorrect', ksiegowa_id=%s, vat_czynny=1 WHERE id=%s",
                         (owner, self.company))
            save_snapshot(conn, 'enova_checking', self.company, period, {
                'declarations': [
                    {'form': 'JPK_VAT', 'department': 'accounting', 'status': 'sent'},
                    {'form': 'PIT-11', 'department': 'payroll', 'status': 'sent'},
                ],
            })
            request = {'actor_id': 1, 'kind': 'platnik_declarations', 'company_ids': [self.company],
                       'period': period, 'created_at': stamp(), 'finished_at': stamp()}
            _write(conn, {**request, 'id': 'failed', 'state': 'failed', 'error': 'Import przerwany'})
        with patch('app.dashboard.month_close.datetime') as now:
            now.now.return_value = datetime(2026, 12, 8)
            rows = {row['kind']: row for row in exceptions(1, period) if row['company_id'] == self.company}
        self.assertEqual(set(rows), {'Brak kompletu dokumentów', 'Brak UPO', 'Błąd importu Płatnik', 'Adres do faktur'})
        self.assertEqual(rows['Adres do faktur']['number'], 'FV/1')
        self.assertEqual(rows['Brak UPO']['department'], 'accounting')
        self.assertEqual(rows['Brak UPO']['owner'], 'Jan Kowalski')
        page = MonthlyViewPage(1)
        self.addCleanup(page.close)
        page.focus_company(period, rows['Brak kompletu dokumentów']['company_id'])
        self.assertTrue(wait_until(lambda: page._company_focus is None))
        selected, = page.table_ks.selectionModel().selectedRows()
        self.assertEqual(selected.data(Qt.ItemDataRole.UserRole)['id'], self.company)
        with get_conn() as conn:
            _write(conn, {**request, 'id': 'recovered', 'created_at': stamp(), 'finished_at': stamp(), 'state': 'completed'})
        self.assertNotIn('Błąd importu Płatnik', {row['kind'] for row in exceptions(1, period)})
        self.assertNotIn('Adres do faktur', {row['kind'] for row in exceptions(1, '2026-10')})

    def test_pdf_button_sends_local_invoices_to_both_types_of_contractors_in_a_mixed_selection(self):
        from app.invoices.faktury_ui import FakturyPage
        from tests.test_review_optimizations import wait_until

        buyers = (
            ('osoba_fizyczna', 'Żaneta Kupująca', 'private@example.test', ''),
            ('firma', 'Spółka Przykładowa', 'company@example.test', '9240000010'),
        )
        local_ids = []
        for index, (kind, name, address, nip) in enumerate(buyers, 2):
            buyer = save_kontrahent({'typ': kind, 'nazwa': name, 'email': address, 'nip': nip})
            invoice = create_manual_invoice('kontrahent', buyer, self.positions, '2026-11-02', '2026-11-02', '2026-11-12')
            update_invoice_draft(invoice, self.positions, numer=f'FV/{index}', data_wystawienia='2026-11-02')
            local_ids.append(invoice)
        pending = create_manual_invoice('firma', self.company, self.positions, '2026-11-03', '2026-11-03', '2026-11-13')
        mark_exported([*local_ids, pending], 1)
        with get_conn() as conn:
            conn.execute("UPDATE faktury SET ksef_status='oczekuje' WHERE id=%s", (pending,))
            conn.execute("UPDATE faktury SET invoice_email_status='sent', invoice_email_sent_at=now() WHERE id=%s",
                         (self.invoice,))

        def accept(dialog):
            table = dialog.findChild(QTableWidget)
            shown = {table.item(row, 0).text(): table.item(row, 3).text() for row in range(table.rowCount())}
            self.assertIn('PONOWNA WYSYŁKA', shown['FV/1'])
            self.assertEqual(shown['FV/2'], 'PDF z Biura — poza KSeF')
            self.assertEqual(shown['FV/3'], 'PDF z Biura — poza KSeF')
            self.assertIn('poczekaj', shown[get_invoice_by_id(pending)['numer']])
            return QDialog.DialogCode.Accepted

        page = FakturyPage(1)
        self.addCleanup(page.close)
        with (
            patch.object(page, '_selected_ids', return_value=[self.invoice, *local_ids, pending]),
            patch.object(QMessageBox, 'question',
                         return_value=QMessageBox.StandardButton.Yes),
            patch.object(QMessageBox, 'warning') as warning,
            patch.object(QDialog, 'exec', new=accept),
            patch('app.config.get_data_dir', return_value=Path(self._tmp)),
            patch('app.invoices.ksef_submission.client_from_settings', return_value=object()),
            patch('app.invoices.ksef_submission.download_submitted_invoice', return_value='accepted.xml') as download,
            patch('app.invoices.ksef_submission.send_invoice_document') as send_to_ksef,
            patch('app.invoices.ksef_submission.refresh_invoice_submission') as refresh_ksef,
            patch('app.invoices.invoice_delivery.official_pdf', return_value=str(self.pdf)) as official,
            patch('app.email.email_actions.get_smtp_config_for_account',
                  return_value={'host': 'smtp.invalid', 'user': 'office@example.com'}),
            patch('app.email.email_actions._send_smtp_message', return_value=('sent', 'OK')) as smtp,
        ):
            page.btn_email_pdf.click()
            self.assertTrue(wait_until(lambda: page._ksef_send_worker is None and smtp.call_count == 3))
        warning.assert_not_called()
        download.assert_called_once()
        self.assertEqual(download.call_args.args[0], self.invoice)
        send_to_ksef.assert_not_called()
        refresh_ksef.assert_not_called()
        official.assert_called_once()
        self.assertEqual(official.call_args.args[0]['id'], self.invoice)
        messages = {str(call.args[2]['To']): call.args[2] for call in smtp.call_args_list}
        self.assertEqual(set(messages), {'invoices@client.com', *(buyer[2] for buyer in buyers)})
        for index, (invoice, (_, name, address, _)) in enumerate(zip(local_ids, buyers, strict=True), 2):
            message = messages[address]
            attachment, = message.iter_attachments()
            pdf = PdfReader(BytesIO(attachment.get_payload(decode=True)))
            text = ' '.join(' '.join(page.extract_text() for page in pdf.pages).split())
            self.assertIn(name, text)
            self.assertIn(f'FV/{index}', text)
            self.assertNotIn('KSeF', text)
            self.assertNotIn('KSeF', message.get_body().get_content())
            saved = get_invoice_by_id(invoice)
            self.assertEqual(saved['invoice_email_status'], 'sent')
            self.assertEqual(saved['invoice_email_mode'], 'local')
            self.assertIsNone(saved['ksef_numer'])
        self.assertFalse(get_invoice_by_id(pending)['invoice_email_status'])

    def test_worker_retries_a_local_pdf_without_loading_ksef_credentials(self):
        from app.worker import invoices_job

        invoice = create_manual_invoice('firma', self.company, self.positions, '2026-11-02', '2026-11-02', '2026-11-12')
        mark_exported([invoice], 1)
        local = {**delivery_plan([invoice], 1)[0], 'mode': 'local'}
        queue_deliveries([local], 1, self.account)
        with get_conn() as conn:
            conn.execute("UPDATE faktury SET invoice_email_status='failed_before_send' WHERE id=%s", (invoice,))

        with (
            patch('app.config.get_data_dir', return_value=Path(self._tmp)),
            patch('app.invoices.ksef_submission.client_from_settings') as ksef_client,
            patch('app.email.email_actions.get_smtp_config_for_account',
                  return_value={'host': 'smtp.invalid', 'user': 'office@example.com'}),
            patch('app.email.email_actions._send_smtp_message', return_value=('sent', 'OK')) as smtp,
        ):
            self.assertEqual(invoices_job(), {'queued': 1, 'sent': 1})
            self.assertEqual(invoices_job(), {'queued': 0, 'sent': 0})
        ksef_client.assert_not_called()
        smtp.assert_called_once()

    def test_replaced_delivery_plan_cannot_be_claimed_by_stale_renderer(self):
        from app.invoices import invoice_delivery as delivery
        plans = delivery_plan([self.invoice], 1)
        queue_deliveries(plans, 1, self.account)
        other_account = add_email_account_for_employee(1, 'other@example.com', 'imap.invalid', 993, 'smtp.invalid', 465, 'test-only')
        conn = get_conn()
        try:
            conn.execute('INSERT INTO pracownik_konto_email(pracownik_id,konto_id) VALUES (%s,%s)', (1, other_account))
            conn.commit()
        finally:
            conn.close()
        for replacement_account, recipient in ((self.account, 'new@client.com'), (other_account, 'invoices@client.com')):
            with self.subTest(sender=replacement_account, recipient=recipient):
                conn = get_conn()
                try:
                    conn.execute("UPDATE faktury SET invoice_email_status='failed_before_send' WHERE id=%s", (self.invoice,))
                    conn.execute("UPDATE firmy SET email_faktury=%s WHERE id=%s", ('invoices@client.com', self.company))
                    conn.commit()
                finally:
                    conn.close()
                queue_deliveries(plans, 1, self.account)
                def replace_plan(*args):
                    conn = get_conn()
                    try:
                        conn.execute("UPDATE faktury SET invoice_email_status='failed_before_send' WHERE id=%s", (self.invoice,))
                        conn.execute("UPDATE firmy SET email_faktury=%s WHERE id=%s", (recipient, self.company))
                        conn.commit()
                    finally:
                        conn.close()
                    queue_deliveries(delivery_plan([self.invoice], 1), 1, replacement_account)
                    return str(self.pdf)
                with patch('app.email.email_actions.get_smtp_config_for_account', return_value={'host':'smtp.invalid','user':'office@example.com'}), patch.object(delivery, 'official_pdf', side_effect=replace_plan), patch('app.email.email_actions._send_smtp_message') as smtp:
                    result = deliver_if_queued(self.invoice, 1, '/test/invoice.xml')
                smtp.assert_not_called()
                self.assertEqual(result['status'], 'uncertain')
                self.assertEqual(get_invoice_by_id(self.invoice)['invoice_email_status'], 'queued')

    def test_preview_skips_missing_address_and_sends_one_correct_pdf_per_company(self):
        civil = self.make_company('Spółka cywilna', forma_dzialalnosci='Spółka cywilna',
                                  email_faktury='billing@civil.example', adres_email='office@civil.example')
        missing = self.make_company('Firma bez adresu')
        second = create_manual_invoice('firma', civil, self.positions, '2026-11-02', '2026-11-02', '2026-11-11')
        skipped = create_manual_invoice('firma', missing, self.positions, '2026-11-03', '2026-11-03', '2026-11-12')
        for invoice, number in ((second, 'FV/2'), (skipped, 'FV/3')):
            update_invoice_draft(invoice, self.positions, numer=number, data_wystawienia='2026-11-02')
        mark_exported([second, skipped], 1)
        with get_conn() as conn:
            conn.execute("UPDATE faktury SET ksef_status='przyjeta', ksef_numer='KSEF-' || id WHERE id = ANY(%s)",
                         ([second, skipped],))

        def accept(dialog):
            table = dialog.findChild(QTableWidget)
            shown = {table.item(row, 0).text(): (table.item(row, 1).text(), table.item(row, 2).text(),
                                                table.item(row, 3).text()) for row in range(table.rowCount())}
            self.assertEqual(shown['FV/1'][:2], ('Client', 'invoices@client.com'))
            self.assertEqual(shown['FV/2'][:2], ('Spółka cywilna', 'billing@civil.example'))
            self.assertEqual(shown['FV/3'][:2], ('Firma bez adresu', '—'))
            self.assertIn('Podaj poprawny adres', shown['FV/3'][2])
            return QDialog.DialogCode.Accepted

        with patch.object(QDialog, 'exec', new=accept), \
                patch('app.db.dao_companies.get_partners') as partners:
            ready, sender = review_delivery(None, [self.invoice, skipped, second], 1, accepted_only=True)
        partners.assert_not_called()
        self.assertEqual([item['id'] for item in ready], [self.invoice, second])
        swapped = [{**ready[0], 'recipients': ready[1]['recipients']}, ready[1]]
        with self.assertRaisesRegex(ValueError, 'adres odbiorcy się zmienił'):
            queue_deliveries(swapped, 1, sender)
        self.assertFalse(get_invoice_by_id(self.invoice)['invoice_email_status'])
        self.assertFalse(get_invoice_by_id(second)['invoice_email_status'])

        queue_deliveries(ready, 1, sender)
        other_pdf = Path(self._tmp) / 'civil.pdf'
        writer = PdfWriter()
        writer.add_blank_page(width=220, height=297)
        writer.write(other_pdf)
        files = {self.invoice: self.pdf, second: other_pdf}
        deliveries = [
            (self.invoice, 'invoices@client.com'),
            (second, 'billing@civil.example'),
        ]
        with patch('app.email.email_actions.get_smtp_config_for_account',
                   return_value={'host': 'smtp.invalid', 'user': 'office@example.com'}), \
                patch('app.invoices.invoice_delivery.official_pdf', side_effect=lambda invoice, _: str(files[invoice['id']])), \
                patch('app.email.email_actions._send_smtp_message', return_value=('sent', 'OK')) as smtp:
            for invoice, _ in deliveries:
                self.assertEqual(deliver_if_queued(invoice, 1, '/test/invoice.xml')['status'], 'sent')
        self.assertEqual(smtp.call_count, 2)
        for (invoice, recipient), sent in zip(deliveries, smtp.call_args_list):
            message, recipients = sent.args[2:4]
            attachment, = message.iter_attachments()
            self.assertEqual(message['To'], recipient)
            self.assertEqual(recipients, [recipient])
            self.assertEqual(attachment.get_payload(decode=True), files[invoice].read_bytes())
        self.assertFalse(get_invoice_by_id(skipped)['invoice_email_status'])

    def test_stale_draft_read_cannot_edit_issued_invoice_or_allocations(self):
        from app.db import dao_invoices as dao
        draft = create_manual_invoice('firma', self.company, self.positions, '2026-11-01', '2026-11-01', '2026-11-10')
        original = get_invoice_by_id(draft)
        def issue_after_read(_):
            mark_exported([draft], 1)
            return original
        with patch.object(dao, 'get_invoice_by_id', side_effect=issue_after_read), patch.object(dao, '_sync_extra_service_allocations') as allocations, self.assertRaises(dao.InvoiceLockedError):
            update_invoice_draft(draft, [{**self.positions[0], 'cena_netto':999}], numer='CHANGED')
        allocations.assert_not_called()
        saved = get_invoice_by_id(draft)
        self.assertEqual(saved['kwota_netto'], original['kwota_netto'])
        self.assertEqual(saved['pozycje_json'], original['pozycje_json'])
        self.assertEqual(saved['eksportowana'], 1)

    def test_exemption_basis_survives_creation_edits_and_corrections(self):
        from app.db.dao_invoices import create_correction
        positions = [{**self.positions[0], 'vat':'zw'}]
        draft = create_manual_invoice('firma', self.company, positions, '2026-11-01', '2026-11-01', '2026-11-10', podstawa_zwolnienia='art. 113 ust. 1 ustawy o VAT')
        update_invoice_draft(draft, positions, numer='ZW/1')
        self.assertEqual(get_invoice_by_id(draft)['podstawa_zwolnienia'], 'art. 113 ust. 1 ustawy o VAT')
        update_invoice_draft(draft, positions, numer='ZW/1', podstawa_zwolnienia='art. 43 ustawy o VAT')
        mark_exported([draft], 1)
        correction = create_correction(draft, 'Zwrot')
        self.assertEqual(get_invoice_by_id(correction)['podstawa_zwolnienia'], 'art. 43 ustawy o VAT')

    def test_uncertain_delivery_is_persisted_and_not_retried(self):
        queue_deliveries(delivery_plan([self.invoice], 1), 1, self.account)
        config = {'host': 'smtp.invalid', 'user': 'office@example.com', 'port': 465, 'ssl': True, 'password': 'test-only'}
        smtp = Mock()
        smtp.send_message.side_effect = SMTPServerDisconnected('timeout after DATA')
        with patch('app.email.email_actions.get_smtp_config_for_account', return_value=config), \
             patch('app.invoices.invoice_delivery.official_pdf', return_value=str(self.pdf)), \
             patch('app.email.sent_copies.stage_copy', return_value=1), \
             patch('app.email.sent_copies.discard_reservation') as discard, \
             patch('app.email.email_actions.open_smtp', return_value=nullcontext(smtp)):
            self.assertEqual(deliver_if_queued(self.invoice, 1, '/test/invoice.xml')['status'], 'uncertain')
            self.assertEqual(deliver_if_queued(self.invoice, 1, '/test/invoice.xml')['status'], 'uncertain')
        smtp.send_message.assert_called_once()
        discard.assert_not_called()
        self.assertEqual(get_invoice_by_id(self.invoice)['invoice_email_status'], 'uncertain')

    def test_inability_to_connect_before_smtp_leaves_invoice_retryable(self):
        queue_deliveries(delivery_plan([self.invoice], 1), 1, self.account)
        config = {'host': 'smtp.invalid', 'user': 'office@example.com', 'port': 465, 'ssl': True, 'password': 'test-only'}
        smtp = Mock()
        smtp.send_message.return_value = {}
        with patch('app.email.email_actions.get_smtp_config_for_account', return_value=config), \
             patch('app.invoices.invoice_delivery.official_pdf', return_value=str(self.pdf)), \
             patch('app.email.sent_copies.stage_copy', return_value=1), \
             patch('app.email.sent_copies.discard_reservation') as discard, \
             patch('app.email.sent_copies.confirm_copy'), \
             patch('app.email.sent_copies.flush_copy', return_value=True), \
             patch('app.email.email_actions.open_smtp',
                   side_effect=[ConnectionRefusedError('SMTP unavailable'), nullcontext(smtp)]):
            result = deliver_if_queued(self.invoice, 1, '/test/invoice.xml')
            self.assertEqual(result['status'], 'failed_before_send')
            self.assertEqual(get_invoice_by_id(self.invoice)['invoice_email_status'], 'failed_before_send')
            self.assertEqual(deliver_if_queued(self.invoice, 1, '/test/invoice.xml')['status'], 'sent')
        discard.assert_called_once_with(1)
        smtp.send_message.assert_called_once()
        self.assertEqual(get_invoice_by_id(self.invoice)['invoice_email_status'], 'sent')

    def test_unread_assignments_are_deduplicated_and_notification_follows_moved_message(self):
        for name in ('INBOX','Clients'):
            save_folder(self.account,name,name,'.','')
            save_message_headers(self.account,get_folder_id(self.account,name),[self.header('1','<same@example.com>')])
        inbox=get_cached_messages(self.account,get_folder_id(self.account,'INBOX'))[0]
        set_employee_assignment([inbox['id']],1,True)
        self.assertEqual(count_unread_assigned_by_employee(self.account),{1:1})
        entries=[entry for entry in list_user_notifications(1) if entry['kind']=='email']
        self.assertEqual(len(entries),1)
        mark_deleted(self.account,'1',get_folder_id(self.account,'INBOX'))
        moved=resolve_assigned_message(1,entries[0]['target'])
        self.assertEqual(moved['server_name'],'Clients')
        other=self.make_employee()
        self.assertIsNone(resolve_assigned_message(other,entries[0]['target']))
        self.assertFalse([entry for entry in list_user_notifications(other) if entry['kind']=='email'])

    @staticmethod
    def header(uid,message_id,days=0):
        return {'uid':uid,'message_id':message_id,'sender':'sender@example.com','recipient':'office@example.com',
                'subject':'Message '+uid,'date':(datetime.now()-timedelta(days=days)).strftime('%Y-%m-%d %H:%M:%S'),
                'is_seen':False,'has_attachments':False}

    def test_initial_sync_downloads_full_two_year_bodies_in_every_folder(self):
        for name in ('INBOX','Clients'):save_folder(self.account,name,name,'.','')
        def headers(account,folder,**kwargs):
            self.assertEqual(kwargs['history_days'],730)
            return [self.header('1',f'<{folder}-new@example.com>',400),self.header('2',f'<{folder}-old@example.com>',800)]
        session=email_sync._Session(Mock(), self.account)
        session.conn.select.return_value=('OK',[b'1'])
        session.conn.response.return_value=('UIDVALIDITY',[None])
        session.conn.uid.side_effect=lambda *args:('OK',[(b'1 (UID 1 BODY[] {42}',b'From: sender@example.com\r\n\r\nFull body')])
        @contextmanager
        def shared(*args,**kwargs):yield session
        with patch.object(email_sync,'list_folders_from_imap_and_store',return_value=True), \
             patch.object(email_sync,'fetch_headers',side_effect=headers), \
             patch.object(email_sync,'backfill_refs',return_value=0), \
             patch.object(email_sync,'_shared_session',side_effect=shared), \
             patch('app.utils.saldeo_status.apply_saldeo_emails'):
            errors=email_sync.sync_requested_accounts([{'id':self.account}])
            self.assertEqual(errors,[])
            # An interrupted/restarted initial pass should reuse stored MIME bodies.
            set_setting(f'email_initial_sync_complete_{self.account}','0')
            session.conn.uid.reset_mock()
            errors=email_sync.sync_requested_accounts([{'id':self.account}])
            session.conn.uid.assert_not_called()
        self.assertEqual(errors,[])
        self.assertEqual(get_setting(f'email_initial_sync_complete_{self.account}'),'1')
        for name in ('INBOX','Clients'):
            rows=get_cached_messages(self.account,get_folder_id(self.account,name))
            recent=next(row for row in rows if row['uid']=='1')
            old=next(row for row in rows if row['uid']=='2')
            self.assertIn(b'Full body',load_raw_message(recent['id']))
            self.assertFalse(load_raw_message(old['id']))
        self.assertTrue(all(call.args[2]=='(BODY.PEEK[])' for call in session.conn.uid.call_args_list))
