"""HTTPS-only desktop transport with a revocable user session, never DB credentials."""
from pathlib import Path
import threading
import logging
import time
from urllib.parse import urlsplit

import requests
from app.remote.codec import encode,decode


class OfficeRequestRejected(ValueError):
    """The office returned a definitive HTTP rejection."""


class OfficeConnectionLost(ValueError):
    """The client could not confirm the result of an HTTPS request."""


class OfficePermissionDenied(PermissionError):
    """The office refused a session or operation."""


def normalize_server(value):
    value = str(value).strip().rstrip('/')
    if '://' not in value:
        value = 'https://' + value
    parsed = urlsplit(value)
    if parsed.scheme not in ('https','http') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('Podaj adres serwera biura, bez loginu i hasła.')
    # Keep paths and hostnames intact, but use the parser's lower-case scheme
    # for transport selection, the HTTP opt-in check and session lookup.
    return parsed.geturl()


def allow_plain_http():
    """The desktop accepts an http:// office only when explicitly started that way."""
    import os
    import sys
    return os.getenv('BIO_ALLOW_PLAIN_HTTP')=='1' or '--allow-plain-http' in sys.argv


class OfficeClient:
    def __init__(self,server,*,verify=True,plain_http=None):
        self.server = normalize_server(server)
        self.plain_http = allow_plain_http() if plain_http is None else plain_http
        if self.server.startswith('http://') and not self.plain_http:
            raise ValueError('Połączenie bez certyfikatu wymaga uruchomienia z parametrem --allow-plain-http.')
        if verify is False:
            raise ValueError('Weryfikacja certyfikatu serwera jest wymagana.')
        self.verify = verify
        self.token = None
        self.employee_id = None
        self._ui_authorization = None
        self.server_features = frozenset()
        self.server_build_id = None
        # Leave server capacity for foreground actions and other sessions.
        self._operation_slots = threading.BoundedSemaphore(3)
        self._background_slots = threading.BoundedSemaphore(2)
        self._idle_sessions = []
        self._session_generation = 0
        self._sessions_lock = threading.Lock()

    def _request(self,path,payload=None,*,authenticated=True):
        started = time.perf_counter()
        try:
            return self._perform_request(path,payload,authenticated=authenticated)
        finally:
            duration = time.perf_counter()-started
            # Identifiers only: never arguments, URLs, session tokens or firm data.
            operation = '-'
            if path=='operations' and isinstance(payload,dict):
                from app.remote.operations import OPERATIONS
                candidate = payload.get('operation')
                if candidate in OPERATIONS:
                    operation = candidate
            route = path if path in ('operations','jobs','login','session','files','download','logout','reset','redeem') else '-'
            from app.remote.performance import record_request
            record_request(route,operation,duration)
            if duration >= .25:
                logging.getLogger(__name__).info(
                    'office_request_slow route=%s operation=%s duration=%.3f main_thread=%s',
                    route,operation,duration,threading.current_thread() is threading.main_thread())

    def _new_session(self):
        import ssl
        if self.server.startswith('http://'):
            # Plain HTTP trial connection: there is no certificate to verify.
            session = requests.Session()
            session.mount('http://',requests.adapters.HTTPAdapter(pool_maxsize=4))
            return session
        context = ssl.create_default_context(cafile=self.verify if isinstance(self.verify,str) else None)

        class OfficeTLS(requests.adapters.HTTPAdapter):
            def build_connection_pool_key_attributes(adapter,request,verify,cert=None):
                host,options = super().build_connection_pool_key_attributes(request,verify,cert)
                options['ssl_context'] = context
                return host,options

        session = requests.Session()
        session.mount('https://',OfficeTLS())
        return session

    def _post(self, path, payload, headers):
        # QRunnable may use a fresh Python thread state on the same Qt thread.
        # Reuse an exclusively borrowed session across jobs irrespective of that state.
        with self._sessions_lock:
            generation = self._session_generation
            session = self._idle_sessions.pop() if self._idle_sessions else None
        if session is None:
            session = self._new_session()
        try:
            response = session.post(self.server+'/api/v1/'+path,json=payload or {},headers=headers,
                                    verify=self.verify,timeout=(10,35),allow_redirects=False)
        except BaseException:
            session.close()
            raise
        with self._sessions_lock:
            if generation == self._session_generation and len(self._idle_sessions) < 4:
                self._idle_sessions.append(session)
                return response
        session.close()
        return response

    def _perform_request(self,path,payload=None,*,authenticated=True):
        headers = {'Accept':'application/json'}
        if authenticated:
            if not self.token:
                raise PermissionError('Zaloguj się do serwera biura.')
            headers['Authorization'] = 'Bearer ' + self.token
        try:
            response = self._post(path, payload, headers)
        except requests.exceptions.SSLError:
            raise ValueError('Nie można potwierdzić certyfikatu serwera biura. Sprawdź adres i zaufany certyfikat HTTPS.') from None
        except requests.RequestException:
            raise OfficeConnectionLost('Brak połączenia z serwerem biura.') from None
        if response.status_code in (502, 503, 504):
            raise OfficeConnectionLost('Nie udało się potwierdzić odpowiedzi serwera biura.')
        if 300<=response.status_code<400:
            raise ValueError('Serwer nie może przekierowywać logowania ani sesji.')
        try:
            value = response.json()
        except ValueError:
            raise ValueError('Nieprawidłowa odpowiedź serwera biura.') from None
        if response.status_code==401:
            self.token = None
            self._ui_authorization = None
            raise OfficePermissionDenied(value.get('message','Sesja wygasła. Zaloguj się ponownie.'))
        if response.status_code==403:
            raise OfficePermissionDenied(value.get('message','Brak uprawnień.'))
        if response.status_code>=400:
            raise OfficeRequestRejected(value.get('message','Operacja na serwerze nie powiodła się.'))
        return value

    def close(self):
        with self._sessions_lock:
            sessions, self._idle_sessions = self._idle_sessions, []
            self._session_generation += 1
        for session in sessions:
            session.close()

    def login(self,email,password,remember=False):
        result = self._request('login',{'email':email,'password':password,'remember':bool(remember)},authenticated=False)
        self.token,self.employee_id = result['token'],result['employee_id']
        self._ui_authorization = result.get('ui_authorization')
        self.server_features = frozenset(result.get('ui_features') or ())
        self.server_build_id = result.get('build_id')
        return self.employee_id

    def resume(self,token):
        self.token = token
        result = self._request('session')
        self.employee_id = result['employee_id']
        self._ui_authorization = result.get('ui_authorization')
        self.server_features = frozenset(result.get('ui_features') or ())
        self.server_build_id = result.get('build_id')
        return self.employee_id

    def logout(self):
        try:
            if self.token:
                self._request('logout')
        finally:
            self.token,self.employee_id = None,None
            self._ui_authorization = None
            self.server_features = frozenset()
            self.server_build_id = None

    def _file(self,path,mode):
        path = Path(path)
        data = path.read_bytes() if mode=='input' else None
        import base64
        return self._request('files',{'name':path.name,'data':base64.b64encode(data).decode() if data is not None else None})

    def release_files(self, references):
        if references and 'file_release' in self.server_features:
            try:
                self._request('files', {'release': list(references)})
            except (ValueError, PermissionError):
                logging.getLogger(__name__).warning('office_file_release_failed')

    def upload_campaign_attachments(self, paths):
        uploaded = []
        try:
            for path in paths:
                uploaded.append(self._file(path, 'input'))
        except Exception:
            self.release_files(uploaded)
            raise
        return tuple(uploaded)

    def _ui_permission(self,operation,args,kwargs):
        prefix = 'app.security.authorization.'
        snapshot = self._ui_authorization
        if not self.token or snapshot is None or not operation.startswith(prefix):
            return False,None
        name = operation[len(prefix):]
        if name not in ('is_administrator','get_permissions','allowed_tabs','can','can_manage_invoices'):
            return False,None
        values = dict(zip(('pracownik_id','permission'),args))
        values.update(kwargs or {})
        if values.get('pracownik_id') != self.employee_id:
            return False,None
        if name=='is_administrator':
            return True,snapshot['administrator']
        if name=='get_permissions':
            return True,dict(snapshot['permissions'])
        if name=='allowed_tabs':
            return True,list(snapshot['tabs'])
        if name=='can_manage_invoices':
            return True,'Faktury' in snapshot['tabs']
        return True,bool(snapshot['administrator'] or snapshot['permissions'].get(values.get('permission'),False))

    def call(self,operation,args=(),kwargs=None,*,object_id=None):
        hit,value = self._ui_permission(operation,args,kwargs)
        if hit:
            return value
        from contextlib import ExitStack
        with ExitStack() as stack:
            if threading.current_thread() is not threading.main_thread():
                stack.enter_context(self._background_slots)
            stack.enter_context(self._operation_slots)
            return self._call(operation,args,kwargs,object_id=object_id)

    def _call(self,operation,args=(),kwargs=None,*,object_id=None):
        from app.remote.operations import OPERATIONS
        spec = OPERATIONS.get(operation)
        if spec is None:
            raise PermissionError('Ta operacja nie jest udostępniona przez serwer.')
        # Names come from the shipped manifest; bind without importing server code.
        values = dict(zip(spec['arguments'],args))
        if len(args)>len(spec['arguments']) or set(values)&set(kwargs or {}):
            raise ValueError('Nieprawidłowe argumenty operacji.')
        values.update(kwargs or {})
        callbacks,stops,outputs,inputs = {},[],[],[]

        def upload(path):
            reference = self._file(path, 'input')
            inputs.append(reference)
            return reference
        for key,value in list(values.items()):
            if callable(value):
                callbacks[key] = value
                values[key] = {'callback':key}
            elif isinstance(value,threading.Event):
                stops.append(value)
                values[key] = {'cancel':True}
        for key,mode in spec.get('files',{}).items():
            if values.get(key):
                if mode=='inputs':
                    values[key] = [upload(v) for v in values[key]]
                else:
                    local_path = values[key]
                    values[key] = upload(local_path) if mode == 'input' else self._file(local_path,mode)
                    if mode=='output':
                        outputs.append((Path(local_path),values[key]))
        from app.email.bulk_mail import BulkMailPlan
        from dataclasses import replace
        if isinstance(values.get('plan'),BulkMailPlan):
            values['plan'] = replace(values['plan'],attachments=tuple(
                path if isinstance(path, dict) else upload(path) for path in values['plan'].attachments))
        def query_upload(value):
            if isinstance(value,dict):
                defaults = value.get('_query_defaults') or {}
                return {key:(item if key=='_query_defaults' or defaults.get(key)==item else
                             upload(item) if key.endswith('_query') and isinstance(item,str)
                             and Path(item).is_file() else query_upload(item)) for key,item in value.items()}
            if isinstance(value,list):
                return [query_upload(item) for item in value]
            return value
        if operation.startswith(('app.integrations.enova.','app.integrations.platnik.')):
            for key in ('config','value'):
                if key in values:
                    values[key] = query_upload(values[key])
        try:
            result = self._request('operations',{'operation':operation,'arguments':encode(values),'object':object_id})
        except (OfficeRequestRejected, OfficePermissionDenied):
            self.release_files(inputs + [file for _, file in outputs])
            raise
        job,seen = result.get('job'),0
        if result.get('completed'):
            value = decode(result['result'])
            for event in result.get('events',[]):
                if event['name'] in callbacks:
                    callbacks[event['name']](*decode(event['args']),**decode(event['kwargs']))
        while job is not None:
            result = self._request('jobs',{'job':job,'seen':seen,'cancel':any(stop.is_set() for stop in stops)})
            for event in result.get('events',[]):
                callback = callbacks.get(event['name'])
                if callback:
                    callback(*decode(event['args']),**decode(event['kwargs']))
            seen = result['seen']
            if result['state']=='done':
                value = decode(result['result'])
                break
            if result['state']=='failed':
                self.release_files(inputs + [file for _, file in outputs])
                if result.get('permission'):
                    raise PermissionError(result['message'])
                raise ValueError(result['message'])
            time.sleep(.15)
        def materialize(item):
            if isinstance(item,dict) and set(item)=={'office_file'}:
                file = item['office_file']
                existing = next((path for path,ref in outputs if ref['file']==file['file']),None)
                if existing is not None:
                    return str(existing)
                import tempfile
                folder = Path(tempfile.mkdtemp(prefix='biuro-document-'))
                path = folder / Path(file['name'].replace('\\','/')).name
                outputs.append((path,file))
                return str(path)
            if isinstance(item,dict):
                return {k:materialize(v) for k,v in item.items()}
            if isinstance(item,tuple) and hasattr(item,'keys'):
                return item
            if isinstance(item,(list,tuple)):
                return type(item)(materialize(v) for v in item)
            return item
        value = materialize(value)
        if operation != 'app.utils.importers.prepare_company_import':
            # Preparation keeps its input available for the confirmed import.
            completed_files = inputs
        else:
            completed_files = []
        try:
            for path,file in outputs:
                import base64,os,tempfile
                data = base64.b64decode(self._request('download',file)['data'],validate=True)
                temporary = None
                try:
                    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as handle:
                        temporary = Path(handle.name)
                        handle.write(data)
                    os.replace(temporary,path)
                    completed_files.append(file)
                finally:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
        finally:
            self.release_files(completed_files)
        return value
