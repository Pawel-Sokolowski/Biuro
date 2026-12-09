"""SQL expressions for company names shown in employee views."""

from app.companies.identities import CIVIL_FORMS


def short_company_name_sql(alias):
    return f"COALESCE(NULLIF(TRIM({alias}.nazwa_skrocona), ''), TRIM({alias}.nazwa))"


def company_label_sql(alias, name=None):
    """Use company IDs to detect name collisions and include only named civil partners."""
    other_name = short_company_name_sql('other_company')
    if name:
        # A caller's fallback name may differ from the firm's own short name.
        collision = f"""EXISTS (
            SELECT 1 FROM firmy other_company
            WHERE other_company.id <> {alias}.id AND lower({other_name}) = lower({name})
        )"""
    else:
        name = short_company_name_sql(alias)
        collision = f"""lower({name}) IN (
            SELECT lower({other_name}) FROM firmy other_company GROUP BY 1 HAVING COUNT(*) > 1
        )"""
    civil_forms = ', '.join(f"'{form}'" for form in CIVIL_FORMS)
    partner_name = "TRIM(partner.imie_pierwsze) || ' ' || TRIM(partner.nazwisko)"
    # Only civil partnerships need the collision check and the partner names.
    return f"""({name} || COALESCE(
        CASE WHEN regexp_replace(lower(trim({alias}.forma_dzialalnosci)), '[[:space:]]+', ' ', 'g') IN ({civil_forms})
             THEN CASE WHEN {collision} THEN (
                  SELECT ' — ' || string_agg(DISTINCT {partner_name}, ', ' ORDER BY {partner_name})
                  FROM udzialowcy partner
                  WHERE partner.firma_id = {alias}.id
                    AND NULLIF(TRIM(partner.imie_pierwsze), '') IS NOT NULL
                    AND NULLIF(TRIM(partner.nazwisko), '') IS NOT NULL
             ) END END, ''))"""
