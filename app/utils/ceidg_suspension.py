"""Cykliczne sprawdzanie w CEIDG, czy działalność firmy jest zawieszona."""
from __future__ import annotations
from app.remote.boundary import endpoint as office_endpoint

import logging
import threading
from datetime import date
from calendar import monthrange
from typing import Callable, Dict, List, Optional, Tuple

from app.db.dao_app_settings import get_setting, set_setting
from app.db.dao_conn import get_conn
from app.db.dao_tasks import notify_company_resumed, notify_company_suspended

logger = logging.getLogger(__name__)

LAST_RUN_KEY = "ceidg_ostatnie_sprawdzenie_zawieszen"
SUSPENDED_STATUSES = {"ZAWIESZONY", "ZAWIESZONA"}
DISPLAY_STATES = {
    "AKTYWNY": "aktywna",
    "WYKREŚLONY": "wykreślona z rejestru",
    "WYKRESLONY": "wykreślona z rejestru",
    **dict.fromkeys(SUSPENDED_STATUSES, "zawieszona"),
}
MAX_GAP_DAYS = 15

_lock = threading.Lock()


def _last_day(d: date) -> int:
    return monthrange(d.year, d.month)[1]


def is_check_due(today: Optional[date] = None) -> bool:
    """Sprawdzamy 1. i ostatniego dnia miesiąca oraz nadrabiamy zaległości,
    jeśli program nie był uruchomiony w tych dniach."""
    today = today or date.today()
    raw = get_setting(LAST_RUN_KEY)
    last: Optional[date] = None
    if raw:
        try:
            last = date.fromisoformat(raw)
        except ValueError:
            last = None
    if last == today:
        return False
    if last is None or (today - last).days > MAX_GAP_DAYS:
        return True
    checkpoint = today if today.day == _last_day(today) else today.replace(day=1)
    return last < checkpoint


def _candidates() -> List[Dict]:
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, nip, COALESCE(status, 'Aktywne'), COALESCE(ceidg_zawieszona, 0) FROM firmy "
            "WHERE COALESCE(status, 'Aktywne') != 'Archiwalne' AND COALESCE(TRIM(nip), '') != ''"
        ).fetchall()
    finally:
        conn.close()
    return [{"id": r[0], "nip": r[1], "status": r[2], "flag": int(r[3])} for r in rows]


def _apply(firm: Dict, flag: int, status: Optional[str] = None, since: Optional[str] = None) -> bool:
    sets, params = ["ceidg_zawieszona = %s"], [flag]
    if status is not None:
        sets.append("status = %s")
        params.append(status)
    if since is not None:
        sets.append("zawieszenia_dzialalnosci = %s")
        params.append(since)
    conn = get_conn()
    try:
        result = conn.execute(f"""
            UPDATE firmy SET {', '.join(sets)}
            WHERE id = %s AND nip = %s AND COALESCE(status, 'Aktywne') = %s
              AND COALESCE(ceidg_zawieszona, 0) = %s
        """, params + [firm["id"], firm["nip"], firm["status"], firm["flag"]])
        conn.commit()
        return result.rowcount == 1
    finally:
        conn.close()


def _process(firm: Dict, data: dict) -> Optional[str]:
    """Aktualizuje firmę wg odpowiedzi CEIDG, jeśli kartoteka nadal pasuje do zapytania."""
    status = str(data["status"]).strip().upper()
    if status in SUSPENDED_STATUSES and not firm["flag"]:
        since = data.get("data_zawieszenia") or date.today().isoformat()
        moved = firm["status"] == "Aktywne"
        if not _apply(firm, 1, "Zawieszone" if moved else None, since):
            return "stale"
        if moved:
            notify_company_suspended(firm["id"])
        return "suspended"
    if status == "AKTYWNY" and firm["flag"]:
        if not _apply(firm, 0, "Aktywne" if firm["status"] == "Zawieszone" else None):
            return "stale"
        notify_company_resumed(firm["id"])
        return "resumed"
    return None


def check_ceidg_state(fetch: Optional[Callable[[str], dict]] = None) -> Tuple[List[int], List[int]]:
    """Porównuje stan działalności w CEIDG z zapamiętanym w firmie (ceidg_zawieszona).
    Zawieszenie działalności przenosi firmę do „Zawieszone”, odwieszenie ją przywraca;
    oba zdarzenia tworzą zadania-powiadomienia. Zawieszenie usług (uslugi_zawieszone)
    jest niezależne i tu się go nie ruszą. Firmy zawieszone ręcznie nie wracają same.
    Zwraca (id zawieszonych, id odwieszonych)."""
    suspended, resumed, _ = _scan_ceidg(fetch)
    return suspended, resumed


