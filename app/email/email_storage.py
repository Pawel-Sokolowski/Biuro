from __future__ import annotations
from app.remote.boundary import endpoint as office_endpoint

import psycopg
from contextlib import contextmanager, nullcontext

from typing import Any, Dict, List, Optional, Tuple

from app.db.dao_conn import get_conn
from app.config import EMAIL_LOCAL_LIMIT
from app.email.email_helpers import folder_role
from app.email.notification_types import MailNotificationSnapshot


_UNSPECIFIED_GENERATION = object()


class MailboxGenerationChanged(RuntimeError):
    """A selected mailbox snapshot no longer describes the stored UID mappings."""


@contextmanager
def mail_read_snapshot():
    """Read ranges and their metadata from one cut without blocking writers."""
    with get_conn() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        yield conn


@office_endpoint('app.email.email_storage.get_mailbox_generation')
def get_mailbox_generation(konto_id: int, folder: str) -> Optional[str]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT uidvalidity FROM foldery_email WHERE konto_id=%s AND server_name=%s",
            (konto_id, folder),
        ).fetchone()
        return row[0] if row else None


def lock_account_revision(conn, konto_id, revision):
    if revision is None:
        return
    if conn.execute("SELECT id FROM konta_email WHERE id=%s AND connection_revision=%s FOR SHARE",
                    (konto_id, revision)).fetchone() is None:
        raise MailboxGenerationChanged("Konfiguracja konta IMAP zmieniła się podczas synchronizacji.")


def _lock_mailbox_generation(conn, konto_id: int, folder_id: int, generation: Optional[str], expected_account_revision=None) -> None:
    """Keep retirement outside a write transaction after validating its snapshot."""
    lock_account_revision(conn, konto_id, expected_account_revision)
    row = conn.execute(
        "SELECT id FROM foldery_email WHERE id=%s AND konto_id=%s "
        "AND uidvalidity IS NOT DISTINCT FROM %s FOR SHARE",
        (folder_id, konto_id, generation),
    ).fetchone()
    if row is None:
        raise MailboxGenerationChanged("Generacja folderu IMAP zmieniła się podczas synchronizacji.")


@office_endpoint('app.email.email_storage.get_account_info')
def get_account_info(konto_id: int) -> Optional[Dict[str, Any]]:
    conn = get_conn()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM konta_email
            WHERE id = %s
            """,
            (konto_id,),
        )

        row = cur.fetchone()

        return dict(row) if row else None

    finally:
        conn.close()

@office_endpoint('app.email.email_storage.get_email_accounts_for_employee')
def get_email_accounts_for_employee(
    pracownik_id: int,
) -> List[Dict[str, Any]]:
    conn = get_conn()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT ke.*
            FROM konta_email ke
            JOIN pracownik_konto_email pke
                ON pke.konto_id = ke.id
            WHERE pke.pracownik_id = %s
              AND COALESCE(ke.aktywne, 1) = 1
              AND COALESCE(ke.systemowe, 0) = 0
            ORDER BY ke.email
            """,
            (pracownik_id,),
        )

        return [
            dict(row)
            for row in cur.fetchall()
        ]

    finally:
        conn.close()

@office_endpoint('app.email.email_storage.get_all_email_accounts')
def get_all_email_accounts() -> List[Dict[str, Any]]:
    from app.db.dao_employees import get_all_email_accounts as _get_all

    return _get_all()


@office_endpoint('app.email.email_storage.get_email_filters_for_company')
def get_email_filters_for_company(firma_id: int) -> List[Dict[str, Any]]:
    conn = get_conn()
    try:
        rows = conn.execute(
            """
            SELECT rf.*, ke.email AS konto_email
            FROM reguly_filtrow rf
            LEFT JOIN konta_email ke ON ke.id = rf.konto_id
            WHERE rf.firma_id = %s
            ORDER BY rf.id
            """,
            (firma_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@office_endpoint('app.email.email_storage.add_email_filter')
def add_email_filter(
    konto_id: int,
    firma_id: Optional[int],
    od: Optional[str],
    do: Optional[str],
    nadawca_zawiera: Optional[str],
    temat_zawiera: Optional[str],
    tresc_zawiera: Optional[str],
    folder_docelowy: str,
    oznacz_jako_przeczytane: int = 0,
    usun: int = 0,
    aktywna: int = 1,
) -> int:
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT pracownik_id FROM konta_email WHERE id = %s", (konto_id,)
        ).fetchone()
        pracownik_id = row[0] if row and row[0] is not None else None
        cur = conn.execute(
            """
            INSERT INTO reguly_filtrow (
                pracownik_id, konto_id, firma_id, od, "do", nadawca_zawiera,
                temat_zawiera, tresc_zawiera, folder_docelowy,
                oznacz_jako_przeczytane, usun, aktywna
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                pracownik_id, konto_id, firma_id, od, do, nadawca_zawiera,
                temat_zawiera, tresc_zawiera, folder_docelowy,
                int(oznacz_jako_przeczytane), int(usun), int(aktywna),
            ),
        )
        new_id = cur.fetchone()[0]
        conn.commit()
        return new_id
    finally:
        conn.close()

def delete_missing_folders(
    konto_id: int,
    valid_names: set[str],
) -> None:
    conn = get_conn()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT server_name
            FROM foldery_email
            WHERE konto_id = %s
            """,
            (konto_id,),
        )

        existing = {row[0] for row in cur.fetchall()}
        missing = existing - valid_names

        if missing:
            cur.execute(
                """
                DELETE FROM foldery_email
                WHERE konto_id = %s
                  AND server_name = ANY(%s)
                """,
                (
                    konto_id,
                    list(missing),
                ),
            )

        conn.commit()

    finally:
        conn.close()

@office_endpoint('app.email.email_storage.delete_email_filter_for_company')
def delete_email_filter_for_company(filter_id: int, firma_id: int) -> None:
    conn = get_conn()
    try:
        conn.execute(
            "DELETE FROM reguly_filtrow WHERE id = %s AND firma_id = %s",
            (filter_id, firma_id),
        )
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.email.email_storage.get_known_sender_addresses')
def get_known_sender_addresses(konto_id: Optional[int] = None) -> List[str]:
    """Unikalne adresy nadawców z wiadomości w skrzynce (opcjonalnie jednego konta)."""
    from email.utils import parseaddr

    conn = get_conn()
    try:
        sql = "SELECT DISTINCT nadawca FROM wiadomosci_email WHERE nadawca IS NOT NULL AND nadawca <> ''"
        params: tuple = ()
        if konto_id is not None:
            sql += " AND konto_id = %s"
            params = (int(konto_id),)
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    addresses = {
        parseaddr(r[0])[1].strip().lower()
        for r in rows
        if "@" in parseaddr(r[0])[1]
    }
    return sorted(addresses)


@office_endpoint('app.email.email_storage.ensure_contact_email_filters')
def ensure_contact_email_filters(firma_id: int, folder_name: str, actor_id: Optional[int] = None) -> None:
    """Link contacts only to existing, uniquely identified client folders."""
    from app.email.company_folders import link_account
    with get_conn() as conn:
        if actor_id is None:
            accounts = conn.execute('SELECT id FROM konta_email WHERE COALESCE(aktywne,1)=1 AND COALESCE(systemowe,0)=0').fetchall()
        else:
            accounts = conn.execute('SELECT k.id FROM konta_email k JOIN pracownik_konto_email p ON p.konto_id=k.id '
                                    'WHERE p.pracownik_id=%s AND COALESCE(k.aktywne,1)=1 AND COALESCE(k.systemowe,0)=0',
                                    (actor_id,)).fetchall()
    for account in accounts:
        link_account(account[0],[firma_id])


def save_folder(
    konto_id: int,
    server_name: str,
    display_name: Optional[str] = None,
    delimiter: Optional[str] = None,
    attributes: Optional[str] = None,
) -> int:
    conn = get_conn()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            INSERT INTO foldery_email
            (
                konto_id,
                server_name,
                display_name,
                delimiter,
                attributes
            )
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT(konto_id, server_name) DO UPDATE SET
                display_name = COALESCE(excluded.display_name, foldery_email.display_name),
                delimiter    = COALESCE(excluded.delimiter, foldery_email.delimiter),
                attributes   = COALESCE(excluded.attributes, foldery_email.attributes)
            """,
            (
                konto_id,
                server_name,
                display_name,
                delimiter,
                attributes,
            ),
        )

        cur.execute(
            """
            SELECT id
            FROM foldery_email
            WHERE konto_id = %s
              AND server_name = %s
            """,
            (
                konto_id,
                server_name,
            ),
        )

        row = cur.fetchone()

        conn.commit()

        return int(row[0])

    finally:
        conn.close()


@office_endpoint('app.email.email_storage.get_folder_id')
def get_folder_id(
    konto_id: int,
    server_name: str,
) -> Optional[int]:
    conn = get_conn()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT id
            FROM foldery_email
            WHERE konto_id = %s
              AND server_name = %s
            """,
            (
                konto_id,
                server_name,
            ),
        )

        row = cur.fetchone()

        return row[0] if row else None

    finally:
        conn.close()


