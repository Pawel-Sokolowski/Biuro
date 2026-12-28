"""Employee connection UI: server address, employee login, optional OS-held session."""
import os
from pathlib import Path
import sys
from PyQt6.QtCore import QEvent, QSettings, Qt, QTimer
from PyQt6.QtWidgets import (
    QCheckBox, QDialog, QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QMessageBox, QPushButton, QVBoxLayout,
)
from app.remote.client import OfficeClient, allow_plain_http, normalize_server
from app.remote import credential_store
from app.remote.state import configure
from app.utils.background import CommandRunner


def _saved_server_file():
    local_appdata = os.getenv('LOCALAPPDATA')
    if local_appdata:
        path = Path(local_appdata) / 'Biuro' / 'office-login.ini'
        return QSettings(str(path), QSettings.Format.IniFormat)
    return None


def _valid_address(value):
    address = str(value or '').strip()
    try:
        return normalize_server(address) if address else ''
    except ValueError:
        return ''


def _initial_server(settings: QSettings) -> tuple[str, bool]:
    plain_http = allow_plain_http()
    if saved := _valid_address(settings.value('office_server')):
        return saved, settings.value('allow_plain_http', plain_http, type=bool)
    local = _saved_server_file()
    if local is not None and (saved := _valid_address(local.value('Office/ServerUrl'))):
        return saved, local.value('Office/AllowPlainHttp', plain_http, type=bool)
    configured = _valid_address(os.getenv('BIO_SERVER_URL'))
    if configured or not getattr(sys, 'frozen', False):
        return configured, plain_http
    installed_path = Path(sys.executable).parent / 'office-server.ini'
    defaults = QSettings(str(installed_path), QSettings.Format.IniFormat)
    return _valid_address(defaults.value('Office/ServerUrl')), plain_http


class ServerLoginDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Biuro — połączenie z serwerem')
        self.setMinimumWidth(510)
        self.setObjectName('serverLogin')
        # Sign-in runs before the employee's appearance preferences are loaded.
        self.setStyleSheet("""
            QDialog#serverLogin { background: palette(window); }
            QDialog#serverLogin > QLineEdit, QDialog#serverLogin > QPushButton {
                background: palette(base); color: palette(text); border: 1px solid palette(mid);
                border-radius: 6px; padding: 5px 12px;
            }
            QDialog#serverLogin > QPushButton:hover { background: palette(midlight); }
            QDialog#serverLogin > QPushButton:pressed { background: palette(mid); }
            QDialog#serverLogin > QLineEdit:focus, QDialog#serverLogin > QPushButton:focus {
                border: 2px solid palette(highlight); padding: 4px 11px;
            }
            QDialog#serverLogin > QPushButton#reset {
                background: transparent; color: palette(link);
            }
            QDialog#serverLogin > QPushButton#reset:!focus { border-color: transparent; }
            QDialog#serverLogin > QPushButton#reset:enabled:hover { text-decoration: underline; }
            QDialog#serverLogin > QLineEdit:disabled { background: palette(window); }
            QDialog#serverLogin > QPushButton:disabled, QDialog#serverLogin > QPushButton#reset:disabled {
                background: palette(window); color: palette(mid);
            }
        """)
        self.pracownik_id = None
        self.connection = None
        self.runner = CommandRunner(self)
        self.settings = QSettings('Biuro', 'OfficeManager')
        server, plain_http = _initial_server(self.settings)
        # Retire the legacy saved-password mechanism without ever decrypting it.
        self.settings.remove('saved_password')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(12)
        title = QLabel('Zaloguj się do Biura')
        title.setStyleSheet('font-size: 15pt; font-weight: 600;')
        layout.addWidget(title)
        self.intro = QLabel()
        self.intro.setWordWrap(True)
        layout.addWidget(self.intro)
        form = QFormLayout()
        form.setSpacing(10)
        self.allow_http = QCheckBox('Zezwól na niezabezpieczone HTTP w sieci lokalnej')
        self.allow_http.setChecked(plain_http)
        self.allow_http.setToolTip('HTTP nie szyfruje haseł, sesji ani danych. Używaj wyłącznie w zaufanej sieci lokalnej.')
        self.server = QLineEdit(server)
        self.allow_http.toggled.connect(self._update_server_hint)
        self._update_server_hint(self.allow_http.isChecked())
        self.email = QLineEdit(str(self.settings.value('saved_email', '') or ''))
        self.email.setPlaceholderText('pracownik@biuro.pl')
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        for field in (self.server, self.email, self.password):
            field.setMinimumHeight(34)
            field.textEdited.connect(self._clear_feedback)
        self.show_password = QPushButton('Pokaż')
        self.show_password.setMinimumHeight(34)
        self.show_password.setAccessibleName('Pokaż hasło')
        self.show_password.setToolTip('Przytrzymaj, aby zobaczyć hasło.')
        self.show_password.setAccessibleDescription('Przytrzymaj spację, aby zobaczyć hasło.')
        self.show_password.pressed.connect(lambda: self.password.setEchoMode(QLineEdit.EchoMode.Normal))
        self.show_password.released.connect(self._mask_password)
        password_row = QHBoxLayout()
        password_row.addWidget(self.password, 1)
        password_row.addWidget(self.show_password)
        self.remember = QCheckBox('Zapamiętaj logowanie na tym komputerze')
        self.remember.setEnabled(os.name == 'nt')
        self.remember.setChecked(os.name == 'nt')
        if os.name != 'nt':
            self.remember.setToolTip('Zapamiętywanie sesji wymaga Menedżera poświadczeń Windows.')
        form.addRow('&Serwer biura', self.server)
        form.addRow('', self.allow_http)
        form.addRow('&E-mail', self.email)
        password_label = QLabel('&Hasło')
        password_label.setBuddy(self.password)
        form.addRow(password_label, password_row)
        form.addRow('', self.remember)
        layout.addLayout(form)
        self.status = QLabel('')
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.allow_http.toggled.connect(self._clear_feedback)
        actions = QHBoxLayout()
        self.connect_button = QPushButton('Połącz i zaloguj')
        self.connect_button.setDefault(True)
        self.connect_button.setStyleSheet("""
            QPushButton { background: #2563eb; color: white; font-weight: 600;
                          border: 2px solid transparent; border-radius: 6px; }
            QPushButton:hover { background: #1d4ed8; }
            QPushButton:pressed { background: #1e40af; }
            QPushButton:focus { border-color: palette(window-text); }
            QPushButton:disabled { background: palette(mid); color: palette(window-text); }
        """)
        self.connect_button.clicked.connect(self.connect_office)
        self.close_button = QPushButton('Zamknij')
        self.close_button.clicked.connect(self.reject)
        for button in (self.connect_button, self.close_button):
            button.setMinimumHeight(36)
        actions.addWidget(self.connect_button, 1)
        actions.addWidget(self.close_button)
        layout.addLayout(actions)
        self.reset_button = QPushButton('Nie pamiętam hasła / mam kod resetowania')
        self.reset_button.setObjectName('reset')
        self.reset_button.clicked.connect(self.reset_password)
        layout.addWidget(self.reset_button)
        self._focus_login()
        if self.server.text().strip():
            QTimer.singleShot(0, self.resume)

    def _new_connection(self, server):
        return OfficeClient(server, plain_http=self.allow_http.isChecked())

    def _update_server_hint(self, allow_http):
        self.intro.setText('HTTP nie szyfruje haseł, sesji ani danych. Używaj go tylko w zaufanej sieci lokalnej.'
                           if allow_http else 'Adres serwera biura otrzymasz od administratora.')
        self.server.setPlaceholderText('http://192.168.1.116:8443' if allow_http else 'https://serwer.biura:8443')
        self.server.setToolTip('HTTP nie szyfruje haseł, sesji ani danych.' if allow_http else '')

    def _focus_login(self):
        for field in (self.server, self.email, self.password):
            if field is self.password or not field.text().strip():
                field.setFocus()
                return

    def _mask_password(self):
        self.password.setEchoMode(QLineEdit.EchoMode.Password)

    def changeEvent(self, event):
        if event.type() == QEvent.Type.ActivationChange and not self.isActiveWindow():
            self._mask_password()
        super().changeEvent(event)

    def _clear_feedback(self):
        if not self.status.text():
            return
        self.status.clear()
        for field in (self.server, self.email, self.password):
            field.setAccessibleDescription('')

    def _invalid(self, field, message):
        self._clear_feedback()
        self.status.setText(message)
        field.setAccessibleDescription(message)
        field.setFocus()

    def _connection(self):
        address = self.server.text().strip()
        if not address:
            self._invalid(self.server, 'Wpisz adres serwera biura.')
            return None
        if not self.allow_http.isChecked() and address.lower().startswith('http://'):
            self._invalid(self.server, 'Użyj adresu HTTPS, np. https://serwer.biura:8443.')
            return None
        try:
            return self._new_connection(address)
        except ValueError as error:
            self._invalid(self.server, str(error))
            return None

    def busy(self, value):
        self._mask_password()
        # A second Enter during login must not activate the remaining Close button.
        self.close_button.setAutoDefault(not value)
        for widget in (self.server, self.email, self.password, self.show_password,
                       self.connect_button, self.reset_button, self.allow_http):
            widget.setEnabled(not value)
        self.remember.setEnabled(not value and os.name == 'nt')

    def resume(self):
        connection = self._connection()
        if connection is None:
            return
        try:
            token = credential_store.read(connection.server)
        except (ValueError, OSError):
            return
        if not token:
            return
        self.busy(True)
        self.status.setText('Łączenie z serwerem biura…')
        def work():
            connection.resume(token)
            return connection
        self.runner.submit(work,lambda result:self.connected(result,False),self.resume_failed)

    def resume_failed(self, error):
        self.busy(False)
        self.status.setText('Zaloguj się ponownie, aby połączyć się z biurem.')
        self._focus_login()
        if isinstance(error, PermissionError):
            try:
                credential_store.delete(normalize_server(self.server.text()))
            except (ValueError, OSError):
                self.status.setText('Nie udało się usunąć zapisanej sesji z systemu Windows. Zaloguj się ponownie.')

    def connect_office(self):
        connection = self._connection()
        if connection is None:
            return
        email = self.email.text().strip()
        if not email:
            self._invalid(self.email, 'Wpisz adres e-mail pracownika.')
            return
        password = self.password.text()
        if not password:
            self._invalid(self.password, 'Wpisz hasło.')
            return
        # setText also clears the undo history. A rejected or interrupted
        # attempt must not leave the submitted password available for preview.
        self.password.setText('')
        remember = self.remember.isChecked()
        self.busy(True)
        self.status.setText('Sprawdzanie logowania na serwerze…')
        def work():
            connection.login(email,password,remember)
            return connection
        self.runner.submit(work,lambda result:self.connected(result,True),self.failed)

    def connected(self, connection, store):
        self.connection = connection
        self.pracownik_id = connection.employee_id
        self.settings.setValue('office_server',connection.server)
        self.settings.setValue('allow_plain_http',self.allow_http.isChecked())
        self.settings.setValue('saved_email',self.email.text().strip())
        local = _saved_server_file()
        if local is not None:
            local.setValue('Office/ServerUrl', connection.server)
            local.setValue('Office/AllowPlainHttp', self.allow_http.isChecked())
            local.sync()
        if store:
            try:
                if self.remember.isChecked():
                    credential_store.save(connection.server,connection.token)
                else:
                    credential_store.delete(connection.server)
            except OSError:
                if self.remember.isChecked():
                    QMessageBox.information(self, 'Logowanie',
                                            'Połączono. Windows nie pozwolił zapamiętać sesji. '
                                            'Przy następnym uruchomieniu zaloguj się ponownie.')
                else:
                    QMessageBox.warning(self, 'Logowanie',
                                        'Połączono, ale Windows nie usunął poprzedniej sesji. '
                                        'Usuń ją w Menedżerze poświadczeń Windows.')
        self.settings.sync()
        self.password.setText('')
        configure(connection)
        self.accept()

    def reset_password(self):
        connection = self._connection()
        if connection is None:
            return
        email = self.email.text().strip()
        if not email:
            self._invalid(self.email, 'Wpisz adres e-mail pracownika.')
            return
        action,ok = QInputDialog.getItem(self,'Reset hasła','Wybierz:',
                                        ['Wyślij kod na e-mail','Mam kod — ustaw nowe hasło'],0,False)
        if not ok:
            return
        payload = {'email':email}
        route = 'reset'
        if action.startswith('Mam kod'):
            code,ok = QInputDialog.getText(self,'Kod resetowania','Jednorazowy kod z wiadomości:')
            if not ok:
                return
            password,ok = QInputDialog.getText(self,'Nowe hasło','Co najmniej 10 znaków:',QLineEdit.EchoMode.Password)
            if not ok:
                return
            route = 'redeem'
            payload.update(code=code.strip(),password=password)
        self.busy(True)
        self.status.setText('Wysyłanie prośby o kod…' if route == 'reset' else 'Zmienianie hasła…')
        def done(result):
            self.busy(False)
            self.status.setText(result['message'])
            if route == 'redeem':
                self.password.setText('')
                self.password.setFocus()
            else:
                self.reset_button.setFocus()
        self.runner.submit(lambda:connection._request(route,payload,authenticated=False),done,self.failed)

    def failed(self, error):
        self.busy(False)
        message = str(error) if isinstance(error, (ValueError, PermissionError)) else (
            'Nie udało się połączyć z serwerem biura.'
        )
        self.status.setText(message)
        self._focus_login()
