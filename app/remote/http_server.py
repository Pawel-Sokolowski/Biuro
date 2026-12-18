"""Small private-office HTTPS host. Only the fixed /api/v1 routes are accepted."""
import base64
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import logging
import ssl
import socket
import threading

from app.remote import auth
from app.remote.secrets import safe_error
from app.remote.service import OfficeService, _limit
from app.remote.state import service_scope

MAX_BODY = 48*1024*1024
UI_FEATURES = ('contract_register_authorizations', 'dashboard_date_counts', 'saldeo_run_now', 'ezla_import_receipts',
               'mail_sidebar_snapshot', 'calendar_view_snapshot', 'checking_run_now', 'checking_request_status',
               'invoice_selection', 'bulk_mail_history', 'file_release', 'company_form_snapshot',
               'bulk_mail_document_deadline', 'bulk_mail_individual_delivery', 'document_reminders_bcc',
               'bank_invoice_paging', 'bank_invoice_account_lookup', 'platnik_link_review',
               'holiday_income_evidence', 'holiday_source_refresh',
               'holiday_worksheet_eligibility', 'holiday_partner_rows', 'platnik_gui_checks', 'platnik_gui_daily', 'platnik_receipt_plan',
               'platnik_information_plan',
               'saldeo_client_emails', 'annual_tax_checking', 'annual_document_limit_check',
               'annual_document_limit_activities', 'company_registers',
               'bulk_mail_signature', 'chat_page_snapshot', 'financial_reports')
