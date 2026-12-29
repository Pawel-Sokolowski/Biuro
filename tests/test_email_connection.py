import os
import smtplib
import ssl
import unittest
from unittest import mock

from cryptography.fernet import Fernet

from app.email import email_connection as ec
from app.email.email_storage import get_email_accounts_for_employee, get_known_uids
from tests.base import DbTestCase


class SecurityTests(unittest.TestCase):
    def test_account_editor_warns_for_either_unencrypted_connection(self):
        from app.admin.settings.email_settings import AccountDialog
        dialog = AccountDialog()
        self.addCleanup(dialog.close)
        self.assertTrue(dialog.security_warning.isHidden())
        dialog.cb_imap.setCurrentText(ec.SECURITY_NONE)
        self.assertFalse(dialog.security_warning.isHidden())
        dialog.cb_smtp.setCurrentText(ec.SECURITY_NONE)
        dialog.cb_imap.setCurrentText(ec.SECURITY_STARTTLS)
        self.assertFalse(dialog.security_warning.isHidden())
        dialog.cb_smtp.setCurrentText(ec.SECURITY_SSL)
        self.assertTrue(dialog.security_warning.isHidden())

    def test_normalize(self):
        self.assertEqual(ec.normalize_security("SSL/TLS"), ec.SECURITY_SSL)
        self.assertEqual(ec.normalize_security("starttls"), ec.SECURITY_STARTTLS)
        self.assertEqual(ec.normalize_security("Brak"), ec.SECURITY_NONE)

    def test_missing_modes_use_verified_tls_and_secure_default_ports(self):
        for mode in (None, '', '  '):
            with self.subTest(mode=mode), mock.patch('imaplib.IMAP4_SSL') as imap, mock.patch('smtplib.SMTP_SSL') as smtp:
                ec.open_imap('mail.example', 0, mode, 'user', 'test')
                ec.open_smtp('mail.example', 0, mode, 'user', 'test')
                self.assertEqual(imap.call_args.args, ('mail.example', 993))
                self.assertEqual(smtp.call_args.args, ('mail.example', 465))
                for context in (imap.call_args.kwargs['ssl_context'], smtp.call_args.kwargs['context']):
                    self.assertTrue(context.check_hostname)
                    self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def test_starttls_failure_never_attempts_login(self):
        for factory, connect in (('imaplib.IMAP4', ec.open_imap), ('smtplib.SMTP', ec.open_smtp)):
            with self.subTest(factory=factory), mock.patch(factory) as server:
                server.return_value.starttls.side_effect = ssl.SSLError('TLS refused')
                with self.assertRaises(ssl.SSLError):
                    connect('mail.example', 0, 'STARTTLS', 'user', 'test')
                server.return_value.login.assert_not_called()

    def test_imap_refreshes_authenticated_capabilities_from_last_reply(self):
        with mock.patch('imaplib.IMAP4_SSL') as server:
            conn = server.return_value
            conn.capabilities = ('IMAP4REV1', 'AUTH=PLAIN')
            conn.capability.return_value = ('OK', [b'IMAP4rev1', b'IMAP4rev1 Move uidplus'])
            ec.open_imap('mail.example', 993, 'SSL/TLS', 'user', 'test')
        self.assertEqual(conn.method_calls, [mock.call.login('user', 'test'), mock.call.capability()])
        self.assertEqual(conn.capabilities, ('IMAP4REV1', 'MOVE', 'UIDPLUS'))

    def test_bad_capability_reply_does_not_replace_imap_cache(self):
        for reply in (('NO', [b'MOVE']), ('OK', []), ('OK', [None]), ('OK', [b''])):
            with self.subTest(reply=reply), mock.patch('imaplib.IMAP4_SSL') as server:
                server.return_value.capabilities = ('IMAP4REV1',)
                server.return_value.capability.return_value = reply
                conn = ec.open_imap('mail.example', 993, 'SSL/TLS', 'user', 'test')
                self.assertEqual(conn.capabilities, ('IMAP4REV1',))

    def test_imap_starttls(self):
        with mock.patch("imaplib.IMAP4") as plain:
            conn = ec.open_imap("h", 143, "STARTTLS", "u", "p", 5)
        plain.return_value.starttls.assert_called_once()
        plain.return_value.login.assert_called_once_with("u", "p")
        self.assertIs(conn, plain.return_value)

    def test_imap_ssl_and_none(self):
        with mock.patch("imaplib.IMAP4_SSL") as ssl_cls:
            ec.open_imap("h", 993, "SSL/TLS", "u", "p", 5)
        ssl_cls.assert_called_once()
        with mock.patch("imaplib.IMAP4") as plain:
            ec.open_imap("h", 143, "Brak", "u", "p", 5)
        plain.return_value.starttls.assert_not_called()

    def test_smtp_modes(self):
        with mock.patch("smtplib.SMTP") as smtp:
            ec.open_smtp("h", 587, "STARTTLS", "u", "p", 5)
            smtp.return_value.starttls.assert_called_once()
        with mock.patch("smtplib.SMTP") as smtp:
            ec.open_smtp("h", 25, "Brak", "u", "p", 5)
            smtp.return_value.starttls.assert_not_called()
        with mock.patch("smtplib.SMTP_SSL") as smtp_ssl:
            ec.open_smtp("h", 465, "SSL/TLS", "u", "p", 5)
            smtp_ssl.assert_called_once()

    def test_check_reports_error(self):
        with mock.patch.object(ec, "open_imap", side_effect=OSError("boom")):
            ok, msg = ec.check_imap({"serwer_imap": "h", "haslo": "x"})
        self.assertFalse(ok)
        self.assertTrue(msg)
        self.assertNotIn("boom", msg)

    def test_smtp_check_distinguishes_connection_from_login(self):
        account = {'serwer_smtp': 'mail.example', 'email': 'user'}
        with mock.patch('smtplib.SMTP_SSL') as server:
            ok, msg = ec.check_smtp(account)
            self.assertTrue(ok)
            server.return_value.login.assert_not_called()
            self.assertIn('bez logowania', msg)
            ok, msg = ec.check_smtp(dict(account, haslo='test'))
            self.assertTrue(ok)
            server.return_value.login.assert_called_once_with('user', 'test')
            self.assertIn('zalogowano', msg)

    def test_smtp_errors_hide_exception_text_and_preserve_retry_status(self):
        from app.email import email_actions
        cfg = dict(user='mail@example.org', display_name='Office', host='mail.example', port=465,
                   ssl='SSL/TLS', password='test')
        cases = (
            ('config', ValueError('private-details'), 'failed_before_send'),
            ('connect', smtplib.SMTPAuthenticationError(535, b'private-details'), 'failed_before_send'),
            ('connect', ssl.SSLError('private-details'), 'failed_before_send'),
            ('send', smtplib.SMTPDataError(554, b'private-details'), 'failed_before_send'),
            ('send', smtplib.SMTPServerDisconnected('private-details'), 'uncertain'),
        )
        for step, error, expected in cases:
            with (
                self.subTest(step=step, error=type(error).__name__),
                mock.patch.object(email_actions, 'get_smtp_config_for_account', return_value=cfg) as config,
                mock.patch.object(email_actions, 'open_smtp') as connect,
            ):
                send = connect.return_value.__enter__.return_value.send_message
                {'config': config, 'connect': connect, 'send': send}[step].side_effect = error
                status, info = email_actions.send_email_smtp_outcome(1, ['to@example.org'], 'Subject', 'Body')
                self.assertEqual(status, expected)
                self.assertTrue(info)
                self.assertNotIn('private-details', info)
                self.assertNotIn('Traceback', info)

    def test_sending_and_testing_use_the_same_smtp_default_port(self):
        from app.email import email_actions
        for mode, port in (('SSL/TLS', 465), ('STARTTLS', 587), ('Brak', 25)):
            with self.subTest(mode=mode), mock.patch.object(
                email_actions, 'get_account_info', return_value={'ssl_smtp': mode}
            ), mock.patch.object(email_actions, 'decrypt_password', return_value=''):
                self.assertEqual(email_actions.get_smtp_config_for_account(1)['port'], port)

    def test_smtp_login_failure_identifies_the_sending_account(self):
        from smtplib import SMTPAuthenticationError
        message = ec.describe_error(SMTPAuthenticationError(535, b'Incorrect authentication data'))
        self.assertIn('535', message)
        self.assertIn('konta nadawczego', message)


