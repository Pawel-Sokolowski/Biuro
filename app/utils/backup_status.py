"""Status ostatniej kopii zapasowej na podstawie logu programu do backupu."""

from __future__ import annotations
from app.remote.boundary import endpoint as office_endpoint

import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional

from app.db.dao_app_settings import get_setting

LOG_PATH_KEY = "backup_log_path"
MAX_AGE_KEY = "backup_max_age_hours"
DEFAULT_MAX_AGE_HOURS = 36
LOG_SUFFIXES = {".log", ".txt"}

LINE_RE = re.compile(r"^\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?)\s+(.*)$")
SUCCESS_RE = re.compile(r"has been compressed|został[oa]? skompresowan|backup completed", re.I)
ERROR_RE = re.compile(r"error|failed|denied|cannot|can't|could not|unable to|błąd|nie udało", re.I)
IGNORED_RE = re.compile(r"timed out|update|new versions?|checking for", re.I)
FILE_IN_QUOTES_RE = re.compile(r'"([^"]+\.(?:bak|zip|7z|sql))"', re.I)
DB_ERROR_RE = re.compile(
    r"""(?:cannot|can't|could not|unable to)\s+connect\s+to\s+(?:"([^"]+)"|'([^']+)'|([^\s"',;]+))""",
    re.I,
)
DONE_TASK_RE = re.compile(r"\bbackup done\b|\bdone for the task\b", re.I)
TASK_ERRORS_RE = re.compile(r'"([^"]+)".*?\berrors\s*:\s*(\d+)', re.I)
DONE_RE = re.compile(r'The file "([^"]+)" has been (?:compressed|added to the monolithic archive)', re.I)
START_RE = re.compile(r'Compressing the file "([^"]+)"', re.I)
DATE_SUFFIX_RE = re.compile(r"[_\- ]?\d{8}(?:[_\-]?\d{4,6})?$")


def backup_name(path: str) -> str:
    """Nazwa bazy z nazwy pliku, np. E:\\x\\Monika_20261014.BAK -> Monika."""
    stem = re.split(r"[\\/]", path)[-1].rsplit(".", 1)[0]
    return DATE_SUFFIX_RE.sub("", stem).strip("_ -") or stem


def backup_file_date(path: str) -> Optional[date]:
    """Data zakodowana w nazwie pliku, np. Monika_20261014.BAK -> 2026-10-14."""
    stem = re.split(r"[\\/]", path)[-1].rsplit(".", 1)[0]
    match = DATE_SUFFIX_RE.search(stem)
    if not match:
        return None
    digits = re.search(r"\d{8}", match.group(0)).group(0)
    try:
        return datetime.strptime(digits, "%Y%m%d").date()
    except ValueError:
        return None


def _fold(text: str) -> str:
    table = str.maketrans("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ", "acelnoszzACELNOSZZ")
    return re.sub(r"[^a-z0-9]+", " ", text.translate(table).lower()).strip()


def _exact_aliases(companies):
    exact = {}
    for company in companies:
        for alias in set(company["backup_aliases"]):
            exact[alias] = None if alias in exact else company
    return exact


def _matching_company(name, companies, exact):
    normalized = _fold(name)
    if normalized in exact:
        return exact[normalized]
    tokens = set(normalized.split())
    if not tokens:
        return None
    for matches in (
        lambda value: tokens <= set(value.split()),
        lambda value: any(len(token) >= 3 for token in tokens)
        and all(any(word.startswith(token) for word in value.split()) for token in tokens),
    ):
        candidates = [company for company in companies if any(matches(alias) for alias in company["backup_aliases"])]
        if candidates:
            return candidates[0] if len(candidates) == 1 else None
    return None


def _aliases(company):
    return tuple(filter(None, (_fold(company.get(field) or "")
                              for field in ("nazwa", "nazwa_skrocona", "nazwa_saldeo", "nazwa_saldeo_firmy"))))


def match_company(name: str, companies: list) -> Optional[str]:
    """Zwróć nazwę firmy, do której jednoznacznie pasuje nazwa bazy."""
    companies = [dict(company, backup_aliases=_aliases(company)) for company in companies]
    matched = _matching_company(name, companies, _exact_aliases(companies))
    return (matched.get("nazwa") or matched.get("nazwa_skrocona") or matched.get("nazwa_saldeo")) if matched else None


