from app.remote.boundary import endpoint as office_endpoint
# app/db/dao_monthly.py
from bisect import bisect_right
from operator import itemgetter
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
    """Patch one monthly row while the current values are locked."""
    from datetime import date
    from app.services.enova_stage import record_change

    fields = ('etap', 'etap_kadry', 'ilosc_dok', 'sekundy_ksiegowosc', 'sekundy_kadry',
              'wartosc_uslug', 'dokumenty_dostarczone', 'data_dostarczenia')
    changes = {field: payload[field] for field in fields if field in payload}
    if changes.get('etap_kadry') is None:
        changes.pop('etap_kadry', None)
    manual_intent = payload.get('_manual_document_count')
    if manual_intent is False:
        changes.pop('ilosc_dok', None)
    if changes.get('etap') == 'Wysłane wyniki':
        changes['dokumenty_dostarczone'] = 1

    with get_conn() as conn:
        inserted = conn.execute(
            'INSERT INTO statusy_miesieczne(firma_id, miesiac) VALUES (%s, %s) '
            'ON CONFLICT (firma_id, miesiac) DO NOTHING RETURNING firma_id', (firma_id, miesiac),
        ).fetchone()
        if not changes:
            return
        before = conn.execute(
            'SELECT * FROM statusy_miesieczne WHERE firma_id = %s AND miesiac = %s FOR UPDATE',
            (firma_id, miesiac),
        ).fetchone()
        if 'dokumenty_dostarczone' in changes:
            delivered = bool(changes['dokumenty_dostarczone'])
            changes['dokumenty_dostarczone'] = int(delivered)
            changes['data_dostarczenia'] = (
                changes.get('data_dostarczenia') or before['data_dostarczenia'] or date.today().isoformat()
            ) if delivered else None
        elif 'data_dostarczenia' in changes and not before['dokumenty_dostarczone']:
            changes['data_dostarczenia'] = None
        assignments = ', '.join(f'{field} = %s' for field in changes)
        conn.execute(f'UPDATE statusy_miesieczne SET {assignments} WHERE firma_id = %s AND miesiac = %s',
                     (*changes.values(), firma_id, miesiac))
        record_change(conn, firma_id, miesiac, before, {**dict(before), **changes})

        manual_count = manual_intent is True or (
            not inserted and 'ilosc_dok' in changes and changes['ilosc_dok'] != before['ilosc_dok']
        )
        if manual_count:
            conn.execute('INSERT INTO app_settings(klucz,wartosc) VALUES (%s,%s) '
                         'ON CONFLICT(klucz) DO UPDATE SET wartosc=EXCLUDED.wartosc',
                         (f'manual_document_count_{firma_id}_{miesiac}', '1'))
            conn.execute('INSERT INTO monthly_document_imports(firma_id,miesiac,source_name) VALUES (%s,%s,%s) '
                         'ON CONFLICT(firma_id,miesiac) DO UPDATE SET source_name=EXCLUDED.source_name, imported_at=now()',
                         (firma_id, miesiac, 'Ręcznie'))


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
    firma_ids = list(dict.fromkeys(firma_ids or ()))
    months = list(months or ())
    if not firma_ids or not months:
        return {}
    first, last = min(months), max(months)
    defaults = {
        r["id"]: int(r["umowy"] or 0)
        for r in conn.execute(
            "SELECT id, COALESCE(uop_ilosc,0)+COALESCE(uz_ilosc,0)+COALESCE(uod_ilosc,0) AS umowy "
            "FROM firmy WHERE id = ANY(%s::integer[])", (firma_ids,),
        ).fetchall()
    }
    entries: Dict[int, list[tuple[str, int]]] = {}
    # Keep one carry-in row per company and the changes within the report period.
    for r in conn.execute("""
        SELECT firma_id, miesiac, uop_ilosc+uz_ilosc+uod_ilosc AS umowy
        FROM kadry_umowy_miesieczne WHERE firma_id = ANY(%s::integer[]) AND miesiac BETWEEN %s AND %s
        UNION ALL
        SELECT p.firma_id, p.miesiac, p.umowy
        FROM unnest(%s::integer[]) AS requested(firma_id)
        CROSS JOIN LATERAL (
            SELECT firma_id, miesiac, uop_ilosc+uz_ilosc+uod_ilosc AS umowy
            FROM kadry_umowy_miesieczne WHERE firma_id = requested.firma_id AND miesiac < %s
            ORDER BY miesiac DESC LIMIT 1
        ) p
        ORDER BY miesiac
    """, (firma_ids, first, last, firma_ids, first),
    ).fetchall():
        entries.setdefault(r["firma_id"], []).append((r["miesiac"], int(r["umowy"] or 0)))
    out: Dict[tuple, int] = {}
    period = itemgetter(0)
    for fid in firma_ids:
        history = entries.get(fid, [])
        default = defaults.get(fid, 0)
        for month in months:
            index = bisect_right(history, month, key=period)
            out[(fid, month)] = history[index - 1][1] if index else default
    return out

