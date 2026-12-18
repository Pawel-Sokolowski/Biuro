"""Reviewed, one-off reminders from monthly/invoice views."""
import logging
from app.remote.boundary import endpoint as office_endpoint
from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.db.dao_conn import get_conn
from app.db.dao_payments import payment_data_ready_on
from app.security.authorization import allowed_tabs, assigned_company_ids, can_manage_invoices
from app.email.email_storage import get_email_accounts_for_employee
from app.invoices.invoice_delivery import parse_recipients
from app.utils.months import document_deadline, month_bounds
from app.utils.request_cache import request_scope
from .email_reminders import FIELDS, load_settings, _candidates, _civil_recipient
from .reminder_recipients import document_recipients

logger = logging.getLogger(__name__)


def _document_company(conn, target_id, month):
    company = conn.execute('''SELECT f.nazwa,f.adres_email,f.forma_dzialalnosci,s.dokumenty_dostarczone,
        f.dzien_dostarczania_dokumentow,f.bez_przypomnien_o_dokumentach,
        ARRAY(SELECT c.email FROM company_contacts c WHERE c.firma_id=f.id ORDER BY c.id) AS contact_emails
        FROM firmy f LEFT JOIN statusy_miesieczne s ON s.firma_id=f.id AND s.miesiac=%s
        WHERE f.id=%s''', (month,target_id)).fetchone()
    if not company:
        raise ValueError('Firma nie istnieje.')
    if company['bez_przypomnien_o_dokumentach']:
        raise ValueError('Przypomnienia o dostarczeniu dokumentów są wyłączone dla tej firmy.')
    if company['dokumenty_dostarczone']:
        raise ValueError('Komplet dokumentów za wybrany miesiąc jest już oznaczony jako dostarczony.')
    return company


def _check_access(kind, target_id, actor_id):
    if kind == 'documents':
        if 'Widok miesięczny' not in allowed_tabs(actor_id) or target_id not in assigned_company_ids(actor_id):
            raise PermissionError('Brak dostępu do widoku miesięcznego firmy.')
    elif kind == 'payments':
        if not can_manage_invoices(actor_id):
            raise PermissionError('Brak dostępu do faktur.')
    else:
        raise ValueError('Nieprawidłowy rodzaj przypomnienia.')


def _review_data(conn, kind, target_id, actor_id, month, now):
    if type(target_id) is not int or target_id <= 0:
        raise ValueError('Wybierz firmę albo fakturę.')
    _check_access(kind, target_id, actor_id)
    if kind == 'documents':
        try:
            period = date.fromisoformat(str(month)+'-01')
        except ValueError:
            raise ValueError('Wybierz konkretny miesiąc.') from None
        if period.strftime('%Y-%m') != month:
            raise ValueError('Wybierz konkretny miesiąc.')
        company = _document_company(conn, target_id, month)
        company = _civil_recipient(conn, company, target_id, 'adres_email')
        deadline_month = date.fromisoformat(month_bounds(month)[1])
        due = document_deadline(deadline_month, company['dzien_dostarczania_dokumentow'])
        try:
            recipients = document_recipients(company['adres_email'], company['contact_emails'])
        except ValueError:
            raise ValueError(f"Firma {company['nazwa']}: popraw adres do przypomnień o dokumentach.") from None
        candidate = {'target': f'{target_id}:{month}', 'due': due, 'firma': company['nazwa'], 'miesiac': month}
    else:
        candidate = next(_candidates(conn, kind, now, target_id), None)
        if not candidate:
            raise ValueError('Wybierz wystawioną, nieanulowaną fakturę lub fakturę zaliczkową po terminie płatności, z kwotą do zapłaty.')
        from app.db.dao_invoices import can_access_invoice
        invoice = conn.execute('SELECT firma_id FROM faktury WHERE id=%s', (target_id,)).fetchone()
        if not invoice or not can_access_invoice(actor_id, invoice['firma_id']):
            raise PermissionError('Brak dostępu do faktury.')
        try:
            recipients = parse_recipients(candidate['email']) if candidate['email'] else []
        except ValueError:
            raise ValueError(f"Firma {candidate['firma']}: nieprawidłowy adres odbiorcy przypomnienia. Popraw e-mail kontaktowy lub adres do faktur w danych firmy.") from None
    values = {key: str(candidate.get(key, '')) for key in FIELDS}
    values['termin'] = candidate['due'].isoformat()
    return {'kind': kind, 'target_id': target_id, 'target': candidate['target'], 'month': month,
            'recipients': recipients, 'recipient_choices': candidate.get('recipient_choices', []), 'context': values}


