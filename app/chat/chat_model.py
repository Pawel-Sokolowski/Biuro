from app.remote.boundary import endpoint as office_endpoint
# app/chat/chat_model.py
from typing import List, Dict, Any, Optional
from app.db.dao_conn import get_conn


def _get_conn():
    return get_conn()


@office_endpoint('app.chat.chat_model.get_conversations')
def get_conversations(pracownik_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """
    Zwraca listę konwersacji. Jeśli podano pracownik_id, można filtrować (jeśli istnieje tabela uczestnicy_chat).
    Aktualnie zwraca wszystkie konwersacje posortowane po dacie utworzenia malejąco.
    """
    conn = _get_conn()
    cur = conn.cursor()
    cur.execute("""
        SELECT DISTINCT k.id, k.nazwa, k.typ, k.pracownik_creator_id,
                        k.data_utworzenia, k.ostatnia_aktualizacja
        FROM konwersacje k
        LEFT JOIN uczestnicy_chat uc ON uc.konwersacja_id = k.id
        WHERE %s::integer IS NULL
           OR k.pracownik_creator_id = %s
           OR uc.pracownik_id = %s
        ORDER BY data_utworzenia DESC
    """, (pracownik_id, pracownik_id, pracownik_id))
    rows = cur.fetchall()
    conn.close()
    return [{k: row[k] for k in row.keys()} for row in rows]


@office_endpoint('app.chat.chat_model.get_messages')
def get_messages(konwersacja_id: int, limit: int = 100, offset: int = 0, *, actor_id: int) -> List[Dict[str, Any]]:
    """
    Zwraca najnowsze wiadomości w kolejności naturalnej (najstarsze pierwsze).
    Offset jest liczony od końca rozmowy, aby przewijanie do góry mogło
    doładować starszą historię.
    """
    conn = _get_conn()
    cur = conn.cursor()
    cur.execute("""
        SELECT wc.id, wc.konwersacja_id, wc.pracownik_id, wc.tresc, wc.data_wysylki,
               p.imie AS imie, p.nazwisko AS nazwisko
        FROM wiadomosci_chat wc
        LEFT JOIN pracownicy p ON wc.pracownik_id = p.id
        WHERE wc.konwersacja_id = %s AND EXISTS (
            SELECT 1 FROM uczestnicy_chat u JOIN pracownicy actor ON actor.id=u.pracownik_id
            WHERE u.konwersacja_id=wc.konwersacja_id AND u.pracownik_id=%s
              AND COALESCE(actor.aktywny,1)=1)
        ORDER BY wc.data_wysylki DESC, wc.id DESC
        LIMIT %s OFFSET %s
    """, (konwersacja_id, actor_id, limit, offset))
    rows = cur.fetchall()
    conn.close()
    return [{k: row[k] for k in row.keys()} for row in reversed(rows)]


@office_endpoint('app.chat.chat_model.read_chat_page')
def read_chat_page(konwersacja_id, *, actor_id, before=None, after_id=None, limit=100):
    """Read one page and its attachment metadata from the same authorized snapshot."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('Nieprawidłowy rozmiar strony rozmowy.')
    if before is not None and after_id is not None:
        raise ValueError('Wybierz jeden kierunek odczytu rozmowy.')
    predicate = ''
    order = 'wc.data_wysylki DESC, wc.id DESC'
    params = [after_id, konwersacja_id, actor_id, konwersacja_id, konwersacja_id]
    if after_id is not None:
        predicate = 'AND wc.id > %s'
        order = 'wc.id'
        params.append(after_id)
    elif before is not None:
        timestamp, message_id = before
        if timestamp is None:
            predicate = 'AND (wc.data_wysylki IS NOT NULL OR wc.id < %s)'
            params.append(message_id)
        else:
            predicate = 'AND (wc.data_wysylki, wc.id) < (%s, %s)'
            params.extend(before)
    params.append(limit + 1)

    with _get_conn() as conn:
        rows = conn.execute(f"""
            WITH access AS (
                SELECT k.typ, k.pracownik_creator_id,
                       %s::integer AS checkpoint
                FROM konwersacje k
                JOIN uczestnicy_chat u ON u.konwersacja_id=k.id
                JOIN pracownicy actor ON actor.id=u.pracownik_id AND COALESCE(actor.aktywny,1)=1
                WHERE k.id=%s AND u.pracownik_id=%s
            )
            SELECT access.typ, access.pracownik_creator_id,
                   (access.checkpoint IS NOT NULL AND access.checkpoint > 0 AND NOT EXISTS (
                       SELECT 1 FROM wiadomosci_chat saved
                       WHERE saved.id=access.checkpoint AND saved.konwersacja_id=%s)) AS reset_history,
                   wc.id, wc.konwersacja_id, wc.pracownik_id, wc.tresc, wc.data_wysylki,
                   p.imie, p.nazwisko, files.attachments
            FROM access
            LEFT JOIN LATERAL (
                SELECT wc.id, wc.konwersacja_id, wc.pracownik_id, wc.tresc, wc.data_wysylki
                FROM wiadomosci_chat wc WHERE wc.konwersacja_id=%s {predicate}
                ORDER BY {order} LIMIT %s
            ) wc ON TRUE
            LEFT JOIN pracownicy p ON p.id=wc.pracownik_id
            LEFT JOIN LATERAL (
                SELECT jsonb_agg(jsonb_build_object('id', a.id, 'wiadomosc_id', a.wiadomosc_id,
                    'nazwa', a.nazwa, 'rozmiar', a.rozmiar) ORDER BY a.id) AS attachments
                FROM zalaczniki_chat a WHERE a.wiadomosc_id=wc.id
            ) files ON TRUE
            ORDER BY {order}
        """, params).fetchall()
    if not rows:
        return {'authorized': False}
    from app.security.authorization import is_administrator

    can_manage = (before is None and after_id is None and rows[0]['typ'] != 'prywatna'
                  and (rows[0]['pracownik_creator_id'] == actor_id or is_administrator(actor_id)))
    fields = ('id', 'konwersacja_id', 'pracownik_id', 'tresc', 'data_wysylki', 'imie', 'nazwisko')
    page = [row for row in rows[:limit] if row['id'] is not None]
    return {'authorized': True, 'can_manage': can_manage, 'reset': rows[0]['reset_history'],
            'more': len(rows) > limit,
            'messages': [{key: row[key] for key in fields} for row in (reversed(page) if after_id is None else page)],
            'attachments': {row['id']: row['attachments'] for row in page if row['attachments']}}


def _lock_authorized_conversation(conn, conversation_id: int, actor_id: int) -> None:
    # IDs must be allocated only after this lock: unread watermarks rely on
    # increasing IDs being committed in the same order within a conversation.
    if not conn.execute("SELECT id FROM konwersacje WHERE id=%s FOR UPDATE", (conversation_id,)).fetchone():
        raise PermissionError("Nie masz dostępu do tego kanału.")
    if not conn.execute("""SELECT 1 FROM uczestnicy_chat u
        JOIN pracownicy p ON p.id=u.pracownik_id
        WHERE u.konwersacja_id=%s AND u.pracownik_id=%s AND COALESCE(p.aktywny,1)=1""",
        (conversation_id, actor_id)).fetchone():
        raise PermissionError("Nie masz dostępu do tego kanału.")


@office_endpoint('app.chat.chat_model.add_message')
def add_message(konwersacja_id: int, pracownik_id: int, tresc: str) -> int:
    return add_message_with_attachments(konwersacja_id, pracownik_id, tresc, [])


MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024


@office_endpoint('app.chat.chat_model.add_message_with_attachments')
def add_message_with_attachments(konwersacja_id: int, pracownik_id: int, tresc: str,
                                 files: List[Dict[str, Any]]) -> int:
    """Dodaje wiadomość razem z załącznikami ({'nazwa': str, 'dane': bytes})."""
    for f in files:
        if len(f["dane"]) > MAX_ATTACHMENT_BYTES:
            raise ValueError(
                f"Plik „{f['nazwa']}” jest większy niż {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB.")
    with _get_conn() as conn:
        _lock_authorized_conversation(conn, konwersacja_id, pracownik_id)
        message_id = conn.execute("""
            INSERT INTO wiadomosci_chat (konwersacja_id, pracownik_id, tresc, data_wysylki)
            VALUES (%s, %s, %s, to_char(clock_timestamp(), 'YYYY-MM-DD HH24:MI:SS')) RETURNING id
        """, (konwersacja_id, pracownik_id, tresc)).fetchone()[0]
        for f in files:
            conn.execute(
                "INSERT INTO zalaczniki_chat (wiadomosc_id, nazwa, rozmiar, dane) VALUES (%s, %s, %s, %s)",
                (message_id, f["nazwa"], len(f["dane"]), f["dane"]),
            )
        conn.execute(
            "UPDATE konwersacje SET ostatnia_aktualizacja = to_char(clock_timestamp(), 'YYYY-MM-DD HH24:MI:SS') WHERE id = %s",
            (konwersacja_id,),
        )
    return message_id


@office_endpoint('app.chat.chat_model.get_attachments')
def get_attachments(message_ids: List[int], *, actor_id: int) -> Dict[int, List[Dict[str, Any]]]:
    """Metadane załączników (bez zawartości) pogrupowane po id wiadomości."""
    if not message_ids:
        return {}
    conn = _get_conn()
    cur = conn.cursor()
    cur.execute(
        "SELECT id, wiadomosc_id, nazwa, rozmiar FROM zalaczniki_chat "
        "WHERE wiadomosc_id = ANY(%s) AND EXISTS (SELECT 1 FROM wiadomosci_chat w "
        "JOIN uczestnicy_chat u ON u.konwersacja_id=w.konwersacja_id "
        "JOIN pracownicy p ON p.id=u.pracownik_id "
        "WHERE w.id=zalaczniki_chat.wiadomosc_id AND u.pracownik_id=%s AND COALESCE(p.aktywny,1)=1) ORDER BY id",
        (list(message_ids), actor_id))
    rows = cur.fetchall()
    conn.close()
    result: Dict[int, List[Dict[str, Any]]] = {}
    for r in rows:
        result.setdefault(r["wiadomosc_id"], []).append({k: r[k] for k in r.keys()})
    return result


@office_endpoint('app.chat.chat_model.get_attachment_data')
def get_attachment_data(attachment_id: int, pracownik_id: int) -> Optional[Dict[str, Any]]:
    """Zwraca załącznik tylko uczestnikowi konwersacji."""
    conn = _get_conn()
    cur = conn.cursor()
    cur.execute(
        "SELECT z.nazwa, z.dane, w.konwersacja_id FROM zalaczniki_chat z "
        "JOIN wiadomosci_chat w ON w.id = z.wiadomosc_id WHERE z.id = %s", (attachment_id,))
    row = cur.fetchone()
    conn.close()
    if not row:
        return None
    if not is_participant(row["konwersacja_id"], pracownik_id):
        raise PermissionError("Nie masz dostępu do tego kanału.")
    return {"nazwa": row["nazwa"], "dane": bytes(row["dane"])}


@office_endpoint('app.chat.chat_model.edit_message')
def edit_message(message_id: int, new_text: str) -> None:
    conn = _get_conn()
    cur = conn.cursor()
    cur.execute("""
        UPDATE wiadomosci_chat
        SET tresc = %s
        WHERE id = %s
    """, (new_text, message_id))
    conn.commit()
    conn.close()


@office_endpoint('app.chat.chat_model.get_new_messages')
def get_new_messages(konwersacja_id: int, last_timestamp: str, *, actor_id: int) -> List[Dict[str, Any]]:
    """
    Pobiera wiadomości nowsze niż last_timestamp (format zgodny z zapisem w DB).
    Zwraca listę posortowaną rosnąco.
    """
    conn = _get_conn()
    cur = conn.cursor()
    cur.execute("""
        SELECT wc.id, wc.konwersacja_id, wc.pracownik_id, wc.tresc, wc.data_wysylki,
               p.imie AS imie, p.nazwisko AS nazwisko
        FROM wiadomosci_chat wc
        LEFT JOIN pracownicy p ON wc.pracownik_id = p.id
        WHERE wc.konwersacja_id = %s
          AND wc.data_wysylki > %s
          AND EXISTS (SELECT 1 FROM uczestnicy_chat u JOIN pracownicy p ON p.id=u.pracownik_id
              WHERE u.konwersacja_id=wc.konwersacja_id AND u.pracownik_id=%s AND COALESCE(p.aktywny,1)=1)
        ORDER BY wc.data_wysylki ASC, wc.id ASC
    """, (konwersacja_id, last_timestamp, actor_id))
    rows = cur.fetchall()
    conn.close()
    return [{k: row[k] for k in row.keys()} for row in rows]


@office_endpoint('app.chat.chat_model.get_latest_message_ids')
def get_latest_message_ids(konwersacja_ids: List[int], *, actor_id: int) -> Dict[int, Dict[str, Any]]:
    """Zwraca {konwersacja_id: {"id": najnowsze id, "pracownik_id": autor}}."""
    ids = [int(i) for i in konwersacja_ids if i is not None]
    if not ids:
        return {}
    conn = _get_conn()
    cur = conn.cursor()
    cur.execute("""
        SELECT DISTINCT ON (konwersacja_id) konwersacja_id, id, pracownik_id
        FROM wiadomosci_chat
        WHERE konwersacja_id = ANY(%s) AND EXISTS (SELECT 1 FROM uczestnicy_chat u
            JOIN pracownicy p ON p.id=u.pracownik_id
            WHERE u.konwersacja_id=wiadomosci_chat.konwersacja_id AND u.pracownik_id=%s AND COALESCE(p.aktywny,1)=1)
        ORDER BY konwersacja_id, id DESC
    """, (ids, actor_id))
    rows = cur.fetchall()
    conn.close()
    return {r["konwersacja_id"]: {"id": r["id"], "pracownik_id": r["pracownik_id"]} for r in rows}


@office_endpoint('app.chat.chat_model.count_messages_after')
def count_messages_after(konwersacja_id: int, after_id: int, exclude_pracownik_id: Optional[int] = None, *, actor_id: int) -> int:
    conn = _get_conn()
    cur = conn.cursor()
    cur.execute("""
        SELECT COUNT(*) AS n FROM wiadomosci_chat
        WHERE konwersacja_id = %s AND id > %s
          AND (%s::int IS NULL OR pracownik_id IS DISTINCT FROM %s::int)
          AND EXISTS (SELECT 1 FROM uczestnicy_chat u JOIN pracownicy p ON p.id=u.pracownik_id
              WHERE u.konwersacja_id=wiadomosci_chat.konwersacja_id AND u.pracownik_id=%s AND COALESCE(p.aktywny,1)=1)
    """, (konwersacja_id, after_id, exclude_pracownik_id, exclude_pracownik_id, actor_id))
    row = cur.fetchone()
    conn.close()
    return int(row["n"] if row else 0)


@office_endpoint('app.chat.chat_model.get_unread_counts')
def get_unread_counts(pracownik_id: int) -> Dict[int, int]:
    """Initialize legacy watermarks and count unread messages in one round trip."""
    with _get_conn() as conn:
        rows = conn.execute("""
            WITH initialized AS (
                UPDATE uczestnicy_chat u SET ostatnie_przeczytane_id=COALESCE(
                    (SELECT MAX(id) FROM wiadomosci_chat WHERE konwersacja_id=u.konwersacja_id),0)
                WHERE u.pracownik_id=%s AND u.ostatnie_przeczytane_id IS NULL
                RETURNING konwersacja_id,ostatnie_przeczytane_id
            )
            SELECT w.konwersacja_id AS kid,COUNT(*) AS n FROM wiadomosci_chat w
            JOIN uczestnicy_chat u ON u.konwersacja_id=w.konwersacja_id AND u.pracownik_id=%s
            LEFT JOIN initialized i ON i.konwersacja_id=u.konwersacja_id
            WHERE w.id>COALESCE(i.ostatnie_przeczytane_id,u.ostatnie_przeczytane_id,0)
              AND w.pracownik_id IS DISTINCT FROM %s
            GROUP BY w.konwersacja_id
        """, (pracownik_id,pracownik_id,pracownik_id)).fetchall()
    return {row['kid']:int(row['n']) for row in rows}


@office_endpoint('app.chat.chat_model.mark_conversation_read')
def mark_conversation_read(konwersacja_id: int, pracownik_id: int, through_id: Optional[int] = None) -> None:
    """Acknowledge only rendered IDs; delayed writes never regress the watermark."""
    with _get_conn() as conn:
        conn.execute("""
            UPDATE uczestnicy_chat
            SET ostatnie_przeczytane_id = GREATEST(COALESCE(ostatnie_przeczytane_id, 0),
                COALESCE(%s, (SELECT MAX(id) FROM wiadomosci_chat WHERE konwersacja_id=%s), 0))
            WHERE konwersacja_id=%s AND pracownik_id=%s
              AND COALESCE(ostatnie_przeczytane_id, 0) < COALESCE(%s,
                (SELECT MAX(id) FROM wiadomosci_chat WHERE konwersacja_id=%s), 0)
        """, (through_id, konwersacja_id, konwersacja_id, pracownik_id, through_id, konwersacja_id))


@office_endpoint('app.chat.chat_model.create_conversation')
def create_conversation(nazwa: str, pracownik_creator_id: Optional[int] = None,
                        participant_ids: Optional[List[int]] = None) -> int:
    """
    Tworzy nową konwersację i zwraca jej id.
    """
    conn = _get_conn()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO konwersacje (nazwa, pracownik_creator_id)
        VALUES (%s, %s) RETURNING id
    """, (nazwa, pracownik_creator_id))
    _new_id = cur.fetchone()[0]
    last_id = _new_id
    ids = set(int(i) for i in (participant_ids or []))
    if pracownik_creator_id:
        ids.add(int(pracownik_creator_id))
    for pid in ids:
        cur.execute(
            "INSERT INTO uczestnicy_chat (konwersacja_id, pracownik_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (last_id, pid),
        )
    conn.commit()
    conn.close()
    return last_id


