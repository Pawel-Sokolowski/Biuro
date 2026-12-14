"""Paced campaigns and blind-copy reminders for overdue documents."""
from app.remote.boundary import endpoint as office_endpoint
from dataclasses import dataclass, field
from datetime import date, datetime
from email.utils import getaddresses
import re
from zoneinfo import ZoneInfo

from PyQt6.QtCore import QObject, QTimer, Qt, pyqtSignal

from app.db.dao_companies import list_mailing_companies
from app.db.dao_conn import get_conn
from app.email.email_actions import choose_copy_folder, send_email_smtp, send_email_smtp_outcome
from app.email import email_storage
from app.security.authorization import allowed_tabs, assigned_company_ids
from app.utils.background import CommandRunner
from app.utils.months import document_deadline, month_bounds


def client_addresses(value):
    raw = str(value or '').strip()
    if not raw or '\r' in raw or '\n' in raw:
        raise ValueError('Brak poprawnego kontaktowego adresu e-mail firmy.')
    addresses = []
    for _name, address in getaddresses([raw.replace(';', ',')]):
        if not re.fullmatch(r'[^\s<>@,;]+@[^\s<>@,;]+\.[^\s<>@,;]+', address) or len(address) > 254:
            raise ValueError('Niepoprawny kontaktowy adres e-mail firmy.')
        if address.casefold() not in {item.casefold() for item in addresses}:
            addresses.append(address)
    if not addresses:
        raise ValueError('Brak kontaktowego adresu e-mail firmy.')
    return tuple(addresses)


def filter_companies(rows, *, query='', activity=None, tax=None, active_only=True):
    needle = query.strip().casefold()
    def match(row):
        if active_only and str(row.get('status') or 'Aktywne').strip().casefold() not in ('aktywne', 'aktywna', 'aktywny'):
            return False
        for field, expected in (('forma_dzialalnosci', activity), ('forma_opodatkowania', tax)):
            if expected is not None and str(row.get(field) or '').strip() != expected:
                return False
        return needle in ' '.join(str(row.get(field) or '')
                                  for field in ('nazwa', 'nazwa_skrocona', 'nazwa_wyswietlana', 'nip', 'adres_email')).casefold()
    return [row for row in rows if match(row)]


def _document_period(month):
    if not isinstance(month, str) or not re.fullmatch(r'[0-9]{4}-(0[1-9]|1[0-2])', month):
        raise ValueError('Wybierz miesiąc dokumentów.')
    return month_bounds(month)


@office_endpoint('app.email.bulk_mail.overdue_documents')
def overdue_documents(actor_id, month):
    """Return deadlines for visible companies whose document set is still outstanding."""
    if 'E-mail' not in allowed_tabs(actor_id):
        raise PermissionError('Brak dostępu do modułu E-mail.')
    today = datetime.now(ZoneInfo('Europe/Warsaw')).date()
    company_ids = sorted(assigned_company_ids(actor_id))
    with get_conn() as conn:
        return _overdue_documents(conn, company_ids, month, today)


def _overdue_documents(conn, company_ids, month, today):
    start, end = _document_period(month)
    deadline_month = date.fromisoformat(end)
    if not company_ids or deadline_month >= today:
        return {}
    rows = conn.execute("""
        SELECT f.id, f.dzien_dostarczania_dokumentow
        FROM firmy f
        LEFT JOIN statusy_miesieczne s ON s.firma_id = f.id AND s.miesiac = %s
        WHERE f.id = ANY(%s) AND COALESCE(s.dokumenty_dostarczone, 0) = 0
          AND (NULLIF(f.data_rozpoczecia_obslugi, '') IS NULL OR f.data_rozpoczecia_obslugi < %s)
          AND (NULLIF(f.data_zakonczenia_obslugi, '') IS NULL OR f.data_zakonczenia_obslugi >= %s)
          AND NOT EXISTS (
              SELECT 1 FROM email_reminder_log log WHERE NOT log.retryable
                AND log.target = f.id::text || ':' || %s
                AND ((log.kind = 'manual_documents' AND log.scheduled_date = %s)
                     OR (log.kind = 'documents' AND (log.created_at AT TIME ZONE 'Europe/Warsaw')::date = %s))
          )
    """, (month, company_ids, end, start, month, today, today)).fetchall()

    result = {}
    for company_id, day in rows:
        deadline = document_deadline(deadline_month, day)
        if deadline < today:
            result[company_id] = deadline.isoformat()
    return result