class AccessTests(DbTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"BIO_ENCRYPTION_KEY": Fernet.generate_key().decode()})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_new_account_visible_only_after_assignment(self):
        from app.admin.global_settings_logic import GlobalSettingsLogic

        logic = GlobalSettingsLogic()
        acc = logic.add_email_account("a@x.pl", "imap.x.pl", "smtp.x.pl", "haslo")
        self.assertEqual(get_email_accounts_for_employee(1), [])
        logic.set_account_employees(acc, [1])
        self.assertEqual([a["id"] for a in get_email_accounts_for_employee(1)], [acc])
        self.assertEqual(logic.get_account_employee_ids(acc), [1])
        logic.set_account_employees(acc, [])
        self.assertEqual(get_email_accounts_for_employee(1), [])

    def test_known_uids_empty(self):
        self.assertEqual(get_known_uids(1, 1), set())

    def test_access_button_saves_selected_employee(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtWidgets import QApplication, QDialog, QPushButton

        from app.admin.global_settings_logic import GlobalSettingsLogic
        from app.admin.settings import email_settings as es

        _app = QApplication.instance() or QApplication(["biuro-tests"])
        acc = GlobalSettingsLogic().add_email_account("b@x.pl", "i", "s", "haslo")
        page = es.EmailSettings()
        page.table.selectRow(0)

        def fake_exec(dlg):
            dlg.list.item(0).setCheckState(Qt.CheckState.Checked)
            return QDialog.DialogCode.Accepted

        with mock.patch.object(es.EmployeeAccessDialog, "exec", fake_exec):
            next(b for b in page.findChildren(QPushButton) if b.text() == "Dostęp pracowników").click()
        self.assertEqual(GlobalSettingsLogic().get_account_employee_ids(acc), [1])
        self.assertEqual([a["id"] for a in get_email_accounts_for_employee(1)], [acc])


if __name__ == "__main__":
    unittest.main()
