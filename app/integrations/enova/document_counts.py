"""Daily, repeatable import of monthly Enova counts. Preview is the default."""
from __future__ import annotations
from app.remote.boundary import endpoint as office_endpoint

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import logging
from app.db.checking_storage import read_snapshot, save_snapshot
import os
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from app.companies.company_names import company_display_name
from app.db.company_labels import company_label_sql
from app.db.dao_conn import get_conn
from app.integrations.enova.counting_rules import load_rules, effective_divisor, validate_divisor
from app.integrations.enova.document_types import DEFAULT_SYMBOLS, WEIGHTED_SYMBOLS, legacy_group, selection, symbol, valid_symbol
from app.integrations.enova.query_defaults import ADAPTER_REVISION, DOCUMENTS_QUERY, bundled_directory
from app.utils.months import month_bounds, previous_month
from app.utils.nip import normalize_nip as normalize_nip


_active_reads = ContextVar('enova_source_reads', default=None)
_bundled_queries = {DOCUMENTS_QUERY, 'kpir.sql', 'kh.sql', 'ryczalt.sql', 'checking.sql',
                    'jpk.sql', 'declarations.sql', 'payroll.sql', 'hr_events.sql', 'holiday-revenue.sql',
                    'holiday-ledger.sql', 'company-registers.sql'}
logger = logging.getLogger(__name__)


class _SourceReads:
    def __init__(self, share_results):
        self.results = {} if share_results else None
        self.connection = None
        self.identity = None

    def connect(self, driver, dsn, nip):
        identity = (dsn, normalize_nip(nip))
        if self.identity == identity:
            return self.connection, False
        self.close()
        self.connection = driver.connect(dsn, timeout=15, attrs_before={101: 1}, autocommit=True)
        self.identity = identity
        return self.connection, True

    def close(self):
        connection, self.connection = self.connection, None
        self.identity = None
        if connection is not None:
            try:
                connection.close()
            except Exception as exc:
                logger.debug('enova_source_close_failed error_type=%s', type(exc).__name__)


@contextmanager
def source_reads(*, share_results=False):
    """Keep one lazy, read-only connection open in this import operation."""
    current = _active_reads.get()
    if current is not None:
        yield
        return
    current = _SourceReads(share_results)
    token = _active_reads.set(current)
    try:
        yield
    finally:
        current.close()
        _active_reads.reset(token)


def _query_path(config, source):
    path = Path(source['count_query'])
    return path if path.is_absolute() else config['_directory'] / path


def _is_bundled(path):
    return path.name in _bundled_queries and path.resolve().parent == bundled_directory().resolve()


def validate_source_read(config, source, months, fetch, validate, *, result_kind):
    """Reuse successful counts and JPK reads only for matching built-in requests."""
    scope = _active_reads.get()
    if scope is None or scope.results is None:
        return validate(fetch())
    try:
        path = _query_path(config, source)
    except KeyError:
        return validate(fetch())
    if path.name != {'counts': DOCUMENTS_QUERY, 'jpk': 'jpk.sql'}.get(result_kind) or not _is_bundled(path):
        return validate(fetch())
    key = (config.get('server'), config.get('driver'), config.get('trust_server_certificate'),
           config.get('username'), config.get('password_enc'), source['database'], normalize_nip(source['nip']),
           ADAPTER_REVISION, result_kind, path.resolve(), tuple(months),
           (source['accounting_type'], source.get('vat_czynny')) if result_kind == 'counts' else None)
    if key in scope.results:
        return validate(scope.results[key])
    rows = fetch()
    result = validate(rows)
    scope.results[key] = rows
    return result


@dataclass(frozen=True)
class MonthlyCount:
    month: str
    documents: int
    bank_transactions: int
    total: int
    by_type: dict | None = None
    cash_transactions: int = 0
    report_types: dict | None = None
    cash_rkew: int = 0
    sales_purchases: tuple[int, int] | None = None
    type_names: dict | None = None
    billing_types: dict | None = None

    @property
    def report_breakdown(self):
        return self.by_type if self.report_types is None else self.report_types