@office_endpoint('app.email.email_storage.get_folders_for_account')
def get_folders_for_account(
    konto_id: int,
    *, connection=None,
) -> List[Dict[str, Any]]:
    conn = get_conn() if connection is None else connection

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM foldery_email
            WHERE konto_id = %s
            ORDER BY display_name,
                     server_name
            """,
            (konto_id,),
        )

        return [dict(r) for r in cur.fetchall()]

    finally:
        if connection is None:
            conn.close()


@office_endpoint('app.email.email_storage.account_has_headers')
def account_has_headers(konto_id: int) -> bool:
    """Czy konto ma już zapisane foldery i nagłówki (np. z gotowej, wypełnionej bazy)."""
    conn = get_conn()
    try:
        has_folders = conn.execute(
            "SELECT 1 FROM foldery_email WHERE konto_id = %s LIMIT 1", (konto_id,)
        ).fetchone()
        if not has_folders:
            return False
        return conn.execute(
            "SELECT 1 FROM wiadomosci_email WHERE konto_id = %s LIMIT 1", (konto_id,)
        ).fetchone() is not None
    finally:
        conn.close()


def save_message_header(
    konto_id: int,
    folder_id: int,
    uid: str,
    message_id: Optional[str],
    sender: str,
    recipient: str,
    subject: str,
    date_value: str,
    is_seen: bool,
    has_attachments: bool,
    refs: Optional[str] = None,
) -> None:
    conn = get_conn()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            INSERT INTO wiadomosci_email
            (
                konto_id,
                folder_id,
                uid,
                message_id,

                nadawca,
                odbiorca,
                temat,
                data,

                przeczytana,
                has_attachments,
                refs
            )
            VALUES
            (
                %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s
            )

            ON CONFLICT(konto_id, folder_id, uid)
            DO UPDATE SET

                message_id      = excluded.message_id,
                nadawca         = excluded.nadawca,
                odbiorca        = excluded.odbiorca,
                temat           = excluded.temat,
                data            = excluded.data,

                przeczytana     = excluded.przeczytana,
                has_attachments = excluded.has_attachments,
                refs            = COALESCE(excluded.refs, wiadomosci_email.refs),

                cached_at       = to_char(now(), 'YYYY-MM-DD HH24:MI:SS')
            """,
            (
                konto_id,
                folder_id,
                uid,
                message_id,

                sender,
                recipient,
                subject,
                date_value,

                1 if is_seen else 0,
                1 if has_attachments else 0,
                refs,
            ),
        )

        conn.commit()

    finally:
        conn.close()


def save_message_headers(
    konto_id: int,
    folder_id: int,
    headers: List[Dict[str, Any]],
    *, expected_generation=_UNSPECIFIED_GENERATION, expected_account_revision=None,
) -> Dict[str, int]:
    """Save a batch and capture its row identities in the same transaction."""
    if not headers and expected_generation is _UNSPECIFIED_GENERATION:
        return {}
    conn = get_conn()
    try:
        if expected_generation is not _UNSPECIFIED_GENERATION:
            _lock_mailbox_generation(conn, konto_id, folder_id, expected_generation, expected_account_revision)
        conn.cursor().executemany(
            """
            INSERT INTO wiadomosci_email
                (konto_id, folder_id, uid, message_id, nadawca, odbiorca,
                 temat, data, przeczytana, has_attachments, refs)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(konto_id, folder_id, uid) DO UPDATE SET
                message_id      = excluded.message_id,
                nadawca         = excluded.nadawca,
                odbiorca        = excluded.odbiorca,
                temat           = excluded.temat,
                data            = excluded.data,
                przeczytana     = excluded.przeczytana,
                has_attachments = excluded.has_attachments,
                refs            = COALESCE(excluded.refs, wiadomosci_email.refs),
                cached_at       = to_char(now(), 'YYYY-MM-DD HH24:MI:SS')
            """,
            [
                (
                    konto_id,
                    folder_id,
                    h["uid"],
                    h.get("message_id"),
                    h.get("sender"),
                    h.get("recipient"),
                    h.get("subject"),
                    h.get("date"),
                    1 if h.get("is_seen") else 0,
                    1 if h.get("has_attachments") else 0,
                    h.get("refs"),
                )
                for h in headers
            ],
        )
        rows = conn.execute(
            "SELECT uid, id FROM wiadomosci_email WHERE konto_id=%s AND folder_id=%s AND uid=ANY(%s)",
            (konto_id, folder_id, [str(header["uid"]) for header in headers]),
        ).fetchall() if headers else []
        conn.commit()
        return {str(row[0]): row[1] for row in rows}
    finally:
        conn.close()


