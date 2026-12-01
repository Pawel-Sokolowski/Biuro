"""Desktop Saldeo import using existing company and synchronized mail reads."""
from email import policy
from email.parser import BytesHeaderParser

from app.db.dao_companies import get_company, list_companies, save_company
from app.email.email_cache import read_message
from app.email.email_storage import get_all_email_accounts, load_raw_message, search_messages
from app.invoices.invoice_delivery import parse_recipients
from app.remote.state import client
from app.security.authorization import is_administrator
from app.utils import saldeo_client_emails


def _read_stored_headers(row):
    parser = BytesHeaderParser(policy=policy.default)
    message_id = (row.get("message_id") or "").strip()
    if message_id:
        cached = read_message(row["konto_id"], row["server_name"], row["uid"])
        if cached:
            headers = parser.parsebytes(cached)
            if str(headers.get("Message-ID", "")).strip() == message_id:
                return headers
    raw = load_raw_message(row["id"])
    return parser.parsebytes(bytes(raw)) if raw else None


def preview_client_emails(actor_id, *, on_progress=None):
    if not is_administrator(actor_id):
        raise PermissionError("Import adresów wymaga uprawnień administratora.")

    accounts = get_all_email_accounts()
    office_addresses = {
        row["email"].strip().casefold() for row in accounts if row.get("email")
    }
    messages = [
        row for account in accounts for row in search_messages(account["id"], "Rozliczenie")
        if not row.get("usunieta") and row.get("server_name")
        and saldeo_client_emails.SALDEO_SENDER in (row.get("nadawca") or "").casefold()
    ]
    if not messages:
        return {"rows": [], "unreadable": 0}
    companies = [company for row in list_companies(actor_id)
                 if (company := get_company(row["id"])) is not None]
    return saldeo_client_emails.collect_client_emails(
        companies, office_addresses, messages, _read_stored_headers, on_progress=on_progress,
    )


def apply_client_emails(selections, actor_id):
    connection = client()
    if connection is None or 'saldeo_client_emails' in connection.server_features:
        return saldeo_client_emails.apply_client_emails(selections, actor_id)
    if not is_administrator(actor_id):
        raise PermissionError("Import adresów wymaga uprawnień administratora.")

    updates = []
    for row in selections:
        addresses = parse_recipients(row["address"])
        if len(addresses) != 1:
            raise ValueError("Wybierz jeden adres kontaktowy dla firmy.")
        updates.append((row, addresses[0]))

    updated = 0
    for row, address in updates:
        company = get_company(row["company_id"])
        if (company and company.get("nazwa_saldeo_firmy") == row["saldeo_name"]
                and not (company.get("adres_email") or "").strip()):
            save_company({"id": row["company_id"], "adres_email": address}, actor_id)
            updated += 1
    return updated