def _reserve_document_reminders(plan, recipients):
    from app.services.manual_reminders import claim_manual_reminder, lock_day

    today = datetime.now(ZoneInfo('Europe/Warsaw')).date()
    batch = {address.casefold() for address in recipients}
    companies = {
        company_id: tuple(address for address in addresses if address.casefold() in batch)
        for company_id, addresses in plan.companies
    }
    companies = {company_id: addresses for company_id, addresses in companies.items() if addresses}
    targets = {company_id: f'{company_id}:{plan.document_month}' for company_id in companies}
    with get_conn() as conn:
        for company_id in sorted(targets):
            lock_day(conn, 'documents', targets[company_id], today)
        if set(_overdue_documents(conn, sorted(targets), plan.document_month, today)) != set(targets):
            raise ValueError('Status dokumentów, termin lub historia wysyłki zmieniły się. Odśwież listę odbiorców.')
        claims = []
        for company_id, target in targets.items():
            claim = claim_manual_reminder(conn, 'documents', target, today, companies[company_id], plan.subject, plan.body)
            if claim is None:
                raise ValueError('Dziś podjęto już wysyłkę przypomnienia. Odśwież listę odbiorców.')
            claims.append(claim)
        return claims


def signed_bulk_body(actor_id, body):
    """Use the same employee signature and HTML rendering as the compose dialog."""
    from app.email.signature import get_employee_signature, html_to_text, merge_signature

    text, html = get_employee_signature(actor_id)
    merged = merge_signature('', body, html, text)
    if not merged:
        return body, None
    plain_signature = text or html_to_text(html)
    plain = body.rstrip() + '\n\n' + plain_signature if plain_signature else body
    return plain, merged


@dataclass(frozen=True)
class BulkMailPlan:
    actor_id: int
    account_id: int
    sender: str
    subject: str
    body: str
    companies: tuple
    batch_size: int = 25
    pause_seconds: int = 60
    attachments: tuple[str, ...] = field(default_factory=tuple)
    holiday_month: str | None = None
    holiday_mode: str = 'eligible'
    html_body: str | None = None
    document_month: str | None = None
    document_bcc: bool = False

    def __post_init__(self):
        if self.document_month is not None:
            _document_period(self.document_month)
        if type(self.document_bcc) is not bool or (self.document_bcc and self.document_month is None):
            raise ValueError('Wysyłka jednej wiadomości do UDW wymaga wybranego miesiąca dokumentów.')
        if self.holiday_month is not None:
            from app.companies.holiday_eligibility import context
            context(self.holiday_month)
        if self.holiday_mode not in ('eligible','review'):
            raise ValueError('Nieprawidłowy filtr wakacji ZUS.')
        if not self.subject.strip() or '\r' in self.subject or '\n' in self.subject or not self.body.strip():
            raise ValueError('Uzupełnij temat i treść wiadomości.')

        if not 1 <= self.batch_size <= 50 or not 10 <= self.pause_seconds <= 3600:
            raise ValueError('Partia: 1–50 wiadomości. Przerwa: 10–3600 sekund.')

        if len(client_addresses(self.sender)) != 1:
            raise ValueError('Niepoprawny adres nadawcy.')

        for _company_id, addresses in self.companies:
            if not addresses or client_addresses(','.join(addresses)) != addresses:
                raise ValueError('Niepoprawna lista odbiorców.')

        if not self.recipients:
            raise ValueError('Zaznacz co najmniej jedną firmę z poprawnym adresem e-mail.')

    @property
    def recipients(self):
        found = {}

        for _company_id, addresses in self.companies:
            for address in addresses:
                if address.casefold() != self.sender.casefold():
                    found.setdefault(address.casefold(), address)

        return tuple(found.values())


