"""Versioned, company-bound e-ZLA export for the enova add-on (server only)."""
import base64
from datetime import datetime
import hashlib
import json
import re
from zoneinfo import ZoneInfo

from app.companies.identities import payer_nips
from app.db.dao_companies import get_partners
from app.db.dao_conn import get_conn
from app.db.dao_app_settings import get_setting
from app.integrations.enova.accounting import require_access
from app.integrations.enova.document_counts import normalize_nip
from app.integrations.ezla.report import MAX_DOCUMENTS, parse_report
from app.security.authorization import assigned_company_ids, can
from app.utils.crypto import decrypt_password
from app.utils.months import month_bounds

PAGE_BYTES = 16 * 1024 * 1024


def _authorized_company(conn, actor_id, nip):
    require_access(actor_id)
    if not can(actor_id, 'can_export_data'):
        raise PermissionError('Brak uprawnienia do eksportu e-ZLA.')
    if not isinstance(nip, str) or not re.fullmatch(r'[0-9]{10}', nip):
        raise ValueError('Podaj NIP firmy z bieżącej bazy enova.')
    candidates = conn.execute('SELECT id,nip,forma_dzialalnosci FROM firmy WHERE id=ANY(%s)',
                              (list(assigned_company_ids(actor_id)),)).fetchall()
    companies = []
    for row in candidates:
        try:
            candidate_nip = normalize_nip(row['nip'])
        except ValueError:
            # An unrelated, unconfigured company must not break this export.
            continue
        if candidate_nip == nip:
            companies.append(row)
    if len(companies) != 1:
        raise PermissionError('NIP nie wskazuje jednej dostępnej firmy w Biuro.')
    return companies[0]


def report_prefix(company_id):
    return f'ezla_report_{company_id}_'


def import_receipt_key(report_key):
    return 'ezla_import_' + report_key.removeprefix('ezla_report_')


def record_import_receipts(actor_id, value):
    """Persist only outcomes for rows in company-bound reports already stored by Biuro."""
    documents = value.get('documents')
    if not isinstance(documents, list) or not 1 <= len(documents) <= 1000:
        raise ValueError('Nieprawidłowa partia potwierdzeń e-ZLA.')
    checked_at = datetime.now(ZoneInfo('Europe/Warsaw')).isoformat()
    with get_conn() as conn:
        company = _authorized_company(conn, actor_id, value.get('company_nip'))
        prefix = report_prefix(company['id'])
        grouped = {}
        for document in documents:
            if not isinstance(document, dict):
                raise ValueError('Nieprawidłowe potwierdzenie e-ZLA.')
            key, index, state = document.get('report_id'), document.get('index'), document.get('state')
            if not isinstance(key, str) or not re.fullmatch(re.escape(prefix) + r'[a-f0-9]{64}', key):
                raise PermissionError('Potwierdzenie nie dotyczy tej firmy w Biuro.')
            if type(index) is not int or not 0 <= index < MAX_DOCUMENTS or state not in ('imported', 'review'):
                raise ValueError('Nieprawidłowa pozycja lub status importu e-ZLA.')
            statuses = grouped.setdefault(key, {})
            if str(index) in statuses:
                raise ValueError('Powtórzona pozycja w potwierdzeniu e-ZLA.')
            statuses[str(index)] = {'state': state, 'checked_at': checked_at}

        reports = conn.execute("""
            SELECT klucz, wartosc::jsonb->>'document_count' AS document_count
            FROM app_settings WHERE klucz = ANY(%s)
        """, (sorted(grouped),)).fetchall()
        if len(reports) != len(grouped):
            raise ValueError('Potwierdzenie dotyczy raportu nieobecnego w Biuro.')
        for row in reports:
            if row['document_count'] is not None and max(map(int, grouped[row['klucz']])) >= int(row['document_count']):
                raise ValueError('Potwierdzenie dotyczy pozycji spoza raportu e-ZLA.')
        payload = {import_receipt_key(key): statuses for key, statuses in grouped.items()}
        conn.execute("""
            INSERT INTO app_settings(klucz, wartosc)
            SELECT key, value::text FROM jsonb_each(%s::jsonb) ORDER BY key
            ON CONFLICT(klucz) DO UPDATE
            SET wartosc = (app_settings.wartosc::jsonb || EXCLUDED.wartosc::jsonb)::text
        """, (json.dumps(payload),))
    return {'ok': True}


def export_reports(actor_id, value):
    nip, month, after = value.get('company_nip'), value.get('month'), value.get('after', '')
    if not isinstance(month, str):
        raise ValueError('Podaj miesiąc YYYY-MM.')
    month_bounds(month)
    if not isinstance(after, str) or (after and not re.fullmatch(r'ezla_report_[0-9]+_[a-f0-9]{64}', after)):
        raise ValueError('Nieprawidłowy znacznik strony.')
    with get_conn() as conn:
        company = _authorized_company(conn, actor_id, nip)
        prefix = report_prefix(company['id'])
        # Materialize the exact company's subset before casting mixed settings to JSON.
        rows = conn.execute('''WITH reports AS MATERIALIZED (
            SELECT klucz,wartosc FROM app_settings WHERE starts_with(klucz,%s)
        ) SELECT klucz FROM reports WHERE klucz>%s AND
            ((wartosc::jsonb->'months') ? %s OR wartosc::jsonb->>'needs_review'='true')
            ORDER BY klucz LIMIT 51''', (prefix, after, month)).fetchall()
    allowed = payer_nips(company, get_partners(company['id']))
    reports, size, cursor = [], 0, ''
    for row in rows[:50]:
        # Select small keys first. Fetching 51 encrypted XML blobs at once would
        # defeat the page memory limit before the response had even been built.
        stored = get_setting(row['klucz'])
        if stored is None:
            raise ValueError('Raport usunięto podczas pobierania. Ponów import.')
        metadata = json.loads(stored)
        raw = base64.b64decode(decrypt_password(metadata['xml_enc']), validate=True)
        parsed = parse_report(raw)
        checksum = hashlib.sha256(raw).hexdigest()
        if parsed.nip not in allowed or row['klucz'] != prefix + checksum:
            raise ValueError('Raport e-ZLA nie zgadza się z firmą lub sumą kontrolną. Sprawdź serwer Biuro.')
        if reports and size + len(raw) > PAGE_BYTES:
            cursor = reports[-1]['id']
            break
        reports.append({'id': row['klucz'], 'sha256': checksum, 'payer_nip': parsed.nip,
                        'xml': base64.b64encode(raw).decode('ascii')})
        size += len(raw)
    else:
        if len(rows) > 50:
            cursor = reports[-1]['id']
    # No credentials, SQL connection information, or office encryption key belong here.
    return {'schema': 1, 'company_nip': nip, 'month': month, 'reports': reports, 'next': cursor}
