"""Diagnostyka dopasowania tematów wiadomości do firm Saldeo.

Tytuły maili: "<Nazwa skrócona z Saldeo> Rozliczenie wyników firmy, podatków za miesiąc wrzesień 2026"
oraz "<Nazwa skrócona z Saldeo> Rozliczenie ZUS za miesiąc wrzesień 2026".
"""

from __future__ import annotations
from app.remote.boundary import endpoint as office_endpoint

import re
from datetime import date
from typing import Dict, Optional, Tuple

from app.db.dao_conn import get_conn
from app.db.mail_automation_schema import ACTIVE_MAIL, SALDEO_SUBJECT
from app.utils.months import previous_month
from app.utils.saldeo_names import load_company_name_index, matching_companies

ETAP = "Wysłane wyniki"

MONTHS = {
    "styczeń": 1, "stycznia": 1, "luty": 2, "lutego": 2, "marzec": 3, "marca": 3,
    "kwiecień": 4, "kwietnia": 4, "maj": 5, "maja": 5, "czerwiec": 6, "czerwca": 6,
    "lipiec": 7, "lipca": 7, "sierpień": 8, "sierpnia": 8, "wrzesień": 9, "września": 9,
    "październik": 10, "października": 10, "listopad": 11, "listopada": 11,
    "grudzień": 12, "grudnia": 12,
}

SUBJECT_RE = re.compile(
    r"^(?P<name>.+?)\s+Rozliczenie\s+(?P<kind>wyników\s+firmy,\s*podatków(?:(?:\s*,\s*|\s+i\s+)ZUS)?|ZUS)\s+"
    r"za\s+miesiąc\s+(?P<month>[^\W\d_]+)\s+(?P<year>\d{4})(?:\s*r\.?)?\s*$",
    re.IGNORECASE,
)


def parse_subject(subject: str) -> Optional[Tuple[str, str, str]]:
    """Zwraca (nazwa z Saldeo, 'YYYY-MM', kolumna etapu) albo None.

    Temat o podatkach wskazuje księgowość, a temat o ZUS wskazuje kadry.
    """
    cleaned = re.sub(r"^(?:(?:re|fwd?|odp|fw)\s*:\s*)+", "", (subject or "").strip(), flags=re.I)
    match = SUBJECT_RE.match(cleaned)
    if not match:
        return None
    month = MONTHS.get(match.group("month").casefold())
    if not month:
        return None
    kind = match.group("kind").upper()
    column = "etap_kadry" if kind == "ZUS" else "etap,etap_kadry" if "ZUS" in kind else "etap"
    name = re.sub(r"\s+[–—:-]$", "", match.group("name").strip())
    return name, f"{int(match.group('year')):04d}-{month:02d}", column


def _recent_months():
    current = date.today().strftime("%Y-%m")
    return {current, previous_month(current)}


@office_endpoint('app.utils.saldeo_status.rescan_saldeo_emails')
def rescan_saldeo_emails(months: Optional[set] = None) -> Dict[str, int]:
    """Report which cached subjects match companies for the selected periods."""
    months = _recent_months() if months is None else months
    result = {"checked": 0, "matched": 0, "unknown_company": 0, "ambiguous_company": 0, "changed": 0}
    with get_conn() as conn:
        registered, aliases = load_company_name_index(conn)
        rows = conn.execute(f"SELECT temat FROM wiadomosci_email WHERE {ACTIVE_MAIL} AND {SALDEO_SUBJECT}")
        for row in rows:
            parsed = parse_subject(row["temat"] or "")
            if not parsed or parsed[1] not in months:
                continue
            result["checked"] += 1
            matches = matching_companies(parsed[0], registered, aliases)
            key = "matched" if len(matches) == 1 else "ambiguous_company" if matches else "unknown_company"
            result[key] += 1
    return result


@office_endpoint('app.utils.saldeo_status.apply_saldeo_emails')
def apply_saldeo_emails() -> int:
    """Compatibility endpoint for older clients. Updates use the Saldeo website."""
    return 0
