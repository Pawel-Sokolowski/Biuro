"""Company-name matching shared by Saldeo readers."""
from collections import defaultdict
import re
import unicodedata

from app.utils.parsing import normalize_text_key


def name_key(value):
    return normalize_text_key(unicodedata.normalize('NFKC', str(value or '')))


def index_company_names(companies):
    registered = defaultdict(list)
    owners = defaultdict(set)
    labels = {}
    for company in companies:
        company_id = company['id']
        short = name_key(company.get('nazwa_saldeo_firmy'))
        known = {short, name_key(company.get('nazwa')), name_key(company.get('nazwa_skrocona'))} - {''}
        labels[company_id] = known
        for label in known:
            owners[label].add(company_id)
        if short:
            registered[short].append(company)

    aliases = {}
    for short, matches in registered.items():
        company_id = matches[0]['id']
        aliases[short] = ({label for label in labels[company_id] if owners[label] == {company_id}}
                          if len(matches) == 1 and owners[short] == {company_id} else set())
    return registered, aliases


def load_company_name_index(conn):
    return index_company_names(conn.execute('SELECT id,nazwa_saldeo_firmy,nazwa,nazwa_skrocona FROM firmy'))


def notification_company_name(value, aliases):
    """Use the registered abbreviation of a matched 'full name (abbreviation)' label."""
    name = str(value or '').strip()
    if name_key(name) not in aliases:
        parts = re.fullmatch(r'(.+?)\s*\(([^()]+)\)', name)
        if parts:
            full, short = parts.groups()
            if name_key(full) in aliases.get(name_key(short), ()):
                return short.strip()
    return name


def matching_companies(value, registered, aliases):
    return registered.get(name_key(notification_company_name(value, aliases)), ())