@office_endpoint('app.email.bulk_mail.send_bulk_batch')
def send_bulk_batch(plan, recipients):
    try:
        addresses = set(recipients)
        if plan.document_bcc:
            if tuple(recipients) != plan.recipients:
                raise ValueError('Wiadomość UDW wymaga pełnej zatwierdzonej listy odbiorców.')
            from app.email.signature import default_sender_id

            if plan.account_id is None or plan.account_id != default_sender_id():
                raise PermissionError('Przypomnienia o dokumentach wymagają głównego konta do wysyłania.')
        elif not 0 < len(addresses) == len(recipients) <= plan.batch_size or not addresses <= set(plan.recipients):
            raise ValueError('Lista partii musi pochodzić z zatwierdzonej kampanii.')
        if 'E-mail' not in allowed_tabs(plan.actor_id):
            raise PermissionError('Utracono dostęp do modułu E-mail.')

        accounts = email_storage.get_email_accounts_for_employee(plan.actor_id)

        account = next(
            (a for a in accounts if a['id'] == plan.account_id),
            None
        )

        if not account or str(account.get('email') or '').casefold() != plan.sender.casefold():
            raise PermissionError('Konto nadawcze zmieniło się lub nie jest już dostępne.')

        if plan.holiday_month:
            from app.companies.holiday_eligibility import list_candidates
            rows = list_candidates(plan.actor_id,plan.holiday_month)['companies']
            companies = {row['id']:{**row,'adres_email':row['holiday_addresses'][plan.holiday_mode]} for row in rows}
        else:
            companies = {row['id']:row for row in list_mailing_companies(plan.actor_id)}

        if plan.document_month is not None:
            overdue = overdue_documents(plan.actor_id, plan.document_month)
            batch = {address.casefold() for address in recipients}
            if any(company_id not in overdue and any(address.casefold() in batch for address in addresses)
                   for company_id, addresses in plan.companies):
                raise ValueError('Status dokumentów, termin lub historia wysyłki zmieniły się. Odśwież listę odbiorców.')

        for company_id, confirmed in plan.companies:
            current = companies.get(company_id)
            address_field = 'document_addresses' if plan.document_bcc and not plan.holiday_month else 'adres_email'
            current_addresses = current.get(address_field) if current else None

            if not current_addresses or client_addresses(current_addresses) != confirmed:
                raise PermissionError(
                    'Dane odbiorców zmieniły się. Zatrzymano wysyłkę; sprawdź listę firm.'
                )
        if plan.document_bcc:
            claims = _reserve_document_reminders(plan, recipients)

    except Exception as exc:
        return {
            'ok': False,
            'blocked': True,
            'info': str(exc)
        }

    options = {
        'save_copy': True, 'attachments': list(plan.attachments),
        **({'require_attachments': True} if plan.attachments else {}),
        **({'html_body': plan.html_body} if plan.html_body else {}),
    }
    if plan.document_bcc:
        try:
            outcome, info = send_email_smtp_outcome(
                plan.account_id, [], plan.subject, plan.body, bcc=list(recipients), **options,
            )
        except Exception:
            outcome, info = 'uncertain', 'Nie udało się potwierdzić wyniku wysyłki.'
        ok = outcome == 'sent'
        retryable = outcome == 'failed_before_send'
        with get_conn() as conn:
            conn.execute("""
                UPDATE email_reminder_log SET status=%s, error=%s, retryable=%s,
                    sent_at=CASE WHEN %s THEN now() ELSE NULL END WHERE id=ANY(%s)
            """, ('sent' if ok else 'failed', None if ok else info, retryable, ok, claims))
        return {'ok': ok, 'blocked': retryable, 'info': str(info).splitlines()[0] if info else ''}
    else:
        for address in recipients:
            folder = choose_copy_folder(plan.account_id, plan.sender, [address], plan.subject)
            ok, info = send_email_smtp(plan.account_id, [address], plan.subject, plan.body,
                                       **options, **({'copy_folder': folder} if folder else {}))
            if not ok:
                break

    return {
        'ok': ok,
        'blocked': False,
        'info': str(info).splitlines()[0] if info else ''
    }