@office_endpoint('app.chat.chat_model.get_conversation')
def get_conversation(konwersacja_id: int) -> Optional[Dict[str, Any]]:
    conn = _get_conn()
    row = conn.execute(
        "SELECT id, nazwa, typ, pracownik_creator_id FROM konwersacje WHERE id = %s",
        (konwersacja_id,),
    ).fetchone()
    conn.close()
    return {k: row[k] for k in row.keys()} if row else None


@office_endpoint('app.chat.chat_model.get_participant_ids')
def get_participant_ids(konwersacja_id: int) -> List[int]:
    conn = _get_conn()
    rows = conn.execute(
        "SELECT pracownik_id FROM uczestnicy_chat WHERE konwersacja_id = %s",
        (konwersacja_id,),
    ).fetchall()
    conn.close()
    return [r["pracownik_id"] for r in rows]


@office_endpoint('app.chat.chat_model.is_participant')
def is_participant(konwersacja_id: int, pracownik_id: Optional[int]) -> bool:
    if not pracownik_id:
        return False
    conn = _get_conn()
    row = conn.execute(
        """
        SELECT 1 FROM konwersacje k
        JOIN pracownicy p ON p.id=%s AND COALESCE(p.aktywny,1)=1
        LEFT JOIN uczestnicy_chat uc
               ON uc.konwersacja_id = k.id AND uc.pracownik_id = %s
        WHERE k.id = %s AND (uc.id IS NOT NULL OR k.pracownik_creator_id = %s)
        """,
        (pracownik_id, pracownik_id, konwersacja_id, pracownik_id),
    ).fetchone()
    conn.close()
    return row is not None


