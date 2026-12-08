"""Read and maintain client vehicle records at the office API boundary."""
import re
from decimal import Decimal

from psycopg.errors import UniqueViolation

from app.companies.accounting_records import authorize_records
from app.db.dao_conn import get_conn
from app.remote.boundary import endpoint as office_endpoint
from app.utils.money import decimal_amount, money


@office_endpoint('app.companies.vehicle_records.list_vehicles')
def list_vehicles(actor_id, company_id):
    authorize_records(actor_id, company_id)
    with get_conn() as conn:
        return [dict(row) for row in conn.execute("""
            SELECT id, registration, vin, vat_amount::text AS vat_amount,
                   deductible_cost::text AS deductible_cost, notes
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
    amounts = [decimal_amount(values[key]) for key in ('vat_amount', 'deductible_cost')]
    if any(not Decimal(0) <= amount <= Decimal('999999999999.99') for amount in amounts):
        raise ValueError('Kwota jest poza dopuszczalnym zakresem.')
    notes = values.get('notes', '').strip()
    if len(notes) > 4000:
        raise ValueError('Uwagi mogą zawierać maksymalnie 4000 znaków.')
    fields = (registration, vin, *map(money, amounts), notes)
    try:
        with get_conn() as conn:
            if record_id is None:
                row = conn.execute("""
                    INSERT INTO company_vehicles
                        (registration, vin, vat_amount, deductible_cost, notes, company_id)
                    VALUES (%s, %s, %s, %s, %s, %s) RETURNING id
                """, (*fields, company_id)).fetchone()
            else:
                row = conn.execute("""
                    UPDATE company_vehicles
                    SET registration = %s, vin = %s, vat_amount = %s, deductible_cost = %s, notes = %s
                    WHERE company_id = %s AND id = %s RETURNING id
                """, (*fields, company_id, record_id)).fetchone()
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
