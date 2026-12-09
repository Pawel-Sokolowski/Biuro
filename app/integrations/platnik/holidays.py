from app.remote.boundary import endpoint as office_endpoint
import json
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo
from app.db.dao_app_settings import get_setting, set_setting
from app.utils.crypto import encrypt_password, decrypt_password
from app.integrations.enova.document_counts import normalize_nip, sql_connection_string
from app.integrations.enova.odbc_support import (load_odbc, resolve_driver, validate_server, describe_sql_error,
    DEFAULT_QUERY_TIMEOUT,validate_query_timeout)
from app.integrations.enova.odbc_support import SqlOperationError as PlatnikSqlError

KEY = 'platnik_connection'
FIELDS = ('imiona_nazwiska','kod_ubezpieczenia','wyslane_powiadomienie','skladki_oplacane',
          'miesiac','oswiadczenie','platnosc','kto_wyslal','decyzja')
LABELS = ('Imiona i nazwiska','Kod ubezpieczenia','Wysłane powiadomienie','Składki opłacane',
          'Miesiąc','Oświadczenie','Płatność','Kto wysłał','Decyzja')


@contextmanager
def sql_operation(config,operation):
    try:
        yield
    except (PlatnikSqlError,ValueError,PermissionError):
        raise
    except Exception as error:
        # A native driver error may echo a connection string. Redact both the
        # decrypted password and its ODBC-escaped representation before delivery.
        encrypted = config.get('password_enc','')
        try:
            password = decrypt_password(encrypted)
        except Exception:
            raise ValueError('Nie można odczytać wspólnego klucza Płatnika. Sprawdź klucz workera.') from None
        diagnostic = describe_sql_error(error,secrets=(password,encrypted))
        raise PlatnikSqlError(diagnostic,config,operation) from None


@office_endpoint('app.integrations.platnik.holidays.load')
def load():
    return {'enabled':False,'server':'','database':'platnik','username':'','password_enc':'',
            'declarations_enabled':True,'declarations_query':'','annual_declarations_query':'',
            'driver':'auto','trust_server_certificate':False,'query_timeout':DEFAULT_QUERY_TIMEOUT,
            **json.loads(get_setting(KEY) or '{}')}


@office_endpoint('app.integrations.platnik.holidays.save')
def save(value, actor_id, password=''):
    from app.security.authorization import is_administrator
    if not is_administrator(actor_id):
        raise PermissionError('Tylko administrator konfiguruje Płatnika.')
    current = load()
    value = {key:value.get(key,current[key]) for key in ('enabled','server','database','username','password_enc','driver','trust_server_certificate','query_timeout','declarations_enabled','declarations_query','annual_declarations_query')}
    value['declarations_query'] = str(value['declarations_query'] or '').strip()
    value['annual_declarations_query'] = str(value['annual_declarations_query'] or '').strip()
    value['query_timeout'] = validate_query_timeout(value['query_timeout'])
    from app.integrations.enova.odbc_support import SUPPORTED_DRIVERS
    if value['driver'] not in ('auto',*SUPPORTED_DRIVERS):
        raise ValueError('Nieprawidłowy sterownik SQL Server.')
    validate_server(value['server'])
    if not value['database'].strip() or not value['username'].strip():
        raise ValueError('Uzupełnij bazę i użytkownika SQL Płatnika.')
    value['password_enc'] = encrypt_password(password) if password else load()['password_enc']
    if not value['password_enc']:
        raise ValueError('Uzupełnij hasło SQL Płatnika.')
    if any(type(value[key]) is not bool for key in ('enabled','trust_server_certificate','declarations_enabled')):
        raise ValueError('Nieprawidłowe opcje Płatnika.')
    set_setting(KEY,json.dumps(value,ensure_ascii=False))


def connect(config):
    validate_server(config.get('server'))
    timeout = validate_query_timeout(config.get('query_timeout',DEFAULT_QUERY_TIMEOUT))
    if not str(config.get('database') or '').strip() or not str(config.get('username') or '').strip():
        raise ValueError('Uzupełnij bazę i użytkownika SQL Płatnika.')
    if not config.get('password_enc'):
        raise ValueError('Uzupełnij hasło SQL Płatnika. Puste pole korzysta wyłącznie z wcześniej zapisanego hasła.')
    odbc = load_odbc()
    config = {**config,'driver':resolve_driver(config,odbc)}
    password = decrypt_password(config['password_enc'])
    with sql_operation(config,'Połączenie z SQL Płatnika'):
        connection = odbc.connect(sql_connection_string(config,config['database'],config['username'],password),
                                  timeout=15,attrs_before={101:1})
        try:
            connection.timeout = timeout
        except Exception:
            connection.close()
            raise
    return connection


@office_endpoint('app.integrations.platnik.holidays.check_connection')
def check_connection(config, *, password=""):
    if password:
        config = {**config,"password_enc":encrypt_password(password)}
    connection = connect(config)
    with sql_operation(config,'Sprawdzenie bazy Płatnika'):
        try:
            row = connection.cursor().execute('SELECT DB_NAME()').fetchone()
            if not row or str(row[0]).casefold()!=config['database'].casefold():
                raise ValueError('Połączenie wskazuje inną bazę niż wybrana baza Płatnika.')
        finally:
            connection.close()


