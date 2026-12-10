"""Idempotent inbox: persist first, apply atomically, retry unresolved entries."""
from app.remote.boundary import endpoint as office_endpoint
from collections import defaultdict
import hashlib
import re
from datetime import datetime
from zoneinfo import ZoneInfo
from app.db.dao_conn import get_conn
from app.utils.saldeo_status import MONTHS

COMPLETE = re.compile(r'(?:Klient\s*\((?P<wrapped>[^)]+)\)|(?P<plain>[^\n]+?))\s+informuje\s+o\s+dostarczeniu\s+(?:kompletu\s+)?dokument\w*\s+za\s+(?P<month>\d{1,2})\s*[/.-]\s*(?P<year>\d{4})', re.I)


def fold(text):
    return re.sub(r'\s+', ' ', text.strip()).casefold()


def verification_company_names():
    """Use full and short names only when the names identify one Biuro client."""
    from .browser import _normalized_context

    with get_conn() as conn:
        rows = conn.execute('SELECT id,nazwa_saldeo_firmy,nazwa,nazwa_skrocona FROM firmy').fetchall()
    owners = defaultdict(set)
    names = {}
    for row in rows:
        company_id, saldeo, full, short = row
        labels = {normalized for label in (saldeo, full, short) if (normalized := _normalized_context(label))}
        names[company_id] = labels
        for label in labels:
            owners[label].add(company_id)
    return {
        key: {label for label in names[company_id] if owners[label] == {company_id}}
        for company_id, saldeo, _, _ in rows
        if (key := _normalized_context(saldeo)) and owners[key] == {company_id}
    }


def parse(text):
    match = COMPLETE.search(text)
    if match:
        if not 1 <= int(match['month']) <= 12 or not 2000 <= int(match['year']) <= 2100:
            return None
        return (match['wrapped'] or match['plain']).strip(), f"{match['year']}-{int(match['month']):02d}"
    card = re.search(r'(?m)^[ \t]*(?P<name>[^\n]+?)[ \t]+[-–—][ \t]+Komplet[ \t]+dokumentów\s+(?P<month>[^\W\d_]+)[ \t]+(?P<year>20[0-9]{2})\b',text,re.I)
    if not card:
        return None
    month = MONTHS.get(card['month'].casefold())
    if not month:
        return None
    return card['name'].strip(), f"{card['year']}-{month:02d}"


def _event_identity(item, source):
    body = str(item['text']).strip()[:8000]
    if not body:
        return None
    stamp = str(item.get('time') or '')[:100]
    card = str(item.get('title') or '').strip() + '\n' + str(item.get('period') or '').strip()
    parsed = parse(card) or parse(body)
    identity = ('complete:' + fold(parsed[0]) + ':' + parsed[1]) if parsed else (
        str(item.get('id') or '') + '\n' + fold(body) + '\n' + stamp)
    key = hashlib.sha256((source + '\n' + identity).encode()).hexdigest()
    return key, body, stamp, parsed


def verified_event_keys(items, source):
    keys = {}
    for item in items:
        basis = item.get('completion_basis')
        if basis not in ('verified', 'inferred_previous_month'):
            continue
        identity = _event_identity(item, source)
        if identity and identity[3]:
            key = identity[0]
            previous = keys.get(key) or {}
            if previous.get('basis') != 'verified':
                keys[key] = {
                    'basis': basis,
                    'source_period': item.get('source_period') or item.get('period'),
                }
    return keys


def ingest(items, source):
    """A failed page/batch rolls back its records, allowing a full retry next poll."""
    inserted = 0
    with get_conn() as conn:
        for item in items:
            identity = _event_identity(item, source)
            if not identity:
                continue
            key, body, stamp, parsed = identity
            basis = item.get('completion_basis')
            if basis not in ('verified', 'inferred_previous_month'):
                basis = 'legacy'
            source_period = (item.get('source_period') or item.get('period')) if basis != 'legacy' else None
            result = conn.execute('''INSERT INTO saldeo_web_events
                (event_key,body,source_time,company_name,miesiac,source_period,completion_basis,state)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT(event_key) DO NOTHING''',
                (key, body, stamp, parsed[0] if parsed else None, parsed[1] if parsed else None,
                 source_period, basis, 'pending' if parsed else 'ignored'))
            inserted += result.rowcount
    return inserted


