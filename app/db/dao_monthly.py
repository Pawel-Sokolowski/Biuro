from app.remote.boundary import endpoint as office_endpoint
# app/db/dao_monthly.py
import psycopg
from typing import Dict, Any, Optional
from app.db.dao_conn import get_conn
from app.utils.months import month_bounds


def recorded_document_count_sql(status):
    return f"""(EXISTS (
        SELECT 1 FROM monthly_document_imports d
        WHERE d.firma_id = {status}.firma_id AND d.miesiac = {status}.miesiac
    ) OR EXISTS (
        SELECT 1 FROM app_settings a
        WHERE a.klucz = 'manual_document_count_' || {status}.firma_id || '_' || {status}.miesiac
    ))"""


def effective_document_count_sql(raw_count, *, status='sm', recorded=None):
    """Use recorded overrides, older saved counts, then the document register."""
    saved = f'{status}.ilosc_dok'
    if recorded is None:
        recorded = recorded_document_count_sql(status)
    return f"""CASE WHEN {recorded} THEN COALESCE({saved}, 0)
                    ELSE COALESCE(NULLIF({saved}, 0), NULLIF({raw_count}, 0), {saved})
               END"""


@office_endpoint('app.db.dao_monthly.get_month_status')
def get_month_status(firma_id: int, miesiac: str) -> Optional[Dict[str, Any]]:
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("""
        SELECT *
        FROM statusy_miesieczne
        WHERE firma_id = %s AND miesiac = %s
    """, (firma_id, miesiac))

    row = cur.fetchone()
    conn.close()

    return dict(row) if row else None


@office_endpoint('app.db.dao_monthly.save_month_status')
def save_month_status(firma_id: int, miesiac: str, payload: Dict[str, Any]) -> None:
    import datetime
    payload = dict(payload)
    sent = "Wysłane wyniki" in (payload.get("etap"), payload.get("etap_kadry"))
    if sent and not payload.get("dokumenty_dostarczone"):
        payload["dokumenty_dostarczone"] = 1
        payload["data_dostarczenia"] = payload.get("data_dostarczenia") or datetime.date.today().isoformat()
    conn = get_conn()
    cur = conn.cursor()
    before = conn.execute('SELECT ilosc_dok,etap,etap_kadry FROM statusy_miesieczne WHERE firma_id=%s AND miesiac=%s FOR UPDATE',
                          (firma_id, miesiac)).fetchone()
    manual_intent = payload.pop('_manual_document_count', None)
    update_count = 'ilosc_dok' in payload and manual_intent is not False
    manual_count = manual_intent is True or (update_count and before is not None and payload['ilosc_dok'] != before[0])

    cur.execute("""
        INSERT INTO statusy_miesieczne (
            firma_id, miesiac,
            etap, ilosc_dok,
            sekundy_ksiegowosc, sekundy_kadry,
            wartosc_uslug, dokumenty_dostarczone, data_dostarczenia, etap_kadry
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s, 'Brak'))
        ON CONFLICT(firma_id, miesiac)
        DO UPDATE SET
            etap = excluded.etap,
            ilosc_dok = CASE WHEN %s THEN excluded.ilosc_dok ELSE statusy_miesieczne.ilosc_dok END,
            sekundy_ksiegowosc = excluded.sekundy_ksiegowosc,
            sekundy_kadry = excluded.sekundy_kadry,
            wartosc_uslug = excluded.wartosc_uslug,
            dokumenty_dostarczone = excluded.dokumenty_dostarczone,
            data_dostarczenia = excluded.data_dostarczenia,
            etap_kadry = COALESCE(%s, statusy_miesieczne.etap_kadry)
    """, (
        firma_id,
        miesiac,
        payload.get("etap", "Brak"),
        payload.get("ilosc_dok", 0),
        payload.get("sekundy_ksiegowosc", 0),
        payload.get("sekundy_kadry", 0),
        payload.get("wartosc_uslug", 0.0),
        1 if payload.get("dokumenty_dostarczone") else 0,
        payload.get("data_dostarczenia") if payload.get("dokumenty_dostarczone") else None,
        payload.get("etap_kadry"),
        update_count,
        payload.get("etap_kadry"),
    ))

    from app.services.enova_stage import record_change
    record_change(conn,firma_id,miesiac,before,payload)

    if manual_count:
        conn.execute('INSERT INTO app_settings(klucz,wartosc) VALUES (%s,%s) '
                     'ON CONFLICT(klucz) DO UPDATE SET wartosc=EXCLUDED.wartosc',
                     (f'manual_document_count_{firma_id}_{miesiac}', '1'))
        conn.execute('INSERT INTO monthly_document_imports(firma_id,miesiac,source_name) VALUES (%s,%s,%s) '
                     'ON CONFLICT(firma_id,miesiac) DO UPDATE SET source_name=EXCLUDED.source_name, imported_at=now()',
                     (firma_id, miesiac, 'Ręcznie'))
    conn.commit()
    conn.close()


