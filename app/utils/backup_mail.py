"""Pobieranie logu kopii zapasowej z maila wysyłanego przez program do backupu."""

from __future__ import annotations
from app.remote.boundary import endpoint as office_endpoint

import logging
import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional

from app.db.dao_app_settings import get_setting, set_setting
from app.db.mail_automation_schema import ACTIVE_MAIL, BACKUP_SUBJECT
from app.utils.system_mailbox import get_system_account_id
from app.db.dao_conn import get_conn
from app.utils.request_cache import clear_request_cache
from app.utils.sync_lock import account_sync_lock
from app.utils.backup_status import backup_log_order, parse_backup_log

logger = logging.getLogger(__name__)

LOG_TEXT_KEY = "backup_mail_log_text"
LOG_MAIL_KEY = "backup_mail_ref"
LOG_MAIL_DATE_KEY = "backup_mail_date"
CHECKED_AT_KEY = "backup_mail_checked_at"
TEXT_ATTACHMENT_SUFFIXES = (".log", ".txt")
COBIAN_DAILY_ATTACHMENT = re.compile(r"cobian reflector (\d{4}-\d{2}-\d{2})\.(?:log|txt)")
BLOCK_TAGS = {"br", "p", "div", "tr", "li", "pre", "table", "h1", "h2", "h3"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: List[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in BLOCK_TAGS:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    return "".join(parser.parts)


def message_log_text(msg) -> str:
    """Zwróć najnowszy rozpoznany log z treści, HTML lub załącznika."""
    text, _ = _latest_message_log(msg)
    return text


def _latest_message_log(msg):
    from app.email.email_helpers import extract_html, extract_text, iter_message_attachments

    def candidates():
        yield extract_text(msg), None
        if html := extract_html(msg):
            yield html_to_text(html), None
        for part in iter_message_attachments(msg):
            name = (part.get_filename() or "").lower()
            if not (name.endswith(TEXT_ATTACHMENT_SUFFIXES) or part.get_content_type() == "text/plain"):
                continue
            daily = COBIAN_DAILY_ATTACHMENT.fullmatch(name)
            day = daily[1] if daily else None
            payload = part.get_payload(decode=True) or b""
            for encoding in dict.fromkeys((part.get_content_charset(), "utf-8-sig", "utf-16", "cp1250")):
                if not encoding:
                    continue
                try:
                    yield payload.decode(encoding), day
                except (UnicodeError, LookupError):
                    continue

    def rank(log):
        return (*backup_log_order(log), len(log['databases']))

    best_text, best_log = '', None
    daily_sections = {}
    for text, day in candidates():
        if not text:
            continue
        log = parse_backup_log(text)
        if day and log['last_seen']:
            previous = daily_sections.get(day)
            if previous is None or rank(log) > previous[0]:
                daily_sections[day] = (rank(log), text.strip())
        if (log['last_success'] or log['error'] or (log['last_seen'] and log['databases'])) and (
                best_log is None or rank(log) > rank(best_log)):
            best_text, best_log = text.strip(), log
    if len(daily_sections) > 1 and best_log is not None:
        combined = '\n'.join(daily_sections[day][1] for day in sorted(daily_sections))
        log = parse_backup_log(combined)
        if rank(log) > rank(best_log):
            return combined, log
    return best_text, best_log


def _message_date(value: Optional[str]) -> datetime:
    text = (value or "").strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            return datetime.min
    if parsed.tzinfo:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _backup_candidates(account_id):
    with get_conn() as conn:
        # Fetch a small group of titled reports first. Include recent messages
        # with other subjects for backup programs using a custom notification title.
        subject = f"({BACKUP_SUBJECT} OR temat ILIKE '%cobian%')".replace("%", "%%")
        groups = []
        for condition, limit in ((subject, 12), (f"NOT COALESCE({subject}, false)", 5)):
            rows = conn.execute(f"""
                SELECT w.id, w.konto_id, w.uid, w.data, w.temat, f.server_name
                FROM wiadomosci_email w JOIN foldery_email f ON f.id = w.folder_id
                WHERE w.konto_id = %s AND {ACTIVE_MAIL} AND {condition}
                ORDER BY w.data DESC NULLS LAST, w.id DESC LIMIT %s
            """, (account_id, limit)).fetchall()
            groups.extend(dict(row, data_dt=_message_date(row["data"])) for row in rows)
    return sorted(groups, key=lambda row: (row["data_dt"], row["id"]), reverse=True)


def find_latest_backup_mail() -> Optional[Dict[str, Any]]:
    """Najnowsza wiadomość w ukrytej skrzynce systemowej."""
    account_id = get_system_account_id()
    if account_id is None:
        return None
    return next(iter(_backup_candidates(account_id)), None)


def _sync_inbox(account_id: int) -> bool:
    from app.email.email_sync import sync_folder

    try:
        sync_folder(account_id, "INBOX", full_sync=False)
        return True
    except Exception:
        logger.exception("Nie udało się odświeżyć skrzynki konta %s", account_id)
        return False


def _save_log(received, ref, text, log):
    from app.utils.backup_status import _status_from_log, _write_backup_dates

    status = _status_from_log(log, datetime.now())
    values = ((LOG_TEXT_KEY, text), (LOG_MAIL_KEY, ref), (LOG_MAIL_DATE_KEY, received))
    with get_conn() as conn:
        conn.cursor().executemany(
            "INSERT INTO app_settings(klucz, wartosc) VALUES (%s, %s) "
            "ON CONFLICT(klucz) DO UPDATE SET wartosc = excluded.wartosc", values,
        )
        saved = _write_backup_dates(conn, status)
    clear_request_cache()
    return saved


@office_endpoint('app.utils.backup_mail.check_backup_from_latest_mail')
def check_backup_from_latest_mail() -> Dict[str, Any]:
    """Ręczne sprawdzenie: najnowszy mail z logiem -> daty ostatniej kopii zapisane w firmach."""
    from app.utils.backup_status import get_backup_status

    refreshed = refresh_backup_log_from_mail(force=True)
    if not refreshed.get("ok"):
        return {"ok": False, "komunikat": refreshed["komunikat"]}
    status = get_backup_status(from_mail=True)
    if not status["bazy"]:
        return {"ok": False, "komunikat": status["komunikat"]}
    wiersze = []
    for db in status["bazy"]:
        when = db.get("ostatnia_kopia")
        day = db.get("data_bazy") or (when.date() if when else None)
        wiersze.append((
            db.get("firma") or f"{db['nazwa']} (brak firmy)",
            day.strftime("%Y-%m-%d") if day else "—",
            "NIE" if db.get("stan") == "ok" else "TAK",
        ))
    wiersze.sort(key=lambda w: (w[2] == "NIE", w[0].casefold()))
    text = f"{refreshed['komunikat']} Zaktualizowano datę kopii w {refreshed['zapisano']} firmach."
    return {"ok": True, "komunikat": text, "wiersze": wiersze, "zapisano": refreshed["zapisano"],
            "bez_firmy": refreshed["bez_firmy"]}


@office_endpoint('app.utils.backup_mail.refresh_backup_log_from_mail')
def refresh_backup_log_from_mail(sync_headers: bool = True, force: bool = False) -> Dict[str, Any]:
    """Pobiera poprawny log i uzupełnia daty kopii w kartotekach firm."""
    account_id = get_system_account_id()
    if account_id is None:
        return {"ok": False, "komunikat": "Skonfiguruj konto systemowe w Ustawienia → Konto systemowe i kalendarz."}
    with account_sync_lock(account_id) as leader:
        if not leader:
            return {"ok": False, "komunikat": "Trwa synchronizacja konta systemowego. Kopie można sprawdzić po jej zakończeniu."}
        return _refresh(account_id, sync_headers, force)


def _refresh(account_id, sync_headers, force):
    from app.email.email_sync import fetch_message_from_imap

    synced = not sync_headers or _sync_inbox(account_id)
    mails = _backup_candidates(account_id)
    set_setting(CHECKED_AT_KEY, datetime.now().strftime("%Y-%m-%d %H:%M"))
    cached_ref, cached_text = get_setting(LOG_MAIL_KEY), get_setting(LOG_TEXT_KEY)
    cached_log = parse_backup_log(cached_text or '')
    latest = None
    latest_order = backup_log_order(cached_log)
    examined = unreadable = 0
    for mail in mails:
        # Allow a day for a log and a mail header recorded in different time zones.
        received = mail['data_dt']
        if received != datetime.min and (latest_order[0].date() - received.date()).days > 1:
            continue
        # A UID identifies a message only in one IMAP folder and generation.
        ref = f"{account_id}:mail:{mail['id']}"
        if not force and ref == cached_ref and cached_log['last_success']:
            continue
        examined += 1
        msg = fetch_message_from_imap(account_id, mail["server_name"], mail["uid"], expected_row_id=mail["id"])
        if msg is None:
            unreadable += 1
            continue
        text, log = _latest_message_log(msg)
        if log is None:
            continue
        order = backup_log_order(log)
        if order > latest_order or (latest is None and force and ref == cached_ref and order == latest_order):
            latest = (received, ref, text, log)
            latest_order = order

    detail = f' Sprawdzono wiadomości: {examined}.' if examined else ''
    if unreadable:
        detail += f' Bez treści: {unreadable}.'
    if not synced:
        detail += ' Odświeżenie nagłówków IMAP nie powiodło się.'
    if latest:
        received, ref, text, log = latest
        mail_date = received.strftime('%Y-%m-%d %H:%M') if received != datetime.min else '?'
        saved = _save_log(mail_date, ref, text, log)
        return {'ok': True, 'komunikat': f'Odczytano log z wiadomości z {mail_date}.' + detail,
                'zmieniono': (ref, text) != (cached_ref, cached_text), **saved}
    if cached_log['last_success']:
        mail_date = get_setting(LOG_MAIL_DATE_KEY) or '?'
        return {'ok': True, 'komunikat': f'Brak nowszej kopii w odczytanych raportach. Ostatni log z wiadomości z {mail_date}.' + detail,
                'zmieniono': False, 'zapisano': 0, 'bez_firmy': []}
    if not synced or (examined and unreadable == examined):
        text = "Nie udało się pobrać logu kopii. Sprawdź połączenie IMAP konta systemowego."
    elif mails:
        text = "W ostatnich wiadomościach konta systemowego nie znaleziono rozpoznawalnego logu kopii."
    else:
        text = "Na koncie systemowym nie znaleziono wiadomości z logiem kopii."
    return {"ok": False, "komunikat": text + detail}