def _parse_time(text: str) -> datetime:
    fmt = "%Y-%m-%d %H:%M:%S" if text.count(":") == 2 else "%Y-%m-%d %H:%M"
    return datetime.strptime(text, fmt)


def _error_database(message: str, known: set) -> Optional[str]:
    """Nazwa bazy, której dotyczy błąd; None, gdy komunikat nie wskazuje żadnej bazy
    (np. błędy samego programu backupującego, jak sprawdzanie nowych wersji)."""
    found = DB_ERROR_RE.search(message)
    if found:
        return found[1] or found[2] or found[3].rstrip(".")
    path = FILE_IN_QUOTES_RE.search(message)
    if path:
        return backup_name(path.group(1))
    lowered = message.lower()
    for name in known:
        if name.lower() in lowered:
            return name
    return None


def parse_backup_log(text: str) -> Dict[str, Any]:
    """Zwraca czas ostatniej udanej kopii i informację, czy po niej wystąpił błąd."""
    last_success: Optional[datetime] = None
    last_seen: Optional[datetime] = None
    previous_stamp: Optional[datetime] = None
    files = 0
    started: Dict[str, Optional[datetime]] = {}
    done: Dict[str, datetime] = {}
    file_dates: Dict[str, Optional[date]] = {}
    db_errors: Dict[str, tuple[datetime, str]] = {}
    task_results: Dict[str, tuple[datetime, Optional[str]]] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        match = LINE_RE.match(line)
        message = match.group(2) if match else line
        try:
            stamp = _parse_time(match.group(1)) if match else None
        except ValueError:
            continue
        if stamp:
            previous_stamp = stamp
            last_seen = max(last_seen or stamp, stamp)
        start_match = START_RE.search(message)
        if start_match:
            name = backup_name(start_match.group(1))
            if name not in started or (stamp and (started[name] is None or stamp >= started[name])):
                started[name] = stamp
        done_match = DONE_RE.search(message)
        if done_match and stamp:
            name = backup_name(done_match.group(1))
            if stamp >= done.get(name, datetime.min):
                done[name] = stamp
                if name in db_errors and stamp >= db_errors[name][0]:
                    db_errors.pop(name)
                file_dates[name] = backup_file_date(done_match.group(1))
        if DONE_TASK_RE.search(message):
            task = TASK_ERRORS_RE.search(message)
            if task and stamp:
                task_name = task[1].casefold()
                previous = task_results.get(task_name)
                if previous is None or stamp >= previous[0]:
                    task_results[task_name] = (stamp, message if int(task[2]) > 0 else None)
            continue
        if match and (done_match or SUCCESS_RE.search(message)):
            if last_success is not None and stamp.date() < last_success.date():
                continue
            if last_success is None or stamp.date() != last_success.date():
                files = 0
            last_success = max(last_success or stamp, stamp)
            files += 1
        elif not IGNORED_RE.search(message) and ERROR_RE.search(message):
            db_name = _error_database(message, set(started) | set(done))
            if db_name:
                error_stamp = stamp or previous_stamp or datetime.min
                previous = db_errors.get(db_name)
                if error_stamp >= done.get(db_name, datetime.min) and (previous is None or error_stamp >= previous[0]):
                    db_errors[db_name] = (error_stamp, message)
    task_errors = [result for result in task_results.values() if result[1] is not None]
    error_at, error = max((*db_errors.values(), *task_errors), default=(None, None))
    return {
        "last_success": last_success,
        "last_seen": last_seen,
        "files": files,
        "error": error,
        "error_at": error_at,
        "databases": {
            name: {"last_success": done.get(name), "started": started.get(name),
                   "file_date": file_dates.get(name), "error": db_errors.get(name, (None, None))[1]}
            for name in sorted(set(started) | set(done) | set(db_errors), key=str.lower)
        },
    }


def backup_log_order(parsed):
    """Order by the last copy or reported backup failure, not by routine log activity."""
    last_seen = parsed['last_seen'] or datetime.min
    event_time = max(parsed['last_success'] or datetime.min, parsed['error_at'] or datetime.min)
    return event_time, last_seen