def normalize(rows, year):
    result = []
    for row in rows:
        if str(row.get('rok')) != str(year):
            raise ValueError('Zapytanie Płatnika zwróciło inny rok. Poprzednie dane pozostawiono.')
        issues = []
        try:
            nip = normalize_nip(row.get('nip'))
        except ValueError:
            nip = ''
            issues.append('Brak jednego poprawnego NIP płatnika — wymaga przypisania')
        if not str(row.get('imiona_nazwiska') or '').strip():
            issues.append('Brak jednoznacznych danych osoby w kartotece Płatnika')
        record = {'nip':nip,'rok':year,'issues':issues}
        for key in ('source_id','source_payer_id','source_person_id','status_zrodlowy','bazowy_kod_ubezpieczenia',
                    'skladka_em','skladka_ren','skladka_wyp','skladka_chor','skladka_fpfs'):
            record[key] = str(row[key]) if row.get(key) is not None else None
        if row.get('month_year') is not None and str(row['month_year'])!=str(year):
            issues.append('Miesiąc źródłowy nie odpowiada rokowi wpisu RWS')
        for key in FIELDS:
            value = row.get(key)
            if value is not None:
                value = str(value)
                if len(value)>2000:
                    raise ValueError('Pole raportu Płatnika przekracza limit.')
            record[key] = value
        status = (record['status_zrodlowy'] or '').strip()
        record['status_zrodlowy'] = status
        record['opis_statusu'] = {'A':'Aktualne zwolnienie (A)','N':'Nieaktualny wpis (N)'}.get(status,'Nieznany status: '+(status or 'brak'))
        # The holiday insurance code is not the ordinary/base insurance code.
        record['kod_ulgi'] = record['kod_ubezpieczenia']
        record['kod_ubezpieczenia'] = record['bazowy_kod_ubezpieczenia']
        record['decyzja'] = None
        if status not in ('A','N'):
            issues.append('Nieznany status zwolnienia Płatnika')
        month = record['miesiac']
        if month is not None and month.strip() and (not month.isdigit() or not 1<=int(month)<=12):
            raise ValueError('Miesiąc ulgi musi być numerem od 1 do 12 albo NULL.')
        result.append(record)
    return result


def _import_year(year, actor_id=None, *, progress=None, company_ids=None):
    if type(year) is not int or not 2024<=year<=2100:
        raise ValueError('Nieprawidłowy rok zestawienia.')
    if actor_id is not None:
        from app.security.authorization import is_administrator
        if not is_administrator(actor_id):
            raise PermissionError('Tylko administrator uruchamia odczyt Płatnika.')
    config = load()
    if not config['enabled'] and company_ids is None:
        return {'mode':'disabled'}
    from .holiday_query import QUERY, scoped_query
    nips = None
    scope_errors = {}
    if company_ids is not None:
        from app.db.dao_conn import get_conn
        from app.integrations.platnik.declarations import payer_mapping
        from app.integrations.platnik.insurance import scope_xml
        with get_conn() as conn:
            companies = conn.execute('SELECT id,nip,forma_dzialalnosci FROM firmy').fetchall()
        nips = set(payer_mapping(companies, company_ids, errors=scope_errors))
        if not nips:
            return {'mode': 'failed' if scope_errors else 'empty', 'year': year, 'rows': 0,
                    'declaration_link_errors': scope_errors}
        query, params = scoped_query(), (scope_xml(nips), year)
    else:
        query, params = QUERY, (year,)
    if progress:
        progress(f'Łączenie z SQL Płatnika — rok {year}…')
    connection = connect(config)
    with sql_operation(config,f'Odczyt wakacji składkowych ({year})'):
        try:
            cursor = connection.cursor()
            if progress:
                progress(f'Odczyt wpisów RWS — rok {year}…')
            cursor.execute(query, *params)
            columns = [column[0].lower() for column in cursor.description or []]
            if not {'source_id','nip','rok','imiona_nazwiska'}.issubset(columns) or len(columns)!=len(set(columns)):
                raise ValueError('Adapter wymaga unikalnych kolumn nip, rok, imiona_nazwiska.')
            values = cursor.fetchmany(10001)
            if len(values)>10000:
                raise ValueError('Raport przekracza 10000 pozycji. Poprzednie dane pozostawiono.')
            if progress:
                progress(f'Walidacja {len(values)} wpisów RWS — rok {year}…')
            rows = normalize([dict(zip(columns,row)) for row in values],year)
        finally:
            connection.close()
    if nips is not None:
        old = json.loads(get_setting(f'platnik_holidays_{year}') or '{}')
        old_rows = json.loads(decrypt_password(old['rows_enc'])) if old.get('rows_enc') else []
        rows = [row for row in old_rows if row.get('nip') not in nips] + [row for row in rows if row.get('nip') in nips]
    snapshot = {'imported_at':datetime.now(ZoneInfo('Europe/Warsaw')).isoformat(),
                'source':'Płatnik SQL — RWS_ZWOLNIENIE','rows_enc':encrypt_password(json.dumps(rows,ensure_ascii=False))}
    snapshot['scope_nips'] = sorted(nips) if nips is not None else None
    # Atomic replacement only after the entire source result was read and validated.
    if progress:
        progress(f'Zapisywanie {len(rows)} wpisów w Biuro — rok {year}…')
    set_setting(f'platnik_holidays_{year}',json.dumps(snapshot))
    result = {'year':year,'rows':len(rows)}
    if scope_errors:
        result.update(mode='partial', declaration_link_errors=scope_errors)
    return result