def billing_count(count, kind, divisor, chosen, exact):
    """Apply the effective billing rules while keeping the report breakdown."""
    if chosen is None:
        return count
    included = set(chosen)
    if exact:
        breakdown = count.billing_types if count.billing_types is not None else count.by_type
        bank = count.bank_transactions if 'WBEW' in included else 0
        cash = (count.cash_rkew if 'RKEW' in included else 0)
        cash += (count.cash_transactions - count.cash_rkew if 'RKVE' in included else 0)
        if breakdown is None and count.documents and included - WEIGHTED_SYMBOLS:
            raise ValueError('Odczyt Enovy nie zawiera podziału na wybrane symbole dokumentów.')
        regular_types = included - {'WBEW'} if kind == 'KH' else included
        documents = sum(n for code, n in (breakdown or {}).items() if symbol(code) in regular_types)
    else:
        bank = count.bank_transactions if 'BANK' in included else 0
        cash = count.cash_transactions if 'POZ' in included else 0
        groups = included - {'BANK'}
        if groups == {'SPU', 'ZR', 'POZ'}:
            documents = count.documents
        elif count.sales_purchases is not None:
            sales, purchases = count.sales_purchases
            totals = {'SPU': sales, 'ZR': purchases, 'POZ': count.documents - sales - purchases}
            documents = sum(totals[key] for key in groups)
        else:
            if count.by_type is None and count.documents and groups:
                raise ValueError('Odczyt Enovy nie zawiera podziału na wybrane kategorie dokumentów.')
            documents = sum(n for code, n in (count.by_type or {}).items() if legacy_group(symbol(code)) in groups)
    return replace(count, total=calculate_total(kind, documents, bank, divisor, cash_transactions=cash))


def monthly_billing_count(count, kind, divisor, type_selection):
    chosen, exact = type_selection
    default_types = DEFAULT_SYMBOLS.get(kind)
    if chosen is None and default_types and (count.billing_types is not None or count.by_type is not None):
        chosen, exact = default_types, True
    return billing_count(count, kind, divisor, chosen, exact)


def sources_by_nip(sources):
    """Index mappings without collapsing duplicate matches."""
    indexed = {}
    for source in sources:
        try:
            nip = normalize_nip(source.get('nip'))
        except ValueError:
            # Configuration saves reject these; old data can contain isolated invalid mappings.
            continue
        indexed.setdefault(nip, []).append(source)
    return indexed


def whole_count(value):
    if value is None or isinstance(value, bool):
        raise ValueError('Brak liczby dokumentów; NULL nie oznacza zera.')
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError('Liczba dokumentów musi być liczbą całkowitą.') from None
    if not number.is_finite() or number < 0 or number != number.to_integral_value():
        raise ValueError('Liczba dokumentów musi być nieujemną liczbą całkowitą.')
    if number > 2147483647:
        raise ValueError('Liczba dokumentów przekracza zakres pola.')
    return int(number)


