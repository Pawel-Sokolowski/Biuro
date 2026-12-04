"""Read the exceptions that still need attention for a selected month."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.accounting.insights import declaration_issue
from app.accounting.report_types import form_key, form_label
from app.companies.company_names import company_display_name
from app.db.company_labels import company_label_sql
from app.db.dao_conn import get_conn
from app.integrations.enova.accounting import attach_substitutions, list_accounting, monthly_declaration_entries
from app.remote.boundary import endpoint as office_endpoint
from app.security.authorization import allowed_tabs, assigned_company_ids
from app.utils.months import document_deadline, month_bounds


def _failed_checks(conn, month, ids):
    return conn.execute("""
        SELECT company_id, kind, COALESCE(error, 'Import zakończony częściowo') AS error
        FROM (
            SELECT DISTINCT ON (target.company_id, r.kind) target.company_id, r.kind, r.state,
                result.entry->>'ok' AS ok, result.entry->>'state' AS result_state,
                result.entry->>'hr_failed' AS hr_failed,
                COALESCE(result.entry->>'error', result.entry->>'hr_error', r.payload->>'error') AS error
            FROM checking_requests r
            CROSS JOIN LATERAL unnest(r.company_ids) AS target(company_id)
            LEFT JOIN LATERAL (
                SELECT entry FROM jsonb_array_elements(COALESCE(r.payload->'results', '[]')) AS entries(entry)
                WHERE entry->>'company_id'=target.company_id::text
                ORDER BY (entry->>'ok'='false' OR entry->>'hr_failed'='true') DESC NULLS LAST
                LIMIT 1
            ) AS result ON TRUE
            WHERE r.period=%s AND r.state IN ('completed','partial','failed')
              AND r.company_ids && %s::integer[] AND target.company_id=ANY(%s)
            ORDER BY target.company_id, r.kind, r.finished_at DESC NULLS LAST, r.created_at DESC, r.id DESC
        ) AS latest
        WHERE ok='false' OR hr_failed='true'
           OR (state='failed' AND COALESCE(ok, result_state, '') NOT IN ('true', 'ok'))
    """, (month, ids, ids)).fetchall()


@office_endpoint('app.dashboard.month_close.exceptions')
def exceptions(actor_id, month):
    tabs = set(allowed_tabs(actor_id))
    sections = tabs.intersection({'Widok miesięczny', 'Sprawdzanie', 'Faktury'})
    if 'Pulpit' not in tabs or not sections:
        raise PermissionError('Brak dostępu do wyjątków miesiąca.')
    start, end = month_bounds(month)
    ids = list(assigned_company_ids(actor_id))
    today = datetime.now(ZoneInfo('Europe/Warsaw')).date()
    result = []
    with get_conn() as conn:
        companies = [dict(row) for row in conn.execute(f"""
            SELECT f.id, {company_label_sql('f')} AS nazwa_wyswietlana, f.nip,
                   f.dzien_dostarczania_dokumentow, s.dokumenty_dostarczone,
                   trim(concat_ws(' ', pk.imie, pk.nazwisko)) AS ksiegowa,
                   trim(concat_ws(' ', ph.imie, ph.nazwisko)) AS kadrowa
            FROM firmy f
            LEFT JOIN pracownicy pk ON pk.id=f.ksiegowa_id
            LEFT JOIN pracownicy ph ON ph.id=f.kadrowa_id
            LEFT JOIN statusy_miesieczne s ON s.firma_id=f.id AND s.miesiac=%s
            WHERE f.id=ANY(%s) AND COALESCE(NULLIF(f.status, ''), 'Aktywne')='Aktywne'
              AND (NULLIF(f.data_rozpoczecia_obslugi, '') IS NULL OR f.data_rozpoczecia_obslugi < %s)
              AND (NULLIF(f.data_zakonczenia_obslugi, '') IS NULL OR f.data_zakonczenia_obslugi >= %s)
        """, (month, ids, end, start))]
        company_by_id = {row['id']: row for row in attach_substitutions(companies, month)}
        import_failures = _failed_checks(conn, month, list(company_by_id)) if 'Sprawdzanie' in sections else []
        enova_failures = conn.execute("""
            SELECT company_id,last_error FROM enova_stage_requests
            WHERE period=%s AND company_id=ANY(%s) AND last_error IS NOT NULL
        """, (month, list(company_by_id))).fetchall() if 'Widok miesięczny' in sections else []
        invoices = []
        if 'Faktury' in sections:
            from app.invoices.invoice_delivery import _delivery_rows

            invoice_ids = [row[0] for row in conn.execute("""
                SELECT i.id FROM faktury i
                WHERE i.miesiac=%s AND i.eksportowana=1 AND i.cancelled_at IS NULL
                  AND i.rodzaj <> 'proforma' AND COALESCE(i.invoice_email_status,'') <> 'sent'
                  AND (i.firma_id IS NULL OR i.firma_id=ANY(%s))
                  AND NOT EXISTS (
                      SELECT 1 FROM faktury_kosz t WHERE t.faktura_id=i.id AND t.restored_at IS NULL
                  )
            """, (month, ids))]
            invoices = _delivery_rows(conn, invoice_ids).values() if invoice_ids else []

    def add(company, kind, detail, section, department='accounting', number=None):
        result.append({
            'company_id': company.get('id'),
            'company': company_display_name(company),
            'nip': company.get('nip') or '',
            'owner': company.get('kadrowa' if department == 'payroll' else 'ksiegowa') or '',
            'kind': kind,
            'detail': str(detail).splitlines()[0][:500] if detail else '',
            'section': section,
            'department': department,
            'number': number,
        })

    if 'Widok miesięczny' in sections:
        deadline_month = date.fromisoformat(end)
        for company in companies:
            deadline = document_deadline(deadline_month, company['dzien_dostarczania_dokumentow'])
            if not company['dokumenty_dostarczone'] and deadline < today:
                add(company, 'Brak kompletu dokumentów', f'Termin {deadline:%d.%m.%Y}', 'monthly')
        for failure in enova_failures:
            add(company_by_id[failure['company_id']], 'Błąd importu Enova', failure['last_error'], 'monthly')

    if 'Sprawdzanie' in sections:
        for failure in import_failures:
            payroll = failure['kind'].startswith('platnik')
            add(company_by_id[failure['company_id']], 'Błąd importu Płatnik' if payroll else 'Błąd importu Enova',
                failure['error'], 'checking', 'payroll' if payroll else 'accounting')
        if company_by_id:
            for company in list_accounting(actor_id, month):
                if company['id'] not in company_by_id:
                    continue
                for department in ('accounting', 'payroll'):
                    pending = sorted({
                        f"{form_label(entry['form'])} — {declaration_issue(entry)}"
                        for entry in monthly_declaration_entries(company, department)
                        if entry.get('status') in ('sent', 'processing', 'accepted')
                        and not (entry.get('upo') or entry.get('upo_confirmed_at'))
                        and form_key(entry['form']) not in {'PIT', 'PIT5', 'PIT5L'}
                    })
                    if pending:
                        add(company, 'Brak UPO', ', '.join(pending), 'declarations', department)

    if invoices:
        from app.invoices.invoice_delivery import _invoice_recipients

        for invoice in invoices:
            try:
                _invoice_recipients(invoice, invoice['buyer'], invoice['partners'])
            except ValueError as exc:
                company = company_by_id.get(invoice['firma_id']) or {
                    'nazwa': invoice['nabywca_pelna'] or invoice['buyer'].get('nazwa'),
                    'nip': invoice['nabywca_nip'],
                }
                add(company, 'Adres do faktur', f"{invoice['numer']} — {exc}", 'invoices', number=invoice['numer'])

    return sorted(result, key=lambda row: (row['company'].casefold(), row['kind'], row['detail']))