def find_log_file(path: str) -> Optional[Path]:
    """Przyjmuje plik logu albo folder; w folderze wybiera najnowszy log."""
    if not path:
        return None
    target = Path(path).expanduser()
    if target.is_file():
        return target
    if target.is_dir():
        logs = [p for p in target.iterdir() if p.is_file() and p.suffix.lower() in LOG_SUFFIXES]
        return max(logs, key=lambda p: p.stat().st_mtime, default=None)
    return None


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    encodings = ("utf-16", "utf-8-sig", "cp1250") if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else (
        "utf-8-sig", "cp1250",
    )
    for encoding in encodings:
        try:
            return raw.decode(encoding)
        except UnicodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _company_rows() -> list:
    from app.db.company_labels import company_label_sql
    from app.db.dao_conn import get_conn
    conn = get_conn()
    try:
        return [dict(r) for r in conn.execute(
            f"SELECT f.id,f.nazwa,f.nazwa_skrocona,f.nazwa_saldeo,f.nazwa_saldeo_firmy,"
            f"{company_label_sql('f')} AS nazwa_wyswietlana FROM firmy f"
        )]
    finally:
        conn.close()


@office_endpoint('app.utils.backup_status.save_backup_dates_to_companies')
def save_backup_dates_to_companies(status: Dict[str, Any]) -> Dict[str, Any]:
    """Zapisuje w firmach datę ostatniej kopii (z nazwy pliku, a gdy jej brak - z logu)."""
    from app.db.dao_conn import get_conn

    with get_conn() as conn:
        return _write_backup_dates(conn, status)


def _write_backup_dates(conn, status):
    backups = status.get("bazy", [])
    by_name = {}
    if any("firma_id" not in db and db.get("firma") for db in backups):
        labels = {}
        for company in _company_rows():
            labels.setdefault(company["nazwa"], []).append(company["id"])
        by_name = {name: ids[0] for name, ids in labels.items() if len(ids) == 1}
    best: Dict[int, tuple] = {}
    unmatched = []
    for db in backups:
        firma_id = db.get("firma_id", by_name.get(db.get("firma")))
        saved = db.get("ostatnia_kopia")
        if firma_id is None:
            unmatched.append(db["nazwa"])
            continue
        if saved is None:
            continue
        day = db.get("data_bazy") or saved.date()
        key = (day, saved)
        if firma_id not in best or key > best[firma_id]:
            best[firma_id] = key
    written = 0
    if best:
        ids = sorted(best)
        written = conn.execute("""
            UPDATE firmy f
            SET data_ostatniej_kopii = kopia.dzien, zapis_ostatniej_kopii = kopia.zapis
            FROM unnest(%s::integer[], %s::date[], %s::timestamp[]) AS kopia(id, dzien, zapis)
            WHERE f.id = kopia.id AND (kopia.dzien, kopia.zapis) >
                (COALESCE(f.data_ostatniej_kopii, '-infinity'::date),
                 COALESCE(f.zapis_ostatniej_kopii, '-infinity'::timestamp))
        """, (ids, [best[i][0] for i in ids], [best[i][1] for i in ids])).rowcount
    return {"zapisano": written, "bez_firmy": unmatched}


@office_endpoint('app.utils.backup_status.stored_backup_dates')
def stored_backup_dates() -> Dict[int, tuple]:
    from app.db.dao_conn import get_conn

    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, to_char(data_ostatniej_kopii, 'YYYY-MM-DD') AS data_ostatniej_kopii, "
            "to_char(zapis_ostatniej_kopii, 'YYYY-MM-DD HH24:MI') AS zapis_ostatniej_kopii FROM firmy "
            "WHERE data_ostatniej_kopii IS NOT NULL"
        ).fetchall()
        return {r["id"]: (r["data_ostatniej_kopii"], r["zapis_ostatniej_kopii"]) for r in rows}
    finally:
        conn.close()


def _age_hours(start: datetime, end: datetime) -> float:
    """Wiek w godzinach z pominięciem sobót i niedziel (w weekend kopie nie powstają)."""
    if end <= start:
        return 0.0
    total = 0.0
    cursor = start
    while cursor < end:
        next_midnight = datetime.combine(cursor.date() + timedelta(days=1), datetime.min.time())
        segment_end = min(next_midnight, end)
        if cursor.weekday() < 5:
            total += (segment_end - cursor).total_seconds() / 3600
        cursor = segment_end
    return total