def calculate_total(kind, documents, bank_transactions, bank_divisor=3, *, cash_transactions=0):
    documents, bank_transactions = whole_count(documents), whole_count(bank_transactions)
    cash_transactions = whole_count(cash_transactions)
    if kind not in {'KPIR', 'RYCZALT', 'KH'}:
        raise ValueError('Typ księgowości: KPIR, RYCZALT lub KH.')
    if kind != 'KH' and bank_transactions:
        raise ValueError('Pozycje bankowe są uwzględniane wyłącznie dla KH.')
    if kind == 'RYCZALT' and cash_transactions:
        raise ValueError('Ryczałt nie dolicza pozycji raportów kasowych.')
    validate_divisor(bank_divisor)
    total = Decimal(documents)
    total += Decimal(bank_transactions + cash_transactions) / bank_divisor
    return whole_count(total.quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def requested_months(today, months_back):
    if type(months_back) is not int or not 1 <= months_back <= 24:
        raise ValueError('months_back musi wynosić od 1 do 24.')
    months = [today.strftime('%Y-%m')]
    for _ in range(months_back - 1):
        months.append(previous_month(months[-1]))
    return sorted(months)


def validate_rows(rows, source, months, bank_divisor=3):
    found = {}
    expected_nip = normalize_nip(source['nip'])
    kind = source['accounting_type']
    for row in rows:
        if normalize_nip(row['nip']) != expected_nip:
            raise ValueError('NIP zwrócony przez Enova nie odpowiada mapowaniu firmy.')
        month = str(row['miesiac'])
        if month not in months or month in found:
            raise ValueError('Powtórzony miesiąc lub miesiąc spoza zakresu importu.')
        documents = whole_count(row['dokumenty'])
        bank = whole_count(row['pozycje_bankowe'])
        cash = whole_count(row.get('pozycje_kasowe', 0))
        cash_rkew = whole_count(row.get('pozycje_rkew', 0))
        if cash_rkew > cash:
            raise ValueError('Pozycje RKEW przekraczają sumę pozycji kasowych.')
        breakdown = row.get('rodzaje')
        if isinstance(breakdown, str):
            breakdown = json.loads(breakdown)
        if breakdown is not None:
            if not isinstance(breakdown, dict):
                raise ValueError('Nieprawidłowy podział dokumentów.')
            breakdown = {str(k): whole_count(v) for k, v in breakdown.items()}
            if sum(breakdown.values()) != documents:
                raise ValueError('Podział dokumentów nie odpowiada sumie.')
            if kind == 'KH':
                for code in tuple(breakdown):
                    if symbol(code) == 'WBEW':
                        documents -= breakdown.pop(code)
        billing_types = row.get('rodzaje_rozliczeniowe')
        if isinstance(billing_types, str):
            billing_types = json.loads(billing_types)
        if billing_types is not None:
            if not isinstance(billing_types, dict):
                raise ValueError('Nieprawidłowy podział dokumentów do rozliczenia.')
            billing_types = {str(code): whole_count(n) for code, n in billing_types.items()}
        total = calculate_total(kind, documents, bank, bank_divisor, cash_transactions=cash)
        report_types = sales_purchases = None
        if 'sprzedaz' in row or 'zakup' in row:
            sales = whole_count(row.get('sprzedaz'))
            purchases = whole_count(row.get('zakup'))
            if sales + purchases > documents:
                raise ValueError('Sprzedaż i zakupy przekraczają sumę dokumentów.')
            sales_purchases = sales, purchases
            if kind in ('KPIR', 'RYCZALT'):
                report_types = {'SPU': sales, 'ZR': purchases, 'DW': total - sales - purchases}
        if kind == 'KH' and breakdown is not None:
            report_types = dict(breakdown)
            # Keep a single rounded monthly total across bank and cash positions.
            bank_count = calculate_total(kind, 0, bank, bank_divisor)
            bank_and_rkew = calculate_total(kind, 0, bank, bank_divisor, cash_transactions=cash_rkew)
            report_types['WBEW'] = bank_count
            if cash or sales_purchases is not None:
                report_types['RKVE'] = report_types.get('RKVE', 0) + total - documents - bank_and_rkew
            if cash_rkew:
                report_types['RKEW'] = report_types.get('RKEW', 0) + bank_and_rkew - bank_count
        found[month] = MonthlyCount(month, documents, bank, total, breakdown, cash, report_types,
                                    cash_rkew, sales_purchases, row.get('type_names'), billing_types)
    if set(found) != set(months):
        missing = ', '.join(month for month in months if month not in found)
        raise ValueError(f"Baza {source.get('database','Enova')}: odczytano {len(found)}/{len(months)} miesięcy. "
                         f'Brak okresów: {missing}. Brak wiersza nie oznacza zera. '
                         'Sprawdź NIP właściciela w bazie Enovy oraz zapytanie źródłowe; forma KPiR/VAT w Biuro nie uzupełnia tych wierszy.')
    return [found[month] for month in months]


def load_config(path):
    path = Path(path).resolve()
    config = json.loads(path.read_text(encoding='utf-8-sig'))
    config['_directory'] = path.parent
    if not isinstance(config.get('enabled', False), bool):
        raise ValueError('enabled musi być wartością true lub false.')
    requested_months(date.today(), config.get('months_back', 3))
    if not config.get('server') or not config.get('sources'):
        raise ValueError('Uzupełnij server i mapowania sources.')
    seen_nips, seen_databases = set(), set()
    for source in config['sources']:
        nip = normalize_nip(source['nip'])
        database = source['database']
        if not isinstance(database, str) or not database.strip():
            raise ValueError('Uzupełnij nazwę bazy Enova.')
        if nip in seen_nips or database.casefold() in seen_databases:
            raise ValueError('Każda firma i baza mogą wystąpić w konfiguracji tylko raz.')
        seen_nips.add(nip)
        seen_databases.add(database.casefold())
        if source.get('accounting_type'):
            calculate_total(source['accounting_type'], 0, 0)
    from app.integrations.enova.query_defaults import with_query_defaults
    return with_query_defaults(config)


def _odbc_quote(value):
    return '{' + str(value).replace('}', '}}') + '}'


def sql_credentials():
    # Keep credentials as a pair; never mix a partial prefixed pair with aliases.
    for user_key, password_key in (('ENOVA_SQL_USER', 'ENOVA_SQL_PASSWORD'),
                                   ('sql_user', 'sql_password'), ('SQL_USER', 'SQL_PASSWORD')):
        user, password = os.environ.get(user_key), os.environ.get(password_key)
        if user or password:
            if not user or not password:
                raise ValueError(f'Uzupełnij parę {user_key} i {password_key} w środowisku konta zadania.')
            return user, password
    raise ValueError('Ustaw sql_user i sql_password lub ENOVA_SQL_USER i ENOVA_SQL_PASSWORD w pliku .env.')


def sql_connection_string(config, database, user, password):
    from app.integrations.enova.odbc_support import validate_server
    trust = config.get('trust_server_certificate', False)
    if type(trust) is not bool:
        raise ValueError('Nieprawidłowa opcja zaufania certyfikatowi serwera.')
    values = {
        'DRIVER': config.get('driver', 'ODBC Driver 18 for SQL Server'),
        'SERVER': validate_server(config['server']), 'UID': user, 'PWD': password,
        'Encrypt': 'yes', 'TrustServerCertificate': 'yes' if trust else 'no', 'APP': 'Biuro document counts',
    }
    if database:
        values['DATABASE'] = database
    return ';'.join(f'{key}={_odbc_quote(value)}' for key, value in values.items())


def _bind_company_identity(cursor,source):
    """A saved database-to-company mapping can fill missing identity, never a conflict."""
    expected = normalize_nip(source['nip'])
    cursor.execute('SELECT DISTINCT NIP FROM dbo.HstDanychFirmy WHERE Termin='
                   '(SELECT MAX(Termin) FROM dbo.HstDanychFirmy WHERE Termin<=CONVERT(date,GETDATE()))')
    identities = cursor.fetchmany(1001)
    if len(identities)>1000:
        raise ValueError('Za wiele identyfikatorów historii firmy w bazie Enovy.')
    actual = set()
    for identity in identities:
        try:
            actual.add(normalize_nip(identity[0]))
        except ValueError:
            pass  # Empty history fields and PESEL are not company NIPs.
    if actual and actual != {expected}:
        raise ValueError(f"Baza {source['database']}: poprawny NIP w danych Enovy jest sprzeczny "
                         'z powiązaniem firmy w Biuro. Nie zaimportowano danych.')
    if not actual:
        import logging
        logging.getLogger(__name__).warning('enova_identity_from_saved_mapping database=%s',source['database'])
    cursor.execute("EXEC sys.sp_set_session_context @key=N'biuro_company_nip', @value=?",expected)


def _document_type_names(cursor):
    cursor.execute("SELECT COL_LENGTH('dbo.DefDokumentow', 'Nazwa')")
    label_column = 'Nazwa' if cursor.fetchone()[0] is not None else 'NULL'
    cursor.execute(f'SELECT TOP (10000) Symbol, {label_column} FROM dbo.DefDokumentow '
                   'WHERE Symbol IS NOT NULL ORDER BY ID DESC')
    names = {}
    for code, name in cursor.fetchall():
        key, label = symbol(str(code)), ' '.join(str(name or '').split())[:240]
        if valid_symbol(key) and not names.get(key):
            names[key] = label if symbol(label) != key else ''
    return names


def store_document_type_names(conn, company_id, counts):
    if counts and counts[0].type_names:
        save_snapshot(conn, 'enova_document_types', company_id, '', counts[0].type_names)


def fetch_counts(config, source, months, *, result_kind="counts"):
    """SQL Server credentials must be SELECT-only; readonly is also requested from ODBC."""
    from app.integrations.enova.odbc_support import load_odbc, resolve_driver
    pyodbc = load_odbc()
    config = {**config, 'driver': resolve_driver(config, pyodbc)}
    if config.get('password_enc'):
        from app.integrations.enova.connection_settings import credentials
        user, password = credentials(config)
    else:
        user, password = sql_credentials()
    query_path = _query_path(config, source)
    query = query_path.read_text(encoding='utf-8-sig')
    if not query.strip():
        raise ValueError('Plik zapytania jest pusty.')
    connection_string = sql_connection_string(config, source['database'], user, password)
    from time import perf_counter
    started = perf_counter()
    bundled = _is_bundled(query_path)
    shared = _active_reads.get() if bundled else None
    if shared is None:
        connection = pyodbc.connect(connection_string, timeout=15, attrs_before={101: 1})
        fresh = True
    else:
        connection, fresh = shared.connect(pyodbc, connection_string, source['nip'])
    connected = perf_counter()
    cursor = None
    try:
        cursor = connection.cursor()
        from app.integrations.enova.discovery import query_timeout
        connection.timeout = query_timeout(config)
        if (bundled or result_kind in ('holiday_ledger', 'company_registers')) and fresh:
            _bind_company_identity(cursor,source)
        if bundled and query_path.name == DOCUMENTS_QUERY:
            cursor.execute("EXEC sys.sp_set_session_context @key=N'biuro_accounting_type', @value=?", source['accounting_type'])
            cursor.execute("EXEC sys.sp_set_session_context @key=N'biuro_vat_czynny', @value=?", source.get('vat_czynny'))
        # Exactly two positional date parameters: inclusive start, exclusive end.
        start = source['hr_as_of'] if bundled and query_path.name == 'hr_events.sql' else date.fromisoformat(month_bounds(months[0])[0])
        cursor.execute(query, start,
                       date.fromisoformat(month_bounds(months[-1])[1]))
        columns = [column[0].lower() for column in cursor.description or []]
        contracts = {
            'counts': {'nip', 'miesiac', 'dokumenty', 'pozycje_bankowe'},
            'jpk': {'nip', 'miesiac', 'status', 'upo'},
            'declarations': {'nip', 'miesiac', 'department', 'form', 'status', 'sent_at', 'upo', 'upo_at'},
            'payroll': {'nip', 'miesiac', 'rodzaj', 'liczba'},
            'holiday_revenue': {'source_id', 'tax_year', 'declaration_xml', 'accepted_at', 'accepted'},
            'holiday_ledger': {'nip', 'tax_year', 'revenue'},
            'hr_events': {'nip', 'event_id', 'employee_id', 'employee_name', 'event_type', 'due_date', 'status'},
            'company_registers': {'kind', 'source_id'},
        }
        required = contracts[result_kind]
        optional = ({'rodzaje', 'rodzaje_rozliczeniowe', 'pozycje_kasowe', 'pozycje_rkew', 'sprzedaz', 'zakup'}
                    if result_kind == 'counts' else
                    {'employee_id', 'employee_name', 'source_system', 'raw_status', 'form_variant', 'created_at', 'source_id', 'document_number'} if result_kind == 'declarations' else
                    {'document_number', 'detail', 'employment_end'} if result_kind == 'hr_events' else
                    {'registration', 'vin', 'vat_percent', 'cost_percent', 'name', 'address', 'area_m2', 'cost_share',
                     'inventory_number', 'start_date', 'annual_rate', 'method', 'deductible_percent',
                     'remaining_amount', 'notes'}
                    if result_kind == 'company_registers' else
                    {'raw_status', 'form_variant', 'sent_at', 'upo_at'} if result_kind == 'jpk' else set())
        if not required <= set(columns) or set(columns) - required - optional or len(columns) != len(set(columns)):
            raise ValueError('Nieprawidłowe kolumny zapytania: ' + ', '.join(sorted(required)))
        limit = len(months) if result_kind in ('counts', 'jpk') else 20000
        if result_kind in ('holiday_revenue', 'holiday_ledger'):
            limit = 500
        rows = cursor.fetchmany(limit + 1)
        if len(rows) > limit:
            raise ValueError('Zapytanie zwróciło za wiele wierszy.')
        if not rows and result_kind=='counts' and bundled:
            raise ValueError(f"Baza {source['database']}: zapytanie nie zwróciło wymaganych miesięcy "
                             'mimo ustalonego powiązania firmy. Nie zapisano zer; sprawdź adapter i okres importu.')
        data = [dict(zip(columns, row)) for row in rows]
        if data and result_kind == 'counts' and bundled:
            try:
                names = _document_type_names(cursor)
            except pyodbc.Error:
                logger.warning('enova_document_type_names_unavailable')
                if shared is not None:
                    shared.close()
                names = {}
            if names:
                for row in data:
                    row['type_names'] = names
        return data
    except Exception:
        if shared is not None:
            shared.close()
        raise
    finally:
        duration = perf_counter() - connected
        logger.log(
            logging.INFO if duration + connected - started >= .25 else logging.DEBUG,
            'enova_source_read kind=%s connect_s=%.3f query_s=%.3f',
            result_kind, connected - started, duration)
        if shared is None:
            connection.close()
        elif cursor is not None and shared.connection is connection:
            try:
                cursor.close()
            except pyodbc.Error:
                shared.close()


def find_company(conn, nip):
    from app.db.query_index_schema import NORMALIZED_COMPANY_NIP
    rows = conn.execute(f"""SELECT f.id,f.nazwa,{company_label_sql('f')} AS nazwa_wyswietlana,
        f.forma_opodatkowania,f.forma_dzialalnosci,f.status_vat,f.vat_czynny FROM firmy f
        WHERE {NORMALIZED_COMPANY_NIP} IN (%s, %s)""", (nip, 'PL' + nip)).fetchall()
    if len(rows) != 1:
        raise ValueError('NIP musi wskazywać dokładnie jedną firmę w Biuro.')
    return dict(rows[0])


def resolve_source(source, company):
    """Use Biuro's accounting classification; legacy explicit types remain a fallback."""
    from app.companies.cennik_keys import company_accounting_type, vat_flag_from_status
    resolved = dict(source)
    kind = company_accounting_type(company)
    if company.get('forma_opodatkowania') and not kind:
        # Nieznana etykieta nie może blokować importu: zostaje zapisane powiązanie
        # z ustawień Enovy, a gdy i tego nie ma — domyślnie KPiR.
        import logging
        logging.getLogger(__name__).warning(
            'enova_accounting_type_unknown company_id=%s forma=%s',
            company.get('id'), company.get('forma_opodatkowania'))
    kind = kind or source.get('accounting_type')
    if not kind:
        from app.companies.cennik_keys import supported_forma_labels
        raise ValueError(
            f"Uzupełnij formę opodatkowania firmy {company_display_name(company) or company.get('id')} w Biuro "
            f"(obsługiwane: {', '.join(supported_forma_labels())}; puste pole nie wystarcza).")
    resolved['accounting_type'] = kind
    if not source.get('count_query'):
        if kind not in ('KPIR', 'KH', 'RYCZALT'):
            raise ValueError('Brak gotowego zapytania dla rodzaju księgowości.')
        if kind == 'RYCZALT':
            status = str(company.get('status_vat') or '').strip()
            vat_flag = vat_flag_from_status(status)
            if status.casefold() == 'niezarejestrowany':
                vat_flag = 'N'
            if vat_flag is not None:
                resolved['vat_czynny'] = vat_flag == 'T'
            elif not status and company.get('vat_czynny') in (0, 1):
                resolved['vat_czynny'] = bool(company['vat_czynny'])
            elif type(source.get('vat_czynny')) is not bool:
                raise ValueError(f"Uzupełnij status VAT firmy {company_display_name(company) or company.get('id')} w Biuro.")
        resolved['count_query'] = str(bundled_directory() / DOCUMENTS_QUERY)
    elif source.get('accounting_type') and source['accounting_type'] != kind:
        raise ValueError('Typ starego count_query jest niezgodny z formą opodatkowania w Biuro. Usuń stare accounting_type/count_query lub popraw mapowanie.')
    return resolved


def apply_counts(conn, company, source, counts, *, bank_divisor=3):
    changes = []
    for count in counts:
        previous = conn.execute('SELECT ilosc_dok FROM statusy_miesieczne WHERE firma_id=%s AND miesiac=%s FOR UPDATE',
                                (company['id'], count.month)).fetchone()
        old_snapshot = read_snapshot(conn, 'enova_snapshot', company['id'], count.month)
        old_total = old_snapshot.get('total') if old_snapshot is not None else None
        manual_key = f"manual_document_count_{company['id']}_{count.month}"
        manual = conn.execute('SELECT 1 FROM app_settings WHERE klucz=%s', (manual_key,)).fetchone()
        provenance = conn.execute('SELECT source_name FROM monthly_document_imports WHERE firma_id=%s AND miesiac=%s',
                                  (company['id'], count.month)).fetchone()
        current = previous[0] if previous else None
        # Legacy nonzero values and other imports belong to the user. Imported values
        # remain refreshable only while they still match our last successful write.
        protected = bool(manual or (provenance and not provenance[0].startswith('Enova: ')) or
                         (old_snapshot is not None and current != old_total) or
                         (old_snapshot is None and current not in (None, 0)))
        if protected:
            conn.execute('INSERT INTO app_settings(klucz,wartosc) VALUES (%s,%s) ON CONFLICT DO NOTHING',
                         (manual_key, '1'))
        else:
            conn.execute('INSERT INTO statusy_miesieczne(firma_id,miesiac,ilosc_dok) VALUES (%s,%s,%s) '
                         'ON CONFLICT(firma_id,miesiac) DO UPDATE SET ilosc_dok=EXCLUDED.ilosc_dok',
                         (company['id'], count.month, count.total))
            conn.execute('INSERT INTO monthly_document_imports(firma_id,miesiac,source_name) VALUES (%s,%s,%s) '
                         'ON CONFLICT(firma_id,miesiac) DO UPDATE SET source_name=EXCLUDED.source_name, '
                         'imported_by=NULL, imported_at=now()',
                         (company['id'], count.month, 'Enova: ' + source['database']))
        snapshot = {'documents': count.documents, 'bank_transactions': count.bank_transactions,
                    'cash_transactions': count.cash_transactions, 'by_type': count.by_type,
                    'report_types': count.report_types, 'sales_purchases': count.sales_purchases,
                    'total': count.total, 'bank_divisor': bank_divisor,
                    'database': source['database'], 'accounting_type': source['accounting_type'],
                    'imported_at': datetime.now(ZoneInfo('Europe/Warsaw')).isoformat()}
        save_snapshot(conn, 'enova_snapshot', company['id'], count.month, snapshot)
        changes.append({'month': count.month, 'before': previous[0] if previous else None,
                        'after': current if protected else count.total, 'manual_preserved': protected, 'documents': count.documents, 'bank_transactions': count.bank_transactions})
    store_document_type_names(conn, company['id'], counts)
    details = {'company_id': company['id'], 'database': source['database'],
               'accounting_type': source['accounting_type'], 'bank_divisor': bank_divisor, 'changes': changes}
    conn.execute("INSERT INTO import_history(import_type,source_path,updated_count,completed_at,status,details) "
                 "VALUES ('enova_document_counts',%s,%s,to_char(now(),'YYYY-MM-DD HH24:MI:SS'),'completed',%s)",
                 (source['database'], sum(not change['manual_preserved'] for change in changes), json.dumps(details, ensure_ascii=False)))
    return changes


def count_check_key(company_id, month):
    return f'enova_document_count_checked_{company_id}_{month}'


def _eligible_months(conn, company_id, months, signatures, *, apply):
    rows = conn.execute(
        "SELECT s.miesiac, a.wartosc FROM statusy_miesieczne s LEFT JOIN app_settings a "
        "ON a.klucz = 'enova_document_count_checked_' || s.firma_id::text || '_' || s.miesiac "
        "WHERE s.firma_id=%s AND s.miesiac=ANY(%s) AND s.etap='Wysłane wyniki' ORDER BY s.miesiac",
        (company_id, months)).fetchall()
    eligible = []
    for row in rows:
        try:
            checked = json.loads(row['wartosc']) if row['wartosc'] else None
        except (ValueError, TypeError):
            checked = None
        # Preview respects etap but never consumes the daily successful-check marker.
        if not apply or checked != signatures[row['miesiac']]:
            eligible.append(row['miesiac'])
    return eligible


def month_batches(months):
    """Two-bound SQL adapters can batch adjacent months without reading gaps."""
    batches = []
    for month in sorted(set(months)):
        if batches and month_bounds(batches[-1][-1])[1][:7] == month:
            batches[-1].append(month)
        else:
            batches.append([month])
    return batches


@office_endpoint('app.integrations.enova.document_counts.run_import')
def run_import(config, *, apply=False, today=None, fetch=None, months=None, stop=None):
    """stop: optional Event; a set event abandons the remaining companies without writing."""
    if apply and not config.get('enabled', False):
        raise ValueError('Import wyłączony. Najpierw sprawdź podgląd, następnie ustaw enabled=true.')
    if not config.get('sources'):
        raise ValueError('Połączenie Enovy można zapisać bez baz firm. Przed importem znajdź bazy po NIP lub przypisz je ręcznie i zapisz ustawienia.')
    if fetch is None:
        fetch = fetch_counts
    run_day = today or datetime.now(ZoneInfo('Europe/Warsaw')).date()
    months = requested_months(run_day, config.get('months_back', 3)) if months is None else list(months)
    for month in months:
        month_bounds(month)
    # Historical counts belong to Sprawdzanie. Only periods starting with this
    # deployment's activation month may feed the monthly billing counter.
    first_month = config.get('monthly_counts_from') or run_day.strftime('%Y-%m')
    if not re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', first_month):
        raise ValueError('Nieprawidłowy miesiąc rozpoczęcia importu do widoku miesięcznego.')
    monthly_months = [month for month in months if month >= first_month]
    rules = load_rules()
    results = []
    with source_reads(), get_conn() as conn:
        if apply and not conn.execute('SELECT pg_try_advisory_xact_lock(748209)').fetchone()[0]:
            raise ValueError('Inny import Enova jest już uruchomiony.')
        for source in config['sources']:
            if stop is not None and stop.is_set():
                break
            company = None
            try:
                with conn.transaction():
                    company = find_company(conn, normalize_nip(source['nip']))
                    if apply:
                        from app.services.worker_activity import record
                        record('enova', 'reading', company_id=company['id'])
                    source = resolve_source(source, company)
                    divisor = effective_divisor(rules, company['id']) if source['accounting_type'] in ('KH', 'KPIR') else 1
                    signature = {'day': run_day.isoformat(), 'database': source['database'], 'bank_divisor': divisor,
                                 'accounting_type': source['accounting_type'], 'vat_czynny': source.get('vat_czynny'),
                                 'adapter_revision': ADAPTER_REVISION, 'query': str(source['count_query']), 'server': config.get('server')}
                    settings = read_snapshot(conn, 'checking_obligations', company['id'])
                    selections = {month: selection(settings, month) for month in monthly_months}
                    default_types = DEFAULT_SYMBOLS.get(source['accounting_type'])
                    signatures = {month: {**signature, 'document_types': chosen, 'exact_types': exact,
                                          'default_types': sorted(default_types) if chosen is None and default_types else None}
                                  for month, (chosen, exact) in selections.items()}
                    jpk_result = jpk_error = None
                    if source.get('jpk_query'):
                        from app.integrations.enova.jpk import import_jpk
                        try:
                            with conn.transaction():
                                jpk_result = import_jpk(conn, config, source, company['id'], months, run_day, apply=apply)
                        except Exception as exc:
                            jpk_error = str(exc) if isinstance(exc, (ValueError, FileNotFoundError)) else type(exc).__name__
                    eligible = _eligible_months(conn, company['id'], monthly_months, signatures, apply=apply)
                    counts = []
                    # Batch adjacent months, preserving the adapter's two date bounds.
                    for batch in month_batches(eligible):
                        if stop is not None and stop.is_set():
                            raise ValueError('Przerwano odczyt z Enovy.')
                        ready_months = [row[0] for row in conn.execute(
                            "SELECT miesiac FROM statusy_miesieczne WHERE firma_id=%s "
                            "AND miesiac=ANY(%s) AND etap='Wysłane wyniki' ORDER BY miesiac",
                            (company['id'],batch)).fetchall()]
                        for ready_batch in month_batches(ready_months):
                            rows = validate_source_read(
                                config, source, ready_batch, lambda: fetch(config, source, ready_batch),
                                lambda rows: validate_rows(rows, source, ready_batch, divisor), result_kind='counts')
                            counts.extend(monthly_billing_count(count, source['accounting_type'], divisor,
                                                                selections[count.month]) for count in rows)
                    changes = []
                    if apply:
                        # Recheck once after the remote read and lock the accepted rows through the write.
                        still_ready = {row[0] for row in conn.execute(
                            "SELECT miesiac FROM statusy_miesieczne WHERE firma_id=%s "
                            "AND miesiac=ANY(%s) AND etap='Wysłane wyniki' FOR UPDATE",
                            (company['id'],[count.month for count in counts])).fetchall()} if counts else set()
                        counts = [count for count in counts if count.month in still_ready]
                        if counts:
                            changes = apply_counts(conn, company, source, counts, bank_divisor=divisor)
                            for count in counts:
                                conn.execute('INSERT INTO app_settings(klucz,wartosc) VALUES (%s,%s) '
                                             'ON CONFLICT(klucz) DO UPDATE SET wartosc=EXCLUDED.wartosc',
                                             (count_check_key(company['id'], count.month), json.dumps(signatures[count.month])))
                    results.append({'database': source['database'], 'company_id': company['id'],
                                    'mode': ('applied' if apply else 'preview') if counts else 'skipped',
                                    'skipped_months': [month for month in months if month not in {c.month for c in counts}],
                                    'bank_divisor': divisor, 'jpk': jpk_result,
                                    'manual_preserved': [change['month'] for change in changes if change['manual_preserved']],
                                    'counts': {count.month: count.total for count in counts},
                                    'components': {count.month: {'documents': count.documents,
                                                               'bank_transactions': count.bank_transactions,
                                                               'cash_transactions': count.cash_transactions}
                                                   for count in counts}, 'ok': jpk_error is None})
                    if jpk_error is not None:
                        results[-1]['error'] = 'JPK: ' + jpk_error
                    if apply and not changes:
                        from app.db.import_audit import log_import
                        log_import(conn, 'enova_document_counts', source=source['database'],
                                   status='failed' if jpk_error else 'completed',
                                   details={'company_id': company['id'], 'accounting_type': source['accounting_type'],
                                            'months': [], 'skipped_months': months, 'jpk_error': jpk_error})
                if apply:
                    record('enova', 'read' if jpk_error is None else 'failed', company_id=company['id'])
            except Exception as exc:
                if apply:
                    from app.services.worker_activity import record
                    record('enova', 'failed', company_id=company['id'] if company else None)
                error = str(exc) if isinstance(exc, (ValueError, FileNotFoundError)) else type(exc).__name__
                results.append({'database': source['database'], 'ok': False, 'error': error})
                if apply:
                    from app.db.import_audit import log_import
                    log_import(conn, 'enova_document_counts', source=source['database'], status='failed',
                               details={'company_id': company['id'] if company else None, 'error': error})
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--config')
    group.add_argument('--saved-settings', action='store_true', help='Użyj połączenia zapisanego w aplikacji.')
    parser.add_argument('--apply', action='store_true', help='Zapisz wyniki; domyślnie tylko podgląd.')
    args = parser.parse_args(argv)
    try:
        from app.integrations.enova.connection_settings import load_connection
        config = load_connection() if args.saved_settings else load_config(args.config)
        results = run_import(config, apply=args.apply)
        if config.get('checking_enabled', False):
            from app.integrations.enova.checking import run_checking_import
            results.extend(run_checking_import(config, apply=args.apply))
    except Exception as exc:
        print(json.dumps({'ok': False, 'error': str(exc) if isinstance(exc, ValueError) else type(exc).__name__}, ensure_ascii=True))
        return 1
    for result in results:
        print(json.dumps(result, ensure_ascii=True))
    return int(any(not result['ok'] for result in results))


if __name__ == '__main__':
    raise SystemExit(main())