@office_endpoint('app.chat.chat_model.can_manage_conversation')
def can_manage_conversation(konwersacja_id: int, pracownik_id: Optional[int]) -> bool:
    """Zarządzać dostępem może właściciel kanału lub administrator."""
    if not pracownik_id:
        return False
    from app.security.authorization import is_administrator
    conv = get_conversation(konwersacja_id)
    if not conv:
        return False
    if conv.get("typ") == "prywatna":
        return False
    return conv["pracownik_creator_id"] == pracownik_id or is_administrator(pracownik_id)


@office_endpoint('app.chat.chat_model.get_active_employees')
def get_active_employees() -> List[Dict[str, Any]]:
    conn = _get_conn()
    rows = conn.execute(
        "SELECT id, imie, nazwisko, email FROM pracownicy "
        "WHERE COALESCE(aktywny, 1) = 1 ORDER BY nazwisko, imie"
    ).fetchall()
    conn.close()
    return [{k: r[k] for k in r.keys()} for r in rows]


@office_endpoint('app.chat.chat_model.update_conversation')
def update_conversation(konwersacja_id: int, nazwa: str, participant_ids: List[int],
                        actor_id: Optional[int] = None) -> None:
    """Zmienia nazwę i listę uczestników. Właściciel kanału zawsze pozostaje uczestnikiem."""
    nazwa = (nazwa or "").strip()
    if not nazwa:
        raise ValueError("Nazwa kanału nie może być pusta.")
    if not can_manage_conversation(konwersacja_id, actor_id):
        raise PermissionError("Brak uprawnień do zarządzania dostępem do kanału.")
    conv = get_conversation(konwersacja_id)
    ids = set(int(i) for i in participant_ids)
    if conv["pracownik_creator_id"]:
        ids.add(int(conv["pracownik_creator_id"]))
    conn = _get_conn()
    cur = conn.cursor()
    cur.execute("UPDATE konwersacje SET nazwa = %s WHERE id = %s", (nazwa, konwersacja_id))
    cur.execute("DELETE FROM uczestnicy_chat WHERE konwersacja_id = %s", (konwersacja_id,))
    for pid in ids:
        cur.execute(
            "INSERT INTO uczestnicy_chat (konwersacja_id, pracownik_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (konwersacja_id, pid),
        )
    conn.commit()
    conn.close()

