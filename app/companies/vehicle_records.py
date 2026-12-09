"""Read and maintain client vehicle records at the office API boundary."""
import re
from decimal import Decimal

from psycopg import sql
from psycopg.errors import UniqueViolation

from app.companies.accounting_records import VEHICLE_FIELDS, authorize_records, deduction_percent
from app.db.dao_conn import get_conn
from app.remote.boundary import endpoint as office_endpoint
from app.utils.money import decimal_amount, money


@office_endpoint('app.companies.vehicle_records.list_vehicles')
def list_vehicles(actor_id, company_id):
    authorize_records(actor_id, company_id)
    with get_conn() as conn:
        return _list_vehicles(conn, company_id, include_amounts=True)


def _list_vehicles(conn, company_id, *, include_amounts=False):
    amounts = ', vat_amount::text AS vat_amount, deductible_cost::text AS deductible_cost' if include_amounts else ''
    return [dict(row) for row in conn.execute(f"""
        SELECT id, registration, vin, vat_percent::text AS vat_percent, cost_percent::text AS cost_percent, notes
            {amounts}
        FROM company_vehicles WHERE company_id = %s ORDER BY registration, id
    """, (company_id,)).fetchall()]


@office_endpoint('app.companies.vehicle_records.save_vehicle')
def save_vehicle(actor_id, company_id, values, record_id=None):
    authorize_records(actor_id, company_id, write=True)
    registration = ''.join(values['registration'].split()).upper()
    vin = values['vin'].strip().upper()
    if not re.fullmatch(r'[A-Z0-9-]{1,16}', registration):
        raise ValueError('Podaj prawidłowy numer rejestracyjny.')
    if not re.fullmatch(r'[A-HJ-NPR-Z0-9]{17}', vin):
        raise ValueError('VIN musi zawierać 17 dozwolonych znaków.')
    notes = values.get('notes', '').strip()
    if len(notes) > 4000:
        raise ValueError('Uwagi mogą zawierać maksymalnie 4000 znaków.')
    fields = {'registration': registration, 'vin': vin, 'notes': notes}
    if 'vat_amount' in values or 'deductible_cost' in values:
        for key in ('vat_amount', 'deductible_cost'):
            amount = decimal_amount(values[key])
            if not Decimal(0) <= amount <= Decimal('999999999999.99'):
                raise ValueError('Kwota jest poza dopuszczalnym zakresem.')
            fields[key] = money(amount)
    else:
        for key, label in VEHICLE_FIELDS[2:4]:
            fields[key] = deduction_percent(values, key, label)
    columns = [sql.Identifier(key) for key in fields]
    try:
        with get_conn() as conn:
            if record_id is None:
                row = conn.execute(sql.SQL("""
                    INSERT INTO company_vehicles (company_id, {})
                    VALUES (%s, {}) RETURNING id
                """).format(sql.SQL(', ').join(columns),
                            sql.SQL(', ').join(sql.Placeholder() for _ in columns)),
                    (company_id, *fields.values())).fetchone()
            else:
                assignments = sql.SQL(', ').join(sql.SQL('{} = %s').format(column) for column in columns)
                row = conn.execute(sql.SQL("""
                    UPDATE company_vehicles SET {}
                    WHERE company_id = %s AND id = %s RETURNING id
                """).format(assignments), (*fields.values(), company_id, record_id)).fetchone()
            if row is None:
                raise ValueError('Pojazd nie jest już dostępny w tej kartotece.')
            return row[0]
    except UniqueViolation as error:
        raise ValueError('Rejestracja lub VIN już istnieje w tej kartotece.') from error


@office_endpoint('app.companies.vehicle_records.delete_vehicle')
def delete_vehicle(actor_id, company_id, record_id):
    authorize_records(actor_id, company_id, write=True)
    with get_conn() as conn:
        conn.execute('DELETE FROM company_vehicles WHERE company_id = %s AND id = %s', (company_id, record_id))
