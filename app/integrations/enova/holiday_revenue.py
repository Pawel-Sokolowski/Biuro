"""Read business revenue for the ZUS holiday check from Enova."""
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
import json
import re
from urllib.request import urlopen
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from app.integrations.enova.document_counts import fetch_counts, source_reads
from app.integrations.enova.query_defaults import bundled_directory
from app.utils.nip import normalize_nip

# Positions from the Ministry of Finance forms for tax years 2023–2026.
# Each entry lists the years, taxpayer fields, spouse fields and attachments
# whose revenue can fall outside the main form.
PIT_FIELDS = {
    ('PIT-28', 26): ((2023, 2024), (34, 44, 20, 22, 24), (), ()),
    ('PIT-28', 27): ((2025,), (35, 45, 21, 23, 25), (), ()),
    ('PIT-28', 28): ((2026,), (35, 45, 21, 23, 25), (), ()),
    ('PIT-36', 31): ((2023, 2024), (87, 75), (145, 76), (508, 510, 515)),
    ('PIT-36', 32): ((2025, 2026), (87, 75), (149, 76), (519, 521, 526)),
    ('PIT-36L', 20): ((2023, 2024), (28, 23, 25, 27), (), (177, 178, 186)),
    ('PIT-36L', 21): ((2025, 2026), (28, 23, 25, 27), (), (179, 180, 188)),
}


def _local(node):
    return node.tag.rsplit('}', 1)[-1]


def _child(node, name):
    return next((child for child in node if _local(child) == name), ())


def _text(node, name):
    child = _child(node, name)
    return (child.text or '').strip() if child != () else ''


def _nip(subject):
    nips = [node.text for node in subject.iter() if _local(node) == 'NIP'] if subject != () else []
    if len(nips) == 1:
        try:
            return normalize_nip(nips[0])
        except ValueError:
            pass
    return ''


def _amount(values, positions):
    fields = [values[f'P_{pos}'] for pos in positions if f'P_{pos}' in values]
    if not fields or any(not re.fullmatch(r'[0-9]{1,14}(?:\.[0-9]{1,2})?', value) for value in fields):
        return None
    return sum(map(Decimal, fields))


def _document(row, nips, years):
    body = row['declaration_xml']
    if (not isinstance(body, str) or len(body) > 500000
            or re.search(r'<!DOCTYPE|<!ENTITY', body, re.IGNORECASE)):
        return []
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        return []
    if _local(root) != 'Deklaracja' or not root.tag.startswith(('{http://crd.gov.pl/wzor/', '{https://crd.gov.pl/wzor/')):
        return []
    header = _child(root, 'Naglowek')
    form = _text(header, 'KodFormularza')
    revision = _text(header, 'WariantFormularza')
    year = row['tax_year']
    if (year not in years or _text(header, 'Rok') != str(year)
            or not re.fullmatch(r'[0-9]{1,2}', revision) or form not in ('PIT-28', 'PIT-36', 'PIT-36L')):
        return []
    layout = PIT_FIELDS.get((form, int(revision)))
    positions = _child(root, 'PozycjeSzczegolowe')
    values = {_local(field): (field.text or '').strip() for field in positions if field.text}
    purpose = _text(header, 'CelZlozenia')
    # A joint return can cover two individuals. Each amount comes from its own column.
    result = []
    for index in ((1, 2) if form == 'PIT-36' else (1,)):
        nip = _nip(_child(root, f'Podmiot{index}'))
        if not nip or nip not in nips:
            continue
        amount = None
        complete = False
        if layout is not None and year in layout[0]:
            amount = _amount(values, layout[index])
            complete = amount is not None and not any(
                values.get(f'P_{pos}', '0') != '0' for pos in layout[3]
            )
        result.append((nip, year, form, {
            'amount': amount, 'complete': complete, 'correction': purpose == '2',
            'accepted_at': row.get('accepted_at'), 'accepted': row['accepted'],
        }))
    return result


def _latest(candidates):
    if len(candidates) < 2:
        return next(iter(candidates), None)
    # Newer accepted corrections supersede earlier filings. Two original
    # returns or records without a reliable chronology need inspection.
    try:
        by_date = [(datetime.fromisoformat(item['accepted_at']), item) for item in candidates]
        by_date.sort(key=lambda item: item[0], reverse=True)
    except (ValueError, TypeError):
        return None
    newest = by_date[0][1]
    return newest if newest['correction'] and by_date[0][0] > by_date[1][0] else None