@office_endpoint('app.chat.chat_model.delete_conversation')
def delete_conversation(konwersacja_id: int, actor_id: Optional[int]) -> str:
    """Kanał usuwa właściciel/administrator (z wiadomościami); rozmowę prywatną może wyczyścić uczestnik.

    Zwraca 'deleted' lub 'cleared'. Rozmowy prywatne są tworzone automatycznie, więc
    usuwamy tylko ich historię.
    """
    conv = get_conversation(konwersacja_id)
    if not conv:
        raise ValueError("Konwersacja już nie istnieje.")
    conn = _get_conn()
    try:
        if conv.get("typ") == "prywatna":
            if not is_participant(konwersacja_id, actor_id):
                raise PermissionError("Brak dostępu do tej rozmowy.")
            conn.execute("DELETE FROM wiadomosci_chat WHERE konwersacja_id = %s", (konwersacja_id,))
            conn.execute(
                "UPDATE uczestnicy_chat SET ostatnie_przeczytane_id = 0 WHERE konwersacja_id = %s",
                (konwersacja_id,),
            )
            result = "cleared"
        else:
            if not can_manage_conversation(konwersacja_id, actor_id):
                raise PermissionError("Tylko właściciel kanału lub administrator może go usunąć.")
            conn.execute("DELETE FROM konwersacje WHERE id = %s", (konwersacja_id,))
            result = "deleted"
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _direct_name(a: int, b: int) -> str:
    lo, hi = sorted((int(a), int(b)))
    return f"dm:{lo}-{hi}"


