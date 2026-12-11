"""Fill existing client cards from an archival Excel contract register."""
from collections import defaultdict
from datetime import date, datetime
from hashlib import sha256
from html import unescape
from itertools import batched
import json
from pathlib import Path
import re
from unicodedata import combining, normalize
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from app.db.dao_companies import PELNOMOCNICTWO_TYPES, employee_initials
from app.db.dao_conn import get_conn
from app.db.import_audit import log_import
from app.remote.boundary import endpoint as office_endpoint
from app.security.authorization import is_administrator

NOTE_TITLE = 'Rejestr umów z Excela'
MAX_ROWS = 15000
NAME_HEADERS = {'nazwisko imie', 'nazwisko i imie', 'nazwa firmy', 'klient'}
COLUMNS = {
    'numer': 'Numer klienta', 'numer umowy': 'Numer umowy', 'umowa aktywna': 'Umowa aktywna',
    'umowa podpisana': 'Umowa podpisana', 'umowa rozwiazana': 'Umowa rozwiązana',
    'nowa umowa': 'Nowa umowa', 'umowa rozwiazana2': 'Drugie rozwiązanie umowy',
    'umowa rozwiazana 2': 'Drugie rozwiązanie umowy', 'umowa trojstronna': 'Umowa trójstronna',
    'aneks 2020 rok': 'Aneks 2020', 'skany dokumentow': 'Skany dokumentów',
    'upl': 'UPL', 'pel': 'PEL', 'ceidg': 'CEIDG', 'saldeo': 'Saldeo',
}
REMARK_HEADERS = {'uwagi', 'uwagi wycofanie pelnomonictw', 'uwagi wycofanie pelnomocnictw'}
INITIALS = r'[^\W\d_]{2,3}\b'
AUTHORIZATION_COLUMNS = {'upl': 37, 'pel': 38}  # Excel AL and AM
REVOCATION = re.compile(rf'\b(PEL[-_ ]?O|OPL(?:-1)?)[-_ ]+({INITIALS}(?:\s*(?:,|\bi\b)\s*{INITIALS})*)',
                        re.IGNORECASE)
POLISH = str.maketrans('ł', 'l')
FIELD_LABELS = {
    'numer_klienta': 'Numer klienta', 'numer_umowy': 'Numer umowy',
    'data_rozpoczecia_obslugi': 'Początek obsługi', 'data_zakonczenia_obslugi': 'Koniec obsługi',
}


def _key(value):
    text = normalize('NFKD', unescape(str(value or '')).casefold()).translate(POLISH)
    text = ''.join(c for c in text if not combining(c))
    return ' '.join(re.findall(r'[^\W_]+', text))