def apply_pending(verified_keys=None):
    if verified_keys is not None and not verified_keys:
        return 0
    applied = 0
    with get_conn() as conn:
        if isinstance(verified_keys, dict):
            confirmed = [(key, evidence['source_period']) for key, evidence in verified_keys.items()
                         if evidence.get('basis') == 'verified' and evidence.get('source_period')]
            if confirmed:
                keys, periods = map(list, zip(*confirmed))
                # Refresh history evidence without reapplying the monthly status.
                conn.execute("""UPDATE saldeo_web_events AS event
                    SET source_period=evidence.period, completion_basis='verified'
                    FROM unnest(%s::text[], %s::text[]) AS evidence(key, period)
                    WHERE event.event_key=evidence.key AND event.state='applied'
                      AND (event.completion_basis IS DISTINCT FROM 'verified' OR NULLIF(event.source_period, '') IS NULL)
                """, (keys, periods))
        companies = conn.execute("SELECT id,nazwa_saldeo_firmy FROM firmy WHERE NULLIF(trim(nazwa_saldeo_firmy),'') IS NOT NULL").fetchall()
        by_name = {}
        for company in companies:
            by_name.setdefault(fold(company[1]), []).append(company[0])
        query = """SELECT event_key,company_name,miesiac FROM saldeo_web_events
            WHERE state IN ('pending','needs_mapping')"""
        params = ()
        if verified_keys is not None:
            query += ' AND event_key=ANY(%s)'
            params = (list(verified_keys),)
        query += """ ORDER BY (state='pending') DESC, attempts, detected_at, event_key LIMIT 500
            FOR UPDATE SKIP LOCKED"""
        events = conn.execute(query, params).fetchall()
        for key, name, month in events:
            ids = by_name.get(fold(name), [])
            if len(ids) != 1:
                conn.execute("UPDATE saldeo_web_events SET state='needs_mapping',attempts=attempts+1 WHERE event_key=%s", (key,))
                continue
            today = datetime.now(ZoneInfo('Europe/Warsaw')).date().isoformat()
            conn.execute('''INSERT INTO statusy_miesieczne(firma_id,miesiac,dokumenty_dostarczone,data_dostarczenia)
                VALUES (%s,%s,1,%s) ON CONFLICT(firma_id,miesiac) DO UPDATE SET
                dokumenty_dostarczone=1,data_dostarczenia=EXCLUDED.data_dostarczenia
                WHERE COALESCE(statusy_miesieczne.dokumenty_dostarczone,0)=0''', (ids[0], month, today))
            if verified_keys is None:
                conn.execute("UPDATE saldeo_web_events SET state='applied',firma_id=%s,applied_at=now(),attempts=attempts+1 WHERE event_key=%s", (ids[0], key))
            else:
                verification = verified_keys.get(key, {}) if isinstance(verified_keys, dict) else {}
                basis = verification.get('basis', 'verified')
                source_period = verification.get('source_period')
                conn.execute("""UPDATE saldeo_web_events SET state='applied',firma_id=%s,completion_basis=%s,
                    source_period=COALESCE(%s,source_period),applied_at=now(),attempts=attempts+1
                    WHERE event_key=%s""", (ids[0], basis, source_period, key))
            applied += 1
    return applied


@office_endpoint('app.integrations.saldeo_web.history.list_history')
def list_history(actor_id, limit=500):
    from app.security.authorization import is_administrator, assigned_company_ids, allowed_tabs
    # Use the same company visibility rules as the rest of Biuro.
    if is_administrator(actor_id):
        with get_conn() as conn:
            return [dict(row) for row in conn.execute('SELECT * FROM saldeo_web_events ORDER BY detected_at DESC LIMIT %s', (limit,)).fetchall()]
    if not {'Widok miesięczny', 'Sprawdzanie'}.intersection(allowed_tabs(actor_id)):
        return []
    ids = assigned_company_ids(actor_id)
    with get_conn() as conn:
        return [dict(row) for row in conn.execute('SELECT * FROM saldeo_web_events WHERE firma_id=ANY(%s) ORDER BY detected_at DESC LIMIT %s', (list(ids), limit)).fetchall()]


@office_endpoint('app.integrations.saldeo_web.history.notification_batches')
def notification_batches(actor_id):
    """Group one applied transaction into one inbox notification instead of a popup per firm."""
    rows = list_history(actor_id, 200)
    batches = {}
    for row in rows:
        if row['state'] != 'applied':
            continue
        batches.setdefault(str(row['applied_at']), []).append(row)
    notifications = []
    for batch in list(batches.values())[:20]:
        if any(row.get('completion_basis') == 'inferred_previous_month' for row in batch):
            title = 'Saldeo: lokalne wnioskowanie poprzedniego miesiąca (Saldeo bez zmian)'
        elif all(row.get('completion_basis') == 'verified' for row in batch):
            title = 'Saldeo: potwierdzono komplet dokumentów w Saldeo'
        else:
            title = 'Saldeo: komplet dokumentów'
        notifications.append({
            'key': 'saldeo:' + hashlib.sha256('|'.join(sorted(r['event_key'] for r in batch)).encode()).hexdigest(),
            'kind': 'saldeo', 'title': f"{title} — {len(batch)} zgłoszeń: " + ', '.join(
                f"{r['company_name']} ({r['miesiac']})" for r in batch[:5]),
            'target': {'kind': 'saldeo'},
        })
    return notifications
