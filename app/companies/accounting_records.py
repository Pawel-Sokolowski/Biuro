"""Read and maintain client premises and depreciation registers."""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from psycopg import sql

from app.db.checking_storage import read_snapshot
from app.db.dao_app_settings import get_setting, set_setting
from app.db.company_labels import company_label_sql
from app.db.dao_conn import get_conn
from app.remote.boundary import endpoint as office_endpoint
from app.security.authorization import allowed_tabs, assigned_company_ids, can, is_administrator
from app.utils.money import decimal_amount
from app.utils.polish_sort import polish_sort_key

VEHICLE_FIELDS = (
    ('registration', 'Numer rejestracyjny'),
    ('vin', 'VIN'),
    ('vat_percent', 'Odliczenie VAT (%)'),
    ('cost_percent', 'Koszt podatkowy (%)'),
    ('notes', 'Uwagi księgowe'),
)
PERCENT_FIELDS = {'vat_percent', 'cost_percent', 'cost_share', 'annual_rate', 'deductible_percent'}
PREMISES_FIELDS = (
    ('name', 'Nazwa lokalu'),
    ('address', 'Adres'),
    ('area_m2', 'Powierzchnia (m²)'),
    ('cost_share', 'Udział w kosztach (%)'),
    ('notes', 'Uwagi księgowe'),
)
DEPRECIATION_FIELDS = (
    ('name', 'Środek trwały'),
    ('inventory_number', 'Nr inwentarzowy'),
    ('start_date', 'Początek amortyzacji'),
    ('annual_rate', 'Stawka amortyzacji (%)'),
    ('deductible_percent', 'Odpis w kosztach (%)'),
    ('remaining_amount', 'Pozostało do amortyzacji (PLN)'),
    ('method', 'Metoda'),
    ('notes', 'Uwagi księgowe'),
)
LEGACY_DEPRECIATION_FIELDS = (('initial_value', 'Wartość początkowa'), ('deducted_amount', 'Dotychczasowe odpisy'))
REGISTERS = {
    'premises': ('company_premises', PREMISES_FIELDS),
    'depreciation': ('company_depreciation', DEPRECIATION_FIELDS),
}
REGISTER_FIELDS = {'vehicles': VEHICLE_FIELDS, 'premises': PREMISES_FIELDS, 'depreciation': DEPRECIATION_FIELDS}
ENOVA_REGISTER_SOURCE = 'enova_company_registers'


def authorize_records(actor_id, company_id, *, write=False):
    if ('Klienci' not in allowed_tabs(actor_id) or company_id not in assigned_company_ids(actor_id)
            or (write and not can(actor_id, 'can_edit_companies'))):
        raise PermissionError('Brak uprawnień do kartoteki firmy.')


@office_endpoint('app.companies.accounting_records.register_context')
def register_context(actor_id):
    if 'Klienci' not in allowed_tabs(actor_id):
        raise PermissionError('Brak uprawnień do kartotek firm.')
    scope = '' if is_administrator(actor_id) else 'WHERE f.id = ANY(%s)'
    params = (sorted(assigned_company_ids(actor_id)),) if scope else ()
    with get_conn() as conn:
        rows = conn.execute(f"""
            SELECT f.id, {company_label_sql('f')} AS nazwa_wyswietlana, f.nip
            FROM firmy f {scope}
        """, params)
        companies = sorted((dict(row) for row in rows), key=lambda row: polish_sort_key(row['nazwa_wyswietlana'] or ''))
    selected = get_setting(f'company_registers_last_company_{actor_id}')
    last_company = next((company['id'] for company in companies if str(company['id']) == selected), None)
    return {'companies': companies, 'last_company': last_company, 'editable': can(actor_id, 'can_edit_companies')}


@office_endpoint('app.companies.accounting_records.remember_register_company')
def remember_register_company(actor_id, company_id):
    authorize_records(actor_id, company_id)
    set_setting(f'company_registers_last_company_{actor_id}', str(company_id))


def _register(kind):
    if kind not in REGISTERS:
        raise ValueError('Nieznany rodzaj kartoteki.')
    table, fields = REGISTERS[kind]
    return sql.Identifier(table), fields


def _text(values, key, label, *, optional=False, limit=300):
    value = values.get(key, '').strip()
    if (not optional and not value) or len(value) > limit:
        raise ValueError(f'{label} wymaga tekstu o długości do {limit} znaków.')
    return value


def _number(values, key, label, *, maximum, scale='0.01', positive=False, optional=False):
    raw = values.get(key, '').strip()
    if not raw:
        if optional:
            return None
        raise ValueError(f'Podaj wartość pola „{label}”.')
    try:
        amount = decimal_amount(raw)
    except ValueError as error:
        raise ValueError(f'Wartość pola „{label}” musi być liczbą.') from error
    if not 0 <= amount <= maximum:
        raise ValueError(f'Wartość pola „{label}” jest poza zakresem.')
    rounded = amount.quantize(Decimal(scale), rounding=ROUND_HALF_UP)
    if positive and rounded <= 0:
        raise ValueError(f'Pole „{label}” wymaga wartości większej od zera.')
    return rounded


def deduction_percent(values, key, label, *, optional=True):
    value = values.get(key, '').strip()
    if value.endswith('%') and value[:-1].strip():
        values = {key: value[:-1]}
    return _number(values, key, label, maximum=100, scale='0.0001', optional=optional)