def _scan_ceidg(fetch):
    if fetch is None:
        from app.companies.ceidg_api import get_ceidg_firma_by_nip as fetch

    suspended: List[int] = []
    resumed: List[int] = []
    complete = True
    for firm in _candidates():
        nip = "".join(ch for ch in str(firm["nip"]) if ch.isdigit())
        if len(nip) != 10:
            continue
        try:
            data = fetch(nip)
        except Exception:
            logger.warning("CEIDG: błąd zapytania dla firmy %s", firm["id"], exc_info=True)
            complete = False
            continue
        if not data or data.get("error") or not data.get("status"):
            if not data or not data.get("not_found"):
                complete = False
            if data and data.get("retry_later"):
                logger.warning("CEIDG: %s", data.get("message") or "Odczyt przerwany. Spróbuj ponownie później.")
                break
            continue
        outcome = _process(firm, data)
        if outcome == "suspended":
            suspended.append(firm["id"])
        elif outcome == "resumed":
            resumed.append(firm["id"])
        elif outcome == "stale":
            complete = False
    return suspended, resumed, complete


@office_endpoint('app.utils.ceidg_suspension.check_company_ceidg')
def check_company_ceidg(firma_id: int, fetch: Optional[Callable[[str], dict]] = None) -> Dict:
    """Ręczne sprawdzenie jednej firmy. Zwraca {"state": "zawieszona"|"aktywna"|None,
    "change": "suspended"|"resumed"|None, "error": komunikat|None}."""
    if fetch is None:
        from app.utils.env_config import load_environment
        from app.companies.ceidg_api import ceidg_settings, get_ceidg_firma_by_nip as fetch
        load_environment()
        if not ceidg_settings()[0]:
            return {"state": None, "change": None, "error": "Brak CEIDG_API_KEY w konfiguracji procesu."}
    firm = next((f for f in _candidates() if f["id"] == firma_id), None)
    if not firm:
        return {"state": None, "change": None, "error": "Firma jest archiwalna albo nie ma NIP-u."}
    nip = "".join(ch for ch in str(firm["nip"]) if ch.isdigit())
    if len(nip) != 10:
        return {"state": None, "change": None, "error": "Firma nie ma poprawnego NIP-u."}
    try:
        data = fetch(nip)
    except Exception as exc:
        return {"state": None, "change": None, "error": f"Błąd zapytania do CEIDG: {exc}"}
    if not data or data.get("error") or not data.get("status"):
        msg = (data or {}).get("message") or "CEIDG nie zwrócił statusu firmy."
        return {"state": None, "change": None, "error": msg}
    status = str(data["status"]).strip().upper()
    state = DISPLAY_STATES.get(status)
    if state is None:
        return {"state": None, "change": None, "error": f"CEIDG zwrócił nieobsługiwany status „{status}”."}
    change = _process(firm, data)
    if change == "stale":
        return {"state": None, "change": None, "error": "Dane firmy zmieniły się podczas odczytu. Sprawdź ponownie."}
    return {"state": state, "change": change, "error": None, "raw": status}


def check_suspensions(fetch: Optional[Callable[[str], dict]] = None) -> List[int]:
    return check_ceidg_state(fetch)[0]


def run_if_due(fetch: Optional[Callable[[str], dict]] = None) -> Optional[List[int]]:
    """Wykonuje sprawdzenie, jeśli jest na nie pora. None = nie było potrzeby."""
    if not _lock.acquire(blocking=False):
        return None
    try:
        if not is_check_due():
            return None
        if fetch is None:
            from app.utils.env_config import load_environment
            from app.companies.ceidg_api import ceidg_settings
            load_environment()
            if not ceidg_settings()[0]:
                return None
        marked, _, complete = _scan_ceidg(fetch)
        if complete:
            set_setting(LAST_RUN_KEY, date.today().isoformat())
        return marked
    finally:
        _lock.release()


def run_in_background(on_done: Optional[Callable[[List[int]], None]] = None) -> threading.Thread:
    def _job():
        try:
            result = run_if_due()
            if result and on_done:
                on_done(result)
        except Exception:
            logger.warning("Sprawdzanie zawieszeń w CEIDG nie powiodło się", exc_info=True)

    t = threading.Thread(target=_job, name="ceidg-suspension", daemon=True)
    t.start()
    return t
