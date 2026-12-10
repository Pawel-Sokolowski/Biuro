"""Ustawia etap "Wysłane wyniki" w widoku miesięcznym po mailu z Saldeo.

Tytuły maili: "<Nazwa skrócona z Saldeo> Rozliczenie wyników firmy, podatków za miesiąc wrzesień 2026"
oraz "<Nazwa skrócona z Saldeo> Rozliczenie ZUS za miesiąc wrzesień 2026".
"""

from __future__ import annotations
from app.remote.boundary import endpoint as office_endpoint

import logging
import re
from collections import defaultdict
from datetime import date
from typing import Dict, Optional, Tuple

from app.db.dao_conn import get_conn
from app.db.mail_automation_schema import ACTIVE_MAIL, SALDEO_SUBJECT
from app.utils.months import previous_month
from app.utils.parsing import normalize_text_key as _fold

logger = logging.getLogger(__name__)

LAST_ID_KEY = "saldeo_status_last_message_id"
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

    Mail o podatkach zmienia etap księgowości, mail o ZUS - etap kadr.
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


def _mark_complete(cur, firma_id: int, month: str) -> None:
    """Po wysłaniu wyników zaznacza „Komplet”, jeśli nie był uzupełniony."""
    cur.execute(
        "UPDATE statusy_miesieczne SET dokumenty_dostarczone = 1, "
        "data_dostarczenia = COALESCE(NULLIF(data_dostarczenia, ''), %s) "
        "WHERE firma_id = %s AND miesiac = %s AND COALESCE(dokumenty_dostarczone, 0) = 0",
        (date.today().isoformat(), firma_id, month),
    )


def _recent_months():
    current = date.today().strftime("%Y-%m")
    return {current, previous_month(current)}


def _scan(months, *, pending):
    result = {"checked": 0, "matched": 0, "unknown_company": 0, "ambiguous_company": 0, "changed": 0}
    with get_conn() as conn:
        cur = conn.cursor()
        # Header synchronizations can commit out of ID order, so an individual
        # message is acknowledged in the same transaction as its status.
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(current_schema() || ':saldeo-results', 0))")
        legacy_id = 0
        if pending:
            cur.execute("SELECT wartosc FROM app_settings WHERE klucz = %s", (LAST_ID_KEY,))
            legacy = cur.fetchone()
            if legacy and (legacy[0] or "").isdigit():
                legacy_id = int(legacy[0])
        cur.execute(
            "SELECT id, nazwa_saldeo_firmy AS nazwa FROM firmy "
            "WHERE COALESCE(TRIM(nazwa_saldeo_firmy), '') <> ''"
        )
        companies = defaultdict(list)
        for row in cur.fetchall():
            companies[_fold(row["nazwa"])].append(row["id"])
        pending_filter = "AND saldeo_przetworzona = 0" if pending else ""
        cur.execute(
            f"SELECT id, temat FROM wiadomosci_email WHERE {ACTIVE_MAIL} "
            f"AND {SALDEO_SUBJECT} {pending_filter} ORDER BY id",
        )
        handled = []
        for row in cur.fetchall():
            parsed = parse_subject(row["temat"] or "")
            if not parsed:
                if pending:
                    handled.append(row["id"])
                continue
            month = parsed[1]
            if month not in months and (not pending or row["id"] <= legacy_id):
                if pending:
                    handled.append(row["id"])
                continue
            result["checked"] += 1
            matches = companies.get(_fold(parsed[0]), ())
            if not matches:
                result["unknown_company"] += 1
                continue
            if len(matches) > 1:
                result["ambiguous_company"] += 1
                continue
            firma_id = matches[0]
            result["matched"] += 1
            for column in parsed[2].split(","):
                cur.execute(
                    f"""
                    INSERT INTO statusy_miesieczne (firma_id, miesiac, {column})
                    VALUES (%s, %s, %s)
                    ON CONFLICT (firma_id, miesiac)
                    DO UPDATE SET {column} = excluded.{column}
                    WHERE statusy_miesieczne.{column} IS DISTINCT FROM excluded.{column}
                    """,
                    (firma_id, month, ETAP),
                )
                result["changed"] += cur.rowcount or 0
            _mark_complete(cur, firma_id, month)
            handled.append(row["id"])
        if handled:
            cur.execute("UPDATE wiadomosci_email SET saldeo_przetworzona = 1 "
                        "WHERE id = ANY(%s) AND saldeo_przetworzona = 0", (handled,))
    return result


@office_endpoint('app.utils.saldeo_status.rescan_saldeo_emails')
def rescan_saldeo_emails(months: Optional[set] = None) -> Dict[str, int]:
    """Ponownie sprawdza maile dla wskazanych okresów lub dwóch ostatnich miesięcy."""
    return _scan(_recent_months() if months is None else months, pending=False)


@office_endpoint('app.utils.saldeo_status.apply_saldeo_emails')
def apply_saldeo_emails() -> int:
    """Przetwarza nowe maile z Saldeo; zwraca liczbę zmienionych statusów."""
    changed = _scan(_recent_months(), pending=True)["changed"]
    if changed:
        logger.info("Saldeo: ustawiono etap '%s' dla %s wpisów", ETAP, changed)
    return changed