logger = logging.getLogger(__name__)


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'Biuro'
    sys_version = ''

    def setup(self):
        super().setup()
        self.connection.settimeout(20)
        self._handled_request = False

    def log_message(self,*args):
        # Request headers and session tokens must never reach access logs.
        pass

    def _answer(self,status,value):
        data = json.dumps(value,ensure_ascii=False,allow_nan=False).encode()
        self.send_response(status)
        self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Content-Length',str(len(data)))
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        if status>=400:
            self.close_connection = True
            self.send_header('Connection','close')
        self.end_headers()
        self.wfile.write(data)

    def handle_one_request(self):
        # A new connection has a short handshake budget. An established
        # connection may stay idle longer so the desktop can reuse its TLS session.
        self.connection.settimeout(self.server.keepalive_timeout if self._handled_request else 5)
        super().handle_one_request()
        self._handled_request = True

    def do_GET(self):
        self._answer(405,{'message':'Użyj aplikacji Biuro.'})

    def do_POST(self):
        large_body = False
        try:
            self.connection.settimeout(20)
            public_routes = {'/api/v1/login','/api/v1/reset','/api/v1/redeem'}
            private_routes = {'/api/v1/session','/api/v1/logout','/api/v1/operations','/api/v1/jobs','/api/v1/files','/api/v1/download','/api/v1/enova/ezla',
                              '/api/v1/enova/ezla/confirm'}
            if self.path not in public_routes|private_routes:
                self._answer(404,{'message':'Nieznana operacja.'})
                return
            # Authenticate before allocating or parsing an upload body.
            service = self.server.office_service
            if self.path in private_routes:
                header = self.headers.get('Authorization','')
                if not header.startswith('Bearer '):
                    self._answer(401,{'message':'Zaloguj się do serwera biura.'})
                    return
                try:
                    token = header[7:]
                    actor = service.identity(token)
                except PermissionError:
                    self._answer(401,{'message':'Sesja wygasła. Zaloguj się ponownie.'})
                    return
            if self.headers.get('Transfer-Encoding') or self.headers.get('Content-Type','').split(';',1)[0]!='application/json':
                raise ValueError('Nieprawidłowy format żądania.')
            size = int(self.headers.get('Content-Length','0'))
            if len(self.headers.get_all('Content-Length',[]))!=1:
                raise ValueError('Nieprawidłowy rozmiar żądania.')
            limit = 16*1024 if self.path in public_routes else MAX_BODY
            if not 0<size<=limit:
                raise ValueError('Nieprawidłowy rozmiar żądania.')
            if size>1024*1024:
                large_body = self.server.large_bodies.acquire(blocking=False)
                if not large_body:
                    self._answer(429,{'message':'Trwają inne przesyłania plików. Spróbuj ponownie.'})
                    return
            raw = self.rfile.read(size)
            if len(raw)!=size:
                raise ValueError('Niepełne żądanie.')
            value = json.loads(raw)
            if not isinstance(value,dict):
                raise ValueError('Nieprawidłowe żądanie.')
            if self.path in ('/api/v1/reset','/api/v1/redeem'):
                email = value.get('email')
                if not isinstance(email,str) or not 1<=len(email)<=320:
                    raise ValueError('Podaj adres e-mail pracownika.')
                with service_scope():
                    from app.db.dao_conn import get_conn
                    with get_conn() as conn:
                        permitted = auth._attempt(conn,'reset-ip:'+self.client_address[0],20)
                    if not permitted:
                        raise ValueError('Zbyt wiele prób. Spróbuj ponownie później.')
                    if self.path.endswith('/reset'):
                        from app.utils.password_reset import reset_password,GENERIC_MESSAGE
                        ok,message = reset_password(email)
                        if not ok:
                            # SMTP error details and account configuration are server-local.
                            logger.warning('office_password_reset_not_sent')
                        result = {'message':GENERIC_MESSAGE}
                    else:
                        from app.utils.password_reset import redeem_password_reset
                        code,password = value.get('code'),value.get('password')
                        if not isinstance(code,str) or not 1<=len(code)<=128 or not isinstance(password,str):
                            raise ValueError('Podaj kod i nowe hasło.')
                        redeem_password_reset(email,code,password)
                        result = {'message':'Hasło zmienione. Zaloguj się nowym hasłem.'}
                self._answer(200,result)
                return
            if self.path=='/api/v1/login':
                try:
                    with service_scope():
                        result = auth.login(value.get('email'),value.get('password'),self.client_address[0],value.get('remember') is True)
                except PermissionError as error:
                    self._answer(401,{'message':str(error)})
                    return
                result['ui_authorization'] = auth.ui_authorization(result['employee_id'])
                result['ui_features'] = UI_FEATURES
                from app.version import BUILD_ID
                result['build_id'] = BUILD_ID
                self._answer(200,result)
                return
            if self.path=='/api/v1/session':
                from app.version import BUILD_ID, __version__
                result = {'employee_id':actor,'version':__version__,'ui_authorization':auth.ui_authorization(actor),
                          'ui_features':UI_FEATURES,'build_id':BUILD_ID}
            elif self.path=='/api/v1/logout':
                service.forget(token)
                result = {'ok':True}
            elif self.path=='/api/v1/enova/ezla':
                from app.integrations.ezla.enova_export import export_reports
                with service_scope():
                    result = export_reports(actor,value)
            elif self.path=='/api/v1/enova/ezla/confirm':
                from app.integrations.ezla.enova_export import record_import_receipts
                with service_scope():
                    result = record_import_receipts(actor,value)
            elif self.path=='/api/v1/operations':
                result = service.submit(token,value,actor=actor)
            elif self.path=='/api/v1/jobs':
                result = service.poll(token,value,actor=actor)
            elif self.path=='/api/v1/files':
                owner = auth.digest(token)
                if 'release' in value:
                    service.files.release(owner,value['release'])
                    result = {'ok': True}
                else:
                    data = base64.b64decode(value['data'],validate=True) if value.get('data') is not None else None
                    result = service.files.put(owner,value.get('name','plik'),data)
            elif self.path=='/api/v1/download':
                result = {'data':base64.b64encode(service.files.get(auth.digest(token),value)).decode('ascii')}
            else:
                self._answer(404,{'message':'Nieznana operacja.'})
                return
            self._answer(200,result)
        except (ValueError,KeyError,TypeError) as error:
            self._answer(400,{'message':safe_error(error)})
        except PermissionError as error:
            self._answer(403,{'message':safe_error(error)})
        except (BrokenPipeError,ConnectionResetError,TimeoutError):
            self.close_connection = True
        except Exception:
            logger.exception('office_http_request_failed')
            self._answer(500,{'message':'Błąd serwera biura. Sprawdź logi serwera.'})
        finally:
            if large_body:
                self.server.large_bodies.release()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self,address,service):
        self.office_service = service
        # Set by create_server(); None means plain HTTP for a local trial run.
        self.tls_context = None
        self.keepalive_timeout = _limit('BIO_API_IDLE_TIMEOUT',30,5,120)
        self.slots = threading.BoundedSemaphore(_limit('BIO_API_CONNECTIONS',128,16,512))
        self.large_bodies = threading.BoundedSemaphore(4)
        super().__init__(address,Handler)

    def process_request(self,request,client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request,client_address)
        except Exception:
            self.slots.release()
            raise

    def get_request(self):
        connection,address = super().get_request()
        connection.setsockopt(socket.IPPROTO_TCP,socket.TCP_NODELAY,1)
        connection.settimeout(10)
        if self.tls_context is None:
            return connection,address
        return self.tls_context.wrap_socket(connection,server_side=True,do_handshake_on_connect=False),address

    def process_request_thread(self,request,client_address):
        try:
            super().process_request_thread(request,client_address)
        finally:
            self.slots.release()


