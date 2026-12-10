"""Import confirmed CEIDG memberships into the company partner records."""
from collections import Counter, defaultdict
import logging

from app.companies.ceidg_api import ceidg_settings, get_ceidg_civil_partners
from app.companies.identities import is_civil
from app.db.dao_conn import get_conn
from app.utils.nip import normalize_nip

logger = logging.getLogger(__name__)


def _nip(value):
    try:
        return normalize_nip(value)
    except ValueError:
        return ''


def _name(first, last):
    return ' '.join(f'{first or ""} {last or ""}'.casefold().split())


def save_registry_partners(conn, company, company_nip, records):
    """Merge inside the caller's transaction while it locks the company row."""
    if not company or not is_civil(company) or not company_nip or _nip(company['nip']) != company_nip:
        return 0
    company_id = company['id']
    candidates = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        nip = _nip(record.get('nip'))
        first = str(record.get('imie') or '').strip()
        last = str(record.get('nazwisko') or '').strip()
        if nip and nip != company_nip and first and last:
            candidates.setdefault(nip, (first, last))
    if not candidates:
        return 0

    existing_nips = set()
    without_nip = defaultdict(list)
    for partner in conn.execute('''SELECT id,nip,imie_pierwsze,nazwisko FROM udzialowcy
                                   WHERE firma_id=%s FOR UPDATE''', (company_id,)):
        if nip := _nip(partner['nip']):
            existing_nips.add(nip)
        elif not str(partner['nip'] or '').strip():
            without_nip[_name(partner['imie_pierwsze'], partner['nazwisko'])].append(partner['id'])
    name_counts = Counter(_name(*name) for name in candidates.values())
    changed = 0
    for nip, (first, last) in candidates.items():
        if nip in existing_nips:
            continue
        name = _name(first, last)
        matching = without_nip[name]
        if matching:
            if len(matching) != 1 or name_counts[name] != 1:
                continue
            conn.execute('UPDATE udzialowcy SET nip=%s WHERE id=%s', (nip, matching[0]))
        else:
            conn.execute('''INSERT INTO udzialowcy (firma_id,imie_pierwsze,nazwisko,nip)
                            VALUES (%s,%s,%s,%s)''', (company_id, first, last, nip))
        changed += 1
    return changed


def refresh_civil_partners(company_ids=None, *, stop=None):
    if not ceidg_settings()[0]:
        return 0
    with get_conn() as conn:
        if company_ids is None:
            companies = conn.execute('''SELECT id,nip,forma_dzialalnosci FROM firmy
                                        WHERE COALESCE(status,'Aktywne') <> 'Archiwalne' ORDER BY id''').fetchall()
        else:
            companies = conn.execute('''SELECT id,nip,forma_dzialalnosci FROM firmy
                                        WHERE id=ANY(%s) ORDER BY id''', (list(company_ids),)).fetchall()

    changed = 0
    for company in companies:
        if stop is not None and stop.is_set():
            break
        if not is_civil(company) or not (nip := _nip(company['nip'])):
            continue
        try:
            records = get_ceidg_civil_partners(nip)
        except ValueError as error:
            logger.warning('Nie udało się odczytać wspólników firmy ID %s: %s', company['id'], error)
            continue
        if records:
            with get_conn() as conn:
                current = conn.execute('SELECT id,nip,forma_dzialalnosci FROM firmy WHERE id=%s FOR UPDATE',
                                       (company['id'],)).fetchone()
                changed += save_registry_partners(conn, current, nip, records)
    return changed
