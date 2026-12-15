"""Idempotent inbox: persist first, apply atomically, retry unresolved entries."""
from app.remote.boundary import endpoint as office_endpoint
import hashlib
import re
from datetime import datetime
from zoneinfo import ZoneInfo
from app.db.dao_conn import get_conn
from app.utils.saldeo_names import load_company_name_index, matching_companies
from app.utils.saldeo_status import MONTHS

COMPLETE = re.compile(r'(?:Klient\s*\((?P<wrapped>[^\n]+?)\)|(?P<plain>[^\n]+?))\s+informuje\s+o\s+dostarczeniu\s+(?:kompletu\s+)?dokument\w*\s+za\s+(?P<month>\d{1,2})\s*[/.-]\s*(?P<year>\d{4})', re.I)


def fold(text):
    return re.sub(r'\s+', ' ', text.strip()).casefold()


def verification_company_names():
    with get_conn() as conn:
        _, aliases = load_company_name_index(conn)
    return aliases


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
        if item.get('completion_basis') != 'verified':
            continue
        identity = _event_identity(item, source)
        if identity and identity[3]:
            key = identity[0]
            keys.setdefault(key, {
                'basis': 'verified',
                'source_period': item.get('source_period') or item.get('period'),
            })
    return keys


def _source_datetime(stamp):
    value = ' '.join((stamp or '').split())
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        for pattern in ('%d-%m-%Y, %H:%M', '%d-%m-%Y, %H:%M:%S'):
            try:
                parsed = datetime.strptime(value, pattern)
                break
            except ValueError:
                continue
        else:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=ZoneInfo('Europe/Warsaw'))


def _refresh_source_time(conn, key, stamp):
    current_time = _source_datetime(stamp)
    if current_time is None:
        return
    event = conn.execute('SELECT source_time, detected_at FROM saldeo_web_events WHERE event_key=%s FOR UPDATE',
                         (key,)).fetchone()
    if event is None:
        return
    previous_time = _source_datetime(event['source_time'])
    if previous_time is not None and current_time <= previous_time:
        return
    conn.execute('''UPDATE saldeo_web_events SET source_time=%s,
        detected_at=CASE WHEN %s THEN now() ELSE detected_at END WHERE event_key=%s''',
                 (stamp, current_time > (previous_time or event['detected_at']), key))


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
            if not result.rowcount and parsed and basis == 'verified':
                _refresh_source_time(conn, key, stamp)
    return inserted


def apply_pending(verified_keys=None):
    if isinstance(verified_keys, dict):
        verified_keys = {key: evidence for key, evidence in verified_keys.items()
                         if evidence.get('basis') == 'verified'}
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
        registered, aliases = load_company_name_index(conn)
        query = """SELECT event_key,company_name,miesiac FROM saldeo_web_events
            WHERE state IN ('pending','needs_mapping')"""
        params = ()
        if verified_keys is not None:
            query += ' AND event_key=ANY(%s)'
            params = (list(verified_keys),)
        if not isinstance(verified_keys, dict):
            query += " AND completion_basis IS DISTINCT FROM 'inferred_previous_month'"
        query += """ ORDER BY (state='pending') DESC, attempts, detected_at, event_key LIMIT 500
            FOR UPDATE SKIP LOCKED"""
        events = conn.execute(query, params).fetchall()
        for key, name, month in events:
            matches = matching_companies(name, registered, aliases)
            if len(matches) != 1:
                conn.execute("UPDATE saldeo_web_events SET state='needs_mapping',attempts=attempts+1 WHERE event_key=%s", (key,))
                continue
            company_id = matches[0]['id']
            today = datetime.now(ZoneInfo('Europe/Warsaw')).date().isoformat()
            conn.execute('''INSERT INTO statusy_miesieczne(firma_id,miesiac,dokumenty_dostarczone,data_dostarczenia)
                VALUES (%s,%s,1,%s) ON CONFLICT(firma_id,miesiac) DO UPDATE SET
                dokumenty_dostarczone=1,data_dostarczenia=EXCLUDED.data_dostarczenia
                WHERE COALESCE(statusy_miesieczne.dokumenty_dostarczone,0)=0''', (company_id, month, today))
            if verified_keys is None:
                conn.execute("UPDATE saldeo_web_events SET state='applied',firma_id=%s,applied_at=now(),attempts=attempts+1 WHERE event_key=%s", (company_id, key))
            else:
                verification = verified_keys.get(key, {}) if isinstance(verified_keys, dict) else {}
                basis = verification.get('basis', 'verified')
                source_period = verification.get('source_period')
                conn.execute("""UPDATE saldeo_web_events SET state='applied',firma_id=%s,completion_basis=%s,
                    source_period=COALESCE(%s,source_period),applied_at=now(),attempts=attempts+1
                    WHERE event_key=%s""", (company_id, basis, source_period, key))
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
