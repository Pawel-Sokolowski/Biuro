from __future__ import annotations
from app.remote.boundary import endpoint as office_endpoint

from datetime import date, datetime, timedelta
from typing import Any, Dict, List

from app.db import dao_calendar
from app.db.company_labels import company_label_sql
from app.db.dao_conn import get_conn
from app.utils.months import month_bounds

OPEN_TASK_STATUSES = ("Nowe", "W toku")
ACTIVE_COMPANY_SQL = "COALESCE(status, 'Aktywne') = 'Aktywne'"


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
        data["firmy_aktywne"] = _scalar(
            conn, f"SELECT COUNT(*) FROM firmy WHERE {ACTIVE_COMPANY_SQL}"
        )
        data["maile_nieprzeczytane"] = _scalar(
            conn,
            "SELECT COUNT(*) FROM wiadomosci_email "
            "WHERE COALESCE(przeczytana, 0) = 0 AND COALESCE(usunieta, 0) = 0",
        )
        task_counts = conn.execute(
            "SELECT COUNT(*), COUNT(*) FILTER (WHERE termin != '' AND substr(termin, 1, 10) < %s) "
            f"FROM zadania WHERE pracownik_id = %s AND status IN ({placeholders})",
            (day, pracownik_id, *OPEN_TASK_STATUSES),
        ).fetchone()
        data["zadania_otwarte"], data["zadania_zalegle"] = task_counts
        data["sesje_dzisiaj"] = _scalar(
            conn,
            "SELECT COUNT(*) FROM czasomierze WHERE pracownik_id = %s "
            "AND rozpoczecie >= %s AND rozpoczecie < %s AND substr(rozpoczecie, 1, 10) = %s",
            (pracownik_id, day, (today + timedelta(days=1)).isoformat(), day),
        )
        data["dokumenty_miesiac"] = _scalar(
            conn,
            "SELECT COUNT(*) FROM dokumenty WHERE data_wyst >= %s AND data_wyst < %s",
            (previous_start.isoformat(), current_start.isoformat()),
        )
        data["sekundy_miesiac"] = _scalar(
            conn,
            "SELECT COALESCE(SUM(sekundy), 0) FROM czasomierze WHERE pracownik_id = %s "
            "AND rozpoczecie >= %s AND rozpoczecie < %s",
            (pracownik_id, work_start, work_end),
        )

        # Kafelek „Komplet dokumentów” to firmy z zaznaczonym kompletem
        # dokumentów w księgowości (ta sama kolumna, którą widać w Widoku miesięcznym).
        delivered = _scalar(
            conn,
            "SELECT COUNT(*) FROM statusy_miesieczne s JOIN firmy f ON f.id = s.firma_id "
            f"WHERE s.miesiac = %s AND s.dokumenty_dostarczone = 1 AND {ACTIVE_COMPANY_SQL.replace('status', 'f.status')}",
            (month,),
        )
        data["dokumenty_dostarczone"] = delivered
        data["dokumenty_brak"] = max(data["firmy_aktywne"] - delivered, 0)
        # Komplet dokumentów to firmy, które dostarczyły dokumenty; „Brak
        # dokumentów" to reszta aktywnych. Wysyłane wyniki to firmy na etapie
        # wysyłki, a nie liczba wiadomości — kafelek ma pokazywać stan pracy.
        data["dokumenty_komplet"] = delivered

        # Etapy księgowości i kadr to dwie niezależne kolumny, więc firma może być
        # „Wysłane wyniki” w jednej i „Brak” w drugiej. Liczymy firmy (nie wiersze),
        # z etapem z dowolnej kolumny — wcześniej kafelek pokazywał 0, gdy etap
        # wysyłki był ustawiony tylko w kadrach.
        stages = {"Brak": 0, "Zatwierdzone": 0, "Zaksięgowane": 0, "Wysłane wyniki": 0}
        companies_with_stage = 0
        sent_companies = set()
        for row in conn.execute(
            "SELECT s.firma_id, s.etap, s.etap_kadry FROM statusy_miesieczne s "
            "JOIN firmy f ON f.id = s.firma_id "
            f"WHERE s.miesiac = %s AND {ACTIVE_COMPANY_SQL.replace('status', 'f.status')}",
            (month,),
        ):
            values = {row[1], row[2]} - {'Brak', None, ''}
            companies_with_stage += bool(values)
            for value in values:
                if value in stages:
                    stages[value] += 1
            if 'Wysłane wyniki' in values:
                sent_companies.add(row[0])
        stages["Brak"] = max(data["firmy_aktywne"] - companies_with_stage, 0)
        data["etapy"] = stages
        data["wyslane_wyniki"] = len(sent_companies)
        data["do_zaksiegowania"] = int(stages.get("Zatwierdzone", 0))

        data["zadania"] = [
            dict(r)
            for r in conn.execute(
                "SELECT z.id, z.tytul, z.status, z.termin, "
                f"{company_label_sql('f')} AS firma "
                "FROM zadania z LEFT JOIN firmy f ON f.id = z.firma_id "
                f"WHERE z.pracownik_id = %s AND z.status IN ({placeholders}) "
                "ORDER BY (z.termin IS NULL OR z.termin = ''), z.termin LIMIT 8",
                (pracownik_id, *OPEN_TASK_STATUSES),
            )
        ]
        data["brak_dokumentow"] = [
            dict(r)
            for r in conn.execute(
                f"SELECT f.id, {company_label_sql('f')} AS nazwa "
                "FROM firmy f LEFT JOIN statusy_miesieczne s "
                "ON s.firma_id = f.id AND s.miesiac = %s "
                f"WHERE {ACTIVE_COMPANY_SQL.replace('status', 'f.status')} "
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
