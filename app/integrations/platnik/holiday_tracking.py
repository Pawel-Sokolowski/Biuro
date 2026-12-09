"""Annual office worksheet, kept independently of replaceable Płatnik snapshots."""
from app.remote.boundary import endpoint as office_endpoint
from collections import defaultdict
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from app.companies.company_names import company_display_name, company_partner_label
from app.companies.identities import is_civil
from app.companies.holiday_eligibility import (
    context, default_relief_month, rca_holidays, worksheet_assessments, worksheet_label,
)
from app.db.dao_conn import get_conn
from app.db.dao_companies import employee_initials
from app.integrations.enova.accounting import require_access
from app.security.authorization import assigned_company_ids
from app.utils.crypto import encrypt_password, decrypt_password
from .holidays import FIELDS, read_year

WORKSHEET_FIELDS = (*FIELDS, 'moze_skorzystac', 'zlozone')


class WorksheetConflict(ValueError):
    pass


def validate_year(year):
    if type(year) is not int or not 2024 <= year <= 2100:
        raise ValueError('Nieprawidłowy rok zestawienia.')


def note_key(year, company_id, person_id=None):
    key = f'platnik_holiday_notes_{year}_{company_id}'
    return f'{key}_partner_{person_id}' if person_id is not None else key


def decode_notes(raw):
    if not raw:
        return {}
    return json.loads(decrypt_password(json.loads(raw)['fields_enc']))


def refresh_evidence(company_ids, month):
    """Refresh the distinct Płatnik sources used by the selected assessment month."""
    from app.companies.holiday_eligibility import current_month
    from app.integrations.platnik.declarations import import_months
    from app.integrations.platnik.holidays import PlatnikSqlError, import_year
    from app.integrations.platnik.insurance import company_registry_error
    from app.integrations.platnik.links import company_declaration_error
    from app.remote.secrets import safe_error

    period = context(month)
    year = period['year']
    now = current_month()
    months = {f'{year}-{number:02d}' for number in range(1, 13) if f'{year}-{number:02d}' <= now}
    if period['reference_month'] <= now:
        months.add(period['reference_month'])

    def rws():
        return import_year(year, company_ids=company_ids)

    operations = [('Płatnik RWS', rws)]
    if months:
        operations.append(('Płatnik DRA/RCA', lambda: import_months(sorted(months), company_ids=company_ids)))

    results = []
    for source, read in operations:
        try:
            result = read()
            error = {
                'busy': 'Trwa inny odczyt. Ponów pobranie po jego zakończeniu.',
                'disabled': 'Odczyt jest wyłączony w ustawieniach Płatnika.',
                'empty': 'Brak dopasowania firm do płatników ZUS.',
            }.get(result.get('mode'))
        except Exception as exc:
            result = {}
            error = str(exc) if isinstance(exc, PlatnikSqlError) else safe_error(exc)
        for company_id in company_ids:
            failure = error or company_declaration_error(result, company_id)
            registry_failure = company_registry_error(result, company_id)
            entry = {'company_id': company_id, 'source': source, 'ok': not (failure or registry_failure), 'year': year}
            if failure or registry_failure:
                entry['error'] = f'{source} — {failure or registry_failure}'
            if registry_failure and not failure:
                entry['monthly_imported'] = True
            results.append(entry)
    return results


def _notes(conn, keys):
    if not keys:
        return {}
    return {row['klucz']: decode_notes(row['wartosc']) for row in conn.execute(
        'SELECT klucz,wartosc FROM app_settings WHERE klucz=ANY(%s)', (keys,)).fetchall()}


def _worksheet_row(company, sources, rca, eligibility, notes, *, partner=None, shared_notes=None):
    source_values = dict.fromkeys(WORKSHEET_FIELDS)
    for field in ('imiona_nazwiska', 'kod_ubezpieczenia', 'miesiac'):
        values = dict.fromkeys(str(source[field]).strip() for source in sources
                               if source.get(field) is not None and str(source[field]).strip())
        source_values[field] = '; '.join(values) or None
    rca_months = {item['month'] for item in rca if item['sent']}
    if rca_months:
        months = {int(month) for month in (source_values['miesiac'] or '').split('; ') if month.isdigit()}
        source_values['miesiac'] = '; '.join(map(str, sorted(months | rca_months)))
    source_values['moze_skorzystac'] = worksheet_label(eligibility)
    values = {field: notes[field]['value'] if notes.get(field, {}).get('value') is not None
              else source_values[field] for field in WORKSHEET_FIELDS}
    values['moze_skorzystac'] = source_values['moze_skorzystac']
    name = company_display_name(company)
    row = {**values, 'firma': name, 'firma_id': company['id'], 'nip': company['nip'],
           'source_values': source_values, 'sources': sources, 'notes': notes, 'rca_holidays': rca,
           'eligibility': eligibility, 'statuses': sorted({s.get('status_zrodlowy') or '?' for s in sources})}
    if partner:
        row.update(firma=company_partner_label(name, partner['name']), nip=partner['payer_nip'],
                   person_id=partner['person_id'], partner_name=partner['name'], shared_notes=shared_notes)
    return row