def _text(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return unescape(str(value)).replace('\xa0', ' ').strip() if value is not None else ''


def _date(value):
    for pattern in ('%Y-%m-%d', '%d.%m.%Y', '%d/%m/%Y'):
        try:
            return datetime.strptime(value, pattern).date().isoformat()
        except ValueError:
            continue
    return ''


def _active(value):
    flag = _key(value)
    if flag in ('t', 'tak', 'true', '1'):
        return True
    if flag in ('n', 'nie', 'false', '0'):
        return False
    return None


def _header(values):
    keys = [_key(value) for value in values]
    name_key = next((key for key in keys if key in NAME_HEADERS), None)
    if name_key and {'numer umowy', 'umowa aktywna'} <= set(keys):
        return keys.index(name_key), keys
    return None


def _field_columns(name_column, keys):
    columns = [(index, key) for index, key in enumerate(keys) if key and index != name_column and key != 'lp']
    # In the full register, prefer AL/AM over duplicate headings elsewhere.
    # AN (CEIDG) identifies the layout when the authorization headers are blank.
    for key, index in AUTHORIZATION_COLUMNS.items():
        heading = keys[index]
        if heading == key or (keys[39] == 'ceidg' and heading in ('', f'{key} 1', f'{key}1')):
            columns = [(column, field) for column, field in columns if field != key and column != index]
            columns.append((index, key))
    return sorted(columns)


def _load_rows(filepath):
    source = Path(filepath)
    if source.suffix.lower() not in ('.xlsx', '.xlsm'):
        raise ValueError('Wybierz rejestr umów w formacie XLSX lub XLSM.')
    try:
        workbook = load_workbook(source, data_only=True, read_only=True, keep_links=False)
    except (OSError, InvalidFileException, BadZipFile, ValueError, KeyError) as error:
        raise ValueError('Nie można odczytać tego pliku Excel.') from error
    imported = []
    found_header = False
    try:
        for sheet in workbook.worksheets:
            rows = enumerate(sheet.iter_rows(max_col=100, values_only=True), 1)
            for number, values in rows:
                header = _header(values)
                if header is not None or number >= 30:
                    break
            else:
                continue
            if header is None:
                continue
            found_header = True
            name_column, keys = header
            field_columns = _field_columns(name_column, keys)
            for number, values in rows:
                name = _text(values[name_column])
                fields = {key: text for index, key in field_columns if (text := _text(values[index]))}
                if not name and not fields:
                    continue
                if len(imported) >= MAX_ROWS:
                    raise ValueError('Rejestr przekracza 15 000 wpisów.')
                if len(name) > 500 or any(len(value) > 4000 for value in fields.values()):
                    raise ValueError(f'Arkusz „{sheet.title}”, wiersz {number} zawiera zbyt długi wpis.')
                imported.append({'sheet': sheet.title, 'row': number, 'name': name, 'fields': fields})
    finally:
        workbook.close()
    if not found_header:
        raise ValueError('Brak nagłówków Nazwisko, imię / Nazwa firmy, Numer Umowy oraz Umowa Aktywna.')
    return imported


def _note(fields, *, legacy=False):
    lines = []
    annual = defaultdict(list)
    for key, value in fields.items():
        if key in REMARK_HEADERS and not legacy:
            continue
        match = re.fullmatch(r'(\d{4}) (ksiegowosc|kadry)', key)
        if match:
            annual[match[2]].append(f'{match[1]}: {value}')
        else:
            label = ('Uwagi i wycofanie pełnomocnictw' if key in REMARK_HEADERS - {'uwagi'}
                     else COLUMNS.get(key, key.capitalize()))
            lines.append(f'{label} — {value}')
    for key, label in (('ksiegowosc', 'Księgowość'), ('kadry', 'Kadry')):
        if annual[key]:
            lines.append(f'{label} — ' + ', '.join(sorted(annual[key])))
    return '\n'.join((NOTE_TITLE, *lines)) if lines else ''


def _unique(values):
    distinct = set(filter(None, values))
    return distinct.pop() if len(distinct) == 1 else ''


def _preferred_rows(rows):
    return [fields for fields in rows if _active(fields.get('umowa aktywna')) is True] or rows


def _company_updates(company, rows):
    preferred = _preferred_rows(rows)
    updates = {
        'numer_klienta': _unique(fields.get('numer') for fields in rows),
        'numer_umowy': _unique(fields.get('numer umowy') for fields in preferred),
    }
    renewals = [fields['nowa umowa'] for fields in preferred if fields.get('nowa umowa')]
    original = _unique(_date(fields.get('umowa podpisana', '')) for fields in preferred)
    if not renewals:
        updates['data_rozpoczecia_obslugi'] = original
    if len(preferred) == 1:
        fields = preferred[0]
        if (company['status'] == 'Archiwalne' and _active(fields.get('umowa aktywna')) is False
                and not fields.get('nowa umowa')):
            updates['data_zakonczenia_obslugi'] = _unique(
                _date(fields.get(key, '')) for key in ('umowa rozwiazana', 'umowa rozwiazana2', 'umowa rozwiazana 2')
            )
    updates = {key: value for key, value in updates.items() if value and not _text(company.get(key))}
    if renewals:
        dates = {_date(value) for value in renewals}
        existing = _text(company['data_rozpoczecia_obslugi'])
        if len(dates) == 1 and '' not in dates:
            renewed, = dates
            if renewed != existing and (not existing or _date(existing) == original):
                updates['data_rozpoczecia_obslugi'] = renewed
    return updates


def _authorization_updates(rows, employees, granted):
    revoked = set()
    expired = False
    initials_by_type = defaultdict(set)
    for fields in _preferred_rows(rows):
        remarks = ' '.join(fields.get(key, '') for key in sorted(REMARK_HEADERS))
        normalized = _key(remarks)
        expired |= 'pelnomocnictwa stracily waznosc' in normalized or 'wycofano pelnomocnictwa' in normalized
        revoked.update(('UPL' if label.startswith('OPL') else 'PEL', initials)
                       for label, markers in REVOCATION.findall(remarks.upper())
                       for initials in re.findall(INITIALS, markers))
        for typ in PELNOMOCNICTWO_TYPES:
            value = normalize('NFC', fields.get(typ.lower(), '').upper())
            initials_by_type[typ].update(token for token in re.split(r'[,.;/\s]+', value)
                                         if re.fullmatch(INITIALS, token))
    assignments = []
    messages = []
    for typ, initials_list in initials_by_type.items():
        for initials in sorted(initials_list):
            matches = employees.get(initials, ())
            if expired or (typ, initials) in revoked:
                messages.append(f'{typ} {initials} — wygasło lub odwołane w rejestrze')
            elif len(matches) != 1:
                status = 'niejednoznaczne inicjały' if matches else 'brak pracownika dla inicjałów'
                messages.append(f'{typ} {initials} — {status}')
            elif (typ, matches[0]) not in granted:
                assignments.append((typ, matches[0]))
                messages.append(f'{typ} {initials}')
    return assignments, messages


def _build_plan(conn, source_rows):
    companies = {row['id']: dict(row) for row in conn.execute("""
        SELECT id, nazwa, nazwa_skrocona, status, numer_klienta, numer_umowy,
               data_rozpoczecia_obslugi, data_zakonczenia_obslugi FROM firmy
    """)}
    exact = defaultdict(set)
    reordered = defaultdict(set)
    for company_id, company in companies.items():
        for label in ('nazwa', 'nazwa_skrocona'):
            name = _key(company[label])
            if name:
                exact[name].add(company_id)
                reordered[tuple(sorted(name.split()))].add(company_id)

    preview = []
    grouped = defaultdict(list)
    for row in source_rows:
        key = _key(row['name'])
        candidates = sorted(exact.get(key) or reordered.get(tuple(sorted(key.split())), ()))
        if len(candidates) == 1:
            company_id = candidates[0]
            match = companies[company_id]
            grouped[company_id].append(row['fields'])
            outcome = 'Dopasowano'
            display = match['nazwa']
            status = match['status'] or ''
        else:
            outcome = 'Kilka pasujących firm' if candidates else 'Brak firmy po nazwie'
            display = ', '.join(f"{companies[i]['nazwa']} (#{i})" for i in candidates)
            status = ''
        preview.append({
            'location': f"{row['sheet']} · {row['row']}", 'name': row['name'],
            'company': display, 'status': status, 'outcome': outcome,
            'company_id': candidates[0] if len(candidates) == 1 else None,
        })

    known, granted, employees = defaultdict(set), defaultdict(set), defaultdict(list)
    if grouped:
        for note in conn.execute(
            "SELECT firma_id, tresc FROM company_notes WHERE firma_id = ANY(%s) AND left(tresc, %s) = %s",
            (sorted(grouped), len(NOTE_TITLE), NOTE_TITLE),
        ):
            known[note['firma_id']].add(note['tresc'])
        if any(fields.get('upl') or fields.get('pel') for rows in grouped.values() for fields in rows):
            for entry in conn.execute('SELECT id, imie, nazwisko FROM pracownicy WHERE COALESCE(aktywny, 1) = 1 ORDER BY id'):
                names = re.findall(r'[^\W\d_]+', f"{entry['imie'] or ''} {entry['nazwisko'] or ''}")
                aliases = {employee_initials(entry['imie'], entry['nazwisko'])}
                if len(names) == 3:
                    aliases.add(''.join(name[0] for name in names).upper())
                for alias in aliases:
                    employees[normalize('NFC', alias)].append(entry['id'])
            for entry in conn.execute(
                'SELECT firma_id, typ, pracownik_id FROM pelnomocnictwa WHERE firma_id = ANY(%s)', (sorted(grouped),),
            ):
                granted[entry['firma_id']].add((entry['typ'], entry['pracownik_id']))
    changes = {}
    messages_by_company = {}
    for company_id, rows in sorted(grouped.items()):
        notes = list(dict.fromkeys(
            note for fields in rows if (note := _note(fields)) and note not in known[company_id]
            and _note(fields, legacy=True) not in known[company_id]
        ))
        fields = _company_updates(companies[company_id], rows)
        grants, messages = _authorization_updates(rows, employees, granted[company_id])
        messages_by_company[company_id] = (
            [f'{FIELD_LABELS[key]} = {value}' for key, value in fields.items()]
            + (['Notatki z rejestru'] if notes else []) + messages
        )
        if fields or notes or grants:
            changes[company_id] = {'fields': fields, 'notes': notes, 'grants': grants}
    for row in preview:
        if messages := messages_by_company.get(row.pop('company_id')):
            row['changes'] = ', '.join(messages)

    digest = sha256(json.dumps([source_rows, preview, changes], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    result = {
        'confirmation': digest,
        'rows': preview,
        'companies': len(grouped),
        'updated': len(changes),
        'notes': sum(len(change['notes']) for change in changes.values()),
        'authorizations': sum(len(change['grants']) for change in changes.values()),
        'skipped': len(preview) - sum(map(len, grouped.values())),
    }
    return result, changes


def _write_changes(conn, changes, actor_id):
    updates = (
        (company_id, fields.get('numer_klienta'), fields.get('numer_umowy'),
         fields.get('data_rozpoczecia_obslugi'), fields.get('data_zakonczenia_obslugi'))
        for company_id, change in changes.items() if (fields := change['fields'])
    )
    for batch in batched(updates, 500):
        conn.execute("""
            UPDATE firmy f
            SET numer_klienta = COALESCE(src.numer_klienta, f.numer_klienta),
                numer_umowy = COALESCE(src.numer_umowy, f.numer_umowy),
                data_rozpoczecia_obslugi = COALESCE(src.data_rozpoczecia_obslugi, f.data_rozpoczecia_obslugi),
                data_zakonczenia_obslugi = COALESCE(src.data_zakonczenia_obslugi, f.data_zakonczenia_obslugi)
            FROM unnest(%s::integer[], %s::text[], %s::text[], %s::text[], %s::text[])
                AS src(id, numer_klienta, numer_umowy, data_rozpoczecia_obslugi, data_zakonczenia_obslugi)
            WHERE f.id = src.id
        """, tuple(map(list, zip(*batch, strict=True))))

    notes = ((company_id, note) for company_id, change in changes.items() for note in change['notes'])
    for batch in batched(notes, 100):
        company_ids, texts = map(list, zip(*batch, strict=True))
        conn.execute("""
            INSERT INTO company_notes(firma_id, tresc, autor_id)
            SELECT firma_id, tresc, %s FROM unnest(%s::integer[], %s::text[]) AS imported(firma_id, tresc)
        """, (actor_id, company_ids, texts))
    grants = ((company_id, typ, employee_id) for company_id, change in changes.items()
              for typ, employee_id in change['grants'])
    for batch in batched(grants, 500):
        conn.execute("""
            INSERT INTO pelnomocnictwa(firma_id, typ, pracownik_id)
            SELECT * FROM unnest(%s::integer[], %s::text[], %s::integer[])
            ON CONFLICT DO NOTHING
        """, tuple(map(list, zip(*batch, strict=True))))


@office_endpoint('app.companies.contract_register_import.import_contract_register')
def import_contract_register(filepath, actor_id, *, confirmation=None):
    if not is_administrator(actor_id):
        raise PermissionError('Tylko administrator może importować rejestr umów.')
    rows = _load_rows(filepath)
    with get_conn() as conn:
        report, changes = _build_plan(conn, rows)
        if confirmation is None:
            return report
        stale = 'Dane klientów lub plik zmieniły się od podglądu. Otwórz ponownie import.'
        if report['confirmation'] != confirmation:
            raise ValueError(stale)
        if changes:
            conn.execute('SELECT id FROM firmy WHERE id = ANY(%s) ORDER BY id FOR UPDATE', (list(changes),)).fetchall()
            report, changes = _build_plan(conn, rows)
            if report['confirmation'] != confirmation:
                raise ValueError(stale)
            _write_changes(conn, changes, actor_id)
        log_import(conn, 'company_contract_register', source=Path(filepath).name, updated=report['updated'],
                   details={key: report[key] for key in ('notes', 'authorizations', 'skipped')}, user_id=actor_id)
    return {key: value for key, value in report.items() if key not in ('confirmation', 'rows')}
