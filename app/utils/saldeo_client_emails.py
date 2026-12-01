"""Import company contact addresses from Saldeo settlement emails."""
from collections import defaultdict
from email.utils import getaddresses

from app.companies.company_names import company_display_name
from app.db.dao_conn import get_conn
from app.email.email_sync import fetch_message_from_imap
from app.invoices.invoice_delivery import parse_recipients
from app.remote.boundary import endpoint as office_endpoint
from app.security.authorization import is_administrator
from app.utils.saldeo_status import _fold, parse_subject

SALDEO_SENDER = "biuro@saldeo.pl"


def _addresses(headers):
    result = set()
    for _, address in getaddresses([str(header) for header in headers]):
        try:
            result.update(parse_recipients(address))
        except ValueError:
            continue
    return result


@office_endpoint('app.utils.saldeo_client_emails.preview_client_emails')
def preview_client_emails(actor_id, *, on_progress=None):
    if not is_administrator(actor_id):
        raise PermissionError("Import adresów wymaga uprawnień administratora.")

    with get_conn() as conn:
        companies = conn.execute("""
            SELECT id, nazwa, nazwa_skrocona, nazwa_saldeo_firmy, adres_email
            FROM firmy WHERE COALESCE(TRIM(nazwa_saldeo_firmy), '') <> ''
        """).fetchall()

        office_addresses = {address.casefold() for address in _addresses([
            row["email"] for row in conn.execute("SELECT email FROM konta_email").fetchall()
        ])}
        messages = conn.execute("""
            SELECT m.id, m.konto_id, m.uid, m.temat, m.nadawca, f.server_name
            FROM wiadomosci_email m JOIN foldery_email f ON f.id = m.folder_id
            WHERE COALESCE(m.usunieta, 0) = 0 AND m.temat ILIKE %s AND m.nadawca ILIKE %s
        """, ("%Rozliczenie%", f"%{SALDEO_SENDER}%")).fetchall()

    def load_message(row):
        return fetch_message_from_imap(row["konto_id"], row["server_name"], row["uid"],
                                       expected_row_id=row["id"])

    return collect_client_emails(companies, office_addresses, messages, load_message, on_progress=on_progress)


def collect_client_emails(company_rows, office_addresses, messages, load_message, *, on_progress=None):
    companies = defaultdict(list)
    for company in company_rows:
        name = _fold(company.get("nazwa_saldeo_firmy"))
        if name:
            companies[name].append(company)
    suggestions = {}
    unreadable = 0
    for index, row in enumerate(messages, start=1):
        if on_progress and (index == 1 or index % 20 == 0):
            on_progress(index, len(messages))
        parsed = parse_subject(row["temat"] or "")
        if not parsed or {address.casefold() for address in _addresses([row["nadawca"]])} != {SALDEO_SENDER}:
            continue
        matches = companies.get(_fold(parsed[0]), [])
        if len(matches) != 1 or (matches[0]["adres_email"] or "").strip():
            continue
        company = matches[0]
        message = load_message(row)
        if message is None:
            unreadable += 1
            continue
        if {address.casefold() for address in _addresses(message.get_all("From", []))} != {SALDEO_SENDER}:
            continue
        source_subject = parse_subject(str(message.get("Subject", "")))
        if not source_subject or _fold(source_subject[0]) != _fold(parsed[0]):
            continue
        addresses = {
            address for address in _addresses(message.get_all("To", []))
            if address.casefold() not in office_addresses and address.casefold() != SALDEO_SENDER
        }
        if addresses:
            suggestion = suggestions.setdefault(company["id"], {
                "company_id": company["id"], "name": company_display_name(company),
                "saldeo_name": company["nazwa_saldeo_firmy"], "addresses": set(),
            })
            suggestion["addresses"].update(addresses)

    rows = sorted(suggestions.values(), key=lambda row: (row["name"].casefold(), row["company_id"]))
    for row in rows:
        row["addresses"] = sorted(row["addresses"])
    return {"rows": rows, "unreadable": unreadable}


@office_endpoint('app.utils.saldeo_client_emails.apply_client_emails')
def apply_client_emails(selections, actor_id):
    if not is_administrator(actor_id):
        raise PermissionError("Import adresów wymaga uprawnień administratora.")

    updated = 0
    with get_conn() as conn:
        for row in sorted(selections, key=lambda item: item["company_id"]):
            addresses = parse_recipients(row["address"])
            if len(addresses) != 1:
                raise ValueError("Wybierz jeden adres kontaktowy dla firmy.")
            updated += conn.execute("""
                UPDATE firmy SET adres_email = %s
                WHERE id = %s AND nazwa_saldeo_firmy = %s
                  AND COALESCE(TRIM(adres_email), '') = ''
            """, (addresses[0], row["company_id"], row["saldeo_name"])).rowcount
    return updated
