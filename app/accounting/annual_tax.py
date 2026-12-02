"""Saved Enova tax filings and expected forms for the selected reporting year."""
from collections import defaultdict

from app.accounting.report_types import ANNUAL_TAX_FORMS, form_key
from app.db.company_labels import company_label_sql
from app.db.dao_conn import get_conn
from app.db.dao_year_end import company_declarations
from app.integrations.enova.accounting import decoded, require_access
from app.remote.boundary import endpoint as office_endpoint
from app.security.authorization import assigned_company_ids


@office_endpoint('app.accounting.annual_tax.read_year')
def read_year(actor_id: int, year: int, department: str) -> dict:
    require_access(actor_id)
    if type(year) is not int or not 2000 <= year <= 2100 or department not in ANNUAL_TAX_FORMS:
        raise ValueError('Nieprawidłowy rok lub dział deklaracji.')
    forms = {form_key(form): form for form in ANNUAL_TAX_FORMS[department]}
    ids = sorted(assigned_company_ids(actor_id))
    with get_conn() as conn:
        companies = conn.execute(f"""
            SELECT f.id, f.nip, f.nazwa, f.nazwa_skrocona, f.status, f.forma_opodatkowania,
                   f.forma_dzialalnosci, f.rozliczenie_roczne, f.deklaracje_dodatkowe, f.roczne_deklaracje,
                   {company_label_sql('f')} AS nazwa_wyswietlana, y.company_json
            FROM firmy f LEFT JOIN year_end_snapshots y ON y.firma_id=f.id AND y.rok=%s
            WHERE f.id=ANY(%s) ORDER BY lower({company_label_sql('f')}), f.id
        """, (year, ids)).fetchall()
        snapshots = conn.execute("""
            SELECT company_id, period, payload->'declarations' AS declarations
            FROM company_checking_snapshots
            WHERE source='enova_checking' AND company_id=ANY(%s)
              AND period BETWEEN %s AND %s AND jsonb_typeof(payload->'declarations')='array'
            ORDER BY period
        """, (ids, f'{year-1}-01', f'{year}-12')).fetchall()

    current, previous = defaultdict(list), defaultdict(set)
    checked = set()
    for snapshot in snapshots:
        company_id = snapshot['company_id']
        same_year = snapshot['period'][:4] == str(year)
        if same_year:
            checked.add(company_id)
        for entry in snapshot['declarations']:
            form = forms.get(form_key(entry.get('form')))
            if not form:
                continue
            if same_year:
                current[company_id].append({**entry, 'form': form, 'period': snapshot['period']})
            elif entry.get('status') in ('sent', 'processing', 'accepted'):
                previous[company_id].add(form)

    result = []
    for company in companies:
        company_id = company['id']
        source = decoded(company['company_json']) or dict(company)
        active = (company['status'] or 'Aktywne') == 'Aktywne'
        expected = {}
        if company['company_json'] or active:
            codes = source.get('declaration_codes')
            if codes is None:
                codes = company_declarations(source)
            expected = {forms[key]: 'Zakres rozliczenia rocznego'
                        for code in codes if (key := form_key(code)) in forms}
        if active and source.get('roczne_deklaracje') is None:
            for form in sorted(previous[company_id]):
                expected.setdefault(form, 'Sugestia — wysyłka w poprzednim roku')
        result.append({
            'id': company_id, 'nip': company['nip'], 'nazwa': company['nazwa'],
            'nazwa_skrocona': company['nazwa_skrocona'], 'nazwa_wyswietlana': company['nazwa_wyswietlana'],
            'declarations': current[company_id], 'expected': expected, 'checked': company_id in checked,
        })
    return {'year': year, 'companies': result}