class BulkMailSender(QObject):
    progress = pyqtSignal(object)
    finished = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._jobs = CommandRunner(self)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._next)
        self.running = False
        self._busy = False
        self._stopped = False

    def start(self, plan):
        if self.running:
            raise RuntimeError('Wysyłka już trwa.')
        self.plan = plan
        self._recipients = plan.recipients
        self._index = 0
        self._stopped = False
        self.report = []
        self.running = True
        self._busy = True
        from app.remote.state import client
        connection = client()
        from app.services.bulk_mail_log import start_run
        from pathlib import Path
        from dataclasses import replace

        def begin():
            if connection and plan.document_bcc and 'document_reminders_bcc' not in connection.server_features:
                raise ValueError('Zaktualizuj serwer Biura i zaloguj się ponownie, aby wysłać przypomnienie w UDW.')
            if connection and 'bulk_mail_individual_delivery' not in connection.server_features:
                raise ValueError('Zaktualizuj serwer Biura i zaloguj się ponownie, aby wysłać osobne wiadomości do klientów.')
            if connection and plan.html_body is not None and 'bulk_mail_signature' not in connection.server_features:
                raise ValueError('Zaktualizuj serwer Biura i zaloguj się ponownie, aby wysłać kampanię ze stopką.')
            transport_plan = plan
            names = tuple(Path(path).name for path in plan.attachments)
            if connection:
                transport_plan = replace(plan, attachments=connection.upload_campaign_attachments(plan.attachments))
            try:
                run_id = start_run(transport_plan, names)
            except Exception:
                if connection:
                    connection.release_files(transport_plan.attachments)
                raise
            return run_id, transport_plan

        def started(result):
            self._run_id, self._transport_plan = result
            self._connection = connection
            self._busy = False
            self._next()

        try:
            self._jobs.submit(begin, started, self._complete_error)
        except Exception as error:
            self._complete_error(error)

    def cancel(self):
        if not self.running:
            return
        self._stopped = True
        self._timer.stop()
        if not self._busy:
            self._finish()

    def _next(self):
        if not self.running or self._busy:
            return
        if self._stopped or self._index >= len(self._recipients):
            self._finish()
            return
        message_no = self._index
        recipients = self._recipients if self.plan.document_bcc else (self._recipients[message_no],)
        batch_no = message_no // self.plan.batch_size
        self._busy = True
        self.progress.emit({'done': self._index, 'total': len(self._recipients), 'waiting': False})
        def done(result):
            self._busy = False
            status = 'sent' if result['ok'] else 'blocked' if result['blocked'] else 'uncertain'
            self.report.append({'recipients': recipients, 'status': status, 'info': result['info']})
            if status != 'blocked':
                self._index += len(recipients)
            if not result['ok'] or self._stopped or self._index >= len(self._recipients):
                self._finish()
                return
            if self._index % self.plan.batch_size == 0:
                self.progress.emit({'done': self._index, 'total': len(self._recipients), 'waiting': True})
                self._timer.start(self.plan.pause_seconds * 1000)
            else:
                self._next()
        def failed(exc):
            done({'ok': False, 'blocked': False, 'info': str(exc)})
        try:
            from app.services.bulk_mail_log import send_campaign_batch
            self._jobs.submit(
                lambda: send_campaign_batch(self._run_id, self._transport_plan, batch_no, message_no=message_no),
                done, failed,
            )
        except Exception as exc:
            done({'ok': False, 'blocked': True, 'info': str(exc)})

    def _finish(self):
        if not self.running:
            return
        self._timer.stop()
        self._busy = True
        from app.services.bulk_mail_log import finish_run

        def finish():
            released = finish_run(self._run_id, self.plan.actor_id, stopped=self._stopped)
            if self._connection and released:
                self._connection.release_files(self._transport_plan.attachments)

        try:
            self._jobs.submit(finish, lambda _: self._complete(), self._complete_error)
        except Exception as error:
            self._complete_error(error)

    def _complete_error(self, error):
        self._complete(str(error))

    def _complete(self, error=''):
        self._busy = False
        self.running = False
        self.finished.emit({'entries': list(self.report), 'remaining': len(self._recipients) - self._index,
                            'stopped': self._stopped, 'total': len(self._recipients), 'error': error})
