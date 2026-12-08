"""Read and maintain client premises and depreciation registers."""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from psycopg import sql

from app.db.dao_conn import get_conn
from app.remote.boundary import endpoint as office_endpoint
from app.security.authorization import allowed_tabs, assigned_company_ids, can
from app.utils.money import decimal_amount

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
    ('initial_value', 'Wartość początkowa (PLN)'),
    ('annual_rate', 'Stawka roczna (%)'),
    ('method', 'Metoda'),
    ('deducted_amount', 'Dotychczasowe odpisy (PLN)'),
    ('notes', 'Uwagi księgowe'),
)
REGISTERS = {
    'premises': ('company_premises', PREMISES_FIELDS),
    'depreciation': ('company_depreciation', DEPRECIATION_FIELDS),
}


def authorize_records(actor_id, company_id, *, write=False):
    if ('Klienci' not in allowed_tabs(actor_id) or company_id not in assigned_company_ids(actor_id)
            or (write and not can(actor_id, 'can_edit_companies'))):
        raise PermissionError('Brak uprawnień do kartoteki firmy.')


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
    amount = decimal_amount(raw)
    if not 0 <= amount <= maximum:
        raise ValueError(f'Wartość pola „{label}” jest poza zakresem.')
    rounded = amount.quantize(Decimal(scale), rounding=ROUND_HALF_UP)
    if positive and rounded <= 0:
        raise ValueError(f'Pole „{label}” wymaga wartości większej od zera.')
    return rounded


def _values(kind, values, fields):
    labels = dict(fields)
    name = _text(values, 'name', labels['name'])
    notes = _text(values, 'notes', labels['notes'], optional=True, limit=4000)
    if kind == 'premises':
        return (
            name, _text(values, 'address', labels['address']),
            _number(values, 'area_m2', labels['area_m2'], maximum=Decimal('9999999999.99'),
                    positive=True, optional=True),
            _number(values, 'cost_share', labels['cost_share'], maximum=100, scale='0.0001'),
            notes,
        )
    start = values.get('start_date', '').strip()
    try:
        start_date = date.fromisoformat(start)
        if start != start_date.isoformat():
            raise ValueError
    except ValueError as error:
        raise ValueError('Podaj datę rozpoczęcia amortyzacji w formacie RRRR-MM-DD.') from error
    initial = _number(values, 'initial_value', labels['initial_value'],
                      maximum=Decimal('999999999999.99'), positive=True)
    return (
        name, _text(values, 'inventory_number', labels['inventory_number'], optional=True),
        start_date, initial,
        _number(values, 'annual_rate', labels['annual_rate'], maximum=100, scale='0.0001'),
        _text(values, 'method', labels['method']),
        _number(values, 'deducted_amount', labels['deducted_amount'], maximum=initial), notes,
    )


@office_endpoint('app.companies.accounting_records.list_records')
def list_records(actor_id, company_id, kind):
    authorize_records(actor_id, company_id)
    table, fields = _register(kind)
    columns = sql.SQL(', ').join(sql.SQL('{}::text AS {}').format(
        sql.Identifier(key), sql.Identifier(key),
    ) for key, _ in fields)
    with get_conn() as conn:
        return [dict(row) for row in conn.execute(sql.SQL("""
            SELECT id, {} FROM {} WHERE company_id = %s ORDER BY lower(name), id
        """).format(columns, table), (company_id,)).fetchall()]


@office_endpoint('app.companies.accounting_records.save_record')
def save_record(actor_id, company_id, kind, values, record_id=None):
    authorize_records(actor_id, company_id, write=True)
    table, fields = _register(kind)
    if not isinstance(values, dict) or any(not isinstance(value, str) for value in values.values()):
        raise ValueError('Podaj wartości pól w formie tekstowej.')
    data = _values(kind, values, fields)
    columns = [sql.Identifier(key) for key, _ in fields]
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
