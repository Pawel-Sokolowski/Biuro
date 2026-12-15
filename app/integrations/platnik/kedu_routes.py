"""Publish the KEDU route list from existing Biuro mappings and the Płatnik catalogue."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from app.utils.nip import normalize_nip


def build_routes(companies, sources, payers, symbols):
    source_nips = Counter(source['nip'] for source in sources)
    databases = Counter(source['database'].casefold() for source in sources)
    sources_by_nip = {source['nip']: source['database'] for source in sources
                      if source_nips[source['nip']] == 1 and databases[source['database'].casefold()] == 1}
    by_company = defaultdict(dict)
    for payer, company_id in payers.items():
        if payer in symbols:
            by_company[company_id][payer] = symbols[payer]
    routes = {}
    for company in companies:
        if company['status'] == 'Archiwalne':
            continue
        try:
            nip = normalize_nip(company['nip'])
        except ValueError:
            continue
        if database := sources_by_nip.get(nip):
            if confirmed := by_company.get(company['id']):
                routes[nip] = {'database': database, 'payers': sorted(confirmed), 'symbols': confirmed}
    return {'version': 1, 'companies': routes}


def routes_from_connections():
    from app.db.dao_conn import get_conn
    from app.integrations.enova.connection_settings import load_connection
    from app.integrations.platnik.declarations import payer_mapping
    from app.integrations.platnik.information_plan import read_payer_catalogue

    with get_conn() as conn:
        companies = conn.execute('''SELECT id,nip,forma_dzialalnosci,COALESCE(status,'Aktywne') AS status
                                    FROM firmy ORDER BY id''').fetchall()
    sources = []
    for source in load_connection()['sources']:
        try:
            nip = normalize_nip(source.get('nip'))
        except ValueError:
            continue
        if database := str(source.get('database') or '').strip():
            sources.append({'database': database, 'nip': nip})
    mapped = payer_mapping(companies, errors={})
    nips = {source['nip'] for source in sources}
    eligible = {company['id'] for company in companies
                if company['status'] != 'Archiwalne' and _matching_nip(company['nip'], nips)}
    payers = {payer: company for payer, company in mapped.items() if company in eligible}
    records, _ = read_payer_catalogue(payers)
    return build_routes(companies, sources, payers, {row['nip']: row['symbol'] for row in records})


def _matching_nip(value, nips):
    try:
        return normalize_nip(value) in nips
    except ValueError:
        return False


def publish(share):
    routes = routes_from_connections()
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=share, prefix='.routes-', delete=False) as handle:
        temp = Path(handle.name)
        json.dump(routes, handle, ensure_ascii=False, indent=2)
    try:
        temp.replace(share / 'routes.json')
    finally:
        temp.unlink(missing_ok=True)
    return len(routes['companies'])


def main(argv=None):
    parser = argparse.ArgumentParser(description='Zapis mapowania płatników KEDU na podstawie ustawień Biuro.')
    parser.add_argument('share', type=Path, help='Katalog udziału KEDU')
    args = parser.parse_args(argv)
    print(f'Zapisano liczbę rozpoznanych baz Enova: {publish(args.share)}.')


if __name__ == '__main__':
    main()