def get_uids_missing_refs(konto_id: int, folder_id: int, limit: int = 400) -> List[str]:
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT uid FROM wiadomosci_email WHERE konto_id = %s AND folder_id = %s "
            "AND refs IS NULL AND usunieta = 0 ORDER BY data DESC LIMIT %s",
            (konto_id, folder_id, limit),
        ).fetchall()
        return [str(r["uid"] if hasattr(r, "keys") else r[0]) for r in rows]
    finally:
        conn.close()


def save_refs(konto_id: int, folder_id: int, updates: List[Tuple[str, str]],
              *, expected_generation=_UNSPECIFIED_GENERATION, expected_account_revision=None) -> None:
    if not updates:
        return
    conn = get_conn()
    try:
        if expected_generation is not _UNSPECIFIED_GENERATION:
            _lock_mailbox_generation(conn, konto_id, folder_id, expected_generation, expected_account_revision)
        conn.cursor().executemany(
            "UPDATE wiadomosci_email SET refs = %s WHERE konto_id = %s AND folder_id = %s AND uid = %s",
            [(refs, konto_id, folder_id, uid) for uid, refs in updates],
        )
        conn.commit()
    finally:
        conn.close()


def record_mailbox_generation(konto_id: int, folder: str, generation: str,
                               *, expected_generation=_UNSPECIFIED_GENERATION, expected_account_revision=None) -> bool:
    """Retire old UID mappings atomically; retain bodies and assignment history.

    A missing checkpoint cannot establish the generation of legacy cached UIDs.
    Those mappings are retired on first adoption too. Message-ID can still link
    assignments to the same real message after its headers are downloaded again.
    """
    if not str(generation).isdigit():
        raise ValueError("Nieprawidłowe UIDVALIDITY.")
    with get_conn() as conn:
        lock_account_revision(conn, konto_id, expected_account_revision)
        row = conn.execute(
            "SELECT id, uidvalidity FROM foldery_email WHERE konto_id=%s AND server_name=%s FOR UPDATE",
            (konto_id, folder),
        ).fetchone()
        if row is None or row[1] == str(generation):
            return False
        if expected_generation is not _UNSPECIFIED_GENERATION and row[1] != expected_generation:
            raise MailboxGenerationChanged("Inna synchronizacja zmieniła generację folderu IMAP.")
        retired = conn.execute(
            "UPDATE wiadomosci_email SET uid='retired:' || id::text || ':' || uid, usunieta=1 "
            "WHERE konto_id=%s AND folder_id=%s AND uid NOT LIKE 'retired:%%'",
            (konto_id, row[0]),
        ).rowcount
        conn.execute("UPDATE foldery_email SET uidvalidity=%s WHERE id=%s", (str(generation), row[0]))
        return bool(retired)


def has_known_uids(konto_id: int, folder_id: int) -> bool:
    with get_conn() as conn:
        return conn.execute("""
            SELECT EXISTS (SELECT 1 FROM wiadomosci_email
                WHERE konto_id=%s AND folder_id=%s AND uid NOT LIKE 'retired:%%')
        """, (konto_id, folder_id)).fetchone()[0]


def get_known_uids(konto_id: int, folder_id: int, *, candidates=None) -> set[str]:
    scope = ""
    params = (konto_id, folder_id)
    if candidates is not None:
        candidates = list(candidates)
        if not candidates:
            return set()
        scope = "AND uid = ANY(%s)"
        params += (candidates,)
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT uid FROM wiadomosci_email "
            f"WHERE konto_id = %s AND folder_id = %s AND uid NOT LIKE 'retired:%%' {scope}",
            params,
        ).fetchall()
        return {str(r[0]) for r in rows}
    finally:
        conn.close()


def get_recent_cached_uids(konto_id: int, folder_id: int, limit: int) -> list[str]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT uid FROM wiadomosci_email
               WHERE konto_id = %s AND folder_id = %s AND usunieta = 0
               ORDER BY COALESCE(data, '') DESC, id DESC LIMIT %s""",
            (konto_id, folder_id, limit),
        ).fetchall()
    return [row[0] for row in rows]


@office_endpoint('app.email.email_storage.get_cached_messages')
def get_cached_messages(
    konto_id: int,
    folder_id: int,
) -> List[Dict[str, Any]]:
    conn = get_conn()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM wiadomosci_email
            WHERE konto_id = %s
              AND folder_id = %s
              AND usunieta = 0
            ORDER BY data DESC
            """,
            (
                konto_id,
                folder_id,
            ),
        )

        return [dict(r) for r in cur.fetchall()]

    finally:
        conn.close()


