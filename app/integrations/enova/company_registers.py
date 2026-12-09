"""Read a client's registers from the mapped Enova database."""
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.companies.accounting_records import (
    ENOVA_REGISTER_SOURCE, PERCENT_FIELDS, REGISTER_FIELDS, _number, authorize_records, deduction_percent,
)
from app.db.checking_storage import read_snapshot, save_snapshot
from app.db.dao_companies import get_company
from app.db.dao_conn import get_conn
from app.integrations.enova.connection_settings import load_connection
from app.integrations.enova.document_counts import fetch_counts, sources_by_nip
from app.integrations.enova.odbc_support import describe_sql_error
from app.integrations.enova.query_defaults import bundled_directory
from app.remote.boundary import endpoint as office_endpoint
from app.utils.nip import normalize_nip


def register_rows(rows):
    registers = {kind: [] for kind in REGISTER_FIELDS}
    seen = set()
    for raw in rows:
        kind = str(raw['kind']).strip().casefold()
        source_id = str(raw['source_id'] if raw['source_id'] is not None else '').strip()
        if kind not in registers or not source_id or len(source_id) > 100 or (kind, source_id) in seen:
            raise ValueError('Zapytanie kartotek Enovy zwróciło nieprawidłowy typ lub powtórzony albo pusty identyfikator.')
        seen.add((kind, source_id))
        record = {'source': 'Enova', 'source_id': source_id}
        text = {key: str(raw[key]).strip() if raw.get(key) is not None else '' for key, _ in REGISTER_FIELDS[kind]}
        required = 'registration' if kind == 'vehicles' else 'name'
        if not text[required]:
            raise ValueError(f'Wpis Enovy {source_id} ma puste pole „{dict(REGISTER_FIELDS[kind])[required]}”.')
        for key, label in REGISTER_FIELDS[kind]:
            value = text[key]
            if key in PERCENT_FIELDS:
                number = deduction_percent(text, key, label)
                value = str(number) if number is not None else None
            elif key == 'area_m2':
                number = _number(text, key, label, maximum=Decimal('9999999999.99'), positive=True, optional=True)
                value = str(number) if number is not None else None
            elif key == 'remaining_amount':
                number = _number(text, key, label, maximum=Decimal('999999999999.99'), optional=True)
                value = str(number) if number is not None else None
            elif key == 'start_date' and value:
                try:
                    source_date = raw[key]
                    value = source_date.date().isoformat() if isinstance(source_date, datetime) else date.fromisoformat(value).isoformat()
                except ValueError as error:
                    raise ValueError(f'Wpis Enovy {source_id} ma nieprawidłową datę amortyzacji.') from error
            elif len(value) > (4000 if key == 'notes' else 300):
                raise ValueError(f'Wpis Enovy {source_id} ma za długie pole „{label}”.')
            record[key] = value
        registers[kind].append(record)
    for kind, rows in registers.items():
        key = 'registration' if kind == 'vehicles' else 'name'
        rows.sort(key=lambda row: (row[key].casefold(), row['source_id']))
    return registers


@office_endpoint('app.integrations.enova.company_registers.import_registers')
def import_registers(actor_id, company_id):
    authorize_records(actor_id, company_id, write=True)
    started_at = datetime.now(ZoneInfo('Europe/Warsaw'))
    company = get_company(company_id)
    if not company:
        raise ValueError('Firma nie istnieje.')
    nip = normalize_nip(company.get('nip'))
    config = load_connection()
    sources = sources_by_nip(config['sources']).get(nip, ())
    if len(sources) != 1:
        raise ValueError('Powiąż firmę z jedną bazą Enovy w ustawieniach połączenia.')
    source = sources[0]
    query = source.get('company_registers_query') or config.get('company_registers_query')
    source = {**source, 'count_query': query or str(bundled_directory() / 'company-registers.sql')}
    try:
        result = fetch_counts(config, source, [started_at.strftime('%Y-%m')], result_kind='company_registers')
    except OSError as error:
        raise ValueError('Nie można odczytać pliku zapytania kartotek na serwerze Biuro.') from error
    except ValueError:
        raise
    except Exception as error:
        diagnostic = describe_sql_error(error)
        code = f" ({diagnostic['sqlstate']})" if diagnostic['sqlstate'] else ''
        raise ValueError(f'Odczyt kartotek z Enovy nie powiódł się{code}. {diagnostic["hint"]}') from error
    registers = register_rows(result)
    imported_at = datetime.now(ZoneInfo('Europe/Warsaw')).isoformat()
    with get_conn() as conn:
        row = conn.execute('SELECT nip FROM firmy WHERE id = %s FOR UPDATE', (company_id,)).fetchone()
        if not row or normalize_nip(row['nip']) != nip:
            raise ValueError('NIP firmy zmienił się podczas importu kartotek. Ponów odczyt.')
        existing = read_snapshot(conn, ENOVA_REGISTER_SOURCE, company_id)
        if existing and existing.get('nip') == nip and datetime.fromisoformat(existing['started_at']) > started_at:
            return existing['counts']
        counts = {kind: len(rows) for kind, rows in registers.items()}
        save_snapshot(conn, ENOVA_REGISTER_SOURCE, company_id, '', {
            'started_at': started_at.isoformat(), 'imported_at': imported_at,
            'nip': nip, 'registers': registers, 'counts': counts,
        })
    return counts
