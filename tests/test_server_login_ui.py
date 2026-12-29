"""Keyboard and recovery paths in the desktop sign-in dialog, without a live server."""
import os
import unittest
from unittest import mock

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QLineEdit

from app.remote import credential_store, login_ui


_app = QApplication.instance() or QApplication(['biuro-tests'])


class ServerLoginTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {'BIO_SERVER_URL': '', 'LOCALAPPDATA': ''}))
        self.settings = self.enterContext(mock.patch.object(login_ui, 'QSettings')).return_value
        self.credentials = self.enterContext(mock.patch.object(login_ui, 'credential_store'))
        self.credentials.read.return_value = None
        self.enterContext(mock.patch.object(login_ui, 'allow_plain_http', return_value=False))
        self.submit = self.enterContext(mock.patch.object(login_ui.CommandRunner, 'submit'))

    def show_login(self, server='', email=''):
        values = {'office_server': server, 'saved_email': email}
        self.settings.value.side_effect = lambda key, default=None, **options: values.get(key, default)
        self.dialog = login_ui.ServerLoginDialog()
        self.addCleanup(self.dialog.close)
        self.dialog.show()
        _app.processEvents()

    def test_return_guides_user_to_each_missing_field_then_submits_once(self):
        self.show_login()
        for field, value in ((self.dialog.server, 'biuro.example:8443'),
                             (self.dialog.email, 'user@example.org'),
                             (self.dialog.password, 'test password')):
            QTest.keyClick(self.dialog.focusWidget(), Qt.Key.Key_Return)
            self.submit.assert_not_called()
            self.assertIs(self.dialog.focusWidget(), field)
            self.assertTrue(self.dialog.status.text())
            self.assertEqual(self.dialog.status.text(), field.accessibleDescription())
            QTest.keyClicks(field, value)
            self.assertEqual(self.dialog.status.text(), '')

        QTest.keyClick(self.dialog.password, Qt.Key.Key_Return)
        QTest.keyClick(self.dialog.focusWidget(), Qt.Key.Key_Return)
        self.assertTrue(self.dialog.isVisible())
        self.submit.assert_called_once()
        for button in (self.dialog.connect_button, self.dialog.show_password,
                       self.dialog.reset_button, self.dialog.allow_http):
            self.assertFalse(button.isEnabled())
        self.assertEqual(self.dialog.password.text(), '')
        work, _, failed = self.submit.call_args.args
        with mock.patch.object(login_ui.OfficeClient, 'login') as login:
            work()
            login.assert_called_once_with('user@example.org', 'test password', self.dialog.remember.isChecked())
        failed(PermissionError('Dane logowania są nieprawidłowe.'))
        self.assertIs(self.dialog.focusWidget(), self.dialog.password)
        self.assertFalse(self.dialog.password.isUndoAvailable())
        self.assertEqual(self.dialog.password.text(), '')
        self.assertEqual(self.dialog.password.echoMode(), QLineEdit.EchoMode.Password)
        self.assertTrue(self.dialog.reset_button.isEnabled())
        self.assertEqual(self.dialog.status.text(), 'Dane logowania są nieprawidłowe.')

    def test_saved_account_starts_on_masked_password_and_preview_is_temporary(self):
        self.show_login('https://biuro.example', 'user@example.org')
        self.assertIs(self.dialog.focusWidget(), self.dialog.password)
        self.dialog.password.setText('test password')
        self.assertEqual(self.dialog.password.echoMode(), QLineEdit.EchoMode.Password)
        QTest.mousePress(self.dialog.show_password, Qt.MouseButton.LeftButton)
        self.assertEqual(self.dialog.password.echoMode(), QLineEdit.EchoMode.Normal)
        QTest.mouseRelease(self.dialog.show_password, Qt.MouseButton.LeftButton)
        self.assertEqual(self.dialog.password.echoMode(), QLineEdit.EchoMode.Password)

    def test_expired_session_restores_form_and_focus(self):
        self.credentials.read.return_value = 'expired'
        self.show_login('https://biuro.example', 'user@example.org')
        self.assertFalse(self.dialog.reset_button.isEnabled())
        _, _, failed = self.submit.call_args.args
        failed(PermissionError('Sesja wygasła.'))
        self.credentials.delete.assert_called_once_with('https://biuro.example')
        self.assertTrue(self.dialog.reset_button.isEnabled())
        self.assertIs(self.dialog.focusWidget(), self.dialog.password)

    def test_plain_http_requires_opt_in_before_session_lookup_or_login(self):
        self.show_login('HtTp://biuro.example', 'user@example.org')
        self.credentials.read.assert_not_called()
        self.assertIs(self.dialog.focusWidget(), self.dialog.server)
        self.assertIn('HTTPS', self.dialog.status.text())
        self.dialog.password.setText('test password')
        self.dialog.connect_button.click()
        self.submit.assert_not_called()
        self.dialog.allow_http.setChecked(True)
        self.assertEqual(self.dialog.status.text(), '')
        self.dialog.connect_button.click()
        self.submit.assert_called_once()

    def test_failure_to_forget_previous_session_warns_without_persisting_password(self):
        self.show_login('https://biuro.example', 'user@example.org')
        self.dialog.remember.setChecked(False)
        self.credentials.delete.side_effect = OSError()
        connection = mock.Mock(server='https://biuro.example', employee_id=5)
        with mock.patch.object(login_ui.QMessageBox, 'warning') as warning, mock.patch.object(login_ui, 'configure'):
            self.dialog.connected(connection, store=True)
        self.assertIn('nie usunął', warning.call_args.args[-1])
        self.credentials.save.assert_not_called()
        self.settings.setValue.assert_has_calls([
            mock.call('office_server', connection.server),
            mock.call('allow_plain_http', False),
            mock.call('saved_email', 'user@example.org'),
        ])
        self.assertEqual(self.settings.setValue.call_count, 3)

    def test_reset_requires_address_and_email_but_no_password(self):
        self.show_login('https://biuro.example')
        with mock.patch.object(login_ui.QInputDialog, 'getItem', return_value=('Wyślij kod na e-mail', True)) as choose:
            self.dialog.reset_button.click()
            choose.assert_not_called()
            self.assertIs(self.dialog.focusWidget(), self.dialog.email)
            QTest.keyClicks(self.dialog.email, 'user@example.org')
            self.dialog.reset_button.click()
        self.assertFalse(self.dialog.reset_button.isEnabled())
        self.assertFalse(self.dialog.connect_button.isEnabled())
        work, done, _ = self.submit.call_args.args
        with mock.patch.object(login_ui.OfficeClient, '_request', return_value={'message': 'Wysłano kod.'}) as request:
            done(work())
        request.assert_called_once_with('reset', {'email': 'user@example.org'}, authenticated=False)
        self.assertTrue(self.dialog.connect_button.isEnabled())
        self.assertEqual(self.dialog.status.text(), 'Wysłano kod.')


class CredentialRemovalTests(unittest.TestCase):
    def test_windows_delete_ignores_only_already_missing_credentials(self):
        with mock.patch.object(credential_store, 'os') as system, mock.patch.object(credential_store, 'ctypes') as api:
            system.name = 'nt'
            delete = api.WinDLL.return_value.CredDeleteW
            delete.return_value = True
            credential_store.delete_named('test')
            api.get_last_error.assert_not_called()
            delete.return_value = False
            api.get_last_error.return_value = 1168  # ERROR_NOT_FOUND
            credential_store.delete_named('test')
            api.get_last_error.return_value = 5  # ERROR_ACCESS_DENIED
            api.WinError.return_value = OSError()
            with self.assertRaises(OSError):
                credential_store.delete_named('test')
            api.WinError.assert_called_once_with(5)