@office_endpoint('app.email.email_storage.get_unread_counts')
def get_unread_counts(konto_id: int) -> Dict[int, int]:

    conn = get_conn()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT
                folder_id,
                COUNT(*)
            FROM wiadomosci_email
            WHERE konto_id = %s
              AND COALESCE(usunieta, 0) = 0
              AND COALESCE(przeczytana, 0) = 0
            GROUP BY folder_id
            """,
            (konto_id,),
        )

        rows = cur.fetchall()

        return {
            int(row["folder_id"]): int(row["count"])
            for row in rows
        }

    finally:
        conn.close()

def filter_visible_unread_counts(
    folders: List[Dict[str, Any]],
    unread: Dict[int, int],
    hidden_paths: set[str] | None = None,
) -> Dict[int, int]:
    """Zwraca nieodczytane tylko z widocznych folderów skrzynki.

    Ukrycie folderu nadrzędnego wyłącza również wszystkie jego podfoldery.
    Odpowiednik reguł widoczności w drzewie folderów, także dla separatora '/'.
    Licznik nie zależy od przycisku „Pokaż ukryte foldery”.
    """
    hidden_paths = hidden_paths or set()
    visible: Dict[int, int] = {}
    for folder in folders:
        folder_id = folder.get("id")
        if folder_id is None or folder_id not in unread:
            continue
        path = str(folder.get("server_name") or "")
        delimiter = folder.get("delimiter") or "."
        if any(
            path == hidden or path.startswith(hidden + delimiter)
            for hidden in hidden_paths
        ):
            continue
        visible[int(folder_id)] = int(unread[folder_id])
    return visible


@office_endpoint('app.email.email_storage.get_visible_unread_counts')
def get_visible_unread_counts(konto_id: int, hidden_paths: set[str] | None = None) -> Dict[int, int]:
    """Licznik widocznych folderów danego konta email."""
    return filter_visible_unread_counts(
        get_folders_for_account(konto_id),
        get_unread_counts(konto_id),
        hidden_paths,
    )


_NO_TOAST_ROLES = {"sent", "drafts", "trash", "junk", "archive"}


@office_endpoint('app.email.email_storage.get_new_unread_messages')
def get_new_unread_messages(
    konto_id: int,
    after_id: Optional[int],
    hidden_paths: set[str] | None = None,
    limit: int = 20,
) -> Tuple[int, List[Dict[str, Any]]]:
    """Zwraca kursor i partię nowych nieprzeczytanych wiadomości o id > after_id.

    Przy after_id=None zwraca tylko największe id (punkt odniesienia, bez powiadomień).
    Pomija foldery ukryte oraz wysłane, robocze, kosz i spam.
    """
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM wiadomosci_email WHERE konto_id = %s", (konto_id,))
        max_id = int(cur.fetchone()["max_id"])
        if after_id is None or max_id <= after_id:
            return max_id, []
        cur.execute(
            """
            SELECT w.id, w.message_id, w.nadawca, w.temat, f.server_name, f.attributes, f.delimiter
            FROM wiadomosci_email w
            JOIN foldery_email f ON f.id = w.folder_id
            WHERE w.konto_id = %s AND w.id > %s
              AND COALESCE(w.usunieta, 0) = 0 AND COALESCE(w.przeczytana, 0) = 0
            ORDER BY w.id
            """,
            (konto_id, after_id),
        )
        hidden_paths = hidden_paths or set()
        found: List[Dict[str, Any]] = []
        for row in cur.fetchall():
            path = str(row["server_name"] or "")
            delimiter = row["delimiter"] or "."
            if any(path == h or path.startswith(h + delimiter) for h in hidden_paths):
                continue
            if folder_role(path, row["attributes"], row["delimiter"]) in _NO_TOAST_ROLES:
                continue
            found.append({"id": int(row["id"]), "message_id": row["message_id"], "nadawca": row["nadawca"], "temat": row["temat"]})
        if limit > 0 and len(found) > limit:
            return found[limit - 1]["id"], found[:limit]
        return max_id, found
    finally:
        conn.close()


@office_endpoint('app.email.email_storage.find_special_folder')
def find_special_folder(konto_id: int, role: str) -> Optional[str]:
    """Zwraca surową nazwę serwerową folderu o danej roli (archive/junk/trash/sent/drafts)."""
    for folder in get_folders_for_account(konto_id):
        if "\\noselect" in (folder.get("attributes") or "").lower():
            continue
        if folder_role(
            folder["server_name"], folder.get("attributes"), folder.get("delimiter")
        ) == role:
            return folder["server_name"]
    return None


@office_endpoint('app.email.email_storage.get_message_by_uid')
def get_message_by_uid(
    konto_id: int,
    uid: str,
    folder_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    conn = get_conn()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM wiadomosci_email
            WHERE konto_id = %s
              AND uid = %s
              AND (%s::integer IS NULL OR folder_id = %s)
            LIMIT 2
            """,
            (
                konto_id,
                uid,
                folder_id,
                folder_id,
            ),
        )

        rows = cur.fetchall()
        return dict(rows[0]) if len(rows) == 1 else None

    finally:
        conn.close()

def save_raw_message(
    message_row_id: int,
    raw_eml: bytes,
) -> None:

    with get_conn() as conn:
        _write_raw_message(conn, message_row_id, raw_eml)


def _write_raw_message(conn, message_row_id: int, raw_eml: bytes) -> None:
    conn.execute(
        """INSERT INTO email_raw_messages (wiadomosc_id, raw_eml, size_bytes)
           VALUES (%s, %s, %s)
           ON CONFLICT (wiadomosc_id) DO UPDATE SET
               raw_eml = EXCLUDED.raw_eml,
               size_bytes = EXCLUDED.size_bytes,
               downloaded_at = to_char(now(), 'YYYY-MM-DD HH24:MI:SS')""",
        (message_row_id, raw_eml, len(raw_eml)),
    )


def save_current_raw_message(konto_id: int, folder_id: int, uid: str,
                             message_row_id: int, generation: Optional[str], raw_eml: bytes, *, expected_account_revision=None) -> bool:
    """Save only to the mapping selected for FETCH, serialized with retirement.

    A check followed by a separate write is insufficient: another sync may retire
    the UID in between. Lock the folder first, in the same order as retirement,
    then the message, and hold both locks until the body has been committed.
    """
    with get_conn() as conn:
        try:
            _lock_mailbox_generation(conn, konto_id, folder_id, generation, expected_account_revision)
        except MailboxGenerationChanged:
            return False
        row = conn.execute(
            "SELECT id FROM wiadomosci_email WHERE id=%s AND konto_id=%s "
            "AND folder_id=%s AND uid=%s AND COALESCE(usunieta,0)=0 FOR UPDATE",
            (message_row_id, konto_id, folder_id, str(uid)),
        ).fetchone()
        if row is None:
            return False
        _write_raw_message(conn, message_row_id, raw_eml)
        return True


def get_message_cache_states(konto_id: int, folder_id: int, uids: List[str]):
    """Inspect cached bodies in one query without transferring attachment blobs."""
    if not uids:
        return {}
    conn = get_conn()
    try:
        rows = conn.execute("""SELECT we.uid, we.id, COALESCE(raw.size_bytes,0) > 0 AS cached
                               FROM wiadomosci_email we
                               LEFT JOIN email_raw_messages raw ON raw.wiadomosc_id=we.id
                               WHERE we.konto_id=%s AND we.folder_id=%s AND we.uid=ANY(%s)
                                 AND COALESCE(we.usunieta,0)=0""",
                            (konto_id,folder_id,[str(uid) for uid in uids])).fetchall()
        return {str(row[0]):(int(row[1]),bool(row[2])) for row in rows}
    finally:
        conn.close()


@office_endpoint('app.email.email_storage.load_raw_message')
def load_raw_message(
    message_row_id: int,
) -> Optional[bytes]:

    conn = get_conn()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT raw_eml
            FROM email_raw_messages
            WHERE wiadomosc_id = %s
            """,
            (message_row_id,),
        )

        row = cur.fetchone()

        if not row:
            return None

        return row[0]

    finally:
        conn.close()

@office_endpoint('app.email.email_storage.get_message_row_id')
def get_message_row_id(
    konto_id: int,
    folder_id: int,
    uid: str,
) -> Optional[int]:

    conn = get_conn()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT id
            FROM wiadomosci_email
            WHERE konto_id = %s
              AND folder_id = %s
              AND uid = %s
            LIMIT 1
            """,
            (
                konto_id,
                folder_id,
                uid,
            ),
        )

        row = cur.fetchone()

        return int(row[0]) if row else None

    finally:
        conn.close()