@office_endpoint('app.services.manual_reminders.prepare')
def prepare(kind, target_id, actor_id, month=None):
    settings = load_settings()
    now = datetime.now(ZoneInfo('Europe/Warsaw'))
    with get_conn() as conn:
        data = _review_data(conn, kind, target_id, actor_id, month, now)
    template = next(t for t in settings['templates'] if t['name'] == settings[kind]['template'])
    data.update(subject=template['subject'].format(**data['context']), body=template['body'].format(**data['context']))
    return data


def _check_review(reviewed, current):
    if (current['target'] != reviewed['target'] or current['recipients'] != reviewed['recipients']
            or current['context'] != reviewed['context']
            or current['recipient_choices'] != reviewed.get('recipient_choices', [])):
        raise ValueError('Dane firmy lub faktury zmieniły się. Otwórz ponownie przypomnienie.')


def _check_sender(account_id, actor_id):
    from app.email.signature import default_sender_id

    sender_id = default_sender_id()
    if sender_id is None:
        raise ValueError('Ustaw główne konto do wysyłania w ustawieniach kont e-mail.')
    if (account_id != sender_id
            or sender_id not in {account['id'] for account in get_email_accounts_for_employee(actor_id)}):
        raise PermissionError('Przypomnienie wymaga dostępu do aktualnego głównego konta do wysyłania.')


