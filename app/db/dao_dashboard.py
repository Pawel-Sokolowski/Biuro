from __future__ import annotations
from app.remote.boundary import endpoint as office_endpoint

from datetime import date, datetime, timedelta
from typing import Any, Dict

from app.db import dao_calendar
from app.db.company_labels import company_label_sql
from app.db.dao_conn import get_conn
from app.utils.months import month_bounds

OPEN_TASK_STATUSES = ("Nowe", "W toku")
ACTIVE_COMPANY_SQL = "COALESCE(f.status, 'Aktywne') = 'Aktywne'"


def _scalar(conn, query: str, params: tuple = ()) -> int:
    row = conn.execute(query, params).fetchone()
    return int(row[0] or 0) if row else 0


@office_endpoint('app.db.dao_dashboard.get_dashboard_data')
def get_dashboard_data(pracownik_id: int, today: date | None = None) -> Dict[str, Any]:
    """Zbiera wszystkie dane widoczne na stronie głównej dla danego pracownika."""
    today = today or date.today()
    day = today.isoformat()
    current_month = today.strftime("%Y-%m")
    work_start, work_end = month_bounds(current_month)
    # Biuro rozlicza miesiąc poprzedni, więc statystyki miesięczne dotyczą jego.
    current_start = today.replace(day=1)
    previous_start = (current_start - timedelta(days=1)).replace(day=1)
    month = previous_start.strftime("%Y-%m")
    placeholders = ",".join("%s" for _ in OPEN_TASK_STATUSES)
    conn = get_conn()
    try:
        data: Dict[str, Any] = {"miesiac": month}
        # A company has at most one monthly row. Either department can count
        # towards a stage, and the same stage in both departments counts once.
        active, delivered, progressed, approved, booked, sent = conn.execute(
            f"""SELECT COUNT(*),
                      COUNT(*) FILTER (WHERE s.dokumenty_dostarczone = 1),
                      COUNT(*) FILTER (WHERE s.etap NOT IN ('Brak', '') OR s.etap_kadry NOT IN ('Brak', '')),
                      COUNT(*) FILTER (WHERE 'Zatwierdzone' IN (s.etap, s.etap_kadry)),
                      COUNT(*) FILTER (WHERE 'Zaksięgowane' IN (s.etap, s.etap_kadry)),
                      COUNT(*) FILTER (WHERE 'Wysłane wyniki' IN (s.etap, s.etap_kadry))
               FROM firmy f LEFT JOIN statusy_miesieczne s ON s.firma_id = f.id AND s.miesiac = %s
               WHERE {ACTIVE_COMPANY_SQL}""",
            (month,),
        ).fetchone()
        data["firmy_aktywne"] = active
        data["dokumenty_dostarczone"] = delivered
        data["dokumenty_brak"] = active - delivered
        data["dokumenty_komplet"] = delivered
        data["etapy"] = {
            "Brak": active - progressed,
            "Zatwierdzone": approved,
            "Zaksięgowane": booked,
            "Wysłane wyniki": sent,
        }
        data["wyslane_wyniki"] = sent
        data["do_zaksiegowania"] = approved
        # Klient korzysta z licznika poczty (uwzględnia także lokalnie ukryte
        # foldery). Dla starszych klientów zwracamy tylko przypisane skrzynki.
        data["maile_nieprzeczytane"] = _scalar(
            conn,
            """SELECT COUNT(*) FROM wiadomosci_email w
               JOIN konta_email k ON k.id = w.konto_id
               JOIN pracownik_konto_email p ON p.konto_id = k.id
               WHERE p.pracownik_id = %s AND COALESCE(k.aktywne, 1) = 1
                 AND COALESCE(k.systemowe, 0) = 0 AND COALESCE(w.przeczytana, 0) = 0
                 AND COALESCE(w.usunieta, 0) = 0""",
            (pracownik_id,),
        )
        task_counts = conn.execute(
            "SELECT COUNT(*), COUNT(*) FILTER (WHERE termin != '' AND substr(termin, 1, 10) < %s) "
            f"FROM zadania WHERE pracownik_id = %s AND status IN ({placeholders})",
            (day, pracownik_id, *OPEN_TASK_STATUSES),
        ).fetchone()
        data["zadania_otwarte"], data["zadania_zalegle"] = task_counts
        data["sesje_dzisiaj"], data["sekundy_miesiac"] = conn.execute(
            """SELECT COUNT(*) FILTER (WHERE rozpoczecie >= %s AND rozpoczecie < %s
                                      AND substr(rozpoczecie, 1, 10) = %s), COALESCE(SUM(sekundy), 0)
               FROM czasomierze WHERE pracownik_id = %s AND rozpoczecie >= %s AND rozpoczecie < %s""",
            (day, (today + timedelta(days=1)).isoformat(), day, pracownik_id, work_start, work_end),
        ).fetchone()
        data["dokumenty_miesiac"] = _scalar(
            conn,
            "SELECT COUNT(*) FROM dokumenty WHERE data_wyst >= %s AND data_wyst < %s",
            (previous_start.isoformat(), current_start.isoformat()),
        )
        data["zadania"] = [
            dict(r)
            for r in conn.execute(
                "SELECT z.id, z.tytul, z.status, z.termin, "
                f"{company_label_sql('f')} AS firma "
                "FROM zadania z LEFT JOIN firmy f ON f.id = z.firma_id "
                f"WHERE z.pracownik_id = %s AND z.status IN ({placeholders}) "
                "ORDER BY (z.termin IS NULL OR z.termin = ''), z.termin, z.id LIMIT 8",
                (pracownik_id, *OPEN_TASK_STATUSES),
            )
        ]
        data["brak_dokumentow"] = [
            dict(r)
            for r in conn.execute(
                f"SELECT f.id, {company_label_sql('f')} AS nazwa "
                "FROM firmy f LEFT JOIN statusy_miesieczne s "
                "ON s.firma_id = f.id AND s.miesiac = %s "
                f"WHERE {ACTIVE_COMPANY_SQL} "
                "AND COALESCE(s.dokumenty_dostarczone, 0) = 0 ORDER BY nazwa",
                (month,),
            )
        ]
    finally:
        conn.close()

    start = today.isoformat()
    end = (today + timedelta(days=7)).isoformat()
    data["wydarzenia"] = dao_calendar.list_events(pracownik_id, start, end)[:8]
    return data


def format_duration(seconds: int) -> str:
    hours, rest = divmod(int(seconds or 0), 3600)
    return f"{hours} h {rest // 60:02d} min"


def format_event_time(event: Dict[str, Any]) -> str:
    start = event["start"]
    try:
        day = datetime.fromisoformat(str(start)[:10]).strftime("%d.%m")
        time_text = str(start)[11:16]
    except (TypeError, ValueError):
        return "Niepoprawna data"
    if event.get("caly_dzien"):
        return f"{day}  cały dzień"
    return f"{day}  {time_text}"