def _values(kind, values, fields):
    labels = dict(fields)
    name = _text(values, 'name', labels['name'])
    notes = _text(values, 'notes', labels['notes'], optional=True, limit=4000)
    if kind == 'premises':
        return (
            name, _text(values, 'address', labels['address']),
            _number(values, 'area_m2', labels['area_m2'], maximum=Decimal('9999999999.99'),
                    positive=True, optional=True),
            deduction_percent(values, 'cost_share', labels['cost_share'], optional=False),
            notes,
        )
    start = values.get('start_date', '').strip()
    try:
        start_date = date.fromisoformat(start)
        if start != start_date.isoformat():
            raise ValueError
    except ValueError as error:
        raise ValueError('Podaj datę rozpoczęcia amortyzacji w formacie RRRR-MM-DD.') from error
    base = (
        name, _text(values, 'inventory_number', labels['inventory_number'], optional=True),
        start_date,
        deduction_percent(values, 'annual_rate', labels['annual_rate'], optional=False),
        deduction_percent(values, 'deductible_percent', labels['deductible_percent']),
        _number(values, 'remaining_amount', labels['remaining_amount'], maximum=Decimal('999999999999.99'), optional=True),
        _text(values, 'method', labels['method']),
        notes,
    )
    if 'initial_value' in values or 'deducted_amount' in values:
        initial = _number(values, 'initial_value', 'Wartość początkowa',
                          maximum=Decimal('999999999999.99'), positive=True)
        return (*base, initial, _number(values, 'deducted_amount', 'Dotychczasowe odpisy', maximum=initial))
    return base


@office_endpoint('app.companies.accounting_records.list_records')
def list_records(actor_id, company_id, kind):
    authorize_records(actor_id, company_id)
    with get_conn() as conn:
        return _list_records(conn, company_id, kind, include_amounts=True)


def _list_records(conn, company_id, kind, *, include_amounts=False):
    table, fields = _register(kind)
    if kind == 'depreciation' and include_amounts:
        fields += LEGACY_DEPRECIATION_FIELDS
    columns = sql.SQL(', ').join(sql.SQL('{}::text AS {}').format(
        sql.Identifier(key), sql.Identifier(key),
    ) for key, _ in fields)
    return [dict(row) for row in conn.execute(sql.SQL("""
        SELECT id, {} FROM {} WHERE company_id = %s ORDER BY lower(name), id
    """).format(columns, table), (company_id,)).fetchall()]


@office_endpoint('app.companies.accounting_records.list_registers')
def list_registers(actor_id, company_id):
    from app.companies.vehicle_records import _list_vehicles
    from app.utils.nip import normalize_nip

    authorize_records(actor_id, company_id)
    with get_conn() as conn:
        snapshot = read_snapshot(conn, ENOVA_REGISTER_SOURCE, company_id) or {}
        if snapshot:
            row = conn.execute('SELECT nip FROM firmy WHERE id = %s', (company_id,)).fetchone()
            try:
                if not row or normalize_nip(row['nip']) != snapshot.get('nip'):
                    snapshot = {}
            except ValueError:
                snapshot = {}
        rows = {
            'vehicles': _list_vehicles(conn, company_id),
            'premises': _list_records(conn, company_id, 'premises'),
            'depreciation': _list_records(conn, company_id, 'depreciation'),
        }
    for kind, entries in snapshot.get('registers', {}).items():
        rows[kind].extend(entries)
    return {'registers': rows, 'enova_imported_at': snapshot.get('imported_at')}


@office_endpoint('app.companies.accounting_records.save_record')
def save_record(actor_id, company_id, kind, values, record_id=None):
    authorize_records(actor_id, company_id, write=True)
    table, fields = _register(kind)
    if not isinstance(values, dict) or any(not isinstance(value, str) for value in values.values()):
        raise ValueError('Podaj wartości pól w formie tekstowej.')
    data = _values(kind, values, fields)
    columns = [sql.Identifier(key) for key, _ in (fields + LEGACY_DEPRECIATION_FIELDS)[:len(data)]]
    if kind == 'depreciation' and 'deductible_percent' not in values and len(data) > len(fields):
        # A previous desktop version edits monetary fields. Keep the recorded percentages.
        index = [key for key, _ in fields].index('deductible_percent')
        del columns[index:index + 2]
        data = data[:index] + data[index + 2:]
    with get_conn() as conn:
        if record_id is None:
            statement = sql.SQL('INSERT INTO {} (company_id, {}) VALUES (%s, {}) RETURNING id').format(
                table, sql.SQL(', ').join(columns), sql.SQL(', ').join(sql.Placeholder() for _ in columns),
            )
            row = conn.execute(statement, (company_id, *data)).fetchone()
        else:
            assignments = sql.SQL(', ').join(sql.SQL('{} = %s').format(column) for column in columns)
            statement = sql.SQL('UPDATE {} SET {} WHERE company_id = %s AND id = %s RETURNING id').format(
                table, assignments,
            )
            row = conn.execute(statement, (*data, company_id, record_id)).fetchone()
        if row is None:
            raise ValueError('Wpis nie jest już dostępny w tej kartotece.')
        return row[0]


@office_endpoint('app.companies.accounting_records.delete_record')
def delete_record(actor_id, company_id, kind, record_id):
    authorize_records(actor_id, company_id, write=True)
    table, _ = _register(kind)
    with get_conn() as conn:
        conn.execute(sql.SQL('DELETE FROM {} WHERE company_id = %s AND id = %s').format(table),
                     (company_id, record_id))
