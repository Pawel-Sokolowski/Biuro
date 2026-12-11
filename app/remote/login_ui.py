"""Employee connection UI: server address, employee login, optional OS-held session."""
import os
from pathlib import Path
import sys
from PyQt6.QtCore import QSettings,QTimer
from PyQt6.QtWidgets import (QCheckBox,QDialog,QFormLayout,QHBoxLayout,QLabel,QLineEdit,
                             QMessageBox,QPushButton,QVBoxLayout,QInputDialog)
from app.remote.client import OfficeClient,allow_plain_http,normalize_server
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
    def __init__(self,parent=None):
        super().__init__(parent)
        self.setWindowTitle('Biuro — połączenie z serwerem')
        self.setMinimumWidth(490)
        self.pracownik_id = None
        self.connection = None
        self.runner = CommandRunner(self)
        self.settings = QSettings('Biuro','OfficeManager')
        server, plain_http = _initial_server(self.settings)
        # Retire the legacy saved-password mechanism without ever decrypting it.
        self.settings.remove('saved_password')
        layout = QVBoxLayout(self)
        intro = QLabel('Połącz się z serwerem swojego biura. Dane dostępu do usług pozostają na serwerze.')
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.allow_http = QCheckBox('Zezwól na niezabezpieczone HTTP w sieci lokalnej (bez certyfikatu)')
        self.allow_http.setChecked(plain_http)
        self.allow_http.setToolTip('HTTP nie szyfruje haseł, sesji ani danych. Używaj wyłącznie w zaufanej sieci lokalnej.')
        layout.addWidget(self.allow_http)
        form = QFormLayout()
        self.server = QLineEdit(server)
        self.allow_http.toggled.connect(self._update_server_hint)
        self._update_server_hint(self.allow_http.isChecked())
        self.email = QLineEdit(str(self.settings.value('saved_email','') or ''))
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.remember = QCheckBox('Zapamiętaj logowanie na tym komputerze')
        self.remember.setEnabled(os.name=='nt')
        self.remember.setChecked(os.name=='nt')
        if os.name!='nt':
            self.remember.setToolTip('Zapamiętywanie sesji wymaga Menedżera poświadczeń Windows.')
        form.addRow('Serwer biura:',self.server)
        form.addRow('E-mail:',self.email)
        form.addRow('Hasło:',self.password)
        form.addRow(self.remember)
        layout.addLayout(form)
        self.status = QLabel('')
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        actions = QHBoxLayout()
        self.connect_button = QPushButton('Połącz i zaloguj')
        self.connect_button.clicked.connect(self.connect_office)
        close = QPushButton('Zamknij')
        close.clicked.connect(self.reject)
        actions.addWidget(self.connect_button)
        actions.addWidget(close)
        layout.addLayout(actions)
        reset = QPushButton('Nie pamiętam hasła / mam kod resetowania')
        reset.clicked.connect(self.reset_password)
        layout.addWidget(reset)
        self.password.returnPressed.connect(self.connect_office)
        if self.server.text():
            QTimer.singleShot(0,self.resume)

    def _new_connection(self, server):
        return OfficeClient(server, plain_http=self.allow_http.isChecked())

    def _update_server_hint(self, allow_http):
        self.server.setPlaceholderText('http://192.168.1.116:8443' if allow_http else 'https://serwer.biura:8443')
        self.server.setToolTip('HTTP nie szyfruje haseł, sesji ani danych.' if allow_http else '')

    def busy(self,value):
        for widget in (self.server,self.email,self.password,self.connect_button,self.remember,self.allow_http):
            widget.setEnabled(not value and (widget is not self.remember or os.name=='nt'))

    def resume(self):
        try:
            server = normalize_server(self.server.text())
            token = credential_store.read(server)
            if not token:
                return
            connection = self._new_connection(server)
        except (ValueError,OSError):
            return
        self.busy(True)
        self.status.setText('Łączenie z serwerem biura…')
        def work():
            connection.resume(token)
            return connection
        self.runner.submit(work,lambda result:self.connected(result,False),self.resume_failed)

    def resume_failed(self,error):
        self.busy(False)
        self.status.setText('Zaloguj się ponownie, aby połączyć się z biurem.')
        if isinstance(error,PermissionError):
            try:
                credential_store.delete(normalize_server(self.server.text()))
            except (ValueError,OSError):
                pass

    def connect_office(self):
        try:
            connection = self._new_connection(self.server.text())
            email,password,remember = self.email.text().strip(),self.password.text(),self.remember.isChecked()
            if not email or not password:
                raise ValueError('Podaj e-mail i hasło pracownika.')
        except ValueError as error:
            QMessageBox.warning(self,'Logowanie',str(error))
            return
        self.busy(True)
        self.status.setText('Sprawdzanie logowania na serwerze…')
        def work():
            connection.login(email,password,remember)
            return connection
        self.runner.submit(work,lambda result:self.connected(result,True),self.failed)

    def connected(self,connection,store):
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
                QMessageBox.information(self,'Logowanie','Połączono. Windows nie pozwolił zapamiętać sesji; po zamknięciu programu zaloguj się ponownie.')
        self.settings.sync()
        self.password.clear()
        configure(connection)
        self.accept()

    def reset_password(self):
        try:
            connection = self._new_connection(self.server.text())
            email = self.email.text().strip()
            if not email:
                raise ValueError('Najpierw wpisz adres e-mail pracownika.')
        except ValueError as error:
            QMessageBox.warning(self,'Reset hasła',str(error))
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
        def done(result):
            self.busy(False)
            self.status.setText(result['message'])
        self.runner.submit(lambda:connection._request(route,payload,authenticated=False),done,self.failed)

    def failed(self,error):
        self.busy(False)
        self.status.setText(str(error) if isinstance(error,(ValueError,PermissionError)) else 'Nie udało się połączyć z serwerem biura.')