@office_endpoint('app.utils.backup_status.get_backup_status')
def get_backup_status(now: Optional[datetime] = None, from_mail: bool = False) -> Dict[str, Any]:
    """Stan: brak_konfiguracji, brak_logu, brak_kopii, ok, nieaktualna, blad.

    from_mail=True ignoruje ścieżkę pliku logu i bierze log z ostatniego maila."""
    now = now or datetime.now()
    path = "" if from_mail else (get_setting(LOG_PATH_KEY) or "").strip()
    result: Dict[str, Any] = {
        "stan": "brak_konfiguracji", "ostatnia_kopia": None, "wiek_godzin": None,
        "pliki": 0, "bazy": [], "komunikat": "Brak danych o kopii zapasowej.",
    }
    mail_log = get_setting("backup_mail_log_text") or ""
    parsed = parse_backup_log(mail_log) if mail_log else None
    if path:
        try:
            log_file = find_log_file(path)
            if log_file is None:
                raise FileNotFoundError(f"Nie znaleziono logu kopii: {path}")
            file_log = parse_backup_log(_read_text(log_file))
        except OSError as exc:
            if parsed is None:
                result.update(stan="brak_logu", komunikat=str(exc))
                return result
        else:
            if parsed is None or backup_log_order(file_log) >= backup_log_order(parsed):
                parsed = file_log
    if parsed is not None:
        return _status_from_log(parsed, now)
    result.update(komunikat="Brak logu kopii. Skonfiguruj konto systemowe lub kliknij „Odśwież kopie z maila”.")
    return result


def _status_from_log(parsed, now):
    last = parsed["last_success"]
    try:
        max_age = float(get_setting(MAX_AGE_KEY) or DEFAULT_MAX_AGE_HOURS)
    except ValueError:
        max_age = DEFAULT_MAX_AGE_HOURS
    age = _age_hours(last, now) if last else None
    companies = [dict(company, backup_aliases=_aliases(company)) for company in _company_rows()]
    exact = _exact_aliases(companies)
    bazy = []
    stale_dumps = 0
    for name, info in parsed["databases"].items():
        when = info["last_success"]
        db_age = _age_hours(when, now) if when else None
        file_date = info.get("file_date")
        # A filename gives only the date. Give it through the end of that day
        # before treating a freshly copied dump as older than the limit.
        stale_dump = bool(when and file_date and file_date < when.date()
                          and _age_hours(datetime.combine(file_date, datetime.max.time()), now) > max_age)
        stale_dumps += int(stale_dump)
        if when is None or info.get("error"):
            state = "blad"
        elif db_age > max_age or stale_dump:
            state = "nieaktualna"
        else:
            state = "ok"
        company = _matching_company(name, companies, exact) or {}
        bazy.append({
            "nazwa": name, "firma_id": company.get("id"), "firma": company.get("nazwa"),
            "firma_wyswietlana": company.get("nazwa_wyswietlana"),
            "ostatnia_kopia": when, "wiek_godzin": db_age, "stan": state,
            "data_bazy": file_date,
        })
    result = dict(ostatnia_kopia=last, wiek_godzin=age, pliki=parsed["files"], bazy=bazy)
    if last is None:
        if parsed["error"]:
            result.update(stan="blad", komunikat=f"Błąd kopii zapasowej. {parsed['error']}")
        else:
            result.update(stan="brak_kopii", komunikat="W logu nie znaleziono udanej kopii.")
        return result
    stamp = last.strftime("%Y-%m-%d %H:%M")
    if parsed["error"]:
        result.update(stan="blad", komunikat=f"Ostatnia udana kopia: {stamp}. Błąd kopii: {parsed['error']}")
    elif age > max_age:
        result.update(stan="nieaktualna", komunikat=f"Ostatnia kopia: {stamp} (ponad {int(max_age)} h temu!)")
    elif stale_dumps:
        result.update(stan="nieaktualna", komunikat=f"Ostatnia kopia: {stamp}. Nieaktualne zrzuty baz: {stale_dumps}.")
    else:
        result.update(stan="ok", komunikat=f"Ostatnia kopia: {stamp} ({parsed['files']} plików)")
    return result