@office_endpoint('app.chat.chat_model.ensure_direct_conversations')
def ensure_direct_conversations(pracownik_id: int) -> None:
    """Tworzy brakujące rozmowy indywidualne z każdym innym aktywnym pracownikiem."""
    conn = _get_conn()
    cur = conn.cursor()
    existing = {r["nazwa"] for r in cur.execute(
        "SELECT nazwa FROM konwersacje WHERE typ='prywatna'").fetchall()}
    for emp in sorted(get_active_employees(), key=lambda item: _direct_name(pracownik_id, item["id"])):
        other = emp["id"]
        if other == pracownik_id:
            continue
        name = _direct_name(pracownik_id, other)
        if name in existing:
            continue
        cur.execute(
            "INSERT INTO konwersacje (nazwa, typ, pracownik_creator_id) VALUES (%s, 'prywatna', %s) "
            "ON CONFLICT (nazwa) WHERE typ='prywatna' DO NOTHING RETURNING id",
            (name, pracownik_id),
        )
        created = cur.fetchone()
        kid = created[0] if created else cur.execute("SELECT id FROM konwersacje WHERE typ='prywatna' AND nazwa=%s", (name,)).fetchone()[0]
        for pid in (pracownik_id, other):
            cur.execute(
                "INSERT INTO uczestnicy_chat (konwersacja_id, pracownik_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (kid, pid),
            )
    conn.commit()
    conn.close()