@office_endpoint('app.integrations.platnik.holidays.import_year')
def import_year(year, actor_id=None, *, progress=None, company_ids=None):
    from app.db.dao_conn import get_coordination_conn
    from app.security.authorization import is_administrator
    if actor_id is not None and not is_administrator(actor_id):
        raise PermissionError('Tylko administrator uruchamia odczyt Płatnika.')
    if type(year) is not int or not 2024<=year<=2100:
        raise ValueError('Nieprawidłowy rok zestawienia.')
    with get_coordination_conn() as lock:
        if not lock.execute('SELECT pg_try_advisory_xact_lock(748215,%s)',(year,)).fetchone()[0]:
            return {'mode':'busy','year':year}
        try:
            result = _import_year(year,actor_id,progress=progress,company_ids=company_ids)
        except Exception:
            set_setting(f'platnik_holidays_status_{year}',json.dumps({'state':'failed',
                        'checked_at':datetime.now(ZoneInfo('Europe/Warsaw')).isoformat()}))
            raise
        if result.get('mode') not in ('disabled', 'empty', 'failed'):
            set_setting(f'platnik_holidays_status_{year}',json.dumps({'state':'ok',
                        'checked_at':datetime.now(ZoneInfo('Europe/Warsaw')).isoformat()}))
        return result


@office_endpoint('app.integrations.platnik.holidays.read_year')
def read_year(actor_id,year):
    from app.integrations.enova.accounting import require_access
    from app.security.authorization import assigned_company_ids,is_administrator
    from app.db.company_labels import company_label_sql
    from app.db.dao_conn import get_conn
    if type(year) is not int or not 2024<=year<=2100:
        raise ValueError('Nieprawidłowy rok zestawienia.')
    require_access(actor_id)
    value = json.loads(get_setting(f'platnik_holidays_{int(year)}') or '{}')
    ids = list(assigned_company_ids(actor_id))
    with get_conn() as conn:
        companies = conn.execute(f"""SELECT f.id,{company_label_sql('f')} AS nazwa_wyswietlana,
            f.nazwa_skrocona,f.nazwa AS nazwa_pelna,f.nip,f.forma_dzialalnosci
            FROM firmy f WHERE f.id=ANY(%s)""", (ids,)).fetchall()
    companies = [dict(row, nazwa=row['nazwa_wyswietlana']) for row in companies]
    from app.companies.identities import is_civil
    from app.db.dao_companies import get_partners_for_companies
    partners = get_partners_for_companies([row['id'] for row in companies if is_civil(row)])
    mapping = {}
    for company in companies:
        nips = set()
        for payer in (company, *partners.get(company['id'], ())):
            try:
                nips.add(normalize_nip(payer['nip']))
            except ValueError:
                continue
        for nip in nips:
            mapping.setdefault(nip, []).append(company)
    rows = json.loads(decrypt_password(value['rows_enc'])) if value.get('rows_enc') else []
    visible = []
    for row in rows:
        matches = mapping.get(row['nip'],[])
        if len(matches)==1:
            visible.append({**row,'firma':matches[0]['nazwa'],'firma_id':matches[0]['id']})
        elif is_administrator(actor_id):
            visible.append({**row,'firma':'Do przypisania: '+(row['nip'] or ('Płatnik #'+str(row.get('source_payer_id') or '—')))})
    return {'rows':visible,'companies':companies,
            'imported_at':value.get('imported_at'),'scope_nips':value.get('scope_nips'),'configured':bool(load()['enabled']),
            'status':json.loads(get_setting(f'platnik_holidays_status_{int(year)}') or '{}')}


def worker_job():
    year = datetime.now(ZoneInfo('Europe/Warsaw')).year
    results = []
    for period in (year-1,year):
        if period<2024:
            continue
        try:
            results.append(import_year(period))
        except Exception as error:
            results.append({'year':period,'failed':True,
                            'error':str(error) if isinstance(error,PlatnikSqlError) else 'Odczyt nie powiódł się'})
    if any(value.get('failed') for value in results):
        raise RuntimeError('Odczyt wakacji składkowych nieukończony. '+
                           '; '.join(f"{value['year']}: {value['error']}" for value in results if value.get('failed')))
    return {'results':results}
