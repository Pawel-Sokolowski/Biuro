"""Recipient selection shared by manual reminders and the background worker."""
from app.invoices.invoice_delivery import parse_recipients


def document_recipients(company_email, contact_emails=()):
    """Use all current company contacts, with the older company field as a fallback."""
    contacts = {}
    for value in contact_emails or ():
        try:
            for address in parse_recipients(value):
                contacts.setdefault(address.casefold(), address)
        except ValueError:
            continue
    if not contacts and str(company_email or '').strip():
        for address in parse_recipients(company_email):
            contacts.setdefault(address.casefold(), address)
    return list(contacts.values())


def select_payment_recipient(*, company_email=None, billing_email=None, invoice_email=None,
                             contractor_email=None, contact_emails=()):
    # Current billing instructions take precedence over the invoice's old snapshot.
    preferred = (billing_email, invoice_email, company_email, contractor_email)
    for value in preferred:
        if value and str(value).strip():
            return {'email': str(value).strip(), 'recipient_choices': []}
    choices = document_recipients(None, contact_emails)
    # Never expand an automatic mailing to everyone in a company's address book.
    return {'email': choices[0] if len(choices) == 1 else '',
            'recipient_choices': choices if len(choices) > 1 else []}