@office_endpoint('app.chat.chat_model.get_direct_conversations')
def get_direct_conversations(pracownik_id: int) -> List[Dict[str, Any]]:
    """Rozmowy indywidualne pracownika wraz z danymi rozmówcy."""
    ensure_direct_conversations(pracownik_id)
    conn = _get_conn()
    rows = conn.execute(
        """
        SELECT k.id, k.nazwa, p.id AS partner_id, p.imie, p.nazwisko
        FROM konwersacje k
        JOIN uczestnicy_chat uc ON uc.konwersacja_id = k.id AND uc.pracownik_id = %s
        JOIN uczestnicy_chat uo ON uo.konwersacja_id = k.id AND uo.pracownik_id != %s
        JOIN pracownicy p ON p.id = uo.pracownik_id
        WHERE k.typ = 'prywatna' AND COALESCE(p.aktywny, 1) = 1
        ORDER BY p.nazwisko, p.imie
        """,
        (pracownik_id, pracownik_id),
    ).fetchall()
    conn.close()
    return [
        {"id": r["id"], "partner_id": r["partner_id"],
         "nazwa": f"{r['imie']} {r['nazwisko']}".strip()}
        for r in rows
    ]


@office_endpoint('app.chat.chat_model.get_chat_notification_messages')
def get_chat_notification_messages(pracownik_id: int, after_id: Optional[int]):
    """New incoming messages in accessible conversations, independent of read state.

    The initial call establishes a baseline, so opening the app does not replay
    old history. IDs also distinguish messages sent within the same second.
    """
    from app.security.authorization import allowed_tabs
    if 'Czat' not in allowed_tabs(pracownik_id):
        return None, []
    with _get_conn() as conn:
        if after_id is None:
            return int(conn.execute('SELECT COALESCE(MAX(id), 0) FROM wiadomosci_chat').fetchone()[0]), []
        rows = conn.execute("""
            SELECT w.id, w.konwersacja_id, w.tresc, k.nazwa, k.typ,
                   p.imie, p.nazwisko
            FROM wiadomosci_chat w
            JOIN konwersacje k ON k.id = w.konwersacja_id
            LEFT JOIN pracownicy p ON p.id = w.pracownik_id
            WHERE w.id > %s AND w.pracownik_id IS DISTINCT FROM %s
              AND (k.pracownik_creator_id = %s OR EXISTS (
                SELECT 1 FROM uczestnicy_chat u
                WHERE u.konwersacja_id = k.id AND u.pracownik_id = %s))
            ORDER BY w.id LIMIT 100
        """, (after_id, pracownik_id, pracownik_id, pracownik_id)).fetchall()
        return (int(rows[-1]['id']) if rows else after_id), [dict(row) for row in rows]