@office_endpoint('app.integrations.platnik.holiday_tracking.read_tracking_year')
def read_tracking_year(actor_id, year, month=None, *, split_partners=False):
    validate_year(year)
    period = context(default_relief_month(year) if month is None else month)
    if period['year'] != year:
        raise ValueError('Miesiąc oceny musi należeć do wybranego roku.')
    payload = read_year(actor_id, year)
    companies = payload['companies']
    company_keys = {company['id']: note_key(year, company['id']) for company in companies}
    with get_conn() as conn:
        notes = _notes(conn, list(company_keys.values()))
        actor = conn.execute('SELECT imie,nazwisko FROM pracownicy WHERE id=%s', (actor_id,)).fetchone()
        rca_by_company = rca_holidays(conn, list(company_keys), year)
    company_notes = {company_id: notes.get(key, {}) for company_id, key in company_keys.items()}
    assessed = worksheet_assessments(companies, period, company_notes, rca_by_company)
    partners = {
        company['id']: [person for person in assessed[company['id']] if 'person_id' in person]
        for company in companies if split_partners and is_civil(company)
    }
    partner_keys = [note_key(year, company_id, person['person_id'])
                    for company_id, people in partners.items() for person in people]
    if partner_keys:
        with get_conn() as conn:
            notes.update(_notes(conn, partner_keys))
    grouped = defaultdict(list)
    for row in payload['rows']:
        grouped[row.get('firma_id')].append(row)
    rows, partner_names = [], {}
    for company in sorted(companies, key=lambda c: company_display_name(c).casefold()):
        company_id = company['id']
        sources = grouped[company_id]
        rca = rca_by_company.get(company_id, [])
        shared = company_notes[company_id]
        people = partners.get(company_id, [])
        if not people:
            rows.append(_worksheet_row(company, sources, rca, assessed[company_id], shared))
            continue
        for person in sorted(people, key=lambda p: p['name'].casefold()):
            nip = person['payer_nip']
            matches = [source for source in sources if nip and source.get('nip') == nip]
            reports = [report for report in rca if nip and report['payer_nip'] == nip]
            key = note_key(year, company_id, person['person_id'])
            rows.append(_worksheet_row(company, matches, reports, [person], notes.get(key, {}),
                                       partner=person, shared_notes=shared))
            if nip:
                partner_names[company_id, nip] = person['name']
    source_rows = []
    for row in payload['rows']:
        if name := partner_names.get((row.get('firma_id'), row.get('nip'))):
            row = {**row, 'firma': company_partner_label(row['firma'], name), 'partner_name': name}
        source_rows.append(row)
    return {**payload, 'rows': rows, 'source_rows': source_rows, 'eligibility_month': period['month'],
            'unassigned': len(grouped[None]), 'source_count': len(source_rows),
            'current_initials': employee_initials(actor['imie'], actor['nazwisko']) if actor else ''}


@office_endpoint('app.integrations.platnik.holiday_tracking.save_field')
def save_field(actor_id, year, company_id, field, value, expected_revision, *, person_id=None):
    """Per-field optimistic edit under a DB lock; NULL restores source/default.

    Empty text is an explicit office override. An import never writes these keys.
    """
    validate_year(year)
    require_access(actor_id)
    if type(company_id) is not int or not 0 < company_id < 2**31 or company_id not in assigned_company_ids(actor_id):
        raise PermissionError('Brak dostępu do firmy.')
    if field not in WORKSHEET_FIELDS or (value is not None and (not isinstance(value, str) or len(value) > 2000)):
        raise ValueError('Nieprawidłowa komórka zestawienia (maksymalnie 2000 znaków).')
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError('Nieprawidłowa wersja komórki.')
    if person_id is not None and (
        not isinstance(person_id, str) or not person_id.isascii() or not person_id.isdecimal()
        or len(person_id) > 10 or not 0 < int(person_id) < 2**31 or str(int(person_id)) != person_id
    ):
        raise ValueError('Nieprawidłowy identyfikator wspólnika.')
    key = note_key(year, company_id, person_id)
    with get_conn() as conn:
        conn.execute('SELECT pg_advisory_xact_lock(748216,%s)', (company_id,))
        company = conn.execute('SELECT forma_dzialalnosci FROM firmy WHERE id=%s', (company_id,)).fetchone()
        if not company:
            raise ValueError('Firma już nie istnieje.')
        if person_id is not None and (not is_civil(company) or not conn.execute(
            'SELECT 1 FROM udzialowcy WHERE firma_id=%s AND id=%s FOR SHARE', (company_id, int(person_id)),
        ).fetchone()):
            raise ValueError('Wspólnik nie należy już do tej spółki.')
        actor = conn.execute('SELECT imie,nazwisko FROM pracownicy WHERE id=%s AND COALESCE(aktywny,1)=1', (actor_id,)).fetchone()
        if not actor:
            raise PermissionError('Pracownik nie jest aktywny.')
        stored = conn.execute('SELECT wartosc FROM app_settings WHERE klucz=%s FOR UPDATE', (key,)).fetchone()
        notes = decode_notes(stored['wartosc'] if stored else None)
        if notes.get(field, {}).get('revision', 0) != expected_revision:
            raise WorksheetConflict('Ktoś zmienił tę komórkę. Odśwież zestawienie przed ponowną edycją.')
        notes[field] = {'value': value, 'revision': expected_revision + 1,
                        'actor_id': actor_id, 'actor_name': ' '.join(filter(None, (actor['imie'], actor['nazwisko']))),
                        'updated_at': datetime.now(ZoneInfo('Europe/Warsaw')).isoformat()}
        encoded = json.dumps({'fields_enc': encrypt_password(json.dumps(notes, ensure_ascii=False))})
        conn.execute('''INSERT INTO app_settings(klucz,wartosc) VALUES (%s,%s)
            ON CONFLICT(klucz) DO UPDATE SET wartosc=excluded.wartosc''', (key, encoded))
    from app.utils.request_cache import clear_request_cache
    clear_request_cache()
    return notes[field]
