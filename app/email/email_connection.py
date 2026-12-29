"""Połączenia IMAP/SMTP z obsługą SSL/TLS, STARTTLS i braku szyfrowania oraz test połączenia."""

from __future__ import annotations
from app.remote.boundary import endpoint as office_endpoint

import imaplib
import smtplib
import ssl
from typing import Any, Dict, Tuple

from app.utils.crypto import decrypt_password

SECURITY_SSL = "SSL/TLS"
SECURITY_STARTTLS = "STARTTLS"
SECURITY_NONE = "Brak"
SECURITY_CHOICES = [SECURITY_SSL, SECURITY_STARTTLS, SECURITY_NONE]
DEFAULT_PORTS = {
    "imap": {SECURITY_SSL: 993, SECURITY_STARTTLS: 143, SECURITY_NONE: 143},
    "smtp": {SECURITY_SSL: 465, SECURITY_STARTTLS: 587, SECURITY_NONE: 25},
}


def normalize_security(value: Any) -> str:
    # Missing settings must not opt an account into unencrypted login.
    text = "" if value is None else str(value).strip().lower()
    if text == "starttls":
        return SECURITY_STARTTLS
    if text in ("brak", "none", "0", "false", "no"):
        return SECURITY_NONE
    return SECURITY_SSL


def open_imap(host: str, port: int, security: Any, login: str, password: str, timeout: int = 30) -> imaplib.IMAP4:
    mode = normalize_security(security)
    port = int(port or DEFAULT_PORTS["imap"][mode])
    context = ssl.create_default_context()
    if mode == SECURITY_SSL:
        conn: imaplib.IMAP4 = imaplib.IMAP4_SSL(host, port, ssl_context=context, timeout=timeout)
    else:
        conn = imaplib.IMAP4(host, port, timeout=timeout)
    try:
        if mode == SECURITY_STARTTLS:
            conn.starttls(ssl_context=context)
        conn.login(login, password)
        # Older imaplib versions do not refresh this cache at login. MOVE
        # and UIDPLUS may only be advertised after authentication.
        match conn.capability():
            case ("OK", [*_, bytes() as advertised]) if advertised.strip() and advertised.isascii():
                conn.capabilities = tuple(advertised.decode("ascii").upper().split())
    except Exception:
        try:
            conn.logout()
        except Exception:
            pass
        raise
    return conn


def open_smtp(host: str, port: int, security: Any, login: str, password: str, timeout: int = 30) -> smtplib.SMTP:
    mode = normalize_security(security)
    port = int(port or DEFAULT_PORTS["smtp"][mode])
    context = ssl.create_default_context()
    if mode == SECURITY_SSL:
        conn: smtplib.SMTP = smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
    else:
        conn = smtplib.SMTP(host, port, timeout=timeout)
    try:
        conn.ehlo()
        if mode == SECURITY_STARTTLS:
            conn.starttls(context=context)
            conn.ehlo()
        if password:
            conn.login(login, password)
    except Exception:
        try:
            conn.quit()
        except Exception:
            pass
        raise
    return conn


def describe_error(exc: Exception) -> str:
    """Keep server replies, credentials and local paths out of UI and delivery records."""
    if isinstance(exc, smtplib.SMTPResponseException):
        code = exc.smtp_code
        server = f"SMTP {code}" if isinstance(code, int) and 100 <= code <= 599 else "SMTP"
        if isinstance(exc, smtplib.SMTPAuthenticationError):
            return (f"{server} odrzucił logowanie konta nadawczego. "
                    "Sprawdź połączenie SMTP dla tego konta w ustawieniach Biuro, "
                    "w tym możliwość logowania z serwera Biuro.")
        if isinstance(exc, smtplib.SMTPSenderRefused):
            return f"{server} odrzucił adres nadawcy. Sprawdź konto nadawcze."
        return f"{server} odrzucił żądanie. Sprawdź ustawienia serwera poczty."
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "SMTP odrzucił wszystkich odbiorców. Sprawdź adresy e-mail."
    if isinstance(exc, imaplib.IMAP4.error):
        return "Serwer IMAP odrzucił żądanie. Sprawdź ustawienia konta i dostęp do skrzynki."
    if isinstance(exc, ssl.SSLError):
        return "Błąd szyfrowania. Sprawdź certyfikat serwera, rodzaj szyfrowania i port."
    if isinstance(exc, OSError):
        return "Błąd połączenia z serwerem poczty. Sprawdź adres, port i dostęp do sieci."
    return "Nie udało się wykonać operacji. Sprawdź ustawienia konta pocztowego."


class MailConnectionChanged(ValueError):
    """A stored login may only be reused for the original mail servers."""


def check_saved_login(previous, email, imap, imap_port, ssl_imap, smtp, smtp_port, ssl_smtp):
    fields = ("email", "serwer_imap", "port_imap", "ssl_imap", "serwer_smtp", "port_smtp", "ssl_smtp")
    proposed = (email, imap, imap_port, ssl_imap, smtp, smtp_port, ssl_smtp)
    if not previous or any(str(previous.get(key)) != str(value) for key, value in zip(fields, proposed)):
        raise MailConnectionChanged("Po zmianie loginu, serwera, portu lub szyfrowania wpisz ponownie hasło poczty.")


def _password(account: Dict[str, Any]) -> str:
    if account.get("haslo"):
        return account["haslo"]
    if not account.get("haslo_enc"):
        return ""
    from app.email.email_storage import get_account_info
    saved = get_account_info(account["id"]) if account.get("id") else None
    check_saved_login(saved, account.get("email"), account.get("serwer_imap"), account.get("port_imap"),
                      account.get("ssl_imap"), account.get("serwer_smtp"), account.get("port_smtp"), account.get("ssl_smtp"))
    return decrypt_password(saved["haslo_enc"]) if saved.get("haslo_enc") else ""


@office_endpoint('app.email.email_connection.check_imap')
def check_imap(account: Dict[str, Any], timeout: int = 15) -> Tuple[bool, str]:
    try:
        conn = open_imap(
            account.get("serwer_imap"), account.get("port_imap"), account.get("ssl_imap"),
            account.get("email"), _password(account), timeout,
        )
    except MailConnectionChanged as exc:
        return False, str(exc)
    except Exception as exc:
        return False, describe_error(exc)
    try:
        typ, data = conn.select("INBOX", readonly=True)
        count = int(data[0]) if typ == "OK" and data and data[0] else 0
        return True, f"Połączono z IMAP. Wiadomości w skrzynce odbiorczej: {count}."
    except Exception as exc:
        return False, describe_error(exc)
    finally:
        try:
            conn.logout()
        except Exception:
            pass


@office_endpoint('app.email.email_connection.check_smtp')
def check_smtp(account: Dict[str, Any], timeout: int = 15) -> Tuple[bool, str]:
    try:
        password = _password(account)
        conn = open_smtp(
            account.get("serwer_smtp"), account.get("port_smtp"), account.get("ssl_smtp"),
            account.get("email"), password, timeout,
        )
    except MailConnectionChanged as exc:
        return False, str(exc)
    except Exception as exc:
        return False, describe_error(exc)
    try:
        conn.quit()
    except Exception:
        pass
    if not password:
        return True, "Połączono z SMTP bez logowania. Nie sprawdzono uwierzytelniania."
    return True, "Połączono z SMTP i zalogowano."