SUBSTITUTION_ROLES = ("ksiegowosc", "kadry")


@office_endpoint('app.db.dao_monthly.list_active_substitutions')
def list_active_substitutions(today=None) -> Dict[tuple, Dict[str, Any]]:
    """{(firma_id, rola): zastępstwo} dla zastępstw bez daty końca lub jeszcze obowiązujących."""
    import datetime
    today = (today or datetime.date.today()).isoformat()
    conn = get_conn()
    try:
        rows = conn.execute(
            """
            SELECT z.firma_id, z.rola, z.zastepca_id, z.zastepowany_id, z.do_dnia,
                   TRIM(COALESCE(p.imie, '') || ' ' || COALESCE(p.nazwisko, '')) AS zastepowany_nazwa,
                   TRIM(COALESCE(s.imie, '') || ' ' || COALESCE(s.nazwisko, '')) AS zastepca_nazwa
            FROM zastepstwa_firm z
            LEFT JOIN pracownicy p ON p.id = z.zastepowany_id
            LEFT JOIN pracownicy s ON s.id = z.zastepca_id
            WHERE z.do_dnia IS NULL OR z.do_dnia = '' OR z.do_dnia >= %s
            """,
            (today,),
        ).fetchall()
    finally:
        conn.close()
    return {(r["firma_id"], r["rola"]): dict(r) for r in rows}


@office_endpoint('app.db.dao_monthly.set_substitution')
def set_substitution(firma_id: int, rola: str, zastepca_id: int,
                     zastepowany_id: Optional[int], do_dnia: Optional[str] = None) -> None:
    if rola not in SUBSTITUTION_ROLES:
        raise ValueError(f"Nieznana rola zastępstwa: {rola}")
    if zastepowany_id is not None and zastepowany_id == zastepca_id:
        raise ValueError("Pracownik nie może zastępować samego siebie.")
    conn = get_conn()
    try:
        conn.execute(
            """
            INSERT INTO zastepstwa_firm (firma_id, rola, zastepca_id, zastepowany_id, do_dnia)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (firma_id, rola) DO UPDATE SET
                zastepca_id = excluded.zastepca_id,
                zastepowany_id = excluded.zastepowany_id,
                do_dnia = excluded.do_dnia
            """,
            (firma_id, rola, zastepca_id, zastepowany_id, do_dnia or None),
        )
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.db.dao_monthly.clear_substitution')
def clear_substitution(firma_id: int, rola: str) -> None:
    conn = get_conn()
    try:
        conn.execute("DELETE FROM zastepstwa_firm WHERE firma_id = %s AND rola = %s", (firma_id, rola))
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.db.dao_monthly.count_documents_for_month')
def count_documents_for_month(firma_id: int, miesiac: str) -> int:
    conn = get_conn()
    cur = conn.cursor()

    start, end = month_bounds(miesiac)
    cur.execute("""
        SELECT COUNT(*) AS cnt
        FROM dokumenty
        WHERE firma_id = %s
          AND data_wyst >= %s
          AND data_wyst < %s
    """, (firma_id, start, end))

    row = cur.fetchone()
    conn.close()

    return int(row["cnt"] or 0)