def _private_bind(host):
    """True when the listening address is loopback or RFC1918, never a public interface.

    Plain HTTP exposes every session and operation, so it is limited to the office LAN.
    A wildcard bind is rejected because the machine may also have a public adapter.
    """
    import ipaddress
    host = str(host or '').strip()
    if not host or host in ('0.0.0.0', '::', '*'):
        return False
    if host.casefold() == 'localhost':
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private


def create_server(host,port,certificate,private_key,directory,allow_plain_http=False):
    """Build the office server; TLS is the default and plain HTTP must be asked for.

    allow_plain_http is for a trial or local connection without a certificate: sessions
    and every operation then travel unencrypted over the network, so it is off unless
    BIO_API_ALLOW_PLAIN_HTTP=1 (server) or the client was started with --allow-plain-http.
    Even then the bind address must be loopback or a private LAN address.
    """
    context = None
    if certificate and private_key:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(certificate,private_key)
    elif not allow_plain_http:
        raise ValueError('Skonfiguruj certyfikat HTTPS i jego klucz prywatny na serwerze biura.')
    elif not _private_bind(host):
        # A public or wildcard address would publish the office over cleartext.
        raise ValueError('Połączenie HTTP bez certyfikatu jest dozwolone tylko w sieci lokalnej. '
                         'Ustaw adres nasłuchu na adres LAN serwera (np. 192.168.1.116), nie 0.0.0.0.')
    service = OfficeService(directory)
    try:
        server = Server((host,int(port)),service)
    except Exception:
        service.close()
        raise
    server.tls_context = context
    if context is None:
        logger.warning('office_http_plaintext_enabled address=%s port=%s',host,port)
    return server


def from_environment():
    import os
    from app.config import get_data_dir
    return create_server(os.getenv('BIO_API_BIND','0.0.0.0'),int(os.getenv('BIO_API_PORT','8443')),
                         os.getenv('BIO_API_CERT',''),os.getenv('BIO_API_TLS_KEY',''),get_data_dir(),
                         allow_plain_http=os.getenv('BIO_API_ALLOW_PLAIN_HTTP')=='1')


def start_configured():
    import os
    if os.getenv('BIO_API_ENABLED')!='1':
        return None
    server = from_environment()
    threading.Thread(target=server.serve_forever,name='office-https',daemon=True).start()
    return server


def main():
    from app.utils.env_config import ensure_encryption_key
    from app.db.schema import schema_is_current
    ensure_encryption_key()
    if not schema_is_current():
        raise ValueError('Najpierw zaktualizuj bazę na serwerze biura.')
    from app.security.bootstrap import needs_initial_admin
    if needs_initial_admin():
        raise ValueError('Utwórz pierwszego administratora lokalnie na serwerze (Biuro.exe --direct).')
    from app.diagnostics import configure_logging
    configure_logging()
    import os
    os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
    from PyQt6.QtWidgets import QApplication
    qt_application = QApplication.instance() or QApplication(['biuro-api'])
    server = from_environment()
    scheme = 'https' if server.tls_context is not None else 'http'
    logger.info('office_%s_started address=%s port=%s',scheme,*server.server_address)
    try:
        server.serve_forever()
    finally:
        server.office_service.close()
        server.server_close()
        qt_application.processEvents()
