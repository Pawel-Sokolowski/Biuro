from app.remote.boundary import endpoint as office_endpoint
import psycopg
from typing import List, Dict, Any, Optional
from datetime import datetime

from app.db.dao_conn import get_conn


@office_endpoint('app.db.dao_notes.get_latest_notes_for_firms')
def get_latest_notes_for_firms(firm_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    if not firm_ids:
        return {}
    with get_conn() as conn:
        rows = conn.execute("""
        SELECT cn.firma_id, cn.id AS note_id, cn.tresc, cn.autor_id, cn.data_utworzenia,
               p.imie || ' ' || p.nazwisko AS autor_nazwa
        FROM unnest(%s::integer[]) AS selected(firma_id)
        CROSS JOIN LATERAL (
            SELECT id, firma_id, tresc, autor_id, data_utworzenia
            FROM company_notes
            WHERE firma_id = selected.firma_id
            ORDER BY data_utworzenia DESC, id DESC
            LIMIT 1
        ) cn
        LEFT JOIN pracownicy p ON p.id = cn.autor_id
        """, (list(dict.fromkeys(firm_ids)),)).fetchall()
    result = {}
    for r in rows:
        result[r["firma_id"]] = {
            "id": r["note_id"],
            "tresc": r["tresc"],
            "autor_id": r["autor_id"],
            "autor_nazwa": r["autor_nazwa"] or "Nieznany",
            "data_utworzenia": r["data_utworzenia"],
        }
    return result


@office_endpoint('app.db.dao_notes.get_notes_for_company')
def get_notes_for_company(firma_id: int, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    conn = get_conn()
    cur = conn.cursor()
    q = """
        SELECT cn.id, cn.tresc, cn.autor_id, cn.data_utworzenia,
               p.imie || ' ' || p.nazwisko AS autor_nazwa
        FROM company_notes cn
        LEFT JOIN pracownicy p ON p.id = cn.autor_id
        WHERE cn.firma_id = %s
        ORDER BY cn.data_utworzenia DESC, cn.id DESC
    """
    if limit:
        q += " LIMIT ?"
        cur.execute(q, (firma_id, limit))
    else:
        cur.execute(q, (firma_id,))
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


@office_endpoint('app.db.dao_notes.save_company_note')
def save_company_note(firma_id: int, tresc: str, autor_id: Optional[int]) -> int:
    conn = get_conn()
    cur = conn.cursor()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur.execute(
        """
        INSERT INTO company_notes (firma_id, tresc, autor_id, data_utworzenia)
        VALUES (%s, %s, %s, %s) RETURNING id
    """,
        (firma_id, tresc, autor_id, now),
    )
    _new_id = cur.fetchone()[0]
    nid = _new_id
    conn.commit()
    conn.close()
    return nid


@office_endpoint('app.db.dao_notes.update_company_note')
def update_company_note(note_id: int, new_text: str) -> bool:
    conn = get_conn()
    cur = conn.cursor()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur.execute(
        "UPDATE company_notes SET tresc = %s, data_utworzenia = %s WHERE id = %s",
        (new_text, now, note_id),
    )
    changed = cur.rowcount > 0
    conn.commit()
    conn.close()
    return changed


@office_endpoint('app.db.dao_notes.delete_company_note')
def delete_company_note(note_id: int) -> bool:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("DELETE FROM company_notes WHERE id = %s", (note_id,))
    deleted = cur.rowcount > 0
    conn.commit()
    conn.close()
    return deleted