@office_endpoint('app.db.dao_monthly.get_month_contracts')
def get_month_contracts(firma_id: int, miesiac: str) -> Dict[str, int]:
    """Ilość umów w danym miesiącu: wpis miesięczny, a gdy go brak - ostatni wcześniejszy, a potem dane firmy."""
    conn = get_conn()
    try:
        return get_month_contracts_conn(conn, firma_id, miesiac)
    finally:
        conn.close()


def get_month_contracts_conn(conn, firma_id: int, miesiac: str) -> Dict[str, int]:
    row = conn.execute(
        "SELECT uop_ilosc, uz_ilosc, uod_ilosc FROM kadry_umowy_miesieczne "
        "WHERE firma_id = %s AND miesiac <= %s ORDER BY miesiac DESC LIMIT 1",
        (firma_id, miesiac),
    ).fetchone() or conn.execute(
        "SELECT uop_ilosc, uz_ilosc, uod_ilosc FROM firmy WHERE id = %s", (firma_id,)
    ).fetchone()
    return {k: int((row[k] if row else 0) or 0) for k in ("uop_ilosc", "uz_ilosc", "uod_ilosc")}


@office_endpoint('app.db.dao_monthly.save_month_contracts')
def save_month_contracts(firma_id: int, miesiac: str, uop: Optional[int], uz: Optional[int], uod: Optional[int]) -> None:
    """Zapisuje podane liczby umów i aktualizuje kartę firmy z najnowszego miesiąca."""
    conn = get_conn()
    try:
        # Lock the company even when no contract row exists for the edited month.
        conn.execute("SELECT id FROM firmy WHERE id = %s FOR NO KEY UPDATE", (firma_id,))
        if None in (uop, uz, uod):
            current = get_month_contracts_conn(conn, firma_id, miesiac)
            uop = current["uop_ilosc"] if uop is None else uop
            uz = current["uz_ilosc"] if uz is None else uz
            uod = current["uod_ilosc"] if uod is None else uod
        conn.execute(
            """
            INSERT INTO kadry_umowy_miesieczne (firma_id, miesiac, uop_ilosc, uz_ilosc, uod_ilosc)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (firma_id, miesiac) DO UPDATE SET
                uop_ilosc = excluded.uop_ilosc,
                uz_ilosc = excluded.uz_ilosc,
                uod_ilosc = excluded.uod_ilosc
            """,
            (firma_id, miesiac, uop, uz, uod),
        )
        newer = conn.execute(
            "SELECT 1 FROM kadry_umowy_miesieczne WHERE firma_id = %s AND miesiac > %s LIMIT 1",
            (firma_id, miesiac),
        ).fetchone()
        if newer is None:
            conn.execute(
                "UPDATE firmy SET uop_ilosc = %s, uz_ilosc = %s, uod_ilosc = %s WHERE id = %s",
                (uop, uz, uod, firma_id),
            )
        conn.commit()
    finally:
        conn.close()


def contracts_by_month(conn, firma_ids, months) -> Dict[tuple, int]:
    """{(firma_id, miesiac): suma umów} z przenoszeniem ostatniej znanej wartości na kolejne miesiące."""
    if not firma_ids:
        return {}
    ph = ",".join("%s" for _ in firma_ids)
    defaults = {
        r["id"]: int(r["umowy"] or 0)
        for r in conn.execute(
            f"SELECT id, COALESCE(uop_ilosc,0)+COALESCE(uz_ilosc,0)+COALESCE(uod_ilosc,0) AS umowy "
            f"FROM firmy WHERE id IN ({ph})",
            list(firma_ids),
        ).fetchall()
    }
    entries: Dict[int, list] = {}
    for r in conn.execute(
        f"SELECT firma_id, miesiac, uop_ilosc+uz_ilosc+uod_ilosc AS umowy "
        f"FROM kadry_umowy_miesieczne WHERE firma_id IN ({ph}) ORDER BY miesiac",
        list(firma_ids),
    ).fetchall():
        entries.setdefault(r["firma_id"], []).append((r["miesiac"], int(r["umowy"] or 0)))
    out: Dict[tuple, int] = {}
    for fid in firma_ids:
        for month in months:
            value = defaults.get(fid, 0)
            for entry_month, total in entries.get(fid, []):
                if entry_month <= month:
                    value = total
            out[(fid, month)] = value
    return out