def _unique_message_id(conn, konto_id, uid):
    rows = conn.execute(
        "SELECT id FROM wiadomosci_email WHERE konto_id = %s AND uid = %s LIMIT 2",
        (konto_id, uid),
    ).fetchall()
    if len(rows) > 1:
        raise ValueError("Ten identyfikator wiadomości występuje w kilku folderach. Wybierz folder.")
    return rows[0][0] if rows else None


@office_endpoint('app.email.email_storage.update_message_read_flag')
def update_message_read_flag(
    konto_id: int,
    uid: str,
    read: bool,
    folder_id: Optional[int] = None,
    *, expected_row_id=None,
) -> bool:
    conn = get_conn()

    try:
        if folder_id is None and expected_row_id is None:
            expected_row_id = _unique_message_id(conn, konto_id, uid)
            if expected_row_id is None:
                return False
        cursor = conn.execute(
            """
            UPDATE wiadomosci_email
            SET przeczytana = %s
            WHERE konto_id = %s
              AND uid = %s
              AND (%s::integer IS NULL OR folder_id = %s)
              AND (%s::integer IS NULL OR id = %s)
            """,
            (
                1 if read else 0,
                konto_id,
                uid,
                folder_id,
                folder_id,
                expected_row_id,
                expected_row_id,
            ),
        )

        conn.commit()
        return cursor.rowcount > 0

    finally:
        conn.close()

@office_endpoint('app.email.email_storage.mark_deleted')
def mark_deleted(
    konto_id: int,
    uid: str,
    folder_id: Optional[int] = None,
    *, expected_row_id=None,
) -> None:
    conn = get_conn()

    try:
        if folder_id is None and expected_row_id is None:
            expected_row_id = _unique_message_id(conn, konto_id, uid)
            if expected_row_id is None:
                return
        conn.execute(
            """
            UPDATE wiadomosci_email
            SET usunieta = 1
            WHERE konto_id = %s
              AND uid = %s
              AND (%s::integer IS NULL OR folder_id = %s)
              AND (%s::integer IS NULL OR id = %s)
            """,
            (
                konto_id,
                uid,
                folder_id,
                folder_id,
                expected_row_id,
                expected_row_id,
            ),
        )

        conn.commit()

    finally:
        conn.close()


def mark_deleted_many(konto_id, folder_id, uids, *, expected_rows=None):
    """Apply a successful IMAP move to the source folder in one transaction."""
    if folder_id is None or not uids:
        return
    with get_conn() as conn:
        if expected_rows is None:
            conn.execute(
                "UPDATE wiadomosci_email SET usunieta = 1 WHERE konto_id = %s AND folder_id = %s AND uid = ANY(%s)",
                (konto_id, folder_id, uids),
            )
        else:
            conn.execute(
                """
                UPDATE wiadomosci_email AS w
                SET usunieta = 1
                FROM unnest(%s::text[], %s::integer[]) AS selected(uid, id)
                WHERE w.konto_id = %s AND w.folder_id = %s
                  AND w.uid = selected.uid AND w.id = selected.id
                """,
                (uids, [expected_rows.get(uid) for uid in uids], konto_id, folder_id),
            )


def move_local_message(
    konto_id: int,
    uid: str,
    target_folder_id: int,
) -> None:
    conn = get_conn()

    try:
        row_id = _unique_message_id(conn, konto_id, uid)
        if row_id is None:
            return
        conn.execute(
            """
            UPDATE wiadomosci_email
            SET folder_id = %s
            WHERE id = %s
            """,
            (target_folder_id, row_id),
        )

        conn.commit()

    finally:
        conn.close()


@office_endpoint('app.email.email_storage.search_messages')
def search_messages(
    konto_id: int,
    phrase: str,
) -> List[Dict[str, Any]]:
    conn = get_conn()

    try:
        cur = conn.cursor()

        q = f"%{phrase.lower()}%"

        cur.execute(
            """
            SELECT
                we.*,
                fe.server_name,
                fe.display_name

            FROM wiadomosci_email we

            LEFT JOIN foldery_email fe
                ON fe.id = we.folder_id

            WHERE we.konto_id = %s

              AND
              (
                    lower(coalesce(we.temat,'')) ILIKE %s
                 OR lower(coalesce(we.nadawca,'')) ILIKE %s
                 OR lower(coalesce(we.odbiorca,'')) ILIKE %s
              )

            ORDER BY we.data DESC
            """,
            (
                konto_id,
                q,
                q,
                q,
            ),
        )

        return [dict(r) for r in cur.fetchall()]

    finally:
        conn.close()


def prune_email_storage(
    konto_id: Optional[int] = None,
    limit: int = EMAIL_LOCAL_LIMIT,
) -> int:
    if limit <= 0:
        return 0

    conn = get_conn()

    try:
        cur = conn.cursor()

        if konto_id is None:
            cur.execute(
                """
                SELECT *
                FROM wiadomosci_email
                ORDER BY folder_id,
                         data DESC,
                         id DESC
                """
            )
        else:
            cur.execute(
                """
                SELECT *
                FROM wiadomosci_email
                WHERE konto_id = %s
                ORDER BY folder_id,
                         data DESC,
                         id DESC
                """,
                (konto_id,),
            )

        rows = cur.fetchall()

        counters = {}
        to_delete = []

        for row in rows:
            key = (
                row["konto_id"],
                row["folder_id"],
            )

            counters.setdefault(key, 0)

            counters[key] += 1

            if counters[key] > limit:
                to_delete.append(
                    (row["id"],)
                )

        if to_delete:
            cur.executemany(
                """
                DELETE FROM wiadomosci_email
                WHERE id = %s
                """,
                to_delete,
            )

            conn.commit()

        return len(to_delete)

    finally:
        conn.close()

