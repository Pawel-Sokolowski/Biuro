"""Apply verified Saldeo document receipt and settlement results."""
from collections import defaultdict

from app.db.dao_conn import get_conn
from app.services.enova_stage import record_change
from app.utils.saldeo_names import load_company_name_index, matching_companies
from app.utils.saldeo_status import ETAP


def apply_summary(snapshot):
    rows = snapshot.get('rows', ())
    summary = {key: value for key, value in snapshot.items() if key != 'rows'}
    if summary['state'] != 'ok' or not rows:
        return summary
    period = summary['period']
    detected_on = summary['detected_on']
    counts = dict(new_accounting=0, new_payroll=0, new_documents=0, unknown_company=0, ambiguous_company=0)

    with get_conn() as conn:
        registered, aliases = load_company_name_index(conn)
        companies = defaultdict(list)
        for row in rows:
            flags = (row['accounting'] is True, row['payroll'] is True, row.get('documents') is True)
            matches = matching_companies(row.get('company_name'), registered, aliases)
            if len(matches) == 1:
                companies[matches[0]['id']].append(flags)
            elif any(flags):
                counts['ambiguous_company' if matches else 'unknown_company'] += 1

        candidates = []
        for company_id, flags in sorted(companies.items()):
            if len(flags) > 1:
                counts['ambiguous_company'] += sum(map(any, flags))
                continue
            if any(flags[0]):
                candidates.append((company_id, *flags[0]))
        if candidates:
            _apply_candidates(conn, period, detected_on, candidates, counts)

    return {**summary, **counts}


def _apply_candidates(conn, period, detected_on, candidates, counts):
    company_ids, accounting, payroll, documents = map(list, zip(*candidates))
    conn.execute("""
        INSERT INTO statusy_miesieczne(firma_id, miesiac)
        SELECT id, %s FROM unnest(%s::integer[]) AS company(id)
        WHERE NOT EXISTS (
            SELECT 1 FROM statusy_miesieczne s WHERE s.firma_id = company.id AND s.miesiac = %s
        )
        ON CONFLICT(firma_id, miesiac) DO NOTHING
    """, (period, company_ids, period))
    pending = conn.execute("""
        SELECT s.firma_id, s.etap, s.etap_kadry,
               (seen.accounting AND s.saldeo_ksiegowosc_wykryto IS NULL) AS new_accounting,
               (seen.payroll AND s.saldeo_kadry_wykryto IS NULL) AS new_payroll,
               (seen.documents AND COALESCE(s.dokumenty_dostarczone, 0) = 0) AS new_documents
        FROM unnest(%s::integer[], %s::boolean[], %s::boolean[], %s::boolean[]) AS seen(id, accounting, payroll, documents)
        JOIN statusy_miesieczne s ON s.firma_id = seen.id AND s.miesiac = %s
        WHERE (seen.accounting AND s.saldeo_ksiegowosc_wykryto IS NULL)
           OR (seen.payroll AND s.saldeo_kadry_wykryto IS NULL)
           OR (seen.documents AND COALESCE(s.dokumenty_dostarczone, 0) = 0)
        ORDER BY s.firma_id
        FOR UPDATE OF s
    """, (company_ids, accounting, payroll, documents, period)).fetchall()
    for row in pending:
        new_accounting, new_payroll = row['new_accounting'], row['new_payroll']
        new_stage = {'etap': ETAP if new_accounting else row['etap'],
                     'etap_kadry': ETAP if new_payroll else row['etap_kadry']}
        conn.execute("""
            UPDATE statusy_miesieczne
            SET etap = %s, etap_kadry = %s,
                saldeo_ksiegowosc_wykryto = COALESCE(saldeo_ksiegowosc_wykryto, %s::date),
                saldeo_kadry_wykryto = COALESCE(saldeo_kadry_wykryto, %s::date),
                dokumenty_dostarczone = CASE WHEN %s THEN 1 ELSE dokumenty_dostarczone END,
                data_dostarczenia = CASE WHEN %s THEN COALESCE(NULLIF(data_dostarczenia, ''), %s) ELSE data_dostarczenia END
            WHERE firma_id = %s AND miesiac = %s
        """, (new_stage['etap'], new_stage['etap_kadry'],
              detected_on if new_accounting else None, detected_on if new_payroll else None,
              row['new_documents'], row['new_documents'], detected_on,
              row['firma_id'], period))
        record_change(conn, row['firma_id'], period, row, new_stage)
        counts['new_accounting'] += int(new_accounting)
        counts['new_payroll'] += int(new_payroll)
        counts['new_documents'] += int(row['new_documents'])
