"""Scheduled reminders. No SMTP retry after an ambiguous delivery result."""
from __future__ import annotations
from app.remote.boundary import endpoint as office_endpoint

from copy import deepcopy
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import lru_cache
import json
import logging
from string import Formatter
from zoneinfo import ZoneInfo

from app.db.dao_app_settings import get_setting, set_setting
from app.db.dao_conn import get_conn
from app.db.dao_payments import INVOICE_PAYMENT_MATCH, payment_data_ready_on
from app.invoices.invoice_delivery import parse_recipients
from app.utils.months import document_deadline
from .reminder_recipients import document_recipients, select_payment_recipient

logger = logging.getLogger(__name__)
SETTINGS_KEY = 'automatic_email_reminders'
FIELDS = {'firma', 'miesiac', 'termin', 'numer', 'pozostalo'}
DEFAULTS = {
    'templates': [
        {'name': 'Brak dokumentów', 'subject': 'Przypomnienie o dokumentach za {miesiac}',
         'body': 'Dzień dobry,\n\nProsimy o dostarczenie do biura kompletu dokumentów firmy {firma} za {miesiac}. Termin: {termin}.\n\nDziękujemy.'},
        {'name': 'Termin płatności', 'subject': 'Przypomnienie o płatności faktury {numer}',
         'body': 'Dzień dobry,\n\nPrzypominamy o płatności faktury {numer} dla {firma}. Termin płatności: {termin}. Pozostało do zapłaty: {pozostalo} PLN.\n\nDziękujemy.'},
    ],
    'documents': {'enabled': False, 'template': 'Brak dokumentów',
                  'offsets': [1], 'repeat': 3, 'time': '09:00', 'weekdays': [0, 1, 2, 3, 4], 'holidays': False},
    'payments': {'enabled': False, 'template': 'Termin płatności', 'offsets': [0, 2, 3],
                 'repeat': 3, 'time': '09:00', 'weekdays': [0, 1, 2, 3, 4], 'holidays': False},
}


@office_endpoint('app.services.email_reminders.load_settings')
def load_settings():
    result = deepcopy(DEFAULTS)
    raw = get_setting(SETTINGS_KEY)
    if raw:
        saved = json.loads(raw)
        result['templates'] = saved.get('templates', result['templates'])
        for kind in ('documents', 'payments'):
            result[kind].update(saved.get(kind, {}))
    validate_settings(result)
    return result


def validate_settings(settings):
    names = set()
    for template in settings['templates']:
        name = template['name'].strip()
        if not name or name in names:
            raise ValueError('Nazwy szablonów muszą być niepuste i unikalne.')
        names.add(name)
        for key in ('subject', 'body'):
            if not template[key].strip():
                raise ValueError('Uzupełnij temat i treść szablonu.')
            for _, field, spec, conversion in Formatter().parse(template[key]):
                if field is not None and (field not in FIELDS or spec or conversion):
                    raise ValueError('Dozwolone pola: ' + ', '.join(sorted(FIELDS)))
        if '\n' in template['subject'] or '\r' in template['subject']:
            raise ValueError('Temat musi mieścić się w jednym wierszu.')
    for kind in ('documents', 'payments'):
        rule = settings[kind]
        if rule['template'] not in names:
            raise ValueError('Wybierz istniejący szablon dla każdej reguły.')
        time.fromisoformat(rule['time'])
        if not rule['weekdays'] or any(type(d) is not int or d not in range(7) for d in rule['weekdays']):
            raise ValueError('Wybierz co najmniej jeden dzień tygodnia.')
        if not rule['offsets'] or any(type(d) is not int or not 0 <= d <= 365 for d in rule['offsets']):
            raise ValueError('Odstępy muszą być liczbami dni od 0 do 365.')
        if type(rule['repeat']) is not int or not 0 <= rule['repeat'] <= 365:
            raise ValueError('Powtarzanie musi wynosić od 0 do 365 dni.')