@office_endpoint('app.email.email_storage.get_cached_messages_by_folder_name')
def get_cached_messages_by_folder_name(
    konto_id: int,
    server_name: str,
) -> List[Dict[str, Any]]:

    conn = get_conn()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT we.*
            FROM wiadomosci_email we
            JOIN foldery_email fe
                ON fe.id = we.folder_id
            WHERE we.konto_id = %s
              AND fe.server_name = %s
              AND we.usunieta = 0
            ORDER BY we.data DESC
            """,
            (
                konto_id,
                server_name,
            ),
        )

        rows = cur.fetchall()

        return [
            dict(r)
            for r in rows
        ]

    finally:
        conn.close()

_SAME_MESSAGE = (
    "(w2.id = we.id OR (we.message_id IS NOT NULL AND we.message_id <> '' "
    "AND w2.message_id = we.message_id))"
)
_COMPLETED_MESSAGE = (
    "(COALESCE(we.email_done, 0) = 1 OR (we.message_id <> '' AND EXISTS ("
    "SELECT 1 FROM wiadomosci_email w2 WHERE w2.konto_id = we.konto_id "
    "AND w2.message_id = we.message_id AND w2.message_id <> '' "
    "AND COALESCE(w2.email_done, 0) = 1)))"
)


def apply_server_flags(
    konto_id: int, folder_id: int, all_uids: set, unseen_uids: set,
    *, expected_generation=_UNSPECIFIED_GENERATION, expected_account_revision=None,
) -> int:
    """Reconcile cached read flags at every age without changing deletion state."""
    with get_conn() as conn:
        if expected_generation is not _UNSPECIFIED_GENERATION:
            _lock_mailbox_generation(conn, konto_id, folder_id, expected_generation, expected_account_revision)
        result = conn.execute(
            "UPDATE wiadomosci_email SET przeczytana = CASE WHEN uid = ANY(%s) THEN 0 ELSE 1 END "
            "WHERE konto_id = %s AND folder_id = %s AND usunieta = 0 AND uid = ANY(%s) "
            "AND COALESCE(przeczytana, 0) <> CASE WHEN uid = ANY(%s) THEN 0 ELSE 1 END",
            (list(unseen_uids), konto_id, folder_id, list(all_uids), list(unseen_uids)),
        )
        return result.rowcount


def apply_server_state(
    konto_id: int,
    folder_id: int,
    all_uids: set,
    unseen_uids: Optional[set],
    deleted_cutoff: str,
    *, expected_generation=_UNSPECIFIED_GENERATION, expected_account_revision=None,
) -> None:
    """Przenosi stan serwera do bazy: flagi przeczytania oraz wiadomo?ci usuni?te/przeniesione poza programem."""
    conn = get_conn()
    try:
        if expected_generation is not _UNSPECIFIED_GENERATION:
            _lock_mailbox_generation(conn, konto_id, folder_id, expected_generation, expected_account_revision)
        base = "konto_id = %s AND folder_id = %s"
        if unseen_uids is not None:
            conn.execute(
                f"UPDATE wiadomosci_email SET przeczytana = 0 WHERE {base} "
                "AND uid = ANY(%s) AND COALESCE(przeczytana, 0) <> 0",
                (konto_id, folder_id, list(unseen_uids)),
            )
            conn.execute(
                f"UPDATE wiadomosci_email SET przeczytana = 1 WHERE {base} "
                "AND uid = ANY(%s) AND COALESCE(przeczytana, 0) <> 1",
                (konto_id, folder_id, list(all_uids - unseen_uids)),
            )
        conn.execute(
            f"UPDATE wiadomosci_email SET usunieta = 1 WHERE {base} "
            "AND usunieta = 0 AND data >= %s AND NOT (uid = ANY(%s))",
            (konto_id, folder_id, deleted_cutoff, list(all_uids)),
        )
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.email.email_storage.get_assignment_map')
def get_assignment_map(row_ids: List[int], *, connection=None) -> Dict[int, List[int]]:
    """{id wiadomo?ci: [id pracownik?w]}; przypisanie pod??a za wiadomo?ci? po Message-ID (np. po przeniesieniu)."""
    if not row_ids:
        return {}
    conn = get_conn() if connection is None else connection
    try:
        rows = conn.execute(
            f"""
            SELECT DISTINCT we.id, a.employee_id
            FROM wiadomosci_email we
            JOIN wiadomosci_email w2 ON w2.konto_id = we.konto_id AND {_SAME_MESSAGE}
            JOIN email_message_assignments a ON a.message_id = w2.id
            WHERE we.id = ANY(%s) AND a.employee_id IS NOT NULL
            ORDER BY a.employee_id
            """,
            (list(row_ids),),
        ).fetchall()
        result: Dict[int, List[int]] = {}
        for rid, emp in rows:
            result.setdefault(int(rid), []).append(int(emp))
        return result
    finally:
        if connection is None:
            conn.close()


@office_endpoint('app.email.email_storage.set_employee_assignment')
def set_employee_assignment(row_ids: List[int], employee_id: int, assigned: bool) -> None:
    if not row_ids:
        return
    conn = get_conn()
    try:
        if assigned:
            conn.execute(
                f"""
                INSERT INTO email_message_assignments (message_id, employee_id)
                SELECT we.id, %s FROM wiadomosci_email we
                WHERE we.id = ANY(%s) AND NOT EXISTS (
                    SELECT 1 FROM wiadomosci_email w2
                    JOIN email_message_assignments a ON a.message_id = w2.id AND a.employee_id = %s
                    WHERE w2.konto_id = we.konto_id AND {_SAME_MESSAGE})
                """,
                (employee_id, list(row_ids), employee_id),
            )
        else:
            conn.execute(
                f"""
                DELETE FROM email_message_assignments a
                USING wiadomosci_email w2, wiadomosci_email we
                WHERE a.message_id = w2.id AND a.employee_id = %s
                  AND we.id = ANY(%s) AND w2.konto_id = we.konto_id AND {_SAME_MESSAGE}
                """,
                (employee_id, list(row_ids)),
            )
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.email.email_storage.get_completed_map')
def get_completed_map(row_ids: List[int], *, connection=None) -> set[int]:
    if not row_ids:
        return set()
    conn = get_conn() if connection is None else connection
    try:
        rows = conn.execute(
            f"""
            SELECT we.id
            FROM wiadomosci_email we
            WHERE we.id = ANY(%s) AND {_COMPLETED_MESSAGE}
            """,
            (list(row_ids),),
        ).fetchall()
        return {int(row[0]) for row in rows}
    finally:
        if connection is None:
            conn.close()


@office_endpoint('app.email.email_storage.set_messages_completed')
def set_messages_completed(row_ids: List[int], completed: bool) -> None:
    if not row_ids:
        return
    conn = get_conn()
    try:
        conn.execute(
            f"""
            UPDATE wiadomosci_email w2
            SET email_done = %s
            FROM wiadomosci_email we
            WHERE we.id = ANY(%s) AND w2.konto_id = we.konto_id
              AND {_SAME_MESSAGE}
            """,
            (int(completed), list(row_ids)),
        )
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.email.email_storage.count_completed_messages')
def count_completed_messages(konto_id: int) -> int:
    conn = get_conn()
    try:
        row = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM wiadomosci_email we
            WHERE we.konto_id = %s AND we.usunieta = 0 AND {_COMPLETED_MESSAGE}
            """,
            (konto_id,),
        ).fetchone()
        return int(row[0])
    finally:
        conn.close()


