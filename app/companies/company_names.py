"""Helpers for consistent company display names."""
import logging
import re


_QUOTES = str.maketrans("", "", "\"'„”«»“”")


def clean_company_name(value):
    name = str(value or "").strip()
    if re.match(r"^[\"'„“«]?\s*firma\b", name, re.IGNORECASE) and re.search(
        r"\bsp\.?\s*z\s*o\.?\s*o\.?\b", name, re.IGNORECASE
    ):
        return name.translate(_QUOTES).strip()
    return name


def sole_proprietor_short_name(first_name, surname):
    first_name = str(first_name or "").strip()
    surname = str(surname or "").strip()
    if not first_name or not surname:
        return ""
    return f"{surname} {first_name}"


def short_company_display_name(company):
    """Prefer the stored short company name in operational application views."""
    for field in (
        "nazwa_skrocona",
        "nazwa_podstawowa",
        "nazwa",
        "nazwa_pelna",
    ):
        value = str(company.get(field) or "").strip()
        if value:
            return value
    return ""


def company_display_name(company):
    """Use the stored short name in navigation; keep legal names for documents."""
    for field in ("nazwa_wyswietlana", "nazwa_skrocona", "nazwa", "nazwa_podstawowa", "nazwa_pelna"):
        value = str(company.get(field) or "").strip()
        if value:
            return value
    return ""


def partner_display_name(partner):
    names = (str(partner.get(field) or '').strip() for field in ('imie_pierwsze', 'nazwisko'))
    return ' '.join(filter(None, names)) or 'Wspólnik'


def company_partner_label(company_name, partner_name):
    return f'{company_name} — {partner_name}' if partner_name else company_name


def resolve_report_company_names(companies, actor_id):
    """Fill name fields omitted by older HTTPS report endpoints."""
    from app.remote.state import client

    fields = {"nazwa_wyswietlana", "nazwa_skrocona", "nazwa_podstawowa"}
    missing = {company["id"] for company in companies if not fields.intersection(company)}
    if not missing or client() is None:
        return companies

    from app.db.dao_companies import list_companies

    try:
        current = {company["id"]: company for company in list_companies(actor_id) if company["id"] in missing}
    except (OSError, ValueError):
        logging.getLogger(__name__).warning("office_report_company_names_unavailable")
        return companies
    result = []
    for company in companies:
        reference = current.get(company["id"])
        if reference:
            company = {**company,
                       "nazwa_wyswietlana": company_display_name(reference),
                       "nazwa_skrocona": reference.get("nazwa_skrocona"),
                       "nazwa_pelna": company.get("nazwa_pelna") or reference.get("nazwa")}
        result.append(company)
    return result