@office_endpoint('app.services.email_reminders.save_settings')
def save_settings(settings):
    validate_settings(settings)
    set_setting(SETTINGS_KEY, json.dumps(settings, ensure_ascii=False))


@lru_cache(maxsize=512)
def polish_holiday(day):
    """Polish statutory holidays, including Christmas Eve from 2025."""
    y = day.year
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    n = h + l - 7 * m + 114
    easter = date(y, n // 31, n % 31 + 1)
    fixed = {(1, 1), (1, 6), (5, 1), (5, 3), (8, 15), (11, 1), (11, 11), (12, 25), (12, 26)}
    if y >= 2025:
        fixed.add((12, 24))
    return (day.month, day.day) in fixed or day in {easter, easter + timedelta(days=1),
                                                                  easter + timedelta(days=49), easter + timedelta(days=60)}


def _send_window_is_open(rule, now):
    return (now.weekday() in rule['weekdays']
            and (rule['holidays'] or not polish_holiday(now.date()))
            and now.time().replace(tzinfo=None) >= time.fromisoformat(rule['time']))


def scheduled_slot(due, rule, now):
    """Latest due slot, shifted forward over excluded days; one catch-up, no backlog burst."""
    if not _send_window_is_open(rule, now):
        return None
    today = now.date()
    offsets = sorted(set(rule['offsets']))
    age = (today - due).days
    slots = [due + timedelta(days=n) for n in offsets if n <= age]
    repeat = rule['repeat']
    if repeat and age > offsets[-1]:
        last = offsets[-1] + ((age - offsets[-1]) // repeat) * repeat
        # A previous slot may have moved beyond the nominal latest slot.
        for n in (last - repeat, last):
            if n > offsets[-1]:
                slots.append(due + timedelta(days=n))
    eligible = []
    for slot in slots:
        while slot.weekday() not in rule['weekdays'] or (not rule['holidays'] and polish_holiday(slot)):
            slot += timedelta(days=1)
        if datetime.combine(slot, time.fromisoformat(rule['time']), tzinfo=now.tzinfo) <= now:
            eligible.append(slot)
    return max(eligible) if eligible else None


def _civil_recipient(conn, row, company_id, email_field):
    from app.companies.identities import is_civil, company_recipients
    row = dict(row)
    if company_id and is_civil(row):
        owners = conn.execute('SELECT imie_pierwsze,nazwisko,email FROM udzialowcy WHERE firma_id=%s ORDER BY id', (company_id,)).fetchall()
        try:
            row[email_field] = ', '.join(company_recipients(row, owners))
        except ValueError:
            row[email_field] = ''
        # These are explicitly linked owners, not arbitrary address-book contacts.
        row['contact_emails'] = []
        if 'billing_email' in row:
            row['billing_email'] = row[email_field]
            row['invoice_email'] = ''
            row['contractor_email'] = ''
    return row


DOCUMENT_SCOPE = """
    FROM firmy f LEFT JOIN statusy_miesieczne s ON s.firma_id=f.id AND s.miesiac=%s
    WHERE COALESCE(s.dokumenty_dostarczone, 0) = 0 AND f.status='Aktywne'
      AND f.bez_przypomnien_o_dokumentach = 0
      AND f.ksiegowa_id IS NOT NULL
      AND (NULLIF(f.data_rozpoczecia_obslugi, '') IS NULL OR f.data_rozpoczecia_obslugi <= %s)
      AND (NULLIF(f.data_zakonczenia_obslugi, '') IS NULL OR f.data_zakonczenia_obslugi >= %s)
"""
PAYMENT_SCOPE = """
    WHERE i.status='wystawiona' AND i.cancelled_at IS NULL
      AND i.rodzaj IN ('faktura', 'zaliczkowa')
      AND i.ksef_paid_in_full IS NOT TRUE
      AND CAST(i.kwota_brutto AS NUMERIC(14,2)) - paid.amount > 0
      AND NOT EXISTS (
          SELECT 1 FROM faktury final
          WHERE final.dokument_zrodlowy_id=i.id AND final.status='wystawiona' AND final.cancelled_at IS NULL
      )
      AND NOT EXISTS (SELECT 1 FROM faktury_kosz t WHERE t.faktura_id=i.id AND t.restored_at IS NULL)
"""
PAYMENT_TOTALS = """
    LEFT JOIN balances own ON own.faktura_id=i.id
    LEFT JOIN balances source ON source.faktura_id=i.dokument_zrodlowy_id
    CROSS JOIN LATERAL (SELECT COALESCE(own.amount, 0) + COALESCE(source.amount, 0) AS amount) paid
"""
PAYMENT_BALANCES = """
    WITH balances AS (SELECT faktura_id, SUM(kwota) AS amount FROM faktury_platnosci GROUP BY faktura_id)
"""


def _document_period(now):
    first = now.date().replace(day=1)
    previous_end = first - timedelta(days=1)
    return first, (previous_end.strftime('%Y-%m'), previous_end.isoformat(), previous_end.replace(day=1).isoformat())


def _invoice_due(value):
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def _unclaimed_targets(conn, kind, now, rule):
    slots = []
    by_due = {}
    if kind == 'documents':
        deadline_month, period = _document_period(now)
        rows = conn.execute(f"SELECT f.id, f.dzien_dostarczania_dokumentow {DOCUMENT_SCOPE}", period)
        targets = ((row['id'], f"{row['id']}:{period[0]}",
                    document_deadline(deadline_month, row['dzien_dostarczania_dokumentow'])) for row in rows)
    else:
        rows = conn.execute(f"""
            {PAYMENT_BALANCES}
            SELECT i.id,i.termin_platnosci
            FROM faktury i {PAYMENT_TOTALS}
            {PAYMENT_SCOPE} AND NULLIF(i.termin_platnosci, '') IS NOT NULL
        """)
        targets = ((row['id'], str(row['id']), _invoice_due(row['termin_platnosci'])) for row in rows)
    for target_id, key, due in targets:
        if due is None or (kind == 'payments' and due >= now.date()):
            continue
        if due not in by_due:
            by_due[due] = scheduled_slot(due, rule, now)
        if slot := by_due[due]:
            slots.append((target_id, key, slot))
    if not slots:
        return []
    ids, targets, dates = map(list, zip(*slots))
    return [row[0] for row in conn.execute("""
        SELECT pending.id
        FROM unnest(%s::integer[], %s::text[], %s::date[]) AS pending(id, target, slot)
        WHERE NOT EXISTS (
            SELECT 1 FROM email_reminder_log
            WHERE kind=%s AND target=pending.target AND scheduled_date=pending.slot AND NOT retryable
        ) AND NOT EXISTS (
            SELECT 1 FROM email_reminder_log
            WHERE kind=%s AND target=pending.target AND scheduled_date=%s AND NOT retryable
        )
    """, (ids, targets, dates, kind, 'manual_' + kind, now.date()))]


def _candidates(conn, kind, now, target_id=None):
    target = (target_id,) if target_id is not None else ()
    if kind == 'documents':
        deadline_month, period = _document_period(now)
        month = period[0]
        restriction = 'AND f.id=%s' if target else ''
        rows = conn.execute(f"""SELECT f.id, f.nazwa AS firma, f.adres_email AS email, f.forma_dzialalnosci,
            f.dzien_dostarczania_dokumentow,
            ARRAY(SELECT c.email FROM company_contacts c WHERE c.firma_id=f.id ORDER BY c.id) AS contact_emails
            {DOCUMENT_SCOPE} {restriction}""", (*period, *target))
        for row in rows:
            row = _civil_recipient(conn, row, row['id'], 'email')
            try:
                recipients = document_recipients(row['email'], row['contact_emails'])
            except ValueError:
                logger.warning('Przypomnienia: nieprawidłowy adres firmy %s', row['id'])
                recipients = []
            due = document_deadline(deadline_month, row['dzien_dostarczania_dokumentow'])
            yield {'target': f"{row['id']}:{month}", 'email': ', '.join(recipients), 'recipients': recipients, 'due': due,
                   'firma': row['firma'], 'miesiac': month, 'numer': '', 'pozostalo': ''}
    else:
        restriction = 'AND i.id=%s' if target else ''
        totals = f"""CROSS JOIN LATERAL (
            SELECT COALESCE(SUM(p.kwota), 0) AS amount FROM faktury_platnosci p WHERE {INVOICE_PAYMENT_MATCH}
        ) paid""" if target else PAYMENT_TOTALS
        rows = conn.execute(f"""{'' if target else PAYMENT_BALANCES}
            SELECT i.id, i.numer, i.miesiac, i.termin_platnosci, f.id AS firma_id, f.forma_dzialalnosci,
            COALESCE(NULLIF(i.nabywca_pelna, ''), f.nazwa, k.nazwa, '') AS firma,
            i.nabywca_email AS invoice_email, f.email_faktury AS billing_email,
            f.adres_email AS company_email, k.email AS contractor_email,
            ARRAY(SELECT c.email FROM company_contacts c WHERE c.firma_id=f.id ORDER BY c.id) AS contact_emails,
            CAST(i.kwota_brutto AS NUMERIC(14,2)) - paid.amount AS balance
            FROM faktury i LEFT JOIN firmy f ON f.id = i.firma_id
            LEFT JOIN kontrahenci k ON k.id = i.kontrahent_id
            {totals} {PAYMENT_SCOPE} {restriction}""", target)
        for row in rows:
            due = _invoice_due(row['termin_platnosci'])
            if due is None or due >= now.date():
                continue
            row = _civil_recipient(conn, row, row['firma_id'], 'company_email')
            yield {'target': str(row['id']), **select_payment_recipient(
                       company_email=row['company_email'],billing_email=row['billing_email'],
                       invoice_email=row['invoice_email'],contractor_email=row['contractor_email'],contact_emails=row['contact_emails']), 'due': due,
                   'firma': row['firma'], 'miesiac': row['miesiac'], 'numer': row['numer'] or '',
                   'pozostalo': f"{Decimal(str(row['balance'])):.2f}"}


def run_reminders(now=None, *, stop=None):
    """Return the sent count for the desktop timer and the command-line entry point."""
    return run_reminder_batch(now, stop=stop)['sent']


def _reminder_outcome(sent, failed, mode='completed'):
    if failed:
        mode = 'partial' if sent else 'failed'
    return {'sent': sent, 'failed': failed, 'mode': mode}


def run_reminder_batch(now=None, *, stop=None):
    """Return the outcome of the current automatic reminder pass."""
    from app.email.email_actions import send_email_smtp_outcome
    from app.email.email_storage import get_account_info
    from app.email.signature import default_sender_id
    from app.services.manual_reminders import lock_day, sent_manually_today
    zone = ZoneInfo('Europe/Warsaw')
    fixed_now = now.astimezone(zone) if now is not None else None
    now = fixed_now or datetime.now(zone)
    settings = load_settings()
    rules = {kind: settings[kind] for kind in ('documents', 'payments')
             if settings[kind]['enabled'] and _send_window_is_open(settings[kind], now)}
    if stop is not None and stop.is_set():
        return _reminder_outcome(0, 0, 'cancelled')
    if not rules:
        return _reminder_outcome(0, 0, 'idle')
    sender_id = default_sender_id()
    account = get_account_info(sender_id) if sender_id is not None else None
    if not account or account.get('aktywne') == 0 or account.get('systemowe'):
        logger.warning('Przypomnienia: ustaw aktywne konto pocztowe jako główne do wysyłania.')
        return _reminder_outcome(0, 0, 'not_configured')
    conn = get_conn()
    sent = failed = 0
    try:
        # Unique claims span workstations and are committed before SMTP.
        # Uncertain attempts never retry automatically.
        for kind, rule in rules.items():
            window = fixed_now or datetime.now(zone)
            if not _send_window_is_open(rule, window):
                continue
            if kind == 'payments' and not payment_data_ready_on(conn, window.date()):
                continue
            template = next(t for t in settings['templates'] if t['name'] == rule['template'])
            for target_id in _unclaimed_targets(conn, kind, window, rule):
                if stop is not None and stop.is_set():
                    return _reminder_outcome(sent, failed, 'cancelled')
                now = fixed_now or datetime.now(zone)
                # A new day can change the target period, slot and manual-send lock.
                if now.date() != window.date() or not _send_window_is_open(rule, now):
                    break
                # Recheck status/balance after earlier SMTP operations in this batch.
                candidate = next(_candidates(conn, kind, now, target_id), None)
                if candidate is None:
                    continue
                slot = scheduled_slot(candidate['due'], rule, now)
                recipient = (candidate['email'] or '').strip()
                if slot is None:
                    continue
                if not recipient:
                    logger.debug('Przypomnienia: brak jednoznacznego adresu dla %s %s', kind, candidate['target'])
                    continue
                try:
                    recipients = candidate['recipients'] if kind == 'documents' else parse_recipients(recipient)
                except ValueError:
                    logger.warning('Przypomnienia: nieprawidłowy adres dla %s %s', kind, candidate['target'])
                    continue
                values = {key: str(candidate.get(key, '')) for key in FIELDS}
                values['termin'] = candidate['due'].isoformat()
                subject, body = (template[key].format(**values) for key in ('subject', 'body'))
                lock_day(conn,kind,candidate['target'],now.date())
                sending_at = fixed_now or datetime.now(zone)
                if sending_at.date() != now.date() or not _send_window_is_open(rule, sending_at):
                    conn.rollback()
                    break
                if sent_manually_today(conn,kind,candidate['target'],now.date()):
                    conn.commit()
                    continue
                claim = conn.execute("""INSERT INTO email_reminder_log
                    (kind, target, scheduled_date, recipient, subject, body)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (kind, target, scheduled_date) DO UPDATE
                    SET status = 'sending', retryable = false, created_at = now(), error = NULL,
                        recipient = EXCLUDED.recipient, subject = EXCLUDED.subject, body = EXCLUDED.body
                    WHERE email_reminder_log.retryable RETURNING id""",
                    (kind, candidate['target'], slot, recipient, subject, body)).fetchone()
                conn.commit()
                if claim is None:
                    continue
                # The document set or payment may have changed while reserving the send.
                current = next(_candidates(conn, kind, sending_at, target_id), None)
                payments_ready = kind != 'payments' or payment_data_ready_on(conn, now.date())
                conn.commit()
                sending_at = fixed_now or datetime.now(zone)
                expired = (sending_at.date() != now.date() or not _send_window_is_open(rule, sending_at)
                           or (stop is not None and stop.is_set()))
                if expired or not payments_ready or current != candidate:
                    # The committed reservation belongs to this worker and SMTP has not started.
                    conn.execute('DELETE FROM email_reminder_log WHERE id=%s', (claim[0],))
                    conn.commit()
                    if expired or not payments_ready:
                        break
                    continue
                try:
                    if kind == 'documents':
                        outcome, error = send_email_smtp_outcome(sender_id, [], subject, body, bcc=recipients, save_copy=True)
                    else:
                        outcome, error = send_email_smtp_outcome(sender_id, recipients, subject, body, save_copy=True)
                except Exception as exc:
                    outcome, error = 'uncertain', str(exc)
                ok = outcome == 'sent'
                conn.execute("""UPDATE email_reminder_log SET status = %s, error = %s, retryable = %s,
                    sent_at = CASE WHEN %s THEN now() ELSE NULL END WHERE id = %s""",
                    ('sent' if ok else 'failed', None if ok else error, outcome == 'failed_before_send', ok, claim[0]))
                conn.commit()
                sent += int(ok)
                failed += int(not ok)
        mode = 'cancelled' if stop is not None and stop.is_set() else 'completed'
        return _reminder_outcome(sent, failed, mode)
    finally:
        conn.close()


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    run_reminders()