@office_endpoint('app.services.manual_reminders.send')
def send(plan, actor_id, message):
    # Check eligibility, reviewed contact details and sender access again.
    fresh = prepare(plan['kind'], plan['target_id'], actor_id, plan['month'])
    _check_review(plan, fresh)
    account_id = message.get('account_id')
    _check_sender(account_id, actor_id)
    cc, bcc = message.get('cc') or None, message.get('bcc') or None
    if plan['kind'] == 'documents':
        from app.email.address_book import normalize_email

        addresses = {}
        for field in ('to', 'cc', 'bcc'):
            for value in message.get(field) or ():
                address = normalize_email(value)
                addresses.setdefault(address.casefold(), address)
        if not addresses:
            raise ValueError('Podaj co najmniej jednego odbiorcę przypomnienia.')
        recipients, cc, bcc = [], None, list(addresses.values())
        logged_recipients = bcc
    else:
        recipients = parse_recipients(','.join(message.get('to') or []))
        for addresses in (cc, bcc):
            if addresses:
                parse_recipients(','.join(addresses))
        logged_recipients = recipients
    subject,body = message.get('subject',''),message.get('body','')
    if not subject.strip() or '\n' in subject or '\r' in subject or not body.strip():
        raise ValueError('Uzupełnij temat i treść wiadomości.')
    zone = ZoneInfo('Europe/Warsaw')
    today = datetime.now(zone).date()
    date_changed = 'Zmienił się dzień wysyłki. Otwórz ponownie przypomnienie.'
    payments_missing = 'Zaimportuj dziś wyciąg obejmujący wczorajsze operacje lub wpisz ręcznie wpłaty bankowe z wczoraj.'
    with get_conn() as conn:
        lock_day(conn,plan['kind'],plan['target'],today)
        now = datetime.now(zone)
        if now.date() != today:
            raise ValueError(date_changed)
        if plan['kind'] == 'payments' and not payment_data_ready_on(conn, today):
            raise ValueError(payments_missing)
        current = _review_data(conn, plan['kind'], plan['target_id'], actor_id, plan['month'], now)
        _check_review(fresh, current)
        automatic = conn.execute('''SELECT 1 FROM email_reminder_log
            WHERE kind=%s AND target=%s AND NOT retryable
              AND (created_at AT TIME ZONE 'Europe/Warsaw')::date=%s''',
            (plan['kind'],plan['target'],today)).fetchone()
        if automatic:
            raise ValueError('Dziś podjęto już automatyczną wysyłkę tego przypomnienia. Sprawdź folder Wysłane.')
        # Committed before SMTP, shared across PCs, including uncertain failures.
        claim = claim_manual_reminder(conn, plan['kind'], plan['target'], today, logged_recipients, subject, body)
        if not claim:
            raise ValueError('Dziś podjęto już ręczną wysyłkę tego przypomnienia. Sprawdź folder Wysłane przed kolejną próbą.')
        conn.execute('''INSERT INTO audit_log(tabela,rekord_id,akcja,uzytkownik_id,szczegoly)
            VALUES ('email_reminder_log',%s,'manual_send',%s,'{}')''',(claim,actor_id))
    from app.email.email_actions import send_email_smtp_outcome
    try:
        with request_scope():
            _check_access(plan['kind'], plan['target_id'], actor_id)
            _check_sender(account_id, actor_id)
        if plan['kind'] == 'payments':
            with get_conn() as conn:
                if not payment_data_ready_on(conn, today):
                    raise ValueError(payments_missing)
                current = _review_data(conn, plan['kind'], plan['target_id'], actor_id, plan['month'], now)
                _check_review(fresh, current)
        if datetime.now(zone).date() != today:
            raise ValueError(date_changed)
    except (PermissionError, ValueError) as exc:
        outcome, info = 'failed_before_send', str(exc)
    except Exception:
        logger.exception('Nie udało się potwierdzić dostępu przed wysłaniem przypomnienia.')
        outcome, info = 'failed_before_send', 'Nie udało się potwierdzić dostępu. Spróbuj ponownie.'
    else:
        try:
            outcome,info = send_email_smtp_outcome(account_id,recipients,subject,body,
                                                  attachments=message.get('attachments') or None,
                                                  cc=cc,bcc=bcc,
                                                  html_body=message.get('html') or None,save_copy=True)
        except Exception:
            outcome,info = 'uncertain','Nie potwierdzono wyniku wysyłki. Sprawdź folder Wysłane przed ponowieniem.'
    ok = outcome == 'sent'
    with get_conn() as conn:
        conn.execute('''UPDATE email_reminder_log SET status=%s,error=%s,retryable=%s,
            sent_at=CASE WHEN %s THEN now() ELSE NULL END WHERE id=%s''',
            ('sent' if ok else 'failed',None if ok else info,outcome == 'failed_before_send',ok,claim))
    return {'ok':ok,'info':info}


def claim_manual_reminder(conn, kind, target, today, recipients, subject, body):
    row = conn.execute("""
        INSERT INTO email_reminder_log(kind,target,scheduled_date,recipient,subject,body)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT (kind,target,scheduled_date) DO UPDATE
        SET status='sending', retryable=false, created_at=now(), error=NULL,
            recipient=EXCLUDED.recipient, subject=EXCLUDED.subject, body=EXCLUDED.body
        WHERE email_reminder_log.retryable RETURNING id
    """, ('manual_' + kind, target, today, ', '.join(recipients), subject, body)).fetchone()
    return row[0] if row else None


def sent_manually_today(conn, kind, target, today):
    return conn.execute('''SELECT 1 FROM email_reminder_log
        WHERE kind=%s AND target=%s AND scheduled_date=%s AND NOT retryable''',
        ('manual_'+kind,target,today)).fetchone() is not None


def lock_day(conn,kind,target,today):
    conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',
                 (f'biuro:reminder:{kind}:{target}:{today}',))