def revenue_by_person(rows, nips, years):
    grouped = defaultdict(list)
    for row in rows:
        for nip, year, form, candidate in _document(row, nips, years):
            grouped[(nip, year, form)].append(candidate)
    result = {nip: {} for nip in nips}
    for (nip, year, form), candidates in grouped.items():
        annual = result[nip].setdefault(str(year), {})
        filed = [item for item in candidates if item['accepted']]
        pending = any(not item['accepted'] and item['correction'] for item in candidates)
        chosen = _latest(filed) if filed else (candidates[0] if len(candidates) == 1 else None)
        annual[form] = {
            'amount': str(chosen['amount']) if chosen and chosen['amount'] is not None else None,
            'complete': bool(chosen and chosen['complete'] and (not filed or not pending)),
        }
        if not filed:
            annual[form]['filing_evidence'] = False
    return result


def add_accounting_evidence(result, rows, years):
    grouped = defaultdict(list)
    for row in rows:
        try:
            nip = normalize_nip(row['nip'])
        except ValueError:
            continue
        year = row['tax_year']
        if nip in result and year in years:
            grouped[nip, str(year)].append(str(row['revenue']))

    for (nip, year), amounts in grouped.items():
        annual = result[nip].setdefault(year, {})
        if any(report['amount'] is not None for report in annual.values()):
            continue
        amount = amounts[0] if len(amounts) == 1 else ''
        if not re.fullmatch(r'[0-9]{1,14}(?:\.[0-9]{1,2})?', amount):
            amount = None
        annual['Ewidencja Enovy'] = {'amount': amount, 'complete': False, 'accounting_evidence': True}


def read_revenue(config, source, nips, years):
    months = [f'{years[0]}-01', f'{years[-1]}-12']
    query = bundled_directory() / 'holiday-revenue.sql'
    with source_reads():
        rows = fetch_counts(config, {**source, 'count_query': str(query)}, months, result_kind='holiday_revenue')
        result = revenue_by_person(rows, nips, years)
        available_years = sum(any(report['amount'] is not None for report in annual.values())
                              for person in result.values() for annual in person.values())
        if available_years < len(nips) * len(years):
            ledger = (source.get('holiday_ledger_query') or config.get('holiday_ledger_query')
                      or str(bundled_directory() / 'holiday-ledger.sql'))
            rows = fetch_counts(config, {**source, 'count_query': ledger}, months, result_kind='holiday_ledger')
            add_accounting_evidence(result, rows, years)
    return result


# Table A, NBP archive, last working day of each calendar year.
PUBLISHED_RATES = {date(2024, 12, 31): Decimal('4.2730'), date(2025, 12, 31): Decimal('4.2267')}


@lru_cache(maxsize=32)
def _limit_on(day):
    if day in PUBLISHED_RATES:
        return PUBLISHED_RATES[day] * 2000000
    url = f'https://api.nbp.pl/api/exchangerates/rates/a/eur/{day.isoformat()}/?format=json'
    with urlopen(url, timeout=5) as response:
        payload = json.loads(response.read(16384), parse_float=Decimal)
    if payload['table'] != 'A' or payload['code'] != 'EUR' or len(payload['rates']) != 1:
        raise ValueError('Nieprawidłowa odpowiedź NBP.')
    rate = payload['rates'][0]
    value = Decimal(str(rate['mid']))
    if rate['effectiveDate'] != day.isoformat() or not value.is_finite() or value <= 0:
        raise ValueError('Nieprawidłowy kurs NBP.')
    return value * 2000000


def annual_limit(year):
    """Use table A on the last Polish working day before the application year."""
    from app.services.email_reminders import polish_holiday

    day = date(year - 1, 12, 31)
    while day.weekday() >= 5 or polish_holiday(day):
        day -= timedelta(days=1)
    if day > datetime.now(ZoneInfo('Europe/Warsaw')).date():
        return None, day.isoformat()
    try:
        limit = _limit_on(day)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        return None, day.isoformat()
    return limit, day.isoformat()


def income_suggestion(revenue, years, limit):
    # Distinct PIT forms can refer to the same activity. Ask the operator to
    # check their scope before treating their sum as a yearly total.
    totals = []
    for year in years:
        reports = list(revenue.get(str(year), {}).values())
        if len(reports) == 1 and reports[0]['complete'] and reports[0].get('filing_evidence', True):
            totals.append(Decimal(reports[0]['amount']))
    if len(totals) == 2 and not any(totals):
        return True
    if limit is None:
        return None
    if any(0 < value <= limit for value in totals):
        return True
    if len(totals) == 2 and all(value > limit for value in totals):
        return False
    return None