@office_endpoint('app.email.email_storage.list_completed_rows')
def list_completed_rows(konto_id: int, limit: int = 500) -> List[Dict[str, Any]]:
    conn = get_conn()
    try:
        rows = conn.execute(
            f"""
            SELECT we.*, fe.server_name
            FROM wiadomosci_email we
            JOIN foldery_email fe ON fe.id = we.folder_id
            WHERE we.konto_id = %s AND we.usunieta = 0 AND {_COMPLETED_MESSAGE}
            ORDER BY we.data DESC
            LIMIT %s
            """,
            (konto_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


@office_endpoint('app.email.email_storage.count_assigned_by_employee')
def count_assigned_by_employee(konto_id: int) -> Dict[int, int]:
    conn = get_conn()
    try:
        rows = conn.execute(
            f"""
            SELECT a.employee_id, COUNT(DISTINCT we.id)
            FROM wiadomosci_email we
            JOIN wiadomosci_email w2 ON w2.konto_id = we.konto_id AND {_SAME_MESSAGE}
            JOIN email_message_assignments a ON a.message_id = w2.id
            WHERE we.konto_id = %s AND we.usunieta = 0 AND a.employee_id IS NOT NULL
            GROUP BY a.employee_id
            """,
            (konto_id,),
        ).fetchall()
        return {int(r[0]): int(r[1]) for r in rows}
    finally:
        conn.close()


@office_endpoint('app.email.email_storage.count_unread_assigned_by_employee')
def count_unread_assigned_by_employee(konto_id: int) -> Dict[int, int]:
    """Unread assigned messages across folders; copied Message-IDs count once."""
    conn = get_conn()
    try:
        rows = conn.execute(
            f"""
            SELECT a.employee_id,
                   COUNT(DISTINCT CASE WHEN NULLIF(we.message_id, '') IS NULL THEN 'row:' || we.id::text ELSE 'msg:' || we.message_id END) AS unread
            FROM wiadomosci_email we
            JOIN wiadomosci_email w2 ON w2.konto_id = we.konto_id AND {_SAME_MESSAGE}
            JOIN email_message_assignments a ON a.message_id = w2.id
            WHERE we.konto_id = %s AND COALESCE(we.usunieta, 0) = 0
              AND COALESCE(we.przeczytana, 0) = 0 AND a.employee_id IS NOT NULL
            GROUP BY a.employee_id
            """, (konto_id,),
        ).fetchall()
        return {int(row[0]): int(row[1]) for row in rows}
    finally:
        conn.close()


@office_endpoint('app.email.email_storage.list_assigned_rows')
def list_assigned_rows(konto_id: int, employee_id: int, limit: int = 500) -> List[Dict[str, Any]]:
    conn = get_conn()
    try:
        rows = conn.execute(
            f"""
            SELECT we.*, fe.server_name
            FROM wiadomosci_email we
            JOIN foldery_email fe ON fe.id = we.folder_id
            WHERE we.konto_id = %s AND we.usunieta = 0 AND EXISTS (
                SELECT 1 FROM wiadomosci_email w2
                JOIN email_message_assignments a ON a.message_id = w2.id AND a.employee_id = %s
                WHERE w2.konto_id = we.konto_id AND {_SAME_MESSAGE})
            ORDER BY we.data DESC
            LIMIT %s
            """,
            (konto_id, employee_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@office_endpoint('app.email.email_storage.get_mail_page')
def get_mail_page(konto_id: int, folder: str, *, phrase: str = "", limit: int = 500,
                  before=None, employee_id=None, completed=False, through=None, include_ids=(), connection=None):
    """Read one page, or revalidate the already loaded range through a keyset."""
    limit = max(1, min(int(limit), 500))
    where = ["we.konto_id=%s", "COALESCE(we.usunieta,0)=0"]
    params = [konto_id]
    if completed:
        where.append(_COMPLETED_MESSAGE)
    elif employee_id:
        where.append(f"EXISTS (SELECT 1 FROM wiadomosci_email w2 JOIN email_message_assignments a ON a.message_id=w2.id WHERE w2.konto_id=we.konto_id AND {_SAME_MESSAGE} AND a.employee_id=%s)")
        params.append(employee_id)
    else:
        where.append("fe.server_name=%s")
        params.append(folder)
    if phrase:
        query = "%" + phrase.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append("(COALESCE(we.temat,'') ILIKE %s OR COALESCE(we.nadawca,'') ILIKE %s OR COALESCE(we.odbiorca,'') ILIKE %s)")
        params.extend([query] * 3)
    if before is not None:
        where.append("(COALESCE(we.data,''), we.id) < (%s,%s)")
        params.extend(before)
    sql = ("SELECT we.*, fe.server_name FROM wiadomosci_email we "
           "JOIN foldery_email fe ON fe.id=we.folder_id WHERE " + " AND ".join(where))
    order = " ORDER BY COALESCE(we.data,'') DESC, we.id DESC"
    with (mail_read_snapshot() if connection is None else nullcontext(connection)) as conn:
        if through is not None:
            rows = [dict(r) for r in conn.execute(
                sql + " AND ((COALESCE(we.data,''), we.id) >= (%s,%s) OR we.id=ANY(%s))" + order,
                [*params, *through, list(include_ids)],
            )]
            more = conn.execute(
                sql + " AND (COALESCE(we.data,''), we.id) < (%s,%s) LIMIT 1",
                [*params, *through],
            ).fetchone() is not None
            # Notification targets outside the range must not advance paging
            # past messages the user has never loaded.
            cursor = next(((row.get("data") or "", row["id"]) for row in reversed(rows)
                           if (row.get("data") or "", row["id"]) >= through), None)
            return rows, more, cursor
        rows = [dict(r) for r in conn.execute(sql + order + " LIMIT %s", [*params, limit + 1])]
        more = len(rows) > limit
        rows = rows[:limit]
        cursor = (rows[-1].get("data") or "", rows[-1]["id"]) if rows else None
        extra_ids = set(include_ids) - {row["id"] for row in rows}
        if extra_ids:
            rows.extend(dict(r) for r in conn.execute(sql + " AND we.id=ANY(%s)" + order,
                                                     [*params, list(extra_ids)]))
        return rows, more, cursor


@office_endpoint('app.email.email_storage.refresh_email_list')
def refresh_email_list(
    konto_id: int,
    server_folder: str,
) -> List[Dict[str, Any]]:

    rows = get_cached_messages_by_folder_name(
        konto_id,
        server_folder,
    )

    return rows

__all__ = [
    "apply_server_state",
    "get_assignment_map",
    "set_employee_assignment",
    "get_completed_map",
    "set_messages_completed",
    "count_completed_messages",
    "list_completed_rows",
    "count_assigned_by_employee",
    "list_assigned_rows",
    "get_unread_counts",
    "save_message_headers",
    "find_special_folder",
    "refresh_email_list",
    "get_account_info",
    "save_folder",
    "get_folder_id",
    "get_folders_for_account",
    "save_message_header",
    "get_cached_messages",
    "get_message_by_uid",
    "update_message_read_flag",
    "mark_deleted",
    "move_local_message",
    "search_messages",
    "prune_email_storage",
    "get_email_accounts_for_employee",
    "get_cached_messages_by_folder_name",
]


def rename_folder_local(konto_id: int, old: str, new: str) -> int:
    """Zmienia nazw? folderu (i podfolder?w) w bazie po zmianie na serwerze; wiadomo?ci zostaj? przy folderze."""
    from app.email.email_helpers import decode_mailbox_utf7

    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, server_name, delimiter FROM foldery_email WHERE konto_id = %s",
            (konto_id,),
        ).fetchall()
        changed = 0
        for row in rows:
            name, delim = row["server_name"], row["delimiter"] or ""
            if name == old:
                target = new
            elif delim and name.startswith(old + delim):
                target = new + name[len(old):]
            else:
                continue
            conn.execute(
                "UPDATE foldery_email SET server_name = %s, display_name = %s WHERE id = %s",
                (target, decode_mailbox_utf7(target), row["id"]),
            )
            conn.execute(
                "UPDATE reguly_filtrow SET folder_docelowy = %s WHERE konto_id = %s AND folder_docelowy = %s",
                (target, konto_id, name),
            )
            changed += 1
        conn.commit()
        return changed
    finally:
        conn.close()


@office_endpoint('app.email.email_storage.resolve_assigned_message')
def resolve_assigned_message(actor_id: int, target: dict, *, require_assignment=True):
    """Revalidate account access and follow an assignment after an IMAP move."""
    conn = get_conn()
    try:
        assignment = f"""AND EXISTS (
                  SELECT 1 FROM wiadomosci_email w2
                  JOIN email_message_assignments a ON a.message_id = w2.id AND a.employee_id = %s
                  WHERE w2.konto_id = we.konto_id AND {_SAME_MESSAGE})""" if require_assignment else ""
        params = [actor_id, target['account_id'], target.get('row_id'), target.get('message_id'), target.get('message_id')]
        if require_assignment:
            params.append(actor_id)
        params.append(target.get('row_id'))
        row = conn.execute(
            f"""
            SELECT we.*, fe.server_name
            FROM wiadomosci_email we
            JOIN foldery_email fe ON fe.id = we.folder_id
            JOIN konta_email ke ON ke.id = we.konto_id
            JOIN pracownik_konto_email pke ON pke.konto_id = ke.id AND pke.pracownik_id = %s
            WHERE we.konto_id = %s AND COALESCE(we.usunieta, 0) = 0
              AND COALESCE(ke.aktywne, 1) = 1 AND COALESCE(ke.systemowe, 0) = 0
              AND (we.id = %s OR (NULLIF(%s, '') IS NOT NULL AND we.message_id = %s))
              {assignment}
            ORDER BY (we.id = %s) DESC, we.id DESC LIMIT 1
            """,
            params,
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


@office_endpoint('app.email.email_storage.resolve_notification_message')
def resolve_notification_message(actor_id: int, target: dict):
    """Resolve a new-mail toast by row/message identity, rechecking account access."""
    return resolve_assigned_message(actor_id, target, require_assignment=False)


@office_endpoint('app.email.email_storage.mail_notification_snapshot')
def mail_notification_snapshot(accounts, hidden_folders, last_ids, limit=20) -> MailNotificationSnapshot:
    """At most four SQL reads and limit candidates per account, in one snapshot."""
    account_map = {int(account['id']): dict(account) for account in accounts}
    if not account_map:
        return MailNotificationSnapshot(0, dict(last_ids), [])
    ids = list(account_map)
    visible, eligible = set(), []
    with mail_read_snapshot() as conn:
        folders = [dict(row) for row in conn.execute(
            'SELECT id,konto_id,server_name,attributes,delimiter FROM foldery_email WHERE konto_id=ANY(%s)', (ids,))]
        for folder in folders:
            hidden = hidden_folders.get(str(folder['konto_id']), set())
            path, delimiter = folder['server_name'] or '', folder['delimiter'] or '.'
            if any(path == item or path.startswith(item + delimiter) for item in hidden):
                continue
            visible.add(folder['id'])
            if folder_role(path, folder['attributes'], folder['delimiter']) not in _NO_TOAST_ROLES:
                eligible.append(folder['id'])
        counts = conn.execute('''SELECT konto_id,folder_id,COUNT(*) AS n FROM wiadomosci_email
            WHERE konto_id=ANY(%s) AND COALESCE(usunieta,0)=0 AND COALESCE(przeczytana,0)=0
            GROUP BY konto_id,folder_id''', (ids,)).fetchall()
        # Ordering by the account within a bounded range keeps PostgreSQL on
        # the composite index, even when an account has no recent messages.
        maxima = {int(row[0]): int(row[1]) for row in conn.execute('''
            SELECT requested.account_id, COALESCE(latest.id, 0)
            FROM unnest(%s::integer[]) AS requested(account_id)
            LEFT JOIN LATERAL (
                SELECT id FROM wiadomosci_email
                WHERE konto_id BETWEEN requested.account_id AND requested.account_id
                ORDER BY konto_id DESC, id DESC LIMIT 1
            ) latest ON TRUE
        ''', (ids,))}
        bounds = [(account_id, last_ids[account_id]) for account_id in ids
                  if last_ids.get(account_id) is not None and maxima.get(account_id, 0) > last_ids[account_id]]
        candidates = []
        if bounds and eligible:
            candidates = [dict(row) for row in conn.execute('''
                SELECT w.* FROM unnest(%s::integer[],%s::bigint[]) AS requested(account_id,after_id)
                CROSS JOIN LATERAL (
                    SELECT konto_id,folder_id,id,message_id,nadawca,temat FROM wiadomosci_email
                    WHERE konto_id=requested.account_id AND id>requested.after_id AND folder_id=ANY(%s)
                      AND COALESCE(usunieta,0)=0 AND COALESCE(przeczytana,0)=0
                    ORDER BY id LIMIT %s
                ) w ORDER BY w.id
            ''', ([a for a, _ in bounds], [b for _, b in bounds], eligible, limit))]
    total = sum(int(row['n']) for row in counts if row['folder_id'] in visible)
    updated = dict(last_ids)
    updated.update({account_id: maxima.get(account_id, 0) for account_id in ids})
    returned_per_account = {}
    for row in candidates:
        account_id = row.pop('konto_id')
        row['_account'] = account_map[account_id]
        returned_per_account[account_id] = returned_per_account.get(account_id, 0) + 1
        # A full batch may leave more eligible rows. Continue from the last
        # reported row on the next poll, even when other folders raised MAX(id).
        if returned_per_account[account_id] == limit:
            updated[account_id] = row['id']
    return MailNotificationSnapshot(total, updated, candidates)
